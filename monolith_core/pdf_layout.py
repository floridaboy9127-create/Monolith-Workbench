"""monolith_core.pdf_layout -- text and structure read from where things
stand on a PDF page (Qt-free).

A PDF page records where each glyph is drawn, not what the text means
(``pdf_content.PageText``). This module reads text back from that geometry
-- the reading layer's glyphs into lines, words, blocks and an order -- for
both ways an import reconstructs a page:

* :func:`assemble` turns any set of glyphs -- the content a tagged PDF's
  structure element names (``pdf_structure``), or a block found here --
  into styled text in reading order;
* :func:`layout_pages` reconstructs whole pages from geometry alone, for a
  file whose author declared no structure.

**Thresholds are poppler's** (``TextOutputDev.cc``, the text extractor this
build's text gate measures against), as fractions of the font size: a gap
of :data:`WORD_BREAK` (``minWordBreakSpace``) ends a word -- in a line
whose every word is one character (letter-spaced text), a gap wider than
:data:`WIDE_SPACING_MUL` times the line's narrowest, at most
:data:`WIDE_SPACING` (``maxWideCharSpacingMul``, ``maxWideCharSpacing``,
``TextLine::coalesce``); a glyph within
:data:`INTRA_LINE` of a line's baseline (``maxIntraLineDelta``) belongs to
it -- superscripts and subscripts included; baselines further apart than
:data:`LINE_SPACING` (``maxLineSpacingDelta``) are separate blocks, as are
lines whose sizes differ by more than :data:`BLOCK_SIZE_DELTA`
(``maxBlockFontSizeDelta1``); a gutter of :data:`COLUMN_SPACING`
(``minColSpacing2``) separates columns. A spacing accent drawn over a
letter becomes that letter's combining mark (poppler's
``TextWord::addCombining`` and its table).

**Geometry.** Glyphs are grouped by orientation; each group is read in its
own frame, where its text runs along +X and its lines follow along +Y (for
vertical writing, the columns follow right to left). Lines are found as
*fragments* -- glyphs on one baseline with no gutter between them -- and a
page's fragments, images and the blocks of any other orientation are
divided by recursive whitespace cuts (X-Y cut): a gutter running the whole
height of a region divides it into columns, read in the page's direction;
otherwise the gaps between blocks divide it into bands, read top to bottom.
Columns whose lines do not run the width of the column are not prose but a
table's: such a region is read row by row, each cell its own paragraph --
a table is never invented. Within a leaf, lines become paragraphs at a
first-line indent, after a short line in justified text, or at a list
marker; a short block set larger than the body text is a heading, ranked by
size; a block of smaller text closing a page and opening with a marker is a
note, attached where a raised marker in the text names it; the first or
last line of a page of three lines or more, set apart from the rest, that
repeats across pages -- or is a page number alone -- is page furniture,
left out and counted.

**Direction.** A line is read in visual order, left to right in its frame;
a block whose strong characters are mostly right-to-left is a right-to-left
paragraph, and each of its lines is put in logical order by the Unicode
Bidirectional Algorithm (``unicode_bidi.logical_order``). Presentation
forms (Arabic, Hebrew and Latin ligatures, U+FB00-U+FDFF and U+FE70-U+FEFF)
are normalized to the letters they present; a glyph whose text is not
knowable is U+FFFD and counted.

Everything here is reconstruction: it is evidence read from a page, never
the source's own structure, and the importer labels it so.
"""

import bisect
import math
import re
import unicodedata

from .unicode_bidi import bidi_class, logical_order

# poppler's thresholds (TextOutputDev.cc), as fractions of the font size.
WORD_BREAK = 0.1            # minWordBreakSpace
WIDE_SPACING_MUL = 1.3      # maxWideCharSpacingMul
WIDE_SPACING = 0.4          # maxWideCharSpacing
INTRA_LINE = 0.5            # maxIntraLineDelta
LINE_SPACING = 1.5          # maxLineSpacingDelta
BLOCK_SIZE_DELTA = 0.05     # maxBlockFontSizeDelta1
COLUMN_SPACING = 1.0        # minColSpacing2
# This module's own measures, each stated where it is used: the share of
# the page's height its bottom band is (where a footer below a page's notes
# stands); how far a glyph's
# baseline sits above (below) its line's to be set raised (lowered), as a
# fraction of the line's size; the share of a column's width most of a
# prose column's lines reach; a heading's most lines.
FURNITURE_BAND = 0.1
RAISED = 0.15
LOWERED = 0.1
PROSE_FILL = 0.75
HEADING_LINES = 3

# poppler's spacing accents and the combining marks it writes for them
# (TextOutputDev.cc, combiningTable).
COMBINING = {
    "`": "\u0300", "\u00a8": "\u0308", "\u00af": "\u0304",
    "\u00b4": "\u0301", "\u00b8": "\u0327", "\u02c6": "\u0302",
    "\u02c7": "\u030c", "\u02d8": "\u0306", "\u02d9": "\u0307",
    "\u02da": "\u030a", "\u02dc": "\u0303", "\u02dd": "\u030b",
}
UNMAPPED_TEXT = "\ufffd"
_BULLETS = frozenset("\u2022\u2023\u25e6\u2043\u2219\u25aa\u25ab\u25cf"
                     "\u25cb\u25a0\u25a1\u2013\u2014-*\u00b7")
ENUMERATOR = re.compile(
    r"\A\(?(?:[0-9]{1,3}|[A-Za-z]|[ivxlcdm]{1,6}|[IVXLCDM]{1,6})[.)]\Z")
_NOTE_MARKER = re.compile(r"\A(?:[0-9]{1,3}|[*\u2020\u2021\u00a7\u00b6]+)\Z")
_PAGE_NUMBER = re.compile(r"\A[\s\-\u2013\u2014]*(?:#+|[ivxlcdm]+)"
                          r"[\s\-\u2013\u2014]*\Z")


# -- glyphs in a frame ------------------------------------------------------

def _orientation(glyph):
    """The orientation a glyph is read in: its baseline's direction, whole
    degrees counter-clockwise, in (-180, 180]."""
    angle = int(round(glyph.angle)) % 360
    return angle - 360 if angle > 180 else angle


