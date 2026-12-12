"""
monolith_qt.keybindings -- the single source of truth for key bindings, and the
keyboard-shortcut cheat sheet (Ctrl+/).

Every binding the app owns lives in one table here, harvested from the real
wiring (the window's QShortcuts in app.py, the canvas keyPressEvent and
_ALT_INSERT map in page_view.py) -- never from memory or a hand-kept prose
list. FOUR consumers read it, all of them through effective_bindings():

  - app.py CREATES its window-level QShortcuts from the "window"/"action" rows,
    so the sheet describes the very objects that fire and the two can never
    drift.
  - The cheat-sheet overlay below renders every row, grouped by category.
  - command_palette.py resolves its right-aligned hints via
    shortcut_for_command().
  - help_view.py DERIVES its Hot Keys page from effective_bindings() and
    CATEGORY_ORDER, the same construction the cheat-sheet uses, so the Help
    page and the Ctrl+/ sheet are identical and cannot drift.

(An earlier version of this docstring claimed only THREE consumers, excluding
Help because help_view.py then imported nothing from this module. The Help
overhaul added that import to kill the drift, so Help is now the fourth
consumer. Measured, not recalled.)

The canvas rows ("canvas" kind) are DISPLAY entries: the canvas key path in
page_view.py is hot input code and sacred by discipline, so it is documented
here and cross-checked against the real source in the shipment proofs rather
than rewired.

USER REBINDING (WP-10.1). BINDINGS itself is never rewritten -- it is harvested
truth about the real wiring, and mutating it at runtime would destroy the
property that makes it trustworthy. Instead a persisted override map (command
name -> chord, in monolith_core.settings) is applied at RESOLUTION time by
effective_bindings(). With an empty override map effective_bindings() returns
the BINDINGS object itself, so the un-customised app is byte-identical to
before this feature existed. Only "window" and "action" rows are rebindable;
canvas and context rows render in the editor as locked, with the reason shown.

Design / decoupling: pure Qt view code plus a plain data table. It imports the
shared theme roles (monolith_core.models) and the shared accent fade
(monolith_qt.ui_highlight) so the sheet matches every other floating surface
and tracks a live theme switch; it knows nothing of the document model. The
SHOW_SHORTCUTS command that opens the sheet lives in monolith_qt.commands and
is registered by the window, exactly like the ASSISTANT_* commands.
"""

from collections import namedtuple

from PySide6.QtCore import Qt, QEvent
from PySide6.QtGui import QFont, QKeySequence
from PySide6.QtWidgets import (
    QFrame, QLabel, QVBoxLayout, QHBoxLayout, QGridLayout, QToolButton,
    QScrollArea, QWidget, QSizePolicy,
)

from monolith_core.models import (
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_ACCENT, STUDIO_FAINT,
    STUDIO_TYPE_WHITE, STUDIO_FIELD_BG,
)
from monolith_qt.ui_highlight import hover_bg
from monolith_qt.dialog_keys import attach_click_away_hide
from monolith_qt.theme_runtime import restyle

# Sheet geometry: wide enough for a fixed key column plus a description column
# roomy enough that two-line wraps are the worst case, capped so a short screen
# scrolls the body instead of clipping it.
_SHEET_W_PX = 640
_SHEET_MAX_H_PX = 620
_EDGE_MARGIN_PX = 16
# Fixed width of the key-chip column: sized for the longest chord in the table
# ("Ctrl+Shift+] / Ctrl+Shift+[") so no chip is clipped and every description
# starts on the same column.
_KEYS_COL_W_PX = 210
# Fixed width of the description column, derived so the two fixed columns plus
# the grid's horizontal spacing (14) and the inner/frame margins fit inside the
# sheet width without a horizontal scrollbar. Frame contents margins (14 each
# side) + body internal + grid margins (2 left, 8 right) are absorbed here with
# a small safety gutter; the value is intentionally generous so descriptions
# wrap to at most two lines.
_DESC_COL_W_PX = 330


# One binding. `keys` is the display chord ("Ctrl+S"); for kind "window" it is
# also the exact sequence the QShortcut is constructed from. `label` is what
# the user reads. `category` groups the sheet. `kind` is:
#   "window"  -- a window-level QShortcut app.py builds FROM this row;
#                `command` is the registry command it dispatches.
#   "action"  -- a window-level QShortcut whose target is a window-owned
#                callable rather than a registry command (find next/prev, the
#                palette, the theme chooser); `command` names the action key
#                the window maps to the callable.
#   "canvas"  -- handled inside page_view.keyPressEvent (hot path, not
#                rewired); display-only, `command` is None.
#   "context" -- handled inside a specific widget's own eventFilter /
#                keyPressEvent while that surface has focus (the find bar,
#                autocomplete ghost text, the command palette list, modal
#                dialogs); display-only, `command` is None. These are real,
#                live bindings the source handles -- listed so the sheet is a
#                complete reference, not only the global shortcuts.
Binding = namedtuple("Binding", "keys label category kind command")

# Category display order.
CATEGORY_ORDER = (
    "File", "Editing", "Formatting", "Navigation", "Find & Check",
    "Math & Structures", "Inline Math Fields", "Math Palette & Inspector",
    "Floating Objects", "Tools & Panels",
    "Find & Replace Bar", "Autocomplete & Lists", "Dialogs",
)

