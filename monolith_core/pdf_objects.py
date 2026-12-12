"""monolith_core.pdf_objects -- the object layer of a PDF (Qt-free).

What every reader of a PDF's content needs, read without rendering anything
and without executing anything: the file's own cross-reference data followed
-- classic ``xref`` tables, cross-reference streams, hybrid files, object
streams, incremental updates chained by ``/Prev`` -- its objects parsed
(ISO 32000-1, 7.3: strings and names decoded), its streams decoded through
the standard filters that do not compress images (7.4), and its page tree
walked with the attributes each page inherits (7.7.3.4), each page's
displayed box read (:meth:`PdfFile.displayed_box`). It never repairs a
damaged file: bytes without the PDF signature are refused, as is a missing or
inconsistent cross-reference, and an encrypted file
(:class:`PdfEncrypted`).

Every walk is bounded: object nesting, reference resolution (cycles are
refused), cross-reference sections (loops are refused), the objects the
cross-reference data declares (``ImportLimits.max_pdf_objects``), page-tree
depth and page count (``ImportLimits.max_image_frames``), token and inline
image length, and every decoded byte: the structure's against
``ImportLimits.max_image_metadata_bytes`` (shared with the file reads of a
structure probe), every other stream's against
``ImportLimits.max_pdf_stream_bytes``.

Bytes are read through a caller-supplied ``window`` -- anything with
``read(offset, size, end=None)`` returning exactly ``size`` bytes or None --
so this module needs no file handling. ``pdf_probe`` reads page sizes and
active content through it; ``pdf_fonts`` and ``pdf_content`` read text.
Imports ``import_limits`` only.
"""

import base64
import zlib

from .import_limits import ImportLimitError

# The bytes every PDF begins with (ISO 32000-1, 7.5.2).
PDF_SIGNATURE = b"%PDF-"
# Structural bounds. Each is far above what a well-formed file needs and small
# enough that no crafted file can make a walk expensive.
_TAIL_BYTES = 2048
_MAX_XREF_SECTIONS = 512
_MAX_OBJECT_DEPTH = 64
_MAX_RESOLUTION_DEPTH = 64
_MAX_TREE_DEPTH = 64
_MAX_TOKEN_BYTES = 1 << 20
_READ_STEP = 64 * 1024

_WHITESPACE = b"\x00\t\n\x0c\r "
_DELIMITERS = b"()<>[]{}/%"


class PdfRejected(ValueError):
    """The bytes are not a PDF this reader accepts (see the module docstring)."""


class PdfEncrypted(PdfRejected):
    """The PDF is encrypted (it has an ``/Encrypt`` dictionary): its content
    cannot be read without decrypting it, which this reader never does."""


class String(bytes):
    """A PDF string object, its bytes decoded (literal and hexadecimal
    strings alike)."""


class Name(bytes):
    """A PDF name object (``/Type`` -> ``Name(b"Type")``)."""


class Ref(tuple):
    """An indirect reference ``n g R``, as ``(n, g)``."""


class Keyword(bytes):
    """A bare keyword token such as ``obj``, ``stream`` or ``R``."""


