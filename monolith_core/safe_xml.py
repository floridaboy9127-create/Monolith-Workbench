"""monolith_core.safe_xml -- parsing untrusted XML safely.

The one hardened XML parser every untrusted XML format Monolith reads goes
through -- SVG images (``svg_probe``) and the parts of Office Open XML packages
(``ooxml_package``) -- so the hardening exists once. The import specification
requires "a hardened XML parser configured without external entity or network
resolution". :class:`HardenedXmlParser` configures expat so that no entity can
ever expand and nothing is ever resolved:

* parameter-entity parsing is turned off;
* a document type declaration is REFUSED -- without a DTD no entity can be
  declared, so entity-expansion ("billion laughs") and external-entity attacks
  are impossible whatever the expat version -- and so is any entity
  declaration or external entity reference. A caller may accept named
  document types, each exactly as written (its name, public and system
  identifiers: :data:`XHTML1_TRANSITIONAL`, the one an OCR engine's XHTML
  output carries), and only without an internal subset: no entity can be
  declared still, the external DTD is never read (parameter entities are
  never parsed), and an entity reference such a DTD would define -- skipped,
  not an error, once a DTD is declared -- is refused;
* processing instructions are refused or ignored, as the caller's format
  requires;
* the number of elements and their nesting depth are held to the caller's
  budgets, counted before the caller sees each element, raising
  ``ImportLimitError``.

XML is read in a closed set of encodings (:func:`readable_encoding`): the
ones expat decodes itself -- UTF-8, UTF-16 (either byte order), ISO-8859-1 and
US-ASCII, each by the name expat knows it by -- and, by any name Python gives
them, the codecs in :data:`CODEC_MODULES`, which are imported here. Any other
encoding a document's XML declaration names (:func:`declared_encoding`) is
refused before expat sees it, as not well-formed: expat asks Python to decode
an encoding it does not know itself, and Python would import that codec's
module on first use -- which the confined import worker refuses, and which
would make the worker and the application read the same document
differently. Python's codecs are read by expat one byte at a time, so a
multi-byte one (UTF-16 or UTF-32 named some other way) is refused here too, as
expat would refuse it.

A refusal is reported through the caller's ``refuse(kind, detail)``, so each
format states it in its own terms; malformed XML raises
:class:`XmlNotWellFormed` carrying expat's own message, or the reason its
declared encoding is not read.
:func:`parse_element_tree` builds a bounded tree of :class:`XmlElement` for
formats read as a whole, each element recording where it starts in the source
(byte offset, line, column) for the import report's source spans.
Event-driven throughout, so no depth the budget allows can exhaust Python's
recursion limit.

Qt-free.
"""

import encodings
import encodings.aliases
import encodings.ascii
import encodings.cp1250
import encodings.cp1252
import encodings.cp437
import encodings.cp850
import encodings.iso8859_15
import encodings.iso8859_2
import encodings.latin_1
import encodings.mac_roman
import encodings.utf_16_be
import encodings.utf_16_le
import encodings.utf_8
import encodings.utf_8_sig
import re
import types
import xml.parsers.expat

from .import_limits import ImportLimitError


# The namespace the ``xml`` prefix is bound to by definition (Namespaces in
# XML 1.0, section 3), in scope everywhere without a declaration.
XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"
_ROOT_SCOPE = types.MappingProxyType({"xml": XML_NAMESPACE})

# What to do with a processing instruction.
REFUSE = "refuse"
IGNORE = "ignore"

# A document type a caller may accept (``doctypes``): its name, public
# identifier and system identifier, exactly as an XHTML 1.0 Transitional
# document declares them.
XHTML1_TRANSITIONAL = (
    "html", "-//W3C//DTD XHTML 1.0 Transitional//EN",
    "http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd")

# The refusal kinds reported to ``refuse(kind, detail)``.
DOCTYPE = "doctype"
ENTITY = "entity"
EXTERNAL_ENTITY = "external_entity"
# An entity reference nothing in the document defines: reported only once a
# document type was accepted (without one it is not well-formed).
UNDEFINED_ENTITY = "undefined_entity"
INSTRUCTION = "instruction"

