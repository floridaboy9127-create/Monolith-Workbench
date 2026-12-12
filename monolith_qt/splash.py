"""monolith_qt.splash -- the startup splash that doubles as the welcome page.

A frameless window that appears the instant the app starts (so launch never
looks like nothing is happening) and then, once the app has loaded behind it,
EXPANDS to full screen and becomes the welcome page instead of fading away. It
imports ONLY light Qt modules (no monolith_core, no app), so the launcher can
put it on screen BEFORE the heavier import chain runs.

Lifecycle, driven by the launcher:
    splash = MonolithSplash()
    splash.show()
    splash.play_intro(app)                 # force first paint (card visible)
    splash.expand_to_welcome(app, startup_ready=False)  # begin the welcome
    ... app loads behind it while the welcome remains visible ...
    splash.set_welcome_callbacks(on_new, on_existing, on_close)
    splash.set_startup_ready(True)             # enable project entry controls

The card is forced on screen before the heavier import.  As soon as the launch
coordinator exists it starts the welcome expansion, then keeps that page painting
while Qt-free TeX discovery runs.  Project-entry controls become active only when
the hidden editor and its command layer are complete. ``fade_out`` is retained
for any caller that still dismisses the splash the old way (e.g. a launch path
with no welcome).

Presentation only: the splash owns NO project logic. ``expand_to_welcome`` is
handed three zero-argument callbacks -- ``on_new`` (Open New Project),
``on_existing`` (Open Existing Project) and ``on_close`` (the X) -- supplied by
the launcher, which dispatches the real NEW_DOC / OPEN_DOC commands and reveals
the editor. The splash never imports the command layer or touches the document.

Visual scheme: the welcome banner (the Monolith Workbench wordmark and tagline
on a transparent field) is drawn aspect-fit and centred on a charcoal frame,
with the two project buttons placed as a centred row just below it. The card
during load and the full-screen welcome are the same banner at different sizes,
so the identity is consistent from the first frame. If the banner cannot be
loaded the page still works: it falls back to the charcoal frame with the buttons
and X, so a missing asset can never break the launch.
"""

import math
import os
import time

from PySide6.QtCore import (
    Qt, QRectF, QVariantAnimation, QPropertyAnimation, QEasingCurve,
)
from PySide6.QtGui import (
    QColor, QFont, QPainter, QPixmap, QGuiApplication,
    QTextBlockFormat, QTextCharFormat, QTextCursor,
)
from PySide6.QtWidgets import (
    QWidget, QPushButton, QLabel, QGraphicsOpacityEffect, QTextEdit,
    QVBoxLayout,
)

from monolith_qt.motion import EASING, FADE_MS, motion_enabled
from monolith_qt.ui_banner import UiBanner

# The welcome banner, resolved next to this module so it loads regardless of the
# working directory. Replacing the banner is a drop-in file swap.
_IMAGE_NAME = "splash_monolith.png"

# The charcoal frame the artwork is centred on (matches the artwork's own dark
# field, so the letterbox margins read as one surface with the page).
_FRAME_BG = QColor(6, 12, 26)

# Banner intrinsic size (px). Used only as the fallback aspect when the asset
# cannot be loaded, so the controls still land in the same relative place; with
# the asset present the banner's own pixel size drives the fit (see _art_rect).
_ART_W, _ART_H = 2268.0, 772.0

# Welcome-page banner sizing. The banner is drawn aspect-preserved and centred on
# both axes, fitted so it occupies at most this fraction of the frame's width and
# height (whichever binds first), leaving clear air on every side. The banner's
# own breathing room (the transparent margin baked into the asset) sits inside
# this rect.
_BANNER_W_FRAC = 0.72
_BANNER_H_FRAC = 0.42

# Welcome controls are frame-relative chrome placed BELOW the centred banner --
# NOT anchored to the artwork -- so they stay correctly placed and legible for a
# banner of any shape. Every size derives from the window's SHORTER side (stable
# across aspect ratios, the same source the X button uses) and is clamped.
_BTN_H_SHORT_FRAC = 0.044        # button height / shorter side
_BTN_W_SHORT_FRAC = 0.24         # button width  / shorter side
_BTN_GAP_SHORT_FRAC = 0.03       # horizontal gap between the two buttons
_BTN_BELOW_SHORT_FRAC = 0.05     # gap from the banner's bottom to the button row
_BTN_LABEL_SHORT_FRAC = 0.017    # label point size / shorter side
_BTN_BORDER_SHORT_FRAC = 0.0019  # border width / shorter side
_BTN_RADIUS_SHORT_FRAC = 0.014   # corner radius / shorter side
_BTN_H_MIN, _BTN_H_MAX = 34, 60
_BTN_W_MIN, _BTN_W_MAX = 180, 340
_BTN_LABEL_MIN, _BTN_LABEL_MAX = 11, 22

# Button + X colours, matched to the artwork's periwinkle accent (NOT the editor
# theme): the artwork is fixed, so its controls read against the art.
_BTN_BG = "rgba(18, 30, 58, 210)"
_BTN_BG_HOVER = "rgba(30, 48, 88, 235)"
_BTN_BORDER = "rgb(120, 172, 255)"
_BTN_TEXT = "rgb(170, 205, 255)"
_BTN_TEXT_HOVER = "rgb(214, 230, 255)"

# The secondary "Introduction" control sits on its own row, centred below the two
# entry buttons. It is a GHOST button: a near-transparent dark fill with a dim
# border and muted text, so it reads clearly as a secondary "more info" affordance
# without competing with the two bright entry points above it. Its own metrics are
# derived from the shorter side (like every other control) and clamped; it is
# narrower and a little shorter than the entry buttons so its secondary weight is
# obvious at any window size.
_INTRO_W_SHORT_FRAC = 0.155      # intro-button width / shorter side
_INTRO_H_SHORT_FRAC = 0.036      # intro-button height / shorter side
_INTRO_BELOW_SHORT_FRAC = 0.028  # gap from the entry-button row to the intro row
_INTRO_W_MIN, _INTRO_W_MAX = 120, 220
_INTRO_H_MIN, _INTRO_H_MAX = 26, 46
_INTRO_BTN_BG = "rgba(10, 18, 38, 120)"
_INTRO_BTN_BG_HOVER = "rgba(22, 36, 70, 190)"
_INTRO_BTN_BORDER = "rgba(120, 172, 255, 130)"
_INTRO_BTN_TEXT = "rgba(180, 205, 245, 205)"
_INTRO_BTN_TEXT_HOVER = "rgb(214, 230, 255)"

