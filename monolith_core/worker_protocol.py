"""monolith_core.worker_protocol -- the import worker's request/response format.

The supervisor (``worker_supervisor``) and the worker process
(``import_worker``) exchange exactly one request and one response, each a
single FRAME: an 8-byte big-endian unsigned length followed by that many bytes
of UTF-8 canonical JSON. The protocol is versioned
(``WORKER_PROTOCOL_VERSION``); a frame of any other version, kind or shape is
refused, never partially interpreted. Frames are bounded on read -- a declared
length above the caller's ceiling is refused before its payload is read, and a
frame that ends early, carries trailing bytes or is not a JSON object is
refused -- so a crashed, hung or hostile worker cannot hand the supervisor an
unbounded or ambiguous reply.

* :class:`WorkerRequest` -- the ``request_id`` (echoed back, so a stale or
  foreign reply is detected), the ``task`` name, its scalar ``params``, the one
  ``input_path`` the worker may read, and the transient ``limits`` the task
  runs under (``import_limits.ImportLimits``, sent field by field).
* :class:`WorkerResponse` -- the echoed ``request_id``, a ``status``
  (``ok`` / ``rejected`` / ``error``), the task's ``result`` object when ok,
  diagnostics (``import_report.ImportDiagnostic``) explaining a rejection or
  error, and the worker's own peak-memory and elapsed-time measurements.

Qt-free; depends on ``import_limits`` and ``import_report`` only.
"""

import json
import struct

from .import_limits import ImportLimits
from .import_report import (
    ImportDiagnostic,
    require_choice,
    require_keys,
    require_optional_int,
    require_text,
)
from .media_model import FrozenValue as _FrozenValue, require_int as _require_int


# 2: requests carry ImportLimits.max_latex_include_depth.
# 3: requests carry ImportLimits.max_macro_expansion_steps and
#    max_macro_expansion_chars.
# 4: requests carry ImportLimits.max_pdf_objects and max_pdf_annotations.
# 5: requests carry ImportLimits.max_pdf_stream_bytes, max_pdf_operators and
#    max_pdf_form_depth.
WORKER_PROTOCOL_VERSION = 5

FRAME_HEADER = struct.Struct(">Q")

# A request is small (a task name, a path, scalar parameters and the limits);
# this ceiling bounds the worker's read of it.
MAX_REQUEST_BYTES = 1024 * 1024

STATUS_OK = "ok"
STATUS_REJECTED = "rejected"
STATUS_ERROR = "error"
STATUSES = (STATUS_OK, STATUS_REJECTED, STATUS_ERROR)

# The ImportLimits fields a request carries: every public constructor field.
LIMIT_FIELDS = tuple(name for name in ImportLimits.__slots__
                     if not name.startswith("_"))


class WorkerProtocolError(ValueError):
    """A frame or message violated the worker protocol."""


# -- framing ------------------------------------------------------------------

def canonical_json(value):
    """``value`` as the canonical JSON a frame's payload is written in:
    sorted keys, no whitespace, UTF-8 (not ASCII-escaped), no NaN."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def encode_frame(message):
    """``message`` (a JSON object) as one frame: header + canonical JSON."""
    if not isinstance(message, dict):
        raise TypeError("a frame carries a JSON object, got %s"
                        % type(message).__name__)
    payload = canonical_json(message)
    return FRAME_HEADER.pack(len(payload)) + payload


def param_payload_bytes(name, value):
    """The bytes one more parameter ``name: value`` adds to the payload of a
    request that already carries parameters (:func:`canonical_json`): its
    key, the colon, its value and the comma before it. A JSON string's
    encoding is per character, so the bytes parameters add are the sum of
    each one's, whatever order the keys sort in."""
    return len(canonical_json(name)) + len(canonical_json(value)) + 2


def _decode_payload(payload):
    try:
        message = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as ex:
        raise WorkerProtocolError("frame payload is not UTF-8 JSON: %s" % ex)
    if not isinstance(message, dict):
        raise WorkerProtocolError("frame payload is not a JSON object")
    return message


