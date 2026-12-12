"""
Script characters in the export (monolith_qt) -- the characters pdflatex
cannot set, set in the PDF exactly as the canvas draws them.

The canvas measures and paints every glyph on its own, through Qt, with the
metrics its ``MetricsRouter`` gives the glyph; a character the face has no
glyph for is drawn by Qt's font fallback in another installed font. The
export must reproduce that, not guess at it: :class:`ScriptSetter` asks Qt
which face the canvas's own face draws the character with (``QTextLayout``'s
glyph run holds the font it actually used), and the canvas's own advance for
it (``measure_pt`` -- the width the FlowEngine placed the next glyph by).
Each such character is set on its own, in that face, in a box exactly that
wide: its position in the PDF is the canvas's by construction, and XeTeX
shapes nothing the canvas drew apart.

Units: the canvas's points are PostScript points, so a width is written in
``bp``. A character the canvas does not lay out (``size_pt`` None: text with
no canvas geometry, such as a bibliography entry) is set in its face at its
natural width.

Each face is loaded with XeTeX's own ``\\font`` primitive, at the size the
character is set at, by the face's PostScript name -- the name the font
itself states for that one face (name 6 of its ``name`` table, which
OpenType requires), the same on every platform Qt runs on, and a name XeTeX
finds a face by. The face's family name is not: it is the name Qt's
platform gives the face, and platforms differ -- on Windows Qt names the
12 pt Latin Modern cut "Latin Modern Roman 12", which no font states and
XeTeX cannot load, while its offscreen platform names the same face "Latin
Modern Roman". XeTeX's optical-size selection is turned off for it
(``/S=0``): XeTeX otherwise exchanges a face carrying OpenType optical-size
data (the ``size`` feature) for the member of its family whose size range
holds the size it is set at -- the 10 pt Latin Modern cut asked for at
12 pt is set in the 12 pt cut -- and the character would not be set in the
face the canvas drew. A bold glyph's face is the bold face Qt drew it in,
so it needs no bold option. A face that states no PostScript name -- a Type 1
font, which has no ``name`` table, and which Qt and XeTeX each find through
fontconfig, so by the same family name -- is named by its family, in bold
(``/B``) for a bold glyph. So the xelatex path needs no fontspec and keeps
pdflatex's own fonts for every other character. The fonts the export used
are declared on ONE preamble line -- the line :data:`FONT_LINE` marks, which
``export_pdf_command`` writes into the xelatex font block and
:meth:`ScriptSetter.declare` fills once the whole source is built -- so no
line of the source moves. A character with no canvas size loads its face
where it is set, at the size in effect there.

The fixed-width spaces (``fixed_spaces.FIXED_SPACES``: the en and em spaces,
the thin space and their kind) are set here too, on either engine and with no
face: each is a ``\\hspace*`` of exactly the advance the canvas measures for
it, so the text after it lands where the canvas put it and a document holding
one stays on pdflatex.
"""

import struct

from PySide6.QtGui import QTextLayout

from monolith_core.fixed_spaces import FIXED_SPACES, NO_BREAK_FIXED_SPACES


# The xelatex preamble line the export fills with the script fonts it used.
FONT_LINE = "% monolith-script-fonts\n"
_SIZE_FOR_FAMILY_PT = 12.0

# The PostScript name's entry in a font's ``name`` table (OpenType ``name``:
# name ID 6), and the records that may state it, in the order read: the
# Windows platform's Unicode encodings (BMP, full repertoire, symbol), then
# the Macintosh platform's Roman -- the two platforms OpenType requires it
# on, with the same string.
_POSTSCRIPT_NAME_ID = 6
_NAME_RECORDS = (
    ((3, 1), "utf-16-be"),
    ((3, 10), "utf-16-be"),
    ((3, 0), "utf-16-be"),
    ((1, 0), "mac_roman"),
)
# The characters a PostScript name may not hold (OpenType ``name``, name ID
# 6: printable ASCII but these ten), and those XeTeX's font name may not
# hold: ``"`` ends the quoted name, ``:`` begins its features.
_NOT_POSTSCRIPT = frozenset("[](){}<>/%")
_NOT_XETEX = frozenset('":')


