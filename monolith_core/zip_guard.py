"""monolith_core.zip_guard -- reading an untrusted ZIP archive safely.

The bounded-archive rules every ZIP format Monolith reads obeys: the project
package (``project_package``, the ``.mono`` file), a LaTeX source package
(``latex_project``), the Office Open XML package every OOXML import reads
(``ooxml_package``) and the OpenDocument package every ODF import reads
(``odf_package``). Extracted unchanged from ``project_package`` so the
formats share ONE implementation of the rules
the import specification sets (section 3.3): validate the complete archive
directory before reading any entry; refuse absolute paths, parent traversal,
alternate separators, duplicate normalized names, encrypted entries and
unsupported compression methods; enforce per-entry, total-expanded-size,
entry-count, nesting and compression-ratio limits before extraction; and read
a member with its ACTUAL decompressed size capped, since the declared size is
untrusted. Whether a file is a ZIP archive at all is its local-file-header
signature (:func:`is_zip`).

Every archive is opened with :func:`open_archive` and every member read
through :func:`open_member` (or :func:`read_member_capped`, built on it), so
what a damaged archive makes ``zipfile`` raise is known in this one place and
always arrives as :class:`PackageError`, a ``ValueError``: opening it,
``zipfile.BadZipFile`` (a malformed end record or central directory),
``NotImplementedError`` (a member that needs a later ZIP version) and
``UnicodeDecodeError`` (a name flagged UTF-8 that is not); reading a member,
``zipfile.BadZipFile`` (a malformed or misplaced local header, a CRC
mismatch), ``zlib.error`` (a corrupt deflate stream), ``EOFError`` (the
compressed data ends early) and ``NotImplementedError`` (a local header's
flag bits 5 or 6). :func:`open_archive` also requires every member's local
header to lie within the file -- APPNOTE.TXT section 4.3.6 places each one
before the central directory -- since an offset outside it makes reading the
member seek before the file's start (``OSError``) or past what a file
position can hold (``OverflowError``), neither of which says the archive is
damaged. A member is read only if it is neither encrypted nor compressed
other than stored or deflated (:func:`open_member`), even when its archive's
directory was not validated, as :func:`validate_archive_directory` requires
of every member. An ``OSError`` reading the file itself passes through
unchanged: the file could not be read, which is not damage.

The packages Monolith itself builds for the confined import worker to read
-- a LaTeX source package (``latex_project``), the recognized pages of a PDF
(``ocr_bundle``) -- write each member as :func:`fixed_member` describes it,
so the same content builds the same bytes.

Qt-free.
"""

# ZIP's historical member-name encoding: zipfile decodes a name without the
# UTF-8 flag -- as Word, LibreOffice and most producers write them -- with the
# CP437 codec, whose module Python otherwise loads on first use. Imported here
# so every ZIP read has it in advance, including inside the confined import
# worker, which refuses any later import.
import encodings.cp437  # noqa: F401  (loaded for zipfile's name decoding)
import io
import ntpath
import os
import stat
import unicodedata
import zipfile
import zlib

from .import_limits import ImportLimitError


# The chunk size members are read in.
READ_CHUNK = 65536

# The fixed part of a local file header (APPNOTE.TXT section 4.3.7): its
# signature, versions, flags, method, time, date, CRC-32, sizes and the
# lengths of the name and extra field that follow.
LOCAL_HEADER_BYTES = 30

# What zipfile raises for a damaged archive while opening it (reading its end
# record and central directory) and while reading a member (see the module
# documentation).
_ARCHIVE_FAULTS = (zipfile.BadZipFile, NotImplementedError, UnicodeDecodeError)
_MEMBER_FAULTS = (zipfile.BadZipFile, zlib.error, EOFError,
                  NotImplementedError)

# The signature a ZIP archive begins with: its first local file header.
ZIP_SIGNATURE = b"PK\x03\x04"

# The compression methods an archive may use: a member compressed any other
# way -- or encrypted -- is refused from the directory, before decompressing.
ALLOWED_COMPRESSION = frozenset((zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED))


# A built package member's fixed time (ZIP's earliest) and its attributes:
# a regular file, readable by all, written by a Unix system.
FIXED_DATE = (1980, 1, 1, 0, 0, 0)
_FIXED_ATTRIBUTES = (stat.S_IFREG | 0o644) << 16
_UNIX = 3


def fixed_member(name):
    """The ``zipfile.ZipInfo`` of a member Monolith builds: ``name``
    (checked by :func:`validate_member_name`), stored uncompressed, at a
    fixed time, with fixed attributes and creating system -- nothing of the
    machine or the moment that builds it, so the same content builds the
    same bytes, and no compression ratio can refuse it."""
    info = zipfile.ZipInfo(validate_member_name(name), date_time=FIXED_DATE)
    info.compress_type = zipfile.ZIP_STORED
    info.external_attr = _FIXED_ATTRIBUTES
    info.create_system = _UNIX
    return info


