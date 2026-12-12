"""Broker one verified operand; this side never opens the native document."""

from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
import json
import os
from pathlib import Path
import sys
import threading

from monolith_core.worker_supervisor import project_root, worker_command
from .preview_workspace import allocate_preview_directory
from .protected_copy_store import ProtectedOperand
from .shared_preview_wire import (MAX_BUNDLE_REPLY, MAX_NATIVE_REPLY, MAX_RASTER_REPLY,
                                  MAX_SOURCE_REPLY, capture_canvas_theme, decode)


_MODULE = "monolith_qt.shared_preview_worker"
_SOURCE_PACKAGES = ("monolith_core", "monolith_qt")
_WINDOWS_LAUNCH = threading.Lock()
_WINDOWS_PREVIEW_WORKERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="preview")
_SOURCE_BOOTSTRAP = (
    "import runpy,sys;"
    "root=sys.argv.pop(1);module=sys.argv.pop(1);"
    "sys.path.insert(0,root);"
    "runpy.run_module(module,run_name='__main__')"
)


def _source_worker_command(source_argument):
    """Launch one reviewed module from a read-only source mount.

    ``-I`` excludes the current directory, user site, and Python environment
    variables.  The broker supplies the one source root explicitly; ``-B``
    keeps the disposable worker from trying to write bytecode beside it.
    """
    return [sys.executable, "-I", "-B", "-c", _SOURCE_BOOTSTRAP,
            str(source_argument), _MODULE]


def _source_roots(source_root):
    """Return only recursively readable package and interpreter roots.

    The project root is a Python search directory, but it is not a source
    payload.  Granting an inheritable ACL there would also expose and traverse
    sibling release payloads such as ``tools/PreviewMiKTeX-v2``.  Its
    non-inheriting search permission is supplied separately to the Windows
    broker; the two reviewed Monolith packages are the only project children
    that need recursive read access.
    """
    source_root = Path(source_root).resolve(strict=True)
    if not source_root.is_dir() or source_root.parent == source_root:
        raise OSError("The source preview Python runtime is unavailable.")
    roots = []
    for name in _SOURCE_PACKAGES:
        path = (source_root / name).resolve(strict=True)
        if not path.is_dir() or path.parent != source_root:
            raise OSError("The source preview Python runtime is unavailable.")
        roots.append(path)
    for value in (sys.prefix, sys.base_prefix):
        path = Path(value).resolve(strict=True)
        if not path.is_dir() or path.parent == path:
            raise OSError("The source preview Python runtime is unavailable.")
        if path not in roots:
            roots.append(path)
    return tuple(roots)


def _find_pdflatex(directory):
    names = ("pdflatex.exe",) if os.name == "nt" else ("pdflatex",)
    directory = Path(directory)
    candidates = [directory / name for name in names]
    candidates += [directory / "miktex/bin/x64" / name for name in names]
    candidates += [directory / "texmfs/install/miktex/bin/x64" / name for name in names]
    candidates += [directory / "tools/PreviewMiKTeX-v2/texmfs/install/miktex/bin/x64" / name
                   for name in names]
    return next((candidate.resolve(strict=True) for candidate in candidates
                 if candidate.is_file()), None)


def _tex_install_root(executable, configured=None):
    """Return the smallest recognizable MiKTeX tree containing ``executable``."""
    executable = Path(executable).resolve(strict=True)
    if configured is not None:
        configured = Path(configured).resolve(strict=True)
        if configured.is_file():
            configured = configured.parent
        if configured.is_dir() and executable.is_relative_to(configured):
            if ((configured / "monolith-tex-seed-v2").is_dir()
                    and (configured / "texmfs/install").is_dir()):
                return configured
            # Keep an explicit bin-directory setting narrow when it really is
            # self-contained; otherwise the recognizable ancestor below also
            # includes the distribution's read-only package tree.
            if (configured / executable.name).is_file():
                for parent in (configured, *configured.parents[:6]):
                    if ((parent / "miktex").is_dir() and (parent / "tex").is_dir()) \
                            or (parent / "texmfs/install").is_dir():
                        return parent.resolve(strict=True)
    for parent in (executable.parent, *executable.parents[1:7]):
        if ((parent / "miktex").is_dir() and (parent / "tex").is_dir()) \
                or (parent / "texmfs/install").is_dir():
            return parent.resolve(strict=True)
    return None


