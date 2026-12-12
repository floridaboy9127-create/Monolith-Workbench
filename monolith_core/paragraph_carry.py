# -*- coding: utf-8 -*-
r"""monolith_core.paragraph_carry -- the paragraph a page's flow opens or
ends inside, as TeX sets it across the page break.  Qt-free, pure.

TeX breaks a paragraph into lines as a whole (``\par``: the Knuth-Plass
breaker sees every glyph of it) and only then hands the lines to the page
builder, which breaks the page between two of them.  A paragraph that runs
from one page onto the next is therefore one set of lines: the lines on the
first page are the paragraph's first lines -- its last line there is a full,
justified line, never the paragraph's last (no ``\parfillskip``), and it may
end in a hyphen -- and the lines on the next page are the rest of the same
set, the first of them opening with no ``\parindent`` box (the indent is the
paragraph's, set once, at its start) and, in a list, no second label.

The canvas holds each page's glyphs apart, and flows a page's glyphs on their
own.  So a flow of a page is handed the rest of the paragraphs it is cut
from: the CARRY.  ``lead`` is the glyphs of the paragraph the page opens
inside that stand before the page (in document order); ``tail`` is the glyphs
of the paragraph the page ends inside that stand after it.  The flow lays a
paragraph so carried out as the whole paragraph -- ``lead``, its own glyphs
and ``tail`` -- and takes the lines that fall on the page
(layout.FlowEngine).

A paragraph ends at a hard newline or a manual page break
(:func:`ends_paragraph`), and at a page boundary TeX's source would hold a
``\par`` (a ``\newpage`` or an included page) -- a page the user made
(not one pagination spawned for overflow) and a page that holds a source
document's page fixed (the caller decides where those barriers stand: it
hands each side's glyph sequences only up to one).

THE BOUND.  The carry reaches at most :data:`PARAGRAPH_CARRY_LIMIT` glyphs
past the page on each side.  A paragraph that runs further is laid out from
the glyphs within that reach as a paragraph of its own: its lines on the
page are the whole paragraph's wherever the breaker's choices within four
sheets' worth of glyphs do not reach the page -- for the Knuth-Plass
breaker, whose active breakpoints span a few lines, everywhere in any text
-- and the cost of a flow stays bounded by a page and that reach, as the
forward page-break stream's window bounds a page boundary search
(stream_pagination.PREFIX_ALIGN_WINDOW).
"""

import itertools
from collections import namedtuple

from .vertical_list import after_break, before_break, keeps_prev_depth_at_top

# How far the carry reaches past a page on each side, in glyphs (see THE
# BOUND above): four sheets of solid 10pt text, far beyond any line the
# breaker weighs a page's lines against.
PARAGRAPH_CARRY_LIMIT = 8000


# ``lead``: the glyphs (document order) of the paragraph the flow's glyphs
# open inside that stand before them -- () when the flow opens on a
# paragraph of its own, or its first glyph ends the paragraph before it.
# ``tail``: the glyphs of the paragraph the flow's glyphs end inside that
# stand after them -- () when their last glyph ends a paragraph.
# ``continued``: the flow's glyphs open inside a paragraph begun before them
# (its first glyph ending it or not) -- the hard break that may open them
# then ends that paragraph, and places no blank line.
# ``follows_display``: the paragraph before the first paragraph the flow's
# glyphs open -- the one their first glyph is, or continues -- is a display,
# across a hard newline: that first paragraph continues the text the display
# interrupted and opens with no indent (LaTeX sets a display inside the
# paragraph around it).
# ``top``: the vertical material (vertical_list) a page break just before
# the flow's glyphs sets at the top of their page -- what its source sets
# after the break (vertical_list.after_break); None for none.
# ``prior``: when ``top`` keeps \prevdepth across a rule before its first
# box (vertical_list.keeps_prev_depth_at_top: a \vspace* after a
# \newpage), the glyphs (document order) of the paragraph standing last
# before that page break, whose last line's depth is the \prevdepth the
# page's first box is set by -- () otherwise, and for none;
# ``prior_items``: the vertical items between that paragraph and the break,
# in order (what a hard break after it and the break itself set before
# the break); ``prior_follows_display``: that paragraph continues the text
# a display interrupted (it opens with no indent).
ParagraphCarry = namedtuple(
    "ParagraphCarry", ("lead", "tail", "continued", "follows_display",
                       "top", "prior", "prior_items",
                       "prior_follows_display"),
    defaults=(None, (), (), False))