# The table. Window/action rows mirror app.py's shortcuts one-for-one; canvas
# rows mirror page_view.keyPressEvent and _ALT_INSERT one-for-one. The
# shipment proofs cross-check both directions against the real source.
BINDINGS = (
    # -- File (window) --
    Binding("Ctrl+S", "Save document", "File", "window", "SAVE_DOC"),
    Binding("Ctrl+O", "Open document", "File", "window", "OPEN_DOC"),
    # -- Editing (canvas) --
    Binding("Ctrl+Z", "Undo", "Editing", "canvas", None),
    Binding("Ctrl+Y / Ctrl+Shift+Z", "Redo", "Editing", "canvas", None),
    Binding("Ctrl+X", "Cut", "Editing", "canvas", None),
    Binding("Ctrl+C", "Copy", "Editing", "canvas", None),
    Binding("Ctrl+V", "Paste", "Editing", "canvas", None),
    Binding("Backspace", "Delete backward", "Editing", "canvas", None),
    Binding("Delete / Shift+Delete", "Delete forward", "Editing", "canvas", None),
    Binding("Enter", "New line", "Editing", "canvas", None),
    Binding("Ctrl+Alt+F", "Insert footnote", "Editing", "window",
            "INSERT_FOOTNOTE"),
    Binding("Ctrl+Alt+M", "Insert margin note", "Editing", "window",
            "INSERT_MARGIN_NOTE"),
    Binding("Ctrl+Alt+N", "Edit the note at the caret", "Editing", "window",
            "EDIT_NOTE"),
    # -- Formatting (canvas) --
    Binding("Ctrl+B", "Bold", "Formatting", "canvas", None),
    Binding("Ctrl+I", "Italic", "Formatting", "canvas", None),
    Binding("Ctrl+E", "Cycle line alignment", "Formatting", "canvas", None),
    Binding("Ctrl+0 \u2026 Ctrl+9", "Font size preset", "Formatting",
            "canvas", None),
    Binding("` (hold) + Up / Down", "Exponent ladder (super/subscript)",
            "Formatting", "canvas", None),
    Binding("Ctrl+Shift+C", "Copy formatting", "Formatting", "window",
            "COPY_FORMAT"),
    Binding("Ctrl+Shift+V", "Apply formatting", "Formatting", "window",
            "APPLY_FORMAT"),
    # -- Navigation (canvas + window) --
    Binding("Arrow keys", "Move caret", "Navigation", "canvas", None),
    Binding("Home / End", "Start / end of line", "Navigation", "canvas", None),
    Binding("Ctrl+Home / Ctrl+End", "Start / end of document", "Navigation",
            "canvas", None),
    Binding("Ctrl+G", "Go to page", "Navigation", "window", "GO_TO_PAGE"),
    Binding("Ctrl+=", "Zoom in", "Navigation", "window", "ZOOM_IN"),
    Binding("Ctrl+-", "Zoom out", "Navigation", "window", "ZOOM_OUT"),
    Binding("Ctrl+Shift+0", "Zoom to fit page", "Navigation", "window",
            "ZOOM_FIT_PAGE"),
    # -- Find & Check (window) --
    Binding("Ctrl+F", "Find", "Find & Check", "window", "FIND"),
    Binding("Ctrl+H", "Replace", "Find & Check", "window", "REPLACE"),
    Binding("F3", "Find next", "Find & Check", "action", "FIND_NEXT"),
    Binding("Shift+F3", "Find previous", "Find & Check", "action",
            "FIND_PREV"),
    Binding("F7", "Check document", "Find & Check", "window",
            "CHECK_DOCUMENT"),
    Binding("F8", "Check notation", "Find & Check", "window",
            "CHECK_NOTATION"),
    # -- Math & Structures (canvas: the Alt insert map + slot editing) --
    Binding("Ctrl+M", "Toggle Math Mode", "Math & Structures", "window",
            "SET_PEN_MATH"),
    Binding("Alt+F", "Insert fraction", "Math & Structures", "canvas", None),
    Binding("Alt+R", "Insert radical (square root)", "Math & Structures",
            "canvas", None),
    Binding("Alt+I", "Insert integral", "Math & Structures", "canvas", None),
    Binding("Alt+S", "Insert summation", "Math & Structures", "canvas", None),
    Binding("Alt+P", "Insert product", "Math & Structures", "canvas", None),
    Binding("Alt+L", "Insert limit", "Math & Structures", "canvas", None),
    Binding("Alt+M", "Insert matrix", "Math & Structures", "canvas", None),
    Binding("Alt+C", "Insert cases", "Math & Structures", "canvas", None),
    Binding("Alt+V", "Insert vector", "Math & Structures", "canvas", None),
    Binding("Alt+D", "Insert differential", "Math & Structures", "canvas",
            None),
    Binding("Alt+Delete", "Toggle page-layout mode", "Math & Structures",
            "canvas", None),
    Binding("Tab / Shift+Tab", "Next / previous slot (while editing math)",
            "Math & Structures", "canvas", None),
    Binding("Esc", "Select enclosing math, then leave editing; leave table / note editing",
            "Math & Structures", "canvas", None),
    # Advanced inline-math gestures are display-only context rows. Their
    # handlers remain in the shared math adapter and focused Qt controls.
    Binding("Shift+Left / Shift+Right", "Select characters within one equation part (for example, a numerator)",
            "Inline Math Fields", "context", None),
    Binding("Left / Right", "Collapse a math selection to its start / end",
            "Inline Math Fields", "context", None),
    Binding("Up / Down", "Move to a visible equation part or grid cell above / below",
            "Inline Math Fields", "context", None),
    Binding("Right", "Return explicit script input to baseline, then move the caret",
            "Inline Math Fields", "context", None),
    Binding("^ / _ (opt-in)", "Select superscript / subscript depth when math aliases are enabled",
            "Inline Math Fields", "context", None),
    Binding("Enter / F2", "Edit the selected equation in the Figure Editor's Select tool",
            "Inline Math Fields", "context", None),
    Binding("Backspace / Delete", "Delete selected math characters; use safe actions at structure boundaries",
            "Inline Math Fields", "context", None),
    Binding("Ctrl+V", "Paste a fitting rectangular block into an active math grid",
            "Inline Math Fields", "context", None),
    Binding("Tab / Shift+Tab", "Move between controls inside the contextual math panel",
            "Math Palette & Inspector", "context", None),
    Binding("Esc", "Close the contextual math panel and return to its valid math target",
            "Math Palette & Inspector", "context", None),
    # -- Floating Objects (canvas, while a float is selected) --
    Binding("Delete / Backspace", "Remove selected float", "Floating Objects",
            "canvas", None),
    Binding("Ctrl+] / Ctrl+[", "Bring forward / send backward",
            "Floating Objects", "canvas", None),
    Binding("Ctrl+Shift+] / Ctrl+Shift+[", "Bring to front / send to back",
            "Floating Objects", "canvas", None),
    # -- Tools & Panels (window) --
    Binding("Ctrl+K", "Command palette / suggestions for the active math field", "Tools & Panels", "action",
            "COMMAND_PALETTE"),
    Binding("Ctrl+Shift+F", "Focus research panel", "Tools & Panels",
            "window", "ASSISTANT_FOCUS"),
    Binding("Ctrl+Shift+T", "Theme", "Tools & Panels", "action",
            "THEME_CHOOSER"),
    Binding("Ctrl+Shift+H", "Version history", "Tools & Panels", "window",
            "SHOW_VERSIONS"),
    Binding("Ctrl+Shift+P", "Page rail", "Tools & Panels", "window",
            "TOGGLE_PAGE_RAIL"),
    Binding("Ctrl+Shift+D", "Focus mode (distraction-free)", "Tools & Panels",
            "window", "TOGGLE_FOCUS_MODE"),
    Binding("Ctrl+Shift+8", "Show/hide non-printing marks", "Tools & Panels",
            "window", "TOGGLE_NONPRINTING_MARKS"),
    Binding("Ctrl+/", "Keyboard shortcuts (this sheet)", "Tools & Panels",
            "window", "SHOW_SHORTCUTS"),
    Binding("Ctrl+Shift+K", "Customise keyboard shortcuts", "Tools & Panels",
            "window", "SHOW_SHORTCUT_EDITOR"),
    Binding("Ctrl+Shift+L", "Live Collab", "Tools & Panels",
            "window", "SHOW_LIVE_COLLAB"),
    Binding("Ctrl+Shift+R", "Read aloud (start / pause)", "Tools & Panels",
            "window", "TOGGLE_READ_ALOUD"),
    Binding("Ctrl+Shift+S", "Stop reading aloud", "Tools & Panels",
            "window", "STOP_READ_ALOUD"),
    Binding("Ctrl+Alt+.", "Read faster", "Tools & Panels",
            "window", "READ_FASTER"),
    Binding("Ctrl+Alt+,", "Read slower", "Tools & Panels",
            "window", "READ_SLOWER"),
    Binding("Ctrl+Alt+R", "Read-aloud voice settings", "Tools & Panels",
            "window", "SHOW_READ_ALOUD_SETTINGS"),
    Binding("Ctrl+,", "Preferences", "Tools & Panels", "window",
            "SHOW_PREFERENCES"),
    # -- Find & Replace Bar (find_bar.eventFilter; context: bar focused) --
    Binding("Enter", "Find next", "Find & Replace Bar", "context", None),
    Binding("Shift+Enter", "Find previous", "Find & Replace Bar", "context",
            None),
    Binding("Esc", "Close the find bar", "Find & Replace Bar", "context",
            None),
    # -- Autocomplete & Lists --
    # Ghost text (autocomplete_controller.eventFilter; context: a suggestion
    # is showing) and the command palette's in-list navigation
    # (command_palette.eventFilter; context: palette open).
    Binding("Tab", "Accept the suggestion", "Autocomplete & Lists",
            "context", None),
    Binding("Esc", "Dismiss the suggestion", "Autocomplete & Lists",
            "context", None),
    Binding("Up / Down", "Move through the command palette",
            "Autocomplete & Lists", "context", None),
    Binding("PageUp / PageDown", "Jump through the command palette",
            "Autocomplete & Lists", "context", None),
    Binding("Enter", "Run the highlighted command", "Autocomplete & Lists",
            "context", None),
    # -- Dialogs (dialog_keys.set_confirm_default; every modal dialog) --
    Binding("Enter", "Confirm / insert", "Dialogs", "context", None),
    Binding("Esc", "Cancel the dialog", "Dialogs", "context", None),
    Binding("` (hold) + Up / Down",
            "Exponent ladder inside a math dialog", "Dialogs", "context",
            None),
)


