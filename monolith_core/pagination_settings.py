"""Resolved pagination settings and resume-key protocol."""

import itertools
import operator

from .models import (
    PAGE_W_PT, PAGE_H_PT, PAGE_MARGIN_L_PT, PAGE_MARGIN_R_PT,
    PAGE_MARGIN_T_PT, PAGE_MARGIN_B_PT, BODY_SIZE_PT, LINE_HEIGHT_FACTOR,
    PARAGRAPH_GAP_PT, SCALE_POINTS_PT, printable_dims,
)
from .pagination_geometry import exact_token
from .typesetting import DEFAULT_TYPESETTING


class FlowSettings:
    """Resolved per-call layout settings for one FlowEngine.flow() pass --
    the doc-derived pen / page / margin / border / spacing state every
    later phase of flow() reads by name.

    Extracted verbatim from flow()'s own settings-resolution sequence
    (2026-09-07 audit, D-15 Stage 2): every field name matches the local
    variable name flow() used before this extraction, so the call site
    reads these back into identically-named locals and needs no other
    change.  __slots__, matching the same plain-data convention
    PlacedGlyph / FlowResult already use in this module.

    ``printable_w_pt`` / ``printable_h_pt`` are the page's printable
    rectangle (``models.printable_dims`` of the page and its four margins):
    the bounds a LaTeX block standing in the page's text is fitted to
    (``LatexBlock.flow_box_pt``).

    ``eff_body_size_pt``, ``eff_topskip_pt`` and ``eff_paragraph_indent_pt``
    are the document's typesetting (``Document.typesetting``): the body size
    a line never sets tighter than, TeX's ``\\topskip`` and ``\\parindent``;
    ``eff_typesetting`` is that Typesetting itself, whose ``leading_pt`` /
    ``size_leading_pt`` are the line-advance rule every pass applies.
    """
    __slots__ = ("eff_pen_align", "eff_pen_layout_mode", "eff_pen_bullet",
                 "eff_pen_bullet_size_pt", "eff_pen_bullet_bold",
                 "eff_border_active", "eff_border_thickness_pt",
                 "eff_page_w_pt", "eff_paragraph_gap_pt",
                 "eff_line_height_factor", "eff_margin_l_pt",
                 "eff_margin_r_pt", "eff_margin_t_pt", "eff_margin_b_pt",
                 "printable_bottom_pt", "printable_w_pt", "printable_h_pt",
                 "eff_body_size_pt", "eff_topskip_pt",
                 "eff_paragraph_indent_pt", "eff_typesetting")

    def __init__(self, eff_pen_align, eff_pen_layout_mode, eff_pen_bullet,
                eff_pen_bullet_size_pt, eff_pen_bullet_bold,
                eff_border_active, eff_border_thickness_pt, eff_page_w_pt,
                eff_paragraph_gap_pt, eff_line_height_factor,
                eff_margin_l_pt, eff_margin_r_pt, eff_margin_t_pt,
                eff_margin_b_pt, printable_bottom_pt, printable_w_pt,
                printable_h_pt, eff_body_size_pt, eff_topskip_pt,
                eff_paragraph_indent_pt, eff_typesetting):
        self.eff_pen_align = eff_pen_align
        self.eff_pen_layout_mode = eff_pen_layout_mode
        self.eff_pen_bullet = eff_pen_bullet
        self.eff_pen_bullet_size_pt = eff_pen_bullet_size_pt
        self.eff_pen_bullet_bold = eff_pen_bullet_bold
        self.eff_border_active = eff_border_active
        self.eff_border_thickness_pt = eff_border_thickness_pt
        self.eff_page_w_pt = eff_page_w_pt
        self.eff_paragraph_gap_pt = eff_paragraph_gap_pt
        self.eff_line_height_factor = eff_line_height_factor
        self.eff_margin_l_pt = eff_margin_l_pt
        self.eff_margin_r_pt = eff_margin_r_pt
        self.eff_margin_t_pt = eff_margin_t_pt
        self.eff_margin_b_pt = eff_margin_b_pt
        self.printable_bottom_pt = printable_bottom_pt
        self.printable_w_pt = printable_w_pt
        self.printable_h_pt = printable_h_pt
        self.eff_body_size_pt = eff_body_size_pt
        self.eff_topskip_pt = eff_topskip_pt
        self.eff_paragraph_indent_pt = eff_paragraph_indent_pt
        self.eff_typesetting = eff_typesetting

