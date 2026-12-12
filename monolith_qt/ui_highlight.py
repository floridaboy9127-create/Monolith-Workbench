"""
monolith_qt.ui_highlight -- the shared "elegant fade" highlight used across the
whole UI so every hover, selection, and active-state indicator has ONE
consistent, theme-honouring look instead of a flat opaque bar or a white ring.

The effect echoes the canvas edge-glow (monolith_qt.canvas_glow): the theme's
accent colour painted at low alpha with a soft, centre-weighted falloff, rather
than a solid block. It is expressed as QSS the widgets drop straight into their
``:hover`` / ``:selected`` / ``:checked`` rules.

Pure string helpers -- no Qt import, no document-model import -- so it sits at
the base of the Qt UI layer and every surface (ribbon buttons, drop menus, the
alignment control, ...) shares the identical highlight. Callers pass the CURRENT
accent hex (the live ``STUDIO_ACCENT`` global, rebound on theme change), so the
highlight always honours the active theme with no state kept here.
"""

# Peak (centre) alpha of the accent fade for each interaction state, 0..1. Hover
# is the lightest touch; an active / checked indicator is the strongest; a
# selected row sits between. Kept low so the accent reads as a soft glow, never a
# slab -- in the spirit of the canvas edge-glow's ~0.23 peak.
HOVER_PEAK_ALPHA = 0.16
SELECT_PEAK_ALPHA = 0.30
CHECKED_PEAK_ALPHA = 0.34


def rgba(hex_color, alpha):
    """An ``rgba(r, g, b, a)`` string from a ``#RRGGBB`` hex colour and a 0..1
    alpha, for QSS backgrounds that need a translucent accent tint. Malformed
    hex degrades to the studio accent's RGB (#78AAFF) so a bad theme value
    yields a sensible tint instead of raising."""
    r, g, b = _rgb_components(hex_color)
    a = max(0.0, min(1.0, float(alpha)))
    return "rgba(%d, %d, %d, %.3f)" % (r, g, b, a)


def soft_glow_gradient(hex_color, peak_alpha):
    """A vertical ``qlineargradient`` brightest at the middle and fading to
    near-transparent at the top and bottom edges -- the QSS echo of the canvas
    edge-glow's soft, centre-weighted falloff. ``peak_alpha`` (0..1) is the
    centre intensity; the edges are a small fraction of it so the surface reads
    as a gentle accent wash, not a hard fill."""
    edge = rgba(hex_color, peak_alpha * 0.12)
    mid = rgba(hex_color, peak_alpha)
    return ("qlineargradient(x1:0, y1:0, x2:0, y2:1, "
            "stop:0 %s, stop:0.5 %s, stop:1 %s)" % (edge, mid, edge))


def hover_bg(accent_hex):
    """The ``background`` value for a hovered control: the soft accent fade at
    hover intensity. Drop into a ``:hover`` QSS rule."""
    return soft_glow_gradient(accent_hex, HOVER_PEAK_ALPHA)


def select_bg(accent_hex):
    """The ``background`` value for a selected drop-menu / list row."""
    return soft_glow_gradient(accent_hex, SELECT_PEAK_ALPHA)


def checked_bg(accent_hex):
    """The ``background`` value for an active / checked control -- the alignment
    control's current mode, a checked scale key, and so on."""
    return soft_glow_gradient(accent_hex, CHECKED_PEAK_ALPHA)


# Width, in px, of the studio's slim scrollbar.  The scrollable drop menus (the
# ribbon size menu, the editor's long tool lists, the font dropdown) default to
# the platform's full-width scrollbar, which reads as a heavy bar on a narrow
# popup.  This is deliberately slim so a scrolling menu looks light, and it is
# shared so every scrollable popup gets the identical bar.
SCROLLBAR_WIDTH_PX = 8


def scrollbar_qss(accent_hex):
    """QSS for the studio's slim vertical scrollbar (horizontal hidden): a narrow
    transparent track with a soft, rounded handle in a translucent tint of the
    theme accent -- the same accent the menus' fade uses, so the bar belongs to
    the surface instead of fighting it.  The handle brightens on hover.  Append
    to a QListWidget / view / dialog stylesheet so its scrollbar matches the rest
    of the studio's menus.  ``accent_hex`` is the live ``STUDIO_ACCENT``."""
    w = SCROLLBAR_WIDTH_PX
    handle = rgba(accent_hex, 0.32)
    handle_hover = rgba(accent_hex, 0.55)
    return (
        "QScrollBar:vertical { background: transparent; width: %dpx;"
        " margin: 0; border: none; }"
        "QScrollBar::handle:vertical { background: %s; border-radius: %dpx;"
        " min-height: 24px; }"
        "QScrollBar::handle:vertical:hover { background: %s; }"
        "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {"
        " height: 0; background: none; border: none; }"
        "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {"
        " background: transparent; }"
        "QScrollBar:horizontal { height: 0px; }"
        % (w, handle, w // 2, handle_hover))


def _rgb_components(hex_color):
    """The (r, g, b) integer components of a '#RRGGBB' (or '#RGB') hex colour,
    with the same malformed-input fallback as :func:`rgba` (the studio accent's
    RGB), so painter code and QSS code degrade identically."""
    h = str(hex_color).lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except (ValueError, IndexError):
        return 0x78, 0xAA, 0xFF


def glow_stops(hex_color, peak_alpha):
    """The soft, centre-weighted fade expressed as GRADIENT STOPS for painter
    code: ((position, (r, g, b, a255)), ...) with the same geometry as
    :func:`soft_glow_gradient` -- brightest at the middle (``peak_alpha``),
    fading to a small fraction of it at the top and bottom edges. Item delegates
    that paint rows with QPainter (the command palette, the diagnostics list)
    build a QLinearGradient from these stops, so the painted highlight and the
    QSS highlight share this one definition and can never drift. Alphas are
    0..255 integers, ready for QColor(r, g, b, a)."""
    r, g, b = _rgb_components(hex_color)
    peak = max(0.0, min(1.0, float(peak_alpha)))
    edge_a = int(round(peak * 0.12 * 255))
    mid_a = int(round(peak * 255))
    return (
        (0.0, (r, g, b, edge_a)),
        (0.5, (r, g, b, mid_a)),
        (1.0, (r, g, b, edge_a)),
    )
