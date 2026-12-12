"""
monolith_qt.dialog_keys -- shared "Enter confirms / inserts" wiring for modal
dialogs.

This module is PySide6-only and imports nothing from monolith_qt or
monolith_core, so every dialog module (math_dialogs, figure_editor,
theme_chooser, project_picker) can use it without coupling to another feature
module and without any possibility of an import cycle -- it sits below all of
them in the dependency order.

The wiring is built on Qt's own default-button mechanism rather than a global
key filter: pressing Enter in a dialog triggers that dialog's default button,
UNLESS the focused widget consumes the key itself (a combo-box popup, a
multi-line editor) or a different button currently has focus -- in which case
that focused button fires instead. That is exactly the behaviour we want, so no
event interception and no global state is introduced.

Two primitives:

  set_confirm_default(confirm_btn, *other_btns)
      Make `confirm_btn` the dialog's sole default so Enter confirms / inserts.
      Every other button has its default flag cleared so none -- in particular a
      destructive button such as "Delete" -- can become the default and fire on
      a neutral Enter. Their autoDefault is left untouched, so Tabbing to Cancel
      (or Delete) and pressing Enter still triggers that focused button, the
      standard Qt behaviour. Used by the box-style insert dialogs and by the
      theme / project selection dialogs.

  set_default_cell(cell_btn)
      Make one cell of a click-to-insert palette the default and give it focus,
      so Enter inserts the highlighted cell. Every other cell stays an ordinary
      push button, so Tabbing to a different cell and pressing Enter inserts that
      one instead. Used by the symbol / colour / stroke pickers.
"""

from PySide6.QtCore import QEvent, QEventLoop, QObject
from PySide6.QtWidgets import QAbstractButton, QApplication, QDialog


def set_confirm_default(confirm_btn, *other_btns):
    """Route a neutral Enter to `confirm_btn`.

    `confirm_btn` becomes the dialog's default button (and is made autoDefault so
    it also fires when it itself holds focus). Every button in `other_btns` has
    its default flag cleared so it can never be the one a neutral Enter triggers;
    its autoDefault is deliberately preserved so that focusing it and pressing
    Enter still activates it (e.g. Tab to Cancel, press Enter, dialog cancels).

    Anything in `other_btns` that is not a button is ignored, so callers may pass
    optional buttons without guarding each one.
    """
    for btn in other_btns:
        if isinstance(btn, QAbstractButton):
            btn.setDefault(False)
    if isinstance(confirm_btn, QAbstractButton):
        confirm_btn.setAutoDefault(True)
        confirm_btn.setDefault(True)


def set_default_cell(cell_btn):
    """Make `cell_btn` the dialog default and focus it, so Enter inserts the
    highlighted cell of a click-to-insert palette.

    The default flag guarantees a neutral Enter inserts this cell even if Qt
    parks focus elsewhere; focusing it makes the highlight visible and lets the
    user immediately Tab away to a different cell, which -- being an ordinary
    push button -- then fires on Enter in its place.
    """
    if isinstance(cell_btn, QAbstractButton):
        cell_btn.setAutoDefault(True)
        cell_btn.setDefault(True)
        cell_btn.setFocus()


# ---------------------------------------------------------------------------
# Click-away dismissal for non-modal dialogs.
#
# A window run with QDialog.exec() is application-modal and BLOCKS the canvas,
# so an outside click can never reach it -- the only correct way to let a click
# outside a dialog cancel it is to show the dialog NON-MODALLY and watch for an
# outside press with an application event filter.  These three primitives lived
# in figure_editor originally (where the diagram tool dialogs already use them);
# they are hosted here so every dialog module can share them without importing a
# feature module (dialog_keys imports nothing from monolith_qt/monolith_core, so
# there is no import cycle).  Behaviour is byte-for-byte what figure_editor
# shipped -- only the home changed.

# Strong references to non-modal dialogs opened via open_dismissable, so a shown
# dialog (and the Python callbacks wired to it) are never garbage-collected while
# visible.  Each entry is removed when its dialog finishes (accept / cancel /
# click-away), so the set holds only the dialogs currently on screen.
_OPEN_DISMISSABLE_DIALOGS: set[QDialog] = set()


