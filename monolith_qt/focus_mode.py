#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_qt.focus_mode -- the Focus Mode controller (Phase 12).

A distraction-free writing view. Toggling Focus mode ON hides every piece of
persistent chrome that frames the page -- the tabbed ribbon, the left-edge
Sidebar (its slide panel and its edge tab), the right-side research/assistant
panel, the page-rail thumbnail strip, and the bottom status bar -- leaving only
the page canvas and its caret. The reclaimed horizontal space flows to the page:
the main splitter hands the research panel's width to the document area, and the
document row hands the rail's width to the scroll, so the page re-centres at full
width through the page view's own offset logic. Toggling OFF restores every
element to exactly the state it held before Focus mode was entered.

Design / decoupling
-------------------
* Presentation only. A plain ``QObject`` that owns no document state and mutates
  no model; it show/hides the window's chrome surfaces and nothing else. It sits
  in the Qt UI layer because it manipulates widgets; there is no pure-logic core
  half to extract (unlike the zoom presets), so no ``monolith_core`` module is
  introduced.
* The window constructs it with references to the chrome and registers a single
  ``TOGGLE_FOCUS_MODE`` command bound to ``toggle`` -- the same window-owned
  command pattern the page-rail toggle and the format painter use -- so the
  keyboard chord, the command palette, and any future button all share one path
  while the command layer stays decoupled from this widget-level orchestration.
* Snapshot / restore, never blind show. On enter the controller records each
  surface's own intended visibility (``not isHidden()`` -- ancestor-independent,
  the same reasoning the page-rail toggle uses) and the splitter's slot sizes,
  then hides the surfaces. On exit it restores each surface to its recorded
  state and re-applies the splitter sizes. A page rail the user had hidden via
  the Phase-9 toggle therefore stays hidden after leaving Focus mode, and one
  that was shown returns shown -- Focus mode never overrides the persisted
  page-rail preference.
* The transition is an instant, guarded show/hide. There is deliberately no
  opacity animation on the chrome: ``monolith_qt.motion`` documents that
  ``QGraphicsOpacityEffect`` on composited widgets (the ribbon, the splitter)
  is rendering-quirk-prone, so a dim would risk paint artefacts. Clean immersion
  and reclaimed width carry the effect; the confirming toast carries the polish.
* Session only. Focus mode is not persisted: it hides every affordance, so
  relaunching into it would strand the user with no visible way out. It always
  starts OFF, and nothing here touches ``monolith_core.settings``.
* Every widget operation is individually guarded so one failing surface can
  neither crash the toggle nor strand the user, and the active flag flips
  regardless so the toggle state can never desynchronise from itself. Keyboard
  focus is returned to the page after each toggle so typing continues at once.

