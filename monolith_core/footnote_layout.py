# -*- coding: utf-8 -*-
"""monolith_core.footnote_layout -- a page's footnotes, set as LaTeX sets them.

The notes whose marks land on a page are set below that page's text, the way
LaTeX's ``article`` class sets its footnote insertion, every dimension TeX's
own -- the class's, from the document's typesetting (``Document.typesetting``:
the 12 pt ``article``'s, whose body matches Monolith's, for a document laid
out at Monolith's own defaults; an imported document's class's otherwise; all
read from pdflatex, ``latex_classes``, and converted exactly by
``latex_geometry.to_bp``):

* ``\\skip\\footins`` below the text's last line (its baseline plus depth --
  ``\\@makecol`` puts ``\\vskip\\skip\\footins`` after the page's last box), at
  its natural width: ``article`` is ``\\raggedbottom`` for one-sided printing,
  so the notes follow the text and the glue is never stretched;
* ``article``'s ``\\footnoterule``: ``\\kern-3pt``, an ``\\hrule`` (0.4 pt
  thick) 0.4 ``\\columnwidth`` wide, ``\\kern2.6pt`` -- no height of its own;
* each note as ``\\@makefntext`` sets it: its first paragraph ``\\noindent``
  and opened by the mark right-aligned in a 1.8 em box, every later paragraph
  indented 1 em (``\\parindent``); the em is the note font's quad (fontdimen
  6, which is not the size: Latin Modern's 8 pt cut has a quad of 1.0625
  design sizes), and 1.8 em is scaled by TeX's own decimal rule;
* each note's first line at least ``\\footnotesep`` tall (its
  ``\\rule\\z@\\footnotesep``), its last at least a strut deep
  (``\\@finalstrut``: 0.3 ``\\baselineskip``, as ``\\@setfontsize`` sets the
  strut), its lines one ``\\baselineskip`` apart, or ``\\lineskip`` between
  them when that would not clear (TeX's interline glue); one note follows
  the note before it with no glue between them -- the page builder joins
  the insertions' lists as they stand (tex.web sec.1020), so a note's first
  line stands its height below the last line's depth;
* each line as tall and as deep as its boxes: a character its height and
  depth in its own face (TFM CHARHT, CHARDP -- the measurer's ``box``), a
  raised one its height plus the raise, a space nothing.

The note's type is the typesetting's ``footnote_size_pt`` -- Monolith's own
``\\footnotesize`` token of ``model_atoms.SCALE_POINTS_PT`` when it names
none -- with the document's line rule for it (``Typesetting.size_leading_pt``):
the class's ``\\baselineskip`` for a size its leading table names, else that
size times the document's line-height factor, as every Monolith line's is.

Lines break by TeX's optimum-fit breaker (``justify.layout_paragraph``, the
one the page's own justified text uses) under ``\\sloppy`` -- tolerance 9999
and an emergency stretch of 3 em, which ``\\@footnotetext``'s
``\\@parboxrestore`` sets, as a margin note's does -- with the note font's
interword glue,
and every glyph is measured by the page's own metrics: the caller -- the
FlowEngine -- supplies a :class:`NoteMeasurer`, so this module neither
imports Qt nor restates a single metric rule.

Margin notes (``\\marginpar``) are set here too, as LaTeX's ``\\@savemarbox``
and ``\\@addmarginpar`` set them, every dimension the typesetting's (the 12 pt
``article``'s, ``size12.clo``, one-sided -- Monolith's pages are -- by
default): a note is a ``\\vtop`` ``\\marginparwidth`` wide, set at
``\\normalsize`` (the body size) with ``\\@parboxrestore`` (no indent,
justified lines, ``\\sloppy``: tolerance 9999 and an emergency stretch of
3 em), its lines stacked by the same interline rule as a footnote's
(:func:`_stack_lines`); ``\\marginparwidth`` is the typesetting's, or the
12 pt article's own arithmetic on the paper's width
(:func:`marginpar_width_sp`) when it names none; ``\\marginparsep`` and
``\\marginparpush`` are the typesetting's. Where a note stands on the page is
the FlowEngine's (``FlowEngine.margin_notes``).

Qt-free. Pure: the same notes and measurer give the same layout.
"""

from . import justify as _justify
from . import line_break as _line_break
from . import page_builder as _page_builder
from .italic_correction import corrected as _italic_corrected
from .latex_classes import class_metrics
from .latex_geometry import scan_length, to_bp
from .lm_text_faces import glyph_face as _glyph_face
from .citation_text import sets_nothing as _sets_nothing
from .model_atoms import (
    LINE_BREAK_CHAR, LINE_BREAK_CHARS, NEWLINE_BREAK_CHAR, SCALE_POINTS_PT,
    STRETCHED_LINE_BREAK_CHAR, CitationGlyph)
from .tex_glue import SP_PER_PT
from .footnote_model import FOOTNOTE_SCALE_IDX
from .url_breaks import url_atom as _url_atom
from .url_breaks import muskip_glue_sp as _url_muskip_glue_sp
from .math_spacing import SCRIPT_SPACE_SP

# The footnote rule's two kerns and thickness and \lineskip, in scaled points,
# as pdflatex reports them -- the same in every standard class (article.cls's
# \footnoterule; latex.ltx's \normallineskip).
RULE_KERN_ABOVE_SP = 196608
RULE_KERN_BELOW_SP = 170394
RULE_THICKNESS_SP = 26214
LINESKIP_SP = 65536
LINESKIPLIMIT_SP = 0
# article.cls: \hrule\@width.4\columnwidth.
RULE_WIDTH_FRACTION = 0.4
# \@setfontsize's strut: .7\baselineskip high, .3\baselineskip deep.
STRUT_DEPTH_FRACTION = 0.3
# \@makefntext: the mark in \hb@xt@1.8em, later paragraphs \parindent 1em.
MARK_BOX_EM = "1.8"
PARINDENT_EM = "1"
# \scriptspace (math_spacing.SCRIPT_SPACE_SP), the space TeX sets after a
# math script.  A footnote's mark is one -- \@makefnmark is
# \hbox{\@textsuperscript{\normalfont n}}, \@textsuperscript
# ^{\mbox{..}} -- so its box is its number's width and this.


