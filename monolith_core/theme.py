"""monolith_core.theme -- the single source of truth for Monolith's UI colours.

Pure data. No PySide6, no other monolith_core modules, no side effects beyond
defining constants. Everything that paints the app ultimately reads its colours
from the ACTIVE Theme defined here, so each colour lives in exactly one place.

models.py maps its long-standing STUDIO_*/OVERLEAF_* colour constants onto the
roles below, so existing widget code keeps importing the same names and keeps
working unchanged.

ORDERING NOTE: models.py reads active_theme()
at import time, so set_active_theme() must run BEFORE monolith_core.models is
first imported for the choice to reach the module-level colour constants.
"""

import dataclasses
from dataclasses import dataclass


@dataclass(frozen=True)
class Theme:
    """A named, immutable set of colour roles. Hex strings ('#RRGGBB')."""

    name: str

    # --- structure: identical across every "subtle accent" theme ----------
    bg_deep: str          # app background, deepest charcoal
    ribbon_bg: str        # ribbon bar
    ribbon_fg: str        # ribbon labels / near-white text
    ribbon_hover: str     # ribbon hover state
    ribbon_active: str    # ribbon active-tab state
    sidebar_bg: str       # sidebar panel background
    sidebar_fg: str       # sidebar text / arrows
    sidebar_black: str    # deepest-black tab/button surfaces
    sidebar_hot: str      # button / arrow hover (crisp white)
    shadow: str           # deepest shadow tone (page edges, drop shadows)

    # --- canvas / document surface (the white-canvas mode overrides these) -
    canvas: str           # the "paper" surface behind the page
    page_bg: str          # page rectangle fill
    ink: str              # type colour on the canvas
    caret: str            # text caret
    selection: str        # selection fill behind text

    # --- the one role the named themes actually vary --------------------
    accent: str           # active-tab marker, links, panel buttons

    # --- chrome details ---------------------------------------------------
    faint: str            # subtle borders / dim secondary labels
    field_bg: str         # text-input field background


# The Sapphire theme = the exact values the app shipped with (verified against
# models.py). Introducing the theme system must not change any of these. Its
# structural roles are the studio charcoal; its NAME follows its accent
# (#78AAFF, a soft sapphire blue) -- renamed from "Charcoal" so the chooser's
# names all describe the accent you are picking.
SAPPHIRE = Theme(
    name="Sapphire",
    bg_deep="#1A1A1C",
    ribbon_bg="#2A2A2D",
    ribbon_fg="#E8E8EA",
    ribbon_hover="#3A3A3F",
    ribbon_active="#42424A",
    sidebar_bg="#2A2A2D",
    sidebar_fg="#E8E8EA",
    sidebar_black="#0A0A0C",
    sidebar_hot="#F4F4F6",
    shadow="#0E0E10",
    canvas="#3F3F45",
    page_bg="#2D2D2D",
    ink="#F4F4F6",
    caret="#F4F4F6",
    selection="#3D5A80",
    accent="#78AAFF",
    faint="#3A3A3F",
    field_bg="#1F1F22",
)


# Registry of selectable themes. All ten share the Sapphire structure (same
# background, ribbon, sidebar, canvas, shadows); a variant differs ONLY in its
# accent and the selection fill derived from that accent. Sapphire keeps its
# original selection value exactly, so it is unchanged.

