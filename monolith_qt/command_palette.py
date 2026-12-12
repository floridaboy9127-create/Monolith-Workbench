"""
Command palette (monolith_qt) -- a compact, draggable, non-modal launcher.

Press Ctrl+K to drop a small search window into the top-right of the canvas (the
same gutter the Find & Replace window uses), type a few letters, and run any of
Monolith's actions without hunting the ribbon. It is the first piece of Phase 2
("flow & navigation"): less hunting, more doing.

Design:
  - One self-contained QFrame. Unlike Find -- which splits a view from a
    controller because it is coupled to the document model -- the palette has NO
    model coupling: it dispatches through the CommandRegistry, which is already
    the decoupling boundary. So a single cohesive widget is the correct shape;
    splitting it would be ceremony.
  - The action list is a CURATED, registry-validated table (PALETTE_COMMANDS),
    not a raw dump of every command name. Most commands need arguments or are
    per-keystroke internals (INSERT_CHAR, MOVE_CARET, BACKSPACE, ZOOM, ...) and
    are meaningless as palette entries; the table lists only the parameterless,
    user-meaningful actions, each with a friendly label and -- where one is
    actually bound -- its shortcut. Entries whose command is absent from the live
    registry are skipped at build time, so a renamed or removed command can never
    crash the palette.
  - Fuzzy filtering is delegated to monolith_core.fuzzy (Qt-free, testable), so
    typing "exp" surfaces "Export to PDF" first.
  - Positioning, dragging and live theming mirror the Find window exactly: it
    floats at the top-right of the scroll area until dragged, is clamped to the
    canvas, and rebuilds its stylesheet from the active theme's STUDIO_* roles.

Keyboard (while the search field has focus):
  - Up / Down   -> move the highlighted row (wraps)
  - Enter       -> run the highlighted command
  - Esc         -> close
A mouse click on a row runs it. Closing returns focus to the canvas.
"""

import weakref
from collections import namedtuple

from PySide6.QtCore import Qt, QEvent, QRect, QSize
from PySide6.QtGui import QColor, QLinearGradient, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QFrame, QLineEdit, QLabel, QListWidget, QListWidgetItem,
    QVBoxLayout, QHBoxLayout, QToolButton, QStyledItemDelegate, QStyle,
)

from monolith_core.math_templates import MATH_TEMPLATES
from monolith_core import fuzzy
from monolith_core.models import (
    STUDIO_RIBBON_BG,
    STUDIO_FAINT,
    STUDIO_FIELD_BG,
    STUDIO_ACCENT,
)
from monolith_qt.ui_highlight import hover_bg, glow_stops, HOVER_PEAK_ALPHA
from monolith_qt.chrome_kit import DraggableFrameMixin, park_top_right, cycle_tab_focus
from monolith_qt.keybindings import shortcut_for_command
from monolith_qt.dialog_keys import attach_click_away_hide

# Window width in px (~4.4 in at 96 dpi -- a touch wider than the Find window so
# a label and its shortcut sit comfortably on one row). The placement margins
# match the Find window so the palette opens in the same top-right gutter.
PALETTE_W_PX = 420
_EDGE_MARGIN_PX = 12
_TOP_MARGIN_PX = 16
_RIGHT_MARGIN_PX = 16
# How many rows are visible before the list scrolls.
_MAX_VISIBLE_ROWS = 9

# Item-data roles carrying each row's command name, label and shortcut hint.
_ROLE_NAME = int(Qt.UserRole)  # type: ignore[attr-defined]
_ROLE_LABEL = int(Qt.UserRole) + 1  # type: ignore[attr-defined]
_ROLE_SHORTCUT = int(Qt.UserRole) + 2  # type: ignore[attr-defined]


# A single palette action. `name` is the registry command name dispatched on
# commit; `label` is what the user reads; `keywords` are extra words the fuzzy
# matcher also searches (synonyms the label omits); `shortcut` is the bound key
# hint shown right-aligned, or "" when the action has no global shortcut.
PaletteEntry = namedtuple("PaletteEntry", "name label keywords shortcut")


