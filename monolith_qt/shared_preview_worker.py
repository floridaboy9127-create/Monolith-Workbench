"""One offline document operand; all document and renderer work stays here."""

import faulthandler
import hashlib
import json
from pathlib import Path
import secrets
import stat
import sys
import time

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from monolith_core import AsyncLatexCompiler, CompilerProxy, Document, DocumentResourcePolicy, models, theme
from monolith_core.asset_repository import AssetRepository
from monolith_core.doc_store import read_json_bounded, write_json_atomic
from monolith_core.models import DraftBuffer
from monolith_core.project_package import load_package, looks_like_package, write_package
from monolith_core.protected_edits import apply_protected_edits, fields_for_document
from monolith_core.protected_project import (MAX_BASE_BYTES, MAX_ENVELOPE_BYTES,
                                             is_protected_project, read_protected)
from monolith_core.resumable import PARK
from monolith_core.visual_diff import source_lines
from monolith_core.windows_tex_runtime import ordinary_entry
from . import page_view
from .block_render_cache import BlockRenderCache
from .shared_preview_wire import (MAX_BUNDLE_BYTES, MAX_DIMENSION, MAX_PAGES,
                                  MAX_SOURCE_REPLY, decode_canvas_theme, encode)
from .theme_runtime import PAGE_VIEW_COLOR_ALIASES, rebind_color_globals
from .visual_diff_preview import PreviewVersion


_DOCUMENT_LIMITS = DocumentResourcePolicy(
    max_file_bytes=MAX_BASE_BYTES, max_pages=MAX_PAGES, max_total_glyphs=250_000,
    max_raw_source_chars=512 * 1024, max_structure_nodes=1_500_000,
    max_assets=512, max_asset_bytes=16 * 1024 * 1024,
    max_total_embedded_asset_bytes=64 * 1024 * 1024,
)


def _read_document(request, repository, root):
    path = Path(request["path"])
    expected = request["size"]
    if type(expected) is not int or not 0 < expected <= MAX_ENVELOPE_BYTES:
        raise ValueError("The staged revision has an unsupported size.")
    with path.open("rb") as file:
        if path.stat().st_size != expected or hashlib.file_digest(file, "sha256").hexdigest() != request["sha256"]:
            raise ValueError("The staged revision changed before preview.")
    sealed = is_protected_project(path)
    if sealed != request.get("protected", False):
        raise ValueError("The staged input is not the expected project format.")
    protected = read_protected(path) if sealed else None
    if protected is not None:
        path = root / "verified-base.bin"
        path.write_bytes(protected.base)
    elif expected > MAX_BASE_BYTES:
        raise ValueError("The staged revision has an unsupported size.")
    packaged = looks_like_package(path)
    if packaged:
        payload, assets = load_package(path, repository, resource_policy=_DOCUMENT_LIMITS)
        document = Document.from_dict(payload, resource_policy=_DOCUMENT_LIMITS)
        for asset in assets:
            document.asset_manifest.add(asset)
    else:
        payload = read_json_bounded(path, max_bytes=_DOCUMENT_LIMITS.max_file_bytes)
        document = Document.from_dict(payload, resource_policy=_DOCUMENT_LIMITS)
        if document.asset_manifest.assets():
            raise ValueError("This legacy revision refers to assets it does not include.")
    return document, protected, packaged


def _scratch_factory(root):
    def allocate(*, prefix, dir=None):
        parent = root if dir is None else Path(dir)
        if dir is not None and sys.platform != "win32":
            parent = parent.resolve(strict=True)
        if not parent.is_relative_to(root) or ".." in parent.parts:
            raise ValueError("Preview compiler workspace escaped its job.")
        if sys.platform == "win32":
            path = root
            for part in parent.relative_to(root).parts:
                path /= part
                ordinary_entry(path, stat.S_ISDIR)
        child = parent / (prefix + secrets.token_hex(12))
        child.mkdir()
        return str(child)
    return allocate


def _step_until(app, ready, deadline):
    while not ready():
        if time.monotonic() >= deadline:
            raise TimeoutError("The contained preview did not settle.")
        app.processEvents()
        time.sleep(0.005)