def _frame(angle):
    """The frame of orientation ``angle``: ``(dx, dy, nx, ny)`` with frame
    X = p . (dx, dy) along the text and frame Y = p . (nx, ny) across it,
    downward (the next line), on the page as displayed (y down)."""
    a = math.radians(angle)
    return math.cos(a), -math.sin(a), math.sin(a), math.cos(a)


class FrameGlyph:
    """One glyph in its frame: its ``glyph`` (``pdf_content.PageGlyph``),
    ``text`` (U+FFFD when unmapped; empty for the glyphs replacement text
    stands for after its first), ``x0`` / ``x1`` along the text, ``y0`` /
    ``y1`` across it, ``base`` (its baseline across the text), ``size``."""

    __slots__ = ("glyph", "text", "x0", "x1", "y0", "y1", "base", "size")

    def __init__(self, glyph, frame):
        dx, dy, nx, ny = frame
        self.glyph = glyph
        text = glyph.text
        self.text = UNMAPPED_TEXT if text is None else text
        bx0, by0, bx1, by1 = glyph.box
        corners = ((bx0, by0), (bx1, by0), (bx0, by1), (bx1, by1))
        xs = [px * dx + py * dy for px, py in corners]
        ys = [px * nx + py * ny for px, py in corners]
        start = glyph.baseline[0] * dx + glyph.baseline[1] * dy
        end = glyph.end[0] * dx + glyph.end[1] * dy
        self.x0 = min(start, end)
        self.x1 = max(start, end)
        if self.x1 - self.x0 <= 0.0:
            self.x0, self.x1 = min(xs), max(xs)
        self.y0 = min(ys)
        self.y1 = max(ys)
        self.base = glyph.baseline[0] * nx + glyph.baseline[1] * ny
        self.size = glyph.size if glyph.size > 0 else 1.0


class Fragment:
    """Glyphs on one baseline with no gutter between them, in visual order
    along the text: its frame box, its ``base`` and ``size`` (those of its
    largest glyphs) and its glyphs."""

    __slots__ = ("glyphs", "x0", "x1", "y0", "y1", "base", "size")

    def __init__(self, first):
        self.glyphs = [first]
        self.x0, self.x1 = first.x0, first.x1
        self.y0, self.y1 = first.y0, first.y1
        self.base = first.base
        self.size = first.size

    def add(self, g):
        self.glyphs.append(g)
        self.x0 = min(self.x0, g.x0)
        self.x1 = max(self.x1, g.x1)
        self.y0 = min(self.y0, g.y0)
        self.y1 = max(self.y1, g.y1)

    def finish(self):
        self.glyphs.sort(key=lambda g: (g.x0, g.x1))


def fragments(glyphs, frame):
    """The :class:`Fragment` s of ``glyphs`` (one orientation) in ``frame``:
    larger glyphs first seed lines, each glyph joining the line whose
    baseline is within :data:`INTRA_LINE` of its own and which it reaches
    within :data:`COLUMN_SPACING`."""
    prepared = sorted((FrameGlyph(g, frame) for g in glyphs),
                      key=lambda g: (-round(g.size, 2), g.base, g.x0))
    bases = []          # sorted (base, index)
    found = []
    largest = 0.0
    for g in prepared:
        largest = max(largest, g.size)
        window = INTRA_LINE * largest
        lo = bisect.bisect_left(bases, (g.base - window, -1))
        hi = bisect.bisect_right(bases, (g.base + window, len(found)))
        chosen = None
        for _base, index in bases[lo:hi]:
            f = found[index]
            reach = COLUMN_SPACING * max(f.size, g.size)
            if abs(g.base - f.base) <= INTRA_LINE * max(f.size, g.size) \
                    and g.x0 <= f.x1 + reach and g.x1 >= f.x0 - reach:
                chosen = f
                break
        if chosen is None:
            chosen = Fragment(g)
            found.append(chosen)
            bisect.insort(bases, (g.base, len(found) - 1))
        else:
            chosen.add(g)
    for f in found:
        f.finish()
    return found


# -- lines and text ---------------------------------------------------------

class Line:
    """A line: its fragments' glyphs in visual order, its frame box, its
    ``base`` and ``size``."""

    __slots__ = ("glyphs", "x0", "x1", "y0", "y1", "base", "size")

    def __init__(self, members):
        self.glyphs = sorted((g for f in members for g in f.glyphs),
                             key=lambda g: (g.x0, g.x1))
        main = max(members, key=lambda f: (f.size, len(f.glyphs)))
        self.base = main.base
        self.size = main.size
        self.x0 = min(f.x0 for f in members)
        self.x1 = max(f.x1 for f in members)
        self.y0 = min(f.y0 for f in members)
        self.y1 = max(f.y1 for f in members)


def lines(members):
    """The :class:`Line` s fragments make, top to bottom: fragments whose
    baselines are within :data:`INTRA_LINE` of each other join."""
    ordered = sorted(members, key=lambda f: (f.base, f.x0))
    groups = []
    for f in ordered:
        if groups:
            last = groups[-1]
            main = max(last, key=lambda m: m.size)
            if abs(f.base - main.base) <= INTRA_LINE * max(main.size,
                                                           f.size):
                last.append(f)
                continue
        groups.append([f])
    return [Line(group) for group in groups]


class Inline:
    """What a tagged file's inline structure says of a glyph's text: the
    ``link`` target it is part of, whether it is ``underline`` d or
    ``strike`` -through, and its ``lang`` (overriding the content's)."""

    __slots__ = ("link", "underline", "strike", "lang")

    def __init__(self, link=None, underline=False, strike=False, lang=None):
        self.link = link
        self.underline = underline
        self.strike = strike
        self.lang = lang


_PLAIN = Inline()


class Run:
    """A stretch of text of one style: ``text``, ``bold``, ``italic``,
    ``script`` (None, ``"super"`` or ``"sub"``), ``lang``, and -- from a
    tagged file's inline structure -- the ``link`` it belongs to and
    whether it is ``underline`` d or ``strike`` -through."""

    __slots__ = ("text", "bold", "italic", "script", "lang", "link",
                 "underline", "strike")

    def __init__(self, text, bold, italic, script, lang, link=None,
                 underline=False, strike=False):
        self.text = text
        self.bold = bold
        self.italic = italic
        self.script = script
        self.lang = lang
        self.link = link
        self.underline = underline
        self.strike = strike

    def style(self):
        return (self.bold, self.italic, self.script, self.lang, self.link,
                self.underline, self.strike)


