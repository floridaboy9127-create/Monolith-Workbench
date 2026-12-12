"""monolith_core.latex_project -- a LaTeX project as one bounded source
package.

A LaTeX document is a project: a root file, the files it includes, its
bibliography databases and its graphics. The import worker may open exactly
one file (``import_worker``), so the project reaches it as ONE file -- this
module's source package -- which is also the preserved original of the
import: every byte the importer reads is in it, and nothing else is.

Building (the application side, :func:`build_package`)
------------------------------------------------------
The user's choice is the restricted root capability: a directory and the root
file inside it, or a single file (its directory then contributes nothing
else). The directory is walked without following links; a file is taken when
its extension is one LaTeX reads it by (:data:`TEXT_EXTENSIONS`,
:data:`GRAPHICS_EXTENSIONS`), or when the project itself names it (``admit``:
an ``\\input{chapter.inc}`` reads a file whatever its extension, so the names
the reader finds the project reading are admitted -- ``latex_intake`` finds
them). Every traversal is relative to a pinned directory capability and every
component is opened without following symbolic links or reparse points, so a
concurrent directory-entry swap cannot redirect a read outside the chosen
root. Everything left out is recorded with its reason in the package manifest,
so the import can report it. The package obeys every rule ``zip_guard`` applies
when the worker reads it -- member names, case-folding collisions, nesting
depth, member count, entry and total size -- so a package this module builds
is never refused for its own shape; a project beyond a size budget is
refused (``ImportLimitError``), never truncated. Members are stored
uncompressed, in sorted order, with a fixed timestamp: the same project
builds the same bytes, and no compression ratio can refuse it.

Reading (the worker side, :class:`LatexPackage`)
------------------------------------------------
The package's directory is validated by ``zip_guard`` before any member is
read, its manifest is checked, and each member is read with its actual size
capped.

Qt-free.
"""

import contextlib
import json
import os
import posixpath
import re
import stat
import tempfile
import zipfile

from .durable_fs import fsync_directory, replace_with_retry
from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError
from .latex_head import decode_head, scan_head
from .zip_guard import (
    PackageError,
    READ_CHUNK,
    collision_key,
    fixed_member,
    nesting_depth,
    open_archive,
    open_member,
    read_member_capped,
    validate_archive_directory,
    validate_member_name,
)


# The manifest member: the first member of every package.
MANIFEST_NAME = "monolith-latex-project.json"
_MANIFEST_FORMAT = "monolith-latex-project"
_MANIFEST_VERSION = 1
_MANIFEST_CAP_BYTES = 16 * 1024 * 1024
# The extensions of the files LaTeX reads as text: sources, classes,
# packages and their configuration, bibliography databases, their styles
# (BibTeX reads a project's own ``.bst`` before the distribution's) and their
# processed form.
TEXT_EXTENSIONS = frozenset((
    ".tex", ".ltx", ".sty", ".cls", ".clo", ".cfg", ".def", ".fd", ".bib",
    ".bst", ".bbl",
))
# The graphics extensions LaTeX's drivers look for (the union of pdftex.def's
# and xetex.def's \Gin@extensions), compared lower-case.
GRAPHICS_EXTENSIONS = frozenset((
    ".pdf", ".png", ".jpg", ".jpeg", ".mps", ".jbig2", ".jb2", ".ai", ".jp2",
    ".jpf", ".bmp", ".ps", ".eps",
))
# The extensions a root file may carry, in the order a root named without one
# is looked for (``.tex`` first, as LaTeX appends it).
ROOT_EXTENSION_ORDER = (".tex", ".ltx")
# The same extensions as a set, for membership.
ROOT_EXTENSIONS = frozenset(ROOT_EXTENSION_ORDER)
# The extension of a LaTeX project archive (an Overleaf-style "Download
# Source" archive), read by :func:`archive_roots` and
# :func:`build_package_from_archive`.
ARCHIVE_EXTENSIONS = frozenset((".zip",))

# Why a file under the root is not in the package.
EXCLUDED_TYPE = "type"
EXCLUDED_OUTSIDE_ROOT = "outside_root"
EXCLUDED_LINKED_DIRECTORY = "linked_directory"
EXCLUDED_NOT_A_FILE = "not_a_file"
EXCLUDED_UNSAFE_NAME = "unsafe_name"
EXCLUDED_CASE_COLLISION = "case_collision"
EXCLUDED_NORMALIZATION_COLLISION = "normalization_collision"
EXCLUDED_TOO_DEEP = "too_deep"
EXCLUDED_UNREADABLE = "unreadable"
EXCLUDED_REASONS = (
    EXCLUDED_TYPE, EXCLUDED_OUTSIDE_ROOT, EXCLUDED_LINKED_DIRECTORY,
    EXCLUDED_NOT_A_FILE, EXCLUDED_UNSAFE_NAME, EXCLUDED_CASE_COLLISION,
    EXCLUDED_NORMALIZATION_COLLISION, EXCLUDED_TOO_DEEP, EXCLUDED_UNREADABLE,
)
MODE_DIRECTORY = "directory"
MODE_FILE = "file"

class IntakeCancelled(Exception):
    """The user cancelled while a LaTeX project was being gathered into its
    source package. Raised by :func:`build_package`,
    :func:`build_package_from_archive`, :func:`project_roots` and
    :func:`archive_roots` when their ``cancelled`` callable returns true, so
    the application's intake stops promptly rather than only after the whole
    project has been read -- gathering a large or online-only folder can take
    far longer than the cancel-acknowledgement budget."""


class SourceChanged(Exception):
    """A file changed on disk (its size or modification time moved) while it
    was being read into the package, so the bytes gathered are not a faithful
    snapshot of it. Raised by :func:`build_package`; the import stops on it,
    importing nothing."""


def _extension(name):
    return os.path.splitext(name)[1].lower()


def eligible(name):
    """Whether a file called ``name`` is one LaTeX reads by its extension.
    A file a project's own source names is taken whatever its extension (see
    the ``admit`` of :func:`build_package`)."""
    extension = _extension(name)
    return extension in TEXT_EXTENSIONS or extension in GRAPHICS_EXTENSIONS


def _relative_name(path, root):
    return os.path.relpath(path, root).replace(os.sep, "/")


class _UnsafePath(OSError):
    """A path could not be acquired without following a link/reparse point."""


_WINDOWS_FS_API = None
_WINDOWS_NT_API = None


