# -*- coding: utf-8 -*-
r"""monolith_core.justify -- the paragraph justification engine.

Composes the proven pieces into the layout TeX produces: it turns a
paragraph's glyph run into the horizontal list TeX builds for it (glyph
boxes, interword glue, discretionaries, kerns, penalties, a formula's glue),
breaks it with ``line_break`` (TeX's optimum-fit breaker) and sets each
line's glue as ``hpack`` and ``hlist_out`` set it -- returning every glyph's
x, in scaled points.

WHAT IT REPRODUCES
------------------
- The horizontal list.  A text glyph is a box (its kern to the next glyph
  folded into its advance by the caller); an italic correction (``\/``) the
  caller placed after it is an explicit kern.  An interword space is the
  glue of ITS font (``tex_glue.interword_glue``) under the running space
  factor; a no-break space (``~``) is ``\nobreak`` and its font's normal
  glue, a URL's space (url.sty's ``\Url@space``) its penalty and that glue
  inside the URL's formula.  After a glyph that is its font's hyphen
  character -- "-", and the en and em dashes LaTeX writes as its ligatures
  -- comes TeX's empty discretionary (a break at ``\exhyphenpenalty``); a
  soft hyphen (``\-``) is a discretionary whose pre-break is the hyphen.  A
  formula's atoms are boxes with the glue TeX puts between them (no
  breakpoint) and the break penalty after a binary operator or relation --
  a URL url.sty sets is such a formula, its characters' boxes and
  penalties its own (url_breaks); the space factor after a formula is
  1000.  A footnote's mark is ``\nobreak`` and its box.  A line
  break ``\\`` is ``\unskip\nobreak\hfil\break`` (the spaces after it
  skipped); ``\linebreak`` is ``\unskip\penalty-10000`` with the removed
  space put back.  The paragraph's trailing spaces are dropped, and it ends
  ``\penalty10000\parfillskip`` (0pt plus 1fil) and the final break.  A
  citation is the list its command builds (citation_layout's breaker list),
  in the paragraph's list in its place: each character outside a box a
  text glyph of its own (in its own font, hyphenated as TeX hyphenates a
  word), each box, glue, kern and penalty itself -- so a line breaks inside
  it where TeX breaks one, its glue set with the line's.  An indented
  paragraph opens with its ``\parindent`` box.  A list item's
  first paragraph opens with its label (``\box\@labels``): the label's
  glyphs at their natural widths and ``\hskip\labelsep`` after them, a box
  no line breaks inside, set where the paragraph's opening box places it.
- Hyphenation (tex.web sec.894-899), tried only in the passes that hyphenate
  and only for a word after glue: past the non-letters that open it, the
  letters of ONE font (at most 63), followed by nothing but characters up to
  glue, a penalty or an explicit kern -- a word whose font has no hyphen
  character, or that is followed by a box, a formula or a discretionary, is
  not hyphenated.  The hyphen it breaks at is the word's font's.
- The break: ``line_break.break_paragraph``.
- The glue set: ``hlist_out``'s (sec.625): a line's glues of the order its
  ratio sets take the ROUNDED cumulative stretch (or shrink) so far minus
  the rounding before -- so the line fills its width to the scaled point
  -- and every other glue its natural width.

Monolith's one departure from TeX's list: a run no breakpoint can bring
within the column (a word wider than the column) may break between any two
of its characters, so no line runs off the page -- under a shape (TeX's
\parshape: a paragraph wrapped around a float), at those breaks only a
line narrower than the run may end.

CONSTITUTIONAL ROLE
-------------------
- DECOUPLING: pure ``monolith_core``, Qt-free.  Glyph advances, fonts, the
  fonts' interword glue and hyphen widths are passed IN as scaled points and
  opaque keys (the FlowEngine measures them through its own metric seam);
  this module never imports the metrics layer, the FlowEngine, the
  exporter, or Qt.  It composes ``tex_glue``, ``hyphenation`` (through the
  caller's hyphenator) and ``line_break`` rather than reimplementing them.
- NO PROTECTED SURFACE: defines none of the nine protected classes and does
  not touch ``PlacedGlyph`` / ``FlowResult``; it returns plain placements
  the caller turns into glyphs.
- NO DUPLICATE LOGIC: the glue model, hyphenation and breaker live in their
  own modules; this module only assembles and sets them.
"""

import math
from collections import namedtuple

from monolith_core.tex_glue import interword_glue, next_space_factor
from monolith_core import line_break as LB
from monolith_core import lig_kern as _lig_kern
from monolith_core.resumable import ITEM_STRIDE, LINE_STRIDE, drive


# --- glyph descriptors the caller hands in ---------------------------------
#
# ``kind`` classifies each glyph for list building; ``advance_sp`` is its width
# in scaled points (its kern to the next glyph, and an italic correction after
# it, folded in by the caller).
TEXT = "text"
SPACE = "space"
MATH = "math"
# A footnote's mark, as LaTeX's \\@footnotemark sets it: \\nobreak, the
# mark's box, then the space factor from before the mark put back
# (\\spacefactor\\@x@sf) -- so "word.\\footnote{...} Next" keeps its
# sentence-end space.
MARK = "mark"
# A margin note (\\marginpar): its note set beside the line, a node of no
# width in it that stays at the head of the line a break puts it on --
# set as a mark is (MARK) -- between LaTeX's \\@bsphack and \\@esphack
# (see NOTHING: the spaces after it ignored where glue stood before it).
MARGIN = "margin"
# A glyph that sets nothing in its line: a \\nocite, which only writes its
# keys to the .aux, between LaTeX's \\@bsphack and \\@esphack -- no item,
# the space factor kept (\\spacefactor\\@savsf); and \\@esphack's
# \\ignorespaces after it where glue stood last in the list before it
# (\\@savsk, the \\lastskip \\@bsphack saved, above 0pt): every space
# after it, up to the next glyph that is no space, is no item either
# (esphack_ignored).  So ``ab \\nocite{k} cd`` sets the one space of
# ``ab cd``.
NOTHING = "nothing"
# A no-break space (~, \\nobreakspace): \\nobreak and its font's normal
# interword glue, the space factor untouched.
NBSP = "nbsp"
# A URL's space (url.sty's \\Url@space under its ``obeyspaces`` option,
# ``\\penalty\\Url@sppen\\ ``: url_breaks): the ``penalty`` it states -- a
# place a line may break when it is below 10000 -- then its font's normal
# interword glue (``glue``), inside the URL's formula: no \\unskip removes
# the glue, no word after it is hyphenated, and \\@bsphack finds no glue
# last (justify.esphack_ignored: the formula's math-off stands last).
URL_SPACE = "url_space"
# \\\\: the line ends here and its glue stays natural -- LaTeX's
# \\@gnewline (\\nobreak\\hfil\\break); in a paragraph set ragged or
# centred, \\@centercr (\\unskip\\par: the line ends as the paragraph's
# last line does, with its \\parfillskip -- and, with nothing after it but
# spaces, ends the paragraph itself, adding no line).
BREAK = "break"
# \\newline: \\@gnewline wherever it stands (\\centering and its kin let
# \\\\, not \\newline, be \\@centercr).
NEWLINE = "newline"
# \\linebreak: the line ends here and is set with the paragraph's glue.
LINEBREAK = "linebreak"
# A glyph of a list item's label, which opens the item's first paragraph:
# LaTeX's \\box\\@labels -- the label a box, set at its natural width (its
# spaces too), never broken, hyphenated or stretched -- then \\hskip
# \\labelsep; where the label stands against the text is the paragraph's
# opening box (``indent_sp``, which may be negative: the label hangs to the
# left of the text).
LABEL = "label"
# A citation: the list its command builds (``parts``: citation_layout's
# breaker list, ``CitationBox.items``; None while it is unresolved -- one
# rigid box of its advance), set in the paragraph's list in its place: its
# characters text glyphs, its boxes, glue, kerns and penalties themselves
# (GLUE, PENALTY, KERN, BOX below).
CITE = "cite"
# The parts of a citation's list once in the paragraph's (never handed in):
# a glue of its own widths (``glue``: a MathGlue -- natural, stretch,
# shrink), a penalty (``penalty``), an explicit kern and a rigid box (each
# ``advance_sp`` wide).
GLUE = "glue"
PENALTY = "penalty"
KERN = "kern"
BOX = "box"