class Parser:
    """A bounded tokenizer and object parser over ``fetch(offset, size)``,
    which returns up to ``size`` bytes at absolute ``offset``."""

    def __init__(self, fetch, offset):
        self._fetch = fetch
        self._base = offset
        self._buf = b""
        self.pos = offset

    def _byte(self, index):
        """The byte at absolute ``index``, or None at end of data."""
        rel = index - self._base
        if not 0 <= rel < len(self._buf):
            want = max(_READ_STEP, len(self._buf) * 2)
            if index - self.pos > _MAX_TOKEN_BYTES:
                raise PdfRejected("PDF token is too long")
            self._base = self.pos
            self._buf = self._fetch(self._base, (index - self._base) + want)
            rel = index - self._base
            if not 0 <= rel < len(self._buf):
                return None
        return self._buf[rel]

    def skip_space(self):
        while True:
            c = self._byte(self.pos)
            if c is None:
                return
            if c in _WHITESPACE:
                self.pos += 1
            elif c == 0x25:  # % comment to end of line
                while c is not None and c not in (0x0A, 0x0D):
                    self.pos += 1
                    c = self._byte(self.pos)
            else:
                return

    def at_end(self):
        """True when nothing but white space and comments remains."""
        self.skip_space()
        return self._byte(self.pos) is None

    def startswith(self, text):
        return all(self._byte(self.pos + i) == text[i]
                   for i in range(len(text)))

    def _regular_run(self):
        start = self.pos
        out = bytearray()
        while True:
            c = self._byte(self.pos)
            if c is None or c in _WHITESPACE or c in _DELIMITERS:
                break
            out.append(c)
            self.pos += 1
            if self.pos - start > _MAX_TOKEN_BYTES:
                raise PdfRejected("PDF token is too long")
        return bytes(out)

    def value(self, depth=0):
        """Parse one object at the cursor."""
        if depth > _MAX_OBJECT_DEPTH:
            raise PdfRejected("PDF object nesting is too deep")
        self.skip_space()
        c = self._byte(self.pos)
        if c is None:
            raise PdfRejected("PDF ends inside an object")
        if c == 0x3C and self._byte(self.pos + 1) == 0x3C:  # <<
            self.pos += 2
            out = {}
            while True:
                self.skip_space()
                if self.startswith(b">>"):
                    self.pos += 2
                    return out
                key = self.value(depth + 1)
                if not isinstance(key, Name):
                    raise PdfRejected("PDF dictionary key is not a name")
                out[bytes(key)] = self.value(depth + 1)
        if c == 0x5B:  # [
            self.pos += 1
            out = []
            while True:
                self.skip_space()
                if self._byte(self.pos) == 0x5D:
                    self.pos += 1
                    return out
                out.append(self.value(depth + 1))
        if c == 0x2F:  # /name
            self.pos += 1
            return Name(_decode_name(self._regular_run()))
        if c == 0x28:  # (literal string)
            return self._literal_string()
        if c == 0x3C:  # <hex string>
            return self._hex_string()
        if c in (0x7B, 0x7D):
            # A brace of a PostScript procedure: character maps (ISO
            # 32000-1, 9.7.5) may hold one; it is a token of its own.
            self.pos += 1
            return Keyword(bytes((c,)))
        token = self._regular_run()
        if not token:
            raise PdfRejected("PDF has an unexpected character")
        number = _number(token)
        if number is None:
            if token == b"true":
                return True
            if token == b"false":
                return False
            if token == b"null":
                return None
            return Keyword(token)
        if isinstance(number, int) and number >= 0:
            mark = self.pos
            self.skip_space()
            second = self._regular_run()
            if second.isdigit():
                self.skip_space()
                third = self._regular_run()
                if third == b"R":
                    return Ref((number, int(second)))
            self.pos = mark
        return number

    def _literal_string(self):
        """A literal string, decoded (ISO 32000-1, 7.3.4.2): balanced
        parentheses kept, the escapes ``\\n \\r \\t \\b \\f \\( \\)
        \\\\`` and one to three octal digits resolved, a backslash before a
        line end joining the lines, any other escaped character standing for
        itself, and every unescaped line end (CR, CR LF or LF) read as LF."""
        self.pos += 1
        start = self.pos
        level = 1
        out = bytearray()
        while True:
            c = self._byte(self.pos)
            if c is None:
                raise PdfRejected("PDF string is unterminated")
            self.pos += 1
            if self.pos - start > _MAX_TOKEN_BYTES:
                raise PdfRejected("PDF string is too long")
            if c == 0x5C:
                e = self._byte(self.pos)
                if e is None:
                    raise PdfRejected("PDF string is unterminated")
                self.pos += 1
                if e in _ESCAPES:
                    out.append(_ESCAPES[e])
                elif 0x30 <= e <= 0x37:
                    value = e - 0x30
                    for _extra in range(2):
                        d = self._byte(self.pos)
                        if d is None or not 0x30 <= d <= 0x37:
                            break
                        value = value * 8 + (d - 0x30)
                        self.pos += 1
                    out.append(value & 0xFF)
                elif e == 0x0D:
                    if self._byte(self.pos) == 0x0A:
                        self.pos += 1
                elif e != 0x0A:
                    out.append(e)
                continue
            if c == 0x28:
                level += 1
            elif c == 0x29:
                level -= 1
                if level == 0:
                    return String(out)
            elif c == 0x0D:
                if self._byte(self.pos) == 0x0A:
                    self.pos += 1
                out.append(0x0A)
                continue
            out.append(c)

    def _hex_string(self):
        """A hexadecimal string, decoded (ISO 32000-1, 7.3.4.3): white space
        ignored, an odd final digit read as followed by 0."""
        self.pos += 1
        start = self.pos
        digits = bytearray()
        while True:
            c = self._byte(self.pos)
            if c is None:
                raise PdfRejected("PDF hex string is unterminated")
            self.pos += 1
            if self.pos - start > _MAX_TOKEN_BYTES:
                raise PdfRejected("PDF string is too long")
            if c == 0x3E:
                break
            if c in _WHITESPACE:
                continue
            if c not in _HEX_DIGITS:
                raise PdfRejected("PDF hex string holds a non-hex character")
            digits.append(c)
        if len(digits) % 2:
            digits.append(0x30)
        return String(bytes.fromhex(digits.decode("ascii")))

    def inline_image_data(self, length=None):
        """The data of an inline image, the cursor just past its ``ID``
        operator (ISO 32000-1, 8.9.7): the single white-space byte after
        ``ID`` is skipped, then ``length`` bytes are taken when the image's
        dictionary states them (``/L``, PDF 2.0), else the data runs to the
        first ``EI`` that stands between white space and white space, a
        delimiter or the end of the data. The cursor is left past ``EI``;
        ``PdfRejected`` when no ``EI`` ends it."""
        c = self._byte(self.pos)
        if c is not None and c in _WHITESPACE:
            self.pos += 1
        start = self.pos
        if isinstance(length, int) and length >= 0:
            data = bytearray()
            for i in range(length):
                b = self._byte(start + i)
                if b is None:
                    raise PdfRejected("PDF inline image is truncated")
                data.append(b)
            self.pos = start + length
            self.keyword(b"EI")
            return bytes(data)
        data = bytearray()
        while True:
            b = self._byte(self.pos)
            if b is None:
                raise PdfRejected("PDF inline image has no EI")
            if (b == 0x45 and self._byte(self.pos + 1) == 0x49
                    and data and data[-1] in _WHITESPACE):
                after = self._byte(self.pos + 2)
                if after is None or after in _WHITESPACE \
                        or after in _DELIMITERS:
                    self.pos += 2
                    return bytes(data[:-1])
            data.append(b)
            self.pos += 1
            if self.pos - start > _MAX_INLINE_IMAGE_BYTES:
                raise PdfRejected("PDF inline image is too long")

    def keyword(self, expected):
        self.skip_space()
        token = self._regular_run()
        if token != expected:
            raise PdfRejected("PDF expected %r" % expected.decode())

    def integer(self):
        self.skip_space()
        token = self._regular_run()
        if not token.isdigit():
            raise PdfRejected("PDF expected an integer")
        return int(token)


