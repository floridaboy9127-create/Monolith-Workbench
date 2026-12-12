"""
monolith_qt.readaloud_dialog -- the read-aloud voice, accent and speed picker.

Staged-Apply on the theme_chooser contract: edits accumulate, nothing is
persisted or applied until Apply, Close discards, and Restore Defaults is
present. Everything it shows comes from the LIVE engine catalogue -- never a
hardcoded list -- so a language pack installed on the machine appears here with
no code change.

Three decisions worth stating, because each rejects an easier alternative:

  - Selection is stored BY NAME, never by index. Installing or removing a
    Windows voice pack renumbers the catalogue; an index would then silently
    select a different voice, which is the kind of fault nobody reports because
    it sounds like it worked.

  - The catalogue is walked locale by locale. QTextToSpeech.availableVoices()
    reports only the CURRENT locale's voices, so a machine with voices across
    several locales would otherwise show a fraction of what it has -- measured,
    not assumed.

  - A thin catalogue is treated as a FEATURE, not a footnote. If the engine
    offers only one language, the dialog says so plainly and gives the exact
    Windows path to add more, with a Refresh that picks them up without a
    relaunch. For a scholar outside the United States, that screen is the
    difference between "this application does not support me" and "I need to
    install a pack."
"""

from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QListWidget,
    QListWidgetItem, QSlider, QAbstractItemView,
)

from monolith_core.settings import (
    load_settings, save_settings,
    DEFAULT_READALOUD_LOCALE, DEFAULT_READALOUD_VOICE,
    DEFAULT_READALOUD_RATE, DEFAULT_READALOUD_PITCH, DEFAULT_READALOUD_VOLUME,
    READALOUD_LEVEL_MIN, READALOUD_LEVEL_MAX,
    READALOUD_VOLUME_MIN, READALOUD_VOLUME_MAX,
)
from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE,
    STUDIO_RIBBON_FG, STUDIO_CANVAS_SHADOW,
    STUDIO_SIDEBAR_BUTTON_BG, STUDIO_SIDEBAR_BUTTON_HOT, STUDIO_ACCENT,
)
from monolith_qt.dialog_keys import set_confirm_default, exec_nonmodal_dismissable
from monolith_qt.chrome_kit import ThemedTitleBar, FramelessResizer
from monolith_qt.ui_highlight import hover_bg, select_bg

_ROLE_KEY = Qt.UserRole  # type: ignore[attr-defined]

# Sliders are integer-only, so the continuous levels run on a percent scale and
# convert at the edges -- the same mechanism the theme chooser uses for contrast
# and brightness, where the identity value is exactly reachable as an integer.
_SCALE = 100.0

_SAMPLE = ("The sum from n equals 1 to infinity of 1 over n squared "
           "equals pi squared over 6.")

_NOTE_IDLE = "Nothing is saved until you click Apply."
_NOTE_STAGED_DEFAULTS = "Staged back to the shipped defaults. Click Apply."
_NOTE_SAVE_FAILED = ("Could not write the settings file, so nothing was "
                     "changed.")
_NOTE_UNAVAILABLE = ("Text-to-speech is not available on this system, so "
                     "there is nothing to configure.")
_NOTE_THIN = ("Only one language is installed, so there are no other accents "
              "or languages to choose. Add more in Windows under Settings > "
              "Time & language > Language & region > Add a language (include "
              "its speech pack), then click Refresh.")


def _to_percent(value):
    return int(round(float(value) * _SCALE))


def _from_percent(percent):
    return float(percent) / _SCALE