# The encodings expat decodes itself, by the names it knows them by, compared
# without regard to case (expat's xmltok.c, ``encodingNames``).
EXPAT_ENCODINGS = frozenset((
    "iso-8859-1", "us-ascii", "utf-8", "utf-16", "utf-16be", "utf-16le"))

# The codec modules expat may ask Python to decode an encoding with: the
# 8-bit encodings Monolith reads text in elsewhere (``text_decoding``,
# ``latex_reader``) and UTF-8 by a name expat does not know, which expat reads
# one byte at a time like any other -- loaded with this module, before the
# confined import worker refuses further imports.
CODEC_MODULES = (
    encodings.ascii, encodings.cp1250, encodings.cp1252, encodings.cp437,
    encodings.cp850, encodings.iso8859_15, encodings.iso8859_2,
    encodings.latin_1, encodings.mac_roman, encodings.utf_8,
    encodings.utf_8_sig)
_CODECS = frozenset(module.__name__.rpartition(".")[2]
                    for module in CODEC_MODULES)

# An XML declaration (XML 1.0, production 23) exactly as expat accepts one --
# expat's xmltok.c, ``doParseXmlDecl`` and ``parsePseudoAttribute``: a
# ``version``, then an optional ``encoding`` whose name begins with a letter,
# then an optional ``standalone`` of ``yes`` or ``no``, each after white space,
# each value of letters, digits, ``.``, ``-`` and ``_`` between matching
# quotes, and only white space after them. Expat reads the encoding a
# declaration names only once it has accepted the whole declaration, so one
# this does not match names none.
_DECLARATION = "<?xml"
_XML_DECLARATION = re.compile(
    r"<\?xml"
    r"[ \t\r\n]+version[ \t\r\n]*=[ \t\r\n]*([\"'])[A-Za-z0-9._-]*\1"
    r"(?:[ \t\r\n]+encoding[ \t\r\n]*=[ \t\r\n]*([\"'])"
    r"([A-Za-z][A-Za-z0-9._-]*)\2)?"
    r"(?:[ \t\r\n]+standalone[ \t\r\n]*=[ \t\r\n]*([\"'])(?:yes|no)\4)?"
    r"[ \t\r\n]*\?>")

# How the start of a document is laid out in bytes (XML 1.0, appendix F): a
# byte order mark, or the first two characters of ``<?`` in UTF-16 without
# one -- each with the codec its declaration is read in and the bytes it
# skips -- else an ASCII-compatible encoding. Those codecs' modules are
# imported above, with the ones expat may ask for.
_LAYOUTS = (
    (b"\xef\xbb\xbf", "latin-1", 3),
    (b"\xff\xfe", "utf-16-le", 2),
    (b"\xfe\xff", "utf-16-be", 2),
    (b"<\x00?\x00", "utf-16-le", 0),
    (b"\x00<\x00?", "utf-16-be", 0),
)


def readable_encoding(name):
    """Whether XML in the encoding ``name`` is read (see the module
    documentation): an encoding expat decodes itself, named as expat names
    it, or one of :data:`CODEC_MODULES` by any name Python's codec registry
    gives it -- resolved as the registry resolves a name, without loading
    any codec."""
    try:
        if name.encode("ascii").lower().decode("ascii") in EXPAT_ENCODINGS:
            return True
    except UnicodeEncodeError:
        pass
    key = encodings.normalize_encoding(
        name.lower().replace("-", "_").replace(" ", "_"))
    aliases = encodings.aliases.aliases
    module = aliases.get(key) or aliases.get(key.replace(".", "_")) or key
    return module in _CODECS


def declared_encoding(data):
    """The encoding the XML declaration at the very start of ``data`` (bytes)
    names, or None when it names none -- read in the layout the document's
    first bytes give it. A declaration expat would not accept, or one never
    closed, names none: expat reads no encoding from it."""
    data = bytes(data)
    codec, skip = "latin-1", 0
    for start, layout_codec, layout_skip in _LAYOUTS:
        if data.startswith(start):
            codec, skip = layout_codec, layout_skip
            break
    width = len("?".encode(codec))
    opening = data[skip:skip + len(_DECLARATION) * width]
    if opening.decode(codec, "replace") != _DECLARATION:
        return None
    end_mark = "?>".encode(codec)
    end = data.find(end_mark, skip)
    while end != -1 and (end - skip) % width:
        end = data.find(end_mark, end + 1)
    if end == -1:
        return None
    text = data[skip:end + len(end_mark)].decode(codec, "replace")
    match = _XML_DECLARATION.fullmatch(text)
    return None if match is None else match.group(3)