def is_zip(header):
    """Whether a file beginning with the bytes ``header`` is a ZIP
    archive."""
    return bytes(header[:4]) == ZIP_SIGNATURE


def collision_key(name):
    """The key two member names collide on when a case-insensitive,
    Unicode-normalizing file system would treat them as one file: ``name``
    under Unicode NFC normalization, folded to lower case. Two names with the
    same key cannot both exist in one directory on Windows (case-insensitive)
    or macOS (NFD-normalizing), so a package carrying both could not be
    extracted faithfully. This is the single home of the normalized-name rule
    the import specification sets (section 3.3); every archive-directory check
    and the folder walk that builds a package use it, so the rule lives once.
    A pure case-fold collision (``str.lower``) is a strict subset of it."""
    return unicodedata.normalize("NFC", name).lower()


def nesting_depth(name):
    """The nesting depth of the member ``name``: how many folders lie above
    it, so a member at the top of the package is at depth 0 and
    ``a/b/c/f.tex`` at depth 3. The one definition of what
    ``ImportLimits.max_archive_nesting_depth`` counts, used by
    :func:`validate_archive_directory` for every ZIP format and by the folder
    walk that builds a LaTeX package, so a project is accepted or refused the
    same whether it is gathered from a folder or an archive."""
    return name.count("/")


class PackageError(ValueError):
    """A package is structurally invalid, unsafe, or fails integrity checks.

    Distinct from :class:`import_limits.ImportLimitError`, which this module
    raises for a declared *budget* being exceeded (member count, entry/total
    expanded size, compression ratio, nesting depth).
    """


def validate_member_name(name):
    """Return ``name`` if it is a safe relative file path, else raise.

    Rejects non-strings, empties, absolute paths, Windows drive markers,
    backslashes, and any ``.``/``..``/empty path component (which also rejects
    directory entries, double slashes, and trailing slashes). A ZIP never
    sanitises names itself, so this is the sole guard against traversal and
    malformed members.
    """
    if not isinstance(name, str) or not name:
        raise PackageError("package has an empty or non-string member name")
    if "\\" in name or name.startswith("/") or ":" in name:
        raise PackageError("unsafe package member name: %r" % (name,))
    for part in name.split("/"):
        if part in ("", ".", ".."):
            raise PackageError("unsafe or malformed package member name: %r" % (name,))
    # A name no file system this product targets can hold faithfully: a
    # Windows reserved device name (CON, PRN, AUX, NUL, COM1-9, LPT1-9, and
    # the console streams), in any component, or a component ending in a dot
    # or a space (Windows strips those, so the name would not round-trip).
    # ``ntpath.isreserved`` is the standard library's encoding of Microsoft's
    # own rule; it treats both "/" and "\\" as separators and judges every
    # component, so it is applied to the whole relative name.
    if ntpath.isreserved(name):
        raise PackageError("package member name reserved by the file system: "
                           "%r" % (name,))
    return name


def open_archive(source, *, refusal):
    """The ZIP archive at ``source`` -- a path, or a seekable binary stream,
    which stays owned by the caller -- opened for reading as a
    ``zipfile.ZipFile`` the caller closes. An archive that is damaged (see the
    module documentation), or whose members' local headers do not all lie
    within it, is a :class:`PackageError` whose message is the caller's
    ``refusal`` followed by what is wrong; an ``OSError`` reading the file
    passes through unchanged."""
    if isinstance(source, (str, bytes, os.PathLike)):
        size = os.stat(source).st_size
    else:
        start = source.tell()
        size = source.seek(0, os.SEEK_END)
        source.seek(start)
    try:
        archive = zipfile.ZipFile(source, "r")
    except _ARCHIVE_FAULTS as ex:
        raise PackageError("%s: %s" % (refusal, ex)) from None
    try:
        for info in archive.infolist():
            if info.header_offset < 0 or \
                    info.header_offset + LOCAL_HEADER_BYTES > size:
                raise PackageError("%s: member %r lies outside it"
                                   % (refusal, info.filename))
    except BaseException:
        archive.close()
        raise
    return archive


class ArchiveMember:
    """A member of an archive, open for reading (:func:`open_member`): a
    binary stream whose :meth:`read` returns its decompressed bytes and
    raises :class:`PackageError` when the member proves damaged. A context
    manager; :meth:`close` releases it."""

    __slots__ = ("_stream", "_name")

    def __init__(self, stream, name):
        self._stream = stream
        self._name = name

    def read(self, size=-1):
        try:
            return self._stream.read(size)
        except _MEMBER_FAULTS as ex:
            raise PackageError("package member %r is damaged: %s"
                               % (self._name, ex)) from None

    def close(self):
        self._stream.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def open_member(archive, name):
    """Member ``name`` of the open ``archive``, as an :class:`ArchiveMember`.
    A missing, encrypted or damaged member, or one compressed other than
    stored or deflated, is a :class:`PackageError`."""
    try:
        info = archive.getinfo(name)
    except KeyError:
        raise PackageError("required package member missing: %r" % (name,))
    _check_member(info, name)
    try:
        stream = archive.open(info, "r")
    except _MEMBER_FAULTS as ex:
        raise PackageError("package member %r is damaged: %s"
                           % (name, ex)) from None
    return ArchiveMember(stream, name)