def _mix(hex_a, hex_b, t):
    """Blend two '#RRGGBB' colours: t is the weight of hex_b (0.0..1.0).
    Returns '#RRGGBB'. Used only to derive each variant's selection fill from
    its accent; deterministic, runs once at import."""
    a = [int(hex_a[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(hex_b[i:i + 2], 16) for i in (1, 3, 5)]
    out = []
    for k in range(3):
        v = round(a[k] * (1.0 - t) + b[k] * t)
        out.append(max(0, min(255, v)))
    return "#%02X%02X%02X" % tuple(out)


# ---------------------------------------------------------------------------
# Accessibility adjustment (contrast / brightness / high contrast).
# ---------------------------------------------------------------------------
# Contrast and brightness are MODIFIERS of a theme, not themes. Materialising
# them as extra THEMES entries would multiply the registry (themes x levels),
# break the by-name persistence in settings, and force the chooser to present a
# combinatorial list. They are therefore applied as a pure transform over the
# named theme the user picked: the registry keeps exactly ten entries, settings
# keeps persisting one name, and the adjusted theme is what gets PUBLISHED to
# active_theme().
#
# Both are identity at 1.0 -- and the transform SHORT-CIRCUITS on identity,
# returning the input object itself, so default settings are provably a no-op
# rather than a round-trip through colour arithmetic that merely ought to break
# even.

CONTRAST_MIN = 0.5
CONTRAST_MAX = 1.5
DEFAULT_CONTRAST = 1.0
BRIGHTNESS_MIN = 0.5
BRIGHTNESS_MAX = 1.5
DEFAULT_BRIGHTNESS = 1.0
DEFAULT_HIGH_CONTRAST = False

# WCAG 2.x contrast-ratio thresholds. AA_NORMAL governs body text; AA_LARGE
# governs large text and non-text UI components (borders, focus rings).
WCAG_AA_NORMAL = 4.5
WCAG_AA_LARGE = 3.0

# The pivot the contrast transform scales about: 8-bit mid-grey. Scaling about
# the midpoint is the standard contrast operation -- it preserves mid-tones and
# pushes lights lighter / darks darker symmetrically.
_CONTRAST_PIVOT = 128.0

# Step size for the ensure_contrast walk. 0.02 gives at most 50 iterations to
# reach a pole, fine enough that the returned colour is never visibly further
# from the original than it needs to be.
_ENSURE_STEP = 0.02

_WHITE = "#FFFFFF"
_BLACK = "#000000"


def _rgb(hex_color):
    """'#RRGGBB' -> (r, g, b) ints."""
    return tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))


def _hex(r, g, b):
    """(r, g, b) floats/ints -> '#RRGGBB', rounded and clamped to 0..255."""
    out = []
    for v in (r, g, b):
        out.append(max(0, min(255, int(round(v)))))
    return "#%02X%02X%02X" % tuple(out)