def _is_space(text):
    return bool(text) and text.isspace()


def _visual_chars(line, inline=None):
    """The line as visual characters, each ``(char, style)``: glyph texts in
    order, a space wherever a gap of :data:`WORD_BREAK` separates two glyphs
    with none between them, and each spacing accent drawn over a letter
    moved after it as its combining mark."""
    glyphs = line.glyphs
    marks = {}          # letter index -> the combining marks it takes
    moved = set()       # indices of the accents that became marks
    for k, g in enumerate(glyphs):
        mark = COMBINING.get(g.text)
        if mark is None:
            continue
        middle = (g.x0 + g.x1) / 2.0
        for j in (k - 1, k + 1):
            if 0 <= j < len(glyphs) and glyphs[j].text[:1].isalnum() \
                    and glyphs[j].x0 <= middle <= glyphs[j].x1:
                marks.setdefault(j, []).append(mark)
                moved.add(k)
                break
    threshold = _space_threshold(
        [g for k, g in enumerate(glyphs) if k not in moved], line.size)
    out = []
    previous = None
    for k, g in enumerate(glyphs):
        if k in moved:
            continue
        if previous is not None and g.text and not _is_space(g.text) \
                and out and not _is_space(out[-1][0]) \
                and g.x0 - previous.x1 > threshold:
            out.append((" ", out[-1][1]))
        style = _style(g, line, inline)
        for ch in g.text:
            out.append((ch, style))
        for mark in marks.get(k, ()):
            out.append((mark, style))
        if g.text:
            previous = g
    return out


def _space_threshold(glyphs, size):
    """The gap past which a space stands between two glyphs of a line: the
    word break, unless every word the word break finds is one character --
    letter-spaced text -- when it is the narrowest gap between them times
    :data:`WIDE_SPACING_MUL`, at most :data:`WIDE_SPACING` (poppler's
    ``TextLine::coalesce``)."""
    word_break = WORD_BREAK * size
    # [first glyph, last glyph, character count]: a glyph of several
    # characters (a ligature; a word an OCR engine placed as one unit)
    # counts each, as poppler's word length does (``TextWord::len``).
    words = []
    after_space = False
    for g in glyphs:
        if not g.text:
            continue
        if _is_space(g.text):
            after_space = True
            continue
        if words and not after_space \
                and g.x0 - words[-1][1].x1 <= word_break:
            words[-1][1] = g
            words[-1][2] += len(g.text)
        else:
            words.append([g, g, len(g.text)])
        after_space = False
    if len(words) < 2 or any(count > 1 for _a, _b, count in words):
        return word_break
    narrowest = min(b[0].x0 - a[1].x1 for a, b in zip(words, words[1:]))
    return min(WIDE_SPACING_MUL * narrowest, WIDE_SPACING * size)


def _style(g, line, inline=None):
    """A glyph's style: its font's weight and slant, whether it is raised
    or lowered from its line, its language, and what ``inline`` (glyph id
    -> :class:`Inline`) says of it."""
    raise_by = line.base - g.base
    if raise_by >= RAISED * line.size:
        script = "super"
    elif -raise_by >= LOWERED * line.size:
        script = "sub"
    else:
        script = None
    font = g.glyph.font
    facts = inline.get(id(g.glyph), _PLAIN) if inline else _PLAIN
    return (bool(font.bold), bool(font.italic), script,
            facts.lang or g.glyph.lang, facts.link, facts.underline,
            facts.strike)


def direction_of(glyphs):
    """``"rtl"`` when most strong characters of ``glyphs`` are
    right-to-left, else ``"ltr"``."""
    rtl = ltr = 0
    for g in glyphs:
        for ch in g.text:
            c = bidi_class(ch)
            if c in ("R", "AL"):
                rtl += 1
            elif c == "L":
                ltr += 1
    return "rtl" if rtl > ltr else "ltr"


def _presented(text):
    """Presentation forms normalized to the letters they present."""
    if not any(0xFB00 <= ord(ch) <= 0xFDFF or 0xFE70 <= ord(ch) <= 0xFEFF
               for ch in text):
        return text
    return "".join(unicodedata.normalize("NFKC", ch)
                   if 0xFB00 <= ord(ch) <= 0xFDFF
                   or 0xFE70 <= ord(ch) <= 0xFEFF else ch for ch in text)


def _line_chars(line, direction, inline=None):
    """The line in logical order, as ``(char, style)`` pairs; and whether
    the bidirectional algorithm moved anything."""
    chars = _visual_chars(line, inline)
    text = "".join(ch for ch, _s in chars)
    if not any(bidi_class(ch) in ("R", "AL", "AN") for ch in text) \
            and direction == "ltr":
        return chars, False
    order = logical_order(text, direction)
    return [chars[i] for i in order], order != list(range(len(chars)))


class Text:
    """Styled text read from glyphs: its ``runs``, the ``glyphs`` it was
    read from and how many were ``unmapped``, whether the bidirectional
    algorithm ``reordered`` any line, how many of its lines were joined at a
    kept hyphen (``hyphens``), its ``direction``, and its ``box`` on the page
    as displayed (None when no glyph has one)."""

    __slots__ = ("runs", "glyphs", "unmapped", "reordered", "hyphens",
                 "direction", "box")

    def __init__(self):
        self.runs = []
        self.glyphs = 0
        self.unmapped = 0
        self.reordered = False
        self.hyphens = 0
        self.direction = "ltr"
        self.box = None

    @property
    def plain(self):
        return "".join(run.text for run in self.runs)


