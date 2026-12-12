"""Windows OS boundary for a private, installed preview worker.

This broker deals with processes, paths and bytes only. It does not parse a
document or decode a worker response. The caller supplies trusted runtime
paths and a newly allocated job directory; no input controls launch settings.
"""

from contextlib import ExitStack
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import uuid

from .process_jobs import NO_WINDOW as _NO_WINDOW, WindowsJob as _WindowsJob
from .windows_tex_runtime import (ENGINE, ordinary_entry, prepare_environment,
                                  prepare_private_environment)
from .process_jobs import BoundedPipeReader


_APP_CONTAINER = 0x00020009
_HANDLE_LIST = 0x00020002
_APP_PACKAGES_POLICY = 0x0002000F
_ALL_PACKAGES_OPT_OUT = 1
_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_STARTF_USESTDHANDLES = 0x00000100
_DACL_SECURITY_INFORMATION = 4
_SE_FILE_OBJECT = 1
_SE_DACL_PROTECTED = 0x1000
_READ_CONTROL = 0x00020000
_WRITE_DAC = 0x00040000
_FILE_SHARE_ALL = 0x7
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_TRAVERSE_AND_ATTRIBUTES = 0x20 | 0x80
_GRANT_ACCESS = 1
_REVOKE_ACCESS = 4
_ACL_LOCK = threading.Lock()
_WORKER = "MonolithWorker.exe"
_RUNTIME_MARKER = ".monolith-preview-runtime-v2"
_RUNTIME_CAPABILITY = "MonolithWorkbench.Beta.PreviewRuntime.v2"
_INSTALL_MARKERS = (_RUNTIME_MARKER, ".monolith-preview-runtime-v1")


class PreviewRuntimeConfigurationError(OSError):
    """The installed worker cannot use its installer-provisioned access."""


_RUNTIME_REPAIR = "The installed Windows preview runtime is unavailable. Repair or reinstall Monolith Workbench."


def _acl(path, *args):
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    with _ACL_LOCK:
        subprocess.run([str(icacls), str(path), *args], check=True, capture_output=True,
                       timeout=15, creationflags=_NO_WINDOW)


def _derive_capability(name, stack, c, P, D, derive, local_free, require):
    groups, capabilities = c.POINTER(P)(), c.POINTER(P)()
    group_count, cap_count = D(), D()
    require(derive(name, c.byref(groups), c.byref(group_count), c.byref(capabilities),
                   c.byref(cap_count)), "Derive Windows preview capability")
    for array, count in ((groups, group_count), (capabilities, cap_count)):
        if array:
            stack.callback(local_free, c.cast(array, P))
            for index in range(count.value):
                stack.callback(local_free, array[index])
    if cap_count.value != 1:
        raise OSError("Unexpected Windows preview capability count")
    return capabilities[0]


def _installed_runtime(root, worker, tex_bin):
    """Validate the installer's fixed policy before changing any job ACL."""
    try:
        if root.parent == root or root.resolve(strict=True) != root or worker != root / _WORKER:
            raise ValueError("Unexpected Windows preview worker location")
        ordinary_entry(root, stat.S_ISDIR)
        ordinary_entry(worker, stat.S_ISREG)
        ordinary_entry(root / "_internal", stat.S_ISDIR)
        marker = root / _RUNTIME_MARKER
        ordinary_entry(marker, stat.S_ISREG)
        expected = _RUNTIME_CAPABILITY.encode("ascii")
        with marker.open("rb") as source:
            if source.read(len(expected) + 1) != expected:
                raise ValueError("Unexpected Windows preview runtime marker")
        if tex_bin is not None and tex_bin != root / ENGINE:
            raise ValueError("Unexpected bundled Windows TeX location")
    except (OSError, ValueError) as exc:
        raise PreviewRuntimeConfigurationError(_RUNTIME_REPAIR) from exc


