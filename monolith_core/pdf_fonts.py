"""monolith_core.pdf_fonts -- what a PDF's fonts say about its text (Qt-free).

A PDF shows text as strings of character codes in a font (ISO 32000-1, 9).
This module reads a font dictionary into a :class:`FontReader`, which splits
a shown string into its character codes and gives each its width -- what
moves the text position -- and, where the file makes it knowable, its Unicode
text. The text of a code is found as ISO 32000-1 (9.10.2) orders the ways:

1. the font's ``/ToUnicode`` character map (9.10.3);
2. for a simple font, the glyph name the font's encoding gives the code
   (9.6.6: the base encoding, the ``/Differences`` over it, and -- for a
   font with no base encoding -- the font's built-in encoding: its own for
   Symbol and Zapf Dingbats and an embedded Type 1 program, the standard
   encoding for a nonsymbolic font, none known for any other symbolic font),
   read as the Adobe Glyph List specification maps glyph names
   (:func:`glyph_name_text`);
3. otherwise the code has no knowable text: it is *unmapped*
   (``text`` None), and the caller counts and reports it -- never guesses.

Fonts read: the simple fonts -- ``Type1``, ``MMType1``, ``TrueType``,
``Type3`` (9.6) -- and ``Type0`` composite fonts (9.7) whose ``/Encoding`` is
``Identity-H`` / ``Identity-V`` or an embedded character map. A composite
font naming another predefined character map splits its codes by its
``/ToUnicode`` map's code space when it has one (its CIDs, and so its
widths, are then unknown: the default width is used and the fact reported);
with neither, its codes are unmapped. A font program is never run: of an
embedded Type 1 program, only the clear-text part is read, for the built-in
encoding its ``dup code /name put`` entries state (9.6.6.2).

Widths are in text space units (a glyph space width of 1000 is one text
space unit, the font size, except for Type 3 fonts, whose ``/FontMatrix``
maps glyph space); a simple font lacking ``/Widths`` for a code uses its
descriptor's ``/MissingWidth``, and one of the 14 standard fonts named
without ``/Widths`` uses the standard widths (``pdf_text_data``). Ascent and
descent -- a glyph's vertical extent -- come from the font descriptor, else
the standard font's stated metrics, else ``/FontBBox`` (a Type 3 font's own,
in its font dictionary), else the em square
(:attr:`FontReader.metrics_stated` False). In a vertical font a code's
vertical displacement and its position vector -- where its vertical origin
lies from its horizontal one -- come from the descendant font's ``/W2``, else
``/DW2``, the position vector's horizontal part defaulting to half the
glyph's horizontal width (9.7.4.3).

Every character map is read with bounds: its tokens through
``pdf_objects.Parser``, its stream from the content-stream budget, and
``usecmap`` chains at most :data:`_MAX_USECMAP` deep.
"""

import bisect
import re

from .pdf_objects import Keyword, Name, PdfRejected, Ref, String
from .pdf_objects import Parser
from .pdf_text_data import (
    ENCODINGS,
    GLYPH_LIST,
    PDF_DOC_ENCODING,
    STANDARD_FONT_METRICS,
    STANDARD_FONT_WIDTHS,
    ZAPF_DINGBATS_GLYPH_LIST,
)

# How deeply one character map may name another through ``usecmap``.
_MAX_USECMAP = 8
# A font name's subset tag: six capital letters and a plus sign (9.6.4).
_SUBSET_TAG = re.compile(rb"^[A-Z]{6}\+")
# The names a standard encoding goes by in ``/Encoding``, and the key its
# glyph names are under in ``pdf_text_data.ENCODINGS``.
_ENCODING_NAMES = {
    b"StandardEncoding": "StandardEncoding",
    b"WinAnsiEncoding": "WinAnsiEncoding",
    b"MacRomanEncoding": "MacRomanEncoding",
    b"MacExpertEncoding": "MacExpertEncoding",
}
# The font descriptor's flag bits (ISO 32000-1, Table 123), numbered from 1.
_FLAG_FIXED_PITCH = 1 << 0
_FLAG_SERIF = 1 << 1
_FLAG_SYMBOLIC = 1 << 2
_FLAG_ITALIC = 1 << 6
_FLAG_FORCE_BOLD = 1 << 18
# A Type 1 clear-text encoding entry: ``dup <code> /<name> put``.
_TYPE1_ENTRY = re.compile(rb"dup\s+(\d{1,3})\s*/([^\s/\[\]{}()<>%]+)\s+put")
_HEX_FORM = re.compile(r"^[0-9A-F]+$")


