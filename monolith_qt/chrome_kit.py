"""monolith_qt.chrome_kit -- shared chrome-widget behaviours.

Four things the Qt chrome repeats across surfaces live here once:

1. the drag-to-move behaviour of the floating popup frames (Find bar,
   Command palette, Diagnostics panel) and their top-right parking;
2. the faint vertical divider the ribbon and the page-setup bar place
   between their control groups, plus its live-theme recolour;
3. the themed title bar a frameless dedicated window wears -- its window
   title and a theme-accent close button (matching the Find & Replace
   window's), with drag-to-move of the whole window by the bar;
4. the edge / corner resize a frameless dedicated window needs once it has
   no native frame -- handed to the platform's OWN resize so it matches the
   native border it replaces (all edges and corners, plus Windows Aero-Snap).

Each of those frames is a child QFrame over the canvas that the user can
drag by its chrome; once dragged it stops auto-positioning and stays where
it was put.  The three classes carried the identical press / move / release
handlers and the identical "park in the canvas's top-right corner"
placement (2026-09-07 audit, D-13).  This module holds that behaviour once.

``DraggableFrameMixin`` is a plain Python mixin placed BEFORE the Qt base in
the class statement (``class FindBar(DraggableFrameMixin, QFrame)``), so its
event handlers run first and defer to the Qt base through ``super()`` for any
button / state they do not consume.  It keeps the SAME attribute names the
frames already used (``_drag_anchor``, ``_drag_origin``, ``_user_moved``) so
every existing reader of that state (``FindBar.user_moved``, the palettes'
``_reposition`` guards) is untouched.

The frame is clamped inside its parent while dragged, so it can never be
dragged off the canvas; with no parent it moves freely.
"""

from PySide6.QtCore import Qt, Signal, QObject, QEvent, QRect, QPropertyAnimation, QEasingCurve
from PySide6.QtGui import QPixmap, QIcon
from PySide6.QtWidgets import QApplication, QFrame, QWidget, QHBoxLayout, QLabel, QToolButton, QFormLayout

# Read the theme colour roles at call time from the single source of truth
# (monolith_core.models, refreshed in place by refresh_runtime_colors on a live
# switch) rather than capturing them at module scope. A per-open title bar built
# from these always reflects the theme in force at construction, so this toolkit
# needs no entry in app._THEMED_MODULES and the theme-registry audit correctly
# excludes it (it captures no themed name at module scope).
from monolith_core import models
from monolith_qt.ui_highlight import hover_bg

__all__ = [
    "DraggableFrameMixin",
    "cycle_tab_focus",
    "park_top_right",
    "vline_separator",
    "restyle_separators",
    "ThemedTitleBar",
    "FramelessResizer",
    "wear_themed_titlebar",
]


class DraggableFrameMixin:
    """Drag-to-move by left button anywhere on the frame's own surface.

    Child widgets that consume their own mouse events (fields, lists,
    buttons) never start a drag; only presses that reach the frame do.
    """

    def _init_drag_state(self):
        """Reset the drag bookkeeping.  Call once from ``__init__``."""
        self._drag_anchor = None
        self._drag_origin = None
        self._user_moved = False

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag_anchor = e.globalPosition().toPoint()
            self._drag_origin = self.pos()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag_anchor is not None and (e.buttons() & Qt.LeftButton):
            delta = e.globalPosition().toPoint() - self._drag_anchor
            new_pos = self._drag_origin + delta
            parent = self.parentWidget()
            if parent is not None:
                max_x = max(0, parent.width() - self.width())
                max_y = max(0, parent.height() - self.height())
                nx = min(max(0, new_pos.x()), max_x)
                ny = min(max(0, new_pos.y()), max_y)
                self.move(nx, ny)
            else:
                self.move(new_pos)
            self._user_moved = True
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag_anchor = None
        self._drag_origin = None
        super().mouseReleaseEvent(e)


