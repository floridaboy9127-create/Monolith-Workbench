"""
monolith_qt.ribbon — the real tabbed Ribbon.

Three tabs — Home, Math Editor, and Edit Page — with a right-anchored peer
grid (Package / LaTeX Block, Text Box, Math Mode, Voice, Read Aloud,
Speed & Voice, Theme, Help, Keyboard) and a persistent Size control strip
beneath the active panel. Every control dispatches through the existing
CommandRegistry; nothing in this module mutates the Document directly.

Tab → panel contents, built by `_build_home_panel`, `_build_insert_panel`,
and `_build_edit_page_panel`.  Home and Math Editor are laid out in two rows,
their divider-separated groups matching the peer grid's look; Edit Page is the
EditPagePanel, also in two rows.  Beneath every tab sits the one shared Size
control strip.

  Home:        row 1  Open · Save · Export PDF · Import | Undo · Redo
               row 2  Find · Stats | Clear | Caret Position
  Math Editor: row 1  New Page · Symbol... | Math Expressions
               row 2  Number Equation · Cross-Reference | Diagram/Editor · Table
  Edit Page:   row 1  LaTeX Font · Bold · Italic · Color · Format Painter
               row 2  Full Page · Zoom · Page Setup
               (Page Border and Line Break are reached from inside Page Setup)

The Math Expressions menu entries open each structure's dialog through the
page view's verified `_open_structure_dialog` entry point — the exact path the
Alt+<letter> shortcuts use — so the menu entry, the Alt shortcut, and the
slash-command all converge on one dialog. New Page and Symbol have no dialog
and dispatch straight through the registry.

Help dispatches SHOW_HELP and keeps focus on the opened view.
"""

import math
import os
import time

from PySide6.QtCore import Qt, QTimer, QRectF
from PySide6.QtGui import QPainter, QColor, QBrush, QPixmap
from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QGridLayout, QPushButton,
    QStackedWidget, QSizePolicy,
    QButtonGroup, QLabel, QMessageBox, QMenu,
)

from monolith_core.models import (
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_RIBBON_HOVER, STUDIO_FAINT,
    STUDIO_ACCENT,
    SCALE_POINTS_PT, DEFAULT_SCALE_IDX, DEFAULT_HORIZONTAL_ALIGN,
)

from monolith_qt.edit_page import EditPagePanel
from monolith_qt.ui_banner import UiBanner
from monolith_qt.focus_policy import disable_chrome_focus
from monolith_qt.menu_scroll import add_scrollable_menu_items
from monolith_qt.ui_highlight import hover_bg, select_bg, checked_bg
from monolith_qt.chrome_kit import vline_separator, restyle_separators


# Tab labels.
TAB_HOME = "Home"
TAB_INSERT = "Math Editor"
TAB_EDIT_PAGE = "Edit Page"
TABS = (TAB_HOME, TAB_INSERT, TAB_EDIT_PAGE)

# Insert panel: the two non-dialog actions (separator after), then the
# math-function structures.
INSERT_ACTIONS = (
    ("New Page", "PAGE"),
    ("Symbol...", "SYM"),
)
from monolith_core.math_templates import MATH_TEMPLATES
INSERT_STRUCTURES = tuple((e.label,e.command_id) for e in MATH_TEMPLATES.menu_entries())

# Home panel Caret Position menu: the four paragraph alignments as (label,
# SET_LINE_ALIGN value), in the SAME order Ctrl+E cycles them
# (ToggleLineAlignCommand._CYCLE), so the menu reads top to bottom in the
# sequence the shortcut steps through.
CARET_POSITIONS = (
    ("Left", "left"),
    ("Center", "center"),
    ("Right", "right"),
    ("Full Justification", "justify"),
)
CARET_POSITION_VALUES = tuple(value for _label, value in CARET_POSITIONS)

# The Speed & Voice peer's tooltip while read-aloud is available (attach_reader
# swaps in the reason when it is not).
_READALOUD_MENU_TIP = "Choose the reading speed, or the voice and language"


# Charcoal chrome. The tab buttons use the checked state for the active tab;
# the action buttons share the tab buttons' flat-charcoal look so the whole
# ribbon reads as one cohesive bar.
def _ribbon_qss():
    """Build the ribbon stylesheet from the CURRENT module colour globals. As a
    function (not a module constant) it re-reads those globals on every call, so
    after a live theme switch rebinds them re-applying it yields fresh
    QSS. At construction it returns exactly the string it always did."""
    # The shared elegant highlight (monolith_qt.ui_highlight): a soft, theme-
    # honouring accent fade used for every hover and every active/checked state,
    # so the whole ribbon feels consistent with the drop menus instead of using a
    # flat charcoal hover or a white selection ring.  Read from the CURRENT
    # accent so a live theme switch recolours the highlight too.
    _hov = hover_bg(STUDIO_ACCENT)
    _chk = checked_bg(STUDIO_ACCENT)
    return (
    f"QWidget#RibbonRoot {{ background: {STUDIO_RIBBON_BG}; }}"
    f"QWidget#RibbonTabStrip {{ background: {STUDIO_RIBBON_BG}; }}"
    f"QWidget#RibbonPeerGrid {{ background: {STUDIO_RIBBON_BG}; }}"
    f"QWidget#RibbonPanel {{ background: {STUDIO_RIBBON_BG}; }}"
    f"QWidget#RibbonScaleStrip {{ background: {STUDIO_RIBBON_BG}; }}"
    f"QLabel {{ color: {STUDIO_RIBBON_FG}; background: transparent; }}"
    # Tab buttons.
    f"QPushButton#RibbonTab {{ background: {STUDIO_RIBBON_BG};"
    f" color: {STUDIO_ACCENT}; border: 0;"
    f" border-bottom: 2px solid transparent; padding: 5px 14px 3px 14px;"
    f" font-weight: bold; }}"
    f"QPushButton#RibbonTab:hover {{ background: {_hov}; }}"
    f"QPushButton#RibbonTab:checked {{ background: {_chk};"
    f" border-bottom: 2px solid {STUDIO_ACCENT}; color: {STUDIO_ACCENT}; }}"
    # Right-anchored peer buttons (Help / Voice).
    f"QPushButton#RibbonPeer {{ background: {STUDIO_RIBBON_BG};"
    f" color: {STUDIO_ACCENT}; border: 0; padding: 5px 14px;"
    f" font-weight: bold; }}"
    f"QPushButton#RibbonPeer:hover {{ background: {_hov}; }}"
    # Action buttons on the panels.
    f"QPushButton#RibbonAction {{ background: {STUDIO_RIBBON_BG};"
    f" color: {STUDIO_ACCENT}; border: 1px solid #000000;"
    f" border-radius: 3px; padding: 3px 8px; }}"
    f"QPushButton#RibbonAction:hover {{ background: {_hov}; }}"
)


# Dropdown menus opened from the ribbon's menu buttons (Math Expressions,
# Notes, Import, Caret Position, Speed & Voice): give them the ribbon's own
# surface and -- the point here -- a visible highlight on the item under the
# cursor via QMenu::item:selected, using the same hover colour the ribbon
# buttons use. Without an explicit selected-item rule the hovered row reads as
# unhighlighted. Mirrors the figure editor's menu styling (figure_editor.py)
# so the two menu surfaces match. It styles only the menu surface and the
# selected row, so a CHECKABLE item (the active Caret Position mode, the
# current reading speed) keeps the base style's own check indicator. The size
# menu, a scrollable list (menu_scroll), carries its own list styling instead.
def _ribbon_menu_qss():
    """The math-menu stylesheet, built from current colour globals (see
    _ribbon_qss). Menus are created per click, so once globals are rebound the
    next menu opens in the new theme without any further wiring."""
    return (
    f"QMenu {{ background: {STUDIO_RIBBON_BG}; color: {STUDIO_RIBBON_FG};"
    f" border: 1px solid #000000; }}"
    f"QMenu::item:selected {{ background: {select_bg(STUDIO_ACCENT)}; }}"
)


def _fmt_pt(value):
    """Render a point size: whole numbers without a trailing '.0'."""
    f = float(value)
    return str(int(f)) if f == int(f) else f"{f:g}"


