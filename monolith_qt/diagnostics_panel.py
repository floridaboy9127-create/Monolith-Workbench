"""
Diagnostics panel (monolith_qt) -- the in-canvas compiler-diagnostics list.

When the user runs Check Document (F7), the DiagnosticsController compiles the
document, resolves each compiler diagnostic back to its source glyphs, and pushes
the results here.  This window lists them -- one row per diagnostic, severity dot
+ message + page badge -- and jumps the canvas to the offending spot when a row
is chosen.  It owns NO compile or resolve logic; it is a pure view, fed by the
controller, exactly as the Find window is fed by the FindController.

Design mirrors the command palette / Find window so it feels native:
  - One self-contained QFrame floating in the top-right gutter of the canvas
    until dragged, clamped to the canvas, repositioned on canvas resize.
  - A scrollable list (height-capped to MAX_VISIBLE_ROWS, the rest scroll) styled
    from the active theme's STUDIO_* roles, with a custom row delegate.
  - apply_theme() rebuilds the chrome from the freshly rebound colour names, so a
    live theme switch restyles it identically to a relaunch.

Severity colours come from monolith_core.diagnostics.SEVERITY_COLORS (the single
source of truth the canvas underline also uses), so the dot in a row and the
underline under the glyph are always the same hue.
"""

from PySide6.QtCore import Qt, QEvent, QRect, QSize
from PySide6.QtGui import QColor, QLinearGradient
from PySide6.QtWidgets import (
    QFrame, QLabel, QListWidget, QListWidgetItem,
    QVBoxLayout, QHBoxLayout, QToolButton, QStyledItemDelegate, QStyle,
)

from monolith_core.diagnostics import SEVERITY_COLORS
from monolith_core.models import (
    STUDIO_RIBBON_BG,
    STUDIO_RIBBON_FG,
    STUDIO_FAINT,
    STUDIO_ACCENT,
)
from monolith_qt.ui_highlight import hover_bg, glow_stops, HOVER_PEAK_ALPHA
from monolith_qt.chrome_kit import DraggableFrameMixin, park_top_right
from monolith_qt.dialog_keys import attach_click_away_hide

# Window width in px -- a touch wider than the palette since diagnostic messages
# run long.  Placement margins match the Find / palette windows so it opens in
# the same top-right gutter.
PANEL_W_PX = 470
_EDGE_MARGIN_PX = 12
_TOP_MARGIN_PX = 16
_RIGHT_MARGIN_PX = 16
# Rows visible before the list scrolls.
_MAX_VISIBLE_ROWS = 10

# Item-data roles carrying each row's display fields and its anchor flag.
_ROLE_SEVERITY = int(Qt.UserRole)  # type: ignore[attr-defined]
_ROLE_MESSAGE = int(Qt.UserRole) + 1  # type: ignore[attr-defined]
_ROLE_PAGE = int(Qt.UserRole) + 2  # type: ignore[attr-defined]
_ROLE_ANCHORED = int(Qt.UserRole) + 3  # type: ignore[attr-defined]


def _panel_qss():
    """Panel stylesheet from the active theme's colour roles (rebuilt per call so
    it reflects the theme in force).  Matches the palette: chrome surface, accent
    grip/close, faint borders.  The rows are painted by the delegate, so only the
    frame, header and close button are styled here."""
    return f"""
    QFrame#DiagnosticsPanel {{
        background: {STUDIO_RIBBON_BG};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 8px;
    }}
    QLabel {{ background: transparent; }}
    QLabel#DiagGrip {{ color: {STUDIO_ACCENT}; font-weight: bold; }}
    QLabel#DiagHeader {{ color: {STUDIO_RIBBON_FG}; }}
    QListWidget#DiagList {{
        background: transparent;
        border: 1px solid transparent;
        border-radius: 4px;
        outline: none;
    }}
    QListWidget#DiagList:focus {{ border-color: {STUDIO_ACCENT}; }}
    QToolButton#DiagClose {{
        background: transparent;
        color: {STUDIO_ACCENT};
        border: none;
        border-radius: 5px;
        padding: 1px 7px;
        font-size: 14px;
        font-weight: bold;
    }}
    QToolButton#DiagClose:hover {{ background: {hover_bg(STUDIO_ACCENT)}; }}
    """


