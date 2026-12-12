"""
monolith_qt.assistant_dock -- the right-edge sliding Research Assistant panel.

The mirror image of monolith_qt.sidebar for the RIGHT edge: the existing
AssistantPanel (the research/citation view) is hosted inside a container that
slides in and out from the right, driven by a clickable edge tab labelled
"Research Assistant" (two stacked words, read left-to-right) rather than the
sidebar's ">"/"<" glyph.
It starts COLLAPSED, so a first launch shows only the tab; clicking it slides
the panel open, clicking again slides it closed.

Architecture (identical discipline to Sidebar, so the two edges behave the
same and there is one pattern to maintain):
  - The panel container and the tab are children of the window's central
    container and are positioned manually as an overlay; the window calls
    reposition() on resize/show so the overlay tracks the window size.
  - The slide is a QPropertyAnimation over a single "offset" property. Because
    this is the RIGHT edge, offset is measured as how far the panel's left edge
    sits INSIDE the host's right edge: 0 == fully hidden (only the tab shows,
    hanging off the panel's left), PANEL_W_PX == fully expanded.
  - The panel is re-parented OUT of the old QSplitter by app.py and handed to
    this dock; AssistantPanel itself is unchanged. This dock owns only chrome
    (placement, slide, tab) and never touches the panel's contents or the
    controller.

This module imports no Qt-free engine state beyond the shared studio colour
tokens (exactly as sidebar.py does) and the AssistantPanel it is handed; it
adds no new cross-subsystem knowledge.
"""

from PySide6.QtCore import Qt, QObject, Property, QPropertyAnimation
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame, QPushButton, QVBoxLayout, QStyle, QApplication,
)

from monolith_core.models import (
    STUDIO_SIDEBAR_BG,
    STUDIO_SIDEBAR_TAB_BG,
    STUDIO_SIDEBAR_ARROW_HOT,
    STUDIO_ACCENT,
)
from monolith_qt.focus_policy import disable_chrome_focus
from monolith_qt.ui_highlight import hover_bg

# The tab carries the two words "Research" / "Assistant" stacked on two
# horizontal lines (read left-to-right), so it is a compact rectangle rather
# than the sidebar's thin vertical arrow strip.
TAB_W_PX = 64
TAB_H_PX = 50
TAB_TOP_GAP_PX = 24      # tab starts this far below the ribbon (top inset)
ANIMATION_MS = 150

# offset semantics (RIGHT edge): how many px of the panel are revealed inside
# the host's right edge. 0 hidden, PANEL_W_PX expanded.
OFFSET_HIDDEN = 0.0


def _panel_qss():
    """Dock container stylesheet from current colour globals (rebuilt per call
    so a live theme switch yields fresh QSS; same string at construction). The
    hosted AssistantPanel keeps its own stylesheet; this only styles the
    container frame the panel sits in."""
    return f"QFrame#AssistantDockPanel {{ background: {STUDIO_SIDEBAR_BG}; border: 0; }}"


def _tab_qss():
    """Right-edge tab stylesheet from current colour globals (see _panel_qss).
    Pure-white bold text on the near-black tab for maximum contrast, centred,
    with a sapphire accent stripe on the LEFT edge -- the edge that faces the
    page -- both to read as an elegant handle and to visually separate the tab
    from the document behind it. Hover brightens the text over the shared
    accent glow every other piece of chrome uses."""
    return (
        f"QPushButton#AssistantDockTab {{ background: {STUDIO_SIDEBAR_TAB_BG};"
        f" color: #FFFFFF; border: 0; border-left: 3px solid {STUDIO_ACCENT};"
        f" font-weight: bold; padding: 8px 6px; text-align: center; }}"
        f"QPushButton#AssistantDockTab:hover {{"
        f" background: {hover_bg(STUDIO_ACCENT)};"
        f" color: {STUDIO_SIDEBAR_ARROW_HOT}; }}"
    )


