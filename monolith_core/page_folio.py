# -*- coding: utf-8 -*-
r"""monolith_core.page_folio -- where a page's number is printed.

LaTeX's ``plain`` page style (latex.ltx ``\ps@plain``) sets the folio in the
page's foot as ``\@oddfoot{\reset@font\hfil\thepage\hfil}``: the arabic page
number centred in a box of ``\textwidth``.  The output routine
(``\@outputpage``) sets the foot under the text box -- a ``\vbox to
\textheight`` of depth 0 -- at ``\baselineskip\footskip`` with
``\lineskiplimit`` 0, in ``\normalsize`` of the class: the folio's baseline
lies ``\footskip`` below the text area's bottom.  Measured with pdflatex (the
export's own preamble, a default document): the folio's baseline 749.888 bp
from the top of a letter page with a 72 bp bottom margin -- 792 - 72 +
29.888, 30pt of footskip -- and on a 12 pt letter page 30.000 pt below the
last baseline of a full page, which sits on the text bottom.

The ``empty`` style prints no folio, nor does a page that holds a source
document's page fixed (the export gives it ``\thispagestyle{empty}``, as
pdfpages includes a page); every page is still counted, so a page's number
is its place in the document.

The document says which style, size and footskip (``typesetting.
Typesetting``: ``page_numbers``, ``folio_size_pt``, ``footskip_pt``); the
canvas paints the folio this module places, and the export sets the same
style at the same size and footskip, so the two print it at one place.

Pure core: no Qt, no I/O.  The glyph advances are the caller's (the canvas's
metrics for the body face: the folio is ``\normalfont``, Latin Modern roman,
upright, medium).
"""

from collections import namedtuple

# A placed folio: its text (the page number, arabic), its left edge and true
# baseline on the page (points from the page's left and top edge), its size.
Folio = namedtuple("Folio", ("text", "x_pt", "baseline_pt", "size_pt"))


def folio_text(page_number):
    """``\\thepage`` -- the page number in arabic numerals (``\\arabic``)."""
    return "%d" % int(page_number)


def folio_width_pt(text, size_pt, advance_pt, kern_pt=None):
    """The width of the folio ``text`` at ``size_pt``: each character's
    advance (``advance_pt(char, size_pt)``) and, between two, their kern
    (``kern_pt(left, right, size_pt)``, when given)."""
    width = 0.0
    for k, ch in enumerate(text):
        width += advance_pt(ch, size_pt)
        if kern_pt is not None and k + 1 < len(text):
            width += kern_pt(ch, text[k + 1], size_pt)
    return width


def page_folio(page_number, page_w_pt, page_h_pt, margins_pt, typesetting,
               advance_pt, kern_pt=None, holds_content=True):
    """The folio of page ``page_number`` (1 for a document's first page) on a
    page ``page_w_pt`` by ``page_h_pt`` with ``margins_pt`` ``(left, right,
    top, bottom)``, as ``typesetting`` sets it: a :class:`Folio`, or None
    when the page prints none (the ``empty`` style, or a page that holds a
    fixed source page: ``holds_content`` False).  ``advance_pt`` /
    ``kern_pt`` measure the folio's characters (:func:`folio_width_pt`)."""
    if typesetting.page_numbers != "plain" or not holds_content:
        return None
    left, right, _top, bottom = margins_pt
    size = float(typesetting.folio_size_pt)
    text = folio_text(page_number)
    width = folio_width_pt(text, size, advance_pt, kern_pt)
    text_width = float(page_w_pt) - float(left) - float(right)
    # \hfil N \hfil in a box of \textwidth: the two fils share what N
    # leaves equally.
    x = float(left) + (text_width - width) / 2.0
    baseline = float(page_h_pt) - float(bottom) + float(typesetting.footskip_pt)
    return Folio(text, x, baseline, size)


__all__ = ("Folio", "folio_text", "folio_width_pt", "page_folio")
