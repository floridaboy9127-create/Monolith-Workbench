#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_core.typesetting -- the document's TYPESETTING settings: the values
a page is set by that are neither a glyph's own appearance nor the page's
geometry, as one immutable, validated value object.

    body_size_pt         the body (\\normalsize) size, bp.  A line never sets
                         tighter than this size times the line-height factor,
                         an empty line is this size, and a display's skips are
                         the class's for it.
    topskip_pt           TeX's \\topskip, bp: the first baseline of a page sits
                         max(\\topskip, first line's ascent) below the text top.
    paragraph_indent_pt  TeX's \\parindent, bp: the first line of a justified
                         paragraph is indented by it, except where the
                         paragraph is marked \\noindent (Glyph.indent), is a
                         list item's, or continues the paragraph a display
                         interrupted.
    paragraph_skip_pt    TeX's \\parskip, bp: the space added between one
                         paragraph and the next on a page (not above a page's
                         first, not around a display).
    page_numbers         the page style's folio: "plain" (centred arabic at
                         the foot, LaTeX's plain page style) or "empty".
    folio_size_pt        the folio's size, bp (the class's \\normalsize).
    footskip_pt          TeX's \\footskip, bp: the folio's baseline sits this
                         far below the text area's bottom.
    bibliography_style   the BibTeX style the citations and the reference
                         list are set in (a .bst file's name).
    leading              the class's \\baselineskip for each of its sizes, as
                         ((size bp, baselineskip bp), ...): a line whose
                         tallest glyph is one of these sizes advances by its
                         \\baselineskip exactly (TeX's size commands do not
                         scale it with the size); any other size by the
                         document's line-height factor.  Empty: every size
                         by the factor.
    footnote_size_pt     the footnote's type size, bp (\\footnotesize); None
                         is Monolith's own \\footnotesize token.
    footnote_sep_pt      \\footnotesep, bp: a note's first line is at least
                         this tall.
    footins_skip_pt      \\skip\\footins's natural width, bp: the space between
                         the text's last line and the footnote rule's area.
    marginpar_sep_pt     \\marginparsep, bp.
    marginpar_push_pt    \\marginparpush, bp.
    marginpar_width_pt   \\marginparwidth, bp; None is the 12 pt article's own
                         arithmetic on the page's paper.
    list_margins_pt      \\leftmargini ... \\leftmarginvi, bp: a list's text
                         at depth d is set d of them in from the column, the
                         first d summed (Glyph.list_depth).
    verse_margin_pt      verse's 1.5em, bp: a verse's text is set this much
                         further in than its depth's margins, the first
                         line of each of its paragraphs this much back out
                         (\\advance\\leftmargin 1.5em, \\itemindent and
                         \\listparindent -1.5em; Glyph.list_hang).
    label_sep_pt         \\labelsep, bp: the space between an item's label
                         and its text.
    paragraph_skip_stretch_pt / paragraph_skip_shrink_pt  \\parskip's
                         finite stretch and shrink, bp, and
    footins_skip_stretch_pt / footins_skip_shrink_pt  \\skip\\footins's:
                         the glue TeX's page builder weighs a page's
                         breaks by (page_builder) and LaTeX's output sets a
                         page's text by -- stretched to the text block's
                         bottom (\\flushbottom), shrunk to fit it.
    club_penalty, widow_penalty, display_widow_penalty, broken_penalty,
    interline_penalty, interfootnoteline_penalty
                         the penalties TeX's line breaker separates a
                         paragraph's (a footnote's) lines by, which the page
                         builder weighs a page's breaks by (latex.ltx's by
                         default).
    flush_bottom         LaTeX's \\flushbottom: a page's text is stretched
                         to the text block's bottom (False: \\raggedbottom,
                         its natural height).
    tex_line_boxes       each line's box is TeX's: as tall and as deep as
                         its characters' own boxes (their faces' TFM heights
                         and depths, a raised one's moved by its raise) and
                         its atoms' -- what \\topskip, the interline glue,
                         a rule's place and a depth backed up over measure
                         (False: Monolith's own, 0.85 and 0.15 of its text's
                         size).