# The introduction PAGE: an opaque, theme-dark full-window overlay shown over the
# welcome when Introduction is pressed, with a scrollable reading pane and a Back
# control. Its panel reuses the exact centred pretransition splash-card geometry,
# so the Introduction returns to the same physical footprint instead of becoming
# another nearly full-screen page. Colours match the charcoal welcome, not the
# editor theme (the splash predates the app's theming).
_INTRO_PAGE_BG = "rgb(11, 17, 33)"
_INTRO_PANEL_BG = "rgba(16, 26, 50, 235)"
_INTRO_PANEL_BORDER = "rgba(120, 172, 255, 90)"
_INTRO_PAGE_TEXT = "rgb(206, 220, 246)"
_INTRO_FONT_FAMILIES = ("Segoe UI", "Arial", "sans-serif")
_INTRO_BODY_PT = 12
_INTRO_PARAGRAPH_GAP_PT = 6
_INTRO_LINE_HEIGHT_PERCENT = 110
_INTRO_BRAND_HEIGHT = 64
_INTRO_PANEL_SPACING = 8
_INTRO_PANEL_MARGINS = (24, 12, 24, 12)
_INTRO_DOCUMENT_MARGIN = 4.0

# --- card size, in inches (edit to resize) --------------------------------
# The load-phase card. The banner is drawn aspect-fit and centred inside it, so a
# banner of any shape shows whole on the charcoal card (letterboxed on the
# charcoal frame when its aspect differs from the card's).
_WIDTH_INCHES = 9.0
_HEIGHT_INCHES = 6.0

# Animation timings (seconds), driven on the event loop. The expansion grows the
# painted artwork from the card's rect to the full-screen aspect-fit rect; the
# reveal then fades the buttons + X in AFTER the expansion completes.
# The welcome transition is the deliberate visual cover for cold-start work.
# Keep the complete bloom-plus-control reveal inside the product's stated
# 1.5–2.0 second envelope; readiness itself remains event-driven below.
_EXPAND_S = 1.48
_REVEAL_S = 0.32


# The introduction page's text, rendered as Markdown in the reading pane. This is
# the fixed welcome-screen introduction; it carries no project or editor state, so
# it lives here as static presentation content, consistent with the splash owning
# no logic beyond display.
_INTRO_MARKDOWN = """\
Welcome to Monolith Workbench, a purpose-built authoring and publishing workspace for technical, academic, and professional documents. It brings writing, formatting, mathematics, visual content, references, and page construction into one application, providing a consistent environment from the first draft to the finished document.

Work directly on a visual page while controlling typography, spacing, margins, styles, and overall layout. Add equations, tables, diagrams, charts, text boxes, images, and supporting material without leaving the project or rebuilding your work in separate programs.

Monolith offers accessible tools for everyday editing alongside advanced capabilities for demanding documents. LaTeX blocks, package support, source validation, structured project files, and publication tools provide additional control when the standard visual workflow is not enough. Your project remains editable as it develops and can be prepared for polished PDF output.

The goal of Monolith is to make complex document creation more unified, efficient, and dependable. It keeps writing, technical content, and presentation connected while leaving every important creative and editorial decision in your hands. Open the Workbench and try it out for yourself.
"""