class XmlNotWellFormed(ValueError):
    """The input is not well-formed XML; the message is expat's own, or the
    reason its declared encoding is not read."""


class XmlRejected(ValueError):
    """The input uses an XML construct :func:`parse_element_tree` refuses (a
    document type, entity declaration, external entity or -- where refused --
    a processing instruction)."""


class HardenedXmlParser:
    """One hardened parse of untrusted XML, delivered to ``handler``'s
    ``start(name, attributes, depth)``, ``end(name, depth)`` and
    ``text(data)``. Names are ``"namespace local"`` (a space separates them)
    or a bare local name. ``max_nodes`` / ``max_depth`` are the element and
    nesting budgets, reported as ``nodes_label`` / ``depth_label``;
    ``refuse(kind, detail)`` must raise; ``processing_instructions`` is
    :data:`REFUSE` or :data:`IGNORE`; ``encoding``, when given, overrides the
    document's declared encoding. :meth:`position` gives the current
    element's source position while a handler runs, and :meth:`namespaces`
    the namespace declarations in scope at the element being started.
    ``doctypes`` are the document types accepted, each a ``(name,
    public_id, system_id)`` triple matched exactly (see the module
    documentation); any other is refused."""

    def __init__(self, handler, *, max_nodes, max_depth, nodes_label,
                 depth_label, refuse, processing_instructions=REFUSE,
                 encoding=None, doctypes=()):
        if processing_instructions not in (REFUSE, IGNORE):
            raise ValueError("processing_instructions must be %r or %r"
                             % (REFUSE, IGNORE))
        if encoding is not None and not readable_encoding(encoding):
            raise ValueError("XML is not read in the encoding %r" % (encoding,))
        self._handler = handler
        self._max_nodes = max_nodes
        self._max_depth = max_depth
        self._nodes_label = nodes_label
        self._depth_label = depth_label
        self._refuse = refuse
        self._instructions = processing_instructions
        self._encoding = encoding
        self._doctypes = frozenset(tuple(d) for d in doctypes)
        self._nodes = 0
        self._depth = 0
        self._parser = None
        # The in-scope declarations, one mapping per open element; an element
        # declaring none shares its parent's (read-only) mapping.
        self._scopes = [_ROOT_SCOPE]
        self._declared = {}

    def parse(self, data):
        """Parse ``data`` (bytes) completely."""
        if self._encoding is None:
            declared = declared_encoding(data)
            if declared is not None and not readable_encoding(declared):
                raise XmlNotWellFormed(
                    "the encoding %r its XML declaration names is not one "
                    "XML is read in" % (declared,))
        parser = xml.parsers.expat.ParserCreate(
            encoding=self._encoding, namespace_separator=" ")
        parser.SetParamEntityParsing(
            xml.parsers.expat.XML_PARAM_ENTITY_PARSING_NEVER)
        parser.StartDoctypeDeclHandler = self._doctype
        parser.EntityDeclHandler = self._refuse_entity
        parser.SkippedEntityHandler = self._refuse_skipped_entity
        parser.ExternalEntityRefHandler = self._refuse_external_entity
        if self._instructions == REFUSE:
            parser.ProcessingInstructionHandler = self._refuse_instruction
        parser.StartNamespaceDeclHandler = self._declare
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self._handler.text
        self._parser = parser
        try:
            parser.Parse(bytes(data), True)
        except xml.parsers.expat.ExpatError as ex:
            raise XmlNotWellFormed(str(ex)) from None
        finally:
            self._parser = None

    def position(self):
        """``(byte_offset, line, column)`` of the current parse event."""
        parser = self._parser
        return (parser.CurrentByteIndex, parser.CurrentLineNumber,
                parser.CurrentColumnNumber)

    def namespaces(self):
        """The namespace declarations in scope at the element being started:
        a read-only mapping from prefix (``""`` for the default namespace) to
        namespace name."""
        return self._scopes[-1]

    def _declare(self, prefix, uri):
        # Reported before the start of the element that declares it.
        self._declared["" if prefix is None else prefix] = uri

    def _doctype(self, name, system_id, public_id, has_internal_subset):
        if has_internal_subset or \
                (name, public_id, system_id) not in self._doctypes:
            self._refuse(DOCTYPE, None)

    def _refuse_skipped_entity(self, name, _is_parameter_entity):
        # Reached only once a document type was accepted: without one, an
        # undefined entity is not well-formed, and expat stops on it.
        self._refuse(UNDEFINED_ENTITY, name)

    def _refuse_entity(self, *_args):
        self._refuse(ENTITY, None)

    def _refuse_external_entity(self, *_args):
        self._refuse(EXTERNAL_ENTITY, None)

    def _refuse_instruction(self, target, _data):
        self._refuse(INSTRUCTION, target)

    def _start(self, name, attributes):
        self._nodes += 1
        if self._nodes > self._max_nodes:
            raise ImportLimitError(self._nodes_label, self._nodes,
                                   self._max_nodes)
        self._depth += 1
        if self._depth > self._max_depth:
            raise ImportLimitError(self._depth_label, self._depth,
                                   self._max_depth)
        scope = self._scopes[-1]
        if self._declared:
            merged = dict(scope)
            for prefix, uri in self._declared.items():
                if uri:
                    merged[prefix] = uri
                else:
                    merged.pop(prefix, None)
            scope = types.MappingProxyType(merged)
            self._declared = {}
        self._scopes.append(scope)
        self._handler.start(name, attributes, self._depth)

    def _end(self, name):
        self._handler.end(name, self._depth)
        self._scopes.pop()
        self._depth -= 1


