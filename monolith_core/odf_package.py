"""monolith_core.odf_package -- an OpenDocument package, read safely.

The package layer every OpenDocument import reads through (OpenDocument 1.3,
Part 2, "Packages"): the package is a ZIP opened and validated by
``zip_guard`` -- the complete directory checked before any member is read --
and every XML part is parsed by ``safe_xml``'s hardened parser, so no entity
expands and nothing is resolved.

:meth:`OdfPackage.open` validates, before anything else is read:

* the ``META-INF/manifest.xml`` part: every ``file-entry``'s path and media
  type, the package's own (the root entry, ``/``) among them; an entry
  carrying ``encryption-data`` means the document is encrypted, and the
  package is refused with :class:`OdfEncrypted`;
* the ``mimetype`` member, which names the package's type: it must be the
  archive's first member, stored uncompressed, holding the media type as
  ASCII -- the package conventions a producer may break without making the
  document unreadable, so a fault there is recorded in
  :attr:`OdfPackage.problems`, and the manifest's root entry names the
  type; the two disagreeing is a fault recorded the same way;
* the document properties of ``meta.xml`` (title, creator, language), when
  present;
* the embedded objects: each folder the manifest lists with a media type of
  its own (a formula, a chart ...) -- a sub-document with its own
  ``content.xml`` -- in :attr:`OdfPackage.objects`.

Part names are case-sensitive (unlike Office Open XML's). A reference an
element makes (``xlink:href``) is resolved by :meth:`OdfPackage.resolve`
against the sub-document it is written in: an internal reference must stay
inside the package; a reference with a scheme, or one leaving the package,
is EXTERNAL -- recorded, and never fetched. A macro library (``Basic/``,
``Scripts/``) or a signature (``META-INF/*signatures*.xml``) is recorded as
inert in :attr:`OdfPackage.inert_parts`: it is never read.

A structural fault that makes the package unreadable raises
``PackageError``. Everything this module needs is imported at load time, so
it runs inside the confined import worker, which refuses later imports.
Qt-free.
"""

import posixpath
import urllib.parse
import zipfile

from . import safe_xml
from .import_limits import ImportLimitError
from .zip_guard import (
    PackageError, is_zip, open_archive, read_member_capped,
    validate_archive_directory)


NS_MANIFEST = "urn:oasis:names:tc:opendocument:xmlns:manifest:1.0"
NS_OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
NS_META = "urn:oasis:names:tc:opendocument:xmlns:meta:1.0"
NS_DC = "http://purl.org/dc/elements/1.1/"

MIMETYPE_MEMBER = "mimetype"
MANIFEST_PART = "META-INF/manifest.xml"
CONTENT_PART = "content.xml"
STYLES_PART = "styles.xml"
META_PART = "meta.xml"

# The media types of an OpenDocument text document and text template.
TEXT_TYPE = "application/vnd.oasis.opendocument.text"
TEXT_TEMPLATE_TYPE = "application/vnd.oasis.opendocument.text-template"
TEXT_TYPES = frozenset((TEXT_TYPE, TEXT_TEMPLATE_TYPE))
# The media type every OpenDocument package's mimetype member begins with.
ODF_TYPE_PREFIX = "application/vnd.oasis.opendocument."
# The longest media type the mimetype member is read for.
_MAX_MIMETYPE_BYTES = 256

# Folders holding macro libraries and scripts, and signature parts: inert.
_INERT_FOLDERS = ("Basic/", "Scripts/")
_SIGNATURE_PREFIX = "META-INF/"


class OdfEncrypted(PackageError):
    """The document is encrypted (its manifest carries encryption data),
    which is not imported. ``media_type`` is the type its manifest's root
    entry states -- which encryption leaves readable -- or None."""

    def __init__(self, message, media_type=None):
        super().__init__(message)
        self.media_type = media_type


def _manifest_path(path):
    """A manifest ``full-path`` as a member name (a folder's ends with
    ``/``)."""
    return path[1:] if path.startswith("/") and path != "/" else path


