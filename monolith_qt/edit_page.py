"""
monolith_qt.edit_page — the Edit Page tab panel (Qt port of the original
ui_ribbon.Ribbon._build_format_panel), built for Phase 9a.

The Edit Page controls are laid out in two rows:
  row 1  LaTeX Font | Bold | Italic | Color | Format Painter
  row 2  Full Page | Zoom | Page Setup ▾
(the shared Size control sits beneath every tab, owned by the ribbon)

- The LaTeX Font button opens the shared LaTeX-fonts picker; family, Bold,
  Italic, and Color apply to the exact active selection, or to the typing pen
  when nothing is selected (SET_PEN_FAMILY, SET_PEN_BOLD, SET_PEN_ITALIC,
  SET_PEN_COLOR). There is no
  system-font dropdown: this engine offers only the curated LaTeX faces
  pdflatex can render.
- Full Page toggles TOGGLE_LAYOUT_MODE; Zoom opens a presets menu -- Fit Page,
  Fit Width, and a percentage ladder, dispatching ZOOM_FIT_PAGE / ZOOM_FIT_WIDTH
  / SET_ZOOM_PRESET (Phase 11).
- Page Setup ▾ opens a popup with Page Size (SET_PAGE_SIZE), the four spacing
  fields (SET_SPACING) plus Reset (RESET_SPACING) -- each combobox opening on
  the document's nearest current value -- and, beneath them, a Page Borders row
  and a Line Breaks row that open their pickers. Page Border and Line Break are
  thus reached from inside Page Setup rather than as standalone buttons.
- The Page Border picker is a 10-style grid with a thickness control; clicking a
  style sets it (SET_PAGE_BORDER), clicking the active style again clears it
  (two-state toggle), matching the source.
- The Line Break picker reuses the Phase-7d math_dialogs.open_line_break_dialog.

Source fidelity notes: there is no Align button here (Ctrl+E remains
keyboard-only in the source).  The LaTeX Font button now lives here, moved off
the Home tab to sit where the (removed) system-font dropdown was; spacing is
folded into Page Setup, exactly as the source organizes it.
The shared option tables and the colour-grid palette are reused from
format_bar.py / the studio palette so there is one source of truth.
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QGridLayout, QLabel, QPushButton,
    QComboBox, QColorDialog, QDialog, QCheckBox, QMenu,
)

from monolith_core.models import (
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_FAINT, STUDIO_FIELD_BG, STUDIO_ACCENT,
    PAGE_SIZE_DISPLAY, DEFAULT_PAGE_SIZE, CUSTOM_PAGE_SIZE,
    SCALE_POINTS_PT,
    normalise_page_border_color,
)
from monolith_core.zoom_presets import PRESET_PERCENTS, nearest_percent

from monolith_qt.focus_policy import disable_chrome_focus
from monolith_qt.menu_scroll import add_scrollable_menu_items
from monolith_qt.dialog_keys import exec_nonmodal_dismissable
from monolith_qt.format_bar import (
    LINE_HEIGHT_OPTIONS, PARAGRAPH_GAP_OPTIONS,
    SIDE_MARGIN_OPTIONS, VERT_MARGIN_OPTIONS, open_latex_fonts_dialog, _bar_qss,
    # The nearest-preset helper moved to format_bar (WP-10.3) so it sits beside
    # the option tables above and the Style Guide picker can share it without
    # importing this module -- which would have coupled a spacing dialog to the
    # whole math-render stack this module pulls in.
    nearest_option_label,
)
from monolith_qt.math_dialogs import open_line_break_dialog
from monolith_qt.spinbox_stepper import make_double_stepper as _make_dim_stepper_double
from monolith_qt.page_borders import (
    PAGE_BORDER_STYLES, PAGE_BORDER_CATEGORIES, PAGE_BORDER_ENGINE_STYLES,
    _page_border_fill)
from monolith_core.text_styles import (
    UNDERLINE_STYLES as _UNDERLINE_STYLES,
    BOX_STYLES as _BOX_STYLES,
    BULLET_STYLES as _BULLET_STYLES,
)
from monolith_qt.chrome_kit import vline_separator, restyle_separators, wear_themed_titlebar

# Colour-picker base palette — the eight standard columns, verbatim from
# ui_ribbon._COLOR_PICKER_BASE_COLORS. The white base cell resets to default.
_COLOR_BASE = (
    "#FFFFFF", "#000000", "#3B6FCF", "#D04848",
    "#F2C94C", "#3FB8AF", "#7B7B7B", "#9B59B6",
)


def _hex_to_rgb(s):
    s = s.lstrip("#")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def _rgb_to_hex(rgb):
    return "#{:02X}{:02X}{:02X}".format(
        max(0, min(255, int(rgb[0]))),
        max(0, min(255, int(rgb[1]))),
        max(0, min(255, int(rgb[2]))))


def _blend(c1, c2, t):
    r1, g1, b1 = _hex_to_rgb(c1)
    r2, g2, b2 = _hex_to_rgb(c2)
    return _rgb_to_hex((r1 + (r2 - r1) * t,
                        g1 + (g2 - g1) * t,
                        b1 + (b2 - b1) * t))


def _build_color_grid():
    """The 8x5 colour grid: row 0 pure, rows 1-2 tints toward white (0.6,
    0.3), rows 3-4 shades toward black (0.3, 0.6). Column 0 (white) stays
    white in tint rows and greys in shade rows — verbatim from the source."""
    rows = [list(_COLOR_BASE)]
    for t in (0.6, 0.3):
        row = []
        for i, base in enumerate(_COLOR_BASE):
            row.append(base if i == 0 else _blend(base, "#FFFFFF", t))
        rows.append(row)
    for t in (0.3, 0.6):
        row = []
        for i, base in enumerate(_COLOR_BASE):
            if i == 0:
                row.append(_blend("#FFFFFF", "#000000", t))
            else:
                row.append(_blend(base, "#000000", t))
        rows.append(row)
    return rows


def _uniform_selection_value(doc, attr):
    """Return ``(True, value)`` for a uniform active text selection.

    Structural breaks are ignored. ``(False, None)`` means no usable uniform
    selection (inactive, on another page, empty, or mixed), so the caller should
    reflect the typing pen instead.
    """
    selection = getattr(doc, "selection", None)
    if (selection is None or not getattr(selection, "active", False)
            or getattr(selection, "page_idx", None) != doc.active_idx):
        return False, None
    lo, hi = selection.normalized()
    values = []
    for glyph in doc.glyphs[lo:hi]:
        try:
            if glyph.is_newline() or glyph.is_page_break():
                continue
        except AttributeError:
            continue
        values.append(getattr(glyph, attr, None))
    if not values or any(value != values[0] for value in values[1:]):
        return False, None
    return True, values[0]


class _FormatPainterButton(QPushButton):
    """The Format Painter button (Phase 10). A single click arms a one-shot
    brush (or disarms when already armed); a double click arms the brush in
    locked mode for repeated selections.

    The button is checkable so it can show an armed style, but it does NOT
    auto-toggle on click -- ``nextCheckState`` is a no-op, and the checked state
    is driven authoritatively by the controller's armed state (via
    ``EditPagePanel.set_format_painter_checked``), so the button can never
    disagree with the actual brush. Single vs. double click is disambiguated
    without latency: the first click emits ``singleActivated`` immediately, and
    a following double click emits ``doubleActivated`` while suppressing the
    trailing release so the double-click does not also fire a single."""

    singleActivated = Signal()
    doubleActivated = Signal()

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setCheckable(True)
        self._suppress_release = False

    def nextCheckState(self):
        # Checked state is owned by the controller, not toggled by the click.
        pass

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if event.button() == Qt.LeftButton:
            if self._suppress_release:
                self._suppress_release = False
                return
            self.singleActivated.emit()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            # The second press of a double click: upgrade to locked mode and
            # suppress the release that follows so it does not fire a single.
            self._suppress_release = True
            self.doubleActivated.emit()
        else:
            super().mouseDoubleClickEvent(event)


class EditPagePanel(QWidget):
    """The Edit Page tab. `notify_sync`, if given, is called after any
    pen-changing dispatch so the ribbon can refresh its scale strip too."""

    def __init__(self, registry, document, page_view, status_setter=None,
                 notify_sync=None, parent=None):
        super().__init__(parent)
        self._reg = registry
        self._doc = document
        self._pv = page_view
        self._status = status_setter or (lambda m: None)
        self._notify_sync = notify_sync
        # Tracked separators for live theme restyle (inline colour the cascading
        # panel stylesheet does not reach).
        self._seps = []

        # The panel is a QWidget SUBCLASS, which -- unlike a plain QWidget --
        # does not paint a stylesheet `background` on itself unless told to.
        # Without this the panel stayed transparent and the deeper app
        # background (charcoal-deep #1A1A1C) showed through behind the buttons as
        # a dark strip across the tab. WA_StyledBackground makes the panel honour
        # the `background` _BAR_QSS already declares (#2A2A2D), so the strip is
        # filled with the same charcoal the plain Home/Insert panels paint -- no
        # new colour and no extra widget, just the existing style taking effect.
        self.setAttribute(Qt.WA_StyledBackground, True)
        # Match the rest of the app's buttons: give each Edit Page button its
        # own BLACK (#000000) outline -- the same look as the Home/Insert
        # RibbonAction buttons -- instead of the faint STUDIO_FAINT outline _BAR_QSS
        # gives them. Borderless-looking buttons on the panel's charcoal read as
        # one solid dark band running the width of the tab; a crisp black outline
        # separates them into individual buttons and dissolves that band. The
        # override is appended to THIS panel's stylesheet only, so the shared
        # _BAR_QSS -- also used by the popup dialogs -- is left
        # untouched. It restates only `border`, so background / radius / padding
        # from _BAR_QSS remain, and the more-specific :checked white ring still
        # wins (Bold's active state is unchanged).
        self.setStyleSheet(
            _bar_qss()
            + "QPushButton { border: 1px solid #000000; }"
        )
        # Two rows above the shared Size strip, matching the ribbon's other tabs:
        #   row 1  LaTeX Font | Bold | Italic | Color | Format Painter
        #   row 2  Full Page | Zoom | Page Setup
        # An outer QVBoxLayout stacks the rows; each row is a QHBoxLayout whose
        # buttons keep the same inter-button _sep() dividers, wiring and styling
        # they had as one strip -- only the wrap into two rows is new.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 4, 8, 4)
        outer.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(6)

        # --- LaTeX Font ---
        # The font control on this bar is the LaTeX-fonts picker, moved here from
        # the Home tab.  A strict LaTeX-fidelity engine offers only the curated
        # faces pdflatex can render, so there is no system-font dropdown: the
        # canvas can no longer promise a font the PDF cannot keep.  The button
        # opens the same shared picker (reuse, not a second implementation).
        self._latex_font_btn = QPushButton("LaTeX Font")
        self._latex_font_btn.clicked.connect(self._on_latex_font)
        row1.addWidget(self._latex_font_btn)

        row1.addWidget(self._sep())

        # --- Bold ---
        self._bold_btn = QPushButton("Bold")
        self._bold_btn.setCheckable(True)
        self._bold_btn.clicked.connect(
            lambda: self._dispatch("SET_PEN_BOLD"))
        row1.addWidget(self._bold_btn)

        row1.addWidget(self._sep())

        # --- Italic ---
        self._italic_btn = QPushButton("Italic")
        self._italic_btn.setCheckable(True)
        self._italic_btn.clicked.connect(
            lambda: self._dispatch("SET_PEN_ITALIC"))
        row1.addWidget(self._italic_btn)

        row1.addWidget(self._sep())

        # --- Color ---
        # No "Color:" label here: the button is itself labelled "Color", so a
        # second label is redundant (unlike Font, whose label names its
        # otherwise-unlabelled dropdown).
        self._color_btn = QPushButton("Color")
        self._color_btn.clicked.connect(self._open_color_popup)
        row1.addWidget(self._color_btn)

        row1.addWidget(self._sep())

        # --- Format Painter (Phase 10) ---
        # A single click arms a one-shot brush that paints the copied formatting
        # onto the next text selection; a double click arms it in locked mode for
        # repeated selections. The checked (armed) state is driven by the
        # controller through set_format_painter_checked, not by the click itself,
        # so the button always reflects the real brush state.
        self._painter_btn = _FormatPainterButton("Format Painter")
        self._painter_btn.singleActivated.connect(
            lambda: self._dispatch("TOGGLE_FORMAT_PAINTER"))
        self._painter_btn.doubleActivated.connect(
            lambda: self._dispatch("TOGGLE_FORMAT_PAINTER", locked=True))
        row1.addWidget(self._painter_btn)

        row1.addStretch(1)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(6)

        # --- Full Page ---
        self._full_page_btn = QPushButton("Full Page")
        self._full_page_btn.setCheckable(True)
        self._full_page_btn.setToolTip(
            "Type across the full page width instead of inside the margins")
        self._full_page_btn.clicked.connect(
            lambda: self._dispatch("TOGGLE_LAYOUT_MODE"))
        row2.addWidget(self._full_page_btn)

        row2.addWidget(self._sep())

        # --- Zoom ---
        # --- Zoom presets (Phase 11) ---
        # A dropdown of fixed zoom levels plus Fit Page / Fit Width, mirroring the
        # ribbon's size menu. The current zoom's nearest preset is highlighted.
        self._zoom_btn = QPushButton("Zoom  \u25be")
        self._zoom_btn.clicked.connect(self._open_zoom_menu)
        row2.addWidget(self._zoom_btn)

        row2.addWidget(self._sep())

        # --- Page Setup popup ---
        # Page Border and Line Break are no longer standalone buttons here: both
        # are reached from rows inside the Page Setup dialog. Their picker
        # methods (_open_page_border_popup / _open_line_break_popup) are
        # unchanged and still used -- Page Setup now launches them.
        b_setup = QPushButton("Page Setup  \u25be")
        b_setup.clicked.connect(self._open_page_setup_popup)
        row2.addWidget(b_setup)

        row2.addStretch(1)
        outer.addLayout(row2)

        self.sync_from_document()

        # Mouse-driven chrome: the Font selector and the panel buttons act
        # on a click and must not take the keyboard off the page. Owning this
        # here (not relying on the embedding ribbon) keeps the panel correct on
        # its own. The same-window guard leaves the on-demand pop-up dialogs
        # (Page Setup, Borders, Line Breaks) and their Enter-to-confirm buttons
        # untouched, since those are separate windows.
        disable_chrome_focus(self)

    # -- helpers -------------------------------------------------------

    def _sep(self):
        f = vline_separator(STUDIO_FAINT)
        self._seps.append(f)
        return f

    def apply_theme(self):
        """Live-theme hook (Phase 8). Rebind this module's colour globals from the
        refreshed models values, re-apply the panel stylesheet (its button-border
        override included), restyle the tracked separators, and refresh the
        state-driven controls (the colour swatch reads the ribbon background).
        Re-runs the same styling construction performs, so it matches a relaunch."""
        from monolith_qt import theme_runtime as _tr
        _tr.rebind_color_globals(globals())
        self.setStyleSheet(
            _bar_qss()
            + "QPushButton { border: 1px solid #000000; }"
        )
        restyle_separators(getattr(self, "_seps", ()), STUDIO_FAINT)
        try:
            self.sync_from_document()
        except Exception:
            pass
        self.update()

    def _focus_page(self):
        if self._pv is not None:
            self._pv.setFocus()

    def _dispatch(self, name, **kw):
        if self._reg is not None:
            self._reg.dispatch(name, **kw)
        self.sync_from_document()
        if self._notify_sync is not None:
            self._notify_sync()
        self._focus_page()

    def _open_zoom_menu(self):
        """Open the zoom-preset dropdown (Phase 11): Fit Page / Fit Width, then
        the fixed percentage ladder. The preset nearest the current zoom is
        highlighted. Each row dispatches its command exactly like every other
        Edit Page control; the menu is themed by the shared scrollable-menu
        helper so it matches the ribbon's size menu."""
        try:
            cur_scale = float(getattr(self._pv, "zoom", 1.0))
        except (TypeError, ValueError):
            cur_scale = 1.0
        current_pct = nearest_percent(cur_scale)

        items = [
            ("Fit Page", lambda: self._dispatch("ZOOM_FIT_PAGE")),
            ("Fit Width", lambda: self._dispatch("ZOOM_FIT_WIDTH")),
        ]
        for pct in PRESET_PERCENTS:
            items.append(
                ("%d%%" % pct,
                 (lambda p=pct: self._dispatch("SET_ZOOM_PRESET", percent=p))))
        # The nearest preset's row index (the two fit modes occupy rows 0 and 1,
        # so the percentage ladder starts at row 2).
        current_index = 2 + list(PRESET_PERCENTS).index(current_pct)

        menu = QMenu(self._zoom_btn)
        # The two fit modes plus the percentage ladder; highlight the row nearest
        # the current zoom. The list is short, so nothing scrolls, but the shared
        # helper gives it the same themed accent-fade look as every other menu.
        add_scrollable_menu_items(
            menu, items, current=current_index, max_width=140)
        menu.exec(self._zoom_btn.mapToGlobal(
            self._zoom_btn.rect().bottomLeft()))

    def set_format_painter_checked(self, on):
        """Reflect the format-painter brush's armed state on its button. Driven
        by the controller (through the window) so the button tracks arming from
        every source -- the button itself, the keyboard, Esc, and the auto-disarm
        after a one-shot paint. Signals are blocked during the update so setting
        the checked state can never re-enter a dispatch."""
        btn = getattr(self, "_painter_btn", None)
        if btn is None:
            return
        try:
            btn.blockSignals(True)
            btn.setChecked(bool(on))
        finally:
            btn.blockSignals(False)

    def sync_from_document(self):
        """Reflect a uniform active selection, otherwise the typing pen."""
        doc = self._doc
        self._full_page_btn.setChecked(
            getattr(doc, "pen_layout_mode", "margin") == "edge")
        has_bold, bold = _uniform_selection_value(doc, "bold")
        has_shape, shape = _uniform_selection_value(doc, "shape")
        has_color, color = _uniform_selection_value(doc, "color")
        self._bold_btn.setChecked(
            bool(bold) if has_bold else bool(getattr(doc, "pen_bold", False)))
        self._italic_btn.setChecked(
            (shape == "italic") if has_shape
            else getattr(doc, "pen_shape", None) == "italic")
        col = ((color if has_color else getattr(doc, "pen_color", None))
               or STUDIO_ACCENT)
        self._color_btn.setStyleSheet(
            f"QPushButton {{ background: {STUDIO_RIBBON_BG};"
            f" color: {col}; border: 1px solid #000000;"
            f" border-radius: 3px; padding: 3px 8px; }}")

    # -- LaTeX font ----------------------------------------------------

    def _on_latex_font(self):
        # Open the shared LaTeX-fonts picker -- the same dialog the ribbon used
        # before this button moved here (reuse, not a second implementation).
        open_latex_fonts_dialog(self._reg, self, focus_cb=self._focus_page)

    # -- color popup (8x5 grid + custom) -------------------------------

    def _open_color_popup(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Pen Color")
        dlg.setStyleSheet(_bar_qss())
        v = QVBoxLayout(dlg)
        wear_themed_titlebar(dlg, v)
        grid = QGridLayout()
        grid.setSpacing(3)
        v.addLayout(grid)

        rows = _build_color_grid()
        for r, row_colors in enumerate(rows):
            for c, hexv in enumerate(row_colors):
                cell = QPushButton()
                cell.setFixedSize(22, 22)
                cell.setCursor(Qt.PointingHandCursor)
                cell.setStyleSheet(
                    f"QPushButton {{ background: {hexv};"
                    f" border: 1px solid #101010; }}")
                # The white base cell (row 0, col 0) resets to default.
                value = None if (r == 0 and c == 0) else hexv
                cell.clicked.connect(
                    lambda _c=False, val=value: (
                        self._set_color(val), dlg.accept()))
                grid.addWidget(cell, r, c)

        btn_row = QHBoxLayout()
        b_custom = QPushButton("Custom...")
        b_custom.clicked.connect(lambda: self._pick_custom_color(dlg))
        # Default resets the active selection, or the pen when no selection is
        # active, to the renderer's default ink (colour None) --
        # the SAME clear the white base swatch already performs (value None
        # dispatched through _set_color), surfaced as an explicit labelled
        # control so the reset is discoverable instead of hidden behind an
        # unlabelled white cell, matching the shared figure/chart colour
        # picker's Default button.
        b_default = QPushButton("Default")
        b_default.clicked.connect(
            lambda: (self._set_color(None), dlg.accept()))
        b_close = QPushButton("Close")
        b_close.clicked.connect(dlg.reject)
        btn_row.addWidget(b_custom)
        btn_row.addWidget(b_default)
        btn_row.addStretch(1)
        btn_row.addWidget(b_close)
        v.addLayout(btn_row)

        dlg.move(self._color_btn.mapToGlobal(
            self._color_btn.rect().bottomLeft()))
        exec_nonmodal_dismissable(dlg)
        self._focus_page()

    def _set_color(self, value):
        self._dispatch("SET_PEN_COLOR", color=value)

    def _pick_custom_color(self, parent_dlg):
        has_color, selected_color = _uniform_selection_value(
            self._doc, "color")
        cur = ((selected_color if has_color
                else getattr(self._doc, "pen_color", None)) or "#FFFFFF")
        chosen = QColorDialog.getColor(QColor(cur), self, "Pen color")
        if chosen.isValid():
            self._set_color(chosen.name().upper())
        if parent_dlg is not None:
            parent_dlg.accept()

    # -- Page Setup popup ----------------------------------------------

    def _open_page_setup_popup(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Page Setup")
        dlg.setStyleSheet(_bar_qss())
        v = QVBoxLayout(dlg)
        wear_themed_titlebar(dlg, v)
        v.addWidget(QLabel("Page Setup"))
        grid = QGridLayout()
        v.addLayout(grid)

        doc = self._doc
        cur_size_key = getattr(doc, "page_size", DEFAULT_PAGE_SIZE)
        cur_lh = getattr(doc, "line_height_factor", 1.6666666666666667)
        cur_pg = getattr(doc, "paragraph_gap_pt", 6.0)
        margin_l, margin_r, margin_t, margin_b = doc.margins_pt()

        def add_row(r, label, options, current, exact_text, handler):
            """A row of preset ``options`` ((label, value) pairs).  When the
            document's value is exactly one of them (``current`` is that
            value, ``exact_text`` None) it is selected; otherwise the row
            first shows the document's own value as ``exact_text`` -- an
            imported page's margins, paper or spacing are rarely a preset --
            selected, and choosing a preset sets (and re-links) it.  The
            handler receives the chosen option's value; the exact entry
            carries none and dispatches nothing."""
            grid.addWidget(QLabel(label), r, 0)
            combo = QComboBox()
            if exact_text is not None:
                combo.addItem(exact_text, None)
            for text, value in options:
                combo.addItem(text, value)
            if exact_text is not None:
                combo.setCurrentIndex(0)
            else:
                i = combo.findData(current)
                combo.setCurrentIndex(i if i >= 0 else 0)
            combo.currentIndexChanged.connect(
                lambda idx, c=combo: handler(c.itemData(idx), c))
            grid.addWidget(combo, r, 1)
            return combo

        def exact_or_none(options, value, text):
            """``text`` when ``value`` is none of ``options``' values, else
            None (the preset itself is shown)."""
            return None if any(value == v for _l, v in options) else text

        # Page Size.  A paper that is no preset (an imported source's exact
        # paper) shows its own dimensions.
        size_options = tuple((d, k) for (k, d) in PAGE_SIZE_DISPLAY)
        if cur_size_key == CUSTOM_PAGE_SIZE:
            _pw, _ph = doc.page_size_pt()
            size_exact = "Custom (%.1f\u00d7%.1f mm)" % (
                _pw * 25.4 / 72.0, _ph * 25.4 / 72.0)
        else:
            size_exact = None
        def _sync_page_size_combo(combo):
            """Reflect the model after every attempted size change.

            SET_PAGE_SIZE can reject a choice for a non-empty document or for
            margins that do not fit the requested paper.  The combo is a view,
            never speculative state, so it is always reseated from the model.
            """
            actual = getattr(doc, "page_size", DEFAULT_PAGE_SIZE)
            combo.blockSignals(True)
            try:
                preset_index = combo.findData(actual)
                if actual != CUSTOM_PAGE_SIZE and preset_index >= 0:
                    if combo.count() and combo.itemData(0) is None:
                        combo.removeItem(0)
                    preset_index = combo.findData(actual)
                    combo.setCurrentIndex(max(0, preset_index))
                else:
                    pw, ph = doc.page_size_pt()
                    label = "Custom (%.1f×%.1f mm)" % (
                        pw * 25.4 / 72.0, ph * 25.4 / 72.0)
                    if not combo.count() or combo.itemData(0) is not None:
                        combo.insertItem(0, label, None)
                    else:
                        combo.setItemText(0, label)
                    combo.setCurrentIndex(0)
            finally:
                combo.blockSignals(False)

        def _change_page_size(value, combo):
            if value and self._reg is not None:
                self._reg.dispatch("SET_PAGE_SIZE", size_name=value)
            _sync_page_size_combo(combo)

        self._ps_size = add_row(
            0, "Page Size:", size_options, cur_size_key, size_exact,
            _change_page_size)

        # Spacing rows.
        #
        # P2-N-06 (2026-09-12 audit fix): each combo's return value is now
        # kept (previously discarded) so _on_page_setup_reset below can
        # reseat them after a reset -- see that closure's own comment for
        # why keeping them here, as locals a same-scope closure captures,
        # is the fix rather than routing through an instance attribute.
        ps_line_height = add_row(
            1, "Line Height:", LINE_HEIGHT_OPTIONS, cur_lh,
            exact_or_none(LINE_HEIGHT_OPTIONS, cur_lh,
                          "Exact (%.3gx)" % cur_lh),
            lambda value, combo: _change_spacing(
                "line_height", value, combo, LINE_HEIGHT_OPTIONS))
        ps_paragraph_gap = add_row(
            2, "Paragraph Gap:", PARAGRAPH_GAP_OPTIONS, cur_pg,
            exact_or_none(PARAGRAPH_GAP_OPTIONS, cur_pg,
                          "Exact (%.2f pt)" % cur_pg),
            lambda value, combo: _change_spacing(
                "paragraph_gap", value, combo, PARAGRAPH_GAP_OPTIONS))
        # A margin pair shows as one preset only when both its margins are
        # that preset; otherwise its own two values -- and choosing a preset
        # links the pair to it.
        side_exact = (None if margin_l == margin_r and exact_or_none(
            SIDE_MARGIN_OPTIONS, margin_l, "") is None
            else ("Left %.2f pt \u00b7 Right %.2f pt" % (margin_l, margin_r)
                  if margin_l != margin_r else "Exact (%.2f pt)" % margin_l))
        vert_exact = (None if margin_t == margin_b and exact_or_none(
            VERT_MARGIN_OPTIONS, margin_t, "") is None
            else ("Top %.2f pt \u00b7 Bottom %.2f pt" % (margin_t, margin_b)
                  if margin_t != margin_b else "Exact (%.2f pt)" % margin_t))
        ps_side_margin = add_row(
            3, "Side Margins:", SIDE_MARGIN_OPTIONS, margin_l, side_exact,
            lambda value, combo: _change_spacing(
                "side_margin", value, combo, SIDE_MARGIN_OPTIONS))
        ps_vert_margin = add_row(
            4, "Top/Bottom Margins:", VERT_MARGIN_OPTIONS, margin_t,
            vert_exact,
            lambda value, combo: _change_spacing(
                "vert_margin", value, combo, VERT_MARGIN_OPTIONS))

        def _reseat_spacing_combo(combo, options, value, exact_text=None):
            """Select the option nearest ``value`` without emitting
            currentIndexChanged -- the "blocking signals during
            synchronization" the P2-N-06 recommendation calls for, the same
            shape set_format_painter_checked already uses for the identical
            reason (reflecting state can never re-enter a dispatch).  An
            exact-value entry the row opened with no longer describes the
            document once a preset is reseated, so it is removed."""
            combo.blockSignals(True)
            try:
                i = combo.findData(value)
                if i >= 0 and combo.itemData(i) is not None:
                    if combo.count() and combo.itemData(0) is None:
                        combo.removeItem(0)
                    i = combo.findData(value)
                    combo.setCurrentIndex(i if i >= 0 else 0)
                else:
                    label = exact_text or ("Exact (%.3g)" % float(value))
                    if not combo.count() or combo.itemData(0) is not None:
                        combo.insertItem(0, label, None)
                    else:
                        combo.setItemText(0, label)
                    combo.setCurrentIndex(0)
            finally:
                combo.blockSignals(False)

        def _change_spacing(field, value, combo, options):
            if value is not None and self._reg is not None:
                self._reg.dispatch("SET_SPACING", field=field, value=value)
            spacing = doc.current_spacing()
            if field == "line_height":
                actual = spacing["line_height_factor"]
                exact = "Exact (%.3gx)" % actual
            elif field == "paragraph_gap":
                actual = spacing["paragraph_gap_pt"]
                exact = "Exact (%.2f pt)" % actual
            elif field == "side_margin":
                left, right, _top, _bottom = doc.margins_pt()
                actual = left if left == right else None
                exact = ("Left %.2f pt · Right %.2f pt" % (left, right)
                         if left != right else "Exact (%.2f pt)" % left)
            else:
                _left, _right, top, bottom = doc.margins_pt()
                actual = top if top == bottom else None
                exact = ("Top %.2f pt · Bottom %.2f pt" % (top, bottom)
                         if top != bottom else "Exact (%.2f pt)" % top)
            _reseat_spacing_combo(combo, options, actual, exact)

        # Page Borders and Line Breaks now live inside Page Setup, beneath the
        # margins. Each is a labelled row whose button opens its existing picker
        # (the same _open_page_border_popup / _open_line_break_popup the former
        # standalone buttons used), so the pickers themselves are untouched and
        # no UI is duplicated -- only their entry point moved here.
        grid.addWidget(QLabel("Page Borders:"), 5, 0)
        b_borders = QPushButton("Page Borders\u2026")
        b_borders.clicked.connect(self._open_page_border_popup)
        grid.addWidget(b_borders, 5, 1)

        grid.addWidget(QLabel("Line Breaks:"), 6, 0)
        b_linebreaks = QPushButton("Line Breaks\u2026")
        b_linebreaks.clicked.connect(self._open_line_break_popup)
        grid.addWidget(b_linebreaks, 6, 1)

        # Text decorations now live inside Page Setup too (no longer sprawled on
        # the bar): Bullets, Underlines, and Highlights & Boxes, each a "None"
        # entry plus the ten styles, initialised to the document's current pen
        # state and dispatching the SAME commands the canvas context menu uses.
        # Dispatch goes straight through the registry (like the other Page Setup
        # rows) so it does not steal focus from this dialog; the handler is wired
        # AFTER the initial index is set so opening the dialog never re-applies a
        # style.  The combo stores each style KEY as item data.
        _MIXED_STYLE = "__monolith_mixed_style__"

        def _effective_decoration(attr, pen_attr):
            """Return ``(value, mixed)`` for the surface this popup edits.

            Selection commands edit the exact selected glyphs and leave the
            typing pen alone; without a selection they edit the caret line and
            the pen together.  The popup must therefore read that same target,
            rather than presenting a stale pen value over visibly different
            text.
            """
            glyphs = doc.glyphs
            sel = getattr(doc, "selection", None)
            if (sel is not None and getattr(sel, "active", False)
                    and getattr(sel, "page_idx", None) == doc.active_idx):
                lo, hi = sel.normalized()
                lo = max(0, min(int(lo), len(glyphs)))
                hi = max(lo, min(int(hi), len(glyphs)))
            else:
                caret = max(0, min(int(getattr(doc, "caret", 0)),
                                   len(glyphs)))
                lo = caret
                while lo > 0:
                    try:
                        if glyphs[lo - 1].is_newline() or glyphs[
                                lo - 1].is_page_break():
                            break
                    except AttributeError:
                        pass
                    lo -= 1
                hi = caret
                while hi < len(glyphs):
                    try:
                        if glyphs[hi].is_newline() or glyphs[
                                hi].is_page_break():
                            break
                    except AttributeError:
                        pass
                    hi += 1
            values = []
            for glyph in glyphs[lo:hi]:
                try:
                    if glyph.is_newline() or glyph.is_page_break():
                        continue
                except AttributeError:
                    continue
                values.append(getattr(glyph, attr, None))
            if not values:
                return getattr(doc, pen_attr, None), False
            first = values[0]
            return (first, False) if all(v == first for v in values) \
                else (None, True)

        def add_style_row(r, label, styles, current_key, command,
                          mixed=False):
            grid.addWidget(QLabel(label), r, 0)
            combo = QComboBox()
            if mixed:
                combo.addItem("\u2014 Mixed \u2014", _MIXED_STYLE)
            combo.addItem("None", None)
            for k, lbl in styles:
                combo.addItem(lbl, k)
            ci = combo.findData(_MIXED_STYLE if mixed else current_key)
            combo.setCurrentIndex(ci if ci >= 0 else 0)
            combo.currentIndexChanged.connect(
                lambda _i, c=combo, cmd=command:
                self._reg.dispatch(cmd, style=c.currentData())
                if (self._reg is not None
                    and c.currentData() != _MIXED_STYLE) else None)
            grid.addWidget(combo, r, 1)
            return combo

        # Bullets: combo + the carry-forward checkbox, sharing one row cell.
        #
        # The combo is seeded from the marker the caret's LINE carries (the
        # command layer's single ``caret_line_bullet`` reader), not from the
        # pen: in case-by-case mode the pen is clear on a line that visibly
        # carries a bullet, so a pen-seeded combo read "None" over that line and
        # re-picking the line's own style landed as a toggle-off.  The style is
        # dispatched absolutely (toggle=False) for the same reason -- this combo
        # has its own "None" entry, which is how a marker is cleared here.
        #
        # The two controls are independent and either order is valid: picking
        # the style first no longer strands the checkbox over a cleared pen,
        # because SET_BULLET_CARRY adopts the caret line's marker when it
        # switches list mode on.  The import is local, matching the other
        # dialog-scoped imports in this module.
        from monolith_qt.commands import (
            caret_line_bullet, caret_line_bullet_size)
        grid.addWidget(QLabel("Bullets:"), 7, 0)
        bullet_cell = QHBoxLayout()
        bullet_combo = QComboBox()
        bullet_combo.addItem("None", None)
        for _k, _lbl in _BULLET_STYLES:
            bullet_combo.addItem(_lbl, _k)
        _bci = bullet_combo.findData(caret_line_bullet(doc))
        bullet_combo.setCurrentIndex(_bci if _bci >= 0 else 0)
        bullet_combo.currentIndexChanged.connect(
            lambda _i, c=bullet_combo:
            self._reg.dispatch("SET_LINE_BULLET", style=c.currentData(),
                               toggle=False)
            if self._reg is not None else None)
        bullet_cell.addWidget(bullet_combo)
        # Marker size, DECOUPLED from the text size.  "Match text" (None)
        # follows the line's text size (the coupled default); each entry sizes
        # the marker independently.  Seeded from caret_line_bullet_size -- the
        # same one reader the painter and exporter use -- and applied absolutely
        # via SET_LINE_BULLET_SIZE, the size twin of the style dispatch above.
        bullet_cell.addWidget(QLabel("Size:"))
        bullet_size_combo = QComboBox()
        bullet_size_combo.addItem("Match text", None)
        for _sz in SCALE_POINTS_PT:
            bullet_size_combo.addItem("%gpt" % _sz, float(_sz))
        _bsi = bullet_size_combo.findData(caret_line_bullet_size(doc))
        bullet_size_combo.setCurrentIndex(_bsi if _bsi >= 0 else 0)
        bullet_size_combo.currentIndexChanged.connect(
            lambda _i, c=bullet_size_combo:
            self._reg.dispatch("SET_LINE_BULLET_SIZE", size=c.currentData())
            if self._reg is not None else None)
        bullet_cell.addWidget(bullet_size_combo)
        carry_chk = QCheckBox("Carry forward")
        carry_chk.setToolTip(
            "Carry the bullet forward to each new line (list mode). "
            "Unchecked inserts one bullet on the current line only.")
        carry_chk.setChecked(bool(getattr(doc, "bullet_carry_forward", False)))
        carry_chk.toggled.connect(
            lambda on: self._reg.dispatch("SET_BULLET_CARRY", on=bool(on))
            if self._reg is not None else None)
        bullet_cell.addWidget(carry_chk)
        bullet_cell.addStretch(1)
        grid.addLayout(bullet_cell, 7, 1)

        _underline, _underline_mixed = _effective_decoration(
            "underline", "pen_underline")
        _box, _box_mixed = _effective_decoration("box", "pen_box")
        add_style_row(8, "Underlines:", _UNDERLINE_STYLES,
                      _underline, "SET_PEN_UNDERLINE", _underline_mixed)
        add_style_row(9, "Highlights & Boxes:", _BOX_STYLES,
                      _box, "SET_PEN_BOX", _box_mixed)

        btn_row = QHBoxLayout()
        b_reset = QPushButton("Reset Spacing")
        b_reset.setToolTip(
            "Reset line height, paragraph gap, and page margins only")

        def _on_page_setup_reset():
            """Reset to Defaults: dispatch RESET_SPACING, then reseat the
            four spacing combos from the document's new values.

            P2-N-06 (2026-09-12 audit fix): this used to be a bound method
            (self._on_page_setup_reset) with no reference to and no refresh
            of this popup's own controls, so the document changed but the
            five visible captions (reproduced: line height 1.6666666667,
            gap 6pt, side margin 108pt, vertical margin 72pt) kept showing
            their pre-reset values.  dispatch() runs its command
            synchronously, so self._doc.current_spacing() immediately after
            reflects the reset.  Page Size is deliberately not reseated
            here -- RESET_SPACING/apply_spacing only ever touch the four
            spacing fields (confirmed against ResetSpacingCommand and
            Document.default_spacing), never page_size, so there is
            nothing for that combo to reseat to."""
            if self._reg is not None:
                self._reg.dispatch("RESET_SPACING")
            spacing = doc.current_spacing()
            _reseat_spacing_combo(
                ps_line_height, LINE_HEIGHT_OPTIONS,
                spacing["line_height_factor"])
            _reseat_spacing_combo(
                ps_paragraph_gap, PARAGRAPH_GAP_OPTIONS,
                spacing["paragraph_gap_pt"])
            _reseat_spacing_combo(
                ps_side_margin, SIDE_MARGIN_OPTIONS,
                spacing["side_margin_pt"])
            _reseat_spacing_combo(
                ps_vert_margin, VERT_MARGIN_OPTIONS,
                spacing["vert_margin_pt"])

        b_reset.clicked.connect(_on_page_setup_reset)
        b_done = QPushButton("Done")
        b_done.clicked.connect(dlg.accept)
        btn_row.addWidget(b_reset)
        btn_row.addStretch(1)
        btn_row.addWidget(b_done)
        v.addLayout(btn_row)

        exec_nonmodal_dismissable(dlg)
        self._focus_page()

    def _on_page_size_change(self, key):
        """Dispatch the chosen preset paper ``key`` (None: the row's exact
        entry, which sets nothing)."""
        if key and self._reg is not None:
            self._reg.dispatch("SET_PAGE_SIZE", size_name=key)

    def _on_spacing_change(self, field, value):
        """Dispatch the chosen preset ``value`` for spacing ``field`` (None:
        the row's exact entry, which sets nothing)."""
        if value is None:
            return
        if self._reg is not None:
            self._reg.dispatch("SET_SPACING", field=field, value=value)

    # -- Page Border popup ---------------------------------------------

    def _open_page_border_popup(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Page Border")
        dlg.setStyleSheet(_bar_qss())
        v = QVBoxLayout(dlg)
        wear_themed_titlebar(dlg, v)
        v.addWidget(QLabel("Page Border"))

        doc = self._doc
        state = {"style": getattr(doc, "page_border_style", None)}
        cur_thick = float(getattr(doc, "page_border_thickness_pt", 0.5))

        thick_row = QHBoxLayout()
        thick_row.addWidget(QLabel("Thickness (pt):"))
        # Same real up/down step buttons as the Line Break dialog (the shared
        # _make_dim_stepper_double), so both thickness selectors look and behave
        # identically and the up-button never goes dead behind the field style.
        thick_spin, thick_holder = _make_dim_stepper_double(
            max(0.1, min(6.0, cur_thick)), 0.1, 6.0, 0.1, 1)
        # Fully style the field so Qt paints the whole frame through the
        # stylesheet style. This dialog adopts _bar_qss(), which styles buttons,
        # combos and menus but carries NO spin-box rule, so the field was left
        # half-styled -- only the generic QWidget background reached it -- and
        # the native style painted its accent focus-underline along the bottom
        # edge, the stray blue strip. An explicit border makes the QDoubleSpinBox
        # render through the stylesheet style, which draws no such underline. It
        # is the identical field rule _dialog_qss() already applies to the Line
        # Break dialog's twin control (built from the same _make_dim_stepper_double),
        # so the two thickness fields now match exactly.
        thick_spin.setStyleSheet(
            f"QDoubleSpinBox {{ background: {STUDIO_FIELD_BG};"
            f" color: {STUDIO_RIBBON_FG}; border: 1px solid {STUDIO_FAINT};"
            f" border-radius: 3px; padding: 2px 4px; }}")
        thick_row.addWidget(thick_holder)
        thick_row.addStretch(1)
        v.addLayout(thick_row)

        # Border colour.  A swatch button opens the SAME colour grid the pen
        # colour uses (_build_color_grid); a pick dispatches SET_PAGE_BORDER
        # carrying the CURRENT style and thickness plus the new colour, so
        # choosing a colour never changes the style and a style change never
        # changes the colour.  None is the default-ink state: the swatch shows
        # the renderer's own default ink (_page_border_fill, one source), and
        # the grid's white base cell and a Default button both clear back to it,
        # exactly as the pen-colour popup does.  The colour is coerced through
        # the model's one rule (normalise_page_border_color) so the UI can never
        # dispatch a malformed value.
        state["color"] = normalise_page_border_color(
            getattr(doc, "page_border_color", None))
        color_row = QHBoxLayout()
        color_row.addWidget(QLabel("Color:"))
        color_btn = QPushButton()
        color_btn.setFixedSize(24, 24)
        color_btn.setCursor(Qt.PointingHandCursor)

        def _refresh_color_btn():
            shown = state["color"] or _page_border_fill()
            color_btn.setStyleSheet(
                "QPushButton { background: %s; border: 1px solid #101010; }"
                % shown)
            color_btn.setToolTip(
                "Border color: default ink" if state["color"] is None
                else "Border color: %s" % state["color"])

        def apply_color(value):
            state["color"] = normalise_page_border_color(value)
            dispatch_border()
            _refresh_color_btn()

        def open_border_color_popup():
            cdlg = QDialog(dlg)
            cdlg.setWindowTitle("Border Color")
            cdlg.setStyleSheet(_bar_qss())
            cv = QVBoxLayout(cdlg)
            wear_themed_titlebar(cdlg, cv)
            cgrid = QGridLayout()
            cgrid.setSpacing(3)
            cv.addLayout(cgrid)
            for cr, row_colors in enumerate(_build_color_grid()):
                for cc, hexv in enumerate(row_colors):
                    swatch = QPushButton()
                    swatch.setFixedSize(22, 22)
                    swatch.setCursor(Qt.PointingHandCursor)
                    swatch.setStyleSheet(
                        "QPushButton { background: %s;"
                        " border: 1px solid #101010; }" % hexv)
                    # The white base cell (row 0, col 0) clears to default ink.
                    val = None if (cr == 0 and cc == 0) else hexv
                    swatch.clicked.connect(
                        lambda _c=False, x=val: (apply_color(x), cdlg.accept()))
                    cgrid.addWidget(swatch, cr, cc)
            crow = QHBoxLayout()
            b_custom = QPushButton("Custom...")

            def _custom():
                cur = state["color"] or _page_border_fill()
                chosen = QColorDialog.getColor(
                    QColor(cur), cdlg, "Border color")
                if chosen.isValid():
                    apply_color(chosen.name().upper())
                cdlg.accept()

            b_custom.clicked.connect(_custom)
            b_default = QPushButton("Default")
            b_default.clicked.connect(
                lambda: (apply_color(None), cdlg.accept()))
            b_cclose = QPushButton("Close")
            b_cclose.clicked.connect(cdlg.reject)
            crow.addWidget(b_custom)
            crow.addWidget(b_default)
            crow.addStretch(1)
            crow.addWidget(b_cclose)
            cv.addLayout(crow)
            cdlg.move(color_btn.mapToGlobal(color_btn.rect().bottomLeft()))
            exec_nonmodal_dismissable(cdlg)

        color_btn.clicked.connect(open_border_color_popup)
        _refresh_color_btn()
        color_row.addWidget(color_btn)
        color_row.addStretch(1)
        v.addLayout(color_row)

        def get_thickness():
            return float(thick_spin.value())

        def dispatch_border():
            """Dispatch the complete current border state (style, thickness,
            colour) as one SET_PAGE_BORDER call.  P2-N-05 (2026-09-12 audit
            fix): the single shared shape apply_color already dispatched
            inline; factored out here so the new thickness handler and
            Done's own final commit below don't add two more copies of the
            same three-argument call.  Safe to call even when nothing
            changed -- Document.set_page_border's own guard
            (style/thickness_pt/color all already match) declines to burn
            an undo step or notify, exactly as it already does for
            apply_color and the category handlers below."""
            if self._reg is not None:
                self._reg.dispatch(
                    "SET_PAGE_BORDER", style=state["style"],
                    thickness_pt=get_thickness(), color=state["color"])

        # P2-N-05 (2026-09-12 audit fix): thick_spin previously had no
        # value-change or editing-finished handler at all -- its value was
        # only ever READ by the color/style handlers above, so a
        # thickness-only edit had nothing to dispatch it (reproduced:
        # changing 0.5pt to 2.4pt and pressing Done produced zero dispatches
        # and left the document at 0.5pt).  editingFinished gives thickness
        # the same live-dispatch behaviour color and style already have.
        # Explicit stepper buttons do not move focus into the field, so
        # editingFinished is not a reliable commit signal.  valueChanged is:
        # every click and every accepted typed value updates the document and
        # the renderer immediately, while the model's no-op guard suppresses
        # duplicate commits.
        thick_spin.valueChanged.connect(lambda _value: dispatch_border())

        # One dropdown PER CATEGORY (Academic, Scientific & Technical, ...),
        # each its own labeled row, built from PAGE_BORDER_CATEGORIES so a new
        # category or style appears automatically.  Every category combo lists a
        # leading "-- none --" placeholder then that category's styles (label
        # from PAGE_BORDER_STYLES, so a label can never disagree with its
        # style).
        #
        # The document holds exactly ONE page_border_style, so the combos
        # COORDINATE off that single source: picking a style in any category
        # sets the border and reseats every OTHER category to "-- none --", so
        # exactly one selection is ever showing; picking "-- none --" in the
        # category that currently owns the border clears it, and picking it in
        # any other category is a no-op (it never disturbs a border owned
        # elsewhere).  Thickness and colour above are shared -- they describe
        # the one active border.
        _NONE_LABEL = "\u2014 none \u2014"
        _label_of = {k: lbl for (k, lbl, _fn) in PAGE_BORDER_STYLES}
        _label_of.update({k: lbl for (k, lbl) in PAGE_BORDER_ENGINE_STYLES})
        _cat_combos = []          # (combo, keys) for cross-category reseating

        def _seat(combo, key):
            """Select the item whose data is `key` (the leading none entry when
            `key` is not one of this combo's styles).  setCurrentIndex does not
            fire `activated`, so reseating never re-dispatches."""
            for _i in range(combo.count()):
                if combo.itemData(_i) == key:
                    combo.setCurrentIndex(_i)
                    return
            combo.setCurrentIndex(0)

        def _reseat_all():
            for _combo, _keys in _cat_combos:
                _seat(_combo,
                      state["style"] if state["style"] in _keys else None)

        for _cat_label, _cat_keys in PAGE_BORDER_CATEGORIES:
            cat_row = QHBoxLayout()
            cat_lbl = QLabel(_cat_label + ":")
            cat_lbl.setMinimumWidth(150)
            cat_row.addWidget(cat_lbl)
            combo = QComboBox()
            combo.addItem(_NONE_LABEL, None)
            for _sk in _cat_keys:
                combo.addItem(_label_of.get(_sk, _sk), _sk)
            cat_row.addWidget(combo, 1)
            v.addLayout(cat_row)
            _cat_combos.append((combo, tuple(_cat_keys)))

            def on_cat_chosen(index, _combo=combo, _keys=tuple(_cat_keys)):
                # `activated` fires on USER selection only (not the programmatic
                # _seat below), so this runs exactly when the user picks in THIS
                # category's dropdown.
                key = _combo.itemData(index)
                if key is None:
                    # "-- none --": clear the border only if THIS category owns
                    # it; a none-pick in a category that does not hold the
                    # active border must not disturb another category's border.
                    if state["style"] in _keys:
                        state["style"] = None
                        if self._reg is not None:
                            self._reg.dispatch(
                                "SET_PAGE_BORDER", style=None,
                                thickness_pt=get_thickness())
                    return
                state["style"] = key
                if self._reg is not None:
                    self._reg.dispatch(
                        "SET_PAGE_BORDER", style=key,
                        thickness_pt=get_thickness())
                _reseat_all()

            combo.activated.connect(on_cat_chosen)

        # Seat every category on the document's current style: the owning
        # category shows it, all others show "-- none --".
        _reseat_all()

        btn_row = QHBoxLayout()
        b_close = QPushButton("Done")

        def _on_done():
            # P2-N-05 (2026-09-12 audit fix): Done used to close the dialog
            # with no dispatch of its own at all, trusting the color/style
            # handlers (and, before this fix, nothing) to have already
            # committed whatever the user changed.  thick_spin's up/down
            # stepper buttons are built with Qt.NoFocus (see
            # wrap_with_steppers in spinbox_stepper.py) so the field can lose
            # focus without ever having gained it from a mouse-only
            # interaction -- editingFinished is not guaranteed to fire for
            # that path.  Dispatching the complete state here one more time
            # guarantees the final value commits regardless of how the user
            # got there; Document.set_page_border's own no-op guard makes
            # this free (no undo step, no notification) whenever
            # editingFinished already committed the same state, or nothing
            # changed at all.
            dispatch_border()
            dlg.accept()

        b_close.clicked.connect(_on_done)
        btn_row.addStretch(1)
        btn_row.addWidget(b_close)
        v.addLayout(btn_row)

        exec_nonmodal_dismissable(dlg)
        self._focus_page()

    # -- Line Break popup (reuses the Phase-7d picker) -----------------

    def _open_line_break_popup(self):
        open_line_break_dialog(self._reg, self)
        self._focus_page()