# The soft hyphen (\\-): a discretionary whose pre-break is its font's hyphen.
SOFT_HYPHEN = "­"
# The characters TeX puts an empty discretionary after in a font whose hyphen
# character is "-" (lmodern's text fonts): the hyphen itself, and the en and
# em dashes, its "--" and "---" ligatures.
EXPLICIT_HYPHENS = frozenset(("-", "‐", "–", "—"))
# TeX's limit on the letters of one hyphenated word (sec.897, ``hn=63``).
MAX_WORD_LETTERS = 63

# ``Glyph`` fields past the first three are optional, so a caller that knows
# only a glyph's advance and kind describes it as before:
# - ``glue``: SPACE / NBSP / URL_SPACE -- the interword ``FontGlue`` of the
#   space's font
#   (None: the paragraph's); MATH -- the ``MathGlue`` TeX puts before this
#   atom in its formula (None: none).
# - ``font``: TEXT -- the glyph's font, any hashable key (None: the
#   paragraph's): a hyphenated word is the letters of one font.
# - ``hyphen_sp``: TEXT -- the width of the hyphen of the glyph's font (None:
#   the paragraph's ``hyphen_width_sp``).
# - ``kern_sp``: TEXT -- the kern to the next glyph folded into the advance,
#   which a hyphenation break between the two takes out of the line.
# - ``italic_sp``: TEXT -- the italic correction (``\/``) folded at the end
#   of the advance: an explicit kern, even of 0 (it still ends a word for the
#   hyphenation and makes the glue after it no breakpoint), or None for
#   none.
# - ``penalty``: MATH -- the break penalty after this atom (a binary operator
#   or relation in a formula's outer level, a URL's character's:
#   url_breaks), or None; URL_SPACE -- the penalty before its glue.
# - ``hyphenate``: TEXT -- whether the glyph's font has a hyphen character
#   (False for the typewriter fonts, ``\hyphenchar`` -1): neither hyphenation
#   nor the discretionary after a hyphen.
# - ``parts``: CITE -- the citation's list (see CITE).
# - ``glue``: GLUE -- the glue's ``MathGlue`` widths; ``penalty``: PENALTY --
#   its value.
# - ``join``: TEXT -- whether TeX's main loop goes on from this character to
#   the next (one font, nothing between them, no break the export writes:
#   lig_kern.run_breaks), so the two may ligate and kern; the advances then
#   are the main loop's translation's (lig_kern.component_advances).
# - ``before``: MATH -- the penalty before this atom's box (a URL's formula
#   opening on a line end of its source: url_breaks), or None for none.
Glyph = namedtuple("Glyph", ("char", "advance_sp", "kind", "glue", "font",
                             "hyphen_sp", "kern_sp", "italic_sp", "penalty",
                             "hyphenate", "parts", "join", "before"),
                   defaults=(None, None, None, 0, None, None, True, None,
                             False, None))

# The glue TeX sets between two atoms of a formula, in scaled points.
MathGlue = namedtuple("MathGlue", ("natural", "stretch", "shrink"))

# Where a glyph lands: its index in the input run, the line it is on (0-based),
# and its x in scaled points from the column's left edge.
Placement = namedtuple("Placement", ("glyph_index", "line", "x_sp"))

# A hyphen glyph the break inserted at a line end: the line, its x (sp), and
# the index of the glyph it follows (whose font it is set in) -- for a word
# of a citation, the citation's, ``font`` then the font of the character it
# follows (a citation's character's ``(family, bold, shape, size_pt)``).
HyphenMark = namedtuple("HyphenMark", ("line", "x_sp", "glyph_index",
                                       "font"),
                        defaults=(None, None))

# The natural interword space parameters of the current font, in scaled points
# (Slice-1 fontdimens 2/3/4/7).  ``extra`` may be 0 when the font lacks fd7.
# ``quad``: the font's em (fontdimen 6), sp, or None when the provider does
# not read it.
FontGlue = namedtuple("FontGlue", ("space", "stretch", "shrink", "extra",
                                   "quad"),
                      defaults=(None,))

# ``extents``: {glyph index: width_sp} -- the width each CITE glyph is set
# at on the line it begins on (from its first item to its last on that
# line, its glue as the line sets it); ``citations``: {glyph index: ((part,
# line, x_sp), ...)} -- where each box and character of a CITE glyph's list
# (its ``parts`` index) stands; ``ends``: {glyph index: ((line, x_sp),
# ...)} -- where a CITE glyph's list ends on each line it is set on, in
# line order (after its last item there; a glue or penalty discarded at a
# break sets nothing) -- the last where what follows it continues.
# ``reshaped``: {(glyph index, part): (paint, width_sp)} -- the glyphs a
# break re-translated (lig_kern): the characters before a break inside a
# word, and its hyphen's discretionary's post-break text after it, set as
# TeX sets the broken word's two pieces -- what each paints (a ligature's
# text on its first character, nothing on the rest) and its advance;
# ``part`` a citation's part (``citations``), None for a glyph not
# expanded.  ``line_numbers``: for a paragraph broken under a shape, the
# number (from 1) of each line in it, in order -- the shape's line a
# placement's ``line`` is set on; None for a paragraph of one width.
ParagraphLayout = namedtuple("ParagraphLayout",
                             ("placements", "hyphens", "line_count",
                              "extents", "citations", "ends", "reshaped",
                              "line_numbers"),
                             defaults=(None, None, None, None, None))

# A break inside a word whose characters TeX translates (a font with a
# lig/kern program): a hyphen's discretionary (sec.913-918) or a
# break-anywhere in a word wider than the column.  ``first`` .. ``last``:
# the descriptor positions the line ending at the break sets anew (the
# pre-break text's letters; none when ``first`` is past ``last``: a hyphen
# between two units no kern joins); ``pre``: ``((position, offset_sp,
# paint, width_sp), ...)`` -- each one's x from the first's, what it paints
# and its advance; ``hyphen``: the hyphen's x from the first's (with no
# letter set anew, the hyphen stands where the line's material ends), or
# None for no hyphen (a break-anywhere); ``post``: the same for the
# positions the next line opens with (the post-break text), x from the
# first's; ``post_width``: the post-break text's width.
_Split = namedtuple("_Split", ("first", "last", "pre", "hyphen", "post",
                               "post_width"))

# \\parfillskip: 0pt plus 1fil.
_PARFILLSKIP = LB.Glue(0, 0, 0, 65536)
# LaTeX's \\@flushglue: 0pt plus 1fil.
_FLUSH_GLUE = LB.Glue(0, 0, 0, 65536)
_NO_SKIP = LB.Glue(0, 0, 0, 0)