def decode_frame(data, max_bytes):
    """The JSON object in ``data``, which must be exactly one frame whose
    payload is at most ``max_bytes`` long -- no more, no less."""
    if len(data) < FRAME_HEADER.size:
        raise WorkerProtocolError("frame is truncated before its header ends "
                                  "(%d bytes)" % len(data))
    (length,) = FRAME_HEADER.unpack_from(data)
    if length > max_bytes:
        raise WorkerProtocolError("frame declares %d payload bytes, above the "
                                  "%d-byte ceiling" % (length, max_bytes))
    body = data[FRAME_HEADER.size:]
    if len(body) != length:
        raise WorkerProtocolError("frame declares %d payload bytes but carries "
                                  "%d" % (length, len(body)))
    return _decode_payload(body)


def read_frame(stream, max_bytes):
    """Read exactly one frame from the binary ``stream`` and return its JSON
    object; a declared length above ``max_bytes`` is refused before the
    payload is read, and a stream that ends early is refused."""
    header = _read_exact(stream, FRAME_HEADER.size)
    (length,) = FRAME_HEADER.unpack(header)
    if length > max_bytes:
        raise WorkerProtocolError("frame declares %d payload bytes, above the "
                                  "%d-byte ceiling" % (length, max_bytes))
    return _decode_payload(_read_exact(stream, length))


def _read_exact(stream, size):
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise WorkerProtocolError("stream ended %d byte(s) short of the "
                                      "frame" % remaining)
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _require_version(data, name):
    version = data.get("protocol_version")
    if (isinstance(version, bool) or not isinstance(version, int)
            or version != WORKER_PROTOCOL_VERSION):
        raise WorkerProtocolError(
            "unsupported %s protocol_version %r (this build speaks %d)"
            % (name, version, WORKER_PROTOCOL_VERSION))


def _require_scalar_params(params, name):
    if not isinstance(params, dict):
        raise ValueError("%s must be a dict" % name)
    out = {}
    for key in sorted(params, key=str):
        require_text(key, "%s key" % name, allow_empty=False)
        value = params[key]
        if isinstance(value, bool) or value is None:
            out[key] = value
        elif isinstance(value, int):
            out[key] = value
        elif isinstance(value, str):
            out[key] = require_text(value, "%s[%r]" % (name, key))
        else:
            raise ValueError("%s[%r] must be a string, int, bool or null, got "
                             "%s" % (name, key, type(value).__name__))
    return out


def limits_to_dict(limits):
    """The ``ImportLimits`` a request carries, field by field."""
    if not isinstance(limits, ImportLimits):
        raise TypeError("limits must be an ImportLimits, got %s"
                        % type(limits).__name__)
    return {name: getattr(limits, name) for name in LIMIT_FIELDS}


def limits_from_dict(data):
    """Rebuild the ``ImportLimits`` a request carries; ``ImportLimits``
    validates every value."""
    require_keys(data, "WorkerRequest.limits", LIMIT_FIELDS)
    return ImportLimits(**{name: data[name] for name in LIMIT_FIELDS})


# -- messages -----------------------------------------------------------------

class WorkerRequest(_FrozenValue):
    """One task for the worker: what to run, on which single input file, with
    which parameters, under which budgets."""

    __slots__ = ("request_id", "task", "params", "input_path", "limits")

    KIND = "worker_request"

    def __init__(self, *, request_id, task, params, input_path, limits):
        self._set("request_id", require_text(request_id,
                                             "WorkerRequest.request_id",
                                             allow_empty=False))
        self._set("task", require_text(task, "WorkerRequest.task",
                                       allow_empty=False))
        self._set("params", tuple(sorted(_require_scalar_params(
            params, "WorkerRequest.params").items())))
        self._set("input_path", require_text(input_path,
                                             "WorkerRequest.input_path",
                                             allow_empty=False))
        if not isinstance(limits, ImportLimits):
            raise TypeError("WorkerRequest.limits must be an ImportLimits")
        self._set("limits", limits)

    def param(self, name, default=None):
        for key, value in self.params:
            if key == name:
                return value
        return default

    def to_dict(self):
        return {"kind": self.KIND,
                "protocol_version": WORKER_PROTOCOL_VERSION,
                "request_id": self.request_id, "task": self.task,
                "params": dict(self.params), "input_path": self.input_path,
                "limits": limits_to_dict(self.limits)}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "WorkerRequest", ("kind", "protocol_version",
                                             "request_id", "task", "params",
                                             "input_path", "limits"))
        if data["kind"] != cls.KIND:
            raise WorkerProtocolError("not a worker request: %r"
                                      % (data["kind"],))
        _require_version(data, "request")
        return cls(request_id=data["request_id"], task=data["task"],
                   params=data["params"], input_path=data["input_path"],
                   limits=limits_from_dict(data["limits"]))


