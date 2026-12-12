"""monolith_core.pdf_content -- what a PDF page shows, positioned (Qt-free).

A page's content stream (ISO 32000-1, 7.8.2) is interpreted -- never
rendered, and nothing in it is run -- into a :class:`PageText`: every glyph
it shows, each with its Unicode text (``pdf_fonts``), its box on the page as
displayed, its font, size and baseline -- from its origin to where its own
displacement ends -- and the marked content it stands in;
and every image it paints, by its box. That is what text and structure are
reconstructed from.

The interpretation follows the standard: the graphics state stack and the
current transformation matrix (8.4.2, 8.3.4); the text state -- character and
word spacing, horizontal scaling, leading, font and size, rendering mode,
rise (9.3) -- the text object and its matrices (9.4); every text-showing
operator, a glyph's displacement as 9.4.4 states it (the glyph's width less
any ``TJ`` adjustment, times the size, plus character spacing, plus word
spacing for a single-byte code 32, times the horizontal scaling -- or
vertically, in a vertical font); form XObjects run in their own graphics
state with their ``/Matrix`` and resources (8.10), at most
``ImportLimits.max_pdf_form_depth`` deep and never through a form already
open; image XObjects and inline images located by the unit square their
matrix maps (8.9) -- an inline image's data skipped by its structure, never
decoded; marked content (14.6) giving each glyph its marked-content
identifier (``/MCID``), its replacement text (``/ActualText``, which then
stands for the glyphs it covers), its language (``/Lang``) and whether it is
an artifact (``/Artifact``); a glyph in rendering mode 3 or 7 (invisible) is
kept and marked so. Every operator run counts against
``ImportLimits.max_pdf_operators``.

Coordinates: a glyph's box is in points on the page as displayed -- its crop
box clipped to its media box, turned by ``/Rotate``, the origin at its
top-left corner and y increasing downward -- the frame ``pdf_probe`` measures
and a ``media_model.SourcePage`` is placed in. A glyph's box is the extent its
font gives its code (``pdf_fonts.ShownCode.extent``: its width by the font's
ascent to descent, or in a vertical font its box about its vertical origin).

The crop box bounds what a page displays (ISO 32000-1, 14.11.2): a glyph or
image whose box does not meet the displayed page is kept, marked
``outside`` -- it is in the content, but not on the page anyone sees -- and
counted (:attr:`PageText.outside`), never silently dropped.
"""

import math

from .import_limits import ImportLimitError
from .pdf_fonts import FontReader, text_string
from .pdf_objects import Keyword, Name, PdfFile, PdfRejected, Ref, String
from .pdf_objects import Parser

_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
# The number of operands each operator this interpreter acts on takes.
_ARITY = {
    b"q": 0, b"Q": 0, b"cm": 6, b"BT": 0, b"ET": 0, b"Tc": 1, b"Tw": 1,
    b"Tz": 1, b"TL": 1, b"Tf": 2, b"Tr": 1, b"Ts": 1, b"Td": 2, b"TD": 2,
    b"Tm": 6, b"T*": 0, b"Tj": 1, b"TJ": 1, b"'": 1, b'"': 3, b"Do": 1,
    b"gs": 1, b"BMC": 1, b"BDC": 2, b"EMC": 0,
}


def _multiply(a, b):
    """The matrix ``a`` then ``b`` (ISO 32000-1, 8.3.4: row vectors)."""
    return (a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
            a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
            a[4] * b[0] + a[5] * b[2] + b[4],
            a[4] * b[1] + a[5] * b[3] + b[5])


def _apply(m, x, y):
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def _numbers(values, count):
    """``values`` as ``count`` finite floats, or None."""
    if len(values) < count:
        return None
    picked = values[-count:]
    out = []
    for v in picked:
        if isinstance(v, bool) or not isinstance(v, (int, float)) \
                or not math.isfinite(v):
            return None
        out.append(float(v))
    return out