def resolve_flow_settings(document_or_glyphs, doc, page_w_pt, page_h_pt):
    """Resolve the doc-derived pen / page / margin / border / spacing
    settings for one FlowEngine.flow() pass into a FlowSettings.

    Reads only its own four parameters (document_or_glyphs only via
    hasattr(), never its glyph content) -- no ``self``, no glyph-stream
    access -- so this is a pure function of one flow() call's arguments,
    independent of the glyph-by-glyph placement that follows it.

    Extracted verbatim from FlowEngine.flow (2026-09-07 audit, D-15 Stage
    2; see fidelity_flow_parity.py for the byte-identical output proof);
    no line inside this function's body was altered from its prior form
    inside flow(), only re-indented one level outward.
    """
    # Resolve which document (if any) provides per-document
    # settings.  The caller may pass a Document via
    # document_or_glyphs OR via the doc kwarg; a bare glyph list
    # with no doc falls back to module globals.
    if doc is not None:
        _doc_for_spacing = doc
    elif hasattr(document_or_glyphs, "glyphs"):
        _doc_for_spacing = document_or_glyphs
    else:
        _doc_for_spacing = None

    # Resolve the document's pen_align (Ctrl+E carry-forward
    # state).  This is the alignment NEW typing will use, and it
    # is what an EMPTY line's caret must follow so the caret sits
    # where the next character will land.  A line that already has
    # glyphs takes its alignment from those glyphs' `align`
    # override (captured as align_override); only EMPTY lines fall
    # back to pen_align here.  None -> no pen override; empty
    # lines then use the document default in the alignment pass.
    # "justify" is included here (not just left/center/right) so an
    # empty line primed with the Justify pen is recognized downstream
    # instead of being silently coerced to None and falling through to
    # the document default -- the segment-block builder further below
    # has its own independent left/center/right check, so passing
    # "justify" through this far does not leak into that unrelated path.
    eff_pen_align = getattr(_doc_for_spacing, "pen_align", None)
    if eff_pen_align not in ("left", "center", "right", "justify"):
        eff_pen_align = None

    # Resolve the document's pen_layout_mode (the Full-Page toggle
    # carry-forward state).  This is the layout regime NEW typing
    # will use, and -- exactly like eff_pen_align above -- it is
    # what an EMPTY line's caret must follow so the caret sits
    # where the next character will land.  A line that already has
    # glyphs takes its layout_mode from those glyphs (first-glyph
    # wins); only EMPTY lines fall back to pen_layout_mode here.
    # Defensive: legacy fixtures / partially-built Documents that
    # lack the field, or any unknown value, coerce to "margin".
    eff_pen_layout_mode = getattr(
        _doc_for_spacing, "pen_layout_mode", "margin")
    if eff_pen_layout_mode not in ("margin", "edge"):
        eff_pen_layout_mode = "margin"

    # Resolve the pen's BULLET state, for EMPTY lines only -- the exact
    # counterpart of the eff_pen_align / eff_pen_layout_mode fallbacks
    # above, and for the same reason.  A line that already holds glyphs
    # takes its marker from those glyphs (first glyph wins); an empty line
    # has no glyph to ask, so it follows the pen, which is what the next
    # typed character will carry.
    #
    # Without this the caret on a bullet-primed empty line would sit at the
    # bare column and the whole line would jump right by the label box the
    # instant the first character was typed.  The canvas draws a live
    # marker preview on exactly that line and documents the invariant it
    # depends on -- "the marker (and the line) does NOT shift by a pixel or
    # two when that first character is typed" -- so the reserve has to
    # exist before the glyph does.
    #
    # Size and weight come from the pen for the same reason: the box must
    # be the size the first typed character's marker will actually need.
    eff_pen_bullet = getattr(_doc_for_spacing, "pen_bullet", None)
    if not (isinstance(eff_pen_bullet, str) and eff_pen_bullet):
        eff_pen_bullet = None
    eff_pen_bullet_size_pt = float(BODY_SIZE_PT)
    eff_pen_bullet_bold = False
    if eff_pen_bullet is not None and _doc_for_spacing is not None:
        try:
            _psi = int(getattr(_doc_for_spacing, "pen_scale_idx", 0))
            _psi = max(0, min(_psi, len(SCALE_POINTS_PT) - 1))
            eff_pen_bullet_size_pt = float(SCALE_POINTS_PT[_psi])
        except (TypeError, ValueError):
            eff_pen_bullet_size_pt = float(BODY_SIZE_PT)
        # The continuous size pen, when set, is the size the first typed
        # character carries (Document._pen_glyph stamps it as the glyph's
        # size override), so the reserve is sized by it.
        _pso = getattr(_doc_for_spacing, "pen_size_pt_override", None)
        if _pso is not None:
            eff_pen_bullet_size_pt = float(_pso)
        # Decoupled marker size: a pen bullet-size override sizes the
        # empty-line reserve independently of the pen text size, so the
        # live marker preview and the box the first typed character needs
        # match the size the user chose for the marker.  None follows the
        # text size (the coupled default resolved just above).
        _pbs = getattr(_doc_for_spacing, "pen_bullet_size", None)
        if _pbs is not None:
            try:
                _pbs = float(_pbs)
                if _pbs > 0.0:
                    eff_pen_bullet_size_pt = _pbs
            except (TypeError, ValueError):
                pass
        eff_pen_bullet_bold = bool(
            getattr(_doc_for_spacing, "pen_bold", False))

    # Resolve document-level page-border state.  When active, this
    # changes how edge-mode lines wrap (the border replaces the
    # margin per the user spec).  Defensive against partially-
    # constructed Documents or legacy fixtures that lack the
    # fields entirely -- in either case the border is "not active"
    # and edge-mode lines behave as they did before this feature.
    eff_border_active = False
    eff_border_thickness_pt = 0.0
    if _doc_for_spacing is not None:
        _bs = getattr(_doc_for_spacing, "page_border_style", None)
        if isinstance(_bs, str) and _bs:
            eff_border_active = True
            try:
                eff_border_thickness_pt = float(getattr(
                    _doc_for_spacing,
                    "page_border_thickness_pt", 0.5))
            except (TypeError, ValueError):
                eff_border_thickness_pt = 0.5

    # Resolve per-call page geometry.  Precedence:
    #   1. explicit page_w_pt / page_h_pt args (caller override)
    #   2. the resolved document's page_size_pt() (so the text
    #      column wraps to the SELECTED page size -- Letter / A4 /
    #      Legal / Tabloid / ...)
    #   3. module globals (Letter) as the final fallback
    _doc_page_w = None
    _doc_page_h = None
    if (_doc_for_spacing is not None
            and hasattr(_doc_for_spacing, "page_size_pt")):
        try:
            _doc_page_w, _doc_page_h = _doc_for_spacing.page_size_pt()
        except Exception:
            _doc_page_w = _doc_page_h = None
    if page_w_pt is not None:
        eff_page_w_pt = float(page_w_pt)
    elif _doc_page_w is not None:
        eff_page_w_pt = float(_doc_page_w)
    else:
        eff_page_w_pt = float(PAGE_W_PT)
    if page_h_pt is not None:
        eff_page_h_pt = float(page_h_pt)
    elif _doc_page_h is not None:
        eff_page_h_pt = float(_doc_page_h)
    else:
        eff_page_h_pt = float(PAGE_H_PT)

    # Resolve per-document spacing (Phase B.2).  Each field is
    # independently defensive: if a Document lacks any one new
    # field (partially constructed, legacy test fixture), only
    # that field falls back; the others still read from the doc.
    eff_line_height_factor = float(
        getattr(_doc_for_spacing, "line_height_factor",
                LINE_HEIGHT_FACTOR)
        if _doc_for_spacing is not None else LINE_HEIGHT_FACTOR)
    eff_paragraph_gap_pt = float(
        getattr(_doc_for_spacing, "paragraph_gap_pt",
                PARAGRAPH_GAP_PT)
        if _doc_for_spacing is not None else PARAGRAPH_GAP_PT)
    if _doc_for_spacing is not None and hasattr(
            _doc_for_spacing, "margins_pt"):
        try:
            (eff_margin_l_pt, eff_margin_r_pt,
             eff_margin_t_pt, eff_margin_b_pt) = (
                _doc_for_spacing.margins_pt())
        except Exception:
            eff_margin_l_pt = PAGE_MARGIN_L_PT
            eff_margin_r_pt = PAGE_MARGIN_R_PT
            eff_margin_t_pt = PAGE_MARGIN_T_PT
            eff_margin_b_pt = PAGE_MARGIN_B_PT
    else:
        eff_margin_l_pt = PAGE_MARGIN_L_PT
        eff_margin_r_pt = PAGE_MARGIN_R_PT
        eff_margin_t_pt = PAGE_MARGIN_T_PT
        eff_margin_b_pt = PAGE_MARGIN_B_PT

    # Printable region bottom = page bottom minus the page's own
    # bottom margin.  When the layout's y_pt + line_height_pt
    # crosses this line, the line we're about to place is the
    # first that doesn't fit on the page -- record its index in
    # result.overflow_start_idx so the multi-page renderer can
    # split content across pages.  Only set ONCE (first overflow);
    # subsequent overflows on the same flow are ignored so the
    # index always names the FIRST glyph that didn't fit.
    printable_bottom_pt = eff_page_h_pt - eff_margin_b_pt

    # The page's printable rectangle, by the document model's own rule
    # (models.printable_dims, of the page and its four margins): what a
    # LaTeX block standing in the text is fitted to, the same rectangle
    # Document.printable_dims_pt gives the painter and the export for the
    # document's page.
    printable_w_pt, printable_h_pt = printable_dims(
        eff_page_w_pt, eff_page_h_pt, eff_margin_l_pt, eff_margin_r_pt,
        eff_margin_t_pt, eff_margin_b_pt)

    # The document's typesetting (Document.typesetting): the body size, TeX's
    # \topskip and \parindent.  A bare glyph list, or a document without the
    # field, takes the defaults every page was laid out by before it existed.
    _ts = getattr(_doc_for_spacing, "typesetting", None)
    if _ts is None:
        _ts = DEFAULT_TYPESETTING
    eff_body_size_pt = float(_ts.body_size_pt)
    eff_topskip_pt = float(_ts.topskip_pt)
    eff_paragraph_indent_pt = float(_ts.paragraph_indent_pt)

    return FlowSettings(
        eff_pen_align=eff_pen_align,
        eff_pen_layout_mode=eff_pen_layout_mode,
        eff_pen_bullet=eff_pen_bullet,
        eff_pen_bullet_size_pt=eff_pen_bullet_size_pt,
        eff_pen_bullet_bold=eff_pen_bullet_bold,
        eff_border_active=eff_border_active,
        eff_border_thickness_pt=eff_border_thickness_pt,
        eff_page_w_pt=eff_page_w_pt,
        eff_paragraph_gap_pt=eff_paragraph_gap_pt,
        eff_line_height_factor=eff_line_height_factor,
        eff_margin_l_pt=eff_margin_l_pt,
        eff_margin_r_pt=eff_margin_r_pt,
        eff_margin_t_pt=eff_margin_t_pt,
        eff_margin_b_pt=eff_margin_b_pt,
        printable_bottom_pt=printable_bottom_pt,
        printable_w_pt=printable_w_pt,
        printable_h_pt=printable_h_pt,
        eff_body_size_pt=eff_body_size_pt,
        eff_topskip_pt=eff_topskip_pt,
        eff_paragraph_indent_pt=eff_paragraph_indent_pt,
        eff_typesetting=_ts)