# ---------------------------------------------------------------------------
# Rebinding: canonical chords, the reserved set, and resolution
# ---------------------------------------------------------------------------

# Only these kinds are rebindable. Canvas and context rows are handled inside
# page_view.keyPressEvent and the individual focused surfaces respectively, and
# rewiring either would mean touching code this project holds sacred.
REBINDABLE_KINDS = ("window", "action")

LOCK_REASON_CANVAS = (
    "Handled by the canvas key path (page_view.keyPressEvent), which is hot "
    "input code and is deliberately not rewired.")
LOCK_REASON_CONTEXT = (
    "Handled by the surface that owns it while focused -- the find bar, "
    "autocomplete, the command palette or a dialog -- not by a window "
    "shortcut.")


def is_rebindable(binding):
    """True when this row's chord may be changed by the user."""
    return binding.kind in REBINDABLE_KINDS


def lock_reason(binding):
    """Why a non-rebindable row is locked, or "" when it is rebindable. The
    editor SHOWS this rather than hiding the row: a silently missing binding
    reads as a bug, an explained one reads as a decision."""
    if is_rebindable(binding):
        return ""
    return LOCK_REASON_CANVAS if binding.kind == "canvas" else LOCK_REASON_CONTEXT


def _enum_int(value):
    """A Qt enum / flag (or a plain int) as a plain int.

    PySide6 exposes Qt.Key and Qt.KeyboardModifier as enum objects; int() works
    on some and raises on others, so the .value attribute is preferred and int()
    is only the fallback. Returns 0 rather than raising on anything unexpected,
    because every caller here is a guard."""
    raw = getattr(value, "value", value)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


