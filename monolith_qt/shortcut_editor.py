"""
monolith_qt.shortcut_editor -- the custom keyboard-shortcut editor.

A modal dialog listing EVERY binding the app owns, grouped by category, with the
rebindable ones editable and the rest shown as locked with the reason visible.

Three deliberate properties, each of which is the reason a simpler design was
rejected:

  - It never rewrites the binding table. monolith_qt.keybindings.BINDINGS is
    harvested truth about the real wiring; this dialog only edits an OVERRIDE
    MAP that is applied at resolution time. Closing without applying therefore
    cannot have changed anything.

  - It never decides for itself what is legal. Every proposed chord goes through
    keybindings.validate_override(), the single authority, so this dialog and
    the SET_SHORTCUT / RESET_SHORTCUT / RESET_ALL_SHORTCUTS commands can never
    drift into disagreeing about which chords are allowed. A refusal is shown
    HERE, at the moment of assignment -- never accepted now and silently dropped
    at the next launch.

  - It captures a real key press rather than parsing typed text. A text field
    would accept "Ctrl + S", "control-s" and "Ctrl+S" as three different things
    and make the user guess the spelling; pressing the chord is unambiguous and
    is what the user will actually press later.

Staging matches the theme chooser exactly: edits accumulate in a working map and
nothing is persisted or applied until Apply, so closing discards a change the
same way it always has. The persisted shape is monolith_core.settings'
overrides tuple, the same one the commands write, so the two paths produce
identical files.
"""

from dataclasses import replace

from PySide6.QtCore import Qt, QKeyCombination
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTreeWidget,
    QTreeWidgetItem, QAbstractItemView, QLineEdit,
)

from monolith_core.settings import (
    load_settings, save_settings, overrides_mapping, overrides_tuple,
)
from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE,
    STUDIO_RIBBON_FG, STUDIO_CANVAS_SHADOW,
    STUDIO_SIDEBAR_BUTTON_BG, STUDIO_SIDEBAR_BUTTON_HOT, STUDIO_ACCENT,
)
from monolith_qt.dialog_keys import set_confirm_default, exec_nonmodal_dismissable
from monolith_qt.chrome_kit import ThemedTitleBar, FramelessResizer
from monolith_qt.ui_highlight import hover_bg, select_bg
from monolith_qt.keybindings import (
    BINDINGS, CATEGORY_ORDER, canonical_chord, effective_bindings,
    is_rebindable, lock_reason, validate_override,
)

# The item data slots. Qt.UserRole holds the command name of a rebindable row
# (None for a locked one), +1 holds the binding's index into BINDINGS so the
# note can explain a lock without re-deriving it.
_ROLE_COMMAND = Qt.UserRole  # type: ignore[attr-defined]
_ROLE_BINDING_INDEX = Qt.UserRole + 1  # type: ignore[attr-defined]

_COL_ACTION = 0
_COL_CHORD = 1
_COL_STATUS = 2

_NOTE_IDLE = ("Select a shortcut and click Change, then press the new chord. "
              "Nothing is saved until you click Apply.")
_NOTE_CAPTURING = "Press the new chord now, or press Escape to cancel."
_NOTE_STAGED = "Staged. Click Apply to save, or Close to discard."
_NOTE_STAGED_DEFAULTS = ("Every shortcut is staged back to its shipped "
                         "default. Click Apply to save.")
_NOTE_SAVE_FAILED = ("Could not write the settings file, so nothing was "
                     "changed. Your shortcuts are unchanged.")
_NOTE_NOTHING = "Nothing to apply -- no shortcut has been changed."

# Keys that are only ever modifiers. A key press of one of these while
# capturing is the user still assembling the chord, not the chord itself, so it
# is ignored rather than treated as an (invalid) binding attempt.
_MODIFIER_ONLY_KEYS = frozenset({
    Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_AltGr,  # type: ignore[attr-defined]
    Qt.Key_CapsLock, Qt.Key_NumLock, Qt.Key_ScrollLock,  # type: ignore[attr-defined]
})