A document that was never given other values carries DEFAULT_TYPESETTING,
whose values are the ones Monolith has always laid a page out by -- a 12 bp
body, the export class's (\\documentclass[11pt]) \\topskip, folio size and
\\footskip, no indent, the plain page style, every size by the line-height
factor, the 12 pt article's footnote and margin-note settings (the class whose
body Monolith's matches; latex_classes), page glue that neither stretches
nor shrinks (so every page ends at its last line that fits) and a ragged
bottom -- so such a document lays out, saves and exports byte-for-byte as
before.  An imported document carries the values
of its source's class and preamble.

Every field is validated at construction (a malformed value raises ValueError
naming it), and ``from_dict`` reads only what ``to_dict`` writes -- the keys
whose values differ from the default -- falling back to the default for each
key it cannot use, so a hand-edited or newer file never fails a load over
one value.  Imports only the standard library and the model's own constants.
"""

import math
import re

from monolith_core.latex_classes import body_em_ex_sp, class_metrics
from monolith_core.latex_geometry import scale_length, scan_factor, to_bp
from monolith_core.model_atoms import BODY_SIZE_PT, LIST_DEPTHS, TOPSKIP_PT
from monolith_core import page_builder as _page_builder

# The page styles whose folio Monolith sets: LaTeX's plain (the default of
# every standard class but book's main matter) and empty.
PAGE_NUMBER_STYLES = ("plain", "empty")

# A BibTeX style name: what \bibliographystyle names, a .bst file's base name.
_STYLE_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")

_FIELDS = ("body_size_pt", "topskip_pt", "paragraph_indent_pt",
           "paragraph_skip_pt", "page_numbers", "folio_size_pt",
           "footskip_pt",
           "bibliography_style", "leading", "footnote_size_pt",
           "footnote_sep_pt", "footins_skip_pt", "marginpar_sep_pt",
           "marginpar_push_pt", "marginpar_width_pt", "list_margins_pt",
           "verse_margin_pt", "label_sep_pt", "paragraph_skip_stretch_pt",
           "paragraph_skip_shrink_pt",
           "footins_skip_stretch_pt", "footins_skip_shrink_pt",
           "club_penalty", "widow_penalty", "display_widow_penalty",
           "broken_penalty", "interline_penalty",
           "interfootnoteline_penalty", "flush_bottom", "tex_line_boxes")

# The class lengths of LaTeX's list depths (model_atoms.LIST_DEPTHS).
_LIST_MARGIN_NAMES = ("leftmargini", "leftmarginii", "leftmarginiii",
                      "leftmarginiv", "leftmarginv", "leftmarginvi")

# The 12 pt article -- the class whose body Monolith's matches -- whose
# footnote and margin-note settings a document carries by default.
_ARTICLE_12 = class_metrics("article", "12pt")
# The export's class (\documentclass[11pt]{article}), whose \normalsize
# (10.95pt) its plain page style sets the folio in.
_EXPORT_CLASS = class_metrics("article", "11pt")


def _positive(value, name):
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a number, got %r" % (name, value))
    if not math.isfinite(v) or v <= 0.0:
        raise ValueError("%s must be a positive finite number, got %r"
                         % (name, value))
    return v


def _optional_positive(value, name):
    return None if value is None else _positive(value, name)


def _leading(value):
    """``value`` as a tuple of (size bp, baselineskip bp) pairs, each
    positive and finite, sizes distinct, in ascending size order."""
    try:
        pairs = tuple((_positive(size, "leading size"),
                       _positive(skip, "leading baselineskip"))
                      for size, skip in value)
    except (TypeError, ValueError) as exc:
        raise ValueError("leading must be (size, baselineskip) pairs: %s"
                         % exc)
    sizes = [size for size, _skip in pairs]
    if len(set(sizes)) != len(sizes):
        raise ValueError("leading names a size twice: %r" % (value,))
    return tuple(sorted(pairs))


def _list_margins(value):
    """``value`` as a tuple of :data:`LIST_DEPTHS` non-negative finite
    numbers."""
    try:
        margins = tuple(value)
    except TypeError:
        raise ValueError("list_margins_pt must be %d numbers, got %r"
                         % (LIST_DEPTHS, value))
    if len(margins) != LIST_DEPTHS:
        raise ValueError("list_margins_pt must be %d numbers, got %r"
                         % (LIST_DEPTHS, value))
    return tuple(_non_negative(margin, "list_margins_pt")
                 for margin in margins)


def _penalty(value, name):
    """``value`` as a TeX penalty: an integer (not a boolean) TeX's
    integer registers hold, ``|value| < 2^31``."""
    if type(value) is not int or not -(1 << 31) < value < (1 << 31):
        raise ValueError("%s must be an integer penalty, got %r"
                         % (name, value))
    return value


def _non_negative(value, name):
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a number, got %r" % (name, value))
    if not math.isfinite(v) or v < 0.0:
        raise ValueError("%s must be a non-negative finite number, got %r"
                         % (name, value))
    return v


class Typesetting:
    """An immutable set of the document's typesetting values (see the module
    docstring).  Equal when every field is equal; hashable."""

    __slots__ = _FIELDS

    def __init__(self, body_size_pt=BODY_SIZE_PT, topskip_pt=TOPSKIP_PT,
                 paragraph_indent_pt=0.0, paragraph_skip_pt=0.0,
                 page_numbers="plain",
                 folio_size_pt=to_bp(_EXPORT_CLASS.body()[0]),
                 footskip_pt=to_bp(_EXPORT_CLASS.length("footskip")),
                 bibliography_style="plain", leading=(),
                 footnote_size_pt=None,
                 footnote_sep_pt=to_bp(_ARTICLE_12.length("footnotesep")),
                 footins_skip_pt=to_bp(_ARTICLE_12.length("skipfootins")),
                 marginpar_sep_pt=to_bp(_ARTICLE_12.length("marginparsep")),
                 marginpar_push_pt=to_bp(
                     _ARTICLE_12.length("marginparpush")),
                 marginpar_width_pt=None,
                 list_margins_pt=tuple(
                     to_bp(_ARTICLE_12.length(name))
                     for name in _LIST_MARGIN_NAMES),
                 label_sep_pt=to_bp(_ARTICLE_12.length("labelsep")),
                 verse_margin_pt=to_bp(scale_length(
                     scan_factor("1.5"), body_em_ex_sp("12pt", True)[0])),
                 paragraph_skip_stretch_pt=0.0, paragraph_skip_shrink_pt=0.0,
                 footins_skip_stretch_pt=0.0, footins_skip_shrink_pt=0.0,
                 club_penalty=_page_builder.CLUB_PENALTY,
                 widow_penalty=_page_builder.WIDOW_PENALTY,
                 display_widow_penalty=_page_builder.DISPLAY_WIDOW_PENALTY,
                 broken_penalty=_page_builder.BROKEN_PENALTY,
                 interline_penalty=_page_builder.INTERLINE_PENALTY,
                 interfootnoteline_penalty=(
                     _page_builder.INTERFOOTNOTELINE_PENALTY),
                 flush_bottom=False, tex_line_boxes=False):
        set_ = object.__setattr__
        set_(self, "body_size_pt", _positive(body_size_pt, "body_size_pt"))
        set_(self, "topskip_pt", _non_negative(topskip_pt, "topskip_pt"))
        set_(self, "paragraph_indent_pt",
             _non_negative(paragraph_indent_pt, "paragraph_indent_pt"))
        set_(self, "paragraph_skip_pt",
             _non_negative(paragraph_skip_pt, "paragraph_skip_pt"))
        if page_numbers not in PAGE_NUMBER_STYLES:
            raise ValueError("page_numbers must be one of %s, got %r"
                             % (", ".join(PAGE_NUMBER_STYLES), page_numbers))
        set_(self, "page_numbers", page_numbers)
        set_(self, "folio_size_pt", _positive(folio_size_pt, "folio_size_pt"))
        set_(self, "footskip_pt", _non_negative(footskip_pt, "footskip_pt"))
        if not (isinstance(bibliography_style, str)
                and _STYLE_NAME_RE.match(bibliography_style)):
            raise ValueError("bibliography_style must be a BibTeX style "
                             "name, got %r" % (bibliography_style,))
        set_(self, "bibliography_style", bibliography_style)
        set_(self, "leading", _leading(leading))
        set_(self, "footnote_size_pt",
             _optional_positive(footnote_size_pt, "footnote_size_pt"))
        set_(self, "footnote_sep_pt",
             _non_negative(footnote_sep_pt, "footnote_sep_pt"))
        set_(self, "footins_skip_pt",
             _non_negative(footins_skip_pt, "footins_skip_pt"))
        set_(self, "marginpar_sep_pt",
             _non_negative(marginpar_sep_pt, "marginpar_sep_pt"))
        set_(self, "marginpar_push_pt",
             _non_negative(marginpar_push_pt, "marginpar_push_pt"))
        set_(self, "marginpar_width_pt",
             _optional_positive(marginpar_width_pt, "marginpar_width_pt"))
        set_(self, "list_margins_pt", _list_margins(list_margins_pt))
        set_(self, "label_sep_pt",
             _non_negative(label_sep_pt, "label_sep_pt"))
        set_(self, "verse_margin_pt",
             _non_negative(verse_margin_pt, "verse_margin_pt"))
        for name, value in (
                ("paragraph_skip_stretch_pt", paragraph_skip_stretch_pt),
                ("paragraph_skip_shrink_pt", paragraph_skip_shrink_pt),
                ("footins_skip_stretch_pt", footins_skip_stretch_pt),
                ("footins_skip_shrink_pt", footins_skip_shrink_pt)):
            set_(self, name, _non_negative(value, name))
        for name, value in (
                ("club_penalty", club_penalty),
                ("widow_penalty", widow_penalty),
                ("display_widow_penalty", display_widow_penalty),
                ("broken_penalty", broken_penalty),
                ("interline_penalty", interline_penalty),
                ("interfootnoteline_penalty", interfootnoteline_penalty)):
            set_(self, name, _penalty(value, name))
        if flush_bottom is not True and flush_bottom is not False:
            raise ValueError("flush_bottom must be a boolean, got %r"
                             % (flush_bottom,))
        set_(self, "flush_bottom", flush_bottom)
        if tex_line_boxes is not True and tex_line_boxes is not False:
            raise ValueError("tex_line_boxes must be a boolean, got %r"
                             % (tex_line_boxes,))
        set_(self, "tex_line_boxes", tex_line_boxes)

    def line_penalties(self):
        """The penalties a paragraph's lines are separated by
        (page_builder.LinePenalties)."""
        return _page_builder.LinePenalties(
            self.interline_penalty, self.club_penalty, self.widow_penalty,
            self.display_widow_penalty, self.broken_penalty)

    def footnote_line_penalties(self):
        """The penalties a footnote's lines are separated by: its own
        interline penalty (``\\interfootnotelinepenalty``, which
        \\@footnotetext sets \\interlinepenalty to), the rest the text's."""
        return self.line_penalties()._replace(
            interline=self.interfootnoteline_penalty)

    def list_indent_pt(self, depth, hang=0):
        """How far in from the column a list's text at ``depth`` (1 for a
        list in the text, 2 for one inside its item, ...) is set: the
        margins of every depth to it, summed, and ``verse_margin_pt`` for
        each of its levels whose lines hang (``hang``: bit ``d - 1`` for
        the level at depth ``d`` -- model_atoms.LIST_HANG_LEVELS; a
        verse's)."""
        depth = max(1, min(LIST_DEPTHS, int(depth)))
        hanging = bin(int(hang) & ((1 << depth) - 1)).count("1")
        return (sum(self.list_margins_pt[:depth])
                + hanging * self.verse_margin_pt)

    def list_right_inset_pt(self, depth, levels):
        """How far in from the column's right a list's text at ``depth``
        is set: the left margin of each of its levels, to ``depth``, whose
        right margin is its left (``levels``: bit ``d - 1`` for the level
        at depth ``d`` -- model_atoms.LIST_RIGHT_LEVELS; LaTeX's quote and
        quotation, \\rightmargin\\leftmargin), summed."""
        depth = max(1, min(LIST_DEPTHS, int(depth)))
        return sum(margin for level, margin
                   in enumerate(self.list_margins_pt[:depth])
                   if levels & (1 << level))

    def leading_pt(self, size_pt, line_height_factor):
        """The baseline-to-baseline advance of a line whose tallest glyph is
        ``size_pt``: the class's \\baselineskip for that size when the
        leading table names it, else ``max(body, size) * factor`` -- a line
        never sets tighter than the body leading by the factor (the rule
        every document without a table is laid out by)."""
        for size, skip in self.leading:
            if size == size_pt:
                return skip
        return max(self.body_size_pt, float(size_pt)) * line_height_factor

    def size_leading_pt(self, size_pt, line_height_factor):
        """A line of ``size_pt`` text's own leading, with no body floor: the
        class's \\baselineskip for a size the table names, else ``size *
        factor``."""
        for size, skip in self.leading:
            if size == size_pt:
                return skip
        return float(size_pt) * line_height_factor

    def __setattr__(self, name, value):
        raise AttributeError("Typesetting is immutable")

    def __delattr__(self, name):
        raise AttributeError("Typesetting is immutable")

    def _values(self):
        return tuple(getattr(self, name) for name in _FIELDS)

    def __eq__(self, other):
        if not isinstance(other, Typesetting):
            return NotImplemented
        return self._values() == other._values()

    def __ne__(self, other):
        result = self.__eq__(other)
        return result if result is NotImplemented else not result

    def __hash__(self):
        return hash(self._values())

    def __repr__(self):
        return "Typesetting(%s)" % ", ".join(
            "%s=%r" % (name, getattr(self, name)) for name in _FIELDS)

    def replace(self, **changes):
        """A copy with ``changes`` applied (each validated as at
        construction)."""
        unknown = set(changes) - set(_FIELDS)
        if unknown:
            raise TypeError("unknown typesetting field(s): %s"
                            % ", ".join(sorted(unknown)))
        values = {name: getattr(self, name) for name in _FIELDS}
        values.update(changes)
        return Typesetting(**values)

    def to_dict(self):
        """The fields whose values differ from DEFAULT_TYPESETTING's, as a
        JSON-safe dict -- empty for the default, which a document then does
        not write at all."""
        out = {}
        for name in _FIELDS:
            value = getattr(self, name)
            if value != getattr(DEFAULT_TYPESETTING, name):
                if name == "leading":
                    out[name] = [list(pair) for pair in value]
                elif name == "list_margins_pt":
                    out[name] = list(value)
                else:
                    out[name] = value
        return out

    @classmethod
    def from_dict(cls, data):
        """The Typesetting ``data`` (a ``to_dict`` result) describes: each
        field absent or unusable takes the default's value, so a malformed
        or newer file never fails over one value."""
        values = {}
        if isinstance(data, dict):
            for name in _FIELDS:
                if name not in data:
                    continue
                candidate = dict(values)
                candidate[name] = data[name]
                try:
                    cls(**candidate)
                except (ValueError, TypeError):
                    continue
                values[name] = data[name]
        return cls(**values)