class XmlElement:
    """One element of a :func:`parse_element_tree` tree: ``namespace`` and
    ``local`` name, ``qname`` (the name exactly as written, prefix included),
    ``attributes`` (keyed ``"namespace local"`` or a bare local name),
    ``children`` -- elements and text strings in document order -- and its
    exact extent in the source: ``offset`` (its first byte, the ``<`` of its
    start tag) to ``end_offset`` (just past its last byte), with the ``line``
    and ``column`` it starts at -- both 1-based, as editors number them --
    and ``namespaces``, the namespace declarations in scope at it (prefix,
    ``""`` for the default, to namespace name; read-only), for a prefix
    written in an attribute's value rather than a name."""

    __slots__ = ("namespace", "local", "qname", "attributes", "children",
                 "offset", "end_offset", "line", "column", "namespaces")

    def __init__(self, namespace, local, qname, attributes, offset, line,
                 column, namespaces=_ROOT_SCOPE):
        self.namespace = namespace
        self.local = local
        self.qname = qname
        self.attributes = attributes
        self.children = []
        self.offset = offset
        self.end_offset = None
        self.line = line
        self.column = column
        self.namespaces = namespaces

    def is_(self, namespace, local):
        return self.namespace == namespace and self.local == local

    def elements(self):
        """The child elements, in order."""
        return [c for c in self.children if isinstance(c, XmlElement)]

    def child(self, namespace, local):
        """The first child element with this name, or None."""
        for c in self.children:
            if isinstance(c, XmlElement) and c.is_(namespace, local):
                return c
        return None

    def children_named(self, namespace, local):
        return [c for c in self.children
                if isinstance(c, XmlElement) and c.is_(namespace, local)]

    def attr(self, namespace, local, default=None):
        """The attribute's value (``namespace`` None for an unqualified
        attribute), or ``default``."""
        key = local if namespace is None else "%s %s" % (namespace, local)
        return self.attributes.get(key, default)

    def text(self):
        """The element's own character data (its direct text children)."""
        return "".join(c for c in self.children if isinstance(c, str))


def _split(name):
    namespace, _sep, local = name.rpartition(" ")
    return (namespace or None), local


