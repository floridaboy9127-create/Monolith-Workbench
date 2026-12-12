"""monolith_core.pdf_ocr -- the text recognized on PDF pages, as the page
reading layer's glyphs (Qt-free).

An OCR engine reads a picture of a page (``ocr_engine``): it answers lines,
words and characters, each with a box on the page and a confidence, but no
fonts, no glyph advances and only an estimate of each line's size. The
structure reconstruction that reads a PDF page from where its glyphs stand
(``pdf_layout``) reads ``pdf_content.PageGlyph`` s. This module turns the
one into the other, so recognized text is read by the same rules as text a
file carries -- columns, reading order, paragraphs, headings, lists, notes,
tables, page furniture, right-to-left text -- and by no other.

**Sizes.** The layout rules measure in the text's size (its em). A
recognized line states its height from descender to ascender (``x_size``)
and its ascender and descender depths; what they leave between them is the
line's x-height, steadier than its height: measured on this build's OCR
corpus by ``fidelity_pdf_ocr_import_gate.py`` (173 upright lines in
Helvetica, Computer Modern and a LibreOffice serif face, against the true
size of the glyphs each was recognized from), its share of the em spreads
0.450 to 0.589 about a mean of 0.480, varying by 4.9%, against 0.768 to
1.032 and 6.9% for the line's height. The engine measures it in whole
pixels of the image it reads: on the corpus, lines of one face and size
stand at most 5.3% from their median x-height on a page, while the nearest
two sizes of one face on a page stand 12.1% apart (16 and 18 point). A size
difference the scan cannot resolve must never read as a different size, so
every recognized line of an import is put in a size class
(:func:`size_classes`) -- the densest x-height first: from the most
frequent, a window of :data:`SIZE_TOLERANCE` either side moves to its
lines' median until it rests, and takes every line in it; then the same
among those left, and so on -- and a class's size is its lines' x-height
(their median, by glyphs) over :data:`XHEIGHT_PER_EM`, the corpus's mean
share (0.480). The classes are drawn over the whole import, so one size
reads alike on every page.

**Geometry.** Each line is read in its own direction: an upright line along
its page's skew -- the median of its upright lines' baselines, by glyphs: a
sheet fed askew is turned as a whole, and one line's slope differing from
it is the engine's fit, not the page -- its baseline where the engine
measured it; a line the engine found turned (``textangle``) along that
quarter turn, its baseline its descender depth inside the side of its box
its text stands on; there the engine places each word as a whole
(``ocr_engine``), one glyph of its characters. The engine's boxes hold a
character's ink; a font sets its advance, the ink plus the space the
character keeps on either side. The layout rules measure advances --
whether a line's first word would have fit at the end of the line before it
is a question of advances and spaces -- so each character's advance is
recovered: within a word, characters meet midway across the ink gap between
them, so a word is never divided; a word's outer characters reach half the
page's typical such gap beyond their ink (the median gap between adjacent
characters of a word, measured on the page as a share of its lines' size),
so the gap between two words is the space the engine saw, less the room
their outer characters keep. A letter or digit whose box stands above its
line's baseline by more than ``pdf_layout.RAISED`` of the line's size is
raised there (a footnote mark, an exponent); nothing is lowered -- a
subscript's box cannot be told from a descender's. Every character carries
its confidence (:attr:`RecognizedText.confidence`, by glyph); the engine
states no style, so none is bold or italic.

Nothing here reads pixels or starts a program: the recognized pages are
data, already checked (``ocr_engine.RecognizedPage.from_dict``).
"""

import math

from .ocr_engine import RecognizedPage
from .pdf_content import PageGlyph, PageText
from .pdf_layout import RAISED

# A recognized line's x-height, as a share of its size (em): the mean over
# this build's OCR corpus (see the module documentation).
XHEIGHT_PER_EM = 0.48
# How near a line's x-height is to a size class's to be that size, as a
# share of the class's: midway between the most a size's lines stand from
# their median on the corpus (5.3%) and the least two sizes of one face on
# a page stand apart (12.1%).
SIZE_TOLERANCE = 0.087
# What a recognized glyph's text comes from (``PageGlyph.source``).
OCR_SOURCE = "ocr"


class RecognizedFont:
    """The font a recognized glyph is set in, as far as recognition knows
    it: no name, neither bold nor italic -- the engine states no style."""

    name = "(recognized)"
    bold = False
    italic = False


RECOGNIZED_FONT = RecognizedFont()