def _script_key(glyph):
    """``(formula, superscript_level, subscript_level)`` of a glyph set at a
    script level -- ``formula`` whether it is a formula's glyph (a math
    glyph) or prose script's (\\textsuperscript's or \\textsubscript's
    text) -- or None for any other glyph (one at no script level, an atom,
    a line or page break)."""
    if glyph is None:
        return None
    if getattr(glyph, "structure", None) is not None:
        return None
    if glyph.is_newline() or glyph.is_page_break():
        return None
    sup = getattr(glyph, "superscript_level", 0) or 0
    sub = getattr(glyph, "subscript_level", 0) or 0
    if not sup and not sub:
        return None
    return (bool(getattr(glyph, "math", False)), sup, sub)


def script_spaces(glyphs, index, following=None):
    """How many \\scriptspace (SCRIPT_SPACE_SP) TeX sets after
    ``glyphs[index]`` -- one after each script box it closes (tex.web
    sec.756).  A formula's script glyph closes the box of every script level
    deeper than the glyph after it stands at (a subscript and the
    superscript after it, the scripts of one nucleus, close one box
    together); a glyph of prose script -- the text of one
    \\textsuperscript or \\textsubscript, which LaTeX sets as a formula's
    script (\\@textsuperscript: ``^{\\mbox{..}}``) -- closes its box where
    its run ends; any other glyph, none.  ``following`` is the glyph after
    ``glyphs`` (None: none follows)."""
    key = _script_key(glyphs[index])
    if key is None:
        return 0
    after = (glyphs[index + 1] if index + 1 < len(glyphs) else following)
    after_key = _script_key(after)
    if key[0]:
        after_depth = (max(after_key[1], after_key[2])
                       if after_key is not None and after_key[0] else 0)
        return max(0, max(key[1], key[2]) - after_depth)
    return 1 if after_key != key else 0

# \sloppy (latex.ltx), in force in a footnote and a margin note by
# \@parboxrestore.
SLOPPY_TOLERANCE = 9999
SLOPPY_EMERGENCY_STRETCH_EM = "3"


def tex_em_multiple_sp(quad_sp, factor):
    """``factor`` em (a decimal string, as TeX scans it) for a font whose
    quad is ``quad_sp``: TeX's ``scan_dimen`` -- the integer part times the
    unit, plus the fraction (``round_decimals``) applied by ``xn_over_d``."""
    whole, _dot, fraction = str(factor).partition(".")
    a = 0
    for digit in reversed([int(d) for d in fraction[:17]]):
        a = (a + digit * 131072) // 10
    f = (a + 1) // 2
    return int(whole or 0) * quad_sp + (quad_sp * f) // 65536


def marginpar_width_sp(paper_width_sp):
    """``\\marginparwidth`` of the one-sided 12 pt ``article`` on paper
    ``paper_width_sp`` wide, as ``size12.clo`` computes it -- the class's own
    arithmetic (``latex_classes.ClassMetrics.marginpar_width_sp``)."""
    return class_metrics("article", "12pt").marginpar_width_sp(
        paper_width_sp, False)


def paper_width_sp(page_w_pt):
    """A page ``page_w_pt`` Monolith points (big points) wide, as TeX reads
    the length ``<w>bp``."""
    return scan_length("%rbp" % float(page_w_pt))


def margin_note_size_pt(typesetting):
    """A margin note's type size: the body size (\\normalsize, which
    ``\\@marginparreset`` selects) of the document's ``typesetting``."""
    return float(typesetting.body_size_pt)


def sloppy_params(quad_sp):
    """The line-break parameters in force in a footnote and a margin note
    (\\@parboxrestore): the defaults with ``\\sloppy``'s tolerance and
    emergency stretch (3 em of the font whose quad is ``quad_sp``)."""
    return _line_break.DEFAULT_PARAMS._replace(
        tolerance=SLOPPY_TOLERANCE,
        emergency_stretch=tex_em_multiple_sp(
            quad_sp, SLOPPY_EMERGENCY_STRETCH_EM))


def note_size_pt(typesetting):
    """The note's type size: the document ``typesetting``'s footnote size,
    or Monolith's \\footnotesize token when it names none."""
    size = typesetting.footnote_size_pt
    if size is None:
        return float(SCALE_POINTS_PT[FOOTNOTE_SCALE_IDX])
    return float(size)