class _VoiceWave(QWidget):
    """A small sound-wave indicator for the Voice peer button.

    Five short vertical bars painted in the CURRENT theme accent.  While canvas
    dictation is LISTENING the bars are driven by the live microphone level: they
    rise with the speaker's voice and fall toward quiet in silence, smoothed so
    the motion is fluid rather than jumpy.  Until the first level arrives -- and
    as a fallback if no level channel is present (e.g. an older worker) -- they
    show a gentle travelling-sine listening animation instead, so the indicator
    is never dead while the mic is on.  When idle they rest as a faint, flat
    baseline.

    A ``QTimer`` drives the smoothing/animation and runs ONLY while active,
    started and stopped from the ribbon's one voice-state seam
    (``_refresh_voice_button``), so an idle ribbon costs nothing.  The level is
    handed in by ``set_level`` on the GUI thread (the controller's poll), and the
    accent by ``set_accent`` on every state change and theme switch, so the
    indicator tracks the theme with no plumbing of its own.

    It is mouse-transparent (the Voice button beneath stays clickable) and
    deliberately dumb: it holds only the accent, the active flag, and the latest
    level handed to it, and knows nothing of the voice subsystem.  The level->bar
    mapping is a PRESENTATION gain (floor + sensitivity), a knob tuned on a real
    microphone -- not a fidelity constant.
    """

    _BARS = 5
    # Presentation mapping from microphone RMS to a 0..1 bar amplitude.  These
    # are display knobs (tuned live at the mic), never geometry constants: a
    # small noise floor so a quiet room reads flat, and a sensitivity gain so
    # ordinary speech fills the bars.  The floor is set to the recogniser's own
    # speech-detection start default, so the bars begin to move at the same quiet
    # level the worker begins to hear -- and the gain is raised so normal speech
    # reaches full height without the speaker raising their voice.
    _LEVEL_FLOOR = 0.004
    _LEVEL_GAIN = 16.0
    _EASE = 0.35          # amplitude smoothing per tick (0..1)
    _STALE_S = 0.4        # no level for this long -> fall back to the animation

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("RibbonVoiceWave")
        self.setFixedSize(22, 12)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        self._accent = STUDIO_ACCENT
        self._active = False
        self._phase = 0.0
        self._target = 0.0        # latest level mapped to a 0..1 amplitude
        self._amp = 0.0           # displayed amplitude, eased toward _target
        self._last_level_t = 0.0  # monotonic time of the last set_level
        self._timer = QTimer(self)
        self._timer.setInterval(50)   # 20 fps: smooth reaction, negligible cost
        self._timer.timeout.connect(self._tick)

    def set_accent(self, color):
        """Set the bar colour to the current theme accent and repaint."""
        if color and color != self._accent:
            self._accent = color
            self.update()

    def set_level(self, rms):
        """Feed the latest microphone RMS (from the controller's GUI-thread
        poll).  Mapped through the display floor + gain to a 0..1 target the bars
        ease toward; out-of-range or non-numeric input is ignored."""
        try:
            v = (float(rms) - self._LEVEL_FLOOR) * self._LEVEL_GAIN
        except (TypeError, ValueError):
            return
        if v < 0.0:
            v = 0.0
        elif v > 1.0:
            v = 1.0
        self._target = v
        self._last_level_t = time.monotonic()

    def set_active(self, on):
        """Start the wave while listening; stop and settle to the flat resting
        baseline when idle.  Idempotent: a no-op when the state is unchanged, so
        it neither restarts the timer nor stutters the motion.  On activation the
        amplitude starts from quiet and in fallback mode until the first level
        arrives."""
        on = bool(on)
        if on == self._active:
            return
        self._active = on
        if on:
            self._amp = 0.0
            self._target = 0.0
            self._last_level_t = 0.0
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
            self._phase = 0.0
            self._amp = 0.0
            self._target = 0.0
            self.update()

    def _tick(self):
        self._phase += 0.35
        # Ease the displayed amplitude toward the latest level so the bars rise
        # and fall smoothly between the ~20 Hz level samples.
        self._amp += (self._target - self._amp) * self._EASE
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            w = float(self.width())
            h = float(self.height())
            n = self._BARS
            bar_w = 2.0
            gap = (w - n * bar_w) / (n + 1)
            mid = h / 2.0
            color = QColor(self._accent)
            reactive = (self._active
                        and (time.monotonic() - self._last_level_t)
                        < self._STALE_S)
            if not self._active:
                # Resting: a faint, flat baseline so the row reads as "off".
                color.setAlpha(90)
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(color))
            for i in range(n):
                x = gap + i * (bar_w + gap)
                if not self._active:
                    bh = 2.0
                elif reactive:
                    # Voice-reactive: the bar height follows the smoothed mic
                    # level, with a small per-bar shape so the row reads as a
                    # waveform rather than one meter.
                    shape = 0.55 + 0.45 * math.sin(self._phase + i * 0.9)
                    bh = 2.0 + self._amp * shape * (h - 4.0)
                else:
                    # Fallback (no level arriving): the travelling-sine listening
                    # animation, so the indicator is alive while the mic is on
                    # even without a level channel.
                    s = 0.5 + 0.5 * math.sin(self._phase + i * 0.9)
                    bh = 2.0 + s * (h - 4.0)
                y = mid - bh / 2.0
                p.drawRoundedRect(QRectF(x, y, bar_w, bh), 1.0, 1.0)
        finally:
            p.end()