def flow_settings_key(doc):
    """Every document setting ``FlowEngine.flow(..., doc=doc)`` lays a page
    out by, as one comparable tuple: the values ``resolve_flow_settings``
    resolves from ``doc`` at the document's own page size -- the only way the
    engine reads the document.  Two flows of the same glyphs, floats, carry
    and scale under equal keys read identical settings; a caller that
    remembers a flow's outcome keys it on this to know when a setting it was
    measured under (a margin, the spacing, the page size or border, the pen
    state an empty line follows) has changed."""
    return settings_values(resolve_flow_settings(None, doc, None, None))

def settings_values(settings):
    """Every field of the ``FlowSettings`` ``settings``, in slot order."""
    return tuple(getattr(settings, name) for name in FlowSettings.__slots__)

def flow_record_key(settings, viewport_scale, float_index, footnote_carry,
                     fg_body, paragraph_carry):
    """Every input of one ``FlowEngine.flow`` call other than its glyphs that
    a checkpoint's state depends on, as one exact token: the resolved
    settings (each ``FlowSettings`` field), the scale, the float index's
    boxes, the footnote carry-in, the justify pass's body glue, and of the
    paragraph carry what lays out the page's FIRST paragraph -- its lead (by
    glyph identity), whether the page continues a paragraph, whether that
    one is a display, the vertical material at the page's top and the
    paragraph before the page break whose last line's depth a rule there
    keeps (its glyphs by identity, the items after it, its opening).  The
    carry's tail lays out only the page's last
    paragraph, which opens after the page's last checkpoint (a hard break
    directly after a paragraph) and is laid out anew by every flow resumed
    there.  A remembered flow is resumed only under an equal key."""
    return exact_token((
        settings_values(settings),
        viewport_scale,
        float_index.token() if float_index is not None else None,
        tuple(footnote_carry),
        fg_body,
        (paragraph_carry.lead, paragraph_carry.continued,
         paragraph_carry.follows_display, paragraph_carry.top,
         paragraph_carry.prior, paragraph_carry.prior_items,
         paragraph_carry.prior_follows_display)))

def copy_open_line(line):
    """A copy of the greedy pass's line bookkeeping ``line`` sharing no
    mutable part with it: a checkpoint keeps the open line as it stood, and a
    resumed flow continues on a copy of that."""
    copy = dict(line)
    copy["placed_idxs"] = list(line["placed_idxs"])
    copy["caret_idxs"] = list(line["caret_idxs"])
    if line.get("segments") is not None:
        copy["segments"] = list(line["segments"])
    return copy

def identical_prefix_len(first, second, limit):
    """How many leading items of the sequences ``first`` and ``second``, up
    to ``limit``, are the very same objects."""
    return next(
        itertools.compress(itertools.count(), map(
            operator.is_not, itertools.islice(first, limit),
            itertools.islice(second, limit))),
        min(limit, len(first), len(second)))

__all__ = (
    "FlowSettings", "resolve_flow_settings", "flow_settings_key",
    "settings_values", "flow_record_key", "copy_open_line",
    "identical_prefix_len",
)