def _clampf(value, lo, hi):
    """`value` as a float clamped to [lo, hi]; the midpoint of the range on any
    non-numeric input, so a corrupt setting can never propagate a NaN or a
    string into the colour math."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 1.0
    if v != v:          # NaN
        return 1.0
    return max(lo, min(hi, v))


def _linear_channel(c8):
    """One 8-bit sRGB channel linearised per the WCAG 2.x definition."""
    c = c8 / 255.0
    if c <= 0.03928:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def relative_luminance(hex_color):
    """WCAG 2.x relative luminance of a '#RRGGBB' colour, 0.0 (black) to 1.0
    (white)."""
    r, g, b = _rgb(hex_color)
    return (0.2126 * _linear_channel(r)
            + 0.7152 * _linear_channel(g)
            + 0.0722 * _linear_channel(b))


def contrast_ratio(hex_a, hex_b):
    """WCAG 2.x contrast ratio between two '#RRGGBB' colours, 1.0 (identical)
    to 21.0 (black on white). Order-independent."""
    la = relative_luminance(hex_a)
    lb = relative_luminance(hex_b)
    hi, lo = (la, lb) if la >= lb else (lb, la)
    return (hi + 0.05) / (lo + 0.05)


def ensure_contrast(hex_color, against, min_ratio):
    """`hex_color` nudged just far enough to reach `min_ratio` against
    `against`, preserving hue as much as the requirement allows.

    Returns the input UNCHANGED when the ratio is already met, so this is a
    no-op for a colour pair that already complies. Otherwise the colour is
    walked toward whichever pole the fixed light/dark heuristic prefers
    first -- away from `against`, in fixed steps -- and the first compliant
    step is returned, exactly as before for the common case (all 22
    built-in studio/accent combinations use this path and are unaffected).

    If that pole cannot reach `min_ratio` even at full strength, the OTHER
    pole is tried the same way (finding P3-M10, 2026-09-02 audit: the fixed
    luminance split chooses a pole from `against`'s luminance alone, without
    ever checking what either pole can actually achieve -- for a mid-grey
    pair such as foreground #777777 on background #808080 at threshold 4.5,
    it committed to white, capping out at 3.949, while black -- never
    tried -- reached 5.317). If NEITHER pole can comply even at full
    strength, the one with the higher contrast ratio is returned, never the
    heuristic's pole unconditionally, which could be the worse of the two.
    Deterministic and bounded; no search, no tuning constants beyond the
    step."""
    if contrast_ratio(hex_color, against) >= min_ratio:
        return hex_color
    primary = _BLACK if relative_luminance(against) >= 0.5 else _WHITE
    secondary = _WHITE if primary == _BLACK else _BLACK

    def _walk(pole):
        t = 0.0
        while t < 1.0:
            t = min(1.0, t + _ENSURE_STEP)
            candidate = _mix(hex_color, pole, t)
            if contrast_ratio(candidate, against) >= min_ratio:
                return candidate
        return None

    result = _walk(primary)
    if result is not None:
        return result
    result = _walk(secondary)
    if result is not None:
        return result
    if contrast_ratio(secondary, against) > contrast_ratio(primary, against):
        return secondary
    return primary


def _with_contrast(hex_color, contrast):
    """Scale a colour about the mid-grey pivot. Exactly identity at 1.0."""
    if contrast == DEFAULT_CONTRAST:
        return hex_color
    r, g, b = _rgb(hex_color)
    return _hex(*[_CONTRAST_PIVOT + (v - _CONTRAST_PIVOT) * contrast
                  for v in (r, g, b)])


def _with_brightness(hex_color, brightness):
    """Blend a colour toward white (>1.0) or black (<1.0). Identity at 1.0."""
    if brightness == DEFAULT_BRIGHTNESS:
        return hex_color
    if brightness > DEFAULT_BRIGHTNESS:
        return _mix(hex_color, _WHITE, min(1.0, brightness - DEFAULT_BRIGHTNESS))
    return _mix(hex_color, _BLACK, min(1.0, DEFAULT_BRIGHTNESS - brightness))


def _transform(hex_color, contrast, brightness):
    """Contrast about the pivot, then brightness toward a pole -- the standard
    imaging order, so raising contrast never clips a colour the brightness step
    would then have recovered."""
    return _with_brightness(_with_contrast(hex_color, contrast), brightness)


# The high-contrast structural palette. High contrast is NOT a slider position:
# it substitutes a fixed set of roles chosen so every text/surface pair clears
# WCAG AA by construction, which a continuous control cannot guarantee.
#
# The absolute roles below are the 21:1 extremes (pure black surfaces, pure
# white type). The four roles that must merely be DISTINGUISHABLE rather than
# readable -- the two chrome state surfaces, the hairline, and the accent -- are
# seeds, derived against their own background through ensure_contrast in
# _high_contrast_theme so they clear their threshold by construction. Deriving
# them is deliberate: a hand-picked grey that measures 2.99:1 looks correct and
# is not, and tuning the hex until a test passes is fitting, not sourcing.
# Every ratio is measured in the shipment proofs.
_HIGH_CONTRAST_ROLES = {
    "bg_deep": "#000000",
    "ribbon_bg": "#000000",
    "ribbon_fg": "#FFFFFF",
    "sidebar_bg": "#000000",
    "sidebar_fg": "#FFFFFF",
    "sidebar_black": "#000000",
    "sidebar_hot": "#FFFFFF",
    "shadow": "#000000",
    "canvas": "#000000",
    "page_bg": "#000000",
    "ink": "#FFFFFF",
    "caret": "#FFFFFF",
    "field_bg": "#000000",
}

# Seeds for the derived roles: the visual intent (a dim hover, a lighter active
# state, a hairline), raised to compliance against the chrome background rather
# than trusted as written.
_HIGH_CONTRAST_SEEDS = {
    "ribbon_hover": "#595959",
    "ribbon_active": "#767676",
    "faint": "#949494",
}


def _high_contrast_theme(theme):
    """`theme` rebuilt on the high-contrast palette, keeping its accent hue.

    The absolute roles are taken as-is; the state surfaces and the hairline are
    raised from their seeds until they clear the non-text UI threshold against
    the chrome background; the accent is raised until it clears AA against that
    same background. The selection fill is derived from the same accent but
    darkened until WHITE type clears AA when read THROUGH it, because in high
    contrast the ink over a selection is white."""
    values = dict(_HIGH_CONTRAST_ROLES)
    background = _HIGH_CONTRAST_ROLES["bg_deep"]
    for role, seed in _HIGH_CONTRAST_SEEDS.items():
        values[role] = ensure_contrast(seed, background, WCAG_AA_LARGE)
    values["accent"] = ensure_contrast(
        theme.accent, background, WCAG_AA_NORMAL)
    values["selection"] = ensure_contrast(
        theme.accent, _HIGH_CONTRAST_ROLES["ink"], WCAG_AA_NORMAL)
    return dataclasses.replace(theme, **values)


def adjusted(theme, contrast=DEFAULT_CONTRAST, brightness=DEFAULT_BRIGHTNESS,
             high_contrast=DEFAULT_HIGH_CONTRAST):
    """`theme` with the accessibility adjustment applied, as a new Theme.

    High contrast overrides both continuous controls -- it is a compliance
    guarantee, and letting a slider ride on top of it would break that
    guarantee. Otherwise every colour role is transformed and the theme's NAME
    is carried through unchanged, so the published theme still reports the name
    the user picked and the chooser highlights the right row.

    At the defaults (1.0, 1.0, False) the INPUT OBJECT is returned, so a default
    configuration is a provable no-op rather than an arithmetic round trip."""
    if high_contrast:
        return _high_contrast_theme(theme)
    c = _clampf(contrast, CONTRAST_MIN, CONTRAST_MAX)
    b = _clampf(brightness, BRIGHTNESS_MIN, BRIGHTNESS_MAX)
    if c == DEFAULT_CONTRAST and b == DEFAULT_BRIGHTNESS:
        return theme
    values = {}
    for field in dataclasses.fields(theme):
        if field.name == "name":
            continue
        values[field.name] = _transform(getattr(theme, field.name), c, b)
    return dataclasses.replace(theme, **values)


# Dark slate the accent is blended toward to make a muted, readable selection
# fill that sits behind text on the charcoal canvas.
_SELECTION_BASE = "#202632"


def _variant(name, accent, selection=None):
    """A theme that is Sapphire in every structural role, with a different
    accent (and a selection fill derived from it unless given explicitly)."""
    sel = selection if selection is not None else _mix(accent, _SELECTION_BASE, 0.58)
    return dataclasses.replace(SAPPHIRE, name=name, accent=accent, selection=sel)


# The ten selectable themes. Sapphire is first and is the default; it keeps its
# original accent and its original selection (#3D5A80) untouched.
_THEME_LIST = (
    SAPPHIRE,
    _variant("Teal",    "#4FC3B0"),
    _variant("Violet",  "#A78BFA"),
    _variant("Emerald", "#5FD08A"),
    _variant("Amber",   "#E5B567"),
    _variant("Coral",   "#F08A6B"),
    _variant("Rose",    "#F08AB0"),
    _variant("Cyan",    "#5FC8E0"),
    _variant("Steel",   "#8FA3BF"),
    _variant("Crimson", "#E2706E"),
)

THEMES = {t.name: t for t in _THEME_LIST}

# Display order for any chooser UI (dict insertion order already preserves this,
# but expose it explicitly so the UI never depends on dict internals).
THEME_NAMES = tuple(t.name for t in _THEME_LIST)

DEFAULT_THEME_NAME = SAPPHIRE.name


# ---------------------------------------------------------------------------
# Studio structure axis (Studio Dark | Deep Space Blue).
# ---------------------------------------------------------------------------
# An orthogonal axis, mirroring the canvas-mode axis below: it selects the
# STRUCTURAL palette (app background, ribbon, sidebar, canvas + page surface),
# while the accent grid above chooses the accent that rides on top. The two
# compose, so any of the ten accents is selectable over either structure.
#
# 'Studio Dark' is the app's original charcoal structure -- it is literally the
# Sapphire base, so every existing Studio-Dark + accent combination resolves to
# the already-shipped Theme BYTE-FOR-BYTE (no regression, and the guardrail sees
# the ten themes unchanged). 'Deep Space Blue' is the deep-navy structure taken
# from the product mock-up; its own accent (#5A9BFF, the mock-up's sapphire) is
# what a Deep-Space install shows when no grid accent is chosen.
DEEP_SPACE = Theme(
    name="Deep Space Blue",
    bg_deep="#020814",
    ribbon_bg="#050E1F",
    ribbon_fg="#BFD2F2",
    ribbon_hover="#122442",
    ribbon_active="#182F55",
    sidebar_bg="#0F1728",
    sidebar_fg="#BFD2F2",
    sidebar_black="#02050C",
    sidebar_hot="#E4ECFA",
    shadow="#02050C",
    canvas="#040A16",
    page_bg="#0A1830",
    ink="#BFD2F2",
    caret="#8FB4FF",
    selection="#2C4F87",
    accent="#5A9BFF",
    faint="#1E4A88",
    field_bg="#122442",
)

# The slate the accent is blended toward to derive a navy selection fill that
# sits behind text on the Deep-Space page. Distinct from _SELECTION_BASE (tuned
# for the charcoal canvas): the navy page is darker, so the fill is derived over
# the page itself and then raised to AA (see _compose) rather than reused.
_NAVY_SELECTION_BASE = "#0A1830"

# The selectable structures, in display order. The key is the structure NAME
# (what settings persists and the chooser shows); the value is its base Theme.
STUDIO_STRUCTURES = {
    "Studio Dark": SAPPHIRE,
    "Deep Space Blue": DEEP_SPACE,
}
STUDIO_NAMES = tuple(STUDIO_STRUCTURES.keys())
# The fresh-install default AND the fallback for any degraded config (an unknown
# structure name, the module-init value before settings resolve, and the
# load_settings-threw except path in _resolve_active_from_settings). All three
# answer "no valid recorded choice -> what structure do we show?", and the answer
# must match a fresh install so a corrupt config recovers to the same default a
# new user sees. Existing pre-axis users (a settings file with no 'studio' key)
# do NOT reach this: monolith_core.settings routes them to Studio Dark via a
# valid name, so their charcoal look is preserved with no regression.
DEFAULT_STUDIO_NAME = "Deep Space Blue"


def _compose(studio_name, accent_name):
    """Resolve the active base Theme from a studio structure and an accent name.

    Studio Dark reproduces the shipped charcoal themes EXACTLY: an empty/unknown
    accent selects Sapphire, a registered accent name selects that theme object
    unchanged -- so the ten themes and their precise selection fills are
    byte-identical to before. Any other structure (Deep Space Blue) composes the
    chosen accent onto the navy structure: the accent is the grid accent when one
    is named, else the structure's own accent; the selection is derived over the
    navy page and raised to WCAG AA with ensure_contrast, so any accent stays
    readable behind text without hand-fitting a hex.

    Guarded by construction: an unknown structure falls back to the default, and
    an unknown accent falls back to the structure's own accent, so a bad/missing
    setting can never break startup."""
    structure = STUDIO_STRUCTURES.get(
        studio_name, STUDIO_STRUCTURES[DEFAULT_STUDIO_NAME])
    if structure is SAPPHIRE:
        if accent_name in THEMES:
            return THEMES[accent_name]
        return SAPPHIRE
    accent = THEMES[accent_name].accent if accent_name in THEMES \
        else structure.accent
    selection = ensure_contrast(
        _mix(accent, _NAVY_SELECTION_BASE, 0.58), structure.ink, WCAG_AA_NORMAL)
    return dataclasses.replace(structure, accent=accent, selection=selection)


# The active theme is held as THREE inputs. `_active_studio` (structure) and
# `_active_accent` (accent name, "" = the structure's own default accent) are
# what persist to settings and what the chooser pre-selects; `_active_base` is
# their composition, and `_active` is what gets PUBLISHED to every consumer: the
# base with the accessibility adjustment applied. Keeping them apart means the
# published colours are always derived fresh from the registry, so a future edit
# to a structure or accent can never be shadowed by a cached adjusted copy, and
# the persisted choice never drifts from the palette on screen.
_active_studio = DEFAULT_STUDIO_NAME
_active_accent = ""
_active_base = _compose(_active_studio, _active_accent)
_active = _active_base
_contrast = DEFAULT_CONTRAST
_brightness = DEFAULT_BRIGHTNESS
_high_contrast = DEFAULT_HIGH_CONTRAST


def _republish():
    """Recompute the published theme from the base and the current adjustment.
    The single point where `_active` is assigned, so base and published can
    never disagree."""
    global _active
    _active = adjusted(_active_base, _contrast, _brightness, _high_contrast)
    return _active


def active_theme():
    """Return the currently-active Theme. Resolved from saved settings at import
    time (see the bottom of this module); defaults to Sapphire.

    This is the PUBLISHED theme -- the named theme with the accessibility
    adjustment already applied -- so every existing consumer re-themes for free
    and none of them needs to know the adjustment exists. Its `name` is the name
    the user picked."""
    return _active


def active_base_theme():
    """The NAMED theme the user picked, before any accessibility adjustment.
    This is what persists to settings and what the chooser pre-selects; UI that
    needs to show "which theme am I on" reads this, not active_theme()."""
    return _active_base


def active_accessibility():
    """The active adjustment as ``(contrast, brightness, high_contrast)``."""
    return (_contrast, _brightness, _high_contrast)


def set_active_accessibility(contrast=DEFAULT_CONTRAST,
                             brightness=DEFAULT_BRIGHTNESS,
                             high_contrast=DEFAULT_HIGH_CONTRAST):
    """Set the accessibility adjustment and republish the active theme.

    Values are clamped to their documented ranges, so a hand-edited or corrupt
    setting can never drive the colour math out of range. Returns the newly
    published Theme. Call this the same way and at the same time as
    set_active_theme -- before monolith_core.models is imported at startup, or
    followed by models.refresh_runtime_colors() for a live switch."""
    global _contrast, _brightness, _high_contrast
    _contrast = _clampf(contrast, CONTRAST_MIN, CONTRAST_MAX)
    _brightness = _clampf(brightness, BRIGHTNESS_MIN, BRIGHTNESS_MAX)
    _high_contrast = bool(high_contrast)
    return _republish()


def set_active_theme(theme):
    """Set the active ACCENT by registered name (or Theme instance) and
    republish, composing it over the active structure. An empty or unknown name
    selects the active structure's own default accent, so a bad/missing setting
    can never break startup. Call this BEFORE monolith_core.models is imported
    (see the module docstring's ordering note).

    The name is retained (``set_active_theme``) because every existing caller --
    the settings resolver and the live-switch handler -- passes the persisted
    accent name here. The accessibility adjustment already in effect is preserved
    across the change, so switching accent does not reset a user's contrast."""
    global _active_accent, _active_base
    if isinstance(theme, Theme):
        name = theme.name
    else:
        name = theme if isinstance(theme, str) else ""
    _active_accent = name if name in THEMES else ""
    _active_base = _compose(_active_studio, _active_accent)
    return _republish()


def set_active_studio(name):
    """Set the active studio STRUCTURE by name and republish, re-composing it
    with the accent already in effect. An unknown value falls back to the default
    structure, so a bad/missing setting can never break startup. Orthogonal to
    the accent, exactly like set_active_canvas_mode is orthogonal to the theme:
    switching structure keeps the chosen accent (or the new structure's own
    default accent when none is chosen). Call it the same way and at the same
    time as set_active_theme."""
    global _active_studio, _active_base
    _active_studio = name if name in STUDIO_STRUCTURES else DEFAULT_STUDIO_NAME
    _active_base = _compose(_active_studio, _active_accent)
    return _republish()


def active_studio():
    """The active studio structure name ('Studio Dark' or 'Deep Space Blue').
    This is what persists to settings and what the chooser pre-selects."""
    return _active_studio


def active_accent_name():
    """The active accent name, or '' when the structure's own default accent is
    in use (no grid accent chosen). What the chooser uses to pre-select the
    accent row -- an empty value leaves no row selected, which reads as 'using
    this structure's default accent'."""
    return _active_accent


# ---------------------------------------------------------------------------
# Canvas mode (studio | paper) -- white-canvas document mode.
# ---------------------------------------------------------------------------
# An orthogonal, smaller setting that overrides ONLY the four document-surface
# roles: the page sheet, the type on it, the caret, and the selection fill.
# Everything else (app background, ribbon, sidebar, accent, shadows) is shared
# by both modes. 'studio' returns today's values byte-for-byte; 'paper' returns
# a white sheet with near-black type, a black caret, and a light accent
# selection that reads on white. This is pure data resolution: it decides where
# those four colours come from, never how anything is painted, and the export
# path reads none of them.

CANVAS_MODES = ("studio", "paper")
DEFAULT_CANVAS_MODE = "studio"

# The fixed 'paper' overrides: white page, near-black type, pure-black caret.
# The selection is derived per-theme from the active accent so it carries the
# theme's hue while staying light enough to read black text through.
PAPER_PAGE_BG = "#FFFFFF"
PAPER_INK = "#1A1A1A"
PAPER_CARET = "#000000"
_PAPER_SELECTION_TINT_BASE = "#FFFFFF"   # accent is blended toward white...
_PAPER_SELECTION_TINT = 0.70             # ...by this weight, for a pale fill.


@dataclass(frozen=True)
class DocumentColors:
    """The four document-surface colours for a given theme + canvas mode.
    Hex strings ('#RRGGBB')."""

    page_bg: str      # the page sheet behind the type
    ink: str          # type colour on the sheet
    caret: str        # text caret
    selection: str    # selection fill behind text


def paper_selection(accent):
    """The 'paper'-mode selection fill for a given accent: the accent blended
    toward white, so it carries the theme's hue but stays light enough to read
    black text through. Deterministic; mirrors how the chrome themes derive
    their studio selection via _mix."""
    return _mix(accent, _PAPER_SELECTION_TINT_BASE, _PAPER_SELECTION_TINT)


def document_colors(theme, mode):
    """The four document-surface colours for `theme` under canvas `mode`.

    'studio' returns the theme's own document roles unchanged (byte-for-byte the
    values the app shipped with). 'paper' returns the white-sheet overrides. An
    unknown mode falls back to the default ('studio'), so a bad setting can never
    break startup or alter the document surface unexpectedly."""
    if mode == "paper":
        return DocumentColors(
            page_bg=PAPER_PAGE_BG,
            ink=PAPER_INK,
            caret=PAPER_CARET,
            selection=paper_selection(theme.accent),
        )
    return DocumentColors(
        page_bg=theme.page_bg,
        ink=theme.ink,
        caret=theme.caret,
        selection=theme.selection,
    )


# The high-contrast document surface, per canvas mode. Studio inverts to white
# type on a black sheet; paper keeps its white sheet and goes to black type.
# Both are the 21:1 extreme, which is the point of the setting.
#
# This table is why the document surface is adjusted SEPARATELY from the theme
# rather than falling out of it: document_colors resolves 'paper' from fixed
# module constants (PAPER_PAGE_BG / PAPER_INK / PAPER_CARET), NOT from theme
# fields, so a transform applied only to the Theme would leave paper mode
# ignoring the setting entirely -- precisely the configuration a low-vision
# reader is most likely to be in.
_HIGH_CONTRAST_DOC = {
    "studio": ("#000000", "#FFFFFF", "#FFFFFF"),
    "paper": ("#FFFFFF", "#000000", "#000000"),
}


def adjusted_document_colors(colors, mode, accent,
                             contrast=DEFAULT_CONTRAST,
                             brightness=DEFAULT_BRIGHTNESS,
                             high_contrast=DEFAULT_HIGH_CONTRAST):
    """`colors` with the accessibility adjustment applied, as new DocumentColors.

    `mode` selects the high-contrast pair (studio inverts, paper does not);
    `accent` is the BASE theme's accent, from which the selection fill is
    derived so the user's palette still reads through a high-contrast document.
    The selection is darkened or lightened only as far as needed for the ink to
    clear AA when read through it.

    Returns the INPUT OBJECT at the defaults, so a default configuration leaves
    the document surface provably untouched."""
    if high_contrast:
        page_bg, ink, caret = _HIGH_CONTRAST_DOC.get(
            mode, _HIGH_CONTRAST_DOC[DEFAULT_CANVAS_MODE])
        return DocumentColors(
            page_bg=page_bg,
            ink=ink,
            caret=caret,
            selection=ensure_contrast(accent, ink, WCAG_AA_NORMAL),
        )
    c = _clampf(contrast, CONTRAST_MIN, CONTRAST_MAX)
    b = _clampf(brightness, BRIGHTNESS_MIN, BRIGHTNESS_MAX)
    if c == DEFAULT_CONTRAST and b == DEFAULT_BRIGHTNESS:
        return colors
    return DocumentColors(
        page_bg=_transform(colors.page_bg, c, b),
        ink=_transform(colors.ink, c, b),
        caret=_transform(colors.caret, c, b),
        selection=_transform(colors.selection, c, b),
    )


_active_canvas = DEFAULT_CANVAS_MODE


def active_canvas_mode():
    """Return the currently-active canvas mode ('studio' or 'paper'). Resolved
    from saved settings at import time (see the bottom of this module); defaults
    to 'studio'."""
    return _active_canvas


def set_active_canvas_mode(mode):
    """Set the active canvas mode by name. An unknown value falls back to the
    default ('studio'), so a bad/missing setting can never break startup. Call
    this BEFORE monolith_core.models is imported, exactly like set_active_theme
    (see the module docstring's ordering note)."""
    global _active_canvas
    _active_canvas = mode if mode in CANVAS_MODES else DEFAULT_CANVAS_MODE
    return _active_canvas


def active_document_colors():
    """The four document-surface colours for the active theme under the active
    canvas mode. This is what models.py routes its DOC_* constants through.

    Resolved from the BASE theme and then adjusted ONCE. Resolving from the
    published (already-adjusted) theme instead would transform the studio roles
    twice while leaving paper's fixed constants untransformed -- so the base is
    the correct input and this is the single place the document adjustment is
    applied."""
    mode = active_canvas_mode()
    base = document_colors(_active_base, mode)
    return adjusted_document_colors(
        base, mode, _active_base.accent,
        _contrast, _brightness, _high_contrast)


def _resolve_active_from_settings():
    """Set the active theme, canvas mode AND accessibility adjustment from the
    saved settings file. This runs at import time, and because theme.py is a
    dependency of models.py it runs BEFORE models reads active_theme() /
    active_document_colors() -- which is exactly how a saved choice reaches the
    module-level colour constants without any startup-ordering hack. Fully
    guarded: any problem (no settings module, unreadable file, unknown theme
    name or canvas mode, corrupt adjustment values) leaves the defaults --
    Sapphire / studio / unadjusted -- in place.

    The accessibility values are read with getattr defaults, so a settings file
    written before this feature existed resolves to the identity adjustment and
    the app looks exactly as it did."""
    try:
        from monolith_core.settings import load_settings
        cfg = load_settings()
        # Structure BEFORE accent: set_active_theme composes over the active
        # structure, so the structure must be current first. The existing-user
        # migration (a settings file with no 'studio' key resolves to Studio
        # Dark, preserving the charcoal look) is applied in settings.load_settings,
        # so cfg.studio is already correct here.
        set_active_studio(getattr(cfg, "studio", DEFAULT_STUDIO_NAME))
        set_active_theme(cfg.theme)
        set_active_canvas_mode(getattr(cfg, "canvas", DEFAULT_CANVAS_MODE))
        set_active_accessibility(
            getattr(cfg, "contrast", DEFAULT_CONTRAST),
            getattr(cfg, "brightness", DEFAULT_BRIGHTNESS),
            getattr(cfg, "high_contrast", DEFAULT_HIGH_CONTRAST))
    except Exception:
        set_active_studio(DEFAULT_STUDIO_NAME)
        set_active_theme(DEFAULT_THEME_NAME)
        set_active_canvas_mode(DEFAULT_CANVAS_MODE)
        set_active_accessibility(
            DEFAULT_CONTRAST, DEFAULT_BRIGHTNESS, DEFAULT_HIGH_CONTRAST)


def reload_from_settings():
    """Re-resolve the active theme, canvas mode, and accessibility
    adjustment from the saved settings file right now -- the PUBLIC,
    explicit form of what this module already does once automatically,
    at import time (see ``_resolve_active_from_settings`` immediately
    above, called at the bottom of this file).

    N-04 (2026-09-11 audit) fix, safe half: the audit's concern included
    reusable imports "requiring explicit resets for multiple
    configurations in one process." An explicit reset was already
    POSSIBLE before this fix -- every ``set_active_*`` function this
    module exposes is public and callable again at any time -- just not
    through one clearly documented, supported entry point that mirrors
    what import time already runs automatically. This function is that
    entry point: a genuine addition, calling the exact same
    already-exercised resolution logic import time already runs, with no
    new behavior of its own.

    Deliberately NOT a redesign of WHEN resolution normally happens:
    moving the import-time call itself to a composition root risks a
    real regression this fix does not take. ``monolith_core.models``
    reads ``active_theme()`` / ``active_document_colors()`` at ITS OWN
    module scope, and Python only runs a module's top-level code once --
    so if ``models`` were ever imported before an explicit
    composition-root call ran, its constants would be permanently stuck
    at hardcoded defaults, which is exactly the ordering hazard the
    existing import-time call (see its own docstring) was built to
    avoid. This function is for a caller that wants a genuine LATER
    refresh -- e.g. a settings dialog's Apply action re-reading a
    just-saved file, or a test wanting an explicit, documented reset
    between configurations -- not a substitute for the automatic one at
    import."""
    _resolve_active_from_settings()


_resolve_active_from_settings()