class Ribbon(QWidget):
    """Top-of-window tabbed ribbon. Constructed by the window with the
    registry, document and page view; the registry drives every action."""

    def __init__(self, registry, document, page_view, status_setter=None,
                 theme_opener=None, parent=None, shortcut_opener=None,
                 readaloud_opener=None):
        super().__init__(parent)
        self._reg = registry
        self._doc = document
        self._pv = page_view
        self._status = status_setter or (lambda m: None)
        self._voice = None   # set by attach_voice() after construction
        # Opener for the theme chooser (supplied by the window; also applies the
        # chosen theme live). The Theme peer button and any caller use it.
        self._theme_opener = theme_opener
        # Opener for the keyboard-shortcut editor, supplied by the
        # window exactly as theme_opener is. Taking a callback rather than
        # importing monolith_qt.shortcut_editor at module level keeps the
        # ribbon free of any dependency on the dialog, so the two can be moved
        # or replaced independently -- the same decoupling the Theme button has
        # always used.
        self._shortcut_opener = shortcut_opener
        # Opener for the read-aloud voice picker, supplied by the window on the
        # same callback pattern as theme_opener and shortcut_opener, so the
        # ribbon carries no dependency on the dialog.
        self._readaloud_opener = readaloud_opener
        # The read-aloud reader, attached by the window after both exist
        # (attach_reader), exactly as the voice controller is (attach_voice).
        # The Speed & Voice menu reads the speed names and the current speed
        # from it; None until attached, which the menu treats as unavailable.
        self._reader = None
        # Tracked vertical separators, so a live theme switch can restyle them
        # (they carry an inline colour the cascading stylesheet does not reach).
        self._seps = []

        self.setObjectName("RibbonRoot")
        self.setStyleSheet(_ribbon_qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # --- Tab strip: the tab buttons (peers sit in the overlay grid). ---
        strip = QWidget()
        strip.setObjectName("RibbonTabStrip")
        strip_lay = QHBoxLayout(strip)
        strip_lay.setContentsMargins(6, 2, 6, 0)
        strip_lay.setSpacing(2)
        self._strip_lay = strip_lay

        self._tab_group = QButtonGroup(self)
        self._tab_group.setExclusive(True)
        self._tab_buttons = {}
        for name in TABS:
            btn = QPushButton(name)
            btn.setObjectName("RibbonTab")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, n=name:
                                self._activate(n))
            strip_lay.addWidget(btn)
            self._tab_group.addButton(btn)
            self._tab_buttons[name] = btn

        self._shortcut_btn = QPushButton("Custom Keyboard")
        self._shortcut_btn.setObjectName("RibbonTab")
        self._shortcut_btn.setCursor(Qt.PointingHandCursor)
        self._shortcut_btn.setToolTip("Customise keyboard shortcuts (Ctrl+Shift+K)")
        self._shortcut_btn.clicked.connect(self._on_shortcuts)
        strip_lay.addWidget(self._shortcut_btn)
        strip_lay.addStretch(1)

        # --- Whole-application peers: a 3x3 grid dropped into the header's
        # existing empty space ---
        # The nine peers sit in a three-column grid at their NATURAL RibbonPeer
        # size with real spacing between the rows, so every label is fully
        # legible.  The grid is an overlay child of the ribbon anchored
        # TOP-RIGHT -- it is
        # deliberately NOT a member of the tab strip's layout, because a
        # multi-row block there would lengthen the 26px tab strip.  Instead row 0
        # sits at the tab-row level and the rows below drop DOWN into the
        # vertical space the panel area already leaves empty on the right, so the
        # tab strip does not grow.  _position_peers() re-anchors it on every
        # resize / show / theme change.  Row-major order with a vertical divider
        # between each column:
        #   Row 0  Package / LaTeX Block | Voice         | Theme ;
        #   Row 1  Text Box              | Read Aloud    | Help ;
        #   Row 2  Math Mode             | Speed & Voice | Keyboard .
        # Package / LaTeX Block: a whole-application INSERT action promoted to a
        # PEER (RibbonPeer), so a block can be inserted from ANY tab without
        # first navigating to Insert.  Reuses the SAME _open_latex_block handler
        # the Insert-panel button used -- moved here, not reimplemented.
        self._block_btn = QPushButton("Package / LaTeX Block")
        self._block_btn.setObjectName("RibbonPeer")
        self._block_btn.setCursor(Qt.PointingHandCursor)
        self._block_btn.clicked.connect(
            lambda _c=False: self._open_latex_block())

        # Math Mode: a permanent, CHECKABLE peer that arms the inline-math pen
        # Checked state reflects Document.pen_math and each click
        # dispatches SET_PEN_MATH through the registry -- the exact command /
        # pen-toggle pattern Bold uses.  sync_from_document keeps its checked
        # state in step with the document from any source.
        self._math_btn = QPushButton("Math Mode")
        self._math_btn.setObjectName("RibbonPeer")
        self._math_btn.setCheckable(True)
        self._math_btn.setCursor(Qt.PointingHandCursor)
        self._math_btn.setToolTip(
            "Math mode: type inline math in Latin Modern Math (Ctrl+M)")
        self._math_btn.clicked.connect(lambda _c=False: self._on_math_mode())
        # Math-mode indicator light: a small round lamp shown ON the Math peer,
        # illuminated in the CURRENT theme accent while inline math is armed and
        # a faint hollow ring while it is off -- an at-a-glance reminder to turn
        # the mode off when finished.  It is a mouse-transparent QLabel overlaid
        # on the button's top-right corner (added to the SAME grid cell, top-
        # right aligned, below), so Qt keeps it there across resize / zoom with
        # no manual reposition and it never intercepts the click.  Its colour is
        # refreshed by _update_math_led from the live accent, called on every
        # checked-state settle (sync_from_document) and every live theme switch
        # (apply_theme).
        self._math_led = QLabel()
        self._math_led.setObjectName("RibbonPeerLED")
        self._math_led.setFixedSize(10, 10)
        self._math_led.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._math_led.setFocusPolicy(Qt.NoFocus)

        # Text Box: a whole-application INSERT action promoted to a PEER
        # (RibbonPeer), so a bordered text block can be inserted from ANY tab,
        # seated directly under the Package / LaTeX Block button.  A bare click
        # dispatches INSERT_TEXT_BOX through the registry -- the exact command
        # path every other insert uses -- which drops a fresh text box on the
        # page's float layer; _dispatch_and_focus returns focus to the page.
        self._textbox_btn = QPushButton("Text Box")
        self._textbox_btn.setObjectName("RibbonPeer")
        self._textbox_btn.setCursor(Qt.PointingHandCursor)
        self._textbox_btn.setToolTip(
            "Insert a text box: a bordered block with a label and a wrapping body")
        self._textbox_btn.clicked.connect(
            lambda _c=False: self._open_text_box())

        self._help_btn = QPushButton("Help")
        self._help_btn.setObjectName("RibbonPeer")
        self._help_btn.setCursor(Qt.PointingHandCursor)
        self._help_btn.clicked.connect(self._on_help)

        self._voice_btn = QPushButton("Voice")
        self._voice_btn.setObjectName("RibbonPeer")
        self._voice_btn.setCursor(Qt.PointingHandCursor)
        self._voice_btn.clicked.connect(self._on_voice)
        # Voice-wave indicator: a small sound-wave lamp on the Voice peer that
        # animates in the theme accent WHILE canvas dictation is listening and
        # rests as a faint flat baseline when idle -- an at-a-glance signal that
        # the mic is live.  Overlaid on the Voice button's own grid cell (top-
        # right, mouse-transparent, added below), exactly like the Math light,
        # and driven from the single voice-state seam (_refresh_voice_button),
        # which fires on every state change and every theme switch.
        self._voice_wave = _VoiceWave()

        # Read Aloud: Voice is dictation IN and Read Aloud is speech OUT, so the
        # two audio features sit together.
        self._readaloud_btn = QPushButton("Read Aloud")
        self._readaloud_btn.setObjectName("RibbonPeer")
        self._readaloud_btn.setCursor(Qt.PointingHandCursor)
        self._readaloud_btn.setToolTip(
            "Read the document aloud (Ctrl+Shift+R) — "
            "voice and speed settings (Ctrl+Alt+R)")
        self._readaloud_btn.clicked.connect(self._on_readaloud)

        # Speed & Voice: seated directly under Read Aloud, the reading
        # settings beside the reading action.  A click drops the Speed & Voice
        # menu (_open_readaloud_menu): the reader's speed presets, the current
        # one checked, each dispatched as SET_READ_ALOUD_SPEED through the
        # registry, and "Voice and Language..." opening the window-supplied
        # voice picker (readaloud_opener).
        self._readaloud_menu_btn = QPushButton("Speed && Voice  \u25be")
        self._readaloud_menu_btn.setObjectName("RibbonPeer")
        self._readaloud_menu_btn.setCursor(Qt.PointingHandCursor)
        self._readaloud_menu_btn.setToolTip(_READALOUD_MENU_TIP)
        self._readaloud_menu_btn.clicked.connect(
            lambda _c=False: self._open_readaloud_menu())

        # Theme: same RibbonPeer styling; opens the theme chooser (which, via
        # the window-supplied opener, also applies the chosen theme live).
        self._theme_btn = QPushButton("Theme")
        self._theme_btn.setObjectName("RibbonPeer")
        self._theme_btn.setCursor(Qt.PointingHandCursor)
        self._theme_btn.clicked.connect(self._on_theme)

        self._collab_btn = QPushButton("Live Collab")
        self._collab_btn.setObjectName("RibbonPeer")
        self._collab_btn.setCursor(Qt.PointingHandCursor)
        self._collab_btn.setAccessibleName("Live Collab")
        self._collab_btn.setToolTip("Live Collab")
        self._collab_btn.clicked.connect(self._on_live_collab)

        # The grid is a child of the ribbon itself (an overlay), so its rows
        # never enlarge the tab strip.  Natural RibbonPeer button size, real
        # spacing between the rows: nothing is compressed or clipped.
        self._peer_container = QWidget(self)
        self._peer_container.setObjectName("RibbonPeerGrid")
        _peer_grid = QGridLayout(self._peer_container)
        _peer_grid.setContentsMargins(6, 1, 6, 3)
        _peer_grid.setHorizontalSpacing(8)
        _peer_grid.setVerticalSpacing(6)
        # Row 0: Package / LaTeX Block | Voice         | Theme
        # Row 1: Text Box              | Read Aloud    | Help
        # Row 2: Math Mode             | Speed & Voice | Live Collab
        # Column 0 reads Package / LaTeX Block -> Text Box -> Math Mode; the two
        # rich-atom INSERT peers stack directly under the block button, and the
        # Math-mode toggle drops to the third row.  Column 2 is the audio
        # column -- dictation in (Voice), speech out (Read Aloud), and the
        # reading settings (Speed & Voice) -- and column 4 the personalisation
        # column: Theme, Help, Keyboard.  Thin vertical dividers between the
        # three columns: the ribbon's own QFrame.VLine (self._sep(),
        # STUDIO_FAINT, registered in self._seps so apply_theme recolours it),
        # each spanning all THREE rows.  The grid is five columns wide --
        # button, divider, button, divider, button -- and every row carries one
        # peer per column with the same 6px vertical spacing.
        _peer_grid.addWidget(self._block_btn,     0, 0)
        _peer_grid.addWidget(self._textbox_btn,   1, 0)
        _peer_grid.addWidget(self._math_btn,      2, 0)
        # The indicator light shares the Math button's cell, aligned to its top-
        # right corner.  Added AFTER the button so it paints on top; it is mouse-
        # transparent, so the whole button stays clickable beneath it.
        _peer_grid.addWidget(self._math_led,      2, 0,
                             Qt.AlignRight | Qt.AlignTop)
        _peer_grid.addWidget(self._sep(),         0, 1, 3, 1)
        _peer_grid.addWidget(self._voice_btn,     0, 2)
        # The voice-wave indicator shares the Voice button's cell, aligned to its
        # top-right corner.  Added AFTER the button so it paints on top; it is
        # mouse-transparent, so the button stays clickable beneath it.
        _peer_grid.addWidget(self._voice_wave,    0, 2,
                             Qt.AlignRight | Qt.AlignTop)
        _peer_grid.addWidget(self._readaloud_btn, 1, 2)
        _peer_grid.addWidget(self._readaloud_menu_btn, 2, 2)
        _peer_grid.addWidget(self._sep(),         0, 3, 3, 1)
        _peer_grid.addWidget(self._theme_btn,     0, 4)
        _peer_grid.addWidget(self._help_btn,      1, 4)
        _peer_grid.addWidget(self._collab_btn,    2, 4)
        # Positioned by _position_peers() (top-right, row 1 at the tab-row
        # level, row 2 dropping into the empty header space) on resize / show /
        # theme.  Deliberately NOT added to strip_lay.

        root.addWidget(strip)

        # --- Stacked panels (one per tab), built once and kept. ---
        self._stack = QStackedWidget()
        # The stack takes only its natural height and never stretches to fill a
        # ribbon that the banner has grown taller, so the tool-button rows keep
        # their original tight spacing instead of spreading down the tall band.
        self._stack.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self._panels = {}

        self._panels[TAB_HOME] = self._build_home_panel()
        self._panels[TAB_INSERT] = self._build_insert_panel()
        self._panels[TAB_EDIT_PAGE] = self._build_edit_page_panel()
        for name in TABS:
            self._stack.addWidget(self._panels[name])

        root.addWidget(self._stack)

        # --- Persistent current-size indicator beneath the active panel. ---
        root.addWidget(self._build_size_indicator())

        # Any extra height the banner's growth adds pools here, below the tabs /
        # panel / size row, instead of being distributed between the button rows.
        # The centred banner overlay sits over this empty band, so the buttons
        # stay compact at the top exactly as they were before the banner existed.
        root.addStretch(1)

        # Centred brand banner: a mouse-transparent image overlaid in the ribbon's
        # middle band, between the left-hand tab/tool buttons and the right-hand
        # peer grid. Like the peer grid it is an overlay CHILD of the ribbon (not
        # a member of any layout), so it never enlarges the strip, and like the
        # Math-mode LED it is mouse-transparent, so it never intercepts a click.
        # _position_banner() measures the gap and places it on every resize / show
        # / theme change / tab switch; Focus Mode hides it for free by hiding the
        # ribbon. Created before the first _activate() so the initial tab lays it
        # out too.
        # The ribbon's natural minimum height, captured before the banner can grow
        # it, is the floor _apply_banner_min_height() never goes below.
        self._banner_base_min_height = self.minimumHeight()
        # Brand logo overlaid at the ribbon's top-left, sized to the toolbar band
        # height so it is as large as possible without ever growing the strip. A
        # mouse-transparent decoration (clicks pass through); _position_logo -- run
        # from _position_banner on every resize / show / theme change / tab switch
        # -- fits it and reserves the tab strip's left margin so the tab buttons
        # sit clear of it. Kept hidden if the artwork cannot be loaded.
        self._logo_src = self._load_logo_pixmap()
        self._ui_logo = QLabel(self)
        self._ui_logo.setObjectName("RibbonLogo")
        self._ui_logo.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._ui_logo.setFocusPolicy(Qt.NoFocus)
        self._ui_logo.setStyleSheet("background: transparent;")
        if self._logo_src is None:
            self._ui_logo.hide()
        self._ui_banner = UiBanner(self)
        self._position_banner()

        # Land on Home, the default "I want to type" tab.
        self._activate(TAB_HOME)
        self.sync_from_document()

        # The ribbon is mouse-driven chrome; none of its controls should take
        # the keyboard off the page. Done after the full build (the embedded
        # Edit Page panel included), so every tab, command button and selector
        # is covered and a click never forces a re-click on the canvas to type.
        disable_chrome_focus(self)

        # DraftBuffer subscription: re-highlight the active scale key when
        # the pen scale changes from ANY source -- keyboard Ctrl+digit, not
        # just a strip click, which dispatches directly without passing
        # through _dispatch_and_focus's sync. Best-effort -- if the document
        # has no draft_buffer the strip still works for click input; the
        # highlight just won't follow keyboard-driven changes.
        self._subscribed = False
        self._detached = False
        try:
            self._doc.draft_buffer.subscribe(self._on_doc_event)
            self._subscribed = True
        except Exception:
            self._subscribed = False

    def detach(self):
        """Unsubscribe from the document bus. Called by the window on
        teardown; safe to call more than once.

        L-11 (2026-09-07 audit): Ribbon subscribed to the document's
        draft_buffer in __init__ but had no way to undo it -- unlike its
        siblings, which already established this exact pattern for the
        same reason (finding O-04, 2026-09-05 audit): PageRail.detach,
        DocStatusReadouts.detach, SpellController.detach, and
        AutocompleteController.detach. Destroying a Ribbon while its
        Document survived left the subscription -- a bound method
        keeping this Ribbon reachable from the document -- registered
        forever. The subscription flag is cleared only after unsubscribe
        succeeds, allowing the window's shutdown gate to retry a failure."""
        self._detached = True
        if self._subscribed:
            try:
                self._doc.draft_buffer.unsubscribe(self._on_doc_event)
            except Exception as exc:
                raise ExceptionGroup("ribbon detach failed", [exc]) from exc
            else:
                self._subscribed = False
        return True

    def shutdown_complete(self):
        """Whether the ribbon no longer owns a document subscription."""
        return self._detached and not self._subscribed

    # ------------------------------------------------------------------ #
    # Panel builders
    # ------------------------------------------------------------------ #

    def _row_panel(self):
        """A panel that stacks its controls in rows: a QVBoxLayout on the
        RibbonPanel surface, into which _panel_row() adds one horizontal row at
        a time.  Replaces the former single-row _new_panel so Home and the Math
        Editor can present their groups over two rows above the shared Size
        strip."""
        panel = QWidget()
        panel.setObjectName("RibbonPanel")
        v = QVBoxLayout(panel)
        v.setContentsMargins(8, 4, 8, 4)
        v.setSpacing(6)
        return panel, v

    def _panel_row(self, groups):
        """Build one panel row from `groups` -- a list of groups, each a list of
        already-built, already-wired widgets.  Consecutive groups are parted by a
        full-height vertical divider (the ribbon's own _sep(), registered in
        self._seps so apply_theme recolours it), giving the same divider-separated
        look as the peer grid; within a group the widgets simply sit side by side.
        A trailing stretch left-packs the row.  The row is its own RibbonPanel-
        coloured widget so the panel charcoal runs unbroken behind it."""
        row = QWidget()
        row.setObjectName("RibbonPanel")
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(6)
        for gi, group in enumerate(groups):
            if gi:
                rl.addWidget(self._sep())
            for w in group:
                rl.addWidget(w)
        rl.addStretch(1)
        return row

    def _cmd_button(self, label, command):
        """An action button that dispatches `command` through the registry and
        returns focus to the page -- the exact path the former HOME_BUTTONS /
        INSERT_ACTIONS loops wired, factored out so the two-row builders can
        create their buttons inline without repeating the lambda."""
        btn = self._action_button(label)
        btn.clicked.connect(lambda _c=False, c=command:
                            self._dispatch_and_focus(c))
        return btn

    def _action_button(self, label):
        btn = QPushButton(label)
        btn.setObjectName("RibbonAction")
        btn.setCursor(Qt.PointingHandCursor)
        return btn

    def _sep(self):
        f = vline_separator(STUDIO_FAINT)
        self._seps.append(f)
        return f

    def _update_math_led(self, on=None):
        """Paint the Math-mode indicator light for the current pen state, in the
        LIVE theme accent.

        ``on`` is the armed state; when None it is read from the button so the
        lamp always matches what the button shows.  ON: a filled disc in the
        current accent (illuminated the same colour as the theme).  OFF: a faint
        hollow ring (STUDIO_FAINT), so the lamp reads as clearly dark.  The
        stylesheet is rebuilt from the module accent globals on every call, and
        this is called from sync_from_document (every state settle) and
        apply_theme (every live theme switch, after the accent globals are
        rebound), so the lamp can never lag the theme.  A build without the
        lamp (defensive) is a no-op."""
        led = getattr(self, "_math_led", None)
        if led is None:
            return
        if on is None:
            mb = getattr(self, "_math_btn", None)
            on = bool(mb.isChecked()) if mb is not None else False
        if on:
            led.setStyleSheet(
                "QLabel#RibbonPeerLED {"
                f" background: {STUDIO_ACCENT};"
                f" border: 1px solid {STUDIO_ACCENT};"
                " border-radius: 5px; }")
        else:
            led.setStyleSheet(
                "QLabel#RibbonPeerLED {"
                " background: transparent;"
                f" border: 1px solid {STUDIO_FAINT};"
                " border-radius: 5px; }")

    def _build_home_panel(self):
        # Two rows above the shared Size strip:
        #   row 1  Open · Save · Export PDF · Import | Undo · Redo
        #   row 2  Find · Stats | Clear | Caret Position
        # The "|" are the divider-separated group breaks; each divider is a
        # full-height _sep() between the groups of its own row.  The two rows
        # group differently (row 1 breaks after four buttons, row 2 after two
        # then after one), so -- unlike the peer grid, whose rows share one
        # column structure -- a single divider cannot span both rows without
        # cutting through a button on the other; each row therefore carries its
        # own group dividers, the faithful realisation of this layout.
        panel, v = self._row_panel()
        # Import: the single entry point for bringing anything into Monolith,
        # seated beside Export PDF so the file actions -- in and out -- sit
        # together.  A click drops the Import menu (_open_import_menu): an
        # image (INSERT_MEDIA), a document (IMPORT_DOCUMENT), or LaTeX -- one
        # file or a project folder (IMPORT_LATEX) -- each dispatched through
        # the registry, the exact command path every other action uses.
        self._import_btn = self._action_button("Import  \u25be")
        self._import_btn.setToolTip(
            "Import an image, a document, or a LaTeX file or project")
        self._import_btn.clicked.connect(
            lambda _c=False: self._open_import_menu())
        # Row 1.
        v.addWidget(self._panel_row([
            [self._cmd_button("Open", "OPEN_DOC"),
             self._cmd_button("Save", "SAVE_DOC"),
             self._cmd_button("Export PDF", "EXPORT_PDF"),
             self._import_btn],
            [self._cmd_button("Undo", "UNDO"),
             self._cmd_button("Redo", "REDO")],
        ]))
        # Caret Position: the paragraph-alignment dropdown, last on row 2.  A
        # click drops the Caret Position menu (_open_caret_position_menu).
        self._caret_position_btn = self._action_button(
            "Caret Position  \u25be")
        self._caret_position_btn.clicked.connect(
            lambda _c=False: self._open_caret_position_menu())
        # Row 2: the two command groups, then the alignment dropdown last.
        v.addWidget(self._panel_row([
            [self._cmd_button("Find", "FIND"),
             self._cmd_button("Stats", "STAT"),
             self._cmd_button("Visual Diff", "VISUAL_DIFF")],
            [self._cmd_button("Clear", "CLEAR")],
            [self._caret_position_btn],
        ]))
        return panel

    def _current_caret_position(self):
        """The uniform selected-paragraph alignment, or the typing pen.

        Selection alignment is read from complete hard paragraphs because that
        is the unit the flow engine aligns. A mixed selection falls back to the
        carry-forward pen; an unset pen uses DEFAULT_HORIZONTAL_ALIGN.
        """
        doc = self._doc
        selection = getattr(doc, "selection", None)
        if (selection is not None and getattr(selection, "active", False)
                and getattr(selection, "page_idx", None) == doc.active_idx):
            glyphs = doc.glyphs
            n = len(glyphs)
            lo, hi = selection.normalized()
            lo = max(0, min(int(lo), n))
            hi = max(lo, min(int(hi), n))

            def hard_break(glyph):
                try:
                    return glyph.is_newline() or glyph.is_page_break()
                except AttributeError:
                    return False

            if lo < hi and n:
                first = lo
                if first < n and hard_break(glyphs[first]) and first > 0:
                    first -= 1
                start = first
                while start > 0 and not hard_break(glyphs[start - 1]):
                    start -= 1
                last = hi - 1
                if hard_break(glyphs[last]) and last > 0:
                    last -= 1
                end = last + 1
                while end < n and not hard_break(glyphs[end]):
                    end += 1

                paragraph_values = []
                paragraph = []
                for glyph in glyphs[start:end]:
                    if hard_break(glyph):
                        if paragraph:
                            paragraph_values.append(next(
                                (getattr(g, "align", None) for g in paragraph
                                 if getattr(g, "align", None)
                                 in CARET_POSITION_VALUES),
                                DEFAULT_HORIZONTAL_ALIGN))
                        paragraph = []
                    else:
                        paragraph.append(glyph)
                if paragraph:
                    paragraph_values.append(next(
                        (getattr(g, "align", None) for g in paragraph
                         if getattr(g, "align", None)
                         in CARET_POSITION_VALUES),
                        DEFAULT_HORIZONTAL_ALIGN))
                if (paragraph_values and all(
                        value == paragraph_values[0]
                        for value in paragraph_values[1:])):
                    return paragraph_values[0]

        align = getattr(self._doc, "pen_align", None)
        if align not in CARET_POSITION_VALUES:
            align = DEFAULT_HORIZONTAL_ALIGN
        return align

    def _open_caret_position_menu(self):
        """Pop the Caret Position menu at its button: Left, Center, Right and
        Full Justification (CARET_POSITIONS), the active one checked.

        Paragraph alignment: explicit setters for the four per-line aligns the
        flow engine and the PDF export already honour.  Each choice dispatches
        SET_LINE_ALIGN with its value through the registry, and Ctrl+E cycles
        through the same four in this order (ToggleLineAlignCommand).  The
        checked entry is read from the document when the menu opens, so it
        follows a click here, Ctrl+E and any other source alike."""
        current = self._current_caret_position()
        menu = QMenu(self._caret_position_btn)
        menu.setStyleSheet(_ribbon_menu_qss())
        add_scrollable_menu_items(
            menu,
            [(label, (lambda v=value:
                      self._dispatch_and_focus("SET_LINE_ALIGN", value=v)))
             for label, value in CARET_POSITIONS],
            current=CARET_POSITION_VALUES.index(current))
        # Drop the menu directly beneath the button, left edges aligned.
        menu.exec(self._caret_position_btn.mapToGlobal(
            self._caret_position_btn.rect().bottomLeft()))

    def _build_insert_panel(self):
        # Two rows above the shared Size strip:
        #   row 1  New Page · Symbol... | Math Expressions · Notes
        #   row 2  Number Equation · Cross-Reference | Diagram/Editor · Table
        # Same "|" divider-separated groups as Home, each divider full-height
        # within its own row.
        panel, v = self._row_panel()
        # Row 1: the two non-dialog actions, then the Math Expressions dropdown.
        # The ten math structures are nested under one "Math Expressions" menu
        # rather than shown as ten separate buttons.  The menu opens each
        # structure's insert dialog through the SAME _open_structure path the
        # individual buttons used, so the dialogs, their commands, and the
        # Alt+<letter> shortcuts are all unchanged -- only the surface differs.
        self._math_menu_btn = self._action_button("Math Expressions  \u25be")
        self._math_menu_btn.clicked.connect(self._open_math_menu)
        # The two notes -- a footnote and a margin note -- share one Notes
        # menu beside it, the same dropdown surface, so the row stays short
        # and the second row keeps its width (the banner's gap is measured
        # from the wider row).
        self._notes_menu_btn = self._action_button("Notes  \u25be")
        self._notes_menu_btn.clicked.connect(self._open_notes_menu)
        v.addWidget(self._panel_row([
            [self._cmd_button(label, command)
             for label, command in INSERT_ACTIONS],
            [self._math_menu_btn, self._notes_menu_btn],
        ]))
        # Row 2.
        # Numbered display equations: toggle the equation at the
        # caret into a centred, auto-numbered display equation (or clear it).
        # Dispatches through the same registry path as every other insert.
        eqnum_btn = self._action_button("Number Equation")
        eqnum_btn.clicked.connect(
            lambda _c=False: self._dispatch_and_focus("TOGGLE_EQUATION_NUMBER"))
        # Cross-reference to a numbered equation: pick a numbered
        # equation and drop a reference atom that shows its "(N)" and exports as
        # \eqref.  Same registry dispatch as every other insert.
        eqref_btn = self._action_button("Cross-Reference")
        eqref_btn.clicked.connect(
            lambda _c=False: self._dispatch_and_focus("INSERT_EQUATION_REF"))
        # Drawing/diagram editor: its own launcher (a modal canvas), not a
        # one-shot structure dialog, so it routes through _open_figure
        # rather than _open_structure.
        figure_btn = self._action_button("Diagram/Editor")
        figure_btn.clicked.connect(lambda _c=False: self._open_figure())
        # Table: opens a small dialog to choose the grid size (columns then
        # rows); on Insert it dispatches INSERT_TABLE with those dimensions.
        # Routes through the page view's verified dialog opener like the math
        # structures, not a direct default-grid dispatch.
        table_btn = self._action_button("Table")
        table_btn.clicked.connect(
            lambda _c=False: self._open_structure("INSERT_TABLE"))
        v.addWidget(self._panel_row([
            [eqnum_btn, eqref_btn],
            [figure_btn, table_btn],
        ]))
        return panel

    def _build_edit_page_panel(self):
        # The Edit Page tab is the EditPagePanel, laid out in two
        # rows: LaTeX Font, Bold, Italic, Color, Format Painter (row 1); Full Page,
        # Zoom, Page Setup (row 2).  Page Border and Line Break are reached from
        # inside Page Setup.  notify_sync lets it refresh the shared Size strip
        # after a pen change.
        self.edit_page = EditPagePanel(
            self._reg, self._doc, self._pv,
            status_setter=self._status, notify_sync=self.sync_from_document)
        return self.edit_page

    def _build_size_indicator(self):
        """A live, clickable size control showing the size currently in use.
        Clicking it pops a menu of every pen size and applies the chosen one, so
        the size can be set right here on Home without switching to the Edit Page
        tab or using a Ctrl+0-9 shortcut. It reuses the SET_PEN_SCALE command and
        the SCALE_POINTS_PT list (no new command, no new sizes) and is kept live
        by sync_from_document, which fires on the pen_scale event (Ctrl+0-9, the
        Edit Page size control, or a pick here) and on init."""
        strip = QWidget()
        strip.setObjectName("RibbonScaleStrip")
        lay = QHBoxLayout(strip)
        lay.setContentsMargins(8, 0, 8, 4)
        lay.setSpacing(6)

        lay.addWidget(QLabel("Size:"))

        idx = int(getattr(self._doc, "pen_scale_idx", DEFAULT_SCALE_IDX))
        if not (0 <= idx < len(SCALE_POINTS_PT)):
            idx = DEFAULT_SCALE_IDX
        # A clickable button (was a read-only label): the trailing caret signals
        # the dropdown. It adopts the existing RibbonAction button style rather
        # than introduce a new look, and pops its size menu via _open_size_menu.
        self._size_indicator = QPushButton(self._size_caption(idx))
        self._size_indicator.setObjectName("RibbonAction")
        self._size_indicator.setCursor(Qt.PointingHandCursor)
        self._size_indicator.clicked.connect(self._open_size_menu)
        lay.addWidget(self._size_indicator)

        lay.addStretch(1)
        return strip

    def _size_caption(self, idx):
        """The size control's caption for scale index `idx`: the point size plus
        a dropdown caret (e.g. '12pt  \u25be'). The single formatter shared by
        the builder and sync_from_document so the two can never drift."""
        if not (0 <= idx < len(SCALE_POINTS_PT)):
            idx = DEFAULT_SCALE_IDX
        return f"{_fmt_pt(SCALE_POINTS_PT[idx])}pt  \u25be"

    def _open_size_menu(self):
        """Pop a menu of every pen size at the size control and apply the chosen
        one through the existing SET_PEN_SCALE command -- the same command the
        Edit Page size dropdown and the Ctrl+0-9 shortcuts use, so all three stay
        in agreement. The size currently in use is checkmarked. Dispatching via
        _dispatch_and_focus refreshes this caption and returns focus to the page,
        exactly like every other ribbon action."""
        cur = int(getattr(self._doc, "pen_scale_idx", DEFAULT_SCALE_IDX))
        menu = QMenu(self._size_indicator)
        # Ten sizes -> the menu collapses to a scrollable list (eight visible,
        # rest scroll); the size in use is the highlighted row.  Same SET_PEN_SCALE
        # dispatch as before.
        add_scrollable_menu_items(
            menu,
            [(f"{_fmt_pt(pt)}pt",
              (lambda idx=i:
               self._dispatch_and_focus("SET_PEN_SCALE", idx=idx)))
             for i, pt in enumerate(SCALE_POINTS_PT)],
            current=cur,
            # Size labels are short ("12pt"), so the menu has no reason to be
            # wide: cap it at ~1 inch (96 logical px).  The elegant accent-fade
            # highlight is now the shared default for every scrollable menu.
            max_width=96)
        # Drop the menu directly beneath the control, left edges aligned.
        menu.exec(self._size_indicator.mapToGlobal(
            self._size_indicator.rect().bottomLeft()))

    # ------------------------------------------------------------------ #
    # Actions
    # ------------------------------------------------------------------ #

    def _activate(self, name):
        btn = self._tab_buttons.get(name)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)
        panel = self._panels.get(name)
        if panel is not None:
            self._stack.setCurrentWidget(panel)
            # A different tab packs a different run of buttons on the left, moving
            # the central gap, so re-place the banner for the new panel.
            self._position_banner()

    def _focus_page(self):
        if self._pv is not None:
            self._pv.setFocus()

    def _dispatch_and_focus(self, name, **kw):
        if self._reg is not None:
            self._reg.dispatch(name, **kw)
        self.sync_from_document()
        self._focus_page()

    def _on_math_mode(self):
        # Math-mode peer click: toggle the inline-math pen via the registry,
        # exactly like Bold.  _dispatch_and_focus re-syncs the button's checked
        # state from Document.pen_math and returns focus to the page so typing
        # continues immediately.  Guard: with no registry the button is inert
        # rather than raising.
        self._dispatch_and_focus("SET_PEN_MATH")

    def _leave_canvas(self):
        """Turn OFF canvas voice dictation when the user opens a surface that
        diverts from the page.  At the instant a ribbon action fires no dialog is
        open yet, so the only thing that can be listening is canvas dictation:
        stopping it here means diverting to a modal (LaTeX block, figure editor, a
        math-structure dialog, keyboard shortcuts, theme, help) naturally silences
        the mic, and the Voice button follows via the controller's state callback.
        Fully guarded: no voice port, or voice already off, is a no-op."""
        voice = self._voice
        if voice is None:
            return
        try:
            if voice.is_listening():
                voice.stop()
        except Exception:
            pass

    def _open_structure(self, command_name):
        # Opening a structure dialog diverts from the page -> silence the mic.
        self._leave_canvas()
        # Route through the page view's verified dialog opener; it runs the
        # DIALOGS lookup + open_dialog_and_dispatch and returns focus to the
        # page itself, exactly as the Alt+<letter> shortcuts do.
        if self._pv is not None and hasattr(self._pv, "_open_structure_dialog"):
            self._pv._open_structure_dialog(command_name)
        self.sync_from_document()

    def _open_import_menu(self):
        """Pop the Import menu at its button: an image, a document, a LaTeX
        file, or a LaTeX project folder, each dispatched through the
        registry like every other ribbon action."""
        menu = QMenu(self._import_btn)
        menu.setStyleSheet(_ribbon_menu_qss())
        add_scrollable_menu_items(menu, [
            ("Image\u2026",
             lambda: self._dispatch_and_focus("INSERT_MEDIA")),
            ("Document\u2026",
             lambda: self._dispatch_and_focus("IMPORT_DOCUMENT")),
            ("LaTeX File\u2026",
             lambda: self._dispatch_and_focus("IMPORT_LATEX", pick="file")),
            ("LaTeX Project Folder\u2026",
             lambda: self._dispatch_and_focus("IMPORT_LATEX",
                                              pick="folder")),
        ])
        # Drop the menu directly beneath the button, left edges aligned.
        menu.exec(self._import_btn.mapToGlobal(
            self._import_btn.rect().bottomLeft()))

    def _open_readaloud_menu(self):
        """Pop the Speed & Voice menu at its button: the reader's speed presets
        (slowest to fastest, the current one checked), then Voice and
        Language..., which opens the voice picker.

        The speed names and the current speed come from the attached reader
        (attach_reader) -- its rate_labels() / rate_index() -- so the menu
        always shows the speed actually in force, including a step made with
        READ_FASTER / READ_SLOWER, and this module holds no copy of the
        presets.  Choosing a speed dispatches SET_READ_ALOUD_SPEED with its
        index through the registry; the window persists and applies it.  When
        the reader is unavailable (or not yet attached) the speeds are shown
        disabled -- the button's tooltip carries the reason -- and the voice
        picker stays reachable, since it explains the same thing in full."""
        reader = self._reader
        available = False
        labels = ()
        current = None
        if reader is not None:
            try:
                available = bool(reader.available())
            except Exception:
                available = False
            try:
                labels = tuple(reader.rate_labels())
            except Exception:
                labels = ()
            try:
                current = int(reader.rate_index())
            except Exception:
                current = None
        if current is not None and not (0 <= current < len(labels)):
            current = None
        menu = QMenu(self._readaloud_menu_btn)
        menu.setStyleSheet(_ribbon_menu_qss())
        if labels:
            add_scrollable_menu_items(
                menu,
                [(label, (lambda i=index: self._dispatch_and_focus(
                    "SET_READ_ALOUD_SPEED", index=i)))
                 for index, label in enumerate(labels)],
                current=current)
            if not available:
                for act in menu.actions():
                    act.setEnabled(False)
            menu.addSeparator()
        voice = menu.addAction("Voice and Language\u2026")
        voice.triggered.connect(
            lambda _checked=False: self._open_readaloud_voice())
        # Drop the menu directly beneath the button, left edges aligned.
        menu.exec(self._readaloud_menu_btn.mapToGlobal(
            self._readaloud_menu_btn.rect().bottomLeft()))

    def _open_readaloud_voice(self):
        """Open the read-aloud voice, language and speed picker.  It is a
        dialog, so it diverts from the page and silences the mic like every
        other dialog the ribbon opens.  Uses the window-supplied opener; with
        none supplied, the registry's SHOW_READ_ALOUD_SETTINGS (the same
        window-owned picker) so the entry always does something."""
        self._leave_canvas()
        opener = getattr(self, "_readaloud_opener", None)
        if callable(opener):
            opener()
            return
        if self._reg is not None:
            self._reg.dispatch("SHOW_READ_ALOUD_SETTINGS")

    def _open_notes_menu(self):
        """Pop the Notes menu at its button: Footnote (set at the foot of the
        page its mark lands on) and Margin Note (set beside its line), each
        dispatched through the registry like every other insert, and each
        opening its new note for typing at once."""
        menu = QMenu(self._notes_menu_btn)
        menu.setStyleSheet(_ribbon_menu_qss())
        add_scrollable_menu_items(menu, [
            ("Footnote",
             lambda: self._dispatch_and_focus("INSERT_FOOTNOTE")),
            ("Margin Note",
             lambda: self._dispatch_and_focus("INSERT_MARGIN_NOTE")),
        ])
        # Drop the menu directly beneath the button, left edges aligned.
        menu.exec(self._notes_menu_btn.mapToGlobal(
            self._notes_menu_btn.rect().bottomLeft()))

    def _open_math_menu(self):
        """Pop the Math Expressions menu at its button: one entry per math
        structure (INSERT_STRUCTURES, in the same order), each opening that
        structure's insert dialog through the SAME _open_structure path the
        per-structure buttons used. Behaviour is identical to clicking the old
        buttons -- only the surface is now a single dropdown."""
        menu = QMenu(self._math_menu_btn)
        menu.setStyleSheet(_ribbon_menu_qss())
        # Seventeen structures -> the menu collapses to a scrollable list (eight
        # visible, rest scroll).  Same _open_structure dispatch as before.
        add_scrollable_menu_items(
            menu,
            [(label, (lambda c=command: self._open_structure(c)))
             for label, command in INSERT_STRUCTURES])
        # Drop the menu directly beneath the button, left edges aligned.
        menu.exec(self._math_menu_btn.mapToGlobal(
            self._math_menu_btn.rect().bottomLeft()))

    def _open_figure(self):
        from monolith_qt.figure_editor import open_figure_editor

        # Opening the figure editor diverts from the page -> silence the mic.
        self._leave_canvas()
        # Open the modal figure/diagram editor (its own canvas, not a
        # one-shot structure dialog). On OK, dispatch INSERT_FLOAT so the
        # edited diagram is placed as a FREE object on the page's float layer
        # (draggable / resizable / rotatable) rather than locked into the text
        # stream; on Cancel, do nothing. Parent the modal to the window so it
        # centres and blocks correctly.
        figure, _was_edited = open_figure_editor(
            parent=self.window(), **self._board_context())
        if figure is not None:
            self._dispatch_and_focus("INSERT_FLOAT", figure=figure)
        else:
            self.sync_from_document()

    def _open_text_box(self):
        from monolith_qt.text_box_dialog import open_text_box_dialog

        # Opening the Text Box styling window diverts from the page -> silence
        # the mic, as the other insert dialogs do.  Open the modal styling window
        # (border style / stroke / colour + background on / off / colour /
        # transparency); on Insert, dispatch INSERT_TEXT_BOX with the collected
        # style so a box carrying it is placed as a FREE float on the page's
        # float layer; on Cancel, do nothing.  Mirrors _open_latex_block.
        self._leave_canvas()
        style = open_text_box_dialog(parent=self.window())
        if style is not None:
            self._dispatch_and_focus("INSERT_TEXT_BOX", **style)
        else:
            self.sync_from_document()

    def _open_latex_block(self):
        from monolith_qt.latex_block_dialog import open_latex_block_dialog

        # Opening the LaTeX block dialog diverts from the page -> silence the
        # mic, so the canvas dictation the user forgot to stop is turned off for
        # them.
        self._leave_canvas()
        # Open the modal Package / LaTeX Block dialog (a live-preview editor, not
        # a one-shot structure dialog).  On Insert, dispatch INSERT_LATEX_BLOCK
        # so the block is placed as a FREE float on the page's float layer; on
        # Cancel, do nothing.  The dialog reuses the page view's OWN render cache
        # so its preview is the same compile the canvas uses.  Read defensively
        # so a partially-built ribbon never raises here.
        cache = getattr(self._pv, "_block_render_cache", None) \
            if self._pv is not None else None
        block = open_latex_block_dialog(parent=self.window(), cache=cache)
        if block is not None:
            self._dispatch_and_focus("INSERT_LATEX_BLOCK", block=block)
        else:
            self.sync_from_document()

    def _board_context(self):
        """The WYSIWYG-board context for a NEW figure insert: the page's live
        viewport scale and the document's printable-column dimensions, so the
        editor's board is the page-shaped writable area drawn at the page's
        current zoom.  Read defensively from the held page view / document so a
        partially-built ribbon never raises here; any missing piece simply falls
        back inside the editor (live scale -> fixed editor scale; printable dims
        -> draw_model's no-context fallback)."""
        scale = None
        pv = getattr(self, "_pv", None)
        if pv is not None:
            scale = getattr(pv, "viewport_scale", None)
        board_w_pt = board_h_pt = None
        doc = getattr(self, "_doc", None)
        if doc is not None and hasattr(doc, "printable_dims_pt"):
            try:
                board_w_pt, board_h_pt = doc.printable_dims_pt()
            except Exception:
                board_w_pt = board_h_pt = None
        return {"scale": scale,
                "board_w_pt": board_w_pt, "board_h_pt": board_h_pt}

    def _on_help(self):
        # Opening Help diverts from the page -> silence the mic.
        self._leave_canvas()
        # Help keeps focus on its own view; do not steal it back to the page.
        if self._reg is not None:
            self._reg.dispatch("SHOW_HELP")

    def _on_shortcuts(self):
        # Opening the keyboard-shortcut editor diverts from the page -> silence
        # the mic.
        self._leave_canvas()
        # Keyboard button click. Use the window-supplied opener (which opens the
        # editor AND rebinds the running window live). If none was supplied,
        # fall back to the standalone editor so the button always does
        # something -- the same guarantee _on_theme makes. The import is
        # deferred to the fallback path so the ribbon carries no module-level
        # dependency on the dialog.
        opener = getattr(self, "_shortcut_opener", None)
        if callable(opener):
            opener()
            return
        try:
            from monolith_qt.shortcut_editor import open_shortcut_editor
            open_shortcut_editor(self.window())
        except Exception:
            pass

    def _on_live_collab(self):
        self._leave_canvas()
        if self._reg is not None:
            self._reg.dispatch("SHOW_LIVE_COLLAB")

    def _on_readaloud(self):
        # Read Aloud button click: START reading through the registry, which is
        # what the button is for. The voice picker is a separate chord and a
        # separate palette entry, so the common action stays one click.
        if self._reg is not None:
            self._reg.dispatch("TOGGLE_READ_ALOUD")
            return
        opener = getattr(self, "_readaloud_opener", None)
        if callable(opener):
            opener()

    def _on_theme(self):
        # Opening the theme chooser diverts from the page -> silence the mic.
        self._leave_canvas()
        # Theme button click. Use the window-supplied opener (which opens the
        # chooser AND applies the chosen theme live). If none was supplied, fall
        # back to the standalone chooser so the button always does something.
        opener = getattr(self, "_theme_opener", None)
        if callable(opener):
            opener()
            return
        try:
            from monolith_qt.theme_chooser import open_theme_chooser
            open_theme_chooser(self.window())
        except Exception:
            pass

    def apply_theme(self):
        """Live-theme hook. Rebind this module's colour globals from the
        refreshed models values, re-apply the ribbon stylesheet (its object-name
        selectors recolour every tab / peer / action / scale button in one
        pass), restyle the tracked separators and the voice button's inline state
        colour, cascade to the embedded Edit Page panel, and repaint. This re-runs
        the same styling construction performs, so the result matches a relaunch."""
        from monolith_qt import theme_runtime as _tr
        _tr.rebind_color_globals(globals())
        _tr.restyle(self, _ribbon_qss())
        restyle_separators(getattr(self, "_seps", ()), STUDIO_FAINT)
        # The Math-mode indicator light is a per-QLabel accent stylesheet, not
        # part of the ribbon sheet re-applied above, so recolour it from the
        # fresh accent here -- else the lamp alone would lag the theme until a
        # relaunch.
        self._update_math_led()
        try:
            self._refresh_voice_button()
        except Exception:
            pass
        edit = getattr(self, "edit_page", None)
        if edit is not None:
            _tr.safe_apply_theme(edit)
        # A theme change can alter the peer buttons' font metrics and therefore
        # the grid's natural size, so re-anchor it to keep it flush top-right.
        self._position_peers()
        self._position_banner()
        self.update()

    # ------------------------------------------------------------------ #
    # Peer-grid overlay placement
    # ------------------------------------------------------------------ #

    def _position_peers(self):
        """Anchor the 3x3 peer grid at the ribbon's top-right at its NATURAL
        size, so row 0 sits at the tab-row level and the rows below drop into the
        empty header space beneath -- never enlarging the tab strip.  Called on
        construction, every resize, every show, and every theme change.  Fully
        guarded: before the container exists (early construction) it is a
        no-op."""
        pc = getattr(self, "_peer_container", None)
        if pc is None:
            return
        hint = pc.sizeHint()
        w = hint.width()
        h = hint.height()
        # A small right inset from the window edge, and a 1px top inset so row 1
        # aligns with the tab buttons (which sit at y=2 in the strip).
        x = max(0, self.width() - w - 6)
        y = 1
        pc.setGeometry(x, y, w, h)
        pc.raise_()

    def _position_banner(self):
        """Place the brand banner centred inside the ribbon's TOOLBAR band -- the
        strip occupied by the tab/tool buttons on the left and the peer grid on
        the right -- in the empty gap between those two clusters.

        The banner is fitted aspect-preserved to the toolbar band's own height
        (never taller than it, never upscaled past its own resolution) and centred
        on BOTH axes: horizontally in the gap, and vertically on the toolbar's own
        axis so it sits level with the buttons. Because it is bounded to the band
        height and centred within it, its bottom never drops past the toolbar into
        the canvas. The ribbon is NOT grown to hold the banner: it keeps its
        natural toolbar height and the full document area stays with the canvas.

        The band's vertical extent is measured live from the real geometry of the
        tab buttons, the size indicator, the active panel's action buttons and the
        peer grid, so it self-corrects for theme-driven metric changes and DPI.
        Measured fresh on every call so it tracks resizes and tab switches (each
        tab packs a different run of buttons on the left, and the window width sets
        the gap width). Fully guarded: hides the banner whenever the gap or the
        band cannot be measured or is too small to hold it."""
        self._position_logo()
        banner = getattr(self, "_ui_banner", None)
        if banner is None:
            return
        pc = getattr(self, "_peer_container", None)
        aspect = banner.aspect()
        if pc is None or aspect is None or aspect <= 0:
            banner.hide()
            self._apply_banner_min_height(None)
            return

        # The banner rides inside the existing toolbar band and never enlarges the
        # ribbon, so release any earlier growth and keep the ribbon at its natural
        # height for its buttons.
        self._apply_banner_min_height(None)

        # The left-hand controls: the tab buttons, the size indicator, and the
        # active panel's action buttons. Each panel row is
        # left-packed with a trailing stretch, so the rightmost button edge is the
        # true end of the left cluster. These same widgets, with the right-hand
        # peer grid, also define the toolbar band's vertical extent.
        left_widgets = [*self._tab_buttons.values(), self._shortcut_btn]
        si = getattr(self, "_size_indicator", None)
        if si is not None:
            left_widgets.append(si)
        stack = getattr(self, "_stack", None)
        if stack is not None:
            panel = stack.currentWidget()
            if panel is not None:
                # QObject ownership is not visual containment: transient
                # dialogs opened by a panel are parented to that panel, so
                # findChildren() also returns every button in those separate
                # top-level windows.  Mapping such a dialog button into ribbon
                # coordinates can produce an arbitrarily large right edge,
                # inflate minimumWidth(), and push the brand banner off-screen.
                # Ribbon geometry is therefore derived only from visible
                # controls in this same top-level window.
                panel_window = panel.window()
                left_widgets.extend(
                    w for w in panel.findChildren(QPushButton)
                    if (not w.isWindow()
                        and w.window() is panel_window
                        and w.isVisibleTo(panel)))

        left = 0
        band_top = None
        band_bottom = None
        for w in left_widgets:
            try:
                if (w.window() is not self.window()
                        or not w.isVisibleTo(self)):
                    continue
                tl = w.mapTo(self, w.rect().topLeft())
                br = w.mapTo(self, w.rect().bottomRight())
                if br.x() > left:
                    left = br.x()
                if band_top is None or tl.y() < band_top:
                    band_top = tl.y()
                if band_bottom is None or br.y() > band_bottom:
                    band_bottom = br.y()
            except Exception:
                pass

        # Fold the right-hand peer grid into the band's vertical extent so the
        # banner is centred on the whole toolbar, not just the left cluster.
        try:
            ptl = pc.mapTo(self, pc.rect().topLeft())
            pbr = pc.mapTo(self, pc.rect().bottomRight())
            if band_top is None or ptl.y() < band_top:
                band_top = ptl.y()
            if band_bottom is None or pbr.y() > band_bottom:
                band_bottom = pbr.y()
        except Exception:
            pass

        if band_top is None or band_bottom is None or band_bottom <= band_top:
            banner.hide()
            return

        # Size the banner as a fraction of the RIBBON width, not the gap between
        # the button clusters. That gap collapses as the window narrows -- the
        # right peer grid slides left into it and, on a small window, the two
        # clusters overlap outright -- which is what made the banner shrink to
        # nothing. Sizing off the ribbon width instead lets the banner scale
        # uniformly with the window and stay visible at every size, with the space
        # around it staying visually consistent.
        BANNER_WIDTH_FRAC = 0.32   # banner width as a fraction of the ribbon width
        MARGIN_Y = 10              # inside the toolbar band

        band_h = band_bottom - band_top
        avail_h = band_h - 2 * MARGIN_Y
        box_w = int(self.width() * BANNER_WIDTH_FRAC)
        if avail_h <= 0 or box_w <= 0:
            banner.hide()
            return

        # Stop the window shrinking to the point the banner would meet the buttons.
        # The banner is BANNER_WIDTH_FRAC of the width and centred, so it needs the
        # left cluster, itself, and the right peer grid to fit with a small gap each
        # side: solving (left + peer_width + 2*gap) <= width * (1 - BANNER_WIDTH_FRAC)
        # for width gives the floor below. Declared as the ribbon's OWN minimum
        # width, it propagates up to the window -- whose frameless edge-resize
        # honours minimumSize -- so the drag simply stops there and the banner never
        # overlaps. left and the peer-grid width do not change with the window
        # width, so this is stable; set only when it changes, so enforcing it via a
        # resize cannot loop.
        EDGE_GAP = 16   # min gap between the banner and each button cluster
        min_w = int(math.ceil(
            (left + pc.width() + 2 * EDGE_GAP) / (1.0 - BANNER_WIDTH_FRAC)))
        if self.minimumWidth() != min_w:
            self.setMinimumWidth(min_w)

        # Fit the banner aspect-preserved into the box (capped by the band height
        # so it never overflows the toolbar) and centre it on the gap's centre --
        # which tracks the ribbon's centre -- and vertically on the band. At narrow
        # widths the banner may extend over the buttons, but it is a mouse-
        # transparent overlay: clicks pass straight through, so it stays decoration
        # only -- always visible, uniformly scaled with the window.
        # A gentle reduction from the full fit box so the banner reads a touch
        # smaller and more elegant.  Applied uniformly to both axes so the
        # aspect-preserved banner shrinks by the same fraction whichever
        # dimension binds (width at narrow windows, band height at wide ones).
        # Purely a size trim: the banner stays centred on the ribbon's centre
        # and on the band, and the crisp DPR render is unaffected.
        BANNER_SCALE = 0.90
        fit_w = max(1, int(box_w * BANNER_SCALE))
        fit_h = max(1, int(avail_h * BANNER_SCALE))
        cx = (left + pc.x()) // 2
        cy = (band_top + band_bottom) // 2
        banner.fit_into(cx - fit_w // 2, cy - fit_h // 2, fit_w, fit_h)

    def _load_logo_pixmap(self):
        """Load the brand-logo artwork once, resolved next to this module. Returns
        a non-null QPixmap or None; fully guarded so a missing / unreadable asset
        can never affect the ribbon."""
        try:
            path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "monolith_ribbon_logo.png")
            if os.path.isfile(path):
                pm = QPixmap(path)
                if not pm.isNull():
                    return pm
        except Exception:
            pass
        return None

    def _position_logo(self):
        """Place the brand logo at the ribbon's top-left, sized to the toolbar
        band height (never taller, so the strip never grows), aspect-preserved,
        and reserve that width of the tab strip's left margin so the tab buttons
        sit clear of it. The band height is the peer grid's height -- the tallest
        toolbar element -- so the logo is as tall as the band. Fully guarded and
        run from _position_banner, so it tracks every resize / show / theme change
        / tab switch. A missing asset leaves the strip's default margin intact."""
        logo = getattr(self, "_ui_logo", None)
        src = getattr(self, "_logo_src", None)
        if logo is None or src is None:
            return
        pc = getattr(self, "_peer_container", None)
        if pc is None:
            return
        MARGIN = 6   # inside the band, top and bottom
        INSET = 6    # from the ribbon's left edge
        GAP = 8      # between the logo and the first tab button
        band_h = pc.height() or pc.sizeHint().height()
        avail_h = band_h - 2 * MARGIN
        if avail_h <= 0 or src.height() <= 0:
            logo.hide()
            self._reserve_logo_space(6)
            return
        scaled = src.scaledToHeight(avail_h, Qt.SmoothTransformation)
        logo.setPixmap(scaled)
        logo.setFixedSize(scaled.size())
        logo.move(INSET, MARGIN + 1)
        logo.show()
        logo.raise_()
        self._reserve_logo_space(INSET + scaled.width() + GAP)

    def _reserve_logo_space(self, left):
        """Set the tab strip's left content margin to ``left`` so the tab buttons
        clear the logo. Guarded to change it only when it differs, so the relayout
        it triggers converges rather than loops (the logo width is stable for a
        given band height)."""
        sl = getattr(self, "_strip_lay", None)
        if sl is None:
            return
        m = sl.contentsMargins()
        if m.left() != left:
            sl.setContentsMargins(left, m.top(), m.right(), m.bottom())

    def _apply_banner_min_height(self, needed):
        """Grow (or release) the ribbon's minimum height so its central band is
        tall enough to hold the brand banner at its top/bottom margins.

        ``needed`` is the required total ribbon height in pixels, or None to
        release the growth (banner hidden). The floor is the ribbon's own natural
        minimum captured at construction, so releasing never shrinks the ribbon
        below what it needs for its buttons. Guarded to set the value only when it
        actually changes: setting it re-triggers layout (and thus this method via
        resizeEvent), and the guard makes that cascade converge in one extra pass
        rather than loop -- the ribbon's width, and hence the gap and ``needed``,
        do not change when only its height changes."""
        base = getattr(self, "_banner_base_min_height", 0)
        want = base if needed is None else max(base, needed)
        if self.minimumHeight() != want:
            self.setMinimumHeight(want)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_peers()
        self._position_banner()

    def showEvent(self, event):
        super().showEvent(event)
        self._position_peers()
        self._position_banner()

    def _on_voice(self):
        # Voice button click. Always gives VISIBLE feedback: start/stop
        # listening when the engine is available, otherwise pop the exact
        # reason it can't -- so a click is never a silent no-op.
        voice = self._voice
        if voice is None:
            self._voice_message(
                "Voice is not wired up: the ribbon has no VoiceController.\n\n"
                "Check that the window builds the VoiceController and calls "
                "ribbon.attach_voice(...) after the ribbon.")
            return
        if not voice.available:
            self._voice_message(
                "Voice is unavailable.\n\n"
                + (voice.unavailable_reason or "no engine") + "\n\n"
                "Run setup_voice.py once to install the speech backend.")
            self._refresh_voice_button()
            return
        try:
            voice.toggle()
        except Exception as ex:
            self._voice_message("Voice failed to toggle:\n%s" % ex)
        self._refresh_voice_button()

    def attach_voice(self, controller):
        """Wire the VoiceController to the Voice button (called by the window
        after both exist). The controller's state callback keeps the button's
        label/colour in sync, including when voice stops itself."""
        self._voice = controller
        if controller is not None:
            try:
                controller.set_state_callback(
                    lambda _listening: self._refresh_voice_button())
            except Exception:
                pass
            # Feed the live mic level to the voice-wave indicator so the bars
            # react to the speaker's voice.  Delivered on the GUI thread by the
            # controller's poll, so touching the widget here is safe.  Best-
            # effort: a controller without a level channel simply never calls it
            # and the wave falls back to its listening animation.
            try:
                controller.set_level_callback(self._on_voice_level)
            except Exception:
                pass
        self._refresh_voice_button()

    def attach_reader(self, reader):
        """Wire the read-aloud reader to the Speed & Voice menu (called by the
        window after both exist, as attach_voice is).  The menu reads the
        speed names and the current speed from it each time it opens.  When the
        reader is unavailable its reason becomes the button's tooltip, so the
        disabled speeds explain themselves."""
        self._reader = reader
        btn = getattr(self, "_readaloud_menu_btn", None)
        if btn is None:
            return
        reason = ""
        if reader is not None:
            try:
                if not reader.available():
                    reason = str(reader.unavailable_reason() or "")
            except Exception:
                reason = ""
        if reason:
            btn.setToolTip("Read-aloud is unavailable: %s" % reason)
        else:
            btn.setToolTip(_READALOUD_MENU_TIP)

    def _voice_message(self, msg):
        # Unmissable feedback for the Voice button (a status-bar line is too
        # easy to miss).
        try:
            QMessageBox.information(self, "Voice", msg)
        except Exception:
            self._status(msg)

    def _refresh_voice_button(self):
        # Sync the button label/colour to the current voice state:
        # "Loading…" while the model loads, "Opening…" while the microphone
        # opens, "Listening…" once it is open -- in the hover colour while
        # active -- and "Voice" in the default colour otherwise.
        btn = getattr(self, "_voice_btn", None)
        if btn is None:
            return
        voice = self._voice
        listening = False
        try:
            if voice is not None and voice.is_listening():
                listening = True
                state = voice.state() if hasattr(voice, "state") \
                    else "listening"
                labels = {"loading": "Loading…", "opening": "Opening…"}
                btn.setText(labels.get(state, "Listening…"))
                btn.setStyleSheet("color: %s;" % STUDIO_RIBBON_HOVER)
            else:
                btn.setText("Voice")
                btn.setStyleSheet("")
        except Exception:
            pass
        # Drive the voice-wave indicator from the SAME state on the SAME seam:
        # animate in the live accent while listening, rest flat when idle, and
        # recolour to the current accent on every theme switch (apply_theme
        # routes through here).  Guarded so a build without the widget is inert.
        wave = getattr(self, "_voice_wave", None)
        if wave is not None:
            try:
                wave.set_accent(STUDIO_ACCENT)
                wave.set_active(listening)
            except Exception:
                pass

    def _on_voice_level(self, level):
        """Feed the live microphone level to the voice-wave indicator.  Invoked
        on the GUI thread by the VoiceController's poll while listening, so it is
        safe to touch the widget directly.  Guarded so a callback fault can never
        disturb the dictation poll that calls it."""
        wave = getattr(self, "_voice_wave", None)
        if wave is not None:
            try:
                wave.set_level(level)
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # State sync
    # ------------------------------------------------------------------ #

    def sync_from_document(self):
        """Reflect current pen state: update the current-size indicator and
        forward to the embedded Edit Page panel so its controls stay in step.
        Driven by the pen_scale event (Ctrl+0-9 or the Edit Page size control)
        via _on_doc_event, and by the ribbon's own dispatches."""
        idx = int(getattr(self._doc, "pen_scale_idx", DEFAULT_SCALE_IDX))
        if not (0 <= idx < len(SCALE_POINTS_PT)):
            idx = DEFAULT_SCALE_IDX
        if getattr(self, "_size_indicator", None) is not None:
            self._size_indicator.setText(self._size_caption(idx))
        # Reflect the active alignment onto the Caret Position button's
        # tooltip, so the mode in force reads on hover without opening the menu
        # (the menu itself checks it when it opens).
        cpb = getattr(self, "_caret_position_btn", None)
        if cpb is not None:
            align = self._current_caret_position()
            label = CARET_POSITIONS[CARET_POSITION_VALUES.index(align)][0]
            cpb.setToolTip("Caret position: %s (Ctrl+E cycles)" % label)
        # Reflect Math mode (Document.pen_math) onto the checkable Math peer.
        # Idempotent and guarded: the assignment only fires on a real change,
        # so it neither loops nor emits a spurious toggle, and a build without
        # the button (defensive) is a no-op.
        mb = getattr(self, "_math_btn", None)
        if mb is not None:
            want = bool(getattr(self._doc, "pen_math", False))
            if mb.isChecked() != want:
                mb.setChecked(want)
            # Reflect the state onto the indicator light every time (not only on
            # a change), so the lamp is correct on the first sync where the
            # button already matches the document.
            self._update_math_led(want)
        if hasattr(self, "edit_page") and self.edit_page is not None:
            self.edit_page.sync_from_document()

    def _on_doc_event(self, event):
        """DraftBuffer observer callback. The pen_scale event (emitted by
        SetPenScaleCommand) refreshes the current-size indicator, and the
        pen_align event (emitted by the alignment commands) refreshes the Caret
        Position button's tooltip, and the pen_style event (emitted by the Bold
        and Italic commands) the Edit Page's Bold and Italic buttons -- so a
        keyboard Ctrl+digit, Ctrl+E, Ctrl+B or Ctrl+I follows, exactly as a
        ribbon click does. Any other event kind is
        ignored. The refresh re-reads the live document state (already set
        before the notify), so it needs no payload."""
        if self._detached or not event:
            return
        try:
            kind = event[0]
        except Exception:
            return
        if kind in ("pen_scale", "pen_align", "pen_style", "pen_math"):
            self.sync_from_document()