def _is_ancestor_of(ancestor, widget):
    """True iff `ancestor` is a parent of `widget` at any depth, following the
    widget parent chain ACROSS window boundaries (a child dialog's parentWidget
    is its owner even though it is a separate top-level window).  Used to tell a
    modal opened FROM a dialog (a descendant -- its colour picker) apart from a
    modal that merely CONTAINS the dialog (an ancestor -- the diagram editor)."""
    w = widget.parentWidget()
    while w is not None:
        if w is ancestor:
            return True
        w = w.parentWidget()
    return False


class _ClickAwayDismisser(QObject):
    """Application event filter that dismisses one window when the user presses
    the mouse OUTSIDE it -- the 'clicking away cancels' behaviour.  ``action`` is
    the dismissal (``dlg.reject`` for a QDialog, ``widget.close`` for a plain
    QWidget panel); it defaults to ``dlg.reject``.

    It does nothing while a POPUP is up (a combo / menu drop-down whose own
    geometry lies outside the frame).  For modality it defers ONLY to a modal
    that was opened FROM this window (a descendant -- e.g. the colour picker a
    tool dialog opens), so interacting with that child never closes this window;
    a modal that merely CONTAINS this window (an ANCESTOR -- the diagram editor,
    itself run modally) must NOT block dismissal, so a click outside this window
    still closes it while the editor is open.  Never consumes the event -- it
    only observes -- so the click it reacts to still does whatever it would
    normally do to whatever it landed on."""

    def __init__(self, dlg, action=None):
        super().__init__(dlg)          # parented to the dialog: dies with it
        self._dlg = dlg
        self._action = action if action is not None else dlg.reject

    def eventFilter(self, obj, event):
        if event.type() == QEvent.MouseButtonPress:
            dlg = self._dlg
            if not dlg.isVisible():
                return False
            if QApplication.activePopupWidget() is not None:
                return False
            modal = QApplication.activeModalWidget()
            if (modal is not None and modal is not dlg
                    and _is_ancestor_of(dlg, modal)):
                # a modal opened FROM this window is up -- defer to it
                return False
            gp = event.globalPosition().toPoint()
            if not dlg.frameGeometry().contains(gp):
                self._action()
        return False


def open_dismissable(dlg, on_accept):
    """Show `dlg` NON-MODALLY so the user is never trapped: OK runs `on_accept`;
    Cancel, Esc, or clicking away all cancel it with no side effect.  This is the
    callback form of the old synchronous ``if dlg.exec() == Accepted: <apply>``
    contract -- the apply moves into `on_accept`.  Each tool's undo snapshot is
    taken INSIDE the commit it runs from `on_accept`, so undo bracketing is
    unchanged by the switch from modal to non-modal.  A strong reference is kept
    until the dialog finishes (so it is not GC'd while shown), and the global
    click-away filter is removed on finish.  Returns the dialog."""
    dlg.setModal(False)
    _OPEN_DISMISSABLE_DIALOGS.add(dlg)
    dismisser = _ClickAwayDismisser(dlg)
    app = QApplication.instance()
    if app is not None:
        app.installEventFilter(dismisser)
    if on_accept is not None:
        dlg.accepted.connect(on_accept)

    def _cleanup(_result=0):
        if app is not None:
            app.removeEventFilter(dismisser)
        _OPEN_DISMISSABLE_DIALOGS.discard(dlg)
        # Delete the dialog once it finishes (finding P3-M8, 2026-09-02
        # audit): removing it from the registry above already lets it be
        # garbage-collected, but it remained reachable indefinitely as a
        # hidden child of its parent window otherwise.  deleteLater() is
        # safe here even though this runs from within dlg's own finished
        # signal: actual deletion is deferred to the next event-loop turn,
        # so it can never race on_accept, which runs synchronously as part
        # of the same accepted-signal cascade, before that turn arrives.
        dlg.deleteLater()

    dlg.finished.connect(_cleanup)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    return dlg


def exec_dismissable(dlg):
    """Run a MODAL dialog with ``dlg.exec()`` -- keeping its blocking, value-
    returning contract exactly -- but ALSO let a press outside it cancel it, the
    same click-away escape the non-modal dialogs get.  For a picker whose caller
    reads a synchronous result (``ok, value = open_x_picker(...)``), clicking
    away rejects the dialog so ``exec()`` returns ``QDialog.Rejected`` and the
    caller sees the cancelled result with no change -- so no call site changes.
    The app-level filter is installed only for the duration of the modal loop and
    removed in a finally, so it never lingers.  Returns the exec() result."""
    dismisser = _ClickAwayDismisser(dlg)
    app = QApplication.instance()
    if app is not None:
        app.installEventFilter(dismisser)
    try:
        return dlg.exec()
    finally:
        if app is not None:
            app.removeEventFilter(dismisser)