class NoteMeasurer:
    """What the page's own FlowEngine knows, handed to this module: each
    callable measures as the page measures.

    ``advance_pt(glyph, size_pt)`` -- a text glyph's advance at a size (its
    own face); ``kern_pt(glyph, next_glyph, size_pt)`` -- the pair kern, 0
    where the page folds none; ``script(glyph, size_pt)`` -- ``(size_pt,
    lift_pt)`` of a prose script at a base size (lift 0 for none);
    ``glue(size_pt, glyph=None)`` -- the interword ``justify.FontGlue`` of
    ``glyph``'s face (the note's upright serif for None), or None;
    ``quad_sp(size_pt)`` -- fontdimen 6 in sp, or None; ``hyphenator`` and
    ``hyphen_pt(size_pt, glyph=None, face=None)`` -- the hyphen of
    ``glyph``'s face, or of ``face`` (``(family, bold, shape)``: a citation's
    word's) when given (the note's upright serif for neither);
    ``atom(glyph, size_pt)`` -- a sized
    atom's ``(width_pt, ascent_pt, descent_pt)`` (a formula's structure, a
    citation, a reference), None for any other glyph;
    ``math_spacing(glyphs)`` -- ``(has_math, gap_before, op_upright,
    op_trailing, glue_before, penalty_after, script_lift)`` across a
    paragraph (``FlowEngine._inline_math_spacing``); ``math_advance(glyph,
    size_pt, upright)`` -- an inline-math glyph's advance; ``italic_pt(glyph,
    size_pt, char=None)`` -- the italic correction of ``glyph``'s face, in
    points, or None (``FlowEngine``'s italic provider), of ``char`` when
    given (a ligature's text: the ligature character's); ``citation(glyph,
    size_pt)`` --
    a resolved citation's measured box (citation_layout.CitationBox), None
    for any other glyph (``FlowEngine.citation_box``); ``shape(glyphs,
    index, size_pt, cache)`` -- glyph ``index`` of ``glyphs`` as TeX's main
    loop translates its run at ``size_pt`` (``FlowEngine._shape_chain``,
    ``cache`` the paragraph's): ``(advance_pt, kern_pt, paint, join,
    ligature)``, or None for a glyph set at its own advance;
    ``fonts(font)`` -- a justify descriptor's font's lig_kern.LigKernFont,
    or None; ``box(char,
    size_pt, face)`` -- ``(height_pt, depth_pt)`` of the text character
    ``char`` in the face ``face`` (``(family, bold, shape)``) at a size
    (TFM CHARHT, CHARDP), or None where its face's metrics do not carry it.
    With no ``box`` (None), every line is as tall as 0.85 of its size and
    as deep as 0.15 of it, the page's own text-line approximation.
    ``url_script_depth(glyph, size_pt)`` -- how deep below the baseline the
    empty subscript url.sty sets after a URL's character reaches
    (``FlowEngine._url_script_depth_pt``), or None (none counted).  For a
    URL's two characters ``kern_pt`` is asked only where its formula's
    make_ord goes on from one to the next (url_breaks).
    ``math_box(glyph, size_pt, upright)`` -- ``(height_pt, depth_pt)`` of
    a formula's character at the size it is set at (its math cut's TFM box:
    math_layout.math_char_box_pt; ``upright`` an operator name's letter),
    or None (the text line's approximation then, with ``box`` measuring the
    line's text)."""

    __slots__ = ("advance_pt", "kern_pt", "script", "glue", "quad_sp",
                 "hyphenator", "hyphen_pt", "atom", "math_spacing",
                 "math_advance", "italic_pt", "citation", "shape", "fonts",
                 "box", "url_script_depth", "math_box")

    def __init__(self, advance_pt, kern_pt, script, glue, quad_sp,
                 hyphenator=None, hyphen_pt=None, atom=None,
                 math_spacing=None, math_advance=None, italic_pt=None,
                 citation=None, shape=None, fonts=None, box=None,
                 url_script_depth=None, math_box=None):
        self.advance_pt = advance_pt
        self.kern_pt = kern_pt
        self.script = script
        self.glue = glue
        self.quad_sp = quad_sp
        self.hyphenator = hyphenator
        self.hyphen_pt = hyphen_pt
        self.atom = atom
        self.math_spacing = math_spacing
        self.math_advance = math_advance
        self.italic_pt = italic_pt
        self.citation = citation
        self.shape = shape
        self.fonts = fonts
        self.box = box
        self.url_script_depth = url_script_depth
        self.math_box = math_box


class NotePiece:
    """One glyph of a note, placed: its ``glyph``, ``x_pt`` from the column's
    left edge, its ``baseline_pt`` from the area's top, the ``size_pt`` it is
    set at, and its advance ``width_pt``. ``mark`` is the note's number (a
    str) for the mark's piece (``glyph`` None), else None; ``hyphen`` marks a
    hyphen the break inserted, ``glyph`` then the glyph of the word it ends
    (so it is drawn in that word's face); ``upright`` an operator-name letter
    of a formula (set upright); ``lift_pt`` the raise its baseline carries
    (a script's), so ``baseline_pt + lift_pt`` is its line's baseline;
    ``owner`` the note it belongs to (a footnote's ``FootnoteNote``, mark
    included), or None -- what an in-place edit finds a note's pieces by.
    A citation's character is a piece of its own: ``glyph`` the citation,
    ``cite_char`` the character's index among its box's characters
    (citation_layout.CitationBox; ``size_pt`` the size the citation is set
    at, the key its box is measured under), its x the character's; a hyphen
    ending a line inside a citation's word names that word's face, ``face``
    -- ``(family, bold, shape)`` -- and is set at its size.  ``paint`` is
    what the piece paints where it is not its glyph's own character -- a
    ligature's text on the ligature's first character, ``""`` on its others
    (lig_kern) -- or None."""

    __slots__ = ("glyph", "x_pt", "baseline_pt", "size_pt", "width_pt",
                 "mark", "hyphen", "upright", "lift_pt", "owner",
                 "cite_char", "face", "paint")

    def __init__(self, glyph, x_pt, baseline_pt, size_pt, width_pt,
                 mark=None, hyphen=False, upright=False, lift_pt=0.0,
                 owner=None, cite_char=None, face=None, paint=None):
        self.glyph = glyph
        self.x_pt = x_pt
        self.baseline_pt = baseline_pt
        self.size_pt = size_pt
        self.width_pt = width_pt
        self.mark = mark
        self.hyphen = hyphen
        self.upright = upright
        self.lift_pt = lift_pt
        self.owner = owner
        self.cite_char = cite_char
        self.face = face
        self.paint = paint


class FootnoteArea:
    """A page's footnotes, set: ``height_pt`` -- from the text's last line
    (baseline plus depth) to the last note's depth, everything the notes add
    to the page -- ``rule`` (``(x, top, width, thickness)``, top from the
    area's top) and ``pieces`` (:class:`NotePiece`). The area's top is
    ``\\skip\\footins`` below the text; ``skip_pt`` is that distance.
    ``split_height_pt`` is the area's height as TeX's \\vsplit measures it
    when its last entry is split after its last line (vert_break, tex.web
    sec.970-977): to that line's baseline, and the part of the line's depth
    past \\splitmaxdepth (LaTeX's \\dp\\strutbox of the note size)."""

    __slots__ = ("height_pt", "skip_pt", "rule", "pieces", "split_height_pt")

    def __init__(self, height_pt, skip_pt, rule, pieces, split_height_pt):
        self.height_pt = height_pt
        self.skip_pt = skip_pt
        self.rule = rule
        self.pieces = pieces
        self.split_height_pt = split_height_pt