_MOD_CTRL = _enum_int(Qt.ControlModifier)  # type: ignore[attr-defined]
_MOD_ALT = _enum_int(Qt.AltModifier)  # type: ignore[attr-defined]
_MOD_META = _enum_int(Qt.MetaModifier)  # type: ignore[attr-defined]
# A chord needs at least one of these to be a shortcut rather than typing.
_MOD_REQUIRED_ANY = _MOD_CTRL | _MOD_ALT | _MOD_META
_KEY_F1 = _enum_int(Qt.Key_F1)  # type: ignore[attr-defined]
_KEY_F35 = _enum_int(Qt.Key_F35)  # type: ignore[attr-defined]


def canonical_chord(text):
    """`text` as its ONE canonical portable spelling, or "" if it is not a
    single valid chord.

    QKeySequence accepts several spellings of the same chord ("Ctrl+Del" and
    "Ctrl+Delete", "Esc" and "Escape"), so storing raw text would make conflict
    detection unreliable -- two spellings of one chord could both be accepted.
    Everything downstream (storage, comparison, conflict detection) operates on
    the value this returns and never on the text the user typed.

    Deliberately strict. A multi-chord sequence, an unparseable string, or one
    that does not survive a parse -> portable -> parse round trip is rejected
    outright rather than silently coerced. That matters because most of the
    DISPLAY strings in the table above ("Arrow keys", "Ctrl+] / Ctrl+[") are
    prose describing a group of keys, not chords, and must never be mistaken
    for one."""
    if not isinstance(text, str):
        return ""
    text = text.strip()
    if not text:
        return ""
    seq = QKeySequence(text)
    if seq.count() != 1:
        return ""
    portable = seq.toString(QKeySequence.PortableText)
    if not portable:
        return ""
    again = QKeySequence(portable)
    if again.count() != 1:
        return ""
    if again.toString(QKeySequence.PortableText) != portable:
        return ""
    if _chord_key(portable) == 0:
        return ""
    return portable


def _chord_combination(chord):
    """The single QKeyCombination of a canonical chord, or None."""
    seq = QKeySequence(chord)
    if seq.count() != 1:
        return None
    return seq[0]


def _chord_key(chord):
    """The Qt key code of a canonical chord, or 0."""
    combo = _chord_combination(chord)
    return 0 if combo is None else _enum_int(combo.key())


def _chord_modifiers(chord):
    """The modifier bitmask of a canonical chord, or 0."""
    combo = _chord_combination(chord)
    return 0 if combo is None else _enum_int(combo.keyboardModifiers())


def _is_function_key(key_code):
    """True for F1..F35 -- the only keys that carry no text and so are safe to
    bind with no modifier at all. F3 / Shift+F3 / F7 / F8 in the table above are
    exactly this case."""
    return _KEY_F1 <= key_code <= _KEY_F35


# --- the reserved set ------------------------------------------------------
#
# Harvested from the REAL branch structure of page_view.keyPressEvent, read from
# source -- not inferred by parsing the display strings above, which cannot be
# done: 14 of the display-only rows are prose ("Arrow keys", "Ctrl+0 ... Ctrl+9")
# that QKeySequence parses to nothing at all. A reserved set built from those
# strings would be silently empty for every one of them, leaving the chords they
# really cover free to be stolen.
#
# Two facts from the source drive the expansion below:
#
#   1. The `if ctrl:` branch (page_view.py, "if ctrl:") tests `key` and, in one
#      case, `shift` -- it never tests `alt`. So Ctrl+Alt+<key> reaches exactly
#      the same dispatch as Ctrl+<key>, and most branches ignore Shift too
#      (`if key == Qt.Key_C:` fires for Ctrl+Shift+C as much as for Ctrl+C).
#      Every Alt variant and each actually accepted Shift variant is therefore
#      genuinely handled and reserved. Italic is deliberately exact Ctrl+I:
#      the undocumented Ctrl+Shift+I variant is not handled.
#   2. The `if alt and not ctrl:` branch likewise does not test `shift`, so
#      Alt+Shift+F opens the fraction dialog exactly as Alt+F does.
#
# The trailing `return  # other Ctrl combos: ignore` is deliberately NOT
# reserved: it swallows the chord but does nothing with it, and shadowing a
# no-op costs nothing.
_CTRL_HANDLED = (
    ("Z", "Undo / Redo (canvas)"),
    ("Y", "Undo / Redo (canvas)"),
    ("C", "Copy (canvas)"),
    ("X", "Cut (canvas)"),
    ("V", "Paste (canvas)"),
    ("B", "Bold (canvas)"),
    ("I", "Italic (canvas; exact Ctrl+I)"),
    ("E", "Cycle line alignment (canvas)"),
    ("0", "Font size preset (canvas)"),
    ("1", "Font size preset (canvas)"),
    ("2", "Font size preset (canvas)"),
    ("3", "Font size preset (canvas)"),
    ("4", "Font size preset (canvas)"),
    ("5", "Font size preset (canvas)"),
    ("6", "Font size preset (canvas)"),
    ("7", "Font size preset (canvas)"),
    ("8", "Font size preset (canvas)"),
    ("9", "Font size preset (canvas)"),
    ("Home", "Start of document (canvas)"),
    ("End", "End of document (canvas)"),
    ("]", "Bring a selected float forward (canvas)"),
    ("[", "Send a selected float backward (canvas)"),
)

# These Ctrl branches require Shift to be absent. Keep this beside the source-
# harvested table so the shortcut editor reserves exactly the chords the canvas
# actually consumes, not undocumented shifted variants.
_CTRL_EXACT_KEYS = frozenset(("I",))

# The Alt branch: _ALT_INSERT's ten structure letters plus Alt+Delete.
_ALT_HANDLED = (
    ("F", "Insert fraction (canvas)"),
    ("R", "Insert radical (canvas)"),
    ("I", "Insert integral (canvas)"),
    ("S", "Insert summation (canvas)"),
    ("P", "Insert product (canvas)"),
    ("L", "Insert limit (canvas)"),
    ("M", "Insert matrix (canvas)"),
    ("C", "Insert cases (canvas)"),
    ("V", "Insert vector (canvas)"),
    ("D", "Insert differential (canvas)"),
    ("Del", "Toggle page-layout mode (canvas)"),
)