# The curated table. Only parameterless, user-meaningful actions appear here.
# Math/structure inserts are limited to the ones whose bare dispatch inserts a
# valid EMPTY template at the caret (fraction, root, sum, ...); the content- or
# dialog-backed inserts (matrix, array, cases, figure, table, ...) are
# deliberately omitted because a bare dispatch would no-op or bypass their
# chooser dialog -- they stay on the ribbon. Import Image IS listed: its bare
# dispatch opens its own file picker, exactly as Open Document's does. Shortcut
# hints are only filled in where the key is actually bound in the app (verified
# against the real bindings), never guessed.
PALETTE_COMMANDS = (
    # -- File --
    PaletteEntry("SAVE_DOC", "Save Document", "write store disk file", "Ctrl+S"),
    PaletteEntry("OPEN_DOC", "Open Document", "load project file", "Ctrl+O"),
    PaletteEntry("EXPORT_PDF", "Export to PDF", "compile latex output print", ""),
    PaletteEntry("INSERT_MEDIA", "Import Image",
                 "insert picture photo png jpeg svg pdf page file media", ""),
    PaletteEntry("IMPORT_DOCUMENT", "Import Document",
                 "open convert document file source report monoir", ""),
    PaletteEntry("IMPORT_LATEX", "Import LaTeX Project",
                 "latex tex project folder root source convert", ""),
    PaletteEntry("ATTACH_SOURCE", "Attach Source File",
                 "keep store original file unconverted attachment", ""),
    PaletteEntry("IMPORTED_SOURCES", "Imported Sources",
                 "attached originals report save copy ledger provenance", ""),
    # -- Edit --
    PaletteEntry("UNDO", "Undo", "revert back", "Ctrl+Z"),
    PaletteEntry("REDO", "Redo", "forward again", "Ctrl+Y"),
    PaletteEntry("CUT", "Cut", "clipboard remove", "Ctrl+X"),
    PaletteEntry("COPY", "Copy", "clipboard duplicate", "Ctrl+C"),
    PaletteEntry("PASTE", "Paste", "clipboard insert", "Ctrl+V"),
    # -- Formatting --
    PaletteEntry("COPY_FORMAT", "Copy Formatting",
                 "format painter copy style font size bold color underline",
                 "Ctrl+Shift+C"),
    PaletteEntry("APPLY_FORMAT", "Apply Formatting",
                 "format painter paste style font size bold color underline",
                 "Ctrl+Shift+V"),
    PaletteEntry("TOGGLE_FORMAT_PAINTER", "Format Painter",
                 "format painter brush copy apply style formatting", ""),
    # -- Search --
    PaletteEntry("FIND", "Find", "search locate", "Ctrl+F"),
    PaletteEntry("REPLACE", "Replace", "substitute swap", "Ctrl+H"),
    PaletteEntry("CHECK_DOCUMENT", "Check Document",
                 "diagnostics errors warnings compile lint verify problems", "F7"),
    PaletteEntry("CHECK_NOTATION", "Check Notation",
                 "consistency symbols greek variant epsilon notation lint", "F8"),
    PaletteEntry("CHECK_ACCESSIBILITY", "Check Accessibility",
                 "alt text image picture screen reader decorative lint", ""),
    # -- Navigation --
    PaletteEntry("GO_TO_PAGE", "Go to Page", "jump navigate page number goto", "Ctrl+G"),
    PaletteEntry("SELECT_NEXT_MEDIA", "Select Next Image",
                 "picture photo media figure cycle keyboard reach", ""),
    # -- Zoom --
    PaletteEntry("ZOOM_FIT_PAGE", "Zoom: Fit Page",
                 "zoom fit whole page scale view", "Ctrl+Shift+0"),
    PaletteEntry("ZOOM_FIT_WIDTH", "Zoom: Fit Width",
                 "zoom fit width scale view", ""),
    PaletteEntry("ZOOM_IN", "Zoom In", "zoom in larger increase magnify", "Ctrl+="),
    PaletteEntry("ZOOM_OUT", "Zoom Out", "zoom out smaller decrease reduce", "Ctrl+-"),
    # -- Insert (math) -- only self-completing empty templates
    *(PaletteEntry(e.command_id,e.palette_label,e.palette_keywords,"")
      for e in MATH_TEMPLATES.palette_entries()),
    # -- Panels & View --
    PaletteEntry("SYM", "Symbol Palette", "symbols glyphs special characters", ""),
    PaletteEntry("STAT", "Document Statistics", "word count stats", ""),
    PaletteEntry("SHOW_HELP", "Help", "documentation guide manual", ""),
    PaletteEntry("SHOW_SHORTCUTS", "Keyboard Shortcuts",
                 "hotkeys keys bindings cheat sheet reference", "Ctrl+/"),
    PaletteEntry("SHOW_SHORTCUT_EDITOR", "Customise Keyboard Shortcuts",
                 "hotkeys keys bindings rebind remap customise customize "
                 "change shortcut editor assign chord",
                 "Ctrl+Shift+K"),
    PaletteEntry("SHOW_LIVE_COLLAB", "Live Collab",
                 "collaboration connect project share revision", "Ctrl+Shift+L"),
    PaletteEntry("TOGGLE_READ_ALOUD", "Read Aloud",
                 "speak speech tts voice narrate listen accessibility "
                 "proofread audio read out loud",
                 "Ctrl+Shift+R"),
    PaletteEntry("STOP_READ_ALOUD", "Stop Reading Aloud",
                 "speak speech tts stop halt silence", "Ctrl+Shift+S"),
    PaletteEntry("READ_FASTER", "Read Aloud Faster",
                 "speech speed rate faster quicker tempo", "Ctrl+Alt+."),
    PaletteEntry("READ_SLOWER", "Read Aloud Slower",
                 "speech speed rate slower tempo", "Ctrl+Alt+,"),
    PaletteEntry("SHOW_READ_ALOUD_SETTINGS", "Read-Aloud Voice Settings",
                 "voice accent language male female speed rate pitch volume "
                 "narrator speech tts choose",
                 "Ctrl+Alt+R"),
    PaletteEntry("SHOW_PREFERENCES", "Preferences",
                 "settings options configure autosave spellcheck motion "
                 "animation toast theme", "Ctrl+,"),
    PaletteEntry("SHOW_VERSIONS", "Version History",
                 "snapshots timeline history versions restore backup",
                 "Ctrl+Shift+H"),
    PaletteEntry("VISUAL_DIFF", "Visual Diff",
                 "compare changes earlier saved version snapshot punctuation", ""),
    PaletteEntry("TOGGLE_PAGE_RAIL", "Page Rail",
                 "thumbnails pages navigation strip preview overview",
                 "Ctrl+Shift+P"),
    PaletteEntry("TOGGLE_FOCUS_MODE", "Focus Mode",
                 "distraction free zen writing hide chrome immersive "
                 "minimal fullscreen concentrate",
                 "Ctrl+Shift+D"),
    PaletteEntry("TOGGLE_NONPRINTING_MARKS", "Non-Printing Marks",
                 "formatting marks pilcrow paragraph spaces reveal show hide "
                 "whitespace invisibles page break",
                 "Ctrl+Shift+8"),
    # -- Research --
    PaletteEntry("ASSISTANT_FOCUS", "Focus Research Panel", "assistant papers cite", "Ctrl+Shift+F"),
    PaletteEntry("ASSISTANT_SEARCH", "Run Research Search", "assistant query papers", ""),
    PaletteEntry("ASSISTANT_CLEAR", "Clear Research Panel", "assistant reset results", ""),
    # -- Voice --
    PaletteEntry("TOGGLE_VOICE", "Toggle Voice Input", "dictation speech microphone listen", ""),
    # -- Fonts --
    PaletteEntry("CHECK_LATEX_FONTS", "Check LaTeX Fonts", "computer modern verify", ""),
    PaletteEntry("INSTALL_LATEX_FONTS", "Install LaTeX Fonts", "computer modern setup", ""),
)