# A paragraph's \\leftskip, \\rightskip and \\parfillskip (line_break.Glue):
# every line holds the first two at its ends, its last line the third before
# the paragraph's end.
Skips = namedtuple("Skips", ("leftskip", "rightskip", "parfillskip"))
# A justified paragraph's: none at the lines' ends, \\parfillskip 0pt plus
# 1fil.
JUSTIFIED_SKIPS = Skips(_NO_SKIP, _NO_SKIP, _PARFILLSKIP)
# LaTeX's \\raggedright (\\rightskip \\@flushglue), \\centering (both skips
# \\@flushglue, \\parfillskip 0pt) and \\raggedleft (\\leftskip
# \\@flushglue, \\parfillskip 0pt), by the alignment each sets.
RAGGED_SKIPS = {
    "left": Skips(_NO_SKIP, _FLUSH_GLUE, _PARFILLSKIP),
    "center": Skips(_FLUSH_GLUE, _FLUSH_GLUE, _NO_SKIP),
    "right": Skips(_FLUSH_GLUE, _NO_SKIP, _NO_SKIP),
}
# \\hfil.
_HFIL = LB.Glue(0, 0, 0, 65536)


def _tex_round(x):
    """Pascal's ``round``, as TeX rounds a glue's set width: half away from
    zero."""
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


def set_glue_width(natural, stretch, shrink, ratio):
    """The set width of one glue at adjustment ratio ``ratio`` -- TeX's
    ``glue_set`` per glue.  Stretching (``ratio > 0``) adds ``ratio * stretch``;
    shrinking (``ratio < 0``) adds ``ratio * shrink`` but never shrinks past the
    full shrinkability (``ratio`` clamped at -1, TeX's shrink limit).  The
    product is rounded to the nearest scaled point (half away from zero, as
    TeX rounds).

    Rounds this ONE glue's adjustment independently of any other glue on the
    same line -- correct in isolation, but see ``glue_width_sequence`` for why
    a whole line's glues must not each call this independently: their
    independently-rounded contributions are not guaranteed to sum to the
    line's exact target width."""
    if ratio > 0:
        return natural + _tex_round(ratio * stretch)
    if ratio < 0:
        r = ratio if ratio > -1.0 else -1.0
        return natural + _tex_round(r * shrink)
    return natural


def glue_width_sequence():
    """A line's glue widths as TeX's ``hlist_out`` sets them (tex.web
    sec.625): one call per glue in line order, ``next_width(natural,
    stretch, shrink, ratio)``.

    TeX keeps the running total of the stretch (or shrink) of the glues the
    line's ratio sets, multiplies that cumulative total by the ratio, rounds
    it (half away from zero), and gives each glue its natural width plus the
    difference from the previous rounding.  The widths telescope: the line's
    glue always sums to exactly the rounding of its true target, whichever
    glues absorb the rounding (P2-N-02: rounding each glue on its own left a
    line of three 1/3-sp glues 1 sp short, and of a hundred 0.5-sp glues
    50 sp short).  A glue the ratio does not set -- a finite glue on a line
    set by its fil glue -- is passed with ``stretch`` 0 and keeps its natural
    width.  Construct one sequence per line."""
    cumulative = 0
    rounded = 0

    def next_width(natural, stretch, shrink, ratio):
        nonlocal cumulative, rounded
        if ratio > 0:
            cumulative += stretch
            g = _tex_round(ratio * cumulative)
        elif ratio < 0:
            cumulative += shrink
            g = _tex_round((ratio if ratio > -1.0 else -1.0) * cumulative)
        else:
            return natural
        width = natural + g - rounded
        rounded = g
        return width

    return next_width


def align_x_offset(mode, line_width, column_width):
    """The horizontal offset to add to a visual line's LEFT edge to seat it under
    a paragraph alignment ``mode`` in a column of ``column_width``, given the
    line's own set width ``line_width`` (same units as the column).

    This is the single, pure home of the left / centre / right / justify
    placement arithmetic -- the same rule the page-flow alignment pass applies
    per line, factored out so a text block (and, later, the FlowEngine) can share
    ONE implementation rather than each re-deriving it:

    - ``left`` / ``justify`` -> 0.0 (flush left; a justified line is already set
      to the full column width, so its residual offset is zero and the last,
      ``\\parfillskip`` line is left flush).
    - ``center`` -> half the slack, ``(column_width - line_width) / 2``.
    - ``right`` -> the full slack, ``column_width - line_width``.

    The slack is clamped at zero, so a line at or over the column width never
    yields a negative offset (which would push it off the left edge).  Pure and
    Qt-free; a non-finite or unparseable input yields 0.0 (flush left), so a
    caller can never place a line off-column."""
    try:
        lw = float(line_width)
        cw = float(column_width)
    except (TypeError, ValueError):
        return 0.0
    if not (math.isfinite(lw) and math.isfinite(cw)):
        return 0.0
    slack = cw - lw
    if slack <= 0.0:
        return 0.0
    m = str(mode).strip().lower() if mode is not None else "left"
    if m == "center":
        return slack / 2.0
    if m == "right":
        return slack
    # left, justify, and any unknown mode: flush left.
    return 0.0


def _is_letter(ch):
    """Whether ``ch`` is a letter TeX hyphenates (a nonzero \\lccode)."""
    return bool(ch) and len(ch) == 1 and ch.isalpha()


def discretionary_follows(char, hyphenate):
    """Whether TeX puts an empty discretionary after the text character
    ``char`` of a font that has a hyphen character (``hyphenate``; a font
    whose \\hyphenchar is none has none): it is the font's hyphen
    character, or a dash ligature of it (sec.1039).  The one rule the
    justify list, a note's lines and the page builder's \\brokenpenalty
    read."""
    return bool(hyphenate) and char in EXPLICIT_HYPHENS


def discretionary_after(g):
    """Whether TeX puts an empty discretionary after the descriptor ``g``:
    a text glyph after which one follows (discretionary_follows)."""
    return g.kind == TEXT and discretionary_follows(g.char, g.hyphenate)


def _ends_scan(g):
    """Whether the text glyph ``g`` is followed in TeX's list by a node the
    hyphenation scan stops at: a discretionary (an explicit hyphen's, a soft
    hyphen) -- not by an explicit kern, which the caller tests."""
    return discretionary_after(g) or g.char == SOFT_HYPHEN


# A word TeX tries to hyphenate (sec.894-899): ``letters`` -- its letters'
# positions, in order; ``points`` -- the positions after which the patterns
# allow a hyphen; ``before`` -- the position of the character standing right
# before its first letter in TeX's list (TeX's |ha|: a character of the
# word's font no kern separates from it), or None; ``other_before`` --
# whether that node is a character of another font (TeX's found2); ``after``
# -- the position of the character of the word's font after its last letter
# (|hyf_bchar|), or None.
_Word = namedtuple("_Word", ("letters", "points", "before", "other_before",
                             "after"))


