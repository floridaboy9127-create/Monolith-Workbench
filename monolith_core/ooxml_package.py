"""monolith_core.ooxml_package -- an Office Open XML package, read safely.

The Open Packaging Conventions layer every OOXML import reads through (import
specification Phase 5, "Parser requirements"): the package is a ZIP opened and
validated by ``zip_guard`` -- the complete directory checked before any member
is read -- and every XML part is parsed by ``safe_xml``'s hardened parser, so
no entity expands and nothing is resolved.

:meth:`OoxmlPackage.open` validates, before anything else is read:

* the ``[Content_Types].xml`` part -- its ``Default`` (by extension) and
  ``Override`` (by part name) content types -- and gives every part its type;
* the package relationships (``_rels/.rels``) and, on demand, each part's own
  (``<dir>/_rels/<name>.rels``): unique ids, a type and a target each; an
  internal target is resolved against its source part, must stay inside the
  package, and must name an existing part (part names compare
  case-insensitively, as the conventions require); an EXTERNAL target
  (``TargetMode="External"``) is recorded and NEVER fetched;
* the one main document part, found through the ``officeDocument``
  relationship (transitional or strict);
* the core properties (title, creator, language), when present.

A structural fault that makes the package unreadable raises ``PackageError``;
a fault confined to one peripheral part (its relationships malformed, a
target missing, a part without a content type) is recorded in
:attr:`OoxmlPackage.problems` for the adapter to report, and does not stop
the import. A macro project (a ``.docm``'s ``vbaProject``) is recorded as
inert: it is never read. An OLE compound file -- the container of a
password-protected Office document and of the legacy binary formats -- is
refused with :class:`OoxmlEncrypted`.

Everything this module needs is imported at load time, so it runs inside the
confined import worker, which refuses later imports. Qt-free.
"""

# XML parts may be UTF-16 (identified by a byte order mark, as XML requires);
# they are normalized to UTF-8 before parsing. The codec module is imported
# here because Python otherwise loads it on first use, and the confined import
# worker refuses any later import.
import encodings.utf_16  # noqa: F401  (loaded for UTF-16 part decoding)
import posixpath
import urllib.parse

from . import safe_xml
from .zip_guard import (
    ZIP_SIGNATURE, PackageError, open_archive, read_member_capped,
    validate_archive_directory)


NS_CONTENT_TYPES = (
    "http://schemas.openxmlformats.org/package/2006/content-types")
NS_RELATIONSHIPS = (
    "http://schemas.openxmlformats.org/package/2006/relationships")
NS_CORE_PROPERTIES = (
    "http://schemas.openxmlformats.org/package/2006/metadata/core-properties")
NS_DC = "http://purl.org/dc/elements/1.1/"

REL_OFFICE_DOCUMENT = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
    "officeDocument")
REL_OFFICE_DOCUMENT_STRICT = (
    "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument")
REL_CORE_PROPERTIES = (
    "http://schemas.openxmlformats.org/package/2006/relationships/metadata/"
    "core-properties")
REL_VBA_PROJECT = (
    "http://schemas.microsoft.com/office/2006/relationships/vbaProject")

# The content types of a WordprocessingML main document part: a document, a
# macro-enabled document, a template, a macro-enabled template.
WORDPROCESSINGML_MAIN_TYPES = frozenset((
    "application/vnd.openxmlformats-officedocument.wordprocessingml."
    "document.main+xml",
    "application/vnd.ms-word.document.macroEnabled.main+xml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml."
    "template.main+xml",
    "application/vnd.ms-word.template.macroEnabledTemplate.main+xml",
))
VBA_PROJECT_TYPE = "application/vnd.ms-office.vbaProject"

CONTENT_TYPES_PART = "[Content_Types].xml"
PACKAGE_RELATIONSHIPS_PART = "_rels/.rels"

CFB_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


class OoxmlEncrypted(PackageError):
    """The file is an OLE compound file -- a password-protected (encrypted)
    Office document, or a legacy binary one -- which is not imported."""


def sniff(header):
    """``"zip"``, ``"cfb"`` or None for a file starting with ``header``."""
    head = bytes(header[:8])
    if head.startswith(ZIP_SIGNATURE):
        return "zip"
    if head == CFB_SIGNATURE:
        return "cfb"
    return None


class Relationship:
    """One relationship: ``id``, ``type``, ``target`` -- a package part name
    for an internal relationship, the URI as written for an external one --
    ``external`` and the ``source`` part (None for the package's own)."""

    __slots__ = ("id", "type", "target", "external", "source")

    def __init__(self, id, type, target, external, source):
        self.id = id
        self.type = type
        self.target = target
        self.external = external
        self.source = source


def _rels_part_for(part):
    directory, name = posixpath.split(part)
    return posixpath.join(directory, "_rels", name + ".rels")