def glyph_name_text(name, zapf_dingbats=False):
    """The Unicode text the glyph name ``name`` (a str) stands for, by the
    Adobe Glyph List specification's mapping (section 2): everything from
    the first period dropped; the rest split at underscores; each part read
    through the ITC Zapf Dingbats Glyph List when the font is Zapf Dingbats,
    else the Adobe Glyph List, else as ``uni`` and groups of four uppercase
    hexadecimal digits (each in U+0000-U+D7FF or U+E000-U+FFFF), else as
    ``u`` and four to six such digits (U+0000-U+D7FF or U+E000-U+10FFFF),
    else as nothing. Returns ``""`` when no part maps."""
    base = name.split(".", 1)[0]
    out = []
    for part in base.split("_"):
        if zapf_dingbats and part in ZAPF_DINGBATS_GLYPH_LIST:
            out.append(ZAPF_DINGBATS_GLYPH_LIST[part])
        elif part in GLYPH_LIST:
            out.append(GLYPH_LIST[part])
        elif part.startswith("uni") and len(part) > 3 \
                and (len(part) - 3) % 4 == 0 and _HEX_FORM.match(part[3:]):
            values = [int(part[i:i + 4], 16) for i in range(3, len(part), 4)]
            if all(v <= 0xD7FF or 0xE000 <= v <= 0xFFFF for v in values):
                out.append("".join(chr(v) for v in values))
        elif part.startswith("u") and 4 <= len(part) - 1 <= 6 \
                and _HEX_FORM.match(part[1:]):
            value = int(part[1:], 16)
            if value <= 0xD7FF or 0xE000 <= value <= 0x10FFFF:
                out.append(chr(value))
    return "".join(out)


def text_string(data):
    """A PDF text string's text (ISO 32000-1, 7.9.2.2): UTF-16BE after its
    byte order mark, UTF-8 after its byte order mark (ISO 32000-2), else
    PDFDocEncoding; an undefined PDFDocEncoding byte is dropped."""
    data = bytes(data)
    if data[:2] == b"\xfe\xff":
        return data[2:].decode("utf-16-be", errors="replace")
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", errors="replace")
    return "".join(chr(PDF_DOC_ENCODING[b]) for b in data
                   if PDF_DOC_ENCODING[b] is not None)


class _CharacterMap:
    """A character map read from its tokens (ISO 32000-1, 9.7.5 and 9.10.3):
    its code space ranges, and the code -> value mappings of its ``bfchar`` /
    ``bfrange`` (a ToUnicode map: Unicode text, kept as its UTF-16BE bytes)
    or ``cidchar`` / ``cidrange`` (an encoding: CIDs) sections. Ranges stay
    ranges -- a ``<0000> <FFFF>`` range costs one entry -- kept per code
    length in the order read; a lookup takes the last range read that holds
    the code, and is remembered."""

    def __init__(self):
        self.codespace = []          # (byte length, low, high)
        self.single = {}             # (length, code) -> value
        self.ranges = []             # (length, low, high, value), as read
        self.vertical = False
        self._memo = {}

    def extend(self, other):
        """Take ``other``'s mappings as this map's base (``usecmap``): this
        map's own mappings, read after, take precedence."""
        self.codespace = list(other.codespace) + self.codespace
        merged = dict(other.single)
        merged.update(self.single)
        self.single = merged
        self.ranges = list(other.ranges) + self.ranges
        self.vertical = self.vertical or other.vertical
        self._memo = {}

    def split(self, data):
        """``data`` split into ``(code, byte length)`` by the code space
        ranges: at each position the shortest code length whose range holds
        the bytes (9.7.6.2); a byte no range holds is a one-byte code."""
        lengths = sorted({length for length, _l, _h in self.codespace})
        out = []
        i = 0
        while i < len(data):
            for length in lengths:
                if i + length > len(data):
                    continue
                code = int.from_bytes(data[i:i + length], "big")
                if any(n == length and low <= code <= high
                       for n, low, high in self.codespace):
                    out.append((code, length))
                    i += length
                    break
            else:
                out.append((data[i], 1))
                i += 1
        return out

    def lookup(self, code, length):
        """The value mapped for ``code`` of ``length`` bytes, or None: a
        single mapping first, then the last range read that holds it -- its
        first value advanced by the code's offset in the range (a CID by its
        number; a text value by its final UTF-16 code unit, 9.10.3), or the
        offset's entry of a range given as an array. Text is returned
        decoded."""
        key = (length, code)
        if key in self._memo:
            return self._memo[key]
        value = self.single.get(key)
        if value is None:
            for n, low, high, target in reversed(self.ranges):
                if n == length and low <= code <= high:
                    offset = code - low
                    if isinstance(target, list):
                        value = target[offset] if offset < len(target) \
                            else None
                    elif isinstance(target, int):
                        value = target + offset
                    else:
                        value = _advance_code_unit(target, offset)
                    break
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value).decode("utf-16-be", errors="replace")
        self._memo[key] = value
        return value