On entering Focus mode a toast is floated over the page -- "Focus mode --
<chord> to exit" with an Exit button that calls :meth:`exit` -- so the exit
route is visible even before the user recalls the chord. On leaving, a brief
status message confirms (the status bar is visible again by then).
"""

from PySide6.QtCore import QObject


# The chord that toggles Focus mode, shown in the entry toast so the exit route
# is discoverable. Kept in step with the keybindings table
# (monolith_qt.keybindings) and the command-palette entry
# (monolith_qt.command_palette), which both bind Ctrl+Shift+D to
# TOGGLE_FOCUS_MODE. A single literal here rather than a back-reference keeps
# this presentation module free of an import from the bindings view layer.
EXIT_CHORD = "Ctrl+Shift+D"

# How long the entry hint dwells before fading. Long enough to read and reach
# for the Exit button, short enough not to linger over the writing surface. The
# chord and a second toggle remain valid after it fades.
_HINT_DWELL_MS = 6000


class FocusModeController(QObject):
    """Coordinates the distraction-free Focus mode (Phase 12).

    Constructed with the window's persistent chrome and two optional callbacks
    (a toast shower and a status setter). ``toggle`` enters or leaves Focus
    mode; ``is_active`` reports the current state.
    """

    def __init__(self, ribbon, sidebar, assistant_panel, page_rail,
                 main_split, status_bar, page_view,
                 toast_shower=None, status_setter=None, parent=None):
        super().__init__(parent)
        self._ribbon = ribbon
        self._sidebar = sidebar
        self._assistant_panel = assistant_panel
        self._page_rail = page_rail
        self._main_split = main_split
        self._status_bar = status_bar
        self._page_view = page_view
        self._toast_shower = toast_shower
        self._status = status_setter

        self._active = False
        # Per-surface intended-visibility snapshot, captured on enter and
        # replayed on exit. None while not in Focus mode.
        self._visible_snapshot = None
        # The main splitter's slot sizes captured on enter, so the research
        # panel returns to its exact prior width on exit.
        self._split_sizes = None

    # -- public surface --------------------------------------------------

    def is_active(self):
        """True while Focus mode is engaged."""
        return self._active

    def toggle(self):
        """Enter Focus mode if it is off, otherwise leave it. The single entry
        point the TOGGLE_FOCUS_MODE command, the Ctrl+Shift+D chord, the command
        palette, and the entry toast's Exit button all call."""
        if self._active:
            self.exit()
        else:
            self.enter()

    def enter(self):
        """Engage Focus mode: snapshot the chrome, then hide it. Idempotent --
        a call while already active is a no-op. Each step is guarded so a single
        failing surface can neither abort the others nor leave the mode flag
        inconsistent."""
        if self._active:
            return

        # 1. Snapshot the widget surfaces' own intended visibility (ancestor-
        #    independent) so exit restores exactly what was on screen -- most
        #    surfaces are invariantly visible, but the page rail carries the
        #    user's Phase-9 toggle state and must be preserved.
        self._visible_snapshot = {
            "ribbon": self._widget_intended_visible(self._ribbon),
            "assistant_panel": self._widget_intended_visible(
                self._assistant_panel),
            "page_rail": self._widget_intended_visible(self._page_rail),
            "status_bar": self._widget_intended_visible(self._status_bar),
        }
        # 2. Snapshot the splitter's slot sizes BEFORE the research panel is
        #    hidden (hiding collapses its slot to zero), so exit can restore the
        #    exact division.
        self._split_sizes = self._capture_split_sizes()

        # 3. Hide every chrome surface (each guarded independently).
        self._set_widget_visible(self._ribbon, False)
        self._set_widget_visible(self._assistant_panel, False)
        self._set_widget_visible(self._page_rail, False)
        self._set_widget_visible(self._status_bar, False)
        self._set_sidebar_chrome_visible(False)

        # 4. Commit the state, then surface the exit affordance and hand focus
        #    back to the page so typing continues without a click.
        self._active = True
        self._show_entry_hint()
        self._focus_page()

    def exit(self):
        """Leave Focus mode: restore every surface to its snapshotted state and
        re-apply the splitter division. Idempotent -- a call while inactive is a
        no-op. Guarded per surface for the same reasons as :meth:`enter`."""
        if not self._active:
            return

        snap = self._visible_snapshot or {}
        # Restore the widget surfaces to their pre-focus intended visibility.
        # Missing keys default to visible: the ribbon, research panel and status
        # bar are invariantly shown outside Focus mode, so a defensive default
        # of True can never wrongly hide always-on chrome.
        self._set_widget_visible(self._ribbon, snap.get("ribbon", True))
        self._set_widget_visible(
            self._assistant_panel, snap.get("assistant_panel", True))
        self._set_widget_visible(
            self._page_rail, snap.get("page_rail", True))
        self._set_widget_visible(
            self._status_bar, snap.get("status_bar", True))

        # Re-apply the splitter division so the research panel returns to its
        # exact prior width rather than whatever the splitter chose on show.
        self._restore_split_sizes(self._split_sizes)

        # Restore the sidebar chrome LAST and re-place it: the ribbon is visible
        # again by now, so the sidebar's ribbon-height inset reads correctly and
        # the overlay lands in the right spot even if the window was resized
        # while in Focus mode.
        self._set_sidebar_chrome_visible(True)
        self._reposition_sidebar()

        # Clear the snapshot and commit the state before the confirmation, so a
        # status-setter failure can never leave the mode flag inconsistent.
        self._visible_snapshot = None
        self._split_sizes = None
        self._active = False

        if self._status is not None:
            try:
                self._status("Focus mode off")
            except Exception:
                pass
        self._focus_page()

    # -- widget helpers (each guarded) -----------------------------------

    @staticmethod
    def _widget_intended_visible(widget):
        """A widget's own intended-visible flag, independent of whether an
        ancestor is currently hidden. ``isHidden()`` reflects the widget's own
        ``setVisible`` state (unlike ``isVisible()``, which is False whenever any
        ancestor is hidden), so this is the correct thing to snapshot and later
        restore. Defaults to True on any failure -- the chrome is visible in
        normal operation, so a failed read must not later hide it."""
        if widget is None:
            return False
        try:
            return not widget.isHidden()
        except Exception:
            return True

    @staticmethod
    def _set_widget_visible(widget, visible):
        """Show or hide a chrome widget, guarded so one surface can never crash
        the toggle."""
        if widget is None:
            return
        try:
            widget.setVisible(bool(visible))
        except Exception:
            pass

    def _capture_split_sizes(self):
        """The main splitter's current slot sizes, or None if unavailable. Only
        a well-formed two-slot division with positive total is worth restoring;
        anything else is left for the splitter to lay out on show."""
        split = self._main_split
        if split is None:
            return None
        try:
            sizes = list(split.sizes())
        except Exception:
            return None
        if len(sizes) == 2 and sum(sizes) > 0:
            return sizes
        return None

    def _restore_split_sizes(self, sizes):
        """Re-apply a previously captured splitter division, guarded."""
        split = self._main_split
        if split is None or not sizes:
            return
        try:
            split.setSizes(sizes)
        except Exception:
            pass

    def _set_sidebar_chrome_visible(self, visible):
        """Show or hide the sidebar's on-screen chrome through its public
        ``set_chrome_visible`` method (the controller never reaches into the
        sidebar's private panel/tab widgets). Guarded, and a no-op if the
        sidebar or the method is absent (e.g. a headless construction)."""
        sidebar = self._sidebar
        if sidebar is None:
            return
        setter = getattr(sidebar, "set_chrome_visible", None)
        if not callable(setter):
            return
        try:
            setter(bool(visible))
        except Exception:
            pass

    def _reposition_sidebar(self):
        """Re-place the sidebar overlay after restoring it, so its ribbon-height
        inset and host height are current even if the window was resized while
        Focus mode was engaged. Guarded and optional."""
        sidebar = self._sidebar
        if sidebar is None:
            return
        reposition = getattr(sidebar, "reposition", None)
        if not callable(reposition):
            return
        try:
            reposition()
        except Exception:
            pass

    def _focus_page(self):
        """Return keyboard focus to the page so typing resumes immediately after
        a toggle, with no click required. Guarded."""
        pv = self._page_view
        if pv is None:
            return
        try:
            pv.setFocus()
        except Exception:
            pass

    def _show_entry_hint(self):
        """Float the exit hint over the page: a toast naming the exit chord with
        an Exit button that leaves Focus mode. The toast is chosen deliberately
        -- it floats over the document area, which stays visible in Focus mode,
        unlike the now-hidden status bar. Guarded and optional (a headless or
        toast-less window simply skips it; the chord still exits)."""
        shower = self._toast_shower
        if shower is None:
            return
        try:
            shower(
                "Focus mode \u2014 %s to exit" % EXIT_CHORD,
                action_label="Exit",
                on_action=self.exit,
                duration_ms=_HINT_DWELL_MS,
            )
        except Exception:
            pass
