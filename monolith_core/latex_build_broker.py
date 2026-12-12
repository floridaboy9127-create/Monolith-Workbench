"""Fail-closed client for the installed Windows reference-build broker.

This module is deliberately an unprivileged Core leaf.  It knows the bounded
wire contract, not virtual disks, services, AppContainers, Job Objects, TeX
commands, or Qt.  The broker accepts package bytes rather than a caller-owned
path, so the privileged process cannot become an arbitrary-file deputy.
"""

import ctypes
from ctypes import wintypes
import hashlib
import json
import math
import os
import struct
import time
import uuid

from .latex_project import IntakeCancelled


PROTOCOL_VERSION = 1
POLICY_VERSION = 1
PIPE_PATH = r"\\.\pipe\Monolith.BuildBroker.v1"
MAX_CONTROL_BYTES = 256 * 1024
_IO_CHUNK = 1024 * 1024
_POLL_SECONDS = 0.05
_CONNECT_TIMEOUT_SECONDS = 2.0

if os.name == "nt":
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.PeekNamedPipe.argtypes = (
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID)
    _KERNEL32.PeekNamedPipe.restype = wintypes.BOOL
else:
    _KERNEL32 = None


class BrokerUnavailable(RuntimeError):
    """The required installed broker cannot be used safely."""


class BrokerConnectionUnavailable(BrokerUnavailable):
    """No connection to the fixed installed-broker pipe could be opened.

    This narrow subtype is the only broker failure for which the Windows beta
    may use its bounded, non-privileged compatibility path.  A disconnect
    after the pipe opens, a rejected request, or a malformed response remains
    fail-closed and is deliberately *not* this exception.
    """


class BrokerProtocolError(RuntimeError):
    """The broker violated or rejected the authenticated wire contract."""


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("ascii")


def _write_all(stream, data):
    view = memoryview(data)
    while view:
        written = stream.write(view)
        if written is None:
            written = 0
        if type(written) is not int or written <= 0 or written > len(view):
            raise BrokerProtocolError("the broker pipe stopped accepting data")
        view = view[written:]


def _write_frame(stream, value):
    payload = _canonical_json(value)
    if len(payload) > MAX_CONTROL_BYTES:
        raise BrokerProtocolError("a broker control frame exceeds its limit")
    _write_all(stream, struct.pack("<I", len(payload)))
    _write_all(stream, payload)


def _checkpoint(cancelled, deadline):
    if cancelled is not None and cancelled():
        raise IntakeCancelled("the reference build was cancelled")
    if time.monotonic() >= deadline:
        raise TimeoutError("the whole build deadline expired")


def _pipe_available(stream):
    """Return available bytes, or None when polling is unsupported."""
    if os.name != "nt":
        return None
    try:
        import msvcrt
        handle = msvcrt.get_osfhandle(stream.fileno())
    except (ImportError, OSError, ValueError):
        return None
    available = wintypes.DWORD()
    ok = _KERNEL32.PeekNamedPipe(
        wintypes.HANDLE(handle), None, 0, None,
        ctypes.byref(available), None)
    if not ok:
        error = ctypes.get_last_error()
        raise BrokerUnavailable("the build broker disconnected (Windows error "
                                "%d)" % error)
    return int(available.value)