def _default_chords():
    """Every chord the SHIPPED table binds to a rebindable command, canonical.
    Built once and used to exempt the shipped defaults from the reserved set --
    see _build_reserved_owners for why that exemption is required rather than
    convenient."""
    out = {}
    for binding in BINDINGS:
        if not is_rebindable(binding):
            continue
        chord = canonical_chord(binding.keys)
        if chord:
            out[chord] = binding
    return out


def _build_reserved_owners():
    """chord -> human description of what the canvas already does with it.

    The shipped defaults are SUBTRACTED at the end, and that subtraction is
    load-bearing. Four shipped window chords collide with the raw canvas set:
    Ctrl+Shift+C and Ctrl+Shift+V (the `if key == Qt.Key_C/V:` branches ignore
    Shift) and Ctrl+Shift+0 / Ctrl+Shift+8 (the `Qt.Key_0 <= key <= Qt.Key_9`
    branch ignores it too). Those are not live bugs -- a QShortcut is delivered
    before keyPressEvent ever runs, so the window binding wins and the canvas
    branch is unreachable for that chord. But without the subtraction the
    validator would refuse four of the app's own defaults, and Restore Defaults
    would produce a state this module rejects. Exempting the shipped chords
    encodes the precedence rule the shipped app already runs on: what the window
    binds, the canvas does not get."""
    owners = {}
    for key, why in _CTRL_HANDLED:
        for alt in ("", "Alt+"):
            shifts = ("",) if key in _CTRL_EXACT_KEYS else ("", "Shift+")
            for shift in shifts:
                chord = canonical_chord("Ctrl+" + alt + shift + key)
                if chord:
                    owners.setdefault(chord, why)
    for key, why in _ALT_HANDLED:
        for shift in ("", "Shift+"):
            chord = canonical_chord("Alt+" + shift + key)
            if chord:
                owners.setdefault(chord, why)
    for chord in _default_chords():
        owners.pop(chord, None)
    return owners


RESERVED_OWNERS = _build_reserved_owners()


# --- the active override map ----------------------------------------------
#
# Module-level active state resolved from the settings file at import, mirroring
# monolith_core.theme's active_theme / set_active_theme / _resolve_active_from_
# settings trio exactly. Resolving here rather than at each call site means the
# three existing consumers keep calling window_bindings() and
# shortcut_for_command() with no arguments and pick up the user's rebinds for
# free -- and it costs one file read at startup instead of one per lookup.
_active_overrides: dict[str, str] = {}


def active_overrides():
    """The override map currently in force, as a plain dict copy."""
    return dict(_active_overrides)


def set_active_overrides(overrides=None):
    """Install `overrides` as the active map, dropping anything invalid. Called
    at import from the settings file, and again by the window after a rebind is
    persisted, so a live rebind and a relaunch resolve identically."""
    global _active_overrides
    _active_overrides = resolved_overrides(overrides, _defaults_only=True)
    return dict(_active_overrides)


def _resolve_overrides_from_settings():
    """Load the persisted overrides at import time. Fully guarded: any problem
    (no settings module, unreadable file, corrupt map) leaves NO overrides in
    place, so the app falls back to the shipped table rather than to a
    half-applied one."""
    try:
        from monolith_core.settings import load_settings, overrides_mapping
        set_active_overrides(overrides_mapping(load_settings()))
    except Exception:
        set_active_overrides({})


def resolved_overrides(overrides, _defaults_only=False):
    """`overrides` reduced to the entries that are actually usable, as a dict.

    Every entry must name a rebindable command, canonicalise to a real chord,
    and survive the same validation the editor applies -- so a hand-edited or
    stale settings file can never install a chord the editor itself would have
    refused.  A rejected entry is simply dropped and its command keeps its
    shipped default.

    Two phases (finding P2-M11, 2026-09-02 audit).  Phase 1 canonicalises
    every entry independently via _canonicalize_rebindable -- the four
    per-entry checks, none of which depend on any other entry -- producing
    the complete PROPOSED map before any collision is checked.

    Phase 2 (P4-M-04 audit fix) starts from every proposed entry tentatively
    ACCEPTED and iterates to a fixed point rather than checking once against
    the static proposed map. A single pass only ever asks "would this entry
    collide if every OTHER proposed entry were ALSO accepted" -- it never
    re-asks once a rejection changes what an unaccepted command's EFFECTIVE
    chord actually is (its shipped default). That gap let a rejected entry's
    restored default silently collide with an entry accepted in the very same
    pass: reset Go to Page (default Ctrl+G) after Open had been moved onto
    Ctrl+G correctly rejected Open, but Save (moved onto Open's OLD chord
    Ctrl+O) was checked before Open's rejection was known and was accepted
    regardless -- Open then fell back to ITS OWN default Ctrl+O, producing two
    effective Ctrl+O bindings.

    Each pass marks -- but does not yet remove -- every currently-accepted
    entry that collides with another binding's CURRENT effective chord
    (accepted.get(other) when present, else its shipped default), using one
    snapshot of `accepted` for the whole pass, so two entries proposing the
    identical NEW chord are still marked together, symmetrically, exactly as
    before: a genuine internal collision still correctly rejects both,
    deterministically, and a legitimate two-way swap -- Ctrl+S and Ctrl+O
    between Save and Open, the audit's own example -- still resolves
    correctly, since each sees the other's genuinely-proposed chord and
    neither collides. Marked entries are removed only after the pass
    completes, then the next pass re-evaluates survivors against the
    now-smaller accepted set. A pass that marks nothing is a fixed point:
    every surviving entry's chord is provably unique against every other
    binding's effective chord -- the "verify chord uniqueness" guarantee this
    finding calls for, not a separate check, since reaching a zero-rejection
    pass IS that proof. `accepted` only ever shrinks, so this always
    terminates, in at most len(proposed) passes. The result is conflict-free
    by construction, and deterministic regardless of dict ordering, exactly
    as before."""
    if overrides is None:
        return dict(_active_overrides)
    try:
        from monolith_core.settings import overrides_tuple
        items = overrides_tuple(overrides)
    except Exception:
        items = tuple(sorted(
            (str(k), str(v)) for k, v in dict(overrides).items()))

    # Phase 1: canonicalise every entry independently.  No collision check
    # yet, so an entry's own validity never depends on the order items are
    # processed in.
    proposed = {}
    for command, chord in items:
        canonical, reason = _canonicalize_rebindable(command, chord)
        if reason:
            continue
        proposed[command] = canonical

    # Phase 2: iterate to a fixed point against the CURRENT accepted set --
    # see the docstring above for why a single pass against the static
    # proposed map is not enough.
    accepted = dict(proposed)
    while True:
        to_remove = set()
        for command, canonical in accepted.items():
            for other in BINDINGS:
                if not is_rebindable(other) or other.command == command:
                    continue
                other_chord = accepted.get(other.command) \
                    or canonical_chord(other.keys)
                if other_chord == canonical:
                    to_remove.add(command)
                    break
        if not to_remove:
            return accepted
        for command in to_remove:
            del accepted[command]