class _DiagnosticRowDelegate(QStyledItemDelegate):
    """Paints one diagnostic row: a severity-coloured dot, the message (elided to
    the remaining width), and a right-aligned page badge.  Colours are read from
    this module's STUDIO_* names + SEVERITY_COLORS at paint time, so a live theme
    switch restyles the chrome on the next repaint (the severity dot is a fixed
    semantic hue either way)."""

    _ROW_H = 32
    _PAD_X = 10
    _DOT_R = 4

    def sizeHint(self, option, index):
        return QSize(option.rect.width(), self._ROW_H)

    def paint(self, painter, option, index):
        painter.save()
        rect = option.rect
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        if selected:
            painter.fillRect(rect, QColor(STUDIO_ACCENT))
        elif hovered:
            # The shared elegant highlight (monolith_qt.ui_highlight) painted
            # with QPainter: a vertical accent fade built from the SAME stops
            # the QSS hover uses (glow_stops), so the hovered row glows in the
            # active theme's colour -- Amber glows amber -- and can never drift
            # from the ribbon's hover.
            grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            for pos, (r, g, b, a) in glow_stops(STUDIO_ACCENT,
                                                HOVER_PEAK_ALPHA):
                grad.setColorAt(pos, QColor(r, g, b, a))
            painter.fillRect(rect, grad)

        severity = index.data(_ROLE_SEVERITY) or "info"
        message = index.data(_ROLE_MESSAGE) or ""
        page = index.data(_ROLE_PAGE) or ""

        # Severity dot at the left.
        dot_color = QColor(SEVERITY_COLORS.get(severity, SEVERITY_COLORS["info"]))
        cy = rect.center().y()
        dot_cx = rect.left() + self._PAD_X + self._DOT_R
        painter.setPen(Qt.NoPen)
        painter.setBrush(dot_color)
        painter.drawEllipse(dot_cx - self._DOT_R, cy - self._DOT_R,
                            2 * self._DOT_R, 2 * self._DOT_R)

        # Text colours flip on the selected (accent-filled) row for contrast.
        msg_color = QColor(STUDIO_RIBBON_BG) if selected else QColor(STUDIO_RIBBON_FG)
        page_color = QColor(STUDIO_RIBBON_BG) if selected else QColor(STUDIO_FAINT)

        text_left = dot_cx + self._DOT_R + 8
        text_rect = QRect(text_left, rect.top(),
                          rect.right() - text_left - self._PAD_X, rect.height())

        fm = option.fontMetrics
        page_w = fm.horizontalAdvance(page) if page else 0
        if page:
            painter.setPen(page_color)
            painter.drawText(text_rect, Qt.AlignRight | Qt.AlignVCenter, page)

        msg_rect = QRect(text_rect.left(), text_rect.top(),
                         max(0, text_rect.width() - page_w - (12 if page else 0)),
                         text_rect.height())
        elided = fm.elidedText(message, Qt.ElideRight, msg_rect.width())
        painter.setPen(msg_color)
        painter.drawText(msg_rect, Qt.AlignLeft | Qt.AlignVCenter, elided)
        painter.restore()


