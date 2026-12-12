"""Contained Linux client for optional LaTeX reference builds.

The desktop process never runs TeX directly.  It copies the selected package
to a private, read-only input directory and asks the dedicated frozen worker to
build it through :func:`preview_sandbox_linux.run_linux_preview`.  That shared
launcher supplies the bubblewrap namespaces, cgroup-v2 memory/PID limits,
network isolation, capability drop, read-only runtime mounts and bounded pipe
capture already used by Monolith's Linux preview worker.
"""

from pathlib import Path
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import uuid

from .preview_sandbox_linux import run_linux_preview


_CONTROL_LIMIT = 256 * 1024
_COPY_CHUNK = 1024 * 1024
# ``run_linux_preview`` gives the worker a 160 MiB tmpfs.  Leave headroom for
# interpreter state and TeX scratch files, and keep replies comfortably below
# the launcher's 768 MiB cgroup memory ceiling.
_LINUX_MAX_ARTIFACT_BYTES = 96 * 1024 * 1024
_LINUX_MAX_BUILD_BYTES = 144 * 1024 * 1024


class LinuxBuildCancelled(InterruptedError):
    """The caller cancelled before or during the contained build."""


class LinuxBuildUnavailable(RuntimeError):
    """The installed Linux containment or worker cannot be used safely."""


class LinuxBuildProtocolError(RuntimeError):
    """The contained worker returned an invalid or unbound response."""


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("ascii")


def _checkpoint(cancelled, deadline):
    if cancelled is not None and cancelled():
        raise LinuxBuildCancelled("the reference build was cancelled")
    if time.monotonic() >= deadline:
        raise TimeoutError("the whole build deadline expired")


def _limits_dict(limits):
    return {name: getattr(limits, name) for name in limits.__slots__
            if name != "_frozen"}


def _resolve_worker():
    """Return the immutable worker executable and its collection directory."""
    application = Path(sys.executable).resolve(strict=True)
    application_root = application.parent
    worker_root = application_root / "MonolithLatexBuildWorker"
    worker = worker_root / "MonolithLatexBuildWorker"
    try:
        worker = worker.resolve(strict=True)
        worker_root = worker_root.resolve(strict=True)
    except OSError as ex:
        raise LinuxBuildUnavailable(
            "the dedicated reference-build worker is not installed") from ex
    if (not worker.is_file() or worker.parent != worker_root
            or not os.access(worker, os.X_OK)):
        raise LinuxBuildUnavailable(
            "the dedicated reference-build worker is not executable")
    packaged_bwrap = application_root / "bwrap"
    bubblewrap = packaged_bwrap if packaged_bwrap.is_file() \
        else Path("/usr/bin/bwrap")
    try:
        bubblewrap = bubblewrap.resolve(strict=True)
    except OSError as ex:
        raise LinuxBuildUnavailable("bubblewrap is not installed") from ex
    return worker, worker_root, bubblewrap


def _stage_package(source_path, input_root, *, max_bytes, cancelled, deadline):
    """Copy one stable regular file and return ``(size, sha256)``."""
    destination = Path(input_root) / "package.zip"
    digest = hashlib.sha256()
    observed = 0
    try:
        source = open(source_path, "rb")
    except OSError as ex:
        raise LinuxBuildUnavailable(
            "the source package cannot be opened: %s" % ex) from ex
    with source:
        before = os.fstat(source.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_size < 0
                or before.st_size > max_bytes):
            raise LinuxBuildProtocolError(
                "the source package exceeds the contained build limit")
        with open(destination, "xb") as sink:
            os.chmod(destination, 0o600)
            while True:
                _checkpoint(cancelled, deadline)
                chunk = source.read(_COPY_CHUNK)
                if not chunk:
                    break
                observed += len(chunk)
                if observed > before.st_size or observed > max_bytes:
                    raise LinuxBuildProtocolError(
                        "the source package changed while being staged")
                sink.write(chunk)
                digest.update(chunk)
            sink.flush()
            os.fsync(sink.fileno())
        after = os.fstat(source.fileno())
        identity_before = (before.st_dev, before.st_ino, before.st_size,
                           before.st_mtime_ns)
        identity_after = (after.st_dev, after.st_ino, after.st_size,
                          after.st_mtime_ns)
        if observed != before.st_size or identity_before != identity_after:
            raise LinuxBuildProtocolError(
                "the source package changed while being staged")
    return observed, digest.hexdigest()