def _number(token):
    try:
        if token.isdigit() or (token[:1] in b"+-" and token[1:].isdigit()):
            return int(token)
        if any(ch in b".0123456789" for ch in token[:2]):
            return float(token)
    except ValueError:
        return None
    return None


class PdfFile:
    """One PDF read through a bounded ``window``: its cross-reference index,
    the object lookups over it, its streams decoded (:meth:`stream`), and its
    page tree (:meth:`pages`, :meth:`page_contents`). Two named budgets bound
    decoding: the structure (cross-reference and object streams) spends
    ``ImportLimits.max_image_metadata_bytes`` -- shared with the file reads
    of a structure probe -- and every other stream a text reader decodes
    (content streams, forms, character maps, font programs) spends
    ``ImportLimits.max_pdf_stream_bytes``."""

    def __init__(self, window, total_size, limits):
        if window.read(0, len(PDF_SIGNATURE)) != PDF_SIGNATURE:
            raise PdfRejected("not a PDF file")
        self._window = window
        self._size = total_size
        self._limits = limits
        self._structure_budget = _Budget(
            "image metadata bytes", limits.max_image_metadata_bytes)
        self._content_budget = _Budget(
            "PDF stream bytes", limits.max_pdf_stream_bytes)
        self._offsets = {}
        self._compressed = {}
        self._object_streams = {}
        self._resolving = []
        self.trailer = {}
        self._load_cross_reference()
        if b"Encrypt" in self.trailer:
            raise PdfEncrypted("encrypted PDF is not supported")

    # -- raw access -------------------------------------------------------
    def _fetch(self, offset, size):
        if offset >= self._size:
            return b""
        size = min(size, self._size - offset)
        data = self._window.read(offset, size)
        return data if data is not None else b""

    def _parser(self, offset):
        return Parser(self._fetch, offset)

    # -- cross-reference ----------------------------------------------------
    def _load_cross_reference(self):
        tail_start = max(0, self._size - _TAIL_BYTES)
        tail = self._fetch(tail_start, self._size - tail_start)
        mark = tail.rfind(b"startxref")
        if mark < 0:
            raise PdfRejected("PDF has no startxref")
        parser = Parser(lambda o, n: tail[o:o + n], mark + len(b"startxref"))
        offset = parser.integer()
        seen = set()
        while offset is not None:
            if offset in seen:
                raise PdfRejected("PDF cross-reference chain loops")
            seen.add(offset)
            if len(seen) > _MAX_XREF_SECTIONS:
                raise PdfRejected("PDF has too many cross-reference sections")
            offset = self._load_section(offset)

    def _add_entries(self, entries):
        for number, kind, first, second in entries:
            if number in self._offsets or number in self._compressed:
                continue  # a newer section already decided this object
            # One more distinct object is about to be declared: at most
            # max_pdf_objects may be.
            declared = len(self._offsets) + len(self._compressed) + 1
            if declared > self._limits.max_pdf_objects:
                raise ImportLimitError("PDF objects", declared,
                                       self._limits.max_pdf_objects)
            if kind == 1:
                self._offsets[number] = first
            elif kind == 2:
                self._compressed[number] = (first, second)
            else:
                self._offsets[number] = None  # free in the newest section

    def _load_section(self, offset):
        """Read the cross-reference section at ``offset``; return the ``/Prev``
        offset, or None."""
        parser = self._parser(offset)
        parser.skip_space()
        if parser.startswith(b"xref"):
            parser.keyword(b"xref")
            entries = []
            while True:
                parser.skip_space()
                if parser.startswith(b"trailer"):
                    parser.keyword(b"trailer")
                    trailer = parser.value()
                    break
                start = parser.integer()
                count = parser.integer()
                for index in range(count):
                    entry_offset = parser.integer()
                    parser.integer()
                    parser.skip_space()
                    flag = parser._regular_run()
                    if flag == b"n":
                        entries.append((start + index, 1, entry_offset, 0))
                    elif flag == b"f":
                        entries.append((start + index, 0, 0, 0))
                    else:
                        raise PdfRejected("PDF cross-reference table is damaged")
            if not isinstance(trailer, dict):
                raise PdfRejected("PDF trailer is not a dictionary")
            self._add_entries(entries)
            hybrid = trailer.get(b"XRefStm")
            if isinstance(hybrid, int):
                stream_dict, data = self._stream_at(hybrid)
                self._add_entries(self._xref_stream_entries(stream_dict, data))
        else:
            trailer, data = self._stream_at(offset)
            if trailer.get(b"Type") != b"XRef":
                raise PdfRejected("PDF cross-reference is damaged")
            self._add_entries(self._xref_stream_entries(trailer, data))
        for key, value in trailer.items():
            self.trailer.setdefault(key, value)
        previous = trailer.get(b"Prev")
        if previous is None:
            return None
        if not isinstance(previous, int) or previous < 0:
            raise PdfRejected("PDF /Prev is malformed")
        return previous

    def _xref_stream_entries(self, stream_dict, data):
        widths = stream_dict.get(b"W")
        size = stream_dict.get(b"Size")
        if (not isinstance(widths, list) or len(widths) != 3
                or not all(isinstance(w, int) and 0 <= w <= 8 for w in widths)
                or not isinstance(size, int)):
            raise PdfRejected("PDF cross-reference stream is malformed")
        index = stream_dict.get(b"Index", [0, size])
        if (not isinstance(index, list) or len(index) % 2
                or not all(isinstance(v, int) and v >= 0 for v in index)):
            raise PdfRejected("PDF cross-reference stream index is malformed")
        record = sum(widths)
        if record == 0:
            raise PdfRejected("PDF cross-reference stream is malformed")
        entries = []
        position = 0
        for first, count in zip(index[0::2], index[1::2]):
            for number in range(first, first + count):
                if position + record > len(data):
                    raise PdfRejected("PDF cross-reference stream is short")
                fields = []
                cursor = position
                for width in widths:
                    fields.append(int.from_bytes(
                        data[cursor:cursor + width], "big") if width else None)
                    cursor += width
                position += record
                kind = 1 if fields[0] is None else fields[0]
                entries.append((number, kind, fields[1] or 0, fields[2] or 0))
        return entries

    # -- objects --------------------------------------------------------------
    def _object_at(self, offset, expected=None):
        """Parse the indirect object at ``offset``; return (parser, value)."""
        parser = self._parser(offset)
        number = parser.integer()
        parser.integer()
        parser.keyword(b"obj")
        if expected is not None and number != expected:
            raise PdfRejected("PDF cross-reference points at the wrong object")
        return parser, parser.value()

    def _stream_at(self, offset, expected=None, budget=None):
        """The dictionary and decoded data of the stream object at
        ``offset``, its bytes spent from ``budget`` (the structure budget
        when None)."""
        budget = self._structure_budget if budget is None else budget
        parser, stream_dict = self._object_at(offset, expected)
        if not isinstance(stream_dict, dict):
            raise PdfRejected("PDF stream object is not a dictionary")
        parser.skip_space()
        parser.keyword(b"stream")
        start = parser.pos
        if parser._byte(start) == 0x0D:
            start += 1
        if parser._byte(start) == 0x0A:
            start += 1
        length = self.resolve(stream_dict.get(b"Length"))
        if not isinstance(length, int) or length < 0:
            raise PdfRejected("PDF stream length is malformed")
        budget.charge(length)
        raw = self._fetch(start, length)
        if len(raw) != length:
            raise PdfRejected("PDF stream is truncated")
        return stream_dict, self._decode(stream_dict, raw, budget)

    def stream(self, reference):
        """``(dictionary, decoded data)`` of the stream object ``reference``
        (a :class:`Ref`) names, spent from the content-stream budget; None
        when it names no object; ``PdfRejected`` when it names an object that
        is not a stream (a stream is never stored in an object stream)."""
        if not isinstance(reference, Ref):
            raise PdfRejected("PDF stream is not an indirect object")
        number = reference[0]
        if number in self._compressed:
            raise PdfRejected("PDF stream is stored in an object stream")
        offset = self._offsets.get(number)
        if offset is None:
            return None
        return self._stream_at(offset, number, self._content_budget)

    def page_contents(self, page):
        """The content of the page dictionary ``page``: its ``/Contents``
        stream, or its streams joined in order with a line break between
        them -- they form one content stream (ISO 32000-1, 7.8.2) -- or
        ``b""`` for a page with no content."""
        value = page.get(b"Contents")
        if value is None:
            return b""
        if isinstance(value, Ref):
            # An indirect object: a stream, or an array of streams.
            target = self.resolve(value)
            parts = target if isinstance(target, list) else [value]
        elif isinstance(value, list):
            parts = value
        else:
            raise PdfRejected("PDF page contents are malformed")
        out = []
        for part in parts:
            read = self.stream(part)
            if read is not None:
                out.append(read[1])
        return b"\n".join(out)

    def _decode(self, stream_dict, raw, budget):
        """``raw`` decoded through the stream's filters in order (ISO
        32000-1, 7.4), each with its own ``/DecodeParms`` entry, every byte
        produced spent from ``budget``. The standard filters that do not
        compress images are read -- ``FlateDecode``, ``LZWDecode``,
        ``ASCIIHexDecode``, ``ASCII85Decode``, ``RunLengthDecode`` (and their
        abbreviations) -- with the PNG and TIFF predictors; any other filter
        is refused, as is a stream that asks for decryption."""
        filters = self.resolve(stream_dict.get(b"Filter"))
        if filters is None:
            filters = []
        elif not isinstance(filters, list):
            filters = [filters]
        params = self.resolve(stream_dict.get(b"DecodeParms"))
        if not isinstance(params, list):
            params = [params] * len(filters) if len(filters) <= 1 \
                else [params] + [None] * (len(filters) - 1)
        data = raw
        for index, name in enumerate(filters):
            name = _FILTER_ALIASES.get(bytes(self.resolve(name) or b""),
                                       bytes(self.resolve(name) or b""))
            parameters = self.resolve(params[index]) \
                if index < len(params) else None
            if not isinstance(parameters, dict):
                parameters = {}
            if name == b"FlateDecode":
                data = _inflate(data, budget)
            elif name == b"LZWDecode":
                early = self.resolve(parameters.get(b"EarlyChange", 1))
                data = _lzw_decode(data, budget, early)
            elif name == b"ASCIIHexDecode":
                data = _ascii_hex_decode(data, budget)
            elif name == b"ASCII85Decode":
                data = _ascii85_decode(data, budget)
            elif name == b"RunLengthDecode":
                data = _run_length_decode(data, budget)
            else:
                raise PdfRejected(budget.unsupported("filter", name))
            if name in (b"FlateDecode", b"LZWDecode"):
                data = self._unpredict(data, parameters)
        return data

    def _unpredict(self, data, parameters):
        """Undo the predictor ``parameters`` name (ISO 32000-1, 7.4.4.4):
        none (1), TIFF (2) or a PNG predictor (10 and above)."""
        predictor = self.resolve(parameters.get(b"Predictor", 1))
        if predictor == 1:
            return data
        columns = self.resolve(parameters.get(b"Columns", 1))
        colors = self.resolve(parameters.get(b"Colors", 1))
        bits = self.resolve(parameters.get(b"BitsPerComponent", 8))
        if isinstance(predictor, int) and predictor >= 10:
            return _png_unpredict(data, columns, colors, bits)
        if predictor == 2:
            return _tiff_unpredict(data, columns, colors, bits)
        raise PdfRejected("PDF structure uses an unsupported predictor")

    def resolve(self, value):
        """Follow indirect references until a direct object (bounded, and
        refusing reference cycles)."""
        hops = 0
        while isinstance(value, Ref):
            number = value[0]
            if number in self._resolving or hops > _MAX_RESOLUTION_DEPTH:
                raise PdfRejected("PDF references loop")
            hops += 1
            self._resolving.append(number)
            try:
                value = self._load_object(number)
            finally:
                self._resolving.pop()
        return value

    def _load_object(self, number):
        if number in self._compressed:
            stream_number, index = self._compressed[number]
            return self._from_object_stream(stream_number, index, number)
        offset = self._offsets.get(number)
        if offset is None:
            return None  # a free or absent object is the null object
        return self._object_at(offset, number)[1]

    def _from_object_stream(self, stream_number, index, number):
        cached = self._object_streams.get(stream_number)
        if cached is None:
            offset = self._offsets.get(stream_number)
            if offset is None:
                raise PdfRejected("PDF object stream is missing")
            stream_dict, data = self._stream_at(offset, stream_number)
            count = stream_dict.get(b"N")
            first = stream_dict.get(b"First")
            if not isinstance(count, int) or not isinstance(first, int):
                raise PdfRejected("PDF object stream is malformed")
            header = Parser(lambda o, n: data[o:o + n], 0)
            pairs = [(header.integer(), header.integer()) for _i in range(count)]
            cached = (data, first, pairs)
            self._object_streams[stream_number] = cached
        data, first, pairs = cached
        if not 0 <= index < len(pairs) or pairs[index][0] != number:
            raise PdfRejected("PDF object stream index is inconsistent")
        parser = Parser(lambda o, n: data[o:o + n], first + pairs[index][1])
        return parser.value()

    # -- pages ----------------------------------------------------------------
    def catalog(self):
        root = self.resolve(self.trailer.get(b"Root"))
        if not isinstance(root, dict):
            raise PdfRejected("PDF has no document catalog")
        return root

    def pages(self):
        """Yield ``(number, attributes, node)`` for every page, in document
        order: its 1-based number, the page-box attributes it has or inherits
        (``MediaBox``, ``CropBox``, ``Rotate``, ``UserUnit``, ``Resources``),
        and its own page dictionary. Bounded by tree depth and by
        ``max_image_frames`` pages; a looping or malformed tree is refused."""
        for number, attributes, node, _reference in self._page_entries():
            yield number, attributes, node

    def page_numbers(self):
        """``{object number: page number}`` for every page given by an
        indirect reference -- how a structure element's ``/Pg`` names its
        page (ISO 32000-1, 14.7.2) -- walked as :meth:`pages` walks."""
        return {reference[0]: number
                for number, _attributes, _node, reference
                in self._page_entries() if isinstance(reference, Ref)}

    def _page_entries(self):
        """The page tree walk :meth:`pages` and :meth:`page_numbers` share:
        ``(number, attributes, node, reference)``, ``reference`` the page's
        indirect reference (or the node itself when the tree holds it
        directly)."""
        stack = [(self.catalog().get(b"Pages"), {}, 0)]
        visited = set()
        count = 0
        while stack:
            node_ref, inherited, depth = stack.pop()
            if depth > _MAX_TREE_DEPTH:
                raise PdfRejected("PDF page tree is too deep")
            if isinstance(node_ref, Ref):
                if node_ref[0] in visited:
                    raise PdfRejected("PDF page tree loops")
                visited.add(node_ref[0])
            node = self.resolve(node_ref)
            if not isinstance(node, dict):
                raise PdfRejected("PDF page tree node is malformed")
            inherited = dict(inherited)
            for key in (b"MediaBox", b"CropBox", b"Rotate", b"UserUnit",
                        b"Resources"):
                if key in node:
                    inherited[key] = node[key]
            kids = node.get(b"Kids")
            if node.get(b"Type") == b"Pages" or (
                    b"Type" not in node and kids is not None):
                kids = self.resolve(kids)
                if not isinstance(kids, list):
                    raise PdfRejected("PDF page tree node has no kids")
                for kid in reversed(kids):
                    stack.append((kid, inherited, depth + 1))
                continue
            count += 1
            if count > self._limits.max_image_frames:
                raise ImportLimitError(
                    "image frames", count, self._limits.max_image_frames)
            yield count, inherited, node, node_ref

    def box(self, value):
        """The rectangle ``value`` (ISO 32000-1, 7.9.5) normalized to
        ``(x0, y0, x1, y1)`` with x0 <= x1 and y0 <= y1, or None when it is
        not four numbers."""
        box = self.resolve(value)
        if not isinstance(box, list) or len(box) != 4:
            return None
        numbers = [self.resolve(v) for v in box]
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   for v in numbers):
            return None
        x0, y0, x1, y1 = (float(v) for v in numbers)
        return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)

    def displayed_box(self, attributes):
        """What a page with the (inherited) ``attributes`` displays, and how
        it is turned: ``(box, rotate, width, height)`` -- ``box`` its crop
        box (its media box by default) clipped to its media box
        (ISO 32000-1, 14.11.2), in default user space; ``rotate`` its
        ``/Rotate`` in 0, 90, 180 or 270 (7.7.3.3); ``width`` and ``height``
        its displayed size in points, the box's own axes swapped for a
        quarter turn. Refused (:class:`PdfRejected`) with no valid media
        box, an empty box, a ``/UserUnit`` other than 1, or a rotation not a
        multiple of 90."""
        media = self.box(attributes.get(b"MediaBox"))
        if media is None:
            raise PdfRejected("PDF page has no valid MediaBox")
        crop = self.box(attributes.get(b"CropBox")) or media
        x0, y0 = max(crop[0], media[0]), max(crop[1], media[1])
        x1, y1 = min(crop[2], media[2]), min(crop[3], media[3])
        width, height = x1 - x0, y1 - y0
        if width <= 0 or height <= 0:
            raise PdfRejected("PDF page box is empty")
        unit = self.resolve(attributes.get(b"UserUnit", 1))
        if unit != 1:
            raise PdfRejected("PDF UserUnit is not supported")
        rotate = self.resolve(attributes.get(b"Rotate", 0))
        if not isinstance(rotate, int) or rotate % 90:
            raise PdfRejected("PDF page rotation is not a multiple of 90")
        rotate %= 360
        if rotate % 180:
            width, height = height, width
        return (x0, y0, x1, y1), rotate, width, height