def cycle_tab_focus(frame, forward=True):
    """Cycle live, enabled Tab stops inside one visible floating surface.

    Consume Tab even when no control is available, so the key cannot enter
    the canvas behind an overlay. Other chrome keeps its native traversal
    unless it explicitly calls this helper.
    """
    if not frame.isVisible():
        return False
    stops = []
    seen = {frame}
    candidate = frame.nextInFocusChain()
    while candidate not in seen:
        seen.add(candidate)
        if (frame.isAncestorOf(candidate) and candidate.isVisibleTo(frame)
                and candidate.isEnabled()
                and candidate.focusPolicy() & Qt.FocusPolicy.TabFocus):
            stops.append(candidate)
        candidate = candidate.nextInFocusChain()
    if not stops:
        return True
    current = QApplication.focusWidget()
    index = next((i for i, widget in enumerate(stops)
                  if widget is current or widget.focusProxy() is current), None)
    if index is None:
        target = stops[0 if forward else -1]
    else:
        target = stops[(index + (1 if forward else -1)) % len(stops)]
    target.setFocus(Qt.FocusReason.TabFocusReason if forward
                    else Qt.FocusReason.BacktabFocusReason)
    return True


def park_top_right(frame, scroll, right_margin_px, top_margin_px,
                   edge_margin_px):
    """Place ``frame`` in the top-right corner of ``scroll`` (the canvas
    scroll area it floats over), unless the user has dragged it.

    A hidden frame, a missing scroll area, or a user-moved frame is left
    alone.  ``adjustSize`` runs first so the placement uses the frame's
    current natural width; the x coordinate never goes below
    ``edge_margin_px`` so a narrow canvas cannot push the frame off its left
    edge.
    """
    if not frame.isVisible() or scroll is None:
        return
    if frame._user_moved:
        return
    frame.adjustSize()
    x = scroll.width() - frame.width() - right_margin_px
    y = top_margin_px
    frame.move(max(edge_margin_px, int(x)), int(y))


def _separator_qss(color_hex):
    return f"color: {color_hex};"


def vline_separator(color_hex):
    """A thin vertical divider (``QFrame.VLine``) in ``color_hex`` -- the faint
    theme role the ribbon and page-setup bar use between control groups.  The
    caller keeps the returned frame in its own list so
    :func:`restyle_separators` can recolour it on a live theme switch."""
    f = QFrame()
    f.setFrameShape(QFrame.VLine)
    f.setStyleSheet(_separator_qss(color_hex))
    return f


def restyle_separators(separators, color_hex):
    """Recolour every divider from :func:`vline_separator` to ``color_hex``
    (the freshly rebound faint role).  A divider Qt has already destroyed --
    a stale reference during teardown -- is skipped rather than aborting the
    restyle of the others, the same per-widget guard the callers' own
    ``apply_theme`` hooks apply."""
    for sep in separators:
        try:
            sep.setStyleSheet(_separator_qss(color_hex))
        except RuntimeError:
            continue