def _read_exact(stream, count, *, cancelled=None, deadline=None):
    if type(count) is not int or count < 0:
        raise BrokerProtocolError("an invalid broker byte count was received")
    chunks = []
    remaining = count
    while remaining:
        if deadline is not None:
            _checkpoint(cancelled, deadline)
            available = _pipe_available(stream)
            if available == 0:
                time.sleep(min(_POLL_SECONDS,
                               max(0.0, deadline - time.monotonic())))
                continue
            amount = min(remaining, _IO_CHUNK,
                         available if available is not None else remaining)
        else:
            amount = min(remaining, _IO_CHUNK)
        chunk = stream.read(amount)
        if not chunk:
            raise BrokerUnavailable("the build broker closed its pipe early")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_frame(stream, *, cancelled=None, deadline=None):
    header = _read_exact(stream, 4, cancelled=cancelled, deadline=deadline)
    length = struct.unpack("<I", header)[0]
    if length == 0 or length > MAX_CONTROL_BYTES:
        raise BrokerProtocolError("the broker control-frame length is invalid")
    payload = _read_exact(stream, length, cancelled=cancelled,
                          deadline=deadline)
    try:
        value = json.loads(payload.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as ex:
        raise BrokerProtocolError("the broker returned invalid canonical JSON") \
            from ex
    if not isinstance(value, dict):
        raise BrokerProtocolError("the broker control frame is not an object")
    if _canonical_json(value) != payload:
        raise BrokerProtocolError("the broker control frame is not canonical")
    return value


def _policy_dict(policy):
    return {name: getattr(policy, name) for name in policy.__slots__}


def _limits_dict(limits):
    return {name: getattr(limits, name) for name in limits.__slots__
            if name != "_frozen"}


def _expect_keys(value, required, name):
    if set(value) != set(required):
        raise BrokerProtocolError("%s has unexpected fields" % name)


def _open_pipe(deadline, cancelled):
    if os.name != "nt":
        raise BrokerConnectionUnavailable(
            "the Windows build broker is unavailable on this platform")
    connect_deadline = min(deadline, time.monotonic() + _CONNECT_TIMEOUT_SECONDS)
    last_error = None
    while True:
        _checkpoint(cancelled, connect_deadline)
        try:
            return open(PIPE_PATH, "r+b", buffering=0)
        except OSError as ex:
            last_error = ex
            if time.monotonic() + _POLL_SECONDS >= connect_deadline:
                break
            time.sleep(_POLL_SECONDS)
    raise BrokerConnectionUnavailable(
        "the installed build broker is unavailable: %s" % last_error)


def run_brokered_build(package_path, *, engine, policy, limits, corrections,
                       whole_deadline, cancelled=None, connector=None):
    """Return ``(evidence_dict, pdf_bytes, aux_bytes)`` from the broker.

    ``connector`` is an injected test seam.  Production always opens the
    fixed local named pipe and has no local-process fallback.
    """
    _checkpoint(cancelled, whole_deadline)
    request_id = str(uuid.uuid4())
    client_nonce = os.urandom(32).hex()
    try:
        package = open(package_path, "rb")
    except OSError as ex:
        raise OSError("the source package cannot be opened: %s" % ex) from ex
    with package:
        before = os.fstat(package.fileno())
        if before.st_size < 0 or before.st_size > policy.max_build_bytes:
            raise BrokerProtocolError("the package exceeds the whole-build "
                                      "storage policy")
        digest = hashlib.sha256()
        observed = 0
        while True:
            _checkpoint(cancelled, whole_deadline)
            chunk = package.read(_IO_CHUNK)
            if not chunk:
                break
            observed += len(chunk)
            if observed > before.st_size:
                raise BrokerProtocolError("the package changed while hashing")
            digest.update(chunk)
        after = os.fstat(package.fileno())
        identity_before = (before.st_dev, before.st_ino, before.st_size,
                           before.st_mtime_ns)
        identity_after = (after.st_dev, after.st_ino, after.st_size,
                          after.st_mtime_ns)
        if observed != before.st_size or identity_before != identity_after:
            raise BrokerProtocolError("the package changed while hashing")
        package.seek(0)

        remaining = whole_deadline - time.monotonic()
        if not math.isfinite(remaining) or remaining <= 0.0:
            raise TimeoutError("the whole build deadline expired")
        timeout_ms = max(1, int(math.floor(remaining * 1000.0)))
        open_connection = connector or _open_pipe
        stream = open_connection(whole_deadline, cancelled)
        with stream:
            _write_frame(stream, {
                "client_nonce": client_nonce,
                "message": "hello",
                "protocol": PROTOCOL_VERSION,
            })
            hello = _read_frame(stream, cancelled=cancelled,
                                deadline=whole_deadline)
            _expect_keys(hello, ("message", "protocol", "server_nonce"),
                         "broker hello")
            if (hello["message"] != "hello" or
                    hello["protocol"] != PROTOCOL_VERSION or
                    not isinstance(hello["server_nonce"], str) or
                    len(hello["server_nonce"]) != 64):
                raise BrokerProtocolError("the broker hello is incompatible")
            request = {
                "client_nonce": client_nonce,
                "corrections": [entry.to_dict() for entry in corrections],
                "engine": engine,
                "limits": _limits_dict(limits),
                "message": "build",
                "package_bytes": observed,
                "package_sha256": digest.hexdigest(),
                "policy": _policy_dict(policy),
                "policy_version": POLICY_VERSION,
                "protocol": PROTOCOL_VERSION,
                "request_id": request_id,
                "server_nonce": hello["server_nonce"],
                "timeout_ms": timeout_ms,
            }
            _write_frame(stream, request)
            sent = 0
            while sent < observed:
                _checkpoint(cancelled, whole_deadline)
                chunk = package.read(min(_IO_CHUNK, observed - sent))
                if not chunk:
                    raise BrokerProtocolError("the package changed while "
                                              "being sent")
                _write_all(stream, chunk)
                sent += len(chunk)
            response = _read_frame(stream, cancelled=cancelled,
                                   deadline=whole_deadline)
            required = (
                "aux_bytes", "aux_sha256", "evidence", "message",
                "package_sha256", "pdf_bytes", "pdf_sha256", "protocol",
                "request_id", "status")
            _expect_keys(response, required, "broker response")
            if (response["message"] != "result" or
                    response["protocol"] != PROTOCOL_VERSION or
                    response["request_id"] != request_id or
                    response["package_sha256"] != digest.hexdigest()):
                raise BrokerProtocolError("the broker response is not bound "
                                          "to this request")
            if response["status"] != "ok":
                detail = response.get("evidence")
                if not isinstance(detail, str):
                    detail = "the broker rejected the build"
                raise BrokerProtocolError(detail[:300])
            pdf_size = response["pdf_bytes"]
            aux_size = response["aux_bytes"]
            if (type(pdf_size) is not int or type(aux_size) is not int or
                    pdf_size < 0 or aux_size < 0 or
                    pdf_size > policy.max_artifact_bytes or
                    aux_size > policy.max_artifact_bytes or
                    pdf_size + aux_size > policy.max_build_bytes):
                raise BrokerProtocolError("the broker artifact lengths exceed "
                                          "the negotiated policy")
            pdf = _read_exact(stream, pdf_size, cancelled=cancelled,
                              deadline=whole_deadline)
            aux = _read_exact(stream, aux_size, cancelled=cancelled,
                              deadline=whole_deadline)
            for name, data in (("pdf", pdf), ("aux", aux)):
                expected = response[name + "_sha256"]
                if (not isinstance(expected, str) or len(expected) != 64 or
                        hashlib.sha256(data).hexdigest() != expected):
                    raise BrokerProtocolError("the broker %s digest is invalid"
                                              % name)
            evidence = response["evidence"]
            if not isinstance(evidence, dict):
                raise BrokerProtocolError("the broker evidence is not an object")
            return evidence, (pdf if pdf else None), (aux if aux else None)


__all__ = [
    "BrokerConnectionUnavailable", "BrokerProtocolError",
    "BrokerUnavailable", "PIPE_PATH", "POLICY_VERSION", "PROTOCOL_VERSION",
    "run_brokered_build",
]
