"""
monolith_qt.sidebar — the left-edge sliding command panel.

A 96px panel overlaid on the left edge of the window with a clickable tab that
slides it in and out (animated). The panel hosts the eleven-button command
stack — OPEN, SAVE, UNDO, REDO, PAGE, SYM, ZOOM, FIND, STAT, PDF, CLEAR — each
dispatching through the CommandRegistry by name and returning keyboard focus to
the page afterward (unless the command opts to keep focus via a keeps_focus
attribute, as Help does). The tab glyph flips between ">" (collapsed) and "<"
(expanded).

The panel and tab are children of a host widget (the window's central
container) and are positioned manually as an overlay; the window calls
reposition() on resize so the overlay tracks the window height. The slide is a
QPropertyAnimation over a single "offset" property (-96 hidden, 0 expanded) that
repositions both the panel and the tab together.
"""

from PySide6.QtCore import Qt, QObject, Property, QPropertyAnimation
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QPushButton, QVBoxLayout

# Studio palette tokens, imported from the core's single source of truth
# (monolith_core.models, which now sources colour from the active theme) so the
# sidebar follows the active theme instead of pinning its own copies. Imported
# from the models submodule directly -- these tokens are not on monolith_core's
# top-level export surface -- exactly as page_view.py and app.py pull studio
# tokens. For the Charcoal theme the values are identical, so nothing changes
# on screen.
from monolith_core.models import (
    STUDIO_RIBBON_BG,
    STUDIO_SIDEBAR_BG,
    STUDIO_SIDEBAR_TAB_BG,
    STUDIO_SIDEBAR_ARROW,
    STUDIO_SIDEBAR_ARROW_HOT,
    STUDIO_ACCENT,
)
from monolith_qt.focus_policy import disable_chrome_focus
from monolith_qt.ui_highlight import hover_bg

PANEL_W_PX = 96
PANEL_X_HIDDEN = -96
PANEL_X_EXPANDED = 0
ANIMATION_MS = 150
TAB_W_PX = 18
TAB_H_PX = 44
TAB_TOP_GAP_PX = 24      # tab/panel start this far below the ribbon (top inset)

# (display_label, command_name).
BUTTON_LABELS = (
    ("OPEN", "OPEN_DOC"),
    ("SAVE", "SAVE_DOC"),
    ("UNDO", "UNDO"),
    ("REDO", "REDO"),
    ("PAGE", "PAGE"),
    ("SYM", "SYM"),
    ("ZOOM", "ZOOM"),
    ("FIND", "FIND"),
    ("STAT", "STAT"),
    ("PDF", "EXPORT_PDF"),
    ("CLEAR", "CLEAR"),
)

def _panel_qss():
    """Sidebar panel/buttons stylesheet from current colour globals (rebuilt per
    call so a live theme switch yields fresh QSS; same string at construction)."""
    return (
    f"QFrame#SidebarPanel {{ background: {STUDIO_SIDEBAR_BG}; border: 0; }}"
    f"QPushButton#SidebarBtn {{ background: {STUDIO_RIBBON_BG};"
    f" color: {STUDIO_ACCENT}; border: 2px solid #000000;"
    f" padding: 5px 0; font-weight: bold; }}"
    # Hover is the shared elegant highlight (monolith_qt.ui_highlight): the soft
    # accent fade every ribbon button and drop menu uses, built from the CURRENT
    # accent so it honours the active theme -- Amber glows amber, Sapphire glows
    # blue.  The label keeps the accent colour of the rule above, exactly as a
    # ribbon button's does on hover, so the hovered button reads as the theme's
    # own glow rather than a theme-independent white flash.
    f"QPushButton#SidebarBtn:hover {{ background: {hover_bg(STUDIO_ACCENT)}; }}"
    )


def _tab_qss():
    """Sidebar tab stylesheet from current colour globals (see _panel_qss)."""
    return (
    f"QPushButton#SidebarTab {{ background: {STUDIO_SIDEBAR_TAB_BG};"
    f" color: {STUDIO_SIDEBAR_ARROW}; border: 0; font-weight: bold; }}"
    f"QPushButton#SidebarTab:hover {{ background: {hover_bg(STUDIO_ACCENT)};"
    f" color: {STUDIO_SIDEBAR_ARROW_HOT}; }}"
    )


