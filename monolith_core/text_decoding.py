"""monolith_core.text_decoding -- turning a text file's bytes into text, the
one way every text-format adapter (Markdown, plain text) does it.

A text file does not name its encoding, so the decision is stated, never
guessed silently:

* a byte order mark names it exactly: UTF-8, UTF-16 or UTF-32 (little- or
  big-endian); the mark itself is not text;
* without one, bytes that are valid UTF-8 throughout are UTF-8;
* anything else is read as Windows-1252 -- the encoding the WHATWG Encoding
  Standard gives text labelled Latin-1, and the usual one for older files
  written on Windows -- and the decision is REPORTED, so the reader can choose
  another. Its five unassigned bytes (0x81, 0x8D, 0x8F, 0x90, 0x9D) are the
  control characters of the same number, as that standard's index maps
  them, so every byte decodes.

A reader's own choice (:data:`ENCODINGS` other than ``"auto"``) always
decodes: a byte sequence that is invalid in the chosen encoding becomes
U+FFFD, and how many were replaced is reported. A leading mark of the chosen
encoding is dropped.

:func:`line_endings` counts a text's line endings (CR LF, LF, lone CR), which
every text adapter reports and then reads alike.

Every codec used is imported here, at module level: the confined import
worker refuses imports once it starts, and a codec module otherwise loads on
its first use.

Qt-free; imports nothing from Monolith.
"""

import codecs
import encodings.cp1252
import encodings.latin_1
import encodings.utf_16_be
import encodings.utf_16_le
import encodings.utf_32_be
import encodings.utf_32_le
import encodings.utf_8

# The codec modules every decoding here uses, loaded with this module --
# before the confined worker refuses further imports.
CODEC_MODULES = (encodings.cp1252, encodings.latin_1, encodings.utf_16_be,
                 encodings.utf_16_le, encodings.utf_32_be,
                 encodings.utf_32_le, encodings.utf_8)

# The encodings a reader may choose; "auto" (the default) is the rule above.
ENCODINGS = ("auto", "utf-8", "windows-1252", "iso-8859-1", "utf-16-le",
             "utf-16-be")

# Byte order marks, longest first: the UTF-32 little-endian mark begins with
# the UTF-16 little-endian one.
_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
_MARK_OF = {name: mark for mark, name in _BOMS}

# Windows-1252 as the WHATWG index defines it: each byte to its character,
# the five bytes the code page leaves unassigned to the control character of
# the same number.
_CP1252_UNASSIGNED = frozenset((0x81, 0x8D, 0x8F, 0x90, 0x9D))
_WINDOWS_1252 = {}
for _byte in range(256):
    _WINDOWS_1252[_byte] = (
        chr(_byte) if _byte in _CP1252_UNASSIGNED
        else bytes((_byte,)).decode("cp1252"))
_WINDOWS_1252_TABLE = str.maketrans(
    {chr(_byte): _WINDOWS_1252[_byte] for _byte in range(256)})
del _byte


class DecodedText:
    """A decoded text file: its ``text``; the ``encoding`` it was read in
    (a codec name); ``bom`` -- the encoding the byte order mark it began with
    names (the mark itself dropped), or None; ``how`` -- ``"bom"`` (named by
    its mark), ``"utf-8"`` (valid UTF-8 throughout), ``"assumed"``
    (Windows-1252, by the rule for anything else) or ``"chosen"`` (the
    reader's choice); and ``replaced`` -- how many invalid byte sequences
    became U+FFFD (non-zero only for a chosen encoding, or for a file whose
    mark names an encoding the rest of it does not follow)."""

    __slots__ = ("text", "encoding", "bom", "how", "replaced")

    def __init__(self, text, encoding, bom, how, replaced):
        self.text = text
        self.encoding = encoding
        self.bom = bom
        self.how = how
        self.replaced = replaced


def _bom_of(data):
    for mark, name in _BOMS:
        if data.startswith(mark):
            return mark, name
    return None, None


def _windows_1252(data):
    return data.decode("latin-1").translate(_WINDOWS_1252_TABLE)