def _palette_qss():
    """Palette stylesheet from the active theme's colour roles (rebuilt per call
    so it reflects the theme in force when built / re-themed). Matches the Find
    window: accent text and accent focus ring on the chrome surface, fields and
    borders in the chrome roles. The list rows are painted by the delegate, so
    only the frame, the search field and the grip / close button are styled
    here."""
    return f"""
    QFrame#CommandPalette {{
        background: {STUDIO_RIBBON_BG};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 8px;
    }}
    QLabel {{ color: {STUDIO_ACCENT}; background: transparent; }}
    QLabel#PaletteGrip {{ font-weight: bold; }}
    QLineEdit#PaletteSearch {{
        background: {STUDIO_FIELD_BG};
        color: {STUDIO_ACCENT};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 5px;
        padding: 6px 9px;
        selection-background-color: {STUDIO_ACCENT};
        selection-color: {STUDIO_RIBBON_BG};
    }}
    QLineEdit#PaletteSearch:focus {{ border: 1px solid {STUDIO_ACCENT}; }}
    QListWidget#PaletteList {{
        background: transparent;
        border: none;
        outline: none;
    }}
    QToolButton#PaletteClose {{
        background: transparent;
        color: {STUDIO_ACCENT};
        border: none;
        border-radius: 5px;
        padding: 1px 7px;
        font-size: 14px;
        font-weight: bold;
    }}
    QToolButton#PaletteClose:hover {{ background: {hover_bg(STUDIO_ACCENT)}; }}
    """