class WorkerResponse(_FrozenValue):
    """The worker's one reply. ``result`` is present exactly when ``status``
    is ``ok``; a ``rejected`` or ``error`` reply explains itself with at least
    one diagnostic."""

    __slots__ = ("request_id", "status", "result", "diagnostics",
                 "peak_memory_bytes", "elapsed_ms")

    KIND = "worker_response"

    def __init__(self, *, request_id, status, result=None, diagnostics=(),
                 peak_memory_bytes=None, elapsed_ms=0):
        self._set("request_id", require_text(request_id,
                                             "WorkerResponse.request_id",
                                             allow_empty=False))
        self._set("status", require_choice(status, "WorkerResponse.status",
                                           STATUSES))
        if status == STATUS_OK:
            if not isinstance(result, dict):
                raise ValueError("an ok WorkerResponse carries a result "
                                 "object")
        elif result is not None:
            raise ValueError("a %s WorkerResponse carries no result" % status)
        self._set("result", result)
        diagnostics = tuple(diagnostics)
        for diagnostic in diagnostics:
            if not isinstance(diagnostic, ImportDiagnostic):
                raise TypeError("WorkerResponse.diagnostics must contain "
                                "ImportDiagnostic items")
        if status != STATUS_OK and not diagnostics:
            raise ValueError("a %s WorkerResponse must explain itself with a "
                             "diagnostic" % status)
        self._set("diagnostics", diagnostics)
        self._set("peak_memory_bytes", require_optional_int(
            peak_memory_bytes, "WorkerResponse.peak_memory_bytes", minimum=0))
        self._set("elapsed_ms", _require_int(
            elapsed_ms, "WorkerResponse.elapsed_ms", minimum=0))

    def to_dict(self):
        d = {"kind": self.KIND, "protocol_version": WORKER_PROTOCOL_VERSION,
             "request_id": self.request_id, "status": self.status,
             "result": self.result,
             "diagnostics": [x.to_dict() for x in self.diagnostics],
             "elapsed_ms": self.elapsed_ms}
        if self.peak_memory_bytes is not None:
            d["peak_memory_bytes"] = self.peak_memory_bytes
        return d

    @classmethod
    def from_dict(cls, data, max_diagnostics):
        require_keys(data, "WorkerResponse", ("kind", "protocol_version",
                                              "request_id", "status",
                                              "result", "diagnostics",
                                              "elapsed_ms"),
                     ("peak_memory_bytes",))
        if data["kind"] != cls.KIND:
            raise WorkerProtocolError("not a worker response: %r"
                                      % (data["kind"],))
        _require_version(data, "response")
        diagnostics = data["diagnostics"]
        if not isinstance(diagnostics, list):
            raise ValueError("WorkerResponse.diagnostics is not a list")
        if len(diagnostics) > max_diagnostics:
            raise WorkerProtocolError("worker response carries %d diagnostics, "
                                      "above %d" % (len(diagnostics),
                                                    max_diagnostics))
        return cls(request_id=data["request_id"], status=data["status"],
                   result=data["result"],
                   diagnostics=tuple(ImportDiagnostic.from_dict(x)
                                     for x in diagnostics),
                   peak_memory_bytes=data.get("peak_memory_bytes"),
                   elapsed_ms=data["elapsed_ms"])