def _page_box(glyphs):
    boxes = [g.glyph.box for g in glyphs]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def text_of(line_list, direction=None, inline=None):
    """The :class:`Text` of ``line_list`` (top to bottom): each line in
    logical order, lines joined by a space -- or directly after a hyphen
    ending a word that the next line continues, the hyphen kept -- and runs
    of one style merged; ``inline`` (glyph id -> :class:`Inline`) adds what
    a tagged file's inline structure says of each glyph."""
    result = Text()
    all_glyphs = [g for line in line_list for g in line.glyphs]
    result.direction = direction or direction_of(all_glyphs)
    result.glyphs = len(all_glyphs)
    result.unmapped = sum(1 for g in all_glyphs if g.glyph.text is None)
    result.box = _page_box(all_glyphs)
    chars = []
    for line in line_list:
        line_chars, moved = _line_chars(line, result.direction, inline)
        result.reordered = result.reordered or moved
        while line_chars and _is_space(line_chars[-1][0]):
            line_chars.pop()
        while line_chars and _is_space(line_chars[0][0]):
            line_chars.pop(0)
        if not line_chars:
            continue
        if chars:
            last = chars[-1][0]
            before = chars[-2][0] if len(chars) >= 2 else ""
            if last in ("-", "\u2010", "\u00ad") and before.isalpha() \
                    and line_chars[0][0].isalpha():
                # A word continued on the next line: joined directly, a
                # soft hyphen (a break opportunity) dropped, any other kept.
                if last == "\u00ad":
                    chars.pop()
                else:
                    result.hyphens += 1
            else:
                chars.append((" ", chars[-1][1]))
        chars.extend(line_chars)
    runs = []
    for ch, style in chars:
        if _is_space(ch):
            ch = " "
            if runs and runs[-1].text.endswith(" "):
                continue
            if runs:
                style = runs[-1].style()
        if runs and runs[-1].style() == style:
            runs[-1].text += ch
        else:
            runs.append(Run(ch, *style))
    # A space ending raised, lowered, linked, underlined or struck-through
    # text, before text that is not so, is not part of it (a link does not
    # end in a space, nor a line under a word run on past it): it moves to
    # the text after it.
    for index, run in enumerate(runs[:-1]):
        following = runs[index + 1]
        marked = (run.script, run.link, run.underline, run.strike)
        if run.text.endswith(" ") and any(marked) and marked != (
                following.script, following.link, following.underline,
                following.strike):
            run.text = run.text[:-1]
            following.text = " " + following.text
    for run in runs:
        run.text = unicodedata.normalize("NFC", _presented(run.text))
    result.runs = [run for run in runs if run.text]
    return result


def assemble(page_glyphs, direction=None, inline=None):
    """The :class:`Text` of a set of glyphs (``pdf_content.PageGlyph``, one
    page's): read in the frame of their most common orientation -- glyphs
    of others after, each orientation its own lines -- line by line
    (``inline``: as :func:`text_of`)."""
    groups = {}
    for g in page_glyphs:
        groups.setdefault(_orientation(g), []).append(g)
    ordered = sorted(groups.items(), key=lambda item: -len(item[1]))
    all_lines = []
    for angle, members in ordered:
        all_lines.extend(lines(fragments(members, _frame(angle))))
    return text_of(all_lines, direction, inline)


# -- page layout ------------------------------------------------------------

# A prose column's lines carry at least this many words, at the median.
PROSE_WORDS = 4


# The kinds of block a page is read into: those holding text, a figure,
# and those holding other blocks (``Block.children``).
TEXT_KINDS = ("paragraph", "heading", "list_item", "note", "code")
CONTAINER_KINDS = ("list", "list_item", "table", "table_row", "table_cell",
                   "quotation")


class Block:
    """One block a page was read into, in reading order: its ``kind``
    (:data:`TEXT_KINDS`, ``"figure"`` or :data:`CONTAINER_KINDS` -- a list
    item holds its text, or blocks), the ``basis`` it was read on
    (``"layout"``, or ``"tagged"`` from a file's declared structure), its
    ``page`` and ``box`` (displayed-page points), its ``text`` (a
    :class:`Text`; None for a figure or a container), its ``children``
    (a container's blocks), the heading ``level``, a list item's ``marker``
    and whether a list is ``ordered``, a table cell's ``row_span`` and
    ``col_span`` and whether a row is a ``header``, the ``table`` (an index,
    for a cell of a detected table, with its ``row`` and ``column``), the
    notes attached to it (``notes``: each a ``(run index, note block,
    marker)``, the run being its reference), a figure's ``image``
    (``pdf_content.PageImage``), its ``images`` (a tagged figure's) and
    ``alt`` text, and the ``glyphs`` it was read from when it has no text
    of its own (a figure's)."""

    __slots__ = ("kind", "basis", "page", "page_height", "box", "text",
                 "children", "level", "marker", "ordered", "row_span",
                 "col_span", "header", "table", "row", "column", "notes",
                 "image", "images", "alt", "glyphs", "size", "lines")

    def __init__(self, kind, page, box, text=None, lines=(), size=0.0,
                 image=None, page_height=0.0, basis="layout"):
        self.kind = kind
        self.basis = basis
        self.page = page
        self.page_height = page_height
        self.box = box
        self.text = text
        self.lines = list(lines)
        self.size = size
        self.image = image
        self.images = []
        self.alt = None
        self.glyphs = 0
        self.children = []
        self.level = None
        self.marker = None
        self.ordered = None
        self.row_span = None
        self.col_span = None
        self.header = False
        self.table = None
        self.row = None
        self.column = None
        self.notes = []


class LayoutResult:
    """What :func:`layout_pages` read: its ``blocks`` in reading order,
    and per page number the glyphs left out as page ``furniture``, the
    ``outside`` glyphs (not on the displayed page) and ``artifacts``
    (marked so), the pages with no text (``empty_pages``), the ``tables``
    detected (each ``(page, rows, columns)``), the lines the bidirectional
    algorithm reordered, and the ``body_size``."""

    __slots__ = ("blocks", "furniture", "outside", "artifacts",
                 "empty_pages", "tables", "body_size")

    def __init__(self):
        self.blocks = []
        self.furniture = {}
        self.outside = {}
        self.artifacts = {}
        self.empty_pages = []
        self.tables = []
        self.body_size = 0.0


