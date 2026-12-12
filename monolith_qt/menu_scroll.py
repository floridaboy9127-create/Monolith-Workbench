"""
monolith_qt.menu_scroll -- the shared "scrollable drop menu" helper.

A QMenu with more than a handful of items grows taller than is comfortable and
can run off the bottom of the screen.  The figure / diagram editor solved this
by collapsing an over-long tool dropdown into a height-capped, scrollable list:
a fixed number of rows are visible at once and the rest are reached by
scrolling.  This module lifts that exact technique into ONE reusable helper so
every main-screen drop menu -- the canvas right-click "Insert Symbol" submenus,
the ribbon's size and math menus -- behaves identically to the editor and can
never drift from it.

Pure Qt view code (QMenu / QListWidget / QWidgetAction); it imports no document
model, so it sits cleanly on the Qt side of the stack.  The embedded list is
styled from the shared STUDIO theme roles (monolith_core.models) so it matches
the themed menus and tracks any theme change, exactly as the editor's list does.
"""

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QListWidget, QListWidgetItem, QWidgetAction

from monolith_core.models import (
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_ACCENT,
)
from monolith_qt.ui_highlight import select_bg, hover_bg, scrollbar_qss

# Most rows a collapsed drop menu shows before the remainder scroll.  Matches the
# figure editor's _TOOL_MENU_MAX_VISIBLE so every drop menu in the application
# shows the same number of options at once.
MENU_MAX_VISIBLE = 8


class _ScrollableMenuKeyFilter(QObject):
    """Keyboard navigation for a scrollable drop menu's embedded list.

    M-12 (2026-09-07 audit): the embedded ``QListWidget`` carries
    ``Qt.NoFocus`` (see ``add_scrollable_menu_items`` below) on the
    understanding that "the menu owns key handling" -- but nothing ever
    implemented that.  ``QMenu.exec()`` (every real caller's own popup
    call) keeps keyboard focus on the ``QMenu`` itself, since nothing else
    in the popup ever takes it; ``QMenu``'s own default key handling,
    however, only understands its own ``QAction`` rows, and a
    ``QListWidget`` hidden inside one ``QWidgetAction`` is invisible to
    it.  A mouse click already worked (``itemClicked`` below); Down / Up /
    Home / End / Enter did nothing.

    Installed on ``menu`` itself, not on the list -- the list correctly
    keeps ``Qt.NoFocus``, since giving it real focus would create a second,
    competing key-handling path alongside this one.  Every key this filter
    does not recognise (notably Escape) returns ``False`` and falls
    through unchanged to ``QMenu``'s own default ``keyPressEvent``, so
    nothing that already worked is touched.

    ``activate`` is the exact same callable ``itemClicked`` already
    invokes for a mouse click, so Enter and a click can never diverge in
    what they do to a chosen row.
    """

    def __init__(self, lst, activate, parent):
        super().__init__(parent)
        self._lst = lst
        self._activate = activate

    def eventFilter(self, obj, event):
        if event.type() != QEvent.KeyPress:
            return False
        count = self._lst.count()
        if count == 0:
            return False
        key = event.key()
        row = self._lst.currentRow()
        if key == Qt.Key_Down:
            self._lst.setCurrentRow(0 if row < 0 else (row + 1) % count)
            return True
        if key == Qt.Key_Up:
            self._lst.setCurrentRow(
                count - 1 if row < 0 else (row - 1) % count)
            return True
        if key == Qt.Key_Home:
            self._lst.setCurrentRow(0)
            return True
        if key == Qt.Key_End:
            self._lst.setCurrentRow(count - 1)
            return True
        if key in (Qt.Key_Return, Qt.Key_Enter):
            item = self._lst.currentItem()
            if item is not None:
                self._activate(item)
            return True
        return False