def _start_tag_extent(data, offset):
    """``(end, self_closing)`` of the start tag at ``data[offset]``: the index
    just past its ``>``, and whether it ends ``/>``. Quote-aware, since an
    attribute value may contain ``>``."""
    pos = offset
    while True:
        close = data.find(b">", pos)
        if close < 0:
            raise XmlNotWellFormed("unterminated start tag")
        dq = data.find(b'"', pos, close)
        sq = data.find(b"'", pos, close)
        quotes = [q for q in (dq, sq) if q >= 0]
        if not quotes:
            return close + 1, data[close - 1:close] == b"/"
        first = min(quotes)
        match = data.find(data[first:first + 1], first + 1)
        if match < 0:
            raise XmlNotWellFormed("unterminated attribute value")
        pos = match + 1


def _qualified_name(data, offset):
    """The element name as written in the start tag at ``data[offset]``."""
    end = offset + 1
    length = len(data)
    while end < length and data[end:end + 1] not in (
            b" ", b"\t", b"\r", b"\n", b"/", b">"):
        end += 1
    return data[offset + 1:end].decode("utf-8", "replace")


class _TreeBuilder:

    def __init__(self, data):
        self.root = None
        self._stack = []
        self._self_closing = []
        self._data = data
        self.parser = None

    def start(self, name, attributes, depth):
        namespace, local = _split(name)
        offset, line, column = self.parser.position()
        tag_end, self_closing = _start_tag_extent(self._data, offset)
        # expat numbers lines from 1 but columns from 0.
        element = XmlElement(namespace, local,
                             _qualified_name(self._data, offset), attributes,
                             offset, line, column + 1,
                             self.parser.namespaces())
        if self_closing:
            element.end_offset = tag_end
        if self._stack:
            self._stack[-1].children.append(element)
        else:
            self.root = element
        self._stack.append(element)

    def end(self, name, depth):
        element = self._stack.pop()
        if element.end_offset is None:
            # A non-empty element's end event is at the "</" of its end tag.
            index = self.parser.position()[0]
            close = self._data.find(b">", index)
            if close < 0:
                raise XmlNotWellFormed("unterminated end tag")
            element.end_offset = close + 1

    def text(self, data):
        if self._stack:
            children = self._stack[-1].children
            if children and isinstance(children[-1], str):
                children[-1] += data
            else:
                children.append(data)


_TREE_REFUSALS = {
    DOCTYPE: "XML document type declarations are not accepted",
    ENTITY: "XML entity declarations are not accepted",
    EXTERNAL_ENTITY: "XML external entities are not accepted",
    UNDEFINED_ENTITY: "XML entity references the document does not define "
                      "are not accepted",
    INSTRUCTION: "XML processing instructions are not accepted",
}


def _refuse_tree(kind, detail):
    message = _TREE_REFUSALS[kind]
    raise XmlRejected(message if detail is None
                      else "%s (%s)" % (message, detail))


def parse_element_tree(data, *, max_nodes, max_depth,
                       nodes_label="xml nodes",
                       depth_label="xml nesting depth",
                       processing_instructions=IGNORE, encoding=None,
                       doctypes=()):
    """Parse ``data`` (bytes) through :class:`HardenedXmlParser` into a tree
    and return its root :class:`XmlElement`. ``data`` must be in an
    ASCII-compatible encoding (UTF-8, or an 8-bit encoding), since element
    extents are found in its bytes; ``encoding`` overrides the declared one;
    ``doctypes`` are the document types accepted (none by default).
    Raises :class:`XmlRejected`, :class:`XmlNotWellFormed` or
    ``ImportLimitError``."""
    data = bytes(data)
    builder = _TreeBuilder(data)
    parser = HardenedXmlParser(
        builder, max_nodes=max_nodes, max_depth=max_depth,
        nodes_label=nodes_label, depth_label=depth_label,
        refuse=_refuse_tree, processing_instructions=processing_instructions,
        encoding=encoding, doctypes=doctypes)
    builder.parser = parser
    parser.parse(data)
    if builder.root is None:
        raise XmlNotWellFormed("no element found")
    return builder.root