def _command_name(index):
    """A TeX-safe, collision-free command name for the ``index``-th font:
    ``monoscript`` and the index in letters (a, b, ..., z, ba, ...)."""
    letters = []
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters.append("abcdefghijklmnopqrstuvwxyz"[rest])
    return "monoscript" + "".join(reversed(letters))


def _postscript_name(raw_font):
    """The PostScript name ``raw_font``'s face states (its ``name`` table's
    name 6, read from the first of :data:`_NAME_RECORDS` that holds it), or
    None when it states none: no ``name`` table (a Type 1 font), or no such
    record that can be read. The table's bounds are checked; a record
    reaching past them, or whose string its encoding does not decode, is
    passed over."""
    table = bytes(raw_font.fontTable("name"))
    if len(table) < 6:
        return None
    _format, count, strings = struct.unpack(">HHH", table[:6])
    stated = {}
    for index in range(count):
        start = 6 + 12 * index
        if start + 12 > len(table):
            break
        platform, encoding, _language, name_id, length, offset = \
            struct.unpack(">HHHHHH", table[start:start + 12])
        if name_id != _POSTSCRIPT_NAME_ID or (platform, encoding) in stated:
            continue
        begin = strings + offset
        if begin + length > len(table):
            continue
        stated[(platform, encoding)] = table[begin:begin + length]
    for record, codec in _NAME_RECORDS:
        data = stated.get(record)
        if not data:
            continue
        try:
            return data.decode(codec)
        except UnicodeDecodeError:
            continue
    return None


def _xetex_postscript_name(name):
    """XeTeX's name for the face whose PostScript name is ``name``, that
    face itself: ``/S=0`` keeps XeTeX from exchanging it for another
    optical size of its family (``S`` sets the size XeTeX selects an
    optical size for, and 0 selects none). ``ValueError`` for a name XeTeX
    cannot be given it by: a character no PostScript name holds, or one
    XeTeX's font name cannot."""
    if not name or any(not 33 <= ord(c) <= 126 or c in _NOT_POSTSCRIPT
                       or c in _NOT_XETEX for c in name):
        raise ValueError("a font's PostScript name XeTeX cannot be given: %r"
                         % name)
    return '"%s/S=0"' % name


def _xetex_family_name(family, bold):
    """XeTeX's name for the face of ``family`` (a face stating no PostScript
    name): the family, ``/B`` for bold."""
    if '"' in family:
        raise ValueError("a font family name holding a quote: %r"
                         % family)
    return '"%s%s"' % (family, "/B" if bold else "")