def _paragraphs(glyphs):
    """The note's paragraphs: runs of glyphs between newline glyphs."""
    paragraphs = [[]]
    for glyph in glyphs:
        if glyph.is_newline():
            paragraphs.append([])
        else:
            paragraphs[-1].append(glyph)
    return paragraphs


def _set_bounds(paragraph):
    """``(start, end)`` of a note's paragraph without the spaces that open
    and close it, which TeX never sets (a space in vertical mode is
    ignored; the breaker deletes a paragraph's final glue) -- but a URL's,
    its formula's own (url_breaks)."""
    start, end = 0, len(paragraph)
    while (start < end and paragraph[start].char == " "
           and not paragraph[start].url):
        start += 1
    while (end > start and paragraph[end - 1].char == " "
           and not paragraph[end - 1].url):
        end -= 1
    return start, end


def _sp(points):
    """A length in points as the nearest scaled point."""
    return int(round(points * SP_PER_PT))


def _char_box(measurer, char, size_pt, face, lift_pt=0.0):
    """``(height_pt, depth_pt)`` of the text character ``char`` set in
    ``face`` (``(family, bold, shape)``) at ``size_pt`` and raised
    ``lift_pt`` -- its box in its line, as TeX's hpack measures a shifted
    box: its height plus the raise, its depth less it, never below the
    baseline's 0 -- from the measurer's ``box``; the text line's
    approximation (0.85 and 0.15 of the size) where that has none."""
    box = (measurer.box(char, size_pt, face)
           if measurer.box is not None else None)
    if box is None:
        return size_pt * 0.85 + lift_pt, max(0.0, size_pt * 0.15 - lift_pt)
    height, depth = box
    return height + lift_pt, max(0.0, depth - lift_pt)


def _paragraph_skips(glyphs):
    """The \\leftskip, \\rightskip and \\parfillskip (justify.Skips) a
    note's paragraph ``glyphs`` is broken with: LaTeX's \\raggedright,
    \\centering or \\raggedleft (justify.RAGGED_SKIPS) when its glyphs are
    aligned left, centred or right -- each that states an alignment states
    that one (a glyph stating none follows the paragraph) -- else the
    justified skips a note's text is set with."""
    stated = {g.align for g in glyphs if getattr(g, "align", None) is not None}
    if len(stated) == 1:
        skips = _justify.RAGGED_SKIPS.get(next(iter(stated)))
        if skips is not None:
            return skips
    return _justify.JUSTIFIED_SKIPS