def _hyphenatable_word(glyphs, j, stop, hyphenator, left_min, right_min):
    """The hyphenation TeX tries for the word after a glue, its scan starting
    at glyph ``j`` (sec.896-899; ``stop`` is one past the paragraph's last
    glyph): a ``_Word`` (``points`` empty when the word is not
    hyphenated), or None when the scan finds no word."""
    k = j
    # Past the non-letters that open the word, any font; a box, a formula,
    # a penalty, glue, a discretionary or an explicit kern ends the scan.
    while k < stop and glyphs[k].kind == TEXT and not _is_letter(
            glyphs[k].char):
        if _ends_scan(glyphs[k]) or glyphs[k].italic_sp is not None:
            return None
        k += 1
    if k >= stop or glyphs[k].kind != TEXT:
        return None
    first = glyphs[k]
    if not first.hyphenate:
        return None
    font = first.font
    # TeX's |ha|: the node right before the first letter -- a character of
    # the word's font no kern separates from it is the word's |hu[0]|; one
    # of another font a left boundary (sec.903).
    before = None
    other_before = False
    if k > j:
        prev = glyphs[k - 1]
        if prev.kind == TEXT and not prev.kern_sp and prev.italic_sp is None:
            if prev.font == font:
                before = k - 1
            else:
                other_before = True
    letters = []
    on_kern = False
    while (k < stop and glyphs[k].kind == TEXT and _is_letter(glyphs[k].char)
           and glyphs[k].font == font and len(letters) < MAX_WORD_LETTERS):
        letters.append(k)
        k += 1
        if glyphs[k - 1].italic_sp is not None:
            on_kern = True
            break
    # |hyf_bchar|: the character of the word's font after its last letter
    # (an explicit kern between them leaves none).
    after = None
    if (not on_kern and k < stop and glyphs[k].kind == TEXT
            and glyphs[k].font == font and glyphs[k].char != SOFT_HYPHEN):
        after = k
    if len(letters) < left_min + right_min:
        return _Word(letters, [], before, other_before, after)
    if not on_kern:
        # What follows the word: characters, up to glue, a penalty or an
        # explicit kern -- not a box, a formula or a discretionary.
        while k < stop and glyphs[k].kind == TEXT:
            if _ends_scan(glyphs[k]):
                return _Word(letters, [], before, other_before, after)
            if glyphs[k].italic_sp is not None:
                break
            k += 1
        else:
            if k < stop and glyphs[k].kind in (MATH, BOX):
                return _Word(letters, [], before, other_before, after)
    word = "".join(glyphs[i].char for i in letters)
    points = [letters[p] for p in hyphenator.hyphenate(
        word, left_min=left_min, right_min=right_min)
        if 0 <= p < len(letters) - 1]
    return _Word(letters, points, before, other_before, after)


def _width_of(font, units):
    """The width of a translation's ``units``: their characters' widths and
    the kerns after them."""
    return sum(font.width_sp(u.code) + u.kern_sp for u in units)


def _set_units(font, units, chars, positions):
    """``{descriptor position: (offset_sp, paint, width_sp)}`` for the
    ``units`` of a translation (lig_kern) whose input position ``p`` is the
    descriptor ``positions[p]`` and whose character there is ``chars[p]``:
    each position's x from the translation's start, what it paints and its
    advance."""
    lo = min(u.first for u in units)
    hi = max(u.last for u in units)
    count = hi - lo + 1
    adv = _lig_kern.component_advances(font, units, count, lo)
    paint = _lig_kern.component_paints(font, units, chars, count, lo)
    out = {}
    x = 0
    for p in range(lo, hi + 1):
        out[positions[p]] = (x, paint[p - lo], adv[p - lo])
        x += adv[p - lo]
    return out


def _word_splits(glyphs, word, font):
    """The discretionaries TeX keeps in the hyphenated ``word`` (a
    ``_Word``) of ``font`` (lig_kern.LigKernFont), reconstituted
    (lig_kern.hyphenated_word): ``{position of the letter the hyphen
    follows: _Split}``.  A discretionary whose hyphen a ligature joins to
    the letter before it is left out (no Latin Modern text font has one)."""
    letters = word.letters
    hn = len(letters)
    codes = [font.code_of(glyphs[i].char) for i in letters]
    if any(c is None for c in codes) or font.hyphen_char is None:
        return None
    # Input positions: 1..hn the letters, 0 the character before.
    positions = {p + 1: letters[p] for p in range(hn)}
    chars = {p + 1: glyphs[letters[p]].char for p in range(hn)}
    hu = [_lig_kern.NON_CHAR] + codes
    init = None
    if word.before is not None:
        code = font.code_of(glyphs[word.before].char)
        if code is not None:
            hu[0] = code
            positions[0] = word.before
            chars[0] = glyphs[word.before].char
            init = ([(code, 0)], False, False)
    elif word.other_before:
        init = ([], False, False)
    hyf = [0] * (hn + 2)
    for k in word.points:
        hyf[letters.index(k) + 1] = 1
    bchar = _lig_kern.NON_CHAR
    if word.after is not None:
        code = font.code_of(glyphs[word.after].char)
        if code is not None:
            bchar = code
    try:
        _major, discs = _lig_kern.hyphenated_word(
            font, hu, hn, hyf, bchar, font.hyphen_char, init=init)
    except _lig_kern.UnrepresentableTranslation:
        return None
    splits = {}
    for d in discs:
        hyphen_pos = d.after + 1
        letters_pre = [u for u in d.pre if u.last < hyphen_pos]
        hyphen_units = [u for u in d.pre if u.last >= hyphen_pos]
        if (len(hyphen_units) != 1 or hyphen_units[0].first != hyphen_pos):
            # The hyphen joined to a letter by a ligature.
            continue
        g = positions[d.after]
        if d.replace:
            first = positions[d.replace[0].first]
        else:
            first = g + 1
        pre = {}
        if letters_pre:
            pre_chars = dict(chars)
            pre = _set_units(font, letters_pre, pre_chars, positions)
        hyphen_off = (_width_of(font, letters_pre) if letters_pre else 0)
        post = {}
        if d.post:
            post = _set_units(font, d.post, chars, positions)
        splits[g] = _Split(
            first, g,
            tuple((pos,) + pre[pos] for pos in sorted(pre)),
            hyphen_off,
            tuple((pos,) + post[pos] for pos in sorted(post)),
            _width_of(font, d.post) if d.post else 0)
    return splits


def _chain(glyphs, k, stop):
    """``(start, end)`` (end exclusive) of the run of TEXT glyphs TeX's main
    loop translates in one that holds glyph ``k`` (``Glyph.join``)."""
    start = k
    while start > 0 and glyphs[start - 1].kind == TEXT and glyphs[
            start - 1].join:
        start -= 1
    end = k + 1
    while end < stop and glyphs[end - 1].join and glyphs[end].kind == TEXT:
        end += 1
    return start, end


def _anywhere_split(glyphs, k, stop, font):
    """The ``_Split`` of a break-anywhere between glyphs ``k`` and ``k + 1``
    of one run TeX's main loop translates (a word wider than the column):
    the run's characters before the break and after it each translated
    anew, no hyphen; None when they cannot be."""
    start, end = _chain(glyphs, k, stop)
    codes = [font.code_of(glyphs[i].char) for i in range(start, end)]
    if any(c is None for c in codes):
        return None
    chars = [glyphs[i].char for i in range(start, end)]
    try:
        pre_units = _lig_kern.translate(font, codes[:k + 1 - start])
        post_units = [u._replace(first=u.first + k + 1 - start,
                                 last=u.last + k + 1 - start)
                      for u in _lig_kern.translate(font,
                                                   codes[k + 1 - start:])]
    except _lig_kern.UnrepresentableTranslation:
        return None
    positions = {p: start + p for p in range(end - start)}
    pre = _set_units(font, pre_units, chars, positions)
    post = _set_units(font, post_units, chars, positions)
    return _Split(start, k,
                  tuple((pos,) + pre[pos] for pos in sorted(pre)),
                  None,
                  tuple((pos,) + post[pos] for pos in sorted(post)),
                  _width_of(font, post_units))