class ChordCapture(QLineEdit):
    """A read-only field that records the next chord the user presses.

    Read-only so it can never hold text nobody pressed, and focus-driven so the
    capture ends the moment the user clicks elsewhere. Escape cancels, which is
    why the field must consume the key itself: an unconsumed Escape would reach
    the dialog and close it, losing every staged edit over what the user meant
    as "never mind".
    """

    def __init__(self, on_chord, on_cancel, parent=None):
        super().__init__(parent)
        self._on_chord = on_chord
        self._on_cancel = on_cancel
        self.setObjectName("ChordCapture")
        self.setReadOnly(True)
        self.setPlaceholderText("Press a chord\u2026")
        self.setFocusPolicy(Qt.StrongFocus)

    def keyPressEvent(self, event):
        key = event.key()
        if key in _MODIFIER_ONLY_KEYS:
            event.accept()
            return
        if key == Qt.Key_Escape:
            event.accept()
            self._on_cancel()
            return
        # Keypad is stripped: Qt reports the numeric keypad with its own
        # modifier bit, and a chord captured on the keypad would then never
        # match the same chord typed on the number row.
        modifiers = event.modifiers() & ~Qt.KeypadModifier
        chord = QKeySequence(QKeyCombination(modifiers, Qt.Key(key))).toString(
            QKeySequence.PortableText)
        event.accept()
        self._on_chord(chord)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._on_cancel()


