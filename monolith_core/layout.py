"""
monolith_core.layout — toolkit-agnostic flow / placement engine.

Lifted verbatim from the original rendering.py (PlacedGlyph, FlowResult,
the per-line layout helpers, and FlowEngine). NO Tk: this module only
places glyphs and emits FlowResult data. It depends on an injected
metrics object implementing the FontMetricsBase interface (fonts.py);
all painting lives in the Qt layer.
"""

import bisect
import inspect
import itertools
import math
import operator
from collections import namedtuple

from .models import (
    PAGE_W_PT, PAGE_H_PT,
    PAGE_MARGIN_L_PT, PAGE_MARGIN_R_PT,
    PAGE_MARGIN_T_PT, PAGE_MARGIN_B_PT,
    BODY_SIZE_PT, LINE_HEIGHT_FACTOR,
    PARAGRAPH_GAP_PT, DEFAULT_HORIZONTAL_ALIGN,
    SCALE_POINTS_PT,
    display_below_shortskip_pt,
)
from .pagination_geometry import (
    EDGE_BORDER_TEXT_GAP_PT, FLOAT_WRAP_MARGIN_PT,
    FLOAT_WRAP_MIN_SEGMENT_PT, FloatBandIndex, FloatWrap,
    float_bands_overlapping, float_clear_target,
    float_lowest_bottom_overlapping, line_band_segments,
    line_text_band_height, layout_without_lead, exact_token,
)
from .pagination_settings import (
    FlowSettings, resolve_flow_settings, flow_settings_key, settings_values,
    flow_record_key, copy_open_line, identical_prefix_len,
)
# The bullet marker table and the label-box width rule.  A one-way core->core
# dependency: text_styles imports nothing from layout, so this adds no cycle.
# The flow reserves the box; the painter draws into it and the exporter emits
# it, all three off this one rule so none of them can re-derive it locally.
from .text_styles import BULLET_GLYPH, bullet_reserve_pt
# The plain glyph type, for _pair_kerns' fast path: a plain Glyph is never an
# atom.  model_atoms imports nothing from layout, so this adds no cycle.
from .model_atoms import Glyph as _Glyph
# The LaTeX block atom, the one atom fitted to the page's printable rectangle
# in the text (_atom_bounds); same module, same no-cycle guarantee.
from .model_atoms import LatexBlockContainer as _LatexBlockContainer
# The in-paragraph line breaks (\\, \newline and \linebreak) and TeX's
# point in the canvas's bp; same module, same no-cycle guarantee.
from .model_atoms import (
    LINE_BREAK_CHAR as _LINE_BREAK_CHAR,
    NEWLINE_BREAK_CHAR as _NEWLINE_BREAK_CHAR,
    STRETCHED_LINE_BREAK_CHAR as _STRETCHED_LINE_BREAK_CHAR,
    LINE_BREAK_CHARS as _LINE_BREAK_CHARS,
    BP_PER_TEX_PT as _BP_PER_TEX_PT,
)
from . import justify as _justify
# A configured justified FlowEngine historically ran its empty document
# through the justify pass after resolving the body's real font glue.  The
# pass consumes no glue for zero glyphs, but it does publish the canonical
# empty justified result (and its empty side-channel state).  This value lets
# that exact pass run without asking the injected provider to resolve a font
# resource the empty flow cannot use.  Its numbers are intentionally inert:
# no interword node exists on which any of them could be observed.
_EMPTY_FLOW_FONT_GLUE = _justify.FontGlue(0, 0, 0, 0)
# A citation is measured from what it prints (citation_layout) in its own
# face; model_atoms and citation_layout import nothing from layout.
from .model_atoms import CitationGlyph as _CitationGlyph
# The character an atom (a formula, a LaTeX block, a citation) is placed
# as: a line's ink below its baseline is its atoms' (_line_page_reach).
from .model_atoms import MathContainer as _MathContainerClass
_ATOM_CHAR = _MathContainerClass.MATH_SENTINEL_CHAR
from .citation_layout import measure_citation as _measure_citation
# Whether a citation's command sets nothing in its line (\\nocite): a leaf
# module, so no cycle.
from .citation_text import sets_nothing as _sets_nothing
from .citation_layout import ItemBox as _CitationItemBox
from .citation_layout import ItemChar as _CitationItemChar
# Where LaTeX sets an italic correction (\/): the one rule the flow, the
# justify pass and the export read.  A leaf of the text-layout stack
# (lm_text_faces only), so no cycle.
from .italic_correction import corrected as _italic_corrected
from . import lig_kern as _lig_kern
# The list url.sty sets a URL's characters in (its formula's classes,
# penalties, ligatures, scripts and italic corrections): a leaf of the
# text-layout stack (line_break and math_spacing only), so no cycle.
from .url_breaks import breaks_at as _url_breaks_at
from .url_breaks import url_atom as _url_atom
from .url_breaks import breaks_before as _url_breaks_before
from .url_breaks import muskip_glue_sp as _url_muskip_glue_sp
# The Latin Modern face a text glyph is set in: whether TeX hyphenates it (a
# typewriter face has no hyphen character).  Pure data, no cycle.
from .lm_text_faces import glyph_face as _glyph_face
# The step-generator convention (monolith_core.resumable): every long pass of
# the flow below is written once, as a generator that pauses at regular points
# of its loops; flow() runs it straight through, and a sliced driver (the
# bulk-paste pagination pump) spreads it over bounded slices of the GUI thread.
from .resumable import ITEM_STRIDE, LINE_STRIDE, drive
# The interword-glue model and space-factor rule TeX applies to a space
# (tex.web sec.1034/1041-1044), reused verbatim -- never reimplemented -- so
# a trailing space on the last line (\parfillskip) is set to the SAME natural
# width the paragraph breaker gives it, and the caret lands where the next
# typed glyph will.  A one-way core->core dependency: tex_glue is a leaf of
# the text-layout stack (stdlib + math_spacing only) and imports nothing from
# layout, so this adds no cycle and keeps monolith_core Qt-free.
from .tex_glue import interword_glue, next_space_factor
from .footnote_model import is_footnote as _is_footnote
from .footnote_model import is_margin_note as _is_margin_note
from .footnote_layout import NoteMeasurer, set_note_lines, stack_notes
from .footnote_layout import script_spaces as _script_spaces
from .footnote_layout import (
    marginpar_width_sp, paper_width_sp, set_margin_note)
from .math_spacing import SCRIPT_SPACE_SP as _SCRIPT_SPACE_SP
from .latex_geometry import to_bp as _to_bp
# The vertical material a source states (Glyph.vertical): its items, as
# the flow contributes them to a page's vertical list.
from .vertical_list import Box as _VBox
from .vertical_list import DepthGlue as _VDepthGlue
from .vertical_list import DisplaySkip as _VDisplaySkip
from .vertical_list import Glue as _VGlue
from .vertical_list import IGNORE_DEPTH as _V_IGNORE_DEPTH
from .vertical_list import Kern as _VKern
from .vertical_list import MAX_DIMEN as _V_MAX_DIMEN
from .vertical_list import Penalty as _VPenalty
from .vertical_list import PrevDepth as _VPrevDepth
from .vertical_list import Rule as _VRule
from .vertical_list import VerticalMaterial as _VMaterial
from .vertical_list import Whatsit as _VWhatsit
from .vertical_list import before_break as _before_break
from .vertical_list import forced_at as _forced_at
from .vertical_list import kept_at_top as _kept_at_top
# A space in a formula, which TeX sets nothing for (\sin x's separator).
from .math_syntax import is_formula_space as _is_formula_space
from .vertical_list import natural_extent as _natural_extent
from .vertical_list import paragraph_settings as _paragraph_settings_of
from .model_atoms import holds_paragraph_settings as _holds_settings
from . import page_builder as _page_builder
# The fil stretch of the glue a forced page break sets below a page's text
# (\\newpage: \\par\\vfil\\penalty-10000 -- 1fil) and of the \\raggedbottom
# \\@textbottom closing its column (\\vskip\\z@\\@plus.0001fil, the
# .0001 TeX scans as 7 scaled points), in scaled points of fil; and the
# scaled points of a big point (a Monolith point).
_VFIL_STRETCH_SP = 65536
_TEXT_BOTTOM_STRETCH_SP = 7
_SP_PER_BP = 65536 * 72.27 / 72.0
# The paragraph a page's flow is cut from (its lead and tail on the pages
# around it) and the display test it shares with this module; a pure leaf
# importing nothing from layout, so this adds no cycle.
from .paragraph_carry import (
    NO_PARAGRAPH_CARRY, is_display_paragraph as _is_display_paragraph)

# TeX \topskip: on every page the FIRST baseline sits max(\topskip,
# first-line-height) below the text-region top -- NOT at (region top +
# ascent).  The value is the document's (Document.typesetting.topskip_pt,
# in the canvas's bp frame): Monolith's own export class's 11 TeX-pt by
# default (models.TOPSKIP_PT), a LaTeX source's class's own for an imported
# document.


def _topskip_lead(glyphs, topskip_pt, body_size_pt):
    """One-time lead for a page's first line: the excess of \\topskip over
    the first CONTENT line's ascent (size*0.85), or 0.0 when that line is
    taller than \\topskip (then \\topskip does not apply -- the ascent
    wins, exactly as TeX seats a first line taller than \\topskip).  A page
    with no content glyph measures a body-size line (``body_size_pt``).
    Added to the running line top so the overflow test and total_height --
    which both read that variable -- stay consistent and the page still
    paginates at the right line."""
    size = float(body_size_pt)
    for g in glyphs:
        if not (g.is_newline() or g.is_page_break()):
            size = float(g.size_pt)
            break
    lead = float(topskip_pt) - size * 0.85
    return lead if lead > 0.0 else 0.0
# Body-text super/subscript geometry is sourced from real Latin Modern
# metrics via monolith_core.math_engine -- the \DeclareMathSizes size
# ladder for the render size and the TeX Appendix-G rule-18 shift for the
# baseline displacement -- imported locally in the flow path below.  The
# former fitted typeset factors (0.65 / 0.50 / 0.20) are no longer read here.

# Characters a line may wrap after (word-aware break). Relocated from
# the original rendering.py; pure flow-layout data, no Tk.
_WORD_BOUNDARY_CHARS = frozenset((" ", "\t", "-", "\u2588"))

# The characters the greedy wrap may break a line after (_wraps_after; a
# URL's characters break where its formula lets them instead): the word
# boundaries and the dashes TeX puts a discretionary after
# (justify.EXPLICIT_HYPHENS).
# Kept apart from _WORD_BOUNDARY_CHARS, which also decides where no pair kern
# folds: an en or em dash kerns as its font kerns it.
_WRAP_AFTER_CHARS = _WORD_BOUNDARY_CHARS | _justify.EXPLICIT_HYPHENS

# Text characters that set nothing in the line: the soft hyphen (\-, a
# discretionary, visible only at a break) and the in-paragraph line breaks.
ZERO_WIDTH_TEXT_CHARS = frozenset((_justify.SOFT_HYPHEN,)) | _LINE_BREAK_CHARS

# TeX's \lineskip (LaTeX: 1pt), in the canvas's bp: the least gap between one
# line's ink and the next line's when their boxes would otherwise come closer
# than \lineskiplimit (0pt).
_LINESKIP_PT = 1.0 * _BP_PER_TEX_PT
# TeX's \lineskiplimit (LaTeX: 0pt).
_LINESKIPLIMIT_PT = 0.0


def _interline_pt(baselineskip_pt, depth_above_pt, height_pt):
    """The baseline-to-baseline advance TeX's interline glue gives a box of
    height ``height_pt`` below one of depth ``depth_above_pt``: the
    ``\\baselineskip``, unless that leaves less than ``\\lineskiplimit``
    between the boxes -- then the depth, ``\\lineskip`` and the height
    (tex.web, append_to_vlist)."""
    if baselineskip_pt - depth_above_pt - height_pt >= _LINESKIPLIMIT_PT:
        return baselineskip_pt
    return depth_above_pt + _LINESKIP_PT + height_pt


# A chain's \prevdepth that is the last box's depth (_VerticalChain.prev):
# the interline glue below a box reads that box's own depth.
_PREV_IS_DEPTH = "depth"


def _interline_glue_pt(baselineskip_pt, prev_depth_pt, height_pt):
    """The interline glue TeX sets above a box of height ``height_pt``
    when \\prevdepth is ``prev_depth_pt`` (tex.web sec.679):
    \\baselineskip less both, unless that is below \\lineskiplimit -- then
    \\lineskip."""
    glue = baselineskip_pt - prev_depth_pt - height_pt
    if glue >= _LINESKIPLIMIT_PT:
        return glue
    return _LINESKIP_PT


class _VerticalChain:
    """A page's vertical list as TeX builds it, a line box at a time: the
    first box's baseline \\topskip below the text top (or its height, when
    that is taller -- TeX's topskip glue is never negative), each later one
    the glue added since (\\parskip, a display's skip, a blank line's gap)
    and TeX's interline glue (_interline_pt) below the box before.  Glue
    added before the first box is discarded, as TeX discards glue at the top
    of a page.  Each box is placed by ``place(height, depth, leading)`` --
    its height and depth about its baseline and its own \\baselineskip --
    which returns its baseline.

    A source's vertical material (vertical_list: ``material``, the items a
    hard break or a line's \\vadjust holds) is contributed with the box
    after it, as TeX's page builder meets it: its glue and kerns added, a
    depth glue measuring the box before (\\prevdepth, \\maxdepth --
    half the \\topskip, as the standard classes set it -- at most), a
    display's skip the one ``display_next`` (set before a display's first
    box) or the choice above it takes, its rules and boxes placed as TeX
    places them -- no interline glue above a rule, \\prevdepth after it
    ignored unless the rule keeps it, an empty box set as a line is -- and
    \\prevdepth set where it sets it; at a page's top every discardable
    item before its first rule or box is discarded.  Glue ``add``ed while
    material is pending is contributed after it, in order.

    ``state`` is the chain's six values (the last baseline, None before
    the first box; that box's depth; the glue since; \\prevdepth --
    _PREV_IS_DEPTH, a depth, or None for none, \\nointerlineskip's and a
    rule's; the material pending; the choice the last display's skip above
    it took), all a resumed walk needs to go on exactly as a fresh one."""

    __slots__ = ("top", "topskip", "base", "depth", "skip", "prev",
                 "pending", "display", "display_next")

    def __init__(self, top_pt, topskip_pt, state=None):
        self.top = float(top_pt)
        self.topskip = float(topskip_pt)
        # The choice a display's skip above it takes (True: the normal
        # skip), set by the walk before the display's first box is placed.
        self.display_next = None
        if state is None:
            self.base, self.depth, self.skip = None, 0.0, 0.0
            self.prev, self.pending, self.display = 0.0, (), None
        else:
            (self.base, self.depth, self.skip, self.prev, self.pending,
             self.display) = state

    @property
    def state(self):
        return (self.base, self.depth, self.skip, self.prev, self.pending,
                self.display)

    def baseline_for(self, height, leading):
        """The baseline a box of ``height`` and ``leading`` would take next
        (nothing placed)."""
        if self.pending:
            probe = _VerticalChain(self.top, self.topskip, self.state)
            probe.display_next = self.display_next
            return probe.place(height, 0.0, leading)
        return self._baseline(height, leading)

    def _baseline(self, height, leading):
        if self.base is None:
            return self.top + max(self.topskip, height)
        prev = self.prev
        if prev is _PREV_IS_DEPTH:
            return self.base + self.skip + _interline_pt(leading, self.depth,
                                                         height)
        if prev is None:
            return self.base + self.depth + self.skip + height
        return (self.base + self.depth + self.skip
                + _interline_glue_pt(leading, prev, height) + height)

    def place(self, height, depth, leading):
        """Place a box of ``height`` and ``depth`` whose \\baselineskip is
        ``leading``; its baseline.  The material pending is contributed
        first."""
        if self.pending:
            self._contribute(leading)
        base = self._baseline(height, leading)
        self.base, self.depth, self.skip = base, float(depth), 0.0
        self.prev = _PREV_IS_DEPTH
        self.display_next = None
        return base

    def add(self, skip):
        """Add ``skip`` of glue below the last box placed."""
        if self.pending:
            self.pending = self.pending + (float(skip),)
        elif self.base is not None:
            self.skip += float(skip)

    def material(self, material):
        """Contribute the vertical material ``material``
        (vertical_list.VerticalMaterial) before the next box."""
        if material is not None and material.items:
            self.pending = self.pending + tuple(material.items)

    def set_last(self, base, depth):
        """The last box placed was set by a walk of its own at ``base``,
        ``depth`` deep (the material pending set above its first line)."""
        self.base, self.depth, self.skip = float(base), float(depth), 0.0
        self.prev, self.pending = _PREV_IS_DEPTH, ()
        self.display_next = None

    def prev_depth(self):
        """\\prevdepth: the last box's depth, a depth, or None."""
        return self.depth if self.prev is _PREV_IS_DEPTH else self.prev

    def _contribute(self, next_leading):
        """Contribute the material pending (see the class docstring);
        ``next_leading`` is the \\baselineskip of the box it stands above,
        an empty box's of none of its own."""
        pending, self.pending = self.pending, ()
        max_depth = 0.5 * self.topskip
        for item in pending:
            kind = type(item)
            if kind is float:
                if self.base is not None:
                    self.skip += item
            elif kind is _VGlue or kind is _VKern:
                if self.base is not None:
                    self.skip += _to_bp(item.width)
            elif kind is _VDepthGlue:
                if self.base is not None:
                    self.skip += item.sign * _depth_glue_pt(
                        self.prev_depth(), max_depth, item.positive_only)
            elif kind is _VDisplaySkip:
                if item.above:
                    normal = self.display_next
                    if normal is None:
                        normal = (item.pre_size is not None
                                  and item.pre_size >= _V_MAX_DIMEN)
                    self.display = normal
                else:
                    normal = bool(self.display)
                if self.base is not None:
                    chosen = item.normal if normal else item.short
                    self.skip += _to_bp(chosen.width)
            elif kind is _VPrevDepth:
                self.prev = (None if item.depth <= _V_IGNORE_DEPTH
                             else _to_bp(item.depth))
            elif kind is _VRule:
                kept = self.prev_depth()
                height = _to_bp(item.height)
                if self.base is None:
                    base = self.top + max(self.topskip, height)
                else:
                    base = self.base + self.depth + self.skip + height
                self.base, self.depth, self.skip = (base,
                                                    _to_bp(item.depth), 0.0)
                self.prev = kept if item.keeps_prev_depth else None
            elif kind is _VBox:
                leading = (next_leading if item.baselineskip is None
                           else _to_bp(item.baselineskip))
                height = _to_bp(item.height)
                base = self._baseline(height, leading)
                self.base, self.depth, self.skip = (base,
                                                    _to_bp(item.depth), 0.0)
                self.prev = _PREV_IS_DEPTH
            # A penalty and a whatsit set nothing.


def _forced_break_rest(whole, offset, glyphs):
    """What a forced break in the line before a page's first line of a
    paragraph leaves for the page: ``(items, depth)`` -- the items of that
    line's \\vadjust material after its last forced break (a penalty at
    ``EJECT_PENALTY`` or less), in order, and that line's depth
    (``whole.line_depths``: None when unknown); ``((), None)`` when the
    line holds no forced break, or the page's first line is the
    paragraph's.  ``whole`` is the paragraph's _ParagraphLines, ``glyphs``
    its glyphs, the page's first ``offset`` past its start."""
    if offset >= len(whole.line_of):
        return (), None
    first_line = whole.line_of[offset]
    if first_line <= 0:
        return (), None
    previous = first_line - 1
    line_at = {}
    for number, members in enumerate(whole.lines):
        for p in members:
            line_at[p] = number
    items = []
    for material in _vadjusts_by(glyphs, range(len(glyphs)),
                                 line_at.get).get(previous, ()):
        items.extend(material.items)
    forced = None
    for index, item in enumerate(items):
        if (type(item) is _VPenalty
                and item.value <= _page_builder.EJECT_PENALTY):
            forced = index
    if forced is None:
        return (), None
    depth = (whole.line_depths[previous]
             if previous < len(whole.line_depths) else None)
    return tuple(items[forced + 1:]), depth


def _prev_depth_after(items, prev_depth):
    """\\prevdepth after the vertical ``items`` (vertical_list) when it
    stood at ``prev_depth`` before them (a depth, or None for none): a box
    sets its depth, a rule none unless it keeps \\prevdepth, a
    ``PrevDepth`` its own (none at ``IGNORE_DEPTH``); nothing else sets
    it."""
    for item in items:
        kind = type(item)
        if kind is _VBox:
            prev_depth = _to_bp(item.depth)
        elif kind is _VRule:
            if not item.keeps_prev_depth:
                prev_depth = None
        elif kind is _VPrevDepth:
            prev_depth = (None if item.depth <= _V_IGNORE_DEPTH
                          else _to_bp(item.depth))
    return prev_depth


def _depth_glue_pt(prev_depth, max_depth_pt, positive_only):
    """The depth a DepthGlue measures (vertical_list): \\prevdepth
    (``prev_depth``: a depth, or None after a rule), \\maxdepth at most --
    none after a rule, and none for a depth not above zero when
    ``positive_only``."""
    if prev_depth is None:
        return 0.0
    if positive_only and prev_depth <= 0.0:
        return 0.0
    return min(prev_depth, max_depth_pt)

# The alignments a glyph may state for its paragraph.
_PARAGRAPH_ALIGNS = ("left", "center", "right", "justify")


def _paragraph_end(glyphs, start):
    """The index of the hard break ending the paragraph that holds glyph
    ``start`` (``len(glyphs)`` when the text ends first)."""
    count = len(glyphs)
    i = start
    while i < count and not (glyphs[i].is_newline()
                             or glyphs[i].is_page_break()):
        i += 1
    return i


def _paragraph_start(glyphs, end):
    """The index of the first glyph of the paragraph ending before index
    ``end`` (the glyph after the hard break before it, or 0)."""
    i = end
    while i > 0 and not (glyphs[i - 1].is_newline()
                         or glyphs[i - 1].is_page_break()):
        i -= 1
    return i


def _opens_after_display(glyphs, lo, math_container,
                         carry=NO_PARAGRAPH_CARRY):
    """Whether the paragraph opening at ``glyphs[lo]`` follows a display
    across a hard newline -- the text the display interrupted, which LaTeX
    continues (no indent).  The paragraph before one the glyphs open with
    stands before them: ``carry`` (the flow's paragraph carry) says whether
    it is a display (``follows_display``), and holds the start of one the
    glyphs' first hard break ends (``lead``, when they ``continued`` it)."""
    if lo == 0:
        return carry.follows_display
    if not glyphs[lo - 1].is_newline():
        return False
    before = _paragraph_start(glyphs, lo - 1)
    if before == 0 and carry.continued:
        # The paragraph the break ends began before the glyphs.
        if lo - 1 == 0:
            return carry.follows_display
        whole = tuple(carry.lead) + tuple(glyphs[0:lo - 1])
        return _is_display_paragraph(whole, 0, len(whole), math_container)
    return _is_display_paragraph(glyphs, before, lo - 1, math_container)


def _paragraph_align(glyphs, lo, hi, default):
    """The alignment of the paragraph ``lo..hi``: its first glyph that states
    one (the justify pass's rule), else ``default``."""
    for k in range(lo, hi):
        a = getattr(glyphs[k], "align", None)
        if a in _PARAGRAPH_ALIGNS:
            return a
    return default


# The kinds of a formula's elements (inline_formulas): an operator name's
# letters set as one \mathop, a structure, a single math glyph.
FORMULA_OPERATOR = "operator"
FORMULA_STRUCTURE = "structure"
FORMULA_GLYPH = "glyph"


def inline_formulas(glyphs, start=0, math_container=None):
    """The inline formulas of ``glyphs`` from index ``start`` on, each
    ``(lo, hi, elements)``: a formula is a run of math-flagged glyphs and the
    inline structures standing among them (not a numbered display, which
    owns its line) holding at least one math-flagged glyph -- TeX sets
    ``a+\\frac12`` as one formula; a structure alone is a formula of one
    atom.  ``elements`` are the formula's row in order, each ``(first,
    last, kind, level)``: an operator name's letters as one element
    (``FORMULA_OPERATOR``, from ``math_syntax.operator_name_spans``), a
    structure (``FORMULA_STRUCTURE``), any other glyph (``FORMULA_GLYPH``);
    ``level`` is the element's script level (0 on the line, a rider
    otherwise -- a script rides on the atom before it).  ``first`` / ``last``
    are indices into ``glyphs``.  A space in a formula is no element of it
    (math_syntax.is_formula_space: TeX sets nothing for it).  The one reading
    of a formula's atoms the flow's spacing and the export's placement
    share.

    ``math_container`` is ``model_atoms.MathContainer`` (looked up when
    None)."""
    if math_container is None:
        from .model_atoms import MathContainer as math_container
    from .math_syntax import is_formula_space, operator_name_spans

    def leaf(g):
        return (g.math and not isinstance(g, math_container)
                and not g.is_newline() and not g.is_page_break())

    def structure(g):
        return (isinstance(g, math_container)
                and not bool(getattr(g, "eq_numbered", False)))

    out = []
    count = len(glyphs)
    p = start
    while p < count:
        if not (leaf(glyphs[p]) or structure(glyphs[p])):
            p += 1
            continue
        q = p
        while q < count and (leaf(glyphs[q]) or structure(glyphs[q])):
            q += 1
        if any(leaf(glyphs[k]) for k in range(p, q)):
            run = [glyphs[k] for k in range(p, q)]
            spans = {a: b for (a, b, _name) in operator_name_spans(run)}
            elements = []
            r = 0
            while r < q - p:
                k = p + r
                if r in spans:
                    elements.append((k, p + spans[r] - 1, FORMULA_OPERATOR,
                                     0))
                    r = spans[r]
                    continue
                g = glyphs[k]
                if structure(g):
                    elements.append((k, k, FORMULA_STRUCTURE, 0))
                elif is_formula_space(g):
                    pass
                else:
                    sup = int(getattr(g, "superscript_level", 0) or 0)
                    sub = int(getattr(g, "subscript_level", 0) or 0)
                    elements.append((k, k, FORMULA_GLYPH,
                                     sup if sup > 0 else (sub if sub > 0
                                                          else 0)))
                r += 1
            out.append((p, q, elements))
        p = q
    return out


def formula_script_lifts(run, size_pt, math_metrics):
    """The baseline shift of each glyph of the inline formula ``run`` (one
    of :func:`inline_formulas`, its glyphs in order) set at ``size_pt``, in
    points (+up; 0.0 on the formula's baseline): TeX's make_scripts as a
    structure's row sets it (``math_layout.Fraction._row_script_lifts_pt``:
    each script box shifted once, by its own box, a stacked pair as TeX
    stacks it), in display style when the formula is set in it
    (``Glyph.math_display``) -- the one rule the flow, its notes and the
    export read a formula's scripts by.  ``math_metrics`` is the math
    metrics provider (None: each box by its floor)."""
    from .math_layout import row_script_lifts_pt
    display = any(getattr(g, "math_display", False) for g in run)
    return row_script_lifts_pt(list(run), size_pt, math_metrics,
                               display=display)


def _parskip_applies(glyphs, i, math_container, carry=NO_PARAGRAPH_CARRY):
    """Whether TeX's \\parskip goes in at the hard break ``glyphs[i]``: it
    ends a paragraph that holds something and begins one that does, and
    neither is a display (LaTeX sets a display inside its paragraph, with its
    own skips); not at a page's first paragraph, which no break precedes.
    ``carry`` (the flow's paragraph carry) holds the rest of a paragraph the
    glyphs are cut from: the one the break ends began before them when they
    ``continued`` it (its ``lead``), the one it begins runs on after them
    (its ``tail``)."""
    if not glyphs[i].is_newline():
        return False
    lo = _paragraph_start(glyphs, i)
    hi = _paragraph_end(glyphs, i + 1)
    if lo == 0 and carry.continued:
        ended = tuple(carry.lead) + tuple(glyphs[0:i])
    else:
        ended = tuple(glyphs[lo:i])
    if hi >= len(glyphs) and carry.tail:
        begun = tuple(glyphs[i + 1:hi]) + tuple(carry.tail)
    else:
        begun = tuple(glyphs[i + 1:hi])
    if not ended or not begun:
        return False
    return not (_is_display_paragraph(ended, 0, len(ended), math_container)
                or _is_display_paragraph(begun, 0, len(begun),
                                         math_container))


def _kern_same_font(g1, g2):
    """True when g1 and g2 resolve to the same font -- same size (scale +
    override), weight, shape, sup/sub level, and family -- so a pair kern
    measured on g1's font is valid for the (g1, g2) pair.  A font change of
    any kind between the two glyphs suppresses kerning, matching TeX, which
    kerns only within a single font."""
    return (g1.scale_idx == g2.scale_idx
            and bool(g1.bold) == bool(g2.bold)
            and g1.shape == g2.shape
            and g1.superscript_level == g2.superscript_level
            and g1.subscript_level == g2.subscript_level
            and g1.family == g2.family
            and g1.size_pt_override == g2.size_pt_override)


def _pair_kerns(g, nxt, math_container):
    """Whether the pair kern (g, nxt) folds into g's advance: nxt is real text
    -- not an atom (``math_container``, or any structure with ``get_size``),
    not a break -- neither side is a word boundary (a space, tab, hyphen, or
    an atom's sentinel), and both are one font (:func:`_kern_same_font`).
    ``math_container`` is ``model_atoms.MathContainer``, bound once per flow
    by the caller.

    Asked once per glyph of every flow, so the cheapest tests come first.
    Each is a pure read of a field or method every glyph has, so the order
    decides only how soon a False is known, never the answer.  The atom test
    is skipped for a plain ``Glyph``: that type has no ``structure`` (it is
    slotted, with no ``__getattr__``) and is not a ``math_container``, so the
    test is False for it by construction -- and asking ``hasattr`` of a
    missing slot is the costliest read here."""
    if g.char in _WORD_BOUNDARY_CHARS or nxt.char in _WORD_BOUNDARY_CHARS:
        return False
    if g.url or nxt.url:
        # A URL's characters are a formula's (url_breaks): its kerns its
        # own (_main_loop_joins), none across its ends.
        return False
    if nxt.is_newline() or nxt.is_page_break():
        return False
    if g.list_label != nxt.list_label:
        # A list item's label is a box of its own: no kern reaches across.
        return False
    if type(nxt) is not _Glyph and (
            isinstance(nxt, math_container)
            or (hasattr(nxt, "structure")
                and hasattr(getattr(nxt, "structure", None), "get_size"))):
        return False
    return _kern_same_font(g, nxt)


def _main_loop_text(g, glyph_class):
    """Whether ``g`` is a character TeX's main loop sets in text: a plain
    glyph (``glyph_class``, model_atoms.Glyph, not an atom) of no formula,
    no word boundary (a space, a tab, a hyphen, an atom's sentinel), no
    zero-width break and no hard break -- or, a URL's (url_breaks), one of
    its formula's characters, which make_ord translates as the main loop
    does (every one but a space)."""
    if type(g) is glyph_class and g.url:
        return g.char != " "
    return (type(g) is glyph_class and not g.math
            and g.char not in _WORD_BOUNDARY_CHARS
            and g.char not in ZERO_WIDTH_TEXT_CHARS
            and not g.is_newline() and not g.is_page_break())


def _main_loop_joins(glyphs, k, math_container, glyph_class, before=(),
                     after=()):
    """Whether TeX's main loop goes on from glyph ``k`` of ``glyphs`` to the
    next one: both characters it sets in text (_main_loop_text) of one font
    that kern (_pair_kerns), no italic correction (``\\/``, an explicit
    kern) between them; for a URL's characters, make_ord going on from one
    to the next in its formula (url_breaks' ``joins``), the two of one font
    -- ``before`` and ``after`` the glyphs standing before and after
    ``glyphs`` (url_breaks.url_atom)."""
    if k + 1 >= len(glyphs):
        return False
    g = glyphs[k]
    nxt = glyphs[k + 1]
    if g.url or nxt.url:
        if not (g.url and nxt.url):
            # A formula's end: its math node stands between the two.
            return False
        return (_main_loop_text(g, glyph_class)
                and _main_loop_text(nxt, glyph_class)
                and _kern_same_font(g, nxt)
                and _url_atom(glyphs, k, before, after).joins)
    return (_main_loop_text(g, glyph_class)
            and _main_loop_text(nxt, glyph_class)
            and _pair_kerns(g, nxt, math_container)
            and not _italic_corrected(glyphs, k))


def _wraps_after(glyphs, index, before=(), after=()):
    """Whether a line may end after glyph ``index`` of ``glyphs`` where the
    flow breaks a line by words (the greedy pass, a paragraph's walk around
    a float): after a word boundary (_WRAP_AFTER_CHARS), or, for a URL's
    character, where its formula lets a line break (url_breaks.breaks_at:
    the penalty after it, or a space's before its glue); and before a URL
    whose formula opens with the penalty of a line end of its source
    (url_breaks.breaks_before) -- ``before`` and ``after`` the glyphs
    standing around ``glyphs``."""
    g = glyphs[index]
    following = (glyphs[index + 1] if index + 1 < len(glyphs)
                 else (after[0] if after else None))
    if following is not None and _url_breaks_before(following):
        # \Url@space's penalty at the start of the URL after it.
        return True
    if g.url:
        return _url_breaks_at(_url_atom(glyphs, index, before, after))
    return g.char in _WRAP_AFTER_CHARS


def _is_sized_atom(g, math_container):
    """Whether ``g`` is an atom sized by its structure: a math container, or
    any glyph whose structure answers ``get_size``."""
    return isinstance(g, math_container) or (
        hasattr(g, "structure") and
        hasattr(getattr(g, "structure", None), "get_size")
    )


def _page_break_cut(glyphs):
    """The index of the glyph a page laid out from ``glyphs`` ends before
    because of a manual page break (``Glyph.is_page_break``, ``"\\f"``), or
    None when no page break ends it.

    The page ends right after its first page break that has something other
    than page breaks before it on the page and any glyph after it: the glyph
    after that break is the first of the next page. A page break with only
    page breaks before it ends nothing -- the page holds nothing yet, as a
    ``\\clearpage`` on an empty page in TeX ships nothing, which is what the
    export emits for it at a page's head -- and one with nothing after it has
    nothing to send on.

    A function of the glyphs before the cut and of there being one at it, so
    any prefix of ``glyphs`` holding the cut reports the same index: the
    bounded prefix flows, the incremental resume and the backward-merge fit
    count all find the boundary a full flow of the page finds."""
    content_before = False
    count = len(glyphs)
    for index in range(count):
        if glyphs[index].is_page_break():
            if content_before and index + 1 < count:
                return index + 1
        else:
            content_before = True
    return None


def _atom_bounds(g, printable, column_width=None):
    """The bounds the sized atom ``g`` standing in a page's text is fitted
    to: the page's printable rectangle ``printable`` -- ``(width_pt,
    height_pt)``, ``FlowSettings.printable_w_pt`` / ``printable_h_pt`` --
    for a LaTeX block, whose in-flow box is ``LatexBlock.flow_box_pt``
    within it; None for every other atom, which keeps its own size. The one
    decision which atoms are fitted, read by the greedy pass for every atom
    in the page's text, which records the bounds with the atom's measurement
    for the incremental resume check (``_first_changed_atom``)."""
    if isinstance(g, _LatexBlockContainer):
        return printable
    # A full-column atom (currently LineBreak) is responsive document chrome,
    # not an image with an intrinsic historic width.  Give it the live line
    # column so page-size and margin changes remeasure, paint and export the
    # same width.  The marker is a structure capability rather than a concrete
    # class check, keeping the flow engine decoupled from math_layout.
    structure = getattr(g, "structure", None)
    if bool(getattr(structure, "flows_full_column", False)):
        width = printable[0] if column_width is None else column_width
        return (max(20.0, float(width)), printable[1])
    return None


def _atom_extent(struct, eff_size_pt, height_pt, bounds=None):
    """A sized atom's ``(ascent_pt, descent_pt)`` about its baseline at
    ``eff_size_pt``: its structure's baseline hooks, or its full height above
    the baseline and none below when it has none. With ``bounds``
    (:func:`_atom_bounds`: a LaTeX block in a page's text) the atom is the
    block's in-flow box (``LatexBlock.flow_box_pt``): its fitted height less
    its fitted depth above the baseline, its fitted depth below."""
    if bounds is not None:
        _width, height, depth = struct.flow_box_pt(
            eff_size_pt, bounds[0], bounds[1])
        return height - depth, depth
    if hasattr(struct, "baseline_ascent_pt"):
        try:
            math_ascent_pt = float(
                struct.baseline_ascent_pt(eff_size_pt))
        except Exception:
            math_ascent_pt = float(height_pt)
    else:
        math_ascent_pt = float(height_pt)
    if hasattr(struct, "baseline_descent_pt"):
        try:
            math_descent_pt = float(
                struct.baseline_descent_pt(eff_size_pt))
        except Exception:
            math_descent_pt = 0.0
    else:
        math_descent_pt = 0.0
    return math_ascent_pt, math_descent_pt


def _prose_script(glyph, base_size_pt, math_metrics, script_size_pt,
                  sup_lift_pt):
    """``(size_pt, lift_pt)`` a prose glyph is set at from ``base_size_pt``:
    at its script level (a superscript level wins over a subscript one) the
    script size pdflatex sets \\textsuperscript content in and TeX's rule-18
    raise, else ``(base_size_pt, 0.0)``. ``script_size_pt`` and
    ``sup_lift_pt`` are ``math_layout.math_declared_script_size_pt`` and
    ``math_layout.glyph_script_lift_pt``, bound once per flow by the caller."""
    sup = glyph.superscript_level
    sub = getattr(glyph, "subscript_level", 0)
    if sup > 0 or sub > 0:
        level = sup if sup > 0 else sub
        return (script_size_pt(base_size_pt, level),
                sup_lift_pt(glyph, base_size_pt, math_metrics))
    return (base_size_pt, 0.0)


# --- Float-aware flow (text wraps around free-placed objects) --------------
# A float occupies a rectangle on the page and text must never flow behind it.
# These pure helpers turn the page's float boxes into the free horizontal
# segment each line flows into. They are consulted only when float boxes are
# supplied, so the float-free layout path is byte-for-byte unchanged.

# A free segment must be at least this wide (pt) to hold text; a narrower gap
# beside a float is treated as blocked, so the line drops below the float
# instead of squeezing text into an unusable sliver.


















# The most visual lines FloatWrap resolves before the floats' lowest
# bottom: past it a malformed arrangement (a line height of nothing) ends
# the walk with a clear line, as line_band_segments' own guard does.






class PlacedGlyph:
    __slots__ = ("x_pt", "y_baseline_pt", "width_pt", "size_pt", "bold",
                 "char", "ascent_pt", "descent_pt", "sup_lift_pt")

    def __init__(self, x_pt, y_baseline_pt, width_pt, size_pt, bold, char,
                 ascent_pt=0.0, descent_pt=0.0, sup_lift_pt=0.0):
        self.x_pt = x_pt
        self.y_baseline_pt = y_baseline_pt
        self.width_pt = width_pt
        self.size_pt = size_pt
        self.bold = bold
        self.char = char
        # ascent_pt = how far above the line baseline this glyph
        # extends.  For text: ~size_pt * 0.85.  For math atoms: the
        # structure's baseline_ascent_pt override (or full math_h_pt
        # for structures without an override).  Used by Pass 2.5 to
        # find each line's max ascent and align all glyphs on that
        # line to a common baseline (LaTeX math-axis convention).
        self.ascent_pt = float(ascent_pt)
        # descent_pt = how far below the line baseline this glyph
        # extends.  For text: ~size_pt * 0.15.  For math atoms with
        # a baseline_descent_pt override (Integral, Sum, Product,
        # Matrix, Cases, Fraction): the override's value.  Stored so
        # Pass 2.5 can grow line_h to accommodate hanging content
        # and so the painter contract (`top = y_baseline - h`)
        # receives a y_baseline shifted DOWN by descent.
        self.descent_pt = float(descent_pt)
        # sup_lift_pt = points this glyph's baseline is RAISED above the
        # shared line baseline (superscripts, +) or LOWERED below it
        # (subscripts, -); 0 for normal text and math atoms.  Stored so
        # Pass 2.5, which re-anchors every glyph to the common line
        # baseline, can re-apply the per-glyph script offset instead of
        # flattening it away.
        self.sup_lift_pt = float(sup_lift_pt)


class FlowResult:
    """
    Output of one flow pass.

    placed[i]            -- positioned glyph for document.glyphs[i]
                            (None for newlines, since newlines have
                             no visible glyph)
    caret_positions[i]   -- (x_pt, y_top_pt, line_height_pt) for the
                            INSERTION POINT at index i.  Index 0 is
                            the position before the first glyph;
                            index N (= len(glyphs)) is the position
                            after the last glyph.
    total_height_pt      -- vertical extent of the document content
                            on the page, in points.
    overflow_start_idx   -- index of the FIRST glyph that would not
                            fit on the page (because the layout has
                            advanced past the printable bottom).  Set
                            by the FlowEngine while laying out tall
                            documents; None when everything fits.
                            Consumed by the multi-page renderer when
                            it splits content across pages.
    """
    __slots__ = ("placed", "caret_positions", "total_height_pt",
                 "overflow_start_idx", "lines")

    def __init__(self):
        self.placed = []
        self.caret_positions = []
        self.total_height_pt = 0.0
        self.overflow_start_idx = None
        # lines -- the canvas's authoritative VISUAL-LINE grouping.  Each
        # entry is the list of document glyph indices placed on one visual
        # line, in document order, top-to-bottom.  A visual line is the unit
        # the FlowEngine actually lays out: it ends at a hard newline / page
        # break OR at a soft wrap (the column-overflow break, including the
        # giant-word mid-character fallback).  Newline / page-break glyphs
        # carry no placed glyph and so appear in no line.  This is purely
        # additive: callers that read only `placed` / `caret_positions` are
        # unaffected.  The PDF export consumes it (via
        # soft_wrap_start_indices) so TeX REPRODUCES the canvas line breaks
        # instead of re-deciding them (F-series Principle I).
        self.lines = []


def soft_wrap_start_indices(result, continued=False):
    """Document glyph indices at which the canvas began a new visual line by
    SOFT-WRAPPING (column overflow), as distinct from a hard newline / page
    break.

    A visual line's first glyph index ``i`` is a soft-wrap start iff a placed
    (content) glyph immediately precedes it in document order -- i.e.
    ``result.placed[i - 1] is not None``.  The FlowEngine emits ``None`` into
    ``result.placed`` only for ``\\n`` / ``\\f`` glyphs (every visible glyph,
    math/figure/table atom included, gets a real PlacedGlyph), so a non-None
    predecessor means the break between ``i - 1`` and ``i`` was decided by the
    wrap policy -- the word-aware wrap or its giant-word mid-character fallback
    -- and NOT by a typed line break.  Index 0 (document start) and any line
    whose predecessor is a hard break are excluded: the export already breaks
    there on the ``\\n`` / ``\\f`` itself.

    The returned set is exactly the set of points at which the PDF export must
    insert a line break so TeX reproduces the canvas's wrapping rather than
    re-flowing the paragraph (F-series Principle I).  Pure: reads only the
    public FlowResult fields ``lines`` and ``placed``; never mutates either.

    ``continued``: the flow's glyphs open inside a paragraph begun on the
    page before (a ``paragraph_carry.ParagraphCarry`` with a ``lead``), so
    their first line, which glyph 0 opens, continues that paragraph's lines
    -- the line the page break, not a typed break, began -- and index 0 is
    one of the starts.
    """
    starts = set()
    placed = result.placed
    n_placed = len(placed)
    if continued and n_placed and placed[0] is not None:
        starts.add(0)
    for idxs in result.lines:
        if not idxs:
            continue
        first = idxs[0]
        prev = first - 1
        if prev < 0:
            continue
        if prev < n_placed and placed[prev] is not None:
            starts.add(first)
    return starts


# ----------------------------------------------------------------------------
# Per-line layout-mode geometry helper
# ----------------------------------------------------------------------------
#
# As of the Full-Page-Toggle phase, each line in the document can use
# one of two layout regimes:
#
#   "margin" -- the standard.  Content lives inside the printable
#               rectangle (PAGE_MARGIN_L..PAGE_W-PAGE_MARGIN_R).  Cursor
#               and caret-0 land at PAGE_MARGIN_L.  This is identical
#               to the pre-toggle behaviour and is what every existing
#               saved document uses by default.
#
#   "edge"   -- free-range.  Content can use the FULL page width;
#               wrap point is PAGE_W minus a small breathing-room
#               margin.  Cursor lands at the very left page edge (a
#               sliver of breathing room to avoid clipping serifs).
#               Used for ToC pages, section title placement,
#               marginalia, layout work.
#
# The mode is a PER-LINE property: it's determined by the layout_mode
# of the FIRST non-newline glyph on that line (first-glyph wins for
# the line), which keeps mixed-mode documents predictable.
#
# The toggle never reflows existing content -- each glyph carries the
# layout_mode it was stamped with at insertion time, forever.  This
# function only translates that stored property into geometry numbers
# the FlowEngine and centering passes can use.

# A tiny inset on edge-mode lines so the left/right glyph silhouettes
# don't clip exactly at the page boundary.  Smaller than PAGE_MARGIN_L
# by ~30x; not visually "margins", just safety pad.
EDGE_BREATHING_PT = 3.0

# Inset (in points) from the page edge at which a page border sits when
# the document is in edge (full-page) mode.  Replaces the role of the
# normal margin: text on edge-mode lines wraps INSIDE this border, not
# flush to the page edge.  Matches PAGE_BORDER_OUTER_GAP_PT * a few so
# the border has visible breathing room from the sheet edge but still
# reads as "the margin" rather than "decoration inside a wide margin."
EDGE_BORDER_INSET_PT = 18.0
# Extra gap between the border's INNER edge and the text column in
# edge mode, so glyphs don't kiss the stroke.

# A float carved out of the text band reserves this much clearance on EACH
# side, so wrapping text keeps the same "don't let glyphs kiss the object"
# gap a bordered float already gets -- applied symmetrically left AND right.
# Without it the band was the bare float box, so text on the float's right
# edge began flush against it (zero gutter) while the left edge showed only
# ragged word-wrap slack: the left/right asymmetry the canvas and the export
# both carried.  Tied to EDGE_BORDER_TEXT_GAP_PT so a wrapped float and a
# bordered float clear text by the same principled amount, not an arbitrary
# number; the flow applies it to BOTH layers, so canvas and export inherit
# the symmetric gutter together.

def _line_layout(layout_mode, page_w_pt=None,
                  margin_l_pt=None, margin_r_pt=None,
                  border_active=False, border_thickness_pt=0.0):
    """
    Return (col_x_pt, col_right_pt, col_width_pt) for the given
    per-line layout_mode.  Caller uses these as the line's left
    cursor origin, right wrap boundary, and width for centering math.

    page_w_pt: optional per-call override for the page width.  When
    omitted, defaults to the module's PAGE_W_PT (US Letter).  Used
    by the FlowEngine when the caller passes a per-call page_w_pt
    to flow() so the wrap boundary scales with the page geometry.

    margin_l_pt / margin_r_pt: optional per-call overrides for the
    side margins.  When omitted, default to the module's
    PAGE_MARGIN_L_PT / PAGE_MARGIN_R_PT.  Used when flow() is called
    on a Document carrying per-document spacing (Phase B.2): the
    FlowEngine reads doc.margins_pt() and threads those values
    through here so margin-mode lines wrap inside the document's
    actual printable column rather than the global default.
    Additive kwargs: existing callers (no margin args) get the
    historic global-margin layout unchanged.

    border_active / border_thickness_pt: when a document-level page
    border is active AND the line is edge-mode, text wraps INSIDE
    the border (the border replaces the margin per the user's spec
    "if full page is active then the border will act as a page
    margin").  The inset = EDGE_BORDER_INSET_PT + border_thickness
    + EDGE_BORDER_TEXT_GAP_PT on each side.  Margin-mode lines are
    not affected (their margin already sits outside the border).
    """
    eff_page_w_pt = (float(page_w_pt) if page_w_pt is not None
                     else float(PAGE_W_PT))
    eff_margin_l_pt = (float(margin_l_pt) if margin_l_pt is not None
                        else float(PAGE_MARGIN_L_PT))
    eff_margin_r_pt = (float(margin_r_pt) if margin_r_pt is not None
                        else float(PAGE_MARGIN_R_PT))
    if layout_mode == "edge":
        if border_active:
            inset = (EDGE_BORDER_INSET_PT
                     + float(border_thickness_pt)
                     + EDGE_BORDER_TEXT_GAP_PT)
            col_x = inset
            col_right = eff_page_w_pt - inset
        else:
            col_x = EDGE_BREATHING_PT
            col_right = eff_page_w_pt - EDGE_BREATHING_PT
        col_w = col_right - col_x
        return col_x, col_right, col_w
    # "margin" (and any unknown value, defensively).
    col_x = eff_margin_l_pt
    # printable width = page_w - (left margin + right margin).  For
    # Letter at default margins this matches PRINTABLE_WIDTH_PT.
    col_right = eff_page_w_pt - eff_margin_r_pt
    col_w = col_right - col_x
    return col_x, col_right, col_w


def _next_nonbreak_index(glyphs, start=0):
    """_next_nonbreak_index_steps run to its end."""
    return drive(_next_nonbreak_index_steps(glyphs, start))


def _next_nonbreak_index_steps(glyphs, start=0):
    """First non-break (non-newline, non-page-break) glyph index AT OR AFTER
    each position, precomputed in one backward O(N) pass.

    Returns a list ``nb`` of length ``len(glyphs) + 1`` where ``nb[k]`` is that
    index, or ``len(glyphs)`` when no non-break glyph exists at or after ``k``.
    Passing ``nb[k]`` as the ``start_idx`` of
    ``_first_nonbreak_glyph_layout_mode`` / ``_first_nonbreak_glyph_bullet``
    lands the peek on the exact glyph a forward scan from ``k`` would return --
    on its first iteration, or on the empty tail (returning the default) -- so
    the result is UNCHANGED while a run of N consecutive breaks drops from
    O(N^2) forward-rescanning to O(N).  Uses the same break predicate the peeks
    do (``is_newline() or is_page_break()``) so the landing index is identical.

    ``start``: only ``nb[start:]`` is computed (the entries below it are left
    at ``len(glyphs)`` and must not be read).  ``nb[k]`` depends on
    ``glyphs[k:]`` alone, so every computed entry equals the one a full pass
    gives -- the flow resumed at a checkpoint reads no entry below it.

    A step generator (monolith_core.resumable): it pauses every ITEM_STRIDE
    glyphs.
    """
    n = len(glyphs)
    nb = [n] * (n + 1)
    nxt = n
    for hi in range(n, start, -ITEM_STRIDE):
        if hi < n:
            yield
        for k in range(hi - 1, max(start, hi - ITEM_STRIDE) - 1, -1):
            g = glyphs[k]
            if not (g.is_newline() or g.is_page_break()):
                nxt = k
            nb[k] = nxt
    return nb


def _page_column(glyphs, settings):
    """``(layout_mode, col_x_pt, col_right_pt, col_w_pt)`` of a page's body
    column: the first non-break glyph's layout mode (the document pen's for
    an empty page) laid out against the page width, margins and border of
    ``settings`` (a ``FlowSettings``) -- the column ``flow`` fixes before
    its greedy loop, and the one a page's footnotes are set in."""
    layout_mode = _first_nonbreak_glyph_layout_mode(
        glyphs, 0, default=settings.eff_pen_layout_mode)
    col_x_pt, col_right_pt, col_w_pt = _line_layout(
        layout_mode, settings.eff_page_w_pt,
        margin_l_pt=settings.eff_margin_l_pt,
        margin_r_pt=settings.eff_margin_r_pt,
        border_active=settings.eff_border_active,
        border_thickness_pt=settings.eff_border_thickness_pt)
    return layout_mode, col_x_pt, col_right_pt, col_w_pt

def _first_nonbreak_glyph_layout_mode(glyphs, start_idx, default="margin"):
    """
    Peek forward through `glyphs` starting at index start_idx until
    we find a non-newline / non-page-break glyph.  Return its
    layout_mode, or the `default` if none found.

    Used by the FlowEngine to decide a NEW line's layout the moment
    that line begins, before we know if any glyph will actually
    land on it.  Empty lines fall back to `default`, which the
    caller passes as the OUTGOING line's layout_mode (or the just-
    inserted newline's stamped layout_mode) so that an empty line
    inherits the prior line's mode rather than reverting to the
    centered margin column.  This fixes the "Enter reverts to
    centered" bug: a user typing in edge mode, pressing Enter, and
    then expecting the new line to still be edge-mode.

    default: returned when no non-break glyph is found.  Defaults
    to "margin" for back-compat with callers that pre-date the
    fallback fix; new callers should pass the outgoing newline's
    layout_mode here.
    """
    n = len(glyphs)
    for j in range(start_idx, n):
        g = glyphs[j]
        if g.is_newline() or g.is_page_break():
            continue
        return getattr(g, "layout_mode", default)
    return default


def _first_nonbreak_glyph_bullet(glyphs, start_idx, default=None,
                                 default_size_pt=0.0, default_bold=False):
    """Peek forward through `glyphs` from start_idx to the first non-newline /
    non-page-break glyph and return ``(bullet_style, size_pt, bold)`` for it.

    The exact twin of :func:`_first_nonbreak_glyph_layout_mode`, and used for
    the same reason: the FlowEngine must size a new line's label box the
    moment that line begins, before it knows which glyph will actually land
    there.  Reading the FIRST glyph is also the "first glyph of the line wins"
    convention the painter and the exporter already apply to the bullet
    attribute, so all three agree on which marker a line carries.

    `default` / `default_size_pt` / `default_bold` are returned when no
    non-break glyph is found -- an EMPTY line.  Callers pass the document's
    pen bullet and pen size / weight there, exactly as the layout_mode twin is
    passed the pen's layout mode, so a bullet-primed empty line reserves the
    box the first typed character will need and neither the caret nor the
    live marker preview moves when that character arrives.

    The size and weight travel with the style because the marker is measured
    at the marker's OWN effective size -- the line's per-line ``bullet_size``
    override when set, else the line's text size, via
    ``Glyph.bullet_marker_size_pt`` -- not at a document default.  So a
    bulleted heading reserves a wider box than a bulleted body line, and a line
    that decouples its marker (a small marker on large text, or the reverse)
    reserves the box that decoupled marker actually needs -- exactly the size
    it is drawn and exported at."""
    for j in range(start_idx, len(glyphs)):
        g = glyphs[j]
        if g.is_newline() or g.is_page_break():
            continue
        style = getattr(g, "bullet", None)
        if style is None:
            return None, 0.0, False
        try:
            return style, float(g.bullet_marker_size_pt()), bool(g.bold)
        except (TypeError, ValueError, AttributeError):
            return None, 0.0, False
    return default, float(default_size_pt), bool(default_bold)


def _first_nonbreak_glyph_list_depth(glyphs, start_idx):
    """The ``list_depth`` (Glyph.list_depth) of the first non-newline /
    non-page-break glyph from ``start_idx`` -- the line's, by the "first glyph
    of the line wins" convention -- or None (no such glyph, or none set)."""
    for j in range(start_idx, len(glyphs)):
        g = glyphs[j]
        if g.is_newline() or g.is_page_break():
            continue
        return getattr(g, "list_depth", None)
    return None


def _list_indent_pt(glyphs, start_idx, typesetting):
    """How far in from the column the line whose first glyph is at (or
    after) ``start_idx`` is set: a LaTeX-set list's text at its depth, a
    verse's 1.5em further in for each of its levels whose lines hang
    (Glyph.list_hang; Typesetting.list_indent_pt), or 0.0 outside such a
    list."""
    for j in range(start_idx, len(glyphs)):
        g = glyphs[j]
        if g.is_newline() or g.is_page_break():
            continue
        depth = getattr(g, "list_depth", None)
        if depth is None:
            return 0.0
        return float(typesetting.list_indent_pt(
            depth, getattr(g, "list_hang", 0)))
    return 0.0


def _list_right_inset_pt(glyphs, start_idx, typesetting):
    """How far in from the column's right the line whose first glyph is at
    (or after) ``start_idx`` ends: a LaTeX-set list's text at its depth,
    the left margin of each of its levels whose right margin is its left
    (Glyph.list_right; Typesetting.list_right_inset_pt), or 0.0 outside
    such a list or a list of none."""
    for j in range(start_idx, len(glyphs)):
        g = glyphs[j]
        if g.is_newline() or g.is_page_break():
            continue
        depth = getattr(g, "list_depth", None)
        levels = getattr(g, "list_right", 0)
        if depth is None or not levels:
            return 0.0
        return float(typesetting.list_right_inset_pt(depth, levels))
    return 0.0


def _list_label_end(glyphs, lo, hi):
    """The index just past the label opening the paragraph run
    ``glyphs[lo:hi]`` -- its leading glyphs marked ``list_label`` -- or
    ``lo`` when it opens with none."""
    k = lo
    while k < hi and getattr(glyphs[k], "list_label", None) is not None:
        k += 1
    return k


def _list_label_box(kind, depth, typesetting):
    """``(box_x_pt, label_width_pt, label_sep_pt)`` of an item's label (see
    model_atoms.LIST_LABELS): where its label box begins against the item's
    text (LaTeX's \\@item: ``\\itemindent - \\labelsep - \\labelwidth``),
    the box's width (\\labelwidth: the depth's margin less \\labelsep for
    itemize and enumerate, nothing for description, whose \\itemindent is
    the margin's negative) and \\labelsep.  A label narrower than its box
    is set at the box's right (\\hfil); a wider one at its own width, the
    text after it."""
    margin = float(typesetting.list_margins_pt[max(1, depth) - 1])
    sep = float(typesetting.label_sep_pt)
    if kind == "term":
        return -margin - sep, 0.0, sep
    width = margin - sep
    return -sep - width, width, sep


def _settle_list_label(result, cur_line, label_run, x_pt):
    """Set a list item's label, whose glyphs the greedy pass placed from its
    box's left (``label_run``: index past the label, its first index, the
    box's x, its width, \\labelsep), now that its width is known: a label
    narrower than its box moves to the box's right (\\hfil), its carets
    with it.  Returns the x the item's text begins at: \\labelsep after the
    box -- or after the label, when it is wider."""
    end, start, box_x, box_w, sep = label_run
    content = x_pt - box_x
    shift = box_w - content
    if shift > 0.0:
        carets = result.caret_positions
        for k in range(start, end):
            pg = result.placed[k] if k < len(result.placed) else None
            if pg is not None:
                pg.x_pt += shift
        for slot in range(start, min(end + 1, len(carets))):
            cx, cy, ch = carets[slot]
            carets[slot] = (cx + shift, cy, ch)
        if box_x + shift < cur_line["x_min"]:
            cur_line["x_min"] = box_x + shift
    body_x = box_x + max(box_w, content) + sep
    if body_x > cur_line["x_max"]:
        cur_line["x_max"] = body_x
    return body_x


















# A finished PlacedGlyph's values, read in the order of its constructor's
# parameters -- each of which the constructor stores under its own name, its
# slot -- so passing them back positionally rebuilds a new PlacedGlyph equal
# to it field for field.
_placed_values = operator.attrgetter(
    *inspect.signature(PlacedGlyph).parameters)


# How many placements of a flow _remember_flow_steps records between two of its
# pauses (each costs an attribute read per PlacedGlyph field).
_REMEMBER_CHUNK = ITEM_STRIDE * 16


# How many recent flows an incremental FlowEngine remembers.  A keystroke
# flows its page and measures the page's fit against its neighbours (each
# measurement a flow of a page and a paragraph or two); the next keystroke
# resumes from any of them.  Eight holds that working set with room to spare
# while bounding what is kept -- each remembered flow holds about a page of
# finished placements.
_FLOW_RECORDS_KEPT = 8


class _FlowRecorder:
    """What one flow run records for the flows after it: the greedy pass's
    state at every checkpoint (glyph index -> state), the measurement of
    every atom laid out, the baseline sweep's values after every line, the
    justify walk's values at every checkpoint, the footnote walk's values on
    reaching every line and the line it stopped at, and the line the
    overflow scan stopped at."""

    __slots__ = ("checkpoints", "atoms", "sweep_states", "justify_states",
                 "footnote_states", "footnote_end", "overflow_line")

    def __init__(self):
        self.checkpoints = {}
        self.atoms = []
        self.sweep_states = []
        self.justify_states = {}
        self.footnote_states = []
        self.footnote_end = None
        self.overflow_line = None


# How the justify pass set a paragraph (_ParagraphCapture.routes): by its
# greedy placement, row by row (a display, or a paragraph whose lines are
# aligned apart); wrapped around a float; broken by TeX's paragraph breaker
# (Knuth-Plass) -- justified, or ragged or centred with LaTeX's skips (one
# aligned so throughout: FlowEngine._ragged_skips_steps).
_ROUTE_ROWS = "rows"
_ROUTE_FLOAT = "float"
_ROUTE_KP = "kp"

# How many whole-paragraph layouts (_paragraph_lines_steps) a FlowEngine
# remembers.  A page's flow lays out at most two -- the paragraph it opens
# inside and the one it ends inside -- and the flows around one page (its
# own, its fit against the page before, the export's) lay out the same two
# again; eight holds the paragraphs of several neighbouring pages.
_PARAGRAPH_LINES_KEPT = 8


# A citation's character as a justify pass sets it: the citation glyph, the
# character's index among its box's characters, its x on the page and its
# line's baseline (page points; a superscript's lift is the character's
# own), the size the citation is set at -- the key its box is measured
# under (FlowEngine.citation_box) -- and its line (the index of its visual
# line in the flow's lines: a line a citation broken across lines stands
# on alone holds no glyph).
# ``paint``: what the character paints where a break set its word anew
# (justify.ParagraphLayout.reshaped: a ligature's text on its first
# character, nothing on the others), None where it paints what its box
# sets (citation_layout.CitationChar.paint, or its character).
CitationMark = namedtuple("CitationMark",
                          ("glyph", "index", "x_pt", "baseline_pt",
                           "size_pt", "line", "paint"),
                          defaults=(None,))


# Half a scaled point, in page points: TeX compares a page's material with
# its goal in scaled points, so a line reaching the text block's bottom
# within this of it is a line that reaches it exactly.
_HALF_SP_PT = 0.5 / 65536.0 * _BP_PER_TEX_PT


def _glyph_box(g, pg, char_box):
    """``(height, depth)`` of the glyph ``g`` placed as ``pg`` in its line's
    box, about the line's baseline: an atom's ink above and below it; a text
    character's box (``char_box(g, pg)``: TeX's, its face's TFM height and
    depth -- None for Monolith's own, 0.85 and 0.15 of its size), moved by
    its raise; None for one that sets no ink (a space, a soft hyphen, a line
    break)."""
    if pg.char == _ATOM_CHAR:
        return pg.ascent_pt, pg.descent_pt
    if (g.char.isspace() or g.char in ZERO_WIDTH_TEXT_CHARS
            or g.is_newline() or g.is_page_break()):
        return None
    box = char_box(g, pg) if char_box is not None else None
    if box is None:
        height, depth = pg.size_pt * 0.85, pg.size_pt * 0.15
    else:
        height, depth = box
    lift = pg.sup_lift_pt
    return height + lift, depth - lift


def _tex_char_box(provider, memo, math_box=None):
    """The ``char_box`` (_glyph_box) of TeX's line boxes: a text character
    -- a plain glyph of no formula -- its face's TFM box (``provider``:
    FlowEngine's char box provider, its answers kept in ``memo``), a
    formula's character its math cut's (``math_box(glyph, size_pt)``:
    math_layout.math_char_box_pt); None for any other glyph and a character
    neither carries."""
    def char_box(g, pg):
        if type(g) is not _Glyph:
            return None
        if g.math:
            return math_box(g, pg.size_pt) if math_box is not None else None
        if provider is None:
            return None
        key = (g.char, pg.size_pt, g.family, bool(g.bold),
               getattr(g, "shape", None))
        if key in memo:
            return memo[key]
        box = provider(*key)
        memo[key] = box
        return box
    return char_box


def _line_box(gis, glyphs, placed, char_box):
    """``(height, depth)`` of the box TeX packs the glyphs ``gis`` of one
    line in (its items' extents about its baseline, never below zero:
    _glyph_box), None for a line none of whose glyphs sets ink."""
    height = depth = 0.0
    found = False
    for gi in gis:
        pg = placed[gi] if 0 <= gi < len(placed) else None
        if pg is None:
            continue
        box = _glyph_box(glyphs[gi], pg, char_box)
        if box is None:
            continue
        found = True
        if box[0] > height:
            height = box[0]
        if box[1] > depth:
            depth = box[1]
    return (height, depth) if found else None


def _paragraph_material(glyphs, start, lead=()):
    """The overrides its source sets for the paragraph that begins at
    ``glyphs[start]`` (vertical_list.paragraph_settings: its
    \\clubpenalty, \\interlinepenalty, strut and \\baselineskip), held
    by its first glyph that holds them (model_atoms.holds_paragraph_settings,
    Glyph.vertical) -- with ``lead`` (``start`` 0: the glyphs before the
    flow's of the paragraph their first glyph continues,
    ParagraphCarry.lead), read from the lead's first on; None for none."""
    if start is None or start < 0:
        return None
    sources = ((lead, 0), (glyphs, 0)) if (lead and start == 0) \
        else ((glyphs, start),)
    for seq, lo in sources:
        for k in range(lo, len(seq)):
            g = seq[k]
            if g.is_newline() or g.is_page_break():
                return None
            if _holds_settings(g):
                return _paragraph_settings_of(g.vertical)
    return None


def _paragraph_strut(glyphs, start, lead=()):
    """The strut (``(height, depth)`` in points: vertical_list's
    VerticalMaterial.strut) the paragraph that begins at ``glyphs[start]``
    sets its lines with (_paragraph_material, ``lead`` its); None for
    none."""
    material = _paragraph_material(glyphs, start, lead)
    if material is None or material.strut is None:
        return None
    return _to_bp(material.strut[0]), _to_bp(material.strut[1])


def _paragraph_baselineskip(glyphs, start, lead=()):
    """The \\baselineskip, in points, the paragraph that begins at
    ``glyphs[start]`` sets its lines at (_paragraph_material, ``lead`` its:
    VerticalMaterial.baselineskip, the one in force at its source's
    \\par); None for each line's own."""
    material = _paragraph_material(glyphs, start, lead)
    if material is None or material.baselineskip is None:
        return None
    return _to_bp(material.baselineskip)


def _line_extent(line, placed, glyphs=None, char_box=None):
    """The baseline and the depth of the visual line ``line`` (its glyph
    indices into ``placed``) as the page builder measures them
    (_line_page_reach): its glyphs' baseline (a prose script's raise taken
    off), the deepest of its atoms' ink below it and of its text's (0.15 of
    a glyph's size, less its raise, as a line's box is set -- with
    ``glyphs`` and a ``char_box``, its TeX box's: _glyph_box).  None for a
    line none of whose glyphs is placed."""
    base = None
    depth = 0.0
    for i in line:
        pg = placed[i] if 0 <= i < len(placed) else None
        if pg is None:
            continue
        if base is None:
            base = pg.y_baseline_pt + pg.sup_lift_pt
        if char_box is not None and glyphs is not None:
            box = _glyph_box(glyphs[i], pg, char_box)
            if box is None:
                continue
            below = box[1]
        elif pg.char == _ATOM_CHAR:
            below = pg.descent_pt
        elif pg.char.isspace():
            continue
        else:
            below = pg.size_pt * 0.15 - pg.sup_lift_pt
        if below > depth:
            depth = below
    if base is None:
        return None
    return base, depth


def _line_page_reach(line, placed, max_depth_pt, glyphs=None,
                     char_box=None):
    """How far down the page the visual line ``line`` (its glyph indices
    into ``placed``) reaches as TeX's page builder measures a line against
    the text block's height (\\pagetotal against \\pagegoal): its baseline,
    and the part of its depth past \\maxdepth (``max_depth_pt``) -- the rest
    of its depth hangs below the block, as the last line's descenders do
    (\\pagedepth) -- its baseline and depth _line_extent's (``glyphs`` and
    ``char_box`` as it reads them).  None for a line none of whose glyphs
    is placed."""
    extent = _line_extent(line, placed, glyphs, char_box)
    if extent is None:
        return None
    base, depth = extent
    return base + max(0.0, depth - max_depth_pt)


def _line_ink_reach(line, placed, glyphs=None, char_box=None):
    """The actual bottom of a visual line's painted ink.

    TeX's page-builder reach deliberately permits up to ``\\maxdepth`` to hang
    below the text block.  The interactive canvas has a stricter invariant:
    no glyph may paint outside the printable page.  Pagination's final safety
    scan uses this full baseline-plus-depth reach while its breakpoint costing
    continues to use :func:`_line_page_reach` and therefore keeps TeX's normal
    vertical-list semantics everywhere else.
    """
    extent = _line_extent(line, placed, glyphs, char_box)
    if extent is None:
        return None
    base, depth = extent
    return base + depth


# A page's breakpoints after one of its visual lines, as TeX's page builder
# meets them in the vertical list between that line and the next
# (_page_breakpoints): ``reach_pt`` how far down the page the line reaches
# (_line_page_reach; a line only a citation's characters stand on, its
# baseline); ``candidates`` each legal breakpoint there, in order (a
# _PageCandidate); ``glue`` the glue between the two lines (a _PageGlue),
# which joins the page's after its breakpoints are weighed.
_PageBreakpoint = namedtuple("_PageBreakpoint",
                             ("reach_pt", "candidates", "glue"))
# One breakpoint: ``reach_pt`` the page's natural height there (TeX's
# \\pagetotal: the line's reach, and past any glue before it the line's
# whole depth and that glue), ``penalty`` its penalty, ``glue`` the glue
# between the line and it (a _PageGlue), and ``cut_at_break`` whether the
# page is cut there at the hard break the material stands at -- the break
# then opens the next page, the box or rule after it on that page's top --
# rather than at the next line's first glyph.
_PageCandidate = namedtuple("_PageCandidate",
                            ("reach_pt", "penalty", "glue", "cut_at_break"))
# Glue, summed as TeX's page builder sums it (sec.1004): ``stretch`` the
# stretch of each order (normal, fil, fill, filll), ``shrink`` the finite
# shrink (TeX takes infinite shrink on a page as finite, sec.1009), in
# scaled points.
_PageGlue = namedtuple("_PageGlue", ("stretch", "shrink"))
_NO_GLUE = _PageGlue((0, 0, 0, 0), 0)
# How a page's text is set to its column's height (FlowEngine._page_glue):
# ``ratio`` the glue set ratio (positive stretching, negative shrinking),
# ``above`` each page line's glue of the order set above it (its index in
# the flow's lines -> scaled points: stretch, or shrink), ``notes_above``
# the glue of that order above its notes area.  A line moves by the ratio
# times its glue.
_PageGlueSet = namedtuple("_PageGlueSet", ("ratio", "above", "notes_above"))


def _glue_plus(total, stretch_sp, stretch_order, shrink_sp):
    """``total`` (a _PageGlue) with glue of ``stretch_sp`` of
    ``stretch_order`` and ``shrink_sp`` of shrink added."""
    if not stretch_sp and not shrink_sp:
        return total
    stretch = list(total.stretch)
    stretch[stretch_order] += stretch_sp
    return _PageGlue(tuple(stretch), total.shrink + shrink_sp)


def _glue_sum(a, b):
    """The two _PageGlue's summed."""
    if b is _NO_GLUE:
        return a
    if a is _NO_GLUE:
        return b
    return _PageGlue(tuple(x + y for x, y in zip(a.stretch, b.stretch)),
                     a.shrink + b.shrink)


# How near a point stands to a line's baseline to be on it -- a hyphen the
# breaker set ending the line, a caret on it -- the flow setting all of
# them from the line's one baseline: far below the least leading, above a
# placement's rounding.  The export reads its lines' hyphens by it too.
BASELINE_TOL_PT = 0.05


def _vadjusts_by(glyphs, gis, line_of):
    """The \\vadjust material (Glyph.vertical on a glyph that is no break)
    of the glyphs ``gis`` (in order), by the line ``line_of(gi)`` names for
    each -- None for a glyph on no line (a space a break discarded, the line
    break ending its line): the line of the glyph before it that is on one,
    else the first line after -- each line's in glyph order.  The one
    reading of a line's material the flow sets it by and the page builder
    weighs it by."""
    out = {}
    last = None
    pending_first = []
    for gi in gis:
        g = glyphs[gi]
        line = line_of(gi)
        if line is not None:
            last = line
            if pending_first:
                out.setdefault(line, []).extend(pending_first)
                pending_first = []
        material = g.vertical
        if material is None or g.is_newline() or g.is_page_break():
            continue
        if line is None:
            line = last
        if line is None:
            pending_first.append(material)
        else:
            out.setdefault(line, []).append(material)
    return out


def _display_takes_normal(above, left_pt, before, glyphs, placed,
                          line_left_pt):
    """Whether a display takes its normal skips (TeX sec.1199): its left
    edge ``left_pt`` (the leftmost box of its first line) stands no further
    into its line than \\predisplaysize -- the source's (``above``'s
    ``pre_size``: vertical_list.DisplaySkip, measured from the paragraph's
    line start ``line_left_pt``), or else the text of the line before
    (``before``, its glyph indices: its last box's right edge) and two
    quads of its text.  No line before, the short skips.  The one choice
    the flow sets a display by and the page builder weighs it by."""
    if above.pre_size is not None:
        if above.pre_size >= _V_MAX_DIMEN:
            return True
        if above.pre_size <= -_V_MAX_DIMEN:
            return False
        return left_pt - line_left_pt <= _to_bp(above.pre_size)
    ends = []
    quad = 0.0
    for gi in before or ():
        pg = placed[gi] if 0 <= gi < len(placed) else None
        if pg is None or glyphs[gi].char.isspace():
            continue
        ends.append(pg.x_pt + pg.width_pt)
        if pg.size_pt > quad:
            quad = pg.size_pt
    return bool(ends) and left_pt <= max(ends) + 2 * quad


def _line_left_pt(line, glyphs, placed):
    """The left edge of the visual line ``line``: its leftmost box (no
    space); None for a line of none."""
    xs = [placed[gi].x_pt for gi in line
          if 0 <= gi < len(placed) and placed[gi] is not None
          and not glyphs[gi].char.isspace()]
    return min(xs) if xs else None


def _gap_candidates(items, base_pt, depth_pt, max_depth_pt, next_leading_pt,
                    display_normal, cut_flags):
    """The legal page breakpoints of the vertical list between a line --
    its baseline ``base_pt``, its depth ``depth_pt`` -- and the next, whose
    items are ``items`` (vertical_list items, and floats: a skip of so many
    points the flow adds of its own, the document's \\parskip as a Glue
    item): as TeX's page builder meets each (sec.1000-1004) -- a penalty
    below \\@M, glue after an item that is not discardable (the line's box
    the first), a kern before glue, and the interline glue above the next
    line where the item before it is not discardable -- with the page's
    natural height there (\\pagetotal: the line's reach, then its depth
    and each skip before it -- an empty box's and a rule's height and depth,
    an empty box's interline glue (``next_leading_pt`` its \\baselineskip
    when it states none) -- \\maxdepth taking off what a box's depth goes
    past it), and the glue before it.  ``display_normal`` is the choice a
    display's skip above it takes (and below it).  ``cut_flags``: the
    material is a hard break's -- a box or a rule in it opens the next page
    when the page breaks before it (the break the cut), so only the
    breakpoints before the first are offered when any stands before it,
    else those after the last.  Returns ``(candidates, glue)``: the
    _PageCandidate's and the glue of the whole list."""
    reach = base_pt + max(0.0, depth_pt - max_depth_pt)
    page_depth = min(depth_pt, max_depth_pt)
    prev = depth_pt
    glue = _NO_GLUE
    candidates = []
    boxes = []
    kinds = []

    def offer(penalty):
        candidates.append((reach, penalty, glue, len(boxes)))

    count = len(items)
    for k in range(count):
        item = items[k]
        kind = type(item)
        if kind is float:
            width = item
            stretch, order, shrink = 0, 0, 0
            kind = _VGlue
        elif kind is _VGlue:
            width = _to_bp(item.width)
            stretch, order, shrink = (item.stretch, item.stretch_order,
                                      item.shrink)
        elif kind is _VDepthGlue:
            width = item.sign * _depth_glue_pt(prev, max_depth_pt,
                                               item.positive_only)
            stretch, order, shrink = 0, 0, 0
        elif kind is _VDisplaySkip:
            chosen = item.normal if display_normal else item.short
            width = _to_bp(chosen.width)
            stretch, order, shrink = (chosen.stretch, chosen.stretch_order,
                                      chosen.shrink)
        if kind in (_VGlue, _VDepthGlue, _VDisplaySkip):
            before = kinds[-1] if kinds else "box"
            if before not in ("glue", "penalty", "kern"):
                offer(0)
            reach += page_depth + width
            page_depth = 0.0
            glue = _glue_plus(glue, stretch, order, shrink)
            kinds.append("glue")
        elif kind is _VKern:
            following = next((type(x) for x in items[k + 1:]
                              if type(x) is not _VPrevDepth), None)
            if following in (float, _VGlue, _VDepthGlue, _VDisplaySkip):
                offer(0)
            reach += page_depth + _to_bp(item.width)
            page_depth = 0.0
            kinds.append("kern")
        elif kind is _VPenalty:
            if item.value < _page_builder.INF_PENALTY:
                offer(item.value)
            kinds.append("penalty")
        elif kind is _VPrevDepth:
            prev = (None if item.depth <= _V_IGNORE_DEPTH
                    else _to_bp(item.depth))
        elif kind is _VWhatsit:
            kinds.append("whatsit")
        elif kind is _VRule:
            boxes.append(k)
            height = _to_bp(item.height)
            depth = _to_bp(item.depth)
            reach += page_depth + height + max(0.0, depth - max_depth_pt)
            page_depth = min(depth, max_depth_pt)
            if not item.keeps_prev_depth:
                prev = None
            kinds.append("box")
        elif kind is _VBox:
            boxes.append(k)
            height = _to_bp(item.height)
            depth = _to_bp(item.depth)
            if prev is not None:
                leading = (next_leading_pt if item.baselineskip is None
                           else _to_bp(item.baselineskip))
                interline = _interline_glue_pt(leading, prev, height)
                before = kinds[-1] if kinds else "box"
                if before not in ("glue", "penalty", "kern"):
                    offer(0)
                reach += page_depth + interline
                page_depth = 0.0
            reach += page_depth + height + max(0.0, depth - max_depth_pt)
            page_depth = min(depth, max_depth_pt)
            prev = depth
            kinds.append("box")
    # The interline glue above the next line.
    if prev is not None:
        before = kinds[-1] if kinds else "box"
        if before not in ("glue", "penalty", "kern"):
            offer(0)
    if not candidates:
        return (), glue
    if cut_flags and boxes:
        pre = [c for c in candidates if c[3] == 0]
        if pre:
            chosen = [_PageCandidate(c[0], c[1], c[2], True) for c in pre]
        else:
            chosen = [_PageCandidate(c[0], c[1], c[2], False)
                      for c in candidates if c[3] == len(boxes)]
        return tuple(chosen), glue
    return (tuple(_PageCandidate(c[0], c[1], c[2], False)
                  for c in candidates), glue)


def _page_breakpoints(glyphs, lines, placed, hyphens, citation_bases,
                      max_depth_pt, typesetting, math_container,
                      carry=NO_PARAGRAPH_CARRY, col_x_pt=0.0,
                      line_height_factor=LINE_HEIGHT_FACTOR, char_box=None):
    """Per visual line of a page's flow (``lines``: its glyph indices,
    ``placed`` its placements), the breakpoints after it as TeX's page
    builder meets them (_PageBreakpoint): the vertical list between the
    line and the next (_gap_candidates).

    Between two lines of one paragraph the list holds the material
    ``\\vadjust``ed below the line (_vadjusts_by) and the penalty TeX's line
    breaker puts there (sec.890; none for 0) -- page_builder.line_penalty's
    (the document's ``typesetting`` penalties, the paragraph's
    \\clubpenalty and \\interlinepenalty as the material before it sets
    them): a line's number counted from the paragraph's first line -- a
    paragraph the page continues (``carry``) has its first line on the page
    before -- the last line the one its paragraph ends with on the page
    (one the carry's ``tail`` continues ends past it), the lines before a
    display (\\displaywidowpenalty) a paragraph a display follows, a line
    ending at a discretionary one a hyphen ends: a hyphen the breaker set
    (``hyphens``, the flow's (x, baseline, ...) of each) or an explicit one
    (justify.discretionary_follows) its next line goes on from.  No break
    within a display (it is one box), nor before a line only a citation's
    characters stand on (a page is cut at a glyph, _citation_cut).  Between
    two paragraphs it holds the material below the line and the vertical
    material the source sets at the hard break (Glyph.vertical) -- or,
    where it sets none, the document's \\parskip where TeX sets it
    (_parskip_applies) and before a display \\predisplaypenalty (10000),
    after one \\postdisplaypenalty (0).  A display's skips are the ones the
    flow set it by (_display_takes_normal; ``col_x_pt`` the page's column,
    which its paragraph's line starts from); an empty box among the
    material is set at the \\baselineskip of the line after it (the
    document's ``line_height_factor`` for a size its leading table does not
    name).  A line's reach is
    _line_page_reach's (with ``max_depth_pt``; its depth its box's as
    ``char_box`` measures it: _line_extent), or for a line only a
    citation's characters stand on its baseline (``citation_bases``)."""
    penalties = typesetting.line_penalties()
    parskip_glue = _VGlue(
        int(round(float(typesetting.paragraph_skip_pt) * _SP_PER_BP)),
        int(round(float(typesetting.paragraph_skip_stretch_pt)
                  * _SP_PER_BP)), 0,
        int(round(float(typesetting.paragraph_skip_shrink_pt)
                  * _SP_PER_BP)), 0)
    hyphen_bases = sorted(float(h[1]) for h in hyphens)

    def hyphen_at(base):
        # A hyphen the breaker set ends the line on ``base``.
        k = bisect.bisect_left(hyphen_bases, base - BASELINE_TOL_PT)
        return (k < len(hyphen_bases)
                and hyphen_bases[k] <= base + BASELINE_TOL_PT)
    count = len(lines)
    # Each line's paragraph: the index of its first glyph (a line no glyph
    # stands on, the line's before it).
    starts = []
    current = None
    for line in lines:
        if line:
            current = _paragraph_start(glyphs, min(line))
        starts.append(current)
    # The display paragraphs among them, where each paragraph ends, and its
    # first and last line on the page that a glyph stands on.
    display_of = {}
    end_of = {}
    first_line_of = {}
    last_line_of = {}
    for index, line in enumerate(lines):
        if line and starts[index] is not None:
            last_line_of[starts[index]] = index
            first_line_of.setdefault(starts[index], index)
    for start in set(starts):
        if start is None:
            continue
        end = _paragraph_end(glyphs, start)
        end_of[start] = end
        if start == 0 and carry.continued:
            whole = tuple(carry.lead) + tuple(glyphs[0:end])
        else:
            whole = tuple(glyphs[start:end])
        if end >= len(glyphs) and carry.tail:
            whole = whole + tuple(carry.tail)
        display_of[start] = _is_display_paragraph(whole, 0, len(whole),
                                                  math_container)
    # Each line's \vadjust material.
    line_at = {}
    for index, line in enumerate(lines):
        for gi in line:
            line_at.setdefault(gi, index)
    adjusts = _vadjusts_by(glyphs, range(len(glyphs)), line_at.get)

    def break_before(start):
        # The hard break opening the paragraph that begins at ``start``,
        # None when it opens the page.
        if start is None or start <= 0:
            return None
        g = glyphs[start - 1]
        return g if (g.is_newline() or g.is_page_break()) else None

    def lead_of(start):
        # The glyphs before the page of the paragraph at ``start``: the
        # carry's lead for the one the page opens inside.
        return carry.lead if (start == 0 and carry.continued) else ()

    def paragraph_penalties(start):
        # The penalties the paragraph at ``start`` is broken with: the
        # document's, and the \clubpenalty and \interlinepenalty its
        # source sets for it (_paragraph_material).
        material = _paragraph_material(glyphs, start, lead_of(start))
        if material is None or (material.club_penalty is None
                                and material.interline_penalty is None):
            return penalties
        changes = {}
        if material.club_penalty is not None:
            changes["club"] = material.club_penalty
        if material.interline_penalty is not None:
            changes["interline"] = material.interline_penalty
        return penalties._replace(**changes)

    def above_skip(start):
        # The skip above the display paragraph at ``start``: the last one
        # the material before it sets, None for none.
        brk = break_before(start)
        material = brk.vertical if brk is not None else None
        found = None
        for item in (material.items if material is not None else ()):
            if type(item) is _VDisplaySkip and item.above:
                found = item
        return found

    def display_normal(start):
        # The choice the display paragraph at ``start`` takes (the flow's:
        # _display_takes_normal), False with no skip above it.
        above = above_skip(start)
        first = first_line_of.get(start)
        if above is None or first is None:
            return False
        left = _line_left_pt(lines[first], glyphs, placed)
        if left is None:
            return False
        before = lines[first - 1] if first > 0 else ()
        line_left = col_x_pt + _list_indent_pt(glyphs, start, typesetting)
        return _display_takes_normal(above, left, before, glyphs, placed,
                                     line_left)

    out = []
    numbers = {}
    for index, line in enumerate(lines):
        start = starts[index]
        if line:
            extent = _line_extent(line, placed, glyphs, char_box)
            strut = (_paragraph_strut(glyphs, start, lead_of(start))
                     if start is not None else None)
            if extent is not None and strut is not None \
                    and strut[1] > extent[1]:
                extent = (extent[0], strut[1])
        else:
            # A line only a citation's characters stand on: their baseline,
            # no depth.
            cite_base = citation_bases.get(index)
            extent = None if cite_base is None else (cite_base, 0.0)
        reach = (None if extent is None
                 else extent[0] + max(0.0, extent[1] - max_depth_pt))
        number = numbers.get(start, 0) + 1
        numbers[start] = number
        if index + 1 >= count or start is None:
            out.append(_PageBreakpoint(reach, (), _NO_GLUE))
            continue
        nxt = lines[index + 1]
        next_start = starts[index + 1]
        if not nxt or extent is None:
            # Before a line only a citation's characters stand on: never
            # the cut.
            out.append(_PageBreakpoint(reach, (), _NO_GLUE))
            continue
        items = []
        for material in adjusts.get(index, ()):
            items.extend(material.items)
        cut_flags = False
        normal = False
        if next_start == start:
            if display_of[start]:
                out.append(_PageBreakpoint(reach, (), _NO_GLUE))
                continue
            # The paragraph's first line is on the page when it began on
            # it; its last when it ends on it, the next line then the last
            # when no later line of it follows on the page.
            first_here = not (start == 0 and carry.continued)
            ends_here = not (end_of[start] >= len(glyphs) and carry.tail)
            last_next = ends_here and last_line_of[start] == index + 1
            # The line breaker's numbers: 1 for the paragraph's first line;
            # past it on a continued paragraph (its first line was before).
            # Its line count matters only where the next line is its last.
            line_number = number if first_here else number + 1
            total = line_number + 1 if last_next else line_number + 2
            end = end_of[start]
            before_display = False
            if end < len(glyphs) and glyphs[end].is_newline():
                after_end = _paragraph_end(glyphs, end + 1)
                after = tuple(glyphs[end + 1:after_end])
                if after_end >= len(glyphs) and carry.tail:
                    after = after + tuple(carry.tail)
                before_display = _is_display_paragraph(after, 0, len(after),
                                                       math_container)
            # The line ends at a discretionary: a hyphen the breaker set on
            # its baseline (a line only a citation's characters stand on,
            # theirs), or an explicit hyphen its next line goes on from.
            base = citation_bases.get(index)
            for i in line:
                pg = placed[i] if 0 <= i < len(placed) else None
                if pg is not None:
                    base = pg.y_baseline_pt + pg.sup_lift_pt
                    break
            disc = base is not None and hyphen_at(base)
            if not disc and line:
                last_glyph = max(line)
                g = glyphs[last_glyph]
                pg = (placed[last_glyph] if 0 <= last_glyph < len(placed)
                      else None)
                if (pg is not None and not getattr(g, "math", False)
                        and not g.url and min(nxt) == last_glyph + 1):
                    # The justify list's rule (justify.discretionary_follows):
                    # its font's hyphen character, a face TeX hyphenates.
                    face = _glyph_face(getattr(g, "family", None),
                                       bool(getattr(g, "bold", False)),
                                       getattr(g, "shape", None), pg.size_pt)
                    disc = _justify.discretionary_follows(
                        g.char, face.hyphenate if face is not None else True)
            pen = _page_builder.line_penalty(line_number, total, disc,
                                             before_display,
                                             paragraph_penalties(start))
            if pen:
                items.append(_VPenalty(min(pen, _page_builder.INF_PENALTY)))
        else:
            newline = next_start - 1
            brk = glyphs[newline] if 0 <= newline < len(glyphs) else None
            material = brk.vertical if brk is not None else None
            if material is not None:
                items.extend(material.items)
                cut_flags = brk.is_newline()
                if display_of.get(next_start, False):
                    normal = display_normal(next_start)
                elif display_of.get(start, False):
                    normal = display_normal(start)
            elif display_of.get(next_start, False):
                # \predisplaypenalty: no break before a display.
                items.append(_VPenalty(_page_builder.INF_PENALTY))
            elif _parskip_applies(glyphs, newline, math_container, carry):
                items.append(parskip_glue)
        next_leading = (_paragraph_baselineskip(glyphs, next_start,
                                                lead_of(next_start))
                        if next_start is not None else None)
        if next_leading is None:
            next_size = max((placed[gi].size_pt for gi in nxt
                             if 0 <= gi < len(placed)
                             and placed[gi] is not None
                             and not glyphs[gi].char.isspace()), default=0.0)
            next_leading = typesetting.leading_pt(
                next_size if next_size > 0.0 else typesetting.body_size_pt,
                line_height_factor)
        candidates, glue = _gap_candidates(
            items, extent[0], extent[1], max_depth_pt, next_leading,
            normal, cut_flags)
        out.append(_PageBreakpoint(reach, candidates, glue))
    return out


def _citation_baselines(marks):
    """Each visual line the citation characters ``marks`` (CitationMark) a
    flow's justify pass set stand on -> its baseline."""
    return {mark.line: mark.baseline_pt for mark in marks}


def _citation_cut(lines, line):
    """The line a page is cut at when ``lines[line]``, a line only the
    characters of a citation broken across lines stand on (it holds no
    glyph), reaches past the text block's bottom: the line the citation
    begins on, the nearest line before it holding a glyph -- a page is cut
    at a glyph, the first of a line, so the citation's lines before the one
    its glyph after it stands on go to the page its first goes to; None
    when no line before it holds one."""
    for prior in range(line - 1, -1, -1):
        if lines[prior]:
            return prior
    return None


def _esphack_kind(g):
    """The kind (justify's) the glyph ``g`` is read as by the rule for the
    spaces after a construct that sets nothing in its line
    (justify.esphack_ignored): a \\nocite NOTHING, a margin note MARGIN, a
    space SPACE, a no-break space NBSP, anything else TEXT (an item that is
    no glue) -- a URL's character or space too: its formula's math-off
    stands last, and its spaces are the formula's (url_breaks)."""
    if isinstance(g, _CitationGlyph) and _sets_nothing(g.cite_command):
        return _justify.NOTHING
    if _is_margin_note(g):
        return _justify.MARGIN
    if g.url:
        return _justify.TEXT
    ch = g.char
    if ch == " ":
        return _justify.SPACE
    if ch == "\u00a0":
        return _justify.NBSP
    return _justify.TEXT


def _space_ignored(glyphs, i, lead=()):
    """Whether the space ``glyphs[i]`` is one TeX's list holds no item for
    (justify.esphack_ignored): it follows -- past other spaces -- a
    construct that sets nothing in its line (a \\nocite, a margin note)
    where glue stood last before that, or the paragraph has not begun.
    Read back from ``i`` over the spaces and what sets nothing before it to
    the glyph before them, or to the paragraph's start (a newline or page
    break, or the start of the paragraph's glyphs: ``glyphs`` continue the
    paragraph whose glyphs before them are ``lead``)."""
    run = []
    before = None
    k = i - 1
    while True:
        if k >= 0:
            g = glyphs[k]
        elif -k <= len(lead):
            g = lead[k]
        else:
            break
        if g.is_newline() or g.is_page_break():
            break
        kind = _esphack_kind(g)
        if kind not in (_justify.SPACE, _justify.NOTHING, _justify.MARGIN):
            before = kind
            break
        run.append(kind)
        k -= 1
    if _justify.NOTHING not in run and _justify.MARGIN not in run:
        return False
    kinds = ([] if before is None else [before]) + run[::-1] + [
        _justify.SPACE]
    return len(kinds) - 1 in _justify.esphack_ignored(kinds)


def _citation_space_factor(box, sf):
    """The space factor after the citation ``box`` (CitationBox) set where
    the space factor was ``sf``: its characters outside a box change it as
    TeX's main loop does, a box sets it to 1000, glue, kerns and penalties
    leave it."""
    for item in box.items:
        if isinstance(item, _CitationItemChar):
            sf = next_space_factor(sf, item.char)
        elif isinstance(item, _CitationItemBox):
            sf = 1000
    return sf


class _ParagraphCapture:
    """What a justify pass records of how it set its paragraphs, for the
    layout of one whole paragraph (_paragraph_lines_steps): each
    paragraph's route and whether it is a display, by its first glyph
    (``routes``: index -> ``(route, display)``); the glyphs the breaker set
    as boxes (``boxes``); the glyph each hyphen it set follows and the
    visual line the hyphen ends (``hyphen_owners``: ``(glyph index,
    line)``, parallel to the hyphens the pass leaves on the engine -- a
    citation's hyphen may end any line the citation stands on, not only
    its glyph's); where each citation it broke across lines ends on
    each of them (``citation_ends``: glyph index -> ``((visual line,
    x_pt), ...)``, in line order); the \\prevdepth its vertical list ends
    with (``last_depth``: its last box's depth, a depth, or None after a
    rule -- _VerticalChain); and the depth of each line box it set a
    paragraph's line in by the breaker's lines (``line_depths``: visual
    line -> depth)."""

    __slots__ = ("routes", "boxes", "hyphen_owners", "citation_ends",
                 "last_depth", "line_depths")

    def __init__(self):
        self.routes = {}
        self.boxes = set()
        self.hyphen_owners = []
        self.citation_ends = {}
        self.last_depth = 0.0
        self.line_depths = {}


class _ParagraphLines:
    """One whole paragraph as the justify pass sets it on its own
    (_paragraph_lines_steps): its ``route`` and whether it is a
    ``display``; and, justified, the column its lines were set in
    (``col_x``), each glyph's place and set width (``x``, ``w``), its line
    (``line_of``), each line's glyphs (``lines``), the glyphs set as boxes
    (``boxes``), each hyphen ending a line, ``(glyph it follows, line it
    ends, x, size, bold, family, shape)`` (``hyphens``), each citation
    character,
    ``(glyph, index, x, line, size, paint)`` (``citations``), and where each
    citation broken across lines ends on each of them, ``{glyph: ((line,
    x), ...)}`` (``ends``), what each glyph paints (``paints``: the
    translation TeX's main loop and a break inside a word set; None: every
    glyph its own character), the \\prevdepth its vertical list ends
    with (``last_depth``: its last line's depth, a depth, or None after a
    rule), and each line's box's depth (``line_depths``, parallel to
    ``lines``: None for one the breaker's lines did not set).  Indices are
    the paragraph's."""

    __slots__ = ("route", "display", "col_x", "x", "w", "line_of", "lines",
                 "boxes", "hyphens", "citations", "ends", "paints",
                 "last_depth", "line_depths")

    def __init__(self, route, display, col_x, x, w, line_of, lines, boxes,
                 hyphens, citations=(), ends=None, paints=None,
                 last_depth=0.0, line_depths=()):
        self.route = route
        self.last_depth = last_depth
        self.line_depths = tuple(line_depths)
        self.display = display
        self.col_x = col_x
        self.x = x
        self.w = w
        # What each glyph paints as the paragraph's lines set it (a
        # ligature's text, nothing, or its own character), or None for
        # all its own characters.
        self.paints = paints
        self.line_of = line_of
        self.lines = lines
        self.boxes = boxes
        self.hyphens = hyphens
        self.citations = citations
        self.ends = {} if ends is None else ends

    def page_lines(self, start, off, count):
        """The lines of a page that holds this paragraph's glyphs ``off`` ..
        ``off + count`` as its glyphs ``start`` .. ``start + count``: each of
        the paragraph's lines from the one holding the first of them up to
        the one holding the glyph after the last (the paragraph's last line
        when none follows), as the page's glyph indices of the ones it
        holds, in order.  The lines between two glyphs' lines hold none: a
        citation broken over them stands on them alone, and they are the
        lines of the page holding the citation's start (a page is never
        cut on them: _citation_cut)."""
        line_of = self.line_of
        out = []
        end = off + count
        last = (max(line_of[end - 1], line_of[end] - 1)
                if end < len(line_of) else len(self.lines) - 1)
        for line in self.lines[line_of[off]:last + 1]:
            out.append([start + p - off for p in line if off <= p < end])
        return out


class _FlowView:
    """A FlowResult read with placements of its own (``placed``): its lines,
    its overflow and the rest as the result holds them -- the natural layout
    of a page whose glue was set (_StretchedPlacements.natural)."""

    __slots__ = ("lines", "overflow_start_idx", "placed")

    def __init__(self, result, placed):
        self.lines = result.lines
        self.overflow_start_idx = result.overflow_start_idx
        self.placed = placed


class _StretchedPlacements(list):
    """The placements of a page whose glue LaTeX's output set
    (FlowEngine._set_page_glue_steps): a list of them, as a FlowResult's
    ``placed`` is, carrying what they were stretched from -- ``natural``,
    the page's natural placements, and ``natural_citations``, the flow's
    citation characters (CitationMark) where they stood -- the layout TeX's
    page builder decided the page's insertions on, before \\@makecol's
    ``\\vbox to\\@colht`` set its glue (FlowEngine.footnote_area_steps
    sets the page's notes from it)."""

    __slots__ = ("natural", "natural_citations")

    def __init__(self, placements, natural, natural_citations):
        super().__init__(placements)
        self.natural = natural
        self.natural_citations = natural_citations


class _ParagraphMemo:
    """One remembered whole-paragraph layout: the key it was laid out under
    (the settings, scale, body glue and whether the paragraph follows a
    display), its glyphs, the atoms it measured (as _FlowRecorder records
    them) and its _ParagraphLines."""

    __slots__ = ("key", "glyphs", "atoms", "lines")

    def __init__(self, key, glyphs, atoms, lines):
        self.key = key
        self.glyphs = glyphs
        self.atoms = atoms
        self.lines = lines


class _FlowRecord:
    """One remembered flow, never changed once made: its key
    (``flow_record_key``) and glyphs, whether and where its glyphs first
    carry inline math, what _FlowRecorder recorded (for the whole page --
    a resumed flow's record joins the remembered prefix's to its own), and
    its finished layout: the values (``_placed_values``) of each placement
    other than a break's, in order, and the indices of the breaks (whose
    placement is None), the carets, the visual lines, the justified hyphen
    marks and citation characters, where its citations broken across lines
    end (``citation_ends``: glyph index -> ``(x_pt, baseline_pt)``), the
    final overflow index, and whether the justify pass laid it out."""

    __slots__ = ("key", "glyphs", "has_math", "first_math", "atoms",
                 "checkpoints", "checkpoint_order", "sweep_states",
                 "justify_states", "footnote_states", "footnote_end",
                 "overflow_line", "placed_values",
                 "placed_breaks", "carets", "lines", "hyphens", "citations",
                 "citation_ends", "final_overflow", "justified")

    def __init__(self, key, glyphs, has_math, first_math, atoms, checkpoints,
                 sweep_states, justify_states, footnote_states, footnote_end,
                 overflow_line, placed_values, placed_breaks,
                 carets, lines, hyphens, final_overflow, justified,
                 citations=(), citation_ends=None):
        self.key = key
        self.glyphs = glyphs
        self.has_math = has_math
        self.first_math = first_math
        self.atoms = atoms
        self.checkpoints = checkpoints
        self.checkpoint_order = tuple(sorted(checkpoints))
        self.sweep_states = sweep_states
        self.justify_states = justify_states
        self.footnote_states = footnote_states
        self.footnote_end = footnote_end
        self.overflow_line = overflow_line
        self.placed_values = placed_values
        self.placed_breaks = placed_breaks
        self.carets = carets
        self.lines = lines
        self.hyphens = hyphens
        self.citations = citations
        self.citation_ends = {} if citation_ends is None else citation_ends
        self.final_overflow = final_overflow
        self.justified = justified


class _FlowResume:
    """Where a flow resumes: checkpoint ``index`` of remembered flow
    ``record``, with what every pass needs to continue there.

    ``greedy_state`` -- the greedy pass's state on reaching the checkpoint
    (its last item counts the lines closed before the checkpoint's open
    line); ``sweep_state`` -- the baseline sweep's values after that open
    line; ``line_count`` -- how many of the page's published visual lines lie
    above the checkpoint (the justify pass's lines when it laid the page out,
    the greedy pass's otherwise); ``prefix_overflow_line`` -- the line among
    those the overflow scan stopped at, or None; ``footnotes_settled`` --
    whether the footnote walk stopped among them.  ``math_before`` -- whether
    a glyph above the checkpoint is inline math."""

    __slots__ = ("record", "index", "math_before", "greedy_state",
                 "sweep_state", "line_count", "prefix_overflow_line",
                 "footnotes_settled")

    def __init__(self, record, index, math_before):
        self.record = record
        self.index = index
        self.math_before = math_before
        self.greedy_state = record.checkpoints[index]
        lines_closed = self.greedy_state[-1]
        self.sweep_state = record.sweep_states[lines_closed]
        if record.justified:
            self.line_count = record.justify_states[index][2]
        else:
            self.line_count = lines_closed + 1
        overflow_line = record.overflow_line
        self.prefix_overflow_line = (
            overflow_line if (overflow_line is not None
                              and overflow_line < self.line_count) else None)
        footnote_end = record.footnote_end
        self.footnotes_settled = (footnote_end is not None
                                  and footnote_end < self.line_count)

    def placed_prefix(self):
        """New PlacedGlyphs equal to the remembered flow's finished ones above
        the checkpoint, None at each break among them."""
        record = self.record
        breaks_above = bisect.bisect_left(record.placed_breaks, self.index)
        made = list(itertools.starmap(PlacedGlyph, itertools.islice(
            record.placed_values, self.index - breaks_above)))
        placed = []
        taken = 0
        for count, index in enumerate(
                itertools.islice(record.placed_breaks, breaks_above)):
            # The placements before break ``index`` that are not breaks.
            upto = index - count
            placed.extend(made[taken:upto])
            placed.append(None)
            taken = upto
        placed.extend(made[taken:])
        return placed

    def justify_resume(self):
        """``_apply_justify``'s ``resume`` for this checkpoint."""
        record = self.record
        (chain_state, prev_was_para, line_count, hyphen_count,
         citation_count) = record.justify_states[self.index]
        return (self.index, chain_state, prev_was_para,
                record.lines[:line_count], record.hyphens[:hyphen_count],
                record.citations[:citation_count],
                {gi: end for gi, end in record.citation_ends.items()
                 if gi < self.index},
                record.carets[:self.index])

    def footnote_resume(self):
        """``_page_footnotes_steps``' ``resume`` for this checkpoint."""
        return (self.line_count,
                self.record.footnote_states[self.line_count])


class MarginNotePlacement:
    """One margin note, placed on its page: its ``atom`` (the
    ``MarginNoteContainer`` in the text), its ``box``
    (``footnote_layout.MarginNoteBox``), the box's left edge ``x_pt`` and
    first baseline ``baseline_pt`` on the page, whether it stands in the
    ``left`` margin, and whether it was ``moved`` down to clear the note
    above (LaTeX's "Marginpar on page n moved")."""

    __slots__ = ("atom", "box", "x_pt", "baseline_pt", "left", "moved")

    def __init__(self, atom, box, x_pt, baseline_pt, left, moved):
        self.atom = atom
        self.box = box
        self.x_pt = x_pt
        self.baseline_pt = baseline_pt
        self.left = left
        self.moved = moved


class FlowEngine:
    """
    Lays out a Document onto the printable column.

    Layout policy (academic-spacing directive):

      - Printable width PRINTABLE_WIDTH_PT (= 396pt, page 612pt
        minus 108pt side margins).
      - Horizontal alignment defaults to DEFAULT_HORIZONTAL_ALIGN
        ("center").  Every line is RE-CENTERED on the column's
        horizontal axis after per-glyph widths are known, so
        adding/removing a character slides the whole line
        symmetrically outward (or inward) from the column center.
        An empty line places its caret exactly at the column
        center -- which is how the cursor initializes dead-center
        on document open.
      - Wrap policy: hard-wrap when the next glyph would push the
        cursor past the right margin.  No word-aware breaking yet.
      - Vertical advance:
            line wrap        -> y += line_height_pt
            hard newline '\\n' -> y += max(line_height_pt,
                                          PARAGRAPH_GAP_PT)

    Two-pass implementation:
      Pass 1 walks left to right, placing glyphs at x = col_x_pt
      and growing x as it goes; tracks which placed-glyph indices
      belong to which line.
      Pass 2 walks each line, computes its actual rendered width,
      and shifts every glyph + caret position on the line by
      dx = (PRINTABLE_WIDTH_PT - line_w) / 2.

    Two passes keep the wrap logic simple (works against a stable
    left margin without knowing final x positions) while producing
    the symmetric-expansion effect the directive requires.
    """

    def __init__(self, metrics, align=None, metrics_router=None,
                 bullet_metrics=None, justify_glue_provider=None,
                 hyphenator=None, justify_body=False, quad_provider=None,
                 incremental=True, italic_provider=None,
                 lig_kern_provider=None, char_box_provider=None):
        self._metrics = metrics
        # char_box_provider: optional callable(char, size_pt, family, bold,
        # shape) -> ``(height_pt, depth_pt)`` of ``char`` in the face text of
        # ``family`` / ``bold`` / ``shape`` is set in at ``size_pt`` (TFM
        # CHARHT, CHARDP), or None when that face's metrics do not carry it.
        # Injected by the front end like the italic provider: a footnote's
        # and a margin note's lines are as tall and as deep as their boxes
        # (footnote_layout.NoteMeasurer.box).  Absent -> each note line is
        # the text line's approximation, as before.
        self._char_box_provider = char_box_provider
        # Its answers, by (char, size, family, bold, shape): TeX's line
        # boxes ask it of every character of a page (_line_char_box).
        self._char_box_memo = {}
        # lig_kern_provider: optional callable(size_pt, family, bold, shape)
        # -> the face text of ``family`` / ``bold`` / ``shape`` is set in at
        # ``size_pt`` as TeX's main loop reads it (lig_kern.LigKernFont: its
        # lig/kern program and the characters it sets), or None when that
        # face has none.  Injected by the front end like the glue provider:
        # each run of characters TeX's main loop translates in one is set as
        # its translation -- its ligatures and kerns -- and a hyphenated
        # word as TeX reconstitutes it.  Absent -> each character is set at
        # its own advance with the kern to the next, as before.
        self._lig_kern_provider = lig_kern_provider
        # italic_provider: optional callable(char, size_pt, family, bold,
        # shape) -> the italic correction (TFM CHARIC) of ``char`` in the
        # face it is set in, in points, or None when that face's metrics are
        # unavailable.  Injected by the front end like the glue provider, so
        # this core engine never reaches for the TFM tables; where LaTeX sets
        # an \/ (monolith_core.italic_correction) the glyph's advance takes
        # it.  Absent -> no correction is set, and none is exported.
        self._italic_provider = italic_provider
        self._align = align or DEFAULT_HORIZONTAL_ALIGN
        # metrics_router: optional callable(glyph) -> FontMetrics
        # so the FlowEngine can use family-correct width metrics
        # per glyph.  If None, fall back to self._metrics for all
        # glyphs.
        self._metrics_router = metrics_router
        # bullet_metrics: optional callable(style, size_pt, bold) -> advance
        # in points, or None when the metric is unavailable.  Injected by the
        # front end so this Qt-free engine can reserve a label box sized from
        # REAL TFM CHARWD without importing the toolkit layer that owns the
        # TFM tables -- the same injection seam the math engine uses for its
        # math_metrics provider.
        #
        # When it is absent or returns None the reserve falls back to the
        # marker character's advance through the ordinary metrics seam.  That
        # is not a second rule: the painter's own fallback is the identical
        # measurement (QtFontMetrics._measure_raw is horizontalAdvance, which
        # is what measure_pt divides by viewport_scale), so the reserved box
        # and the drawn marker agree on either path.
        self._bullet_metrics = bullet_metrics
        # Justify mode (align=='justify') collaborators, injected by the Qt
        # layer so this core engine never reaches for tfm_widths: a callable
        # (size_pt, family=None, bold=False, shape=None) -> justify.FontGlue
        # (the interword fontdimen 2/3/4/7 in sp of the face a space is set
        # in; the body serif when no face is named) and a Slice-2 Hyphenator.
        # Absent -> justify falls back to the existing left-aligned
        # behaviour, so nothing regresses.  The hyphen glyph marks a justify
        # pass produces for the renderer land here.
        self._justify_glue_provider = justify_glue_provider
        self._hyphenator = hyphenator
        # A callable (size_pt) -> the body serif's quad (fontdimen 6) in sp,
        # or None, injected like the glue provider from the same cut: a
        # footnote's \@makefntext box and indent are ems of it. Absent ->
        # no footnote can be set faithfully, and none is laid out.
        self._quad_provider = quad_provider
        self._justify_hyphens = []
        # The characters of the citations the last justify pass set
        # (CitationMark: their glyph, index, place, size and line), as it
        # set them -- left on the engine beside its hyphens, outside the
        # FlowResult -- and where each it broke across lines ends (glyph
        # index -> (x_pt, baseline_pt)).
        self._justify_citations = []
        self._justify_citation_ends = {}
        # Justify BODY text (plain, non-overridden, non-math paragraphs)
        # edge-to-edge, the LaTeX default -- WITHOUT changing self._align,
        # so the alignment pass still centers display math and honours
        # per-line left/center/right overrides.  _apply_justify then
        # re-justifies only the plain paragraphs and leaves the rest where
        # the alignment pass placed them (shifting them vertically to stay
        # in sync with the re-broken justified paragraphs).
        self._justify_body = bool(justify_body)
        self._justify_col_x_pt = None
        self._justify_col_w_pt = None
        # Incremental flow (see flow()): the remembered recent flows, newest
        # first, or None when every flow lays its page out from the first
        # glyph.  Either way the layout is the same; incremental only lays
        # out less of it.
        self._flow_records = [] if incremental else None
        # The whole paragraphs laid out for the paragraphs a page's flow is
        # cut from (_paragraph_lines_steps), newest first: a cache of exact
        # layouts, on every engine.
        self._paragraph_memo = []

    def _bullet_reserve_pt(self, g, style, size_pt, bold, viewport_scale):
        """Width of the label box a line bulleted with `style` reserves.

        Resolution order is the painter's: the injected TFM provider first,
        the marker glyph's own advance through the metrics seam second.  A
        style with no marker character, or a measurement that fails, reserves
        nothing -- the line then lays out exactly as an unbulleted one rather
        than indenting by a fabricated width."""
        advance_pt = None
        if self._bullet_metrics is not None:
            try:
                advance_pt = self._bullet_metrics(style, size_pt, bold)
            except Exception:
                advance_pt = None
        if advance_pt is None:
            marker = BULLET_GLYPH.get(style)
            if not marker:
                return 0.0
            try:
                metrics = (self._metrics_for_glyph(g) if g is not None
                           else self._metrics)
                advance_pt = metrics.measure_pt(
                    marker, size_pt, bold, 1.0)
            except Exception:
                return 0.0
        return bullet_reserve_pt(advance_pt)

    def _ragged_skips_steps(self, glyphs, para, align):
        """The \\leftskip, \\rightskip and \\parfillskip
        (justify.RAGGED_SKIPS) the paragraph whose glyph indices are
        ``para`` is broken with when it is aligned ``align`` -- left,
        centred or right -- throughout (every glyph that states an
        alignment of its own states ``align``; one that states none follows
        its paragraph's, as the justify pass resolves it): LaTeX's
        \\raggedright, \\centering or \\raggedleft, as TeX breaks such a
        paragraph -- its interword glue at its natural width under the space
        factor in force, its lines found by the paragraph's breaker.  None
        otherwise: the greedy placement sets it (a paragraph whose lines the
        user aligned apart, or one of spaces alone, which TeX sets nothing
        of: its spaces stand as typed, aligned as its own).  A step
        generator (monolith_core.resumable): it pauses every ITEM_STRIDE
        glyphs."""
        skips = _justify.RAGGED_SKIPS.get(align)
        if skips is None:
            return None
        holds_more = False
        for lo in range(0, len(para), ITEM_STRIDE):
            if lo:
                yield
            for gi in para[lo:lo + ITEM_STRIDE]:
                g = glyphs[gi]
                own = getattr(g, "align", None)
                if own is not None and own != align:
                    return None
                if getattr(g, "char", None) != " ":
                    holds_more = True
        return skips if holds_more else None

    def _paragraph_indent_pt(self, glyphs, lo, hi, indent_pt, math_container,
                             carry=NO_PARAGRAPH_CARRY):
        """The \\parindent box the paragraph ``glyphs[lo:hi]`` opens with, in
        points, or None for none (TeX's \\noindent).

        Its first glyph's mark decides when it states one (``Glyph.indent``:
        True -- LaTeX's \\indent, an imported paragraph its source indents --
        False, \\noindent; or a width, a box of that width: a list's
        \\listparindent).  Otherwise the document's rule: a justified
        paragraph is indented by ``Typesetting.paragraph_indent_pt`` (an
        empty box when that is 0, as TeX's is), except a list item's (its
        marker opens it), a display, and the paragraph after a display (the
        one the display interrupted, which TeX continues).  An empty
        paragraph opens with nothing.

        ``carry`` is the flow's paragraph carry: the page's first paragraph,
        when the page ``continued`` one begun before it, is that paragraph's
        rest and opens with nothing (its indent stands where it began); the
        paragraph before one the page opens with stands on the page before
        (_opens_after_display)."""
        if lo >= hi:
            return None
        if lo == 0 and carry.continued:
            return None
        first = glyphs[lo]
        mark = getattr(first, "indent", None)
        if mark is False:
            return None
        if type(mark) is float:
            return mark
        indent = float(indent_pt)
        if mark is True:
            return indent
        if getattr(first, "bullet", None) is not None:
            return None
        if _paragraph_align(glyphs, lo, hi, self._align) != "justify":
            return None
        if _is_display_paragraph(glyphs, lo, hi, math_container):
            return None
        if _opens_after_display(glyphs, lo, math_container, carry):
            return None
        return indent

    def _shape_chain(self, glyphs, i, size_pt, bold, math_container,
                     glyph_class, out, before=(), after=()):
        """Set, in ``out``, the run of characters TeX's main loop translates
        in one that holds glyph ``i`` (_main_loop_joins; ``before`` and
        ``after`` the glyphs standing around ``glyphs``), at ``size_pt``
        and ``bold`` -- each of its glyphs' index -> ``(advance_pt, kern_pt,
        paint, join, ligature)``: its advance (its share of its unit's
        width -- a ligature's shared among its characters -- with the kern
        TeX sets after the unit on its last), that kern, what it paints
        (None: its own character; a ligature's text on its first
        character, ``""`` on the others), whether the main loop goes on
        from it to the next, and on the last character of a ligature its
        text (None elsewhere) -- or None for a glyph the run's face does
        not set (another font's character: its own advance, no kern).  The
        run is set by lig_kern.shape_run: broken where the export breaks it
        (lig_kern.run_breaks: before a character a ligature that changes
        the text would take) and each piece translated -- but a URL's,
        whose formula's make_ord forms every ligature of its font (a
        question mark and a grave accent its inverted question mark),
        translated whole, as the export lets pdflatex form them."""
        start = i
        while start > 0 and _main_loop_joins(glyphs, start - 1,
                                             math_container, glyph_class,
                                             before, after):
            start -= 1
        end = i + 1
        while _main_loop_joins(glyphs, end - 1, math_container, glyph_class,
                               before, after):
            end += 1
        for k in range(start, end):
            out[k] = None
        g = glyphs[start]
        font = self._lig_kern_provider(size_pt, g.family, bool(bold),
                                       getattr(g, "shape", None))
        if font is None:
            return
        # A translation one glyph per character cannot carry (no Latin
        # Modern text font makes one) leaves its characters at their own
        # advances (None).
        shaped = _lig_kern.shape_run(
            font, [glyphs[m].char for m in range(start, end)],
            breaks=not g.url)
        for m, unit in enumerate(shaped):
            if unit is not None:
                out[start + m] = (unit.advance_sp / 65536.0,
                                  unit.kern_sp / 65536.0, unit.paint,
                                  unit.join, unit.ligature)

    def _justify_font(self, font):
        """The lig_kern.LigKernFont of a justify descriptor's ``font``
        (``(family, bold, shape, size_pt)``), or None."""
        if self._lig_kern_provider is None or font is None:
            return None
        family, bold, shape, size_pt = font
        return self._lig_kern_provider(size_pt, family, bool(bold), shape)

    def _metrics_for_glyph(self, g):
        """Return the FontMetrics to use for measuring glyph g."""
        if self._metrics_router is None:
            return self._metrics
        try:
            return self._metrics_router(g)
        except Exception:
            return self._metrics

    def _apply_justify(self, result, glyphs, col_x_pt, col_w_pt,
                       col_top_pt, size_pt, viewport_scale,
                       paragraph_gap_pt, line_height_factor, float_boxes=None,
                       *, fg_body, topskip_pt, typesetting, glyph_info,
                       resume=None, recorder=None,
                       paragraph_carry=NO_PARAGRAPH_CARRY, flow_settings=None,
                       capture=None):
        """_apply_justify_steps run to its end."""
        return drive(self._apply_justify_steps(
            result, glyphs, col_x_pt, col_w_pt, col_top_pt,
            size_pt, viewport_scale, paragraph_gap_pt, line_height_factor,
            float_boxes, fg_body=fg_body, topskip_pt=topskip_pt,
            typesetting=typesetting, glyph_info=glyph_info, resume=resume,
            recorder=recorder, paragraph_carry=paragraph_carry,
            flow_settings=flow_settings, capture=capture))

    def _apply_justify_steps(self, result, glyphs, col_x_pt, col_w_pt,
                             col_top_pt, size_pt,
                             viewport_scale, paragraph_gap_pt,
                             line_height_factor, float_boxes=None, *,
                             fg_body, topskip_pt, typesetting, glyph_info,
                             resume=None, recorder=None,
                             paragraph_carry=NO_PARAGRAPH_CARRY,
                             flow_settings=None, capture=None):
        """Re-lay the page the way TeX justifies it, for align=='justify'.

        Text paragraphs only: each paragraph's measured advances become a TeX
        horizontal list, justify.layout_paragraph breaks and glue-sets it, and
        this writes the justified x_pt / y_baseline_pt (and the set width of each
        interword space) onto the EXISTING PlacedGlyphs -- never their class.
        A paragraph carrying a structure -- a math atom, or any atom whose box
        is taller or deeper than its text line (a LaTeX block, an image, a
        table, a text box, a figure: see _holds_structure) -- is out of scope
        here and keeps the greedy positions.  caret_positions, the visual-line
        grouping, and total_height are rebuilt; the hyphen glyph marks the
        renderer needs are recorded in self._justify_hyphens as (x_pt,
        y_baseline_pt, size, bold, family, shape), and the characters of the
        citations it sets -- on every line a citation is broken across --
        in self._justify_citations (CitationMark).

        `float_boxes` (page-relative (x, y, w, h) pt, top-left origin, y down --
        the SAME list the greedy flow threaded) makes this pass honor free-placed
        objects: a paragraph whose full-width Knuth-Plass extent reaches a float
        is re-laid so its lines wrap around the float and fill the free
        segment(s) the float carves, exactly as the left/center/right greedy pass
        already does, instead of composing straight through the object.  A
        paragraph clear of every float keeps the untouched Knuth-Plass full-width
        path, so float-free documents are byte-for-byte unchanged (float_boxes is
        None or empty -> the float branch is never entered).

        ``fg_body`` is the interword glue at ``size_pt`` -- the glue provider's
        answer, asked once by flow(), which also keys its checkpoints on it;
        None leaves the greedy layout untouched (see below).

        The pass walks the glyphs top to bottom one chunk (a paragraph or a
        hard break) at a time, carrying the page's vertical list as TeX builds
        it (_VerticalChain: every line box placed by TeX's interline glue
        below the one before, \topskip above the first) and whether the
        previous chunk was a paragraph; every other value it keeps is per
        chunk.  ``resume`` -- ``(start, chain_state, prev_was_para, lines,
        hyphens, citations, citation_ends, carets)`` -- continues the walk
        at ``start``, a checkpoint (a hard break directly after a
        paragraph), from the values the chunks above it left there: their
        visual lines, hyphen marks, citation characters, where their
        citations broken across lines end, and carets (``carets[k]`` for
        every ``k < start``).  ``recorder`` (a
        ``_FlowRecorder``, or None) receives the walk's values at every
        checkpoint the greedy pass recorded in it.

        ``paragraph_carry`` is flow()'s.  A paragraph it continues -- the
        page's first, opening inside its ``lead``, or its last, running on
        into its ``tail`` -- is broken as the whole paragraph
        (_paragraph_lines_steps, laid out under ``flow_settings``), and is
        set as the whole paragraph is set wherever that layout justifies it
        (and no float on the page reaches it): each of the whole paragraph's
        lines that holds glyphs of the page is a line of the page, each of
        those glyphs where the whole paragraph sets it, each line placed by
        the page's own vertical list, by its own extent; the hyphens ending
        those lines are the page's.  The page's first hard break ends the
        paragraph the page ``continued``: it places no blank line.
        ``capture`` (a ``_ParagraphCapture``, or None) receives how each
        paragraph was set and which glyph each hyphen follows -- for a flow
        from the first glyph (_paragraph_lines_steps).

        A step generator (monolith_core.resumable): it pauses at every
        LINE_STRIDE-th chunk, every ITEM_STRIDE glyphs of a paragraph's
        walks, and inside the paragraph breaker.
        """
        SP = 65536
        col_w_sp = int(round(col_w_pt * SP))
        placed = result.placed
        n = len(glyphs)
        # A math STRUCTURE (Fraction, Matrix, Integral, ...) is detected
        # here by TYPE, exactly as the greedy metrics pass does -- its
        # .math flag is False (that flag is the inline math-mode pen, not a
        # structure), so a flag test alone would miss it and this pass
        # would justify it flush-left.
        from .model_atoms import MathContainer as _MathContainer
        if fg_body is None:
            # No TFM interword glue for this font/size (e.g. the Latin
            # Modern cut could not be located): justification cannot be
            # faithful, so leave the greedy (alignment-pass) layout
            # untouched rather than fabricate glue.  The page then renders
            # exactly as it did before this pass -- a clean fail-safe.
            return
        gap = paragraph_gap_pt if paragraph_gap_pt else 0.0
        # TeX's \parskip, added between two paragraphs (_parskip_applies).
        _parskip_pt = float(typesetting.paragraph_skip_pt)
        # LaTeX \belowdisplayshortskip for the document body size.  This pass
        # RE-SEATS every line vertically (overwriting the greedy Pass 2.5
        # baselines), so the display glue Pass 2.5 added below each display
        # equation must be re-applied HERE too, or it is lost whenever the body
        # is justified (justify_body=True -- the app's default).  Same value and
        # same rule as Pass 2.5.
        disp_below_short_pt = display_below_shortskip_pt(size_pt)

        # A blank / empty line is body-tall, exactly as the greedy pass builds a
        # fresh line (new_h = body size * line_height_factor).
        _lead = typesetting.leading_pt
        body_line_h = _lead(float(size_pt), line_height_factor)

        # Size-aware vertical metrics for one visual line, mirroring the greedy
        # metrics pass EXACTLY: the line's baseline-to-baseline advance is
        # max(body size, tallest-content-glyph-size) * line_height_factor --
        # the same body-floored rule the greedy flow uses (new_h = max(BODY_SIZE,
        # size) * factor), so sub-body text still takes a full body line -- while
        # the baseline sits at the glyph's REAL size * 0.85 ascent. Spaces are
        # vertically transparent (a space never makes a line taller) and a line
        # with no content glyph falls back to body size. This is the whole fix:
        # every justified/centered line is advanced by its own real size instead
        # of one document-wide scalar taken from the last line -- so large text no
        # longer collapses to body spacing the instant the trailing line is an
        # empty (body-height) line, and it never rides up over the top margin.
        def _line_size_steps(idxs):
            s = 0.0
            for lo in range(0, len(idxs), ITEM_STRIDE):
                if lo:
                    yield
                for gi in idxs[lo:lo + ITEM_STRIDE]:
                    pg = placed[gi]
                    if pg is None:
                        continue
                    if glyphs[gi].char.isspace():
                        continue
                    if pg.size_pt > s:
                        s = pg.size_pt
            return s if s > 0.0 else float(size_pt)

        # Whether glyph ``gi`` is a STRUCTURE this pass must not set as a word:
        # a math structure, or any other atom the greedy metrics pass sized by
        # its structure (_is_sized_atom -- that pass's own test: a LaTeX block,
        # an image, a table, a text box, a figure) whose placed box rises above
        # or reaches below the text box of its size, the 0.85 / 0.15 ascent and
        # descent the greedy pass gives every text glyph.  Such a box is taller
        # than the line this pass would give a word, so its paragraph keeps the
        # greedy positions and is seated and advanced by its real extent -- the
        # path math structures take.  An atom whose box is a text box -- a
        # citation, an equation reference -- is set as a word, as before.
        def _holds_structure(gi):
            g = glyphs[gi]
            if isinstance(g, _MathContainer):
                return True
            if not _is_sized_atom(g, _MathContainer):
                return False
            pg = placed[gi]
            if pg is None:
                return False
            return (pg.ascent_pt > pg.size_pt * 0.85
                    or pg.descent_pt > pg.size_pt * 0.15)

        # A structure paragraph (_holds_structure) set into the rebuilt
        # vertical list row by row: every glyph keeps the greedy pass's x and
        # its baseline relative to the others on its row, and each of the
        # paragraph's rows -- its glyphs on one baseline, a raised or lowered
        # prose script on the baseline it was lifted from -- is a line box of
        # its OWN extent: its height the larger of its text's (its tallest
        # text size * 0.85, the body size for a row of none) and its glyphs'
        # placed ascent, its depth the larger of its text's (that size * 0.15)
        # and its glyphs' placed descent, its \baselineskip its text's leading
        # (that size, at least the body size, * line_height_factor).  Each row
        # is placed by the page's vertical chain (_VerticalChain: TeX's
        # interline glue below the row before), and each glyph's caret is its
        # row's top and line height (the larger of the leading and the row's
        # height plus depth).
        # The line boxes are TeX's when the document sets them so
        # (Typesetting.tex_line_boxes): what each line's height and depth
        # are measured by (_line_box).
        _char_box = self._line_char_box(typesetting)

        # A display's skip above it (vertical_list.DisplaySkip) as TeX
        # chooses it (_display_takes_normal), set on the chain before the
        # display's first box: from its left edge ``left`` (the leftmost
        # box of its first line; None for none) and the line before it.
        def _choose_display(para_gis, left):
            above = None
            for item in chain.pending:
                if type(item) is _VDisplaySkip and item.above:
                    above = item
            if above is None or left is None:
                return
            chain.display_next = _display_takes_normal(
                above, left, new_lines[-1] if new_lines else (), glyphs,
                placed,
                col_x_pt + _list_indent_pt(glyphs, para_gis[0], typesetting))

        def _structure_rows_steps(para, chain):
            row_of = {}
            extents = {}
            for k, gi in enumerate(para):
                if not (k + 1) % ITEM_STRIDE:
                    yield
                pg = placed[gi]
                yb = pg.y_baseline_pt
                key = round(yb + pg.sup_lift_pt, 3)
                row_of[gi] = key
                ext = extents.get(key)
                if ext is None:
                    # [text size, max ascent, max descent]
                    ext = extents[key] = [0.0, None, None]
                if not glyphs[gi].char.isspace() and pg.size_pt > ext[0]:
                    ext[0] = pg.size_pt
                if ext[1] is None or pg.ascent_pt > ext[1]:
                    ext[1] = pg.ascent_pt
                if ext[2] is None or pg.descent_pt > ext[2]:
                    ext[2] = pg.descent_pt
            if not extents:
                return
            # A display's skip above it, chosen from the display's left edge
            # (its first row's leftmost box); each row's \vadjust material
            # set below it.
            first_key = min(extents)
            _first_xs = [placed[gi].x_pt for gi in para
                         if row_of[gi] == first_key
                         and not glyphs[gi].char.isspace()]
            _choose_display(para, min(_first_xs) if _first_xs else None)
            adjusts = _vadjusts_by(glyphs, para, row_of.get)
            row_box = {}
            tex_rows = {}
            if _char_box is not None:
                row_gis = {}
                for gi in para:
                    row_gis.setdefault(row_of[gi], []).append(gi)
                for key, gis in row_gis.items():
                    box = _line_box(gis, glyphs, placed, _char_box)
                    if box is not None:
                        tex_rows[key] = box
            # The strut and \baselineskip its source sets it with (a
            # paragraph the page opens inside: the carry's lead holds its
            # first glyph).
            _rows_lead = paragraph_carry.lead if para[0] == 0 else ()
            strut = _paragraph_strut(glyphs, para[0], _rows_lead)
            skip = _paragraph_baselineskip(glyphs, para[0], _rows_lead)
            for key in sorted(extents):
                size, asc_g, desc_g = extents[key]
                size = size if size > 0.0 else float(size_pt)
                if key in tex_rows:
                    # TeX's line box (Typesetting.tex_line_boxes).
                    asc, desc = tex_rows[key]
                else:
                    asc = max(size * 0.85, 0.0 if asc_g is None else asc_g)
                    desc = max(size * 0.15, 0.0 if desc_g is None else desc_g)
                if strut is not None:
                    # The strut its source sets each of its lines with.
                    asc = max(asc, strut[0])
                    desc = max(desc, strut[1])
                # The \\baselineskip its source sets its lines at, else
                # its text's own.
                lead = (skip if skip is not None
                        else _lead(size, line_height_factor))
                base = chain.place(asc, desc, lead)
                for _vm in adjusts.get(key, ()):
                    chain.material(_vm)
                # The row's caret: its text's ascent and depth, or its atoms'
                # ink -- the canvas's caret, whatever box TeX packs the row
                # in.
                caret_asc = max(size * 0.85, 0.0 if asc_g is None else asc_g)
                caret_desc = max(size * 0.15,
                                 0.0 if desc_g is None else desc_g)
                row_box[key] = (caret_asc,
                                max(lead, caret_asc + caret_desc),
                                base - key)
            rows = {}
            for k, gi in enumerate(para):
                if not (k + 1) % ITEM_STRIDE:
                    yield
                asc, lh, dy = row_box[row_of[gi]]
                nb = placed[gi].y_baseline_pt + dy
                placed[gi].y_baseline_pt = nb
                rows.setdefault(round(nb + placed[gi].sup_lift_pt, 3),
                                []).append(gi)
                new_carets[gi] = (placed[gi].x_pt, nb - asc, lh)
            for _yb in sorted(rows):
                new_lines.append(sorted(rows[_yb]))

        # A paragraph the carry continues, justified as the whole paragraph
        # (``whole``, a _ParagraphLines; the paragraph's glyphs on the page
        # ``start`` .. ``start + count`` are its glyphs ``off`` ..
        # ``off + count``): ``wlines`` are the page's lines of it
        # (_ParagraphLines.page_lines), each set as the justify pass sets a
        # broken line -- a box of the page's vertical list of its own
        # extent, from its boxes as the whole paragraph's breaker placed
        # them (its text size, the tallest text box's, the body size for a
        # line of none; its atoms' ink above and below), its leading its
        # text's -- and every glyph where the whole paragraph sets it,
        # shifted by any difference of the two layouts' columns.  The
        # hyphens ending its lines are the page's.
        def _whole_lines_steps(whole, wlines, start, off, count):
            dx = col_x_pt - whole.col_x
            boxes = whole.boxes
            first_line = whole.line_of[off]
            # A line a citation's characters stand on is as tall as the
            # citation's text, set at its glyph's size (the size its marks
            # carry).
            cite_size = {}
            for _cg, _ci, _cx, _cline, _csize, _cpaint in whole.citations:
                if _csize > cite_size.get(_cline, 0.0):
                    cite_size[_cline] = _csize
            extents = []
            _line_at = {}
            for k, line in enumerate(wlines):
                for gi in line:
                    _line_at[gi] = k
            _adjusts = _vadjusts_by(glyphs, range(start, start + count),
                                    _line_at.get)
            # The strut and \baselineskip the paragraph's source sets its
            # lines with (a paragraph the page opens inside: the carry's
            # lead holds its first glyph) -- each line a box of the page's
            # vertical list as the breaker's lines of a paragraph are (the
            # justify pass's _bl_asc / _bl_desc / _bl_h): TeX's box when
            # the document sets them so (_line_box), else its text's
            # ascent and depth or its atoms' ink.
            w_lead = paragraph_carry.lead if start == 0 else ()
            w_strut = _paragraph_strut(glyphs, start, w_lead)
            w_strut_h = w_strut[0] if w_strut is not None else 0.0
            w_strut_d = w_strut[1] if w_strut is not None else 0.0
            w_skip = _paragraph_baselineskip(glyphs, start, w_lead)
            for k, line in enumerate(wlines):
                if k and not k % LINE_STRIDE:
                    yield
                text = cite_size.get(first_line + k, 0.0)
                atom_asc = 0.0
                atom_desc = 0.0
                line_boxes = []
                for gi in line:
                    pg = placed[gi]
                    if (pg is None or (off + gi - start) not in boxes
                            or glyphs[gi].char.isspace()):
                        continue
                    line_boxes.append(gi)
                    if pg.size_pt > text:
                        text = pg.size_pt
                    if pg.char == _MathContainer.MATH_SENTINEL_CHAR:
                        if pg.ascent_pt > atom_asc:
                            atom_asc = pg.ascent_pt
                        if pg.descent_pt > atom_desc:
                            atom_desc = pg.descent_pt
                text = text if text > 0.0 else float(size_pt)
                lead = (w_skip if w_skip is not None
                        else _lead(text, line_height_factor))
                tex_box = (_line_box(line_boxes, glyphs, placed, _char_box)
                           if _char_box is not None else None)
                if tex_box is not None:
                    asc = max(tex_box[0], w_strut_h)
                    desc = max(tex_box[1], w_strut_d)
                else:
                    asc = max(text * 0.85, atom_asc, w_strut_h)
                    desc = max(text * 0.15, atom_desc, w_strut_d)
                base = chain.place(asc, desc, lead)
                for _vm in _adjusts.get(k, ()):
                    chain.material(_vm)
                # The line's caret: its text's ascent and depth, or its
                # atoms' ink.
                caret_asc = max(text * 0.85, atom_asc)
                caret_desc = max(text * 0.15, atom_desc)
                extents.append((base, caret_asc,
                                max(lead, caret_asc + caret_desc)))
            for k, line in enumerate(wlines):
                if k and not k % LINE_STRIDE:
                    yield
                base, asc, height = extents[k]
                for gi in line:
                    p = off + gi - start
                    pg = placed[gi]
                    x = whole.x[p] + dx
                    pg.x_pt = x
                    pg.width_pt = whole.w[p]
                    if (whole.paints is not None
                            and whole.paints[p] is not None):
                        pg.char = whole.paints[p]
                    # A prose script keeps the raise (or drop) it was set
                    # with.
                    pg.y_baseline_pt = base - pg.sup_lift_pt
                    new_carets[gi] = (x, base - asc, height)
                new_lines.append(sorted(line))
            # The hyphens ending the page's lines of it, each on the line it
            # ends (a citation's hyphen on whichever of the citation's lines
            # it ends, which need not be its glyph's).
            lines_before = len(new_lines) - len(wlines)
            for (owner, hline, hx, hsize, hbold, hfamily,
                 hshape) in whole.hyphens:
                if first_line <= hline < first_line + len(wlines):
                    hyphens.append((hx + dx,
                                    extents[hline - first_line][0],
                                    hsize, hbold, hfamily, hshape))
                    if capture is not None:
                        capture.hyphen_owners.append(
                            (start + owner - off,
                             lines_before + hline - first_line))
            # The citations' characters on the page's lines of it -- a
            # citation the page before began included, whose list runs on
            # onto them.
            for glyph, index, cx, line, csize, cpaint in whole.citations:
                if first_line <= line < first_line + len(wlines):
                    citation_marks.append(CitationMark(
                        glyph, index, cx + dx,
                        extents[line - first_line][0], csize,
                        lines_before + line - first_line, cpaint))
            # Where each citation of the slice broken across lines ends on
            # the page's last line of it (what the caret after it stands
            # at, the page's own last glyph's included).
            for p, at in whole.ends.items():
                if not off <= p < off + count:
                    continue
                on_page = [(line, x) for line, x in at
                           if first_line <= line < first_line + len(wlines)]
                if on_page:
                    line, x = on_page[-1]
                    cite_ends[start + p - off] = (
                        x + dx, extents[line - first_line][0])
                    if capture is not None:
                        capture.citation_ends[start + p - off] = tuple(
                            (lines_before + ln - first_line, lx + dx)
                            for ln, lx in on_page)

        new_carets = [(col_x_pt, col_top_pt, body_line_h)] * (n + 1)
        # The alignment pass (which ran before this one) already resolved every
        # line's alignment -- including an EMPTY line's caret, which it centres
        # or right-shifts from pen_align / the per-line override.  This pass
        # rebuilds every caret from the justified layout, but an empty line has
        # no glyph to justify, so its caret must keep the x the alignment pass
        # gave it; otherwise a centre/right empty line snaps back to the column
        # left and only jumps to centre/right on the first keystroke (once a
        # stamped glyph makes the paragraph "overridden").  _prev_carets is that
        # pre-justify caret list; _empty_caret_x reads the aligned x from it and
        # falls back to col_x when the pass left none (left / justify, or a
        # missing entry), so left and justify stay byte-for-byte unchanged.
        _prev_carets = result.caret_positions or ()

        def _empty_caret_x(idx):
            if 0 <= idx < len(_prev_carets):
                cp = _prev_carets[idx]
                if cp is not None:
                    return cp[0]
            return col_x_pt

        def _trailing_segment_caret_x(idx, natural_x):
            """Keep the pre-justify target of a trailing empty segment.

            The alignment pass can synthesize a zero-width block after a
            trailing space so changing the carry-forward alignment moves the
            caret before another character is typed.  This justify pass
            rebuilds every caret and must not overwrite that slot with the
            preceding space's natural right edge.
            """
            if (idx > 0 and idx <= len(glyphs)
                    and getattr(glyphs[idx - 1], "char", None) == " "):
                return _empty_caret_x(idx)
            return natural_x

        new_lines = []
        hyphens = []
        citation_marks = []
        # Where each citation broken across lines ends on the page: glyph
        # index -> (x_pt, baseline_pt) after its last item on its last line
        # here (the caret after the page's last glyph stands there when it
        # is such a citation).
        cite_ends = {}
        # The page's vertical list (_VerticalChain), its first box \topskip
        # below the text top.  A blank line is a box of the body's text line.
        chain = _VerticalChain(col_top_pt, topskip_pt)
        if resume is None and (paragraph_carry.prior
                               or paragraph_carry.prior_items):
            # A rule at the page's top keeps the \prevdepth the page break
            # was met with (a \vspace* after a \newpage): the depth the
            # paragraph before the break ends its list with, as the items
            # after it leave it (_prev_depth_after).
            prior_depth = 0.0
            if paragraph_carry.prior and flow_settings is not None:
                prior_lines = yield from self._paragraph_lines_steps(
                    paragraph_carry.prior, viewport_scale, flow_settings,
                    fg_body, paragraph_carry.prior_follows_display)
                prior_depth = prior_lines.last_depth
            chain = _VerticalChain(
                col_top_pt, topskip_pt,
                (None, 0.0, 0.0,
                 _prev_depth_after(paragraph_carry.prior_items, prior_depth),
                 (), None))
        # What a page break before the page sets at its top (the carry's
        # ``top``: its source's material after the break).
        chain.material(paragraph_carry.top)
        body_asc = float(size_pt) * 0.85
        body_desc = float(size_pt) * 0.15
        # Tracks whether the previous chunk was a content paragraph whose
        # lines were just advanced past. Its terminating hard newline must
        # then charge no further advance (see the newline branch below).  A
        # page that continued a paragraph opens after that paragraph's lines
        # (on the page before).
        prev_was_para = bool(paragraph_carry.continued)
        i = 0
        # A flow resumed at a checkpoint continues the walk there (see the
        # docstring): the chunks above it are not walked again, and what they
        # wrote -- their carets, lines and hyphen marks -- is taken as given.
        if resume is not None:
            (i, _resume_chain, prev_was_para, _resume_lines, _resume_hyphens,
             _resume_citations, _resume_cite_ends, _resume_carets) = resume
            chain = _VerticalChain(col_top_pt, topskip_pt, _resume_chain)
            new_carets[:i] = _resume_carets
            new_lines = list(_resume_lines)
            hyphens = list(_resume_hyphens)
            citation_marks = list(_resume_citations)
            cite_ends = dict(_resume_cite_ends)
        if recorder is not None:
            justify_states = recorder.justify_states
            checkpoints = recorder.checkpoints
        else:
            justify_states = checkpoints = None
        chunks = 0
        while i < n:
            chunks += 1
            if not chunks % LINE_STRIDE:
                yield
            if glyphs[i].is_newline() or glyphs[i].is_page_break():
                # Every checkpoint the greedy pass recorded -- a hard break
                # directly after a paragraph, so the walk reaches it at the top
                # of a chunk -- records the walk's values as they stand there.
                if justify_states is not None and i in checkpoints:
                    justify_states[i] = (chain.state, prev_was_para,
                                         len(new_lines), len(hyphens),
                                         len(citation_marks))
                # The caret AT a hard newline is the END of the line just
                # completed: the right edge of the preceding placed glyph on
                # its own line -- the SAME convention the greedy pass emits.
                # Only when there is no such glyph (a newline at the very
                # start, or a blank line between two newlines) does it fall
                # to the fresh column left edge.
                # A hard newline that TERMINATES a paragraph places no box:
                # the paragraph's own lines are in the list, and charging the
                # newline again would insert one blank line per Enter. A
                # genuine blank line (no paragraph just placed precedes it) is
                # a box of the body's text line, with the paragraph gap below
                # it, mirroring the greedy pass's blank-line rule.
                blank_base = None
                # The vertical material the source sets at this break
                # (Glyph.vertical): between two paragraphs, the whole list
                # its macros set there, its \parskip among it; at a page
                # break, what it sets on this page is below the page's text,
                # where nothing follows it.
                _vmat = glyphs[i].vertical
                if _vmat is not None and glyphs[i].is_page_break():
                    _vmat = None
                    _vbreak = True
                else:
                    _vbreak = glyphs[i].vertical is not None
                if prev_was_para:
                    prev_was_para = False
                    if _vbreak:
                        chain.material(_vmat)
                    # TeX's \parskip between two paragraphs.
                    elif _parskip_pt and _parskip_applies(glyphs, i,
                                                          _MathContainer,
                                                          paragraph_carry):
                        chain.add(_parskip_pt)
                elif _vbreak:
                    # A break holding its source's vertical material is no
                    # blank line: it stands for that material alone.
                    chain.material(_vmat)
                else:
                    blank_base = chain.place(body_asc, body_desc, body_line_h)
                    chain.add(gap)
                if (i > 0 and placed[i - 1] is not None
                        and (i - 1) in cite_ends):
                    # The paragraph ends in a citation broken across lines:
                    # after its last item, on its last line.
                    _pv = placed[i - 1]
                    _cx, _cbase = cite_ends[i - 1]
                    new_carets[i] = (_cx, _cbase - _pv.size_pt * 0.85,
                                     _lead(_pv.size_pt, line_height_factor))
                elif i > 0 and placed[i - 1] is not None:
                    _pv = placed[i - 1]
                    _pv_asc = _pv.size_pt * 0.85
                    _natural_x = _pv.x_pt + _pv.width_pt
                    new_carets[i] = (_trailing_segment_caret_x(
                                         i, _natural_x),
                                     _pv.y_baseline_pt - _pv_asc,
                                     _lead(_pv.size_pt, line_height_factor))
                elif blank_base is not None:
                    new_carets[i] = (_empty_caret_x(i), blank_base - body_asc,
                                     body_line_h)
                else:
                    new_carets[i] = (_empty_caret_x(i),
                                     chain.baseline_for(body_asc, body_line_h)
                                     - body_asc, body_line_h)
                i += 1
                continue
            # The paragraph: every glyph up to the next hard break, found
            # ITEM_STRIDE glyphs at a time with a pause between.
            start = i
            while True:
                stop = min(n, i + ITEM_STRIDE)
                while i < stop and not (glyphs[i].is_newline()
                                        or glyphs[i].is_page_break()):
                    i += 1
                if i < stop or i >= n:
                    break
                yield
            para = list(range(start, i))
            # A DISPLAY (a structure standing alone: _holds_structure, a math
            # atom or an atom taller or deeper than its text line, with nothing
            # but spaces beside it), or a paragraph the user has explicitly
            # aligned left/center/right (Ctrl+E stamps glyph.align), is NOT
            # justified -- it keeps the greedy pass's horizontal placement, so
            # this composes with the alignment feature instead of clobbering it.
            # This pass rebuilds the page's vertical list, so the paragraph's
            # rows (their internal x and relative baselines -- math structure,
            # centering -- preserved) are set into it row by row and stay in
            # vertical sync with the justified paragraphs around it.  A
            # justified paragraph holding inline math
            # or atoms is set as TeX sets it: its formulas' glue and penalties
            # and its atoms' boxes in the list it breaks.
            # Justify a paragraph ONLY when its RESOLVED alignment is actually
            # 'justify'.  A per-glyph override wins; a paragraph with no override
            # (align=None) resolves to the document default self._align (==
            # DEFAULT_HORIZONTAL_ALIGN) exactly as the alignment pass resolves it
            # -- so a default paragraph follows that default (e.g. center) and is
            # NOT clobbered flush-left by this pass.  Previously only an EXPLICIT
            # left/center/right override was treated as "overridden", so a default
            # (align=None) paragraph was justified even when the document default
            # was center/left/right -- the empty caret sat centered but the first
            # typed glyph snapped to the justified column-left.
            # The paragraph's first explicit alignment, whether it holds a
            # math structure, and the rest below, each one walk of the
            # paragraph ITEM_STRIDE glyphs at a time with a pause between.
            _para_override = None
            for lo in range(0, len(para), ITEM_STRIDE):
                if lo:
                    yield
                _para_override = next(
                    (a for a in (getattr(glyphs[gi], 'align', None)
                                 for gi in para[lo:lo + ITEM_STRIDE])
                     if a in ('left', 'center', 'right', 'justify')), None)
                if _para_override is not None:
                    break
            _para_align = _para_override if _para_override is not None \
                else self._align
            overridden = (_para_align != 'justify')
            _has_struct = False
            for lo in range(0, len(para), ITEM_STRIDE):
                if lo:
                    yield
                if any(_holds_structure(gi)
                       for gi in para[lo:lo + ITEM_STRIDE]):
                    _has_struct = True
                    break
            # A DISPLAY-math paragraph is a math structure standing alone -- a
            # math atom with no real text beside it (whitespace is vertically
            # transparent).  This is the SAME test Pass 2.5 uses
            # (saw_math and not saw_text): it gets \belowdisplayshortskip below
            # it; an INLINE-math paragraph (a structure sharing the line with
            # text) does not.
            _para_is_display = _has_struct
            if _has_struct:
                for lo in range(0, len(para), ITEM_STRIDE):
                    if lo:
                        yield
                    if any((not _holds_structure(gi))
                           and (not glyphs[gi].char.isspace())
                           for gi in para[lo:lo + ITEM_STRIDE]):
                        _para_is_display = False
                        break
            # A paragraph aligned left, centred or right throughout is broken
            # as TeX breaks it: by the paragraph's breaker, with LaTeX's
            # \raggedright, \centering or \raggedleft skips
            # (_ragged_skips_steps) -- its spaces at their natural widths
            # under the space factor, a citation in it broken across its
            # lines where its glue lets it, as the justified paragraph's are.
            _skips = _justify.JUSTIFIED_SKIPS
            if overridden and not _para_is_display:
                _rag = yield from self._ragged_skips_steps(
                    glyphs, para, _para_align)
                if _rag is not None:
                    _skips = _rag
                    overridden = False
            # A paragraph the carry continues (see the docstring) is broken
            # as the whole paragraph, which decides how it is set: its lines
            # when the whole paragraph is broken by the breaker (justified,
            # or ragged as above: its skips its alignment's), else the
            # greedy placement below, as it would be.
            _lead_here = paragraph_carry.lead if start == 0 else ()
            _tail_here = paragraph_carry.tail if i >= n else ()
            _whole = None
            if (_lead_here or _tail_here) and flow_settings is not None:
                _whole = yield from self._paragraph_lines_steps(
                    _lead_here + tuple(glyphs[start:i]) + _tail_here,
                    viewport_scale, flow_settings, fg_body,
                    _opens_after_display(glyphs, start, _MathContainer,
                                         paragraph_carry))
                overridden = _whole.route == _ROUTE_ROWS
                _para_is_display = _whole.display
                if start == 0 and _lead_here and chain.base is None:
                    # The page opens inside a paragraph a forced break in
                    # its line on the page before ended that page (a
                    # \pagebreak in it): what that line's \vadjust material
                    # holds after the break stands at the page's top, the
                    # line's depth the \prevdepth it goes on from (TeX
                    # leaves both on the contribution list).
                    _rest, _rest_depth = _forced_break_rest(
                        _whole, len(_lead_here),
                        _lead_here + tuple(glyphs[start:i]) + _tail_here)
                    if _rest:
                        if _rest_depth is not None:
                            chain.prev = _rest_depth
                        chain.material(_VMaterial(_rest))
                _skips = (_justify.RAGGED_SKIPS.get(
                    _para_align, _justify.JUSTIFIED_SKIPS)
                    if not overridden else _justify.JUSTIFIED_SKIPS)
            if overridden or _para_is_display:
                # This paragraph keeps the greedy pass's horizontal placement and
                # the baselines of its rows relative to each other (math
                # structure, per-line centering); the pass sets it into the
                # rebuilt vertical list row by row, each row a line box of its
                # OWN extent -- a row holding a tall atom by the atom's real
                # height and depth, a row of text by its text's size
                # (_structure_rows_steps) -- so large centered/left/right text
                # is seated by its own ascent (never riding up over the
                # margin) and advanced by its own leading, and a structure
                # never collides with its neighbours.
                yield from _structure_rows_steps(para, chain)
                # LaTeX \belowdisplayshortskip: push every later line down by one
                # display skip below a display equation, so stacked displays
                # breathe as pdflatex renders them.  Mirrors the Pass 2.5 rule
                # exactly; only a math-only paragraph qualifies (inline math,
                # aligned text, and bulleted paragraphs add nothing here).
                if _para_is_display and not (
                        i < n and glyphs[i].vertical is not None):
                    chain.add(disp_below_short_pt)
                if capture is not None:
                    capture.routes[start] = (_ROUTE_ROWS, _para_is_display)
                prev_was_para = True
                continue
            # The paragraph's text size: its tallest text glyph's (the body
            # size for a paragraph of none).  A paragraph wrapped around a
            # float is set in line boxes of that text -- its ascent and depth,
            # its leading -- as the breaker's lines of a uniform paragraph
            # are.
            _para_size_pt = yield from _line_size_steps(para)
            _fl_h = _lead(_para_size_pt, line_height_factor)
            _fl_asc = _para_size_pt * 0.85
            _fl_desc = _para_size_pt * 0.15
            # A carried paragraph whose lines on the page reach a float is
            # wrapped around it (the float path, below), whatever the page's
            # own breaking of it would reach.
            _force_float = False
            if _whole is not None and _whole.route == _ROUTE_KP:
                _off = len(_lead_here)
                _wlines = _whole.page_lines(start, _off, len(para))
                _reaches_float = False
                if float_boxes:
                    _float_top = (chain.baseline_for(_fl_asc, _fl_h)
                                  - _fl_asc)
                    _reaches_float = float_bands_overlapping(
                        _float_top, _float_top + len(_wlines) * _fl_h,
                        float_boxes, FLOAT_WRAP_MARGIN_PT)
                if not _reaches_float:
                    yield from _whole_lines_steps(_whole, _wlines, start,
                                                  _off, len(para))
                    if capture is not None:
                        capture.routes[start] = (_ROUTE_KP, False)
                    prev_was_para = True
                    continue
                _force_float = True
            # Bulleted paragraph: reserve the label box at the head exactly as
            # the greedy flow does (col_x += reserve; width -= reserve), so the
            # justified text sits at col_x + reserve and the marker -- drawn on
            # the canvas and emitted in the export as a box hanging LEFT of the
            # text origin -- lands back on the column at col_x, INSIDE it, rather
            # than overflowing into the margin (and onto a page border).  One
            # indent for the whole paragraph: the first line owns the marker and
            # every continuation inherits the indent, matching LaTeX's itemize
            # body -- the SAME reserve the greedy pass applies, via the SAME two
            # helpers, so canvas and PDF stay one measurement.  An unbulleted
            # paragraph reserves nothing, so pcol_* == col_* and its layout is
            # byte-for-byte unchanged.
            pcol_x_pt = col_x_pt
            pcol_w_pt = col_w_pt
            pcol_w_sp = col_w_sp
            _pb_style, _pb_size, _pb_bold = _first_nonbreak_glyph_bullet(
                glyphs, para[0], default=None,
                default_size_pt=float(size_pt), default_bold=False)
            if _pb_style is not None:
                _reserve_pt = self._bullet_reserve_pt(
                    glyphs[para[0]], _pb_style, _pb_size, _pb_bold,
                    viewport_scale)
                if _reserve_pt > 0.0:
                    pcol_x_pt = col_x_pt + _reserve_pt
                    pcol_w_pt = col_w_pt - _reserve_pt
                    pcol_w_sp = int(round(pcol_w_pt * SP))
            # A LaTeX-set list's paragraph: its lines in from the column by
            # the list's depth (\@totalleftmargin: a verse's 1.5em more),
            # and in from its right by the right margins its levels set (a
            # quote's, a quotation's: \linewidth less them), every line
            # alike.
            _list_depth = _first_nonbreak_glyph_list_depth(glyphs, para[0])
            if _list_depth is not None:
                _list_pt = _list_indent_pt(glyphs, para[0], typesetting)
                pcol_x_pt += _list_pt
                pcol_w_pt -= _list_pt + _list_right_inset_pt(
                    glyphs, para[0], typesetting)
                pcol_w_sp = int(round(pcol_w_pt * SP))
            # Interword glue and hyphen width for a glyph of THIS paragraph
            # that names none, sized to its own text -- not the page body
            # size: _para_size_pt (above) is the paragraph's tallest text
            # glyph; the body-size fg_body is the fail-safe when a cut for that
            # size cannot be located.  Every space and every word is then set
            # in its OWN face (_justify_descriptors_steps).
            fg = self._justify_glue_provider(_para_size_pt) or fg_body
            hyphen_width_sp = int(round(
                self._metrics.measure_pt('-', _para_size_pt, False,
                                         viewport_scale) * SP))
            descr, sf_before, space_glue = \
                yield from self._justify_descriptors_steps(
                    glyphs, para, placed, viewport_scale, fg, glyph_info,
                    paragraph_carry.lead, paragraph_carry.tail)
            # The paragraph's indent box (TeX's \parindent), or None.
            _indent_pt = self._paragraph_indent_pt(
                glyphs, para[0], para[-1] + 1,
                typesetting.paragraph_indent_pt, _MathContainer,
                paragraph_carry)
            _indent_sp = (None if _indent_pt is None
                          else int(round(_indent_pt * SP)))
            # A list item's first paragraph opens with its label: the label
            # a box at its natural width, where it begins against the text
            # the opening box, \labelsep after it.
            _label_sep_sp = None
            _label_n = (_list_label_end(glyphs, para[0], para[-1] + 1)
                        - para[0]) if _list_depth is not None else 0
            if _label_n:
                _label_w_sp = 0
                for _k in range(_label_n):
                    _d = descr[_k]
                    if _d.kind in (_justify.SPACE, _justify.NBSP):
                        _sg = _d.glue if _d.glue is not None else fg
                        _adv = (interword_glue(_sg.space, _sg.stretch,
                                               _sg.shrink, _sg.extra,
                                               sf_before[_k]).natural_sp
                                if _d.kind == _justify.SPACE else _sg.space)
                        descr[_k] = _justify.Glyph(_d.char, _adv,
                                                   _justify.LABEL)
                    else:
                        descr[_k] = _d._replace(kind=_justify.LABEL)
                    _label_w_sp += descr[_k].advance_sp
                _box_x_pt, _box_w_pt, _sep_pt = _list_label_box(
                    glyphs[para[0]].list_label, _list_depth, typesetting)
                _box_w_sp = int(round(_box_w_pt * SP))
                _indent_sp = (int(round(_box_x_pt * SP))
                              + max(0, _box_w_sp - _label_w_sp))
                _label_sep_sp = int(round(_sep_pt * SP))
            out = yield from _justify.layout_paragraph_steps(
                descr, pcol_w_sp, fg, self._hyphenator, hyphen_width_sp,
                indent_sp=_indent_sp, label_sep_sp=_label_sep_sp,
                skips=_skips, fonts=self._justify_font)
            # Float-aware justify: if this paragraph's FULL-WIDTH extent reaches
            # any float, the Knuth-Plass full-width layout just computed would
            # compose straight over the object.  Re-lay it wrapped around the
            # float(s) instead -- broken under the shape the floats give its
            # lines at THIS pass's own y (so a paragraph shifted down by
            # justified text above it still wraps the fixed float correctly),
            # each line on its row of the float geometry, at its segment's left
            # edge (_wrap).  The test uses the same wrap margin and the same
            # band-overlap helper the greedy flow uses, so all four alignments
            # decide "this paragraph touches a float" identically.  A paragraph
            # laid full-width that ENDS above the float never enters here, so its
            # untouched Knuth-Plass layout stands -- that is the no-regression
            # gate for float-free paragraphs, including those merely sharing a
            # page with a float.
            _wrap = None
            # The rest of a citation the page before began, set here: where
            # its list's parts stand and what those a break set anew paint.
            _lead_parts = ()
            _lead_paints = {}
            _lead_first = 0
            # The spaces the list sets no glue for, when the descriptors the
            # paragraph was broken from are not the page's alone.
            _wb_ignored = None
            if float_boxes:
                # The paragraph's first line top as the vertical list would
                # place a line of the body's text there.
                _float_top = (chain.baseline_for(_fl_asc, _fl_h) - _fl_asc)
                _para_bottom = _float_top + out.line_count * _fl_h
                if _force_float or float_bands_overlapping(
                        _float_top, _para_bottom, float_boxes,
                        FLOAT_WRAP_MARGIN_PT):
                    # The citations TeX may break across lines (the ones a
                    # page break may run through).
                    _float_cites = {}
                    for _fk, _fgi in enumerate(para):
                        _fg = glyphs[_fgi]
                        if (not isinstance(_fg, _CitationGlyph)
                                or _sets_nothing(_fg.cite_command)
                                or placed[_fgi] is None):
                            continue
                        _fbox = self.citation_box(
                            _fg, placed[_fgi].size_pt, viewport_scale)
                        if (_fbox is not None and _fbox.breakable
                                and _fbox.glues):
                            _float_cites[_fk] = _fbox
                    # A paragraph a page break runs through: a citation
                    # broken across the break is set on each page as the
                    # whole paragraph's lines set it there (its characters
                    # before the next page's first line here, the rest of
                    # one the page before began opening this page's).
                    _float_limits = {}
                    _lead_cite = None
                    if _whole is not None:
                        _w_off = len(_lead_here)
                        _w_next = _w_off + len(para)
                        _w_first = _whole.line_of[_w_off]
                        _w_next_line = (_whole.line_of[_w_next]
                                        if _w_next < len(_whole.line_of)
                                        else None)
                        _here = {id(glyphs[para[_fk]]): _fk
                                 for _fk in _float_cites}
                        _own = {id(glyphs[_g]) for _g in para
                                if isinstance(glyphs[_g], _CitationGlyph)}
                        for (_wg, _wi, _wx, _wline, _wsize,
                             _wpaint) in _whole.citations:
                            _fk = _here.get(id(_wg))
                            if _fk is not None:
                                if (_w_next_line is not None
                                        and _wline >= _w_next_line
                                        and _wi < _float_limits.get(
                                            _fk, len(_float_cites[
                                                _fk].chars))):
                                    _float_limits[_fk] = _wi
                            elif (_wline >= _w_first
                                  and id(_wg) not in _own
                                  and (_lead_cite is None
                                       or _wi < _lead_cite[2])):
                                _lead_cite = (_wg, None, _wi, _wsize)
                        if _lead_cite is not None:
                            _lbox = self.citation_box(
                                _lead_cite[0], _lead_cite[3], viewport_scale)
                            _lead_cite = (None if _lbox is None else
                                          (_lead_cite[0], _lbox,
                                           _lead_cite[2], _lead_cite[3]))
                    # The paragraph as TeX breaks one of a \parshape: each
                    # segment the floats leave on each line a line of the
                    # shape, as wide as the segment (FloatWrap) -- broken
                    # and set by the breaker every paragraph is, hyphenated
                    # where TeX hyphenates, its citations broken where
                    # their lists let them.  Its descriptors are the page's:
                    # a citation the next page's lines go on with ends here
                    # where they begin, and one the page before began opens
                    # the paragraph with its characters from there.
                    _wrap = FloatWrap(_float_top, _fl_h, pcol_x_pt,
                                       pcol_x_pt + pcol_w_pt, float_boxes,
                                       _para_size_pt)
                    _fdescr = list(descr)
                    for _fk, _flimit in _float_limits.items():
                        _fitems = _float_cites[_fk].items
                        _fstop = _float_cites[_fk].char_items[_flimit][0]
                        while _fstop > 0 and not isinstance(
                                _fitems[_fstop - 1], (_CitationItemChar,
                                                      _CitationItemBox)):
                            _fstop -= 1
                        _fdescr[_fk] = _fdescr[_fk]._replace(
                            parts=tuple(_fitems[:_fstop]))
                    if _lead_cite is not None:
                        _lead_first = _lead_cite[1].char_items[
                            _lead_cite[2]][0]
                        _fdescr.insert(0, _justify.Glyph(
                            _lead_cite[0].char, _lead_cite[1].width_sp,
                            _justify.CITE,
                            parts=tuple(_lead_cite[1].items[_lead_first:])))
                    # The em \sloppy's emergency stretch is read in (a
                    # paragraph whose lines TeX's passes leave overfull is
                    # broken as under \sloppy, its lines kept off the
                    # float): its font's quad, or its size for a font
                    # whose quad the glue provider does not read.
                    _em_sp = (fg.quad if fg.quad is not None
                              else int(round(_para_size_pt * SP)))
                    out = yield from _justify.layout_paragraph_steps(
                        _fdescr, pcol_w_sp, fg, self._hyphenator,
                        hyphen_width_sp, indent_sp=_indent_sp,
                        label_sep_sp=_label_sep_sp, skips=_skips,
                        fonts=self._justify_font, shape=_wrap.shape,
                        em_sp=_em_sp)
                    if _lead_cite is not None:
                        out, _lead_parts, _lead_paints = \
                            layout_without_lead(out)
                        _wb_ignored = frozenset(
                            k - 1 for k in _justify.esphack_ignored(
                                [d.kind for d in _fdescr]) if k > 0)
            box_line = {}
            box_x = {}
            placements = out.placements
            for lo in range(0, len(placements), ITEM_STRIDE):
                if lo:
                    yield
                for p in placements[lo:lo + ITEM_STRIDE]:
                    box_line[p.glyph_index] = p.line
                    box_x[p.glyph_index] = p.x_sp
            if _wrap is None:
                # Each Knuth-Plass line's vertical extent from its own boxes
                # (spaces are vertically transparent, exactly as the greedy
                # metrics pass treats them): its text size (the tallest text
                # box; the body size for a line of none), and the ink of its
                # atoms -- a formula's structure, an image, a table, a LaTeX
                # block -- above and below the baseline, as the greedy pass
                # placed them.
                _bl_size = {}
                _bl_atom_asc = {}
                _bl_atom_desc = {}
                _bl_items = list(box_line.items())
                for lo in range(0, len(_bl_items), ITEM_STRIDE):
                    if lo:
                        yield
                    for _bk, _bL in _bl_items[lo:lo + ITEM_STRIDE]:
                        _bpg = placed[para[_bk]]
                        if _bpg is None or glyphs[para[_bk]].char.isspace():
                            continue
                        if _bpg.size_pt > _bl_size.get(_bL, 0.0):
                            _bl_size[_bL] = _bpg.size_pt
                        if _bpg.char == _MathContainer.MATH_SENTINEL_CHAR:
                            if _bpg.ascent_pt > _bl_atom_asc.get(_bL, 0.0):
                                _bl_atom_asc[_bL] = _bpg.ascent_pt
                            if _bpg.descent_pt > _bl_atom_desc.get(_bL, 0.0):
                                _bl_atom_desc[_bL] = _bpg.descent_pt
                # A line a citation's characters stand on is as tall as the
                # citation's text, set at its glyph's size -- on every line it
                # is broken across (its first, where the glyph stands, is
                # counted above).
                for _ck, _cparts in (out.citations or {}).items():
                    _cpg0 = placed[para[_ck]]
                    if _cpg0 is None:
                        continue
                    for _cpart, _cL, _cx in _cparts:
                        if _cpg0.size_pt > _bl_size.get(_cL, 0.0):
                            _bl_size[_cL] = _cpg0.size_pt

                def _bl_text_size(L):
                    s = _bl_size.get(L, 0.0)
                    return s if s > 0.0 else float(size_pt)

                # The \\baselineskip its source sets its lines at (its
                # \\par's), else each line's text's own.
                _bl_skip = _paragraph_baselineskip(glyphs, start, _lead_here)

                def _bl_h(L):
                    if _bl_skip is not None:
                        return _bl_skip
                    return _lead(_bl_text_size(L), line_height_factor)

                # TeX's line boxes (Typesetting.tex_line_boxes): each line as
                # tall and as deep as its glyphs' boxes (_line_box).
                _bl_tex = {}
                if _char_box is not None:
                    _bl_gis = {}
                    for _bk, _bL in _bl_items:
                        _bl_gis.setdefault(_bL, []).append(para[_bk])
                    for _bL, _bgis in _bl_gis.items():
                        _bbox = _line_box(_bgis, glyphs, placed, _char_box)
                        if _bbox is not None:
                            _bl_tex[_bL] = _bbox

                # The strut its source sets each of its lines with.
                _bl_strut = _paragraph_strut(glyphs, start, _lead_here)
                _bl_strut_h = _bl_strut[0] if _bl_strut is not None else 0.0
                _bl_strut_d = _bl_strut[1] if _bl_strut is not None else 0.0

                def _bl_asc(L):
                    # The line's ascent above its baseline: an atom's, when the
                    # line holds one (the formula fixes the baseline, Pass
                    # 2.5's rule), else its text's -- the taller of the two
                    # inks.
                    if L in _bl_tex:
                        return max(_bl_tex[L][0], _bl_strut_h)
                    text = _bl_text_size(L) * 0.85
                    return max(text, _bl_atom_asc.get(L, 0.0), _bl_strut_h)

                def _bl_desc(L):
                    if L in _bl_tex:
                        return max(_bl_tex[L][1], _bl_strut_d)
                    return max(_bl_text_size(L) * 0.15,
                               _bl_atom_desc.get(L, 0.0), _bl_strut_d)

                # Christian's rule for mixed-size lines: the advance TO a line
                # is governed by THAT line's own height, so a line's font size
                # sets the room ABOVE its baseline and never the space beneath
                # it.  Each broken line is a box of the page's vertical list
                # (_VerticalChain): its height the larger of its text's ascent
                # and its atoms', its depth likewise, its \baselineskip its own
                # text's leading -- placed by TeX's interline glue below the
                # box before it (the previous line, or the last box above the
                # paragraph): its leading, unless that would bring the boxes
                # closer than \lineskiplimit, 0pt (a tall formula, an image),
                # then the depth above, \lineskip and its height
                # (_interline_pt).  For a uniform-size paragraph of text every
                # leading is equal and the boxes never come that close.
                # _line_base[L] is line L's baseline on the page.  A display
                # (a formula set alone on its lines) takes its skip above as
                # its first line's left edge decides; each line's \vadjust
                # material is set below it.
                if out.line_count and _is_display_paragraph(
                        glyphs, start, i, _MathContainer):
                    _first_xs = [pcol_x_pt + box_x[k] / float(SP)
                                 for k, L in box_line.items()
                                 if L == 0
                                 and not glyphs[para[k]].char.isspace()]
                    _choose_display(para,
                                    min(_first_xs) if _first_xs else None)
                _adjusts = _vadjusts_by(
                    glyphs, para,
                    lambda gi, _k0=para[0]: box_line.get(gi - _k0))
                _line_base = []
                for _L in range(out.line_count):
                    _line_base.append(chain.place(_bl_asc(_L), _bl_desc(_L),
                                                  _bl_h(_L)))
                    if capture is not None:
                        capture.line_depths[len(new_lines) + _L] = \
                            _bl_desc(_L)
                    for _vm in _adjusts.get(_L, ()):
                        chain.material(_vm)

                def _caret_asc(L):
                    # The caret's reach above the line's baseline: its
                    # text's ascent, or an atom's ink above it -- the
                    # canvas's caret, whatever box TeX packs the line in.
                    return max(_bl_text_size(L) * 0.85,
                               _bl_atom_asc.get(L, 0.0))

                def _caret_top(L):
                    return _line_base[L] - _caret_asc(L)

                def _caret_h(L):
                    return max(_bl_h(L), _caret_asc(L) + max(
                        _bl_text_size(L) * 0.15, _bl_atom_desc.get(L, 0.0)))

                def _x0(L):
                    # Where line L begins.
                    return pcol_x_pt

                def _row(L):
                    # The visual line, from the paragraph's first, line L
                    # stands on.
                    return L

                _row_count = out.line_count
            else:
                # A wrapped paragraph's line stands on its row of the float
                # geometry, at its segment's left edge, every row a line box
                # of the paragraph's text -- its ascent, depth and leading
                # (_fl_asc, _fl_desc, _fl_h) -- as the float geometry lays
                # the rows.
                _numbers = out.line_numbers
                _line_base = [_wrap.top(_wrap.row(_numbers[_L])) + _fl_asc
                              for _L in range(out.line_count)]

                def _caret_top(L):
                    return _line_base[L] - _fl_asc

                def _caret_h(L):
                    return _fl_h

                def _x0(L):
                    return _wrap.x(_numbers[L])

                def _row(L):
                    return _wrap.row(_numbers[L])

                _row_count = (_row(out.line_count - 1) + 1
                              if out.line_count else 0)

            line_glyphs = {}
            for lo in range(0, len(para), ITEM_STRIDE):
                if lo:
                    yield
                for k, gi in enumerate(para[lo:lo + ITEM_STRIDE], lo):
                    if k in box_line:
                        L = box_line[k]
                        x = _x0(L) + box_x[k] / float(SP)
                        placed[gi].x_pt = x
                        # A prose script keeps the raise (or drop) it was set
                        # with.
                        placed[gi].y_baseline_pt = (_line_base[L]
                                                    - placed[gi].sup_lift_pt)
                        line_glyphs.setdefault(L, []).append(gi)
                        new_carets[gi] = (x, _caret_top(L), _caret_h(L))
            # The glyphs a break set anew (a word broken at a line's end
            # inside a run TeX's main loop translates): what each paints
            # and its advance there.
            _cite_paints = {}
            for (_rk, _rpart), (_rpaint, _rw) in (out.reshaped
                                                  or {}).items():
                if _rpart is not None:
                    _cite_paints[(_rk, _rpart)] = _rpaint
                    continue
                if _rk in box_line:
                    _rpg = placed[para[_rk]]
                    _rpg.char = _rpaint
                    _rpg.width_pt = _rw / float(SP)
            # A formula's glue the greedy pass folded into the atom before it
            # is now set: that atom's width runs to the next atom on its line
            # (the glue as set), or is its own advance where the line ends
            # between them (the glue discarded at the break).
            for k in range(1, len(para)):
                d = descr[k]
                if d.kind != _justify.MATH or d.glue is None:
                    continue
                if (k - 1) not in box_line or k not in box_line:
                    continue
                prev_pg = placed[para[k - 1]]
                if box_line[k - 1] == box_line[k]:
                    prev_pg.width_pt = placed[para[k]].x_pt - prev_pg.x_pt
                else:
                    prev_pg.width_pt = descr[k - 1].advance_sp / float(SP)
            # A citation is as wide as its line set its glue.
            for k, width_sp in (out.extents or {}).items():
                if k in box_line:
                    placed[para[k]].width_pt = width_sp / float(SP)
            # Where each citation broken across lines ends: its last line and
            # the x after its last item there.  What follows it continues
            # there, not after the part on its first line (its placed
            # width).
            _cite_end = {}
            for _ck, _cat in (out.ends or {}).items():
                if _ck in box_line and _cat[-1][0] != box_line[_ck]:
                    _cite_end[_ck] = (_cat[-1][0],
                                      _x0(_cat[-1][0])
                                      + _cat[-1][1] / float(SP))

            def _box_end(k):
                # The line box ``k`` ends on and the x it ends at.
                end = _cite_end.get(k)
                if end is not None:
                    return end
                pg = placed[para[k]]
                return box_line[k], pg.x_pt + pg.width_pt

            # The last paragraph position the breaker actually placed a box at.
            # Every non-box position AFTER it is a trailing space on the final
            # line (the run between the last word and \parfillskip); a non-box
            # position BEFORE it is an interior or line-break space handled by
            # the branches below.  -1 when the paragraph placed no box at all
            # (an all-spaces paragraph), which the trailing branch then treats
            # as the whole line.
            last_box_k = max(box_line) if box_line else -1
            # The first: the positions before it open the paragraph.
            first_box_k = min(box_line) if box_line else -1
            # The spaces TeX's list holds no item for: those after a \nocite
            # or a margin note where glue stood before it (\@esphack).
            _ignored = (_wb_ignored if _wb_ignored is not None else
                        _justify.esphack_ignored([d.kind for d in descr]))

            def _glue_at(k):
                # Whether position ``k`` is a space the list sets glue for.
                return (k not in _ignored
                        and glyphs[para[k]].char.isspace())

            def _next_box(k):
                # The position after ``k`` the next box stands at, past the
                # glyphs the breaker set nothing for that are no glue (a
                # \nocite, which prints nothing; a soft hyphen; a space
                # \@esphack ignores): where the glue of a space at ``k``
                # ends.
                j = k + 1
                while (j < len(para) and j not in box_line
                       and not _glue_at(j)):
                    j += 1
                return j

            def _prev_box(k):
                # The position before ``k`` the box before it stands at,
                # past the glyphs the breaker set nothing for that are no
                # glue: where the glue of a space at ``k`` begins.
                j = k - 1
                while j >= 0 and j not in box_line and not _glue_at(j):
                    j -= 1
                return j

            # The line each position the breaker set nothing for stands on.
            _nonbox_line = {}
            for lo in range(0, len(para), ITEM_STRIDE):
                if lo:
                    yield
                for k, gi in enumerate(para[lo:lo + ITEM_STRIDE], lo):
                    if k in box_line:
                        continue
                    prevk, nextk = k - 1, k + 1
                    glue_here = _glue_at(k)
                    nextb = _next_box(k)
                    prevb = _prev_box(k)
                    same = (glue_here and prevb in box_line
                            and nextb in box_line
                            and _box_end(prevb)[0] == box_line[nextb])
                    if (k > 0 and not glue_here
                            and (prevk in box_line or prevk in _nonbox_line)):
                        # A glyph the breaker set nothing for that is no
                        # glue -- a \nocite, which prints nothing; a soft
                        # hyphen; a space \@esphack ignores -- stands where
                        # the list has reached: after its predecessor (a
                        # box, or a space and the glue set for it, or
                        # another of these), taking no width.
                        if prevk in box_line:
                            L, x_end = _box_end(prevk)
                        else:
                            _pp = placed[para[prevk]]
                            L = _nonbox_line[prevk]
                            x_end = _pp.x_pt + _pp.width_pt
                        placed[gi].x_pt = x_end
                        placed[gi].width_pt = 0.0
                    elif (glue_here and 0 <= k < first_box_k
                          and _skips != _justify.JUSTIFIED_SKIPS):
                        # A space opening a ragged or centred paragraph,
                        # before its first box: glue its first line sets at
                        # its natural width (the line's fil absorbs its
                        # slack), so it stands that far before the next
                        # space's start, the last before the box.
                        x_end = placed[para[first_box_k]].x_pt
                        for j in range(first_box_k - 1, k - 1, -1):
                            if _glue_at(j):
                                _sg = space_glue[j] if space_glue[j] \
                                    is not None else fg
                                x_end -= interword_glue(
                                    _sg.space, _sg.stretch, _sg.shrink,
                                    _sg.extra, sf_before[j]).natural_sp \
                                    / float(SP)
                        _sg = space_glue[k] if space_glue[k] is not None \
                            else fg
                        L = box_line[first_box_k]
                        placed[gi].x_pt = x_end
                        placed[gi].width_pt = interword_glue(
                            _sg.space, _sg.stretch, _sg.shrink, _sg.extra,
                            sf_before[k]).natural_sp / float(SP)
                    elif k > last_box_k and glue_here:
                        # Trailing space on the last line.  TeX finishes that
                        # line with \parfillskip (0 plus 1fil), whose infinite
                        # stretch drives every finite interword glue on the
                        # line to its NATURAL width (glue-set ratio 0).  So
                        # this space is set to the natural width tex_glue gives
                        # it for the space factor in force here -- the SAME
                        # width the breaker will assign the glue once the next
                        # character is typed and the word is followed by a real
                        # box.  Its x chains off the immediate predecessor (the
                        # last word's final box, or an earlier trailing space
                        # already placed in this loop), so a run of trailing
                        # spaces advances one natural space at a time. Leaving
                        # it at width 0 -- the old behaviour -- is exactly why
                        # the end-of-paragraph caret (placed[n-1].x + width)
                        # did not move when the space was typed and only jumped
                        # once the next glyph arrived.
                        _sg = space_glue[k] if space_glue[k] is not None \
                            else fg
                        gl = interword_glue(_sg.space, _sg.stretch, _sg.shrink,
                                            _sg.extra, sf_before[k])
                        if k >= 1 and (k - 1) in _cite_end:
                            x_end = _cite_end[k - 1][1]
                        elif k >= 1:
                            _pp = placed[para[k - 1]]
                            x_end = _pp.x_pt + _pp.width_pt
                        else:
                            x_end = _x0(0)
                        L = _box_end(last_box_k)[0] if last_box_k >= 0 else 0
                        placed[gi].x_pt = x_end
                        placed[gi].width_pt = gl.natural_sp / float(SP)
                    elif same:
                        L, x_end = _box_end(prevb)
                        x_next = placed[para[nextb]].x_pt
                        placed[gi].x_pt = x_end
                        placed[gi].width_pt = max(0.0, x_next - x_end)
                    else:
                        if prevk in box_line:
                            L, x_end = _box_end(prevk)
                        else:
                            # No immediate predecessor box -- a run of
                            # consecutive spaces, or a space adjacent to a box
                            # the breaker did not place -- so the previous
                            # branch's per-neighbour test cannot find the line.
                            # Scan outward to the NEAREST placed box (backward
                            # first, then forward) and inherit its line and
                            # edge. Without this the glue glyph is dumped onto
                            # line 0 at the column-left seed, which then leaves
                            # its caret slot at the (col_x_pt, col_top_pt)
                            # initialisation default -- the top-left the caret
                            # jumps to. Only a paragraph with no placed box at
                            # all (all spaces) still falls back to the
                            # column-left origin, which is correct there.
                            jb = prevk
                            while jb >= 0 and jb not in box_line:
                                jb -= 1
                            if jb >= 0:
                                L, x_end = _box_end(jb)
                            else:
                                jf = nextk
                                while jf < len(para) and jf not in box_line:
                                    jf += 1
                                if jf < len(para):
                                    L = box_line[jf]
                                    x_end = placed[para[jf]].x_pt
                                else:
                                    L = 0
                                    x_end = _x0(0)
                        placed[gi].x_pt = x_end
                        placed[gi].width_pt = 0.0
                    _nonbox_line[k] = L
                    # A prose script keeps the raise (or drop) it was set with.
                    placed[gi].y_baseline_pt = (_line_base[L]
                                                - placed[gi].sup_lift_pt)
                    line_glyphs.setdefault(L, []).append(gi)
                    new_carets[gi] = (placed[gi].x_pt, _caret_top(L),
                                      _caret_h(L))
            # The hyphens the breaks set at line ends, each in the face of the
            # glyph it follows: (x, baseline, size, bold, family, shape) --
            # a citation's word's, its character's.
            for hm in out.hyphens:
                hx = _x0(hm.line) + hm.x_sp / float(SP)
                hy = _line_base[hm.line]
                if hm.font is not None:
                    _hfamily, _hbold, _hshape, _hsize = hm.font
                    hyphens.append((hx, hy, _hsize, bool(_hbold), _hfamily,
                                    _hshape))
                else:
                    _hg = glyphs[para[hm.glyph_index]]
                    _hpg = placed[para[hm.glyph_index]]
                    hyphens.append((hx, hy, _hpg.size_pt, bool(_hg.bold),
                                    _hg.family, getattr(_hg, "shape", None)))
                if capture is not None and hm.glyph_index >= 0:
                    capture.hyphen_owners.append(
                        (para[hm.glyph_index],
                         len(new_lines) + _row(hm.line)))
            # Each citation's characters where the breaker set its list --
            # on every line it is broken across -- each on its line's
            # baseline (a superscript's lift the painter's).
            for k, parts in (out.citations or {}).items():
                gi = para[k]
                _cpg = placed[gi]
                _cbox = self.citation_box(glyphs[gi], _cpg.size_pt,
                                          viewport_scale)
                if _cbox is None:
                    continue
                where = {part: (L, x_sp) for part, L, x_sp in parts}
                for index, (item_index, offset) in enumerate(
                        _cbox.char_items):
                    at = where.get(item_index)
                    if at is None:
                        continue
                    L, x_sp = at
                    citation_marks.append(CitationMark(
                        glyphs[gi], index,
                        _x0(L) + (x_sp + offset) / float(SP),
                        _line_base[L], _cpg.size_pt,
                        len(new_lines) + _row(L),
                        _cite_paints.get((k, item_index))))
            for _ck, (_cL, _cx) in _cite_end.items():
                cite_ends[para[_ck]] = (_cx, _line_base[_cL])
                if capture is not None:
                    capture.citation_ends[para[_ck]] = tuple(
                        (len(new_lines) + _row(_eL),
                         _x0(_eL) + _ex / float(SP))
                        for _eL, _ex in out.ends[_ck])
            # The characters of a citation the page before began, where
            # this page's lines set the rest of its list (its glyph stands on
            # the page before), at the size the whole paragraph sets it.
            if _lead_parts:
                _lwhere = {_lead_first + _lpart: (_lL, _lx)
                           for _lpart, _lL, _lx in _lead_parts}
                for _lindex, (_litem, _loffset) in enumerate(
                        _lead_cite[1].char_items):
                    _lat = _lwhere.get(_litem)
                    if _lat is None:
                        continue
                    _lL, _lx = _lat
                    citation_marks.append(CitationMark(
                        _lead_cite[0], _lindex,
                        _x0(_lL) + (_lx + _loffset) / float(SP),
                        _line_base[_lL], _lead_cite[3],
                        len(new_lines) + _row(_lL),
                        _lead_paints.get(_litem - _lead_first)))
            # Each visual line's glyphs: a wrapped paragraph's row holds the
            # lines of each of its segments.
            _row_glyphs = {}
            for L in range(out.line_count):
                _row_glyphs.setdefault(_row(L), []).extend(
                    line_glyphs.get(L, ()))
            for _r in range(_row_count):
                new_lines.append(sorted(_row_glyphs.get(_r, [])))
            if _wrap is None:
                if capture is not None:
                    capture.routes[start] = (_ROUTE_KP, False)
                    capture.boxes.update(para[k] for k in box_line)
            else:
                # Its rows are the paragraph's line boxes; its \vadjust
                # material is set below them (the float path sets its lines
                # a band at a time, the material after the band).
                chain.set_last(_wrap.top(max(_row_count, 1) - 1) + _fl_asc,
                               _fl_desc)
                for _vms in _vadjusts_by(glyphs, para,
                                         lambda gi: 0).values():
                    for _vm in _vms:
                        chain.material(_vm)
                if capture is not None:
                    capture.routes[start] = (_ROUTE_FLOAT, False)
            prev_was_para = True
        # The caret AFTER the last glyph is that glyph's right edge, on its
        # own line -- again the greedy pass's convention.  A document that
        # ends in a newline (or is empty) has no trailing placed glyph, so
        # it keeps the column-left fallback on the fresh final line.
        #
        # That fresh final line's top is where the vertical list would place
        # the next line of the body's text -- the SAME row the paragraph branch
        # seats the first glyph typed there on -- so typing is a vertical
        # no-op.  The page's text height reaches that top.
        next_top = chain.baseline_for(body_asc, body_line_h) - body_asc
        if n > 0 and placed[n - 1] is not None and (n - 1) in cite_ends:
            # A citation broken across lines ends the page: after its last
            # item, on its last line here.
            _lv = placed[n - 1]
            _cx, _cbase = cite_ends[n - 1]
            new_carets[n] = (_cx, _cbase - _lv.size_pt * 0.85,
                             _lead(_lv.size_pt, line_height_factor))
        elif n > 0 and placed[n - 1] is not None:
            _lv = placed[n - 1]
            _lv_asc = _lv.size_pt * 0.85
            _natural_x = _lv.x_pt + _lv.width_pt
            new_carets[n] = (_trailing_segment_caret_x(n, _natural_x),
                             _lv.y_baseline_pt - _lv_asc,
                             _lead(_lv.size_pt, line_height_factor))
        else:
            new_carets[n] = (_empty_caret_x(n),
                             max(col_top_pt, next_top),
                             body_line_h)
        result.caret_positions = list(new_carets)
        result.lines = [list(ln) for ln in new_lines]
        result.total_height_pt = max(body_line_h, next_top - col_top_pt)
        if capture is not None:
            capture.last_depth = chain.prev_depth()
        self._justify_hyphens = hyphens
        self._justify_citations = citation_marks
        self._justify_citation_ends = cite_ends
        self._justify_col_x_pt = col_x_pt
        self._justify_col_w_pt = col_w_pt

    def _paragraph_lines_steps(self, paragraph, viewport_scale,
                               flow_settings, fg_body, follows_display):
        """The layout of ``paragraph`` -- the glyphs (a tuple) of one whole
        paragraph, no hard break among them -- as a page holding nothing else
        sets it (a _ParagraphLines): flowed on its own under
        ``flow_settings`` at ``viewport_scale`` with the body glue
        ``fg_body``, with no float, opening with no indent when it
        ``follows_display`` (_opens_after_display), its lines read from that
        flow's justify pass.  Its horizontal layout is the whole
        paragraph's, wherever on a page it stands: a line's glyphs, their
        places and the hyphen ending it depend on the paragraph and the
        column alone.

        Remembered (newest first, _PARAGRAPH_LINES_KEPT of them) and served
        again for the same glyph objects under the same settings, scale,
        glue and opening while every atom in it measures as it did
        (_first_changed_atom) -- the only part of a glyph measured afresh.

        A step generator (monolith_core.resumable): the flow pauses inside
        itself."""
        key = exact_token((settings_values(flow_settings), viewport_scale,
                            fg_body, bool(follows_display)))
        memo = self._paragraph_memo
        for pos, entry in enumerate(memo):
            if (entry.key == key and entry.glyphs == paragraph
                    and self._first_changed_atom(
                        entry.atoms, len(paragraph), viewport_scale) is None):
                if pos:
                    del memo[pos]
                    memo.insert(0, entry)
                return entry.lines
        capture = _ParagraphCapture()
        recorder = _FlowRecorder()
        from .paragraph_carry import with_follows_display
        carry = (with_follows_display(NO_PARAGRAPH_CARRY)
                 if follows_display else NO_PARAGRAPH_CARRY)
        result = yield from self._flow_layout_steps(
            list(paragraph), viewport_scale, flow_settings, None, (),
            fg_body, None, recorder, paragraph_carry=carry, capture=capture,
            lines_only=True)
        # The flow's hyphens, citation characters and column, which its
        # justify pass left on the engine, taken the moment it ends.
        hyphens = tuple(zip(capture.hyphen_owners, self._justify_hyphens))
        citations = tuple(
            (mark.glyph, mark.index, mark.x_pt, mark.line, mark.size_pt,
             mark.paint)
            for mark in self._justify_citations)
        col_x = self._justify_col_x_pt
        route, display = capture.routes.get(0, (_ROUTE_ROWS, False))
        count = len(paragraph)
        line_of = [0] * count
        lines = []
        for number, line in enumerate(result.lines):
            members = [p for p in line if 0 <= p < count]
            for p in members:
                line_of[p] = number
            lines.append(members)
        placed = result.placed
        lines_out = _ParagraphLines(
            route, display, col_x,
            [placed[p].x_pt if placed[p] is not None else 0.0
             for p in range(count)],
            [placed[p].width_pt if placed[p] is not None else 0.0
             for p in range(count)],
            line_of, lines, frozenset(capture.boxes),
            tuple((owner, line, hyphen[0]) + tuple(hyphen[2:])
                  for (owner, line), hyphen in hyphens), citations,
            dict(capture.citation_ends),
            [placed[p].char if placed[p] is not None else None
             for p in range(count)], capture.last_depth,
            [capture.line_depths.get(number)
             for number in range(len(lines))])
        memo.insert(0, _ParagraphMemo(key, tuple(paragraph),
                                      tuple(recorder.atoms), lines_out))
        del memo[_PARAGRAPH_LINES_KEPT:]
        return lines_out

    def _space_glue(self, cache, g, size_pt):
        """The interword ``justify.FontGlue`` of the space ``g`` set at
        ``size_pt``: its own face's (the glue provider asked for its family,
        weight and shape), cached per face in ``cache``; None when the
        provider has no glue for it."""
        shape = getattr(g, "shape", None)
        key = (g.family, bool(g.bold), shape, size_pt)
        if key not in cache:
            cache[key] = self._justify_glue_provider(
                size_pt, family=g.family, bold=bool(g.bold), shape=shape)
        return cache[key]

    def _justify_descriptors_steps(self, glyphs, para, placed, viewport_scale,
                                   fg, glyph_info, before=(), after=()):
        """The justify list's descriptors for the paragraph whose glyph
        indices are ``para`` (``justify.Glyph``, one per glyph), each glyph
        set as TeX's list sets it:

        - a text glyph is a box of its greedy advance (its pair kern and its
          italic correction folded in, ``glyph_info``'s kern and italic
          correction named), in its own face -- the hyphen of that face, and
          whether TeX hyphenates it (a typewriter face does not);
        - a space is its own face's interword glue (``fg`` where the provider
          has none), a no-break space the same glue after \\nobreak;
        - a formula's glyph or structure is a box, with the glue TeX sets
          before it in its formula (the greedy advance of the atom before it
          gives it back) and the penalty after it; any other atom (an image,
          a table, a LaTeX block, a citation) and a prose script
          (\\textsuperscript's box) a box;
        - a URL's character (url_breaks; ``before`` and ``after`` the
          glyphs standing around ``glyphs``) is its formula's: a box of its
          greedy advance (its kerns, \\scriptspace and italic correction
          folded in) and the penalty TeX puts after it; its space
          \\Url@space's penalty before its face's glue;
        - a footnote's mark is its mark, a margin note its mark between
          \\@bsphack and \\@esphack (MARGIN), a \\nocite nothing (NOTHING):
          the spaces after either are ignored where glue stood before it
          (justify.esphack_ignored);
        - \\\\ and \\linebreak are the line breaks they are.

        ``glyph_info`` is the greedy pass's ``(math_gap_before,
        math_glue_before, math_penalty_after, glyph_kern_pt,
        glyph_italic_pt, glyph_join)`` -- ``glyph_join`` whether TeX's main
        loop goes on from each text glyph to the next (_shape_chain).
        Returns ``(descriptors, sf_before, space_glue)``: the descriptors; the space factor in force at each
        position, walked exactly as justify walks it (a space resets it, a
        text glyph advances it, a formula or a box leaves it at 1000, a mark,
        a margin note, a \\nocite, a no-break space and a line break leave
        it unchanged); and each
        position's interword glue (None but for a space or a no-break
        space).

        A step generator (monolith_core.resumable): it pauses every
        ITEM_STRIDE glyphs."""
        from .model_atoms import MathContainer as _MathContainer
        (math_gap_before, math_glue_before, math_penalty_after,
         glyph_kern_pt, glyph_italic_pt, glyph_join) = glyph_info
        SP = 65536
        last = para[-1]
        descr = []
        sf_before = []
        space_glue = []
        sf = 1000
        glue_cache = {}
        hyphen_cache = {}
        for lo in range(0, len(para), ITEM_STRIDE):
            if lo:
                yield
            for gi in para[lo:lo + ITEM_STRIDE]:
                g = glyphs[gi]
                pg = placed[gi]
                ch = g.char
                width_pt = pg.width_pt
                if math_gap_before is not None and gi < last:
                    # The glue before the next atom of its formula, folded
                    # into this atom's advance by the greedy pass, is set as
                    # glue of its own.
                    width_pt -= math_gap_before[gi + 1]
                adv = int(round(width_pt * SP))
                sf_before.append(sf)
                glue = None
                cite_box = (self.citation_box(g, pg.size_pt,
                                               viewport_scale)
                            if isinstance(g, _CitationGlyph) else None)
                if (isinstance(g, _CitationGlyph)
                        and _sets_nothing(g.cite_command)):
                    # A \\nocite: no item, the space factor kept (resolved
                    # or not -- it prints nothing either way).
                    d = _justify.Glyph(ch, 0, _justify.NOTHING)
                elif _is_margin_note(g):
                    d = _justify.Glyph(ch, adv, _justify.MARGIN)
                elif _is_footnote(g):
                    d = _justify.Glyph(ch, adv, _justify.MARK)
                elif cite_box is not None:
                    # A citation: its list, in the paragraph's in its place.
                    d = _justify.Glyph(ch, cite_box.width_sp, _justify.CITE,
                                       parts=cite_box.items)
                    sf = _citation_space_factor(cite_box, sf)
                elif g.math or _is_sized_atom(g, _MathContainer):
                    math_glue = None
                    if math_glue_before is not None and gi > para[0]:
                        glue_before = math_glue_before[gi]
                        if glue_before is not None:
                            math_glue = _justify.MathGlue(*glue_before)
                    penalty = (math_penalty_after[gi]
                               if math_penalty_after is not None else None)
                    d = _justify.Glyph(ch, adv, _justify.MATH,
                                       glue=math_glue, penalty=penalty)
                    sf = 1000
                elif g.url:
                    atom = _url_atom(glyphs, gi, before, after)
                    if ch == " ":
                        glue = self._space_glue(glue_cache, g,
                                                pg.size_pt) or fg
                        d = _justify.Glyph(ch, adv, _justify.URL_SPACE,
                                           glue=glue,
                                           penalty=atom.space_penalty)
                    else:
                        # xurl's \Urlmuskip before it, \Url@space's
                        # penalty before a formula a line end opens.
                        url_glue = (_justify.MathGlue(
                            *_url_muskip_glue_sp(pg.size_pt))
                            if atom.glue else None)
                        d = _justify.Glyph(ch, adv, _justify.MATH,
                                           glue=url_glue,
                                           penalty=atom.penalty,
                                           before=atom.before)
                        sf = 1000
                elif (getattr(g, "superscript_level", 0)
                      or getattr(g, "subscript_level", 0)):
                    # A prose script: \textsuperscript / \textsubscript set
                    # their text as a formula's box.
                    d = _justify.Glyph(ch, adv, _justify.MATH)
                    sf = 1000
                elif ch == " ":
                    # Glue leaves the space factor as it stands (TeX's
                    # main loop: only a character, a box or a formula sets
                    # it).
                    glue = self._space_glue(glue_cache, g, pg.size_pt) or fg
                    d = _justify.Glyph(ch, adv, _justify.SPACE, glue=glue)
                elif ch == "\u00a0":
                    glue = self._space_glue(glue_cache, g, pg.size_pt) or fg
                    d = _justify.Glyph(ch, adv, _justify.NBSP, glue=glue)
                elif ch == _LINE_BREAK_CHAR:
                    d = _justify.Glyph(ch, 0, _justify.BREAK)
                elif ch == _NEWLINE_BREAK_CHAR:
                    d = _justify.Glyph(ch, 0, _justify.NEWLINE)
                elif ch == _STRETCHED_LINE_BREAK_CHAR:
                    d = _justify.Glyph(ch, 0, _justify.LINEBREAK)
                else:
                    shape = getattr(g, "shape", None)
                    font = (g.family, bool(g.bold), shape, pg.size_pt)
                    hyphen_sp = hyphen_cache.get(font)
                    if hyphen_sp is None:
                        hyphen_sp = int(round(self._metrics_for_glyph(
                            g).measure_pt("-", pg.size_pt, g.bold,
                                          viewport_scale) * SP))
                        hyphen_cache[font] = hyphen_sp
                    face = _glyph_face(g.family, bool(g.bold), shape,
                                       pg.size_pt)
                    italic = glyph_italic_pt[gi]
                    d = _justify.Glyph(
                        ch, adv, _justify.TEXT, font=font,
                        hyphen_sp=hyphen_sp,
                        kern_sp=int(round(glyph_kern_pt[gi] * SP)),
                        italic_sp=(None if italic is None
                                   else int(round(italic * SP))),
                        hyphenate=(face.hyphenate if face is not None
                                   else True),
                        join=bool(glyph_join[gi]) and gi < last)
                    if ch != _justify.SOFT_HYPHEN:
                        sf = next_space_factor(sf, ch or "")
                descr.append(d)
                space_glue.append(glue)
        return descr, sf_before, space_glue

    def _apply_baseline_and_alignment(self, glyphs, lines, result,
                                      col_top_pt, eff_pen_align,
                                      eff_line_height_factor, eff_margin_l_pt,
                                      eff_margin_r_pt, eff_page_w_pt,
                                      eff_border_active,
                                      eff_border_thickness_pt, float_boxes,
                                      sweep_state=None, recorder=None, *,
                                      body_size_pt, typesetting):
        """_apply_baseline_and_alignment_steps run to its end."""
        return drive(self._apply_baseline_and_alignment_steps(
            glyphs, lines, result, col_top_pt, eff_pen_align,
            eff_line_height_factor, eff_margin_l_pt, eff_margin_r_pt,
            eff_page_w_pt, eff_border_active, eff_border_thickness_pt,
            float_boxes, sweep_state=sweep_state, recorder=recorder,
            body_size_pt=body_size_pt, typesetting=typesetting))

    def _apply_baseline_and_alignment_steps(self, glyphs, lines, result,
                                            col_top_pt, eff_pen_align,
                                            eff_line_height_factor,
                                            eff_margin_l_pt, eff_margin_r_pt,
                                            eff_page_w_pt, eff_border_active,
                                            eff_border_thickness_pt,
                                            float_boxes, sweep_state=None,
                                            recorder=None, *, body_size_pt,
                                            typesetting):
        """Pass 2.5 (adaptive text-anchored baseline) and the alignment
        pass: seat every placed glyph on its line's shared baseline, apply
        \\lineskip / display-glue vertical clearance, then re-center /
        left- or right-align / float-wrap each line horizontally.

        Mutates ``result`` (``placed[i].y_baseline_pt``,
        ``caret_positions``) and each dict in ``lines`` (``y_top``,
        ``line_h``, and the horizontal shift the alignment pass applies) IN
        PLACE; returns nothing.  Nothing this method computes is read by
        flow() after it returns -- its entire job is these two mutations.

        The baseline sweep runs top to bottom carrying three values from line
        to line -- the accumulated \\lineskip shift, the previous line's
        bottom ink edge, and whether the previous line was a display; the
        alignment pass treats each line on its own.  ``sweep_state`` is those
        three values as a checkpoint left them (``lines`` are then the lines
        after it); None starts the sweep at the page top.  ``recorder``
        (a ``_FlowRecorder``, or None) receives them after every line, so a
        later flow can resume the sweep there.

        Extracted verbatim from FlowEngine.flow (2026-09-07 audit, D-15
        Stage 3; see fidelity_flow_parity.py for the byte-identical output
        proof).  No line inside this method's body was altered from its
        prior form inside flow() beyond this docstring, the signature, and
        the sweep-state lines that resume and record the sweep (each reads
        or stores the three values; none changes what a line computes); the
        four nested closures below (``_apply_line_shift``,
        ``_float_clear_natural_shift``, ``_seg_resolved_align``,
        ``_apply_segment_alignment``) are unchanged and still close over
        this method's own locals exactly as they closed over flow()'s.
        """
        # Local import (mirrors the identical import in _apply_justify and
        # in flow() itself): avoids a module-load-time circular dependency
        # with model_atoms, per this module's established convention of
        # importing MathContainer lazily in each method that needs it,
        # rather than once at module scope.
        from .model_atoms import MathContainer as _MathContainer
        SENTINEL = _MathContainer.MATH_SENTINEL_CHAR

        # Synthetic text metrics for math-only lines (rule 4).
        FALLBACK_TEXT_ASCENT_PT = body_size_pt * 0.85
        FALLBACK_TEXT_DESCENT_PT = body_size_pt * 0.15
        FALLBACK_TEXT_LINE_H_PT = typesetting.leading_pt(
            body_size_pt, eff_line_height_factor)

        # LaTeX \lineskip clearance (Phase B.2).  With LaTeX-faithful
        # line spacing, the baseline-to-baseline advance is
        # \baselineskip (line_height_factor * size).  When a line
        # carries tall inline math whose ascent would otherwise
        # collide with the previous line's descent, LaTeX inserts
        # \lineskip glue to keep a minimum gap.  We emulate that here
        # with a top-to-bottom sweep: track the previous line's actual
        # bottom edge (baseline + descent, including any math descent
        # overflow), and if the current line's top edge (baseline -
        # ascent, including math ascent overflow) would come closer
        # than \lineskiplimit, push the whole line (and everything
        # below it) down to \lineskip below it.  cum_shift_pt
        # accumulates the downward push so later lines stay consistent.
        #
        # TeX's interline glue (_interline_pt): the line keeps its
        # \baselineskip position unless that brings its box closer than
        # \lineskiplimit (0pt) to the previous line's; then the gap is
        # \lineskip (1pt TeX, whatever the \linespread -- it stretches
        # \baselineskip alone).
        cum_shift_pt = 0.0
        # LaTeX \belowdisplayshortskip for the document body size: the display
        # glue added below each display-math line (see the per-line application
        # at the end of this sweep).  Resolved once here; the body size drives it
        # (TeX keys the display skips on \normalsize), not any single atom size.
        disp_below_short_pt = display_below_shortskip_pt(body_size_pt)
        # Whether the line processed on the PREVIOUS iteration was a display-math
        # line; drives the \belowdisplayshortskip added below it (see the
        # application after the \lineskip clearance in the loop).
        prev_line_was_display = False
        prev_line_bottom_pt = None  # absolute y of previous line's bottom
        # A flow resumed at a checkpoint continues the sweep from the values
        # the lines above that checkpoint left (see the docstring).
        if sweep_state is not None:
            cum_shift_pt, prev_line_bottom_pt, prev_line_was_display = \
                sweep_state
        sweep_states = (recorder.sweep_states if recorder is not None
                        else None)

        # EVERY line is swept, including one that carries no placed glyph --
        # the line the caret lands on the instant Enter is pressed.  An empty
        # line used to be skipped here, which cost it both halves of this pass:
        # its own \lineskip clearance against the ink above, and the
        # cum_shift_pt already granted to the lines above it.  Its caret slot
        # therefore kept the first pass's y, and the caret drew hard against a
        # tall math atom's descent -- zero clearance, or overlapping it once
        # more than one math line had accumulated a shift -- until the first
        # character typed there gave the line a glyph and the correction it had
        # been owed all along.  Sweeping it costs nothing on a line that needs
        # no clearance: with no ink of its own it takes the Rule 4 synthetic
        # body-size metrics below, which are the SAME basis the first pass used
        # for its height (body_size_pt * eff_line_height_factor), so a document
        # with no tall content is laid out exactly as before.
        #
        # The alignment pass already gives the empty caret line its own rule
        # (is_empty_line -> pen_align) for precisely this reason: the caret has
        # to show where the next character will land, not where a line that
        # does not exist yet would have gone.  This is that same rule's
        # vertical half.
        swept = 0
        for line in lines:
            swept += 1
            if not swept % LINE_STRIDE:
                yield
            placed_idxs = line["placed_idxs"]

            # Partition the line's glyphs into text vs math.  Track
            # the relevant maxima from each side.  An empty line has
            # nothing to partition and falls straight through to the
            # Rule 4 synthetic metrics.
            text_ascent_pt = 0.0
            text_descent_pt = 0.0
            text_line_h_pt = 0.0
            max_math_ascent_pt = 0.0
            max_math_descent_pt = 0.0
            max_math_size_pt = 0.0
            saw_text = False
            saw_math = False

            for pidx in placed_idxs:
                pg = result.placed[pidx]
                if pg is None:
                    continue
                if pg.char == SENTINEL:
                    saw_math = True
                    if pg.ascent_pt > max_math_ascent_pt:
                        max_math_ascent_pt = pg.ascent_pt
                    if pg.descent_pt > max_math_descent_pt:
                        max_math_descent_pt = pg.descent_pt
                    if pg.size_pt > max_math_size_pt:
                        max_math_size_pt = pg.size_pt
                elif pg.char.isspace():
                    # Whitespace is VERTICALLY TRANSPARENT.  A space the
                    # user types to gap math atoms still occupies its
                    # horizontal width (placed in the first pass), but
                    # it must NOT count as "text" here -- otherwise it
                    # flips saw_text and disables the math-only
                    # bottom-alignment below, so the atoms would revert
                    # to their own anchors and visibly stagger.  It also
                    # contributes no vertical metrics, so adding a space
                    # never shifts the line's baseline.
                    continue
                else:
                    saw_text = True
                    if pg.ascent_pt > text_ascent_pt:
                        text_ascent_pt = pg.ascent_pt
                    if pg.descent_pt > text_descent_pt:
                        text_descent_pt = pg.descent_pt
                    # Approximate this glyph's natural line height
                    # using the document's resolved line_height_factor
                    # (per-doc Phase B.2; falls back to the global
                    # LINE_HEIGHT_FACTOR for bare-glyph-list callers).
                    # We use size_pt (not ascent_pt) because line
                    # height is font_size * factor, and the glyph's
                    # ascent is ~0.85 of size_pt.
                    g_line_h = typesetting.size_leading_pt(
                        pg.size_pt, eff_line_height_factor)
                    if g_line_h > text_line_h_pt:
                        text_line_h_pt = g_line_h

            # Rule 4: synthetic body-size text metrics when the line has
            # no text glyphs (used only for the text-anchored fallback;
            # a math atom on the line overrides the anchor below).
            if not saw_text:
                text_ascent_pt = FALLBACK_TEXT_ASCENT_PT
                text_descent_pt = FALLBACK_TEXT_DESCENT_PT
                text_line_h_pt = FALLBACK_TEXT_LINE_H_PT

            # Rule 4b (math-only baseline sharing): a line with math
            # atoms but no text still anchors EVERY atom to the shared
            # (synthetic, body-size) baseline computed above -- exactly
            # like a line that has text.  Each structure then self-
            # positions around that baseline via its own
            # baseline_ascent_pt / baseline_descent_pt overrides: a
            # Fraction lifts its bar to the math axis so it reads
            # centered with text, a Sqrt drops its radicand baseline,
            # an operator centers its body.  Anchoring by the BASELINE
            # (not by each atom's bottom edge) is what keeps those
            # reference points aligned ACROSS atoms -- a row of
            # fractions of differing heights share one bar axis instead
            # of staggering upward.  The real per-atom ascent/descent
            # maxima gathered in the first loop feed the overflow /
            # line-height / lineskip arithmetic below unchanged.

            # ----- BASELINE ANCHOR (authorized deviation) -----
            # When the line carries a math atom, the EQUATION fixes the
            # baseline: line_ascent = the math atom's ascent. Text then
            # aligns TO that baseline, so editing text of ANY size never
            # moves the equation -- zero jump regardless of text size.
            # Text-only lines anchor to the text ascent exactly as the
            # original did. `true_top_ascent` (the taller of math/text
            # above the baseline) drives clearance with the line above
            # so nothing collides; `line_descent` (the deeper of
            # math/text below the baseline) drives clearance below.
            anchor_ascent_pt = (max_math_ascent_pt if saw_math
                                else text_ascent_pt)
            true_top_ascent_pt = max(anchor_ascent_pt, text_ascent_pt)
            line_descent_pt = max(max_math_descent_pt, text_descent_pt)

            line_y_top = line["y_top"]

            # Rule 5: page-first-line sacred ground. If the tallest ink
            # would paint above the top margin, bump y_top down so it
            # lands exactly at the margin.
            ascent_overflow_pt = max(0.0,
                                      true_top_ascent_pt - anchor_ascent_pt)
            if (saw_math
                    and line_y_top <= col_top_pt + 0.001
                    and ascent_overflow_pt > 0.0):
                line_y_top += ascent_overflow_pt
                line["y_top"] = line_y_top

            # Apply the accumulated downward shift from \lineskip
            # clearance enforced on earlier lines.
            line_y_top += cum_shift_pt

            # This line's effective TOP ink edge = baseline - tallest
            # ascent = line_y_top + anchor_ascent - true_top_ascent.
            line_top_ink_pt = line_y_top - ascent_overflow_pt

            # \lineskip clearance: keep a minimum gap from the previous
            # line's bottom ink.
            if prev_line_bottom_pt is not None:
                gap = line_top_ink_pt - prev_line_bottom_pt
                if gap < _LINESKIPLIMIT_PT:
                    extra = _LINESKIP_PT - gap
                    line_y_top += extra
                    cum_shift_pt += extra
                    line_top_ink_pt += extra
            line["y_top"] = line_y_top

            # LaTeX \belowdisplayshortskip: when the PREVIOUS line was a display
            # equation, TeX puts display glue below it.  It is added HERE -- after
            # this line's \lineskip clearance has already run against the display's
            # bottom -- so the skip lands ON TOP of the minimum clearance instead
            # of being absorbed by it (adding it before the clearance would only
            # let the clearance contribute that much less "extra" to reach its
            # floor, netting zero between overlapping equations).  Folding it into
            # cum_shift_pt as well pushes every later line down by the same skip,
            # so a run of stacked displays each gain exactly one skip of gap --
            # the measured pdflatex spacing.  \abovedisplayshortskip is \z@ at
            # every body size, so there is no matching above term.
            if prev_line_was_display:
                line_y_top += disp_below_short_pt
                cum_shift_pt += disp_below_short_pt
                line["y_top"] = line_y_top

            line_baseline = line_y_top + anchor_ascent_pt
            for pidx in placed_idxs:
                pg = result.placed[pidx]
                if pg is None:
                    continue
                # Every glyph on the line shares the line baseline. With
                # a math atom present that baseline is the equation's, so
                # text aligns to the equation and the equation never
                # shifts when text is typed.  The per-glyph super/subscript
                # offset (sup_lift_pt) is then re-applied: subtracting it
                # RAISES superscripts above this shared baseline and LOWERS
                # subscripts below it, restoring the lift that re-anchoring
                # would otherwise flatten away.  It is 0 for normal text and
                # math atoms, which therefore stay exactly on line_baseline
                # (math-anchoring behaviour unchanged).
                pg.y_baseline_pt = line_baseline - pg.sup_lift_pt

            # Grow line_h so the next line clears the deeper of text /
            # math descent below the baseline.
            descent_overflow_pt = max(0.0,
                                       line_descent_pt - text_descent_pt)
            needed_line_h = text_line_h_pt + descent_overflow_pt
            if needed_line_h > line["line_h"]:
                line["line_h"] = needed_line_h

            # Track this line's BOTTOM ink edge for the next iteration's
            # \lineskip check.
            line_bottom_ink_pt = line_baseline + line_descent_pt
            prev_line_bottom_pt = line_bottom_ink_pt

            # Remember whether THIS line was a display-math line so the NEXT
            # iteration can add \belowdisplayshortskip below it (applied there,
            # after that line's \lineskip clearance, so the display glue lands on
            # top of the clearance instead of being absorbed by it).  A
            # display-math line is one whose only ink is math, with no text -- a
            # math atom standing alone on its line, the canvas's display equation.
            # An INLINE-math line (math WITH text) and a plain text line are not
            # displays, so they carry no display glue and lay out unchanged.
            prev_line_was_display = (saw_math and not saw_text)

            # Publish this line's FINALIZED geometry to every caret slot that
            # sits on it.  caret_positions[i] is documented as the caret's
            # (x_pt, y_top_pt, line_height_pt); after this sweep the line's
            # authoritative top and height are line["y_top"] / line["line_h"],
            # so without this the array reports the first pass's provisional
            # values and disagrees with the geometry every glyph on the line
            # was just re-seated against.
            #
            # The painter masks that for a line WITH glyphs -- it derives the
            # caret from placed[j].y_baseline_pt, which this sweep corrects --
            # but not for an empty line, whose caret has no glyph to read and
            # falls back to this y.  The blank-line pilcrow, the hit-test's
            # line bands and the export's float-overlap band read it directly
            # in every case.  One array, one meaning, corrected once here.
            #
            # Only the vertical fields are written: x belongs to the alignment
            # pass below, which shifts it through this same caret_idxs
            # bookkeeping.  A line whose geometry the sweep did not move
            # rewrites its slots with the values they already held.
            for cidx in line["caret_idxs"]:
                if 0 <= cidx < len(result.caret_positions):
                    _cx, _cy, _ch = result.caret_positions[cidx]
                    result.caret_positions[cidx] = (
                        _cx, line["y_top"], line["line_h"])

            if sweep_states is not None:
                sweep_states.append((cum_shift_pt, prev_line_bottom_pt,
                                     prev_line_was_display))

        # Alignment pass (unified).  For each line compute its
        # EFFECTIVE alignment, then apply a single horizontal shift.
        # Precedence (highest first):
        #   1. Per-line override (Ctrl+E): the line's first glyph's
        #      `align` attribute, captured as cur_line["align_override"].
        #      When set ("left"/"center"/"right") it wins over the
        #      document rule.
        #   2. Document-level default: self._align.
        #
        # Edge-mode lines are EXEMPT and always left-aligned at their
        # col_x (the page edge) -- the whole point of edge mode is to
        # escape the centered column -- UNLESS the user has placed an
        # explicit override on that line, which is an intentional act
        # that should win.
        #
        # A single shift per line avoids the old double-shift hazard.
        #
        # A "justify" override is placed by this pass from its start side,
        # flush left: only the justify pass distributes a line's glue, and a
        # justified paragraph it does not re-lay (one holding math, or with no
        # glue to set) stays ragged right, as TeX sets a justified paragraph's
        # last line -- never the document default.
        def _greedy_align(override):
            return "left" if override == "justify" else override

        def _apply_line_shift(line, dx):
            if dx == 0.0:
                return
            for idx in line["placed_idxs"]:
                p = result.placed[idx]
                p.x_pt = p.x_pt + dx
            for idx in line["caret_idxs"]:
                cx, cy, ch = result.caret_positions[idx]
                result.caret_positions[idx] = (cx + dx, cy, ch)

        def _float_clear_natural_shift(line):
            """The horizontal shift that returns `line` from its float-carved
            placement to the position it would occupy with NO float on the band
            -- but ONLY when that natural position clears every float on the
            band, so no glyph would paint behind the object. Returns the shift
            in points, or None when the line genuinely meets a float and must
            keep hugging the open segment (the historic smart-left-align).

            A float sharing a line's vertical BAND does not, by itself, displace
            the line: only real HORIZONTAL overlap does. When the line's natural
            full-column placement sits beside the float rather than under it,
            pushing it aside would be the "magnet" defect; when it sits under the
            float, hugging the open segment is what keeps ink from painting
            behind the object. This helper draws exactly that line.

            None (keep the left-pin) whenever:
              * there are no float boxes (defensive; keeps the helper total),
              * the line wrapped around a float on THIS line (seg_idx advanced),
                so it is multi-run and cannot be shifted as one rigid block,
              * the line carries a bullet label (its marker is placed off the
                glyph stream, so shifting only the glyphs would strand it --
                left byte-for-byte as before),
              * the line has no placed glyph, or
              * the line's natural full-column extent still intersects a float
                span (with the same wrap-margin clearance the carve reserves),
                i.e. the object really is on top of the text.
            """
            if not float_boxes:
                return None
            if line.get("seg_idx", 0) != 0:
                return None
            if line.get("bullet_indent_pt", 0.0):
                return None
            if not line["placed_idxs"]:
                return None
            # The alignment this line would take with no float on its band,
            # resolved by the SAME precedence the non-float branch below uses.
            _ov = _greedy_align(line.get("align_override"))
            _edge = (line.get("lm") == "edge")
            if _ov in ("left", "center", "right"):
                nat_align = _ov
            elif _edge:
                nat_align = "left"
            else:
                nat_align = self._align
            if _edge and _ov not in ("left", "center", "right"):
                nat_align = "left"
            # The un-carved (full) column for this line's mode: the carve
            # narrowed col_x/col_w to a segment; recover the column the line
            # would flow in with no float, via the SAME helper the flow uses.
            full_col_x, _full_col_right, full_col_w = _line_layout(
                line.get("lm"), eff_page_w_pt,
                margin_l_pt=eff_margin_l_pt, margin_r_pt=eff_margin_r_pt,
                border_active=eff_border_active,
                border_thickness_pt=eff_border_thickness_pt)
            line_w = line["x_max"] - line["col_x"]
            # Clear of every float on the band? Use the same wrap-margin the
            # carve reserves, so "clear" means the text keeps that clearance --
            # and the SAME text em-box band the carve uses (line_text_band_height),
            # not the full baselineskip box, so a float sitting purely in the
            # leading gap below this line is not treated as sharing its band and
            # cannot force it off its natural (e.g. centered) position.
            spans = float_bands_overlapping(
                line["y_top"],
                line["y_top"] + line_text_band_height(
                    line["line_h"], eff_line_height_factor),
                float_boxes, FLOAT_WRAP_MARGIN_PT)
            target_left = float_clear_target(nat_align, full_col_x,
                                              full_col_w, line_w, spans)
            if target_left is None:
                return None   # natural position sits under a float
            return target_left - line["col_x"]

        def _seg_resolved_align(gi, edge):
            # A glyph's block alignment on a MIXED line: its explicit
            # left/center/right override, else the line's default bucket.  The
            # default bucket resolves to a concrete left/center/right (never
            # "justify", which is meaningless for one block on a shared line);
            # on an edge line it is "left", on a margin line it is the document
            # default when that is a concrete alignment, else "left".
            a = _greedy_align(getattr(glyphs[gi], "align", None)
                              if 0 <= gi < len(glyphs) else None)
            if a in ("left", "center", "right"):
                return a
            if edge:
                return "left"
            if self._align in ("left", "center", "right"):
                return self._align
            return "left"

        def _apply_segment_alignment(line):
            # Per-segment (space-delimited) horizontal alignment.  A line splits
            # at literal spaces into segments; consecutive segments that share an
            # alignment merge into one block at natural width, and flexible slack
            # (TeX \hfill semantics) is inserted only at a SEAM where the
            # alignment changes.  Engages ONLY when a line holds two or more
            # alignment blocks -- every uniformly aligned line (which is every
            # line in any pre-feature document) returns False and is positioned
            # by the unchanged single-shift path below, so existing geometry is
            # byte-identical.  Returns True iff it positioned the line.
            idxs = line["placed_idxs"]
            if not idxs:
                return False
            edge = (line.get("lm") == "edge")
            col_x = line["col_x"]
            col_w = line["col_w"]

            # Alternating runs of space / non-space placed glyphs.
            runs = []
            for gi in idxs:
                p = result.placed[gi] if 0 <= gi < len(result.placed) else None
                is_sp = (p is not None and p.char == " ")
                if runs and runs[-1][0] == is_sp:
                    runs[-1][1].append(gi)
                else:
                    runs.append([is_sp, [gi]])

            # Fold runs into blocks.  A space run between two segments of
            # DIFFERENT alignment is a seam (its width collapses into slack);
            # every other space (internal, leading, trailing) stays with its
            # block at natural width.
            blocks = []          # {"align": a, "gis": [...]}
            seam_gis = []        # seam_gis[k] -> collapsed space gis between block k, k+1
            leading = []
            ri = 0
            nruns = len(runs)
            while ri < nruns and runs[ri][0]:
                leading += runs[ri][1]
                ri += 1
            if ri >= nruns:
                return False     # all-space line: a single (empty) block
            a0 = _seg_resolved_align(runs[ri][1][0], edge)
            blocks.append({"align": a0, "gis": list(leading) + list(runs[ri][1])})
            last_a = a0
            ri += 1
            while ri < nruns:
                # runs alternate, so runs[ri] here is always a space run
                space_gis = runs[ri][1]
                nj = ri + 1
                if nj < nruns and not runs[nj][0]:
                    na = _seg_resolved_align(runs[nj][1][0], edge)
                    if na == last_a:
                        blocks[-1]["gis"] += list(space_gis) + list(runs[nj][1])
                    else:
                        seam_gis.append(list(space_gis))
                        blocks.append({"align": na, "gis": list(runs[nj][1])})
                        last_a = na
                    ri = nj + 1
                else:
                    # trailing spaces (no following segment): keep with last block
                    blocks[-1]["gis"] += list(space_gis)
                    ri = nj

            # Synthetic zero-width trailing block: the carry-forward pen
            # alignment for an empty segment the user opened with a trailing
            # space and then aligned differently.  It owns no glyph (no ink
            # moves) and only re-seats the trailing caret so it previews where
            # the next character lands.  Inert unless a trailing space is
            # present AND pen_align differs from the trailing block -- so a
            # loaded document (pen_align None) never triggers it.
            synth = False
            trailing_space = bool(runs) and runs[-1][0]
            if (eff_pen_align in ("left", "center", "right")
                    and trailing_space
                    and eff_pen_align != blocks[-1]["align"]):
                seam_gis.append(list(runs[-1][1]))
                blocks.append({"align": eff_pen_align, "gis": []})
                synth = True

            if len(blocks) < 2:
                return False

            # Natural extents (internal spaces kept; seam spaces excluded).
            for b in blocks:
                ps = [result.placed[g] for g in b["gis"]
                      if 0 <= g < len(result.placed)
                      and result.placed[g] is not None]
                if ps:
                    b["nat_left"] = min(p.x_pt for p in ps)
                    b["nat_right"] = max(p.x_pt + p.width_pt for p in ps)
                    b["w"] = b["nat_right"] - b["nat_left"]
                else:
                    b["nat_left"] = None
                    b["nat_right"] = None
                    b["w"] = 0.0

            slack = col_w - sum(b["w"] for b in blocks)
            if slack < 0.0:
                slack = 0.0

            def _lead(a):
                return 1 if a in ("center", "right") else 0

            def _trail(a):
                return 1 if a in ("center", "left") else 0

            gap_units = [_lead(blocks[0]["align"])]                 # before block 0
            for k in range(len(blocks) - 1):
                gap_units.append(
                    _trail(blocks[k]["align"]) + _lead(blocks[k + 1]["align"]))
            gap_units.append(_trail(blocks[-1]["align"]))           # after last block
            total_units = sum(gap_units)
            per_unit = (slack / total_units) if total_units > 0 else 0.0

            # Left edge target of each block, left to right.
            targets = []
            cursor = col_x + per_unit * gap_units[0]
            for k, b in enumerate(blocks):
                targets.append(cursor)
                cursor += b["w"] + per_unit * gap_units[k + 1]
            for k, b in enumerate(blocks):
                b["dx"] = 0.0 if b["nat_left"] is None else (targets[k] - b["nat_left"])

            # Per-glyph shift (seam spaces ride with the preceding block; being
            # inkless, their exact x is irrelevant, only their caret matters).
            dx_by_gi = {}
            for k, b in enumerate(blocks):
                for g in b["gis"]:
                    dx_by_gi[g] = b["dx"]
                if k < len(seam_gis):
                    for g in seam_gis[k]:
                        dx_by_gi[g] = b["dx"]
            for gi, dx in dx_by_gi.items():
                if dx != 0.0 and 0 <= gi < len(result.placed):
                    p = result.placed[gi]
                    if p is not None:
                        p.x_pt = p.x_pt + dx

            # Caret shifts.  The caret before a block's first glyph jumps to that
            # block; the synthetic trailing caret seats absolutely at its target;
            # every other caret rides the glyph on its left.
            block_first = {}
            for b in blocks:
                if b["gis"]:
                    block_first[b["gis"][0]] = b["dx"]
            last_slot = line["caret_idxs"][-1] if line["caret_idxs"] else None
            for c in line["caret_idxs"]:
                if not (0 <= c < len(result.caret_positions)):
                    continue
                cx, cy, ch = result.caret_positions[c]
                if synth and c == last_slot:
                    result.caret_positions[c] = (targets[-1], cy, ch)
                    continue
                if c in block_first:
                    dxc = block_first[c]
                elif (c - 1) in dx_by_gi:
                    dxc = dx_by_gi[c - 1]
                elif c in dx_by_gi:
                    dxc = dx_by_gi[c]
                else:
                    dxc = blocks[0]["dx"]
                if dxc:
                    result.caret_positions[c] = (cx + dxc, cy, ch)
            return True

        aligned = 0
        for line in lines:
            aligned += 1
            if not aligned % LINE_STRIDE:
                yield
            override = _greedy_align(line.get("align_override"))
            is_edge = (line.get("lm") == "edge")
            is_empty_line = not line["placed_idxs"]

            if not line.get("float_affected") and _apply_segment_alignment(line):
                continue

            # Resolve effective alignment by precedence.
            if line.get("float_affected"):
                # A float shares this line's vertical BAND, but that alone must
                # not move the line: only real HORIZONTAL overlap does. If the
                # line's natural full-column placement clears every float on the
                # band, the object sits BESIDE the text, not on top of it, and
                # the line must stay exactly where a float-free line would --
                # displacing it would be the "magnet" defect. Only when the
                # natural placement would sit UNDER a float does the line hug the
                # open segment (the historic smart-left-align that keeps ink from
                # painting behind the object).
                _nat_dx = _float_clear_natural_shift(line)
                if _nat_dx is not None:
                    _apply_line_shift(line, _nat_dx)
                    continue
                eff_align = "left"
            elif override in ("left", "center", "right"):
                eff_align = override
            elif is_empty_line and eff_pen_align in (
                    "left", "center", "right"):
                # Empty line carries no glyph override, so consult the
                # document's pen_align (Ctrl+E carry-forward) so the
                # caret sits where the next typed character will land.
                # Without this, an empty line falls through to the doc
                # default (center) and the caret shows centered even
                # though typing would go left -- the reported bug.
                eff_align = eff_pen_align
            elif is_empty_line and eff_pen_align == "justify":
                # A justify-primed empty line has no content to distribute
                # glue across, so "justify" itself has no edge-to-edge
                # meaning yet -- the caret sits flush left, exactly where
                # the first typed character will land once _apply_justify
                # has real text to work with. Without this case the line
                # fell through to the document default (now "center"),
                # which is the reported bug: Ctrl+E onto Justify snapped
                # the caret to center instead of where typing would begin.
                eff_align = "left"
            elif is_edge:
                # Edge lines with no explicit override stay left.
                eff_align = "left"
            else:
                eff_align = self._align

            # Edge lines ignore center/right UNLESS the alignment came
            # from an explicit per-line override (intentional user act).
            if is_edge and override not in ("left", "center", "right"):
                eff_align = "left"

            if eff_align == "left":
                continue   # lines already start at col_x; no shift

            line_col_x = line["col_x"]
            line_col_w = line["col_w"]
            if line["placed_idxs"]:
                line_w = line["x_max"] - line_col_x
            else:
                line_w = 0.0
            if eff_align == "center":
                dx = (line_col_w - line_w) / 2.0
            elif eff_align == "right":
                dx = (line_col_w - line_w)
            else:
                dx = 0.0
            _apply_line_shift(line, dx)


    def flow(self, document_or_glyphs, viewport_scale,
              page_w_pt=None, page_h_pt=None, doc=None,
              float_boxes=None, footnote_carry=(),
              paragraph_carry=NO_PARAGRAPH_CARRY, page_end=None):
        """Lay out a single page's glyph stream: flow_steps run to its end
        (see there), the FlowResult returned."""
        return drive(self.flow_steps(
            document_or_glyphs, viewport_scale, page_w_pt=page_w_pt,
            page_h_pt=page_h_pt, doc=doc, float_boxes=float_boxes,
            footnote_carry=footnote_carry, paragraph_carry=paragraph_carry,
            page_end=page_end))

    def flow_steps(self, document_or_glyphs, viewport_scale,
                   page_w_pt=None, page_h_pt=None, doc=None,
                   float_boxes=None, footnote_carry=(), remember=True,
                   paragraph_carry=NO_PARAGRAPH_CARRY, page_end=None):
        """
        Lay out a single page's glyph stream.

        First arg may be either:
          - a Document (we read document.glyphs, i.e. the ACTIVE
            page's glyphs) -- single-page back-compat
          - a plain list of Glyph objects -- used by the multi-page
            renderer which calls flow once per page

        Either way the engine treats the input as a single
        continuous glyph stream and lays it out on one page's
        printable column.  The caller offsets the returned
        y-positions for the multi-page scrollregion.

        page_w_pt / page_h_pt: optional per-call overrides for the
        page geometry.  When omitted, default to module-level
        PAGE_W_PT / PAGE_H_PT (US Letter).  Used by the multi-page
        renderer to flow against different page sizes (A4, custom,
        etc.) without mutating module state.  Additive kwargs --
        existing callers that pass only (glyphs, viewport_scale)
        get the historic Letter-sized behaviour unchanged.

        Incremental flow.  An engine built with ``incremental=True`` (the
        default) remembers its last few flows: the finished layout, and the
        state every pass held at every checkpoint -- each hard break that
        directly follows a paragraph.  A flow whose glyphs begin with the same
        glyph objects as a remembered flow (glyphs are never mutated once
        made: an edit replaces them), under the same settings, scale, floats,
        footnote carry-in and justify glue, and whose atoms
        before the checkpoint still measure as they did, resumes at the last
        such checkpoint: what lies above it is taken from the remembered
        layout, and everything from it on is laid out exactly as a fresh flow
        lays it out.  Every pass is a walk from the page top that carries a
        few values from one line or paragraph to the next, and the glyphs
        above a checkpoint decide everything the walk has produced and carries
        on reaching it, so the result is identical to a fresh flow's
        (_flow_resume_point lists what is checked).

        A step generator (monolith_core.resumable) whose value is the
        FlowResult: it pauses every ITEM_STRIDE glyphs of the placement pass
        and inside every later pass, so a caller may spread one flow over
        bounded slices; ``flow`` runs it straight through.  A suspended flow
        holds the glyph list it was given, which must not change until it
        ends, and the engine, which must run no other flow until it ends.

        ``remember`` False lays the page out from its first glyph and keeps
        nothing of it, on an incremental engine too: for a flow no later
        flow will resume from (a search of a long run for its page
        boundaries, each flow of another range), whose recording and
        keeping would be work for nothing.  The layout is the same either
        way.

        ``paragraph_carry`` (a ``paragraph_carry.ParagraphCarry``) is the
        rest of the paragraphs the glyphs are cut from: the page's first
        paragraph continues the one its ``lead`` holds the start of, and its
        last runs on into its ``tail``.  Such a paragraph is broken into
        lines as the whole paragraph (_paragraph_lines_steps), and the page
        takes the lines that fall on it -- as TeX breaks a paragraph before
        its page builder breaks the page between two of its lines; the
        first paragraph of a page that ``continued`` one opens with no
        indent, and the hard break that may open the page ends that
        paragraph and places no blank line.  The default carries nothing:
        every paragraph is the page's own.

        ``page_end``: the glyphs are a page's, whose text LaTeX's output
        sets to its column's height (_page_glue: stretched where it falls
        short -- \\flushbottom's finite glue, its source's \\vfill --
        shrunk where it reaches past within its glue's shrink), as the page
        ends: ``"builder"`` where its page builder ended it, ``"forced"``
        where a forced break or the document's end closes it (whose
        \\vfil takes the space below its text); None for glyphs flowed to
        find where their page ends, which that setting never moves -- their
        natural layout.  Its lines are set where that setting sets them
        (_set_page_glue_steps); the page's breaks are decided on its natural
        layout, as TeX's page builder decides them, and every remembered
        flow is the natural layout.
        """
        _flow_settings = resolve_flow_settings(
            document_or_glyphs, doc, page_w_pt, page_h_pt)

        if hasattr(document_or_glyphs, "glyphs"):
            glyphs = document_or_glyphs.glyphs
        else:
            glyphs = document_or_glyphs

        # Float-aware flow inputs. A page's free-placed objects are passed as
        # plain (x_pt, y_pt, w_pt, h_pt) boxes in page-relative points; the
        # placement loop flows text into the free space beside or below them.
        # Empty -> None so every existing call lays out exactly as before.
        if float_boxes:
            float_boxes = FloatBandIndex(float_boxes)
            if not float_boxes:
                float_boxes = None
        else:
            float_boxes = None

        if paragraph_carry is None:
            paragraph_carry = NO_PARAGRAPH_CARRY

        # The justify pass's interword glue at the body size, asked once per
        # flow that can actually contain text: the pass lays the page out with
        # it (None leaves the greedy layout as it is), and a remembered flow is
        # resumed only under the same glue.  A genuinely blank page has no
        # interword space to size.  Avoiding the provider there is semantically
        # exact and keeps construction of the first blank canvas from resolving
        # TeX/font resources it cannot use.  Carries are included in the test:
        # an empty page stream may still lay out a continued paragraph,
        # footnote, or prior paragraph used for prevdepth, and those flows must
        # retain the established glue lookup.
        has_justifiable_content = bool(
            glyphs or footnote_carry
            or paragraph_carry.lead or paragraph_carry.tail
            or paragraph_carry.prior)
        if (has_justifiable_content and self._justify_body
                and self._justify_glue_provider is not None):
            fg_body = self._justify_glue_provider(
                _flow_settings.eff_body_size_pt)
        elif (not has_justifiable_content and self._justify_body
              and self._justify_glue_provider is not None):
            # Preserve the established successful-provider layout and engine
            # side channels for a blank justified flow, without performing the
            # provider's otherwise-unused font lookup.  _apply_justify consumes
            # no FontGlue fields when the complete carried glyph stream is
            # empty, so this inert value cannot affect a placement.
            fg_body = _EMPTY_FLOW_FONT_GLUE
        else:
            fg_body = None
        if self._flow_records is None or not remember:
            result = yield from self._flow_layout_steps(
                glyphs, viewport_scale, _flow_settings, float_boxes,
                footnote_carry, fg_body, None, None,
                paragraph_carry=paragraph_carry)
            if page_end is not None:
                yield from self._set_page_glue_steps(
                    glyphs, result, viewport_scale, _flow_settings,
                    footnote_carry, paragraph_carry, page_end)
            return result
        snapshot = tuple(glyphs)
        key = flow_record_key(_flow_settings, viewport_scale, float_boxes,
                               footnote_carry, fg_body, paragraph_carry)
        resume = self._flow_resume_point(snapshot, key, viewport_scale)
        # A pause between finding the checkpoint -- which compares the
        # glyphs with each remembered flow's -- and laying the page out.
        yield
        recorder = _FlowRecorder()
        result = yield from self._flow_layout_steps(
            glyphs, viewport_scale, _flow_settings, float_boxes,
            footnote_carry, fg_body, resume, recorder,
            paragraph_carry=paragraph_carry)
        yield from self._remember_flow_steps(
            snapshot, key, fg_body is not None, result, resume, recorder)
        if page_end is not None:
            yield from self._set_page_glue_steps(
                glyphs, result, viewport_scale, _flow_settings,
                footnote_carry, paragraph_carry, page_end)
        return result

    @staticmethod
    def _page_lines(result):
        """The page's own visual lines of the flow ``result`` (indices into
        its ``lines``): those before its overflow -- a line only a
        citation's characters stand on past the cut too."""
        lines = result.lines
        overflow = result.overflow_start_idx
        page_lines = [index for index, line in enumerate(lines)
                      if not (overflow is not None and line
                              and line[0] >= overflow)]
        if overflow is not None:
            cut = next((index for index, line in enumerate(lines)
                        if line and line[0] >= overflow), len(lines))
            page_lines = [index for index in page_lines if index < cut]
        return page_lines

    def _page_glue(self, glyphs, result, settings, area, text_bottom,
                   page_end, paragraph_carry, citations):
        """How LaTeX's output sets the page ``result`` lays out to its
        column's height (a _PageGlueSet), or None where it leaves the page
        natural: \\@makecol's ``\\vbox to\\@colht`` around the page's
        text up to its break, its notes (``area``, below the text's last
        line's bottom ``text_bottom``) and the \\skip\\footins above them,
        the last note's depth (else the last line's past \\maxdepth) backed
        off, and \\@textbottom -- \\raggedbottom's ``0pt plus .0001fil``,
        \\flushbottom's nothing (Typesetting.flush_bottom).  The page's text
        glue is the glue between its lines (_page_breakpoints: its
        \\parskip, its source's vertical material); a page its text ends at a
        forced break (``page_end`` ``"forced"``) has that break's below its
        text -- its source's material before the break, or Monolith's own
        ``\\newpage`` \\vfil -- one its page builder ended
        (``"builder"``) none.  Short of the column the glue of the highest
        order that has any stretches; past it the finite shrink shrinks,
        at most all of it (an overfull box).  ``citations`` are the
        CitationMarks the flow's justify pass set."""
        from .model_atoms import MathContainer as _MathContainer
        typesetting = settings.eff_typesetting
        lines = result.lines
        placed = result.placed
        page_lines = self._page_lines(result)
        if not page_lines:
            return None
        bases = _citation_baselines(citations)
        max_depth_pt = 0.5 * settings.eff_topskip_pt
        notes = area is not None and bool(area.pieces)
        if notes:
            natural_bottom = text_bottom + area.skip_pt + max(
                piece.baseline_pt + piece.lift_pt for piece in area.pieces)
        else:
            last = page_lines[-1]
            natural_bottom = (_line_page_reach(
                lines[last], placed, max_depth_pt, glyphs,
                self._line_char_box(typesetting))
                if lines[last] else bases.get(last))
            if natural_bottom is None:
                return None
        difference = (int(round(settings.printable_bottom_pt * _SP_PER_BP))
                      - int(round(natural_bottom * _SP_PER_BP)))
        if difference == 0:
            return None
        _lm, col_x_pt, _col_right, _col_w = _page_column(glyphs, settings)
        # The glue between the page's lines (the breakpoints' penalties,
        # which read the hyphens the breaker set, are not read here).
        points = _page_breakpoints(
            glyphs, lines, placed, (), bases, max_depth_pt,
            typesetting, _MathContainer, paragraph_carry, col_x_pt=col_x_pt,
            line_height_factor=settings.eff_line_height_factor,
            char_box=self._line_char_box(typesetting))
        # The glue above each page line, summed down the page.
        above = {}
        text = _NO_GLUE
        for k, index in enumerate(page_lines):
            above[index] = text
            if k + 1 < len(page_lines):
                text = _glue_sum(text, points[index].glue)
        # The glue its end sets below its text.
        if page_end == "forced":
            last_glyph = glyphs[-1] if glyphs else None
            material = (last_glyph.vertical if last_glyph is not None
                        and last_glyph.is_page_break() else None)
            if material is not None and _forced_at(material) is not None:
                for item in _before_break(material):
                    if type(item) is _VGlue:
                        text = _glue_plus(text, item.stretch,
                                          item.stretch_order, item.shrink)
            else:
                text = _glue_plus(text, _VFIL_STRETCH_SP, 1, 0)
        notes_glue = text
        if notes:
            notes_glue = _glue_plus(
                notes_glue,
                int(round(float(typesetting.footins_skip_stretch_pt)
                          * _SP_PER_BP)), 0,
                int(round(float(typesetting.footins_skip_shrink_pt)
                          * _SP_PER_BP)))
        whole = notes_glue
        if not typesetting.flush_bottom:
            whole = _glue_plus(whole, _TEXT_BOTTOM_STRETCH_SP, 1, 0)
        if difference > 0:
            order = next((o for o in (3, 2, 1, 0) if whole.stretch[o]), None)
            if order is None:
                return None
            ratio = difference / float(whole.stretch[order])
            return _PageGlueSet(
                ratio, {index: glue.stretch[order]
                        for index, glue in above.items()},
                notes_glue.stretch[order])
        if not whole.shrink:
            return None
        ratio = max(-1.0, difference / float(whole.shrink))
        return _PageGlueSet(ratio, {index: glue.shrink
                                    for index, glue in above.items()},
                            notes_glue.shrink)

    def _set_page_glue_steps(self, glyphs, result, viewport_scale, settings,
                             footnote_carry, paragraph_carry, page_end):
        """Set the lines of the page ``result`` lays out where LaTeX's output
        sets them (_page_glue): each line moved by the glue above it at the
        box's glue set ratio -- down where its glue stretches, up where it
        shrinks -- TeX rounding the moves to scaled points as vlist_out sets
        them (sec.625: the glue summed, the sum's share rounded).  A page
        whose glue is not set keeps its natural lines.  The lines moved are
        the page's (before its overflow); their glyphs' placements, the
        carets on them and the flow's marks (the hyphens ending them, the
        citation characters on them) move with them, as new objects: the
        remembered flow keeps the natural layout.  A step generator
        (monolith_core.resumable)."""
        typesetting = settings.eff_typesetting
        lines = result.lines
        placed = result.placed
        page_lines = self._page_lines(result)
        if not page_lines:
            return
        citations = self._justify_citations
        bases = _citation_baselines(citations)
        _lm, _col_x, _col_right, col_w_pt = _page_column(glyphs, settings)
        area, text_bottom, _carry_out = yield from self._page_footnotes_steps(
            glyphs, result, viewport_scale, settings.eff_line_height_factor,
            col_w_pt, settings.printable_bottom_pt, footnote_carry,
            typesetting=typesetting, printable_top_pt=settings.eff_margin_t_pt,
            citations=citations)
        glue_set = self._page_glue(glyphs, result, settings, area,
                                   text_bottom, page_end, paragraph_carry,
                                   citations)
        if glue_set is None:
            return
        move = {index: _to_bp(int(round(glue_set.ratio
                                        * glue_set.above[index])))
                for index in page_lines}
        if not any(move.values()):
            return
        yield
        line_of = {}
        for index in page_lines:
            for gi in lines[index]:
                line_of[gi] = index
        shifted = list(placed)
        for gi, index in line_of.items():
            pg = placed[gi] if 0 <= gi < len(placed) else None
            if pg is None or not move[index]:
                continue
            values = list(_placed_values(pg))
            values[1] = pg.y_baseline_pt + move[index]
            shifted[gi] = PlacedGlyph(*values)
        result.placed = _StretchedPlacements(shifted, placed,
                                             tuple(self._justify_citations))
        # The line each page line's baseline is, for the marks and carets.
        baseline_move = []
        for index in page_lines:
            base = bases.get(index)
            for gi in lines[index]:
                pg = placed[gi] if 0 <= gi < len(placed) else None
                if pg is not None:
                    base = pg.y_baseline_pt + pg.sup_lift_pt
                    break
            if base is not None:
                baseline_move.append((base, move[index]))
        baseline_move.sort()

        def move_at(y):
            # The move of the page line whose baseline ``y`` is, or the one
            # of the first line below it (a caret's top on its line).
            k = bisect.bisect_left(baseline_move,
                                   (y - BASELINE_TOL_PT, float("-inf")))
            if k < len(baseline_move):
                return baseline_move[k][1]
            return 0.0
        carets = []
        count = len(result.caret_positions)
        for ci, (cx, cy, ch) in enumerate(result.caret_positions):
            index = line_of.get(ci)
            if index is None and ci > 0:
                index = line_of.get(ci - 1)
            dy = move[index] if index is not None else (
                move_at(cy) if ci < count else 0.0)
            carets.append((cx, cy + dy, ch))
        result.caret_positions = carets
        page_set = set(page_lines)
        self._justify_hyphens = [
            (h[0], h[1] + move_at(h[1])) + tuple(h[2:])
            for h in self._justify_hyphens]
        self._justify_citations = [
            mark._replace(baseline_pt=mark.baseline_pt + move[mark.line])
            if mark.line in page_set else mark
            for mark in self._justify_citations]

    def _flow_layout(self, glyphs, viewport_scale, _flow_settings,
                     float_boxes, footnote_carry, fg_body, resume, recorder,
                     paragraph_carry=NO_PARAGRAPH_CARRY):
        """_flow_layout_steps run to its end."""
        return drive(self._flow_layout_steps(
            glyphs, viewport_scale, _flow_settings, float_boxes,
            footnote_carry, fg_body, resume, recorder,
            paragraph_carry=paragraph_carry))

    def _flow_layout_steps(self, glyphs, viewport_scale, _flow_settings,
                           float_boxes, footnote_carry, fg_body, resume,
                           recorder, paragraph_carry=NO_PARAGRAPH_CARRY,
                           capture=None, lines_only=False):
        """Lay ``glyphs`` out on one page: the body of :meth:`flow`, which
        resolves its arguments -- the settings, the float index (or None),
        the body justify glue -- and calls this.

        ``resume`` (a ``_FlowResume``, or None for a flow from the first
        glyph) is the checkpoint to continue at; ``recorder`` (a
        ``_FlowRecorder``, or None) receives every pass's state at every
        checkpoint reached.  Returns the FlowResult.

        ``paragraph_carry`` is flow()'s (see there).  ``capture`` (a
        ``_ParagraphCapture``, or None) and ``lines_only`` serve the layout
        of one whole paragraph (_paragraph_lines_steps): the justify pass
        writes into ``capture`` how it laid the paragraph out and which glyph
        each hyphen follows, and ``lines_only`` leaves out what only a page
        needs -- the page-overflow boundary and the footnote walk.

        A step generator (monolith_core.resumable): it pauses every
        ITEM_STRIDE glyphs of the placement pass and inside every later pass
        (the baseline and alignment pass, the justify pass, the footnote
        walk)."""
        # The marks the justify pass leaves on the engine are this flow's
        # alone: a flow it does not lay out (no glue for the body size)
        # leaves none, never the last flow's.
        self._justify_hyphens = []
        self._justify_citations = []
        self._justify_citation_ends = {}
        eff_pen_align = _flow_settings.eff_pen_align
        eff_pen_layout_mode = _flow_settings.eff_pen_layout_mode
        eff_pen_bullet = _flow_settings.eff_pen_bullet
        eff_pen_bullet_size_pt = _flow_settings.eff_pen_bullet_size_pt
        eff_pen_bullet_bold = _flow_settings.eff_pen_bullet_bold
        eff_border_active = _flow_settings.eff_border_active
        eff_border_thickness_pt = _flow_settings.eff_border_thickness_pt
        eff_page_w_pt = _flow_settings.eff_page_w_pt
        eff_paragraph_gap_pt = _flow_settings.eff_paragraph_gap_pt
        eff_line_height_factor = _flow_settings.eff_line_height_factor
        eff_margin_l_pt = _flow_settings.eff_margin_l_pt
        eff_margin_r_pt = _flow_settings.eff_margin_r_pt
        eff_margin_t_pt = _flow_settings.eff_margin_t_pt
        printable_bottom_pt = _flow_settings.printable_bottom_pt
        eff_body_size_pt = _flow_settings.eff_body_size_pt
        # The line-advance rule (Typesetting.leading_pt / size_leading_pt):
        # the class's \baselineskip for a size its leading table names, the
        # line-height factor for every other.
        _lead = _flow_settings.eff_typesetting.leading_pt
        _size_lead = _flow_settings.eff_typesetting.size_leading_pt
        # The page's printable rectangle: the bounds a LaTeX block in the
        # text is fitted to (_atom_bounds).
        printable_box_pt = (_flow_settings.printable_w_pt,
                            _flow_settings.printable_h_pt)

        # The first glyph this run lays out: the checkpoint it resumes at, or
        # the page's first glyph.
        _start = resume.index if resume is not None else 0

        # Next-non-break index, computed ONCE per flow (glyphs is read-only in
        # this method).  A hard break consults the first non-break glyph AFTER
        # it to size the incoming line; scanning forward on every break made a
        # run of N consecutive newlines O(N^2).  This O(N) precompute turns each
        # of those lookups into O(1) while returning the exact glyph a forward
        # scan would land on, so layout geometry is byte-for-byte unchanged.
        _nb_next = yield from _next_nonbreak_index_steps(glyphs, _start)

        # Bind owner-module implementations ONCE per page flow.  These helpers
        # used to be imported through compatibility facades inside the glyph
        # loop, producing roughly 600,000 dynamic module lookups in the profiled
        # 300-page workload.  Public facade identities remain unchanged.
        from .model_atoms import Glyph as _Glyph
        from .model_atoms import MathContainer as _MathContainer
        from .math_layout import (
            glyph_script_lift_pt as _glyph_script_lift_pt,
            math_italic as _math_italic,
            math_declared_script_size_pt as _math_script_size_pt,
            math_glyph_advance_pt as _math_advance_pt,
        )
        from .math_alphabets import alphabet_family as _alphabet_family
        glyph_count = len(glyphs)

        # WP-MM-2 inline-math inter-atom spacing.  A run of consecutive
        # math-flagged PLAIN glyphs is an inline math row, so it takes the same
        # TeX inter-atom spacing (thin/med/thick, with bin demotion and
        # script-rider handling) a math structure's row takes -- and the PDF
        # sets that run in $...$, which IS that spacing, so canvas and PDF agree
        # by construction.  Compute, once and O(n), the space to insert BEFORE
        # each glyph via the SAME math_spacing.atom_gaps the structures call;
        # math_gap_before[i] is 0.0 everywhere except before a non-first atom of
        # a math run.  The main loop folds gap[i+1] into glyph i's advance,
        # exactly as it folds a text kern, so every downstream consumer (wrap,
        # caret, alignment) inherits it from the one width seam.  A document with
        # no math-flagged glyph allocates no math-side arrays at all.
        (has_inline_math, math_gap_before, math_op_upright,
         math_op_trailing_pt, math_glue_before,
         math_penalty_after, math_script_lift) = self._inline_math_spacing(
            glyphs, viewport_scale, start=_start,
            math_before=(resume.math_before if resume is not None
                         else False))
        # What the greedy pass folds into each glyph's advance beyond its own
        # width, kept for the justify pass, which sets the glyph as TeX's list
        # does: the pair kern to the next glyph (taken out of a line a
        # hyphenation break ends at the glyph) and the italic correction
        # LaTeX sets after it (an explicit kern; None where it sets none).
        # Filled from the run's first glyph on, the only ones it re-lays.
        glyph_kern_pt = [0.0] * glyph_count
        glyph_italic_pt = [None] * glyph_count
        # What TeX's main loop makes of each run of characters it translates
        # in one (_shape_chain): what each glyph paints (None: its own
        # character) and whether the loop goes on from it to the next.
        glyph_paint = [None] * glyph_count
        glyph_join = [False] * glyph_count
        _shapes = {}
        result = FlowResult()
        min_seg_w = FLOAT_WRAP_MIN_SEGMENT_PT
        # Determine line-0 layout mode by peeking at the first
        # non-newline glyph.  An EMPTY document (no glyph to peek)
        # falls back to the document's current pen_layout_mode so the
        # caret honors a Full-Page toggle made before any typing --
        # mirrors the eff_pen_align empty-line treatment.
        line0_lm, col_x_pt, col_right_pt, col_w_pt = _page_column(
            glyphs, _flow_settings)
        # The FULL body column, captured here before the greedy loop below
        # mutates col_x_pt / col_w_pt into each line's free float segment (via
        # start_new_line and the FLOAT SEGMENT JUMP).  The justify post-pass
        # (_apply_justify) must re-lay the body from this whole-page column so it
        # resolves float wrap against the entire column and fills BOTH sides;
        # feeding it the loop's leftover (the last line's float segment) instead
        # packed every justified line into that one strip -- which flipped side
        # with the paragraph's length and only corrected once the text ran below
        # the float.  With no float the loop never narrows these, so the captured
        # value equals the leftover and float-free layout is byte-for-byte
        # unchanged.
        _justify_col_x_pt, _justify_col_w_pt = col_x_pt, col_w_pt
        col_top_pt = eff_margin_t_pt

        x_pt = col_x_pt
        y_pt = col_top_pt
        y_pt += _topskip_lead(glyphs, _flow_settings.eff_topskip_pt,
                              eff_body_size_pt)
        # Compute initial line height using per-doc factor (Phase
        # B.2).  FontMetrics.line_height_pt() reads the global
        # LINE_HEIGHT_FACTOR; bypass it here so the doc's per-document
        # spacing actually controls the inter-line advance.
        line_height_pt = _lead(eff_body_size_pt, eff_line_height_factor)

        # A LaTeX-set list's line ends in from the column's right by the
        # right margins of its levels that set one (a quote's, a
        # quotation's): the band it is resolved in ends there.
        line0_right_pt = _list_right_inset_pt(
            glyphs, 0, _flow_settings.eff_typesetting)
        col_right_pt -= line0_right_pt
        # Float-aware line 0: resolve the first line's band against the page's
        # floats so text starts beside (or drops below) any float overlapping
        # it. A no-float flow returns the full column unchanged.
        (line0_segments, y_pt,
         line0_float_affected) = line_band_segments(
            y_pt, line_height_pt, col_x_pt, col_right_pt,
            float_boxes, min_seg_w, FLOAT_WRAP_MARGIN_PT,
            text_h=line_text_band_height(line_height_pt, eff_line_height_factor))
        col_x_pt, col_right_pt = line0_segments[0]
        col_w_pt = col_right_pt - col_x_pt
        x_pt = col_x_pt

        # Bulleted line 0: reserve the label box at the head of the line.
        # Applied AFTER the float band is resolved, so the indent lands inside
        # the segment the line actually got rather than inside the nominal
        # column a float may have taken away.
        line0_bullet_style, _b0_size, _b0_bold = \
            _first_nonbreak_glyph_bullet(
                glyphs, 0, default=eff_pen_bullet,
                default_size_pt=eff_pen_bullet_size_pt,
                default_bold=eff_pen_bullet_bold)
        line0_indent_pt = 0.0
        if line0_bullet_style is not None:
            line0_indent_pt = self._bullet_reserve_pt(
                glyphs[0] if glyphs else None,
                line0_bullet_style, _b0_size, _b0_bold, viewport_scale)
        # A LaTeX-set list's line is set in from the column by its depth.
        line0_indent_pt += _list_indent_pt(
            glyphs, 0, _flow_settings.eff_typesetting)
        if line0_bullet_style is not None or line0_indent_pt:
            col_x_pt += line0_indent_pt
            col_w_pt = col_right_pt - col_x_pt
            x_pt = col_x_pt

        # Per-line bookkeeping for the centering pass.
        #
        # Per-line "lm" -- the layout_mode of the FIRST non-newline
        # glyph on the line, or whatever peek-ahead said for an
        # empty line.  Drives col_x / col_right / col_w for that
        # line so margin and edge lines wrap at the right boundary.
        lines = []
        cur_line = {
            "placed_idxs": [],
            "caret_idxs":  [],
            "x_min": col_x_pt,
            "x_max": col_x_pt,
            "y_top": y_pt,
            "line_h": line_height_pt,
            "lm":    line0_lm, # layout_mode of this line
            "col_x": col_x_pt,
            "col_w": col_w_pt,
            "float_affected": line0_float_affected,
            "segments": line0_segments,
            "seg_idx": 0,
            # bullet_indent_pt -- width of the label box reserved at this
            # line's head, 0.0 for an unbulleted line.  Carried on the line so
            # a soft wrap can inherit it: a wrapped bulleted paragraph indents
            # every continuation to the same column as its first line (LaTeX
            # sets an itemize body and all its continuations at one indent),
            # while only the first line draws a marker.
            "bullet_indent_pt": line0_indent_pt,
            # list_right_pt -- how far in from the column's right the line
            # ends (_list_right_inset_pt), carried on a soft wrap as the
            # label box is.
            "list_right_pt": line0_right_pt,
        }

        def start_new_line(new_y, new_line_h, new_lm, new_indent_pt=0.0,
                           new_right_pt=0.0):
            """
            Close the current line, open a fresh one at new_y.
            new_lm is the layout_mode for the upcoming line --
            determines its col_x / col_right boundaries.

            new_indent_pt is the label box the upcoming line reserves at its
            head.  A HARD break (or the document start) resolves it from the
            incoming line's own first glyph; a SOFT wrap passes the current
            line's value through, so a wrapped bulleted paragraph keeps one
            indent across every visual line it occupies.  Zero for every
            unbulleted line, which is what keeps unbulleted flow
            byte-for-byte unchanged.

            new_right_pt is how far in from the column's right the upcoming
            line ends (_list_right_inset_pt): resolved, like the label box,
            from the incoming line's first glyph at a hard break and passed
            through on a soft wrap; the band the line is resolved in ends
            there.
            """
            nonlocal cur_line, x_pt, y_pt, line_height_pt
            nonlocal col_x_pt, col_right_pt, col_w_pt
            lines.append(cur_line)
            col_x_pt, col_right_pt, col_w_pt = _line_layout(
                new_lm, eff_page_w_pt,
                margin_l_pt=eff_margin_l_pt,
                margin_r_pt=eff_margin_r_pt,
                border_active=eff_border_active,
                border_thickness_pt=eff_border_thickness_pt)
            col_right_pt -= new_right_pt
            # Float-aware: resolve this line's band -- drop it below any float
            # that blocks the whole width, else split it into the open segments
            # beside/between floats. No-float flow returns the full column.
            (new_segments, new_y,
             new_float_affected) = line_band_segments(
                new_y, new_line_h, col_x_pt, col_right_pt,
                float_boxes, min_seg_w, FLOAT_WRAP_MARGIN_PT,
                text_h=line_text_band_height(new_line_h, eff_line_height_factor))
            col_x_pt, col_right_pt = new_segments[0]
            # Label box, applied AFTER the band so the indent lands inside the
            # segment this line actually received.
            try:
                new_indent_pt = max(0.0, float(new_indent_pt))
            except (TypeError, ValueError):
                new_indent_pt = 0.0
            col_x_pt += new_indent_pt
            col_w_pt = col_right_pt - col_x_pt
            x_pt = col_x_pt
            y_pt = new_y
            line_height_pt = new_line_h
            cur_line = {
                "placed_idxs": [],
                "caret_idxs":  [],
                "x_min": col_x_pt,
                "x_max": col_x_pt,
                "y_top": y_pt,
                "line_h": line_height_pt,
                "lm":    new_lm,
                "col_x": col_x_pt,
                "col_w": col_w_pt,
                "float_affected": new_float_affected,
                "segments": new_segments,
                "seg_idx": 0,
                "bullet_indent_pt": new_indent_pt,
                "list_right_pt": new_right_pt,
            }

        # caret_positions[0] is BEFORE any glyph -- belongs to line 0.
        result.caret_positions.append((x_pt, y_pt, line_height_pt))
        cur_line["caret_idxs"].append(0)

        # Numbered display equations (Phase 3.2) own their line exclusively --
        # LaTeX `equation` display semantics: the atom breaks the paragraph on
        # BOTH sides regardless of the surrounding glyph stream, so no text can
        # ever share its visual line.  That is what structurally prevents the
        # co-line baseline mismatch and the run-into-the-margin-number overlap
        # (a numbered equation's line is single-atom and non-mergeable purely by
        # how it flows -- no caret trick, no injected newline).  Detected by the
        # model's `eq_numbered` flag; ordinary math atoms and plain text are
        # untouched, so a page with no numbered equation flows byte-for-byte as
        # before.
        # Set True right after a numbered equation is placed; consumed at the
        # top of the NEXT iteration to push whatever follows onto a fresh line.
        # Deferring the after-break (rather than opening the next line eagerly)
        # means a hard break that already follows the equation -- e.g. a newline
        # baked into a previously-numbered document -- satisfies the break by
        # itself, so the equation never gets double-spaced.
        pending_break_after_eq = False

        # A resumed run takes up the greedy pass exactly where the checkpoint
        # left it: the running pen, line top and height, the line's column,
        # the pending after-equation break, the overflow found so far, and the
        # line still open there -- the paragraph's last, which the hard break
        # at the checkpoint closes.  The glyphs above the checkpoint keep the
        # finished placements and carets the remembered flow gave them; no
        # later step of this run reads or changes them, except the justify
        # pass's read of the last one, which is its finished value too.  The
        # lines above the checkpoint are not rebuilt: every later pass resumes
        # past them (_line_base counts them, so line numbers stay the page's).
        _line_base = 0
        if resume is not None:
            (x_pt, y_pt, line_height_pt, col_x_pt, col_right_pt, col_w_pt,
             pending_break_after_eq, result.overflow_start_idx, _open_line,
             _line_base) = resume.greedy_state
            cur_line = copy_open_line(_open_line)
            result.placed = resume.placed_prefix()
            result.caret_positions = list(resume.record.carets[:_start + 1])

        # Checkpoint and atom recording (see flow()): a checkpoint is a hard
        # break directly after a paragraph -- glyph i is a break and glyph
        # i - 1 is not -- and the state recorded is the greedy pass's on
        # reaching it, before the break is laid out.
        _checkpoints = recorder.checkpoints if recorder is not None else None
        _atoms = recorder.atoms if recorder is not None else None
        _prev_break = False
        # A paragraph begins at the page's first glyph and after every hard
        # break (a resumed run starts at one, which sets this): its first
        # glyph's line opens with the paragraph's indent box, if any.  The
        # paragraph a page opens inside (the carry ``continued`` one) began
        # on the page before, where its indent was set.
        _para_start_pending = (_start == 0
                               and not paragraph_carry.continued)
        # The label of the list item whose first paragraph is being set,
        # until its text begins: (index past it, its first index, its box's
        # x, the box's width, \labelsep), or None.
        _label_run = None
        # TeX's \parskip, added at each hard break between two paragraphs.
        _parskip_pt = float(_flow_settings.eff_typesetting.paragraph_skip_pt)
        # A hard break can create a blank incoming line below the printable
        # bottom without ever reaching the real-glyph overflow check.  Retain
        # the first such break through the later justification rebuild.
        blank_line_overflow_idx = None

        for i in range(_start, glyph_count):
            if not i % ITEM_STRIDE:
                yield
            g = glyphs[i]
            _is_break_glyph = g.is_newline() or g.is_page_break()
            if (_checkpoints is not None and _is_break_glyph and i > 0
                    and not _prev_break):
                _checkpoints[i] = (
                    x_pt, y_pt, line_height_pt, col_x_pt, col_right_pt,
                    col_w_pt, pending_break_after_eq,
                    result.overflow_start_idx, copy_open_line(cur_line),
                    _line_base + len(lines))
            _prev_break = _is_break_glyph

            # Past a list item's label: the label at its box's right when
            # narrower than the box, the text \labelsep after the box (or
            # after the label, when wider).
            if _label_run is not None and i >= _label_run[0]:
                x_pt = _settle_list_label(result, cur_line, _label_run,
                                          x_pt)
                _label_run = None

            # Consume a pending after-equation break.  If real content follows
            # the equation, open a fresh line so it lands BELOW; if a hard break
            # follows, it performs the break itself and we simply clear the flag
            # (no second advance, no blank line).
            if pending_break_after_eq:
                pending_break_after_eq = False
                if not _is_break_glyph:
                    _eq_body_line_h = _lead(eff_body_size_pt,
                                            eff_line_height_factor)
                    start_new_line(y_pt + line_height_pt, _eq_body_line_h,
                                   cur_line["lm"],
                                   cur_line["bullet_indent_pt"],
                                   cur_line["list_right_pt"])

            if _is_break_glyph:
                # Hard newline OR page break.  Emit None placeholder
                # so caller can map document indices 1:1 onto
                # result.placed.  Vertical advance on Enter = the
                # paragraph gap TOTAL (max'd with line_height_pt as
                # a floor so a paragraph break never overlaps with
                # the line we just left).
                result.placed.append(None)
                # LaTeX-faithful vertical advance (Phase B.2):
                #   - The baseline-to-baseline advance for a normal
                #     line is line_height_pt -- the \baselineskip
                #     analog, already scaled by the document's
                #     line_height_factor.
                #   - paragraph_gap_pt is the \parskip analog: EXTRA
                #     space applied only across a true paragraph
                #     break, i.e. when the line being closed is BLANK
                #     (the user pressed Enter on an empty line).  A
                #     normal Enter that ends a line WITH content
                #     advances by line_height only; a blank Enter adds
                #     the paragraph gap on top.
                #
                # This separates the two concepts the way LaTeX does:
                # line spacing (\baselineskip / setspace) governs the
                # distance between consecutive text lines; \parskip
                # governs the additional gap between paragraphs.
                # Previously both were conflated into a single
                # max(line_height, paragraph_gap) advance on every
                # Enter, which is not LaTeX-faithful.
                closing_line_is_blank = (
                    len(cur_line.get("placed_idxs", [])) == 0)
                gap_y = line_height_pt
                # The vertical material the source sets at a hard break
                # between two paragraphs (Glyph.vertical) stands in for the
                # paragraph gap and \parskip, and the break is no blank
                # line: its natural extent here (the justify pass sets it
                # exactly, _VerticalChain) -- at the page's top, before any
                # line of it, only what the top keeps.  A page break's
                # material is set around the break, where this page ends.
                _vmat = g.vertical if g.is_newline() else None
                if _vmat is not None:
                    _vitems = _vmat.items
                    if (closing_line_is_blank
                            or (i == 0 and paragraph_carry.continued)):
                        gap_y = 0.0
                        if resume is None and not any(
                                ln["placed_idxs"] for ln in lines):
                            _vitems = _kept_at_top(_vitems)
                    gap_y += _to_bp(_natural_extent(_vitems))
                elif i == 0 and paragraph_carry.continued:
                    # The break ends the paragraph the page continued (see
                    # flow()), whose lines stand on the page before: it
                    # closes no line here.
                    gap_y = 0.0
                elif closing_line_is_blank:
                    gap_y += eff_paragraph_gap_pt
                elif _parskip_pt and _parskip_applies(glyphs, i,
                                                      _MathContainer,
                                                      paragraph_carry):
                    gap_y += _parskip_pt
                _para_start_pending = True
                new_y = y_pt + gap_y
                new_h = _lead(eff_body_size_pt, eff_line_height_factor)
                # Peek the next line's layout_mode from the first
                # non-break glyph after this newline.  If the rest of
                # the document is all newlines (or empty), fall back to
                # the document's CURRENT pen_layout_mode -- the regime
                # the next typed glyph will take.  This does two things
                # with one rule:
                #   1. "Enter doesn't revert to centered": typing in
                #      edge mode then pressing Enter keeps the fresh
                #      line in edge mode (pen is still edge).
                #   2. Full-Page toggle is visible on an empty trailing
                #      line: toggling flips pen_layout_mode, so the
                #      caret's line picks up the new mode immediately
                #      instead of clinging to the outgoing newline's
                #      stale stamped mode.
                # Mirrors the eff_pen_align empty-line fallback.
                next_lm = _first_nonbreak_glyph_layout_mode(
                    glyphs, _nb_next[i + 1], default=eff_pen_layout_mode)
                # Label box for the incoming line, resolved from ITS first
                # glyph by the same peek.  A hard break starts a new logical
                # line, so the reserve is recomputed here rather than
                # inherited: the next line may carry a different marker, a
                # different size, or none at all.
                _nb_style, _nb_size, _nb_bold = _first_nonbreak_glyph_bullet(
                    glyphs, _nb_next[i + 1], default=eff_pen_bullet,
                    default_size_pt=eff_pen_bullet_size_pt,
                    default_bold=eff_pen_bullet_bold)
                next_indent_pt = 0.0
                if _nb_style is not None:
                    next_indent_pt = self._bullet_reserve_pt(
                        g, _nb_style, _nb_size, _nb_bold, viewport_scale)
                next_indent_pt += _list_indent_pt(
                    glyphs, _nb_next[i + 1], _flow_settings.eff_typesetting)
                start_new_line(new_y, new_h, next_lm, next_indent_pt,
                               _list_right_inset_pt(
                                   glyphs, _nb_next[i + 1],
                                   _flow_settings.eff_typesetting))
                # Caret AFTER '\n' lives at the start of the new line.
                result.caret_positions.append(
                    (x_pt, y_pt, line_height_pt))
                cur_line["caret_idxs"].append(len(result.caret_positions) - 1)
                if (result.overflow_start_idx is None
                        and y_pt + line_height_pt > printable_bottom_pt):
                    result.overflow_start_idx = i
                    if blank_line_overflow_idx is None:
                        blank_line_overflow_idx = i
                continue

            # Numbered display equation owns its line: if the current line
            # already holds content, break first so the equation starts fresh.
            # Guarded on a non-empty line, so an equation that a newline already
            # placed at line-start is not pushed down an extra line.
            if (isinstance(g, _MathContainer)
                    and bool(getattr(g, "eq_numbered", False))
                    and cur_line["placed_idxs"]):
                _eq_body_line_h = _lead(eff_body_size_pt,
                                        eff_line_height_factor)
                start_new_line(y_pt + line_height_pt, _eq_body_line_h,
                               cur_line["lm"], cur_line["bullet_indent_pt"],
                               cur_line["list_right_pt"])

            # A paragraph's first glyph: its line opens with the paragraph's
            # indent box (TeX's \parindent), when the paragraph has one.
            if _para_start_pending:
                _para_start_pending = False
                _indent_pt = self._paragraph_indent_pt(
                    glyphs, i, _paragraph_end(glyphs, i),
                    _flow_settings.eff_paragraph_indent_pt, _MathContainer,
                    paragraph_carry)
                if _indent_pt:
                    x_pt += _indent_pt
                    # The caret before the paragraph's first glyph sits
                    # where that glyph is set.
                    _cx, _cy, _ch = result.caret_positions[-1]
                    result.caret_positions[-1] = (x_pt, _cy, _ch)
                # A list item's first paragraph opens with its label, set
                # from its label box (where it begins against the text, its
                # width is known once its glyphs are placed: _label_run).
                _lab_kind = getattr(g, "list_label", None)
                _lab_depth = getattr(g, "list_depth", None)
                if _lab_kind is not None and _lab_depth is not None:
                    _bx, _bw, _bs = _list_label_box(
                        _lab_kind, _lab_depth,
                        _flow_settings.eff_typesetting)
                    x_pt = col_x_pt + _bx
                    _cx, _cy, _ch = result.caret_positions[-1]
                    result.caret_positions[-1] = (x_pt, _cy, _ch)
                    _label_run = (_list_label_end(
                        glyphs, i, _paragraph_end(glyphs, i)), i, x_pt, _bw,
                        _bs)

            # Per-line alignment override (Ctrl+E feature): captured
            # from the FIRST glyph on the line -- the same first-glyph
            # convention used for layout_mode.  None means "no
            # override; fall through to the doc default in the
            # alignment pass."  Stored once, when the line is still
            # empty.
            if not cur_line["placed_idxs"] and "align_override" not in cur_line:
                cur_line["align_override"] = getattr(g, "align", None)
            base_size_pt = g.size_pt
            header_bold = g.bold

            # Body-text (prose) super/subscript geometry -- footnote markers,
            # "x^2" typed in prose.  Render size and baseline shift come from
            # REAL Latin Modern metrics, never fitted factors:
            #
            #   * render size = LaTeX's \DeclareMathSizes script / scriptscript
            #     ladder (math_declared_script_size_pt) -- the size pdflatex
            #     sets \textsuperscript's \sf@size content in: 7 pt at a 10 pt
            #     base (not 0.65x), capped at scriptscriptstyle for nested
            #     levels;
            #
            #   * baseline shift = TeX Appendix-G rule 18 (Fraction._glyph_-
            #     sup_lift_pt): the sigma14 (sup2, superscript) / sigma16 (sub1,
            #     subscript) floor read LIVE from the size-correct OMS optical
            #     cut via the injected math-metrics provider, maxed with the
            #     script glyph's own x-height clearance term.  Body-text
            #     \textsuperscript{c} = ^{\mbox{c}} and \textsubscript{c} =
            #     _{\mbox{c}} reduce to exactly this max(floor, box-term), so
            #     the prose script equals native pdflatex to <= 1 sp.  The value
            #     is POSITIVE to raise a superscript, NEGATIVE to lower a
            #     subscript; the baseline formula below SUBTRACTS sup_lift_pt.
            #
            # Mutual exclusion: a glyph carries a positive superscript_level XOR
            # a positive subscript_level (the input layer enforces this).  A
            # corrupted save carrying both is resolved superscript-dominant --
            # matching _glyph_sup_lift_pt's own is_sub = not (sup > 0) and the
            # size level chosen here.  The provider is read from the SAME
            # per-glyph metrics that measure this glyph's width below, duck-typed
            # (getattr) so core never imports the Qt-attached provider; when it
            # is absent the shift falls back to the real reference-cut sigma
            # ratios, never the former fitted 0.50 / 0.20.  `base_size_pt` is the
            # glyph's own size or the header size override, set above.
            sup_level = g.superscript_level
            sub_level = getattr(g, "subscript_level", 0)
            # A footnote's mark is LaTeX's \@makefnmark --
            # \@textsuperscript{\normalfont n}: its number as a prose
            # superscript of the text it stands in, so it takes exactly this
            # path at level 1, raised as a digit is (a digit has no depth, so
            # rule 18a's box term never exceeds the floor for any number).
            is_mark = _is_footnote(g)
            if is_mark:
                sup_level, sub_level = 1, 0
                # The number a footnote's mark shows is set on its note at
                # render time (number_footnotes), not part of the glyph: a
                # checkpoint past it holds only while the number does.
                if _atoms is not None:
                    _atoms.append((i, g, None, None,
                                   exact_token(g.structure.display)))
            if sup_level > 0 or sub_level > 0:
                eff_size_pt, sup_lift_pt = _prose_script(
                    _Glyph((g.structure.display or "0")[0],
                           scale_idx=g.scale_idx, superscript_level=1)
                    if is_mark else g, base_size_pt,
                    getattr(self._metrics_for_glyph(g), "math_metrics", None),
                    _math_script_size_pt, _glyph_script_lift_pt)
                if g.math and math_script_lift is not None:
                    # A formula's script: shifted with its box, as TeX's
                    # make_scripts shifts it (_inline_math_spacing).
                    sup_lift_pt = math_script_lift[i]
            else:
                eff_size_pt = base_size_pt
                sup_lift_pt = 0.0
            # Width measurement uses the metrics matching this glyph's
            # family (the default serif face when it has none) so wrap
            # math stays accurate.
            #
            # MATH ATOM BRANCH: if this glyph is a MathContainer, ask
            # the wrapped MathStructure for its bounding box via the
            # MLE.  This is O(1) (the structure caches its size at
            # construction time) -- the FlowEngine never recurses,
            # never re-measures, never builds a tree.  The structure
            # appears in the stream as one wide atom.
            # MATH ATOM DETECTION
            # A MathContainer is a Glyph subclass that wraps a
            # math_engine.MathStructure.  We detect it via isinstance
            # plus a duck-type fallback (in case of class-identity
            # quirks across lazy imports).
            is_math = _is_sized_atom(g, _MathContainer)
            if is_math:
                # Refresh the math structure's bounding box against
                # the live font metrics + viewport_scale BEFORE we
                # consult its size.  __init__ used an approximate
                # width that undersizes long content (e.g. multi-digit
                # numerators in a Fraction, long radicands in a Sqrt);
                # remeasure() recomputes using real per-char widths
                # so the layout reservation, bar/radical extent, and
                # caret-after position are all in sync with the
                # painted text.  Idempotent: structures cache the
                # (font_metrics, viewport_scale) key and no-op when
                # called with the same args.  Defensive hasattr so a
                # structure without remeasure (back-compat) still
                # works -- it just won't get the refresh.  A LaTeX block
                # is measured as its in-flow box, fitted to the page's
                # printable rectangle (_atom_bounds).
                math_w_pt, math_h_pt = self._atom_size(
                    g, eff_size_pt, viewport_scale,
                    _atom_bounds(g, printable_box_pt, col_w_pt))
                width_pt = math_w_pt
                # The line-height grow check below uses size_pt, but
                # a tall math atom needs to expand the line.  Treat
                # the atom's height as its effective size for line
                # height purposes.
                math_atom_size_pt = math_h_pt
            else:
                glyph_metrics = self._metrics_for_glyph(g)
                if g.math:
                    # WP-MM-2: an inline math glyph is advanced by its REAL math
                    # TFM width -- OML lmmi for a letter, OT1 rm-lmr for a digit,
                    # the mapped cut for a symbol -- the same _math_glyph_advance_pt
                    # a structure row advances its leaf glyphs by, so the inline
                    # run's geometry equals the $...$ the export emits to <= 1 sp.
                    # The function is TOTAL: a character it does not model (an
                    # ASCII math operator, or an absent provider) falls through to
                    # measure_pt, byte-for-byte the text path.  A math glyph takes
                    # inter-atom spacing (folded below), not the text pair kern,
                    # so the kern block is skipped for it.
                    if _is_formula_space(g):
                        # A space in a formula: TeX sets nothing for it
                        # (math_syntax.is_formula_space).
                        width_pt = 0.0
                    elif math_op_upright[i]:
                        # WP-MM-3: a letter of a recognized operator name is
                        # set UPRIGHT roman (lmr), NON-bold -- the same face
                        # and width the exported \sin (a \mathop) uses.  The
                        # span's last letter also carries the trailing italic
                        # correction (math_op_trailing_pt) so the run's box
                        # equals the pdflatex operator box to <= 1 sp.  Non-
                        # bold matches \sin (which ignores surrounding bold),
                        # exactly as the "lim" operator name paints non-bold.
                        width_pt = _math_advance_pt(
                            glyph_metrics, g.char, eff_size_pt, False,
                            viewport_scale, False) + math_op_trailing_pt[i]
                    else:
                        # math_op_trailing_pt[i]: what TeX sets after the
                        # glyph beyond its own advance -- its italic
                        # correction or kern, a script box's \scriptspace, a
                        # stacked pair's setting back (_inline_math_spacing);
                        # 0.0 where nothing is owed.
                        width_pt = _math_advance_pt(
                            glyph_metrics, g.char, eff_size_pt, header_bold,
                            viewport_scale, _math_italic(g),
                            family=_alphabet_family(g)) \
                            + math_op_trailing_pt[i]
                    math_atom_size_pt = None
                elif _is_margin_note(g):
                    # A margin note sets nothing in its line: LaTeX's
                    # \marginpar adds no box to it (its note is set beside
                    # the line, FlowEngine.margin_notes). Its size is its
                    # pen's, as every atom's is, so it never changes the
                    # line's height.
                    width_pt = 0.0
                    math_atom_size_pt = None
                elif is_mark:
                    # The mark's box (\@makefnmark): its number in
                    # \normalfont (never bold), each digit's advance with the
                    # kern between digits, and the \scriptspace TeX sets
                    # after the script (\@textsuperscript: ^{\mbox{..}}); no
                    # kern reaches across the box (see below).  A lapped
                    # mark (\rlap: \maketitle's \thanks) is set in a box of
                    # no width -- the text after it begins where it does.
                    mark = g.structure.display
                    width_pt = 0.0
                    if not g.structure.lapped:
                        for k, ch in enumerate(mark):
                            width_pt += glyph_metrics.measure_pt(
                                ch, eff_size_pt, False, viewport_scale)
                            if k + 1 < len(mark):
                                width_pt += glyph_metrics.kern_pt(
                                    ch, mark[k + 1], eff_size_pt, False,
                                    viewport_scale)
                        width_pt += _to_bp(_SCRIPT_SPACE_SP)
                    math_atom_size_pt = None
                elif g.char in ZERO_WIDTH_TEXT_CHARS:
                    # A soft hyphen (\-) sets nothing in its line -- its
                    # hyphen only at a break there -- and a line break ends
                    # its line (below); neither has a width or a kern.
                    width_pt = 0.0
                    math_atom_size_pt = None
                elif g.char == " " and not g.url and _space_ignored(
                        glyphs, i, paragraph_carry.lead):
                    # A space after a \nocite or a margin note that TeX's
                    # \@esphack ignores (justify.esphack_ignored): no item,
                    # no width.
                    width_pt = 0.0
                    math_atom_size_pt = None
                else:
                    # LIGATURES AND KERNS: a character of a run TeX's main
                    # loop translates in one, of a face whose lig/kern
                    # program the provider gives, takes the translation's
                    # advance (_shape_chain) -- its unit's width, a
                    # ligature's shared among its characters, and the kern
                    # after the unit -- and paints what the translation
                    # sets.
                    # A URL's character: its place in url.sty's formula
                    # (url_breaks) -- whether make_ord goes on from it, its
                    # \scriptspace and its italic correction.
                    _url = (_url_atom(glyphs, i, paragraph_carry.lead,
                                      paragraph_carry.tail)
                            if g.url else None)
                    _shaped = None
                    if (self._lig_kern_provider is not None
                            and _main_loop_text(g, _Glyph)):
                        if i not in _shapes:
                            self._shape_chain(glyphs, i, eff_size_pt,
                                              header_bold, _MathContainer,
                                              _Glyph, _shapes,
                                              paragraph_carry.lead,
                                              paragraph_carry.tail)
                        _shaped = _shapes.get(i)
                    math_atom_size_pt = None
                    if _shaped is not None:
                        width_pt, _kern_pt, _paint, _join, _lig = _shaped
                        glyph_kern_pt[i] = _kern_pt
                        glyph_paint[i] = _paint
                        glyph_join[i] = _join
                    else:
                        width_pt = glyph_metrics.measure_pt(
                            g.char, eff_size_pt, header_bold, viewport_scale)
                    # KERNING (look-ahead): fold the pair kern (g, next) into this
                    # glyph's advance.  Every downstream consumer -- the wrap
                    # checks, the word-move re-flow, the alignment pass, and the
                    # caret -- reads width_pt / pg.width_pt, so they all inherit
                    # kerning from this one point; the word-move code is untouched.
                    # Fires only when the next glyph is real text in the SAME font
                    # and neither side is a space/hyphen/block boundary.  kern_pt is
                    # 0 for non-Qt metrics and non-kerning pairs, so the fold is
                    # inert except where the font carries a real kern.  (A
                    # translated character's kern is its translation's.)
                    if _shaped is None and i + 1 < glyph_count:
                        nxt = glyphs[i + 1]
                        if (_main_loop_joins(glyphs, i, _MathContainer,
                                             _Glyph, paragraph_carry.lead,
                                             paragraph_carry.tail)
                                if _url is not None
                                else (_pair_kerns(g, nxt, _MathContainer)
                                      and not _italic_corrected(glyphs, i))):
                            _kern_pt = glyph_metrics.kern_pt(
                                g.char, nxt.char, eff_size_pt,
                                header_bold, viewport_scale)
                            width_pt += _kern_pt
                            glyph_kern_pt[i] = _kern_pt
                    # ITALIC CORRECTION: where LaTeX sets an \/ after this
                    # glyph (monolith_core.italic_correction -- a face changing
                    # into an upright one, a slanted run's end), its advance
                    # takes the correction of its face, as TeX's explicit kern
                    # does -- a URL's character where its formula sets one
                    # (url_breaks).  A face whose metrics the provider lacks
                    # takes none, and the export emits none.
                    # A glyph a ligature took (it paints nothing) ends that
                    # ligature: the correction is the ligature character's,
                    # as TeX's \\/ after it adds -- and as make_ord's, a
                    # URL's, ligature takes it (its noad a character again,
                    # tex.web sec.753).
                    _absorbed = _shaped is not None and _shaped[2] == ""
                    if (self._italic_provider is not None
                            and (_url.italic if _url is not None
                                 else _italic_corrected(glyphs, i))):
                        _ic_pt = self._italic_provider(
                            (_lig or g.char) if _absorbed else g.char,
                            eff_size_pt, g.family, header_bold,
                            getattr(g, "shape", None))
                        if _ic_pt is not None:
                            width_pt += _ic_pt
                            glyph_italic_pt[i] = _ic_pt
                    # A run of prose script is \textsuperscript's (or
                    # \textsubscript's) formula script: TeX sets \scriptspace
                    # after it, folded into its last glyph's advance.
                    if sup_level > 0 or sub_level > 0:
                        width_pt += _to_bp(_SCRIPT_SPACE_SP * _script_spaces(
                            glyphs, i, paragraph_carry.tail[0]
                            if (i + 1 == glyph_count
                                and paragraph_carry.tail) else None))
                    # A URL's character url.sty sets with an empty subscript
                    # (\set@mathnolig): \scriptspace after its box.
                    if _url is not None and _url.script_space:
                        width_pt += _to_bp(_SCRIPT_SPACE_SP)
            # WP-MM-2 inter-atom spacing: fold the space BEFORE the next
            # glyph (math_gap_before[i+1], nonzero only when glyph i and
            # glyph i+1 are consecutive atoms of one formula -- a math glyph
            # or a structure standing among them) into this glyph's advance,
            # exactly as the text kern is folded, so the gap reaches wrap,
            # caret and alignment through the one width seam.  Zero for every
            # non-math adjacency, so the text path is byte-for-byte unchanged.
            if has_inline_math and i + 1 < glyph_count:
                width_pt += math_gap_before[i + 1]

            # FLOAT SEGMENT JUMP (text wrapping around a float): if this glyph
            # overflows the current free segment but the line has another open
            # segment to the right (past a float), carry the in-progress word
            # intact into that next segment on the SAME line instead of
            # wrapping. This only adjusts x_pt / col_right_pt so the normal
            # wrap + placement below simply continue in the new segment. It can
            # never fire when the line is one full-width segment (the no-float
            # path leaves a single-element segments list), so float-free flow
            # is unchanged.
            _segs = cur_line.get("segments")
            _si = cur_line.get("seg_idx", 0)
            if (_segs is not None and _si + 1 < len(_segs)
                    and x_pt + width_pt > col_right_pt and x_pt > col_x_pt):
                line_placed = cur_line["placed_idxs"]
                last_boundary = -1
                for scan_pos in range(len(line_placed) - 1, -1, -1):
                    pidx = line_placed[scan_pos]
                    pg = result.placed[pidx]
                    if (pg is not None
                            and _wraps_after(glyphs, pidx,
                                             paragraph_carry.lead,
                                             paragraph_carry.tail)):
                        last_boundary = scan_pos
                        break
                word_to_move = ([] if last_boundary < 0
                                else line_placed[last_boundary + 1:])
                _si += 1
                cur_line["seg_idx"] = _si
                col_x_pt, col_right_pt = _segs[_si]
                col_w_pt = col_right_pt - col_x_pt
                x_pt = col_x_pt
                # Relocate the in-progress word into the new segment (same line,
                # same baseline); only x and the AFTER-glyph caret shift. Text
                # before the boundary stays put, with the float occupying the
                # gap between the two segments.
                for pidx in word_to_move:
                    pg = result.placed[pidx]
                    if pg is None:
                        continue
                    pg.x_pt = x_pt
                    if x_pt < cur_line["x_min"]:
                        cur_line["x_min"] = x_pt
                    x_pt = x_pt + pg.width_pt
                    if x_pt > cur_line["x_max"]:
                        cur_line["x_max"] = x_pt
                    caret_slot = pidx + 1
                    if 0 <= caret_slot < len(result.caret_positions):
                        _cx, _cy, _ch = result.caret_positions[caret_slot]
                        result.caret_positions[caret_slot] = (x_pt, _cy, _ch)

            # Wrap if this glyph wouldn't fit on the current line.
            # Only wrap when at least one glyph is already on the line;
            # a single very-wide glyph on an otherwise empty line is
            # allowed to overflow rather than infinite-loop.
            #
            # WORD-AWARE WRAP (vs the previous mid-character wrap):
            # before starting the new line, scan BACKWARD through the
            # current line's placed glyphs to find the most recent
            # word-boundary glyph (space, tab, hyphen, or math atom; a
            # URL's character where its formula lets a line break).
            # If one is found, the in-progress word (everything AFTER
            # the boundary) is MOVED to the new line so the word stays
            # intact.  When no boundary exists on the line (single
            # giant word that itself overflows the column), fall back
            # to the original mid-character wrap to guarantee progress.
            #
            # See _wraps_after (and _WRAP_AFTER_CHARS) at the top of the
            # module for the exact predicate.
            if x_pt + width_pt > col_right_pt and x_pt > col_x_pt:
                new_y = y_pt + line_height_pt
                # Per-doc line_height_factor (Phase B.2): bypass
                # FontMetrics.line_height_pt (global-only) so a soft-wrapped
                # continuation line honors the document's line height exactly
                # like the first line of the paragraph and hard newlines already
                # do.  FontMetrics.line_height_pt(size) is
                # max(BODY_SIZE_PT, size) * LINE_HEIGHT_FACTOR; this preserves
                # that body-size floor and swaps ONLY the global factor for the
                # per-doc one, so at the default factor it is byte-identical and
                # elsewhere the wrapped line tracks the user's setting instead of
                # snapping back to the global default.
                new_h = _lead(eff_size_pt, eff_line_height_factor)
                if math_atom_size_pt is not None:
                    # A math atom on an otherwise-empty new line
                    # still needs a tall enough line to contain it.
                    if math_atom_size_pt > new_h:
                        new_h = math_atom_size_pt

                # Find the most recent word-boundary glyph on this line.
                # If found, _move_word_to_new_line strips the in-progress
                # word off the current line, starts a fresh line, and
                # re-places those glyphs at the start of the new line.
                # Returns the new x_pt where subsequent content (the
                # overflowing glyph that triggered this wrap) should
                # land.  If no boundary exists, returns None.
                line_placed = cur_line["placed_idxs"]
                last_boundary = -1
                for scan_pos in range(len(line_placed) - 1, -1, -1):
                    placed_idx = line_placed[scan_pos]
                    placed_g = result.placed[placed_idx]
                    if (placed_g is not None
                            and _wraps_after(glyphs, placed_idx,
                                             paragraph_carry.lead,
                                             paragraph_carry.tail)):
                        last_boundary = scan_pos
                        break

                # Word-in-progress is line_placed[last_boundary+1:].
                # GIANT-WORD FALLBACK: if last_boundary == -1 the
                # entire line is a single un-broken word (no spaces,
                # hyphens, or math atoms).  In that case, MOVING the
                # whole line to a fresh line achieves nothing -- the
                # new line would overflow at the same point.  So fall
                # back to the original mid-character wrap: leave the
                # already-placed glyphs in place and break the line
                # right here.  This guarantees progress and avoids an
                # infinite loop.  Document edge case: a string of 200
                # 'a's must still wrap, even though there are no
                # word boundaries.
                if last_boundary < 0:
                    word_to_move = []
                else:
                    word_to_move = line_placed[last_boundary + 1:]

                # Per-line alignment override (Ctrl+E feature) is captured at
                # the FIRST-glyph site above, which runs ONLY for the glyph that
                # opens a line.  A SOFT wrap opens its continuation line HERE
                # instead -- past that site for this iteration -- so without
                # this the continuation carries no override and the alignment
                # pass falls it back to the document default (justify -> flush
                # left), dropping a centered / right paragraph's alignment on
                # every wrapped line.  Carry the outgoing line's override
                # forward, exactly as the bullet indent is carried below: a
                # wrapped line is a continuation of one logical line and keeps
                # its alignment.  A no-override paragraph carries None, so
                # unaligned / justify flow stays byte-for-byte unchanged.
                _wrap_align_override = cur_line.get("align_override")

                if not word_to_move:
                    # Fallback (no boundary OR boundary is the last
                    # glyph on the line): plain mid-line wrap.  Stays
                    # in the SAME layout_mode -- the user can't change
                    # layout mode partway through a line -- and keeps
                    # the SAME label box, so a wrapped bulleted line
                    # continues at its own indent instead of falling
                    # back to the bare column.
                    start_new_line(new_y, new_h, cur_line["lm"],
                                   cur_line["bullet_indent_pt"],
                                   cur_line["list_right_pt"])
                    cur_line["align_override"] = _wrap_align_override
                else:
                    # Compute the total width of the word to move so we
                    # can correct the OLD line's x_max bookkeeping.
                    moved_w_pt = 0.0
                    for pidx in word_to_move:
                        pg = result.placed[pidx]
                        if pg is not None:
                            moved_w_pt += pg.width_pt

                    # Trim the OLD line's placed/caret indices to drop
                    # the in-progress word.  Each placed_idx contributes
                    # exactly one entry to placed_idxs and exactly one
                    # entry to caret_idxs (the AFTER caret), so they
                    # trim in lockstep.
                    keep_n = last_boundary + 1
                    n_moved = len(line_placed) - keep_n
                    cur_line["placed_idxs"] = line_placed[:keep_n]
                    cur_line["caret_idxs"] = cur_line["caret_idxs"][:-n_moved]
                    # Recompute x_max for the OLD line: rightmost edge
                    # of the kept glyphs.  If nothing kept, it's col_x.
                    if cur_line["placed_idxs"]:
                        last_kept = result.placed[cur_line["placed_idxs"][-1]]
                        cur_line["x_max"] = last_kept.x_pt + last_kept.width_pt
                    else:
                        cur_line["x_max"] = cur_line["col_x"]

                    # Start the new line.  Same layout mode and the same label
                    # box: this is a continuation of one logical line, so it
                    # keeps the bulleted indent and draws no second marker.
                    start_new_line(new_y, new_h, cur_line["lm"],
                                   cur_line["bullet_indent_pt"],
                                   cur_line["list_right_pt"])
                    cur_line["align_override"] = _wrap_align_override

                    # Float-aware: if the new line is split by floats, drop the
                    # moved word into the first open segment wide enough to hold
                    # it (else segment 0) so the word never spills into a float.
                    # start_new_line already set x_pt / col_* to segment 0; this
                    # only adjusts when a later segment is the one that fits.
                    _nsegs = cur_line.get("segments")
                    if _nsegs is not None and len(_nsegs) > 1:
                        _pick = 0
                        for _k in range(len(_nsegs)):
                            _sx, _sr = _nsegs[_k]
                            if (_sr - _sx) >= moved_w_pt:
                                _pick = _k
                                break
                        if _pick != 0:
                            cur_line["seg_idx"] = _pick
                            col_x_pt, col_right_pt = _nsegs[_pick]
                            col_w_pt = col_right_pt - col_x_pt
                            x_pt = col_x_pt

                    # Re-place each moved glyph at the new line.  Walk
                    # them left-to-right, advancing x_pt.  Update each
                    # PlacedGlyph in place (its width is unchanged --
                    # only its x_pt and y_baseline_pt shift).  Also
                    # update the AFTER-glyph caret_positions entry.
                    for pidx in word_to_move:
                        pg = result.placed[pidx]
                        if pg is None:
                            continue
                        old_size = pg.size_pt
                        # Reposition this glyph at current x_pt on the
                        # new line.  Its baseline tracks the new line
                        # baseline rule (y_pt + size * 0.85), same as
                        # the placement loop below.  Sup-lift is zero
                        # for boundary-crossed glyphs -- super/sub state
                        # is preserved in the glyph itself, but the
                        # offset was baked into the original baseline.
                        # When relocating we keep the original baseline
                        # relative shift by computing the same formula
                        # the placement loop uses below; if a moved
                        # glyph was originally superscripted, its
                        # baseline shift is preserved in
                        # (old_baseline - old_y_top).  Apply that same
                        # delta to the new line's baseline.
                        # NOTE: simpler approximation: most word glyphs
                        # in a normal line share the same sup_lift_pt
                        # (zero for plain text).  For text-only word
                        # wrap (the common case) this is exact.  Mixed
                        # super/sub inside a single word is rare; if
                        # it occurs we still preserve the same delta.
                        # The original baseline was computed as
                        # (old_y_top + old_size * 0.85 - old_sup_lift).
                        # The OLD y_top was the previous cur_line's
                        # y_top before start_new_line was called.  But
                        # we already overwrote that by entering the
                        # new line.  Instead derive the offset using:
                        #   sup_lift_eq = old_size*0.85 - (old_y_baseline - old_y_top)
                        # but since we don't have old_y_top here, just
                        # rebuild baseline from the new y_pt using the
                        # same formula and accept that any pre-existing
                        # sup_lift on a word-internal glyph would need
                        # the same offset.  For the typical case
                        # (plain text word), the result is identical.
                        new_baseline = y_pt + old_size * 0.85
                        pg.x_pt = x_pt
                        pg.y_baseline_pt = new_baseline
                        cur_line["placed_idxs"].append(pidx)
                        if x_pt < cur_line["x_min"]:
                            cur_line["x_min"] = x_pt
                        x_pt = x_pt + pg.width_pt
                        if x_pt > cur_line["x_max"]:
                            cur_line["x_max"] = x_pt
                        # Update the AFTER-glyph caret_position for
                        # this moved glyph.  result.caret_positions
                        # was appended once per placed glyph in the
                        # loop; index = pidx + 1 since caret_positions[0]
                        # is the before-first-glyph caret.
                        caret_slot = pidx + 1
                        if 0 <= caret_slot < len(result.caret_positions):
                            result.caret_positions[caret_slot] = (
                                x_pt, y_pt, line_height_pt)
                        cur_line["caret_idxs"].append(caret_slot)
            else:
                # Grow current line if this glyph is taller.  For a
                # math atom we use its rendered height (which
                # accounts for numerator + bar + denominator).
                if math_atom_size_pt is not None:
                    g_h = math_atom_size_pt
                else:
                    # Per-doc line_height_factor (Phase B.2): bypass
                    # FontMetrics.line_height_pt which is global-only.
                    g_h = _size_lead(eff_size_pt, eff_line_height_factor)
                if g_h > line_height_pt:
                    line_height_pt = g_h
                    cur_line["line_h"] = line_height_pt

            # OVERFLOW DETECTION (auto-page-spawn support).
            # Before committing this glyph, check whether the line's
            # bottom (y_pt + line_height_pt) crosses the page's
            # printable bottom.  The FIRST glyph that fails this
            # check is the overflow boundary -- record its index
            # in result.overflow_start_idx for the multi-page
            # renderer.  Newlines reach this point via continue
            # earlier, so they don't trigger the check; only real
            # glyph placements do.  Only set ONCE: once recorded,
            # subsequent overflows on the same flow are ignored.
            if (result.overflow_start_idx is None
                    and y_pt + line_height_pt > printable_bottom_pt):
                result.overflow_start_idx = i

            # Baseline computation depends on whether this is a math
            # atom or a plain glyph:
            #
            #   PLAIN GLYPH: baseline = y_top + size * 0.85 - sup_lift.
            #                Text rides ~85% down the line height,
            #                matching the typographic baseline for the
            #                font.  sup_lift moves superscripts up.
            #
            #   MATH ATOM:   baseline = y_top + structure.baseline_ascent_pt
            #                The structure declares how much of its
            #                height sits ABOVE the line baseline.  For
            #                most display-style structures (Sqrt,
            #                Integral, Sum, Product, Limit, Matrix,
            #                Cases) the base-class default returns the
            #                full math_h_pt -- their entire body sits
            #                above baseline, bottom on baseline.  This
            #                is equivalent to the old "baseline =
            #                y_top + math_h_pt" formula.
            #
            #                Fraction OVERRIDES baseline_ascent_pt to
            #                place the bar at the line baseline (LaTeX
            #                math-axis convention).  Its numerator
            #                sits above baseline; its denominator
            #                descends below.  Inline fractions in
            #                LaTeX behave identically.
            #
            #                Sacred-ground rule still holds: with
            #                baseline = y_top + ascent, the structure's
            #                top edge = baseline - ascent = y_top.  On
            #                the first line of a page (y_top =
            #                col_top_pt = PAGE_MARGIN_T_PT), the top
            #                edge is exactly at the margin.  Never
            #                paints above it.
            if math_atom_size_pt is not None:
                # math_atom_size_pt is set to math_h_pt for back-compat,
                # but the BASELINE now respects the structure's own
                # ascent value rather than always using full height.  A
                # LaTeX block's extent is its fitted in-flow box's
                # (_atom_bounds), as its size above was.
                _bounds = _atom_bounds(g, printable_box_pt, col_w_pt)
                math_ascent_pt, math_descent_pt = _atom_extent(
                    g.structure, eff_size_pt, math_atom_size_pt, _bounds)
                # An atom's box comes from its structure, which can be
                # re-measured in place (a resolved reference number, a
                # measured LaTeX block): a checkpoint past it holds only while
                # the atom measures as it did here, at the size and within
                # the bounds it was measured at.
                if _atoms is not None:
                    _atoms.append((i, g, eff_size_pt, _bounds,
                                   self._atom_token(
                                       g, eff_size_pt, viewport_scale,
                                       (math_w_pt, math_atom_size_pt,
                                        math_ascent_pt, math_descent_pt))))
                baseline_pt = y_pt + math_ascent_pt
                this_ascent_pt = math_ascent_pt
                this_descent_pt = math_descent_pt
                # Math atoms carry no text super/subscript lift (their
                # baseline uses math_ascent above), so record 0 -- Pass 2.5
                # leaves them exactly on the shared line baseline.
                applied_sup_lift_pt = 0.0
            else:
                baseline_pt = y_pt + eff_size_pt * 0.85 - sup_lift_pt
                # Text ascent is the standard 0.85 fraction of the
                # font size.  Pass 2.5 uses this to compare against
                # math atoms' ascents and pick the line baseline.
                this_ascent_pt = eff_size_pt * 0.85
                this_descent_pt = eff_size_pt * 0.15
                # Preserve the script lift applied to baseline_pt above so
                # Pass 2.5 can re-apply it after re-anchoring to the line
                # baseline; otherwise the lift is flattened and a small
                # superscript drops onto the baseline, reading as a subscript.
                applied_sup_lift_pt = sup_lift_pt
            placed = PlacedGlyph(
                x_pt=x_pt,
                y_baseline_pt=baseline_pt,
                width_pt=width_pt,
                size_pt=eff_size_pt,
                bold=header_bold,
                char=(g.char if glyph_paint[i] is None else glyph_paint[i]),
                ascent_pt=this_ascent_pt,
                descent_pt=this_descent_pt,
                sup_lift_pt=applied_sup_lift_pt)
            result.placed.append(placed)
            cur_line["placed_idxs"].append(len(result.placed) - 1)
            if x_pt < cur_line["x_min"]:
                cur_line["x_min"] = x_pt
            x_pt = x_pt + width_pt
            if x_pt > cur_line["x_max"]:
                cur_line["x_max"] = x_pt

            if g.char in _LINE_BREAK_CHARS:
                # An in-paragraph line break (\\, \newline, \linebreak):
                # it ends its line where it stands, and the paragraph goes on
                # on the next -- in the same layout mode, at the same label
                # indent and under the same alignment, as a wrapped line
                # does.  The caret after it is at the next line's start.
                _lb_align_override = cur_line.get("align_override")
                start_new_line(y_pt + line_height_pt,
                               _lead(eff_body_size_pt,
                                     eff_line_height_factor),
                               cur_line["lm"], cur_line["bullet_indent_pt"],
                               cur_line["list_right_pt"])
                cur_line["align_override"] = _lb_align_override
                result.caret_positions.append((x_pt, y_pt, line_height_pt))
                cur_line["caret_idxs"].append(
                    len(result.caret_positions) - 1)
                continue

            # Caret AFTER this glyph.
            result.caret_positions.append((x_pt, y_pt, line_height_pt))
            cur_line["caret_idxs"].append(len(result.caret_positions) - 1)

            # A numbered display equation owns its line: arm an after-break so
            # the NEXT glyph starts a new line below it.  Consumed at the top of
            # the next iteration (a hard break there absorbs it without
            # doubling), which is why this is a flag rather than an eager
            # start_new_line here.
            if (isinstance(g, _MathContainer)
                    and bool(getattr(g, "eq_numbered", False))):
                pending_break_after_eq = True

        # A label the run ends on (an item with no text after it).
        if _label_run is not None:
            x_pt = _settle_list_label(result, cur_line, _label_run, x_pt)
            _label_run = None

        # Close the final line.
        lines.append(cur_line)

        # The lines this run laid out.  A resumed run's first closed line is
        # the checkpoint's open line, which belongs to the remembered prefix:
        # it was finished there, so no later pass visits it again.
        _post_lines = lines[1:] if resume is not None else lines

        # ============================================================
        # Pass 2.5 -- ADAPTIVE TEXT-ANCHORED BASELINE
        #             (LaTeX inline-math convention)
        # ============================================================
        # Previously, this pass anchored each line's baseline to the
        # MAX ascent across all placed glyphs (text + math).  A tall
        # math atom on the line therefore SHIFTED the surrounding
        # text down -- text on a line with a fraction sat lower than
        # text on a math-free line, breaking visual flow.
        #
        # New rule (mirrors LaTeX inline math):
        #
        #   1. The line baseline is the TEXT BASELINE: derived from
        #      the line's text glyphs alone.  text_ascent = max
        #      ascent across text glyphs on the line.  Math atoms
        #      have NO say in WHERE the baseline sits.
        #
        #   2. Math atoms still get pg.y_baseline_pt = line_baseline
        #      -- they anchor TO the text baseline.  Their internal
        #      geometry (per-structure baseline_ascent_pt overrides)
        #      then places the math axis or radicand baseline at
        #      that Y.  Fraction's bar lands on the text baseline.
        #      Sqrt's radicand baseline lands on the text baseline.
        #      Integral/Sum/Product's vertical center lands there.
        #
        #   3. If a math atom's ascent exceeds the text ascent, it
        #      paints ABOVE the line's y_top -- into the inter-line
        #      gap above.  The line's line_h grows only by the
        #      OVERFLOW relative to the natural text line_h, so the
        #      next line is pushed just far enough to keep math
        #      descenders from colliding.
        #
        #   4. If a line has NO text glyphs (math-only display line),
        #      we synthesise a text baseline from BODY_SIZE_PT.  This
        #      gives display-style equations a predictable anchor
        #      instead of letting the tallest atom dictate.
        #
        #   5. Sacred-ground rule for the FIRST line of a page: if a
        #      math atom would paint above PAGE_MARGIN_T_PT under the
        #      new rule, bump THIS line's y_top down by the excess so
        #      the math's top lands exactly at the page margin.  This
        #      is a one-line-only adjustment; subsequent lines let
        #      math overhang freely into the previous line's gap.
        #
        # PAINTER CONTRACT (unchanged): y_baseline_pt IS the line
        # baseline.  Math structures compute top = y_baseline_px -
        # self.baseline_ascent_pt() * scale.  Text glyphs (Tk
        # anchor="sw") render with their bbox bottom AT y_baseline_pt.
        yield from self._apply_baseline_and_alignment_steps(
            glyphs, _post_lines, result, col_top_pt, eff_pen_align,
            eff_line_height_factor, eff_margin_l_pt, eff_margin_r_pt,
            eff_page_w_pt, eff_border_active, eff_border_thickness_pt,
            float_boxes,
            sweep_state=(resume.sweep_state if resume is not None else None),
            recorder=recorder, body_size_pt=eff_body_size_pt,
            typesetting=_flow_settings.eff_typesetting)

        # Total height = bottom of the last line, relative to col_top_pt.
        # Empty doc still occupies one line.
        if not glyphs:
            result.total_height_pt = line_height_pt
        else:
            last = lines[-1]
            result.total_height_pt = (last["y_top"] - col_top_pt) + last["line_h"]

        # Publish the visual-line grouping (additive).  The internal `lines`
        # list is final here -- Pass 2.5 and the alignment pass move glyph
        # positions but never change which glyph belongs to which line -- so
        # each line's placed_idxs is exactly the set of document glyph indices
        # on that visual line.  Copied into plain lists so the result owns no
        # reference to the engine's transient bookkeeping dicts.
        #
        # A resumed run publishes the remembered prefix's lines ahead of its
        # own -- unless the justify pass is about to rebuild the page's lines
        # (fg_body is not None), which it does from the checkpoint on with the
        # remembered prefix's justified lines (the greedy grouping is then
        # never read).
        if resume is None:
            result.lines = [list(ln["placed_idxs"]) for ln in lines]
        elif fg_body is None:
            result.lines = (
                [list(ln) for ln in
                 resume.record.lines[:resume.line_count]]
                + [list(ln["placed_idxs"]) for ln in _post_lines])
        if (self._justify_body
                and self._justify_glue_provider is not None):
            yield from self._apply_justify_steps(
                result, glyphs, _justify_col_x_pt, _justify_col_w_pt,
                col_top_pt, eff_body_size_pt, viewport_scale,
                eff_paragraph_gap_pt, eff_line_height_factor, float_boxes,
                fg_body=fg_body, topskip_pt=_flow_settings.eff_topskip_pt,
                typesetting=_flow_settings.eff_typesetting,
                glyph_info=(math_gap_before, math_glue_before,
                            math_penalty_after, glyph_kern_pt,
                            glyph_italic_pt, glyph_join),
                resume=(resume.justify_resume()
                        if resume is not None and fg_body is not None
                        else None),
                recorder=recorder, paragraph_carry=paragraph_carry,
                flow_settings=_flow_settings, capture=capture)
            if lines_only:
                # One whole paragraph's lines (_paragraph_lines_steps): no
                # page boundary, no footnotes.
                return result
            # Recompute the page-overflow boundary against the layout
            # _apply_justify just REBUILT.  overflow_start_idx was set in the
            # greedy placement pass, keyed to that pass's line breaks; the
            # justify pass re-breaks and re-seats every paragraph, so a page
            # that packs tighter here leaves the greedy index pointing at a
            # glyph that now fits -- and the paginator, which splits purely on
            # this index, then forces that glyph to the next page while the
            # current one still has room (the premature-pagination defect).
            # The first visual line TeX's page builder would not take is the
            # overflow, and its first glyph is the boundary (result.lines is
            # ordered top-to-bottom and each line's indices ascend, so line[0]
            # is that line's first glyph in document order): a line is taken
            # while its baseline, with the part of its depth past \maxdepth
            # (.5\topskip in the standard classes), stands within the text
            # block (_line_page_reach) -- TeX's \pagetotal holds every line's
            # height and the glue between them, the last line's depth hanging
            # below the block, so a page of text ends with a line on the
            # block's bottom edge (the leading below a line is the glue above
            # the next, never the page's).  Read off the final geometry, so the
            # split boundary and the backward-merge fit count -- both of which
            # read this one index from this one flow -- agree by construction.
            #
            # A resumed run starts the scan past the remembered prefix's
            # lines, which the remembered scan already passed over -- or takes
            # the line it stopped at, when that was one of them.
            #
            # A line a citation broken across lines stands on alone holds no
            # glyph: it reaches its characters' baseline
            # (_citation_baselines), and is never the cut (_citation_cut).
            _max_depth_pt = 0.5 * _flow_settings.eff_topskip_pt
            _cite_bases = _citation_baselines(self._justify_citations)
            _char_box = self._line_char_box(_flow_settings.eff_typesetting)
            _fit_bottom_pt = printable_bottom_pt + _HALF_SP_PT
            _new_ov = None
            _ov_line = None
            _all_lines = result.lines
            _scan_from = 0
            if resume is not None:
                _ov_line = resume.prefix_overflow_line
                if _ov_line is not None:
                    _new_ov = _all_lines[_ov_line][0]
                _scan_from = resume.line_count
            # A page whose glue shrinks takes a line past its bottom by as
            # much as the glue above the line can shrink (TeX's page
            # builder weighs such a break by its shrink, and LaTeX's output
            # shrinks the page to fit): the shrink above each line, where
            # any glue on the page shrinks.
            _shrink_above = None
            if (_ov_line is None
                    and (float(_flow_settings.eff_typesetting
                               .paragraph_skip_shrink_pt) > 0.0
                         or any(g.vertical is not None for g in glyphs))):
                _shrink_points = _page_breakpoints(
                    glyphs, result.lines, result.placed, (),
                    _cite_bases, _max_depth_pt,
                    _flow_settings.eff_typesetting, _MathContainer,
                    paragraph_carry, col_x_pt=_justify_col_x_pt,
                    line_height_factor=eff_line_height_factor,
                    char_box=_char_box)
                _shrink_above = []
                _shrunk = 0
                for _point in _shrink_points:
                    _shrink_above.append(_shrunk)
                    _shrunk += _point.glue.shrink
            if _ov_line is None:
                _placed = result.placed
                for _L in range(_scan_from, len(_all_lines)):
                    _ln = _all_lines[_L]
                    _bottom_pt = _fit_bottom_pt
                    if _shrink_above is not None:
                        _bottom_pt += _to_bp(_shrink_above[_L])
                    if not _ln:
                        _base = _cite_bases.get(_L)
                        if _base is not None and _base > _bottom_pt:
                            _cut = _citation_cut(_all_lines, _L)
                            if _cut is not None:
                                _new_ov = _all_lines[_cut][0]
                                _ov_line = _cut
                                break
                        continue
                    _reach = _line_ink_reach(
                        _ln, _placed, glyphs, _char_box)
                    if _reach is not None and _reach > _bottom_pt:
                        _new_ov = _ln[0]
                        _ov_line = _L
                        break
            if (blank_line_overflow_idx is not None
                    and (_new_ov is None
                         or blank_line_overflow_idx < _new_ov)):
                _new_ov = blank_line_overflow_idx
            result.overflow_start_idx = _new_ov
            if recorder is not None:
                recorder.overflow_line = _ov_line
        # A manual page break ends the page (_page_break_cut): the glyph after
        # it begins the next page, unless the page overflowed before it.  Set
        # here -- after the greedy pass's boundary, or the one the justify
        # scan just recomputed, and before the footnote walk reads it -- so
        # the walk, the paginator's split, the backward-merge fit count and
        # every bounded prefix flow read this one boundary, as the export
        # emits \clearpage for the break.  It depends on the glyphs alone, so
        # a resumed run finds the same cut a fresh one does (a remembered
        # footnote stop within the prefix lies before it).
        _cut = _page_break_cut(glyphs)
        if _cut is not None and (result.overflow_start_idx is None
                                 or _cut < result.overflow_start_idx):
            result.overflow_start_idx = _cut
        # Footnotes: a line stays on the page only when the notes of every
        # mark up to and including it fit below it (TeX's page builder: an
        # insertion shrinks the page goal, and a line whose notes will not
        # fit goes to the next page with them).
        #
        # A resumed run whose remembered footnote walk already stopped within
        # the prefix's lines ends where it did: that stop, and the overflow it
        # left, were decided by the prefix alone.  Otherwise the walk resumes
        # past the prefix's lines.
        if resume is not None and resume.footnotes_settled:
            result.overflow_start_idx = resume.record.final_overflow
        else:
            # Each line's breakpoint as TeX's page builder weighs it: the walk
            # ends the page at the least costly one before the line the page
            # cannot take.
            _breakpoints = _page_breakpoints(
                glyphs, result.lines, result.placed, self._justify_hyphens,
                _citation_baselines(self._justify_citations),
                0.5 * _flow_settings.eff_topskip_pt,
                _flow_settings.eff_typesetting, _MathContainer,
                paragraph_carry, col_x_pt=_justify_col_x_pt,
                line_height_factor=eff_line_height_factor,
                char_box=self._line_char_box(
                    _flow_settings.eff_typesetting))
            yield from self._page_footnotes_steps(
                glyphs, result, viewport_scale, eff_line_height_factor,
                _justify_col_w_pt, printable_bottom_pt, footnote_carry,
                decide=True,
                resume=(resume.footnote_resume()
                        if resume is not None else None),
                recorder=recorder,
                typesetting=_flow_settings.eff_typesetting,
                printable_top_pt=_flow_settings.eff_margin_t_pt,
                citations=self._justify_citations,
                breakpoints=_breakpoints, forced_cut=_cut)
        return result

    def _flow_resume_point(self, glyphs, key, viewport_scale):
        """The checkpoint a flow of ``glyphs`` under ``key`` resumes at -- a
        ``_FlowResume`` -- or None to flow from the first glyph.

        A remembered flow's checkpoint ``c`` is exact for this flow when:
          * its key equals ``key`` -- every input but the glyphs;
          * glyphs ``0..c`` are the remembered flow's glyph objects (glyphs
            are immutable, so equal objects are equal glyphs).  The greedy
            pass reads past a glyph only to the next one (the pair kern, the
            inline-math gap and trailing extra) -- a URL's character further,
            within its formula (url_breaks), which no hard break ends inside
            -- and glyph ``c``, a hard break, is read through; the first
            glyph after a run of breaks, which a break peeks at, lies after
            ``c``;
          * every atom before ``c`` measures as it did (``_first_changed_atom``):
            an atom's structure is the one part of a glyph that is re-measured
            in place;
          * the whole page carries inline math exactly when the remembered
            page did, which decides whether the greedy pass adds the (zero)
            inline-math gap to every advance above ``c``.
        Every remembered flow is tried; the latest exact checkpoint wins."""
        count = len(glyphs)
        if count == 0:
            return None
        best = None
        best_index = -1
        first = glyphs[0]
        for record in self._flow_records:
            if record.glyphs[0] is not first or record.key != key:
                continue
            order = record.checkpoint_order
            # The latest checkpoint whose break exists in both glyph lists.
            pos = bisect.bisect_left(
                order, min(count, len(record.glyphs))) - 1
            if pos < 0 or order[pos] <= best_index:
                continue
            same = identical_prefix_len(record.glyphs, glyphs,
                                         order[pos] + 1)
            # The latest checkpoint c with glyphs 0..c identical: c < same.
            pos = bisect.bisect_left(order, same) - 1
            if pos < 0 or order[pos] <= best_index:
                continue
            changed = self._first_changed_atom(record.atoms, order[pos],
                                               viewport_scale)
            if changed is not None:
                pos = bisect.bisect_left(order, changed) - 1
                if pos < 0 or order[pos] <= best_index:
                    continue
            index = order[pos]
            math_before = record.first_math < index
            has_math = math_before or any(
                g.math for g in itertools.islice(glyphs, index, None))
            if has_math != record.has_math:
                continue
            best = _FlowResume(record, index, math_before)
            best_index = index
        return best

    def _first_changed_atom(self, atoms, limit, viewport_scale):
        """The index of the first remembered atom before ``limit`` that no
        longer measures as it did, or None.  ``atoms`` is a remembered flow's
        ``(index, glyph, eff_size_pt, bounds, measurement)`` list, in glyph
        order: a footnote mark (``eff_size_pt`` None) is measured by the
        number its note shows; any other atom by its box and extent at
        ``eff_size_pt`` within ``bounds`` (``_atom_bounds``: the page's
        printable rectangle for a LaTeX block, None for every other atom) --
        a function of the glyph alone, the size and bounds being the
        remembered flow's, which a resumed flow shares (its key holds the
        settings they come from) -- asked exactly as the flow asks them.
        An atom whose measurement fails counts as changed -- the flow then
        lays it out itself and meets the same failure."""
        for index, glyph, eff_size_pt, bounds, measurement in atoms:
            if index >= limit:
                return None
            try:
                if eff_size_pt is None:
                    now = exact_token(glyph.structure.display)
                else:
                    width_pt, height_pt = self._atom_size(
                        glyph, eff_size_pt, viewport_scale, bounds)
                    ascent_pt, descent_pt = _atom_extent(
                        glyph.structure, eff_size_pt, height_pt, bounds)
                    now = self._atom_token(
                        glyph, eff_size_pt, viewport_scale,
                        (width_pt, height_pt, ascent_pt, descent_pt))
            except Exception:
                return index
            if now != measurement:
                return index
        return None

    def _remember_flow(self, glyphs, key, justified, result, resume,
                       recorder):
        """_remember_flow_steps run to its end."""
        return drive(self._remember_flow_steps(glyphs, key, justified, result,
                                               resume, recorder))

    def _remember_flow_steps(self, glyphs, key, justified, result, resume,
                             recorder):
        """Remember the flow just made -- of ``glyphs`` (a tuple) under
        ``key``, laid out by the justify pass when ``justified``, resumed at
        ``resume`` (None: from its first glyph), recorded by ``recorder`` --
        as the newest record, joining a resumed flow's own recording to the
        remembered prefix it resumed from.  A flow with no checkpoint cannot
        be resumed and is not kept; a record of the same glyphs under the
        same key is superseded.

        A step generator (monolith_core.resumable): the placements are
        recorded _REMEMBER_CHUNK at a time, with a pause before each chunk
        and before the record is filed; the record is the one recording them
        in one go makes."""
        count = len(glyphs)
        if resume is None:
            start = 0
            checkpoints = recorder.checkpoints
            if not checkpoints:
                return
            first_math = next(itertools.compress(
                itertools.count(), map(operator.attrgetter("math"), glyphs)),
                count)
            atoms = tuple(recorder.atoms)
            sweep_states = tuple(recorder.sweep_states)
            justify_states = recorder.justify_states
            footnote_states = tuple(recorder.footnote_states)
            footnote_end = recorder.footnote_end
            placed_values = ()
            placed_breaks = ()
        else:
            prefix = resume.record
            start = resume.index
            checkpoints = {index: state for index, state
                           in prefix.checkpoints.items() if index < start}
            checkpoints.update(recorder.checkpoints)
            if prefix.first_math < start:
                first_math = prefix.first_math
            else:
                first_math = next(itertools.compress(
                    itertools.count(start), map(
                        operator.attrgetter("math"),
                        itertools.islice(glyphs, start, None))), count)
            atoms = (tuple(atom for atom in prefix.atoms if atom[0] < start)
                     + tuple(recorder.atoms))
            sweep_states = (
                prefix.sweep_states[:resume.greedy_state[-1] + 1]
                + tuple(recorder.sweep_states))
            justify_states = {index: state for index, state
                              in prefix.justify_states.items()
                              if index < start}
            justify_states.update(recorder.justify_states)
            if resume.footnotes_settled:
                footnote_states = prefix.footnote_states[
                    :prefix.footnote_end + 1]
                footnote_end = prefix.footnote_end
            else:
                footnote_states = (
                    prefix.footnote_states[:resume.line_count]
                    + tuple(recorder.footnote_states))
                footnote_end = recorder.footnote_end
            breaks_above = bisect.bisect_left(prefix.placed_breaks, start)
            placed_breaks = prefix.placed_breaks[:breaks_above]
            placed_values = prefix.placed_values[:start - breaks_above]
        # A placement is None exactly at a break; every other is a
        # PlacedGlyph, which is always true.
        placed = result.placed
        break_parts = [placed_breaks]
        value_parts = [placed_values]
        for lo in range(start, len(placed), _REMEMBER_CHUNK):
            yield
            hi = lo + _REMEMBER_CHUNK
            break_parts.append(tuple(itertools.compress(
                itertools.count(lo), map(operator.not_, itertools.islice(
                    placed, lo, hi)))))
            value_parts.append(tuple(map(_placed_values, filter(
                None, itertools.islice(placed, lo, hi)))))
        placed_breaks = tuple(itertools.chain.from_iterable(break_parts))
        placed_values = tuple(itertools.chain.from_iterable(value_parts))
        record = _FlowRecord(
            key=key, glyphs=glyphs, has_math=first_math < count,
            first_math=first_math, atoms=atoms, checkpoints=checkpoints,
            sweep_states=sweep_states, justify_states=justify_states,
            footnote_states=footnote_states, footnote_end=footnote_end,
            overflow_line=recorder.overflow_line, placed_values=placed_values,
            placed_breaks=placed_breaks,
            carets=tuple(result.caret_positions),
            lines=tuple(map(tuple, result.lines)),
            hyphens=(tuple(self._justify_hyphens) if justified else ()),
            citations=(tuple(self._justify_citations) if justified else ()),
            citation_ends=(dict(self._justify_citation_ends) if justified
                           else {}),
            final_overflow=result.overflow_start_idx, justified=justified)
        # A pause before the record is filed, and the records it supersedes
        # or pushes out -- each holding a page of placements -- let go in a
        # stretch of their own.
        yield
        records = self._flow_records
        released = []
        for position, old in enumerate(records):
            if (old.key == key and len(old.glyphs) == count
                    and old.glyphs[0] is glyphs[0]
                    and identical_prefix_len(old.glyphs, glyphs,
                                              count) == count):
                released.append(records.pop(position))
                break
        records.insert(0, record)
        released.extend(records[_FLOW_RECORDS_KEPT:])
        del records[_FLOW_RECORDS_KEPT:]
        if released:
            yield
            released.clear()
            yield

    def _inline_math_spacing(self, glyphs, viewport_scale, start=0,
                             math_before=False, penalties=True):
        """TeX's inter-atom spacing across every inline formula in ``glyphs``
        (``math_spacing.atom_glues``) and the upright operator names among
        them: ``(has_inline_math, math_gap_before, math_op_upright,
        math_op_trailing_pt, math_glue_before, math_penalty_after,
        math_script_lift)``, the six lists None when no glyph is math.
        ``math_gap_before[i]`` is the natural width of the glue before glyph
        ``i`` (points); ``math_glue_before[i]`` that glue as ``(width,
        stretch, shrink)`` scaled points, or None; ``math_penalty_after[i]``
        the break penalty TeX sets after it (a binary operator's or a
        relation's, in a formula's outer level -- ``penalties``, False for a
        formula set in a box), or None; ``math_op_upright[i]`` whether it is
        an operator-name letter, set upright; ``math_op_trailing_pt[i]``
        what TeX sets after glyph ``i`` beyond its own advance -- an
        operator name's width beyond its letters' advances, on its last
        letter, and everything TeX's make_scripts and its character rules
        set in the formula (math_layout.script_owed_pt: italic
        corrections, a character run's kerns, each script box's
        \\scriptspace, a stacked pair's superscript set back over its
        subscript); ``math_script_lift[i]`` the baseline shift of a
        formula's script glyph (+up; math_layout's row rule,
        ``Fraction._row_script_lifts_pt``: each script box shifted once, by
        its own box, a stacked pair as TeX stacks it), 0.0 elsewhere.  The
        page's flow and a footnote's note are spaced by this one rule.

        A formula is a run of math-flagged glyphs and the inline structures
        (a fraction, a radical, an operator...) standing among them, each
        structure one atom of its class (``structure_atom_class``):
        TeX spaces ``a+\\frac12`` as one formula.  A structure alone, with
        no math glyph beside it, is a formula of one atom: nothing to space.

        ``start`` / ``math_before`` serve a flow resumed at a checkpoint
        (``start`` is then the index of a hard break, which bounds every
        formula, so none crosses it): only the entries from ``start`` on are
        computed -- each formula, operator name and trailing extra lies
        wholly on one side of the break, so they equal a whole-list pass --
        and ``math_before`` says whether a glyph before ``start`` is math, so
        ``has_inline_math`` is the whole list's answer.  The defaults are the
        whole list."""
        from .model_atoms import MathContainer as _MathContainer
        from .math_layout import (
            math_glyph_advance_pt as _math_advance_pt,
            operator_name_kerns_pt as _operator_name_kerns_pt,
            operator_name_layout_pt as _operator_name_layout_pt,
            script_owed_pt as _script_owed_pt,
            structure_atom_class as _structure_atom_class,
        )
        glyph_count = len(glyphs)
        has_inline_math = math_before or any(
            g.math for g in itertools.islice(glyphs, start, None))
        math_gap_before = None
        math_op_upright = None
        math_op_trailing_pt = None
        math_glue_before = None
        math_penalty_after = None
        math_script_lift = None
        if has_inline_math:
            math_gap_before = [0.0] * glyph_count
            math_op_upright = [False] * glyph_count
            math_op_trailing_pt = [0.0] * glyph_count
            math_glue_before = [None] * glyph_count
            math_penalty_after = [None] * glyph_count
            math_script_lift = [0.0] * glyph_count
            from . import math_spacing as _ms

            for _p, _q, _elements in inline_formulas(glyphs, start,
                                                     _MathContainer):
                # WP-MM-3: an operator name (sin, cos, ...) is ONE upright
                # \mathop atom.  For spacing it is a single OP-class unit at
                # its first letter, so atom_glues gives it the operator-class
                # thin space to each neighbour (Ord/Op/Close before it,
                # Ord/Open after it) -- the exact space the exported \sin, a
                # \mathop, gets in $...$.  For advance, its letters are marked
                # upright and its last letter carries the trailing italic
                # correction so the per-letter upright-roman widths sum to the
                # pdflatex operator box (_operator_name_layout_pt) to <= 1 sp.
                _u_classes = []
                _u_levels = []
                _u_first_abs = []
                _u_last_abs = []
                for _first, _last, _kind, _level in _elements:
                    _u_first_abs.append(_first)
                    _u_last_abs.append(_last)
                    _u_levels.append(_level)
                    if _kind == FORMULA_OPERATOR:
                        _u_classes.append(_ms.OP)
                        _nm = "".join(glyphs[_sk].char
                                      for _sk in range(_first, _last + 1))
                        _size = float(glyphs[_first].size_pt)
                        _fm = self._metrics_for_glyph(glyphs[_first])
                        try:
                            _name_total = _operator_name_layout_pt(
                                _fm, _nm, _size, viewport_scale)[0]
                            # Each letter carries the pair kern TeX sets after
                            # it inside the name; the last, the rest of the
                            # name's box (its italic correction).
                            _kerns = _operator_name_kerns_pt(_fm, _nm, _size)
                            _per_char = 0.0
                            for _sk in range(_first, _last + 1):
                                math_op_upright[_sk] = True
                                _per_char += _math_advance_pt(
                                    _fm, glyphs[_sk].char, _size, False,
                                    viewport_scale, False)
                            for _sk in range(_first, _last):
                                math_op_trailing_pt[_sk] = _kerns[_sk - _first]
                                _per_char += _kerns[_sk - _first]
                            math_op_trailing_pt[_last] = (
                                _name_total - _per_char)
                        except Exception:
                            for _sk in range(_first, _last + 1):
                                math_op_upright[_sk] = True
                    elif _kind == FORMULA_STRUCTURE:
                        _u_classes.append(_structure_atom_class(
                            glyphs[_first].structure))
                    else:
                        _u_classes.append(_ms.classify_char(
                            glyphs[_first].char))
                if len(_u_classes) >= 2:
                    # The row's size is the first atom's own size -- the same
                    # base_size_pt a structure row is measured at.  style is
                    # STYLE_TEXT (inline math is textstyle), and math_quad_pt is
                    # the real symbol-font quad at that size, exactly the
                    # arguments math_engine passes atom_gaps for a structure
                    # row.
                    _run_size_pt = float(glyphs[_p].size_pt)
                    _glues, _pens = _ms.atom_glues(
                        _u_classes, _u_levels, _run_size_pt,
                        _ms.STYLE_TEXT,
                        math_quad_pt=_ms.symbol_quad_pt(_run_size_pt),
                        penalties=penalties)
                    for _uidx, _kabs in enumerate(_u_first_abs):
                        _glue = _glues[_uidx]
                        if _glue is not None:
                            math_glue_before[_kabs] = _glue
                            math_gap_before[_kabs] = _glue[0] / 65536.0
                        _pen = _pens[_uidx]
                        if _pen is not None:
                            # atom_glues sets an atom's penalty on its last
                            # element (past its scripts); an operator name's
                            # element ends at its last letter.
                            math_penalty_after[_u_last_abs[_uidx]] = _pen
                # TeX's make_scripts and character rules over the formula, as
                # a structure's row is set (math_layout.script_owed_pt): what
                # it sets before each glyph beyond the advances, folded into
                # the glyph before it, as the glue before an atom is -- an
                # operator name's letters set by their own rule above -- and
                # each script glyph's baseline shift, by display style's rule
                # in a formula set in it (Glyph.math_display).  The
                # formula's size is its first atom's, as its spacing's is.
                _size_pt = float(glyphs[_p].size_pt)
                _mm = getattr(self._metrics_for_glyph(glyphs[_p]),
                              "math_metrics", None)
                _run = [glyphs[_k] for _k in range(_p, _q)]
                _owed = _script_owed_pt(
                    _run, _size_pt, _mm, _to_bp(_SCRIPT_SPACE_SP),
                    operators=[math_op_trailing_pt[_k]
                               if math_op_upright[_k] else None
                               for _k in range(_p, _q)])
                for _j in range(1, len(_owed)):
                    if _owed[_j]:
                        math_op_trailing_pt[_p + _j - 1] += _owed[_j]
                for _j, _lift in enumerate(formula_script_lifts(
                        _run, _size_pt, _mm)):
                    math_script_lift[_p + _j] = _lift
        return (has_inline_math, math_gap_before, math_op_upright,
                math_op_trailing_pt, math_glue_before, math_penalty_after,
                math_script_lift)

    def citation_box(self, g, size_pt, viewport_scale):
        """The measured box (citation_layout.CitationBox) of the citation
        ``g`` set at ``size_pt``: what it prints (its structure's list,
        resolved by the numbering pass) measured in its own face -- each
        face of the list through this engine's metrics for it, its
        interword glue, quad, italic correction and prose-script size and
        raise, as the page's text is measured -- kept on the structure per
        face, size and viewport; None while the citation is unresolved."""
        struct = g.structure
        if getattr(struct, "list", None) is None:
            return None
        base = (g.family, bool(g.bold), getattr(g, "shape", None))
        key = (base, float(size_pt), float(viewport_scale))
        from .math_layout import (
            glyph_script_lift_pt as _glyph_script_lift_pt,
            math_declared_script_size_pt as _math_script_size_pt,
        )

        def face_glyph(face, char="x", superscript_level=0):
            return _Glyph(char, family=face[0], bold=face[1], shape=face[2],
                          superscript_level=superscript_level)

        class _Bound:
            __slots__ = ("m",)

            def __init__(self, m):
                self.m = m

            def measure_pt(self, ch, size, bold):
                return self.m.measure_pt(ch, size, bold, viewport_scale)

            def kern_pt(self, a, b, size, bold):
                return self.m.kern_pt(a, b, size, bold, viewport_scale)

        def metrics(face):
            return _Bound(self._metrics_for_glyph(face_glyph(face)))

        def glue(face, size):
            provider = self._justify_glue_provider
            if provider is None:
                return None
            return provider(size, family=face[0], bold=face[1],
                            shape=face[2])

        def quad(face, size):
            provider = self._quad_provider
            return provider(size) if provider is not None else None

        def italic(face, size, ch):
            provider = self._italic_provider
            if provider is None:
                return None
            return provider(ch, size, face[0], face[1], face[2])

        def script(face, size, ch):
            glyph = face_glyph(face, ch or "0", superscript_level=1)
            return _prose_script(
                glyph, size,
                getattr(self._metrics_for_glyph(glyph), "math_metrics",
                        None),
                _math_script_size_pt, _glyph_script_lift_pt)

        def hyphen(face, size):
            # The face's hyphen, as a text glyph of that face measures it
            # (in scaled points), and whether the face hyphenates
            # (lm_text_faces).
            SP = 65536
            hyphen_sp = int(round(self._metrics_for_glyph(
                face_glyph(face)).measure_pt("-", size, face[1],
                                             viewport_scale) * SP))
            lm_face = _glyph_face(face[0], bool(face[1]), face[2], size)
            return hyphen_sp, (lm_face.hyphenate if lm_face is not None
                               else True)

        def lig_kern(face, size):
            provider = self._lig_kern_provider
            if provider is None:
                return None
            return provider(size, face[0], bool(face[1]), face[2])

        def compute(clist):
            return _measure_citation(clist, base, size_pt, metrics, glue,
                                     script, quad, italic,
                                     default_family=clist.default_family,
                                     tex_point=_BP_PER_TEX_PT, hyphen=hyphen,
                                     lig_kern=lig_kern)
        return struct.box(key, compute)

    def _atom_token(self, g, eff_size_pt, viewport_scale, measured):
        """What a remembered flow compares an atom by (_first_changed_atom):
        its ``measured`` box and extent, ``(width_pt, height_pt, ascent_pt,
        descent_pt)``, as an exact token -- and a resolved citation's what
        it prints besides (its box's list, where each character stands on
        it, and each character's place in the box): a citation's lines
        break inside it and its characters are set where its list sets
        them, so one that prints otherwise at the same width lays out
        otherwise."""
        if isinstance(g, _CitationGlyph):
            box = self.citation_box(g, eff_size_pt, viewport_scale)
            if box is not None:
                return exact_token((measured, box.items, box.char_items,
                                     tuple((c.char, c.x_sp, c.lift_pt,
                                            c.size_pt, c.paint)
                                           for c in box.chars)))
        return exact_token(measured)

    def _atom_size(self, g, eff_size_pt, viewport_scale, bounds=None):
        """A sized atom's ``(width_pt, height_pt)`` at ``eff_size_pt``: its
        structure refreshed against the live metrics (``remeasure``), then
        asked its size. With ``bounds`` (:func:`_atom_bounds`: a LaTeX block
        in a page's text) it is the block's in-flow box
        (``LatexBlock.flow_box_pt``), fitted to the page's printable
        rectangle.  A resolved citation is the width of what it prints
        (citation_box), as tall as its text."""
        if isinstance(g, _CitationGlyph):
            box = self.citation_box(g, eff_size_pt, viewport_scale)
            if box is not None:
                return box.width_pt, float(eff_size_pt)
        struct = g.structure
        if hasattr(struct, "remeasure"):
            try:
                struct.remeasure(self._metrics, viewport_scale)
            except Exception:
                # remeasure failures are non-fatal: fall back
                # to whatever bounding box __init__ cached.
                pass
        if bounds is not None:
            width_pt, height_pt, _depth_pt = struct.flow_box_pt(
                eff_size_pt, bounds[0], bounds[1])
            return width_pt, height_pt
        return struct.get_size(eff_size_pt, viewport_scale)

    def _note_measurer(self, viewport_scale):
        """A ``footnote_layout.NoteMeasurer`` measuring as this engine
        measures the page's text: its own metrics per glyph, its pair-kern
        rule, its prose-script size and raise, its interword glue (each
        face's), quad, hyphenator and hyphen width (each face's), its italic
        correction, and its atoms and inline math -- a sized atom's box
        (``_atom_size``, ``_atom_extent``), the inline-math spacing
        (``_inline_math_spacing``) and a math glyph's advance -- a text
        character's box (its char-box provider), when it has one, and how
        deep a URL character's empty subscript reaches
        (``_url_script_depth_pt``)."""
        from .model_atoms import MathContainer as _MathContainer
        from .math_layout import (
            glyph_script_lift_pt as _glyph_script_lift_pt,
            math_italic as _math_italic,
            math_declared_script_size_pt as _math_script_size_pt,
            math_glyph_advance_pt as _math_advance_pt,
        )
        from .math_alphabets import alphabet_family as _alphabet_family

        def advance_pt(glyph, size_pt):
            return self._metrics_for_glyph(glyph).measure_pt(
                glyph.char, size_pt, glyph.bold, viewport_scale)

        def kern_pt(glyph, nxt, size_pt):
            # Two characters of a URL kern where make_ord goes on from one
            # to the next (the caller asks only there), of one font.
            if not (_pair_kerns(glyph, nxt, _MathContainer)
                    or (glyph.url and nxt.url
                        and _kern_same_font(glyph, nxt))):
                return 0.0
            return self._metrics_for_glyph(glyph).kern_pt(
                glyph.char, nxt.char, size_pt, glyph.bold, viewport_scale)

        def script(glyph, base_size_pt):
            return _prose_script(
                glyph, base_size_pt,
                getattr(self._metrics_for_glyph(glyph), "math_metrics", None),
                _math_script_size_pt, _glyph_script_lift_pt)

        def glue(size_pt, glyph=None):
            provider = self._justify_glue_provider
            if provider is None:
                return None
            if glyph is None:
                return provider(size_pt)
            return provider(size_pt, family=glyph.family,
                            bold=bool(glyph.bold),
                            shape=getattr(glyph, "shape", None))

        def quad_sp(size_pt):
            provider = self._quad_provider
            return provider(size_pt) if provider is not None else None

        def hyphen_pt(size_pt, glyph=None, face=None):
            if face is not None:
                # A citation's word's face, ``(family, bold, shape)``.
                glyph = _Glyph("-", family=face[0], bold=face[1],
                               shape=face[2])
            if glyph is None:
                return self._metrics.measure_pt('-', size_pt, False,
                                                viewport_scale)
            return self._metrics_for_glyph(glyph).measure_pt(
                '-', size_pt, glyph.bold, viewport_scale)

        def italic_pt(glyph, size_pt, char=None):
            provider = self._italic_provider
            if provider is None:
                return None
            return provider(glyph.char if char is None else char, size_pt,
                            glyph.family, bool(glyph.bold),
                            getattr(glyph, "shape", None))

        def atom(glyph, size_pt):
            if not _is_sized_atom(glyph, _MathContainer):
                return None
            width, height = self._atom_size(glyph, size_pt, viewport_scale)
            ascent, descent = _atom_extent(glyph.structure, size_pt, height)
            return width, ascent, descent
        def math_spacing(glyphs):
            return self._inline_math_spacing(glyphs, viewport_scale)
        def math_advance(glyph, size_pt, upright):
            if _is_formula_space(glyph):
                # A space in a formula sets nothing.
                return 0.0
            metrics = self._metrics_for_glyph(glyph)
            if upright:
                return _math_advance_pt(metrics, glyph.char, size_pt, False,
                                        viewport_scale, False)
            return _math_advance_pt(metrics, glyph.char, size_pt, glyph.bold,
                                    viewport_scale, _math_italic(glyph),
                                    family=_alphabet_family(glyph))
        def citation(glyph, size_pt):
            if not isinstance(glyph, _CitationGlyph):
                return None
            return self.citation_box(glyph, size_pt, viewport_scale)

        def shape(glyphs, index, size_pt, cache):
            # The glyph as TeX's main loop translates its run, the page's
            # own rule (_shape_chain); None where the page sets it at its
            # own advance.
            glyph = glyphs[index]
            if (self._lig_kern_provider is None
                    or not _main_loop_text(glyph, _Glyph)):
                return None
            if index not in cache:
                self._shape_chain(glyphs, index, size_pt, glyph.bold,
                                  _MathContainer, _Glyph, cache)
            return cache.get(index)
        def char_box(char, size_pt, face):
            family, bold, shape_name = face
            return self._char_box_provider(char, size_pt, family, bool(bold),
                                           shape_name)
        return NoteMeasurer(advance_pt, kern_pt, script, glue, quad_sp,
                            self._hyphenator, hyphen_pt, atom=atom,
                            math_spacing=math_spacing,
                            math_advance=math_advance, italic_pt=italic_pt,
                            citation=citation, shape=shape,
                            fonts=self._justify_font,
                            box=(char_box
                                 if self._char_box_provider is not None
                                 else None),
                            url_script_depth=self._url_script_depth_pt,
                            math_box=self._math_char_box)

    def _page_footnotes_steps(self, glyphs, result, viewport_scale,
                              line_height_factor, column_w_pt,
                              printable_bottom_pt, carry=(), decide=False,
                              resume=None, recorder=None, *, typesetting,
                              printable_top_pt, citations=(),
                              breakpoints=None, forced_cut=None,
                              placed=None):
        """The page's footnotes as TeX's page builder sets its footnote
        insertions: ``(area, text_bottom_pt, carry_out)``.

        ``carry`` -- ``(note, display, first_line)`` -- is what the previous
        page held over: the rest of a note it split, and the notes it
        deferred; TeX contributes it before the page's text (tex.web
        sec.1023), with nothing above it on the page (its top
        ``printable_top_pt``). Then each line's own notes follow, in their
        marks' order, below the line: its baseline (its largest
        ``y_baseline_pt``) and its depth (_line_depth_pt) -- a line followed
        by lines only a citation's characters stand on (they hold no glyph;
        ``citations`` are the flow's CitationMarks), the last of theirs: a
        page is never cut on them (_citation_cut), so they stand on the page
        with it, above its notes.  Each note is set as TeX's page builder
        sets an insertion (``_fit_notes``): whole when it fits, else split
        where \\vsplit splits it, every later note then held over, and a
        line the notes leave no room for starts the next page -- except the
        page's first line, which cannot move.  ``area`` is the
        ``footnote_layout.FootnoteArea`` set on the page (None when none
        is), ``text_bottom_pt`` the bottom of its last line (its baseline
        plus its depth), ``carry_out`` what goes on to the next page.
        ``placed`` is the placements the walk reads -- ``result.placed`` when
        None. With
        ``decide`` the page's overflow boundary is set where these rules end
        the page; without, the boundary already decided is followed, so what
        is painted and exported is what was reserved.

        The walk carries, from line to line, the notes set so far, what they
        carry over, the notes still pending, the last line's bottom, and
        whether the page's first line and a full page have been reached.
        ``resume`` -- ``(start, state)`` -- continues it at line ``start`` of
        ``result.lines`` from those values (``state``) as the lines above left
        them; None starts at the page's first line with ``carry`` pending.
        ``recorder`` (a ``_FlowRecorder``, or None) receives them on reaching
        every line, and the line the walk stopped at (None when it ran out of
        lines).  A step generator (monolith_core.resumable): it pauses every
        LINE_STRIDE lines.  The notes are set by the document's
        ``typesetting`` (its footnote size, leading and spacing)."""
        if placed is None:
            placed = result.placed
        lines_of = {}
        breaks_of = {}
        measurer = []

        def note_lines(note, display):
            if id(note) not in lines_of:
                if not measurer:
                    measurer.append(self._note_measurer(viewport_scale))
                penalties = []
                lines_of[id(note)] = set_note_lines(
                    note, display, column_w_pt, measurer[0], typesetting,
                    penalties=penalties)
                breaks_of[id(note)] = penalties
            return lines_of[id(note)]

        def note_breaks(note, display):
            note_lines(note, display)
            return breaks_of[id(note)]

        def area_of(entries):
            return stack_notes([(lines, start, stop)
                                for _n, _d, lines, start, stop in entries],
                               column_w_pt, line_height_factor, typesetting)

        def sp(pt):
            return int(round(pt * _SP_PER_BP))

        entries = []
        carry_out = []
        pending = list(carry)
        text_bottom = None
        first = True
        full = False
        # TeX's page builder (page_builder): the least costly break seen,
        # the finite stretch of the page's glue so far, the penalties its
        # insertions have run up.
        chooser = _page_builder.BestBreak()
        stretch = _NO_GLUE
        insert_penalties = 0
        start = 0
        if resume is not None:
            start, (entries, carry_out, pending, text_bottom, first, full,
                    chooser, stretch, insert_penalties) = resume
        states = recorder.footnote_states if recorder is not None else None
        all_lines = result.lines
        cite_bases = _citation_baselines(citations)
        # The citation characters on each line, and the citations set as
        # their lists (_line_depth_pt).
        marks_on = {}
        for mark in citations:
            marks_on.setdefault(mark.line, []).append(mark)
        marked = {id(mark.glyph) for mark in citations}
        goal_pt = float(printable_bottom_pt)
        foot_stretch = sp(float(typesetting.footins_skip_stretch_pt))
        foot_shrink = sp(float(typesetting.footins_skip_shrink_pt))
        # The shrink a page holding notes has: their skip's (sec.1009).
        shrink_pt = float(typesetting.footins_skip_shrink_pt)
        if resume is None and pending:
            # What the page before held over, contributed before the page's
            # text, nothing above it: the page's first material, set as
            # the first line's notes are (it cannot move).
            entries, carry_out, full, split_penalty = self._fit_notes(
                entries, pending, float(printable_top_pt), 0.0,
                printable_bottom_pt, True, note_lines, area_of, note_breaks,
                shrink_pt)
            insert_penalties += split_penalty
            pending = []

        def stop_at(line_index, at_overflow=False):
            # TeX ends the page at the least costly break it met before the
            # line it cannot take -- at the line itself without one (the
            # boundary already decided, when the walk stopped at it), and at
            # a manual page break always (its penalty forces the break).
            if not decide:
                return
            line = all_lines[line_index]
            best = chooser.best
            if (best is not None and best[0] < line_index
                    and not (at_overflow
                             and result.overflow_start_idx == forced_cut)):
                result.overflow_start_idx = best[1]
            elif not at_overflow:
                result.overflow_start_idx = line[0]

        for line_index in range(start, len(all_lines)):
            if not (line_index - start + 1) % LINE_STRIDE:
                yield
            line = all_lines[line_index]
            if states is not None:
                states.append((entries, carry_out, pending, text_bottom,
                               first, full, chooser, stretch,
                               insert_penalties))
            if not line:
                continue
            bottoms = [placed[i].y_baseline_pt for i in line
                       if 0 <= i < len(placed) and placed[i] is not None]
            if breakpoints is not None and line_index > 0 and bottoms:
                # The breaks before the line, as TeX's page builder weighs
                # each (page_builder.break_cost): the page's notes so far
                # shorten its goal, their skip's glue joins its own, the
                # glue before each its own (_PageCandidate).  A break cut at
                # the hard break before the line cuts the page there.
                point = breakpoints[line_index - 1]
                awful = False
                forced = False
                for candidate in point.candidates:
                    notes_pt = area_of(entries).height_pt if entries else 0.0
                    glue = _glue_sum(stretch, candidate.glue)
                    badness = _page_builder.page_badness(
                        sp(goal_pt - notes_pt), sp(candidate.reach_pt),
                        glue.stretch[0] + (foot_stretch if entries else 0),
                        any(glue.stretch[1:]),
                        glue.shrink + (foot_shrink if entries else 0))
                    cost = _page_builder.break_cost(badness,
                                                    candidate.penalty,
                                                    insert_penalties)
                    cut = (line[0] - 1 if candidate.cut_at_break
                           else line[0])
                    chooser = chooser.offer((line_index, cut), cost)
                    if cost == _page_builder.AWFUL_BAD:
                        awful = True
                        break
                    if (cost is not None
                            and candidate.penalty
                            <= _page_builder.EJECT_PENALTY
                            and not candidate.cut_at_break):
                        # A forced break between two lines of a paragraph
                        # (\pagebreak's \vadjust{\penalty-10000}): TeX
                        # fires the output routine at once (sec.1005), the
                        # page ending at this break, the least costly.  A
                        # manual page break the page is cut at
                        # (_page_break_cut) ends it there.
                        forced = True
                        break
                if awful or forced:
                    # TeX ends the page here (sec.1005): at the least costly
                    # break before, or at this one.
                    stop_at(line_index)
                    if recorder is not None:
                        recorder.footnote_end = line_index
                    break
                stretch = _glue_sum(stretch, point.glue)
            if (result.overflow_start_idx is not None
                    and line[0] >= result.overflow_start_idx):
                stop_at(line_index, at_overflow=True)
                if recorder is not None:
                    recorder.footnote_end = line_index
                break
            if not bottoms:
                continue
            line_bottom = max(bottoms)
            line_depth = self._line_depth_pt(
                glyphs, placed, line, marks_on.get(line_index, ()), marked,
                viewport_scale)
            # The lines after it a citation's characters alone stand on.
            follow = line_index + 1
            while follow < len(all_lines) and not all_lines[follow]:
                cite_base = cite_bases.get(follow)
                if cite_base is not None and cite_base > line_bottom:
                    line_bottom = cite_base
                    line_depth = self._line_depth_pt(
                        glyphs, placed, (), marks_on.get(follow, ()), marked,
                        viewport_scale)
                follow += 1
            marks = pending + [
                (glyphs[i].structure, glyphs[i].structure.display, 0)
                for i in line if 0 <= i < len(glyphs)
                and 0 <= i < len(placed) and placed[i] is not None
                and _is_footnote(glyphs[i])]
            pending = []
            if full:
                # A note on the page was split: every later one is held
                # over, each at its \floatingpenalty (sec.1008) -- which
                # makes every later break awful, so the page ends before
                # the line (the page's first excepted: it cannot move).
                carry_out = list(carry_out) + marks
                insert_penalties += (len(marks)
                                     * _page_builder.FOOTNOTE_FLOATING_PENALTY)
                text_bottom = line_bottom + line_depth
                first = False
                continue
            fitted = self._fit_notes(entries, marks, line_bottom, line_depth,
                                     printable_bottom_pt, first, note_lines,
                                     area_of, note_breaks, shrink_pt)
            if fitted is None:
                stop_at(line_index)
                if recorder is not None:
                    recorder.footnote_end = line_index
                break
            entries, carry_out, full, split_penalty = fitted
            insert_penalties += split_penalty
            text_bottom = line_bottom + line_depth
            first = False
        else:
            # Ran out of lines: record the values the walk ends with too, as
            # the state on reaching the line after the last.
            if states is not None:
                states.append((entries, carry_out, pending, text_bottom,
                               first, full, chooser, stretch,
                               insert_penalties))
            # The break after the page's last line ends the text there, a
            # forced break (eject_penalty) -- unless it is awful (sec.1005:
            # the page past its goal by more than it can shrink, or its
            # insertions' penalties at inf_penalty), when TeX ends the page
            # at the least costly break before it.  A page of one line
            # cannot end before it.
            if breakpoints is not None:
                with_glyph = [index for index, line in enumerate(all_lines)
                              if any(0 <= i < len(placed)
                                     and placed[i] is not None
                                     for i in line)]
                if len(with_glyph) > 1:
                    last_index = with_glyph[-1]
                    reach = breakpoints[last_index].reach_pt
                    if reach is not None:
                        notes_pt = (area_of(entries).height_pt if entries
                                    else 0.0)
                        badness = _page_builder.page_badness(
                            sp(goal_pt - notes_pt), sp(reach),
                            stretch.stretch[0]
                            + (foot_stretch if entries else 0),
                            any(stretch.stretch[1:]),
                            stretch.shrink + (foot_shrink if entries else 0))
                        if (_page_builder.break_cost(
                                badness, _page_builder.EJECT_PENALTY,
                                insert_penalties)
                                == _page_builder.AWFUL_BAD):
                            stop_at(last_index)
        carry_out = list(carry_out) + pending
        area = area_of(entries) if entries else None
        return area, text_bottom, tuple(carry_out)

    def _line_char_box(self, typesetting):
        """The ``char_box`` a line's box is measured by (_glyph_box): TeX's
        (its characters' TFM boxes, the char box provider's) when the
        document sets its lines as TeX's boxes (``typesetting``:
        Typesetting.tex_line_boxes) and the provider is there; None --
        Monolith's own, 0.85 and 0.15 of a character's size -- otherwise."""
        if not typesetting.tex_line_boxes or self._char_box_provider is None:
            return None
        return _tex_char_box(self._char_box_provider, self._char_box_memo,
                             self._math_char_box)

    def _math_char_box(self, glyph, size_pt, upright=False):
        """``(height_pt, depth_pt)`` of the formula character ``glyph`` set at
        ``size_pt`` (math_layout.math_char_box_pt, through the glyph's math
        metrics; ``upright`` an operator name's letter), or None.  A line's
        box reads each formula letter in its variable's face: an operator
        name's letters differ from it by under a hundredth of an em."""
        from .math_layout import math_char_box_pt
        return math_char_box_pt(
            glyph, size_pt,
            getattr(self._metrics_for_glyph(glyph), "math_metrics", None),
            upright)

    def _line_depth_pt(self, glyphs, placed, line, line_marks, marked,
                       viewport_scale):
        """The depth of a visual line of the page as TeX's box of it has it:
        the deepest of its boxes below its baseline, never above it.
        ``line`` is the line's glyph indices into ``placed``; ``line_marks``
        the flow's CitationMarks on the line, and ``marked`` the ids of the
        citations the flow set as their lists (CitationMark.glyph).

        A text character's box is its depth in its own face (the char-box
        provider: TFM CHARDP) less its raise; an atom's -- a formula's
        structure, an image, a LaTeX block -- its ink below the baseline; a
        citation's, its characters' on the line (one set as its list) or
        all of its box's (one set whole); a space, a soft hyphen or a line
        break sets none; a formula's character, any other glyph, and a
        character the provider does not carry (or with no provider) 0.15
        of its size less its raise -- the text line's approximation."""
        provider = self._char_box_provider

        def char_depth(char, size_pt, family, bold, shape, lift_pt):
            box = (provider(char, size_pt, family, bool(bold), shape)
                   if provider is not None else None)
            below = (size_pt * 0.15 if box is None else box[1]) - lift_pt
            return below if below > 0.0 else 0.0

        depth = 0.0
        for mark in line_marks:
            box = self.citation_box(mark.glyph, mark.size_pt, viewport_scale)
            if box is None:
                continue
            char = box.chars[mark.index]
            if char.char.strip():
                family, bold, shape = char.face
                depth = max(depth, char_depth(char.char, char.size_pt,
                                              family, bold, shape,
                                              char.lift_pt))
        for i in line:
            pg = placed[i] if 0 <= i < len(placed) else None
            if pg is None or not 0 <= i < len(glyphs):
                continue
            g = glyphs[i]
            if isinstance(g, _CitationGlyph):
                if id(g) in marked:
                    continue
                box = self.citation_box(g, pg.size_pt, viewport_scale)
                if box is None:
                    continue
                for char in box.chars:
                    if char.char.strip():
                        family, bold, shape = char.face
                        depth = max(depth, char_depth(
                            char.char, char.size_pt, family, bold, shape,
                            char.lift_pt))
                continue
            if pg.char == _ATOM_CHAR:
                below = pg.descent_pt
            elif (g.char.isspace() or g.char in ZERO_WIDTH_TEXT_CHARS
                  or g.is_newline()):
                continue
            elif type(g) is _Glyph and not g.math:
                below = char_depth(g.char, pg.size_pt, g.family, g.bold,
                                   getattr(g, "shape", None), pg.sup_lift_pt)
                if g.url and _url_atom(glyphs, i).script_space:
                    below = max(below, self._url_script_depth_pt(
                        g, pg.size_pt) - pg.sup_lift_pt)
            else:
                below = pg.size_pt * 0.15 - pg.sup_lift_pt
            if below > depth:
                depth = below
        return depth

    def _url_script_depth_pt(self, g, size_pt):
        """How deep below its line's baseline the empty subscript url.sty
        sets after the URL character ``g`` (url_breaks' ``script_space``:
        \\set@mathnolig's ``\\sb{\\/}``) reaches at ``size_pt``: its box
        has no height nor depth and is shifted down by the formula's sub1
        (sigma16 of its symbol font, tex.web sec.757) -- the glyph's math
        metrics' (math_layout.script_level_shift_pt)."""
        from .math_layout import script_level_shift_pt
        return script_level_shift_pt(
            size_pt, True,
            getattr(self._metrics_for_glyph(g), "math_metrics", None))

    @staticmethod
    def _fit_notes(entries, pending, line_bottom, line_depth,
                   printable_bottom_pt, force, note_lines, area_of,
                   note_breaks, shrink_pt):
        """``entries`` (the notes set on the page so far, each
        ``(note, display, lines, start, stop)``) extended by ``pending`` --
        ``(note, display, first_line)``, in order -- as TeX's page builder
        contributes their insertions after a line whose baseline is
        ``line_bottom`` and whose depth is ``line_depth``:
        ``(entries, carry, full, insert_penalty)``.  None -- the line starts
        the next page -- when the notes leave the line no room and ``force``
        (the line cannot move) is off.  A note whose font is not available
        (``note_lines`` None) is not set.

        As tex.web sec.1008-1011 set an insertion: a note is set whole when
        its height (and depth) fits the room the page has left, its shrink
        taken (the page's goal less its total and depth, plus
        ``shrink_pt``: its notes' skip's shrink, which the first note brings
        it).  Else it is split where \\vsplit splits it (vert_break,
        sec.970-977) to the room left without the shrink: at the last of its
        breaks that fits -- each break the penalty ``note_breaks(note,
        display)`` names after a line (None: no break there), and the note's
        end -- its lines measured to the part's last baseline and the depth
        past \\splitmaxdepth (FootnoteArea.split_height_pt); a note's lines
        hold no stretch, so every break but an exact fit costs alike and the
        later wins, and when none fits, its first.  The note's rest is held
        over, and so is every later note (``full``), each adding its
        \\floatingpenalty to the page's insert_penalties
        (``insert_penalty``), as the break the note is split at adds its
        penalty -- \\vsplit's at the note's end, eject_penalty.  The line
        then has room unless the page's material past its goal exceeds its
        shrink (sec.1005's awful_bad)."""
        placed = list(entries)
        carry = []
        full = False
        insert_penalty = 0
        bottom = float(printable_bottom_pt)
        for note, display, start in pending:
            if full:
                carry.append((note, display, start))
                insert_penalty += _page_builder.FOOTNOTE_FLOATING_PENALTY
                continue
            lines = note_lines(note, display)
            if lines is None:
                continue
            whole = placed + [(note, display, lines, start, len(lines))]
            if (line_bottom + line_depth + area_of(whole).height_pt
                    - shrink_pt <= bottom):
                placed = whole
                continue
            breaks = note_breaks(note, display)
            # Where \vsplit may split the note: after each line a break
            # follows, and at its end.
            candidates = [split for split in range(start + 1, len(lines))
                          if breaks[split - 1] is not None]
            candidates.append(len(lines))
            stop = None
            for split in candidates:
                trial = placed + [(note, display, lines, start, split)]
                if (line_bottom + line_depth + area_of(trial).split_height_pt
                        > bottom):
                    break
                stop = split
            if stop is None:
                stop = candidates[0]
            placed.append((note, display, lines, start, stop))
            if stop < len(lines):
                carry.append((note, display, stop))
                insert_penalty += breaks[stop - 1]
            else:
                insert_penalty += _page_builder.EJECT_PENALTY
            full = True
        if (placed and not force
                and line_bottom + area_of(placed).height_pt - shrink_pt
                > bottom):
            return None
        return placed, carry, full, insert_penalty

    def margin_notes(self, document_or_glyphs, result, viewport_scale,
                     page_w_pt=None, page_h_pt=None, doc=None):
        """The margin notes of the page ``result`` is the flow of (the same
        arguments ``flow`` took): a tuple of :class:`MarginNotePlacement`,
        in the order LaTeX's output routine meets them -- line by line, each
        line's notes in order. Stateless: computed from the page's own glyphs
        and flow, so what is painted and exported is the same.

        Each note is set by ``footnote_layout.set_margin_note``, as wide as
        the class's ``\\marginparwidth`` for the page's paper, and placed as
        ``\\@addmarginpar`` places it: its first baseline on the baseline of
        the line it stands in (its own atom's baseline, less none of a
        script's raise), moved down only as far as it must to clear
        ``\\@mparbottom`` -- which starts at the text area's top on every
        page (``\\@opcol``) and, after each note, is its bottom (its depth
        below its placed baseline) plus ``\\marginparpush``. A note stands
        ``\\marginparsep`` right of the column (a one-sided page: LaTeX's
        ``\\@tempcnta`` 1), or left of it, ``\\marginparwidth`` wide, under
        ``\\reversemarginpar``, and sets that side's text. Lines past the
        page's overflow are not the page's. Empty when the note font's
        metrics are not available, or the class's width is not positive."""
        settings = resolve_flow_settings(
            document_or_glyphs, doc, page_w_pt, page_h_pt)
        glyphs = (document_or_glyphs.glyphs
                  if hasattr(document_or_glyphs, "glyphs")
                  else document_or_glyphs)
        typesetting = settings.eff_typesetting
        if typesetting.marginpar_width_pt is not None:
            width_pt = typesetting.marginpar_width_pt
        else:
            width_pt = _to_bp(marginpar_width_sp(
                paper_width_sp(settings.eff_page_w_pt)))
        if width_pt <= 0:
            return ()
        _lm, col_x_pt, col_right_pt, _col_w_pt = _page_column(
            glyphs, settings)
        sep_pt = typesetting.marginpar_sep_pt
        push_pt = typesetting.marginpar_push_pt
        placed = result.placed
        measurer = None
        bottom = settings.eff_margin_t_pt
        out = []
        for line in result.lines:
            if not line:
                continue
            if (result.overflow_start_idx is not None
                    and line[0] >= result.overflow_start_idx):
                break
            for i in line:
                if not (0 <= i < len(glyphs) and 0 <= i < len(placed)
                        and placed[i] is not None
                        and _is_margin_note(glyphs[i])):
                    continue
                note = glyphs[i].structure
                left = bool(note.reverse)
                if measurer is None:
                    measurer = self._note_measurer(viewport_scale)
                box = set_margin_note(note.glyphs_for(left), width_pt,
                                      measurer,
                                      settings.eff_line_height_factor,
                                      typesetting)
                if box is None:
                    return ()
                baseline = placed[i].y_baseline_pt + placed[i].sup_lift_pt
                moved = max(0.0, bottom - (baseline - box.height_pt))
                baseline += moved
                bottom = baseline + box.depth_pt + push_pt
                x_pt = (col_x_pt - sep_pt - width_pt if left
                        else col_right_pt + sep_pt)
                out.append(MarginNotePlacement(glyphs[i], box, x_pt,
                                               baseline, left, moved > 0))
        return tuple(out)

    def footnote_area(self, document_or_glyphs, result, viewport_scale,
                      page_w_pt=None, page_h_pt=None, doc=None, carry=(),
                      citations=(), foot=False,
                      paragraph_carry=NO_PARAGRAPH_CARRY):
        """footnote_area_steps run to its end (see there)."""
        return drive(self.footnote_area_steps(
            document_or_glyphs, result, viewport_scale, page_w_pt=page_w_pt,
            page_h_pt=page_h_pt, doc=doc, carry=carry, citations=citations,
            foot=foot, paragraph_carry=paragraph_carry))

    def footnote_area_steps(self, document_or_glyphs, result, viewport_scale,
                            page_w_pt=None, page_h_pt=None, doc=None,
                            carry=(), citations=(), foot=False,
                            paragraph_carry=NO_PARAGRAPH_CARRY):
        """The footnotes of the page ``result`` is the flow of (the same
        arguments ``flow`` took, ``carry`` and ``paragraph_carry``
        included): ``(area, top_pt, column_x_pt, carry_out)`` -- the
        ``footnote_layout.FootnoteArea`` set on the page (None when none
        is), the area's top on the page (``\\skip\\footins`` below the
        text's last line, its baseline plus its depth, moved by the glue
        LaTeX's output sets above it -- _page_glue: the column's glue
        stretched where the page falls short, shrunk where its notes reach
        past its bottom; None without an area), the column's left edge, and
        what the page holds over for the next.  ``foot``: the page's text
        ends at a forced break (``Document.page_ends_forced``) -- LaTeX's
        ``\\newpage`` / ``\\clearpage``, whose ``\\vfil`` fills the page
        below its text -- so the area stands at the foot of the text block,
        its last line's baseline on the block's bottom (``\\@makecol``'s
        ``\\vbox to\\@colht``); the area is the same, only its top moves.
        In a document set \\flushbottom (Typesetting.flush_bottom) the area
        stands there on every page, a forced break's or not.
        Stateless: computed from the page's own glyphs, flow and carry,
        and the characters of the citations that flow's justify pass set
        (``citations``, its CitationMarks, which the engine leaves on itself
        outside the FlowResult -- a line they stand on alone holds no glyph,
        and is a line of the page all the same), by the routine the page's
        capacity was decided with, so what is painted and exported is what
        was reserved.  A step generator (monolith_core.resumable) whose
        value is that tuple."""
        settings = resolve_flow_settings(
            document_or_glyphs, doc, page_w_pt, page_h_pt)
        glyphs = (document_or_glyphs.glyphs
                  if hasattr(document_or_glyphs, "glyphs")
                  else document_or_glyphs)
        _lm, col_x_pt, _col_right_pt, col_w_pt = _page_column(
            glyphs, settings)
        # A page whose glue was set: its notes are the ones its natural
        # layout holds (TeX's page builder decides a page's insertions
        # before its output routine sets the page).
        walk_placed = result.placed
        if isinstance(walk_placed, _StretchedPlacements):
            citations = walk_placed.natural_citations
            walk_placed = walk_placed.natural
        area, text_bottom, carry_out = yield from self._page_footnotes_steps(
            glyphs, result, viewport_scale, settings.eff_line_height_factor,
            col_w_pt, settings.printable_bottom_pt, carry,
            typesetting=settings.eff_typesetting,
            printable_top_pt=settings.eff_margin_t_pt, citations=citations,
            placed=walk_placed)
        if area is None:
            return None, None, col_x_pt, carry_out
        top_pt = text_bottom + area.skip_pt
        if area.pieces:
            natural = _FlowView(result, walk_placed)
            glue_set = self._page_glue(
                glyphs, natural, settings, area, text_bottom,
                "forced" if foot else "builder", paragraph_carry, citations)
            if glue_set is not None:
                top_pt += _to_bp(int(round(glue_set.ratio
                                           * glue_set.notes_above)))
        return area, top_pt, col_x_pt, carry_out