def _boundary_needs_retranslation(glyphs, k, stop, font):
    """Whether breaking after ``k`` can change the font translation.

    Most overwide runs (identifiers, repeated capitals, hashes) have neither
    a ligature nor a kern at most character boundaries.  Those boundaries can
    use a zero-width emergency penalty directly.  Calling
    :func:`_anywhere_split` there would repeatedly retranslate the entire word
    and turn an otherwise linear input build into quadratic work.  A boundary
    whose left character's lig/kern program names the right character retains
    the full pre/post retranslation path.
    """
    if k + 1 >= stop:
        return False
    left = font.code_of(glyphs[k].char)
    right = font.code_of(glyphs[k + 1].char)
    if left is None or right is None:
        return False
    return any(next_code == right
               for next_code, _op, _rem
               in font.program.first_steps(left))


def _build_items(glyphs, font_glue, hyphenator, hyphen_width_sp,
                 params, left_min, right_min, column_width_sp=0,
                 indent_sp=None, label_sep_sp=None,
                 parfillskip=_PARFILLSKIP, centercr=False, fonts=None):
    """_build_items_steps run to its end: ``(items, owner, hyphen_at)``
    (each item's source glyph and the splits aside)."""
    items, owner, hyphen_at, _source, _splits = drive(_build_items_steps(
        glyphs, font_glue, hyphenator, hyphen_width_sp, params, left_min,
        right_min, column_width_sp, indent_sp, label_sep_sp, parfillskip,
        centercr, fonts))
    return items, owner, hyphen_at