# Two carries are equal exactly when they lay a flow out identically: their
# glyphs compare by identity (a glyph defines no equality of its own, and is
# never changed once made -- an edit replaces it), their flags by value.

# The carry of a flow cut from nothing: every paragraph its own.
NO_PARAGRAPH_CARRY = ParagraphCarry((), (), False, False)


def with_follows_display(carry, follows_display=True):
    """Return ``carry`` with its display-continuation flag replaced."""
    if not isinstance(carry, ParagraphCarry):
        raise TypeError("carry must be a ParagraphCarry")
    return carry._replace(follows_display=bool(follows_display))


def ends_paragraph(glyph):
    """Whether ``glyph`` ends its paragraph: a hard newline or a manual page
    break."""
    return glyph.is_newline() or glyph.is_page_break()


def _display_part(g, math_container):
    """What ``g`` is to a display paragraph: True for a display's own
    content -- a math structure, or a formula glyph set in display style
    (``Glyph.math_display``) -- None for a space, False for anything
    else."""
    if isinstance(g, math_container) or getattr(g, "math_display", False):
        return True
    if g.char.isspace():
        return None
    return False


def is_display_paragraph(glyphs, lo, hi, math_container):
    """Whether glyphs ``lo..hi`` are a display: math structures, or a
    formula set in display style, standing alone, nothing else on their
    paragraph but spaces -- the canvas's display equation, which LaTeX sets
    inside the paragraph around it."""
    saw = False
    for k in range(lo, hi):
        part = _display_part(glyphs[k], math_container)
        if part is True:
            saw = True
        elif part is False:
            return False
    return saw


def _backward(sources):
    """The glyphs of ``sources`` -- sequences nearest first -- each read from
    its end back, one after the other."""
    for seq in sources:
        k = len(seq)
        while k > 0:
            k -= 1
            yield seq[k]


def open_paragraph_before(sources, math_container,
                          limit=PARAGRAPH_CARRY_LIMIT):
    """The paragraph still open where ``sources`` end, as ``(lead,
    after_display, closed)``: ``sources`` are glyph sequences nearest first
    -- the one just before the point, then the one before it -- each read
    from its end back.  ``lead`` is the glyphs after the last paragraph end
    met (:func:`ends_paragraph`) and before the point, in document order, at
    most ``limit`` of them (the nearest); ``closed`` whether ``sources`` held
    its start -- a paragraph end before it, or ``limit`` glyphs -- rather
    than running out first (the paragraph may then begin further back);
    ``after_display`` whether that paragraph end is a hard newline closing a
    display paragraph (:func:`is_display_paragraph`), read back only as far
    as decides it -- the first glyph that is neither a space nor a display's
    own content decides it is not one -- and False when ``sources`` ran out
    first.  A
    lead cut at ``limit`` follows no display."""
    return _open_paragraph_from(_backward(sources), math_container, limit)


def _open_paragraph_from(glyphs, math_container, limit):
    """:func:`open_paragraph_before` of the glyphs the iterator ``glyphs``
    gives, read from the point back."""
    taken = []
    for g in glyphs:
        if ends_paragraph(g):
            taken.reverse()
            if not g.is_newline():
                return tuple(taken), False, True
            saw = False
            for before in glyphs:
                if ends_paragraph(before):
                    break
                part = _display_part(before, math_container)
                if part is True:
                    saw = True
                elif part is False:
                    return tuple(taken), False, True
            return tuple(taken), saw, True
        taken.append(g)
        if len(taken) >= limit:
            taken.reverse()
            return tuple(taken), False, True
    taken.reverse()
    return tuple(taken), False, False