def _advance_code_unit(text, offset):
    """UTF-16BE bytes ``text`` with its final code unit advanced by
    ``offset`` (a ``bfrange`` destination, ISO 32000-1, 9.10.3)."""
    data = bytearray(text)
    if len(data) < 2:
        return bytes(data)
    unit = ((data[-2] << 8) | data[-1]) + offset
    data[-2:] = bytes(((unit >> 8) & 0xFF, unit & 0xFF))
    return bytes(data)


def _map_value(token, as_text):
    """A mapped value: Unicode text, as its UTF-16BE bytes (decoded when
    looked up), or a CID (an integer)."""
    if as_text:
        if isinstance(token, (bytes, String)):
            return bytes(token)
        return None
    if isinstance(token, int) and not isinstance(token, bool):
        return token
    return None


def _code(token):
    """``(byte length, value)`` of a code given as a hexadecimal string."""
    data = bytes(token)
    return len(data), int.from_bytes(data, "big") if data else 0


def read_character_map(pdf, value, as_text, depth=0):
    """The :class:`_CharacterMap` a ``/ToUnicode`` or ``/Encoding`` entry
    names: a stream (read from the content-stream budget) or, for
    ``Identity-H`` / ``Identity-V``, the identity map; None for any other
    name (a predefined map this build does not carry). A stream's map is
    built on the map its dictionary's ``/UseCMap`` names -- a name or a
    stream (ISO 32000-1, Table 120) -- and on the map a ``usecmap`` in its
    program names, which is a name; its own mappings take precedence."""
    if isinstance(value, Name):
        if bytes(value) in (b"Identity-H", b"Identity-V"):
            cmap = _CharacterMap()
            cmap.codespace = [(2, 0, 0xFFFF)]
            cmap.ranges = [(2, 0, 0xFFFF, 0)]
            cmap.vertical = bytes(value) == b"Identity-V"
            return cmap
        return None
    if not isinstance(value, Ref):
        return None
    read = pdf.stream(value)
    if read is None:
        return None
    stream_dict, data = read
    cmap = _CharacterMap()
    parser = Parser(lambda o, n: data[o:o + n], 0)
    operands = []
    section = None
    while not parser.at_end():
        token = parser.value()
        if isinstance(token, Keyword):
            word = bytes(token)
            if word in (b"begincodespacerange", b"beginbfchar",
                        b"beginbfrange", b"begincidchar", b"begincidrange"):
                section = word[5:]
                operands = []
            elif word.startswith(b"end") and section is not None:
                _take_section(cmap, section, operands, as_text)
                section = None
                operands = []
            elif word == b"usecmap" and operands:
                if isinstance(operands[-1], Name):
                    _use(pdf, cmap, operands[-1], as_text, depth)
                operands = []
            elif word == b"def" and len(operands) == 2 \
                    and operands[0] == b"WMode" and operands[1] == 1:
                cmap.vertical = True
                operands = []
            elif section is None:
                operands = []
            continue
        if section is not None:
            operands.append(token)
        else:
            operands.append(token)
            if len(operands) > 2:
                operands = operands[-2:]
    used = stream_dict.get(b"UseCMap")
    if isinstance(used, (Name, Ref)):
        _use(pdf, cmap, used, as_text, depth)
    if pdf.resolve(stream_dict.get(b"WMode")) == 1:
        cmap.vertical = True
    return cmap


def _use(pdf, cmap, value, as_text, depth):
    """Build ``cmap`` on the map ``value`` names, at most
    :data:`_MAX_USECMAP` maps deep."""
    if depth >= _MAX_USECMAP:
        raise PdfRejected("PDF character maps chain too deeply")
    used = read_character_map(pdf, value, as_text, depth + 1)
    if used is not None:
        cmap.extend(used)