class _Atom:
    """A unit the whitespace cuts divide: a text fragment, an image or a
    block of another orientation, by its box in the page's frame."""

    __slots__ = ("x0", "x1", "y0", "y1", "fragment", "image", "block")

    def __init__(self, x0, x1, y0, y1, fragment=None, image=None,
                 block=None):
        self.x0, self.x1, self.y0, self.y1 = x0, x1, y0, y1
        self.fragment = fragment
        self.image = image
        self.block = block


def _box_in_frame(box, frame):
    dx, dy, nx, ny = frame
    corners = ((box[0], box[1]), (box[2], box[1]), (box[0], box[3]),
               (box[2], box[3]))
    xs = [px * dx + py * dy for px, py in corners]
    ys = [px * nx + py * ny for px, py in corners]
    return min(xs), max(xs), min(ys), max(ys)


def _median(values):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _text_size(atoms):
    sizes = [a.fragment.size for a in atoms if a.fragment is not None]
    return _median(sizes) if sizes else 0.0


def _x_cuts(atoms):
    """The gutters running the region's whole height, at least
    :data:`COLUMN_SPACING` wide, between columns that stand side by side --
    a line of one beside a line of the next, their baselines within
    :data:`INTRA_LINE` -- beside two lines or more: the columns they divide,
    left to right."""
    size = _text_size(atoms)
    if size <= 0.0:
        return []
    bases = sorted(a.fragment.base for a in atoms if a.fragment is not None)
    if all(b - bases[0] <= INTRA_LINE * size for b in bases):
        return []
    ordered = sorted(atoms, key=lambda a: a.x0)
    parts = [[ordered[0]]]
    reach = ordered[0].x1
    for a in ordered[1:]:
        if a.x0 - reach >= COLUMN_SPACING * size:
            parts.append([a])
        else:
            parts[-1].append(a)
        reach = max(reach, a.x1)
    if len(parts) < 2:
        return []
    # A run of list markers standing apart from the text they mark is not a
    # column: it joins the text beside it (to its right, or to its left
    # when it is the last part, as in right-to-left text).
    for index in range(len(parts) - 1, -1, -1):
        if len(parts) > 1 and _is_marker_column(parts[index]):
            into = index + 1 if index + 1 < len(parts) else index - 1
            parts[into].extend(parts.pop(index))
    merged = [parts[0]]
    for part in parts[1:]:
        if _side_by_side(merged[-1], part, size):
            merged.append(part)
        else:
            merged[-1].extend(part)
    return merged if len(merged) > 1 else []


def _is_marker_column(part):
    """Whether every atom of ``part`` is a lone list marker: a bullet or an
    enumerator."""
    for atom in part:
        if atom.fragment is None:
            return False
        text = "".join(g.text for g in atom.fragment.glyphs).strip()
        if not (text in _BULLETS or ENUMERATOR.match(text)):
            return False
    return True


def _side_by_side(left, right, size):
    """Whether a line of ``left`` stands beside a line of ``right``."""
    left_bases = sorted(a.fragment.base for a in left
                        if a.fragment is not None)
    for a in right:
        if a.fragment is None:
            continue
        at = bisect.bisect_left(left_bases, a.fragment.base - INTRA_LINE *
                                size)
        if at < len(left_bases) and abs(left_bases[at] - a.fragment.base) \
                <= INTRA_LINE * size:
            return True
    return False


def _y_cuts(atoms):
    """The gaps across the region that separate blocks, top to bottom: a
    gap beside an image or another orientation's block, or between lines
    more than :data:`LINE_SPACING` apart or of sizes differing by more than
    :data:`BLOCK_SIZE_DELTA`."""
    ordered = sorted(atoms, key=lambda a: a.y0)
    bands = [[ordered[0]]]
    reach = ordered[0].y1
    for a in ordered[1:]:
        if a.y0 > reach and _separates(bands[-1], a, ordered):
            bands.append([a])
        else:
            bands[-1].append(a)
        reach = max(reach, a.y1)
    return bands if len(bands) > 1 else []


def _separates(above, first_below, ordered):
    lowest = max(above, key=lambda a: a.y1)
    if lowest.fragment is None or first_below.fragment is None:
        return True
    text_above = [a.fragment for a in above if a.fragment is not None]
    upper = max(text_above, key=lambda f: f.base)
    below = [a.fragment for a in ordered
             if a.fragment is not None and a.y0 >= first_below.y0]
    lower = min(below, key=lambda f: f.base)
    size = max(upper.size, lower.size)
    if lower.base - upper.base > LINE_SPACING * size:
        return True
    if abs(upper.size - lower.size) > BLOCK_SIZE_DELTA * size:
        return True
    # A line of one fragment meeting a line divided by a gutter (a table's
    # row, columns beginning) changes the block's structure.
    return (_fragments_on(text_above, upper) == 1) != \
        (_fragments_on(below, lower) == 1)


def _fragments_on(frags, line):
    """How many of ``frags`` stand on ``line``'s baseline."""
    return sum(1 for f in frags if abs(f.base - line.base) <=
               INTRA_LINE * max(f.size, line.size))


def _words(line):
    return len([w for w in "".join(g.text for g in line.glyphs).split()
                if w]) if any(_is_space(g.text) for g in line.glyphs) \
        else len(_visual_words(line))


def _visual_words(line):
    words = []
    for ch, _style in _visual_chars(line):
        if _is_space(ch):
            words.append("")
        elif words:
            words[-1] += ch
        else:
            words.append(ch)
    return [w for w in words if w]


def _undivided_groups(bands):
    """``bands`` (a region's Y cuts) grouped at the edges of each band of
    two lines or more that no gutter divides, consecutive other bands kept
    together; empty when no band is such a block."""
    undivided = [_line_count(band) >= 2 and not _x_cuts(band)
                 for band in bands]
    if not any(undivided):
        return []
    groups = []
    for band, alone in zip(bands, undivided):
        if alone or not groups or groups[-1][1]:
            groups.append([list(band), alone])
        else:
            groups[-1][0].extend(band)
    return [group for group, _alone in groups]


def _line_count(part):
    """How many lines the fragments of ``part`` stand on."""
    frags = [a.fragment for a in part if a.fragment is not None]
    return len(lines(frags)) if frags else 0