def _set_paragraph(glyphs, lead_sp, mark, column_sp, size_pt, measurer,
                   params=None, owner=None, discs=None,
                   skips=_justify.JUSTIFIED_SKIPS):
    """One paragraph's lines: ``[(pieces, ascent_pt, descent_pt)]``, pieces'
    ``x_pt`` set and ``baseline_pt`` still 0. ``lead_sp`` is the box that
    opens the paragraph (the 1.8 em mark box, the 1 em indent, or a margin
    note's zero ``\\parindent``) and ``mark`` the number right-aligned in
    it, or None; ``params`` the line-break parameters (the defaults when
    None); ``skips`` the paragraph's \\leftskip, \\rightskip and
    \\parfillskip (_paragraph_skips); ``owner`` the note every piece
    belongs to.  ``discs``, when
    given, receives for each line whether it ends at a discretionary -- a
    hyphen the breaker set, or an explicit hyphen the next line goes on
    from (justify.discretionary_after: its font's hyphen character) -- as
    TeX's line breaker reads its break (\\brokenpenalty).

    Each glyph is set as the page sets its own (``FlowEngine``'s justify
    list): a text glyph a box in its own face -- its kern to the next glyph,
    and the italic correction LaTeX sets after it, named -- a space its own
    face's glue, a no-break space that glue after \\nobreak, a formula's
    glyph or structure a box with its formula's glue before it and penalty
    after it, any other atom and a prose script a box, a \\nocite nothing
    (the spaces after it as \\@esphack leaves them:
    justify.esphack_ignored), \\\\ and \\linebreak the line breaks they
    are."""
    descriptors = [_justify.Glyph("", lead_sp, _justify.MARK)]
    shapes = [None]
    # What each glyph paints where TeX's main loop translates its run (by
    # descriptor index), and the runs translated so far.
    paints = {}
    shaped = {}
    # The measured box of each citation (by descriptor index).
    boxes = {}
    (has_math, _gaps, upright, trailing, glues,
     penalties, lifts) = measurer.math_spacing(glyphs)
    count = len(glyphs)
    note_glue = measurer.glue(size_pt)
    # Whether each line's boxes are measured (the measurer's ``box``): a
    # line is then as tall and as deep as its boxes, a space, a \\nocite
    # and a break none; else every glyph is the text line's approximation.
    measured = measurer.box is not None
    for index, glyph in enumerate(glyphs):
        base = glyph.size_pt
        math_glue = None
        penalty = None
        if has_math:
            if index > 0 and glues[index] is not None:
                math_glue = _justify.MathGlue(*glues[index])
            penalty = penalties[index]
        if (isinstance(glyph, CitationGlyph)
                and _sets_nothing(glyph.cite_command)):
            # A \\nocite sets nothing in its line, as the page's text sets
            # it (justify.NOTHING).
            descriptors.append(_justify.Glyph("", 0, _justify.NOTHING))
            shapes.append((glyph, base, 0.0, 0.0) + (
                (0.0, 0.0) if measured else (base * 0.85, base * 0.15))
                + (False,))
            continue
        cite_box = (measurer.citation(glyph, base)
                    if measurer.citation is not None else None)
        if cite_box is not None:
            # A citation: its list, in the paragraph's in its place (its
            # characters placed below, where the layout set them).
            width = cite_box.width_pt
            descriptors.append(_justify.Glyph(
                "", cite_box.width_sp, _justify.CITE,
                parts=cite_box.items))
            shapes.append((glyph, base, 0.0, width, base * 0.85,
                           base * 0.15, False))
            boxes[index + 1] = cite_box
            continue
        box = measurer.atom(glyph, base)
        if box is not None:
            # A formula's structure, a citation, a reference: a rigid box,
            # as the page sets it.
            width, ascent, descent = box
            descriptors.append(_justify.Glyph(
                "", _sp(width), _justify.MATH, glue=math_glue,
                penalty=penalty))
            shapes.append((glyph, base, 0.0, width, ascent, descent, False))
            continue
        set_size, lift = measurer.script(glyph, base)
        if glyph.math and lifts is not None:
            # A formula's script: shifted with its box, as TeX's
            # make_scripts shifts it (the measurer's math_spacing).
            lift = lifts[index]
        op_upright = bool(glyph.math and upright and upright[index])
        ch = glyph.char
        if glyph.math:
            width = measurer.math_advance(glyph, set_size, op_upright)
            if trailing:
                width += trailing[index]
            descriptor = _justify.Glyph(ch, _sp(width), _justify.MATH,
                                        glue=math_glue, penalty=penalty)
        elif ch in LINE_BREAK_CHARS:
            width = 0.0
            descriptor = _justify.Glyph(ch, 0, {
                LINE_BREAK_CHAR: _justify.BREAK,
                NEWLINE_BREAK_CHAR: _justify.NEWLINE,
                STRETCHED_LINE_BREAK_CHAR: _justify.LINEBREAK}[ch])
        elif glyph.url:
            # A URL's character, its formula's (url_breaks), as the page
            # sets it: a box of its advance -- its kerns where make_ord goes
            # on, its \\scriptspace and italic correction folded in -- and
            # the penalty after it; a space \\Url@space's penalty before its
            # face's glue.
            atom = _url_atom(glyphs, index)
            if ch == " ":
                width = measurer.advance_pt(glyph, set_size)
                descriptor = _justify.Glyph(
                    ch, _sp(width), _justify.URL_SPACE,
                    glue=measurer.glue(set_size, glyph) or note_glue,
                    penalty=atom.space_penalty)
            else:
                translated = (measurer.shape(glyphs, index, set_size, shaped)
                              if measurer.shape is not None else None)
                ligature = None
                if translated is not None:
                    width, _kern, paint, _join, ligature = translated
                    if paint is not None:
                        paints[index + 1] = paint
                else:
                    width = measurer.advance_pt(glyph, set_size)
                    if atom.joins and index + 1 < count:
                        width += measurer.kern_pt(glyph, glyphs[index + 1],
                                                  set_size)
                # Its italic correction where its formula sets one -- a
                # ligature make_ord formed ending at it, the ligature
                # character's (tex.web sec.753).
                if atom.italic and measurer.italic_pt is not None:
                    width += measurer.italic_pt(
                        glyph, set_size, ligature) or 0.0
                if atom.script_space:
                    width += to_bp(SCRIPT_SPACE_SP)
                # xurl's \Urlmuskip before it, \Url@space's penalty before
                # a formula a line end opens.
                descriptor = _justify.Glyph(
                    ch, _sp(width), _justify.MATH,
                    glue=(_justify.MathGlue(*_url_muskip_glue_sp(set_size))
                          if atom.glue else None),
                    penalty=atom.penalty, before=atom.before)
        elif ch == " " or ch == "\u00a0":
            width = measurer.advance_pt(glyph, set_size)
            descriptor = _justify.Glyph(
                ch, _sp(width),
                _justify.SPACE if ch == " " else _justify.NBSP,
                glue=measurer.glue(set_size, glyph) or note_glue)
        elif glyph.superscript_level or glyph.subscript_level:
            # A script: a formula's, or \\textsuperscript's box --
            # \\scriptspace after each box it closes.
            width = measurer.advance_pt(glyph, set_size)
            width += to_bp(script_spaces(glyphs, index) * SCRIPT_SPACE_SP)
            descriptor = _justify.Glyph(ch, _sp(width), _justify.MATH)
        elif ch == _justify.SOFT_HYPHEN:
            width = 0.0
            descriptor = _justify.Glyph(
                ch, 0, _justify.TEXT,
                hyphen_sp=_sp(measurer.hyphen_pt(set_size, glyph)))
        else:
            translated = (measurer.shape(glyphs, index, set_size, shaped)
                          if measurer.shape is not None else None)
            join = False
            ligature = None
            if translated is not None:
                width, kern, paint, join, ligature = translated
                if paint is not None:
                    paints[index + 1] = paint
            else:
                width = measurer.advance_pt(glyph, set_size)
                kern = 0.0
                if index + 1 < count and not _italic_corrected(glyphs,
                                                                index):
                    # An italic correction is an explicit kern: no font
                    # kern reaches across it.
                    kern = measurer.kern_pt(glyph, glyphs[index + 1],
                                            set_size)
            italic = None
            if measurer.italic_pt is not None and _italic_corrected(
                    glyphs, index):
                # A glyph a ligature took ends it: the correction is the
                # ligature character's, as \\/ after it adds.
                italic = measurer.italic_pt(glyph, set_size, ligature)
            face = _glyph_face(glyph.family, bool(glyph.bold),
                               glyph.shape, set_size)
            if translated is None:
                width += kern
            width += italic or 0.0
            descriptor = _justify.Glyph(
                ch, _sp(width), _justify.TEXT,
                font=(glyph.family, bool(glyph.bold), glyph.shape, set_size),
                hyphen_sp=_sp(measurer.hyphen_pt(set_size, glyph)),
                kern_sp=_sp(kern),
                italic_sp=None if italic is None else _sp(italic),
                hyphenate=face.hyphenate if face is not None else True,
                join=join)
        if has_math and index + 1 < count and glues[index + 1] is not None:
            # The glue before the next atom of the formula is set as glue of
            # its own; the piece's advance runs to that atom.
            width += glues[index + 1][0] / float(SP_PER_PT)
        descriptors.append(descriptor)
        if measured and (ch in LINE_BREAK_CHARS or ch == " "
                         or ch == "\u00a0" or ch == _justify.SOFT_HYPHEN):
            ascent, descent = 0.0, 0.0
        elif glyph.math:
            # A formula's character: its math cut's box, where the line's
            # boxes are measured and the measurer reads it; else the text
            # line's approximation.
            box = (measurer.math_box(glyph, set_size, op_upright)
                   if measured and measurer.math_box is not None else None)
            if box is None:
                ascent = set_size * 0.85 + lift
                descent = max(0.0, set_size * 0.15 - lift)
            else:
                ascent = box[0] + lift
                descent = max(0.0, box[1] - lift)
        else:
            ascent, descent = _char_box(
                measurer, ch, set_size,
                (glyph.family, bool(glyph.bold), glyph.shape), lift)
            if (glyph.url and measurer.url_script_depth is not None
                    and _url_atom(glyphs, index).script_space):
                descent = max(descent, measurer.url_script_depth(
                    glyph, set_size) - lift)
        shapes.append((glyph, set_size, lift, width, ascent, descent,
                       op_upright))
    hyphen_pt = measurer.hyphen_pt(size_pt) if measurer.hyphen_pt else 0.0
    layout = _justify.layout_paragraph(
        descriptors, column_sp, note_glue, measurer.hyphenator,
        _sp(hyphen_pt), fonts=measurer.fonts, skips=skips,
        **({} if params is None else {"params": params}))
    # The glyphs a break set anew: what each paints and its advance there.
    reshaped = layout.reshaped or {}
    lines = [([[], 0.0, 0.0] if measured
              else [[], size_pt * 0.85, size_pt * 0.15])
             for _line in range(layout.line_count)]
    for placement in layout.placements:
        index = placement.glyph_index
        x_pt = placement.x_sp / float(SP_PER_PT)
        line = lines[placement.line]
        if index == 0:
            if mark is not None:
                display, mark_size, mark_lift, mark_w = mark
                line[0].append(NotePiece(
                    None, x_pt + lead_sp / float(SP_PER_PT) - mark_w,
                    -mark_lift, mark_size, mark_w, mark=display,
                    lift_pt=mark_lift, owner=owner))
                # The mark's box: its digits, \\normalfont, raised.
                for digit in display:
                    mark_asc, mark_desc = _char_box(
                        measurer, digit, mark_size, (None, False, None),
                        mark_lift)
                    line[1] = max(line[1], mark_asc)
                    line[2] = max(line[2], mark_desc)
            continue
        glyph, set_size, lift, width, ascent, descent, op_upright = \
            shapes[index]
        if index in boxes:
            # A citation: each of its characters a piece, where the layout
            # set its list (on every line it is broken across).
            cite_box = boxes[index]
            where = {part: (number, x_sp) for part, number, x_sp
                     in (layout.citations or {}).get(index, ())}
            for char_index, (item_index, offset) in enumerate(
                    cite_box.char_items):
                at = where.get(item_index)
                if at is None:
                    continue
                number, x_sp = at
                char = cite_box.chars[char_index]
                piece_line = lines[number]
                advance_sp = cite_box.char_advance_sp(char_index)
                # A character a break set anew (its word broken at the
                # line's end): what it paints there and its advance.
                again = reshaped.get((index, item_index))
                cite_paint = None
                if again is not None:
                    cite_paint, advance_sp = again
                    if cite_paint == char.char:
                        cite_paint = None
                piece_line[0].append(NotePiece(
                    glyph, (x_sp + offset) / float(SP_PER_PT),
                    -char.lift_pt, set_size,
                    advance_sp / float(SP_PER_PT),
                    lift_pt=char.lift_pt, owner=owner,
                    cite_char=char_index, paint=cite_paint))
                if measured:
                    # The character's box, in its own face and size.
                    char_asc, char_desc = (0.0, 0.0) if not char.char.strip() \
                        else _char_box(measurer, char.char, char.size_pt,
                                       char.face, char.lift_pt)
                else:
                    char_asc, char_desc = ascent, descent
                piece_line[1] = max(piece_line[1], char_asc)
                piece_line[2] = max(piece_line[2], char_desc)
            continue
        if glyph.char in LINE_BREAK_CHARS or glyph.char == _justify.SOFT_HYPHEN:
            continue
        paint = paints.get(index)
        again = reshaped.get((index, None))
        if again is not None:
            paint, width_sp = again
            width = width_sp / float(SP_PER_PT)
            if paint == glyph.char:
                paint = None
        line[0].append(NotePiece(glyph, x_pt, -lift, set_size, width,
                                 upright=op_upright, lift_pt=lift,
                                 owner=owner, paint=paint))
        line[1] = max(line[1], ascent)
        line[2] = max(line[2], descent)
    for hyphen in layout.hyphens:
        x_pt = hyphen.x_sp / float(SP_PER_PT)
        # The hyphen is set in the face of the glyph it follows -- a
        # citation's word's, its character's face.
        word = shapes[hyphen.glyph_index][0] if hyphen.glyph_index else None
        word_size = (shapes[hyphen.glyph_index][1] if hyphen.glyph_index
                     else size_pt)
        face = None
        if hyphen.font is not None:
            family, bold, shape, word_size = hyphen.font
            face = (family, bold, shape)
        lines[hyphen.line][0].append(NotePiece(
            word, x_pt, 0.0, word_size,
            measurer.hyphen_pt(word_size, word, face=face),
            hyphen=True, owner=owner, face=face))
        if measured:
            # The hyphen's box, in its word's face.
            hyphen_face = face if face is not None else (
                (word.family, bool(word.bold), getattr(word, "shape", None))
                if word is not None else (None, False, None))
            hyphen_asc, hyphen_desc = _char_box(measurer, "-", word_size,
                                                hyphen_face)
            line = lines[hyphen.line]
            line[1] = max(line[1], hyphen_asc)
            line[2] = max(line[2], hyphen_desc)
    if discs is not None:
        ended = [False] * layout.line_count
        for hyphen in layout.hyphens:
            ended[hyphen.line] = True
        # Each line's last glyph and the line the glyph after it is set on.
        last = {}
        line_of = {}
        for placement in layout.placements:
            line_of[placement.glyph_index] = placement.line
            if placement.glyph_index > last.get(placement.line, -1):
                last[placement.line] = placement.glyph_index
        for number, index in last.items():
            if (index and _justify.discretionary_after(descriptors[index])
                    and line_of.get(index + 1) == number + 1):
                ended[number] = True
        discs.extend(ended)
    return [tuple(line) for line in lines]