class _CommandRowDelegate(QStyledItemDelegate):
    """Paints one palette row: the label on the left, the shortcut hint on the
    right in a dimmer colour, with a clear highlight on the selected row. Colours
    are read from this module's STUDIO_* names at paint time, so a live theme
    switch (which rebinds those names) restyles the rows on the next repaint."""

    _ROW_H = 30
    _PAD_X = 10

    def sizeHint(self, option, index):
        return QSize(option.rect.width(), self._ROW_H)

    def paint(self, painter, option, index):
        painter.save()
        rect = option.rect
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        # Row background: accent fill when selected; on hover, the shared
        # elegant highlight (monolith_qt.ui_highlight) painted with QPainter --
        # a vertical accent fade built from the SAME stops the QSS hover uses
        # (glow_stops), so the hovered row glows in the active theme's colour
        # and can never drift from the ribbon's hover.
        if selected:
            painter.fillRect(rect, QColor(STUDIO_ACCENT))
        elif hovered:
            grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            for pos, (r, g, b, a) in glow_stops(STUDIO_ACCENT,
                                                HOVER_PEAK_ALPHA):
                grad.setColorAt(pos, QColor(r, g, b, a))
            painter.fillRect(rect, grad)

        label = index.data(_ROLE_LABEL) or ""
        shortcut = index.data(_ROLE_SHORTCUT) or ""

        # Text colours flip on the selected (accent-filled) row for contrast.
        label_color = QColor(STUDIO_RIBBON_BG) if selected else QColor(STUDIO_ACCENT)
        hint_color = QColor(STUDIO_RIBBON_BG) if selected else QColor(STUDIO_FAINT)

        text_rect = QRect(rect.left() + self._PAD_X, rect.top(),
                          rect.width() - 2 * self._PAD_X, rect.height())

        # Shortcut hint, right-aligned, measured first so the label can be
        # elided to the remaining width.
        fm = option.fontMetrics
        hint_w = fm.horizontalAdvance(shortcut) if shortcut else 0
        if shortcut:
            painter.setPen(hint_color)
            painter.drawText(text_rect, Qt.AlignRight | Qt.AlignVCenter, shortcut)

        label_rect = QRect(text_rect.left(), text_rect.top(),
                           max(0, text_rect.width() - hint_w - (12 if shortcut else 0)),
                           text_rect.height())
        elided = fm.elidedText(label, Qt.ElideRight, label_rect.width())
        painter.setPen(label_color)
        painter.drawText(label_rect, Qt.AlignLeft | Qt.AlignVCenter, elided)
        painter.restore()