class PageGlyph:
    """One glyph a page shows: its ``text`` (None when unmapped; for a glyph
    under ``/ActualText``, that text is on the first glyph it covers and
    the others carry ``""``), its ``box`` ``(x0, y0, x1, y1)``, its
    ``baseline`` start ``(x, y)`` and its ``end`` -- that point moved by the
    glyph's own displacement, character and word spacing excluded -- in
    displayed-page points, its ``angle``
    (the baseline's direction, degrees counter-clockwise on the page), its
    font (``font`` -- a ``pdf_fonts.FontReader``) and effective ``size`` in
    points, the ``source`` of its text (``"to_unicode"``, ``"glyph_name"``,
    ``"actual_text"`` or None when unmapped -- ``pdf_fonts.ShownCode``),
    its marked-content identifier ``mcid`` (or None) and the ``stream`` that
    identifier is numbered in (the object number of the form XObject whose
    content marked it; None for the page's own content), ``lang``, and
    whether it is ``invisible``, an ``artifact`` or ``outside`` the displayed
    page; ``order`` is its place in the content stream."""

    __slots__ = ("text", "box", "baseline", "end", "angle", "font", "size",
                 "source", "mcid", "stream",
                 "lang", "invisible", "artifact", "outside", "order",
                 "vertical")

    def __init__(self, **fields):
        for name in self.__slots__:
            setattr(self, name, fields[name])


class PageImage:
    """One image a page paints: its ``box`` in displayed-page points, its
    marked-content identifier ``mcid`` (or None) and the ``stream`` it is
    numbered in (as :class:`PageGlyph`), whether it is an ``artifact``,
    whether it was ``inline``, and whether it is ``outside`` the displayed
    page."""

    __slots__ = ("box", "mcid", "stream", "artifact", "inline", "outside")

    def __init__(self, box, mcid, stream, artifact, inline, outside):
        self.box = box
        self.mcid = mcid
        self.stream = stream
        self.artifact = artifact
        self.inline = inline
        self.outside = outside


class PageText:
    """What :func:`read_page` read of one page: its displayed ``width`` and
    ``height`` in points, its ``glyphs`` and ``images`` in content order,
    ``unmapped`` (glyphs with no knowable text), ``outside`` (glyphs outside
    the displayed page), ``fonts`` (every font read, by its resource name)
    and ``problems`` (what could not be read, named)."""

    __slots__ = ("width", "height", "glyphs", "images", "unmapped", "outside",
                 "fonts", "problems")

    def __init__(self, width, height):
        self.width = width
        self.height = height
        self.glyphs = []
        self.images = []
        self.unmapped = 0
        self.outside = 0
        self.fonts = {}
        self.problems = []

    def off_page(self, box):
        """True when ``box`` does not meet the displayed page."""
        x0, y0, x1, y1 = box
        return x1 < 0 or x0 > self.width or y1 < 0 or y0 > self.height


def page_frame(pdf, attributes):
    """``(to_page, width, height)`` for a page with these inherited
    ``attributes``: the matrix from default user space to displayed-page
    points -- the box ``pdf_objects.PdfFile.displayed_box`` states, turned
    by its rotation, the origin at its top-left corner, y down -- and the
    displayed size."""
    (x0, y0, x1, y1), rotate, width, height = pdf.displayed_box(attributes)
    # Unturned, top-left origin: (x - x0, y1 - y).
    base = (1.0, 0.0, 0.0, -1.0, -x0, y1)
    if rotate == 0:
        return base, width, height
    if rotate == 90:
        # Turned a quarter clockwise: (a, b) -> (H - b, a), H the box's own
        # height -- the displayed width.
        return _multiply(base, (0.0, 1.0, -1.0, 0.0, width, 0.0)), \
            width, height
    if rotate == 180:
        return _multiply(base, (-1.0, 0.0, 0.0, -1.0, width, height)), \
            width, height
    # Turned three quarters: (a, b) -> (b, W - a), W the box's own width --
    # the displayed height.
    return _multiply(base, (0.0, -1.0, 1.0, 0.0, 0.0, height)), width, height


class _State:
    """The graphics and text state (ISO 32000-1, 8.4 and 9.3)."""

    __slots__ = ("ctm", "font", "size", "char_spacing", "word_spacing",
                 "scale", "leading", "render", "rise")

    def __init__(self, ctm):
        self.ctm = ctm
        self.font = None
        self.size = 0.0
        self.char_spacing = 0.0
        self.word_spacing = 0.0
        self.scale = 1.0
        self.leading = 0.0
        self.render = 0
        self.rise = 0.0

    def copy(self):
        other = _State(self.ctm)
        for name in self.__slots__[1:]:
            setattr(other, name, getattr(self, name))
        return other