def decode_text(data, choice="auto"):
    """``data`` (bytes) decoded as :data:`ENCODINGS` ``choice`` says -- a
    :class:`DecodedText`. ``ValueError`` for a choice not in
    :data:`ENCODINGS`."""
    if choice not in ENCODINGS:
        raise ValueError("unknown text encoding choice %r" % (choice,))
    data = bytes(data)
    if choice == "auto":
        mark, name = _bom_of(data)
        if mark is not None:
            body = data[len(mark):]
            try:
                return DecodedText(body.decode(name), name, name, "bom", 0)
            except UnicodeDecodeError:
                # The mark names an encoding the rest does not follow: the
                # file is decoded as it says, with what is invalid replaced,
                # and reported.
                return _replacing(body, name, name, "bom")
        try:
            return DecodedText(data.decode("utf-8"), "utf-8", None, "utf-8",
                               0)
        except UnicodeDecodeError:
            return DecodedText(_windows_1252(data), "windows-1252", None,
                               "assumed", 0)
    bom = None
    mark = _MARK_OF.get(choice)
    if mark is not None and data.startswith(mark):
        data = data[len(mark):]
        bom = choice
    if choice == "windows-1252":
        return DecodedText(_windows_1252(data), choice, bom, "chosen", 0)
    return _replacing(data, choice, bom, "chosen")


def _replacing(data, name, bom, how):
    """``data`` decoded as ``name``, each invalid sequence replaced by
    U+FFFD and counted."""
    strict = codecs.getincrementaldecoder(name)(errors="strict")
    out = []
    replaced = 0
    position = 0
    while True:
        try:
            out.append(strict.decode(data[position:], final=True))
            break
        except UnicodeDecodeError as ex:
            # ``ex.start`` / ``ex.end`` are offsets into the slice decoded.
            out.append(data[position:position + ex.start].decode(name))
            out.append("\ufffd")
            replaced += 1
            position += ex.end
            strict.reset()
    return DecodedText("".join(out), name, bom, how, replaced)


def line_endings(text):
    """``{"crlf": n, "lf": n, "cr": n}`` -- how many of each line ending
    ``text`` holds (a CR followed by LF is one CR LF, not a CR and an LF)."""
    crlf = text.count("\r\n")
    return {"crlf": crlf, "lf": text.count("\n") - crlf,
            "cr": text.count("\r") - crlf}


_ALLOWED_CONTROLS = frozenset("\t\n\x0c\r")


def text_signature(header):
    """How a file's first bytes ``header`` read as text: ``"bom"`` (they
    begin with a byte order mark); ``"utf-8"`` (valid UTF-8 -- a sequence
    the header cuts short allowed -- holding no control character but tab,
    line feed, form feed and carriage return); ``"8-bit"`` (no NUL byte,
    but not that); or None (a NUL byte and no mark: UTF-8 and Windows-1252
    text never holds one, and a binary format almost always does)."""
    header = bytes(header)
    mark, _name = _bom_of(header)
    if mark is not None:
        return "bom"
    if b"\x00" in header:
        return None
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    try:
        text = decoder.decode(header, final=False)
    except UnicodeDecodeError:
        return "8-bit"
    if any((char < " " and char not in _ALLOWED_CONTROLS) or char == "\x7f"
           for char in text):
        return "8-bit"
    return "utf-8"


def decoding_findings(decoded):
    """What a text adapter reports about how its source was read, as
    ``(code, severity, params)``: the encoding a byte order mark named, the
    encoding assumed or chosen, invalid sequences replaced, more than one
    kind of line ending, NUL characters. Valid UTF-8 read as UTF-8 with one
    kind of line ending needs no finding."""
    findings = []
    if decoded.how == "bom":
        findings.append(("text.encoding.bom", "info",
                         {"encoding": decoded.encoding}))
    elif decoded.how == "assumed":
        findings.append(("text.encoding.assumed", "warning",
                         {"encoding": decoded.encoding}))
    elif decoded.how == "chosen":
        findings.append(("text.encoding.chosen", "info",
                         {"encoding": decoded.encoding}))
    if decoded.replaced:
        findings.append(("text.encoding.replaced", "warning",
                         {"encoding": decoded.encoding,
                          "count": decoded.replaced}))
    endings = line_endings(decoded.text)
    if sum(1 for count in endings.values() if count) > 1:
        findings.append(("text.line_endings.mixed", "info", dict(endings)))
    nuls = decoded.text.count("\x00")
    if nuls:
        findings.append(("text.nul_characters", "warning", {"count": nuls}))
    return findings