class CommandPalette(DraggableFrameMixin, QFrame):
    """The Ctrl+K launcher: a compact, draggable, themed search window over the
    command registry. Self-contained -- it filters the curated table and
    dispatches the chosen command through the registry, then returns focus to the
    canvas."""

    def __init__(self, scroll_area, registry, page_view=None,
                 status_setter=None, parent=None):
        super().__init__(parent if parent is not None else scroll_area)
        self._legacy_parent = weakref.ref(self.parentWidget()) if self.parentWidget() is not None else None
        self._scroll = scroll_area
        self._registry = registry
        self._pv = page_view
        self._status_setter = status_setter
        self._context_provider = None
        self._context_actions = ()

        # Entries are resolved against the LIVE registry (see
        # _resolve_entries) rather than fixed at construction: several
        # commands (ASSISTANT_*, TOGGLE_VOICE, SHOW_SHORTCUTS,
        # SHOW_PREFERENCES) are registered by their owners AFTER this palette
        # is built, and a construction-time filter silently dropped them. The
        # initial resolve covers headless callers that populate without open().
        self._resolve_entries()
        # The entries currently shown (display order), indexed by list row.
        self._visible = []

        self.setObjectName("CommandPalette")
        self.setStyleSheet(_palette_qss())
        self.setFixedWidth(PALETTE_W_PX)
        self.setFocusPolicy(Qt.NoFocus)
        # The frame is a drag surface, so it shows a single arrow -- not the
        # four-direction move cursor, which would bleed onto the clickable
        # children. Those children (the close button, the results rows) get the
        # pointing hand from the application-wide policy (monolith_qt.cursor_policy).
        self.setCursor(Qt.ArrowCursor)

        # Drag state -- the window is moved by dragging the frame (the title
        # strip or any empty area; the field and list consume their own mouse
        # events, so a drag never begins on them). Once moved, _user_moved stops
        # the auto-positioning, exactly like the Find window.
        self._init_drag_state()
        self._math_escape=QShortcut(QKeySequence("Escape"),self)
        self._math_escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._math_escape.setEnabled(False)
        self._math_escape.activated.connect(self.close_palette)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 8, 12, 12)
        outer.setSpacing(8)

        # -- Title / drag strip --
        strip = QHBoxLayout()
        strip.setSpacing(4)
        self.grip_label = QLabel("\u2630  Command Palette", self)
        self.grip_label.setObjectName("PaletteGrip")
        self.close_btn = QToolButton(self)
        self.close_btn.setObjectName("PaletteClose")
        self.close_btn.setText("\u2715")
        self.close_btn.setToolTip("Close (Esc)")
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.clicked.connect(lambda:self.close_palette())
        strip.addWidget(self.grip_label)
        strip.addStretch(1)
        strip.addWidget(self.close_btn)
        outer.addLayout(strip)

        # -- Search field --
        self.search = QLineEdit(self)
        self.search.setObjectName("PaletteSearch")
        self.search.setPlaceholderText("Type a command\u2026")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._on_text_changed)
        self.search.installEventFilter(self)
        outer.addWidget(self.search)

        # -- Results list --
        self.list = QListWidget(self)
        self.list.setObjectName("PaletteList")
        self.list.setFocusPolicy(Qt.NoFocus)        # driven from the search field
        self.list.setUniformItemSizes(True)
        self.list.setMouseTracking(True)            # hover highlight
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.list.setItemDelegate(_CommandRowDelegate(self.list))
        self.list.itemClicked.connect(self._on_item_clicked)
        outer.addWidget(self.list)
        self.math_status=QLabel(self)
        self.math_status.setWordWrap(True)
        self.math_status.setAccessibleName("Math command status")
        self.math_status.hide()
        outer.addWidget(self.math_status)

        # Re-place the floating palette whenever the canvas (scroll area)
        # resizes, so the top-right anchor holds -- the same mechanism the Find
        # window uses, owned here so the palette stays self-contained.
        if self._scroll is not None:
            self._scroll.installEventFilter(self)

        # Click-away dismissal (Christian's request, 2026-09-06): the action
        # is close_palette(), not a raw self.hide() -- close_palette() also
        # returns focus to the canvas; skipping that would leave the palette
        # hidden but focus stranded on a click-away close.
        attach_click_away_hide(self, self._dismiss_click_away)

        self.hide()

    def set_context_provider(self, provider):
        self._context_provider=weakref.ref(provider) if provider is not None else None
        self._legacy_grip=self.grip_label.text()
        self._legacy_placeholder=self.search.placeholderText()

    def context_provider(self):
        return self._context_provider() if self._context_provider is not None else None

    def set_math_status(self, text):
        provider=self.context_provider()
        visible=provider is not None and provider.contextual()
        self.math_status.setText(text)
        self.math_status.setVisible(visible and bool(text))

    def _dismiss_click_away(self):
        provider=self.context_provider()
        self.close_palette(restore_focus=not (provider is not None and provider.contextual()))

    # -- public surface --------------------------------------------------

    def open(self):
        """Show the palette at its position (top-right of the canvas, or wherever
        the user last dragged it), reset to the full list, and focus the search
        field. Called by the Ctrl+K shortcut. Entries are re-resolved from the
        live registry on every open, so commands registered after this palette
        was constructed (ASSISTANT_*, TOGGLE_VOICE, SHOW_SHORTCUTS,
        SHOW_PREFERENCES) always appear."""
        provider=self.context_provider()
        actions=provider.prepare_palette() if provider is not None else None
        if actions is False:
            return
        # QScrollArea exposes its viewport and scroll bars to accessibility,
        # not arbitrary direct overlay children. Contextual math surfaces live
        # beside the canvas in that viewport; the global palette keeps its parent.
        if provider is not None:
            target=(self._scroll.viewport() if actions and self._scroll is not None
                    else self._legacy_parent() if self._legacy_parent is not None else None)
            if target is not self.parentWidget():
                self.setParent(target)
        self._context_actions=tuple(actions or ())
        self._math_escape.setEnabled(bool(actions))
        self.math_status.hide()
        if provider is not None:
            self.grip_label.setText("Math Suggestions" if actions else self._legacy_grip)
            self.search.setPlaceholderText("Search math commands…" if actions else self._legacy_placeholder)
            self.search.setAccessibleName("Search math commands" if actions else "Search commands")
            self.list.setAccessibleName("Math suggestions" if actions else "Commands")
            self.close_btn.setAccessibleName("Close math suggestions" if actions else "Close command palette")
            self.close_btn.setFocusPolicy(Qt.StrongFocus if actions else Qt.NoFocus)
            self.search.setAccessibleDescription("Use Up and Down to choose, Enter to apply, and Escape to cancel." if actions else "")
        self._resolve_entries()
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self._populate("")
        self.show()
        self.raise_()
        self._reposition()
        self.search.setFocus(Qt.ShortcutFocusReason)
        if provider is not None:
            provider.palette_ready()

    def close_palette(self,restore_focus=True):
        """Preserve the legacy return route; contextual owners validate theirs."""
        provider=self.context_provider()
        if provider is not None and provider.contextual():
            provider.dismiss(restore_focus, hide=self.hide)
            return
        self.hide()
        if restore_focus and self._pv is not None:
            try:
                self._pv.setFocus()
            except Exception:
                pass

    def focusNextPrevChild(self, forward):
        provider=self.context_provider()
        if provider is not None and provider.contextual():
            return cycle_tab_focus(self,forward) or super().focusNextPrevChild(forward)
        return super().focusNextPrevChild(forward)

    def apply_theme(self):
        """Live theme switch: rebuild the stylesheet from the freshly rebound
        colour names and repaint (the rows repaint through the delegate). Same
        construction path, so a live switch matches a relaunch."""
        self.setStyleSheet(_palette_qss())
        self.list.viewport().update()
        self.update()

    def was_moved_by_user(self):
        return self._user_moved

    # -- list population / filtering -------------------------------------

    def _resolve_entries(self):
        """Rebuild the action list from the CURRENT registry contents: keep
        only curated entries whose command exists right now (so a renamed or
        removed command silently drops out instead of dispatching into
        nothing, and a late-registered one appears), in the table's curated
        order. Each kept entry's shortcut hint is resolved against the
        bindings registry (monolith_qt.keybindings, the single source of truth
        the window builds its QShortcuts from), so a rebound key updates the
        hint here automatically; the table's own hint remains only as the
        fallback for commands the bindings registry does not bind."""
        try:
            known = (set(self._registry.names())
                     if self._registry is not None else set())
        except Exception:
            known = set()
        self._entries = [
            e._replace(shortcut=(shortcut_for_command(e.name) or e.shortcut))
            for e in PALETTE_COMMANDS if e.name in known
        ]
        if self._context_actions:
            old_math={e.command_id for e in MATH_TEMPLATES.entries}
            self._entries=[PaletteEntry(a.id,a.label,a.keywords,"") for a in self._context_actions]+[
                e for e in self._entries if e.name not in old_math]


    def _populate(self, query):
        """Fill the list with entries matching ``query`` (best match first), or
        the full curated list when the query is empty. Selects the first row."""
        if query:
            provider=self.context_provider()
            matches=(provider.rank(query,self._entries)
                     if provider is not None and provider.contextual()
                     else fuzzy.rank(query,self._entries,key=self._entry_haystack))
        else:
            matches = list(self._entries)
        self._visible = matches
        self.list.clear()
        for entry in matches:
            item = QListWidgetItem(entry.label)
            item.setData(_ROLE_NAME, entry.name)
            item.setData(_ROLE_LABEL, entry.label)
            item.setData(_ROLE_SHORTCUT, entry.shortcut)
            self.list.addItem(item)
        if matches:
            self.list.setCurrentRow(0)
        self._resize_list()

    @staticmethod
    def _entry_haystack(entry):
        """The text the fuzzy matcher scores an entry against: its label plus its
        keyword synonyms, so 'derivative' finds 'Insert Differential'."""
        if entry.keywords:
            return entry.label + " " + entry.keywords
        return entry.label

    def _resize_list(self):
        """Size the list to its contents up to the visible-row cap, so a short
        result set makes a short window and a long one scrolls."""
        rows = self.list.count()
        if rows <= 0:
            self.list.setFixedHeight(0)
            return
        row_h = self.list.sizeHintForRow(0)
        if row_h <= 0:
            row_h = _CommandRowDelegate._ROW_H
        visible = min(rows, _MAX_VISIBLE_ROWS)
        self.list.setFixedHeight(visible * row_h + 4)

    def _move_selection(self, delta):
        n = self.list.count()
        if n == 0:
            return
        row = (self.list.currentRow() + delta) % n
        self.list.setCurrentRow(row)

    def _commit_current(self):
        """Run the highlighted command: close first (so focus and any dialog the
        command opens behave cleanly), then dispatch through the registry."""
        row = self.list.currentRow()
        if row < 0 or row >= len(self._visible):
            return
        entry = self._visible[row]
        provider=self.context_provider()
        if provider is not None and provider.owns_action(entry.name):
            provider.activate_action(entry.name,self.hide)
            return
        self.close_palette()
        if self._registry is not None:
            try:
                self._registry.dispatch(entry.name)
            except Exception:
                self._status(f"{entry.label}: failed")

    # -- events ----------------------------------------------------------

    def _on_text_changed(self, text):
        self._populate(text)

    def _on_item_clicked(self, item):
        # A click selects the row; commit it.
        row = self.list.row(item)
        if row >= 0:
            self.list.setCurrentRow(row)
            self._commit_current()

    def eventFilter(self, obj, event):
        # Reposition when the canvas resizes (parallels the Find window).
        if obj is self._scroll and event.type() in (QEvent.Resize, QEvent.Show):
            self._reposition()
            return False
        # Route navigation keys from the search field into the list, so the user
        # types and steers from one place. Everything else (text editing) flows
        # to the field normally.
        if obj is self.search and event.type() == QEvent.KeyPress:
            key = event.key()
            if key == Qt.Key_Escape:
                self.close_palette()
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                self._commit_current()
                return True
            if key == Qt.Key_Down:
                self._move_selection(+1)
                return True
            if key == Qt.Key_Up:
                self._move_selection(-1)
                return True
            if key == Qt.Key_PageDown:
                self._move_selection(+_MAX_VISIBLE_ROWS)
                return True
            if key == Qt.Key_PageUp:
                self._move_selection(-_MAX_VISIBLE_ROWS)
                return True
        return super().eventFilter(obj, event)

    # -- dragging --------------------------------------------------------

    # -- placement -------------------------------------------------------

    def reposition(self):
        """Public hook so the window can re-place the palette when the canvas
        resizes (parallels the Find window)."""
        self._reposition()

    def _reposition(self):
        # Respect a user-dragged position: once moved, stop auto-positioning so
        # it stays where the user put it (same rule as the Find window).
        provider=self.context_provider()
        anchor=self.parentWidget() if provider is not None and provider.contextual() else self._scroll
        park_top_right(self, anchor,
                       _RIGHT_MARGIN_PX, _TOP_MARGIN_PX, _EDGE_MARGIN_PX)

    def _status(self, msg):
        if self._status_setter is not None:
            try:
                self._status_setter(msg)
            except Exception:
                pass
