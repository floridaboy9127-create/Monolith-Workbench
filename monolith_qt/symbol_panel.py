"""
monolith_qt.symbol_panel — the floating Symbol panel (Qt port of
ui_ribbon.SymbolPanel).

A non-modal tool window opened by the SYM command. Header is the title plus a
panel-local italic-preview toggle (the italic "I" button) that slants the
preview grid only — it never affects inserted glyphs or document content. There
is no size dropdown: inserted symbols inherit the document's current pen scale
and weight, exactly like typed characters. The grid shows six glyphs per row
across the twelve symbol categories, in a 260×420 scroll viewport.

Clicking a glyph inserts one character at the caret by dispatching INSERT_CHAR
through the registry, honoring the on-canvas backtick/tilde super-subscript hold
(read from the page view's signed modifier level) by applying that level for the
single inserted glyph and then restoring it — the same behavior as the keyboard
path. Pen scale and weight are never overridden. Focus returns to the page after
each insert so typing continues.
"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton,
    QScrollArea, QSizePolicy,
)

from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
)
from monolith_qt.focus_policy import disable_chrome_focus
from monolith_qt.ui_highlight import hover_bg, checked_bg
from monolith_qt.dialog_keys import attach_click_away_close
from monolith_qt.chrome_kit import ThemedTitleBar

# The categorised symbol vocabulary now lives in core as the single source of
# truth (monolith_core.symbols), shared with the canvas right-click "Insert
# Symbol" submenu so the two can never drift.
from monolith_core.symbols import CATEGORIES

# Studio palette tokens, imported from the core single source of truth
# (monolith_core.models, now theme-driven) so this panel follows the active
# theme. Imported from the models submodule directly, as the other Qt views do;
# the Charcoal values are identical so nothing changes on screen.
from monolith_core.models import (
    STUDIO_SIDEBAR_BG,
    STUDIO_SIDEBAR_ARROW,
    STUDIO_SIDEBAR_BUTTON_BG,
    STUDIO_SIDEBAR_BUTTON_FG,
    STUDIO_SIDEBAR_BUTTON_HOT,
    STUDIO_ACCENT,
)


GLYPHS_PER_ROW = 6
SCROLL_CANVAS_W_PX = 260
SCROLL_CANVAS_H_PX = 420
GLYPH_POINT_SIZE = 13          # the per-button glyph font size (source: 13)
_GLYPH_BTN_W = 36
_GLYPH_BTN_H = 32


def _panel_qss():
    """Built from current colour globals; rebuilt per call so a live theme
    switch (which rebinds those globals) yields fresh QSS on the next open."""
    return (
    f"QWidget#SymbolRoot {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
    f"QWidget#SymbolHeader {{ background: {STUDIO_SIDEBAR_BG}; }}"
    f"QWidget#SymbolFooter {{ background: {STUDIO_SIDEBAR_BG}; }}"
    f"QScrollArea {{ background: {STUDIO_SIDEBAR_BG}; border: 0; }}"
    f"QWidget#SymbolInner {{ background: {STUDIO_SIDEBAR_BG}; }}"
    f"QLabel#SymbolTitle {{ color: {STUDIO_SIDEBAR_ARROW};"
    f" background: {STUDIO_SIDEBAR_BG}; }}"
    f"QLabel#SymbolHint {{ color: {STUDIO_SIDEBAR_ARROW};"
    f" background: {STUDIO_SIDEBAR_BG}; }}"
    f"QLabel#CategoryHead {{ background: {STUDIO_RIBBON_BG};"
    f" color: {STUDIO_RIBBON_FG}; padding: 3px 8px; }}"
    f"QPushButton#GlyphBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
    f" color: {STUDIO_SIDEBAR_BUTTON_FG}; border: 0; }}"
    # Hover is the shared elegant highlight (monolith_qt.ui_highlight): the
    # soft accent fade the ribbon and menus use, from the CURRENT accent so it
    # honours the active theme -- instead of the old white-text-only flash.
    # The crisp-white text flip is kept on top of the glow.
    f"QPushButton#GlyphBtn:hover {{ background: {hover_bg(STUDIO_ACCENT)};"
    f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
    f"QPushButton#SymbolClose {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
    f" color: {STUDIO_ACCENT}; border: 0; padding: 4px 12px; }}"
    f"QPushButton#SymbolClose:hover {{ background: {hover_bg(STUDIO_ACCENT)};"
    f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
    f"QPushButton#ItalicToggle {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
    f" color: {STUDIO_ACCENT}; border: 0; padding: 2px 8px; }}"
)


class SymbolPanel(QWidget):
    """Floating, non-modal Symbol panel. One instance is alive at a time
    (the window's panel opener enforces single-floater discipline)."""

    def __init__(self, registry, document, page_view, status_setter=None,
                 anchor_window=None):
        # Qt.Tool: a floating utility window that stays above its parent
        # without stealing application focus.
        super().__init__(anchor_window, Qt.Tool)
        # QA-M6 (2026-09-06 audit, confirmed on native Windows): the comment
        # above states this window's intended behavior, but Qt.Tool alone
        # only avoids stealing activation on an ordinary show() -- it does
        # nothing against an EXPLICIT activateWindow() call, which forces
        # activation regardless of window type. This panel never needs real
        # keyboard input itself (every insert is a mouse click; the palette
        # never has a text field), so it should never become the OS-active
        # window at all. WA_ShowWithoutActivating enforces that directly;
        # refresh() below no longer calls activateWindow(), so nothing here
        # fights it.
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._reg = registry
        self._doc = document
        self._pv = page_view
        self._status = status_setter or (lambda m: None)
        self._anchor = anchor_window

        self._italic = False
        self._glyph_buttons = []   # the glyph QPushButtons, for italic re-skin

        self.setObjectName("SymbolRoot")
        self.setWindowTitle("Symbol")
        # Frameless with our themed title bar so the close button honours the
        # active theme, matching the Find & Replace and Theme windows. Content is
        # a fixed-size scroll canvas, so no resizer is needed. Close via close()
        # (a QWidget has no reject()), identical to the panel's own close button.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setStyleSheet(_panel_qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)
        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.close)
        root.insertWidget(0, self._title_bar)

        root.addWidget(self._build_header())
        root.addWidget(self._build_grid(), 1)
        root.addWidget(self._build_footer())

        # The palette inserts on a click and then returns focus to the page; its
        # glyph buttons, italic toggle and close button must not take the
        # keyboard themselves, so a click drops the symbol and leaves typing live
        # on the canvas. The italic toggle only restyles these same buttons (it
        # never recreates them), so this one sweep stays complete.
        disable_chrome_focus(self)

        self._position_against_anchor()
        # Pressing outside the palette closes it, like every other window; a
        # click on a glyph is inside the panel, so inserting a symbol never
        # closes it -- only an outside press does. Action is close() (a QWidget
        # has no reject()), identical to the panel's own close button.
        attach_click_away_close(self)

    # -- construction --------------------------------------------------

    def _build_header(self):
        header = QWidget()
        header.setObjectName("SymbolHeader")
        lay = QHBoxLayout(header)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        title = QLabel("Insert Symbol")
        title.setObjectName("SymbolTitle")
        title.setFont(QFont("Helvetica", 11, QFont.Bold))
        lay.addWidget(title)

        lay.addStretch(1)

        hint = QLabel("Italic preview:")
        hint.setObjectName("SymbolHint")
        hint.setFont(QFont("Helvetica", 9))
        lay.addWidget(hint)

        self._italic_btn = QPushButton("I")
        self._italic_btn.setObjectName("ItalicToggle")
        self._italic_btn.setCursor(Qt.PointingHandCursor)
        ital_font = QFont("Helvetica", 11, QFont.Bold)
        ital_font.setItalic(True)
        self._italic_btn.setFont(ital_font)
        self._italic_btn.clicked.connect(self._toggle_italic)
        lay.addWidget(self._italic_btn)

        return header

    def _build_grid(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setFixedWidth(SCROLL_CANVAS_W_PX)
        scroll.setFixedHeight(SCROLL_CANVAS_H_PX)

        inner = QWidget()
        inner.setObjectName("SymbolInner")
        col = QVBoxLayout(inner)
        col.setContentsMargins(4, 0, 4, 6)
        col.setSpacing(2)

        for cat_name, glyph_tuple in CATEGORIES:
            head = QLabel(cat_name)
            head.setObjectName("CategoryHead")
            head.setFont(QFont("Helvetica", 10, QFont.Bold))
            head.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            col.addWidget(head)

            grid_holder = QWidget()
            grid_holder.setObjectName("SymbolInner")
            grid = QGridLayout(grid_holder)
            grid.setContentsMargins(0, 0, 0, 4)
            grid.setSpacing(2)
            grid.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            for i, sym in enumerate(glyph_tuple):
                r, c = divmod(i, GLYPHS_PER_ROW)
                btn = QPushButton(sym)
                btn.setObjectName("GlyphBtn")
                btn.setCursor(Qt.PointingHandCursor)
                btn.setFixedSize(_GLYPH_BTN_W, _GLYPH_BTN_H)
                btn.setFont(self._glyph_font())
                btn.clicked.connect(
                    lambda _checked=False, s=sym: self._inject(s))
                grid.addWidget(btn, r, c)
                self._glyph_buttons.append(btn)
            col.addWidget(grid_holder)

        col.addStretch(1)
        scroll.setWidget(inner)
        return scroll

    def _build_footer(self):
        footer = QWidget()
        footer.setObjectName("SymbolFooter")
        lay = QHBoxLayout(footer)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("SymbolClose")
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.setFont(QFont("Helvetica", 10, QFont.Bold))
        close_btn.clicked.connect(self.close)
        lay.addWidget(close_btn)
        return footer

    def _glyph_font(self):
        f = QFont("Helvetica", GLYPH_POINT_SIZE, QFont.Bold)
        f.setItalic(self._italic)
        return f

    def _position_against_anchor(self):
        # Land the panel inside the right edge of the anchor window, mirroring
        # the source's right-gutter placement, with a 12px inset and a small
        # drop below the top.
        if self._anchor is None:
            return
        try:
            geo = self._anchor.frameGeometry()
            est_w = SCROLL_CANVAS_W_PX + 60
            x = geo.x() + geo.width() - est_w - 12
            y = geo.y() + 80
            if x < geo.x():
                x = geo.x()
            self.move(x, y)
        except Exception:
            pass

    # -- behavior ------------------------------------------------------

    def _toggle_italic(self):
        # Pure local preview: re-skin every glyph button; never touches the
        # document or inserted glyphs.
        self._italic = not self._italic
        font = self._glyph_font()
        for btn in self._glyph_buttons:
            btn.setFont(font)
        if self._italic:
            # Active state is the shared checked accent fade with an accent
            # ring (monolith_qt.ui_highlight) -- the same "on" language as the
            # ribbon's checked scale key -- honouring the active theme instead
            # of the old inverted white slab. Built from the CURRENT accent so
            # a live theme switch recolours it on the next toggle; padding
            # shrinks 1px each side to absorb the ring so the button's
            # footprint is unchanged.
            self._italic_btn.setStyleSheet(
                f"QPushButton#ItalicToggle {{ background: "
                f"{checked_bg(STUDIO_ACCENT)}; color: {STUDIO_ACCENT};"
                f" border: 1px solid {STUDIO_ACCENT}; padding: 1px 7px; }}")
        else:
            self._italic_btn.setStyleSheet("")

    def _inject(self, symbol_char):
        # Insert one glyph at the caret using the document's live pen scale and
        # weight (never overridden here). Honor the on-canvas backtick/tilde
        # hold by reading the page view's signed modifier level: positive =>
        # superscript, negative => subscript. Apply the level for this glyph
        # only, then restore — matching the keyboard hold semantics.
        doc = self._doc
        # If a math slot is being edited, the symbol belongs INSIDE that slot
        # (numerator / denominator / etc.), exactly like a typed character; the
        # slot manages its own super/subscript, so the top-level modifier dance
        # below does not apply. Route through the page view's slot-aware path and
        # stop here when it handled it.
        if self._pv is not None:
            try:
                routed = self._pv.insert_symbol_into_active_slot(symbol_char)
            except Exception:
                routed = False
            if routed:
                self._pv.setFocus()
                self._status(f"SYM: inserted {symbol_char!r}")
                return
        try:
            mod_level = int(getattr(self._pv, "_modifier_level", 0))
        except Exception:
            mod_level = 0
        if mod_level > 0:
            temp_super, temp_sub = mod_level, 0
        elif mod_level < 0:
            temp_super, temp_sub = 0, -mod_level
        else:
            temp_super, temp_sub = 0, 0

        saved_super = getattr(doc, "pen_superscript_level", 0)
        saved_sub = getattr(doc, "pen_subscript_level", 0)
        try:
            doc.pen_superscript_level = temp_super
            doc.pen_subscript_level = temp_sub
            if self._reg is not None:
                self._reg.dispatch("INSERT_CHAR", char=symbol_char)
        finally:
            doc.pen_superscript_level = saved_super
            doc.pen_subscript_level = saved_sub

        if self._pv is not None:
            self._pv.setFocus()
        self._status(f"SYM: inserted {symbol_char!r}")

    def apply_theme(self):
        """Live-theme hook. This floater is kept alive (hidden) between opens
        rather than rebuilt, so a live switch must re-apply the sheet here.
        _panel_qss() is rebuilt from the freshly rebound colour globals, so the
        accent-bearing controls (Close, italic toggle) track the theme on
        command instead of only after the next open."""
        self.setStyleSheet(_panel_qss())
        self._title_bar.apply_theme()

    def refresh(self):
        # No live state to recompute; bring the panel forward when re-opened.
        # No activateWindow() here (QA-M6): this panel is
        # WA_ShowWithoutActivating, and calling it explicitly would force
        # activation anyway, undoing that attribute.
        self.raise_()