def _build_items_steps(glyphs, font_glue, hyphenator, hyphen_width_sp,
                       params, left_min, right_min, column_width_sp=0,
                       indent_sp=None, label_sep_sp=None,
                       parfillskip=_PARFILLSKIP, centercr=False, fonts=None):
    """Build TeX's horizontal list for ``glyphs`` (see the module docstring)
    and a parallel map from each item to the glyph it belongs to: a box's
    glyph, a discretionary's (the glyph it follows), None for glue and the
    paragraph's own nodes.  Also returns the hyphen each pre-break-hyphen
    discretionary sets when broken: item index -> (glyph index, kern taken
    out), for each item the glyph it was emitted for (None for the
    paragraph's own nodes), and each break inside a word TeX translates:
    item index -> ``_Split``.  ``centercr``: the paragraph is set ragged
    or centred, its \\\\ LaTeX's \\@centercr (BREAK; a \\newline,
    NEWLINE, stays \\@gnewline).  ``fonts(font)`` -- the
    lig_kern.LigKernFont of a TEXT glyph's ``font``, or None -- gives a
    hyphenated word of a font that has one its discretionaries as TeX
    reconstitutes them (sec.903-918), each a breakpoint whose pre-break
    width is its pre-break text's and whose post-break text opens the next
    line (``Penalty.post``), and so a break-anywhere inside a run its main
    loop translates.  A step generator (monolith_core.resumable): it
    pauses every ITEM_STRIDE glyphs."""
    items = []
    owner = []
    hyphen_at = {}
    splits = {}
    # The glyph each item was emitted for (``here``: the glyph being
    # handled), None for the paragraph's own nodes.
    source = []
    here = [None]

    def emit(item, glyph_index):
        items.append(item)
        owner.append(glyph_index)
        source.append(here[0])

    n = len(glyphs)
    # The paragraph's trailing spaces are not set (TeX's \\unskip at \\par).
    stop = n
    while stop > 0 and glyphs[stop - 1].kind == SPACE:
        stop -= 1
    hyphenating = hyphenator is not None
    hyphen_after = set()
    # The discretionaries of the hyphenated words of a font with a lig/kern
    # program: the position of the letter each hyphen follows -> _Split.
    word_splits = {}

    def glue_emitted(next_index):
        # TeX tries to hyphenate the word after every glue outside a formula.
        if not hyphenating:
            return
        word = _hyphenatable_word(glyphs, next_index, stop, hyphenator,
                                  left_min, right_min)
        if word is None or not word.points:
            return
        font = (fonts(glyphs[word.letters[0]].font) if fonts is not None
                else None)
        found = (_word_splits(glyphs, word, font) if font is not None
                 else None)
        if found is None:
            hyphen_after.update(word.points)
        else:
            word_splits.update(found)

    # Whether each emitted item is a space's glue \\unskip may remove.
    removable = []

    def emit_tracked(item, glyph_index, can_unskip=False):
        emit(item, glyph_index)
        removable.append(can_unskip)

    def unskip():
        # \\unskip before a line break: the spaces' glue just set (a run of
        # them in the canvas is one gap).  Returns the last one removed --
        # the glue \\linebreak puts back -- or None.
        latest = None
        while items and isinstance(items[-1], LB.Glue) and removable[-1]:
            glue = items.pop()
            owner.pop()
            source.pop()
            removable.pop()
            if latest is None:
                latest = glue
        return latest

    if indent_sp is not None:
        emit_tracked(LB.Box(int(indent_sp)), None)

    sf = 1000
    skipping_spaces = False
    i = 0
    paused_at = 0
    # The last position of the post-break text of the latest split: no
    # break-anywhere before it.
    blocked_until = -1
    while i < stop:
        if i - paused_at >= ITEM_STRIDE:
            paused_at = i
            yield
        g = glyphs[i]
        here[0] = i
        if g.kind == SPACE:
            if skipping_spaces:
                i += 1
                continue
            fg = g.glue if g.glue is not None else font_glue
            gl = interword_glue(fg.space, fg.stretch, fg.shrink, fg.extra, sf)
            emit_tracked(LB.Glue(gl.natural_sp, gl.stretch_sp, gl.shrink_sp),
                         None, True)
            # Glue leaves the space factor as it stands (TeX's main loop:
            # only a character, a box or a formula sets it): a second space
            # -- one an \@esphack keeps -- takes the same factor.
            glue_emitted(i + 1)
            i += 1
            continue
        skipping_spaces = False
        if g.kind == URL_SPACE:
            fg = g.glue if g.glue is not None else font_glue
            emit_tracked(LB.Penalty(int(g.penalty), 0, False), None)
            emit_tracked(LB.Glue(fg.space, fg.stretch, fg.shrink), None)
            i += 1
            continue
        if g.kind == NBSP:
            fg = g.glue if g.glue is not None else font_glue
            emit_tracked(LB.Penalty(LB.INF_PENALTY, 0, False), None)
            emit_tracked(LB.Glue(fg.space, fg.stretch, fg.shrink), None, True)
            glue_emitted(i + 1)
            i += 1
            continue
        if g.kind == BREAK or g.kind == NEWLINE:
            unskip()
            emit_tracked(LB.Box(0), i)
            ends_par = centercr and g.kind == BREAK
            rest = i + 1
            while rest < stop and glyphs[rest].kind == SPACE:
                rest += 1
            if not (ends_par and rest >= stop):
                # \\@gnewline's \\hfil; \\@centercr's \\par: the
                # paragraph's \\parfillskip, its line ending as the last
                # line does.  A \\@centercr with nothing after it but
                # spaces is the paragraph's own end (below): TeX's \\par
                # after it, in vertical mode, adds nothing.
                emit_tracked(LB.Penalty(LB.INF_PENALTY, 0, False), None)
                emit_tracked(parfillskip if ends_par else _HFIL, None)
                emit_tracked(LB.Penalty(LB.EJECT_PENALTY, 0, False), None)
            skipping_spaces = True
            i += 1
            continue
        if g.kind == LINEBREAK:
            removed = unskip()
            emit_tracked(LB.Box(0), i)
            emit_tracked(LB.Penalty(LB.EJECT_PENALTY, 0, False), None)
            if removed is not None:
                emit_tracked(removed, None, True)
                after = i + 1
                while after < stop and glyphs[after].kind == SPACE:
                    after += 1
                glue_emitted(after)
            skipping_spaces = True
            i += 1
            continue
        if g.kind == MATH:
            if g.before is not None:
                emit_tracked(LB.Penalty(int(g.before), 0, False), None)
            if g.glue is not None:
                if items and isinstance(items[-1], LB.Box):
                    # Glue between atoms is no breakpoint.
                    emit_tracked(LB.Penalty(LB.INF_PENALTY, 0, False), None)
                emit_tracked(LB.Glue(g.glue.natural, g.glue.stretch,
                                     g.glue.shrink), None)
            emit_tracked(LB.Box(g.advance_sp), i)
            if g.penalty is not None:
                emit_tracked(LB.Penalty(int(g.penalty), 0, False), None)
            sf = 1000                      # the space factor after a formula
            i += 1
            continue
        if g.kind == MARK or g.kind == MARGIN:
            emit_tracked(LB.Penalty(LB.INF_PENALTY, 0, False), None)
            emit_tracked(LB.Box(g.advance_sp), i)  # sf: restored, unchanged
            i += 1
            continue
        if g.kind == GLUE:
            # A citation's glue, of its own widths: a breakpoint after a box,
            # and TeX tries to hyphenate the word after it.
            emit_tracked(LB.Glue(int(g.glue.natural), int(g.glue.stretch),
                                 int(g.glue.shrink)), None)
            glue_emitted(i + 1)
            i += 1
            continue
        if g.kind == PENALTY:
            emit_tracked(LB.Penalty(int(g.penalty), 0, False), None)
            i += 1
            continue
        if g.kind == KERN:
            emit_tracked(LB.Kern(int(g.advance_sp)), None)
            i += 1
            continue
        if g.kind == BOX:
            emit_tracked(LB.Box(int(g.advance_sp)), i)
            sf = 1000                      # after a box
            i += 1
            continue
        if g.kind == LABEL:
            # The label's box, glyph by glyph at its natural width; after
            # its last glyph, \\hskip\\labelsep -- a kern here, since TeX
            # never breaks a paragraph's first line inside its label.
            emit_tracked(LB.Box(g.advance_sp), i)
            if label_sep_sp is not None and (
                    i + 1 >= stop or glyphs[i + 1].kind != LABEL):
                emit_tracked(LB.Kern(int(label_sep_sp)), None)
            sf = 1000                      # after a box
            i += 1
            continue
        # A run of TEXT glyphs: its boxes, discretionaries and kerns.
        j = i
        while j < stop and glyphs[j].kind == TEXT:
            j += 1
        # Emergency break-anywhere: a stretch of the run that no legal break
        # can shorten -- between two of its breakpoints (hyphenation points
        # and explicit hyphens), with the hyphen that ends it at a hyphen
        # point -- and that is wider than the column would be set as an
        # overfull line that runs off the page.  When, and ONLY when, such a
        # stretch exceeds the column, every boundary inside it becomes a
        # legal breakpoint (zero width, no hyphen glyph) so the paragraph
        # breaker can wrap it to honour the margin -- a breakpoint only for
        # a line narrower than the stretch (``overwide``: position -> the
        # stretch's width; ``column_width_sp`` a shape's narrowest line).
        overwide = {}
        if column_width_sp > 0:
            start = i
            seg_w = 0
            for k in range(i, j):
                seg_w += glyphs[k].advance_sp
                ends = (k in hyphen_after or discretionary_after(glyphs[k])
                        or glyphs[k].char == SOFT_HYPHEN or k + 1 == j)
                if not ends:
                    continue
                width = seg_w
                if k + 1 < j and (k in hyphen_after
                                  or glyphs[k].char == SOFT_HYPHEN):
                    hy = glyphs[k].hyphen_sp
                    width += (hyphen_width_sp if hy is None else hy)
                if width > column_width_sp:
                    overwide.update((pos, width) for pos in range(start, k))
                start = k + 1
                seg_w = 0
        for k in range(i, j):
            if k - paused_at >= ITEM_STRIDE:
                paused_at = k
                yield
            g = glyphs[k]
            here[0] = k
            if g.italic_sp is None:
                emit_tracked(LB.Box(g.advance_sp), k)
            else:
                emit_tracked(LB.Box(g.advance_sp - int(g.italic_sp)), k)
                emit_tracked(LB.Kern(int(g.italic_sp)), None)
            if g.char != SOFT_HYPHEN:
                sf = next_space_factor(sf, g.char or "")
            last = k + 1 == j
            hy = hyphen_width_sp if g.hyphen_sp is None else g.hyphen_sp
            split = word_splits.get(k)
            if g.char == SOFT_HYPHEN:
                emit_tracked(LB.Penalty(params.hyphen_penalty, hy, True), k)
                hyphen_at[len(items) - 1] = (k, 0)
            elif discretionary_after(g):
                emit_tracked(LB.Penalty(params.ex_hyphen_penalty,
                                        -int(g.kern_sp or 0), True), k)
            elif split is not None and not last:
                # A discretionary TeX reconstituted: the line ending here
                # sets its pre-break text (its letters set anew, and the
                # hyphen) in place of the boxes from its first letter, the
                # next opens with its post-break text in place of the
                # boxes it covers.
                pre_w = sum(e[3] for e in split.pre)
                nobreak_pre = sum(glyphs[pos].advance_sp
                                  for pos, _o, _p, _w in split.pre)
                hyphen_w = _hyphen_width(fonts(g.font), hy)
                post_nobreak = sum(glyphs[pos].advance_sp
                                   for pos, _o, _p, _w in split.post)
                emit_tracked(LB.Penalty(
                    params.hyphen_penalty,
                    pre_w - nobreak_pre + hyphen_w, True, True,
                    split.post_width - post_nobreak), k)
                hyphen_at[len(items) - 1] = (k, 0)
                splits[len(items) - 1] = split
                if split.post:
                    # TeX passes over the material a discretionary replaces
                    # (sec.869): no break inside its post-break text.
                    blocked_until = max(blocked_until, split.post[-1][0])
            elif k in hyphen_after and not last:
                kern = int(g.kern_sp or 0)
                emit_tracked(LB.Penalty(params.hyphen_penalty, hy - kern,
                                        True, True), k)
                hyphen_at[len(items) - 1] = (k, kern)
            elif k in overwide and not last and k >= blocked_until:
                anywhere = None
                if g.join and fonts is not None and g.font is not None:
                    font = fonts(g.font)
                    if (font is not None
                            and _boundary_needs_retranslation(
                                glyphs, k, stop, font)):
                        anywhere = _anywhere_split(glyphs, k, stop, font)
                if anywhere is None:
                    emit_tracked(LB.Penalty(0, 0, False, False, 0,
                                            overwide[k]), None)
                else:
                    pre_w = sum(e[3] for e in anywhere.pre)
                    nobreak_pre = sum(glyphs[pos].advance_sp
                                      for pos, _o, _p, _w in anywhere.pre)
                    post_nobreak = sum(glyphs[pos].advance_sp
                                       for pos, _o, _p, _w in anywhere.post)
                    emit_tracked(LB.Penalty(
                        0, pre_w - nobreak_pre, False, False,
                        anywhere.post_width - post_nobreak, overwide[k]),
                        None)
                    splits[len(items) - 1] = anywhere
                    # Unlike a hyphenation discretionary, an emergency
                    # break-anywhere candidate must not suppress the later
                    # character boundaries in the same overwide run.  Doing
                    # so leaves just the first boundary legal and forces the
                    # entire remainder onto one overfull line.  Each candidate
                    # carries its own pre/post retranslation; the chosen chain
                    # determines which of those candidates is materialised.
        i = j

    # Paragraph end: \\penalty10000, \\parfillskip (``parfillskip``), the
    # final break.
    here[0] = None
    emit_tracked(LB.Penalty(LB.INF_PENALTY, 0, False), None)
    emit_tracked(parfillskip, None)
    emit_tracked(LB.Penalty(LB.EJECT_PENALTY, 0, False), None)
    return items, owner, hyphen_at, source, splits