def effective_bindings(overrides=None):
    """BINDINGS with the override map applied, in table order.

    With no overrides in force this returns the BINDINGS TUPLE ITSELF, not a
    copy -- so "the un-customised app resolves to exactly the shipped table" is
    an identity, provable with `is`, not merely an equality that some future
    edit could drift away from."""
    resolved = resolved_overrides(overrides)
    if not resolved:
        return BINDINGS
    out = []
    for binding in BINDINGS:
        chord = resolved.get(binding.command) if is_rebindable(binding) else None
        out.append(binding._replace(keys=chord) if chord else binding)
    return tuple(out)


def window_bindings(overrides=None):
    """The rows app.py builds its window-level QShortcuts from: every "window"
    (registry dispatch) and "action" (window-owned callable) row, in table
    order, with any user rebinds already applied."""
    return tuple(b for b in effective_bindings(overrides)
                 if b.kind in REBINDABLE_KINDS)


def shortcut_for_command(command_name, overrides=None):
    """The display chord bound to a registry command, or "" when none is.
    The command palette reads this for its right-aligned hints, so a rebound
    key updates the palette without touching its curated table.

    The "window"-kind filter is kept exactly as it shipped. The four "action"
    rows target window-owned callables rather than registry commands and none of
    them appears in the palette's curated table, so widening the filter would
    change nothing that is displayed -- measured, not assumed."""
    for b in effective_bindings(overrides):
        if b.kind == "window" and b.command == command_name:
            return b.keys
    return ""


def _canonicalize_rebindable(command_name, chord):
    """The part of a single rebind proposal that never depends on any OTHER
    entry: is `command_name` a rebindable command, does `chord` canonicalise
    to a real chord, does it carry a required modifier (or is it a function
    key), and is it a reserved chord.  Returns (canonical_chord, reason),
    the same shape :func:`validate_override` returns -- an empty reason
    means these four checks passed.

    Extracted from validate_override (finding P2-M11, 2026-09-02 audit) so
    the two batch-resolution phases in resolved_overrides -- canonicalize
    each entry independently, THEN check collisions against the complete
    proposed map -- can share this half with validate_override's own
    single-row collision check, rather than two functions each restating
    these four checks.  A pure extraction: every check, every order, every
    message is copied verbatim, so validate_override's own behavior does
    not change by one byte."""
    binding = None
    for b in BINDINGS:
        if is_rebindable(b) and b.command == command_name:
            binding = b
            break
    if binding is None:
        return "", "That command is not one of the rebindable shortcuts."

    canonical = canonical_chord(chord)
    if not canonical:
        return "", "That is not a single valid key chord."

    key_code = _chord_key(canonical)
    modifiers = _chord_modifiers(canonical)
    if not (modifiers & _MOD_REQUIRED_ANY) and not _is_function_key(key_code):
        return "", (
            "A shortcut needs Ctrl, Alt or Meta. A bare key (or Shift plus a "
            "key) is ordinary typing on the canvas, or belongs to the find "
            "bar, autocomplete, the palette or a dialog.")

    owner = RESERVED_OWNERS.get(canonical)
    if owner:
        return "", ("%s already uses %s. A window shortcut would take that "
                    "chord before the canvas ever sees it." % (owner, canonical))

    return canonical, ""


def validate_override(command_name, chord, overrides=None):
    """Test one proposed rebind. Returns (canonical_chord, reason).

    An empty reason means accepted, and the canonical chord is what must be
    stored. A non-empty reason is user-facing text explaining the refusal --
    refusal happens HERE, at the moment of assignment, never silently at the
    next launch.

    `overrides` is the map the assignment is being made against, so the editor
    can validate a chord against its own unsaved working state."""
    canonical, reason = _canonicalize_rebindable(command_name, chord)
    if reason:
        return "", reason

    if overrides is None:
        current = dict(_active_overrides)
    elif isinstance(overrides, dict):
        current = dict(overrides)
    else:
        current = dict(resolved_overrides(overrides))
    current.pop(command_name, None)
    for other in BINDINGS:
        if not is_rebindable(other) or other.command == command_name:
            continue
        other_chord = current.get(other.command) or canonical_chord(other.keys)
        if other_chord == canonical:
            return "", ("%s is already used by \u201c%s\u201d. Move that one "
                        "first, then set this." % (canonical, other.label))

    return canonical, ""


_resolve_overrides_from_settings()


def reload_from_settings():
    """Re-resolve the active keybinding overrides from the saved settings
    file right now -- the PUBLIC, explicit form of what this module
    already does once automatically, at import time (see
    ``_resolve_overrides_from_settings`` immediately above).

    N-04 (2026-09-11 audit) fix, safe half: mirrors
    ``monolith_core.theme.reload_from_settings`` -- see that function's
    own docstring for the full reasoning. In short: an explicit reset was
    already possible (``set_active_overrides`` is public and callable at
    any time), just not through one documented entry point that mirrors
    what import time already runs; this is a genuine addition, not a
    change to when resolution normally happens, since this module's own
    comment on ``_active_overrides`` explains resolving once at import
    (rather than at each call site) is deliberate for cost, not just
    ordering -- a concern this addition leaves completely untouched."""
    _resolve_overrides_from_settings()