def _read_only_roots(paths, inherits):
    declared = set(paths)
    for path in dict.fromkeys(paths):
        ancestor = next((parent for parent in path.parents if parent in declared), None)
        if ancestor is None:
            yield path
            continue
        child = path
        while child != ancestor and inherits(child):
            child = child.parent
        if child != ancestor:
            yield path


def run_windows_preview(argv, *, runtime, scratch, tex_bin=None, tex_root=None, read_only=(),
                        search=(), writable=(), request, max_reply_bytes, timeout_s,
                        cancelled=lambda: False):
    """Start a strict AppContainer and return its bounded stdout and job peak.

    Runtime and input directories receive only read/execute rights. ``search``
    directories receive the same rights on the directory itself without
    inheritance; this permits a source interpreter to locate explicitly
    assigned child packages without exposing sibling trees. Only the explicitly
    assigned private job directories are writable. Each must be dedicated to
    this invocation; the caller must never reuse a job's files.
    """
    if os.name != "nt":
        raise OSError("Windows preview containment requires Windows")
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt

    requested_runtime = Path(runtime).absolute()
    requested_worker = Path(argv[0]).absolute()
    requested_scratch = Path(scratch).absolute()
    requested_tex = Path(tex_bin).absolute() if tex_bin is not None else None
    requested_tex_root = Path(tex_root).absolute() if tex_root is not None else None
    installed = (getattr(sys, "frozen", False) or requested_worker.name.casefold() == _WORKER.casefold()
                 or any(os.path.lexists(requested_runtime / marker) for marker in _INSTALL_MARKERS))
    if installed:
        _installed_runtime(requested_runtime, requested_worker, requested_tex)
    runtime = requested_runtime.resolve(strict=True)
    scratch = requested_scratch.resolve(strict=True)
    tex_bin = requested_tex if installed or requested_tex is None else requested_tex.resolve(strict=True)
    tex_root = (requested_tex_root if installed or requested_tex_root is None
                else requested_tex_root.resolve(strict=True))
    program = requested_worker.resolve(strict=True)
    if program.parent != runtime or not program.is_file():
        raise ValueError("The worker must be part of the assigned runtime")
    if not installed and (program.name.casefold() == _WORKER.casefold()
                          or any(os.path.lexists(runtime / marker) for marker in _INSTALL_MARKERS)):
        raise PreviewRuntimeConfigurationError(_RUNTIME_REPAIR)
    requested_read = tuple(Path(p).absolute() for p in read_only)
    inputs = tuple(path.resolve(strict=True) for path in requested_read)
    requested_search = tuple(Path(p).absolute() for p in search)
    search_paths = tuple(path.resolve(strict=True) for path in requested_search)
    if installed:
        if requested_scratch != scratch:
            raise ValueError("The Windows preview scratch path must be ordinary.")
        if search_paths:
            raise ValueError("An installed preview does not use source search roots")
        if any(path.is_relative_to(runtime) or runtime.is_relative_to(path) for path in (*requested_read, *inputs)):
            raise ValueError("Preview input cannot overlap the installed runtime")
    ro_paths = (runtime, *inputs)
    rw_paths = (scratch, *(Path(p).resolve(strict=True) for p in writable))
    if (any(not p.is_dir() for p in (*ro_paths, *search_paths, *rw_paths))
            or any(a.is_relative_to(b) or b.is_relative_to(a) for a in ro_paths for b in rw_paths)
            or any(a.is_relative_to(b) or b.is_relative_to(a)
                   for a in search_paths for b in rw_paths)
            or any(root.parent == root
                   or not any(child != root and child.is_relative_to(root) for child in inputs)
                   for root in search_paths)
            or (tex_bin is not None and not any(tex_bin.is_relative_to(p) for p in ro_paths))
            or (tex_root is not None and (not tex_root.is_dir()
                or not any(tex_root == p or tex_root.is_relative_to(p) for p in ro_paths)))):
        raise ValueError("Invalid or overlapping preview runtime and job paths")
    if not isinstance(request, bytes) or len(request) > 16_384:
        raise ValueError("Invalid preview request")
    if cancelled():
        raise InterruptedError("Preview cancelled")

    tex_environment = {}
    if installed and tex_bin is not None:
        try:
            tex_environment = prepare_environment(runtime, scratch / "miktex")
        except (OSError, ValueError) as exc:
            raise PreviewRuntimeConfigurationError(_RUNTIME_REPAIR) from exc
    elif not installed and tex_bin is not None:
        if tex_root is None or not tex_bin.is_relative_to(tex_root):
            raise ValueError("A source preview TeX runtime requires its private root")
        try:
            tex_environment = prepare_private_environment(tex_root, scratch / "miktex")
        except (OSError, ValueError) as exc:
            raise PreviewRuntimeConfigurationError(
                "The configured source preview TeX runtime is unavailable. "
                "Use an installer-built PreviewMiKTeX-v2 tree.") from exc

    P = c.c_void_p
    D = w.DWORD
    H = w.HANDLE
    B = w.BOOL

    class Startup(c.Structure):
        _fields_ = [
            ("cb", D), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR),
            ("title", w.LPWSTR), ("x", D), ("y", D), ("width", D), ("height", D),
            ("x_count", D), ("y_count", D), ("fill", D), ("flags", D), ("show", w.WORD),
            ("reserved_size", w.WORD), ("reserved_data", P), ("stdin", H),
            ("stdout", H), ("stderr", H), ("attributes", P),
        ]

    class ProcessInfo(c.Structure):
        _fields_ = [("process", H), ("thread", H), ("process_id", D), ("thread_id", D)]

    class SidAttributes(c.Structure):
        _fields_ = [("sid", P), ("attributes", D)]

    class SecurityCapabilities(c.Structure):
        _fields_ = [("sid", P), ("capabilities", c.POINTER(SidAttributes)),
                    ("count", D), ("reserved", D)]

    class Trustee(c.Structure):
        _fields_ = [("multiple", P), ("operation", D), ("form", D), ("type", D), ("sid", P)]

    class ExplicitAccess(c.Structure):
        _fields_ = [("permissions", D), ("mode", D), ("inheritance", D), ("trustee", Trustee)]

    def bind(library, name, result, *args):
        function = getattr(library, name)
        function.restype, function.argtypes = result, args
        return function

    def require(result, operation):
        if not result:
            raise c.WinError(c.get_last_error(), operation)
        return result

    kernel = c.WinDLL("kernel32", use_last_error=True)
    advapi = c.WinDLL("advapi32", use_last_error=True)
    userenv = c.WinDLL("userenv", use_last_error=True)
    local_free = bind(kernel, "LocalFree", P, P)
    close = bind(kernel, "CloseHandle", B, H)
    wait = bind(kernel, "WaitForSingleObject", D, H, D)
    terminate = bind(kernel, "TerminateProcess", B, H, D)
    exit_code = bind(kernel, "GetExitCodeProcess", B, H, c.POINTER(D))
    resume = bind(kernel, "ResumeThread", D, H)
    init = bind(kernel, "InitializeProcThreadAttributeList", B, P, D, D, c.POINTER(c.c_size_t))
    update = bind(kernel, "UpdateProcThreadAttribute", B, P, D, c.c_size_t, P, c.c_size_t, P, P)
    delete = bind(kernel, "DeleteProcThreadAttributeList", None, P)
    create_process = bind(kernel, "CreateProcessW", B, w.LPCWSTR, w.LPWSTR, P, P, B, D,
                          P, w.LPCWSTR, c.POINTER(Startup), c.POINTER(ProcessInfo))
    create_profile = bind(userenv, "CreateAppContainerProfile", c.c_long, w.LPCWSTR,
                          w.LPCWSTR, w.LPCWSTR, P, D, c.POINTER(P))
    delete_profile = bind(userenv, "DeleteAppContainerProfile", c.c_long, w.LPCWSTR)
    free_sid = bind(advapi, "FreeSid", P, P)
    to_string = bind(advapi, "ConvertSidToStringSidW", B, P, c.POINTER(P))
    derive = bind(c.WinDLL("kernelbase", use_last_error=True), "DeriveCapabilitySidsFromName", B,
                  w.LPCWSTR, c.POINTER(c.POINTER(P)), c.POINTER(D),
                  c.POINTER(c.POINTER(P)), c.POINTER(D))
    open_file = bind(kernel, "CreateFileW", H, w.LPCWSTR, D, D, P, D, D, H)
    get_security = bind(advapi, "GetSecurityInfo", D, H, D, D, P, P, c.POINTER(P), P, c.POINTER(P))
    get_named_security = bind(advapi, "GetNamedSecurityInfoW", D, w.LPCWSTR, D, D, P, P,
                              c.POINTER(P), P, c.POINTER(P))
    descriptor_control = bind(advapi, "GetSecurityDescriptorControl", B, P, c.POINTER(w.WORD), c.POINTER(D))
    set_entries = bind(advapi, "SetEntriesInAclW", D, D, c.POINTER(ExplicitAccess), P, c.POINTER(P))
    set_security = bind(advapi, "SetSecurityInfo", D, H, D, D, P, P, P, P)

    def check_acl(status, operation):
        if status:
            raise c.WinError(status, operation)

    def inherits(path):
        descriptor, dacl = P(), P()
        try:
            status = get_named_security(str(path), _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
                                        None, None, c.byref(dacl), None, c.byref(descriptor))
            if status or not dacl:
                return False
            control, revision = w.WORD(), D()
            require(descriptor_control(descriptor, c.byref(control), c.byref(revision)),
                    "Read preview directory inheritance")
            return not (control.value & _SE_DACL_PROTECTED)
        finally:
            if descriptor:
                local_free(descriptor)

    def change_traversal(handle, sid, mode):
        descriptor, dacl, updated = P(), P(), P()
        try:
            check_acl(get_security(handle, _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
                                   None, None, c.byref(dacl), None, c.byref(descriptor)),
                      "Read preview parent permissions")
            if not dacl:
                raise OSError("The preview parent has no access control list")
            # The trustee is the temporary AppContainer SID and the ACE is local to this directory.
            entry = ExplicitAccess(_FILE_TRAVERSE_AND_ATTRIBUTES, mode, 0, Trustee(None, 0, 0, 0, sid))
            check_acl(set_entries(1, c.byref(entry), dacl, c.byref(updated)),
                      "Update preview parent permissions")
            if not updated:
                raise OSError("Windows returned no preview parent access control list")
            check_acl(set_security(handle, _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
                                   None, None, updated, None), "Set preview parent permissions")
        finally:
            if updated:
                local_free(updated)
            if descriptor:
                local_free(descriptor)

    def traversal(handle, sid, mode):
        with _ACL_LOCK:
            change_traversal(handle, sid, mode)

    windows = Path(os.environ["SystemRoot"])
    system = windows / "System32"

    # A contained descendant already receives the same inheritable read/execute ACE.
    # Keep explicit grants where an intermediate directory blocks inheritance.
    assigned_inputs = inputs if installed else ro_paths
    job_read_only = tuple(_read_only_roots(assigned_inputs, inherits))
    name = "MonolithPreview-" + uuid.uuid4().hex
    sid = P()
    result = create_profile(name, name, "Temporary Monolith preview job", None, 0, c.byref(sid))
    if result < 0:
        raise OSError(f"Could not create preview AppContainer ({result & 0xffffffff:#x})")
    with ExitStack() as stack:
        stack.callback(delete_profile, name)
        stack.callback(free_sid, sid)
        text = P()
        require(to_string(sid, c.byref(text)), "Convert preview AppContainer SID")
        stack.callback(local_free, text)
        principal = "*" + c.wstring_at(text)
        # The fixed installed runtime uses absolute-path helpers that inspect
        # the immediate parent before opening a child. Permit traversal and
        # attributes only, with no directory enumeration or inheritance to
        # sibling jobs. A source runtime is launched from explicitly granted
        # roots and keeps every read/write inside those roots; do not rewrite
        # arbitrary checkout or virtual-environment parents (a sync provider
        # may also hold those directories open).
        parents = set()
        if installed:
            parents = ({path.parent for path in (*job_read_only, *rw_paths)}
                       - set(job_read_only) - set(rw_paths))
            parents.add(runtime.parent)
        for parent in parents:
            # Request only the rights this ACL update uses. MAXIMUM_ALLOWED can
            # include DELETE; a sync provider may intentionally hold an ancestor
            # without delete sharing, even though its DACL remains editable.
            # Keep the same handle until revocation so cleanup targets the same object.
            handle = open_file(str(parent), _READ_CONTROL | _WRITE_DAC, _FILE_SHARE_ALL, None, _OPEN_EXISTING,
                               _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None)
            if handle == P(-1).value or handle is None:
                raise c.WinError(c.get_last_error(), f"Open preview parent directory {parent}")
            stack.callback(close, handle)
            traversal(handle, sid, _GRANT_ACCESS)
            stack.callback(traversal, handle, sid, _REVOKE_ACCESS)
        # Search roots are intentionally local ACEs.  The source bootstrap may
        # list the project root to find the reviewed package directories, while
        # files and unrelated sibling trees remain inaccessible.
        for path in dict.fromkeys(search_paths):
            stack.callback(_acl, path, "/remove:g", principal)
            _acl(path, "/grant:r", principal + ":(RX)")
        for path in (*job_read_only, *rw_paths):
            writable_path = path in rw_paths
            stack.callback(_acl, path, "/remove:g", principal)
            _acl(path, "/grant:r", principal + ":(OI)(CI)" + ("M" if writable_path else "RX"))
            if writable_path:
                _acl(path, "/setintegritylevel", "(OI)(CI)L")

        # The LPAC token needs Windows registry runtime access to map the
        # packaged Python DLL. This capability has no network permissions.
        names = ("registryRead", _RUNTIME_CAPABILITY) if installed else ("registryRead",)
        entries = (SidAttributes * len(names))(*(
            SidAttributes(_derive_capability(name, stack, c, P, D, derive, local_free, require), 4)
            for name in names
        ))
        security = SecurityCapabilities(sid, entries, len(names), 0)
        policy = D(_ALL_PACKAGES_OPT_OUT)
        size = c.c_size_t()
        init(None, 3, 0, c.byref(size))
        if not size.value:
            raise c.WinError(c.get_last_error(), "Size preview process attributes")
        attributes = c.create_string_buffer(size.value)
        require(init(attributes, 3, 0, c.byref(size)), "Initialize preview process attributes")
        stack.callback(delete, attributes)

        def attribute(key, value):
            require(update(attributes, 0, key, c.byref(value), c.sizeof(value), None, None),
                    "Set preview process attribute")

        attribute(_APP_CONTAINER, security)
        attribute(_APP_PACKAGES_POLICY, policy)

        def pipe():
            read, write = os.pipe()
            return (stack.enter_context(os.fdopen(read, "rb", buffering=0)),
                    stack.enter_context(os.fdopen(write, "wb", buffering=0)))

        child_in, parent_in = pipe()
        parent_out, child_out = pipe()
        parent_err, child_err = pipe()
        children = (child_in, child_out, child_err)
        handles = (H * 3)(*(msvcrt.get_osfhandle(s.fileno()) for s in children))
        startup = Startup()
        startup.cb, startup.flags = c.sizeof(startup), _STARTF_USESTDHANDLES
        startup.stdin, startup.stdout, startup.stderr = handles[:]
        startup.attributes = c.cast(attributes, P)
        attribute(_HANDLE_LIST, handles)
        env = {
            "SystemRoot": str(windows), "PATH": str(system) if tex_bin is None else str(tex_bin) + ";" + str(system),
            "TEMP": str(scratch), "TMP": str(scratch), "LOCALAPPDATA": str(scratch),
            "APPDATA": str(scratch), "USERPROFILE": str(scratch), "QT_QPA_PLATFORM": "offscreen",
            "MIKTEX_MIKTEX_MPM_AUTOINSTALL": "false", **tex_environment,
        }
        environment = c.create_unicode_buffer(
            "\0".join(f"{key}={env[key]}" for key in sorted(env, key=str.casefold)) + "\0")
        command = c.create_unicode_buffer(subprocess.list2cmdline([str(program), *argv[1:]]))
        process = ProcessInfo()
        flags = _CREATE_SUSPENDED | _CREATE_UNICODE_ENVIRONMENT | _EXTENDED_STARTUPINFO_PRESENT | _NO_WINDOW
        try:
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            if not create_process(str(program), command, None, None, True, flags, environment,
                                  str(scratch), c.byref(startup), c.byref(process)):
                error = c.get_last_error()
                detail = c.WinError(error, "Launch strict preview AppContainer")
                if installed and error == 5:
                    raise PreviewRuntimeConfigurationError(_RUNTIME_REPAIR) from detail
                raise detail
        finally:
            for stream in children:
                stream.close()
        stack.callback(close, process.process)
        stack.callback(close, process.thread)
        stack.callback(terminate, process.process, 1)
        job = _WindowsJob(SimpleNamespace(_handle=process.process),
                          job_memory_limit_bytes=768 * 1024 * 1024, active_process_limit=8)
        stack.callback(job.close)
        output = BoundedPipeReader(parent_out, max_reply_bytes)
        errors = BoundedPipeReader(parent_err, 65_536)
        output.start()
        errors.start()
        deadline = time.monotonic() + timeout_s
        if resume(process.thread) != 1:
            raise OSError("Could not resume the contained preview worker")
        # Request metadata is bounded and is read before the worker opens any
        # staged file. Use a separate writer so the deadline also covers a
        # broken worker that never drains its input pipe.
        def send():
            try:
                with parent_in:
                    data = memoryview(request)
                    while data:
                        count = parent_in.write(data)
                        if not count:
                            return
                        data = data[count:]
            except OSError:
                pass

        writer = threading.Thread(target=send, daemon=True)
        writer.start()
        try:
            while True:
                if cancelled():
                    raise InterruptedError("Preview cancelled")
                if output.overflowed or errors.overflowed:
                    raise ValueError("Contained preview exceeded its response limit")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Contained preview timed out")
                status = wait(process.process, 25)
                if status == 0:
                    break
                if status != 258:  # WAIT_TIMEOUT
                    raise c.WinError(c.get_last_error(), "Wait for preview process")
            code = D()
            require(exit_code(process.process, c.byref(code)), "Get contained preview exit status")
        finally:
            job.terminate()
            writer.join(2)
            output.join(2)
            errors.join(2)
        if writer.is_alive() or output.is_alive() or errors.is_alive():
            raise OSError("Contained preview did not close its pipes")
        if output.overflowed or errors.overflowed:
            raise ValueError("Contained preview exceeded its response limit")
        if code.value != 0:
            detail = errors.data().decode("utf-8", errors="replace")[-1000:]
            if not installed:
                log = scratch / "miktex/data/miktex/log/pdflatex.log"
                try:
                    tex_detail = log.read_text(encoding="utf-8", errors="replace")[-2000:]
                except OSError:
                    tex_detail = ""
                if tex_detail:
                    detail += "\nMiKTeX: " + tex_detail
            raise OSError(f"Contained preview failed ({code.value}): {detail}")
        return output.data(), job.peak_job_memory_bytes()