def _is_prose(part):
    """Whether a column holds running text: at least two lines, which at
    the median reach :data:`PROSE_FILL` of its width and carry
    :data:`PROSE_WORDS` words."""
    frags = [a.fragment for a in part if a.fragment is not None]
    if not frags:
        return True
    part_lines = lines(frags)
    if len(part_lines) < 2:
        return False
    width = (max(line.x1 for line in part_lines) -
             min(line.x0 for line in part_lines))
    if width <= 0.0:
        return False
    fill = _median([(line.x1 - line.x0) / width for line in part_lines])
    words = _median([_words(line) for line in part_lines])
    return fill >= PROSE_FILL and words >= PROSE_WORDS


def _table_rows(parts):
    """A region's columns read as a table: rows of baselines shared across
    columns, each row's cells ``(column index, lines)``; None unless at
    least two rows hold cells in two or more columns."""
    entries = []
    for column, part in enumerate(parts):
        frags = [a.fragment for a in part if a.fragment is not None]
        for line in lines(frags):
            entries.append((line.base, column, line))
    entries.sort(key=lambda e: e[0])
    rows = []
    for base, column, line in entries:
        if rows and abs(base - rows[-1][0]) <= INTRA_LINE * line.size:
            rows[-1][1].setdefault(column, []).append(line)
        else:
            rows.append([base, {column: [line]}])
    shared = sum(1 for _base, cells in rows if len(cells) >= 2)
    if shared < 2:
        return None
    return [sorted(cells.items()) for _base, cells in rows]


class _PageReader:
    """One page read into blocks (see the module documentation)."""

    def __init__(self, number, height, result):
        self.number = number
        self.height = height
        self.result = result
        # The page's fragments in its main orientation, outside detected
        # tables: what a column's measure is read from.
        self.column_lines = []

    def read(self, frame, dominant, others, images):
        """Read the page from its fragments in its dominant orientation's
        ``frame``, the ``(angle, fragments)`` of its ``others``, and its
        ``images``: its blocks in reading order."""
        direction = direction_of([g for f in dominant for g in f.glyphs])
        self.column_lines = list(dominant)
        atoms = [_Atom(f.x0, f.x1, f.y0, f.y1, fragment=f)
                 for f in dominant]
        for image in images:
            x0, x1, y0, y1 = _box_in_frame(image.box, frame)
            atoms.append(_Atom(x0, x1, y0, y1, image=image))
        for _angle, frags in others:
            for block in self.leaf_blocks(frags, [], None):
                x0, x1, y0, y1 = _box_in_frame(block.box, frame)
                atoms.append(_Atom(x0, x1, y0, y1, block=block))
        blocks = []
        stack = [atoms] if atoms else []
        while stack:
            region = stack.pop()
            if len(region) > 1:
                columns = _x_cuts(region)
                if columns:
                    rows = None
                    if not all(_is_prose(part) for part in columns):
                        # A block of several lines above or below that the
                        # gutter does not divide (a paragraph over a table):
                        # the gutter belongs to part of the region only.
                        # The region is divided across first, at the edges
                        # of each such block, the bands between them kept
                        # together.
                        groups = _undivided_groups(_y_cuts(region))
                        if groups:
                            stack.extend(reversed(groups))
                            continue
                        rows = _table_rows(columns)
                    if rows is not None:
                        blocks.extend(self.table_blocks(rows, len(columns),
                                                        direction))
                        continue
                    if direction == "rtl":
                        columns.reverse()
                    stack.extend(reversed(columns))
                    continue
                bands = _y_cuts(region)
                if bands:
                    stack.extend(reversed(bands))
                    continue
            frags = [a.fragment for a in region if a.fragment is not None]
            extra = [a for a in region if a.fragment is None]
            blocks.extend(self.leaf_blocks(frags, extra, direction))
        return blocks

    def leaf_blocks(self, frags, extra, direction):
        """The blocks of a region no cut divides: its lines as paragraphs,
        and its images and other orientations' blocks where they stand."""
        out = []
        measure = None
        if frags and self.column_lines:
            left = min(f.x0 for f in frags)
            right = max(f.x1 for f in frags)
            reach = [f.x1 for f in self.column_lines
                     if f.x0 < right and f.x1 > left]
            measure = max(reach) if reach else None
        for group in _paragraphs(lines(frags), measure) if frags else []:
            text = text_of(group, direction)
            if not text.runs:
                continue
            size = _median([line.size for line in group])
            block = Block("paragraph", self.number, text.box, text=text,
                          lines=group, size=size, page_height=self.height)
            _mark_list_item(block)
            out.append((group[0].y0, block))
        for atom in extra:
            if atom.image is not None:
                out.append((atom.y0, Block("figure", self.number,
                                           atom.image.box, image=atom.image,
                                           page_height=self.height)))
            else:
                out.append((atom.y0, atom.block))
        out.sort(key=lambda item: item[0])
        return [block for _y, block in out]

    def table_blocks(self, rows, columns, direction):
        index = len(self.result.tables)
        self.result.tables.append((self.number, len(rows), columns))
        out = []
        for r, cells in enumerate(rows):
            if direction == "rtl":
                cells = list(reversed(cells))
            for column, cell_lines in cells:
                text = text_of(sorted(cell_lines,
                                      key=lambda line: line.base),
                               direction)
                if not text.runs:
                    continue
                block = Block("paragraph", self.number, text.box,
                              text=text, lines=cell_lines,
                              size=_median([line.size
                                            for line in cell_lines]),
                              page_height=self.height)
                block.table, block.row, block.column = index, r, column
                out.append(block)
        return out


