"""
monolith_core.typeset — shared super/subscript geometry constants.

These are pure typesetting numbers that lived in the original Tk paint
module (rendering.py). They drive super/subscript size shrinkage, lift,
and drop, and are consumed by the math engine's geometry. Relocated
here so the core needs no GUI module. Values preserved exactly.
"""

# Superscript glyph is rendered this fraction of the original size.
# (Subscripts reuse the same shrinkage.)
SUPERSCRIPT_SIZE_FACTOR = 0.65

# BODY-TEXT (prose) super/subscript raisebox lift and drop, per level, as a
# fraction of the level's size.  These drive the TEXT-mode raisebox in
# layout.py (footnote markers, "x^2" typed in prose) -- a text-mode treatment,
# NOT the math-mode script placement below, and left unchanged here.
SUPERSCRIPT_LIFT_FACTOR = 0.50
SUBSCRIPT_DROP_FACTOR = 0.20

# --------------------------------------------------------------------------
# Real Latin Modern MATH script-PLACEMENT parameters (TeX's sigma, Appendix G
# rule 18), as design-relative fractions of the set size, taken from the lmsy10
# reference optical cut.  These drive the math engine's super/subscript seating
# (math_engine._glyph_sup_lift_pt).
#
# The live math geometry reads these from the injected math-TFM provider
# (MathScriptTfms.sigma_pt) at the SIZE-CORRECT optical cut, so the canvas
# equals pdflatex to <= 1 sp -- the script shift is NOT cut-invariant (sigma14
# is 0.362892 in lmsy10 but 0.352917 in lmsy8), so a single constant cannot be
# exact across sizes.  These module constants are the fallback used ONLY when
# that provider is absent (the pre-remeasure width approximation, or a no-TeX
# environment); they are the real sigma values at the reference cut, never a
# fitted guess.  They REPLACE the former use of the fitted 0.50 / 0.20 body-text
# factors for MATH scripts, which derived from no font metric and over-lifted
# every math superscript by 1.2-2.7 pt / over-dropped every subscript 0.4-1.0 pt.
SCRIPT_SUP1_RATIO = 0.412892     # sigma13 -- display superscript shift floor
SCRIPT_SUP2_RATIO = 0.362892     # sigma14 -- text-style superscript shift floor
SCRIPT_SUP3_RATIO = 0.288889     # sigma15 -- cramped superscript shift floor
SCRIPT_SUB1_RATIO = 0.15         # sigma16 -- subscript-only shift floor
SCRIPT_SUB2_RATIO = 0.247217     # sigma17 -- subscript floor beside a sup
SCRIPT_XHEIGHT_RATIO = 0.430555  # sigma5  -- x-height (1/4 sup, 4/5 sub clearance)
SCRIPT_SUPDROP_RATIO = 0.386108  # sigma18 -- box-nucleus exponent drop below bracket top
SCRIPT_SUBDROP_RATIO = 0.05      # sigma19 -- box-nucleus subscript drop below bracket bottom

# Baseline offset factor: the baseline of a glyph at the top of a line
# of point-size S sits at (line_top + S * BASELINE_FACTOR). This is the
# same 0.85 the FlowEngine uses to place glyphs (layout.py); the caret
# reads it from here so caret and text share one baseline, defined once.
BASELINE_FACTOR = 0.85