class RecognizedText:
    """Recognized pages as the reading layer reads pages: ``pages`` --
    ``(number, pdf_content.PageText)`` in the order given -- and
    ``confidence``, the confidence (0-100) of each glyph, by its ``id``
    (the glyphs are those of ``pages``, which keep them alive); per page
    number, its ``skew`` (degrees counter-clockwise), its ``classes`` (the
    size, in points, of each size class its lines fell in) and the
    ``room`` its characters keep beyond their ink (a share of their
    size)."""

    __slots__ = ("pages", "confidence", "skew", "classes", "room")

    def __init__(self):
        self.pages = []
        self.confidence = {}
        self.skew = {}
        self.classes = {}
        self.room = {}

    def mean_confidence(self, glyphs):
        """The mean confidence of the recognized ``glyphs`` (``PageGlyph``
        s; any not recognized are not counted), or None for none."""
        values = [self.confidence[id(g)] for g in glyphs
                  if id(g) in self.confidence]
        if not values:
            return None
        return sum(values) / len(values)


def _xheight(line):
    """A recognized line's x-height (points): its height less its
    ascender and descender depths."""
    return max(0.0, line.size - line.ascenders - line.descenders)


def _glyph_count(line):
    return sum(len(word.glyphs) for word in line.words)


def _weighted_median(pairs):
    """The median of ``(value, weight)`` pairs, by weight: the least value
    at which the weights up to it reach half the total."""
    ordered = sorted(pairs)
    total = sum(weight for _value, weight in ordered)
    running = 0.0
    for value, weight in ordered:
        running += weight
        if running * 2 >= total:
            return value
    return ordered[-1][0]


def size_classes(lines, tolerance=SIZE_TOLERANCE):
    """The size (em, points) of each of ``lines`` (``ocr_engine.
    RecognizedLine`` s with a positive x-height), by its ``id``: lines put
    in size classes as the module documentation states -- from the most
    frequent x-height (by glyphs; of equals the larger), a window of
    ``tolerance`` of it either side moved to its lines' median (by glyphs)
    until it rests, taking every line in it; then the same among those
    left -- each class's size its lines' median x-height over
    :data:`XHEIGHT_PER_EM`. The classes do not depend on the lines'
    order."""
    left = [(round(_xheight(line), 6), _glyph_count(line), line)
            for line in lines]
    sizes = {}

    def window(centre):
        return [item for item in left
                if abs(item[0] - centre) <= tolerance * centre]
    while left:
        weights = {}
        for value, weight, _line in left:
            weights[value] = weights.get(value, 0) + weight
        centre = max(weights, key=lambda value: (weights[value], value))
        seen = {centre}
        while True:
            members = window(centre)
            moved = _weighted_median([(value, weight)
                                      for value, weight, _line in members])
            if moved in seen:
                break
            seen.add(moved)
            centre = moved
        members = window(centre)
        size = _weighted_median([(value, weight)
                                 for value, weight, _line in members])
        size /= XHEIGHT_PER_EM
        taken = set()
        for _value, _weight, line in members:
            sizes[id(line)] = size
            taken.add(id(line))
        left = [item for item in left if id(item[2]) not in taken]
    return sizes


def _line_angle(line):
    """An upright line's baseline direction, degrees counter-clockwise on
    the page (y down: a baseline rising to the right is a positive
    angle)."""
    return -math.degrees(math.atan(line.baseline_slope))


def page_skew(page):
    """A recognized page's skew: the median direction of its upright
    lines' baselines, by glyphs (degrees counter-clockwise); 0.0 with no
    upright line."""
    pairs = [(_line_angle(line), _glyph_count(line))
             for line in page.lines if line.angle == 0]
    if not pairs:
        return 0.0
    return _weighted_median(pairs)


def _frame(angle):
    """``(d, n)``: the unit vectors along text running ``angle`` degrees
    counter-clockwise on the page (y down) and across it, toward the next
    line -- ``pdf_layout``'s frame."""
    a = math.radians(angle)
    return (math.cos(a), -math.sin(a)), (math.sin(a), math.cos(a))


def _dot(point, vector):
    return point[0] * vector[0] + point[1] * vector[1]


def _corners(box):
    x0, y0, x1, y1 = box
    return ((x0, y0), (x1, y0), (x0, y1), (x1, y1))


def _extent(box, vector):
    values = [_dot(corner, vector) for corner in _corners(box)]
    return min(values), max(values)


def _point(u, v, d, n):
    """The page point at ``u`` along ``d`` and ``v`` along ``n``."""
    return (u * d[0] + v * n[0], u * d[1] + v * n[1])


def _baseline_across(line, angle, d, n):
    """Where a line's baseline stands across its text (along ``n``): for
    an upright line, its measured baseline at the middle of its box; for a
    turned one, its descender depth inside the side of its box its text
    stands on."""
    if line.angle == 0:
        middle = (line.box[0] + line.box[2]) / 2.0
        return _dot((middle, line.baseline_at(middle)), n)
    _low, high = _extent(line.box, n)
    return high - line.descenders