class ScriptSetter:
    """Sets the characters pdflatex cannot set, and the fixed-width spaces,
    for one export build.

    ``router`` is a ``MetricsRouter``: the canvas's own per-glyph metrics
    resolution (the default serif face for a glyph with no family, and for
    the text of tables and text boxes, whose providers measure with it)."""

    def __init__(self, router):
        self._router = router
        self._commands = {}
        self._names = {}

    def fonts(self):
        """``(command, font spec)`` for every font used, in first use
        order: the spec is the face's XeTeX name (:meth:`face_name`) at
        ``<size>bp``."""
        return [(command, spec) for spec, command in self._commands.items()]

    def face_name(self, metrics, char, bold, size_pt):
        """XeTeX's name for the face Qt draws ``char`` with for the canvas
        face ``metrics`` gives at ``size_pt`` -- the face of the glyph run
        Qt lays it out in: its PostScript name, that face alone
        (:func:`_xetex_postscript_name`), or -- a face stating none -- its
        family, ``/B`` for bold. None when Qt lays out no glyph for it.
        ``ValueError`` when the face's name cannot be given to XeTeX."""
        key = (id(metrics), char, bool(bold), float(size_pt))
        if key in self._names:
            return self._names[key]
        layout = QTextLayout(char, metrics.get_font(size_pt, bool(bold), 1.0))
        layout.beginLayout()
        line = layout.createLine()
        layout.endLayout()
        runs = line.glyphRuns()
        name = None
        if runs:
            raw_font = runs[0].rawFont()
            postscript = _postscript_name(raw_font)
            if postscript is not None:
                name = _xetex_postscript_name(postscript)
            elif raw_font.familyName():
                name = _xetex_family_name(raw_font.familyName(), bold)
        self._names[key] = name
        return name

    def _command(self, spec):
        command = self._commands.get(spec)
        if command is None:
            command = self._commands[spec] = _command_name(
                len(self._commands))
        return command

    def set_char(self, char, size_pt, scale=1.0, glyph=None):
        """The LaTeX for ``char``: the face the canvas draws it in, in a box
        of its canvas advance at ``size_pt`` (divided by ``scale``, the
        factor the caller's own output scales it by). ``glyph`` selects the
        canvas metrics (its family) and bold; None for text laid out in the
        default serif face, not bold.

        A fixed-width space (``fixed_spaces.FIXED_SPACES``) needs no face: it
        is a space of exactly its canvas advance (:meth:`_fixed_space`), on
        either engine."""
        metrics = self._router.for_glyph(glyph)
        bold = bool(getattr(glyph, "bold", False))
        if char in FIXED_SPACES:
            return self._fixed_space(metrics, char, bold, size_pt, scale)
        name = self.face_name(
            metrics, char, bold,
            _SIZE_FOR_FAMILY_PT if size_pt is None else size_pt)
        if name is None:
            raise ValueError("Qt lays out no glyph for U+%04X" % ord(char))
        if size_pt is None:
            return ("\\mbox{\\font\\monoscriptnow=%s at "
                    "\\csname f@size\\endcsname pt\\monoscriptnow %s}"
                    % (name, char))
        scale = float(scale)
        command = self._command("%s at %.6fbp" % (name, size_pt / scale))
        advance_bp = metrics.measure_pt(char, size_pt, bold, 1.0) / scale
        return "\\makebox[%.6fbp][l]{\\%s %s}" % (advance_bp, command, char)

    @staticmethod
    def _fixed_space(metrics, char, bold, size_pt, scale):
        """A fixed-width space ``char`` as LaTeX: ``\\hspace*`` of its canvas
        advance (``metrics.measure_pt``, the width the FlowEngine placed the
        next glyph by) at ``size_pt``, divided by ``scale``, in ``bp`` -- or,
        for text the canvas does not lay out (``size_pt`` None), of the same
        share of the em of the size in effect where it is set. A space that
        does not break a line (``fixed_spaces.NO_BREAK_FIXED_SPACES``) is
        preceded by ``\\nobreak``."""
        lead = "\\nobreak" if char in NO_BREAK_FIXED_SPACES else ""
        if size_pt is None:
            share = (metrics.measure_pt(char, _SIZE_FOR_FAMILY_PT, bold, 1.0)
                     / _SIZE_FOR_FAMILY_PT)
            return "%s\\hspace*{%.6fem}" % (lead, share)
        advance_bp = (metrics.measure_pt(char, size_pt, bold, 1.0)
                      / float(scale))
        return "%s\\hspace*{%.6fbp}" % (lead, advance_bp)

    def encode(self, char, size_pt, scale=1.0):
        """The ``latex_escape.encoding_scripts`` encoder: ``char`` set as
        text laid out in the default serif face."""
        return self.set_char(char, size_pt, scale)

    def declaration(self):
        """The one line :data:`FONT_LINE` is replaced by: every font used
        declared, and XeTeX told to log a character a font lacks, so the
        export can refuse it."""
        declarations = "".join(
            "\\font\\%s=%s" % (command, spec)
            for command, spec in self.fonts())
        return "\\tracinglostchars=1 " + declarations + "\n"

    def declare(self, source):
        """``source`` with :data:`FONT_LINE` replaced by :meth:`declaration`
        -- keeping every line where it was."""
        return source.replace(FONT_LINE, self.declaration(), 1)
