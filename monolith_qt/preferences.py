"""
monolith_qt.preferences -- the Preferences window (Ctrl+,).

One organised, themed dialog consolidating every persisted setting: theme and
canvas (via the existing theme chooser -- never duplicated here), autosave
cadence, spell checking, interface animation (the motion switch), toast
duration (the dwell), the disk space the cache of compiled LaTeX and
exported documents may use (the cache policy's ``artifacts_disk`` limit,
within the policy's own floor and ceiling) and -- only while some import
format is at the preview
release stage (``import_release.preview_formats``) -- the media and document
import preview, the opt-in to those formats. It persists through
monolith_core.settings' load-modify-save (atomic, never raises) and hands the
saved Settings to an injected on_apply callback so the running app honors
every change immediately -- no relaunch.

Deliberately DECOUPLED, mirroring the theme chooser:

  - It reads and writes ONLY through monolith_core.settings; how a value is
    applied to the live app (the autosave timer, the spell controller, the
    motion switch, the toast manager) belongs to the window's on_apply, so
    this dialog knows none of those objects.
  - The theme/canvas row delegates to the injected theme_opener (the window's
    existing chooser path), so the theme list has exactly one home and the two
    dialogs can never drift.
  - The SHOW_PREFERENCES command that opens it lives in monolith_qt.commands
    and is registered by the window, exactly like the ASSISTANT_* commands.
"""

from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton,
    QCheckBox, QSpinBox,
)

from monolith_core import cache_policy
from monolith_core import import_release
from monolith_core.settings import (
    cache_limits_tuple, load_settings, save_settings,
    AUTOSAVE_INTERVAL_MIN_MS, AUTOSAVE_INTERVAL_MAX_MS,
    TOAST_MIN_MS, TOAST_MAX_MS,
)
from monolith_qt.dialog_keys import set_confirm_default, exec_nonmodal_dismissable
from monolith_qt.chrome_kit import ThemedTitleBar
from monolith_qt.spinbox_stepper import wrap_with_steppers
from monolith_qt.ui_highlight import hover_bg
from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_TYPE_WHITE, STUDIO_RIBBON_FG,
    STUDIO_FIELD_BG, STUDIO_SIDEBAR_BUTTON_BG,
    STUDIO_SIDEBAR_BUTTON_HOT, STUDIO_ACCENT, STUDIO_FAINT,
)

# The import preview switch, as it reads here and as every refusal that points
# to it names it.
IMPORT_PREVIEW_LABEL = "Media and document import (preview)"

# The cache limit the Storage row sets, and the unit the row shows it in.
DISK_CACHE_LIMIT = "artifacts_disk"
_MIB = 1024 * 1024
DISK_CACHE_STEP_MB = 128

# Display labels for the canvas modes on the theme row; falls back to a
# title-cased mode name so a newly added mode is never unlabelled (the same
# convention the theme chooser uses).
_CANVAS_LABELS = {"studio": "Studio", "paper": "Paper"}


