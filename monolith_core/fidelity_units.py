"""Exact unit conversions for the parity harness -- one source of truth.

Two different "point" definitions meet in this project, and conflating them
would manufacture a ~0.37% discrepancy out of nothing:

  * The canvas / document model uses POSTSCRIPT points: 72 pt == 1 inch
    (models.PAGE_W_PT == 612.0 == 8.5*72, etc.).  This is the unit every
    PlacedGlyph coordinate is expressed in.
  * TeX (and therefore zref-savepos / pdfTeX positions) uses TeX points:
    72.27 pt == 1 inch, with 65536 scaled points (sp) per TeX point.

The harness never assumes "pt == pt".  It brings the measured PDF side (TeX
scaled points) into the canvas's PostScript-point frame -- the single frame
both sides are compared in (see fidelity_parity, fidelity_math) -- so any
residual difference the harness reports is a REAL physical placement difference,
which is precisely what F3 (true-to-size) must be able to see, and never a unit
artefact.  All factors here are exact by TeX's own definitions
(1 in = 72.27 pt; 1 in = 72 bp; 1 pt = 65536 sp).
"""

SP_PER_TEX_PT = 65536.0          # scaled points per TeX point (exact)
TEX_PT_PER_IN = 72.27            # TeX points per inch (exact, TeX's definition)
PS_PT_PER_IN = 72.0             # PostScript / PDF points per inch (canvas unit)

# Exact factor to express a TeX-point length in the canvas's PostScript points
# at the SAME physical size: ps = tex * (72 / 72.27).
TEX_PT_TO_PS_PT = PS_PT_PER_IN / TEX_PT_PER_IN


def sp_to_ps_pt(sp):
    """Scaled points (a TeX-pt position) -> canvas PostScript points, at the
    SAME physical size.  This is how a measured PDF position is brought into
    the canvas's coordinate frame for an apples-to-apples comparison."""
    return float(sp) / SP_PER_TEX_PT * TEX_PT_TO_PS_PT