class ThemedTitleBar(QWidget):
    """The title bar a frameless dedicated window wears so its top-right close
    button honours the active theme, exactly like the Find & Replace window's.

    A frameless top-level window (``Qt.FramelessWindowHint``) has no native OS
    title bar, so the operating system draws no close button that Qt could not
    theme. This widget supplies the replacement chrome in the themed UI itself:
    the window title on the left and a theme-ACCENT close button (``\u2715``, the
    same glyph and styling the Find & Replace bar uses) on the right, and it
    lets the user drag the whole window by the bar.

    It is a plain child ``QWidget`` a window drops in as the first row of its
    layout; it owns no window logic. Closing is surfaced as the
    :attr:`closeRequested` signal, which the host wires to whatever the native
    close previously did (a dialog wires it to ``reject``), so the button's
    meaning is the host's to define and this widget stays decoupled from it.

    Colours are read from :mod:`monolith_core.models` -- the single source of
    truth, refreshed in place on a live theme switch -- at
    :meth:`apply_theme` time, which the constructor calls once. A per-open window
    is therefore always built in the theme in force; a persistent host re-themes
    the bar by calling :meth:`apply_theme` again from its own ``apply_theme``.
    """

    closeRequested = Signal()
    # Emitted when the maximise state changes (button, double-click, or an adopted
    # external maximise), so a host can react -- e.g. drop its content margins when
    # maximised and restore them when normal.
    maximizeChanged = Signal(bool)

    # Left-of-title icon size (px). A titlebar-scale glyph -- the same visual
    # weight as the title text and the close button -- for a frameless window
    # that wants its app icon shown where a native title bar would carry it.
    _ICON_PX = 18

    def __init__(self, parent, title="", min_max=False, system_move=False,
                 icon=None):
        super().__init__(parent)
        self.setObjectName("ChromeTitleBar")
        # system_move hands a title-bar drag to the platform's own move (native
        # Aero-Snap, multi-monitor, and restore-on-drag of a maximised window),
        # mirroring how FramelessResizer hands resizing to startSystemResize. Off
        # by default, so the compact dialogs keep their manual in-bar drag.
        self._system_move = bool(system_move)

        # Optional app icon at the far left, where a native OS title bar carries
        # it. Off by default (``icon is None``), so every existing converted
        # window is byte-unchanged; a window that wants the glyph (the crash-
        # recovery prompt) passes a QIcon or QPixmap. A QIcon is asked for the
        # frame nearest _ICON_PX (crisp from a multi-size .ico); a QPixmap is
        # scaled smoothly. Mouse-transparent so a drag on the icon still moves
        # the window through the bar.
        self._icon_label = None
        pm = self._icon_pixmap(icon)
        if pm is not None and not pm.isNull():
            self._icon_label = QLabel(self)
            self._icon_label.setObjectName("ChromeIcon")
            self._icon_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            self._icon_label.setFocusPolicy(Qt.NoFocus)
            self._icon_label.setPixmap(pm)

        self._title = QLabel(title, self)
        self._title.setObjectName("ChromeTitle")

        self._close_btn = QToolButton(self)
        self._close_btn.setObjectName("ChromeClose")
        self._close_btn.setText("\u2715")            # multiplication x
        self._close_btn.setToolTip("Close (Esc)")
        self._close_btn.setFocusPolicy(Qt.NoFocus)
        self._close_btn.setCursor(Qt.PointingHandCursor)
        self._close_btn.clicked.connect(self.closeRequested.emit)

        # Optional minimise / maximise-restore buttons, for a frameless window
        # that natively carried them (the diagram editor, the main window). They
        # mirror the native buttons exactly -- minimise -> showMinimized, the
        # middle button toggles showMaximized / showNormal with its glyph and
        # tooltip swapping between maximise and restore -- so nothing regresses.
        # Off by default, so every compact converted dialog is byte-unchanged.
        self._min_btn = None
        self._max_btn = None
        if min_max:
            self._min_btn = QToolButton(self)
            self._min_btn.setObjectName("ChromeMin")
            self._min_btn.setText("\u2212")          # minus sign (minimise)
            self._min_btn.setToolTip("Minimize")
            self._min_btn.setFocusPolicy(Qt.NoFocus)
            self._min_btn.setCursor(Qt.PointingHandCursor)
            self._min_btn.clicked.connect(self._on_minimize)

            self._max_btn = QToolButton(self)
            self._max_btn.setObjectName("ChromeMax")
            self._max_btn.setText("\u25A1")          # white square (maximise)
            self._max_btn.setToolTip("Maximize")
            self._max_btn.setFocusPolicy(Qt.NoFocus)
            self._max_btn.setCursor(Qt.PointingHandCursor)
            self._max_btn.clicked.connect(self._on_max_restore)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        if self._icon_label is not None:
            row.addWidget(self._icon_label)
        row.addWidget(self._title)
        row.addStretch(1)
        if self._min_btn is not None:
            row.addWidget(self._min_btn)
        if self._max_btn is not None:
            row.addWidget(self._max_btn)
        row.addWidget(self._close_btn)

        # Drag-to-move bookkeeping (manual path, used when system_move is off):
        # anchored on a left press that reaches the bar (each button consumes its
        # own presses, so a drag never starts from one), released on button-up.
        # The move targets self.window(), the top-level frameless window.
        self._drag_anchor = None
        self._win_origin = None

        # Maximise / restore is driven entirely by geometry, not by Qt's window
        # state: on a frameless window setGeometry() clears the maximised state
        # and showMaximized()/showNormal() do not reliably apply geometry, so we
        # track it ourselves and animate the geometry both ways. _normal_geometry
        # is the size to restore to; _geo_anim is reused across toggles.
        self._maximized = False
        self._normal_geometry = None
        self._geo_anim = None

        # Watch the window's state so an EXTERNAL maximise (the app opening via
        # showMaximized, a keyboard maximise, or Aero-Snap-to-top) is adopted into
        # our own flag, keeping the glyph and the host's margins correct.
        if self._max_btn is not None:
            win = self.window()
            if win is not None:
                win.installEventFilter(self)
                self._sync_max_glyph()

        self.apply_theme()

    def _icon_pixmap(self, icon):
        """Normalise an optional icon (a QIcon or a QPixmap, or None) to a
        titlebar-sized QPixmap, or None. A QIcon is asked for the frame nearest
        ``_ICON_PX`` (crisp when it comes from a multi-size .ico); a QPixmap is
        scaled smoothly, aspect preserved. Anything else, or a null pixmap,
        yields None so the bar simply carries no icon."""
        if icon is None:
            return None
        n = self._ICON_PX
        if isinstance(icon, QIcon):
            pm = icon.pixmap(n, n)
            return pm if (pm is not None and not pm.isNull()) else None
        if isinstance(icon, QPixmap):
            if icon.isNull():
                return None
            return icon.scaled(n, n, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        return None

    def set_title(self, text):
        """Set the window title shown at the left of the bar."""
        self._title.setText(text)

    def apply_theme(self):
        """Re-skin the bar from the theme in force: the title in the theme's type
        colour and the close button in the theme ACCENT with the shared soft
        accent hover fade -- the identical look the Find & Replace close button
        carries. Read from :mod:`monolith_core.models` at call time so it always
        reflects the current theme; safe to call again on a live switch."""
        accent = models.STUDIO_ACCENT
        title_color = models.STUDIO_TYPE_WHITE
        hover = hover_bg(accent)
        self.setStyleSheet(
            "QWidget#ChromeTitleBar { background: transparent; }"
            "QLabel#ChromeIcon { background: transparent; }"
            f"QLabel#ChromeTitle {{ color: {title_color};"
            f" background: transparent; font-weight: bold; }}"
            f"QToolButton#ChromeMin, QToolButton#ChromeMax {{"
            f" background: transparent; color: {title_color}; border: none;"
            f" border-radius: 5px; padding: 1px 7px; font-size: 14px;"
            f" font-weight: bold; }}"
            f"QToolButton#ChromeMin:hover, QToolButton#ChromeMax:hover {{"
            f" background: {hover}; }}"
            f"QToolButton#ChromeClose {{ background: transparent;"
            f" color: {accent}; border: none; border-radius: 5px;"
            f" padding: 1px 7px; font-size: 14px; font-weight: bold; }}"
            f"QToolButton#ChromeClose:hover {{ background: {hover}; }}"
        )

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            win = self.window()
            if win is not None:
                if self._system_move:
                    handle = win.windowHandle()
                    if handle is not None:
                        handle.startSystemMove()
                        e.accept()
                        return
                else:
                    self._drag_anchor = e.globalPosition().toPoint()
                    self._win_origin = win.frameGeometry().topLeft()
                    e.accept()
                    return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag_anchor is not None and (e.buttons() & Qt.LeftButton):
            win = self.window()
            if win is not None:
                delta = e.globalPosition().toPoint() - self._drag_anchor
                win.move(self._win_origin + delta)
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag_anchor = None
        self._win_origin = None
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        # Double-clicking the bar toggles maximise / restore, matching a native
        # title bar -- only when this bar carries the maximise button.
        if e.button() == Qt.LeftButton and self._max_btn is not None:
            self._on_max_restore()
            e.accept()
            return
        super().mouseDoubleClickEvent(e)

    def _on_minimize(self):
        win = self.window()
        if win is not None:
            win.showMinimized()

    def _on_max_restore(self):
        # Toggle maximise / restore. Both directions are done by animating the
        # window geometry with setGeometry (the one operation that reliably
        # resizes a frameless window), never showMaximized()/showNormal(), which
        # are unreliable for frameless windows. The maximised state is our own
        # flag, because setGeometry clears Qt's WindowMaximized.
        win = self.window()
        if win is None:
            return
        maximised_now = self._maximized or win.isMaximized()
        if maximised_now:
            target = self._normal_geometry
            if target is None or not (target.isValid() and target.width() > 0
                                      and target.height() > 0):
                ng = win.normalGeometry()
                if ng.isValid() and ng.width() > 0 and ng.height() > 0:
                    target = ng
                else:
                    scr = win.screen().availableGeometry()
                    w = int(scr.width() * 0.8)
                    h = int(scr.height() * 0.8)
                    target = QRect(scr.x() + (scr.width() - w) // 2,
                                   scr.y() + (scr.height() - h) // 2, w, h)
            self._maximized = False
        else:
            self._normal_geometry = QRect(win.geometry())
            target = win.screen().availableGeometry()
            self._maximized = True
        self._animate_geometry(win, target)
        self._sync_max_glyph()
        self.maximizeChanged.emit(self._maximized)

    def _animate_geometry(self, win, target):
        # Slide the window from its current geometry to target. One animation
        # object is reused (parented to this bar) so repeated toggles never
        # accumulate; a running slide is stopped before the next starts.
        anim = self._geo_anim
        if anim is None:
            anim = QPropertyAnimation(win, b"geometry", self)
            anim.setDuration(180)
            anim.setEasingCurve(QEasingCurve.InOutCubic)
            self._geo_anim = anim
        anim.stop()
        anim.setStartValue(QRect(win.geometry()))
        anim.setEndValue(QRect(target))
        anim.start()

    def _sync_max_glyph(self):
        # Reflect OUR maximised flag on the middle button: restore glyph +
        # "Restore" tooltip when maximised, maximise glyph + tooltip otherwise.
        # A no-op when this bar has no maximise button.
        if self._max_btn is None:
            return
        if self._maximized:
            self._max_btn.setText("\u2750")          # overlapping squares (restore)
            self._max_btn.setToolTip("Restore")
        else:
            self._max_btn.setText("\u25A1")          # white square (maximise)
            self._max_btn.setToolTip("Maximize")

    def eventFilter(self, obj, event):
        # Adopt an EXTERNAL maximise into our own flag: the app opens via
        # showMaximized(), and Aero-Snap-to-top or a keyboard maximise set Qt's
        # WindowMaximized without going through our button. When that happens, sync
        # the flag, the glyph and (via the signal) the host's margins. Our own
        # button path uses setGeometry -- which clears WindowMaximized -- so it
        # never round-trips through here; minimise / restore-from-taskbar leave the
        # flag untouched. Never consumes the event.
        if obj is self.window() and event.type() == QEvent.WindowStateChange:
            win = self.window()
            if win is not None and win.isMaximized() and not self._maximized:
                self._maximized = True
                self._sync_max_glyph()
                self.maximizeChanged.emit(True)
        return super().eventFilter(obj, event)


def wear_themed_titlebar(dialog, root_layout, icon=None):
    """Install the shared themed title bar on a frameless dedicated dialog so its
    top-right close button honours the active colour theme, exactly like the Find
    & Replace window and every converted dedicated window.

    The dialog's windowTitle must already be set. The window is made frameless
    (dropping the native OS title bar, whose close button a Qt stylesheet cannot
    recolour) and a :class:`ThemedTitleBar` -- the window title on the left, a
    theme-ACCENT close button on the right, drag-to-move by the bar -- is inserted
    as the first row of ``root_layout``: a ``QFormLayout`` takes it as a
    full-width row via ``insertRow``, any box layout via ``insertWidget``. The
    accent close is wired to the dialog's ``reject()``, the same slot the native
    close button used to trigger, so Esc, the dialog's own buttons and the accent
    close all keep their exact existing meaning.

    This is the compact-dialog install: no :class:`FramelessResizer` and no live
    re-theme hook. The bar is built in the theme in force when the dialog opens,
    which is the theme the whole dialog is built in -- correct for the per-open
    modal / dismissable dialogs that use it. A persistent or resizable window
    wants more than this helper gives (a resizer, a re-theme call from its own
    ``apply_theme``) and wires the bar itself. The created bar is stored on
    ``dialog._title_bar`` and returned.
    """
    dialog.setWindowFlag(Qt.FramelessWindowHint, True)
    bar = ThemedTitleBar(dialog, dialog.windowTitle(), icon=icon)
    bar.closeRequested.connect(dialog.reject)
    if isinstance(root_layout, QFormLayout):
        root_layout.insertRow(0, bar)
    else:
        root_layout.insertWidget(0, bar)
    dialog._title_bar = bar
    return bar


class FramelessResizer(QObject):
    """Restore edge / corner resizing to a frameless top-level window.

    A frameless window (``Qt.FramelessWindowHint``) has no native resize border.
    Installed on such a window, this watches the window's own mouse events and,
    when the cursor is within ``margin`` px of an edge, shows the matching resize
    cursor and -- on a left press -- hands the drag to the platform's OWN resize
    via ``QWindow.startSystemResize``. The operating system then performs the
    resize (every edge and corner, plus Windows Aero-Snap), so the behaviour
    matches the native frame it replaces: no geometry is computed here and no
    platform-specific code is used, only the documented cross-platform Qt call.

    A press is only seen where the window itself receives mouse events -- the
    strip inside its layout's content margins, exactly where a native resize
    border sat -- so a converted window keeps at least a few px of content
    margin (the standard dialogs already do). The window's own
    ``minimumSize`` / ``maximumSize`` bound the resize, because the platform
    honours them.

    Decoration only: it owns no window logic, holds no model or subsystem
    knowledge, and is a child ``QObject`` of the window, so it lives and dies
    with it.
    """

    # Default reach of the resize zone from each edge, in device-independent px.
    DEFAULT_MARGIN = 6

    def __init__(self, window, margin=DEFAULT_MARGIN):
        super().__init__(window)
        self._win = window
        self._margin = int(margin)
        self._cursor_active = False
        window.setMouseTracking(True)
        window.installEventFilter(self)

    def _edges_at(self, pos):
        """The set of window edges within ``margin`` of the local point ``pos``,
        as a ``Qt.Edge`` flag combination (empty when the point is interior).
        Left/right and top/bottom are mutually exclusive, so a corner yields two
        edges and startSystemResize gets the diagonal it expects."""
        m = self._margin
        w = self._win.width()
        h = self._win.height()
        x = pos.x()
        y = pos.y()
        edges = Qt.Edge(0)
        if x <= m:
            edges |= Qt.LeftEdge
        elif x >= w - m:
            edges |= Qt.RightEdge
        if y <= m:
            edges |= Qt.TopEdge
        elif y >= h - m:
            edges |= Qt.BottomEdge
        return edges

    def _cursor_for(self, edges):
        """The resize cursor for an edge set, or None when the set is empty."""
        left = bool(edges & Qt.LeftEdge)
        right = bool(edges & Qt.RightEdge)
        top = bool(edges & Qt.TopEdge)
        bottom = bool(edges & Qt.BottomEdge)
        if (left and top) or (right and bottom):
            return Qt.SizeFDiagCursor
        if (right and top) or (left and bottom):
            return Qt.SizeBDiagCursor
        if left or right:
            return Qt.SizeHorCursor
        if top or bottom:
            return Qt.SizeVerCursor
        return None

    def eventFilter(self, obj, event):
        if obj is not self._win:
            return super().eventFilter(obj, event)
        etype = event.type()
        if etype == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            edges = self._edges_at(event.position().toPoint())
            if edges != Qt.Edge(0):
                handle = self._win.windowHandle()
                if handle is not None:
                    handle.startSystemResize(edges)
                    return True
        elif etype == QEvent.MouseMove and not (event.buttons() & Qt.LeftButton):
            # Hover feedback only (no button held): show the resize cursor in the
            # edge strip, and restore the arrow once back over the interior.
            edges = self._edges_at(event.position().toPoint())
            cursor = self._cursor_for(edges)
            if cursor is not None:
                self._win.setCursor(cursor)
                self._cursor_active = True
            elif self._cursor_active:
                self._win.unsetCursor()
                self._cursor_active = False
        return super().eventFilter(obj, event)