def _sheet_qss():
    """The sheet's stylesheet from the CURRENT theme roles (rebuilt per call /
    re-theme). Chrome matches the command palette: studio card, faint hairline,
    accent headings, accent-fade hover on the close button."""
    return f"""
    QFrame#ShortcutSheet {{
        background: {STUDIO_RIBBON_BG};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 8px;
    }}
    QLabel#SheetTitle {{
        color: {STUDIO_ACCENT}; background: transparent; font-weight: bold;
    }}
    QLabel#SheetCategory {{
        color: {STUDIO_TYPE_WHITE}; background: transparent;
        font-weight: bold; padding-top: 6px;
    }}
    QLabel#SheetKeys {{
        color: {STUDIO_ACCENT};
        background: {STUDIO_FIELD_BG};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 4px;
        padding: 1px 8px;
    }}
    QLabel#SheetLabel {{ color: {STUDIO_RIBBON_FG}; background: transparent; }}
    QToolButton#SheetClose {{
        background: transparent;
        color: {STUDIO_ACCENT};
        border: none;
        border-radius: 5px;
        padding: 1px 7px;
        font-size: 14px;
        font-weight: bold;
    }}
    QToolButton#SheetClose:hover {{ background: {hover_bg(STUDIO_ACCENT)}; }}
    QToolButton#SheetCustomise {{
        background: {STUDIO_FIELD_BG};
        color: {STUDIO_ACCENT};
        border: 1px solid {STUDIO_FAINT};
        border-radius: 5px;
        padding: 2px 10px;
        font-weight: bold;
    }}
    QToolButton#SheetCustomise:hover {{
        background: {hover_bg(STUDIO_ACCENT)};
    }}
    QScrollArea#SheetScroll {{ background: transparent; border: none; }}
    QScrollArea#SheetScroll > QWidget > QWidget {{ background: transparent; }}
    """