class _Interpreter:
    """One page's content interpreted into a :class:`PageText`."""

    def __init__(self, pdf, page_text, to_page, limits):
        self.pdf = pdf
        self.page = page_text
        self.to_page = to_page
        self.limits = limits
        self.operators = 0
        self.fonts = {}
        self.order = 0

    # -- resources ------------------------------------------------------------
    def font(self, resources, name):
        fonts = self.pdf.resolve(resources.get(b"Font")) \
            if isinstance(resources, dict) else None
        reference = fonts.get(bytes(name)) if isinstance(fonts, dict) \
            else None
        key = reference if isinstance(reference, Ref) else \
            (id(resources), bytes(name))
        if key in self.fonts:
            return self.fonts[key]
        dictionary = self.pdf.resolve(reference)
        reader = None
        if isinstance(dictionary, dict):
            try:
                reader = FontReader(self.pdf, dictionary)
            except PdfRejected as ex:
                self.page.problems.append("font %s: %s"
                                          % (bytes(name).decode("latin-1"),
                                             ex))
        else:
            self.page.problems.append("font %s is not in the resources"
                                      % bytes(name).decode("latin-1"))
        self.fonts[key] = reader
        if reader is not None:
            self.page.fonts[bytes(name).decode("latin-1")] = reader
            for problem in reader.problems:
                self.page.problems.append("font %s: %s" % (reader.name,
                                                           problem))
        return reader

    # -- the run --------------------------------------------------------------
    def run(self, data, resources, state, depth, open_forms, marked,
            stream=None):
        """Interpret the content ``data`` -- the page's (``stream`` None)
        or the form XObject ``stream`` (its object number)'s."""
        parser = Parser(lambda o, n: data[o:o + n], 0)
        operands = []
        stack = []
        text_matrix = line_matrix = _IDENTITY
        while not parser.at_end():
            token = parser.value()
            if not isinstance(token, Keyword):
                operands.append(token)
                if len(operands) > 64:
                    operands = operands[-64:]
                continue
            self.operators += 1
            if self.operators > self.limits.max_pdf_operators:
                raise ImportLimitError("PDF operators", self.operators,
                                       self.limits.max_pdf_operators)
            op = bytes(token)
            if op == b"BI":
                self.inline_image(parser, state, marked)
                operands = []
                continue
            need = _ARITY.get(op)
            if need is None or len(operands) < need:
                operands = []
                continue
            args = operands[-need:] if need else []
            operands = []
            if op == b"q":
                stack.append(state.copy())
            elif op == b"Q":
                if stack:
                    state = stack.pop()
            elif op == b"cm":
                m = _numbers(args, 6)
                if m is not None:
                    state.ctm = _multiply(tuple(m), state.ctm)
            elif op == b"BT":
                text_matrix = line_matrix = _IDENTITY
            elif op == b"Tc":
                v = _numbers(args, 1)
                if v is not None:
                    state.char_spacing = v[0]
            elif op == b"Tw":
                v = _numbers(args, 1)
                if v is not None:
                    state.word_spacing = v[0]
            elif op == b"Tz":
                v = _numbers(args, 1)
                if v is not None:
                    state.scale = v[0] / 100.0
            elif op == b"TL":
                v = _numbers(args, 1)
                if v is not None:
                    state.leading = v[0]
            elif op == b"Tf":
                v = _numbers(args[1:], 1)
                if isinstance(args[0], Name) and v is not None:
                    state.font = self.font(resources, args[0])
                    state.size = v[0]
            elif op == b"Tr":
                if isinstance(args[0], int) and not isinstance(args[0], bool):
                    state.render = args[0]
            elif op == b"Ts":
                v = _numbers(args, 1)
                if v is not None:
                    state.rise = v[0]
            elif op in (b"Td", b"TD"):
                v = _numbers(args, 2)
                if v is not None:
                    if op == b"TD":
                        state.leading = -v[1]
                    line_matrix = _multiply((1.0, 0.0, 0.0, 1.0, v[0], v[1]),
                                            line_matrix)
                    text_matrix = line_matrix
            elif op == b"Tm":
                m = _numbers(args, 6)
                if m is not None:
                    text_matrix = line_matrix = tuple(m)
            elif op == b"T*":
                line_matrix = _multiply((1.0, 0.0, 0.0, 1.0, 0.0,
                                         -state.leading), line_matrix)
                text_matrix = line_matrix
            elif op in (b"Tj", b"'", b'"', b"TJ"):
                if op in (b"'", b'"'):
                    if op == b'"':
                        v = _numbers(args[:2], 2)
                        if v is not None:
                            state.word_spacing, state.char_spacing = v
                    line_matrix = _multiply((1.0, 0.0, 0.0, 1.0, 0.0,
                                             -state.leading), line_matrix)
                    text_matrix = line_matrix
                shown = args[-1]
                text_matrix = self.show(shown, op == b"TJ", state,
                                        text_matrix, marked)
            elif op == b"gs":
                self.graphics_state(resources, args[0], state)
            elif op == b"Do":
                self.do(resources, args[0], state, depth, open_forms, marked)
            elif op == b"BMC":
                marked = marked + ((bytes(args[0]) if isinstance(
                    args[0], Name) else b"", {}),)
            elif op == b"BDC":
                properties = args[1]
                if isinstance(properties, Name):
                    table = self.pdf.resolve(resources.get(b"Properties")) \
                        if isinstance(resources, dict) else None
                    properties = self.pdf.resolve(
                        table.get(bytes(properties))) \
                        if isinstance(table, dict) else None
                if not isinstance(properties, dict):
                    properties = {}
                marked = marked + ((bytes(args[0]) if isinstance(
                    args[0], Name) else b"", self.marked_properties(
                        properties, stream)),)
            elif op == b"EMC":
                if marked:
                    marked = marked[:-1]
        return state

    def marked_properties(self, properties, stream):
        """The marked-content properties this reader uses, read: ``MCID``,
        ``ActualText`` (the exact replacement for the content it marks,
        ISO 32000-1, 14.9.4) and ``Lang``, each resolved. ``/E`` -- an
        abbreviation's expansion for assistive technology (14.9.5) -- is not
        replacement text: the glyphs keep what the page shows."""
        out = {}
        mcid = self.pdf.resolve(properties.get(b"MCID"))
        if isinstance(mcid, int) and not isinstance(mcid, bool):
            out["mcid"] = mcid
            out["stream"] = stream
        for key, name in ((b"ActualText", "actual"), (b"Lang", "lang")):
            value = self.pdf.resolve(properties.get(key))
            if isinstance(value, (String, bytes)):
                out[name] = text_string(value)
        if "actual" in out:
            # The replacement text stands on the first glyph it covers.
            out["actual_pending"] = True
        return out

    def graphics_state(self, resources, name, state):
        """``gs``: of an external graphics state (8.4.5), the one entry that
        concerns text -- ``/Font``."""
        if not isinstance(name, Name) or not isinstance(resources, dict):
            return
        table = self.pdf.resolve(resources.get(b"ExtGState"))
        entry = self.pdf.resolve(table.get(bytes(name))) \
            if isinstance(table, dict) else None
        if not isinstance(entry, dict):
            return
        font = self.pdf.resolve(entry.get(b"Font"))
        if isinstance(font, list) and len(font) == 2:
            reference, size = font[0], self.pdf.resolve(font[1])
            dictionary = self.pdf.resolve(reference)
            if isinstance(dictionary, dict) and isinstance(size, (int, float)):
                key = reference if isinstance(reference, Ref) else id(entry)
                if key not in self.fonts:
                    try:
                        self.fonts[key] = FontReader(self.pdf, dictionary)
                    except PdfRejected as ex:
                        self.page.problems.append("font: %s" % ex)
                        self.fonts[key] = None
                state.font = self.fonts[key]
                state.size = float(size)

    # -- showing text ---------------------------------------------------------
    def show(self, shown, adjusted, state, text_matrix, marked):
        """Show ``shown`` (a string, or for ``TJ`` an array of strings and
        adjustments); return the text matrix after it."""
        font = state.font
        items = shown if adjusted and isinstance(shown, list) else [shown]
        for item in items:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                if font is None:
                    continue
                offset = -float(item) / 1000.0 * state.size
                if font.vertical:
                    text_matrix = _multiply((1.0, 0.0, 0.0, 1.0, 0.0,
                                             offset), text_matrix)
                else:
                    text_matrix = _multiply(
                        (1.0, 0.0, 0.0, 1.0, offset * state.scale, 0.0),
                        text_matrix)
                continue
            if not isinstance(item, (String, bytes)) or font is None:
                continue
            for code in font.codes(item):
                text_matrix = self.glyph(code, font, state, text_matrix,
                                         marked)
        return text_matrix

    def glyph(self, code, font, state, text_matrix, marked):
        """Place one glyph; return the text matrix after its displacement."""
        size = state.size
        spacing = state.char_spacing + (state.word_spacing
                                        if code.word_space else 0.0)
        rendering = (size * state.scale, 0.0, 0.0, size, 0.0, state.rise)
        to_page = _multiply(_multiply(rendering, text_matrix),
                            _multiply(state.ctm, self.to_page))
        x0, y0, x1, y1 = code.extent
        points = [_apply(to_page, x, y)
                  for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1))]
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        origin = _apply(to_page, 0.0, 0.0)
        # In a vertical font the displacement is downward (9.7.4.3).
        end = _apply(to_page, 0.0, -code.width) if font.vertical \
            else _apply(to_page, code.width, 0.0)
        along = _apply(to_page, 0.0 if font.vertical else 1.0,
                       -1.0 if font.vertical else 0.0)
        angle = math.degrees(math.atan2(-(along[1] - origin[1]),
                                        along[0] - origin[0]))
        mcid, stream, artifact = self.marked_facts(marked)
        lang = None
        text = code.text
        source = code.source
        for _tag, properties in marked:
            if "lang" in properties:
                lang = properties["lang"]
        replacing = [p for _t, p in marked if "actual" in p]
        if replacing:
            innermost = replacing[-1]
            if innermost["actual_pending"]:
                text = innermost["actual"]
                innermost["actual_pending"] = False
            else:
                text = ""
            source = "actual_text"
        elif text is None:
            self.page.unmapped += 1
        box = (min(xs), min(ys), max(xs), max(ys))
        outside = self.page.off_page(box)
        if outside:
            self.page.outside += 1
        self.page.glyphs.append(PageGlyph(
            text=text, box=box, outside=outside,
            baseline=origin, end=end, angle=angle, font=font, source=source,
            size=math.hypot(to_page[2], to_page[3]),
            mcid=mcid, stream=stream, lang=lang,
            invisible=state.render in (3, 7),
            artifact=artifact, order=self.order, vertical=font.vertical))
        self.order += 1
        if font.vertical:
            # ty = w1 * Tfs + Tc + Tw (9.4.4), w1 the vertical displacement
            # (downward, so negative): spacing shortens the advance down.
            advance = -code.width * size + spacing
            return _multiply((1.0, 0.0, 0.0, 1.0, 0.0, advance),
                             text_matrix)
        advance = (code.width * size + spacing) * state.scale
        return _multiply((1.0, 0.0, 0.0, 1.0, advance, 0.0), text_matrix)

    # -- XObjects and inline images ----------------------------------------
    def image_box(self, ctm):
        points = [_apply(_multiply(ctm, self.to_page), x, y)
                  for x, y in ((0, 0), (1, 0), (0, 1), (1, 1))]
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        return (min(xs), min(ys), max(xs), max(ys))

    def marked_facts(self, marked):
        """``(mcid, stream, artifact)`` of the marked content open: the
        innermost marked-content identifier and the stream it is numbered
        in, and whether any enclosing sequence is an artifact."""
        mcid = None
        stream = None
        artifact = False
        for tag, properties in marked:
            if tag == b"Artifact":
                artifact = True
            if "mcid" in properties:
                mcid = properties["mcid"]
                stream = properties["stream"]
        return mcid, stream, artifact

    def do(self, resources, name, state, depth, open_forms, marked):
        """``Do``: an image XObject is located by its box; a form XObject
        runs, bounded, in its own graphics state (8.10.1)."""
        if not isinstance(name, Name) or not isinstance(resources, dict):
            return
        table = self.pdf.resolve(resources.get(b"XObject"))
        reference = table.get(bytes(name)) if isinstance(table, dict) \
            else None
        if not isinstance(reference, Ref):
            return
        header = self.pdf.resolve(reference)
        if not isinstance(header, dict):
            return
        subtype = self.pdf.resolve(header.get(b"Subtype"))
        mcid, stream, artifact = self.marked_facts(marked)
        if subtype == b"Image":
            box = self.image_box(state.ctm)
            self.page.images.append(PageImage(box, mcid, stream, artifact,
                                              False,
                                              self.page.off_page(box)))
            return
        if subtype != b"Form":
            return
        if reference[0] in open_forms:
            self.page.problems.append("a form draws itself")
            return
        if depth + 1 > self.limits.max_pdf_form_depth:
            raise ImportLimitError("PDF form depth", depth + 1,
                                   self.limits.max_pdf_form_depth)
        read = self.pdf.stream(reference)
        if read is None:
            return
        form, data = read
        inner = state.copy()
        matrix = _numbers(self.pdf.resolve(form.get(b"Matrix")) or [], 6)
        if matrix is not None:
            inner.ctm = _multiply(tuple(matrix), inner.ctm)
        form_resources = self.pdf.resolve(form.get(b"Resources"))
        if not isinstance(form_resources, dict):
            form_resources = resources
        self.run(data, form_resources, inner, depth + 1,
                 open_forms | {reference[0]}, marked, reference[0])

    def inline_image(self, parser, state, marked):
        """``BI`` ... ``ID`` data ``EI``: the image's dictionary read, its
        data skipped by its structure (8.9.7), its box recorded."""
        entries = {}
        key = None
        while True:
            token = parser.value()
            if isinstance(token, Keyword) and bytes(token) == b"ID":
                break
            if key is None:
                if not isinstance(token, Name):
                    raise PdfRejected("PDF inline image is malformed")
                key = bytes(token)
            else:
                entries[key] = token
                key = None
        length = entries.get(b"L", entries.get(b"Length"))
        parser.inline_image_data(length if isinstance(length, int)
                                 and not isinstance(length, bool) else None)
        mcid, stream, artifact = self.marked_facts(marked)
        box = self.image_box(state.ctm)
        self.page.images.append(PageImage(box, mcid, stream, artifact, True,
                                          self.page.off_page(box)))