def set_note_lines(note, display, column_w_pt, measurer, typesetting,
                   penalties=None):
    """One note's lines, as ``\\@makefntext`` sets them -- broken
    ``\\sloppy``, as ``\\@footnotetext``'s ``\\@parboxrestore`` leaves
    them (:func:`sloppy_params`) -- ``[(pieces,
    ascent_pt, descent_pt)]`` in order, each piece's ``baseline_pt``
    relative to its line's baseline (0, or minus a script's raise); the first
    paragraph opened by the mark right-aligned in a 1.8 em box, every later
    one indented 1 em, each paragraph's leading and trailing spaces never set
    (the note opens with ``\\ignorespaces``, a space in vertical mode is
    ignored, the breaker deletes a paragraph's final glue). None when the note
    font's metrics are not available (no glue or quad). The lines are never
    changed afterwards: :func:`stack_notes` places copies.  The note is set
    at the document ``typesetting``'s footnote size (:func:`note_size_pt`).

    ``penalties``, when given, receives for each line the penalty of the
    break after it, as TeX's page builder splits the note's insertion
    there (\\vsplit): between two lines of a paragraph the one TeX's line
    breaker puts there (page_builder.line_penalty, with the note's
    \\interfootnotelinepenalty: Typesetting.footnote_line_penalties),
    between two paragraphs 0 (\\@parboxrestore's \\parskip glue), None
    where no break stands -- after the note's last line, or a penalty of
    page_builder.INF_PENALTY or more."""
    size_pt = note_size_pt(typesetting)
    quad = measurer.quad_sp(size_pt)
    if quad is None or measurer.glue(size_pt) is None:
        return None
    column_sp = int(round(column_w_pt * SP_PER_PT))
    mark_box = tex_em_multiple_sp(quad, MARK_BOX_EM)
    indent = tex_em_multiple_sp(quad, PARINDENT_EM)
    mark_glyph = _mark_glyph(display, size_pt)
    mark_size, mark_lift = measurer.script(mark_glyph, size_pt)
    # The mark's box (\@makefnmark): its number, each digit's advance with
    # the kern between digits, and the \scriptspace after the script.
    mark_w = 0.0
    for k, ch in enumerate(display):
        mark_w += measurer.advance_pt(_mark_glyph(ch, size_pt), mark_size)
        if k + 1 < len(display):
            mark_w += measurer.kern_pt(_mark_glyph(ch, size_pt),
                                       _mark_glyph(display[k + 1], size_pt),
                                       mark_size)
    mark_w += to_bp(SCRIPT_SPACE_SP)
    # \@footnotetext's \@parboxrestore: \sloppy, its 3em the note font's.
    sloppy = sloppy_params(quad)
    lines = []
    line_penalties = typesetting.footnote_line_penalties()
    for number, paragraph in enumerate(_paragraphs(note.glyphs)):
        start, end = _set_bounds(paragraph)
        discs = [] if penalties is not None else None
        # A paragraph aligned left, centred or right is set ragged, as
        # LaTeX's \\raggedright, \\centering and \\raggedleft set it --
        # each of which also sets \\parindent to zero, so a later
        # paragraph opens with no indent.
        skips = _paragraph_skips(paragraph[start:end])
        if number == 0:
            lead = mark_box
        elif skips is _justify.JUSTIFIED_SKIPS:
            lead = indent
        else:
            lead = 0
        made = _set_paragraph(
            paragraph[start:end], lead,
            (display, mark_size, mark_lift, mark_w) if number == 0 else None,
            column_sp, size_pt, measurer, params=sloppy, owner=note,
            discs=discs, skips=skips)
        if penalties is not None:
            if made and lines:
                # The glue between this paragraph and the one before.
                penalties[-1] = 0
            for k in range(len(made)):
                if k + 1 < len(made):
                    pen = _page_builder.line_penalty(
                        k + 1, len(made), discs[k], False, line_penalties)
                    penalties.append(pen if pen < _page_builder.INF_PENALTY
                                     else None)
                else:
                    penalties.append(None)
        lines.extend(made)
    return lines