class _IntroBrandLockup(QWidget):
    """Introduction host for the canonical main-interface wordmark.

    The two-line name and tagline remain one authoritative image component.
    ``UiBanner`` owns asset loading and high-DPI aspect-preserving rendering;
    this host only gives that shared component a stable place in the page.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFixedHeight(_INTRO_BRAND_HEIGHT)
        self.banner = UiBanner(self)
        self.banner.setAccessibleName("Monolith Workbench")
        self.banner.setAccessibleDescription(
            "Built for technical documents.")

    def _fit_banner(self):
        self.banner.fit_into(0, 0, self.width(), self.height())

    def resizeEvent(self, event):
        self._fit_banner()
        super().resizeEvent(event)

    def showEvent(self, event):
        self._fit_banner()
        super().showEvent(event)


class MonolithSplash(QWidget):
    def __init__(self):
        super().__init__(
            None,
            Qt.SplashScreen | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)

        # The window is a per-pixel-alpha surface sized to the FULL screen ONCE,
        # here, and NEVER resized again. During load only a small centred CARD
        # region is painted (charcoal + banner); everything outside the card is
        # transparent, so the load splash reads as a card floating on the desktop
        # exactly as before. The welcome expansion then grows the PAINTED charcoal
        # region to fill the (already full-screen) window -- it does NOT resize
        # the window. That is the fix for the transition glitch: growing the
        # window meant the compositor briefly showed the enlarged window before Qt
        # could paint the new area, so the desktop showed through the region the
        # window had just grown into. With the window already at full size there
        # is no newly-exposed region, so the desktop can never appear mid-grow.
        self._card_w, self._card_h = self._target_size()
        # Charcoal-region regime: False during load (charcoal == the centred card
        # rect), True from the welcome expansion onward (charcoal == the whole
        # window). paintEvent fills exactly this region; outside it is transparent.
        self._frame_full = False
        self._progress = 1.0          # retained for set_progress / play_intro;
                                      # the image-backed paint always fills, so
                                      # the card is visible from the first paint.
        self._pixmap = self._load_pixmap()

        # Welcome-mode state and callbacks (populated by expand_to_welcome).
        self._welcome_active = False
        self._on_new = None
        self._on_existing = None
        self._on_close = None
        self._startup_ready = True
        self._project_entry_ready = True
        self._close_ready = True

        # Expansion-animation state. ``_expand_art_rect`` overrides where the
        # artwork is painted WHILE the expansion animation runs: None means the
        # steady aspect-fit rect (``_art_rect``) is used, so nothing changes once
        # the animation is done. The start/end rects and the two animations are
        # held so they survive as instance state until the event loop advances
        # them (the animations play under app.exec(), so a local reference would
        # be collected before they run).
        self._expand_art_rect = None
        self._expand_start_rect = None
        self._expand_end_rect = None
        self._expand_anim = None
        self._reveal_anim = None

        # The welcome controls live on a transparent child container so a single
        # opacity effect can fade them in as a group after the expansion. Created
        # now (hidden) so their wiring exists; positioned in _layout_welcome and
        # shown by expand_to_welcome.
        self._welcome = QWidget(self)
        self._welcome.setAttribute(Qt.WA_TranslucentBackground, True)
        self._welcome_effect = QGraphicsOpacityEffect(self._welcome)
        self._welcome_effect.setOpacity(0.0)
        self._welcome.setGraphicsEffect(self._welcome_effect)

        self._btn_new = QPushButton("Open New Project", self._welcome)
        self._btn_existing = QPushButton("Open Existing Project", self._welcome)
        self._btn_close = QPushButton("\u2715", self._welcome)   # the X
        # Secondary ghost control on its own row below the two entry buttons.
        self._btn_intro = QPushButton("Introduction", self._welcome)
        # A presentation-only progress line in the natural gap between the
        # banner and project buttons.  The startup coordinator uses it after a
        # project choice is queued; it owns no lifecycle logic.
        self._startup_status = QLabel("", self._welcome)
        self._startup_status.setAlignment(Qt.AlignCenter)
        self._startup_status.setAccessibleName("Startup status")
        self._startup_status.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._startup_status.hide()
        for b in (self._btn_new, self._btn_existing, self._btn_close,
                  self._btn_intro):
            b.setCursor(Qt.PointingHandCursor)
            b.setFocusPolicy(Qt.StrongFocus)
        self._btn_new.clicked.connect(self._fire_new)
        self._btn_existing.clicked.connect(self._fire_existing)
        self._btn_close.clicked.connect(self._fire_close)
        self._btn_intro.clicked.connect(self._open_intro)

        # The Introduction page is presentation-only and is not needed to put
        # the first splash frame on screen.  Build its QTextEdit/Markdown tree on
        # first use instead of charging that work to every launch.
        self._intro = None
        self._intro_panel = None
        self._intro_brand = None
        self._intro_text = None
        self._btn_intro_back = None
        self._intro_effect = None
        self._intro_animation = None

        # Initial style for the (still hidden) controls; re-resolved from the
        # window's shorter side in _layout_welcome before they are ever shown.
        self._apply_button_style(15, 2, 15)
        self._welcome.hide()

        self._fit_full_screen()

    # -- asset -------------------------------------------------------------

    def _load_pixmap(self):
        """Load the welcome artwork once. Returns a non-null QPixmap, or None if
        the asset is missing/unreadable (the page then falls back to the charcoal
        frame with the buttons and X). Fully guarded and resolved next to this
        module, so a load failure or an odd working directory can never break the
        splash."""
        try:
            path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), _IMAGE_NAME)
            if os.path.isfile(path):
                pm = QPixmap(path)
                if not pm.isNull():
                    return pm
        except Exception:
            pass
        return None

    # -- geometry ----------------------------------------------------------

    def _target_size(self):
        """Convert the requested inches to pixels via the screen's DPI, then
        clamp so the card never exceeds the available screen."""
        w_px, h_px = 864, 576         # safe fallback (~9 x 6 in at 96 dpi)
        try:
            screen = QGuiApplication.primaryScreen()
            dpi = float(screen.logicalDotsPerInch()) or 96.0
            w_px = int(round(_WIDTH_INCHES * dpi))
            h_px = int(round(_HEIGHT_INCHES * dpi))
            avail = screen.availableGeometry()
            w_px = min(w_px, int(avail.width() * 0.92))
            h_px = min(h_px, int(avail.height() * 0.92))
        except Exception:
            pass
        return max(360, w_px), max(240, h_px)

    def _fit_full_screen(self):
        """Size the window to the whole available screen ONCE, at construction.
        The window is never resized after this; the welcome expansion grows only
        the painted charcoal region, so no resize gap can ever expose the
        desktop. Guarded so a display quirk can never strand the launch."""
        try:
            self.setGeometry(self._screen_rect())
        except Exception:
            pass

    def _card_rect(self):
        """The centred load-CARD rectangle inside the full-screen window, in
        widget pixels: card size (``_target_size``) centred on both axes and
        clamped to the window. This is the charcoal region painted during load
        and the box the load banner is aspect-fit inside, so the load splash
        looks like a card of the same size as before -- now floating on a
        transparent full-screen surface instead of being a card-sized window."""
        cw = float(self.width())
        ch = float(self.height())
        bw = float(min(self._card_w, self.width()))
        bh = float(min(self._card_h, self.height()))
        return QRectF((cw - bw) / 2.0, (ch - bh) / 2.0, bw, bh)

    def _screen_rect(self):
        """The full-screen target for the welcome expansion: the primary
        screen's available work area (excludes the taskbar so the X and buttons
        are never clipped). Falls back to the current geometry on any failure."""
        try:
            return QGuiApplication.primaryScreen().availableGeometry()
        except Exception:
            return self.geometry()

    def _art_rect(self):
        """The banner's rectangle inside the widget, scaled UNIFORMLY (one factor
        for both axes, so the banner is never stretched) and centred on both axes.
        Returns (x, y, w, h, scale) in widget pixels; x/y are never negative
        because both regimes below FIT the banner inside the widget.

        Two regimes, chosen live from the current widget size so the result is
        adaptive to ANY screen or window size:
          * load card (``_welcome_active`` False): aspect-FIT (``min`` ratio) --
            the whole banner shows, letterboxed on the charcoal frame.
          * full-screen welcome (``_welcome_active`` True): aspect-FIT to a
            fraction of the frame (``_BANNER_W_FRAC`` x ``_BANNER_H_FRAC``,
            whichever binds first), so the banner is centred with clear air on
            every side rather than filling the screen.
        With no banner loaded, the banner's aspect is assumed so the controls
        still land in the same relative place."""
        cw = float(self.width())
        ch = float(self.height())
        if cw <= 0.0 or ch <= 0.0:
            return 0.0, 0.0, 0.0, 0.0, 0.0
        if self._pixmap is not None:
            pw = float(self._pixmap.width())
            ph = float(self._pixmap.height())
        else:
            pw, ph = _ART_W, _ART_H
        if pw <= 0.0 or ph <= 0.0:
            return 0.0, 0.0, 0.0, 0.0, 0.0
        if self._welcome_active:
            # Full-screen welcome: aspect-fit to a fraction of the whole window,
            # centred on both axes.
            scale = min((cw * _BANNER_W_FRAC) / pw, (ch * _BANNER_H_FRAC) / ph)
            w = pw * scale
            h = ph * scale
            return (cw - w) / 2.0, (ch - h) / 2.0, w, h, scale
        # Load card: aspect-fit inside the centred CARD rect, letterboxed on the
        # charcoal card, so the load splash matches the former card-sized window.
        card = self._card_rect()
        scale = min(card.width() / pw, card.height() / ph)
        w = pw * scale
        h = ph * scale
        return (card.x() + (card.width() - w) / 2.0,
                card.y() + (card.height() - h) / 2.0, w, h, scale)

    def _x_button_diam(self):
        """Diameter (px) of the round close button, adaptive to the window's
        SHORTER side (stable across aspect ratios -- an ultrawide never inflates
        it) and clamped to a sensible range. Single source consulted by both the
        geometry (``_layout_welcome``) and the circular border-radius
        (``_apply_button_style``) so the button is always a true circle."""
        short = min(float(self.width()), float(self.height()))
        if short <= 0.0:
            return 40.0
        return max(34.0, min(64.0, float(round(short * 0.05))))

    # -- welcome controls --------------------------------------------------

    def _layout_welcome(self):
        """Size the control container to the whole widget, place the two project
        buttons as a horizontally-centred row a fixed gap BELOW the centred
        banner, and pin the X to the window corner. Button sizes derive from the
        window's SHORTER side (stable across aspect ratios), independent of the
        banner's shape. Idempotent; safe to call on every resize and after the
        expansion."""
        self._welcome.setGeometry(self.rect())
        x, y, w, h, _scale = self._art_rect()
        if w <= 0.0 or h <= 0.0:
            return
        fw = float(self.width())
        fh = float(self.height())
        short = min(fw, fh)
        if short <= 0.0:
            return

        # Control metrics, all resolved from the shorter side and clamped, so the
        # buttons track the page at any size and stay legible on small windows.
        bw = int(max(_BTN_W_MIN,
                     min(_BTN_W_MAX, round(short * _BTN_W_SHORT_FRAC))))
        bh = int(max(_BTN_H_MIN,
                     min(_BTN_H_MAX, round(short * _BTN_H_SHORT_FRAC))))
        label_px = int(max(_BTN_LABEL_MIN,
                           min(_BTN_LABEL_MAX,
                               round(short * _BTN_LABEL_SHORT_FRAC))))
        border_px = max(1, int(round(short * _BTN_BORDER_SHORT_FRAC)))
        radius_px = max(4, int(round(short * _BTN_RADIUS_SHORT_FRAC)))
        gap_between = int(round(short * _BTN_GAP_SHORT_FRAC))
        gap_below = int(round(short * _BTN_BELOW_SHORT_FRAC))

        # Secondary Introduction control: its own metrics, resolved from the same
        # shorter side and clamped, narrower and shorter than the entry buttons so
        # it reads as secondary. It sits a small gap below the entry-button row.
        iw = int(max(_INTRO_W_MIN,
                     min(_INTRO_W_MAX, round(short * _INTRO_W_SHORT_FRAC))))
        ih = int(max(_INTRO_H_MIN,
                     min(_INTRO_H_MAX, round(short * _INTRO_H_SHORT_FRAC))))
        intro_gap = int(round(short * _INTRO_BELOW_SHORT_FRAC))

        # The entry row sits a fixed gap below the banner's bottom edge; the banner
        # is centred, so on a short window its bottom can sit low -- clamp the row
        # so BOTH the entry row and the intro row beneath it are always fully
        # on-screen (reserve the entry height, the intro gap, and the intro height
        # above the bottom margin).
        bottom_margin = int(max(16, round(short * 0.03)))
        row_top = int(round(y + h)) + gap_below
        max_row_top = int(round(fh)) - bottom_margin - bh - intro_gap - ih
        if row_top > max_row_top:
            row_top = max_row_top
        row_cy = row_top + bh / 2.0

        # Two buttons centred about the window's horizontal midline, with a gap
        # between them: "Open New Project" on the left, "Open Existing Project" on
        # the right (unchanged order).
        center_x = fw / 2.0
        left_cx = center_x - (bw / 2.0 + gap_between / 2.0)
        right_cx = center_x + (bw / 2.0 + gap_between / 2.0)

        def place(btn, cx):
            btn.setGeometry(
                int(round(cx - bw / 2.0)), int(round(row_cy - bh / 2.0)),
                bw, bh)

        place(self._btn_new, left_cx)
        place(self._btn_existing, right_cx)

        # The status consumes only the gap already reserved between artwork and
        # the entry row, so showing progress never moves or resizes a control.
        status_top = int(round(y + h))
        status_h = max(1, row_top - status_top)
        status_w = int(2 * bw + gap_between)
        self._startup_status.setGeometry(
            int(round(center_x - status_w / 2.0)), status_top,
            status_w, status_h)

        # Introduction: centred on the window midline (the same axis the two entry
        # buttons straddle), on its own row a small gap below the entry row.
        intro_top = row_top + bh + intro_gap
        self._btn_intro.setGeometry(
            int(round(center_x - iw / 2.0)), int(round(intro_top)), iw, ih)

        # The X is page chrome, not part of the banner composition: pin it to the
        # WINDOW's true top-right corner, independent of where the banner sits, so
        # it always lands in the real page corner. Adaptive to any screen: the
        # diameter tracks the window's shorter side and the inset scales with it,
        # both clamped.
        xd = self._x_button_diam()
        margin = max(16.0, float(round(short * 0.022)))
        left = float(self.width()) - margin - xd
        top = margin
        self._btn_close.setGeometry(
            int(round(left)), int(round(top)),
            int(round(xd)), int(round(xd)))
        self._apply_button_style(label_px, border_px, radius_px)

    def _apply_button_style(self, label_px, border_px, radius_px):
        """(Re)apply the control stylesheet. Label point size, border width and
        corner radius are passed in already resolved from the window's shorter
        side (see _layout_welcome), so the controls track the page at any size.
        The X is a round, subtle button in the corner."""
        label_px = max(9, int(label_px))
        border = max(1, int(border_px))
        radius = max(4, int(radius_px))
        btn_qss = (
            f"QPushButton {{"
            f" background: {_BTN_BG};"
            f" color: {_BTN_TEXT};"
            f" border: {border}px solid {_BTN_BORDER};"
            f" border-radius: {radius}px;"
            f" font-family: 'Helvetica';"
            f" font-size: {label_px}px; padding: 0px; }}"
            f"QPushButton:hover {{"
            f" background: {_BTN_BG_HOVER};"
            f" color: {_BTN_TEXT_HOVER}; }}"
            f"QPushButton:focus {{ outline: none; }}"
        )
        self._btn_new.setStyleSheet(btn_qss)
        self._btn_existing.setStyleSheet(btn_qss)
        self._startup_status.setStyleSheet(
            "QLabel { background: transparent; color: %s;"
            " font-family: 'Segoe UI', Arial, sans-serif;"
            " font-size: %dpx; }" % (_BTN_TEXT, max(9, label_px - 1)))

        # The Introduction control: a GHOST button -- a near-transparent dark fill
        # with a dim border and muted text, a slightly smaller label than the entry
        # buttons -- so it reads as a secondary "more info" affordance that does not
        # compete with the two bright entry points above it. The Back control on the
        # introduction page shares the same subtle treatment.
        intro_label = max(9, int(round(label_px * 0.9)))
        ghost_qss = (
            f"QPushButton {{"
            f" background: {_INTRO_BTN_BG};"
            f" color: {_INTRO_BTN_TEXT};"
            f" border: {max(1, border)}px solid {_INTRO_BTN_BORDER};"
            f" border-radius: {radius}px;"
            f" font-family: 'Segoe UI', Arial, sans-serif;"
            f" font-size: {intro_label}px; padding: 0px 14px; }}"
            f"QPushButton:hover {{"
            f" background: {_INTRO_BTN_BG_HOVER};"
            f" color: {_INTRO_BTN_TEXT_HOVER}; }}"
            f"QPushButton:focus {{ outline: none; }}"
        )
        self._btn_intro.setStyleSheet(ghost_qss)
        if self._btn_intro_back is not None:
            self._btn_intro_back.setStyleSheet(ghost_qss)

        # The X: a true circle in the page corner. Its diameter comes from the
        # SAME single source the geometry uses (_x_button_diam), so border-radius
        # == half the side is an exact disc, not a rounded square. A more solid
        # fill reads as a clean button rather than a faint box, and the glyph is
        # sized to the button so the mark is centred and proportionate.
        xd = self._x_button_diam()
        x_px = max(12, int(round(xd * 0.44)))
        x_qss = (
            f"QPushButton {{"
            f" background: rgba(14, 22, 44, 215);"
            f" color: {_BTN_TEXT};"
            f" border: {border}px solid {_BTN_BORDER};"
            f" border-radius: {int(round(xd / 2.0))}px;"
            f" font-family: 'Helvetica'; font-size: {x_px}px;"
            f" padding: 0px; }}"
            f"QPushButton:hover {{"
            f" background: {_BTN_BG_HOVER};"
            f" color: {_BTN_TEXT_HOVER}; }}"
            f"QPushButton:focus {{ outline: none; }}"
        )
        self._btn_close.setStyleSheet(x_qss)

    # -- animation hooks ---------------------------------------------------

    def set_progress(self, value):
        if value < 0.0:
            value = 0.0
        elif value > 1.0:
            value = 1.0
        self._progress = value
        self.update()

    def play_intro(self, app, duration_s=0.0):
        """Put the splash on screen at its final size and opacity IMMEDIATELY,
        forcing the first paint so it is genuinely visible before the caller
        proceeds to the blocking app import.

        The splash renders its finished state straight away rather than creeping
        in from transparency (which delayed visibility and defeated the splash's
        purpose). ``duration_s`` is accepted for backward compatibility with
        existing callers and no longer drives an animation.
        """
        self.set_progress(1.0)
        # show() (called by the launcher) only SCHEDULES the window map and first
        # paint; they are delivered once the event loop runs. Force them now so
        # the splash is actually on screen before the blocking import begins:
        # repaint() paints synchronously, and processEvents() lets the OS map and
        # composite the translucent top-level window.
        for _ in range(2):
            try:
                self.repaint()
                app.processEvents()
            except Exception:
                pass

    def expand_to_welcome(self, app, on_new=None, on_existing=None,
                          on_close=None, reduced_motion=False,
                          startup_ready=True, project_entry_ready=None):
        """Turn the splash into the welcome page: fill the charcoal from the load
        card to the whole window, bloom the banner from its card position to its
        centred welcome size, then fade the two buttons and the X into existence.

        The window is NOT resized here -- it was sized to the full screen once in
        __init__ and stays there. Only the PAINTED charcoal region and banner
        change: the charcoal fill flips from the centred card rect to the whole
        window in one held frame, then the banner blooms on the real event loop,
        so Qt schedules and coalesces the repaints and the grow is smooth and
        frame-paced. Because the window never grows, the compositor never has a
        just-enlarged, not-yet-painted region to show, so the desktop can never
        flash through during the transition -- which is exactly what the old
        resize-the-window approach let happen for one frame.

        Non-blocking: this returns immediately and the animations play under the
        caller's ``app.exec()``. ``reduced_motion`` snaps both phases instead of
        animating. The three callbacks are stored and invoked when their control
        is pressed; this widget owns no project logic. Every step is guarded so a
        display quirk can never strand the launch.
        """
        self.set_welcome_callbacks(on_new, on_existing, on_close)
        self._startup_ready = bool(startup_ready)
        if project_entry_ready is None:
            project_entry_ready = startup_ready
        self._project_entry_ready = bool(project_entry_ready)
        self._close_ready = bool(startup_ready)
        # Apply readiness immediately as well as when the controls are shown.
        # This keeps hidden controls honest for callers that intentionally pass
        # startup_ready=False. The local coordinator keeps X live while passing
        # project_entry_ready=False, so a reduced-motion processEvents() cannot
        # expose an enabled project button before its hidden command target.
        self._apply_startup_ready()

        # The window is ALREADY full screen (sized once in __init__) and is not
        # resized here. Capture the banner's current load-card rectangle in the
        # window's own coordinates -- no global remap is needed because the window
        # neither moves nor resizes -- so the banner can stay painted at exactly
        # the same on-screen place while the charcoal around it fills the screen.
        sx, sy, sw, sh, _ = self._art_rect()
        start_local = QRectF(sx, sy, sw, sh)

        # Flip to the welcome regime: charcoal now covers the whole window and the
        # banner's final centred-fraction rect can be computed. (The controls are
        # still hidden here; they are laid out and shown after the expansion.)
        self._welcome_active = True
        self._frame_full = True

        fx, fy, fw, fh, _ = self._art_rect()
        end_local = QRectF(fx, fy, fw, fh)
        self._expand_start_rect = start_local
        self._expand_end_rect = end_local

        if reduced_motion:
            # Snap: artwork at its final rect and the controls fully shown, no
            # animation.
            self._expand_art_rect = None
            self._show_welcome_controls()
            try:
                self._welcome_effect.setOpacity(1.0)
            except Exception:
                pass
            try:
                self.repaint()
                app.processEvents()
            except Exception:
                pass
            return

        # Hold the banner at its load-card position and force one frame now: in
        # this single synchronous paint the charcoal fill flips from the card rect
        # to the whole (already full-size) window while the banner stays in place
        # -- a clean fill with no window resize and so no desktop gap -- then let
        # the event-loop animation bloom the banner to its welcome rect.
        self._expand_art_rect = QRectF(start_local)
        try:
            self.repaint()
            app.processEvents()
        except Exception:
            pass

        anim = QVariantAnimation(self)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setDuration(int(round(_EXPAND_S * 1000.0)))
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.valueChanged.connect(self._on_expand_value)
        anim.finished.connect(self._on_expand_finished)
        self._expand_anim = anim
        anim.start()

    def _on_expand_value(self, value):
        """Interpolate the painted banner rectangle from the card's former place
        to its final centred welcome place. Driven by the expansion animation on
        the event loop; only the client-area paint changes."""
        try:
            t = float(value)
        except Exception:
            t = 1.0
        s = self._expand_start_rect
        e = self._expand_end_rect
        if s is None or e is None:
            return
        self._expand_art_rect = QRectF(
            s.x() + (e.x() - s.x()) * t,
            s.y() + (e.y() - s.y()) * t,
            s.width() + (e.width() - s.width()) * t,
            s.height() + (e.height() - s.height()) * t)
        self.update()

    def _on_expand_finished(self):
        """Expansion complete: drop the paint override so the steady centred
        welcome rect is used, reveal the controls, and fade them in on the event
        loop."""
        self._expand_art_rect = None
        self.update()
        self._show_welcome_controls()
        reveal = QPropertyAnimation(self._welcome_effect, b"opacity", self)
        reveal.setStartValue(0.0)
        reveal.setEndValue(1.0)
        reveal.setDuration(int(round(_REVEAL_S * 1000.0)))
        reveal.setEasingCurve(QEasingCurve.InOutQuad)
        self._reveal_anim = reveal
        reveal.start()

    def _show_welcome_controls(self):
        """Lay out and show the welcome controls (the two entry buttons, the ghost
        Introduction button, and the X) over the fully expanded page. Idempotent;
        the opacity of the group is driven separately (animated in, or snapped in
        reduced-motion)."""
        self._layout_welcome()
        self._welcome.show()
        self._btn_new.show()
        self._btn_existing.show()
        self._btn_intro.show()
        self._btn_close.show()
        if self._startup_status.text():
            self._startup_status.show()
        self._apply_startup_ready()
        self._welcome.raise_()

    def set_welcome_callbacks(self, on_new=None, on_existing=None,
                              on_close=None):
        """Replace the presentation callbacks without restarting animation.

        The launcher uses this after constructing the hidden editor; ordinary
        callers can continue supplying callbacks directly to
        :meth:`expand_to_welcome`.
        """
        self._on_new = on_new
        self._on_existing = on_existing
        self._on_close = on_close

    def _apply_startup_ready(self):
        self._btn_new.setEnabled(bool(self._project_entry_ready))
        self._btn_existing.setEnabled(bool(self._project_entry_ready))
        self._btn_close.setEnabled(bool(self._close_ready))
        # Introduction is presentation-only and remains usable while the editor
        # finishes loading behind the welcome page.
        self._btn_intro.setEnabled(True)

    def set_startup_ready(self, ready):
        """Set project-entry and close readiness together (legacy contract)."""
        self._startup_ready = bool(ready)
        self._project_entry_ready = bool(ready)
        self._close_ready = bool(ready)
        self._apply_startup_ready()

    def set_project_entry_ready(self, ready):
        """Enable New/Existing independently while keeping X operational.

        Event-driven local startup keeps project entry paused while the hidden
        command layer is prepared behind this page. The presentation-level
        close callback and Introduction remain usable throughout that phase.
        """
        self._project_entry_ready = bool(ready)
        self._startup_ready = (
            self._project_entry_ready and self._close_ready)
        self._apply_startup_ready()

    def set_startup_status(self, text):
        """Show a short presentation-only status message; empty text hides it."""
        value = str(text or "")
        self._startup_status.setText(value)
        self._startup_status.setVisible(bool(value) and self._welcome.isVisible())
        if value:
            self._startup_status.raise_()

    def fade_out(self, app, duration_s=0.6):
        """Slowly fade the whole splash away, then close it. Retained for any
        launch path that dismisses the splash without a welcome (e.g. no-splash
        callers); the welcome path expands instead of fading.

        C19-L-03 (2026-09-19 audit) fix: ``duration_s=0.0`` divided by zero
        (``ZeroDivisionError``) computing ``t`` on the very first iteration,
        and a negative duration made ``t`` start negative and only grow more
        negative as elapsed time increased, so the ``t >= 1.0`` completion
        test could never become true -- an unbounded loop. A duration that
        is not a finite, positive number has no meaningful fade to perform,
        so it now goes straight to the fully-faded, closed end state --
        the same one a normal fade already reaches on its final iteration,
        just without the division that endpoint depended on to get there --
        instead of entering the loop at all."""
        try:
            duration_s = float(duration_s)
        except (TypeError, ValueError):
            duration_s = 0.0
        if not (math.isfinite(duration_s) and duration_s > 0.0):
            try:
                self.setWindowOpacity(0.0)
                app.processEvents()
            except Exception:
                pass
            self._close_now()
            return
        start = time.perf_counter()
        while True:
            t = (time.perf_counter() - start) / duration_s
            opacity = 1.0 - t
            if opacity < 0.0:
                opacity = 0.0
            try:
                self.setWindowOpacity(opacity)
                app.processEvents()
            except Exception:
                pass
            if t >= 1.0:
                break
            time.sleep(0.012)
        self._close_now()

    def _close_now(self):
        """Close and schedule deletion, swallowing any failure -- the shared
        end state both a completed fade and an invalid-duration short-circuit
        in fade_out() above reach, kept in one place rather than duplicated
        at both call sites."""
        try:
            self.close()
            self.deleteLater()
        except Exception:
            pass

    # -- control handlers --------------------------------------------------

    def _fire_new(self):
        if callable(self._on_new):
            self._on_new()

    def _fire_existing(self):
        if callable(self._on_existing):
            self._on_existing()

    def _fire_close(self):
        if callable(self._on_close):
            self._on_close()

    def _open_intro(self):
        """Show the introduction page over the welcome. The overlay is opaque and
        raised above the welcome controls, so it fully covers them and captures
        input while it is up; Back (or the same button path) returns to the
        welcome. Guarded so a display quirk can never strand the welcome."""
        try:
            self._ensure_intro()
            self._layout_intro()
            self._stop_intro_animation()
            self._intro_effect.setOpacity(
                0.0 if motion_enabled() else 1.0)
            self._intro.show()
            self._intro.raise_()
            self._intro_text.verticalScrollBar().setValue(0)
            self._btn_intro_back.setFocus()
            if motion_enabled():
                animation = QPropertyAnimation(
                    self._intro_effect, b"opacity", self)
                animation.setDuration(FADE_MS)
                animation.setStartValue(0.0)
                animation.setEndValue(1.0)
                animation.setEasingCurve(EASING)
                animation.finished.connect(
                    lambda _animation=animation:
                    self._finish_intro_fade_in(_animation))
                self._intro_animation = animation
                animation.start()
        except Exception:
            pass

    def _ensure_intro(self):
        """Construct the Introduction overlay once, on its first opening."""
        if self._intro is not None:
            return
        self._intro = QWidget(self)
        self._intro.setObjectName("IntroPage")
        self._intro.setStyleSheet(
            f"QWidget#IntroPage {{ background: {_INTRO_PAGE_BG}; }}")
        self._intro_effect = QGraphicsOpacityEffect(self._intro)
        self._intro_effect.setOpacity(1.0)
        self._intro.setGraphicsEffect(self._intro_effect)
        self._intro_panel = QWidget(self._intro)
        self._intro_panel.setObjectName("IntroPanel")
        self._intro_panel.setStyleSheet(
            f"QWidget#IntroPanel {{ background: {_INTRO_PANEL_BG};"
            f" border: 1px solid {_INTRO_PANEL_BORDER}; border-radius: 12px; }}")
        panel_lay = QVBoxLayout(self._intro_panel)
        panel_lay.setContentsMargins(*_INTRO_PANEL_MARGINS)
        panel_lay.setSpacing(_INTRO_PANEL_SPACING)
        self._intro_brand = _IntroBrandLockup(self._intro_panel)
        panel_lay.addWidget(self._intro_brand, 0)
        self._intro_text = QTextEdit(self._intro_panel)
        self._intro_text.setReadOnly(True)
        self._intro_text.setFrameShape(QTextEdit.NoFrame)
        self._intro_text.setStyleSheet(
            f"QTextEdit {{ background: transparent; color: {_INTRO_PAGE_TEXT};"
            f" border: none; }}")
        intro_font = QFont()
        intro_font.setFamilies(list(_INTRO_FONT_FAMILIES))
        intro_font.setPointSizeF(float(_INTRO_BODY_PT))
        self._intro_text.setFont(intro_font)
        self._intro_text.document().setDefaultFont(intro_font)
        self._intro_text.document().setDocumentMargin(_INTRO_DOCUMENT_MARGIN)
        self._intro_text.setMarkdown(_INTRO_MARKDOWN)
        self._format_intro_document()
        panel_lay.addWidget(self._intro_text, 1)
        self._btn_intro_back = QPushButton("Back", self._intro_panel)
        self._btn_intro_back.setCursor(Qt.PointingHandCursor)
        self._btn_intro_back.setFocusPolicy(Qt.StrongFocus)
        self._btn_intro_back.clicked.connect(self._close_intro)
        self._btn_intro_back.setStyleSheet(self._btn_intro.styleSheet())
        panel_lay.addWidget(self._btn_intro_back, 0, Qt.AlignRight)
        self._intro.hide()

    def _format_intro_document(self):
        """Apply spacing to the resolved text blocks, not just the source CSS.

        Qt's Markdown importer preserves the requested point sizes but replaces
        paragraph margins and line height with its own block defaults.  Applying
        those properties after ``setMarkdown`` makes the visible document match
        the intended reading rhythm on every supported Qt build.
        """
        document = self._intro_text.document()
        blocks = []
        block = document.firstBlock()
        while block.isValid():
            if block.text().strip():
                blocks.append(block)
            block = block.next()

        paint_device = document.documentLayout().paintDevice()
        if paint_device is not None:
            dpi_y = float(paint_device.logicalDpiY())
        else:
            dpi_y = float(self._intro_text.logicalDpiY())
        if dpi_y <= 0.0:
            dpi_y = 96.0
        pixels_per_point = dpi_y / 72.0
        for index, block in enumerate(blocks):
            cursor = QTextCursor(block)
            block_format = block.blockFormat()
            block_format.setTopMargin(0.0)
            has_following_paragraph = index < len(blocks) - 1
            block_format.setBottomMargin(
                _INTRO_PARAGRAPH_GAP_PT * pixels_per_point
                if has_following_paragraph else 0.0)
            block_format.setLineHeight(
                float(_INTRO_LINE_HEIGHT_PERCENT),
                QTextBlockFormat.ProportionalHeight.value,
            )
            cursor.setBlockFormat(block_format)

            cursor.movePosition(
                QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
            character_format = QTextCharFormat()
            character_format.setFontFamilies(list(_INTRO_FONT_FAMILIES))
            character_format.setFontPointSize(float(_INTRO_BODY_PT))
            cursor.mergeCharFormat(character_format)

    def _close_intro(self):
        """Fade out the Introduction, then return focus to the welcome."""
        try:
            if self._intro is None:
                return
            self._stop_intro_animation()
            if not motion_enabled():
                self._finish_intro_close()
                return
            start_opacity = max(0.0, min(
                1.0, float(self._intro_effect.opacity())))
            if start_opacity <= 0.0:
                self._finish_intro_close()
                return
            animation = QPropertyAnimation(
                self._intro_effect, b"opacity", self)
            animation.setDuration(max(1, int(round(
                FADE_MS * start_opacity))))
            animation.setStartValue(start_opacity)
            animation.setEndValue(0.0)
            animation.setEasingCurve(EASING)
            animation.finished.connect(
                lambda _animation=animation:
                self._finish_intro_fade_out(_animation))
            self._intro_animation = animation
            animation.start()
        except Exception:
            self._finish_intro_close()

    def _stop_intro_animation(self):
        """Retire the current overlay animation before reversing direction."""
        animation = self._intro_animation
        self._intro_animation = None
        if animation is None:
            return
        try:
            animation.stop()
            animation.deleteLater()
        except Exception:
            pass

    def _finish_intro_fade_in(self, animation):
        if self._intro_animation is not animation:
            return
        self._intro_animation = None
        try:
            self._intro_effect.setOpacity(1.0)
            animation.deleteLater()
        except Exception:
            pass

    def _finish_intro_fade_out(self, animation):
        if self._intro_animation is not animation:
            return
        self._intro_animation = None
        try:
            animation.deleteLater()
        except Exception:
            pass
        self._finish_intro_close()

    def _finish_intro_close(self):
        """Apply the single fully-closed Introduction end state."""
        try:
            if self._intro_effect is not None:
                self._intro_effect.setOpacity(1.0)
            if self._intro is not None:
                self._intro.hide()
            self._welcome.raise_()
            self._btn_intro.setFocus()
        except Exception:
            pass

    def _layout_intro(self):
        """Size the introduction overlay to the whole window and centre its reading
        panel at the exact pretransition splash-card rectangle. The existing card
        helper already applies DPI sizing and small-screen clamping, so this stays
        one geometry authority. Idempotent; safe on every resize while the overlay
        is visible."""
        if self._intro is None:
            return
        self._intro.setGeometry(self.rect())
        card = self._card_rect()
        pw = max(1, int(round(card.width())))
        ph = max(1, int(round(card.height())))
        px = int(round(card.x()))
        py = int(round(card.y()))
        self._intro_panel.setGeometry(px, py, pw, ph)

    # -- layout / painting -------------------------------------------------

    def resizeEvent(self, event):
        if self._welcome_active:
            self._layout_welcome()
        if self._intro is not None and self._intro.isVisible():
            self._layout_intro()
        super().resizeEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        try:
            # Opaque charcoal fill for the CURRENT region only: the centred card
            # rect during load, the whole window once the welcome has expanded.
            # Outside this region the translucent surface stays transparent, so
            # during load the card floats on the desktop and after expansion the
            # charcoal covers the whole screen. The window itself never resizes,
            # so this fill can never lag behind a resize and let the desktop show
            # through. The banner is then aspect-fit and centred on top; a missing
            # banner simply leaves the charcoal, over which the controls remain
            # fully usable.
            region = self.rect() if self._frame_full else self._card_rect()
            p.fillRect(region, _FRAME_BG)
            if self._pixmap is None:
                return
            p.setRenderHint(QPainter.SmoothPixmapTransform, True)
            # While the expansion animation runs, ``_expand_art_rect`` says
            # exactly where to paint the banner (the bloom grows this rect); once
            # it is cleared the steady centred welcome rect is used, unchanged.
            rect = self._expand_art_rect
            if rect is None:
                x, y, w, h, _scale = self._art_rect()
                rect = QRectF(x, y, w, h)
            if rect.width() <= 0.0 or rect.height() <= 0.0:
                return
            p.drawPixmap(
                rect, self._pixmap,
                QRectF(0.0, 0.0, float(self._pixmap.width()),
                       float(self._pixmap.height())))
        finally:
            p.end()