class PreferencesDialog(QDialog):
    """Modal Preferences window. Construct with the main window as parent and
    call exec() (or use the module-level open_preferences)."""

    def __init__(self, parent=None, on_apply=None, theme_opener=None):
        super().__init__(parent)
        # on_apply(settings): called after a successful save so the window
        # applies every value to the running app. theme_opener(): the window's
        # existing theme-chooser path (which persists and live-applies its own
        # choice). Both optional and guarded, so the dialog works headlessly.
        self._on_apply = on_apply
        self._theme_opener = theme_opener
        self.setWindowTitle("Preferences")
        self.setModal(True)
        # Frameless with our themed title bar so the close button honours the
        # active theme, matching the Find & Replace and Theme windows.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setMinimumWidth(400)
        self.setStyleSheet(self._qss())

        current = load_settings()

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.reject)
        root.insertWidget(0, self._title_bar)

        heading = QLabel("Preferences")
        heading.setObjectName("PrefsHeading")
        root.addWidget(heading)

        # -- Appearance: current theme/canvas + the one true chooser --------
        appearance = QLabel("Appearance")
        appearance.setObjectName("PrefsSection")
        root.addWidget(appearance)

        theme_row = QHBoxLayout()
        theme_row.setSpacing(10)
        self._theme_label = QLabel(self._theme_text(current))
        self._theme_label.setObjectName("PrefsValue")
        change_btn = QPushButton("Change\u2026")
        change_btn.setObjectName("PrefsBtn")
        change_btn.setCursor(Qt.PointingHandCursor)
        change_btn.clicked.connect(self._open_theme_chooser)
        theme_row.addWidget(self._theme_label, 1)
        theme_row.addWidget(change_btn, 0)
        root.addLayout(theme_row)

        # Interface animation: the user-facing face of the motion switch.
        # Checked = motion plays (reduce_motion False); phrased positively so
        # there is no double negative to parse.
        self._motion_check = QCheckBox(
            "Interface animation \u2014 fade panels and menus into view")
        self._motion_check.setObjectName("PrefsCheck")
        self._motion_check.setCursor(Qt.PointingHandCursor)
        self._motion_check.setChecked(not current.reduce_motion)
        root.addWidget(self._motion_check)

        # -- Editing ---------------------------------------------------------
        editing = QLabel("Editing")
        editing.setObjectName("PrefsSection")
        root.addWidget(editing)

        self._spell_check = QCheckBox(
            "Spell checking \u2014 underline unrecognised words")
        self._spell_check.setObjectName("PrefsCheck")
        self._spell_check.setCursor(Qt.PointingHandCursor)
        self._spell_check.setChecked(current.spellcheck)
        root.addWidget(self._spell_check)

        # -- Import ----------------------------------------------------------
        # The opt-in to the import formats in preview: while it is on, each
        # import of one is measured on this computer, without its content.
        # Shown only while some format is in preview -- with none, the switch
        # would change nothing.
        self._import_check = None
        if import_release.preview_formats():
            importing = QLabel("Import")
            importing.setObjectName("PrefsSection")
            root.addWidget(importing)
            self._import_check = QCheckBox(
                IMPORT_PREVIEW_LABEL + " \u2014 offers the import formats "
                "still in preview; each import of one is measured on this "
                "computer, never its content")
            self._import_check.setObjectName("PrefsCheck")
            self._import_check.setCursor(Qt.PointingHandCursor)
            self._import_check.setChecked(current.import_preview)
            root.addWidget(self._import_check)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 1)

        autosave_label = QLabel("Autosave every")
        autosave_label.setObjectName("PrefsValue")
        self._autosave_spin = QSpinBox()
        self._autosave_spin.setObjectName("PrefsSpin")
        self._autosave_spin.setRange(AUTOSAVE_INTERVAL_MIN_MS // 1000,
                                     AUTOSAVE_INTERVAL_MAX_MS // 1000)
        self._autosave_spin.setSuffix(" s")
        _autosave_true_ms = max(
            AUTOSAVE_INTERVAL_MIN_MS,
            min(AUTOSAVE_INTERVAL_MAX_MS, current.autosave_interval_ms))
        self._autosave_spin.setValue(_autosave_true_ms // 1000)
        # P2-N-09 (2026-09-12 audit fix): the spinbox only shows whole
        # seconds, so a true value that is not an exact multiple of 1000ms
        # (reproduced: 5501ms, 1555ms) is truncated the instant setValue()
        # runs -- the millisecond remainder is gone from the widget itself,
        # not just at read-back. Recording the (displayed seconds, true ms)
        # pair here lets _apply below tell "untouched" from "genuinely
        # edited" and use the true value for the former.
        self._autosave_opened = (self._autosave_spin.value(), _autosave_true_ms)
        grid.addWidget(autosave_label, 0, 0)
        grid.addWidget(self._stepper(self._autosave_spin), 0, 1)

        toast_label = QLabel("Notifications stay for")
        toast_label.setObjectName("PrefsValue")
        self._toast_spin = QSpinBox()
        self._toast_spin.setObjectName("PrefsSpin")
        self._toast_spin.setRange(TOAST_MIN_MS // 1000, TOAST_MAX_MS // 1000)
        self._toast_spin.setSuffix(" s")
        _toast_true_ms = max(TOAST_MIN_MS, min(TOAST_MAX_MS, current.toast_ms))
        self._toast_spin.setValue(_toast_true_ms // 1000)
        self._toast_opened = (self._toast_spin.value(), _toast_true_ms)
        grid.addWidget(toast_label, 1, 0)
        grid.addWidget(self._stepper(self._toast_spin), 1, 1)
        root.addLayout(grid)

        # -- Storage ---------------------------------------------------------
        # How much disk the cache of compiled LaTeX blocks, figures and
        # exports may use, within the cache policy's range; the cache keeps
        # only what it can rebuild, so a smaller limit costs speed, never
        # content.
        storage = QLabel("Storage")
        storage.setObjectName("PrefsSection")
        root.addWidget(storage)
        storage_grid = QGridLayout()
        storage_grid.setHorizontalSpacing(10)
        storage_grid.setColumnStretch(0, 1)
        cache_label = QLabel("Compiled LaTeX and export cache")
        cache_label.setObjectName("PrefsValue")
        spec = cache_policy.spec(DISK_CACHE_LIMIT)
        self._disk_cache_spin = QSpinBox()
        self._disk_cache_spin.setObjectName("PrefsSpin")
        self._disk_cache_spin.setRange(
            max(1, -(-spec.floor // _MIB)), spec.ceiling // _MIB)
        self._disk_cache_spin.setSingleStep(DISK_CACHE_STEP_MB)
        self._disk_cache_spin.setSuffix(" MB")
        configured = dict(current.cache_limits).get(DISK_CACHE_LIMIT)
        opened_bytes = spec.clamp(configured if configured is not None
                                  else spec.default)
        self._disk_cache_spin.setValue(opened_bytes // _MIB)
        # The bytes it opened on, kept so an untouched control saves exactly
        # what was saved (the control only shows whole megabytes).
        self._disk_cache_opened = (self._disk_cache_spin.value(),
                                   opened_bytes, configured is not None)
        storage_grid.addWidget(cache_label, 0, 0)
        storage_grid.addWidget(self._stepper(self._disk_cache_spin), 0, 1)
        root.addLayout(storage_grid)

        self._note = QLabel("Changes apply immediately and persist "
                            "across launches.")
        self._note.setObjectName("PrefsNote")
        self._note.setWordWrap(True)
        root.addWidget(self._note)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        apply_btn = QPushButton("Apply")
        apply_btn.setObjectName("PrefsBtn")
        apply_btn.setCursor(Qt.PointingHandCursor)
        apply_btn.clicked.connect(self._apply)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("PrefsBtn")
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        buttons.addWidget(apply_btn)
        buttons.addWidget(close_btn)
        root.addLayout(buttons)
        # A neutral Enter applies (and closes); Close stays reachable by
        # Tab + Enter -- the shared dialog convention.
        set_confirm_default(apply_btn, close_btn)

    # -- appearance row ------------------------------------------------------

    @staticmethod
    def _stepper(spin):
        holder = wrap_with_steppers(spin)
        holder.setObjectName("PrefsSpinHolder")
        for button in holder.findChildren(QPushButton):
            button.setObjectName("PrefsStepper")
        return holder

    @staticmethod
    def _theme_text(settings):
        canvas = _CANVAS_LABELS.get(settings.canvas,
                                    str(settings.canvas).title())
        return f"Theme: {settings.theme}  \u00b7  Canvas: {canvas}"

    def _open_theme_chooser(self):
        """Delegate to the window's existing theme chooser (which persists and
        live-applies its own choice), then refresh the row from the saved
        settings so the label always reflects what the chooser did."""
        if callable(self._theme_opener):
            try:
                self._theme_opener()
            except Exception:
                pass
        try:
            self._theme_label.setText(self._theme_text(load_settings()))
        except Exception:
            pass
        # apply_theme_live() rebinds this module's captured colour globals,
        # but this dialog already owns a stylesheet built from the previous
        # values.  Rebuild it now so the still-open Preferences surface and
        # its title bar adopt the choice made in the nested Theme window.
        self.apply_theme()

    # -- apply -----------------------------------------------------------

    @staticmethod
    def _resolve_ms(spin, opened):
        """The millisecond value to persist for one seconds-only spinbox: the
        exact value it opened on, verbatim, if the spinbox is still showing
        the same seconds it was seeded with; the spinbox's own (whole-second)
        value otherwise, since that reflects a genuine edit through a control
        that only ever offers second-level precision."""
        opened_seconds, opened_true_ms = opened
        if spin.value() == opened_seconds:
            return opened_true_ms
        return int(spin.value()) * 1000

    def _cache_limits(self, base):
        """The cache limits to persist: ``base``'s, with the Storage row's
        limit as the control shows it -- unless the control still shows what
        it opened on, when that limit is left exactly as it was saved
        (absent, if it was never set)."""
        limits = dict(base.cache_limits)
        shown, opened_bytes, was_set = self._disk_cache_opened
        if self._disk_cache_spin.value() == shown:
            if was_set:
                limits[DISK_CACHE_LIMIT] = opened_bytes
            else:
                limits.pop(DISK_CACHE_LIMIT, None)
        else:
            limits[DISK_CACHE_LIMIT] = int(
                self._disk_cache_spin.value()) * _MIB
        return cache_limits_tuple(limits)

    def _apply(self):
        """Persist every control's value (load-modify-save, so theme/canvas --
        owned by the chooser -- ride through untouched), then hand the saved
        Settings to on_apply so the running app honors them at once."""
        base = load_settings()
        updated = replace(
            base,
            autosave_interval_ms=self._resolve_ms(
                self._autosave_spin, self._autosave_opened),
            spellcheck=bool(self._spell_check.isChecked()),
            reduce_motion=not bool(self._motion_check.isChecked()),
            toast_ms=self._resolve_ms(self._toast_spin, self._toast_opened),
            # Kept as saved while the switch is not shown.
            import_preview=(bool(self._import_check.isChecked())
                            if self._import_check is not None
                            else base.import_preview),
            cache_limits=self._cache_limits(base),
        )
        ok = save_settings(updated, base)
        if not ok:
            # Saving failed: keep the dialog open and report it in place, so
            # the choice is never silently lost.
            self._note.setText(
                "Couldn't save your preferences. Check that Monolith can "
                "write to its settings folder, then try again.")
            return
        if callable(self._on_apply):
            try:
                self._on_apply(updated)
            except Exception:
                pass
        self.accept()

    # -- styling -----------------------------------------------------------

    def apply_theme(self):
        """Re-skin the live dialog from the currently rebound theme roles."""
        self.setStyleSheet(self._qss())
        title_bar = getattr(self, "_title_bar", None)
        if title_bar is not None:
            try:
                title_bar.apply_theme()
            except Exception:
                pass
        self.update()

    def _qss(self):
        return (
            f"QDialog {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
            f"QLabel {{ color: {STUDIO_RIBBON_FG}; background: transparent; }}"
            f"QLabel#PrefsHeading {{ color: {STUDIO_TYPE_WHITE};"
            f" font-weight: bold; }}"
            f"QLabel#PrefsSection {{ color: {STUDIO_ACCENT};"
            f" font-weight: bold; padding-top: 4px; }}"
            f"QLabel#PrefsValue {{ color: {STUDIO_RIBBON_FG}; }}"
            f"QLabel#PrefsNote {{ color: {STUDIO_FAINT}; }}"
            f"QCheckBox#PrefsCheck {{ color: {STUDIO_RIBBON_FG};"
            f" spacing: 8px; background: transparent; }}"
            f"QCheckBox#PrefsCheck::indicator {{ width: 14px; height: 14px;"
            f" border: 1px solid {STUDIO_FAINT}; border-radius: 3px;"
            f" background: {STUDIO_FIELD_BG}; }}"
            f"QCheckBox#PrefsCheck::indicator:checked {{"
            f" background: {STUDIO_ACCENT};"
            f" border: 1px solid {STUDIO_ACCENT}; }}"
            f"QCheckBox#PrefsCheck::indicator:hover {{"
            f" border: 1px solid {STUDIO_ACCENT}; }}"
            f"QSpinBox#PrefsSpin {{ background: {STUDIO_FIELD_BG};"
            f" color: {STUDIO_ACCENT};"
            f" border: 1px solid {STUDIO_FAINT}; border-radius: 3px;"
            f" padding: 3px 6px; min-width: 76px;"
            f" selection-background-color: {STUDIO_ACCENT};"
            f" selection-color: {STUDIO_BG_CHARCOAL_DEEP}; }}"
            f"QSpinBox#PrefsSpin:focus {{ border: 1px solid {STUDIO_ACCENT}; }}"
            f"QPushButton#PrefsStepper {{"
            f" background: {STUDIO_SIDEBAR_BUTTON_BG};"
            f" color: {STUDIO_ACCENT}; border: 0; border-radius: 3px;"
            f" padding: 0px; font-weight: bold; }}"
            f"QPushButton#PrefsStepper:hover {{"
            f" background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
            f"QPushButton#PrefsBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
            f" color: {STUDIO_ACCENT}; border: 0; border-radius: 3px;"
            f" padding: 5px 16px; font-weight: bold; }}"
            f"QPushButton#PrefsBtn:hover {{"
            f" background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
        )


def open_preferences(parent=None, on_apply=None, theme_opener=None):
    """Build and run the Preferences window modally. Returns the dialog
    (already closed) so a caller could inspect it; the window only needs the
    side effect. Guarded so a preferences problem can never take down the
    caller."""
    try:
        dlg = PreferencesDialog(parent, on_apply=on_apply,
                                theme_opener=theme_opener)
        # Click-away dismissal (Christian's request, 2026-09-06): a plain
        # exec() is application-modal, so an outside click never reaches an
        # app-level event filter at all -- the modal machinery consumes it.
        # exec_nonmodal_dismissable shows this non-modally instead, so a
        # click outside closes it exactly like Close would.
        exec_nonmodal_dismissable(dlg)
        return dlg
    except Exception:
        return None