class AssistantDock(QObject):
    """Coordinator for the right-edge sliding Research Assistant panel and its
    tab. Constructed with the already-built AssistantPanel widget, which it
    re-parents into its own sliding container."""

    def __init__(self, panel, host, top_inset_provider=None,
                 scroll=None, page_rail=None):
        super().__init__(host)
        self._panel = panel
        self._host = host
        self._top_inset_provider = top_inset_provider
        # The document scroll area and the page-rail strip, read (never
        # controlled) purely to measure how far in from the host's right edge
        # the tab and panel must sit so they clear the vertical scrollbar and,
        # when it is showing, the page rail -- see _right_inset. The dock owns
        # only its own chrome geometry; these are measurement references, not a
        # new control relationship over either widget.
        self._scroll = scroll
        self._page_rail = page_rail
        # Panel width comes from the panel's own minimum, the single source of
        # truth for how wide the research view wants to be (PANEL_MIN_W_PX).
        try:
            self._panel_w = max(1, int(panel.minimumWidth()))
        except Exception:
            self._panel_w = 300
        self._offset = float(OFFSET_HIDDEN)   # start COLLAPSED
        self._host_h = host.height() if host is not None else 0
        self._top_inset = self._read_top_inset()

        # The sliding container that holds the research panel.
        self._container = QFrame(host)
        self._container.setObjectName("AssistantDockPanel")
        self._container.setStyleSheet(_panel_qss())
        col = QVBoxLayout(self._container)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        self._panel.setParent(self._container)
        col.addWidget(self._panel)

        # The clickable edge tab, on the RIGHT edge: the two words "Research"
        # and "Assistant" stacked on two horizontal lines, read left-to-right.
        self._tab = QPushButton("Research\nAssistant", host)
        self._tab.setObjectName("AssistantDockTab")
        self._tab.setStyleSheet(_tab_qss())
        self._tab.setCursor(Qt.PointingHandCursor)
        self._tab.setFont(QFont("Helvetica", 8, QFont.Bold))
        self._tab.clicked.connect(self._on_tab_click)

        # Slide animation over the offset property.
        self._anim = QPropertyAnimation(self, b"offset")
        self._anim.setDuration(ANIMATION_MS)

        self._apply_geometry()
        self._container.show()
        self._tab.show()
        self._raise()

        # Mouse-driven chrome must never steal the keyboard from the page --
        # but the hosted panel DOES accept typing (its search box), so only the
        # tab is focus-swept, never the panel container. This mirrors how the
        # sidebar sweeps its own tab while leaving genuine inputs alone.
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
        if self._top_inset_provider is None:
            return 0
        try:
            return max(0, int(self._top_inset_provider()))
        except Exception:
            return 0

    def apply_theme(self):
        """Live-theme hook, mirroring Sidebar.apply_theme: rebind colour globals
        and re-apply the container and tab stylesheets. The hosted AssistantPanel
        re-styles itself through its own apply_theme (the window calls it in the
        same live-switch sweep), so this only recolours the dock chrome."""
        from monolith_qt import theme_runtime as _tr
        _tr.rebind_color_globals(globals())
        try:
            self._container.setStyleSheet(_panel_qss())
            self._container.update()
        except Exception:
            pass
        try:
            self._tab.setStyleSheet(_tab_qss())
            self._tab.update()
        except Exception:
            pass

    def reposition(self):
        """Re-read host height and ribbon inset, then re-place the overlay.
        Called by the window on resize / show, exactly like Sidebar.reposition."""
        if self._host is not None:
            self._host_h = self._host.height()
        self._top_inset = self._read_top_inset()
        self._apply_geometry()
        self._raise()

    def _scrollbar_extent(self):
        """The vertical scrollbar's width in px, read live from the active Qt
        style (PM_ScrollBarExtent) -- never hardcoded, since it varies by
        platform and theme. Falls back to the style default via a throwaway
        QApplication.style() query, then to 0 only if even that is
        unavailable (a headless edge case), so a missing metric can never
        crash placement."""
        try:
            style = None
            if self._scroll is not None:
                style = self._scroll.style()
            if style is None:
                app = QApplication.instance()
                style = app.style() if app is not None else None
            if style is None:
                return 0
            return max(0, int(style.pixelMetric(QStyle.PM_ScrollBarExtent)))
        except Exception:
            return 0

    def _right_inset(self):
        """How many px in from the host's right edge the dock chrome must sit
        so it clears the document's own right-edge furniture: the vertical
        scrollbar always, plus the page-rail strip's width whenever the rail
        is currently visible. Recomputed on every placement, so toggling the
        rail on or off at runtime keeps the tab correctly outside the
        scrollable content region either way."""
        inset = self._scrollbar_extent()
        rail = self._page_rail
        if rail is not None:
            try:
                if rail.isVisible():
                    inset += max(0, int(rail.width()))
            except Exception:
                pass
        return inset

    def _apply_geometry(self):
        top = self._top_inset
        h = max(0, self._host_h - top)
        host_w = self._host.width() if self._host is not None else 0
        # Right edge of the region the dock may occupy: inset from the host's
        # true right edge by the scrollbar (and the page rail when shown), so
        # neither the tab nor the expanded panel ever overlaps them.
        right_edge = host_w - self._right_inset()
        rev = int(round(self._offset))   # revealed width inside that edge
        # The panel container's left edge sits `rev` px in from that inset
        # right edge: at rev == 0 it is fully off to the right (hidden), at
        # rev == panel_w it is fully on-screen against the scrollbar's left.
        panel_x = right_edge - rev
        self._container.setGeometry(panel_x, top, self._panel_w, h)
        # The tab hangs off the panel's LEFT edge, so it stays visible when the
        # panel is hidden (collapsed: the tab sits just left of the inset right
        # edge, clear of the scrollbar) and rides the panel's left edge as it
        # slides open.
        self._tab.setGeometry(
            panel_x - TAB_W_PX, top + TAB_TOP_GAP_PX, TAB_W_PX, TAB_H_PX)

    def _raise(self):
        try:
            self._container.raise_()
            self._tab.raise_()
        except Exception:
            pass

    # -- public state --------------------------------------------------

    def is_expanded(self):
        return self._offset >= self._panel_w - 0.5

    def set_chrome_visible(self, on):
        """Show or hide the dock's on-screen chrome -- the sliding panel
        container and its edge tab -- as one unit. Used by Focus mode to clear
        the right-edge chrome and restore it on exit, mirroring Sidebar's method
        of the same name exactly. Hiding leaves the slide offset untouched, so
        showing again returns the panel and tab to their prior
        expanded/collapsed position; the window re-runs reposition after showing
        to correct for any resize that happened while hidden. Guarded per widget
        and idempotent."""
        show = bool(on)
        try:
            self._container.setVisible(show)
        except Exception:
            pass
        try:
            self._tab.setVisible(show)
        except Exception:
            pass
        if show:
            self._raise()

    # -- animation -----------------------------------------------------

    def _on_tab_click(self):
        if self._offset <= OFFSET_HIDDEN + 0.5:
            self._animate_to(self._panel_w)
        elif self._offset >= self._panel_w - 0.5:
            self._animate_to(OFFSET_HIDDEN)
        # else: mid-animation -- swallow the click.

    def _animate_to(self, target):
        self._anim.stop()
        self._raise()
        self._anim.setStartValue(self._offset)
        self._anim.setEndValue(float(target))
        self._anim.start()
