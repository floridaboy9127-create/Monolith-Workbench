#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
models.py -- DATA & DOCUMENT-STATE LAYER
================================================================================

Pure-data module.  Imports nothing from Tkinter, nothing from the
compiler, nothing from any sibling UI module.  Holds:

    GEOMETRY CONSTANTS
        PAGE_W_PT, PAGE_H_PT, PAGE_MARGIN_*_PT, PRINTABLE_*_PT,
        BODY_SIZE_PT, BODY_LEADING_PT, LINE_HEIGHT_FACTOR,
        PARAGRAPH_GAP_PT, DEFAULT_HORIZONTAL_ALIGN,
        BLOCK_GAP_PT, SECTION_GAP_PT

    SCALE TOKEN MATRIX
        SCALE_POINTS_PT, DEFAULT_SCALE_IDX, LATEX_SCALE_COMMANDS,
        scale_idx_to_pt()

    BRAND PALETTE  (Monolith original; the Dark Studio palette is the
                    theme's -- see the palette block)
        MONOLITH_BG_BEIGE, MONOLITH_VIEWPORT_DK,
        MONOLITH_SHEET_WHITE, MONOLITH_ACCENT_MAROON,
        MONOLITH_BUTTON_CAMEL, MONOLITH_PAGE_BORDER_PX

    VIEWPORT CHROME CONSTANTS
        OVERLEAF_*, TAG_*, HEADER_*

    DATA CLASSES
        Glyph                -- a single editable atom + scale token
        Page                 -- one physical page with glyphs + caret
        DraftBuffer          -- observer-pattern event router
        Document             -- multi-page model + undo/redo + pen state

CONSTITUTIONAL ROLE (§1, §2)
----------------------------
This is the "M" of MVC.  Mutations occur here and only here.
the Qt view (`page_view.py`) reads this state (never writes); `commands.py`
mutates this state on behalf of UI/keystroke events.  The
DraftBuffer's observer pattern is how `page_view.py` and the
`CompilerProxy` learn that a redraw / recompile is owed.

NO TKINTER IMPORTS BELOW THIS LINE.  Adding one breaks the
layering contract.
================================================================================
"""

# Standard library only.  No Tk, no compiler.
import uuid
import math

# Valid keys for the three text-decoration families (underline / box /
# bullet).  Pure data, no Qt -- a one-way core->core dependency that lets the
# Glyph constructor clamp an unknown style to None just as it clamps an unknown
# align value, so a malformed save can never carry a style the renderer or
# exporter does not understand.
from monolith_core.text_styles import (
    UNDERLINE_KEYS as _UNDERLINE_KEYS,
    BOX_KEYS as _BOX_KEYS,
    BULLET_KEYS as _BULLET_KEYS,
    GLYPH_SHAPES,
)

from monolith_core.value_guards import finite_or, safe_choice, strict_bool, valid_text
from monolith_core.tex_key import tex_safe_key as _tex_safe_key

# RQ-M1 (Phase 2 audit): equation_numbering.iter_document_glyphs -- the same
# reading-order traversal ToggleEquationNumberCommand and the export path
# already rely on -- used by existing_eq_keys() below rather than a second
# traversal. One-way core->core dependency: equation_numbering.py imports
# nothing itself (by its own stated design, to stay a duck-typed leaf), so
# this can never cycle back.
from monolith_core import equation_numbering as _equation_numbering
from monolith_core.citation_text import CITATION_COMMANDS, CitationSpec
from monolith_core.resumable import ITEM_STRIDE, drive
# url_breaks imports only line_break and math_spacing, neither of which
# imports this module.
from monolith_core.url_breaks import url_flags as _url_flags
from monolith_core.vertical_list import (
    material_from_json as _material_from_json,
    valid_material as _valid_material)


# ============================================================================
# STAGE 2 -- POSTSCRIPT POINT GEOMETRY (DOCUMENT-INTERNAL UNITS)
# ============================================================================
#
# Every layout coordinate is a POINT (72pt = 1 inch).  Points are
# the LaTeX / PDF native unit and they don't change when the user
# zooms the view -- only the viewport_scale that maps points to
# canvas pixels changes at draw time.

# Page boundary: locked to US Letter.
PAGE_W_PT = 612.0        # 8.5 in * 72 pt/in
PAGE_H_PT = 792.0        # 11.0 in * 72 pt/in

# Standard page sizes registry.  Maps a short canonical name to a
# (width_pt, height_pt) tuple.  These are the sizes the Format-tab
# dropdown offers.  All values are in PostScript points (72 pt/in).
#
# Layout rule: page size is a DOCUMENT property, locked once any
# glyph exists in the document.  Choose it before typing; the
# dropdown enables again when the document is empty (Clear or
# delete-all).  Defaults to "letter".
#
# Letter   - 8.5 x 11.0 in (US default)
# Legal    - 8.5 x 14.0 in (US legal-pad)
# A4       - 8.27 x 11.69 in (210 x 297 mm, international default)
# A5       - 5.83 x 8.27 in (148 x 210 mm, half-A4)
# Tabloid  - 11.0 x 17.0 in (US large-format)
STANDARD_PAGE_SIZES = {
    "letter":  (612.0, 792.0),     # 8.5 x 11.0 in
    "legal":   (612.0, 1008.0),    # 8.5 x 14.0 in
    "a4":      (595.0, 842.0),     # 210 x 297 mm
    "a5":      (420.0, 595.0),     # 148 x 210 mm
    "tabloid": (792.0, 1224.0),    # 11.0 x 17.0 in
}

# Human-readable display name for each size.  Used by the Format-tab
# dropdown.  Ordering of the tuple is the dropdown's display order
# (Letter and Legal first since they're US defaults, then A4/A5/
# Tabloid).  Names match the registry's canonical keys.
PAGE_SIZE_DISPLAY = (
    ("letter",  "Letter (8.5\u00d711 in)"),
    ("legal",   "Legal (8.5\u00d714 in)"),
    ("a4",      "A4 (210\u00d7297 mm)"),
    ("a5",      "A5 (148\u00d7210 mm)"),
    ("tabloid", "Tabloid (11\u00d717 in)"),
)

DEFAULT_PAGE_SIZE = "letter"

# The page-size name of a document whose paper is not one of the presets above:
# its dimensions are the document's own (Document.page_dims_pt) -- the paper an
# imported source states exactly (a4paper is 595.2756 x 841.8898 bp, which the
# rounded "a4" preset is not).  Never a key of STANDARD_PAGE_SIZES, so no preset
# lookup can mistake it for one.
CUSTOM_PAGE_SIZE = "custom"

# ---- DOCUMENT-LEVEL PAGE BORDER ----
# Default stroke thickness of the decorative page border, in points -- the
# same hairline LaTeX uses for \rule.
PAGE_BORDER_THICKNESS_DEFAULT_PT = 0.5


def normalise_page_border(style, thickness_pt):
    """Coerce a (style, thickness_pt) pair to the document's stored form.

    Returns the 2-tuple ``(style_or_None, thickness_float)``:

      * ``style`` survives only as a non-empty ``str``; anything else -- None,
        a number, an empty string -- becomes None, i.e. "no border".  The key
        is deliberately NOT checked against the renderer's style table: that
        table lives in the Qt layer (``monolith_qt.page_borders``), and the
        core must not reach into it.  An unrecognised key degrades to no
        border at draw time, which is the tolerance the renderer already
        applies and which lets a document written by a newer build load here
        without losing the rest of its state.
      * ``thickness_pt`` is coerced to float; a value that will not convert,
        or one that is not positive, falls back to
        ``PAGE_BORDER_THICKNESS_DEFAULT_PT``.  Thickness is normalised
        independently of style, so clearing a border preserves the thickness
        the user chose for the next one.

    This is the ONE rule for the field pair, shared by every path that writes
    it inside the model -- the ``set_page_border`` mutator, an undo restore,
    and an in-place state adoption -- so those three can never drift from one
    another.  It is deliberately the SAME rule ``from_dict`` already applies
    when reading a ``.mono`` file, which is why a loaded value survives an
    undo or an adoption unchanged.

    It is NOT a clamp to the picker's ``[0.1, 6.0]`` spin-box range.  That
    range is an INPUT constraint owned by ``SetPageBorderCommand`` (it mirrors
    the ``QDoubleSpinBox`` the user types into); the renderer honours any
    positive thickness, and imposing the UI's range here would silently
    rewrite a thickness read from a file the moment it was undone or reopened.
    RSQ-04 (Phase 2 audit): the thickness guard used to be a bare
    ``float(...)`` + ``thickness <= 0.0`` comparison -- exactly the pattern
    value_guards.finite_or's own module docstring names as the recurring
    failure shape across this codebase: a comparison against NaN is always
    False (so NaN was retained), and ``float('inf') <= 0.0`` is also False
    (so +Infinity was retained too), while ``-inf <= 0.0`` IS True and was
    already correctly caught -- the asymmetry that pinpointed this as the
    same finite_or gap rather than a fresh bug. Routing through finite_or
    (already imported above, already the choke point _set_slot_sizes uses
    for the identical class of value) rejects NaN and +/-Infinity as an
    ordinary member of the same guard, not a special case, with no change
    to any already-correct accept or reject path.
    """
    thickness = finite_or(
        thickness_pt, PAGE_BORDER_THICKNESS_DEFAULT_PT,
        floor=0.0, strict_floor=True)
    if not (isinstance(style, str) and style):
        style = None
    return style, thickness


def normalise_page_border_color(color):
    """Coerce a page-border colour to the document's stored form: a canonical
    upper-case ``#RRGGBB`` string, or ``None`` for "use the renderer's default
    ink".

    The one rule for the colour field, mirroring ``normalise_page_border`` for
    the style/thickness pair: shared by the ``set_page_border`` mutator, the
    undo restore, ``from_dict`` and an in-place state adoption, so those paths
    can never drift.  ``None`` (the legacy / unset state) is preserved verbatim,
    which is what keeps a document with no chosen colour byte-for-byte unchanged
    on the canvas (the painter's historic ``#1A1A1A`` ink) and in the export (no
    colour emitted).  A 3- or 6-digit hex, with or without the leading ``#``, is
    accepted and canonicalised; anything else -- an empty string, a non-string,
    a malformed value -- becomes ``None`` rather than a fabricated colour, so a
    corrupt field can never paint a broken frame."""
    if not isinstance(color, str):
        return None
    s = color.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        return None
    try:
        int(s, 16)
    except ValueError:
        return None
    return "#" + s.upper()


# Academic side margins per the directive.
PAGE_MARGIN_L_PT = 108.0  # 1.5 in
PAGE_MARGIN_R_PT = 108.0  # 1.5 in
PAGE_MARGIN_T_PT = 72.0   # 1.0 in
PAGE_MARGIN_B_PT = 72.0   # 1.0 in

# Printable column for the DEFAULT (letter) size and the default margins.
# These values are preserved for back-compat with code that imports them
# directly.  Page-size-aware code reads the document's own rectangle
# (Document.printable_dims_pt), which takes the document's page and its four
# margins.
PRINTABLE_WIDTH_PT  = PAGE_W_PT - PAGE_MARGIN_L_PT - PAGE_MARGIN_R_PT
PRINTABLE_HEIGHT_PT = PAGE_H_PT - PAGE_MARGIN_T_PT - PAGE_MARGIN_B_PT


def page_size_pt(name):
    """
    Look up a page size by canonical name; return (w_pt, h_pt).
    Unknown name raises KeyError.  Use this to read a document's
    page dimensions:
        w_pt, h_pt = page_size_pt(doc.page_size)
    """
    return STANDARD_PAGE_SIZES[name]


# Body type + leading.  12pt body, 20pt leading -> 1.6667 factor.
BODY_SIZE_PT       = 12.0
BODY_LEADING_PT    = 20.0
LINE_HEIGHT_FACTOR = BODY_LEADING_PT / BODY_SIZE_PT   # ~1.6667

# PostScript points per TeX point: the canvas works in bp (1/72 in), TeX in
# pt (1/72.27 in).  A TeX dimension of d pt is d * BP_PER_TEX_PT bp.
BP_PER_TEX_PT = 72.0 / 72.27

# TeX \topskip of a document Monolith lays out at its own default body: on
# every page the FIRST baseline sits max(\topskip, first-line ascent) below the
# text region's top.  Monolith's export is \documentclass[11pt], whose \topskip
# is 11 TeX-pt; in the canvas's bp frame that is 11 * 72/72.27.  A document
# laid out at a class's own body (an imported LaTeX document) carries that
# class's \topskip instead (Document.typesetting.topskip_pt).
TOPSKIP_PT = 11.0 * BP_PER_TEX_PT


def line_leading_pt(size_pt, line_height_factor, body_size_pt=BODY_SIZE_PT):
    """Per-line leading (baseline-to-baseline advance) for a text line whose
    tallest glyph is ``size_pt`` PostScript points, under the per-document
    ``line_height_factor`` and body size ``body_size_pt``.

    Single source of truth for the document-wide Line-Height control, shared by
    the canvas flow (``layout.FlowEngine``) and the LaTeX export (``commands``):
    a line never sets tighter than the body leading ``body_size_pt * factor``
    and grows with the line's own tallest glyph (``size_pt * factor``) -- i.e.
    ``max(body_size_pt, size_pt) * line_height_factor``.  The factor of a
    document laid out at a LaTeX class's body is that class's
    ``\\baselineskip / body`` (Document.typesetting), so its body lines advance
    by exactly the class's ``\\baselineskip``.

    At the default factor and body this equals the F6 expression
    ``max(BODY_LEADING_PT, size_pt * LINE_HEIGHT_FACTOR)`` exactly, because
    ``BODY_LEADING_PT == BODY_SIZE_PT * LINE_HEIGHT_FACTOR``; the export therefore
    stays byte-identical at the default and tracks the user's choice elsewhere.

    The additional minimum-lineskip clearance the canvas applies when a line's own
    glyph box would otherwise collide with the previous line (Phase B.2
    ``\\lineskip`` emulation) is a render-time floor, not part of this baseline
    advance, and is not modelled here.
    """
    return (max(float(body_size_pt), float(size_pt))
            * float(line_height_factor))


# Minimum lineskip clearance multiplier: the canvas keeps at least this many
# points (scaled by the line-height factor) of clear gap between one line's
# lowest ink and the next line's highest ink, mirroring TeX's default
# ``\lineskip`` of 1 pt at body size.  layout.FlowEngine applies it as
# ``LINESKIP_MIN_FACTOR * eff_line_height_factor`` in its lineskip sweep; the
# export reads the same constant so both agree.
LINESKIP_MIN_FACTOR = 1.0


def line_advance_pt(size_pt, line_height_factor, body_size_pt=BODY_SIZE_PT):
    """Full canvas baseline-to-baseline advance for a text line whose tallest
    glyph is ``size_pt`` PostScript points, in a document whose body is
    ``body_size_pt``, including the Phase B.2 ``\\lineskip`` clearance floor
    that ``layout.FlowEngine`` applies in its lineskip sweep.

    The canvas advances by the requested line leading ``line_leading_pt`` unless
    that would set the line tighter than its own glyph box plus the minimum
    lineskip clearance, in which case it floors the advance to that box:

        max( line_leading_pt(size_pt, factor),
             text_box_pt + LINESKIP_MIN_FACTOR * factor )

    where ``text_box_pt`` is the line's ascent + descent.  ``layout.FlowEngine``
    sets a text glyph's ascent to ``0.85 * size`` and descent to ``0.15 * size``
    (their sum is exactly ``size``), so the box equals ``size_pt``.

    Because each exported line is its own ``\\par``, LaTeX's own ``\\lineskip``
    never fires between consecutive lines, so the export must emit this already-
    floored advance directly as the per-line baselineskip to match the canvas.
    At the default factor (and at every looser setting) the leading term always
    wins, so the floor never changes the emitted value there -- the export stays
    byte-identical except where the user picks a line height tight enough to
    engage the clearance (e.g. Single spacing at body size or larger).
    """
    leading_pt = line_leading_pt(size_pt, line_height_factor, body_size_pt)
    text_box_pt = float(size_pt)
    lineskip_min_pt = LINESKIP_MIN_FACTOR * float(line_height_factor)
    return max(leading_pt, text_box_pt + lineskip_min_pt)

# Paragraph gap: the \parskip analog.  EXTRA vertical space added
# across a true paragraph break (a blank line -- Enter pressed on an
# empty line), on top of the normal per-line \baselineskip advance.
# This is NOT added on every Enter; a normal line-ending Enter
# advances by line height alone (LINE_HEIGHT_FACTOR * size).  6 pt
# matches the common LaTeX `\setlength{\parskip}{6pt}` configuration
# and the value the PDF export preamble historically emitted.
#
# (Prior to the LaTeX-faithful spacing rework this was 30 pt and was
# added on EVERY Enter, conflating line spacing with paragraph
# spacing.  The two are now separate: line spacing comes from
# LINE_HEIGHT_FACTOR, paragraph spacing from this constant.)
PARAGRAPH_GAP_PT = 6.0

# LaTeX display-math BELOW-short-skip: the vertical glue TeX inserts below a
# display equation that stands alone in its own paragraph -- which is exactly how
# the canvas flows a display-math line (one math atom alone on its line, and the
# PDF export makes every line its own \par).  In that standalone configuration
# TeX always selects the SHORT display skips; \abovedisplayshortskip is \z@ (0)
# at every body size, so only the below-short skip contributes to the gap between
# stacked equations.  These values are verbatim from LaTeX's size1X.clo, keyed by
# the document BODY font size in points -- TeX sets the display skips from
# \normalsize, NOT from the equation's own size.  layout.FlowEngine adds this
# below every display-math line so consecutive equations breathe exactly as
# pdflatex renders them (measured: 6.48 pt between consecutive displays at a 12 pt
# body -- \belowdisplayshortskip 6.5 + \abovedisplayshortskip 0).
DISPLAY_BELOW_SHORTSKIP_PT = {10: 6.0, 11: 6.5, 12: 6.5}


def display_below_shortskip_pt(body_size_pt=BODY_SIZE_PT):
    """``\\belowdisplayshortskip`` in the canvas's points (bp) for a document
    whose BODY text size is ``body_size_pt`` bp -- the display glue the canvas
    adds below a standalone display-math line so stacked equations match
    pdflatex.  The table is the class files' own values, in TeX points, keyed by
    the class size in TeX points: the body is converted to TeX points to pick
    the nearest standard class size (10 / 11 / 12 pt), since LaTeX defines the
    display skips only for those (a body size between or beyond the table
    points takes the nearest entry, so a custom size still gets a sane,
    self-consistent skip), and the skip is converted back to bp -- 6.5 TeX-pt
    is the 6.48 bp measured between displays.  TeX keys these on \\normalsize,
    so the argument is the BODY size, never the equation's own size."""
    try:
        s = float(body_size_pt)
    except (TypeError, ValueError):
        s = float(BODY_SIZE_PT)
    s_tex = s / BP_PER_TEX_PT
    nearest = min(DISPLAY_BELOW_SHORTSKIP_PT, key=lambda k: abs(k - s_tex))
    return DISPLAY_BELOW_SHORTSKIP_PT[nearest] * BP_PER_TEX_PT


# Default horizontal alignment for the FlowEngine.
DEFAULT_HORIZONTAL_ALIGN = "center"   # "left" | "center" | "right" | "justify"

# Inter-block gap inside a section (between paragraphs).
BLOCK_GAP_PT = 6.0

# Inter-SECTION gap: directive specifies 100-150pt; 144pt = 2in.
SECTION_GAP_PT = 144.0


# ============================================================================
# STAGE 6 -- TEN-TIER SCALE TOKEN MATRIX (PER-CHARACTER)
# ============================================================================
#
# Every character carries its OWN scale token (integer 0..9) mapping
# to \tiny..\Huge.  Per-character scaling only -- row/line-level
# scaling is forbidden by Stage 6.
#
# Index 4 is the body baseline (\normalsize = 12pt body, 20pt leading).

SCALE_POINTS_PT = (
    5.0,   # 0  -> \tiny
    7.0,   # 1  -> \scriptsize
    8.0,   # 2  -> \footnotesize
    9.0,   # 3  -> \small
    12.0,  # 4  -> \normalsize    <-- body default
    14.0,  # 5  -> \large
    17.0,  # 6  -> \Large
    20.0,  # 7  -> \LARGE
    25.0,  # 8  -> \huge
    30.0,  # 9  -> \Huge
)

DEFAULT_SCALE_IDX = 4

# Maximum nesting depth for stacked superscripts.  Beyond level 4,
# the cumulative 0.65^n scaling drops glyphs below ~18% of normal
# size where they become unreadable on most displays.  KeystrokeRouter
# clamps the ascend gesture (Up arrow inside backtick-hold) at this
# value; Glyph's constructor enforces it as a hard ceiling.
MAX_SUPERSCRIPT_LEVEL = 4

LATEX_SCALE_COMMANDS = (
    "\\tiny", "\\scriptsize", "\\footnotesize", "\\small",
    "\\normalsize", "\\large", "\\Large", "\\LARGE",
    "\\huge", "\\Huge",
)


def scale_idx_to_pt(idx):
    """Clamp `idx` to [0,9] and return the corresponding point size."""
    if idx is None:
        return SCALE_POINTS_PT[DEFAULT_SCALE_IDX]
    i = int(idx)
    if i < 0:
        i = 0
    elif i > 9:
        i = 9
    return SCALE_POINTS_PT[i]


# ============================================================================
# MONOLITH BRAND COLOR PALETTE
# ============================================================================
#
# Application surfaces address these constants by their SEMANTIC role
# (background / viewport / sheet / accent), so a future palette change
# touches only this block.
#
# The Dark Studio palette (Constitution §9) is applied through the theme
# (monolith_core.theme): the viewport chrome and document-surface colours
# below (OVERLEAF_*, DOC_*) are read from the active theme, not from these
# constants.  These are the original brand values, kept for the readers they
# still have -- MONOLITH_PAGE_BORDER_PX is the canvas's page-edge stroke
# width (page_view).

MONOLITH_BG_BEIGE      = "#CBC8C1"   # warm-grey beige backdrop
MONOLITH_VIEWPORT_DK   = "#222222"   # dark charcoal viewport frame
MONOLITH_SHEET_WHITE   = "#FFFFFF"   # WYSIWYG page sheet
MONOLITH_ACCENT_MAROON = "#800020"   # deep maroon brand accent
MONOLITH_BUTTON_CAMEL  = "#C1AE8B"   # sliding-toolbar button face
MONOLITH_PAGE_BORDER_PX = 2          # maroon page-edge stroke width


# ============================================================================
# DARK STUDIO PALETTE  (directive §9 "Claude-Style Dark Studio")
# ============================================================================
#
# The new aesthetic the second directive requires:
#   - Background: deep dark charcoal (Claude prompt-interface bg)
#   - Canvas (the paper): light charcoal, with subtle shadow-border
#   - Type on canvas: crisp white
#   - Ribbon bar: charcoal-gray, white labels, no branding
#   - Sidebar tab: black with white border, midnight blue arrow
#   - Sidebar expanded: midnight blue panel, black buttons with
#                       midnight blue lettering
#
# These constants are NEW; the legacy MONOLITH_* palette above is
# preserved for back-compat during the transition.  The new
# Monolith.py Coordinator (module 5b) wires the Dark Studio
# constants into the renderer + ribbon.

# --- THEMED: these constants now read their colour from the active Theme ---
# (monolith_core.theme). The Charcoal theme holds the exact values this block
# shipped with, so this routing changes nothing on screen; it only moves the
# source of truth into one table. The original per-constant Charcoal value is
# shown in the trailing comment for reference. Every existing use site keeps
# importing the same constant name and is unaffected.
from monolith_core.theme import active_theme as _active_theme
_THEME = _active_theme()

STUDIO_BG_CHARCOAL_DEEP   = _THEME.bg_deep        # #1A1A1C  app background (deepest)
STUDIO_RIBBON_BG          = _THEME.ribbon_bg      # #2A2A2D  ribbon bar (charcoal-gray)
STUDIO_RIBBON_FG          = _THEME.ribbon_fg      # #E8E8EA  ribbon labels (near-white)
STUDIO_RIBBON_HOVER       = _THEME.ribbon_hover   # #3A3A3F  ribbon hover state
STUDIO_RIBBON_ACTIVE      = _THEME.ribbon_active  # #42424A  ribbon active-tab state
STUDIO_CANVAS_LIGHT_CHAR  = _THEME.canvas         # #3F3F45  the "paper" -- light charcoal
STUDIO_CANVAS_SHADOW      = _THEME.shadow         # #0E0E10  paper-edge shadow against bg
STUDIO_TYPE_WHITE         = _THEME.ink            # #F4F4F6  crisp white type on canvas
STUDIO_CARET_WHITE        = _THEME.caret          # #F4F4F6  caret (default mode)
STUDIO_SELECTION_BG       = _THEME.selection      # #3D5A80  blue-ish behind selected text
# --- Dark Studio standardisation (directive: charcoal/shadow/white) ---
# The tokens below historically named midnight-blue / white-border
# accents.  Per the standardisation directive, every UI surface must
# be charcoal/white with shadow borders -- NO midnight blue, NO white
# borders.  Values are repointed; names retained so every existing
# use site cascades automatically without touching widget code.
STUDIO_CARET_MIDNIGHT     = _THEME.caret          # #F4F4F6  (was midnight blue) now white
STUDIO_SIDEBAR_TAB_BG     = _THEME.sidebar_black  # #0A0A0C  black sidebar tab
STUDIO_SIDEBAR_TAB_BORDER = _THEME.shadow         # #0E0E10  (was white) now shadow-charcoal
STUDIO_SIDEBAR_ARROW      = _THEME.sidebar_fg     # #E8E8EA  (was midnight blue) now white
STUDIO_SIDEBAR_ARROW_HOT  = _THEME.sidebar_hot    # #F4F4F6  arrow hover (white -> crisp white)
STUDIO_SIDEBAR_BG         = _THEME.sidebar_bg     # #2A2A2D  (was midnight blue panel) charcoal
STUDIO_SIDEBAR_BUTTON_BG  = _THEME.sidebar_black  # #0A0A0C  black buttons inside sidebar
STUDIO_SIDEBAR_BUTTON_FG  = _THEME.sidebar_fg     # #E8E8EA  (was midnight blue) white lettering
STUDIO_SIDEBAR_BUTTON_HOT = _THEME.sidebar_hot    # #F4F4F6  button hover (crisp white)
# Chrome details added in Phase 2 (proper roles, not borrowed from existing ones).
# STUDIO_FAINT unifies the former stray #3A3A3D used for subtle borders / dim
# labels onto the canonical mid-charcoal (Option A: the change is imperceptible).
STUDIO_FAINT              = _THEME.faint          # #3A3A3F  subtle borders / dim labels
STUDIO_FIELD_BG           = _THEME.field_bg       # #1F1F22  text-input field background
# Accent: the one colour the named themes vary. In Charcoal it is the splash
# blue (#78AAFF). Used to mark active/interactive chrome (e.g. the active ribbon
# tab). Routing chrome to this is what gives the app its subtle-accent look and
# is what a theme switch recolours.
STUDIO_ACCENT             = _THEME.accent          # #78AAFF  active-tab marker, interactive accents


# ============================================================================
# VIEWPORT CHROME -- THE CANVAS'S "PAPER ON A DESK" APPEARANCE
# ============================================================================
#
# These constants describe how the page rectangle is positioned
# INSIDE the canvas viewport.  Pure CANVAS-PIXEL units -- they
# describe viewport chrome, not document layout.  Layout math
# remains in points and is unaffected.
#
# The OVERLEAF_* names are retained for stability of the chrome-
# drawing call sites.  The colour VALUES route through the brand
# palette above.

# Dark Studio aesthetic (directive §9 / Phase 2 amendment):
#   - Page paper rendered in light charcoal (#2D2D2D), not white.
#   - Sheet outline is the palette's deepest-black tone -- an
#     "etched" sunken border that contrasts undeniably against the
#     charcoal page surface and matches the deep-shadow look of
#     the drop-shadow rectangle.  (Was near-white STUDIO_RIBBON_FG;
#     user feedback called the white border distracting.  Reused
#     STUDIO_SIDEBAR_TAB_BG rather than introducing a fresh #000
#     so the outline shares the palette's established "deepest
#     black" tone with sidebar tabs and button surfaces.)
#   - Shadow stays deepest-charcoal; lifts the sheet off the bg.
OVERLEAF_FRAME_BG        = _THEME.bg_deep        # #1A1A1C  was MONOLITH_VIEWPORT_DK
OVERLEAF_PAGE_BG         = _THEME.page_bg        # #2D2D2D  was SHEET_WHITE
OVERLEAF_PAGE_OUTLINE    = _THEME.sidebar_black  # #0A0A0C  was STUDIO_RIBBON_FG (near-white)
OVERLEAF_PAGE_SHADOW     = _THEME.shadow         # #0E0E10  was "#3F3F3F"
OVERLEAF_PAGE_SHADOW_DX  = 2
OVERLEAF_PAGE_SHADOW_DY  = 3
OVERLEAF_TOP_PADDING_PX  = 24
OVERLEAF_SIDE_PADDING_PX = 24
OVERLEAF_PAGE_GAP_PX     = 24


# ============================================================================
# DOCUMENT-SURFACE COLOURS -- CANVAS MODE (studio | paper)   [Phase 5]
# ============================================================================
#
# The page sheet, the type on it, the caret, and the selection fill are the ONLY
# colours the white-canvas mode changes.  They are resolved here from the active
# theme AND the active canvas mode (monolith_core.theme.active_document_colors).
#
# In 'studio' mode these equal the existing studio tokens byte-for-byte --
# OVERLEAF_PAGE_BG / STUDIO_TYPE_WHITE / STUDIO_CARET_WHITE / STUDIO_SELECTION_BG
# -- so nothing changes on screen.  In 'paper' mode they flip to a white sheet
# with near-black type, a black caret, and a light accent selection.
#
# Chrome tokens are deliberately NOT routed through here: panels and dialogs
# keep their near-white text regardless of canvas mode.  page_view.py sources
# these four (and only these four) document colours from the DOC_* names; the
# PDF export path reads none of them, so export is identical in both modes.
from monolith_core.theme import active_document_colors as _active_doc_colors
_DOC = _active_doc_colors()
DOC_PAGE_BG   = _DOC.page_bg     # studio #2D2D2D -> paper #FFFFFF
DOC_TYPE      = _DOC.ink         # studio #F4F4F6 -> paper near-black
DOC_CARET     = _DOC.caret       # studio #F4F4F6 -> paper black
DOC_SELECTION = _DOC.selection   # studio theme.selection -> paper light accent


def refresh_runtime_colors():
    """Re-resolve every themed module-level colour constant from the CURRENT
    active theme and canvas mode, in place.

    This is the single update point for live theme switching (Phase 8). Callers
    switch the active theme/canvas via monolith_core.theme first, then call this;
    afterwards every STUDIO_*/OVERLEAF_*/DOC_* name in this module holds the new
    value. The mapping below is the same role->constant mapping the module binds
    at import; a refresh with the theme/canvas UNCHANGED is therefore a no-op
    (verified by test), so this never drifts from the import-time values.

    It does NOT push colours into widgets -- the Qt layer (monolith_qt) rebinds
    its own captured names from this module and re-applies styles. Pure data, no
    Qt, no side effects beyond reassigning these module globals."""
    global STUDIO_BG_CHARCOAL_DEEP, STUDIO_RIBBON_BG, STUDIO_RIBBON_FG
    global STUDIO_RIBBON_HOVER, STUDIO_RIBBON_ACTIVE, STUDIO_CANVAS_LIGHT_CHAR
    global STUDIO_CANVAS_SHADOW, STUDIO_TYPE_WHITE, STUDIO_CARET_WHITE
    global STUDIO_SELECTION_BG, STUDIO_CARET_MIDNIGHT, STUDIO_SIDEBAR_TAB_BG
    global STUDIO_SIDEBAR_TAB_BORDER, STUDIO_SIDEBAR_ARROW, STUDIO_SIDEBAR_ARROW_HOT
    global STUDIO_SIDEBAR_BG, STUDIO_SIDEBAR_BUTTON_BG, STUDIO_SIDEBAR_BUTTON_FG
    global STUDIO_SIDEBAR_BUTTON_HOT, STUDIO_FAINT, STUDIO_FIELD_BG, STUDIO_ACCENT
    global OVERLEAF_FRAME_BG, OVERLEAF_PAGE_BG, OVERLEAF_PAGE_OUTLINE
    global OVERLEAF_PAGE_SHADOW
    global DOC_PAGE_BG, DOC_TYPE, DOC_CARET, DOC_SELECTION

    th = _active_theme()
    doc = _active_doc_colors()

    STUDIO_BG_CHARCOAL_DEEP   = th.bg_deep
    STUDIO_RIBBON_BG          = th.ribbon_bg
    STUDIO_RIBBON_FG          = th.ribbon_fg
    STUDIO_RIBBON_HOVER       = th.ribbon_hover
    STUDIO_RIBBON_ACTIVE      = th.ribbon_active
    STUDIO_CANVAS_LIGHT_CHAR  = th.canvas
    STUDIO_CANVAS_SHADOW      = th.shadow
    STUDIO_TYPE_WHITE         = th.ink
    STUDIO_CARET_WHITE        = th.caret
    STUDIO_SELECTION_BG       = th.selection
    STUDIO_CARET_MIDNIGHT     = th.caret
    STUDIO_SIDEBAR_TAB_BG     = th.sidebar_black
    STUDIO_SIDEBAR_TAB_BORDER = th.shadow
    STUDIO_SIDEBAR_ARROW      = th.sidebar_fg
    STUDIO_SIDEBAR_ARROW_HOT  = th.sidebar_hot
    STUDIO_SIDEBAR_BG         = th.sidebar_bg
    STUDIO_SIDEBAR_BUTTON_BG  = th.sidebar_black
    STUDIO_SIDEBAR_BUTTON_FG  = th.sidebar_fg
    STUDIO_SIDEBAR_BUTTON_HOT = th.sidebar_hot
    STUDIO_FAINT              = th.faint
    STUDIO_FIELD_BG           = th.field_bg
    STUDIO_ACCENT             = th.accent

    OVERLEAF_FRAME_BG     = th.bg_deep
    OVERLEAF_PAGE_BG      = th.page_bg
    OVERLEAF_PAGE_OUTLINE = th.sidebar_black
    OVERLEAF_PAGE_SHADOW  = th.shadow

    DOC_PAGE_BG   = doc.page_bg
    DOC_TYPE      = doc.ink
    DOC_CARET     = doc.caret
    DOC_SELECTION = doc.selection


# ============================================================================
# IN-PARAGRAPH LINE BREAKS AND TYPE SHAPES
# ============================================================================
#
# A hard newline ("\n") ends a PARAGRAPH.  These characters end a LINE
# inside one: the text after any continues the same paragraph (its
# alignment, its list indent, no first-line indent), exactly as TeX's text
# after \break continues the paragraph the break stands in.
#
#   LINE_BREAK_CHAR (U+2028 LINE SEPARATOR) -- LaTeX's \\: in a justified
#       paragraph \@gnewline (\unskip\nobreak\hfil\break), the line ending
#       ragged, its interword glue at natural width; in one set ragged or
#       centred, \@centercr (\unskip\par), the line ending as the
#       paragraph's last line does.
#   NEWLINE_BREAK_CHAR (U+0085 NEXT LINE) -- LaTeX's \newline: \@gnewline
#       whatever the paragraph's alignment (\centering and its kin let \\,
#       not \newline, be \@centercr).
#   STRETCHED_LINE_BREAK_CHAR (U+000B LINE TABULATION, the character Word
#       stores a manual line break as) -- LaTeX's \linebreak
#       (\unskip\penalty-10000): the line is set with the paragraph's glue, so
#       a justified paragraph stretches it to the column.
LINE_BREAK_CHAR = "\u2028"
NEWLINE_BREAK_CHAR = "\u0085"
STRETCHED_LINE_BREAK_CHAR = "\u000b"
LINE_BREAK_CHARS = frozenset((LINE_BREAK_CHAR, NEWLINE_BREAK_CHAR,
                              STRETCHED_LINE_BREAK_CHAR))

# The type shapes a glyph may carry besides upright (None) are
# text_styles.GLYPH_SHAPES, imported above beside the decoration keys.

# LaTeX's list depths (\leftmargini ... \leftmarginvi): the depths a
# glyph's ``list_depth`` may name.
LIST_DEPTHS = 6
# How an item's label is set (Glyph.list_label): "box" -- right-aligned in a
# box ending \labelsep before the item's text (itemize, enumerate); "term"
# -- from the text of the depth before, the text \labelsep after it
# (description).
LIST_LABELS = ("box", "term")
# The list levels whose right margin is their left margin (LaTeX's quote
# and quotation: \list{}{\rightmargin\leftmargin}), as a glyph's
# ``list_right`` names them: bit ``d - 1`` for the level at depth ``d``.
LIST_RIGHT_LEVELS = (1 << LIST_DEPTHS) - 1
# The list levels whose left margin is their depth's and 1.5em more, their
# lines' first set that much back out (LaTeX's verse: \advance\leftmargin
# 1.5em, \itemindent and \listparindent -1.5em), as a glyph's
# ``list_hang`` names them: bit ``d - 1`` for the level at depth ``d``
# (Typesetting.verse_margin_pt the 1.5em).
LIST_HANG_LEVELS = (1 << LIST_DEPTHS) - 1


def typed_list_place(before, after):
    """The list structure a glyph typed between ``before`` and ``after`` (the
    glyphs either side of it in its paragraph, or None at the paragraph's
    start / end) takes: ``(list_depth, list_label, list_right,
    list_hang)``.  A list item's depth -- and the levels of it whose right
    margin is their left, and those of a verse's hang -- are its
    paragraph's (the flow reads them from the paragraph's first glyph), so
    the glyph takes those of the glyph after it, else of the glyph before
    it.  It joins the item's label when it is typed inside the
    label or before it -- the glyph after it is a label glyph and the glyph
    before it one too, or the paragraph's start -- so editing the label
    edits the label; typed after the label it is the item's text."""
    near = after if after is not None else before
    depth = getattr(near, "list_depth", None) if near is not None else None
    right = getattr(near, "list_right", 0) if near is not None else 0
    hang = getattr(near, "list_hang", 0) if near is not None else 0
    label = None
    if (after is not None
            and getattr(after, "list_label", None) is not None
            and (before is None
                 or getattr(before, "list_label", None) is not None)):
        label = after.list_label
    if depth is None:
        label = None
        right = 0
        hang = 0
    return depth, label, right, hang


# Tk canvas tags so rendering.py can layer chrome below content
# and glyphs above chrome.  Defined here as pure strings (no Tk
# coupling) so commands.py can reference them too if needed.
TAG_PAGE_CHROME   = "page_chrome"
TAG_GLYPH         = "doc_glyph"
TAG_CARET         = "doc_caret"


# ============================================================================
# DOCUMENT MODEL -- Glyph + Page
# ============================================================================
#
# A document is a list of Page objects; each Page owns a list of
# Glyph records.  Layout (x_pt, y_pt) is NOT stored per glyph --
# it's recomputed by the FlowEngine during render so insertions
# and deletions can't cause stale-position bugs.

class Glyph:
    """
    A single editable atom in the document.

    Each glyph carries its OWN scale token (0..9).  The point-size
    used for layout + rendering is DERIVED from the token via
    SCALE_POINTS_PT, so:
      - the data model only ever stores the token
      - changing the global scale table in one place updates every
        glyph that uses that index
      - the LaTeX exporter emits the matching \\<size> command
        per character/run

    The size_pt @property is read-only; callers MUST go through
    scale_idx as the single source of truth.
    """
    __slots__ = ("char", "scale_idx", "bold", "superscript_level",
                 "subscript_level",
                 "family", "layout_mode",
                 "color", "align", "size_pt_override",
                 "underline", "box", "bullet", "bullet_size", "math",
                 "shape", "indent", "list_depth", "list_label",
                 "math_display", "list_right", "list_hang",
                 "italic_correction", "url", "vertical")

    # FULL BLOCK (U+2588): the same single-non-text-token sentinel every
    # atom container in this file already uses (MathContainer,
    # FigureContainer, TableContainer, LatexBlockContainer,
    # TextBoxContainer, UnknownAtomGlyph). QA-H1 (2026-09-06 audit): a
    # non-str or a lone UTF-16 surrogate reaching this constructor directly
    # (bypassing Document.insert_char's valid_text() filtering -- e.g. via
    # insert_glyph/splice_glyph, which only isinstance-check their Glyph
    # argument) was stored verbatim and only failed much later, at the
    # strict JSON writer. Falling back to this sentinel keeps the glyph
    # occupying its one caret position instead of failing construction or
    # silently becoming zero-width, exactly like every other atom
    # container's own fallback char.
    INVALID_CHAR_SENTINEL_CHAR = "\u2588"

    def __init__(self, char, scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 is_superscript=False, family=None,
                 superscript_level=None, subscript_level=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 math=False, shape=None, indent=None, list_depth=None,
                 list_label=None, math_display=False, list_right=0,
                 italic_correction=None, url=0, vertical=None,
                 list_hang=0):
        self.char = valid_text(char, Glyph.INVALID_CHAR_SENTINEL_CHAR)
        # Clamp to [0,9] at construction so the slot can never carry
        # an out-of-range token.
        # Finding O-07 (2026-09-05 audit): a malformed or hand-edited save
        # can carry a non-numeric "scale_idx" (null, a list, a dict, a
        # non-numeric string) -- int() raised TypeError/ValueError straight
        # through the constructor, failing the WHOLE document load over one
        # glyph's size token. Falls back to DEFAULT_SCALE_IDX, the same
        # value an ABSENT field already defaults to (glyph_from_dict's own
        # d.get("scale_idx", DEFAULT_SCALE_IDX)), so a garbled explicit
        # value degrades to exactly what a missing one already did.
        try:
            i = int(scale_idx)
        except (TypeError, ValueError):
            i = DEFAULT_SCALE_IDX
        if i < 0:
            i = 0
        elif i > 9:
            i = 9
        self.scale_idx = i
        # C19-M-02 (2026-09-19 audit) fix: a malformed or hand-edited save can
        # carry a non-boolean "bold" (most commonly the STRING "false", which
        # a naive bool(bold) accepts as truthy). strict_bool accepts an
        # already-real bool unchanged -- every live caller in this codebase
        # already passes one -- and falls back to the documented default
        # (False) for anything else, exactly mirroring scale_idx's own
        # malformed-value-degrades-to-default discipline immediately above.
        self.bold = strict_bool(bold, False)
        # Inline-math pen flag (WP-MM).  False = ordinary text glyph (the
        # default, so every existing glyph and every construction site that
        # omits it is unchanged); True = this glyph was typed while Math mode
        # was armed and should be laid out, painted, and exported as true
        # Latin Modern Math.  Stamped at insertion exactly like `bold`; a
        # dormant flag until the render/export paths consume it.
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as bold
        # above, same reasoning.
        self.math = strict_bool(math, False)
        # Whether this formula glyph is set in DISPLAY style (a display
        # formula's: ``\[ .. \]``, ``equation``), where TeX raises a
        # superscript on the formula's own nuclei by sup1 rather than text
        # style's sup2 (tex.web 758).  False for every other glyph -- a text
        # glyph, an inline formula's -- and for any non-boolean value.
        self.math_display = self.math and strict_bool(math_display, False)
        # Whether LaTeX sets an italic correction (\/) after this glyph,
        # as the source it was imported from says (italic_correction: an
        # importer reading its source's text font commands, declarations
        # and \/ knows): True, one; False, none; None -- the glyph's own
        # text, typed or read from a source that does not say -- the rule
        # the faces read (italic_correction.corrected).  Any other value is
        # None.
        self.italic_correction = (italic_correction
                                  if italic_correction is True
                                  or italic_correction is False else None)
        # Whether this glyph is a character of a URL url.sty sets -- its
        # \url's, \path's, hyperref's \url's or \nolinkurl's -- as the
        # source it was imported from says: url_breaks' flags (URL_TEXT and
        # the rest), 0 for every other glyph, and for any value that is not
        # such flags.
        self.url = _url_flags(url)
        # The vertical material TeX sets here, as the source it was imported
        # from states it (vertical_list.VerticalMaterial): on a hard break
        # or a page break, its items are the list between the paragraph it
        # ends and the one it begins (its \parskip among them); on any other
        # glyph, \vadjust material below the line that holds it.  The first
        # glyph of a paragraph that holds_paragraph_settings holds that
        # paragraph's overrides (vertical_list.paragraph_settings).  None --
        # the glyph's own text, typed or read from a source that does not
        # state it -- and any other value: the document's own spacing.
        self.vertical = _valid_material(vertical)
        # Superscript level (Phase 3): 0 = baseline, 1 = first
        # exponent, 2 = exponent-of-exponent, etc.  Hard cap at
        # MAX_SUPERSCRIPT_LEVEL.  Back-compat: the legacy
        # `is_superscript` kwarg seeds level 1 when True.  Explicit
        # `superscript_level` always wins over the boolean.
        # Finding O-07 (2026-09-05 audit): a malformed "superscript_level"
        # (a list, a dict, a non-numeric string) raised TypeError/ValueError
        # straight through the constructor. A garbled explicit value is
        # treated exactly like an ABSENT one -- falling through to the
        # legacy is_superscript boolean, then to 0 -- rather than failing
        # the whole load; this preserves the documented precedence (explicit
        # superscript_level wins over the boolean) for every value that is
        # actually usable, and only degrades what could not be interpreted.
        level = None
        if superscript_level is not None:
            try:
                level = int(superscript_level)
            except (TypeError, ValueError):
                level = None
        if level is None:
            level = 1 if is_superscript else 0
        if level < 0:
            level = 0
        elif level > MAX_SUPERSCRIPT_LEVEL:
            level = MAX_SUPERSCRIPT_LEVEL
        self.superscript_level = level
        # Subscript level (Phase 1 of the roadmap): mirror of
        # superscript_level for glyphs that sit BELOW the baseline.
        # 0 = baseline (not a subscript), 1 = first subscript, 2 =
        # subscript-of-subscript, etc.  Same hard cap as superscript.
        #
        # Mutual exclusion is enforced at the INPUT LAYER (the
        # keystroke router stamps one or the other, never both).
        # If both are non-zero on a glyph (e.g. via direct
        # construction or a malformed save file), the renderer
        # prefers superscript_level as the "primary" axis.  This
        # is a defensive fallback, not a supported state.
        # Finding O-07 (2026-09-05 audit), extended for consistency: the
        # identical int() conversion, on the identical field shape, as
        # scale_idx and superscript_level immediately above -- not itself
        # one of the audit's named counts, but the same vulnerability and
        # the same fix, left unpatched here would be an unpatched twin of
        # the two just closed.
        if subscript_level is not None:
            try:
                sub = int(subscript_level)
            except (TypeError, ValueError):
                sub = 0
        else:
            sub = 0
        if sub < 0:
            sub = 0
        elif sub > MAX_SUPERSCRIPT_LEVEL:
            sub = MAX_SUPERSCRIPT_LEVEL
        self.subscript_level = sub
        # Font family override.  None means "use the default serif
        # face".  When non-None, the renderer looks up a FontMetrics
        # instance for that specific family.  Per-keystroke: stamped
        # at insertion time, never mutated thereafter.
        self.family = family
        # layout_mode: which page-layout regime this glyph belongs to.
        #   "margin" -- standard.  Glyph lives inside the printable
        #               rectangle (PAGE_MARGIN_L..PAGE_W-PAGE_MARGIN_R
        #               horizontally, etc).  Cursor sits in the
        #               centered column.  This is the default and
        #               matches every document written before this
        #               field existed (back-compat in from_dict).
        #   "edge"   -- free-range.  Glyph can flow edge-to-edge
        #               across the full page width; cursor sits at
        #               the left page edge.  Used for layout work,
        #               ToC placement, section header positioning.
        #
        # Per-glyph storage is chosen deliberately:
        # the user must be able to toggle this at any caret position
        # WITHOUT reflowing or mutating existing content.  Each glyph
        # carries the mode it was stamped with at insertion time and
        # keeps it forever after.  Line-level mode is determined by
        # the FIRST glyph of the line; this is the FlowEngine's
        # convention (first glyph of the line wins).
        #
        # Memory cost: an extra string slot per glyph.  Negligible
        # for a document <= 50K glyphs.
        if layout_mode not in ("margin", "edge"):
            layout_mode = "margin"
        self.layout_mode = layout_mode
        # Pen color stamped at insertion time.  None = "use the
        # renderer's default white" (the legacy behaviour, matches
        # every glyph written before this field existed -- back-
        # compat in from_dict).  Otherwise a color
        # spec (e.g. "#FFFFFF", "#FF0000", or a named color).
        # Per-glyph storage: each glyph carries the color it was
        # stamped with and keeps it forever.  Setting pen color
        # does not retroactively recolor existing glyphs.  Math
        # container glyphs propagate their color through their
        # wrapped structure's draw() via the fill= parameter.
        self.color = color
        # Per-line horizontal alignment OVERRIDE (Ctrl+E feature).
        #   None      -- follow the default rule: the line uses the
        #                document-level DEFAULT_HORIZONTAL_ALIGN.
        #   "left" /
        #   "center" /
        #   "right"   -- explicit override.  The FlowEngine uses the
        #                FIRST glyph of a line to decide the line's
        #                alignment, so stamping this on every glyph of
        #                a line (as ToggleLineAlignCommand does) makes
        #                the whole line adopt the override.
        #
        # Carry-forward: the document's pen_align is stamped onto each
        # newly-typed glyph, so once the user toggles alignment it
        # persists across Enter until toggled again -- exactly like
        # bold / size / family pen state.
        #
        # Per-glyph storage (consistent with the rest of the pen
        # state) and serialised only when non-None (keeps .mono clean
        # and older files load with align=None == legacy behaviour).
        if align is not None and align not in ("left", "center", "right",
                                               "justify"):
            align = None   # silently drop unknown values
        self.align = align
        # Continuous per-atom point-size OVERRIDE.  None (the default) means
        # "no override -- derive the size from scale_idx via SCALE_POINTS_PT",
        # which is byte-for-byte the legacy behaviour every glyph written
        # before this field existed relies on.  When set to a POSITIVE float
        # it is the atom's ACTUAL body point size, replacing the nine discrete
        # scale steps with a smooth continuous size -- the model foundation for
        # direct-manipulation (Mathcha-style) atom resizing.  scale_idx remains
        # stored as the base token (so a later "reset to a named size" still
        # works and export/super-subscript math have a token to fall back on);
        # the override simply takes precedence in the size_pt property while
        # set.  Validated here so a malformed save (non-numeric, non-finite,
        # or <= 0) can never poison layout: anything invalid clears the
        # override (None).  Finding I-06 (2026-09-04 audit): the former
        # `_ov > 0.0` comparison rejected NaN only by accident and let
        # +Infinity straight through; finite_or's explicit math.isfinite
        # check closes both, with the None-input and non-numeric-input
        # cases handled identically to before via its own float()/except.
        self.size_pt_override = finite_or(
            size_pt_override, None, floor=0.0, strict_floor=True)
        # Per-run UNDERLINE style key (e.g. "single", "wavy").  None = no
        # underline.  An unknown key is silently dropped to None -- the same
        # defensive clamp as align -- so a malformed save or a future style can
        # never carry a key the painter / exporter does not understand.  The
        # decoration is purely visual: it changes neither the glyph's advance
        # nor its box, so layout is byte-for-byte unaffected.
        # Finding O-07 (2026-09-05 audit): _UNDERLINE_KEYS is a frozenset,
        # so `underline in _UNDERLINE_KEYS` requires `underline` to be
        # HASHABLE -- a list or dict from a malformed save raised TypeError
        # computing that hash, rather than simply failing to match the way
        # an unrecognised STRING key already correctly falls back to None.
        # safe_choice guards exactly that hash, with no other change in
        # behavior for every value that was already handled correctly.
        self.underline = safe_choice(underline, _UNDERLINE_KEYS)
        # Per-run BOX style key (a highlight fill or a frame, e.g. "hl-yellow",
        # "frame-thin").  None = no box.  Same clamp / layout-neutrality as
        # underline.
        self.box = safe_choice(box, _BOX_KEYS)
        # Per-LINE BULLET style key (e.g. "disc", "arrow").  Read from the
        # line's FIRST glyph (the same "first glyph wins" convention align
        # uses), so stamping it on every glyph of a line marks the whole line.
        # None = no bullet.  Same clamp; the marker hangs in the left gutter so
        # the text column is unshifted -- layout-neutral.
        self.bullet = safe_choice(bullet, _BULLET_KEYS)
        # Per-LINE BULLET marker SIZE override, in points.  None = the marker
        # follows the glyph's own size_pt (the legacy, coupled behaviour and
        # the universal default, so an unchanged line serialises and exports
        # byte-for-byte).  A set value decouples the marker: a 20 pt line can
        # carry a 12 pt marker.  Validated exactly like size_pt_override --
        # anything non-numeric or <= 0 clears to None -- so a malformed save
        # can never poison the reserve, the paint, or the export.  Read from
        # the line's FIRST glyph, the same "first glyph wins" rule the style
        # uses, so the two travel together.  Finding I-06 (2026-09-04
        # audit): same Infinity gap and same finite_or fix as
        # size_pt_override immediately above.
        self.bullet_size = finite_or(
            bullet_size, None, floor=0.0, strict_floor=True)
        # Type SHAPE: None is upright (every glyph written before this field
        # existed); "italic" / "slanted" / "smallcaps" set the glyph from the
        # Latin Modern italic, slanted or caps cut, measured by that cut's TFM
        # and exported as \itshape / \slshape / \scshape.  Stamped at insertion
        # from the pen, exactly like bold; an unknown value is dropped to None
        # (safe_choice), the same clamp the decoration keys get.
        self.shape = safe_choice(shape, GLYPH_SHAPES)
        # Paragraph first-line INDENT mark, read from a paragraph's FIRST glyph
        # (the "first glyph wins" convention align and bullet use).  None
        # follows the document's rule (Document.typesetting.paragraph_indent_pt:
        # a justified paragraph, not a list item's, not a display or the
        # paragraph after one); True sets the paragraph with its indent, as
        # LaTeX's \indent does (an imported paragraph its source indents);
        # False without it, as \noindent does; a number (points) with an
        # indent box of that width (a list's \listparindent: quotation's).
        # Any other value is None.
        self.indent = _indent_mark(indent)
        # LIST geometry, read from a line's FIRST glyph (the "first glyph
        # wins" convention): ``list_depth`` is the depth (1 .. LIST_DEPTHS)
        # of the LaTeX-set list whose item's paragraph the glyph is in --
        # the line is set Typesetting.list_indent_pt(depth) in from the
        # column -- or None outside such a list; ``list_label`` marks a
        # glyph of an item's label, which opens the item's first line:
        # "box" right-aligned in a box ending \labelsep before the item's
        # text (itemize, enumerate), "term" set from the text of the depth
        # before with the text \labelsep after it (description); None for
        # every other glyph.  Any other value is None.
        self.list_depth = (list_depth if type(list_depth) is int
                           and 1 <= list_depth <= LIST_DEPTHS else None)
        self.list_label = (list_label if list_label in LIST_LABELS
                           else None)
        # ``list_right`` names the levels of that list, to its depth, whose
        # right margin is their left margin (LIST_RIGHT_LEVELS: bit d - 1
        # for depth d) -- a quote's or a quotation's, \rightmargin
        # \leftmargin -- the line ending that far in from the column's
        # right; 0 for none, and outside a list.  Any other value is 0.
        if (type(list_right) is int and 0 <= list_right <= LIST_RIGHT_LEVELS
                and self.list_depth is not None):
            self.list_right = list_right & ((1 << self.list_depth) - 1)
        else:
            self.list_right = 0
        # ``list_hang`` names the levels of that list, to its depth, whose
        # left margin is 1.5em more than their depth's, the first line of
        # each paragraph set back out by it (LIST_HANG_LEVELS: a verse's);
        # 0 for none, and outside a list.  Any other value is 0.
        if (type(list_hang) is int and 0 <= list_hang <= LIST_HANG_LEVELS
                and self.list_depth is not None):
            self.list_hang = list_hang & ((1 << self.list_depth) - 1)
        else:
            self.list_hang = 0

    def is_line_break(self):
        """Whether this glyph is an in-paragraph line break
        (LINE_BREAK_CHARS): the line ends here and the paragraph goes on."""
        return self.char in LINE_BREAK_CHARS

    def bullet_marker_size_pt(self):
        """The point size this glyph's bullet marker is drawn / reserved /
        exported at: the per-line ``bullet_size`` override when set, otherwise
        the glyph's own ``size_pt`` (coupled to the text, the default).  One
        rule so the FlowEngine reserve, the canvas contour, and the exported
        ``\\fontsize`` all size the marker identically."""
        bs = self.bullet_size
        if bs is not None:
            return float(bs)
        return self.size_pt

    @property
    def is_superscript(self):
        """Back-compat read accessor.  True iff this glyph is at any
        superscript level >= 1.  Existing call sites that only care
        whether the glyph is raised (vs baseline) continue to work
        unchanged."""
        return self.superscript_level > 0

    @property
    def size_pt(self):
        """Body point size for layout/rendering/export.

        Returns the continuous per-atom override when one is set, otherwise
        the discrete size derived from scale_idx via SCALE_POINTS_PT.  With no
        override (the universal default) this is byte-for-byte the legacy
        value, so every existing reader -- the FlowEngine, the renderer, and
        the LaTeX exporter (which emits \\fontsize from size_pt) -- is
        unchanged.  Still read-only: the override is set at construction (the
        atom is REPLACED with a clone carrying it, never mutated), keeping
        size_pt a derived value with no setter, exactly as before."""
        ov = self.size_pt_override
        if ov is not None:
            return float(ov)
        return SCALE_POINTS_PT[self.scale_idx]

    def is_newline(self):
        return self.char == "\n"

    def is_page_break(self):
        """ASCII form-feed (\\f, 0x0C) marks a manual page break.  The
        flow engine ends its line like a newline and ends the page after
        it (layout._page_break_cut: the glyph after it begins the next
        page, so the paginator cuts the page there), and the PDF export
        emits \\clearpage for it."""
        return self.char == "\f"

    def ink_extent_norm(self):
        """The sub-rectangle of this atom's own box that its ink actually
        occupies, as ``(x0, y0, x1, y1)`` fractions in [0, 1] of the box
        (top-left origin), or ``None`` when the ink fills the box so no
        distinction is needed.

        This is the polymorphic hook a free-placed float uses to wrap text
        around what is PAINTED rather than around a padded frame (see
        ``FloatingObject.flow_exclusion_box``).  The base atom fills its box,
        so the default is ``None`` and every existing float keeps its current
        full-box exclusion byte-for-byte.  A container whose drawing sits
        inside a margin (a figure) overrides this; a new floatable atom opts in
        the same way, so ``FloatingObject`` never has to learn its type."""
        return None


# ============================================================================
# MathContainer -- the atom that hosts MathStructure instances in the
# linear glyph stream (per the MLE Sidecar Directive).
# ============================================================================
#
# A MathContainer is a Glyph subclass.  It slots into the document's
# linear glyph list like any other character.  The FlowEngine sees it
# as one atom: it asks the wrapped MathStructure for a bounding box
# (via math_engine.get_size()) and places that box in the stream.  The
# caret steps OVER a MathContainer like a single character; it never
# enters.
#
# Why a Glyph subclass and not a parallel type?
#   - Every existing code path that iterates document.glyphs continues
#     to work: text(), find, undo snapshots, dirty tracking, etc.
#   - The MathContainer carries pen state (scale_idx, bold,
#     superscript_level) just like any other glyph, so a
#     whole fraction can be superscripted or bolded as a unit.
#   - The base char='\u2588' (FULL BLOCK) is a deliberate sentinel:
#     anything reading glyph.char counts the math atom as one
#     character, but the FlowEngine routes it to the structure's
#     draw() method so the block character itself is never painted.
#
# MathContainer cannot be constructed in this module because
# math_engine.py is the owner of MathStructure.  Instead, models.py
# defines a thin shell that holds the structure reference; the
# Command layer instantiates it after MathStructure has been built.

def _copy_glyph_state(source, target):
    """Copy the base atom state without making hosts enumerate formatting."""
    for name in Glyph.__slots__:
        setattr(target, name, getattr(source, name))
    return target


class MathContainer(Glyph):
    """
    Glyph atom that wraps a math_engine.MathStructure instance.

    Treat as immutable after construction: the FlowEngine caches
    bounding-box queries by identity, and the structure itself is
    immutable per the MLE directive.

    Caret semantics: a MathContainer occupies exactly one position
    in the page's glyph list, the same as a single character.
    Backspace removes the entire container; navigating across it
    skips over it as one unit.
    """
    __slots__ = ("structure", "eq_numbered", "eq_key")

    # The sentinel char used as the underlying Glyph.char.  Never
    # actually painted; the FlowEngine routes MathContainers to the
    # MathStructure's draw() method.  Using FULL BLOCK (U+2588) so
    # length / find / word-count code that scans char values treats
    # this as a single non-text token.
    MATH_SENTINEL_CHAR = "\u2588"

    def __init__(self, structure,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 eq_numbered=False, eq_key=None,
                 indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        # The structure must be a math_engine.MathStructure instance.
        # We can't import math_engine here (circular: math_engine
        # doesn't import models, but models importing math_engine
        # would make this a one-way coupling that's fine, except we
        # want models.py to stay importable without math_engine
        # available for tests).  Defer the check to runtime via
        # duck-typing: we just require the methods we use.
        for method in ("get_size", "to_latex", "draw", "to_dict"):
            if not hasattr(structure, method):
                raise TypeError(
                    f"MathContainer structure must implement {method}(); "
                    f"got {type(structure).__name__}")
        super().__init__(
            self.MATH_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        self.structure = structure
        # Numbered display-equation marking (Phase 3.2).  An ordinary inline
        # atom leaves eq_numbered False and eq_key None, so it serialises and
        # behaves byte-identically to before this field existed.  A NUMBERED
        # display equation carries a STABLE key (a uuid kept across edits) that
        # is the target of cross-references; the visible NUMBER itself is never
        # stored -- it is derived from document order by
        # monolith_core.equation_numbering, so adding or removing equations
        # renumbers everything automatically.  A key supplied on load is kept
        # verbatim (stable across save/open); a freshly numbered atom mints one.
        # C19-M-02 (2026-09-19 audit) fix: same strict_bool guard as Glyph's
        # own bold/math above, and for the identical reason -- glyph_codecs.
        # decode_math_structure passes this straight from a persisted dict
        # (eq_numbered=d.get("eq_numbered", False)), so a malformed non-bool
        # value must degrade to the documented default rather than being
        # accepted as truthy. This also protects eq_key immediately below:
        # a malformed "false" wrongly resolving to True previously could
        # auto-mint a spurious equation identity for an atom that was never
        # meant to be numbered.
        self.eq_numbered = strict_bool(eq_numbered, False)
        self.eq_key = (str(eq_key) if eq_key
                       else (uuid.uuid4().hex if self.eq_numbered else None))

    def with_structure(self, structure):
        """A new math atom with this atom's complete constructor state.

        Like TableContainer/MediaContainer, the model owns its cloning
        contract. Hosts replace a structure without maintaining partial copies
        of glyph formatting or losing equation identities.
        """
        result = _copy_glyph_state(self, MathContainer(structure))
        result.eq_numbered, result.eq_key = self.eq_numbered, self.eq_key
        return result


class CitationMetrics:
    """
    What a CitationGlyph prints, and its size -- the seam the FlowEngine
    sizes any atom through (``get_size``), which a citation implements as
    text: it has NO draw(), so it stays out of the math-axis vertical
    machinery and rests on the baseline like a word (text-like ascent and
    descent).

    What the citation prints is not stored on the glyph: it is a function
    of the document's reference list and of the citation's place among the
    document's citations (a renumbering style, natbib's
    ``longnamesfirst``), so the numbering pass resolves it page by page
    (numbering_index) and hands it here -- :meth:`set_list`, the horizontal
    list TeX builds for the citation (citation_text.CitationList).  The
    layout measures that list in the glyph's own face and size
    (citation_layout.measure_citation) and keeps the measured box here
    (:meth:`box`), one per face, size and viewport.

    Until the pass resolves it, a citation shows what LaTeX shows before
    its list is known -- ``[?]`` (``display``), measured from the default
    metrics (:meth:`remeasure`, the seam every atom honours); a
    ``\nocite`` prints nothing.
    """
    __slots__ = ("cite_key", "spec", "display", "list", "_w_pt", "_h_pt",
                 "_base_size_pt", "_remeasure_key", "_boxes")

    # Pre-remeasure seed only: average glyph advance as a fraction of
    # the point size.  Replaced by real metrics on the first remeasure.
    _APPROX_CHAR_W_PER_SIZE = 0.5
    # Text-like vertical metrics: a citation rests on the line baseline
    # exactly like a word, NOT bottom-anchored like a display math atom.
    _ASCENT_FRAC = 0.85
    _DESCENT_FRAC = 0.15
    # What an unresolved citation shows (LaTeX's undefined citation).
    UNRESOLVED = "[?]"
    # How many measured boxes a citation keeps (faces x sizes x zooms).
    _BOXES_KEPT = 8

    def __init__(self, spec):
        self.spec = spec
        self.cite_key = spec.keys[0]
        self.list = None
        self.display = "" if spec.command == "nocite" else self.UNRESOLVED
        # Base size the cached box is measured against; get_size scales
        # linearly from here (same convention as MathStructure).
        self._base_size_pt = SCALE_POINTS_PT[DEFAULT_SCALE_IDX]
        # Seed width before the FlowEngine supplies real font metrics.
        self._w_pt = (len(self.display)
                      * self._APPROX_CHAR_W_PER_SIZE
                      * self._base_size_pt)
        self._h_pt = self._base_size_pt
        self._remeasure_key = None
        self._boxes = {}

    def set_list(self, clist):
        """Show ``clist`` (citation_text.CitationList: what the citation
        prints, resolved by the numbering pass); returns whether it
        changed.  The boxes measured for the list before are dropped."""
        if clist == self.list:
            return False
        self.list = clist
        self.display = clist.text() if clist is not None else (
            "" if self.spec.command == "nocite" else self.UNRESOLVED)
        self._boxes = {}
        self._remeasure_key = None
        return True

    def box(self, key, compute):
        """The citation's measured box (citation_layout.CitationBox) for
        ``key`` -- the face, size and viewport it is set at -- made by
        ``compute()`` when it is not kept yet; None while the citation is
        unresolved."""
        if self.list is None:
            return None
        hit = self._boxes.get(key)
        if hit is None:
            hit = compute(self.list)
            if len(self._boxes) >= self._BOXES_KEPT:
                self._boxes.pop(next(iter(self._boxes)))
            self._boxes[key] = hit
        return hit

    def remeasure(self, font_metrics, viewport_scale=1.0):
        """Recompute the unresolved token's width from real per-character
        metrics.  Idempotent: a no-op when called again with the same
        metrics + viewport_scale.  Mirrors MathStructure.remeasure."""
        key = (id(font_metrics), float(viewport_scale))
        if key == self._remeasure_key:
            return
        total = 0.0
        for ch in self.display:
            try:
                total += float(font_metrics.measure_pt(
                    ch, self._base_size_pt, False, viewport_scale))
            except Exception:
                total += (self._APPROX_CHAR_W_PER_SIZE
                          * self._base_size_pt)
        self._w_pt = total
        self._remeasure_key = key

    def get_size(self, size_pt, viewport_scale):
        """(width_pt, height_pt) of the unresolved token at the requested
        size; linear scale from the base size -- the FlowEngine works in
        points (a resolved citation is sized by its measured box)."""
        if self._base_size_pt <= 0:
            return (0.0, 0.0)
        ratio = float(size_pt) / float(self._base_size_pt)
        return (self._w_pt * ratio, self._h_pt * ratio)

    def baseline_ascent_pt(self, size_pt):
        """Text-like ascent so the citation rests on the line baseline
        exactly like surrounding text (NOT bottom-anchored like display
        math)."""
        return float(size_pt) * self._ASCENT_FRAC

    def baseline_descent_pt(self, size_pt):
        """Text-like descent (mirror of baseline_ascent_pt)."""
        return float(size_pt) * self._DESCENT_FRAC


def _citation_note(value):
    """A citation note: its text (a lone surrogate dropped), or None for a
    note not given."""
    if value is None:
        return None
    return valid_text(str(value), "")


class CitationGlyph(Glyph):
    """
    A bibliographic citation atom in the linear glyph stream: one citation
    as its source writes it (citation_text.CitationSpec) -- the command
    (LaTeX's ``\\cite``, natbib's ``\\citet`` / ``\\citep`` / ...,
    ``\\nocite``), whether it is starred, its keys, its notes.

    Like MathContainer, a CitationGlyph is a Glyph subclass that slots
    into the document's glyph list as ONE indivisible atom: the caret
    steps over it as a single unit, backspace removes the whole thing,
    and it can never be half-edited into a broken citation command.  Its
    keys tie it to the document's reference list (bibliography); what it
    prints -- the labels the list defines for them, set by the command's
    own macros -- is resolved by the numbering pass and kept on its
    structure (CitationMetrics), painted on the canvas character by
    character and written by the export as those characters, exactly
    where the canvas sets them.  A ``\\nocite`` prints nothing; it adds
    its keys to the list, in its place.

    ``cite_key`` is the first key (every citation has one at least);
    ``cite_keys`` all of them, in order.

    Caret semantics mirror MathContainer exactly: one position in the
    page's glyph list, skipped over as a unit, removed whole.
    """
    __slots__ = ("cite_key", "cite_keys", "cite_command", "cite_star",
                 "cite_prenote", "cite_postnote", "structure")

    # Sentinel char used as the underlying Glyph.char -- never painted
    # directly (the renderer routes CitationGlyphs to a citation-token
    # draw path).  Shares MathContainer's FULL BLOCK (U+2588) so length
    # / find / word-count code that scans char values treats a citation
    # as a single non-text token, exactly as it already treats a math
    # atom.
    CITATION_SENTINEL_CHAR = "\u2588"

    def __init__(self, cite_key,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 shape=None, indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0,
                 cite_keys=None,
                 cite_command="cite",
                 cite_star=False, cite_prenote=None, cite_postnote=None):
        super().__init__(
            self.CITATION_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            shape=shape,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        keys = tuple(str(k) for k in (cite_keys if cite_keys is not None
                                      else (cite_key,)))
        if not keys or any(not k for k in keys):
            # An empty identity has no valid citation to point at, and
            # silently allowing one here is what let it round-trip through
            # save/reload as a plain Glyph instead of a CitationGlyph --
            # a type-losing round trip (finding P2-L5, 2026-09-02 audit).
            raise ValueError("CitationGlyph requires a non-empty cite_key")
        self.cite_keys = keys
        self.cite_key = keys[0]
        self.cite_command = (cite_command if cite_command in
                             CITATION_COMMANDS else "cite")
        self.cite_star = cite_star is True
        self.cite_prenote = _citation_note(cite_prenote)
        self.cite_postnote = _citation_note(cite_postnote)
        # What the citation prints, and its size (NOT serialised; rebuilt
        # here on every load, resolved by the numbering pass).
        self.structure = CitationMetrics(self.spec())

    def spec(self):
        """The citation as its source writes it
        (citation_text.CitationSpec)."""
        return CitationSpec(self.cite_command, self.cite_star,
                            self.cite_keys, self.cite_prenote,
                            self.cite_postnote)

    def citation_fields(self):
        """The fields that make this citation what it is, as keyword
        arguments of the constructor (the style fields aside) -- for a
        caller rebuilding it with another style or other keys."""
        return {"cite_keys": self.cite_keys,
                "cite_command": self.cite_command,
                "cite_star": self.cite_star,
                "cite_prenote": self.cite_prenote,
                "cite_postnote": self.cite_postnote}


class EquationRefMetrics:
    """
    Width/baseline provider for an EquationRefGlyph -- the cross-reference twin
    of CitationMetrics.  The visible token is the referenced equation's number
    in parentheses, e.g. "(3)"; a dangling reference shows "(??)", exactly as
    LaTeX's \\ref does before the .aux is written.

    Like CitationMetrics it exposes get_size()/remeasure() so the FlowEngine
    reserves the token's real width and rests it on the text baseline, and it
    has NO draw() so it stays out of the math-axis machinery (no line
    re-centering).  The displayed number is NOT stored on the glyph (it is a
    function of document order and changes as equations are added or removed);
    the render / export layer supplies the resolved token via set_display()
    before measuring, so the glyph itself stays immutable and identity-cacheable
    -- exactly like a citation key.
    """
    __slots__ = ("display", "_w_pt", "_h_pt", "_base_size_pt", "_remeasure_key")

    _APPROX_CHAR_W_PER_SIZE = 0.5
    _ASCENT_FRAC = 0.85
    _DESCENT_FRAC = 0.15

    def __init__(self, display="(??)"):
        self.display = str(display)
        self._base_size_pt = SCALE_POINTS_PT[DEFAULT_SCALE_IDX]
        self._w_pt = (len(self.display)
                      * self._APPROX_CHAR_W_PER_SIZE
                      * self._base_size_pt)
        self._h_pt = self._base_size_pt
        self._remeasure_key = None

    def set_display(self, display):
        """Update the visible token (the resolved number) and invalidate the
        remeasure cache so the next remeasure recomputes the width.  Used by the
        render / export layer after the numbering pass resolves this reference."""
        new = str(display)
        if new != self.display:
            self.display = new
            self._w_pt = (len(self.display)
                          * self._APPROX_CHAR_W_PER_SIZE
                          * self._base_size_pt)
            self._remeasure_key = None

    def remeasure(self, font_metrics, viewport_scale=1.0):
        """Recompute the token width from real per-character metrics; idempotent
        for the same (metrics, viewport_scale).  Mirrors CitationMetrics."""
        key = (id(font_metrics), float(viewport_scale))
        if key == self._remeasure_key:
            return
        total = 0.0
        for ch in self.display:
            try:
                total += float(font_metrics.measure_pt(
                    ch, self._base_size_pt, False, viewport_scale))
            except Exception:
                total += (self._APPROX_CHAR_W_PER_SIZE
                          * self._base_size_pt)
        self._w_pt = total
        self._remeasure_key = key

    def get_size(self, size_pt, viewport_scale):
        """(width_pt, height_pt) at the requested size; linear scale from the
        base size."""
        if self._base_size_pt <= 0:
            return (0.0, 0.0)
        ratio = float(size_pt) / float(self._base_size_pt)
        return (self._w_pt * ratio, self._h_pt * ratio)

    def baseline_ascent_pt(self, size_pt):
        """Text-like ascent so the reference rests on the line baseline."""
        return float(size_pt) * self._ASCENT_FRAC

    def baseline_descent_pt(self, size_pt):
        """Text-like descent (mirror of baseline_ascent_pt)."""
        return float(size_pt) * self._DESCENT_FRAC


class EquationRefGlyph(Glyph):
    """
    A cross-reference to a numbered display equation, as ONE indivisible atom in
    the linear glyph stream -- the equation twin of CitationGlyph.  It carries
    the STABLE key of the equation it points at (a numbered MathContainer's
    eq_key); the displayed number is resolved from document order at render /
    export time (see monolith_core.equation_numbering), never stored, so adding
    or removing equations renumbers every reference automatically and the glyph
    stays immutable.  On export it emits \\eqref{eq:<key>}; on the canvas it is
    drawn as the resolved number token "(N)".

    Caret semantics mirror CitationGlyph exactly: one position in the page's
    glyph list, skipped over as a unit, removed whole.
    """
    __slots__ = ("eq_key", "structure")

    EQREF_SENTINEL_CHAR = "\u2588"

    def __init__(self, eq_key,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 shape=None, indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        super().__init__(
            self.EQREF_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            shape=shape,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        self.eq_key = str(eq_key)
        if not self.eq_key:
            # Same reasoning as CitationGlyph above: an empty identity has
            # no valid equation to point at, and allowing one here is what
            # let it round-trip through save/reload as a plain Glyph
            # instead of an EquationRefGlyph (finding P2-L5, 2026-09-02
            # audit).
            raise ValueError("EquationRefGlyph requires a non-empty eq_key")
        # Width/baseline provider; the visible number is supplied by the render /
        # export layer via structure.set_display() after the numbering pass.
        self.structure = EquationRefMetrics()


class FigureContainer(Glyph):
    """
    Glyph atom that wraps a draw_model.Figure (a drawing / diagram /
    graph).  The drawing analogue of MathContainer: it occupies exactly
    one position in the page's glyph list, the caret steps over it as a
    single unit, and backspace removes the whole figure.

    Like MathContainer it carries a sentinel char that is never painted
    directly; the layout engine sizes the atom via the wrapped
    structure's get_size() and the renderer paints it via the structure's
    draw(), both detected by method presence -- so a figure flows and
    paints through the same seams as a math atom with no engine change.
    On export it emits its structure's block-level tikzpicture (NOT
    wrapped in $...$, since a figure is not inline math).
    """
    __slots__ = ("structure",)

    # FULL BLOCK (U+2588): the same single-non-text-token sentinel used by
    # MathContainer and CitationGlyph.  A figure is distinguished from
    # those by its class (isinstance) and by the 'figure' field on save,
    # never by the char value.
    FIGURE_SENTINEL_CHAR = "\u2588"

    def __init__(self, structure,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        # Duck-typed contract: the wrapped structure must expose the same
        # four methods the layout + paint + export seams call on a math
        # structure.  We avoid importing draw_model here so models.py
        # stays importable without it, mirroring the MathContainer note.
        for method in ("get_size", "to_latex", "draw", "to_dict"):
            if not hasattr(structure, method):
                raise TypeError(
                    f"FigureContainer structure must implement {method}(); "
                    f"got {type(structure).__name__}")
        super().__init__(
            self.FIGURE_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        self.structure = structure

    def ink_extent_norm(self):
        """A figure's drawing often sits inside a margin and does not reach
        the frame.  Report the tightly-painted bounds as fractions of the
        figure box so a float wraps text around the DRAWING, not the empty
        frame.  ``Figure.content_bounds()`` is the same painted extent
        ``draw()`` produces (each primitive measured through the resolution
        ``draw()`` uses), so the exclusion matches the ink.

        Returns ``None`` -- meaning "fill the box", the unchanged behaviour --
        when the figure has no finite content, a non-positive box, or the ink
        already fills the frame within a sub-point tolerance, so a full-bleed
        figure keeps its exact prior full-box exclusion byte-for-byte."""
        fig = self.structure
        try:
            cb = fig.content_bounds()
            w = float(fig.width_pt)
            h = float(fig.height_pt)
        except Exception:
            return None
        if cb is None or w <= 0.0 or h <= 0.0:
            return None
        try:
            x0, y0, x1, y1 = (float(cb[0]), float(cb[1]),
                              float(cb[2]), float(cb[3]))
        except (TypeError, ValueError, IndexError):
            return None
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        nx0 = min(max(x0 / w, 0.0), 1.0)
        ny0 = min(max(y0 / h, 0.0), 1.0)
        nx1 = min(max(x1 / w, 0.0), 1.0)
        ny1 = min(max(y1 / h, 0.0), 1.0)
        if nx1 <= nx0 or ny1 <= ny0:
            return None
        eps_x = 0.5 / w
        eps_y = 0.5 / h
        if (nx0 <= eps_x and ny0 <= eps_y
                and nx1 >= 1.0 - eps_x and ny1 >= 1.0 - eps_y):
            return None
        return (nx0, ny0, nx1, ny1)


class ImageStructure:
    """Layout adapter presenting a media_model.ImageObject to the glyph layout
    seams the way draw_model.Figure presents a drawing.

    It exposes exactly the sized-atom contract the layout engine consults on a
    container's ``structure`` -- ``get_size``, ``baseline_ascent_pt``,
    ``baseline_descent_pt`` -- plus ``to_dict`` for the codec. It holds the
    ImageObject (a pure media_model value object, kept free of layout concerns)
    and derives an image's on-canvas box from its point dimensions. An image is
    fixed-size and bottom-anchored on the line baseline, exactly like a Figure.

    It deliberately does NOT implement ``draw`` or ``to_latex``: an image is
    painted from the GUI-thread render cache (the page-view seam) and exported
    as an ``\\includegraphics`` (the export seam); nothing paints or exports a
    MediaContainer until one is actually inserted, which happens after those
    seams exist. ImageObject is imported lazily in ``from_dict`` so this
    import-sensitive module gains no new module-scope dependency.
    """

    __slots__ = ("image",)

    def __init__(self, image):
        for attr in ("width_pt", "height_pt", "to_dict"):
            if not hasattr(image, attr):
                raise TypeError(
                    "ImageStructure requires an ImageObject exposing %s(); "
                    "got %s" % (attr, type(image).__name__))
        self.image = image

    def get_size(self, size_pt, viewport_scale):
        """(width_pt, height_pt). An image is fixed-size: it ignores the
        surrounding text ``size_pt`` exactly like a Figure. ``viewport_scale``
        is accepted for API symmetry and applied by the renderer at pt->px."""
        return (float(self.image.width_pt), float(self.image.height_pt))

    def baseline_ascent_pt(self, size_pt):
        """Full height: the image is bottom-anchored on the line baseline,
        exactly like a Figure (draw places its top at baseline - height)."""
        return float(self.image.height_pt)

    def baseline_descent_pt(self, size_pt):
        """Nothing below the baseline (bottom-anchored)."""
        return 0.0

    def to_dict(self):
        """The wrapped ImageObject's own dict (which carries its own 'kind')."""
        return self.image.to_dict()

    @classmethod
    def from_dict(cls, d):
        """Rebuild from :meth:`to_dict`. ImageObject is imported lazily so
        model_atoms gains no module-scope dependency on media_model, preserving
        this module's load order (see the glyph_codecs deferred-import note)."""
        from monolith_core.media_model import ImageObject
        return cls(ImageObject.from_dict(d))


class MediaContainer(Glyph):
    """Glyph atom that wraps an ImageStructure (an embedded image).

    Like FigureContainer it occupies exactly one position in the page's glyph
    list -- the caret steps over it as a single unit and backspace removes the
    whole image -- carrying a sentinel char that is never painted directly. The
    layout engine sizes it via the wrapped structure's get_size()/baseline
    methods, the same seam a figure flows through. Painting (from the render
    cache) and ``\\includegraphics`` export are handled at the page-view and
    export seams. An image's ink fills its box, so ink_extent_norm keeps its
    base default (full-box exclusion), unlike a figure.
    """

    __slots__ = ("structure",)

    # FULL BLOCK (U+2588): the same single-non-text-token sentinel every atom
    # container in this file uses. A MediaContainer is distinguished by its
    # class (isinstance) and by the 'media' field on save, never by the char.
    MEDIA_SENTINEL_CHAR = "\u2588"

    def __init__(self, structure,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        # Duck-typed contract: the wrapped structure must expose the sized-atom
        # methods the layout seam consults plus to_dict for the codec. It need
        # NOT implement draw/to_latex -- those are the page-view/export seams,
        # reached only once a MediaContainer is inserted (after those seams
        # exist). We avoid importing media_model here so this module's load
        # order is unchanged, mirroring the MathContainer/FigureContainer note.
        for method in ("get_size", "baseline_ascent_pt",
                       "baseline_descent_pt", "to_dict"):
            if not hasattr(structure, method):
                raise TypeError(
                    "MediaContainer structure must implement %s(); got %s"
                    % (method, type(structure).__name__))
        super().__init__(
            self.MEDIA_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        self.structure = structure

    def with_structure(self, structure):
        """A NEW MediaContainer wrapping ``structure`` and carrying THIS atom's
        full pen state.  An image is treated as immutable after construction
        (like the other rich atoms), so an in-place edit of an inline image --
        its alt text, crop, size or source -- REPLACES the atom rather than
        mutating it, which keeps any undo snapshot that still references the old
        atom intact.  Every constructor field is copied from ``self`` so the
        clone is complete (unlike a hand-listed subset), and the class owns its
        own cloning so no caller has to know which fields an image carries --
        the same contract as :meth:`TableContainer.with_structure`."""
        return MediaContainer(
            structure,
            scale_idx=self.scale_idx,
            bold=self.bold,
            superscript_level=self.superscript_level,
            subscript_level=self.subscript_level,
            family=self.family,
            layout_mode=self.layout_mode,
            color=self.color,
            align=self.align,
            size_pt_override=self.size_pt_override,
            underline=self.underline,
            box=self.box,
            bullet=self.bullet,
            bullet_size=self.bullet_size,
            indent=self.indent,
        )


class TableContainer(Glyph):
    """
    Glyph atom that wraps a table_model.TableModel (a grid of cells).  The
    table analogue of FigureContainer / MathContainer: it occupies exactly one
    position in the page's glyph list, the caret steps over it as a single
    unit, and backspace removes the whole table.

    Like the other rich atoms it carries the FULL BLOCK sentinel char that is
    never painted directly; the layout engine sizes it via the wrapped
    structure's get_size() and the renderer paints it via the structure's
    draw(), both detected by method presence -- so a table flows and paints
    through the same seams as a figure or math atom with no engine change.  On
    export it emits its structure's block-level tabular (NOT wrapped in $...$,
    since a table is not inline math).
    """
    __slots__ = ("structure",)

    # FULL BLOCK (U+2588): the same single-non-text-token sentinel used by
    # MathContainer, CitationGlyph and FigureContainer.  A table is
    # distinguished from those by its class (isinstance) and by the 'table'
    # field on save, never by the char value.
    TABLE_SENTINEL_CHAR = "\u2588"

    def __init__(self, structure,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        # Duck-typed contract: the wrapped structure must expose the same four
        # methods the layout + paint + export seams call.  We avoid importing
        # table_model here so models.py stays importable without it, mirroring
        # the FigureContainer / MathContainer note.
        for method in ("get_size", "to_latex", "draw", "to_dict"):
            if not hasattr(structure, method):
                raise TypeError(
                    f"TableContainer structure must implement {method}(); "
                    f"got {type(structure).__name__}")
        super().__init__(
            self.TABLE_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        self.structure = structure

    def with_structure(self, structure):
        """A NEW TableContainer wrapping ``structure`` and carrying THIS atom's
        full pen state.  A table is treated as immutable after construction (like
        the other rich atoms), so a change to the wrapped model -- e.g. the float
        sink stamping the table's wrap budget -- REPLACES the atom rather than
        mutating it, which keeps any undo snapshot that still references the old
        atom intact.  Every constructor field is copied from ``self`` so the
        clone is complete (unlike a hand-listed subset), and the class owns its
        own cloning so no caller has to know which fields a table carries."""
        return TableContainer(
            structure,
            scale_idx=self.scale_idx,
            bold=self.bold,
            superscript_level=self.superscript_level,
            subscript_level=self.subscript_level,
            family=self.family,
            layout_mode=self.layout_mode,
            color=self.color,
            align=self.align,
            size_pt_override=self.size_pt_override,
            underline=self.underline,
            box=self.box,
            bullet=self.bullet,
            bullet_size=self.bullet_size,
            indent=self.indent,
        )


class LatexBlockContainer(Glyph):
    """
    Glyph atom that wraps a ``LatexBlock`` (a raw-LaTeX passthrough block,
    WP-PB-1).  The Package Block analogue of ``FigureContainer`` /
    ``TableContainer``: it occupies exactly one position, the caret steps over
    it as a single unit, and it lives either on the float layer or in the
    text flow -- a block of its own, or an inline formula
    (``LatexBlock.inline``) in its line.  Like the other rich atoms it carries
    the FULL BLOCK sentinel char that is never painted directly, and it is
    distinguished from them by its class (``isinstance``) and by the
    ``latex_block`` field on save, never by the char value.

    UNLIKE the figure/table/math containers, a ``LatexBlock`` is NOT a drawable
    structure: it has no ``draw()`` / ``to_latex()``.  A block is compiled (in
    its document's context when it has one) and RASTERISED to a pixmap
    (WP-PB-2 / PB-3), painted on the canvas from the block-render cache
    (WP-PB-4/PB-5), and always externalised as ``\\includegraphics`` on export
    (WP-PB-6) -- never drawn primitive-by-primitive.  In the text flow the
    FlowEngine reserves its box as it does any sized atom's: the block's
    ``get_size`` (its measured size once compiled), seated on the baseline by
    ``baseline_ascent_pt`` / ``baseline_descent_pt``.  So the wrapped
    structure's contract here is the block contract -- ``to_dict`` (for
    lossless persistence through the shared glyph dispatch) and
    ``fingerprint`` (the render/cache key) -- not the drawable-atom contract
    the other containers enforce.
    """
    __slots__ = ("structure",)

    # FULL BLOCK (U+2588): the same single-non-text-token sentinel the other
    # rich atoms use.  A block is distinguished by its class and the
    # 'latex_block' save field, never by the char value.
    LATEX_BLOCK_SENTINEL_CHAR = "\u2588"

    def __init__(self, structure,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        # The block contract: a LatexBlock, duck-typed on to_dict + fingerprint.
        # We avoid importing anything here (LatexBlock lives in this module) and
        # deliberately do NOT require draw/get_size/to_latex -- a block is
        # rasterised, not drawn, so demanding those would be wrong.
        for method in ("to_dict", "fingerprint"):
            if not hasattr(structure, method):
                raise TypeError(
                    f"LatexBlockContainer structure must implement {method}(); "
                    f"got {type(structure).__name__}")
        super().__init__(
            self.LATEX_BLOCK_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        self.structure = structure


class TextBoxContainer(Glyph):
    """
    Glyph atom that wraps a ``text_box_model.TextBoxModel`` (a bordered text
    block: a label plus a wrapping multi-paragraph body).  The text-block
    analogue of ``FigureContainer`` / ``TableContainer``: it occupies exactly
    one position in the page's glyph list, the caret steps over it as a single
    unit, and backspace removes the whole block.

    Like the other drawable rich atoms it carries the FULL BLOCK sentinel char
    that is never painted directly; the layout engine sizes it via the wrapped
    structure's ``get_size()`` and the renderer paints it via the structure's
    ``draw()`` (the SAME baseline-anchored figure/table atom seam, so it flows
    and paints with no engine change), and on export it emits the structure's
    block-level ``tikzpicture`` (NOT wrapped in ``$...$``, since a text block is
    not inline math).  It is distinguished from the other containers by its
    class (``isinstance``) and by the ``text_box`` field on save, never by the
    char value.
    """
    __slots__ = ("structure",)

    # FULL BLOCK (U+2588): the same single-non-text-token sentinel used by
    # MathContainer, FigureContainer, TableContainer and LatexBlockContainer.  A
    # text box is distinguished from those by its class (isinstance) and by the
    # 'text_box' field on save, never by the char value.
    TEXT_BOX_SENTINEL_CHAR = "\u2588"

    def __init__(self, structure,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        # Duck-typed contract: the wrapped structure must expose the same four
        # methods the layout + paint + export seams call on a figure / table
        # structure.  We avoid importing text_box_model here so models.py stays
        # importable without it, mirroring the FigureContainer / TableContainer
        # note.
        for method in ("get_size", "to_latex", "draw", "to_dict"):
            if not hasattr(structure, method):
                raise TypeError(
                    f"TextBoxContainer structure must implement {method}(); "
                    f"got {type(structure).__name__}")
        super().__init__(
            self.TEXT_BOX_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        self.structure = structure


    def with_structure(self, structure):
        """Replace the body model while preserving every base glyph field."""
        return _copy_glyph_state(self, TextBoxContainer(structure))


class UnknownAtomGlyph(Glyph):
    """
    Glyph atom that preserves a structured-atom dict this build could not
    reconstruct -- either because none of its keys match a special kind this
    build recognises (a genuinely future atom format), or because a
    recognised key's own ``from_dict`` raised (a corrupted or future-shape
    payload).  Finding #8, 2026-09-02 audit: the prior fallback silently
    discarded the original dict and replaced the atom with a plain
    object-replacement glyph, so the next save -- including an unattended
    autosave -- permanently destroyed the atom's kind and complete payload
    with no warning, even though the surrounding document opened cleanly
    under the accepted top-level ``format_version``.

    Carries the ORIGINAL dict verbatim, unmodified, as ``source_dict``, so
    ``glyph_to_dict`` re-emits it byte-for-byte on every subsequent save --
    the document keeps opening and editing normally in this build, and the
    atom round-trips losslessly no matter how many times it is saved, until
    a future build that DOES recognise it reconstructs the real container.

    Displays as an ordinary single-character atom using the SAME shared
    U+2588 sentinel every other atom container in this file already uses
    (MathContainer, FigureContainer, TableContainer, LatexBlockContainer,
    TextBoxContainer), so it flows, is stepped over by the caret, and
    exports through the existing plain-glyph seams with no engine change.
    Deliberately does NOT implement get_size() / draw() / to_latex()
    overrides the way those containers do -- there is no reconstructed
    structure to size or paint here, only a dict this build cannot
    interpret, so it relies on Glyph's own single-character layout exactly
    as an ordinary text glyph would.  This build cannot render the atom's
    real content, only preserve it intact for a build that can.
    """
    __slots__ = ("source_dict",)

    # FULL BLOCK (U+2588): the same single-non-text-token sentinel every
    # other atom container in this file uses.  An unknown atom is
    # distinguished from those (and from plain text) by its class
    # (isinstance) and by the 'unknown_atom' field on save, never by the
    # char value -- identical convention to every sibling container.
    UNKNOWN_ATOM_SENTINEL_CHAR = "\u2588"

    def __init__(self, source_dict,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 shape=None, indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        if not isinstance(source_dict, dict):
            raise TypeError(
                f"UnknownAtomGlyph source_dict must be a dict; "
                f"got {type(source_dict).__name__}")
        super().__init__(
            self.UNKNOWN_ATOM_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            shape=shape,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        # Shallow copy: source_dict is JSON-derived data (str / int / float /
        # bool / None / list / dict), never a live object, so a shallow copy
        # is sufficient to keep this glyph's payload independent of whatever
        # dict the caller passed in -- the same treatment glyph_to_dict's
        # math_structure / figure / table / latex_block / text_box branches
        # already give their own nested dicts.
        self.source_dict = dict(source_dict)


# Glyph persistence helpers.  Defined at module scope so Document's
#   to_dict / from_dict can call them without method overhead and so
# tests can serialise a single Glyph without instantiating a Document.

class FootnoteContainer(Glyph):
    """
    Glyph atom that is a footnote: its mark, where it stands in the text, and
    its note (``footnote_model.FootnoteNote``, the wrapped ``structure``). It
    occupies exactly one position -- the caret steps over it as one unit and
    removes it whole, note and all -- and carries the FULL BLOCK sentinel char
    the other atoms use, never painted directly; it is distinguished by its
    class and by the ``footnote`` field on save.

    The FlowEngine sets the mark as LaTeX's ``\\@makefnmark`` sets it -- the
    note's number as a prose superscript -- and the note at the foot of the
    page the mark lands on. The structure has no ``get_size`` on purpose: it
    is never a sized atom.
    """
    __slots__ = ("structure",)

    FOOTNOTE_SENTINEL_CHAR = "\u2588"

    def __init__(self, structure,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        # The note contract, duck-typed (footnote_model is not imported here,
        # so this module stays importable without it): its glyphs, its
        # render-time number, and its codec.
        for member in ("glyphs", "set_display", "to_dict"):
            if not hasattr(structure, member):
                raise TypeError(
                    f"FootnoteContainer structure must provide {member}; "
                    f"got {type(structure).__name__}")
        super().__init__(
            self.FOOTNOTE_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        self.structure = structure


class MarginNoteContainer(Glyph):
    """
    Glyph atom that is a margin note (LaTeX's ``\\marginpar``): where it
    stands in the text, and its note (``footnote_model.MarginNote``, the
    wrapped ``structure``). It occupies exactly one position -- the caret
    steps over it as one unit and removes it whole, note and all -- and
    carries the FULL BLOCK sentinel char the other atoms use, never painted;
    it is distinguished by its class and by the ``margin_note`` field on save.

    It sets nothing in its line: the FlowEngine gives it no width and no
    height, as ``\\marginpar`` adds nothing to the line it stands in, and
    sets its note beside that line (``FlowEngine.margin_notes``).
    """
    __slots__ = ("structure",)

    MARGIN_NOTE_SENTINEL_CHAR = "\u2588"

    def __init__(self, structure,
                 scale_idx=DEFAULT_SCALE_IDX, bold=False,
                 superscript_level=0, subscript_level=0,
                 family=None,
                 layout_mode="margin",
                 color=None, align=None, size_pt_override=None,
                 underline=None, box=None, bullet=None, bullet_size=None,
                 indent=None, list_depth=None,
                 list_label=None, list_right=0, list_hang=0):
        # The note contract, duck-typed (footnote_model is not imported here,
        # so this module stays importable without it): its texts, and its
        # codec.
        for member in ("glyphs", "glyphs_for", "to_dict"):
            if not hasattr(structure, member):
                raise TypeError(
                    f"MarginNoteContainer structure must provide {member}; "
                    f"got {type(structure).__name__}")
        super().__init__(
            self.MARGIN_NOTE_SENTINEL_CHAR,
            scale_idx=scale_idx,
            bold=bold,
            superscript_level=superscript_level,
            subscript_level=subscript_level,
            family=family,
            layout_mode=layout_mode,
            color=color,
            align=align,
            size_pt_override=size_pt_override,
            underline=underline,
            box=box,
            bullet=bullet,
            bullet_size=bullet_size,
            indent=indent,
            list_depth=list_depth,
            list_label=list_label,
            list_right=list_right,
            list_hang=list_hang,
        )
        self.structure = structure


def glyph_to_dict(g):
    """Serialise a Glyph to a JSON-safe dict.  Lossless round-trip
    with glyph_from_dict.

    For MathContainer instances, the wrapped MathStructure is
    serialised inline via its own to_dict() method.  The resulting
    dict has an additional 'math_structure' field; the round-trip
    path in glyph_from_dict reconstructs the structure first, then
    builds a MathContainer around it.
    """
    base = {
        "char":              g.char,
        "scale_idx":         int(g.scale_idx),
        "bold":              bool(g.bold),
        "superscript_level": int(g.superscript_level),
        "family":            g.family,
    }
    # Serialise subscript_level only when non-zero.  Keeps the
    # on-disk representation small for the dominant case (body text
    # with no subscripts) and means older readers that don't know
    # the field will simply ignore it.
    sub = getattr(g, "subscript_level", 0)
    if sub:
        base["subscript_level"] = int(sub)
    # Serialise layout_mode only when it deviates from the default
    # "margin".  Old saved files don't have this field; loaders
    # default to "margin" so back-compat is preserved without
    # bloating new saves either.
    lm = getattr(g, "layout_mode", "margin")
    if lm != "margin":
        base["layout_mode"] = lm
    # Serialise color only when non-default (None).  Most glyphs
    # carry color=None which the renderer paints as its default
    # white -- omitting the field for those keeps saves small and
    # matches back-compat with pre-color saves.
    col = getattr(g, "color", None)
    if col is not None:
        base["color"] = col
    # Serialise align only when it carries an explicit override
    # (non-None).  Body/header glyphs without an override omit the
    # field, so older readers default to None == legacy alignment
    # behaviour and new saves stay small.
    al = getattr(g, "align", None)
    if al is not None:
        base["align"] = al
    # Serialise the continuous size override only when set (non-None).  An
    # atom with no override omits the field, so it serialises byte-for-byte
    # as before and older readers that don't know the field default it to
    # None == the discrete scale_idx size.  Stored as a plain float.
    ov = getattr(g, "size_pt_override", None)
    if ov is not None:
        base["size_pt_override"] = float(ov)
    # Serialise the three text-decoration keys only when set (non-None), the
    # same small-save / back-compat rule as align: a glyph with no decoration
    # omits the field, so it serialises byte-for-byte as before and older
    # readers that don't know the field default it to None == undecorated.
    ul = getattr(g, "underline", None)
    if ul is not None:
        base["underline"] = ul
    bx = getattr(g, "box", None)
    if bx is not None:
        base["box"] = bx
    bu = getattr(g, "bullet", None)
    if bu is not None:
        base["bullet"] = bu
    bsz = getattr(g, "bullet_size", None)
    if bsz is not None:
        base["bullet_size"] = bsz
    # Serialise the inline-math pen flag only when set (True), the same
    # omit-when-default / back-compat rule as the decoration keys above: a
    # text glyph omits the field, so it serialises byte-for-byte as before
    # and older readers that don't know the field default it to False == text.
    if getattr(g, "math", False):
        base["math"] = True
    # A display formula's glyph (True), an italic correction an importer
    # read from its source (True or False), a URL's character (its flags)
    # and a quotation's right margin (its levels, non-zero; below), each only
    # when set: the same omit-when-default rule, so every glyph written
    # before the field existed serialises byte-for-byte as before.  A build
    # that predates a field reads a glyph carrying it as an atom it does not
    # know (glyph_from_dict: kept whole, never misread as plain text).
    if getattr(g, "math_display", False):
        base["math_display"] = True
    correction = getattr(g, "italic_correction", None)
    if correction is True or correction is False:
        base["italic_correction"] = correction
    url = getattr(g, "url", 0)
    if url:
        base["url"] = url
    vertical = getattr(g, "vertical", None)
    if vertical is not None:
        base["vertical"] = vertical.to_json()
    # The type shape and the paragraph indent mark, each only when it departs
    # from its default (upright; the document's indent rule) -- the same
    # omit-when-default rule, so every glyph written before these fields
    # existed serialises byte-for-byte as before and older readers ignore
    # them.
    sh = getattr(g, "shape", None)
    if sh is not None:
        base["shape"] = sh
    indent = getattr(g, "indent", None)
    if indent is not None:
        base["indent"] = indent
    list_depth = getattr(g, "list_depth", None)
    if list_depth is not None:
        base["list_depth"] = list_depth
    list_label = getattr(g, "list_label", None)
    if list_label is not None:
        base["list_label"] = list_label
    list_right = getattr(g, "list_right", 0)
    if list_right:
        base["list_right"] = list_right
    list_hang = getattr(g, "list_hang", 0)
    if list_hang:
        base["list_hang"] = list_hang
    if isinstance(g, MathContainer):
        # The math_structure dict carries a 'kind' field that drives
        # the polymorphic from_dict on the MathStructure side.
        try:
            ms_dict = g.structure.to_dict()
            # Per-window size overrides live on the structure but are
            # written here (the container seam) so they round-trip for every
            # structure kind without each to_dict repeating it; base
            # MathStructure.from_dict reads them back.  Emitted only when
            # present, so overrides-free atoms serialise byte-for-byte.
            _ss = getattr(g.structure, "slot_sizes", None)
            if _ss:
                ms_dict["slot_sizes"] = {str(k): float(v)
                                         for k, v in sorted(_ss.items())}
            base["math_structure"] = ms_dict
        except Exception:
            # Defensive: a structure that can't serialise itself
            # should not crash a Save.  Store nothing and the load
            # path will skip the structure (the sentinel char remains).
            pass

    # A NUMBERED display equation (a MathContainer flagged eq_numbered) stores
    # its stable key so cross-references survive save / open; the number itself
    # is derived, never stored.  Emitted ONLY when numbered, so an ordinary
    # inline math atom serialises byte-for-byte as before (back-compat).
    if isinstance(g, MathContainer) and getattr(g, "eq_numbered", False):
        base["eq_numbered"] = True
        base["eq_key"] = g.eq_key

    # An EquationRefGlyph stores the key of the equation it points at; the load
    # path rebuilds the atom from it.  Mutually exclusive with the math /
    # citation branches -- a glyph is plain, math, citation, figure, table, or
    # an equation reference, never two.
    if isinstance(g, EquationRefGlyph):
        base["eq_ref"] = g.eq_key

    # A CitationGlyph stores its first key ("cite_key", every reader of a
    # citation's dict reads it), its other keys, command, star and notes
    # when they are not the default; the load path rebuilds the atom from
    # them.  (Mutually exclusive with the math branch above: a glyph is
    # plain, a math atom, or a citation -- never two.)
    if isinstance(g, CitationGlyph):
        base["cite_key"] = g.cite_key
        if len(g.cite_keys) > 1:
            base["cite_keys"] = list(g.cite_keys)
        if g.cite_command != "cite":
            base["cite_command"] = g.cite_command
        if g.cite_star:
            base["cite_star"] = True
        if g.cite_prenote is not None:
            base["cite_prenote"] = g.cite_prenote
        if g.cite_postnote is not None:
            base["cite_postnote"] = g.cite_postnote

    # A FigureContainer stores its wrapped Figure via the structure's own
    # to_dict() (which carries a 'kind' field, mirroring the math branch).
    # Mutually exclusive with the math and citation branches: a glyph is
    # plain, a math atom, a citation, or a figure -- never two.
    if isinstance(g, FigureContainer):
        try:
            base["figure"] = g.structure.to_dict()
        except Exception:
            # A structure that can't serialise must not crash a Save; the
            # load path then falls back to a plain Glyph (sentinel char).
            pass

    # A MediaContainer stores its wrapped image via the structure's own
    # to_dict(). Mutually exclusive with the other structured branches: a glyph
    # is plain, a math atom, a citation, a figure, a table, ..., or media --
    # never two. Same defensive discipline as the figure branch above.
    if isinstance(g, MediaContainer):
        try:
            base["media"] = g.structure.to_dict()
        except Exception:
            pass

    # A TableContainer stores its wrapped TableModel via the structure's own
    # to_dict() (carrying a 'kind' field).  Mutually exclusive with the math,
    # citation and figure branches: a glyph is plain, math, citation, figure,
    # or table -- never two.
    if isinstance(g, TableContainer):
        try:
            base["table"] = g.structure.to_dict()
        except Exception:
            pass

    # A LatexBlockContainer stores its wrapped LatexBlock via the structure's
    # own to_dict() (carrying a 'kind' field, mirroring the math/figure/table
    # branches).  Mutually exclusive with those branches: a glyph is plain,
    # math, citation, figure, table, or a latex block -- never two.
    if isinstance(g, LatexBlockContainer):
        try:
            base["latex_block"] = g.structure.to_dict()
        except Exception:
            pass

    # A TextBoxContainer stores its wrapped TextBoxModel via the structure's own
    # to_dict() (carrying a 'kind' field, mirroring the math/figure/table/
    # latex_block branches).  Mutually exclusive with those branches: a glyph is
    # plain, math, citation, figure, table, a latex block, or a text box --
    # never two.
    if isinstance(g, TextBoxContainer):
        try:
            base["text_box"] = g.structure.to_dict()
        except Exception:
            pass

    # A FootnoteContainer stores its note via the note's own to_dict()
    # (carrying a 'kind' field, as every other atom branch does).
    if isinstance(g, FootnoteContainer):
        try:
            base["footnote"] = g.structure.to_dict()
        except Exception:
            pass

    # A MarginNoteContainer stores its note the same way.
    if isinstance(g, MarginNoteContainer):
        try:
            base["margin_note"] = g.structure.to_dict()
        except Exception:
            pass

    # An UnknownAtomGlyph re-emits its ORIGINAL dict verbatim, byte-for-byte
    # (finding #8, 2026-09-02 audit) -- never re-derived from this glyph's
    # own constructor kwargs, since those were only ever a best-effort
    # extraction of the plain-glyph-shaped fields for cosmetic layout and
    # may not capture everything the original dict carried.  Stored under
    # the 'unknown_atom' marker key (registered in _SPECIAL_GLYPH_KEYS
    # below) rather than returned as-is: the original dict's own top-level
    # keys may be entirely unrecognised by THIS build -- that is the whole
    # reason it became an UnknownAtomGlyph in the first place -- so an
    # unwrapped re-emission would not be caught by _is_plain_glyph_dict's
    # disjointness check and could be silently coalesced into an adjacent
    # plain-text run by glyphs_to_entries, corrupting it a second way.
    if isinstance(g, UnknownAtomGlyph):
        base["unknown_atom"] = dict(g.source_dict)
    return base


def _citation_kwargs(d, first):
    """A serialised citation's fields beyond its first key (``first``,
    already made safe): its keys (each made safe, the first ``first``),
    command, star and notes, each read when it is well-formed and left at
    its default otherwise."""
    out = {}
    keys = d.get("cite_keys")
    if isinstance(keys, list) and keys and all(
            isinstance(k, str) and k for k in keys):
        safe = [_tex_safe_key(k) for k in keys]
        safe[0] = first
        out["cite_keys"] = tuple(safe)
    command = d.get("cite_command")
    if command in CITATION_COMMANDS:
        out["cite_command"] = command
    if d.get("cite_star") is True:
        out["cite_star"] = True
    for name in ("cite_prenote", "cite_postnote"):
        value = d.get(name)
        if isinstance(value, str):
            out[name] = value
    return out


def _glyph_style_kwargs(d):
    """The plain-glyph style fields of a serialised glyph ``d`` as Glyph
    keyword arguments, absent keys taking their defaults (the constructor
    clamps every value): what every text-shaped branch of glyph_from_dict --
    an equation reference, a citation, an unrecognised atom, a plain glyph --
    rebuilds a glyph's appearance from, so the field list exists once.  The
    inline-math flag is not among them: only a plain glyph carries it."""
    return {
        "scale_idx": d.get("scale_idx", DEFAULT_SCALE_IDX),
        "bold": d.get("bold", False),
        "superscript_level": d.get("superscript_level", 0),
        "subscript_level": d.get("subscript_level", 0),
        "family": d.get("family"),
        "layout_mode": d.get("layout_mode", "margin"),
        "color": d.get("color"),
        "align": d.get("align"),
        "size_pt_override": d.get("size_pt_override"),
        "underline": d.get("underline"),
        "box": d.get("box"),
        "bullet": d.get("bullet"),
        "bullet_size": d.get("bullet_size"),
        "shape": d.get("shape"),
        "indent": d.get("indent"),
        "list_depth": d.get("list_depth"),
        "list_label": d.get("list_label"),
        "list_right": d.get("list_right", 0),
        "list_hang": d.get("list_hang", 0),
    }


def _unknown_atom_glyph_from_dict(d):
    """Build an UnknownAtomGlyph preserving ``d``'s original payload
    (finding #8, 2026-09-02 audit).  Extracts the same plain-glyph-shaped
    fields every recognised-atom branch in glyph_from_dict below already
    extracts for cosmetic layout (size, colour, decorations) -- the atom's
    real content cannot be reconstructed, but its position, formatting and
    complete original dict are preserved losslessly.  Shared by every
    recognised-key branch's except clause and by the final unrecognised-key
    fallback, so this extraction exists exactly once rather than being
    duplicated at each of those six call sites."""
    return UnknownAtomGlyph(d, **_glyph_style_kwargs(d))


def glyph_from_dict(d):
    """
    Build a Glyph from a dict produced by glyph_to_dict.  Defensive
    against missing or out-of-range fields: clamps via the same
    Glyph.__init__ logic, fills defaults for absent keys.  Raises
    ValueError only when the dict lacks the mandatory `char` field
    or carries a non-string char.

    If the dict carries a 'math_structure' field, a MathContainer
    is built around the deserialised structure.  Failure to
    deserialise the structure does NOT raise -- the load falls back
    to a plain Glyph carrying the sentinel char.  This keeps Open
    tolerant of corrupted or future-format math atoms while still
    preserving the rest of the document.
    """
    if not isinstance(d, dict):
        raise ValueError(f"glyph entry is not a dict: {type(d).__name__}")
    char = d.get("char")
    if not isinstance(char, str) or len(char) == 0:
        raise ValueError("glyph dict missing or empty 'char' field")
    # A lone surrogate (U+D800..U+DFFF) is a valid Python str element but cannot
    # be UTF-8 encoded, so a document carrying one loads here yet can never be
    # persisted by the atomic writer (which encodes UTF-8).  Reject it at this
    # load boundary -- the single funnel every glyph passes through -- so a
    # malformed payload fails cleanly with a clear reason instead of producing a
    # document that loads but can never be saved.  No reversible-escaping policy
    # is used because the model has no legitimate source of lone surrogates.
    if any(0xD800 <= ord(_c) <= 0xDFFF for _c in char):
        raise ValueError("glyph 'char' contains an unencodable lone surrogate")

    # Equation cross-reference branch.  An 'eq_ref' field marks an
    # EquationRefGlyph; rebuild it from the target equation's key.  A malformed
    # or missing key falls through to a plain Glyph so the rest of the document
    # still loads.
    er = d.get("eq_ref")
    if isinstance(er, str) and er:
        return EquationRefGlyph(_tex_safe_key(er), **_glyph_style_kwargs(d))

    # Citation atom branch.  A 'cite_key' field marks a CitationGlyph;
    # rebuild it directly (the key is a short alphanumeric string).  A
    # malformed or missing key falls through to a plain Glyph so the
    # rest of the document still loads.  The key is canonicalized through
    # _tex_safe_key (finding P2-M5, 2026-09-02 audit) so a key carrying
    # TeX-syntactic characters -- loaded from a hand-edited or corrupted
    # file -- can never reach \nocite/\bibitem emission unescaped.
    ck = d.get("cite_key")
    if isinstance(ck, str) and ck:
        return CitationGlyph(_tex_safe_key(ck), **_glyph_style_kwargs(d),
                             **_citation_kwargs(d, _tex_safe_key(ck)))

    # Math atom branch.
    if "math_structure" in d:
        try:
            # N-01 (2026-09-11 audit) fix: relocated to glyph_codecs,
            # imported here (lazily, at this exact point) rather than at
            # this module's own top level -- see glyph_codecs.py's own
            # docstring for why eager would reintroduce a real circular
            # import.
            from .glyph_codecs import decode_math_structure
            return decode_math_structure(d)
        except Exception:
            # A corrupted or future-shape math_structure payload no longer
            # silently degrades to a plain glyph and gets permanently
            # destroyed on the next save (finding #8, 2026-09-02 audit) --
            # it is preserved verbatim in an UnknownAtomGlyph instead, so
            # the document keeps opening and this atom round-trips
            # losslessly until a build that can parse it comes along.
            return _unknown_atom_glyph_from_dict(d)

    # Figure atom branch.  A 'figure' field marks a FigureContainer;
    # rebuild the Figure via draw_model and wrap it.  Failure to
    # deserialise is preserved verbatim in an UnknownAtomGlyph rather than
    # discarded (finding #8, 2026-09-02 audit) -- the same tolerance as the
    # math branch.  The local import keeps the one-way dependency clean
    # (draw_model does not import models) and keeps models.py importable
    # without draw_model.
    #
    # The import sits OUTSIDE the tolerance block on purpose (2026-09-07
    # audit, D-01): ``monolith_core.draw_model`` is the ONE home of ``Figure``
    # -- the same path commands / figure_editor / page_view / math_render /
    # table_model / float_layer resolve it from -- and a missing or broken
    # subsystem module is a programmer error that must surface.  Swallowing
    # it here demoted EVERY figure atom in EVERY loaded document to an
    # UnknownAtomGlyph with no error, indistinguishable from a corrupt
    # payload.  Only the payload's own deserialisation is tolerated.
    #
    # N-01 (2026-09-11 audit) fix: the FigureContainer-building logic
    # relocated to glyph_codecs.decode_figure, but the ``from .draw_model
    # import Figure`` line stays right here, textually outside the
    # try/except below, exactly as before -- moving it into decode_figure
    # itself would have placed it inside glyph_from_dict's own try (since
    # decode_figure's CALL is what the try wraps), silently reintroducing
    # the exact swallowing this comment says must not happen. Confirmed by
    # a real regression test: simulating a broken draw_model import raised
    # ImportError straight through this exact structure, uncaught. Figure
    # is imported here and passed to decode_figure rather than re-imported
    # inside it, so this discipline lives in exactly one place.
    if "figure" in d:
        from .draw_model import Figure
        from .glyph_codecs import decode_figure
        try:
            return decode_figure(d, Figure)
        except Exception:
            # Preserved verbatim, not discarded (finding #8, 2026-09-02
            # audit) -- see the math_structure branch above.
            return _unknown_atom_glyph_from_dict(d)

    # Media atom branch. A 'media' field marks a MediaContainer; rebuild the
    # ImageStructure (over an ImageObject) and wrap it. decode_media is imported
    # lazily from glyph_codecs at the identical point in control flow the other
    # structured branches use, preserving this module's deferred-import
    # discipline (N-01). Failure to deserialise is preserved verbatim in an
    # UnknownAtomGlyph rather than discarded (finding #8, 2026-09-02 audit) --
    # the same tolerance as the figure branch.
    if "media" in d:
        from .glyph_codecs import decode_media
        try:
            return decode_media(d)
        except Exception:
            return _unknown_atom_glyph_from_dict(d)

    # Table atom branch.  A 'table' field marks a TableContainer; rebuild the
    # TableModel via table_model and wrap it.  Failure to deserialise is
    # preserved verbatim in an UnknownAtomGlyph rather than discarded
    # (finding #8, 2026-09-02 audit) -- the same tolerance as the math and
    # figure branches.  The local import keeps the one-way dependency clean
    # (table_model does not import models) and keeps models.py importable
    # without table_model.
    #
    # N-01 (2026-09-11 audit) fix: rebuild relocated to glyph_codecs; see
    # decode_math_structure's own comment above.
    if "table" in d:
        try:
            from .glyph_codecs import decode_table
            return decode_table(d)
        except Exception:
            # Preserved verbatim, not discarded (finding #8, 2026-09-02
            # audit) -- see the math_structure branch above.
            return _unknown_atom_glyph_from_dict(d)

    # Latex block branch.  A 'latex_block' field marks a LatexBlockContainer;
    # rebuild the LatexBlock -- which lives in model_document (the CONTENT tier,
    # alongside Figure / TableModel) -- and wrap it.  The import is LOCAL,
    # mirroring the figure/table/text_box branches, so model_atoms need not
    # import model_document at module load (which would invert the model tier's
    # dependency order) while the name is still available here at call time.
    # A genuine DESERIALISATION failure (a malformed inner dict) is preserved
    # verbatim in an UnknownAtomGlyph rather than discarded (finding #8,
    # 2026-09-02 audit), the same tolerance as the math/figure/table
    # branches; a programmer error such as a missing import is NOT swallowed --
    # it surfaces instead of silently degrading the block.
    #
    # N-01 (2026-09-11 audit) fix: rebuild relocated to glyph_codecs; see
    # decode_math_structure's own comment above. The narrower exception
    # tuple below is unchanged and still deliberate.
    if "latex_block" in d:
        try:
            from .glyph_codecs import decode_latex_block
            return decode_latex_block(d)
        except (ValueError, TypeError, KeyError):
            # Preserved verbatim, not discarded (finding #8, 2026-09-02
            # audit) -- see the math_structure branch above.  The narrower
            # exception tuple is deliberate and unchanged: a programmer
            # error such as a missing import must still surface, not be
            # swallowed into an UnknownAtomGlyph.
            return _unknown_atom_glyph_from_dict(d)

    # Text box branch.  A 'text_box' field marks a TextBoxContainer; rebuild the
    # TextBoxModel via text_box_model and wrap it.  Failure to deserialise is
    # preserved verbatim in an UnknownAtomGlyph rather than discarded
    # (finding #8, 2026-09-02 audit) -- the same tolerance as the
    # math/figure/table/latex_block branches.  The local import keeps the
    # one-way dependency clean (text_box_model does not import models) and
    # keeps models.py importable without text_box_model.
    #
    # N-01 (2026-09-11 audit) fix: rebuild relocated to glyph_codecs; see
    # decode_math_structure's own comment above.
    if "text_box" in d:
        try:
            from .glyph_codecs import decode_text_box
            return decode_text_box(d)
        except Exception:
            # Preserved verbatim, not discarded (finding #8, 2026-09-02
            # audit) -- see the math_structure branch above.
            return _unknown_atom_glyph_from_dict(d)

    # Footnote branch: a 'footnote' field marks a FootnoteContainer, rebuilt
    # via glyph_codecs (lazily, as every atom branch is); a note that cannot
    # be rebuilt is preserved verbatim, never discarded.
    if "footnote" in d:
        try:
            from .glyph_codecs import decode_footnote
            return decode_footnote(d)
        except Exception:
            return _unknown_atom_glyph_from_dict(d)

    # Margin-note branch: a 'margin_note' field marks a MarginNoteContainer,
    # rebuilt and preserved exactly as a footnote is.
    if "margin_note" in d:
        try:
            from .glyph_codecs import decode_margin_note
            return decode_margin_note(d)
        except Exception:
            return _unknown_atom_glyph_from_dict(d)

    # An already-preserved UnknownAtomGlyph, reloaded on a later open, must
    # rebuild itself from its own 'unknown_atom' marker -- otherwise the
    # payload survives exactly one save (the marker key itself is not a
    # plain field, so it is preserved once) but is lost on the SECOND
    # round-trip, once this dict is loaded again and re-saved without the
    # marker ever being recognised on the way back in.  Unwraps exactly one
    # level: source_dict becomes the true original nested payload, not the
    # outer wrapper, so repeated load/save cycles stay stable rather than
    # nesting one 'unknown_atom' layer deeper each time.
    if "unknown_atom" in d and isinstance(d["unknown_atom"], dict):
        return _unknown_atom_glyph_from_dict(d["unknown_atom"])

    # An atom dict carrying a key that is neither a plain-glyph field nor
    # any special key this build recognises is a genuinely future/unknown
    # atom format (finding #8, 2026-09-02 audit) -- as opposed to the
    # overwhelming common case reaching this point, an ordinary plain
    # character glyph, whose keys are a subset of _PLAIN_GLYPH_FIELDS.
    # Preserving it verbatim (rather than silently building a plain Glyph
    # from only the fields this build happens to recognise) is what makes
    # the round-trip lossless for a kind of atom this build has never even
    # heard of, not just for ones whose reconstruction merely failed above.
    if set(d) - _PLAIN_GLYPH_FIELDS - _SPECIAL_GLYPH_KEYS:
        return _unknown_atom_glyph_from_dict(d)

    return Glyph(char, math=d.get("math", False),
                 math_display=d.get("math_display", False),
                 italic_correction=d.get("italic_correction"),
                 url=d.get("url", 0),
                 vertical=_vertical_from_dict(d),
                 **_glyph_style_kwargs(d))


def _indent_mark(value):
    """A glyph's paragraph indent mark (Glyph.indent): True, False, a
    finite number of points (a float), or None for anything else."""
    if value is True or value is False:
        return value
    if type(value) in (int, float):
        value = float(value)
        if math.isfinite(value):
            return value
    return None


def style_template_dict(g):
    """The serialised form ``g`` lends its style to new glyphs by (a
    replacement's characters, each built from it): ``glyph_to_dict(g)``
    without the vertical material it holds (Glyph.vertical) -- that is the
    glyph's own content, the space its source sets there, not a style, and
    a copy of it on every new glyph would set it once per glyph."""
    d = glyph_to_dict(g)
    d.pop("vertical", None)
    return d


def holds_paragraph_settings(g):
    """Whether ``g`` is a glyph that holds its paragraph's overrides
    (vertical_list.paragraph_settings of its Glyph.vertical) when it is the
    first such glyph of its paragraph: a plain glyph -- a character, not an
    atom, whose serialised form keeps no vertical material -- that is no
    hard break or page break.  The one rule an importer places a
    paragraph's overrides by and the flow reads them by."""
    return type(g) is Glyph and not (g.is_newline() or g.is_page_break())


def _vertical_from_dict(d):
    """The vertical material a serialised plain glyph ``d`` carries
    (Glyph.vertical), None when it carries none -- or one this build cannot
    read: a malformed value degrades to the document's own spacing, as an
    out-of-range value of any other field degrades to its default."""
    data = d.get("vertical")
    if data is None:
        return None
    try:
        return _material_from_json(data)
    except (ValueError, TypeError):
        return None


# Keys that mark a serialised glyph as a STRUCTURED atom rather than a plain
# character.  Mirrors exactly the branch keys glyph_from_dict dispatches on
# (math_structure / figure / table / latex_block / text_box / eq_ref /
# cite_key) plus the equation-numbering metadata that rides on a numbered math
# glyph, plus 'unknown_atom' (finding #8, 2026-09-02 audit): the marker
# glyph_to_dict stores an UnknownAtomGlyph's preserved original payload
# under.  A glyph carrying any of these serialises on its own and never
# merges into a run, because its structure is per-instance and must not be
# shared -- 'unknown_atom' belongs here for exactly that reason: an
# unmarked re-emission of an unrecognised atom's dict would satisfy
# _is_plain_glyph_dict's disjointness check (its own top-level keys are, by
# definition, not already in this set) and glyphs_to_entries would silently
# coalesce it into an adjacent plain-text run, corrupting the very payload
# this fix exists to preserve.
_SPECIAL_GLYPH_KEYS = frozenset((
    "math_structure", "figure", "table", "latex_block", "text_box",
    "eq_ref", "cite_key", "cite_keys", "cite_command", "cite_star",
    "cite_prenote", "cite_postnote", "eq_key", "eq_numbered",
    "unknown_atom", "media", "footnote", "margin_note",
))

# The complete set of plain-glyph field names -- derived directly from
# Glyph.__slots__ rather than re-typed by hand, so it cannot drift out of
# sync if a field is ever added to or removed from Glyph.  Used by
# glyph_from_dict's final fallback (finding #8, 2026-09-02 audit) to detect
# a dict carrying some key that is neither a plain field nor an already
# -recognised special key -- the signature of a genuinely future atom
# format this build has never heard of, as opposed to the overwhelming
# common case of an ordinary character glyph.
_PLAIN_GLYPH_FIELDS = frozenset(Glyph.__slots__)


def existing_eq_keys(doc):
    """Every eq_key already present among ``doc``'s numbered equations,
    across all pages -- used to detect a paste, or a load, that would
    duplicate an equation's identity (finding P2-H1, 2026-09-02 audit).
    Reuses monolith_core.equation_numbering.iter_document_glyphs (the same
    reading-order traversal ToggleEquationNumberCommand and the export path
    already rely on) rather than a new one.

    Relocated here from monolith_qt.commands (RQ-M1, Phase 2 audit): this
    logic is Qt-free and PasteCommand was its only caller purely because
    paste-time deduplication happened to be written in the Qt command
    layer, not because it needs anything Qt-specific. Document.from_dict
    needs the identical check at load time and cannot reach into
    monolith_qt (core never imports Qt), so the natural, single home for
    both callers is here, beside the concrete glyph types
    (MathContainer, EquationRefGlyph) it already depends on --
    equation_numbering.py itself deliberately imports neither, to stay a
    duck-typed leaf, so it could not have hosted this instead."""
    return {
        g.eq_key for g in _equation_numbering.iter_document_glyphs(doc.pages)
        if isinstance(g, MathContainer) and g.eq_numbered and g.eq_key
    }


def remint_duplicate_equation_keys(glyphs, existing):
    """remint_duplicate_equation_keys_steps run to its end (see there)."""
    return drive(remint_duplicate_equation_keys_steps(glyphs, existing))


def remint_duplicate_equation_keys_steps(glyphs, existing):
    """Mint a fresh identity for any numbered equation in ``glyphs`` whose
    eq_key collides with one already in ``existing``, and remap any
    EquationRefGlyph IN THE SAME ``glyphs`` LIST that pointed at the
    original key, so an internal cross-reference stays self-consistent
    (finding P2-H1, 2026-09-02 audit).

    ``existing`` is the caller's own already-claimed keys -- any container
    answering ``key in existing`` (it is only ever asked that, never
    iterated, copied or mutated); the keys this call claims are kept in a
    set of its own as processing proceeds.  PasteCommand passes the TARGET
    document's keys, as they stand BEFORE the pasted glyphs are inserted:
    the page view's numbering registry when there is a page view (asked
    key by key, so a paste never walks the document), else
    ``existing_eq_keys(doc)``. Document.from_dict
    passes an empty set, since every equation in a freshly-loaded document
    is new and only collisions AMONG THEM need catching (RQ-M1, Phase 2
    audit) -- _tex_safe_key, which a loaded eq_key passes through in
    glyph_from_dict, is a pure filter with no disambiguation of its own
    (its own docstring says uniqueness is the caller's job), and nothing
    downstream repairs a resulting collision: equation_numbering.assign_
    numbers' documented 'first occurrence wins' rule (keys "should" be
    unique uuids) silently drops the second equation's number and every
    reference meant for it resolves to the first equation instead.

    A fresh key is minted by clearing eq_key from the glyph's own dict and
    re-decoding it through glyph_from_dict -- MathContainer's constructor
    already auto-mints a fresh uuid whenever eq_numbered is True and eq_key
    is falsy (the identical path every brand-new numbered equation already
    goes through), so no new minting logic is introduced here.

    RQ-M1 (Phase 2 audit) also fixed a real gap in this function's own
    loop: the original (paste-only) version added a glyph's key to
    ``existing`` ONLY on the branch that reminted it, so two never-before
    -seen equations that collide with EACH OTHER -- never against a
    pre-existing document -- passed each other unnoticed; the second
    silently kept the first's key with no repair. Every processed
    numbered equation's FINAL key, reminted or not, is now added, so a
    batch with its own internal collision is caught the same way a
    collision against ``existing``'s starting contents already was --
    which was also a latent gap for pasting more than one colliding
    equation in a single selection, not only for load.

    Only a genuine collision is remapped. A selection or document with no
    colliding numbered equations is still returned as a NEW list (never
    the input object), a plain, safe contract for a function that already
    rebuilds some of its entries.

    A step generator (monolith_core.resumable) whose value is that list: it
    pauses every ITEM_STRIDE glyphs of each of its two passes, so a bulk
    paste remints a run of any length a slice at a time;
    remint_duplicate_equation_keys runs it straight through.  The passes
    are remint_duplicate_equation_keys_in_place_steps's, over a copy of
    ``glyphs``."""
    out = list(glyphs)
    yield from remint_duplicate_equation_keys_in_place_steps([out], existing)
    return out


def remint_duplicate_equation_keys_in_place_steps(lists, existing):
    """remint_duplicate_equation_keys_steps's two passes (see there) over a
    glyph run held as consecutive lists -- ``lists``, read in order as one
    run -- writing each reminted equation and remapped reference into the
    list holding it, in place: the run a bulk paste prepares is held as its
    provisional pages' lists (monolith_core.bulk_paste), and the caller owns
    them.  Every glyph is decided exactly as in one flat list.  A step
    generator pausing every ITEM_STRIDE glyphs of each pass; its value is
    the remap, ``{old key: new key}``."""
    claimed = set()
    remap = {}
    walked = 0
    for glyphs in lists:
        for i, g in enumerate(glyphs):
            walked += 1
            if not walked % ITEM_STRIDE:
                yield
            if isinstance(g, MathContainer) and g.eq_numbered and g.eq_key:
                if g.eq_key in claimed or g.eq_key in existing:
                    old_key = g.eq_key
                    d = glyph_to_dict(g)
                    d.pop("eq_key", None)
                    try:
                        g = glyph_from_dict(d)
                    except Exception:
                        continue
                    glyphs[i] = g
                    remap[old_key] = g.eq_key
                claimed.add(g.eq_key)
    if not remap:
        return remap
    walked = 0
    for glyphs in lists:
        for i, g in enumerate(glyphs):
            walked += 1
            if not walked % ITEM_STRIDE:
                yield
            if isinstance(g, EquationRefGlyph) and g.eq_key in remap:
                d = glyph_to_dict(g)
                d["eq_ref"] = remap[g.eq_key]
                try:
                    glyphs[i] = glyph_from_dict(d)
                except Exception:
                    pass
    return remap


def _is_plain_glyph_dict(d):
    """True iff a serialised glyph dict is a PLAIN character glyph: a dict whose
    'char' is a string and which carries none of the structured-atom keys.  Only
    plain glyphs are eligible to be coalesced into (or expanded from) a run."""
    return (isinstance(d, dict)
            and isinstance(d.get("char"), str)
            and _SPECIAL_GLYPH_KEYS.isdisjoint(d))


def entry_glyph_count(entry):
    """The number of logical glyphs a serialised persistence ENTRY expands to.

    A plain-glyph entry expands to len(char) glyphs -- one per character in its
    (possibly multi-character, run-encoded) 'char' string.  Every other entry --
    a structured atom, or a malformed entry -- is a single logical glyph.  Used
    by resource validation to charge a run's TRUE glyph count against the caps
    before the run is ever expanded, so a compact payload cannot smuggle an
    over-cap glyph population past the glyph limit."""
    if _is_plain_glyph_dict(entry):
        return len(entry["char"])
    return 1


def nested_entry_glyph_count(entry):
    """The glyph count ``entry_glyph_count`` would report for ``entry``, or
    ``None`` when ``entry`` is not glyph-shaped at all.

    DP-M-01 (2026-09-12 audit fix): resource validation's general nested
    walker (in model_document.py) descends every dict/list in a loaded
    document to charge structure nodes, string characters, math nodes, and
    rich cells -- but never the glyph budget, since it has no reason to
    single out any specific field name a Glyph-bearing list might be
    stored under (a text box's body_runs, a Fraction's numerator /
    denominator, and so on -- an open-ended, growing set spread across
    several structure classes).  A compact run entry nested under ANY such
    field therefore smuggled its full expanded glyph count past
    max_total_glyphs entirely: reproduced with a text box's body_runs
    holding a single {"char": <20,000 characters>} entry (accepted
    outright under a 10-glyph policy), and with a Fraction's numerator
    holding 15 individually-serialised one-character glyph dicts (also
    accepted, showing the gap is not specific to run-coalescing).

    Rather than hand-enumerate every field name a glyph list can appear
    under -- necessarily incomplete today and prone to the exact drift
    this finding is about the moment a new one is added -- this reuses
    entry_glyph_count's own plain-glyph-run SHAPE recognition (a "char"
    string with none of the structured-atom marker keys), checked against
    whatever dict the walker is CURRENTLY visiting, regardless of which
    field produced it.  A dict that does not match that shape (anything
    else in the document, including a structured atom nested inside a
    glyph list) returns None here and is left to the walker's existing
    structure/math/rich-cell accounting, which already bounds it
    separately."""
    if _is_plain_glyph_dict(entry):
        return len(entry["char"])
    return None


def glyph_runs(glyphs):
    """Yield the persistence RUNS of the glyph sequence ``glyphs``, in order, as
    ``(start, stop, first, plain)`` tuples -- the runs ``glyph_run_steps``
    finds, without its pause points.  See there."""
    for run in glyph_run_steps(glyphs):
        if run is not None:
            yield run


def glyph_run_steps(glyphs):
    """Yield the persistence RUNS of the glyph sequence ``glyphs``, in order, as
    ``(start, stop, first, plain)`` tuples -- the one place the coalescing rule
    of the run encoding is decided -- and None at a pause point every
    ITEM_STRIDE glyphs (monolith_core.resumable: STRIDES), so a caller that
    serialises a page a slice at a time (glyphs_to_entries_steps) can pause
    inside a run of any length.

    A run is a maximal span ``glyphs[start:stop]`` of consecutive PLAIN glyphs
    whose ``glyph_to_dict`` output is identical apart from the 'char' field;
    such a run has ``plain`` True.  Every structured atom (math, figures,
    tables, latex blocks, text boxes, references, citations, notes) is a run of
    its own, ``stop == start + 1``, with ``plain`` False.  ``first`` is the
    ``glyph_to_dict`` output of the run's first glyph -- for a structured atom,
    its complete entry.

    Because whether two neighbouring glyphs share a run depends on those two
    glyphs alone (their dicts minus 'char' are equal, and both are plain), the
    runs of any contiguous window of a sequence are exactly the sequence's own
    runs cut at the window's edges: a page's runs are the same whether they
    are computed over the page alone or over a longer sequence holding it."""
    start = 0
    first = None   # glyph_to_dict of the open run's first glyph
    key = None     # that dict without 'char' for a plain run; None otherwise
    count = 0      # glyphs consumed so far
    for i, g in enumerate(glyphs):
        count = i + 1
        if not count % ITEM_STRIDE:
            yield None
        d = glyph_to_dict(g)
        if _is_plain_glyph_dict(d):
            k = {f: v for f, v in d.items() if f != "char"}
        else:
            k = None
        if first is not None and k is not None and k == key:
            continue
        if first is not None:
            yield (start, i, first, key is not None)
        start, first, key = i, d, k
    if first is not None:
        yield (start, count, first, key is not None)


def glyph_run_text(glyphs):
    """The 'char' text of a plain run made of ``glyphs``: their characters,
    concatenated in order."""
    return "".join([g.char for g in glyphs])


def glyph_run_entry(first, text):
    """The persistence ENTRY of a plain run: a fresh copy of the run's first
    glyph dict ``first`` with its 'char' replaced by the run's whole ``text``
    (``glyph_run_text``) -- the shared attribute dict with a multi-character
    'char'.  The copy keeps ``first``'s key order, so the entry serialises
    exactly as the first glyph's own dict would apart from the text."""
    entry = dict(first)
    entry["char"] = text
    return entry


def glyphs_to_entries(glyphs):
    """Serialise a list of Glyphs to persistence ENTRIES, coalescing maximal
    spans of consecutive PLAIN glyphs that share identical formatting into a
    single run entry -- the shared attribute dict with a multi-character 'char'.

    Structured atoms (math, figures, tables, latex blocks, text boxes,
    references, citations) always serialise on their own via glyph_to_dict,
    exactly as before.  The encoding is lossless: because a run only merges
    glyphs whose glyph_to_dict output is identical apart from the single
    character, expanding a run reproduces each original glyph's canonical
    glyph_to_dict / glyph_from_dict round-trip exactly (see glyphs_from_entries).

    The runs come from ``glyph_run_steps`` and each plain run's entry from
    ``glyph_run_entry`` / ``glyph_run_text``, so the run encoding is decided
    in exactly one place.  glyphs_to_entries_steps run to its end.
    """
    return drive(glyphs_to_entries_steps(glyphs))


def glyphs_to_entries_steps(glyphs):
    """glyphs_to_entries as a step generator (monolith_core.resumable): it
    pauses every ITEM_STRIDE glyphs, inside a run as between runs, and its
    value is the entries.  ``glyphs`` is read once, into a list of its own,
    before the first pause."""
    glyphs = list(glyphs)
    entries = []
    for run in glyph_run_steps(glyphs):
        if run is None:
            yield
            continue
        start, stop, first, plain = run
        if plain:
            entries.append(
                glyph_run_entry(first, glyph_run_text(glyphs[start:stop])))
        else:
            entries.append(first)
    return entries


def glyphs_from_entries(entries):
    """Expand persistence ENTRIES into a flat list of Glyphs.

    A plain-glyph entry whose 'char' holds more than one character expands to
    one Glyph per character, each rebuilt through glyph_from_dict so every
    per-character tolerance (empty / lone-surrogate rejection, field defaults
    and clamps) applies exactly as it does for a single glyph.  Every other
    entry -- a structured atom, or a legacy one-character glyph -- yields a
    single glyph via glyph_from_dict.  The reader is therefore tolerant of BOTH
    the run-encoded form and the legacy one-dict-per-glyph form with no special
    case: a legacy plain glyph simply has a one-character 'char' and expands to
    itself, and glyph_from_dict remains the single construction path.

    DP-N-01 (audit fix): each entry is decoded independently. glyph_from_dict
    already falls back to an UnknownAtomGlyph for a recognised structured
    kind whose own from_dict raises, but it still RAISES ValueError outright
    for a plain-glyph-shaped entry missing/carrying a non-string 'char' (by
    its own documented contract) -- and this function previously had no
    boundary of its own, so that one raise propagated out of the whole
    call, discarding every glyph already built from the entries before it
    and every one still to come after it. A single invalid run entry was
    silently destroying its entire neighbouring rich stream on the very
    next save. Wrapping each entry's own decode preserves every valid
    sibling; the bad entry becomes an UnknownAtomGlyph carrying its
    original dict verbatim, exactly like a corrupted top-level atom
    already does, rather than vanishing."""
    glyphs = []
    for entry in entries:
        try:
            if _is_plain_glyph_dict(entry) and len(entry["char"]) > 1:
                per = dict(entry)
                for ch in entry["char"]:
                    per["char"] = ch
                    glyphs.append(glyph_from_dict(per))
            else:
                glyphs.append(glyph_from_dict(entry))
        except Exception:
            if isinstance(entry, dict):
                glyphs.append(_unknown_atom_glyph_from_dict(entry))
    return glyphs


class FloatingObject:
    """
    A free-placed document object: a wrapped content atom positioned by
    absolute, page-relative coordinates that the FlowEngine never sees.

    A FloatingObject lives in ``Page.floats`` (a list PARALLEL to
    ``Page.glyphs``), not in the glyph stream, so ``layout.FlowEngine`` is
    wholly unaffected -- text flows exactly as before and the float is
    painted on an overlay above it.  Position and size are stored in
    DOCUMENT POINTS relative to the owning page's top-left (origin
    top-left, +x right, +y down); the view converts to pixels at paint
    time and the exporter converts to page coordinates.  This is the one
    canonical float space; conversion happens only at those two edges.

    ``content`` is any ``Glyph`` the document model already understands --
    in practice one of the container glyphs (``MathContainer``,
    ``FigureContainer``, ``TableContainer``) wrapping a structure that
    exposes ``draw()`` / ``to_latex()``.  Storing a ``Glyph`` means the
    float reuses ``glyph_to_dict`` / ``glyph_from_dict`` verbatim for
    serialisation and the existing paint / in-place-edit routing for
    rendering and editing -- so no per-content-type code lives here, and a
    new floatable atom is added by making it a container glyph, never by
    editing this class.

    Edits are REPLACE-ON-COMMIT: ``moved_to`` / ``with_z`` each return
    a NEW ``FloatingObject`` that
    shares the same ``content``.  A drag or resize therefore swaps one
    object into ``Page.floats`` as a single undo step, and the shallow-copy
    undo snapshot stays correct by construction -- the same discipline the
    glyph stream and figure-resize already rely on.  Treat an instance as a
    value object: never mutate its fields in place.
    """
    __slots__ = ("content", "x_pt", "y_pt", "w_pt", "h_pt", "z", "rot")

    # Smallest legal extent in document points.  A resize can never drive a
    # float to zero / negative size (which would make it un-selectable and
    # break the export coordinate math).  Defensive clamp, not a UX value.
    MIN_EXTENT_PT = 1.0

    def __init__(self, content, x_pt, y_pt, w_pt, h_pt, z=0, rot=0.0):
        # content is the document model's atom unit (a Glyph).  Stored as-is
        # so models.py needs no import of the content modules; the concrete
        # type is enforced where floats are created (the insert command).
        self.content = content
        # Geometry must be FINITE.  A NaN or Infinity coordinate is meaningless,
        # serialises to the non-standard JSON tokens NaN / Infinity, and poisons
        # every downstream layout and export computation.  Reject it here at the
        # single funnel all floats pass through -- construction, and therefore
        # every replace-on-commit copy and every from_dict load -- so a
        # non-finite value can never enter the model or a saved document.  The
        # MIN_EXTENT clamp on width/height is preserved unchanged for the finite
        # case, so a valid float constructs exactly as before.
        x_pt = float(x_pt)
        y_pt = float(y_pt)
        w_pt = float(w_pt)
        h_pt = float(h_pt)
        if not (math.isfinite(x_pt) and math.isfinite(y_pt)
                and math.isfinite(w_pt) and math.isfinite(h_pt)):
            raise ValueError("FloatingObject geometry must be finite")
        self.x_pt = x_pt
        self.y_pt = y_pt
        self.w_pt = max(self.MIN_EXTENT_PT, w_pt)
        self.h_pt = max(self.MIN_EXTENT_PT, h_pt)
        self.z = int(z)
        # Rotation about the float's centre, DEGREES clockwise, normalised to
        # [0, 360).  Rotation is a placement property (the whole object turns
        # as a unit) so it lives here, not in the wrapped content -- a drawing
        # rotates cleanly, and editable content simply never sets it.  Stored
        # canonically so serialisation and equality are deterministic.
        #
        # Finding I-06 (2026-09-04 audit): the former `float(rot) % 360.0`
        # let both NaN and +/-Infinity through as a live self.rot value --
        # neither raises inside the modulo (Python's float `%` returns nan
        # for both `nan % 360.0` and `inf % 360.0` rather than raising), so
        # the old `except (TypeError, ValueError)` branch, which only ever
        # catches a non-numeric `rot`, never ran for either case.  Routing
        # the coercion through finite_or FIRST means the modulo only ever
        # sees an already-finite float, and a malformed/non-finite `rot`
        # degrades to 0.0 exactly as a non-numeric one always has.
        self.rot = finite_or(rot, 0.0) % 360.0

    # ---- replace-on-commit edit helpers (each returns a NEW instance) ----

    def moved_to(self, x_pt, y_pt):
        """A copy at a new page-relative position; same content / size / z /
        rotation."""
        return FloatingObject(self.content, x_pt, y_pt,
                              self.w_pt, self.h_pt, self.z, self.rot)

    def with_z(self, z):
        """A copy at a new z-order; same content / position / size / rot."""
        return FloatingObject(self.content, self.x_pt, self.y_pt,
                              self.w_pt, self.h_pt, z, self.rot)

    def rotated_to(self, rot):
        """A copy at a new rotation (degrees, normalised in __init__); same
        content / position / size / z."""
        return FloatingObject(self.content, self.x_pt, self.y_pt,
                              self.w_pt, self.h_pt, self.z, rot)

    # ---- flow exclusion (what the FlowEngine wraps text around) ----

    def flow_exclusion_box(self):
        """The ``(x_pt, y_pt, w_pt, h_pt)`` page-relative rectangle the flow
        engine should exclude for this float -- the region text must not paint
        behind.  A float wraps text around what is PAINTED, so when the wrapped
        atom reports an ink sub-rectangle (a figure whose drawing sits inside a
        margin) the exclusion is that ink mapped into this float's box; text
        then keeps its clearance from the drawing, not from the empty frame.

        Content-agnostic by construction: the atom answers ``ink_extent_norm``
        polymorphically (the base atom returns None = fills the box), so this
        method never learns a content type and a new floatable atom opts in by
        overriding that hook -- honouring FloatingObject's "no per-content-type
        code" contract.  The full stored box is returned unchanged (identical to
        the previous behaviour) when the atom fills its box, when the float is
        rotated (an axis-aligned ink crop is not meaningful under rotation --
        rotation-aware containment stays the margin clamp's job), or on any
        fault -- so no existing float's wrap can regress."""
        full = (float(self.x_pt), float(self.y_pt),
                float(self.w_pt), float(self.h_pt))
        if self.rot:
            return full
        try:
            ext = self.content.ink_extent_norm()
        except Exception:
            return full
        if ext is None:
            return full
        try:
            nx0, ny0, nx1, ny1 = (float(ext[0]), float(ext[1]),
                                  float(ext[2]), float(ext[3]))
        except (TypeError, ValueError, IndexError):
            return full
        if nx1 <= nx0 or ny1 <= ny0:
            return full
        x = float(self.x_pt) + nx0 * float(self.w_pt)
        y = float(self.y_pt) + ny0 * float(self.h_pt)
        w = (nx1 - nx0) * float(self.w_pt)
        h = (ny1 - ny0) * float(self.h_pt)
        if w <= 0.0 or h <= 0.0:
            return full
        return (x, y, w, h)

    # ---- serialisation (reuses the shared glyph dispatch for content) ----

    def to_dict(self):
        """A JSON-safe dict.  The wrapped content is serialised through the
        shared ``glyph_to_dict``, so any current or future container atom
        round-trips with no float-specific code.  ``rot`` is emitted ONLY when
        non-zero, so an unrotated float's dict is byte-identical to before
        rotation existed and documents written without it still load."""
        d = {
            "x_pt": float(self.x_pt),
            "y_pt": float(self.y_pt),
            "w_pt": float(self.w_pt),
            "h_pt": float(self.h_pt),
            "z": int(self.z),
            "content": glyph_to_dict(self.content),
        }
        if self.rot != 0.0:
            d["rot"] = float(self.rot)
        return d

    @classmethod
    def from_dict(cls, data):
        """Rebuild from ``to_dict`` output.  Defensive against missing or
        garbled scalars (clamped in ``__init__``).  Content is rebuilt via
        the shared ``glyph_from_dict`` (which itself falls back to a plain
        ``Glyph`` on a corrupt / future atom).  Raises ``ValueError`` only
        when the dict is structurally unusable, so the caller can skip one
        bad float without aborting the whole load."""
        if not isinstance(data, dict):
            raise ValueError("floating object data is not a dict")
        content_d = data.get("content")
        if not isinstance(content_d, dict):
            raise ValueError("floating object missing 'content' dict")
        content = glyph_from_dict(content_d)

        def _num(key, default):
            try:
                return float(data.get(key, default))
            except (TypeError, ValueError):
                return float(default)

        x_pt = _num("x_pt", 0.0)
        y_pt = _num("y_pt", 0.0)
        w_pt = _num("w_pt", cls.MIN_EXTENT_PT)
        h_pt = _num("h_pt", cls.MIN_EXTENT_PT)
        rot = _num("rot", 0.0)
        try:
            z = int(data.get("z", 0))
        except (TypeError, ValueError):
            z = 0
        return cls(content, x_pt, y_pt, w_pt, h_pt, z=z, rot=rot)


# The document-model compatibility facade imports this explicit contract.  Do
# not derive it from ``dir(model_atoms)``: that previously published imported
# modules, implementation helpers, and any future private top-level binding by
# accident.  Additions here are therefore deliberate API decisions and can be
# reviewed independently from internal refactors.
is_plain_glyph_dict = _is_plain_glyph_dict

__all__ = (
    # Page geometry and typography.
    "PAGE_W_PT", "PAGE_H_PT", "STANDARD_PAGE_SIZES", "PAGE_SIZE_DISPLAY",
    "DEFAULT_PAGE_SIZE", "CUSTOM_PAGE_SIZE",
    "PAGE_BORDER_THICKNESS_DEFAULT_PT", "normalise_page_border",
    "normalise_page_border_color", "PAGE_MARGIN_L_PT", "PAGE_MARGIN_R_PT",
    "PAGE_MARGIN_T_PT", "PAGE_MARGIN_B_PT", "PRINTABLE_WIDTH_PT",
    "PRINTABLE_HEIGHT_PT", "page_size_pt", "BODY_SIZE_PT",
    "BODY_LEADING_PT", "LINE_HEIGHT_FACTOR", "BP_PER_TEX_PT",
    "TOPSKIP_PT", "line_leading_pt", "LINESKIP_MIN_FACTOR",
    "line_advance_pt", "PARAGRAPH_GAP_PT", "DISPLAY_BELOW_SHORTSKIP_PT",
    "display_below_shortskip_pt", "DEFAULT_HORIZONTAL_ALIGN", "BLOCK_GAP_PT",
    "SECTION_GAP_PT", "SCALE_POINTS_PT", "DEFAULT_SCALE_IDX",
    "MAX_SUPERSCRIPT_LEVEL", "LATEX_SCALE_COMMANDS", "scale_idx_to_pt",
    # Runtime theme roles and canvas chrome.
    "MONOLITH_BG_BEIGE", "MONOLITH_VIEWPORT_DK", "MONOLITH_SHEET_WHITE",
    "MONOLITH_ACCENT_MAROON", "MONOLITH_BUTTON_CAMEL",
    "MONOLITH_PAGE_BORDER_PX", "STUDIO_BG_CHARCOAL_DEEP",
    "STUDIO_RIBBON_BG", "STUDIO_RIBBON_FG", "STUDIO_RIBBON_HOVER",
    "STUDIO_RIBBON_ACTIVE", "STUDIO_CANVAS_LIGHT_CHAR",
    "STUDIO_CANVAS_SHADOW", "STUDIO_TYPE_WHITE", "STUDIO_CARET_WHITE",
    "STUDIO_SELECTION_BG", "STUDIO_CARET_MIDNIGHT",
    "STUDIO_SIDEBAR_TAB_BG", "STUDIO_SIDEBAR_TAB_BORDER",
    "STUDIO_SIDEBAR_ARROW", "STUDIO_SIDEBAR_ARROW_HOT",
    "STUDIO_SIDEBAR_BG", "STUDIO_SIDEBAR_BUTTON_BG",
    "STUDIO_SIDEBAR_BUTTON_FG", "STUDIO_SIDEBAR_BUTTON_HOT",
    "STUDIO_FAINT", "STUDIO_FIELD_BG", "STUDIO_ACCENT",
    "OVERLEAF_FRAME_BG", "OVERLEAF_PAGE_BG", "OVERLEAF_PAGE_OUTLINE",
    "OVERLEAF_PAGE_SHADOW", "OVERLEAF_PAGE_SHADOW_DX",
    "OVERLEAF_PAGE_SHADOW_DY", "OVERLEAF_TOP_PADDING_PX",
    "OVERLEAF_SIDE_PADDING_PX", "OVERLEAF_PAGE_GAP_PX", "DOC_PAGE_BG",
    "DOC_TYPE", "DOC_CARET", "DOC_SELECTION", "refresh_runtime_colors",
    # Stream markers and semantic atoms.
    "LINE_BREAK_CHAR", "NEWLINE_BREAK_CHAR", "STRETCHED_LINE_BREAK_CHAR",
    "LINE_BREAK_CHARS", "LIST_DEPTHS", "LIST_LABELS", "LIST_RIGHT_LEVELS",
    "LIST_HANG_LEVELS", "typed_list_place", "TAG_PAGE_CHROME", "TAG_GLYPH",
    "TAG_CARET", "Glyph", "MathContainer", "CitationMetrics",
    "CitationGlyph", "EquationRefMetrics", "EquationRefGlyph",
    "FigureContainer", "ImageStructure", "MediaContainer", "TableContainer",
    "LatexBlockContainer", "TextBoxContainer", "UnknownAtomGlyph",
    "FootnoteContainer", "MarginNoteContainer", "FloatingObject",
    # Canonical wire and traversal helpers.
    "glyph_to_dict", "glyph_from_dict", "style_template_dict",
    "holds_paragraph_settings", "existing_eq_keys",
    "remint_duplicate_equation_keys", "remint_duplicate_equation_keys_steps",
    "remint_duplicate_equation_keys_in_place_steps", "entry_glyph_count",
    "nested_entry_glyph_count", "glyph_runs", "glyph_run_steps",
    "glyph_run_text", "glyph_run_entry", "glyphs_to_entries",
    "glyphs_to_entries_steps", "glyphs_from_entries",
    "is_plain_glyph_dict",
)