class ReadAloudDialog(QDialog):
    """Modal voice / accent / speed picker."""

    def __init__(self, parent=None, reader=None, on_apply=None):
        super().__init__(parent)
        self._reader = reader
        self._on_apply = on_apply
        self.setWindowTitle("Read Aloud")
        # Frameless with our themed title bar (accent close) plus the shared
        # FramelessResizer so this dialog keeps native edge/corner resizing,
        # matching the Find & Replace and Theme windows.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setMinimumWidth(560)
        self.setMinimumHeight(500)
        self.setStyleSheet(self._qss())

        current = load_settings()
        self._staged_locale = current.readaloud_locale
        self._staged_voice = current.readaloud_voice
        # The settings genuinely applied to the live reader when this dialog
        # opened, restored verbatim on Close/reject (finding P2-M9,
        # 2026-09-02 audit).  Preview does not merely play a sample -- it
        # calls reader.apply_settings(), which mutates the controller's
        # _pending_settings/_rate_index and, when an engine is resident,
        # the live TTS engine itself.  Settings is frozen, so holding this
        # reference costs nothing and nothing can mutate it out from under
        # this snapshot.
        self._applied_settings = current

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.reject)
        root.insertWidget(0, self._title_bar)
        self._resizer = FramelessResizer(self)

        heading = QLabel("Voice, language and speed")
        heading.setObjectName("ReadHeading")
        root.addWidget(heading)

        lists = QHBoxLayout()
        lists.setSpacing(10)
        left = QVBoxLayout()
        left.setSpacing(4)
        lang_label = QLabel("Language and accent")
        lang_label.setObjectName("ReadSubheading")
        left.addWidget(lang_label)
        self._locales = QListWidget()
        self._locales.setObjectName("ReadList")
        self._locales.setMouseTracking(True)
        self._locales.setSelectionMode(QAbstractItemView.SingleSelection)
        self._locales.itemSelectionChanged.connect(self._on_locale_changed)
        left.addWidget(self._locales, 1)
        lists.addLayout(left, 1)

        right = QVBoxLayout()
        right.setSpacing(4)
        voice_label = QLabel("Voice")
        voice_label.setObjectName("ReadSubheading")
        right.addWidget(voice_label)
        self._voices = QListWidget()
        self._voices.setObjectName("ReadList")
        self._voices.setMouseTracking(True)
        self._voices.setSelectionMode(QAbstractItemView.SingleSelection)
        self._voices.itemSelectionChanged.connect(self._on_voice_changed)
        right.addWidget(self._voices, 1)
        lists.addLayout(right, 1)
        root.addLayout(lists, 1)

        self._rate = self._build_level("Speed", READALOUD_LEVEL_MIN,
                                       READALOUD_LEVEL_MAX,
                                       current.readaloud_rate, root)
        self._pitch = self._build_level("Pitch", READALOUD_LEVEL_MIN,
                                        READALOUD_LEVEL_MAX,
                                        current.readaloud_pitch, root)
        self._volume = self._build_level("Volume", READALOUD_VOLUME_MIN,
                                         READALOUD_VOLUME_MAX,
                                         current.readaloud_volume, root)

        self._note = QLabel(_NOTE_IDLE)
        self._note.setObjectName("ReadNote")
        self._note.setWordWrap(True)
        root.addWidget(self._note)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self._preview_btn = QPushButton("Preview")
        self._preview_btn.setObjectName("ReadBtn")
        self._preview_btn.clicked.connect(self._preview)
        refresh_btn = QPushButton("Refresh")
        refresh_btn.setObjectName("ReadBtn")
        refresh_btn.setToolTip("Re-read the installed voices without "
                               "restarting Monolith")
        refresh_btn.clicked.connect(self._populate)
        restore_btn = QPushButton("Restore Defaults")
        restore_btn.setObjectName("ReadBtn")
        restore_btn.clicked.connect(self._restore_defaults)
        apply_btn = QPushButton("Apply")
        apply_btn.setObjectName("ReadBtn")
        apply_btn.clicked.connect(self._apply)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("ReadBtn")
        close_btn.clicked.connect(self.reject)
        buttons.addWidget(self._preview_btn)
        buttons.addWidget(refresh_btn)
        buttons.addWidget(restore_btn)
        buttons.addStretch(1)
        buttons.addWidget(apply_btn)
        buttons.addWidget(close_btn)
        root.addLayout(buttons)

        set_confirm_default(apply_btn, close_btn, self._preview_btn,
                            refresh_btn, restore_btn)
        self._restage_from_catalogue()

    # -- construction helpers ---------------------------------------------

    def _build_level(self, label, lo, hi, value, root):
        row = QHBoxLayout()
        row.setSpacing(8)
        name = QLabel(label)
        name.setObjectName("ReadLevelLabel")
        name.setFixedWidth(60)
        slider = QSlider(Qt.Horizontal)
        slider.setObjectName("ReadSlider")
        slider.setMinimum(_to_percent(lo))
        slider.setMaximum(_to_percent(hi))
        slider.setValue(_to_percent(value))
        readout = QLabel("")
        readout.setObjectName("ReadLevelValue")
        readout.setFixedWidth(56)

        def sync(position):
            readout.setText("%d%%" % position)

        slider.valueChanged.connect(sync)
        sync(slider.value())
        row.addWidget(name)
        row.addWidget(slider, 1)
        row.addWidget(readout)
        root.addLayout(row)
        return slider

    # -- catalogue ---------------------------------------------------------

    def _available(self):
        return self._reader is not None and self._reader.available()

    def _restage_from_catalogue(self):
        """Repopulate both lists from the catalogue without letting the
        repopulation's own selection-change cascade feed back into
        self._staged_locale / self._staged_voice -- the Q12-N-06
        (2026-09-12 audit) fix.

        _populate() below (and _fill_voices() it calls) clears each list
        and, when nothing matches the currently staged key, falls back to
        selecting row 0; separately, clearing a list that currently HAS a
        selection can itself transiently re-trigger a selection-changed
        signal before the widget is fully empty. Either way,
        itemSelectionChanged reports it to _on_locale_changed /
        _on_voice_changed exactly as a real user click would, and those
        handlers read the (still valid) selection straight back into the
        staged fields -- silently overwriting whatever value this caller
        was trying to establish.

        Used wherever staged state is being set FROM an authoritative
        source rather than from the user actively picking a row:
        construction (from the persisted settings -- an unconfigured,
        empty locale/voice must not be silently promoted to a concrete
        row-0 choice before the user has touched anything) and
        _restore_defaults (from the shipped empty-name defaults).
        _on_locale_changed's own direct call to _fill_voices() when the
        user changes locale is deliberately NOT routed through this: the
        newly-shown fallback or matched voice SHOULD become the staged
        voice there, exactly as today, and the Refresh button stays wired
        directly to _populate() for the same reason -- re-syncing against
        a live catalogue change is exactly the case where letting the
        result restage is correct."""
        self._locales.blockSignals(True)
        self._voices.blockSignals(True)
        try:
            self._populate()
        finally:
            self._locales.blockSignals(False)
            self._voices.blockSignals(False)

    def _populate(self):
        """Fill both lists from the LIVE catalogue.

        Called at construction and by Refresh, so a voice pack installed while
        Monolith is open appears without a relaunch."""
        self._locales.clear()
        self._voices.clear()
        if not self._available():
            self._note.setText(_NOTE_UNAVAILABLE)
            self._preview_btn.setEnabled(False)
            return
        locales = self._reader.locales()
        for locale in locales:
            try:
                label = "%s \u2014 %s" % (locale.nativeLanguageName(),
                                          locale.nativeTerritoryName())
                key = locale.name()
            except Exception:
                continue
            item = QListWidgetItem(label.strip(" \u2014"))
            item.setData(_ROLE_KEY, key)
            self._locales.addItem(item)
        self._select_key(self._locales, self._staged_locale)
        if self._locales.currentItem() is None and self._locales.count():
            self._locales.setCurrentRow(0)
        self._fill_voices()
        self._note.setText(_NOTE_THIN if len(locales) <= 1 else _NOTE_IDLE)

    def _fill_voices(self):
        self._voices.clear()
        if not self._available():
            return
        locale = self._current_locale_object()
        for voice in self._reader.voices(locale):
            try:
                gender = voice.gender().name
                age = voice.age().name
                label = "%s \u2014 %s, %s" % (voice.name(), gender, age)
                key = voice.name()
            except Exception:
                continue
            item = QListWidgetItem(label)
            item.setData(_ROLE_KEY, key)
            self._voices.addItem(item)
        self._select_key(self._voices, self._staged_voice)
        if self._voices.currentItem() is None and self._voices.count():
            self._voices.setCurrentRow(0)

    def _current_locale_object(self):
        key = self._selected_key(self._locales)
        for locale in self._reader.locales():
            try:
                if locale.name() == key:
                    return locale
            except Exception:
                continue
        return None

    @staticmethod
    def _select_key(widget, key):
        if not key:
            return
        for index in range(widget.count()):
            if widget.item(index).data(_ROLE_KEY) == key:
                widget.setCurrentRow(index)
                return

    @staticmethod
    def _selected_key(widget):
        item = widget.currentItem()
        return item.data(_ROLE_KEY) if item is not None else ""

    # -- interaction -------------------------------------------------------

    def _on_locale_changed(self):
        self._staged_locale = self._selected_key(self._locales)
        self._fill_voices()

    def _on_voice_changed(self):
        self._staged_voice = self._selected_key(self._voices)

    def _preview(self):
        """Speak a sample in the staged voice, without persisting anything.

        The sample is a real equation reading, so what is heard is what the
        feature actually produces rather than a generic sentence."""
        if not self._available():
            return
        try:
            self._reader.apply_settings(self._staged_settings(load_settings()))
            self._reader.preview(_SAMPLE)
        except Exception:
            self._note.setText("The engine could not speak the sample.")

    def _restore_defaults(self):
        """Stage every control back to the shipped defaults. Staging only.

        Q12-N-06 (2026-09-12 audit) fix: repopulates via
        _restage_from_catalogue() rather than _populate() directly -- see
        that method's own docstring."""
        self._staged_locale = DEFAULT_READALOUD_LOCALE
        self._staged_voice = DEFAULT_READALOUD_VOICE
        self._rate.setValue(_to_percent(DEFAULT_READALOUD_RATE))
        self._pitch.setValue(_to_percent(DEFAULT_READALOUD_PITCH))
        self._volume.setValue(_to_percent(DEFAULT_READALOUD_VOLUME))
        self._restage_from_catalogue()
        self._note.setText(_NOTE_STAGED_DEFAULTS)

    def _staged_settings(self, base):
        return replace(base,
                       readaloud_locale=self._staged_locale or "",
                       readaloud_voice=self._staged_voice or "",
                       readaloud_rate=_from_percent(self._rate.value()),
                       readaloud_pitch=_from_percent(self._pitch.value()),
                       readaloud_volume=_from_percent(self._volume.value()))

    def _apply(self):
        # Load-modify-save, so every other persisted preference rides through
        # untouched; constructing a fresh Settings would reset them all.
        base = load_settings()
        updated = self._staged_settings(base)
        if not save_settings(updated, base):
            self._note.setText(_NOTE_SAVE_FAILED)
            return
        if callable(self._on_apply):
            try:
                self._on_apply(updated)
            except Exception:
                pass
        self.accept()

    def reject(self):
        # Undo whatever Preview pushed live (finding P2-M9, 2026-09-02
        # audit): Close's stated contract is that it discards every change,
        # but Preview's reader.apply_settings() call already mutated the
        # live controller for real, and nothing previously undid that.
        # Restoring here -- to exactly what WAS applied when this dialog
        # opened -- covers every way a modal QDialog can be rejected
        # (the Close button, Escape, and the window's own close button),
        # not just the Close button's click handler, since none of them are
        # separately overridden and all route through reject() by default.
        # A session that never touched Preview restores the same values
        # that were already live, a harmless no-op. Guarded exactly like
        # every other call into the reader elsewhere in this class, so an
        # unavailable or absent reader can never block the dialog closing.
        if self._reader is not None:
            try:
                self._reader.apply_settings(self._applied_settings)
            except Exception:
                pass
        super().reject()

    # -- styling -----------------------------------------------------------

    def _qss(self):
        return (
            f"QDialog {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
            f"QLabel {{ color: {STUDIO_RIBBON_FG}; background: transparent; }}"
            f"QLabel#ReadHeading {{ color: {STUDIO_TYPE_WHITE};"
            f" font-weight: bold; }}"
            f"QLabel#ReadSubheading {{ color: {STUDIO_TYPE_WHITE};"
            f" font-weight: bold; }}"
            f"QLabel#ReadNote {{ color: {STUDIO_RIBBON_FG}; }}"
            f"QLabel#ReadLevelValue {{ color: {STUDIO_TYPE_WHITE}; }}"
            f"QListWidget#ReadList {{ background: {STUDIO_SIDEBAR_BG};"
            f" color: {STUDIO_TYPE_WHITE};"
            f" border: 1px solid {STUDIO_CANVAS_SHADOW};"
            f" border-radius: 3px; padding: 2px; outline: 0; }}"
            f"QListWidget#ReadList::item {{ padding: 5px 6px; }}"
            f"QListWidget#ReadList::item:selected {{"
            f" background: {select_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_ACCENT}; }}"
            f"QListWidget#ReadList::item:hover {{"
            f" background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_TYPE_WHITE}; }}"
            f"QSlider#ReadSlider::groove:horizontal {{ height: 4px;"
            f" background: {STUDIO_SIDEBAR_BG}; border-radius: 2px; }}"
            f"QSlider#ReadSlider::handle:horizontal {{ width: 12px;"
            f" margin: -5px 0; border-radius: 6px;"
            f" background: {STUDIO_ACCENT}; }}"
            f"QPushButton#ReadBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
            f" color: {STUDIO_ACCENT}; border: 0; border-radius: 3px;"
            f" padding: 5px 16px; font-weight: bold; }}"
            f"QPushButton#ReadBtn:hover {{"
            f" background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
            f"QPushButton#ReadBtn:disabled {{"
            f" color: {STUDIO_CANVAS_SHADOW}; }}"
        )


def open_readaloud_dialog(parent=None, reader=None, on_apply=None):
    """Build and run the read-aloud picker modally. Guarded so a dialog problem
    can never take down the window."""
    dialog = ReadAloudDialog(parent, reader=reader, on_apply=on_apply)
    # Click-away dismissal (Christian's request, 2026-09-06): a plain exec()
    # is application-modal, so an outside click never reaches an app-level
    # event filter at all -- the modal machinery consumes it.
    exec_nonmodal_dismissable(dialog)
    if reader is not None:
        try:
            # The dialog has closed -- release the idle engine (finding
            # P2-L9, 2026-09-02 audit). settings_closed() is idle-guarded on
            # the reader's own side, so a read genuinely in progress is left
            # alone; this call site was simply missing entirely before.
            reader.settings_closed()
        except Exception:
            pass
    return dialog