def paragraph_before_break(sources, math_container,
                           limit=PARAGRAPH_CARRY_LIMIT):
    """The paragraph standing last before a page break, as ``(glyphs,
    items, after_display)``: ``sources`` are glyph sequences nearest first,
    read from their end back, the first glyph read the page break.
    ``items`` are the vertical items between that paragraph and the break,
    in order -- each paragraph end's after it (a hard newline's material, a
    page break's all of it) and the break's own before its forced break;
    ``glyphs`` (document order) the paragraph's, at most ``limit`` of the
    nearest, and ``after_display`` whether it continues the text a display
    interrupted (:func:`open_paragraph_before`) -- ``((), items, False)``
    when no paragraph stands before the break."""
    glyphs = _backward(sources)
    first = next(glyphs, None)
    if first is None:
        return (), (), False
    items = list(before_break(getattr(first, "vertical", None)))
    for g in glyphs:
        if ends_paragraph(g):
            material = getattr(g, "vertical", None)
            if material is not None:
                items[:0] = list(material.items)
            continue
        rest, after_display, _closed = _open_paragraph_from(
            itertools.chain((g,), glyphs), math_container, limit)
        return rest, tuple(items), after_display
    return (), tuple(items), False


def open_paragraph_after(sources, limit=PARAGRAPH_CARRY_LIMIT):
    """The glyphs, in document order, from the start of ``sources`` -- glyph
    sequences nearest first -- up to the first paragraph end
    (:func:`ends_paragraph`), not including it, at most ``limit`` of them,
    as ``(tail, closed)``: ``closed`` whether ``sources`` held its end -- a
    paragraph end, or ``limit`` glyphs -- rather than running out first."""
    taken = []
    for seq in sources:
        for g in seq:
            if ends_paragraph(g):
                return tuple(taken), True
            taken.append(g)
            if len(taken) >= limit:
                return tuple(taken), True
    return tuple(taken), False


def window_carry(glyphs, lead, after_display, tail, math_container,
                 before=None, prior=None):
    """The carry of a flow of ``glyphs``, given the paragraph open before
    them -- ``lead`` and ``after_display`` (:func:`open_paragraph_before`) --
    and the glyphs after them up to their paragraph's end -- ``tail``
    (:func:`open_paragraph_after`): only what the flow lays out by.
    ``lead`` stands when their first glyph continues it; a first glyph that
    ends it leaves the flow only ``continued``, and whether that paragraph is
    a display.  ``tail`` stands when their last glyph does not end a
    paragraph.  ``before`` is the glyph just before them in the document
    (None for none): a page break there sets its vertical material's after
    the break at the top of their page (``top``); when that keeps
    \\prevdepth (vertical_list.keeps_prev_depth_at_top), ``prior()`` --
    the glyph sequences nearest first whose first glyph read back is that
    page break -- gives the paragraph before it
    (:func:`paragraph_before_break`: ``prior``, ``prior_items``,
    ``prior_follows_display``).  Empty ``glyphs`` carry nothing."""
    if not glyphs:
        return NO_PARAGRAPH_CARRY
    top = None
    if before is not None and before.is_page_break():
        material = getattr(before, "vertical", None)
        if material is not None:
            top = after_break(material)
    prior_glyphs, prior_items, prior_display = (), (), False
    if prior is not None and keeps_prev_depth_at_top(top):
        prior_glyphs, prior_items, prior_display = paragraph_before_break(
            prior(), math_container)
    lead = tuple(lead)
    continued = bool(lead)
    first = glyphs[0]
    if ends_paragraph(first):
        # The paragraph before the one opening after this break is the lead
        # (empty when the flow opens on a fresh paragraph -- a blank line).
        follows_display = (continued and first.is_newline()
                           and is_display_paragraph(lead, 0, len(lead),
                                                    math_container))
        lead = ()
    else:
        follows_display = bool(after_display)
    if ends_paragraph(glyphs[len(glyphs) - 1]):
        tail = ()
    else:
        tail = tuple(tail)
    if not (lead or tail or continued or follows_display or top):
        return NO_PARAGRAPH_CARRY
    return ParagraphCarry(lead, tail, continued, follows_display, top,
                          tuple(prior_glyphs), tuple(prior_items),
                          bool(prior_display))


__all__ = ("PARAGRAPH_CARRY_LIMIT", "ParagraphCarry", "NO_PARAGRAPH_CARRY",
           "ends_paragraph", "is_display_paragraph", "open_paragraph_before",
           "paragraph_before_break", "open_paragraph_after", "window_carry")