class ShortcutEditor(QDialog):
    """Modal shortcut editor. Construct with the main window as parent and call
    exec() (or use the module-level open_shortcut_editor)."""

    def __init__(self, parent=None, on_apply=None):
        super().__init__(parent)
        # Optional live-apply callback: on a successful Apply the editor
        # persists the map (next launch) AND, if given, calls on_apply(settings)
        # so the running window rebinds immediately. Decoupled -- the editor
        # knows nothing about how the rebind is done.
        self._on_apply = on_apply
        self._capturing_command = None

        self.setWindowTitle("Keyboard Shortcuts")
        # Frameless with our themed title bar so the close button honours the
        # active theme, matching the Find & Replace and Theme windows; the shared
        # FramelessResizer restores native edge/corner resizing (this window's
        # shortcut table benefits from a larger view), handing the drag to the
        # platform so Aero-Snap and all edges keep working.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        self.setMinimumWidth(620)
        self.setMinimumHeight(520)
        self.setStyleSheet(self._qss())
        self._resizer = FramelessResizer(self)

        # The working map. Seeded from what is actually persisted, so the dialog
        # opens showing the state the app is really in.
        self._working = dict(overrides_mapping(load_settings()))

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.reject)
        root.insertWidget(0, self._title_bar)

        heading = QLabel("Customise keyboard shortcuts")
        heading.setObjectName("EditorHeading")
        root.addWidget(heading)

        self._tree = QTreeWidget()
        self._tree.setObjectName("ShortcutTree")
        self._tree.setColumnCount(3)
        self._tree.setHeaderLabels(["Action", "Shortcut", ""])
        self._tree.setRootIsDecorated(False)
        self._tree.setUniformRowHeights(True)
        self._tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self._tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._tree.setMouseTracking(True)
        self._tree.itemSelectionChanged.connect(self._sync_buttons)
        self._tree.itemDoubleClicked.connect(
            lambda _item, _col: self._begin_capture())
        root.addWidget(self._tree, 1)

        self._capture = ChordCapture(self._chord_captured, self._cancel_capture)
        self._capture.hide()
        root.addWidget(self._capture)

        self._note = QLabel(_NOTE_IDLE)
        self._note.setObjectName("EditorNote")
        self._note.setWordWrap(True)
        root.addWidget(self._note)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self._change_btn = QPushButton("Change\u2026")
        self._change_btn.setObjectName("EditorBtn")
        self._change_btn.clicked.connect(self._begin_capture)
        self._reset_btn = QPushButton("Reset")
        self._reset_btn.setObjectName("EditorBtn")
        self._reset_btn.clicked.connect(self._reset_selected)
        self._restore_btn = QPushButton("Restore Defaults")
        self._restore_btn.setObjectName("EditorBtn")
        self._restore_btn.clicked.connect(self._restore_defaults)
        apply_btn = QPushButton("Apply")
        apply_btn.setObjectName("EditorBtn")
        apply_btn.clicked.connect(self._apply)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("EditorBtn")
        close_btn.clicked.connect(self.reject)
        buttons.addWidget(self._change_btn)
        buttons.addWidget(self._reset_btn)
        buttons.addWidget(self._restore_btn)
        buttons.addStretch(1)
        buttons.addWidget(apply_btn)
        buttons.addWidget(close_btn)
        root.addLayout(buttons)

        set_confirm_default(apply_btn, close_btn, self._change_btn,
                            self._reset_btn, self._restore_btn)

        self._populate()
        self._sync_buttons()

    # -- population --------------------------------------------------------

    def _populate(self):
        """Rebuild the tree from the working map.

        Every row in the table is listed, locked ones included. Hiding them
        would be the easy choice and the wrong one: a binding that exists,
        fires, and cannot be found in the editor reads as a bug, whereas one
        shown as locked with its reason reads as a decision."""
        selected = self._selected_command()
        self._tree.clear()
        resolved = effective_bindings(self._working)
        for category in CATEGORY_ORDER:
            rows = [(index, binding)
                    for index, binding in enumerate(resolved)
                    if binding.category == category]
            if not rows:
                continue
            header = QTreeWidgetItem([category, "", ""])
            header.setFirstColumnSpanned(True)
            header.setFlags(Qt.ItemIsEnabled)
            font = header.font(_COL_ACTION)
            font.setBold(True)
            header.setFont(_COL_ACTION, font)
            self._tree.addTopLevelItem(header)
            for index, binding in rows:
                item = QTreeWidgetItem(
                    [binding.label, binding.keys,
                     "" if is_rebindable(binding) else "Locked"])
                item.setData(_COL_ACTION, _ROLE_BINDING_INDEX, index)
                if is_rebindable(binding):
                    item.setData(_COL_ACTION, _ROLE_COMMAND, binding.command)
                    if binding.command in self._working:
                        item.setToolTip(
                            _COL_CHORD,
                            "Changed from the default %s"
                            % BINDINGS[index].keys)
                else:
                    item.setData(_COL_ACTION, _ROLE_COMMAND, None)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    reason = lock_reason(binding)
                    item.setToolTip(_COL_ACTION, reason)
                    item.setToolTip(_COL_STATUS, reason)
                self._tree.addTopLevelItem(item)
        self._tree.expandAll()
        self._tree.resizeColumnToContents(_COL_CHORD)
        self._tree.resizeColumnToContents(_COL_STATUS)
        if selected is not None:
            self._select_command(selected)

    def _select_command(self, command):
        for index in range(self._tree.topLevelItemCount()):
            item = self._tree.topLevelItem(index)
            if item.data(_COL_ACTION, _ROLE_COMMAND) == command:
                self._tree.setCurrentItem(item)
                return

    def _selected_item(self):
        items = self._tree.selectedItems()
        return items[0] if items else None

    def _selected_command(self):
        item = self._selected_item()
        return None if item is None else item.data(_COL_ACTION, _ROLE_COMMAND)

    def _selected_binding(self):
        item = self._selected_item()
        if item is None:
            return None
        index = item.data(_COL_ACTION, _ROLE_BINDING_INDEX)
        if index is None:
            return None
        return BINDINGS[index]

    def _sync_buttons(self):
        """Enablement is a function of the selection, computed here rather than
        toggled from each handler, so the buttons can never be left out of step
        with what is actually selected."""
        command = self._selected_command()
        binding = self._selected_binding()
        rebindable = command is not None
        self._change_btn.setEnabled(rebindable)
        self._reset_btn.setEnabled(rebindable and command in self._working)
        if binding is not None and not is_rebindable(binding):
            self._note.setText(lock_reason(binding))
        elif self._capturing_command is None:
            self._note.setText(_NOTE_IDLE)

    # -- capture -----------------------------------------------------------

    def _begin_capture(self):
        command = self._selected_command()
        if command is None:
            return
        self._capturing_command = command
        self._capture.clear()
        self._capture.show()
        self._capture.setFocus(Qt.OtherFocusReason)
        self._note.setText(_NOTE_CAPTURING)

    def _cancel_capture(self):
        if self._capturing_command is None:
            return
        self._capturing_command = None
        self._capture.hide()
        self._sync_buttons()

    def _chord_captured(self, chord):
        command = self._capturing_command
        if command is None:
            return
        canonical, reason = validate_override(command, chord, self._working)
        if reason:
            # Refused: stay in capture so the user can simply press another
            # chord, and say exactly what blocked this one.
            self._note.setText(reason)
            return
        self._capturing_command = None
        self._capture.hide()
        # An assignment that lands back on the shipped default is stored as NO
        # override rather than as an override that happens to equal it, so the
        # persisted file stays minimal and "unchanged" is representable.
        if canonical == canonical_chord(self._default_chord(command)):
            self._working.pop(command, None)
        else:
            self._working[command] = canonical
        self._populate()
        self._select_command(command)
        self._sync_buttons()
        self._note.setText(_NOTE_STAGED)

    @staticmethod
    def _default_chord(command):
        for binding in BINDINGS:
            if is_rebindable(binding) and binding.command == command:
                return binding.keys
        return ""

    # -- reset -------------------------------------------------------------

    def _reset_selected(self):
        """Drop the selected row's override so it returns to its default."""
        command = self._selected_command()
        if command is None or command not in self._working:
            return
        del self._working[command]
        self._populate()
        self._select_command(command)
        self._sync_buttons()
        self._note.setText(_NOTE_STAGED)

    def _restore_defaults(self):
        """Stage every shortcut back to its shipped default.

        STAGES ONLY, matching the theme chooser: nothing is persisted and the
        running window is not rebound until Apply, so closing discards a restore
        exactly as it discards any other unapplied change. Emptying the map is
        the correct reset -- the resolved table then IS the shipped table rather
        than a copy that happens to agree with it."""
        if not self._working:
            self._note.setText(_NOTE_STAGED_DEFAULTS)
            return
        self._working = {}
        self._populate()
        self._sync_buttons()
        self._note.setText(_NOTE_STAGED_DEFAULTS)

    # -- apply -------------------------------------------------------------

    def _apply(self):
        current = load_settings()
        staged = overrides_tuple(self._working)
        if staged == overrides_tuple(current.shortcut_overrides):
            self._note.setText(_NOTE_NOTHING)
            return
        # Load-modify-save: only the override map changes, so every other
        # persisted preference rides through untouched. Constructing a fresh
        # Settings here would silently reset them all.
        updated = replace(current, shortcut_overrides=staged)
        if not save_settings(updated, current):
            self._note.setText(_NOTE_SAVE_FAILED)
            return
        if callable(self._on_apply):
            try:
                self._on_apply(updated)
            except Exception:
                pass
        self.accept()

    # -- styling -----------------------------------------------------------

    def _qss(self):
        return (
            f"QDialog {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
            f"QLabel {{ color: {STUDIO_RIBBON_FG}; background: transparent; }}"
            f"QLabel#EditorHeading {{ color: {STUDIO_TYPE_WHITE};"
            f" font-weight: bold; }}"
            f"QLabel#EditorNote {{ color: {STUDIO_RIBBON_FG}; }}"
            f"QLineEdit#ChordCapture {{ background: {STUDIO_SIDEBAR_BG};"
            f" color: {STUDIO_ACCENT};"
            f" border: 1px solid {STUDIO_ACCENT};"
            f" border-radius: 3px; padding: 5px 8px; font-weight: bold; }}"
            f"QTreeWidget#ShortcutTree {{ background: {STUDIO_SIDEBAR_BG};"
            f" color: {STUDIO_TYPE_WHITE};"
            f" border: 1px solid {STUDIO_CANVAS_SHADOW};"
            f" border-radius: 3px; padding: 2px; outline: 0; }}"
            f"QTreeWidget#ShortcutTree::item {{ padding: 4px 6px; }}"
            # Selection and hover are the shared elegant highlight
            # (monolith_qt.ui_highlight), so the editor matches every other
            # floating surface instead of a flat charcoal fill.
            f"QTreeWidget#ShortcutTree::item:selected {{"
            f" background: {select_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_ACCENT}; }}"
            f"QTreeWidget#ShortcutTree::item:hover {{"
            f" background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_TYPE_WHITE}; }}"
            f"QHeaderView::section {{ background: {STUDIO_BG_CHARCOAL_DEEP};"
            f" color: {STUDIO_RIBBON_FG}; border: 0;"
            f" padding: 4px 6px; font-weight: bold; }}"
            f"QPushButton#EditorBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
            f" color: {STUDIO_ACCENT}; border: 0; border-radius: 3px;"
            f" padding: 5px 16px; font-weight: bold; }}"
            f"QPushButton#EditorBtn:hover {{"
            f" background: {hover_bg(STUDIO_ACCENT)};"
            f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
            f"QPushButton#EditorBtn:disabled {{"
            f" color: {STUDIO_CANVAS_SHADOW}; }}"
        )


def open_shortcut_editor(parent=None, on_apply=None):
    """Build and run the shortcut editor modally. Returns the dialog (already
    closed) so a caller could inspect it; the window only needs the side effect.
    `on_apply`, if given, is called as on_apply(settings) after a successful
    Apply, so the running window can rebind live in addition to the persisted
    map. Guarded so an editor problem can never take down the window."""
    dialog = ShortcutEditor(parent, on_apply=on_apply)
    exec_nonmodal_dismissable(dialog)
    return dialog