def _take_section(cmap, section, operands, as_text):
    """Record one section's entries into ``cmap``."""
    if section == b"codespacerange":
        for low, high in zip(operands[0::2], operands[1::2]):
            if isinstance(low, (bytes, String)) and isinstance(
                    high, (bytes, String)):
                n, lo = _code(low)
                _m, hi = _code(high)
                cmap.codespace.append((n, lo, hi))
        return
    if section in (b"bfchar", b"cidchar"):
        for source, target in zip(operands[0::2], operands[1::2]):
            if not isinstance(source, (bytes, String)):
                continue
            value = _map_value(target, as_text)
            if value is not None:
                n, code = _code(source)
                cmap.single[(n, code)] = value
        return
    for i in range(0, len(operands) - 2, 3):
        low, high, target = operands[i], operands[i + 1], operands[i + 2]
        if not (isinstance(low, (bytes, String))
                and isinstance(high, (bytes, String))):
            continue
        n, lo = _code(low)
        _m, hi = _code(high)
        if hi < lo:
            continue
        if isinstance(target, list):
            value = [_map_value(t, as_text) for t in target]
        else:
            value = _map_value(target, as_text)
        if value is not None:
            cmap.ranges.append((n, lo, hi, value))


class ShownCode:
    """One character code of a shown string: its ``code`` and its length in
    bytes, its Unicode ``text`` (None when unmapped), its ``width`` in text
    space units (its displacement: horizontal, or in a vertical font the
    downward vertical displacement, positive), its ``extent`` -- the box
    ``(x0, y0, x1, y1)`` the glyph occupies, in text space units from the
    origin the text position stands at (in a vertical font, the vertical
    origin) -- whether word spacing applies to it (a single-byte code 32),
    and the ``source`` of its text: ``"to_unicode"`` (the font's ToUnicode
    map), ``"glyph_name"`` (its glyph name, read by the Adobe Glyph List
    specification) or None (unmapped)."""

    __slots__ = ("code", "length", "text", "width", "extent", "word_space",
                 "source")

    def __init__(self, code, length, text, width, extent, word_space,
                 source):
        self.code = code
        self.length = length
        self.text = text
        self.width = width
        self.extent = extent
        self.word_space = word_space
        self.source = source