def _word_spans(word, d):
    """``(u0, u1, glyph)`` of a recognized word's characters: their ink
    along ``d``, in visual order."""
    return sorted(((*_extent(glyph.box, d), glyph) for glyph in word.glyphs),
                  key=lambda item: (item[0], item[1]))


def _ink_gaps(line, angle):
    """The ink gaps between adjacent characters of each word of a line,
    along its text (points; overlapping ink, none)."""
    d, _n = _frame(angle)
    gaps = []
    for word in line.words:
        spans = _word_spans(word, d)
        gaps.extend(max(0.0, b[0] - a[1]) for a, b in zip(spans, spans[1:]))
    return gaps


def side_room(lines_angles_sizes):
    """The room a character keeps beyond its ink on either side, as a share
    of its line's size: half the median ink gap between adjacent
    characters of a word over ``(line, angle, size)`` triples (a page's);
    0.0 when no word has two characters."""
    shares = []
    for line, angle, size in lines_angles_sizes:
        shares.extend(gap / size for gap in _ink_gaps(line, angle))
    if not shares:
        return 0.0
    shares.sort()
    middle = len(shares) // 2
    median = shares[middle] if len(shares) % 2 else \
        (shares[middle - 1] + shares[middle]) / 2.0
    return median / 2.0


def _line_glyphs(line, angle, size, room, order, confidence):
    """The ``PageGlyph`` s of one recognized line, in the engine's order,
    each glyph's confidence recorded in ``confidence``; ``room`` is the
    room (a share of ``size``) a word's outer characters keep beyond their
    ink."""
    d, n = _frame(angle)
    base = _baseline_across(line, angle, d, n)
    keep = room * size
    out = []
    for word in line.words:
        visual = _word_spans(word, d)
        # Each character's advance along the text: from where it meets the
        # character before it (midway across the ink gap between them; the
        # first, its ink less the room it keeps) to where it meets the
        # next (the last, its ink and the room it keeps).
        cells = {}
        for k, (u0, u1, glyph) in enumerate(visual):
            start = (visual[k - 1][1] + u0) / 2.0 if k else u0 - keep
            end = (u1 + visual[k + 1][0]) / 2.0 if k + 1 < len(visual) \
                else u1 + keep
            cells[id(glyph)] = (start, max(start, end))
        for glyph in word.glyphs:
            u_start, u_end = cells[id(glyph)]
            v = base
            if line.angle == 0 and glyph.text.isalnum():
                _low, bottom = _extent(glyph.box, n)
                if base - bottom >= RAISED * size:
                    v = bottom
            start = _point(u_start, v, d, n)
            end = _point(u_end, v, d, n)
            made = PageGlyph(
                text=glyph.text, box=glyph.box, baseline=start, end=end,
                angle=angle, font=RECOGNIZED_FONT, size=size,
                source=OCR_SOURCE, mcid=None, stream=None, lang="",
                invisible=False, artifact=False, outside=False,
                order=order + len(out), vertical=False)
            confidence[id(made)] = glyph.confidence
            out.append(made)
    return out


def recognized_text(pages):
    """The :class:`RecognizedText` of ``pages`` -- ``(number,
    ocr_engine.RecognizedPage)`` pairs -- read as the module documentation
    states: one size classing over all of them, each page in its own
    skew."""
    pages = list(pages)
    for _number, page in pages:
        if not isinstance(page, RecognizedPage):
            raise TypeError("recognized_text reads RecognizedPage s, got %s"
                            % type(page).__name__)
    result = RecognizedText()
    measured = [line for _number, page in pages for line in page.lines
                if _xheight(line) > 0.0]
    sizes = size_classes(measured)
    fallback = None
    if sizes:
        # A line whose depths leave no x-height (the engine measured none)
        # takes the size most of the import's text has.
        weights = {}
        for line in measured:
            size = sizes[id(line)]
            weights[size] = weights.get(size, 0) + _glyph_count(line)
        fallback = max(weights, key=lambda size: (weights[size], size))
    for number, page in pages:
        text = PageText(page.width_pt, page.height_pt)
        skew = page_skew(page)
        result.skew[number] = skew
        classes = set()
        placed = []
        for line in page.lines:
            size = sizes.get(id(line), fallback)
            if size is None:
                size = line.size if line.size > 0.0 else 1.0
            classes.add(round(size, 2))
            angle = skew if line.angle == 0 else float(line.angle)
            placed.append((line, angle, size))
        room = side_room(placed)
        result.room[number] = room
        for line, angle, size in placed:
            text.glyphs.extend(_line_glyphs(line, angle, size, room,
                                            len(text.glyphs),
                                            result.confidence))
        result.classes[number] = tuple(sorted(classes))
        result.pages.append((number, text))
    return result