def _windows_fs_api():
    """Typed Win32 handle functions used by :class:`_DirectoryCapability`."""
    global _WINDOWS_FS_API
    if _WINDOWS_FS_API is not None:
        return _WINDOWS_FS_API
    import ctypes
    from ctypes import wintypes

    class ByHandleFileInformation(ctypes.Structure):
        _fields_ = (
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        )

    class FileDispositionInformation(ctypes.Structure):
        _fields_ = (("DeleteFile", wintypes.BOOL),)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandle.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(ByHandleFileInformation))
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.SetFileInformationByHandle.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _WINDOWS_FS_API = (
        ctypes, wintypes, kernel32, ByHandleFileInformation,
        FileDispositionInformation)
    return _WINDOWS_FS_API


def _win_close(handle):
    if handle is not None:
        _windows_fs_api()[2].CloseHandle(handle)


def _win_open_verified(path, *, directory, create=False,
                       writable_directory=False):
    """Open one Windows object without following its final reparse point."""
    ctypes, wintypes, kernel32, information_type, _disposition = (
        _windows_fs_api())
    generic_read = 0x80000000
    generic_write = 0x40000000
    delete = 0x00010000
    file_read_attributes = 0x00000080
    file_add_file = 0x00000002
    file_add_subdirectory = 0x00000004
    file_traverse = 0x00000020
    file_share_read = 0x00000001
    file_share_write = 0x00000002
    create_new = 1
    open_existing = 3
    file_attribute_normal = 0x00000080
    file_flag_backup_semantics = 0x02000000
    file_flag_open_reparse_point = 0x00200000
    file_flag_sequential_scan = 0x08000000
    file_list_directory = 0x00000001
    directory_access = (file_read_attributes | file_list_directory |
                        file_traverse)
    if writable_directory:
        directory_access |= file_add_file | file_add_subdirectory
    desired = (directory_access if directory else
               ((generic_write | delete) if create else generic_read))
    flags = file_flag_open_reparse_point
    flags |= (file_flag_backup_semantics if directory else
              (file_attribute_normal | file_flag_sequential_scan))
    sharing = ((file_share_read | file_share_write) if directory
               else file_share_read)
    handle = kernel32.CreateFileW(
        os.path.abspath(path), desired, sharing,
        None, create_new if create else open_existing, flags, None)
    invalid = ctypes.c_void_p(-1).value
    if handle in (None, invalid):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        information = information_type()
        if not kernel32.GetFileInformationByHandle(
                handle, ctypes.byref(information)):
            raise ctypes.WinError(ctypes.get_last_error())
        is_directory = bool(information.dwFileAttributes & 0x00000010)
        is_reparse = bool(information.dwFileAttributes & 0x00000400)
        if is_reparse or is_directory != directory:
            raise _UnsafePath("refusing a link, reparse point, or wrong type")
        return handle
    except BaseException:
        _win_close(handle)
        raise


def _windows_nt_api():
    """Typed native relative-open API; child names never re-resolve a parent."""
    global _WINDOWS_NT_API
    if _WINDOWS_NT_API is not None:
        return _WINDOWS_NT_API
    import ctypes
    from ctypes import wintypes

    class UnicodeString(ctypes.Structure):
        _fields_ = (("Length", wintypes.USHORT),
                    ("MaximumLength", wintypes.USHORT),
                    ("Buffer", wintypes.LPWSTR))

    class ObjectAttributes(ctypes.Structure):
        _fields_ = (("Length", wintypes.ULONG),
                    ("RootDirectory", wintypes.HANDLE),
                    ("ObjectName", ctypes.POINTER(UnicodeString)),
                    ("Attributes", wintypes.ULONG),
                    ("SecurityDescriptor", wintypes.LPVOID),
                    ("SecurityQualityOfService", wintypes.LPVOID))

    class IoStatusUnion(ctypes.Union):
        _fields_ = (("Status", ctypes.c_long),
                    ("Pointer", wintypes.LPVOID))

    class IoStatusBlock(ctypes.Structure):
        _anonymous_ = ("result",)
        _fields_ = (("result", IoStatusUnion),
                    ("Information", ctypes.c_size_t))

    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtCreateFile.restype = ctypes.c_long
    ntdll.NtCreateFile.argtypes = (
        ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
        ctypes.POINTER(ObjectAttributes), ctypes.POINTER(IoStatusBlock),
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD)
    ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG
    ntdll.RtlNtStatusToDosError.argtypes = (ctypes.c_long,)
    _WINDOWS_NT_API = (
        ctypes, wintypes, ntdll, UnicodeString, ObjectAttributes,
        IoStatusBlock)
    return _WINDOWS_NT_API


def _win_open_relative(parent_handle, name, *, directory, create=False):
    """Open/create one component relative to an already verified handle."""
    if (not isinstance(name, str) or not name or name in (".", "..")
            or "/" in name or "\\" in name or "\0" in name):
        raise _UnsafePath("unsafe Windows path component")
    (ctypes, wintypes, ntdll, unicode_type, attributes_type,
     status_type) = _windows_nt_api()
    encoded_length = len(name.encode("utf-16-le"))
    buffer = ctypes.create_unicode_buffer(name)
    object_name = unicode_type(
        encoded_length, encoded_length + 2,
        ctypes.cast(buffer, wintypes.LPWSTR))
    attributes = attributes_type(
        ctypes.sizeof(attributes_type), parent_handle,
        ctypes.pointer(object_name), 0x00000040, None, None)
    status_block = status_type()
    result = wintypes.HANDLE()
    generic_read = 0x80000000
    generic_write = 0x40000000
    delete = 0x00010000
    synchronize = 0x00100000
    file_list_directory = 0x00000001
    file_add_file = 0x00000002
    file_add_subdirectory = 0x00000004
    file_traverse = 0x00000020
    file_read_attributes = 0x00000080
    directory_access = (file_list_directory | file_read_attributes |
                        file_traverse | synchronize)
    if directory and create:
        directory_access |= file_add_file | file_add_subdirectory
    desired = (directory_access if directory else
               (((generic_write | delete | file_read_attributes)
                 if create else generic_read)
                | synchronize))
    file_share_read = 0x00000001
    file_share_write = 0x00000002
    file_open = 1
    file_create = 2
    file_open_if = 3
    file_directory_file = 0x00000001
    file_sequential_only = 0x00000004
    file_synchronous_io_nonalert = 0x00000020
    file_non_directory_file = 0x00000040
    file_open_reparse_point = 0x00200000
    options = (file_open_reparse_point | file_synchronous_io_nonalert |
               (file_directory_file if directory else
                (file_non_directory_file | file_sequential_only)))
    disposition = (file_open_if if directory and create else
                   (file_create if create else file_open))
    status = ntdll.NtCreateFile(
        ctypes.byref(result), desired, ctypes.byref(attributes),
        ctypes.byref(status_block), None, 0x00000080,
        file_share_read | file_share_write, disposition, options, None, 0)
    if status < 0:
        error = int(ntdll.RtlNtStatusToDosError(status))
        raise OSError(
            error, "NtCreateFile failed with NTSTATUS 0x%08x"
            % (status & 0xffffffff), name)
    handle = result.value
    try:
        _ctypes, _wintypes, kernel32, information_type, _disposition = (
            _windows_fs_api())
        information = information_type()
        if not kernel32.GetFileInformationByHandle(
                handle, ctypes.byref(information)):
            raise ctypes.WinError(ctypes.get_last_error())
        is_directory = bool(information.dwFileAttributes & 0x00000010)
        is_reparse = bool(information.dwFileAttributes & 0x00000400)
        if is_reparse or is_directory != directory:
            raise _UnsafePath("refusing a link, reparse point, or wrong type")
        return handle
    except BaseException:
        _win_close(handle)
        raise