class OdfPackage:
    """A validated OpenDocument package (see the module docstring). Use as a
    context manager, or call :meth:`close`."""

    def __init__(self, zf, names, limits):
        self._zf = zf
        self._limits = limits
        self.parts = frozenset(names)
        self.problems = []
        self.media_types = {}
        self.media_type = None
        self.properties = {}
        self.objects = {}
        self.inert_parts = ()
        self._normalized = {}

    @classmethod
    def sniff(cls, path, *, limits):
        """The media type a file's package states -- its manifest's root
        entry, else its ``mimetype`` member -- as :meth:`open` validates
        it; None when the file is not a readable OpenDocument package, and
        :class:`OdfEncrypted` when it is an encrypted one."""
        with open(path, "rb") as fh:
            if not is_zip(fh.read(4)):
                return None
        try:
            with cls.open(path, limits=limits) as package:
                return package.media_type
        except OdfEncrypted:
            raise
        except PackageError:
            return None

    @classmethod
    def open(cls, path, *, limits):
        """Open and validate the package at ``path``."""
        with open(path, "rb") as fh:
            header = fh.read(4)
        return cls._open(path, header, limits)

    @classmethod
    def open_stream(cls, stream, *, limits):
        """Open and validate the package read from the seekable binary
        ``stream`` (which stays owned by the caller)."""
        stream.seek(0)
        header = stream.read(4)
        stream.seek(0)
        return cls._open(stream, header, limits)

    @classmethod
    def _open(cls, source, header, limits):
        if not is_zip(header):
            raise PackageError("the file is not an OpenDocument package")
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

    # -- parts ----------------------------------------------------------------

    def has_part(self, name):
        return name in self.parts

    def read_part(self, name):
        """The bytes of part ``name``, read with the ACTUAL decompressed size
        capped at the per-entry budget."""
        if name not in self.parts:
            raise PackageError("package part missing: %r" % (name,))
        return read_member_capped(self._zf, name,
                                  self._limits.max_archive_entry_bytes)

    def xml(self, name):
        """Part ``name`` parsed by the hardened parser, as a
        ``safe_xml.XmlElement`` tree; a fault is a ``PackageError`` naming
        the part (budgets raise ``ImportLimitError``). OpenDocument XML is
        UTF-8, so element extents -- and :meth:`source_text` -- refer to the
        part as stored."""
        data = self.read_part(name)
        try:
            root = safe_xml.parse_element_tree(
                data, max_nodes=self._limits.max_xml_nodes,
                max_depth=self._limits.max_xml_nesting_depth,
                processing_instructions=safe_xml.IGNORE)
        except (safe_xml.XmlRejected, safe_xml.XmlNotWellFormed) as ex:
            raise PackageError("package part %r is not acceptable XML: %s"
                               % (name, ex))
        self._normalized[name] = data
        return root

    def source_text(self, name, element):
        """The exact XML of ``element`` -- from ``<`` to its last ``>`` -- as
        written in part ``name`` (which :meth:`xml` has parsed)."""
        data = self._normalized[name]
        return data[element.offset:element.end_offset].decode("utf-8")

    def resolve(self, base, href):
        """``(member, external)`` for the reference ``href`` made in the
        sub-document whose folder is ``base`` (``""`` for the document
        itself; ``"Object 1/"`` for an embedded object): an internal
        reference resolved to a member name -- or to a folder of the package
        (ending ``/``), such as an embedded object -- and ``external``
        False; a reference with a URI scheme, or one that leaves the
        package, as ``(href, True)`` -- never fetched. ``PackageError`` for
        an internal reference naming nothing in the package."""
        written = (href or "").strip()
        if not written:
            raise PackageError("an empty reference")
        parsed = urllib.parse.urlsplit(written)
        if parsed.scheme or parsed.netloc or written.startswith("/"):
            return written, True
        path = urllib.parse.unquote(parsed.path)
        joined = posixpath.normpath(posixpath.join(base or ".", path))
        if joined == ".." or joined.startswith("../"):
            return written, True
        if joined == ".":
            raise PackageError("reference %r names the package itself"
                               % (written,))
        if joined in self.parts:
            return joined, False
        folder = joined + "/"
        if folder in self.objects or any(p.startswith(folder)
                                         for p in self.parts):
            return folder, False
        raise PackageError("reference %r names nothing in the package"
                           % (written,))

    # -- loading --------------------------------------------------------------

    def _load(self):
        if MANIFEST_PART not in self.parts:
            raise PackageError("the package has no manifest (%s)"
                               % MANIFEST_PART)
        self._load_manifest()
        stated = self._load_mimetype()
        if self.media_type is None:
            self.media_type = stated
        elif stated is not None and stated != self.media_type:
            self.problems.append(
                "the mimetype member (%s) and the manifest (%s) disagree; "
                "the manifest's type is used" % (stated, self.media_type))
        if self.media_type is None:
            raise PackageError("the package states no media type")
        if CONTENT_PART not in self.parts:
            raise PackageError("the package has no %s" % CONTENT_PART)
        self.inert_parts = tuple(sorted(
            name for name in self.parts
            if name.startswith(_INERT_FOLDERS) or (
                name.startswith(_SIGNATURE_PREFIX)
                and "signatures" in name.lower())))
        if META_PART in self.parts:
            self._load_properties()

    def _load_manifest(self):
        root = self.xml(MANIFEST_PART)
        if not root.is_(NS_MANIFEST, "manifest"):
            raise PackageError("%s is not an OpenDocument manifest"
                               % MANIFEST_PART)
        encrypted = []
        for entry in root.elements():
            if not entry.is_(NS_MANIFEST, "file-entry"):
                continue
            path = entry.attr(NS_MANIFEST, "full-path")
            media = entry.attr(NS_MANIFEST, "media-type")
            if path is None or media is None:
                self.problems.append("a manifest entry without a path or a "
                                     "media type")
                continue
            if entry.child(NS_MANIFEST, "encryption-data") is not None:
                encrypted.append(path)
            if path == "/":
                self.media_type = media.strip()
                continue
            member = _manifest_path(path)
            self.media_types[member] = media.strip()
            if member.endswith("/") and media.startswith(ODF_TYPE_PREFIX):
                self.objects[member] = media.strip()
        if encrypted:
            raise OdfEncrypted(
                "the document is encrypted (%d encrypted part(s), such as "
                "%s); an encrypted document is not imported"
                % (len(encrypted), encrypted[0]), self.media_type)

    def _load_mimetype(self):
        """The media type the ``mimetype`` member states, or None; its
        faults against the package conventions recorded."""
        if MIMETYPE_MEMBER not in self.parts:
            self.problems.append("the package has no mimetype member")
            return None
        infos = self._zf.infolist()
        if infos and infos[0].filename != MIMETYPE_MEMBER:
            self.problems.append("the mimetype member is not the "
                                 "package's first")
        info = self._zf.getinfo(MIMETYPE_MEMBER)
        if info.compress_type != zipfile.ZIP_STORED:
            self.problems.append("the mimetype member is compressed")
        try:
            data = read_member_capped(self._zf, MIMETYPE_MEMBER,
                                      _MAX_MIMETYPE_BYTES)
        except ImportLimitError:
            self.problems.append("the mimetype member is longer than any "
                                 "media type")
            return None
        try:
            text = data.decode("ascii").strip()
        except UnicodeDecodeError:
            self.problems.append("the mimetype member is not ASCII")
            return None
        return text or None

    def _load_properties(self):
        """Title, creator and language from ``meta.xml``."""
        try:
            root = self.xml(META_PART)
        except PackageError as ex:
            self.problems.append(str(ex))
            return
        meta = root.child(NS_OFFICE, "meta")
        if meta is None:
            return
        for namespace, local, key in (
                (NS_DC, "title", "title"), (NS_DC, "creator", "creator"),
                (NS_META, "initial-creator", "initial_creator"),
                (NS_DC, "language", "language")):
            element = meta.child(namespace, local)
            if element is not None and element.text().strip():
                self.properties[key] = element.text().strip()