class OoxmlPackage:
    """A validated OOXML package (see the module docstring). Use as a context
    manager, or call :meth:`close`."""

    def __init__(self, zf, names, limits):
        self._zf = zf
        self._limits = limits
        self._by_folded = {n.lower(): n for n in names}
        self.parts = frozenset(names)
        self.problems = []
        self._relationships = {}
        self._defaults = {}
        self._overrides = {}
        self.main_part = None
        self.main_content_type = None
        self.properties = {}
        self.macro_parts = ()
        self._normalized = {}

    @classmethod
    def open(cls, path, *, limits):
        """Open and validate the package at ``path``."""
        with open(path, "rb") as fh:
            header = fh.read(8)
        return cls._open(path, header, limits)

    @classmethod
    def open_stream(cls, stream, *, limits):
        """Open and validate the package read from the seekable binary
        ``stream`` (which stays owned by the caller)."""
        stream.seek(0)
        header = stream.read(8)
        stream.seek(0)
        return cls._open(stream, header, limits)

    @classmethod
    def _open(cls, source, header, limits):
        kind = sniff(header)
        if kind == "cfb":
            raise OoxmlEncrypted(
                "the file is an OLE compound file: a password-protected "
                "Office document or a legacy binary one, neither of which is "
                "imported")
        if kind != "zip":
            raise PackageError("the file is not an Office Open XML package")
        zf = open_archive(
            source, refusal="the package is not a valid ZIP archive")
        try:
            names = validate_archive_directory(
                zf, limits, allow_directory_entries=True)
            package = cls(zf, names, limits)
            package._load()
            return package
        except BaseException:
            zf.close()
            raise

    def close(self):
        if self._zf is not None:
            self._zf.close()
            self._zf = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    # -- parts --------------------------------------------------------------

    def find_part(self, name):
        """The package's own spelling of part ``name`` (compared
        case-insensitively, as the conventions require), or None."""
        return self._by_folded.get(name.lower())

    def read_part(self, name):
        """The bytes of part ``name``, read with the ACTUAL decompressed size
        capped at the per-entry budget."""
        actual = self.find_part(name)
        if actual is None:
            raise PackageError("package part missing: %r" % (name,))
        return read_member_capped(self._zf, actual,
                                  self._limits.max_archive_entry_bytes)

    def xml(self, name):
        """Part ``name`` parsed by the hardened parser, as an
        ``safe_xml.XmlElement`` tree; a fault is a ``PackageError`` naming
        the part (budgets raise ``ImportLimitError``). A UTF-16 part is
        normalized to UTF-8 first, so element extents -- and
        :meth:`source_text` -- refer to its UTF-8 form."""
        data = self.read_part(name)
        encoding = None
        if data.startswith(_UTF16_BOMS):
            try:
                data = data.decode("utf-16").encode("utf-8")
            except UnicodeDecodeError as ex:
                raise PackageError("package part %r is not valid UTF-16: %s"
                                   % (name, ex))
            encoding = "UTF-8"
        try:
            root = safe_xml.parse_element_tree(
                data, max_nodes=self._limits.max_xml_nodes,
                max_depth=self._limits.max_xml_nesting_depth,
                processing_instructions=safe_xml.IGNORE, encoding=encoding)
        except (safe_xml.XmlRejected, safe_xml.XmlNotWellFormed) as ex:
            raise PackageError("package part %r is not acceptable XML: %s"
                               % (name, ex))
        self._normalized[self.find_part(name)] = data
        return root

    def source_text(self, name, element):
        """The exact XML of ``element`` -- from ``<`` to its last ``>`` -- as
        written in part ``name`` (which :meth:`xml` has parsed)."""
        data = self._normalized[self.find_part(name)]
        return data[element.offset:element.end_offset].decode("utf-8")

    def content_type(self, name):
        """The content type of part ``name`` (its Override, else the Default
        for its extension), or None."""
        actual = self.find_part(name)
        if actual is None:
            return None
        override = self._overrides.get(actual.lower())
        if override is not None:
            return override
        # The extension is the text after the last dot of the part's file
        # name -- for "_rels/.rels" that is "rels" (posixpath.splitext would
        # give none for a name that starts with a dot).
        name = posixpath.basename(actual)
        extension = name.rsplit(".", 1)[1].lower() if "." in name else ""
        return self._defaults.get(extension)

    # -- relationships --------------------------------------------------------

    def relationships(self, source=None):
        """The relationships of part ``source`` (the package's own when None).
        A part's malformed relationships are recorded in :attr:`problems` and
        yield none; the package's own are required and raise."""
        key = source
        if key not in self._relationships:
            if source is None:
                self._relationships[key] = self._read_relationships(
                    PACKAGE_RELATIONSHIPS_PART, None)
            else:
                rels = _rels_part_for(source)
                if self.find_part(rels) is None:
                    self._relationships[key] = ()
                else:
                    try:
                        self._relationships[key] = self._read_relationships(
                            rels, source)
                    except PackageError as ex:
                        self.problems.append(
                            ("ooxml.relationships.malformed", rels, str(ex)))
                        self._relationships[key] = ()
        return self._relationships[key]

    def related(self, source, rel_type):
        """The internal relationships of ``source`` of type ``rel_type``."""
        return [r for r in self.relationships(source)
                if r.type == rel_type and not r.external]

    def _read_relationships(self, rels_part, source):
        root = self.xml(rels_part)
        if not root.is_(NS_RELATIONSHIPS, "Relationships"):
            raise PackageError("%r is not a relationships part" % rels_part)
        base = posixpath.dirname(source) if source is not None else ""
        seen = set()
        out = []
        for rel in root.children_named(NS_RELATIONSHIPS, "Relationship"):
            rid = rel.attr(None, "Id")
            rtype = rel.attr(None, "Type")
            target = rel.attr(None, "Target")
            if not rid or not rtype or target is None:
                raise PackageError("a relationship in %r lacks an Id, Type "
                                   "or Target" % rels_part)
            if rid in seen:
                raise PackageError("duplicate relationship id %r in %r"
                                   % (rid, rels_part))
            seen.add(rid)
            if rel.attr(None, "TargetMode") == "External":
                out.append(Relationship(rid, rtype, target, True, source))
                continue
            part = self._resolve(base, target, rels_part)
            if part is None:
                continue
            out.append(Relationship(rid, rtype, part, False, source))
        return tuple(out)

    def _resolve(self, base, target, rels_part):
        """The existing part an internal ``target`` names, relative to the
        directory ``base``; a target outside the package raises; a missing
        part is recorded and yields None."""
        path = urllib.parse.unquote(target.split("#", 1)[0])
        if not path:
            return None
        if path.startswith("/"):
            joined = path[1:]
        else:
            joined = posixpath.join(base, path) if base else path
        normal = posixpath.normpath(joined)
        if (normal == ".." or normal.startswith("../")
                or normal.startswith("/") or "\\" in normal):
            raise PackageError("relationship target %r in %r lies outside "
                               "the package" % (target, rels_part))
        actual = self.find_part(normal)
        if actual is None:
            self.problems.append(("ooxml.relationship.target_missing",
                                  rels_part, target))
            return None
        return actual

    # -- loading ----------------------------------------------------------------

    def _load(self):
        if self.find_part(CONTENT_TYPES_PART) is None:
            raise PackageError("the package has no [Content_Types].xml part")
        types = self.xml(CONTENT_TYPES_PART)
        if not types.is_(NS_CONTENT_TYPES, "Types"):
            raise PackageError("[Content_Types].xml is not a content types "
                               "part")
        for entry in types.elements():
            if entry.is_(NS_CONTENT_TYPES, "Default"):
                extension = entry.attr(None, "Extension")
                ctype = entry.attr(None, "ContentType")
                if not extension or not ctype:
                    raise PackageError("a content type Default lacks an "
                                       "Extension or ContentType")
                self._defaults[extension.lower()] = ctype
            elif entry.is_(NS_CONTENT_TYPES, "Override"):
                part = entry.attr(None, "PartName")
                ctype = entry.attr(None, "ContentType")
                if not part or not ctype or not part.startswith("/"):
                    raise PackageError("a content type Override lacks a "
                                       "PartName or ContentType")
                self._overrides[urllib.parse.unquote(part[1:]).lower()] = ctype
        if self.find_part(PACKAGE_RELATIONSHIPS_PART) is None:
            raise PackageError("the package has no relationships part "
                               "(_rels/.rels)")
        package_rels = self.relationships(None)
        mains = [r for r in package_rels if not r.external and r.type in (
            REL_OFFICE_DOCUMENT, REL_OFFICE_DOCUMENT_STRICT)]
        if len(mains) != 1:
            raise PackageError("the package declares %d main documents; "
                               "exactly one is required" % len(mains))
        self.main_part = mains[0].target
        self.main_content_type = self.content_type(self.main_part)
        if self.main_content_type is None:
            raise PackageError("the main document part %r has no content "
                               "type" % self.main_part)
        for part in sorted(self.parts):
            if (part != CONTENT_TYPES_PART
                    and self.content_type(part) is None):
                self.problems.append(("ooxml.part.no_content_type", part, ""))
        macros = {r.target for r in self.related(self.main_part,
                                                 REL_VBA_PROJECT)}
        macros |= {p for p in self.parts
                   if self.content_type(p) == VBA_PROJECT_TYPE}
        self.macro_parts = tuple(sorted(macros))
        cores = [r for r in package_rels
                 if not r.external and r.type == REL_CORE_PROPERTIES]
        if cores:
            try:
                self.properties = self._core_properties(cores[0].target)
            except PackageError as ex:
                self.problems.append(("ooxml.core_properties.malformed",
                                      cores[0].target, str(ex)))

    def _core_properties(self, part):
        root = self.xml(part)
        if not root.is_(NS_CORE_PROPERTIES, "coreProperties"):
            raise PackageError("%r is not a core properties part" % part)
        out = {}
        for key, local in (("title", "title"), ("creator", "creator"),
                           ("language", "language")):
            element = root.child(NS_DC, local)
            if element is not None:
                value = element.text().strip()
                if value:
                    out[key] = value
        return out