def _png_unpredict(data, columns, colors, bits):
    """Undo the PNG row predictors (filter types 0-4) of a predicted stream."""
    if not all(isinstance(v, int) and v > 0 for v in (columns, colors, bits)):
        raise PdfRejected("PDF predictor parameters are malformed")
    pixel = max(1, (colors * bits + 7) // 8)
    row = (columns * colors * bits + 7) // 8
    out = bytearray()
    previous = bytearray(row)
    position = 0
    while position < len(data):
        kind = data[position]
        current = bytearray(data[position + 1:position + 1 + row])
        position += 1 + row
        if len(current) != row:
            raise PdfRejected("PDF predicted stream is short")
        for i in range(row):
            left = current[i - pixel] if i >= pixel else 0
            up = previous[i]
            corner = previous[i - pixel] if i >= pixel else 0
            if kind == 1:
                current[i] = (current[i] + left) & 0xFF
            elif kind == 2:
                current[i] = (current[i] + up) & 0xFF
            elif kind == 3:
                current[i] = (current[i] + ((left + up) >> 1)) & 0xFF
            elif kind == 4:
                estimate = left + up - corner
                pa, pb, pc = (abs(estimate - left), abs(estimate - up),
                              abs(estimate - corner))
                pick = left if pa <= pb and pa <= pc else (
                    up if pb <= pc else corner)
                current[i] = (current[i] + pick) & 0xFF
            elif kind != 0:
                raise PdfRejected("PDF predictor row type is invalid")
        out += current
        previous = current
    return bytes(out)


# The single-character escapes of a literal string (ISO 32000-1, Table 3).
_ESCAPES = {0x6E: 0x0A, 0x72: 0x0D, 0x74: 0x09, 0x62: 0x08, 0x66: 0x0C,
            0x28: 0x28, 0x29: 0x29, 0x5C: 0x5C}
_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")
# An inline image's longest data: ISO 32000-1 (8.9.7) advises inline images
# of at most 4 KB; this bound is far above that and still bounds the scan.
_MAX_INLINE_IMAGE_BYTES = 1 << 24
# The abbreviated filter names an inline image may use (ISO 32000-1,
# Table 94), each read as its full name.
_FILTER_ALIASES = {b"AHx": b"ASCIIHexDecode", b"A85": b"ASCII85Decode",
                   b"LZW": b"LZWDecode", b"Fl": b"FlateDecode",
                   b"RL": b"RunLengthDecode"}


class _Budget:
    """One named decoding budget: the bytes spent from it, refused past
    ``cap`` (``ImportLimitError`` naming ``resource``). ``label`` names
    what it bounds in a refusal's words."""

    __slots__ = ("resource", "cap", "label", "used")

    def __init__(self, resource, cap, label=None):
        self.resource = resource
        self.cap = int(cap)
        self.label = label or ("structure" if resource == "image metadata "
                               "bytes" else "stream")
        self.used = 0

    @property
    def remaining(self):
        return self.cap - self.used

    def charge(self, amount):
        self.used += amount
        if self.used > self.cap:
            raise ImportLimitError(self.resource, self.used, self.cap)

    def unsupported(self, what, name):
        """The refusal of an unsupported filter: for the structure, in the
        words a structure probe has always used."""
        if self.label == "structure":
            return "PDF structure uses an unsupported %s" % what
        return "PDF stream uses an unsupported %s (%s)" % (
            what, name.decode("latin-1"))


def _decode_name(raw):
    """A name's bytes with each ``#`` followed by two hexadecimal digits read
    as the byte they state (ISO 32000-1, 7.3.5)."""
    if b"#" not in raw:
        return raw
    out = bytearray()
    i = 0
    while i < len(raw):
        c = raw[i]
        if (c == 0x23 and i + 2 < len(raw) and raw[i + 1] in _HEX_DIGITS
                and raw[i + 2] in _HEX_DIGITS):
            out.append(int(raw[i + 1:i + 3], 16))
            i += 3
            continue
        out.append(c)
        i += 1
    return bytes(out)


def _inflate(data, budget):
    """``FlateDecode``: zlib data inflated, at most ``budget``'s remainder
    plus one byte produced, so a bomb is refused, not expanded."""
    inflater = zlib.decompressobj()
    try:
        out = inflater.decompress(data, max(1, budget.remaining + 1))
    except zlib.error:
        raise PdfRejected("PDF compressed %s is damaged"
                          % budget.label) from None
    budget.charge(len(out))
    return out


def _lzw_decode(data, budget, early_change):
    """``LZWDecode`` (ISO 32000-1, 7.4.4.2): codes of 9 to 12 bits, most
    significant bit first; 256 clears the table, 257 ends the data; the code
    width grows one code early when ``early_change`` is 1 (the default)."""
    if early_change not in (0, 1):
        raise PdfRejected("PDF LZW EarlyChange is malformed")
    table = [bytes((i,)) for i in range(256)] + [b"", b""]
    width = 9
    previous = None
    buffer = 0
    held = 0
    position = 0
    out = bytearray()
    while True:
        while held < width:
            if position >= len(data):
                budget.charge(len(out))
                return bytes(out)
            buffer = ((buffer << 8) | data[position]) & 0xFFFFFFFF
            position += 1
            held += 8
        code = (buffer >> (held - width)) & ((1 << width) - 1)
        held -= width
        if code == 256:
            del table[258:]
            width = 9
            previous = None
            continue
        if code == 257:
            break
        if code < len(table):
            entry = table[code]
            if previous is not None and len(table) < 4096:
                table.append(previous + entry[:1])
        elif code == len(table) and previous is not None:
            entry = previous + previous[:1]
            if len(table) < 4096:
                table.append(entry)
        else:
            raise PdfRejected("PDF LZW data is damaged")
        out += entry
        if len(out) > budget.remaining:
            budget.charge(len(out))
        previous = entry
        if len(table) + early_change >= (1 << width) and width < 12:
            width += 1
    budget.charge(len(out))
    return bytes(out)


def _ascii_hex_decode(data, budget):
    """``ASCIIHexDecode`` (ISO 32000-1, 7.4.2): hexadecimal digit pairs,
    white space ignored, ``>`` ending the data, an odd final digit read as
    followed by 0."""
    end = data.find(b">")
    digits = bytes(b for b in (data if end < 0 else data[:end])
                   if b not in _WHITESPACE)
    if any(b not in _HEX_DIGITS for b in digits):
        raise PdfRejected("PDF ASCIIHex data holds a non-hex character")
    if len(digits) % 2:
        digits += b"0"
    budget.charge(len(digits) // 2)
    return bytes.fromhex(digits.decode("ascii"))


def _ascii85_decode(data, budget):
    """``ASCII85Decode`` (ISO 32000-1, 7.4.3): base-85 groups, ``z`` for
    four zero bytes, white space ignored, ``~>`` ending the data -- read by
    the standard library's Ascii85 decoder, which implements exactly that
    encoding once the end marker is taken off."""
    end = data.find(b"~>")
    payload = data if end < 0 else data[:end]
    try:
        out = base64.a85decode(payload, adobe=False,
                               ignorechars=_WHITESPACE)
    except ValueError:
        raise PdfRejected("PDF ASCII85 data is damaged") from None
    budget.charge(len(out))
    return out


def _run_length_decode(data, budget):
    """``RunLengthDecode`` (ISO 32000-1, 7.4.5): a length byte 0-127 copies
    the next length + 1 bytes, 129-255 repeats the next byte 257 - length
    times, 128 ends the data."""
    out = bytearray()
    position = 0
    while position < len(data):
        length = data[position]
        position += 1
        if length == 128:
            break
        if length < 128:
            chunk = data[position:position + length + 1]
            if len(chunk) != length + 1:
                raise PdfRejected("PDF RunLength data is truncated")
            out += chunk
            position += length + 1
        else:
            if position >= len(data):
                raise PdfRejected("PDF RunLength data is truncated")
            out += bytes((data[position],)) * (257 - length)
            position += 1
        if len(out) > budget.remaining:
            budget.charge(len(out))
    budget.charge(len(out))
    return bytes(out)


def _tiff_unpredict(data, columns, colors, bits):
    """Undo TIFF predictor 2 (ISO 32000-1, 7.4.4.4): each component is
    stored as its difference from the same component of the pixel to its
    left, for 8- and 16-bit components."""
    if not all(isinstance(v, int) and v > 0 for v in (columns, colors, bits)):
        raise PdfRejected("PDF predictor parameters are malformed")
    if bits not in (8, 16):
        raise PdfRejected("PDF TIFF predictor with %d-bit components is "
                          "not supported" % bits)
    size = bits // 8
    row = columns * colors * size
    out = bytearray(data)
    stride = colors * size
    for start in range(0, len(out) - row + 1, row):
        for i in range(start + stride, start + row, size):
            if size == 1:
                out[i] = (out[i] + out[i - stride]) & 0xFF
            else:
                value = ((out[i] << 8 | out[i + 1])
                         + (out[i - stride] << 8 | out[i - stride + 1])) \
                    & 0xFFFF
                out[i], out[i + 1] = value >> 8, value & 0xFF
    return bytes(out)