def add_scrollable_menu_items(menu, items, max_visible=MENU_MAX_VISIBLE,
                              current=None, max_width=None):
    """Add ``items`` to ``menu``, collapsing to a scrollable list past
    ``max_visible``.

    ``items`` is a sequence of ``(label, callback)`` pairs; ``callback`` takes no
    arguments and runs when its row is chosen.

    * ``max_visible`` items or fewer -> ordinary QActions, identical to a
      hand-built menu, so short menus stay byte-for-byte as they were.
    * more than ``max_visible`` -> a single height-capped, scrollable
      ``QListWidget`` (embedded as one ``QWidgetAction``) showing exactly
      ``max_visible`` rows with the rest reached by scrolling, so a long menu
      never fills the screen.  This is the figure editor's technique, shared.

    ``current`` -- when not ``None`` -- is the index of the item to mark as the
    active choice: in the plain branch it becomes a checkmark (the menu's own
    affordance); in the scrollable branch it is the selected / highlighted row
    (the list's equivalent) and the list opens scrolled to it.

    Mutates ``menu`` in place; returns nothing.
    """
    items = list(items)

    # Short menu: plain actions, exactly as a hand-built menu -- no list, no
    # behaviour change.  A `current` index is shown as a checkmark.
    if len(items) <= max_visible:
        for i, (label, cb) in enumerate(items):
            act = menu.addAction(label)
            if current is not None:
                act.setCheckable(True)
                act.setChecked(i == current)
            act.triggered.connect(lambda _checked=False, c=cb: c())
        return

    # Long menu: one scrollable, height-capped list embedded as a widget action.
    lst = QListWidget(menu)
    lst.setFocusPolicy(Qt.NoFocus)               # the menu owns key handling
    lst.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    for label, cb in items:
        it = QListWidgetItem(label, lst)
        it.setData(Qt.UserRole, cb)              # carry this row's callback
    # Selection / hover highlight: the shared elegant accent fade -- a soft,
    # theme-honouring wash that fades at the row's edges (see
    # monolith_qt.ui_highlight) instead of a flat opaque accent bar.  Used for
    # EVERY scrollable drop menu so they all share one consistent feel.
    sel_bg = select_bg(STUDIO_ACCENT)
    hov_bg = hover_bg(STUDIO_ACCENT)
    lst.setStyleSheet(
        "QListWidget { background: %s; color: %s; border: none; outline: 0; }"
        "QListWidget::item { padding: 4px 12px; }"
        "QListWidget::item:selected { background: %s; color: %s; }"
        "QListWidget::item:hover { background: %s; color: %s; }"
        % (STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
           sel_bg, STUDIO_RIBBON_FG, hov_bg, STUDIO_RIBBON_FG)
        + scrollbar_qss(STUDIO_ACCENT))

    def _activate(item):
        cb = item.data(Qt.UserRole)
        menu.close()                             # dismiss the popup first
        cb()                                     # then run the row's action
    lst.itemClicked.connect(_activate)

    # M-12 (2026-09-07 audit): make the comment on lst's own NoFocus line
    # true -- give the menu real Down/Up/Home/End/Enter handling over this
    # list, parented to menu so it lives exactly as long as the popup does,
    # the same ownership idiom `lst = QListWidget(menu)` above already
    # uses. See _ScrollableMenuKeyFilter's own docstring for why the
    # filter is installed on the menu rather than the list.
    key_filter = _ScrollableMenuKeyFilter(lst, _activate, menu)
    menu.installEventFilter(key_filter)
    menu._scroll_key_filter = key_filter  # keep a Python-side reference too

    if current is not None and 0 <= current < len(items):
        lst.setCurrentRow(current)

    # Cap the visible height to ``max_visible`` rows: the per-row height from the
    # widget's own size hint times the cap, plus the frame, so exactly that many
    # rows show and the rest scroll.  Width follows the widest row so labels are
    # never clipped.
    row_h = lst.sizeHintForRow(0)
    if row_h <= 0:
        row_h = 22                               # defensive fallback
    frame = 2 * lst.frameWidth()
    lst.setFixedHeight(row_h * max_visible + frame)
    # Width follows the widest row so labels are never clipped.  When max_width
    # is given (the compact size menu), the list is FIXED to the content width
    # capped at that ceiling, so a menu of short labels (e.g. sizes) is not
    # stretched wide.  Without it, the historic minimum-width behaviour is kept
    # byte-for-byte for every other menu.
    content_w = lst.sizeHintForColumn(0) + 24
    if max_width is not None:
        lst.setFixedWidth(min(content_w, int(max_width)))
    else:
        lst.setMinimumWidth(content_w)
    if current is not None and 0 <= current < len(items):
        lst.scrollToItem(lst.item(current))

    holder = QWidgetAction(menu)
    holder.setDefaultWidget(lst)
    menu.addAction(holder)