class DiagnosticsPanel(DraggableFrameMixin, QFrame):
    """The Check Document results window: a draggable, themed, scrollable list of
    compiler diagnostics.  Fed by the controller via set_results(); a chosen row
    invokes the jump callback so the canvas reveals and flashes the offending
    glyphs.  Self-contained view -- no model or compile coupling."""

    def __init__(self, scroll_area, page_view=None, status_setter=None,
                 parent=None, title="Diagnostics"):
        super().__init__(parent if parent is not None else scroll_area)
        self._scroll = scroll_area
        self._pv = page_view
        self._status_setter = status_setter
        self._jump_cb = None
        self._on_close = None
        self._title = title
        # The resolved diagnostics currently shown, indexed by list row.
        self._results = []

        self.setObjectName("DiagnosticsPanel")
        self.setStyleSheet(_panel_qss())
        self.setFixedWidth(PANEL_W_PX)
        self.setFocusPolicy(Qt.NoFocus)
        # The frame is a drag surface, so it shows a single arrow -- not the
        # four-direction move cursor, which would bleed onto the clickable
        # children. Those children (the close button, the "Open log" button, the
        # diagnostics rows) get the pointing hand from the application-wide
        # policy (monolith_qt.cursor_policy).
        self.setCursor(Qt.ArrowCursor)

        self._init_drag_state()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 8, 12, 12)
        outer.setSpacing(8)

        # -- Title / drag strip --
        strip = QHBoxLayout()
        strip.setSpacing(4)
        self.grip_label = QLabel("\u2630  " + str(self._title), self)
        self.grip_label.setObjectName("DiagGrip")
        self.close_btn = QToolButton(self)
        self.close_btn.setObjectName("DiagClose")
        self.close_btn.setText("\u2715")
        self.close_btn.setToolTip("Close (Esc)")
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.clicked.connect(self.close_panel)
        strip.addWidget(self.grip_label)
        strip.addStretch(1)
        strip.addWidget(self.close_btn)
        outer.addLayout(strip)

        # -- Header (counts / status) --
        self.header = QLabel("", self)
        self.header.setObjectName("DiagHeader")
        outer.addWidget(self.header)

        # -- Results list --
        self.list = QListWidget(self)
        self.list.setObjectName("DiagList")
        self.list.setAccessibleName("%s results" % self._title)
        self.list.setAccessibleDescription(
            "Enter opens the selected item; Escape closes the list.")
        self.list.setUniformItemSizes(True)
        self.list.setMouseTracking(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.list.setItemDelegate(_DiagnosticRowDelegate(self.list))
        self.list.itemClicked.connect(self._on_item_clicked)
        self.list.itemActivated.connect(self._on_item_clicked)
        self.list.installEventFilter(self)
        outer.addWidget(self.list)

        # WP-12.5 -- the emitter-repair surface.  A log nobody opens is the
        # same as no log, so the count is shown where a user already looks
        # when something is wrong, with one click to the file itself.  Both
        # widgets stay hidden while the count is zero, which is every session
        # on a sound emitter, so a healthy build sees no new chrome.
        repair_row = QHBoxLayout()
        repair_row.setContentsMargins(0, 0, 0, 0)
        self.repair_notice = QLabel("")
        self.repair_open_btn = QToolButton()
        self.repair_open_btn.setText("Open log")
        self.repair_open_btn.clicked.connect(self._open_repair_log)
        repair_row.addWidget(self.repair_notice)
        repair_row.addStretch(1)
        repair_row.addWidget(self.repair_open_btn)
        outer.addLayout(repair_row)
        self.repair_notice.hide()
        self.repair_open_btn.hide()
        self.refresh_repair_notice()

        if self._scroll is not None:
            self._scroll.installEventFilter(self)

        # Click-away dismissal (Christian's request, 2026-09-06; found via
        # audit, not explicitly named -- this panel's own docstring says it
        # deliberately mirrors the command palette / Find window, and had
        # the identical gap): the action is close_panel(), not a raw
        # self.hide() -- close_panel() also fires the _on_close callback and
        # returns focus to the canvas; skipping that would leave the panel
        # hidden but focus stranded and the caller's callback never run.
        attach_click_away_hide(self, self.close_panel)

        self.hide()

    # -- public surface --------------------------------------------------

    def refresh_repair_notice(self):
        """Show 'N emitter repairs this session', or nothing when N is zero.

        Reads the process-wide log so the number matches what the exporter
        actually recorded.  Never raises and never blocks the panel: a
        diagnostics view that a missing log file can break is worse than no
        notice at all.
        """
        try:
            from monolith_core.repair_log import session_log
            total = int(session_log().session_total)
        except Exception:
            total = 0
        try:
            if total <= 0:
                self.repair_notice.hide()
                self.repair_open_btn.hide()
                return
            self.repair_notice.setText(
                "%d emitter repair%s this session"
                % (total, "" if total == 1 else "s"))
            self.repair_notice.show()
            self.repair_open_btn.show()
        except Exception:
            pass

    def _open_repair_log(self):
        """Open the repair log in the platform's default handler."""
        try:
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices
            from monolith_core.repair_log import log_path
            path = log_path()
            if not path:
                return
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        except Exception:
            pass

    def set_jump_callback(self, cb):
        """Register ``cb(resolved_diagnostic)``, invoked when an anchored row is
        chosen, so the controller owns the canvas jump and the panel stays a
        pure view."""
        self._jump_cb = cb

    def set_close_callback(self, cb):
        """Register ``cb()``, invoked after the panel hides, so the controller
        can clear the canvas underlines when the user dismisses the list (one
        consistent 'diagnostics off' action)."""
        self._on_close = cb

    def set_busy(self, message):
        """Show the panel in a transient 'working' state (e.g. while the compile
        runs), clearing any previous rows."""
        self.list.clear()
        self._results = []
        self.header.setText(message)
        self._show()

    def set_results(self, resolved):
        """Populate the list from a list of ResolvedDiagnostic (controller order
        is preserved, then errors are floated above warnings above info for
        scanability).  Updates the header counts and shows the panel."""
        ordered = sorted(
            enumerate(resolved or []),
            key=lambda kv: (kv[1].severity_rank(), kv[0]))
        self._results = [d for _i, d in ordered]
        self.refresh_repair_notice()

        self.list.clear()
        for d in self._results:
            page = ("p.%d" % (d.page_idx + 1)) if d.page_idx is not None else ""
            item = QListWidgetItem(d.message)
            item.setData(_ROLE_SEVERITY, d.severity)
            item.setData(_ROLE_MESSAGE, d.message)
            item.setData(_ROLE_PAGE, page)
            item.setData(_ROLE_ANCHORED, bool(d.anchored))
            self.list.addItem(item)

        e = sum(1 for d in self._results if d.severity == "error")
        w = sum(1 for d in self._results if d.severity == "warning")
        i = sum(1 for d in self._results if d.severity == "info")
        if not self._results:
            self.header.setText("No problems found.")
        else:
            parts = []
            if e:
                parts.append("%d error%s" % (e, "" if e == 1 else "s"))
            if w:
                parts.append("%d warning%s" % (w, "" if w == 1 else "s"))
            if i:
                parts.append("%d info" % i)
            self.header.setText("  \u00b7  ".join(parts))

        if self._results:
            self.list.setCurrentRow(0)
        self._resize_list()
        self._show()

    def close_panel(self):
        """Hide the panel and return focus to the canvas."""
        self.hide()
        if self._on_close is not None:
            try:
                self._on_close()
            except Exception:
                pass
        if self._pv is not None:
            try:
                self._pv.setFocus()
            except Exception:
                pass

    def apply_theme(self):
        """Live theme switch: rebuild the chrome from the freshly rebound colour
        names and repaint (rows repaint through the delegate)."""
        self.setStyleSheet(_panel_qss())
        self.list.viewport().update()
        self.update()

    def was_moved_by_user(self):
        return self._user_moved

    # -- internals -------------------------------------------------------

    def _show(self):
        self.show()
        self.raise_()
        self._reposition()

    def _resize_list(self):
        """Size the list to its contents up to the visible-row cap, so a short
        result set makes a short window and a long one scrolls."""
        rows = self.list.count()
        if rows <= 0:
            self.list.setFixedHeight(0)
            return
        row_h = self.list.sizeHintForRow(0)
        if row_h <= 0:
            row_h = _DiagnosticRowDelegate._ROW_H
        visible = min(rows, _MAX_VISIBLE_ROWS)
        self.list.setFixedHeight(visible * row_h + 4)

    def _on_item_clicked(self, item):
        row = self.list.row(item)
        if row < 0 or row >= len(self._results):
            return
        self.list.setCurrentRow(row)
        d = self._results[row]
        if d.anchored and self._jump_cb is not None:
            try:
                self._jump_cb(d)
            except Exception:
                self._status("Diagnostics: jump failed")
        elif not d.anchored:
            self._status("Diagnostics: no source location for this item")

    def eventFilter(self, obj, event):
        if obj is self._scroll and event.type() in (QEvent.Resize, QEvent.Show):
            self._reposition()
            return False
        if obj is self.list and event.type() == QEvent.KeyPress:
            key = event.key()
            if key == Qt.Key_Escape:
                self.close_panel()
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                cur = self.list.currentItem()
                if cur is not None:
                    self._on_item_clicked(cur)
                return True
        return super().eventFilter(obj, event)

    # -- dragging --------------------------------------------------------

    # -- placement -------------------------------------------------------

    def reposition(self):
        """Public hook so the window can re-place the panel when the canvas
        resizes (parallels the Find window)."""
        self._reposition()

    def _reposition(self):
        park_top_right(self, self._scroll,
                       _RIGHT_MARGIN_PX, _TOP_MARGIN_PX, _EDGE_MARGIN_PX)

    def _status(self, msg):
        if self._status_setter is not None:
            try:
                self._status_setter(msg)
            except Exception:
                pass