def _check_member(info, name):
    """Refuse the member ``info`` describes (``name``, its name) when it is
    encrypted or compressed other than stored or deflated -- from its
    directory entry alone, before any of it is decompressed."""
    if info.flag_bits & 0x1:
        raise PackageError("encrypted package member: %r" % (name,))
    if info.compress_type not in ALLOWED_COMPRESSION:
        raise PackageError(
            "unsupported compression method %d for package member: %r"
            % (info.compress_type, name))


def read_member_capped(zf, name, cap):
    """Fully read ``name`` from ``zf`` into bytes, aborting if the actual
    decompressed size exceeds ``cap`` (the authoritative bomb defense, since a
    member's declared ``file_size`` is untrusted). A missing or damaged
    member -> PackageError (:func:`open_member`).
    """
    read = 0
    out = io.BytesIO()
    with open_member(zf, name) as stream:
        while True:
            chunk = stream.read(READ_CHUNK)
            if not chunk:
                break
            read += len(chunk)
            if read > cap:
                raise ImportLimitError("archive entry bytes", read, cap)
            out.write(chunk)
    return out.getvalue()

def validate_archive_directory(zf, limits, *, allow_directory_entries=False):
    """Validate a ZIP archive's directory from its metadata alone -- before any
    member is decompressed -- and return the set of member names. Refuses an
    unsafe or malformed member name, an encrypted member, a compression method
    other than stored/deflated, and a duplicate or case-folding collision
    (``PackageError``), and any breach of a budget of ``limits`` -- member
    count, nesting depth, entry and total expanded size, compression ratio
    (``ImportLimitError``). With ``allow_directory_entries`` an empty
    directory entry (a name ending in ``/``) -- which some producers of
    formats whose parts are only files write, and which is not a member of
    such a format -- is skipped rather than refused; it still counts toward
    the member budget, and every other rule applies unchanged."""
    infos = zf.infolist()
    if len(infos) > limits.max_archive_members:
        raise ImportLimitError(
            "archive members", len(infos), limits.max_archive_members)
    names = set()
    lowered = set()
    normalized = set()
    total_declared = 0
    for zi in infos:
        # On Windows ``zipfile.ZipInfo`` changes backslashes in ``filename``
        # to forward slashes, while retaining the central-directory spelling
        # in ``orig_filename``. Validate that original spelling first so an
        # alternate separator cannot become an apparently valid member before
        # the shared name rule sees it. Use ``filename`` after validation: it
        # is the key ZipFile itself requires when opening the member.
        original_name = getattr(zi, "orig_filename", zi.filename)
        if (allow_directory_entries and original_name.endswith("/")
                and zi.file_size == 0 and not (zi.flag_bits & 0x1)):
            validate_member_name(original_name[:-1])
            continue
        validate_member_name(original_name)
        name = validate_member_name(zi.filename)
        # Spec section 3.3: an encrypted member, or one using a method
        # other than the two this format writes, is refused here -- from
        # the directory alone, before any member is decompressed.
        _check_member(zi, name)
        if name in names:
            raise PackageError("duplicate package member: %r" % (name,))
        low = name.lower()
        if low in lowered:
            raise PackageError("case-fold collision on member: %r" % (name,))
        norm = collision_key(name)
        if norm in normalized:
            raise PackageError("Unicode-normalization collision on member: %r"
                               % (name,))
        names.add(name)
        lowered.add(low)
        normalized.add(norm)

        depth = nesting_depth(name)
        if depth > limits.max_archive_nesting_depth:
            raise ImportLimitError(
                "archive nesting depth", depth, limits.max_archive_nesting_depth)

        if zi.file_size > limits.max_archive_entry_bytes:
            raise ImportLimitError(
                "archive entry bytes", zi.file_size, limits.max_archive_entry_bytes)
        if zi.compress_size <= 0:
            if zi.file_size > 0:
                raise ImportLimitError(
                    "archive compression ratio", zi.file_size,
                    limits.max_archive_compression_ratio)
        else:
            ratio = zi.file_size / zi.compress_size
            if ratio > limits.max_archive_compression_ratio:
                raise ImportLimitError(
                    "archive compression ratio", int(ratio),
                    limits.max_archive_compression_ratio)
        total_declared += zi.file_size
        if total_declared > limits.max_archive_total_expanded_bytes:
            raise ImportLimitError(
                "archive total expanded bytes", total_declared,
                limits.max_archive_total_expanded_bytes)
    return names
