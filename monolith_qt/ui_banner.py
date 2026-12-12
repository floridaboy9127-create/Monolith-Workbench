"""monolith_qt.ui_banner -- the "Monolith Workbench" brand banner shown in the
ribbon's central band.

The ribbon (the UI toolbar at the top of the window) carries its tab and tool
buttons on the left and its peer buttons -- Text Box, Math Mode, Voice, Read
Aloud, Theme, Help -- on the right, leaving an empty band across the centre. This
widget is a single image overlaid in that band, filling the gap width with a
fixed breathing margin on every side and centred on both axes.

It is an overlay child of the ribbon and, like the ribbon's Math-mode LED and
voice-wave lamps, it carries ``Qt.WA_TransparentForMouseEvents`` so it never
intercepts a click -- every button beneath and beside it stays fully live. It is
decoration only: it owns no model and no project logic, and it imports ONLY light
Qt (no ``monolith_core``, no ``monolith_qt.app``), so it adds no coupling.

The ribbon measures the gap between its left and right button clusters, works out
the banner size from the artwork's aspect ratio and the requested margins, grows
its own height to hold it, and calls :meth:`fit_into` with the target rectangle.
This widget scales the artwork aspect-preserved to fill that rectangle and centres
it, never upscaling past the artwork's own resolution. Because the banner is a
child of the ribbon, Focus Mode hides and restores it for free when it hides the
ribbon.

The artwork (a transparent-background wordmark, trimmed to the ink) is resolved
next to this module, so replacing the banner is a drop-in file swap. If the asset
is missing or unreadable the widget stays hidden and reports no aspect, so the
ribbon leaves its normal height and nothing breaks.
"""

import os

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QLabel

# The banner artwork, resolved next to this module so it loads regardless of the
# working directory. Replacing the banner is a drop-in file swap.
_IMAGE_NAME = "monolith_workbench_banner.png"


class UiBanner(QLabel):
    """The brand banner overlaid in the ribbon's central band. Construct with the
    ribbon as parent; the ribbon reads :meth:`aspect` to size the band and calls
    :meth:`fit_into` with the target rectangle. Stays hidden (and reports no
    aspect) when the artwork cannot be loaded."""

    def __init__(self, parent):
        super().__init__(parent)
        # Never intercept input: clicks, scrolls and hovers pass straight through
        # to the buttons around and beneath it -- the banner is decoration only.
        # The transparent background lets the artwork's own transparency show the
        # ribbon behind it.
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setStyleSheet("background: transparent;")
        self.setAlignment(Qt.AlignCenter)
        self.setScaledContents(False)

        self._source = self._load_pixmap()
        if self._source is None:
            # No usable artwork: remain a hidden, inert overlay so a missing asset
            # can never affect the ribbon.
            self.hide()

    # -- asset -------------------------------------------------------------

    def _load_pixmap(self):
        """Load the banner artwork once. Returns a non-null QPixmap, or None if
        the asset is missing/unreadable. Fully guarded and resolved next to this
        module, so a load failure or an odd working directory can never raise."""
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

    def aspect(self):
        """The artwork's width-to-height ratio, or None when there is no usable
        artwork. The ribbon uses it to work out the banner's height from the gap
        width so it can grow its band to hold the banner with exact margins."""
        if self._source is None:
            return None
        ph = self._source.height()
        if ph <= 0:
            return None
        return self._source.width() / ph

    # -- placement ---------------------------------------------------------

    def fit_into(self, x, y, w, h):
        """Scale the artwork aspect-preserved to fill the ``w`` x ``h`` target
        rectangle (never upscaled past its own resolution) and centre it on both
        axes inside the rectangle whose top-left is ``(x, y)`` in the ribbon's
        coordinates. Hidden when there is no artwork or the rectangle is too
        small. Idempotent; safe to call on every ribbon layout."""
        if self._source is None:
            return
        if w <= 0 or h <= 0:
            self.hide()
            return
        pw = self._source.width()
        ph = self._source.height()
        if pw <= 0 or ph <= 0:
            self.hide()
            return

        # Uniform scale so the banner is never stretched, bounded by both the
        # target width and height (whichever binds first), and never upscaled
        # past the artwork's own resolution.  This is the banner's LOGICAL
        # footprint in device-independent points -- unchanged by the crisp-render
        # below, so the banner occupies exactly the same space as before.
        scale = min(w / pw, h / ph, 1.0)
        tw = max(1, int(round(pw * scale)))
        th = max(1, int(round(ph * scale)))

        # Render at the display's PHYSICAL pixel resolution and tag the pixmap
        # with the device pixel ratio, so a high-DPI screen draws the banner at
        # full density instead of upscaling a logical-size pixmap (the softening
        # a scaled Windows display showed).  The physical render is capped at the
        # artwork's own resolution, so the source is never upscaled -- which would
        # only reintroduce softness.  The LOGICAL size stays tw x th, so the
        # banner's on-screen footprint and placement are byte-for-byte unchanged;
        # only its pixel density improves.
        dpr = self.devicePixelRatioF()
        if not (dpr > 0.0):
            dpr = 1.0
        phys_w = min(pw, max(1, int(round(tw * dpr))))
        phys_h = min(ph, max(1, int(round(th * dpr))))
        scaled = self._source.scaled(
            QSize(phys_w, phys_h), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        # Effective device pixel ratio = physical pixels rendered per logical
        # point of width, so the label lays the pixmap out at exactly tw points
        # wide even when the source cap held the physical render below tw*dpr
        # (a source too small for full density still shows at the intended size,
        # as crisp as its own pixels allow).
        eff_dpr = scaled.width() / float(tw) if tw > 0 else dpr
        if not (eff_dpr > 0.0):
            eff_dpr = 1.0
        scaled.setDevicePixelRatio(eff_dpr)
        self.setPixmap(scaled)
        # Fixed size and centring in LOGICAL points (tw x th) -- the same
        # footprint the pre-crisp code produced, so nothing about the banner's
        # size or position changes.
        self.setFixedSize(QSize(tw, th))
        self.move(x + (w - tw) // 2, y + (h - th) // 2)
        self.show()
        self.raise_()