def _parse_response(data, *, request_id, package_sha256, policy):
    if not isinstance(data, bytes) or len(data) < 4:
        raise LinuxBuildProtocolError("the contained worker returned no frame")
    control_bytes = int.from_bytes(data[:4], "little")
    if control_bytes <= 0 or control_bytes > _CONTROL_LIMIT:
        raise LinuxBuildProtocolError(
            "the contained worker control length is invalid")
    end = 4 + control_bytes
    if end > len(data):
        raise LinuxBuildProtocolError(
            "the contained worker control frame is truncated")
    control_data = data[4:end]
    try:
        response = json.loads(control_data.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as ex:
        raise LinuxBuildProtocolError(
            "the contained worker control frame is invalid") from ex
    if (not isinstance(response, dict)
            or _canonical_json(response) != control_data):
        raise LinuxBuildProtocolError(
            "the contained worker control frame is not canonical")
    required = {
        "aux_bytes", "aux_sha256", "evidence", "package_sha256",
        "pdf_bytes", "pdf_sha256", "request_id",
    }
    if set(response) != required:
        raise LinuxBuildProtocolError(
            "the contained worker response has unexpected fields")
    if (response["request_id"] != request_id
            or response["package_sha256"] != package_sha256):
        raise LinuxBuildProtocolError(
            "the contained worker response is not bound to this request")
    pdf_bytes = response["pdf_bytes"]
    aux_bytes = response["aux_bytes"]
    if (type(pdf_bytes) is not int or type(aux_bytes) is not int
            or pdf_bytes < 0 or aux_bytes < 0
            or pdf_bytes > policy.max_artifact_bytes
            or aux_bytes > policy.max_artifact_bytes
            or pdf_bytes + aux_bytes > policy.max_build_bytes
            or end + pdf_bytes + aux_bytes != len(data)):
        raise LinuxBuildProtocolError(
            "the contained worker artifact lengths are invalid")
    pdf = data[end:end + pdf_bytes]
    aux = data[end + pdf_bytes:]
    for name, value in (("pdf", pdf), ("aux", aux)):
        expected = response[name + "_sha256"]
        if (not isinstance(expected, str) or len(expected) != 64
                or hashlib.sha256(value).hexdigest() != expected):
            raise LinuxBuildProtocolError(
                "the contained worker %s digest is invalid" % name)
    if not isinstance(response["evidence"], dict):
        raise LinuxBuildProtocolError(
            "the contained worker evidence is invalid")
    return response["evidence"], (pdf or None), (aux or None)


def run_linux_contained_build(package_path, *, engine, policy, limits,
                              corrections, whole_deadline, cancelled=None):
    """Run one Linux reference build inside the shipped OS boundary."""
    if sys.platform != "linux":
        raise LinuxBuildUnavailable(
            "the Linux reference-build boundary is unavailable")
    _checkpoint(cancelled, whole_deadline)
    worker, runtime, bubblewrap = _resolve_worker()
    policy_data = policy.to_dict()
    policy_data["max_artifact_bytes"] = min(
        policy_data["max_artifact_bytes"], _LINUX_MAX_ARTIFACT_BYTES)
    policy_data["max_build_bytes"] = min(
        policy_data["max_build_bytes"], _LINUX_MAX_BUILD_BYTES)
    if policy_data["max_artifact_bytes"] > policy_data["max_build_bytes"]:
        policy_data["max_artifact_bytes"] = policy_data["max_build_bytes"]

    input_root = tempfile.mkdtemp(prefix="monolith-linux-build-input-")
    try:
        package_bytes, package_sha256 = _stage_package(
            package_path, input_root,
            max_bytes=policy_data["max_build_bytes"], cancelled=cancelled,
            deadline=whole_deadline)
        _checkpoint(cancelled, whole_deadline)
        remaining = whole_deadline - time.monotonic()
        if remaining <= 0.0:
            raise TimeoutError("the whole build deadline expired")
        request_id = str(uuid.uuid4())
        request = _canonical_json({
            "corrections": [entry.to_dict() for entry in corrections],
            "engine": engine,
            "limits": _limits_dict(limits),
            "package_bytes": package_bytes,
            "package_sha256": package_sha256,
            "policy": policy_data,
            "request_id": request_id,
            "timeout_ms": max(1, int(remaining * 1000.0)),
        })
        reply_limit = (4 + _CONTROL_LIMIT
                       + 2 * policy_data["max_artifact_bytes"])
        try:
            output = run_linux_preview(
                [str(worker), "--linux-contained"], runtime=runtime,
                input_directory=input_root, request=request,
                max_reply_bytes=reply_limit, timeout_s=remaining,
                cancelled=cancelled or (lambda: False),
                bubblewrap=str(bubblewrap))
        except InterruptedError as ex:
            raise LinuxBuildCancelled(
                "the reference build was cancelled") from ex
        except TimeoutError:
            raise
        except (OSError, ValueError) as ex:
            raise LinuxBuildUnavailable(
                "the contained Linux worker failed: %s" % str(ex)[:300]) \
                from ex
        return _parse_response(
            output, request_id=request_id, package_sha256=package_sha256,
            policy=type(policy)(**policy_data))
    finally:
        shutil.rmtree(input_root, ignore_errors=True)


__all__ = [
    "LinuxBuildCancelled", "LinuxBuildProtocolError",
    "LinuxBuildUnavailable", "run_linux_contained_build",
]