class _VisibilityGate(QObject):
    """Keeps a long-lived panel's click-away dismisser installed as an
    application event filter only while the panel is visible.

    An application event filter is handed every event of every object in the
    application -- each paint, timer, key, style and palette change -- and a
    Python filter costs a call into the interpreter for each one, whatever it
    then does with it.  A panel's dismisser acts only on a press while its
    panel is visible (its own ``isVisible()`` guard), so installed for the
    panel's whole life it costs that call on every event while doing nothing
    at all whenever the panel is hidden -- measured, the six overlays the
    window keeps (Find, the Command Palette, the shortcut sheet, the version
    browser, the diagnostics and notation panels) cost about 290 ms of a
    430 ms live theme switch on the test machine, which re-styles every
    widget and so sends about 7,900 style and palette events.

    The gate watches the panel itself (a filter on the panel alone sees only
    the panel's events) for the Show and Hide events Qt sends whenever its
    visibility changes -- its own show()/hide(), and a parent's -- and then
    installs the dismisser when ``isVisible()`` is True and removes it when it
    is False.  So the dismisser receives exactly the presses it acted on
    before: every press while the panel is visible, none while it is hidden
    (when its guard returned without acting).  A spontaneous Hide (a minimised
    top-level panel, which stays ``isVisible()``) leaves it installed, as the
    guard did.  Parented to the dismisser: both die with the panel, and Qt
    removes a destroyed filter from the application's filters itself."""

    def __init__(self, widget, app_filter):
        super().__init__(app_filter)
        self._widget = widget
        self._filter = app_filter
        self._installed = False
        widget.installEventFilter(self)
        self._sync()

    def _sync(self):
        """Install the dismisser while the panel is visible, remove it while
        it is not."""
        app = QApplication.instance()
        if app is None:
            return
        visible = self._widget.isVisible()
        if visible and not self._installed:
            app.installEventFilter(self._filter)
            self._installed = True
        elif not visible and self._installed:
            app.removeEventFilter(self._filter)
            self._installed = False

    def eventFilter(self, obj, event):
        if obj is self._widget:
            et = event.type()
            if et == QEvent.Show or et == QEvent.Hide:
                self._sync()
        return False


def attach_click_away_close(widget):
    """Make a shown top-level QWidget panel (e.g. the Help overlay or the Symbol
    palette -- plain QWidgets, not QDialogs) CLOSE when the user presses outside
    it, matching the dialog click-away behaviour.  The dismissal action is
    ``widget.close()`` (a QWidget has no reject()).  The app-level filter is
    installed only while the panel is visible (_VisibilityGate) and its
    ``isVisible()`` guard is kept, so it needs no teardown when the panel is
    reused (as the app keeps one long-lived instance).  Returns the dismisser
    (parented to the widget, so it dies with it)."""
    dismisser = _ClickAwayDismisser(widget, widget.close)
    _VisibilityGate(widget, dismisser)
    return dismisser


class _EmbeddedClickAwayDismisser(QObject):
    """Application event filter that dismisses an EMBEDDED (non-top-level)
    overlay widget -- Find, the Command Palette -- when the user presses
    outside it, the child-widget counterpart to ``_ClickAwayDismisser``.

    Christian, 2026-09-06: Find and the Command Palette are plain QFrames
    parented to the canvas's scroll area (``FindBar(self._scroll)``,
    ``CommandPalette(scroll_area, ...)``) and shown/hidden with plain
    show()/hide() -- they are not separate top-level windows the way Help,
    Symbol, and Stats are. ``_ClickAwayDismisser`` tests containment with
    ``dlg.frameGeometry().contains(gp)``, where ``gp`` is a GLOBAL screen
    position; for a non-top-level widget, ``frameGeometry()`` is relative to
    its PARENT, not the screen, so that comparison would be testing two
    different coordinate spaces and could never be reused correctly here.
    This maps the global click position INTO the widget's own local
    coordinates instead (``widget.mapFromGlobal``) and tests it against the
    widget's own ``rect()``, which is valid regardless of whether the widget
    is top-level.

    ``action`` is the dismissal callable; it defaults to ``widget.hide`` but
    should normally be given explicitly as the owning controller's real close
    method (e.g. ``FindController.hide``, ``CommandPalette.close_palette``)
    when hiding the raw widget alone would skip cleanup that method also
    performs (clearing a match overlay, returning focus to the canvas).
    Never consumes the event -- it only observes -- so the click still does
    whatever it would normally do to whatever it landed on."""

    def __init__(self, widget, action=None):
        super().__init__(widget)      # parented to the widget: dies with it
        self._widget = widget
        self._action = action if action is not None else widget.hide

    def eventFilter(self, obj, event):
        if event.type() == QEvent.MouseButtonPress:
            w = self._widget
            if not w.isVisible():
                return False
            if QApplication.activePopupWidget() is not None:
                return False
            gp = event.globalPosition().toPoint()
            local = w.mapFromGlobal(gp)
            if not w.rect().contains(local):
                self._action()
        return False