def read_document(window, total_size, limits, pages=None):
    """Read the PDF read through ``window`` (``total_size`` bytes; see
    ``pdf_objects``): yield ``(number, page_text, refusal)`` for each of its
    pages -- every page, or those whose 1-based numbers ``pages`` holds -- in
    document order: its :class:`PageText`, or None and why the page is not
    read (a :class:`pdf_objects.PdfRejected` message: one page's damage
    refuses that page alone). A file not accepted as a whole raises
    :class:`pdf_objects.PdfRejected` (``PdfEncrypted`` when encrypted); a
    budget exceeded raises :class:`import_limits.ImportLimitError`."""
    pdf = PdfFile(window, int(total_size), limits)
    for number, attributes, page in pdf.pages():
        if pages is not None and number not in pages:
            continue
        try:
            page_text = read_page(pdf, attributes, page, limits)
        except PdfRejected as refusal:
            yield number, None, str(refusal)
            continue
        yield number, page_text, None


def read_page(pdf, attributes, page, limits):
    """The :class:`PageText` of the page dictionary ``page`` of ``pdf`` (a
    ``pdf_objects.PdfFile``), whose inherited page attributes are
    ``attributes`` (``PdfFile.pages``), under ``limits``."""
    to_page, width, height = page_frame(pdf, attributes)
    result = PageText(width, height)
    resources = pdf.resolve(attributes.get(b"Resources"))
    if not isinstance(resources, dict):
        resources = {}
    interpreter = _Interpreter(pdf, result, to_page, limits)
    interpreter.run(pdf.page_contents(page), resources,
                    _State(_IDENTITY), 0, frozenset(), ())
    return result