def _paragraphs(line_list, measure=None):
    """Lines of one block split into paragraphs: at a list marker, at a
    first-line indent of :data:`COLUMN_SPACING`, after a line broken where
    nothing made it break -- the next line's first word would have fit
    after it, within the ``measure`` (the right edge of the lines its
    column holds; the block's widest line when not given) -- at a change of
    size past :data:`BLOCK_SIZE_DELTA` or a gap past :data:`LINE_SPACING`."""
    if not line_list:
        return []
    left = min(line.x0 for line in line_list)
    right = max(line.x1 for line in line_list)
    if measure is not None:
        right = max(right, measure)
    directions = [direction_of(line.glyphs) for line in line_list]
    groups = [[line_list[0]]]
    hanging = _marker_text_start(line_list[0])
    for k in range(1, len(line_list)):
        previous, line = line_list[k - 1], line_list[k]
        rtl = directions[k] == "rtl"
        # A right-to-left line starts at the block's right edge and is
        # indented, and broken, from there.
        start = right - line.x1 if rtl else line.x0 - left
        room = (previous.x0 - left) if rtl else (right - previous.x1)
        marker_start = _marker_text_start(line)
        new = False
        if directions[k] != directions[k - 1]:
            new = True
        elif marker_start is not None:
            new = True
        elif hanging is not None and abs(line.x0 - hanging) <= \
                0.5 * line.size:
            new = False
        elif start >= COLUMN_SPACING * line.size:
            new = True
        elif _first_word_width(line, rtl) + WORD_BREAK * line.size < room:
            new = True
        elif abs(line.size - previous.size) > BLOCK_SIZE_DELTA * \
                max(line.size, previous.size):
            new = True
        elif line.base - previous.base > \
                LINE_SPACING * max(line.size, previous.size):
            new = True
        if new:
            groups.append([line])
            hanging = marker_start
        else:
            groups[-1].append(line)
    return groups


def _first_word_width(line, rtl=False):
    """How far a line's first word runs from where the line starts -- its
    left end, or its right end when ``rtl`` -- to the first space or gap of
    :data:`WORD_BREAK`."""
    glyphs = [g for g in line.glyphs if g.text]
    if rtl:
        glyphs.reverse()
    edge = None
    for g in glyphs:
        if _is_space(g.text):
            break
        if edge is not None:
            gap = (edge - g.x1) if rtl else (g.x0 - edge)
            if gap > WORD_BREAK * line.size:
                break
        edge = g.x0 if rtl else g.x1
    if edge is None:
        return 0.0
    return (line.x1 - edge) if rtl else (edge - line.x0)


def _marker_text_start(line):
    """Where the text after a list marker begins on a line that opens with
    one -- a bullet or an enumerator standing alone before a gap -- or
    None."""
    words = []
    for g in line.glyphs:
        if not g.text or _is_space(g.text):
            if words:
                words[-1][2] = True
            continue
        if words and not words[-1][2] and \
                g.x0 - words[-1][1].x1 <= WORD_BREAK * line.size:
            words[-1][1] = g
            words[-1][3] += g.text
        else:
            words.append([g, g, False, g.text])
    if len(words) < 2:
        return None
    first = words[0][3]
    if first in _BULLETS or ENUMERATOR.match(first):
        return words[1][0].x0
    return None


def _mark_list_item(block):
    """A paragraph whose first line opens with a marker is a list item:
    the marker leaves its text and becomes its ``marker``."""
    if _marker_text_start(block.lines[0]) is None:
        return
    runs = block.text.runs
    plain = block.text.plain.lstrip()
    marker = plain.split(None, 1)[0] if plain else ""
    if not marker or not (marker in _BULLETS or ENUMERATOR.match(marker)):
        return
    remove = len(block.text.plain) - len(plain) + len(marker)
    while remove and runs:
        if len(runs[0].text) <= remove:
            remove -= len(runs[0].text)
            runs.pop(0)
        else:
            runs[0].text = runs[0].text[remove:]
            remove = 0
    if runs:
        runs[0].text = runs[0].text.lstrip()
        if not runs[0].text:
            runs.pop(0)
    block.kind = "list_item"
    block.marker = marker
    block.ordered = bool(ENUMERATOR.match(marker))


def _prepare(glyphs, frame_cache):
    """A page's ``glyphs`` read for layout: ``(frame, fragments)`` of its
    most common orientation, and the ``(angle, fragments)`` of each
    other."""
    groups = {}
    for g in glyphs:
        groups.setdefault(_orientation(g), []).append(g)
    if not groups:
        return _frame(0), [], []
    ordered = sorted(groups.items(), key=lambda item: -len(item[1]))
    angle = ordered[0][0]
    frame = frame_cache.setdefault(angle, _frame(angle))
    dominant = fragments(ordered[0][1], frame)
    others = [(a, fragments(gs, frame_cache.setdefault(a, _frame(a))))
              for a, gs in ordered[1:]]
    return frame, dominant, others


def _furniture_key(fragment):
    text = "".join(g.text for g in fragment.glyphs).strip().lower()
    return re.sub(r"[0-9]+", "#", " ".join(text.split()))


def layout_pages(pages):
    """Reconstruct ``pages`` -- ``(number, pdf_content.PageText)`` pairs, in
    order -- from geometry alone: a :class:`LayoutResult`."""
    result = LayoutResult()
    frame_cache = {}
    prepared = []
    for number, page in pages:
        kept = []
        for g in page.glyphs:
            if g.outside:
                result.outside[number] = result.outside.get(number, 0) + 1
            elif g.artifact:
                result.artifacts[number] = \
                    result.artifacts.get(number, 0) + 1
            else:
                kept.append(g)
        frame, dominant, others = _prepare(kept, frame_cache)
        images = [i for i in page.images if not i.outside and not i.artifact]
        prepared.append((number, page, [frame, dominant, others, images]))
        if not kept:
            result.empty_pages.append(number)
    # Page furniture: the first or last line of a page that repeats on at
    # least two pages and half of them, or is a page number alone.
    seen = {}
    edges = {}
    for number, page, (frame, dominant, others, images) in prepared:
        edges[number] = _edge_fragments(dominant)
        for f in edges[number]:
            seen.setdefault(_furniture_key(f), set()).add(number)
    many = len(prepared) >= 2
    repeated = {key for key, numbers in seen.items()
                if key and len(numbers) >= 2
                and len(numbers) * 2 >= len(prepared)}
    sizes = {}
    for number, page, item in prepared:
        kept = []
        edge = edges[number]
        for f in item[1]:
            key = _furniture_key(f)
            if any(f is e for e in edge) and (key in repeated or (
                    many and key and _PAGE_NUMBER.match(key))):
                result.furniture[number] = \
                    result.furniture.get(number, 0) + len(f.glyphs)
                continue
            kept.append(f)
            for g in f.glyphs:
                key_size = round(g.size * 2) / 2
                sizes[key_size] = sizes.get(key_size, 0) + 1
        item[1] = kept
    result.body_size = max(sizes.items(), key=lambda kv: (kv[1], -kv[0]))[0] \
        if sizes else 0.0
    for number, page, item in prepared:
        result.blocks.extend(
            _PageReader(number, page.height, result).read(*item))
    _headings(result)
    _notes(result)
    return result