def _win_mark_delete(handle):
    """Best-effort delete-on-close for a newly created Windows leaf."""
    ctypes, _wintypes, kernel32, _information, disposition_type = (
        _windows_fs_api())
    disposition = disposition_type(True)
    # FILE_INFO_BY_HANDLE_CLASS.FileDispositionInfo == 4.
    return bool(kernel32.SetFileInformationByHandle(
        handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)))


class _DirectoryCapability:
    """A pinned, non-reparse directory used for contained file operations.

    POSIX traversal is exclusively descriptor-relative with ``O_NOFOLLOW``.
    Windows retains no-delete-share handles for every traversed directory and
    opens each component with ``FILE_FLAG_OPEN_REPARSE_POINT``.  There is no
    pathname-only fallback: inability to acquire these primitives fails closed.
    """

    __slots__ = ("root", "_root_fd", "_root_handle", "_closed",
                 "_writable")

    def __init__(self, root, *, writable=False):
        self.root = os.path.abspath(os.fspath(root))
        self._root_fd = None
        self._root_handle = None
        self._closed = False
        self._writable = bool(writable)
        if os.name == "nt":
            self._root_handle = _win_open_verified(
                self.root, directory=True,
                writable_directory=self._writable)
        else:
            required = ("O_DIRECTORY", "O_NOFOLLOW")
            if any(not hasattr(os, name) for name in required):
                raise _UnsafePath(
                    "this platform has no descriptor-relative no-follow traversal")
            if (os.open not in os.supports_dir_fd
                    or os.mkdir not in os.supports_dir_fd
                    or os.unlink not in os.supports_dir_fd
                    or os.stat not in os.supports_dir_fd):
                raise _UnsafePath(
                    "this platform has no descriptor-relative filesystem API")
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            flags |= getattr(os, "O_CLOEXEC", 0)
            self._root_fd = os.open(self.root, flags)
            observed = os.fstat(self._root_fd)
            if not stat.S_ISDIR(observed.st_mode):
                self.close()
                raise _UnsafePath("the capability root is not a directory")

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._root_fd is not None:
            os.close(self._root_fd)
            self._root_fd = None
        if self._root_handle is not None:
            _win_close(self._root_handle)
            self._root_handle = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    @staticmethod
    def _parts(name):
        try:
            validate_member_name(name)
        except (PackageError, TypeError, ValueError) as error:
            raise _UnsafePath("unsafe relative path") from error
        return tuple(name.split("/"))

    def _posix_directory(self, parts):
        descriptor = os.dup(self._root_fd)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        flags |= getattr(os, "O_CLOEXEC", 0)
        try:
            for part in parts:
                following = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = following
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def _windows_directories(self, parts, *, create=False):
        handles = []
        current = self.root
        parent_handle = self._root_handle
        try:
            for part in parts:
                current = os.path.join(current, part)
                handle = _win_open_relative(
                    parent_handle, part, directory=True, create=create)
                handles.append(handle)
                parent_handle = handle
            return handles, current
        except BaseException:
            for handle in reversed(handles):
                _win_close(handle)
            raise

    @staticmethod
    def _close_windows_directories(handles):
        for handle in reversed(handles):
            _win_close(handle)

    def _entry_snapshot(self, parts):
        if os.name == "nt":
            handles, path = self._windows_directories(parts)
            try:
                with os.scandir(path) as entries:
                    result = []
                    for entry in entries:
                        try:
                            observed = entry.stat(follow_symlinks=False)
                            linked_dir = (entry.is_symlink()
                                          and entry.is_dir(follow_symlinks=True))
                        except OSError:
                            result.append((entry.name, None, 0, False))
                        else:
                            result.append((
                                entry.name, observed.st_mode,
                                getattr(observed, "st_file_attributes", 0),
                                linked_dir))
                    return tuple(result)
            finally:
                self._close_windows_directories(handles)
        descriptor = self._posix_directory(parts)
        try:
            with os.scandir(descriptor) as entries:
                result = []
                for entry in entries:
                    try:
                        observed = entry.stat(follow_symlinks=False)
                        linked_dir = (entry.is_symlink()
                                      and entry.is_dir(follow_symlinks=True))
                    except OSError:
                        result.append((entry.name, None, 0, False))
                    else:
                        result.append((entry.name, observed.st_mode, 0,
                                       linked_dir))
                return tuple(result)
        finally:
            os.close(descriptor)

    def is_empty(self):
        return not self._entry_snapshot(())

    def walk_names(self):
        files = []
        excluded = []

        def visit(parts):
            prefix = "/".join(parts)
            try:
                entries = self._entry_snapshot(parts)
            except (OSError, _UnsafePath):
                if prefix:
                    excluded.append((prefix, EXCLUDED_UNREADABLE))
                return
            for name, mode, attributes, linked_dir in sorted(entries):
                relative = "/".join(parts + (name,))
                if mode is None:
                    excluded.append((relative, EXCLUDED_UNREADABLE))
                    continue
                is_reparse = bool(attributes & 0x00000400)
                if stat.S_ISLNK(mode) or is_reparse:
                    if linked_dir or stat.S_ISDIR(mode):
                        excluded.append((relative,
                                         EXCLUDED_LINKED_DIRECTORY))
                    else:
                        files.append(relative)
                    continue
                if stat.S_ISDIR(mode):
                    visit(parts + (name,))
                else:
                    files.append(relative)

        visit(())
        return tuple(files), tuple(excluded)

    @contextlib.contextmanager
    def open_reader(self, name):
        parts = self._parts(name)
        if os.name == "nt":
            handles, parent = self._windows_directories(parts[:-1])
            raw_handle = None
            descriptor = None
            try:
                parent_handle = (handles[-1] if handles
                                 else self._root_handle)
                raw_handle = _win_open_relative(
                    parent_handle, parts[-1], directory=False)
                import msvcrt
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
                descriptor = msvcrt.open_osfhandle(raw_handle, flags)
                raw_handle = None  # the CRT descriptor now owns it
                with os.fdopen(descriptor, "rb") as stream:
                    descriptor = None
                    observed = os.fstat(stream.fileno())
                    if not stat.S_ISREG(observed.st_mode):
                        raise _UnsafePath("source member is not a regular file")
                    yield stream
            finally:
                if descriptor is not None:
                    os.close(descriptor)
                if raw_handle is not None:
                    _win_close(raw_handle)
                self._close_windows_directories(handles)
            return

        parent = self._posix_directory(parts[:-1])
        descriptor = None
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            flags |= getattr(os, "O_NONBLOCK", 0)
            descriptor = os.open(parts[-1], flags, dir_fd=parent)
            observed = os.fstat(descriptor)
            if not stat.S_ISREG(observed.st_mode):
                raise _UnsafePath("source member is not a regular file")
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = None
                yield stream
        finally:
            if descriptor is not None:
                os.close(descriptor)
            os.close(parent)

    @contextlib.contextmanager
    def create_file(self, name):
        """Exclusively create ``name``; identity-delete a failed partial."""
        parts = self._parts(name)
        if os.name == "nt":
            handles, _parent = self._windows_directories(
                parts[:-1], create=True)
            raw_handle = None
            descriptor = None
            stream = None
            owned_handle = None
            succeeded = False
            try:
                parent_handle = (handles[-1] if handles
                                 else self._root_handle)
                raw_handle = _win_open_relative(
                    parent_handle, parts[-1], directory=False, create=True)
                owned_handle = raw_handle
                import msvcrt
                flags = os.O_WRONLY | getattr(os, "O_BINARY", 0)
                descriptor = msvcrt.open_osfhandle(raw_handle, flags)
                raw_handle = None
                stream = os.fdopen(descriptor, "wb")
                descriptor = None
                yield stream
                stream.close()
                stream = None
                succeeded = True
            finally:
                if not succeeded and owned_handle is not None:
                    try:
                        _win_mark_delete(owned_handle)
                    except OSError:
                        pass
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
                if raw_handle is not None:
                    _win_close(raw_handle)
                # Never unlink by pathname here: after this owned handle is
                # closed, a concurrent actor could place a successor at the
                # same name. Delete-on-close above is identity-bound; if the
                # filesystem refuses it, preserve the partial file for the
                # caller's private-directory cleanup rather than risk deleting
                # unrelated bytes.
                self._close_windows_directories(handles)
            return

        parent = self._posix_directory(())
        opened_directories = [parent]
        descriptor = None
        stream = None
        created = None
        succeeded = False
        leaf = parts[-1]
        try:
            directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory_flags |= getattr(os, "O_CLOEXEC", 0)
            for part in parts[:-1]:
                try:
                    os.mkdir(part, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                following = os.open(part, directory_flags, dir_fd=parent)
                opened_directories.append(following)
                parent = following
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            flags |= getattr(os, "O_CLOEXEC", 0)
            descriptor = os.open(leaf, flags, 0o600, dir_fd=parent)
            created = os.fstat(descriptor)
            if not stat.S_ISREG(created.st_mode):
                raise _UnsafePath("extracted member is not a regular file")
            stream = os.fdopen(descriptor, "wb")
            descriptor = None
            yield stream
            stream.close()
            stream = None
            os.fsync(parent)
            succeeded = True
        finally:
            if not succeeded and created is not None:
                try:
                    current = os.stat(leaf, dir_fd=parent,
                                      follow_symlinks=False)
                    if ((current.st_dev, current.st_ino)
                            == (created.st_dev, created.st_ino)):
                        os.unlink(leaf, dir_fd=parent)
                        try:
                            os.fsync(parent)
                        except OSError:
                            pass
                except OSError:
                    pass
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
            if descriptor is not None:
                os.close(descriptor)
            for directory in reversed(opened_directories):
                os.close(directory)


class PackageSummary:
    """What :func:`build_package` put in the package: ``root`` (its member
    name), ``mode``, ``members`` (sorted names, the manifest excepted) and
    ``excluded`` (``(name, reason)`` pairs, sorted)."""

    __slots__ = ("root", "mode", "members", "excluded", "total_bytes")

    def __init__(self, root, mode, members, excluded, total_bytes):
        self.root = root
        self.mode = mode
        self.members = tuple(members)
        self.excluded = tuple(excluded)
        self.total_bytes = int(total_bytes)


def _check_cancelled(cancelled):
    """Raise :class:`IntakeCancelled` when ``cancelled`` (a zero-argument
    callable, or None) reports the user has cancelled."""
    if cancelled is not None and cancelled():
        raise IntakeCancelled("the LaTeX project import was cancelled")


def _admission(admit):
    """The set :func:`_walk` and :func:`build_package_from_archive` test a
    member name against: ``admit`` (an iterable of member names the project
    reads, or None) with each name in lower case, since a name a source
    writes in other capitals reads the same file on a case-insensitive file
    system (``latex_reader.resolve_member``)."""
    return frozenset(name.lower() for name in admit) if admit else frozenset()


def _walk(root, real_root, limits, cancelled=None, admitted=frozenset(),
          capability=None):
    """``(files, excluded)`` under ``root``: ``files`` maps each package
    member name to its path; ``excluded`` lists ``(name, reason)``. A file is
    taken when its type is one LaTeX reads (:func:`eligible`) or its name, in
    lower case, is in ``admitted`` (:func:`_admission`); every other rule
    applies to it unchanged. Polls ``cancelled`` as it walks, raising
    :class:`IntakeCancelled`."""
    if capability is None:
        with _DirectoryCapability(root) as acquired:
            return _walk(root, real_root, limits, cancelled, admitted,
                         acquired)
    files = {}
    names, directory_exclusions = capability.walk_names()
    excluded = list(directory_exclusions)
    folded = {}
    normalized = {}
    for name in sorted(names):
        _check_cancelled(cancelled)
        filename = posixpath.basename(name)
        if not eligible(filename) and name.lower() not in admitted:
            excluded.append((name, EXCLUDED_TYPE))
            continue
        try:
            validate_member_name(name)
        except PackageError:
            excluded.append((name, EXCLUDED_UNSAFE_NAME))
            continue
        if nesting_depth(name) > limits.max_archive_nesting_depth:
            excluded.append((name, EXCLUDED_TOO_DEEP))
            continue
        try:
            with capability.open_reader(name) as handle:
                observed = os.fstat(handle.fileno())
        except _UnsafePath:
            excluded.append((name, EXCLUDED_NOT_A_FILE))
            continue
        except OSError:
            excluded.append((name, EXCLUDED_UNREADABLE))
            continue
        # The same collision rule zip_guard applies when the worker reads
        # the package, so a package this module builds is never refused for
        # it: a pure case-fold clash first, then Unicode normalization.
        low = name.lower()
        if low in folded or low == MANIFEST_NAME.lower():
            excluded.append((name, EXCLUDED_CASE_COLLISION))
            continue
        norm = collision_key(name)
        if norm in normalized or norm == collision_key(MANIFEST_NAME):
            excluded.append((name, EXCLUDED_NORMALIZATION_COLLISION))
            continue
        folded[low] = name
        normalized[norm] = name
        path = os.path.join(root, *name.split("/"))
        files[name] = (path, (observed.st_dev, observed.st_ino,
                              observed.st_size, observed.st_mtime_ns))
    return files, excluded


def _emit_package(out_path, mode, root_name, contents, excluded):
    """Write the package of already-gathered member ``contents`` (a mapping of
    member name to bytes) with its ``excluded`` list (``(name, reason)``) and
    return its :class:`PackageSummary`. The single writer every build path
    uses -- a folder, a single file, or an archive -- so a project reaches the
    same package bytes however it was gathered: the manifest first, then every
    member stored uncompressed in sorted order at a fixed timestamp."""
    excluded = sorted(excluded)
    total = sum(len(data) for data in contents.values())
    manifest = json.dumps({
        "format": _MANIFEST_FORMAT,
        "version": _MANIFEST_VERSION,
        "mode": mode,
        "root": root_name,
        "excluded": [{"path": name, "reason": reason}
                     for name, reason in excluded],
    }, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8")
    destination = os.path.abspath(os.fspath(out_path))
    parent = os.path.dirname(destination) or "."
    os.makedirs(parent, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=".%s." % os.path.basename(destination), suffix=".tmp",
        dir=parent)
    try:
        with os.fdopen(fd, "w+b") as stream:
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_STORED) as archive:
                for name, data in [(MANIFEST_NAME, manifest)] + sorted(
                        contents.items()):
                    archive.writestr(fixed_member(name), data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            with zipfile.ZipFile(stream, "r") as check:
                if check.testzip() is not None:
                    raise PackageError("the emitted source package failed validation")
                expected = {MANIFEST_NAME, *contents}
                if set(check.namelist()) != expected:
                    raise PackageError("the emitted source package directory is incomplete")
        replace_with_retry(temporary, destination)
        temporary = None
        fsync_directory(parent)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return PackageSummary(root_name, mode, sorted(contents), excluded, total)


def build_package(root_path, out_path, *, root_file=None,
                  limits=DEFAULT_IMPORT_LIMITS, cancelled=None, admit=None):
    """Write the source package of a LaTeX project to ``out_path`` and return
    its :class:`PackageSummary`.

    ``root_path`` is either a directory, with ``root_file`` the root file's
    path inside it, or the root file itself (``root_file`` None): a single
    file, alone in its package. ``ValueError`` for a root that is not a
    readable ``.tex`` / ``.ltx`` file inside the directory;
    ``ImportLimitError`` for a project beyond a budget of ``limits``.
    ``cancelled`` is a zero-argument callable (or None) polled as the project
    is gathered: when it reports a cancellation, :class:`IntakeCancelled` is
    raised. A file that changes on disk while it is read is refused
    (:class:`SourceChanged`). ``admit`` names files (package member names)
    the project reads that :func:`eligible` does not take by their type: a
    directory import takes them as it takes any other file. A single file's
    package holds only that file, whatever ``admit`` says."""
    capability = None
    try:
        if root_file is None:
            mode = MODE_FILE
            root_dir = os.path.dirname(os.path.abspath(root_path))
            root_name = os.path.basename(root_path)
            if _extension(root_name) not in ROOT_EXTENSIONS:
                raise ValueError(
                    "a LaTeX root file is a .tex or .ltx file, not %r"
                    % root_name)
            try:
                validate_member_name(root_name)
                capability = _DirectoryCapability(root_dir)
                with capability.open_reader(root_name) as handle:
                    observed = os.fstat(handle.fileno())
            except (PackageError, OSError):
                raise ValueError("the LaTeX root must be a readable regular "
                                 "file") from None
            files = {root_name: (
                os.path.join(root_dir, root_name),
                (observed.st_dev, observed.st_ino,
                 observed.st_size, observed.st_mtime_ns))}
            excluded = []
        else:
            mode = MODE_DIRECTORY
            root_dir = os.path.abspath(root_path)
            try:
                capability = _DirectoryCapability(root_dir)
            except OSError:
                raise ValueError("the LaTeX project folder %r is not a "
                                 "safe readable directory" % root_path) from None
            files, excluded = _walk(
                root_dir, root_dir, limits, cancelled, _admission(admit),
                capability)
            root_name = _relative_name(os.path.abspath(root_file), root_dir)
            if root_name not in files:
                raise ValueError(
                    "the root file %r is not a LaTeX file inside the project "
                    "folder" % root_file)
            if _extension(root_name) not in ROOT_EXTENSIONS:
                raise ValueError(
                    "a LaTeX root file is a .tex or .ltx file, not %r"
                    % root_name)
        if len(files) + 1 > limits.max_archive_members:
            raise ImportLimitError("archive members", len(files) + 1,
                                   limits.max_archive_members)
        contents = {}
        total = 0
        for name in sorted(files):
            _check_cancelled(cancelled)
            _path, expected_identity = files[name]
            try:
                with capability.open_reader(name) as handle:
                    before = os.fstat(handle.fileno())
                    identity = (before.st_dev, before.st_ino,
                                before.st_size, before.st_mtime_ns)
                    if identity != expected_identity:
                        raise SourceChanged(
                            "the file %r changed before it was read" % name)
                    data = handle.read(limits.max_archive_entry_bytes + 1)
                    after = os.fstat(handle.fileno())
            except OSError:
                if name == root_name:
                    raise ValueError("the root file %r cannot be read"
                                     % root_name) from None
                excluded.append((name, EXCLUDED_UNREADABLE))
                continue
            if len(data) > limits.max_archive_entry_bytes:
                raise ImportLimitError("archive entry bytes", len(data),
                                       limits.max_archive_entry_bytes)
            if ((before.st_dev, before.st_ino, before.st_size,
                 before.st_mtime_ns)
                    != (after.st_dev, after.st_ino, after.st_size,
                        after.st_mtime_ns)
                    or len(data) != after.st_size):
                raise SourceChanged(
                    "the file %r changed while it was being read" % name)
            total += len(data)
            if total > limits.max_archive_total_expanded_bytes:
                raise ImportLimitError(
                    "archive total expanded bytes", total,
                    limits.max_archive_total_expanded_bytes)
            contents[name] = data
    finally:
        if capability is not None:
            capability.close()
    return _emit_package(out_path, mode, root_name, contents, excluded)


# A line that begins with ``\documentclass``: the one mark of a root.
_DOCUMENTCLASS_LINE = re.compile(r"^[^\S\n]*\\documentclass(?![A-Za-z])",
                                 re.MULTILINE)


def _declares_documentclass(head):
    """Whether the file head ``head`` (as ``latex_head.decode_head`` returns
    it) holds a line that begins with ``\\documentclass`` as active text --
    not in a comment, not in a verbatim region, not in a definition's
    replacement text (:func:`~monolith_core.latex_head.scan_head`), and with
    nothing but white space before it on its line in the text as written --
    the one test that marks a candidate root, used for both folders and
    archives."""
    if "documentclass" not in head:
        return False
    code, _comments = scan_head(head)
    for match in _DOCUMENTCLASS_LINE.finditer(code):
        if head[match.start():match.end()] == match.group():
            return True
    return False


# The standard editor magic comments (TeXShop, TeXstudio, VS Code LaTeX
# Workshop): a line, at the head of a file, that names the project's root or
# the engine to run. The key is case-insensitive; the engine key also takes
# TeXShop's and TeXstudio's own spellings (``TS-program`` / ``TXS-program``).
# A line beginning ``%%`` is a comment of a comment, not a directive, so the
# ``%`` must be followed directly by ``!TEX``.
_DIRECTIVE_ROOT = re.compile(r"^\s*%\s*!TEX\s+root\s*=\s*(.+?)\s*$",
                             re.IGNORECASE)
_DIRECTIVE_PROGRAM = re.compile(
    r"^\s*%\s*!TEX\s+(?:TS-|TXS-)?program\s*=\s*(\S+)", re.IGNORECASE)
# How many lines at the head of a file a directive may appear in: the
# convention places it at the very top, and a bounded window keeps a
# directive-shaped line deep in the body (verbatim, a comment) from matching.
_DIRECTIVE_HEAD_LINES = 20


def tex_directives(head_text):
    """The editor magic comments at the head of ``head_text`` (a decoded file
    head): ``{"root": <path> or None, "program": <engine> or None}``, the
    first of each kind found in the first :data:`_DIRECTIVE_HEAD_LINES` lines.
    A directive is a comment that begins its line: a line inside a verbatim
    region (:func:`~monolith_core.latex_head.scan_head`) that looks like one
    is text, not a directive. A leading Unicode byte-order mark is accepted
    here as well as by :func:`_read_head`, so callers that already decoded a
    file cannot accidentally make its first-line directive invisible. The
    single home of the magic-comment rule, used for the root (the application
    side) and the engine (the import adapter, in the worker)."""
    if head_text.startswith("\ufeff"):
        head_text = head_text[1:]
    root = program = None
    if "!tex" not in head_text.lower():
        return {"root": None, "program": None}
    _code, comments = scan_head(head_text)
    lines = 0
    previous = 0
    for start, end in comments:
        line_start = head_text.rfind("\n", 0, start) + 1
        lines += head_text.count("\n", previous, line_start)
        previous = line_start
        if lines >= _DIRECTIVE_HEAD_LINES:
            break
        if head_text[line_start:start].strip():
            continue
        line = head_text[line_start:end]
        if root is None:
            match = _DIRECTIVE_ROOT.match(line)
            if match:
                root = match.group(1).strip()
        if program is None:
            match = _DIRECTIVE_PROGRAM.match(line)
            if match:
                program = match.group(1).strip()
        if root is not None and program is not None:
            break
    return {"root": root, "program": program}


def file_tex_directives(path, *, scan_bytes=65536):
    """The editor magic comments at the head of the file at ``path``
    (:func:`tex_directives`), from a bounded read of its first ``scan_bytes``;
    both None when it cannot be read. A bounded head read only -- the same
    kind :func:`project_roots` makes -- so it never parses untrusted LaTeX in
    the application process."""
    return tex_directives(_read_head(path, scan_bytes))


def _read_head(path, scan_bytes):
    """The decoded first ``scan_bytes`` of the file at ``path``
    (:func:`~monolith_core.latex_head.decode_head`: UTF-8, errors replaced, a
    byte-order mark dropped), or "" when it cannot be read. The one bounded
    head read the intake makes of a candidate file."""
    absolute = os.path.abspath(os.fspath(path))
    try:
        with _DirectoryCapability(os.path.dirname(absolute)) as capability:
            return _read_capability_head(
                capability, os.path.basename(absolute), scan_bytes)
    except OSError:
        return ""


def _read_capability_head(capability, name, scan_bytes):
    """Bounded head read of ``name`` through a pinned directory capability."""
    try:
        with capability.open_reader(name) as handle:
            return decode_head(handle.read(scan_bytes))
    except OSError:
        return ""


def _root_candidate_heads(directory, limits, scan_bytes, cancelled):
    """``(root_dir, real_root, files, [(name, head)])``: the folder walk
    (:func:`_walk`) and, for every ``.tex`` / ``.ltx`` file it keeps, that
    file's bounded head -- read once here, so the root scan and the directive
    scan share it rather than read twice."""
    root_dir = os.path.abspath(directory)
    real_root = os.path.realpath(root_dir)
    heads = []
    with _DirectoryCapability(root_dir) as capability:
        files, _excluded = _walk(
            root_dir, real_root, limits, cancelled,
            capability=capability)
        for name in sorted(files):
            if _extension(name) not in ROOT_EXTENSIONS:
                continue
            _check_cancelled(cancelled)
            heads.append((name, _read_capability_head(
                capability, name, scan_bytes)))
    return root_dir, real_root, files, heads


def project_roots(directory, *, limits=DEFAULT_IMPORT_LIMITS,
                  scan_bytes=65536, cancelled=None):
    """The files under ``directory`` a user may choose as the root: every
    ``.tex`` / ``.ltx`` file the package would take (:func:`_walk`) whose
    first ``scan_bytes`` hold a ``\\documentclass`` line that is active text
    (:func:`_declares_documentclass`). Sorted member names. ``cancelled`` is
    polled while the folder is walked
    and the candidates scanned (:class:`IntakeCancelled`)."""
    _root, _real, _files, heads = _root_candidate_heads(
        directory, limits, scan_bytes, cancelled)
    return [name for name, head in heads if _declares_documentclass(head)]


def _directive_member_options(bearer_name, directive):
    """Safe root-member candidates named by an editor root directive."""
    raw = directive.strip().replace("\\", "/")
    if not raw or raw.startswith("/") or ":" in raw:
        return ()
    target = posixpath.normpath(posixpath.join(
        posixpath.dirname(bearer_name), raw))
    if target in ("", ".", "..") or target.startswith("../"):
        return ()
    candidates = ([target] if _extension(target) in ROOT_EXTENSIONS else
                  [target + extension for extension in ROOT_EXTENSION_ORDER])
    safe = []
    for candidate in candidates:
        try:
            validate_member_name(candidate)
        except PackageError:
            continue
        if candidate != bearer_name:
            safe.append(candidate)
    return tuple(safe)


def redirect_root(file_path, *, scan_bytes=65536):
    """The root a single chosen ``file_path`` points to with a ``% !TEX root``
    directive -- the absolute path of the file it names -- when that file
    resolves inside the chosen file's folder, is not the chosen file itself,
    and is itself a root (holds a ``\\documentclass``); else None. The
    evidence that a chosen file is a subfile of a larger project, so the
    project's real root is read with it rather than the subfile alone."""
    abs_file = os.path.abspath(file_path)
    root = os.path.dirname(abs_file)
    bearer = os.path.basename(abs_file)
    try:
        with _DirectoryCapability(root) as capability:
            directive = tex_directives(_read_capability_head(
                capability, bearer, scan_bytes))["root"]
            if directive is None:
                return None
            for candidate in _directive_member_options(bearer, directive):
                if _declares_documentclass(_read_capability_head(
                        capability, candidate, scan_bytes)):
                    return os.path.join(root, *candidate.split("/"))
    except OSError:
        pass
    return None


def root_selection(directory, *, limits=DEFAULT_IMPORT_LIMITS,
                   scan_bytes=65536, cancelled=None):
    """How a folder import chooses its root, by evidence: ``(auto, candidates)``.

    ``candidates`` are the ``.tex`` / ``.ltx`` files holding a
    ``\\documentclass`` (the roots a user could pick), sorted with
    directive-named files first, then top-level files, then by name -- never
    by name alone. ``auto`` is the root to use without asking: the single
    root a ``% !TEX root`` directive names when the directives name exactly
    one (precedence over asking), or the only candidate when there is one,
    else None (the user chooses from ``candidates``). ``cancelled`` is
    polled (:class:`IntakeCancelled`)."""
    root_dir, real_root, files, heads = _root_candidate_heads(
        directory, limits, scan_bytes, cancelled)
    candidates = []
    directive_named = set()
    for name, head in heads:
        if _declares_documentclass(head):
            candidates.append(name)
        directive = tex_directives(head)["root"]
        if directive is not None:
            for target in _directive_member_options(name, directive):
                if target in files:
                    directive_named.add(target)
                    break
    named = sorted({c for c in candidates if c in directive_named})
    if len(named) == 1:
        auto = named[0]
    elif len(candidates) == 1:
        auto = candidates[0]
    else:
        auto = None
    ordered = sorted(candidates,
                     key=lambda name: (name not in directive_named,
                                       name.count("/") > 0, name))
    return auto, ordered


def folder_member_names(directory, *, limits=DEFAULT_IMPORT_LIMITS,
                        cancelled=None, admit=None):
    """The package member names a folder import of ``directory`` would take:
    the files :func:`_walk` keeps -- eligible by type, or named in ``admit``
    (see :func:`build_package`) -- by their package-relative names, with no
    file content read. The importer matches these with the files a chosen
    single file refers to (``import_adapter.FileReferences``, passed as
    ``admit`` so a referenced file of any type is among them) to learn
    whether to offer reading the folder with it. ``cancelled`` is polled
    (:class:`IntakeCancelled`)."""
    root_dir = os.path.abspath(directory)
    files, _excluded = _walk(root_dir, os.path.realpath(root_dir), limits,
                             cancelled, _admission(admit))
    return frozenset(files)


def archive_roots(archive_path, *, limits=DEFAULT_IMPORT_LIMITS,
                  scan_bytes=65536, cancelled=None):
    """The members of the LaTeX project archive at ``archive_path`` a user may
    choose as the root: every ``.tex`` / ``.ltx`` member the package would
    take whose first ``scan_bytes`` hold a ``\\documentclass`` line that is
    active text (:func:`_declares_documentclass`). Sorted member names. The
    archive is validated whole by
    ``zip_guard`` first (:class:`PackageError` for an unsafe archive,
    ``ImportLimitError`` for one beyond a budget), exactly as the import
    worker validates a package before reading it; empty directory entries some
    zip producers write are skipped, never refused. ``cancelled`` is polled
    (:class:`IntakeCancelled`)."""
    archive = open_archive(archive_path,
                           refusal="not a LaTeX project archive")
    try:
        names = validate_archive_directory(archive, limits,
                                           allow_directory_entries=True)
        roots = []
        for name in sorted(names):
            _check_cancelled(cancelled)
            if not eligible(name) or _extension(name) not in ROOT_EXTENSIONS:
                continue
            with open_member(archive, name) as member:
                head = decode_head(member.read(scan_bytes))
            if _declares_documentclass(head):
                roots.append(name)
    finally:
        archive.close()
    return roots


def build_package_from_archive(archive_path, out_path, *, root_name,
                               limits=DEFAULT_IMPORT_LIMITS, cancelled=None,
                               admit=None):
    """Write the source package of a LaTeX project archive (an Overleaf-style
    ``.zip``) to ``out_path`` and return its :class:`PackageSummary`.

    The archive is validated whole by ``zip_guard`` before any member is read
    -- names, traversal, encryption, collisions and every size and count
    budget (:class:`PackageError` / ``ImportLimitError``); empty directory
    entries some zip producers write are skipped. Its members with an
    extension LaTeX reads (:data:`TEXT_EXTENSIONS`, :data:`GRAPHICS_EXTENSIONS`)
    are taken, with the members the project names (``admit``); the rest are
    recorded excluded, by type. ``root_name`` is the
    chosen root member, an eligible ``.tex`` / ``.ltx`` member (``ValueError``
    otherwise). The package is written in ``directory`` mode, so the project
    reaches byte-for-byte the same package as the same files imported from an
    unpacked folder. ``admit`` names members the project reads that
    :func:`eligible` does not take by their type (see :func:`build_package`).
    ``cancelled`` is polled while the members are read
    (:class:`IntakeCancelled`)."""
    archive = open_archive(archive_path,
                           refusal="not a LaTeX project archive")
    try:
        names = validate_archive_directory(archive, limits,
                                           allow_directory_entries=True)
        admitted = _admission(admit)
        taken = {name for name in names
                 if eligible(name) or name.lower() in admitted}
        members = sorted(taken)
        excluded = [(name, EXCLUDED_TYPE) for name in sorted(names)
                    if name not in taken]
        if root_name not in members:
            raise ValueError("the root file %r is not a LaTeX file inside the "
                             "project archive" % root_name)
        if _extension(root_name) not in ROOT_EXTENSIONS:
            raise ValueError("a LaTeX root file is a .tex or .ltx file, not "
                             "%r" % root_name)
        if len(members) + 1 > limits.max_archive_members:
            raise ImportLimitError("archive members", len(members) + 1,
                                   limits.max_archive_members)
        contents = {}
        for name in members:
            _check_cancelled(cancelled)
            contents[name] = read_member_capped(
                archive, name, limits.max_archive_entry_bytes)
    finally:
        archive.close()
    return _emit_package(out_path, MODE_DIRECTORY, root_name, contents,
                         excluded)


class LatexPackage:
    """A source package opened for reading (in the confined worker):
    :attr:`root`, :attr:`mode`, :attr:`excluded` (``(name, reason)``),
    :attr:`members` (the member names, the manifest excepted) and
    :meth:`read`. Construct with :meth:`open_stream`; ``PackageError`` for
    anything that is not a well-formed package."""

    __slots__ = ("_zip", "_limits", "root", "mode", "excluded", "members")

    def __init__(self, archive, limits):
        self._zip = archive
        self._limits = limits
        names = validate_archive_directory(archive, limits)
        if MANIFEST_NAME not in names:
            raise PackageError("not a LaTeX source package: no %s"
                               % MANIFEST_NAME)
        try:
            manifest = json.loads(read_member_capped(
                archive, MANIFEST_NAME,
                min(_MANIFEST_CAP_BYTES, limits.max_archive_entry_bytes)))
        except ValueError:
            raise PackageError("the LaTeX source package's manifest is not "
                               "JSON") from None
        if (not isinstance(manifest, dict)
                or manifest.get("format") != _MANIFEST_FORMAT
                or manifest.get("version") != _MANIFEST_VERSION
                or manifest.get("mode") not in (MODE_DIRECTORY, MODE_FILE)
                or not isinstance(manifest.get("root"), str)
                or not isinstance(manifest.get("excluded"), list)):
            raise PackageError("the LaTeX source package's manifest is not "
                               "one this build reads")
        members = frozenset(names - {MANIFEST_NAME})
        if manifest["root"] not in members:
            raise PackageError("the LaTeX source package's root %r is not in "
                               "it" % manifest["root"])
        excluded = []
        for entry in manifest["excluded"]:
            if (not isinstance(entry, dict)
                    or not isinstance(entry.get("path"), str)
                    or entry.get("reason") not in EXCLUDED_REASONS):
                raise PackageError("the LaTeX source package's manifest "
                                   "records a malformed exclusion")
            excluded.append((entry["path"], entry["reason"]))
        self.root = manifest["root"]
        self.mode = manifest["mode"]
        self.excluded = tuple(excluded)
        self.members = members

    @classmethod
    def open_stream(cls, stream, *, limits=DEFAULT_IMPORT_LIMITS):
        """The package in the seekable binary ``stream``, which must stay open
        while the returned object is used (release it with :meth:`close`)."""
        stream.seek(0)
        try:
            archive = open_archive(stream, refusal="not a ZIP archive")
        except OSError:
            raise PackageError("not a ZIP archive") from None
        try:
            return cls(archive, limits)
        except BaseException:
            archive.close()
            raise

    @staticmethod
    def is_package(path, *, limits=DEFAULT_IMPORT_LIMITS):
        """Whether the file at ``path`` is a LaTeX source package."""
        try:
            with open(path, "rb") as handle:
                with LatexPackage.open_stream(handle, limits=limits):
                    return True
        except (PackageError, ImportLimitError, OSError):
            return False

    def read(self, name):
        """The bytes of member ``name``, their actual size capped; ``KeyError``
        when the package holds no such member."""
        if name not in self.members:
            raise KeyError(name)
        return read_member_capped(self._zip, name,
                                  self._limits.max_archive_entry_bytes)

    def extract_to(self, directory, *, checkpoint=None):
        """Write every member into ``directory`` at its own relative path --
        the names ``zip_guard`` validated when the package was opened, so
        none reaches outside it -- each read with its size capped.

        Extraction is accepted only into an existing, empty, non-reparse
        directory owned by the caller. Every component is traversed through
        the pinned directory capability; every member is created exclusively
        without following links or reparse points on either supported platform.
        ``checkpoint`` is an optional zero-argument deadline/cancellation
        guard invoked before and after each bounded read/write.
        """
        directory = os.path.abspath(os.fspath(directory))
        try:
            capability = _DirectoryCapability(directory, writable=True)
        except OSError:
            raise PackageError("the extraction directory is not private") from None
        total = 0
        with capability:
            if not capability.is_empty():
                raise PackageError("the extraction directory is not empty")
            for name in sorted(self.members):
                try:
                    with open_member(self._zip, name) as source, \
                            capability.create_file(name) as target:
                        member_bytes = 0
                        while True:
                            if checkpoint is not None:
                                checkpoint()
                            chunk = source.read(READ_CHUNK)
                            if checkpoint is not None:
                                checkpoint()
                            if not chunk:
                                break
                            member_bytes += len(chunk)
                            if member_bytes > self._limits.max_archive_entry_bytes:
                                raise ImportLimitError(
                                    "archive entry bytes", member_bytes,
                                    self._limits.max_archive_entry_bytes)
                            total += len(chunk)
                            if total > self._limits.max_archive_total_expanded_bytes:
                                raise ImportLimitError(
                                    "archive total expanded bytes", total,
                                    self._limits.max_archive_total_expanded_bytes)
                            if checkpoint is not None:
                                checkpoint()
                            written = target.write(chunk)
                            if written != len(chunk):
                                raise OSError("short extraction write")
                            if checkpoint is not None:
                                checkpoint()
                        if checkpoint is not None:
                            checkpoint()
                        target.flush()
                        os.fsync(target.fileno())
                        observed = os.fstat(target.fileno())
                        if (not stat.S_ISREG(observed.st_mode)
                                or observed.st_size != member_bytes):
                            raise PackageError(
                                "package member %r failed extraction validation"
                                % name)
                        if checkpoint is not None:
                            checkpoint()
                except _UnsafePath:
                    raise PackageError(
                        "package member %r has an unsafe path" % name) from None

    def close(self):
        self._zip.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