class FontReader:
    """The font dictionary ``font`` of ``pdf`` read for text: see the module
    documentation. ``name`` is its base font name without a subset tag;
    ``bold`` / ``italic`` / ``fixed_pitch`` / ``serif`` / ``symbolic`` its
    descriptor's flags (bold also when its name says so); ``vertical`` whether
    it writes vertically; ``ascent`` / ``descent`` its extent in text space
    units; ``problems`` what it could not read (named, for the report)."""

    def __init__(self, pdf, font):
        if not isinstance(font, dict):
            raise PdfRejected("PDF font is not a dictionary")
        self._pdf = pdf
        subtype = pdf.resolve(font.get(b"Subtype"))
        self.subtype = bytes(subtype) if isinstance(subtype, Name) else b""
        raw_name = pdf.resolve(font.get(b"BaseFont"))
        raw_name = bytes(raw_name) if isinstance(raw_name, Name) else b""
        self.name = _SUBSET_TAG.sub(b"", raw_name).decode("latin-1")
        self.problems = []
        self.composite = self.subtype == b"Type0"
        # A ToUnicode map that cannot be read is reported, and the text
        # found the next way 9.10.2 orders (the glyph names).
        self._to_unicode = None
        if b"ToUnicode" in font:
            try:
                self._to_unicode = read_character_map(
                    pdf, font.get(b"ToUnicode"), True)
            except PdfRejected as ex:
                self.problems.append("to_unicode_unreadable: %s" % ex)
        descendant = None
        if self.composite:
            kids = pdf.resolve(font.get(b"DescendantFonts"))
            if isinstance(kids, list) and kids:
                descendant = pdf.resolve(kids[0])
            if not isinstance(descendant, dict):
                raise PdfRejected("PDF composite font has no descendant")
        described = descendant if descendant is not None else font
        descriptor = pdf.resolve(described.get(b"FontDescriptor"))
        self._descriptor = descriptor if isinstance(descriptor, dict) else {}
        flags = pdf.resolve(self._descriptor.get(b"Flags", 0))
        flags = flags if isinstance(flags, int) else 0
        lowered = self.name.lower()
        self.fixed_pitch = bool(flags & _FLAG_FIXED_PITCH)
        self.serif = bool(flags & _FLAG_SERIF)
        self.symbolic = bool(flags & _FLAG_SYMBOLIC)
        self.italic = bool(flags & _FLAG_ITALIC) or "italic" in lowered \
            or "oblique" in lowered
        self.bold = bool(flags & _FLAG_FORCE_BOLD) or "bold" in lowered \
            or "black" in lowered or "heavy" in lowered
        # Glyph space to text space, across (widths) and up (heights):
        # 1/1000 but for a Type 3 font, whose /FontMatrix states it.
        self._scale = 0.001
        self._scale_y = 0.001
        if self.subtype == b"Type3":
            matrix = pdf.resolve(font.get(b"FontMatrix"))
            if isinstance(matrix, list) and len(matrix) == 6:
                numbers = [pdf.resolve(v) for v in matrix]
                if all(isinstance(v, (int, float)) and not isinstance(v, bool)
                       for v in numbers) and numbers[0] and numbers[3]:
                    self._scale = float(numbers[0])
                    self._scale_y = float(numbers[3])
        if self.composite:
            self._read_composite(font, descendant)
        else:
            self._read_simple(font)
        self._read_metrics(font)

    # -- simple fonts ---------------------------------------------------------
    def _read_simple(self, font):
        pdf = self._pdf
        self.vertical = False
        self._cmap = None
        first = pdf.resolve(font.get(b"FirstChar"))
        widths = pdf.resolve(font.get(b"Widths"))
        self._first = first if isinstance(first, int) else 0
        self._widths = [pdf.resolve(w) for w in widths] \
            if isinstance(widths, list) else None
        missing = pdf.resolve(self._descriptor.get(b"MissingWidth", 0))
        self._missing = missing if isinstance(missing, (int, float)) else 0
        self._standard = self.name if self.name in STANDARD_FONT_WIDTHS \
            else None
        self._names = self._simple_encoding(font)

    def _simple_encoding(self, font):
        """The 256 glyph names the font's encoding gives its codes."""
        pdf = self._pdf
        encoding = pdf.resolve(font.get(b"Encoding"))
        base = None
        differences = None
        if isinstance(encoding, Name):
            base = _ENCODING_NAMES.get(bytes(encoding))
        elif isinstance(encoding, dict):
            base_name = pdf.resolve(encoding.get(b"BaseEncoding"))
            if isinstance(base_name, Name):
                base = _ENCODING_NAMES.get(bytes(base_name))
            differences = pdf.resolve(encoding.get(b"Differences"))
        if base is not None:
            names = list(ENCODINGS[base])
        else:
            names = self._built_in_encoding()
        if isinstance(differences, list):
            code = None
            for item in differences:
                item = pdf.resolve(item)
                if isinstance(item, int) and not isinstance(item, bool):
                    code = item
                elif isinstance(item, Name) and code is not None:
                    if 0 <= code < 256:
                        names[code] = bytes(item).decode("latin-1")
                    code += 1
        return names

    def _built_in_encoding(self):
        """The encoding a font with no base encoding uses (9.6.6.1): the
        Symbol and Zapf Dingbats fonts' own; an embedded Type 1 program's,
        read from its clear text; for a nonsymbolic font, the standard
        encoding (9.6.6.1, 9.6.6.4). A symbolic font whose program is not
        read has codes whose glyph names are unknown: none is named, so a
        code its ToUnicode map does not give is unmapped; with no ToUnicode
        map at all the fact is reported."""
        if self.name == "Symbol":
            return list(ENCODINGS["SymbolSetEncoding"])
        if self.name == "ZapfDingbats":
            return list(ENCODINGS["ZapfDingbatsEncoding"])
        program = self._descriptor.get(b"FontFile")
        if isinstance(program, Ref):
            read = self._pdf.stream(program)
            if read is not None:
                stream_dict, data = read
                clear = self._pdf.resolve(stream_dict.get(b"Length1"))
                if isinstance(clear, int) and 0 < clear <= len(data):
                    data = data[:clear]
                if b"/Encoding StandardEncoding" in data:
                    return list(ENCODINGS["StandardEncoding"])
                names = [""] * 256
                found = False
                for match in _TYPE1_ENTRY.finditer(data):
                    code = int(match.group(1))
                    if code < 256:
                        names[code] = match.group(2).decode("latin-1")
                        found = True
                if found:
                    return names
        if self.symbolic:
            if self._to_unicode is None:
                self.problems.append("symbolic_encoding_unknown")
            return [""] * 256
        return list(ENCODINGS["StandardEncoding"])

    # -- composite fonts ------------------------------------------------------
    def _read_composite(self, font, descendant):
        pdf = self._pdf
        encoding = font.get(b"Encoding")
        try:
            self._cmap = read_character_map(pdf, encoding, False)
            if self._cmap is None:
                self.problems.append("encoding_cmap_not_available")
        except PdfRejected as ex:
            self._cmap = None
            self.problems.append("encoding_cmap_unreadable: %s" % ex)
        self.vertical = bool(self._cmap is not None and self._cmap.vertical)
        default = pdf.resolve(descendant.get(b"DW", 1000))
        self._default_width = default if isinstance(default, (int, float)) \
            else 1000
        self._cid_widths = {}
        self._cid_ranges = []
        entries = pdf.resolve(descendant.get(b"W"))
        if isinstance(entries, list):
            i = 0
            while i < len(entries):
                first = pdf.resolve(entries[i])
                nxt = pdf.resolve(entries[i + 1]) if i + 1 < len(entries) \
                    else None
                if isinstance(first, int) and isinstance(nxt, list):
                    for offset, w in enumerate(nxt):
                        w = pdf.resolve(w)
                        if isinstance(w, (int, float)):
                            self._cid_widths[first + offset] = w
                    i += 2
                elif isinstance(first, int) and isinstance(nxt, int) \
                        and i + 2 < len(entries):
                    w = pdf.resolve(entries[i + 2])
                    if isinstance(w, (int, float)):
                        self._cid_ranges.append((first, nxt, w))
                    i += 3
                else:
                    break
        self._cid_ranges.sort()
        # Vertical metrics (9.7.4.3): /DW2 [vy w1y], default [880 -1000];
        # /W2 per CID, as c [w1y vx vy ...] or c_first c_last w1y vx vy.
        self._default_vertical = (880.0, -1000.0)
        vertical = pdf.resolve(descendant.get(b"DW2"))
        if isinstance(vertical, list) and len(vertical) == 2:
            pair = [pdf.resolve(v) for v in vertical]
            if all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   for v in pair):
                self._default_vertical = (float(pair[0]), float(pair[1]))
        self._vertical_widths = {}
        self._vertical_ranges = []
        entries = pdf.resolve(descendant.get(b"W2"))
        if isinstance(entries, list):
            i = 0
            while i < len(entries):
                first = pdf.resolve(entries[i])
                nxt = pdf.resolve(entries[i + 1]) if i + 1 < len(entries) \
                    else None
                if isinstance(first, int) and isinstance(nxt, list):
                    values = [pdf.resolve(v) for v in nxt]
                    for offset in range(len(values) // 3):
                        triple = values[offset * 3:offset * 3 + 3]
                        if all(isinstance(v, (int, float))
                               and not isinstance(v, bool) for v in triple):
                            self._vertical_widths[first + offset] = tuple(
                                float(v) for v in triple)
                    i += 2
                elif isinstance(first, int) and isinstance(nxt, int) \
                        and i + 4 < len(entries):
                    triple = [pdf.resolve(v) for v in entries[i + 2:i + 5]]
                    if all(isinstance(v, (int, float))
                           and not isinstance(v, bool) for v in triple):
                        self._vertical_ranges.append(
                            (first, nxt, tuple(float(v) for v in triple)))
                    i += 5
                else:
                    break
        self._vertical_ranges.sort()
        self._names = None

    def _cid_width(self, cid):
        """The horizontal width of ``cid`` in glyph space (/W, else /DW)."""
        if not isinstance(cid, int):
            return self._default_width
        if cid in self._cid_widths:
            return self._cid_widths[cid]
        at = bisect.bisect_right(self._cid_ranges, (cid, float("inf"),
                                                    float("inf"))) - 1
        if at >= 0:
            first, last, width = self._cid_ranges[at]
            if first <= cid <= last:
                return width
        return self._default_width

    def _cid_vertical(self, cid, horizontal):
        """``(w1y, vx, vy)`` of ``cid`` in glyph space (/W2, else /DW2 with
        vx half the glyph's ``horizontal`` width)."""
        if isinstance(cid, int):
            if cid in self._vertical_widths:
                return self._vertical_widths[cid]
            at = bisect.bisect_right(
                self._vertical_ranges,
                (cid, float("inf"), (float("inf"),) * 3)) - 1
            if at >= 0:
                first, last, triple = self._vertical_ranges[at]
                if first <= cid <= last:
                    return triple
        vy, w1y = self._default_vertical
        return w1y, horizontal / 2.0, vy

    # -- metrics --------------------------------------------------------------
    def _read_metrics(self, font):
        pdf = self._pdf
        ascent = pdf.resolve(self._descriptor.get(b"Ascent"))
        descent = pdf.resolve(self._descriptor.get(b"Descent"))
        self.metrics_stated = True
        if isinstance(ascent, (int, float)) and isinstance(
                descent, (int, float)) and ascent - descent > 0:
            pair = (ascent, descent)
        elif self.name in STANDARD_FONT_METRICS and \
                STANDARD_FONT_METRICS[self.name][0] is not None:
            pair = STANDARD_FONT_METRICS[self.name]
        else:
            # A Type 3 font states its /FontBBox in its font dictionary
            # (9.6.5); any other font, in its descriptor.
            box = pdf.resolve(font.get(b"FontBBox")) \
                if self.subtype == b"Type3" else None
            if box is None:
                box = pdf.resolve(self._descriptor.get(b"FontBBox"))
            numbers = [pdf.resolve(v) for v in box] \
                if isinstance(box, list) and len(box) == 4 else None
            if numbers and all(isinstance(v, (int, float))
                               and not isinstance(v, bool)
                               for v in numbers) \
                    and numbers[3] - numbers[1] > 0:
                pair = (numbers[3], numbers[1])
            else:
                pair = (1000, 0)
                self.metrics_stated = False
        self.ascent = pair[0] * self._scale_y
        self.descent = pair[1] * self._scale_y

    # -- reading shown strings ------------------------------------------------
    def codes(self, data):
        """The :class:`ShownCode` values of the shown string ``data``."""
        data = bytes(data)
        out = []
        if not self.composite:
            for byte in data:
                width = self._simple_width(byte)
                text, source = self._simple_text(byte)
                out.append(ShownCode(byte, 1, text, width,
                                     (0.0, self.descent, width, self.ascent),
                                     byte == 32, source))
            return out
        if self._cmap is not None:
            pieces = self._cmap.split(data)
        elif self._to_unicode is not None and self._to_unicode.codespace:
            pieces = self._to_unicode.split(data)
        else:
            pieces = [(data[i], 1) for i in range(len(data))]
        for code, length in pieces:
            text = self._to_unicode.lookup(code, length) \
                if self._to_unicode is not None else None
            cid = self._cmap.lookup(code, length) \
                if self._cmap is not None else None
            horizontal = self._cid_width(cid) * 0.001
            if self.vertical:
                # The vertical origin lies at (vx, vy) from the horizontal
                # one; the glyph spans its horizontal box from there.
                w1y, vx, vy = self._cid_vertical(cid, horizontal * 1000.0)
                width = -w1y * 0.001
                vx *= 0.001
                vy *= 0.001
                extent = (-vx, self.descent - vy, horizontal - vx,
                          self.ascent - vy)
            else:
                width = horizontal
                extent = (0.0, self.descent, width, self.ascent)
            out.append(ShownCode(code, length, text or None, width, extent,
                                 length == 1 and code == 32,
                                 "to_unicode" if text else None))
        return out

    def _simple_text(self, code):
        """``(text, source)`` of a simple font's ``code``."""
        if self._to_unicode is not None:
            text = self._to_unicode.lookup(code, 1)
            if text:
                return text, "to_unicode"
        name = self._names[code] if self._names else ""
        text = glyph_name_text(name, self.name == "ZapfDingbats") \
            if name else ""
        return (text, "glyph_name") if text else (None, None)

    def _simple_width(self, code):
        if self._widths is not None:
            index = code - self._first
            if 0 <= index < len(self._widths):
                width = self._widths[index]
                if isinstance(width, (int, float)) and not isinstance(
                        width, bool):
                    return width * self._scale
        if self._standard is not None:
            table = STANDARD_FONT_WIDTHS[self._standard]
            if isinstance(table, int):
                return table * 0.001
            name = self._names[code] if self._names else ""
            if name in table:
                return table[name] * 0.001
        return self._missing * self._scale