DEFAULT_TYPESETTING = Typesetting()


class PageFormat:
    """A whole page description a document can be given at once -- what an
    import of a source that states its own page carries into a new project:
    the paper (``paper_w_pt`` x ``paper_h_pt`` bp), the four margins
    (``margins_pt``: left, right, top, bottom, bp), the line-height factor
    and paragraph gap, and the ``typesetting``.  A part the source does not
    state is None and the document keeps its own: the paper and the margins
    together, the factor, the gap, the typesetting each alone.  Immutable
    and validated field by field; whether the margins leave a printable page
    is the document's rule (Document.MIN_PRINTABLE_DIM_PT), checked where it
    is applied."""

    __slots__ = ("paper_w_pt", "paper_h_pt", "margins_pt",
                 "line_height_factor", "paragraph_gap_pt", "typesetting")

    def __init__(self, paper_w_pt, paper_h_pt, margins_pt,
                 line_height_factor, paragraph_gap_pt, typesetting):
        set_ = object.__setattr__
        given = [value is not None
                 for value in (paper_w_pt, paper_h_pt, margins_pt)]
        if any(given) and not all(given):
            raise ValueError("a page format gives its paper and its margins "
                             "together, or neither")
        if all(given):
            set_(self, "paper_w_pt", _positive(paper_w_pt, "paper_w_pt"))
            set_(self, "paper_h_pt", _positive(paper_h_pt, "paper_h_pt"))
            try:
                margins = tuple(margins_pt)
            except TypeError:
                raise ValueError("margins_pt must be four numbers, got %r"
                                 % (margins_pt,))
            if len(margins) != 4:
                raise ValueError("margins_pt must be four numbers, got %r"
                                 % (margins_pt,))
            set_(self, "margins_pt", tuple(
                _non_negative(value, name) for value, name in zip(
                    margins, ("margin_left_pt", "margin_right_pt",
                              "margin_top_pt", "margin_bottom_pt"))))
        else:
            set_(self, "paper_w_pt", None)
            set_(self, "paper_h_pt", None)
            set_(self, "margins_pt", None)
        set_(self, "line_height_factor",
             None if line_height_factor is None
             else _positive(line_height_factor, "line_height_factor"))
        set_(self, "paragraph_gap_pt",
             None if paragraph_gap_pt is None
             else _non_negative(paragraph_gap_pt, "paragraph_gap_pt"))
        if typesetting is not None and not isinstance(typesetting,
                                                      Typesetting):
            raise TypeError("typesetting must be a Typesetting or None, got "
                            "%s" % type(typesetting).__name__)
        set_(self, "typesetting", typesetting)

    def __setattr__(self, name, value):
        raise AttributeError("PageFormat is immutable")

    def __delattr__(self, name):
        raise AttributeError("PageFormat is immutable")

    def _values(self):
        return (self.paper_w_pt, self.paper_h_pt, self.margins_pt,
                self.line_height_factor, self.paragraph_gap_pt,
                self.typesetting)

    def __eq__(self, other):
        if not isinstance(other, PageFormat):
            return NotImplemented
        return self._values() == other._values()

    def __ne__(self, other):
        result = self.__eq__(other)
        return result if result is NotImplemented else not result

    def __hash__(self):
        return hash(self._values())

    def __repr__(self):
        return ("PageFormat(paper=%r x %r, margins=%r, line_height_factor=%r,"
                " paragraph_gap_pt=%r, %r)" % self._values())

    def to_dict(self):
        """A JSON-safe dict of the parts this format gives (an import
        delta's fingerprint reads it)."""
        out = {}
        if self.paper_w_pt is not None:
            out["paper_pt"] = [self.paper_w_pt, self.paper_h_pt]
            out["margins_pt"] = list(self.margins_pt)
        if self.line_height_factor is not None:
            out["line_height_factor"] = self.line_height_factor
        if self.paragraph_gap_pt is not None:
            out["paragraph_gap_pt"] = self.paragraph_gap_pt
        if self.typesetting is not None:
            out["typesetting"] = self.typesetting.to_dict()
        return out


__all__ = ("Typesetting", "DEFAULT_TYPESETTING", "PAGE_NUMBER_STYLES",
           "PageFormat")