class ShortcutSheet(QFrame):
    """The Ctrl+/ cheat sheet: a themed, centred overlay over the document
    area listing every binding, grouped by category. Read-only reference --
    Esc, the close button, or Ctrl+/ again dismiss it and return focus to the
    canvas. Kept alive (hidden) between opens, like the find bar and command
    palette -- its rows only while it is shown.

    THE ROWS (a key chip and a description label for every binding, about
    160 labels) are built from the effective bindings each time the sheet
    opens and released when it hides.  The sheet is a child of the document
    canvas, and Qt re-polishes every widget under a widget whose style sheet
    is set: a hidden sheet holding its rows had all of them re-polished, and
    its scroll area re-measuring them, by every live theme switch that
    restyles the window or the sheet -- about 28 ms of the test machine's GUI
    thread each time, for rows nobody was reading.  Built on open, the rows
    are always in the current theme and the current bindings."""

    def __init__(self, scroll_area, page_view=None, parent=None,
                 editor_opener=None):
        super().__init__(parent if parent is not None else scroll_area)
        self._scroll = scroll_area
        self._pv = page_view
        # Optional opener for the shortcut editor, supplied by the window --
        # the same decoupling the ribbon already uses for its theme button
        # (Ribbon(theme_opener=...)). The sheet is the surface a user is
        # looking at when they decide a chord is wrong, so it is the natural
        # place to offer changing it; passing a callback rather than importing
        # the editor keeps this module a pure view over the table.
        self._editor_opener = editor_opener

        self.setObjectName("ShortcutSheet")
        self.setStyleSheet(_sheet_qss())
        self.setFixedWidth(_SHEET_W_PX)
        self.setFocusPolicy(Qt.StrongFocus)   # so Esc lands here while open

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 10, 14, 12)
        outer.setSpacing(8)

        strip = QHBoxLayout()
        strip.setSpacing(4)
        title = QLabel("Keyboard Shortcuts", self)
        title.setObjectName("SheetTitle")
        self.close_btn = QToolButton(self)
        self.close_btn.setObjectName("SheetClose")
        self.close_btn.setText("\u2715")
        self.close_btn.setToolTip("Close (Esc)")
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.clicked.connect(self.close_sheet)
        self.customise_btn = QToolButton(self)
        self.customise_btn.setObjectName("SheetCustomise")
        self.customise_btn.setText("Customise\u2026")
        self.customise_btn.setToolTip(
            "Change these shortcuts (Ctrl+Shift+K)")
        self.customise_btn.setFocusPolicy(Qt.NoFocus)
        self.customise_btn.clicked.connect(self._open_editor)
        # Shown only when the window actually supplied an opener, so the sheet
        # can never offer a button that does nothing.
        self.customise_btn.setVisible(callable(self._editor_opener))
        strip.addWidget(title)
        strip.addStretch(1)
        strip.addWidget(self.customise_btn)
        strip.addWidget(self.close_btn)
        outer.addLayout(strip)

        # Scrollable body: one two-column grid -- key chip left, description
        # right -- with a bold category heading spanning both columns before
        # each group. Static content, built once from the table.
        self._body = QScrollArea(self)
        self._body.setObjectName("SheetScroll")
        self._body.setWidgetResizable(True)
        self._body.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._body.setFocusPolicy(Qt.NoFocus)
        # The rows are built when the sheet opens (open, _rebuild_body).
        outer.addWidget(self._body, 1)

        # Re-centre whenever the canvas resizes (the palette's mechanism,
        # owned here so the sheet stays self-contained).
        if self._scroll is not None:
            self._scroll.installEventFilter(self)

        # Click-away dismissal (Christian's request, 2026-09-06): the action
        # is close_sheet(), not a raw self.hide() -- close_sheet() also
        # returns focus to the canvas; skipping that would leave the sheet
        # hidden but focus stranded on a click-away close.
        attach_click_away_hide(self, self.close_sheet)

        self.hide()

    def _rebuild_body(self):
        """Build (or REBUILD) the sheet body from the EFFECTIVE bindings.

        The sheet is constructed once and kept alive between opens; its rows
        are built here when it opens (open) and again when a rebind changes
        them while it is shown (refresh), so it never shows a chord the user
        has changed.  hideEvent releases them (_release_body)."""
        inner = QWidget(self._body)
        grid = QGridLayout(inner)
        grid.setContentsMargins(2, 0, 8, 4)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        # The key column holds the chord chips at a fixed width wide enough for
        # the longest chord ("Ctrl+Shift+] / Ctrl+Shift+["), so a long chord
        # never steals width from the description and every chip left-aligns on
        # one column. The description column is a fixed, known width too, so a
        # wrapping label can resolve its own heightForWidth up front (a grid
        # cannot feed a QLabel its final width before computing the row height,
        # which is why a stretch column leaves the label one line tall and
        # clips the second line -- the reported bug). Both fixed widths sum,
        # with the spacing and margins, to the inner content width.
        grid.setColumnMinimumWidth(0, _KEYS_COL_W_PX)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 0)
        row = 0
        key_font = QFont("Consolas", 9)
        for category in CATEGORY_ORDER:
            group = [b for b in effective_bindings()
                     if b.category == category]
            if not group:
                continue
            heading = QLabel(category, inner)
            heading.setObjectName("SheetCategory")
            grid.addWidget(heading, row, 0, 1, 2)
            row += 1
            for b in group:
                keys = QLabel(b.keys, inner)
                keys.setObjectName("SheetKeys")
                keys.setFont(key_font)
                keys.setAlignment(Qt.AlignCenter)
                # The chip hugs its own text height so it never forces the row
                # taller than the (possibly two-line) description beside it.
                keys.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
                label = QLabel(b.label, inner)
                label.setObjectName("SheetLabel")
                label.setWordWrap(True)
                # Pin the label to the description column's exact width so its
                # wrapped heightForWidth is known at layout time; the grid then
                # sizes the row to that height and the full text shows. Without
                # a fixed width the label reports a single-line sizeHint and the
                # row clips any wrap.
                label.setFixedWidth(_DESC_COL_W_PX)
                label.setSizePolicy(QSizePolicy.Fixed,
                                    QSizePolicy.MinimumExpanding)
                # Top-align the chip so it sits at the top of a taller (wrapped)
                # row; the label fills its cell (no alignment flag) so its fixed
                # width holds and its resolved height drives the row.
                grid.addWidget(keys, row, 0, Qt.AlignLeft | Qt.AlignTop)
                grid.addWidget(label, row, 1)
                row += 1
        self._body.setWidget(inner)

    # -- public surface --------------------------------------------------

    def _open_editor(self):
        """Close the sheet and hand off to the editor. Closing first keeps the
        two surfaces from stacking, and means the sheet is rebuilt from the new
        chords the next time it opens rather than sitting stale behind a modal
        dialog."""
        opener = self._editor_opener
        if not callable(opener):
            return
        self.close_sheet()
        try:
            opener()
        except Exception:
            pass
        self.refresh()

    def refresh(self):
        """Rebuild the sheet from the current effective bindings. The window
        calls this after a rebind is applied, so the cheat sheet can never
        describe a chord that no longer fires.  A sheet without rows (hidden)
        has nothing to rebuild: it builds them from the bindings as they are
        then when it next opens."""
        if self._body.widget() is None:
            return
        self._rebuild_body()
        self.update()

    def toggle(self):
        """Open the sheet, or close it if it is already showing (so Ctrl+/
        both summons and dismisses -- the conventional behaviour)."""
        if self.isVisible():
            self.close_sheet()
        else:
            self.open()

    def open(self):
        if self._body.widget() is None:
            self._rebuild_body()
        self.show()
        self.raise_()
        self._reposition()
        self.setFocus(Qt.ShortcutFocusReason)

    def close_sheet(self):
        """Hide the sheet and return focus to the canvas."""
        self.hide()
        if self._pv is not None:
            try:
                self._pv.setFocus()
            except Exception:
                pass

    def apply_theme(self):
        """Live theme switch: rebuild the stylesheet from the freshly rebound
        colour names. Same construction path, so a live switch matches a
        relaunch.  The sheet is set only when its text changed
        (theme_runtime.restyle)."""
        restyle(self, _sheet_qss())
        self.update()

    # -- events ----------------------------------------------------------

    def hideEvent(self, event):
        """Release the rows when the sheet hides (see the class docstring) --
        by any route: close_sheet, a click away, a hidden ancestor.  A
        spontaneous hide (the window minimised, the sheet still
        ``isVisible()``) keeps them."""
        super().hideEvent(event)
        if not event.spontaneous():
            self._release_body()

    def _release_body(self):
        rows = self._body.takeWidget()
        if rows is not None:
            rows.deleteLater()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.close_sheet()
            e.accept()
            return
        super().keyPressEvent(e)

    def eventFilter(self, obj, event):
        if obj is self._scroll and event.type() in (QEvent.Resize, QEvent.Show):
            self._reposition()
        return False

    # -- placement ---------------------------------------------------------

    def _reposition(self):
        """Centre the sheet over the document area, capped to the visible
        height so a short window scrolls the body instead of clipping it."""
        if not self.isVisible() or self._scroll is None:
            return
        host_w = self._scroll.width()
        host_h = self._scroll.height()
        h = min(_SHEET_MAX_H_PX, max(200, host_h - 2 * _EDGE_MARGIN_PX))
        self.setFixedHeight(int(h))
        x = max(_EDGE_MARGIN_PX, (host_w - self.width()) // 2)
        y = max(_EDGE_MARGIN_PX, (host_h - h) // 2)
        self.move(int(x), int(y))