def _edge_fragments(frags):
    """The fragments of a page's first and last lines that stand apart
    from the rest -- the next line further away than :data:`LINE_SPACING`
    and than the page's lines are from each other, at the median -- on a
    page of three lines or more (an edge line needs a body to stand apart
    from)."""
    if not frags:
        return []
    size = _median([f.size for f in frags])
    bases = []
    for base in sorted(f.base for f in frags):
        if not bases or base - bases[-1] > INTRA_LINE * size:
            bases.append(base)
    if len(bases) < 3:
        return []
    apart = max(LINE_SPACING * size,
                _median([b - a for a, b in zip(bases, bases[1:])]))
    out = []
    if bases[1] - bases[0] > apart:
        out.extend(f for f in frags
                   if abs(f.base - bases[0]) <= INTRA_LINE * size)
    if bases[-1] - bases[-2] > apart:
        out.extend(f for f in frags
                   if abs(f.base - bases[-1]) <= INTRA_LINE * size)
    return out


def _headings(result):
    """A paragraph of at most :data:`HEADING_LINES` lines set larger than
    the body text by more than :data:`BLOCK_SIZE_DELTA` is a heading,
    ranked by size (level 1 the largest), at most level 6."""
    body = result.body_size
    if body <= 0.0:
        return
    candidates = [b for b in result.blocks
                  if b.kind == "paragraph" and b.table is None
                  and len(b.lines) <= HEADING_LINES
                  and b.size > body * (1.0 + BLOCK_SIZE_DELTA)]
    ranks = sorted({round(b.size * 2) / 2 for b in candidates},
                   reverse=True)
    for block in candidates:
        block.kind = "heading"
        block.level = min(6, ranks.index(round(block.size * 2) / 2) + 1)


def _notes(result):
    """Notes: on each page, the trailing paragraphs that open with a raised
    marker, or with a marker and set smaller than the body text
    (:func:`attach_notes`)."""
    body = result.body_size
    by_page = {}
    for block in result.blocks:
        by_page.setdefault(block.page, []).append(block)
    candidates = []
    for blocks in by_page.values():
        trailing = []
        for block in reversed(blocks):
            marker = None
            if block.kind == "paragraph" and block.table is None:
                marker = _opening_marker(block)
                raised = bool(block.text.runs) and \
                    block.text.runs[0].script == "super"
                if marker is not None and not raised and \
                        block.size >= body * (1.0 - BLOCK_SIZE_DELTA):
                    marker = None
            if marker is not None:
                trailing.append((block, marker))
                continue
            if block.box is not None and block.page_height and \
                    block.box[1] >= block.page_height * \
                    (1.0 - FURNITURE_BAND):
                # A line in the page's bottom band (a footer) does not end
                # the notes above it.
                continue
            break
        candidates.extend(reversed(trailing))
    attached = attach_notes(candidates, result.blocks)
    result.blocks = [b for b in result.blocks
                     if not any(b is note for note in attached)]


def attach_notes(candidates, blocks):
    """Attach each candidate ``(note block, marker)`` where a raised run of
    a text block on its page -- ``blocks``, containers searched through --
    reads its marker and is not yet a reference: the marker leaves the
    note's text, the note becomes kind ``"note"`` and the block holding the
    run records it (``Block.notes``). Returns the notes attached; a note
    that attaches nowhere is left as it was."""
    text_blocks = [b for b in walk(blocks)
                   if b.text is not None and b.kind in ("paragraph",
                                                        "heading",
                                                        "list_item")]
    attached = []
    for note, marker in candidates:
        for block in text_blocks:
            if block is note or block.page != note.page:
                continue
            index = _reference_run(block, marker)
            if index is not None:
                _strip_marker(note, marker)
                note.kind = "note"
                block.notes.append((index, note, marker))
                attached.append(note)
                break
    return attached


def walk(blocks):
    """Every block of ``blocks`` and of their containers, in order."""
    stack = list(reversed(blocks))
    while stack:
        block = stack.pop()
        yield block
        stack.extend(reversed(block.children))


def _opening_marker(block):
    runs = block.text.runs
    if not runs:
        return None
    first = runs[0]
    token = first.text.strip().split(None, 1)[0] if first.text.strip() \
        else ""
    if first.script == "super" and _NOTE_MARKER.match(first.text.strip()):
        return first.text.strip()
    if token and _NOTE_MARKER.match(token):
        return token
    return None


def _reference_run(block, marker):
    for index, run in enumerate(block.text.runs):
        if run.script == "super" and run.text.strip() == marker and \
                not any(n[0] == index for n in block.notes):
            return index
    return None


def _strip_marker(note, marker):
    runs = note.text.runs
    remove = len(marker)
    while runs and runs[0].text[:1].isspace():
        runs[0].text = runs[0].text.lstrip()
        if not runs[0].text:
            runs.pop(0)
    while remove and runs:
        if len(runs[0].text) <= remove:
            remove -= len(runs[0].text)
            runs.pop(0)
        else:
            runs[0].text = runs[0].text[remove:]
            remove = 0
    if runs:
        runs[0].text = runs[0].text.lstrip()
        if not runs[0].text:
            runs.pop(0)


def group_lists(blocks):
    """Layout's list items gathered into lists: each run of consecutive
    items whose markers are of one kind (ordered or not) becomes one
    ``"list"`` block holding them; every other block stands as it was."""
    out = []
    for block in blocks:
        if block.kind == "list_item" and out and out[-1].kind == "list" \
                and out[-1].ordered == block.ordered \
                and out[-1].basis == block.basis:
            out[-1].children.append(block)
            continue
        if block.kind == "list_item":
            container = Block("list", block.page, block.box,
                              page_height=block.page_height,
                              basis=block.basis)
            container.ordered = block.ordered
            container.children.append(block)
            out.append(container)
            continue
        out.append(block)
    return out