def _source_tex_runtime(configured=None):
    """Resolve a reviewed private MiKTeX without granting access outside it."""
    setting = configured or os.environ.get("MONOLITH_PREVIEW_MIKTEX")
    executable = None
    if setting:
        path = Path(setting).expanduser()
        executable = path.resolve(strict=True) if path.is_file() else _find_pdflatex(path)
    else:
        local = Path(project_root()) / "tools" / "PreviewMiKTeX-v2"
        if local.is_dir():
            setting = str(local)
            executable = _find_pdflatex(local)
    root = _tex_install_root(executable, setting) if executable is not None else None
    private = (root is not None and (root / "monolith-tex-seed-v2").is_dir()
               and executable is not None
               and executable.parent == root / "texmfs/install/miktex/bin/x64")
    if (executable is None or root is None or not executable.is_relative_to(root)
            or not private):
        raise OSError(
            "Source-build shared rendering could not find Monolith's bundled "
            "preview runtime. Extract the complete Windows desktop bundle as "
            "one unit so tools/PreviewMiKTeX-v2 is beside monolith_core and "
            "monolith_qt. To repair an existing extraction, place the standalone "
            "runtime payload at that same path, or set MONOLITH_PREVIEW_MIKTEX "
            "to the exact PreviewMiKTeX-v2 folder.")
    return root, executable.parent


def read_preview(revision, mode, page, cancelled):
    source_root = None
    if getattr(sys, "frozen", False):
        argv = worker_command(_MODULE)
    else:
        source_root = Path(project_root()).resolve(strict=True)
        source_argument = "/source" if sys.platform == "linux" else source_root
        argv = _source_worker_command(source_argument)
    return _read_preview(argv, revision, mode, page, cancelled, source_root=source_root)


def read_windows_previews(revisions, mode, page, cancelled):
    if os.name != "nt" or not getattr(sys, "frozen", False):
        raise OSError("Optimized previews require the packaged Windows worker.")
    return _read_windows_previews(worker_command(_MODULE), revisions, mode, page, cancelled)


def _read_windows_previews(argv, revisions, mode, page, cancelled, *, tex_runtime=None):
    """Run up to two independent Windows jobs with the same read-only runtime."""
    if os.name != "nt" or not 1 <= len(revisions) <= 2:
        raise ValueError("Windows comparison requires one or two shared revisions.")
    if mode not in ("source", "canvas", "pdf"):
        raise ValueError("This operation does not use optimized comparison previews.")
    if cancelled():
        raise InterruptedError("Preview cancelled")
    root = Path(argv[0]).resolve(strict=True).parent
    paths = tuple(revision.path.resolve(strict=True) for revision in revisions)
    if any(path.is_relative_to(root) for path in paths):
        raise ValueError("Comparison data cannot be stored inside the preview runtime.")
    if len(paths) == 2:
        if paths[0] == paths[1]:
            if revisions[0].manifest != revisions[1].manifest or type(revisions[0]) is not type(revisions[1]):
                raise ValueError("Comparison metadata disagrees for the same staged file.")
            first = _read_windows_previews(argv, revisions[:1], mode, page, cancelled, tex_runtime=tex_runtime)[0]
            return [first, first]
        if paths[0].parent.is_relative_to(paths[1].parent) or paths[1].parent.is_relative_to(paths[0].parent):
            raise ValueError("Comparison operands require separate preview folders.")

    stop = threading.Event()
    canvas_theme = capture_canvas_theme() if mode == "canvas" else None

    def job(revision):
        return _read_preview(argv, revision, mode, page, lambda: stop.is_set() or cancelled(),
                             tex_runtime=tex_runtime, parallel=True, canvas_theme=canvas_theme)

    futures = []
    try:
        for revision in revisions:
            futures.append(_WINDOWS_PREVIEW_WORKERS.submit(job, revision))
        done, _ = wait(futures, return_when=FIRST_EXCEPTION)
        for future in futures:
            if future in done:
                future.result()
        return [future.result() for future in futures]
    finally:
        stop.set()
        wait(futures)