def stack_notes(entries, column_w_pt, line_height_factor, typesetting):
    """The :class:`FootnoteArea` of ``entries`` -- ``(lines, start, stop)``:
    the lines ``start:stop`` of one note's :func:`set_note_lines`, in the
    order they are set on the page. The first line set of each entry is at
    least ``\\footnotesep`` tall (a note's own start: its
    ``\\rule\\z@\\footnotesep``; a continued note's: ``\\splittopskip``,
    which LaTeX sets to ``\\footnotesep``); a note's true last line is at
    least a strut deep (``\\@finalstrut``); consecutive lines of an entry
    are one ``\\baselineskip`` apart, or ``\\lineskip`` between them when
    that would not clear, and an entry follows the one before it with no
    glue between them (the page builder joins the insertions' lists as
    they stand: tex.web sec.1020). None when no line is set.  The note
    size, its ``\\baselineskip``, ``\\footnotesep`` and
    ``\\skip\\footins`` are the document ``typesetting``'s."""
    size_pt = note_size_pt(typesetting)
    baselineskip = typesetting.size_leading_pt(size_pt,
                                               float(line_height_factor))
    strut_depth = STRUT_DEPTH_FRACTION * baselineskip
    footnotesep = typesetting.footnote_sep_pt
    lineskip = to_bp(LINESKIP_SP)
    lineskiplimit = to_bp(LINESKIPLIMIT_SP)
    rows = []
    joined = set()
    for lines, start, stop in entries:
        for index in range(start, stop):
            pieces, ascent, descent = lines[index]
            if index == start:
                ascent = max(ascent, footnotesep)
                if rows:
                    joined.add(len(rows))
            if index == len(lines) - 1:
                descent = max(descent, strut_depth)
            rows.append((pieces, ascent, descent))
    if not rows:
        return None
    pieces, _first, baseline, previous_depth = _stack_lines(
        rows, baselineskip, lineskip, lineskiplimit, joined)
    skip = typesetting.footins_skip_pt
    rule = (0.0, -to_bp(RULE_KERN_ABOVE_SP),
            RULE_WIDTH_FRACTION * column_w_pt, to_bp(RULE_THICKNESS_SP))
    # \\splitmaxdepth is \\dp\\strutbox (\\@footnotetext).
    return FootnoteArea(skip + baseline + previous_depth, skip, rule, pieces,
                        skip + baseline + max(0.0,
                                              previous_depth - strut_depth))