class Sidebar(QObject):
    """Coordinator for the left-edge sliding panel and its tab."""

    def __init__(self, registry, page_view, host, top_inset_provider=None):
        super().__init__(host)
        self._reg = registry
        self._pv = page_view
        self._host = host
        self._top_inset_provider = top_inset_provider
        self._offset = float(PANEL_X_HIDDEN)
        self._host_h = host.height() if host is not None else 0
        self._top_inset = self._read_top_inset()

        # The panel.
        self._panel = QFrame(host)
        self._panel.setObjectName("SidebarPanel")
        self._panel.setStyleSheet(_panel_qss())
        col = QVBoxLayout(self._panel)
        col.setContentsMargins(8, 8, 8, 8)
        col.setSpacing(8)
        self._buttons = {}
        for label, command_name in BUTTON_LABELS:
            btn = QPushButton(label)
            btn.setObjectName("SidebarBtn")
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFont(QFont("Helvetica", 10, QFont.Bold))
            btn.clicked.connect(
                lambda _checked=False, n=command_name: self._dispatch(n))
            col.addWidget(btn)
            self._buttons[label] = btn
        col.addStretch(1)

        # The clickable tab.
        self._tab = QPushButton(">", host)
        self._tab.setObjectName("SidebarTab")
        self._tab.setStyleSheet(_tab_qss())
        self._tab.setCursor(Qt.PointingHandCursor)
        self._tab.setFont(QFont("Helvetica", 13, QFont.Bold))
        self._tab.clicked.connect(self._on_tab_click)

        # Slide animation over the offset property.
        self._anim = QPropertyAnimation(self, b"offset")
        self._anim.setDuration(ANIMATION_MS)
        # P2-N-10 (2026-09-12 audit fix): connected once, here, for the
        # object's whole life -- see _animate_to's own comment for why
        # reconnecting per call was both unnecessary and the source of a
        # RuntimeWarning. Verified live that QPropertyAnimation.stop()
        # (called at the top of _animate_to, e.g. when a click reverses a
        # still-running slide) never itself emits finished, so this single
        # connection fires _refresh_tab_glyph exactly once per animation
        # that actually completes, never on a stop()-interrupted one.
        self._anim.finished.connect(self._refresh_tab_glyph)

        self._apply_geometry()
        self._panel.show()
        self._tab.show()
        self._raise()

        # Mouse-driven chrome: neither the slide-out command buttons nor the
        # edge tab should take the keyboard off the page. The panel holds the
        # command buttons; the tab is a standalone button parented to the host,
        # so both roots are swept.
        disable_chrome_focus(self._panel)
        disable_chrome_focus(self._tab)

    # -- offset property (drives the slide) ----------------------------

    def _get_offset(self):
        return self._offset

    def _set_offset(self, value):
        self._offset = float(value)
        self._apply_geometry()

    offset = Property(float, _get_offset, _set_offset)

    # -- geometry ------------------------------------------------------

    def _read_top_inset(self):
        """The vertical inset (px) below which the overlay must sit so it
        clears the ribbon. Supplied by the window as the live ribbon height."""
        if self._top_inset_provider is None:
            return 0
        try:
            return max(0, int(self._top_inset_provider()))
        except Exception:
            return 0

    def apply_theme(self):
        """Live-theme hook. Rebind this module's colour globals from the
        refreshed models values and re-apply the panel and tab stylesheets (their
        object-name selectors recolour the panel, its buttons, and the tab). Same
        styling construction performs, so the result matches a relaunch."""
        from monolith_qt import theme_runtime as _tr
        _tr.rebind_color_globals(globals())
        try:
            self._panel.setStyleSheet(_panel_qss())
            self._panel.update()
        except Exception:
            pass
        try:
            self._tab.setStyleSheet(_tab_qss())
            self._tab.update()
        except Exception:
            pass

    def reposition(self):
        """Re-read the host height and ribbon inset, then re-place the
        overlay. Called by the window on resize / show."""
        if self._host is not None:
            self._host_h = self._host.height()
        self._top_inset = self._read_top_inset()
        self._apply_geometry()
        self._raise()

    def _apply_geometry(self):
        x = int(round(self._offset))
        top = self._top_inset
        self._panel.setGeometry(
            x, top, PANEL_W_PX, max(0, self._host_h - top))
        self._tab.setGeometry(
            x + PANEL_W_PX, top + TAB_TOP_GAP_PX, TAB_W_PX, TAB_H_PX)

    def _raise(self):
        try:
            self._panel.raise_()
            self._tab.raise_()
        except Exception:
            pass

    # -- public state --------------------------------------------------

    def is_expanded(self):
        return self._offset >= PANEL_X_EXPANDED - 0.5

    def set_chrome_visible(self, on):
        """Show or hide the sidebar's on-screen chrome -- the slide panel and its
        edge tab -- as one unit. Used by Focus mode to clear the
        left-edge chrome for a distraction-free view and restore it on exit.

        Hiding leaves the slide offset and geometry untouched, so showing again
        returns the panel and tab to exactly their prior expanded/collapsed
        position; the window re-runs ``reposition`` after showing to correct for
        any resize that happened while they were hidden. Guarded per widget and
        idempotent."""
        show = bool(on)
        try:
            self._panel.setVisible(show)
        except Exception:
            pass
        try:
            self._tab.setVisible(show)
        except Exception:
            pass
        if show:
            self._raise()

    # -- dispatch ------------------------------------------------------

    def _dispatch(self, command_name):
        if self._reg is not None:
            self._reg.dispatch(command_name)
        # Return focus to the page unless the command keeps focus (e.g. Help).
        cmd = self._reg.get(command_name) if self._reg is not None else None
        if cmd is None or not getattr(cmd, "keeps_focus", False):
            if self._pv is not None:
                self._pv.setFocus()

    # -- animation -----------------------------------------------------

    def _on_tab_click(self):
        if self._offset <= PANEL_X_HIDDEN + 0.5:
            self._animate_to(PANEL_X_EXPANDED)
        elif self._offset >= PANEL_X_EXPANDED - 0.5:
            self._animate_to(PANEL_X_HIDDEN)
        # else: mid-animation — swallow the click.

    def _animate_to(self, target_x):
        self._anim.stop()
        self._raise()
        self._anim.setStartValue(self._offset)
        self._anim.setEndValue(float(target_x))
        self._anim.start()

    def _refresh_tab_glyph(self):
        self._tab.setText("<" if self.is_expanded() else ">")