def _hyphen_width(font, hyphen_sp):
    """The width of the hyphen a discretionary of ``font`` sets: its
    hyphen character's (lig_kern.LigKernFont), else ``hyphen_sp``."""
    if font is None or font.hyphen_char is None:
        return hyphen_sp
    return font.width_sp(font.hyphen_char)


def esphack_ignored(kinds):
    """The positions of the spaces (SPACE) of a paragraph whose descriptors'
    kinds are ``kinds``, in order, that TeX's list holds no item for: those
    after a glyph that sets nothing in its line (NOTHING, MARGIN: LaTeX's
    \\@bsphack ... \\@esphack) up to the next glyph that is no space, when
    glue stood last before it -- a space, or a no-break space, past what
    sets nothing and the spaces ignored (\\@savsk > 0pt: \\ignorespaces)
    -- or nothing did: the paragraph has not begun, and TeX, still in
    vertical mode, sets no item for a space.  A frozenset."""
    ignored = []
    # Whether the paragraph holds an item yet, whether the last is glue,
    # and whether \\ignorespaces is in force.
    begun = False
    glue_last = False
    ignoring = False
    for i, kind in enumerate(kinds):
        if kind == SPACE:
            if ignoring:
                ignored.append(i)
                continue
            begun = True
            glue_last = True
            continue
        if kind == NOTHING or kind == MARGIN:
            ignoring = glue_last or not begun
            continue
        ignoring = False
        begun = True
        glue_last = kind == NBSP
    return frozenset(ignored)


def _expanded(glyphs, ignored=frozenset()):
    """``(descriptors, origin)``: ``glyphs`` with each CITE glyph's list in
    its place (see CITE) -- a character outside a box a TEXT glyph of its
    own font, each box, glue, kern and penalty a BOX, GLUE, KERN and
    PENALTY -- and what sets nothing left out: a NOTHING glyph and the
    spaces ``ignored`` (esphack_ignored), no item of TeX's list (a word
    around them one word); and, for each descriptor, ``(glyph index,
    part)``: the glyph it is, or is a part of (``part`` its index in the
    glyph's ``parts``, None for a glyph not expanded).  ``(glyphs, None)``
    when no glyph is a citation and none sets nothing."""
    if not ignored and not any(g.kind in (CITE, NOTHING) for g in glyphs):
        return glyphs, None
    out = []
    origin = []
    for i, g in enumerate(glyphs):
        if g.kind == NOTHING or i in ignored:
            continue
        if g.kind != CITE:
            out.append(g)
            origin.append((i, None))
            continue
        if g.parts is None:
            # Unresolved: what it shows, one rigid box.
            out.append(Glyph(g.char, g.advance_sp, BOX))
            origin.append((i, None))
            continue
        for k, part in enumerate(g.parts):
            kind = type(part).__name__
            if kind == "ItemChar":
                d = Glyph(part.char, part.advance_sp, TEXT, font=part.font,
                          hyphen_sp=part.hyphen_sp, kern_sp=part.kern_sp,
                          italic_sp=part.italic_sp,
                          hyphenate=part.hyphenate, join=part.join)
            elif kind == "ItemGlue":
                d = Glyph("", part.natural_sp, GLUE,
                          glue=MathGlue(part.natural_sp, part.stretch_sp,
                                        part.shrink_sp))
            elif kind == "ItemPenalty":
                d = Glyph("", 0, PENALTY, penalty=part.value)
            elif kind == "ItemKern":
                d = Glyph("", part.width_sp, KERN)
            else:
                d = Glyph("", part.width_sp, BOX)
            out.append(d)
            origin.append((i, k))
    return out, origin


def layout_paragraph(glyphs, column_width_sp, font_glue, hyphenator=None,
                     hyphen_width_sp=0, params=LB.DEFAULT_PARAMS,
                     left_hyphen_min=None, right_hyphen_min=None, *,
                     indent_sp=None, label_sep_sp=None,
                     skips=JUSTIFIED_SKIPS, fonts=None, shape=None,
                     em_sp=None):
    """Justify one paragraph: layout_paragraph_steps run to its end (see
    there)."""
    return drive(layout_paragraph_steps(
        glyphs, column_width_sp, font_glue, hyphenator, hyphen_width_sp,
        params, left_hyphen_min, right_hyphen_min, indent_sp=indent_sp,
        label_sep_sp=label_sep_sp, skips=skips, fonts=fonts, shape=shape,
        em_sp=em_sp))