def attach_click_away_hide(widget, action=None):
    """Make a shown, EMBEDDED (non-top-level) overlay widget -- Find, the
    Command Palette -- close when the user presses outside it, matching the
    top-level panels' click-away behaviour.

    ``action``, if given, replaces the default ``widget.hide`` -- pass the
    owning controller's own close method when hiding the raw widget alone
    would skip cleanup that method also performs (see
    ``_EmbeddedClickAwayDismisser``). The app-level filter is installed only
    while the panel is visible (_VisibilityGate), its ``isVisible()`` guard
    kept. Returns the dismisser (parented to the widget, so it dies with
    it)."""
    dismisser = _EmbeddedClickAwayDismisser(widget, action)
    _VisibilityGate(widget, dismisser)
    return dismisser


def exec_nonmodal_dismissable(dlg):
    """Show `dlg` and BLOCK until it finishes, returning its result code exactly
    like ``dlg.exec()`` -- so a value-returning caller
    (``if exec_nonmodal_dismissable(dlg) == QDialog.Accepted: use dlg.collect()``)
    is unchanged -- BUT the dialog is shown NON-MODALLY and driven by a local
    event loop instead of Qt's app-modal exec().

    This matters because an application-modal dialog does not deliver a press
    that lands OUTSIDE it to an app-level event filter (the modal machinery
    consumes it), so the click-away filter never fires and the only way out is
    the X.  A non-modal dialog does deliver those presses, so the same
    click-away-cancels behaviour the non-modal dialogs already have now works
    for a blocking, value-returning window too: Cancel, Esc, or a click outside
    reject it and the call returns ``QDialog.Rejected`` with no change.

    The local loop keeps the call synchronous (the caller still receives the
    result inline), while the app-level filter -- installed only for the loop's
    duration and removed in a finally -- provides the outside-click dismissal.
    If the window opens a nested MODAL child (e.g. a colour picker), the filter
    defers to it exactly as for the other dialogs, since that child is a modal
    descendant.

    AQ-L1 / its Phase 2 extension (Equation Reference Picker): every current
    caller (ProjectPicker.pick, open_shortcut_editor, open_theme_chooser,
    EquationRefPicker.pick) constructs a fresh dialog instance per call and
    never deleted it afterward -- so N calls left N dialog instances (and
    every one of their child widgets) permanently retained, reachable only
    as a hidden child of the parent window until the WINDOW itself is
    eventually destroyed. Fixed the same way open_dismissable, immediately
    above in this file, already correctly handles the identical class of
    problem for its own non-modal dialogs: delete it once it finishes.
    ``dlg.result()`` is read into a local BEFORE deleteLater() runs, even
    though deleteLater() only schedules deletion for the next event-loop
    turn (so reading it after would also be safe) -- doing it first leaves
    no doubt about ordering. A caller that documents returning the dialog
    itself for possible inspection (open_shortcut_editor, open_theme_chooser)
    still gets back a valid reference: only actual destruction is deferred,
    not this call's return."""
    dlg.setModal(False)
    loop = QEventLoop()
    dlg.finished.connect(lambda _result=0: loop.quit())
    dismisser = _ClickAwayDismisser(dlg)
    app = QApplication.instance()
    if app is not None:
        app.installEventFilter(dismisser)
    try:
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        loop.exec()
    finally:
        if app is not None:
            app.removeEventFilter(dismisser)
    result = dlg.result()
    try:
        dlg.deleteLater()
    except Exception:
        pass
    return result