def render(request, root):
    mode, page = request["mode"], request["page"]
    if (mode not in ("source", "canvas", "pdf", "bundle", "edit_fields", "export_pdf", "native_revision")
            or type(page) is not int or not 0 <= page < MAX_PAGES):
        raise ValueError("Invalid preview mode or page.")
    if mode not in ("canvas", "pdf") and page != 0:
        raise ValueError("This operation does not take a page index.")
    if "canvas_theme" in request:
        if mode != "canvas":
            raise ValueError("Only a document preview takes a canvas theme.")
        studio, accent, canvas, contrast, brightness, high_contrast = decode_canvas_theme(request["canvas_theme"])
        theme.set_active_studio(studio)
        theme.set_active_theme(accent)
        theme.set_active_canvas_mode(canvas)
        theme.set_active_accessibility(contrast, brightness, high_contrast)
        models.refresh_runtime_colors()
        rebind_color_globals(vars(page_view), PAGE_VIEW_COLOR_ALIASES)
    repository = AssetRepository(root / "assets")
    document, protected, packaged = _read_document(request, repository, root)
    header = {"mode": mode, "page": page}
    if mode in ("edit_fields", "native_revision") and protected is None:
        raise ValueError("Open a protected working copy for this operation.")
    if protected is not None and (mode == "edit_fields" or protected.edits):
        fields = fields_for_document(document)
        edits = dict(protected.edits)
        apply_protected_edits(document, fields, edits, _DOCUMENT_LIMITS)
        if mode == "edit_fields":
            reply = encode({**header, "fields": [field.public(edits) for field in fields]})
            if len(reply) > MAX_SOURCE_REPLY:
                raise ValueError("The editable sections exceed the protected preview limit.")
            return reply
    if mode == "native_revision":
        if not protected.edits:
            return encode(header, protected.base)
        path = root / "published.mono"
        payload = document.to_dict()
        if packaged:
            write_package(path, payload, document.asset_manifest, repository.open_blob, created_by="Monolith")
        else:
            write_json_atomic(path, payload)
        with path.open("rb") as stream:
            native = stream.read(MAX_BASE_BYTES + 1)
        if not 0 < len(native) <= MAX_BASE_BYTES:
            raise ValueError("The edited revision exceeds the native revision limit.")
        return encode(header, native)
    if mode == "source":
        reply = encode({**header, "lines": source_lines(document.to_dict())})
        if len(reply) > MAX_SOURCE_REPLY:
            raise ValueError("The source view exceeds the shared preview limit.")
        return reply

    app = QApplication([])
    allocate = _scratch_factory(root)
    compilers = []

    def new_compiler():
        compiler = AsyncLatexCompiler(workspace_factory=allocate)
        compilers.append(compiler)
        return compiler

    def block_cache(repaint, measured):
        return BlockRenderCache(repaint=repaint, on_measured=measured,
                                proxy=CompilerProxy(new_compiler(), DraftBuffer()))

    version = PreviewVersion(document, repository, block_cache_factory=block_cache)
    deadline = time.monotonic() + 105
    try:
        view = version.canvas(None, lambda: None)
        if mode in ("pdf", "bundle", "export_pdf"):
            result = []
            version.build(str(root / "preview.pdf"), None, new_compiler(),
                          lambda _version, error: result.append(error), source_bundle=mode == "bundle")
            _step_until(app, lambda: bool(result), deadline)
            if result[0] or version.pdf is None:
                raise ValueError(result[0] or "The compiler produced no preview.")
            if mode == "export_pdf" and version.warning:
                raise ValueError(f"Could not export a complete PDF. {version.warning}")
            if mode in ("bundle", "export_pdf"):
                target = root / "Monolith compile" / "preview-source.zip" if mode == "bundle" else Path(version.pdf)
                with target.open("rb") as stream:
                    payload = stream.read(MAX_BUNDLE_BYTES + 1)
                if not 0 < len(payload) <= MAX_BUNDLE_BYTES:
                    raise ValueError("The contained output exceeds the export limit.")
                return encode(header, payload)
        else:
            for step in version.prepare_canvas():
                app.processEvents()
                if step is PARK and version.pump is not None:
                    _step_until(app, lambda: not version.pump.pending(), deadline)
                if time.monotonic() >= deadline:
                    raise TimeoutError("The contained layout did not settle.")
        count = version.count(mode == "pdf")
        pixels, width, height = b"", 0, 0
        if page < count:
            image = version.image(mode == "pdf", page)
            if mode == "canvas":
                # The first paint requests any native assets or LaTeX blocks.
                # Paint again after those background requests have settled.
                while view.preview_inputs_pending():
                    _step_until(app, lambda: not view.preview_inputs_pending(), deadline)
                    image = version.image(False, page)
                if view.preview_inputs_failed():
                    version.warning = "One or more shared assets could not be rendered."
            image = image.convertToFormat(QImage.Format.Format_RGBA8888)
            width, height = image.width(), image.height()
            if not 1 <= width <= MAX_DIMENSION or not 1 <= height <= MAX_DIMENSION:
                raise ValueError("This shared page exceeds the preview pixel limit.")
            if image.bytesPerLine() != width * 4:
                raise ValueError("The shared preview has an unsupported pixel layout.")
            pixels = bytes(image.constBits())
        return encode({**header, "pages": count, "width": width, "height": height,
                       "warning": version.warning}, pixels)
    finally:
        version.close()
        for compiler in compilers:
            compiler.shutdown()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def main():
    try:
        faulthandler.enable(file=sys.stderr, all_threads=True)
        raw = sys.stdin.buffer.readline(16_385)
        if len(raw) > 16_384 or not raw.endswith(b"\n"):
            raise ValueError("Invalid preview request framing.")
        request = json.loads(raw)
        root = Path.cwd()
        if sys.platform == "win32":
            # The broker already supplies the canonical working directory. LPAC
            # can access it without having permission to resolve its ancestors.
            ordinary_entry(root, stat.S_ISDIR)
        else:
            root = root.resolve(strict=True)
        response = render(request, root)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, RecursionError) as exc:
        print(str(exc)[:700], file=sys.stderr, flush=True)
        return 1
    sys.stdout.buffer.write(response)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