def layout_paragraph_steps(glyphs, column_width_sp, font_glue,
                           hyphenator=None, hyphen_width_sp=0,
                           params=LB.DEFAULT_PARAMS, left_hyphen_min=None,
                           right_hyphen_min=None, *, indent_sp=None,
                           label_sep_sp=None, skips=JUSTIFIED_SKIPS,
                           fonts=None, shape=None, em_sp=None):
    """Justify one paragraph, as a step generator (monolith_core.resumable)
    pausing inside every stage; its value is the ``ParagraphLayout``.

    ``glyphs``: the paragraph's glyph run as ``Glyph`` descriptors (advances
    in scaled points, kerns folded in).  ``column_width_sp``: the line width
    in sp.  ``font_glue``: the interword ``FontGlue`` of a space that names
    none.  ``hyphenator``: a ``Hyphenator`` (or ``None`` to justify without
    hyphenation).  ``hyphen_width_sp``: the hyphen's width for a glyph that
    names none.  ``params``: the TeX line-break parameters.  ``indent_sp``:
    the ``\\parindent`` box an indented paragraph opens with, or None (a
    ``\\noindent`` paragraph: no box) -- for a list item's first
    paragraph, where its label begins against the text (LABEL descriptors
    open it); ``label_sep_sp``: the \\labelsep after such a label.
    ``skips``: the paragraph's \\leftskip, \\rightskip and \\parfillskip
    (``Skips``): JUSTIFIED_SKIPS, or a ragged or centred paragraph's
    (RAGGED_SKIPS) -- every line holds the two skips at its ends (the
    breaker's background) and is set from its \\leftskip's set width; a
    ragged or centred paragraph's \\\\ is LaTeX's \\@centercr (BREAK) and
    its \\finalhyphendemerits 0, as the declarations set them.
    ``fonts(font)``: the lig_kern.LigKernFont of a TEXT glyph's ``font``,
    or None (no font: a word is hyphenated at its patterns' points, the
    kern after the letter taken out) -- a word of a font that has one is
    hyphenated where TeX's reconstitution keeps a discretionary, and a line
    ending or beginning inside it sets its piece as TeX sets it
    (``ParagraphLayout.reshaped``).  ``shape``: None, or the paragraph's
    ``line_break.ParShape`` (TeX's \\parshape: each line its own width,
    sp; ``column_width_sp`` then unused) -- each line broken and set at its
    width, its x from its own left edge, and its number in the shape
    reported (``ParagraphLayout.line_numbers``).  A paragraph of a shape is
    one wrapped around a float, its lines kept within their widths wherever
    a break can keep them: broken as under LaTeX's \\sloppy when TeX's
    passes leave a line overfull (line_break's ``loose``), ``em_sp`` the em
    of its font (fontdimen 6, sp) \\sloppy's 3em is read in -- given with
    every shape.

    Returns a ``ParagraphLayout``: the ``Placement`` of every glyph TeX sets
    as a box (a text glyph, a formula's atom, a mark, a line break), the
    hyphen marks the break inserted at line ends, the line count, and the
    glyphs a break set anew."""
    lm = (left_hyphen_min if left_hyphen_min is not None
          else getattr(hyphenator, "left_min", 2))
    rm = (right_hyphen_min if right_hyphen_min is not None
          else getattr(hyphenator, "right_min", 3))

    descriptors, origin = _expanded(
        glyphs, esphack_ignored([g.kind for g in glyphs]))
    ragged = any(skips == each for each in RAGGED_SKIPS.values())
    if ragged:
        # \\raggedright, \\centering and \\raggedleft set
        # \\finalhyphendemerits to 0 (latex.ltx).
        params = params._replace(final_hyphen_demerits=0)
    # The line a run too wide for may break anywhere: the column, or a
    # shape's narrowest line (the break then one only for a line narrower
    # than the run).
    narrowest_sp = (column_width_sp if shape is None
                    else min(shape.widths))
    items, owner, hyphen_at, source, splits = yield from _build_items_steps(
        descriptors, font_glue, hyphenator, hyphen_width_sp, params, lm, rm,
        narrowest_sp, indent_sp, label_sep_sp, skips.parfillskip, ragged,
        fonts)
    leftskip, rightskip = skips.leftskip, skips.rightskip
    background = LB.Glue(leftskip.width + rightskip.width,
                         leftskip.stretch + rightskip.stretch,
                         leftskip.shrink + rightskip.shrink,
                         leftskip.fil + rightskip.fil)
    numbers = None
    if shape is not None and em_sp is None:
        raise ValueError("layout_paragraph_steps: a shape without its em")
    if shape is None:
        _breaks, lines = yield from LB.break_paragraph_steps(
            items, column_width_sp, params, background)
    else:
        _breaks, lines, numbers = yield from LB.break_paragraph_shaped_steps(
            items, shape, params, background,
            loose=LB.sloppy_params(params, em_sp))

    placements = []
    hyphens = []
    extents = {}
    citations = {}
    ends = {}
    reshaped = {}
    # A citation glyph's first line and where on it its list begins.
    first_line = {}
    starts = {}

    def key_of(gi):
        # A descriptor's key in ``reshaped``: (glyph index, part).
        if origin is None:
            return (gi, None)
        return origin[gi]

    previous_end = None
    for line_no, (start, end, ratio, on_fil) in enumerate(lines):
        if not line_no % LINE_STRIDE:
            yield
        next_glue_width = glue_width_sequence()
        # The line opens with its \\leftskip, set at the line's ratio.
        x = next_glue_width(
            leftskip.width, leftskip.fil if on_fil else leftskip.stretch,
            leftskip.shrink, ratio)
        # A break inside a word TeX translates: the line ending at it sets
        # its pre-break letters anew, the next its post-break text.
        pre_split = splits.get(end)
        pre_set = ({e[0]: e[1:] for e in pre_split.pre}
                   if pre_split is not None else {})
        post_split = (splits.get(previous_end)
                      if previous_end is not None else None)
        post_set = ({e[0]: e[1:] for e in post_split.post}
                    if post_split is not None else {})
        post_last = post_split.post[-1][0] if post_set else None
        pre_anchor = None
        post_anchor = None
        previous_end = end
        for idx in range(start, end):
            it = items[idx]
            cite = None
            if origin is not None and source[idx] is not None:
                gi_of, part = origin[source[idx]]
                if part is not None:
                    cite = gi_of
            if cite is not None and cite not in first_line:
                # Where the citation is placed: where its list begins.
                first_line[cite] = line_no
                starts[cite] = x
                placements.append(Placement(cite, line_no, x))
            if isinstance(it, LB.Glue):
                x += next_glue_width(
                    it.width, it.fil if on_fil else it.stretch, it.shrink,
                    ratio)
            elif isinstance(it, LB.Box):
                gi = owner[idx]
                at = x
                advance = it.width
                if gi is not None and gi in post_set:
                    offset, paint, width = post_set[gi]
                    if post_anchor is None:
                        post_anchor = x - offset
                    at = post_anchor + offset
                    advance = width
                    reshaped[key_of(gi)] = (paint, width)
                elif gi is not None and gi in pre_set:
                    offset, paint, width = pre_set[gi]
                    if pre_anchor is None:
                        pre_anchor = x - offset
                    at = pre_anchor + offset
                    advance = width
                    reshaped[key_of(gi)] = (paint, width)
                if gi is not None:
                    if origin is None:
                        placements.append(Placement(gi, line_no, at))
                    else:
                        gi_of, part = origin[gi]
                        if part is None:
                            placements.append(Placement(gi_of, line_no, at))
                        else:
                            citations.setdefault(gi_of, []).append(
                                (part, line_no, at))
                if gi is not None and gi == post_last:
                    # The post-break text ends here: what follows stands
                    # after its width.
                    x = post_anchor + post_split.post_width
                else:
                    x = at + advance
            elif isinstance(it, LB.Kern):
                x += it.width
            # A penalty in the middle of a line carries no width.
            if cite is not None:
                ends.setdefault(cite, {})[line_no] = x
                if first_line[cite] == line_no:
                    extents[cite] = x - starts[cite]
        mark = hyphen_at.get(end)
        if mark is not None:
            gi, kern = mark
            hx = x - kern
            if pre_split is not None and pre_split.hyphen is not None:
                # The hyphen of a discretionary TeX reconstituted: after
                # its pre-break letters, or where the line's material ends
                # when it sets none anew.
                hx = (pre_anchor + pre_split.hyphen
                      if pre_anchor is not None else x)
            if origin is not None and origin[gi][1] is not None:
                hyphens.append(HyphenMark(line_no, hx, origin[gi][0],
                                          descriptors[gi].font))
            else:
                hyphens.append(HyphenMark(
                    line_no, hx,
                    origin[gi][0] if origin is not None else gi))

    return ParagraphLayout(placements, hyphens, len(lines), extents,
                           {gi: tuple(parts)
                            for gi, parts in citations.items()},
                           {gi: tuple(sorted(at.items()))
                            for gi, at in ends.items()},
                           reshaped,
                           tuple(numbers) if numbers is not None else None)


__all__ = (
    "TEXT", "SPACE", "MATH", "MARK", "MARGIN", "NOTHING", "NBSP",
    "URL_SPACE", "BREAK",
    "NEWLINE", "LINEBREAK", "LABEL", "CITE", "GLUE", "PENALTY", "KERN",
    "BOX",
    "Skips", "JUSTIFIED_SKIPS", "RAGGED_SKIPS",
    "SOFT_HYPHEN", "EXPLICIT_HYPHENS", "MAX_WORD_LETTERS",
    "discretionary_follows", "discretionary_after",
    "Glyph", "MathGlue", "Placement", "HyphenMark", "FontGlue",
    "ParagraphLayout",
    "set_glue_width", "glue_width_sequence", "align_x_offset",
    "esphack_ignored", "layout_paragraph", "layout_paragraph_steps",
)