def _read_preview(argv, revision, mode, page, cancelled, *, bubblewrap=None, tex_runtime=None,
                  parallel=False, canvas_theme=None, source_root=None):
    source = revision.path.resolve(strict=True)
    text_mode = mode in ("source", "edit_fields")
    needs_tex = not text_mode and mode != "native_revision"
    max_reply = (MAX_SOURCE_REPLY if text_mode else MAX_NATIVE_REPLY
                 if mode == "native_revision" else MAX_BUNDLE_REPLY
                 if mode in ("bundle", "export_pdf") else MAX_RASTER_REPLY)
    presentation = ({"canvas_theme": canvas_theme if canvas_theme is not None else capture_canvas_theme()}
                    if mode == "canvas" else {})

    def request(path):
        return json.dumps({"mode": mode, "page": page, "path": str(path),
                           "size": revision.manifest.byte_length,
                           "sha256": revision.manifest.sha256,
                           "protected": isinstance(revision, ProtectedOperand),
                           **presentation}, allow_nan=False).encode("utf-8") + b"\n"

    if sys.platform == "linux":
        from monolith_core.preview_sandbox_linux import run_linux_preview

        runtime = (Path(sys.prefix).resolve(strict=True) if source_root is not None
                   else Path(argv[0]).resolve(strict=True).parent)
        packaged_bwrap = runtime / "bwrap"
        launcher = bubblewrap or (packaged_bwrap if packaged_bwrap.is_file() else "/usr/bin/bwrap")
        output = run_linux_preview(argv, runtime=runtime, input_directory=source.parent,
                                   source_directory=source_root,
                                   request=request("/input/" + source.name), max_reply_bytes=max_reply,
                                   timeout_s=120, cancelled=cancelled,
                                   bubblewrap=launcher)
    elif os.name == "nt":
        from monolith_core.preview_sandbox_windows import run_windows_preview
        from monolith_core.windows_tex_runtime import ENGINE, TOOLS

        runtime = Path(argv[0]).absolute().parent
        if source.is_relative_to(runtime) or revision.path.absolute().is_relative_to(runtime):
            raise ValueError("Preview data cannot be stored inside the installed runtime.")
        engine = None
        tex_root = None
        read_only = [source.parent]
        if needs_tex:
            if source_root is None:
                if tex_runtime is not None and Path(tex_runtime).absolute() != runtime / TOOLS:
                    raise ValueError("Shared previews require the installed private TeX runtime.")
                engine = runtime / ENGINE
            else:
                tex_root, engine = _source_tex_runtime(tex_runtime)
                read_only.append(tex_root)
        if source_root is not None:
            read_only.extend(_source_roots(source_root))
        if not parallel:
            while not _WINDOWS_LAUNCH.acquire(timeout=0.05):
                if cancelled():
                    raise InterruptedError("Preview cancelled")
        try:
            owner, directory = allocate_preview_directory("monolith-preview-job-")
            with owner:
                output, _peak = run_windows_preview(
                    argv, runtime=runtime, scratch=directory.resolve(strict=True), tex_bin=engine,
                    tex_root=tex_root,
                    read_only=tuple(dict.fromkeys(read_only)),
                    search=(source_root,) if source_root is not None else (),
                    request=request(source),
                    max_reply_bytes=max_reply, timeout_s=120, cancelled=cancelled)
        finally:
            if not parallel:
                _WINDOWS_LAUNCH.release()
    else:
        raise OSError("Shared previews are not available on this platform.")
    return decode(output, mode, page)