def _stack_lines(rows, baselineskip, lineskip, lineskiplimit,
                 joined=frozenset()):
    """``rows`` -- ``(pieces, ascent_pt, descent_pt)`` -- stacked as TeX's
    interline glue stacks lines: the first baseline its ascent below the top,
    each next one ``baselineskip`` below the last, or ``lineskip`` between
    them when that would not clear (``lineskiplimit``) -- except a row whose
    index is in ``joined``, which follows the row before it with no glue
    between them (its baseline the last one's depth and its own ascent
    below the last). Returns ``(pieces, first_baseline_pt,
    last_baseline_pt, last_depth_pt)``, each piece's ``baseline_pt`` from
    the top."""
    pieces = []
    first = baseline = None
    previous_depth = 0.0
    for number, (line_pieces, ascent, descent) in enumerate(rows):
        if baseline is None:
            first = baseline = ascent
        elif number in joined:
            baseline += previous_depth + ascent
        else:
            gap = baselineskip - previous_depth - ascent
            baseline += (baselineskip if gap >= lineskiplimit
                         else previous_depth + lineskip + ascent)
        for piece in line_pieces:
            pieces.append(NotePiece(
                piece.glyph, piece.x_pt, piece.baseline_pt + baseline,
                piece.size_pt, piece.width_pt, mark=piece.mark,
                hyphen=piece.hyphen, upright=piece.upright,
                lift_pt=piece.lift_pt, owner=piece.owner,
                cite_char=piece.cite_char, face=piece.face,
                paint=piece.paint))
        previous_depth = descent
    return pieces, first, baseline, previous_depth


class MarginNoteBox:
    """A margin note, set: the ``\\vtop`` ``\\@savemarbox`` builds.
    ``pieces`` (:class:`NotePiece`) have ``baseline_pt`` from the note's
    first baseline -- its reference point -- and ``x_pt`` from its left
    edge; ``height_pt`` is its first line's height above that baseline,
    ``depth_pt`` everything below it, ``width_pt`` its
    ``\\marginparwidth``."""

    __slots__ = ("pieces", "height_pt", "depth_pt", "width_pt")

    def __init__(self, pieces, height_pt, depth_pt, width_pt):
        self.pieces = pieces
        self.height_pt = height_pt
        self.depth_pt = depth_pt
        self.width_pt = width_pt


def set_margin_note(glyphs, width_pt, measurer, line_height_factor,
                    typesetting):
    """The :class:`MarginNoteBox` of a margin note's text ``glyphs`` in a
    ``\\vtop`` ``width_pt`` wide, as ``\\@savemarbox`` sets it: each
    paragraph opened by a zero ``\\parindent``, its lines broken with
    ``\\sloppy``'s parameters at the ``\\normalsize`` of
    :func:`margin_note_size_pt` and stacked by the page's interline rule,
    with nothing added above or below (no ``\\footnotesep``, no strut).
    None when the note font's metrics are not available (no glue or quad);
    an empty note is an empty box.  The size and its ``\\baselineskip`` are
    the document ``typesetting``'s."""
    size_pt = margin_note_size_pt(typesetting)
    quad = measurer.quad_sp(size_pt)
    if quad is None or measurer.glue(size_pt) is None:
        return None
    column_sp = int(round(width_pt * SP_PER_PT))
    params = sloppy_params(quad)
    rows = []
    for paragraph in _paragraphs(glyphs):
        start, end = _set_bounds(paragraph)
        if start == end:
            continue
        rows.extend(_set_paragraph(paragraph[start:end], 0, None, column_sp,
                                   size_pt, measurer, params=params,
                                   skips=_paragraph_skips(
                                       paragraph[start:end])))
    if not rows:
        return MarginNoteBox([], 0.0, 0.0, width_pt)
    pieces, first, last, depth = _stack_lines(
        rows, typesetting.size_leading_pt(size_pt, float(line_height_factor)),
        to_bp(LINESKIP_SP), to_bp(LINESKIPLIMIT_SP))
    for piece in pieces:
        piece.baseline_pt -= first
    return MarginNoteBox(pieces, first, last - first + depth, width_pt)


def _mark_glyph(display, size_pt):
    """The mark's text as a note-size (``size_pt``) prose superscript (the
    \\normalfont number of \\@makefnmark): what the measurer sizes and
    raises."""
    from .model_atoms import Glyph
    return Glyph((display or "0")[0], scale_idx=FOOTNOTE_SCALE_IDX,
                 superscript_level=1, size_pt_override=size_pt)


__all__ = ("FOOTNOTE_SCALE_IDX", "script_spaces",
           "NoteMeasurer",
           "NotePiece", "FootnoteArea",
           "MarginNoteBox", "set_note_lines", "stack_notes", "note_size_pt",
           "tex_em_multiple_sp", "set_margin_note", "marginpar_width_sp",
           "paper_width_sp", "margin_note_size_pt", "sloppy_params")
