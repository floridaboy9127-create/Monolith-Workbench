"""monolith_core.import_report -- the import fidelity vocabulary and report.

Every document import (DOCX, LaTeX, Markdown, fixed-layout PDF) and every media
intake ends in ONE structured result: what was read, what became of each source
element, which diagnostics were raised and where, which budgets were decided,
how long it took, where it failed if it failed, and what was committed. This
module defines that result (:class:`ImportReport`) and the vocabulary it is
written in:

* the seven element **dispositions** -- every source element receives exactly
  one (``exact``, ``normalized``, ``approximated``, ``preserved_raw``,
  ``omitted_by_user``, ``unsupported``, ``invalid_source``);
* diagnostic **severities** (``error`` / ``warning`` / ``info``, the ranks the
  shared diagnostics panel already orders by);
* the pipeline **failure stages**;
* :class:`SourceSpan` -- where in the source something came from;
* :class:`SourceRegion` -- where on a page of a fixed-layout source (a PDF)
  something came from, and its place in the reading order;
* :class:`Reconstruction` -- how structure read from a page was arrived at
  (:data:`RECONSTRUCTION_BASES`), how much of its text was knowable, and --
  for text recognized from a picture of the page -- how sure the
  recognition was;
* :class:`ImportDiagnostic` -- a stable, machine-readable ``code`` with scalar
  ``params``. No message text is stored: human-readable text is generated from
  the code, and tests assert codes and structured fields, never wording;
* :class:`LimitDecision` -- one budget decision, the same ``(resource,
  observed, allowed)`` triple
  :class:`~monolith_core.import_limits.ImportLimitError` carries.

The report is persisted with the project (one per import), so it is versioned:
``IMPORT_REPORT_SCHEMA_VERSION`` is written into every serialized report, and a
report of any OTHER version is refused on load rather than partially
interpreted. Loading is bounded: the diagnostic count is checked against the
injected :class:`~monolith_core.import_limits.ImportLimits` BEFORE any
diagnostic is constructed (the ``AssetManifest.from_dict`` pattern).

Validation here is strict, not lenient: this data crosses a trust boundary (a
parser, a worker process, a saved project), so a malformed value raises
``ValueError`` / ``TypeError`` instead of being coerced to a default. Unknown
keys in serialized data are refused for the same reason.

Qt-free, and independent of the document model: it depends only on
``import_limits`` (budgets), ``media_model`` (``AssetId`` and the shared frozen
value base) and ``value_guards``. The intermediate representation in
``import_ir`` builds on this vocabulary; this module never imports it.
"""

import re

from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError, ImportLimits
from .media_model import (
    AssetId, FrozenValue as _FrozenValue, require_int as _require_int,
)
from .value_guards import finite_or, valid_text


IMPORT_REPORT_SCHEMA_VERSION = 1

# Every source element receives exactly one of these (spec Phase 4, "Import
# report dispositions"); the order is the canonical serialization order.
DISPOSITIONS = (
    "exact",
    "normalized",
    "approximated",
    "preserved_raw",
    "omitted_by_user",
    "unsupported",
    "invalid_source",
)

SEVERITIES = ("error", "warning", "info")

# The pipeline stage an import failed or was cancelled in (spec section 2.6).
FAILURE_STAGES = ("probe", "stage", "parse", "validate", "map", "commit")

# A source offset counts characters of decoded text or bytes of the raw source.
SPAN_UNITS = ("char", "byte")

# How structure read from a fixed-layout page was arrived at: ``tagged`` --
# from the structure the file's author declared (a tagged PDF's structure
# tree); ``layout`` -- inferred from where things stand on the page; ``ocr``
# -- inferred from where the text an OCR engine recognized in a picture of
# the page stands (the text itself recognized, not read from the file).
RECONSTRUCTION_BASES = ("tagged", "layout", "ocr")
# The bases a reconstruction reaches ``normalized`` on: only a structure the
# file declares; one inferred from layout or recognized from pixels is at
# best ``approximated``.
_NORMALIZING_BASES = ("tagged",)

# A diagnostic code: lower-case dotted identifier, e.g. "docx.field.unsupported".
_CODE_RE = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\Z")
# A diagnostic parameter name.
_PARAM_RE = re.compile(r"[a-z][a-z0-9_]*\Z")


# -- strict validators (shared with import_ir) --------------------------------

def require_text(value, name, *, allow_empty=True):
    """Return ``value`` if it is a ``str`` free of lone surrogates (the
    ``value_guards.valid_text`` rule), else raise. ``allow_empty=False`` also
    refuses the empty string."""
    if not isinstance(value, str):
        raise TypeError("%s must be a string, got %s"
                        % (name, type(value).__name__))
    if valid_text(value, None) is None:
        raise ValueError("%s contains a lone surrogate code point" % name)
    if not allow_empty and not value:
        raise ValueError("%s must be a non-empty string" % name)
    return value


def require_optional_text(value, name, *, allow_empty=True):
    """``None`` passes through; anything else must satisfy
    :func:`require_text`."""
    if value is None:
        return None
    return require_text(value, name, allow_empty=allow_empty)


def require_choice(value, name, choices):
    """Return ``value`` if it is one of ``choices`` (compared as strings),
    else raise ``ValueError``."""
    if not isinstance(value, str) or value not in choices:
        raise ValueError("%s must be one of %s, got %r"
                         % (name, ", ".join(choices), value))
    return value


def require_bool(value, name):
    """Return ``value`` if it is an actual ``bool``, else raise -- no
    truthiness coercion (the C19-M-02 rule, made strict)."""
    if not isinstance(value, bool):
        raise ValueError("%s must be a boolean, got %s"
                         % (name, type(value).__name__))
    return value


def require_optional_int(value, name, *, minimum=None):
    """``None`` passes through; anything else must be an ``int`` (not a
    ``bool``) at or above ``minimum``."""
    if value is None:
        return None
    return _require_int(value, name, minimum=minimum)


def require_finite(value, name, *, minimum=None, strict_minimum=False):
    """Return ``value`` as a finite ``float``. Refuses ``bool`` and every
    non-numeric type first (``value_guards.finite_or`` would coerce ``True``
    and numeric strings), then routes finiteness and the optional lower bound
    through ``finite_or``, the one house finiteness guard."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("%s must be a number, got %s"
                         % (name, type(value).__name__))
    checked = finite_or(value, None, floor=minimum,
                        strict_floor=strict_minimum)
    if checked is None:
        if minimum is None:
            raise ValueError("%s must be finite, got %r" % (name, value))
        raise ValueError("%s must be finite and %s %r, got %r"
                         % (name, ">" if strict_minimum else ">=", minimum,
                            value))
    return checked


def require_keys(data, name, required, optional=()):
    """Refuse a serialized dict with a missing required key or ANY key not
    declared -- unknown fields are refused, never silently ignored."""
    if not isinstance(data, dict):
        raise ValueError("%s data is not a dict: %s"
                         % (name, type(data).__name__))
    missing = [k for k in required if k not in data]
    if missing:
        raise ValueError("%s is missing required field(s): %s"
                         % (name, ", ".join(missing)))
    allowed = set(required) | set(optional)
    unknown = sorted(k for k in data if k not in allowed)
    if unknown:
        raise ValueError("%s has unknown field(s): %s"
                         % (name, ", ".join(str(k) for k in unknown)))


def _require_kind(data, name, kind):
    if data.get("kind") != kind:
        raise ValueError("%s dict has wrong kind: %r" % (name, data.get("kind")))


def _require_list(value, name):
    if not isinstance(value, list):
        raise ValueError("%s must be a list, got %s"
                         % (name, type(value).__name__))
    return value


# -- SourceSpan ---------------------------------------------------------------

class SourceSpan(_FrozenValue):
    """Where in the source an element or diagnostic came from.

    ``part`` names the source file or package part (a path relative to the
    import root, or an OOXML part name such as ``word/document.xml``);
    ``start`` / ``end`` are offsets into it (``end >= start``) counted in
    ``unit`` -- ``"char"`` for decoded text, ``"byte"`` for raw bytes -- and
    ``line`` / ``column`` (1-based) are optional human coordinates.
    """

    __slots__ = ("part", "start", "end", "unit", "line", "column")

    KIND = "source_span"

    def __init__(self, *, part, start, end, unit="char", line=None,
                 column=None):
        self._set("part", require_text(part, "SourceSpan.part",
                                       allow_empty=False))
        start = _require_int(start, "SourceSpan.start", minimum=0)
        end = _require_int(end, "SourceSpan.end", minimum=0)
        if end < start:
            raise ValueError("SourceSpan.end (%d) is before start (%d)"
                             % (end, start))
        self._set("start", start)
        self._set("end", end)
        self._set("unit", require_choice(unit, "SourceSpan.unit", SPAN_UNITS))
        self._set("line", require_optional_int(line, "SourceSpan.line",
                                               minimum=1))
        self._set("column", require_optional_int(column, "SourceSpan.column",
                                                 minimum=1))

    def to_dict(self):
        d = {"kind": self.KIND, "part": self.part, "start": self.start,
             "end": self.end, "unit": self.unit}
        if self.line is not None:
            d["line"] = self.line
        if self.column is not None:
            d["column"] = self.column
        return d

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "SourceSpan", ("kind", "part", "start", "end",
                                          "unit"), ("line", "column"))
        _require_kind(data, "SourceSpan", cls.KIND)
        return cls(part=data["part"], start=data["start"], end=data["end"],
                   unit=data["unit"], line=data.get("line"),
                   column=data.get("column"))

    def __eq__(self, other):
        return (isinstance(other, SourceSpan)
                and other.to_dict() == self.to_dict())

    def __hash__(self):
        return hash((self.part, self.start, self.end, self.unit, self.line,
                     self.column))

    def __repr__(self):
        return "SourceSpan(%r, %d..%d %s)" % (self.part, self.start, self.end,
                                              self.unit)


# -- SourceRegion and Reconstruction ------------------------------------------

class SourceRegion(_FrozenValue):
    """Where on a page of a fixed-layout source an element stands: ``page``
    (1-based), its ``box`` ``(x0, y0, x1, y1)`` in points on the page as
    displayed (its crop box, turned by its rotation, the origin at its
    top-left corner, y down; ``x0 <= x1``, ``y0 <= y1``), and ``order`` --
    its place in the reading order the import arrived at (0-based, over the
    whole import)."""

    __slots__ = ("page", "box", "order")

    KIND = "source_region"

    def __init__(self, *, page, box, order):
        self._set("page", _require_int(page, "SourceRegion.page", minimum=1))
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            raise ValueError("SourceRegion.box must be four numbers")
        x0, y0, x1, y1 = (require_finite(v, "SourceRegion.box[%d]" % i)
                          for i, v in enumerate(box))
        if x1 < x0 or y1 < y0:
            raise ValueError("SourceRegion.box %r is not ordered"
                             % ((x0, y0, x1, y1),))
        self._set("box", (x0, y0, x1, y1))
        self._set("order", _require_int(order, "SourceRegion.order",
                                        minimum=0))

    def to_dict(self):
        return {"kind": self.KIND, "page": self.page, "box": list(self.box),
                "order": self.order}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "SourceRegion", ("kind", "page", "box", "order"))
        _require_kind(data, "SourceRegion", cls.KIND)
        return cls(page=data["page"], box=_require_list(data["box"],
                                                        "SourceRegion.box"),
                   order=data["order"])

    def __eq__(self, other):
        return (isinstance(other, SourceRegion)
                and other.to_dict() == self.to_dict())

    def __hash__(self):
        return hash((self.page, self.box, self.order))

    def __repr__(self):
        return "SourceRegion(page %d, %r, #%d)" % (self.page, self.box,
                                                   self.order)


class Reconstruction(_FrozenValue):
    """How an element read from a fixed-layout page was arrived at: its
    ``basis`` (:data:`RECONSTRUCTION_BASES`), and the evidence for its text
    -- the ``glyphs`` it was read from and how many of them were
    ``unmapped`` (their text not knowable from the file) -- and, on an
    ``ocr`` basis (and only there), its ``confidence``: the OCR engine's
    confidence in the characters it was read from, their mean, 0 to 100.
    Reconstructed content is never exact: on a ``tagged`` basis it is at
    best ``normalized``, on a ``layout`` or ``ocr`` basis at best
    ``approximated`` (:meth:`allows`)."""

    __slots__ = ("basis", "glyphs", "unmapped", "confidence")

    KIND = "reconstruction"

    def __init__(self, *, basis, glyphs, unmapped, confidence=None):
        self._set("basis", require_choice(basis, "Reconstruction.basis",
                                          RECONSTRUCTION_BASES))
        glyphs = _require_int(glyphs, "Reconstruction.glyphs", minimum=0)
        unmapped = _require_int(unmapped, "Reconstruction.unmapped",
                                minimum=0)
        if unmapped > glyphs:
            raise ValueError("Reconstruction.unmapped (%d) exceeds its "
                             "glyphs (%d)" % (unmapped, glyphs))
        if (confidence is None) != (self.basis != "ocr"):
            raise ValueError("Reconstruction.confidence is stated exactly "
                             "on an ocr basis (basis %s, confidence %r)"
                             % (self.basis, confidence))
        if confidence is not None:
            confidence = require_finite(confidence,
                                        "Reconstruction.confidence",
                                        minimum=0.0)
            if confidence > 100.0:
                raise ValueError("Reconstruction.confidence must be at most "
                                 "100, got %r" % (confidence,))
        self._set("glyphs", glyphs)
        self._set("unmapped", unmapped)
        self._set("confidence", confidence)

    def allows(self, disposition):
        """Whether an element so reconstructed may carry ``disposition``."""
        if disposition == "exact":
            return False
        return not (self.basis not in _NORMALIZING_BASES
                    and disposition == "normalized")

    def to_dict(self):
        d = {"kind": self.KIND, "basis": self.basis,
             "glyphs": self.glyphs, "unmapped": self.unmapped}
        if self.confidence is not None:
            d["confidence"] = self.confidence
        return d

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "Reconstruction", ("kind", "basis", "glyphs",
                                              "unmapped"), ("confidence",))
        _require_kind(data, "Reconstruction", cls.KIND)
        return cls(basis=data["basis"], glyphs=data["glyphs"],
                   unmapped=data["unmapped"],
                   confidence=data.get("confidence"))

    def __eq__(self, other):
        return (isinstance(other, Reconstruction)
                and other.to_dict() == self.to_dict())

    def __hash__(self):
        return hash((self.basis, self.glyphs, self.unmapped,
                     self.confidence))

    def __repr__(self):
        if self.confidence is not None:
            return "Reconstruction(%s, %d glyphs, confidence %.2f)" % (
                self.basis, self.glyphs, self.confidence)
        return "Reconstruction(%s, %d/%d unmapped)" % (
            self.basis, self.unmapped, self.glyphs)


def optional_value(value, cls, name):
    """``None`` or an instance of ``cls``; anything else raises
    ``TypeError``."""
    if value is None or isinstance(value, cls):
        return value
    raise TypeError("%s must be a %s or None, got %s"
                    % (name, cls.__name__, type(value).__name__))


def optional_value_from(data, cls, name):
    """Decode an optional serialized ``cls`` value."""
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("%s is not a dict: %s" % (name, type(data).__name__))
    return cls.from_dict(data)


def optional_span(value, name):
    """``None`` or a :class:`SourceSpan`; anything else raises ``TypeError``."""
    return optional_value(value, SourceSpan, name)


def optional_span_from(data, name):
    """Decode an optional serialized :class:`SourceSpan`."""
    return optional_value_from(data, SourceSpan, name)


# -- ImportDiagnostic ---------------------------------------------------------

def _require_param_value(value, name):
    """A diagnostic parameter value: a string, a bool, an int, or a finite
    float -- scalars only, so a diagnostic is flat, comparable and JSON-exact."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return require_finite(value, name)
    if isinstance(value, str):
        return require_text(value, name)
    raise ValueError("%s must be a string, bool, int or finite float, got %s"
                     % (name, type(value).__name__))


class ImportDiagnostic(_FrozenValue):
    """One diagnostic raised during an import.

    ``code`` is a stable lower-case dotted identifier (``"latex.command.
    unregistered"``); ``severity`` is one of :data:`SEVERITIES`; ``params``
    are the scalar values a message template fills in (never the message
    itself); ``location`` is an optional :class:`SourceSpan`; ``node_id`` names
    the IR element it concerns, when it concerns one.
    """

    __slots__ = ("code", "severity", "params", "location", "node_id")

    KIND = "import_diagnostic"

    def __init__(self, *, code, severity, params=None, location=None,
                 node_id=None):
        code = require_text(code, "ImportDiagnostic.code", allow_empty=False)
        if not _CODE_RE.match(code):
            raise ValueError(
                "ImportDiagnostic.code must be a lower-case dotted identifier, "
                "got %r" % (code,))
        self._set("code", code)
        self._set("severity", require_choice(severity,
                                             "ImportDiagnostic.severity",
                                             SEVERITIES))
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ValueError("ImportDiagnostic.params must be a dict, got %s"
                             % type(params).__name__)
        items = []
        for key in sorted(params, key=str):
            if not isinstance(key, str) or not _PARAM_RE.match(key):
                raise ValueError(
                    "ImportDiagnostic parameter name must be a lower-case "
                    "identifier, got %r" % (key,))
            items.append((key, _require_param_value(
                params[key], "ImportDiagnostic.params[%r]" % key)))
        self._set("params", tuple(items))
        self._set("location", optional_span(location,
                                            "ImportDiagnostic.location"))
        self._set("node_id", require_optional_text(
            node_id, "ImportDiagnostic.node_id", allow_empty=False))

    def param(self, name, default=None):
        """The value of parameter ``name``, or ``default``."""
        for key, value in self.params:
            if key == name:
                return value
        return default

    def to_dict(self):
        d = {"kind": self.KIND, "code": self.code, "severity": self.severity,
             "params": dict(self.params)}
        if self.location is not None:
            d["location"] = self.location.to_dict()
        if self.node_id is not None:
            d["node_id"] = self.node_id
        return d

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "ImportDiagnostic", ("kind", "code", "severity",
                                                "params"),
                     ("location", "node_id"))
        _require_kind(data, "ImportDiagnostic", cls.KIND)
        return cls(code=data["code"], severity=data["severity"],
                   params=data["params"],
                   location=optional_span_from(data.get("location"),
                                               "ImportDiagnostic.location"),
                   node_id=data.get("node_id"))

    def __eq__(self, other):
        return (isinstance(other, ImportDiagnostic)
                and other.to_dict() == self.to_dict())

    def __hash__(self):
        return hash((self.code, self.severity, self.params, self.location,
                     self.node_id))

    def __repr__(self):
        return "ImportDiagnostic(%r, %s)" % (self.code, self.severity)


def require_diagnostics(values, name, limits):
    """A tuple of :class:`ImportDiagnostic` within ``limits.max_diagnostics``."""
    values = tuple(values)
    if len(values) > limits.max_diagnostics:
        raise ImportLimitError("diagnostics", len(values),
                               limits.max_diagnostics)
    for value in values:
        if not isinstance(value, ImportDiagnostic):
            raise TypeError("%s must contain ImportDiagnostic items, got %s"
                            % (name, type(value).__name__))
    return values


def diagnostics_from(data, name, limits):
    """Decode a serialized diagnostic list under a bounded load: the count is
    checked BEFORE any diagnostic is constructed."""
    _require_list(data, name)
    if len(data) > limits.max_diagnostics:
        raise ImportLimitError("diagnostics", len(data),
                               limits.max_diagnostics)
    return tuple(ImportDiagnostic.from_dict(item) for item in data)


def require_limits(limits):
    """The injected budgets must be an :class:`ImportLimits`."""
    if not isinstance(limits, ImportLimits):
        raise TypeError("limits must be an ImportLimits, got %s"
                        % type(limits).__name__)
    return limits


# -- LimitDecision ------------------------------------------------------------

class LimitDecision(_FrozenValue):
    """One budget decision an import made: the ``resource`` measured, the
    ``observed`` amount and the ``allowed`` ceiling. ``exceeded`` is derived,
    so a decision can never claim a pass while its numbers say otherwise."""

    __slots__ = ("resource", "observed", "allowed")

    KIND = "limit_decision"

    def __init__(self, *, resource, observed, allowed):
        self._set("resource", require_text(resource, "LimitDecision.resource",
                                           allow_empty=False))
        self._set("observed", _require_int(observed, "LimitDecision.observed",
                                           minimum=0))
        self._set("allowed", _require_int(allowed, "LimitDecision.allowed",
                                          minimum=0))

    @property
    def exceeded(self):
        return self.observed > self.allowed

    @classmethod
    def from_error(cls, error):
        """The decision an :class:`ImportLimitError` records."""
        if not isinstance(error, ImportLimitError):
            raise TypeError("from_error requires an ImportLimitError, got %s"
                            % type(error).__name__)
        return cls(resource=error.resource, observed=error.observed,
                   allowed=error.allowed)

    def to_dict(self):
        return {"kind": self.KIND, "resource": self.resource,
                "observed": self.observed, "allowed": self.allowed}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "LimitDecision", ("kind", "resource", "observed",
                                             "allowed"))
        _require_kind(data, "LimitDecision", cls.KIND)
        return cls(resource=data["resource"], observed=data["observed"],
                   allowed=data["allowed"])

    def __eq__(self, other):
        return (isinstance(other, LimitDecision)
                and other.to_dict() == self.to_dict())

    def __hash__(self):
        return hash((self.resource, self.observed, self.allowed))

    def __repr__(self):
        return "LimitDecision(%r, %d/%d)" % (self.resource, self.observed,
                                             self.allowed)


def empty_disposition_counts():
    """A counts mapping with every disposition at zero, in canonical order."""
    return {name: 0 for name in DISPOSITIONS}


# -- ImportReport -------------------------------------------------------------

class ImportReport(_FrozenValue):
    """The structured result of one import (spec section 2.6).

    ``disposition_counts`` maps EVERY disposition in :data:`DISPOSITIONS` to a
    non-negative count (all seven keys required); ``element_count`` is their
    sum, derived rather than supplied, so a report can never disagree with its
    own counts. A serialized report's stored ``element_count`` is checked
    against the sum on load. A report whose ``failure_stage`` is set committed
    nothing: its committed object and asset counts must be zero (the section
    2.1 transaction contract -- a failed or cancelled import leaves the
    document unchanged).
    """

    __slots__ = ("schema_version", "adapter", "adapter_version",
                 "detected_format", "source_sha256", "source_bytes",
                 "_counts", "element_count", "diagnostics", "limit_decisions",
                 "elapsed_ms", "worker_peak_memory_bytes", "failure_stage",
                 "committed_objects", "committed_assets")

    KIND = "import_report"

    def __init__(self, *, adapter, adapter_version, detected_format,
                 source_sha256, source_bytes, disposition_counts,
                 diagnostics=(), limit_decisions=(), elapsed_ms=0,
                 worker_peak_memory_bytes=None, failure_stage=None,
                 committed_objects=0, committed_assets=0,
                 limits=DEFAULT_IMPORT_LIMITS):
        limits = require_limits(limits)
        self._set("schema_version", IMPORT_REPORT_SCHEMA_VERSION)
        self._set("adapter", require_text(adapter, "ImportReport.adapter",
                                          allow_empty=False))
        self._set("adapter_version", _require_int(
            adapter_version, "ImportReport.adapter_version", minimum=1))
        self._set("detected_format", require_text(
            detected_format, "ImportReport.detected_format",
            allow_empty=False))
        self._set("source_sha256", AssetId.coerce(source_sha256))
        self._set("source_bytes", _require_int(
            source_bytes, "ImportReport.source_bytes", minimum=0))
        if not isinstance(disposition_counts, dict):
            raise ValueError("ImportReport.disposition_counts must be a dict")
        missing = [d for d in DISPOSITIONS if d not in disposition_counts]
        unknown = sorted(str(k) for k in disposition_counts
                         if k not in DISPOSITIONS)
        if missing or unknown:
            raise ValueError(
                "ImportReport.disposition_counts must name exactly the seven "
                "dispositions (missing: %s; unknown: %s)"
                % (", ".join(missing) or "none", ", ".join(unknown) or "none"))
        counts = tuple(_require_int(disposition_counts[d],
                                    "ImportReport.disposition_counts[%r]" % d,
                                    minimum=0)
                       for d in DISPOSITIONS)
        self._set("_counts", counts)
        self._set("element_count", sum(counts))
        self._set("diagnostics", require_diagnostics(
            diagnostics, "ImportReport.diagnostics", limits))
        decisions = tuple(limit_decisions)
        for decision in decisions:
            if not isinstance(decision, LimitDecision):
                raise TypeError(
                    "ImportReport.limit_decisions must contain LimitDecision "
                    "items, got %s" % type(decision).__name__)
        self._set("limit_decisions", decisions)
        self._set("elapsed_ms", _require_int(
            elapsed_ms, "ImportReport.elapsed_ms", minimum=0))
        self._set("worker_peak_memory_bytes", require_optional_int(
            worker_peak_memory_bytes, "ImportReport.worker_peak_memory_bytes",
            minimum=0))
        if failure_stage is not None:
            require_choice(failure_stage, "ImportReport.failure_stage",
                           FAILURE_STAGES)
        self._set("failure_stage", failure_stage)
        committed_objects = _require_int(
            committed_objects, "ImportReport.committed_objects", minimum=0)
        committed_assets = _require_int(
            committed_assets, "ImportReport.committed_assets", minimum=0)
        if failure_stage is not None and (committed_objects or committed_assets):
            raise ValueError(
                "an import that failed at %r committed nothing, but the report "
                "records %d object(s) and %d asset(s)"
                % (failure_stage, committed_objects, committed_assets))
        self._set("committed_objects", committed_objects)
        self._set("committed_assets", committed_assets)

    @property
    def disposition_counts(self):
        """A fresh ``{disposition: count}`` dict, in canonical order."""
        return dict(zip(DISPOSITIONS, self._counts))

    @property
    def succeeded(self):
        return self.failure_stage is None

    def to_dict(self):
        d = {
            "kind": self.KIND,
            "schema_version": self.schema_version,
            "adapter": self.adapter,
            "adapter_version": self.adapter_version,
            "detected_format": self.detected_format,
            "source_sha256": self.source_sha256.to_json(),
            "source_bytes": self.source_bytes,
            "disposition_counts": self.disposition_counts,
            "element_count": self.element_count,
            "diagnostics": [x.to_dict() for x in self.diagnostics],
            "limit_decisions": [x.to_dict() for x in self.limit_decisions],
            "elapsed_ms": self.elapsed_ms,
            "failure_stage": self.failure_stage,
            "committed_objects": self.committed_objects,
            "committed_assets": self.committed_assets,
        }
        if self.worker_peak_memory_bytes is not None:
            d["worker_peak_memory_bytes"] = self.worker_peak_memory_bytes
        return d

    @classmethod
    def from_dict(cls, data, limits=DEFAULT_IMPORT_LIMITS):
        """Reconstruct a report from :meth:`to_dict` under a bounded load.
        A report of any schema version other than
        :data:`IMPORT_REPORT_SCHEMA_VERSION` is refused, not interpreted; the
        diagnostic count is checked before any diagnostic is built; the stored
        ``element_count`` must equal the sum of the stored counts."""
        limits = require_limits(limits)
        require_keys(data, "ImportReport",
                     ("kind", "schema_version", "adapter", "adapter_version",
                      "detected_format", "source_sha256", "source_bytes",
                      "disposition_counts", "element_count", "diagnostics",
                      "limit_decisions", "elapsed_ms", "failure_stage",
                      "committed_objects", "committed_assets"),
                     ("worker_peak_memory_bytes",))
        _require_kind(data, "ImportReport", cls.KIND)
        version = data["schema_version"]
        if (isinstance(version, bool) or not isinstance(version, int)
                or version != IMPORT_REPORT_SCHEMA_VERSION):
            raise ValueError(
                "unsupported import report schema_version %r (this build "
                "reads %d)" % (version, IMPORT_REPORT_SCHEMA_VERSION))
        diagnostics = diagnostics_from(data["diagnostics"],
                                       "ImportReport.diagnostics", limits)
        decisions = tuple(LimitDecision.from_dict(item) for item in
                          _require_list(data["limit_decisions"],
                                        "ImportReport.limit_decisions"))
        report = cls(
            adapter=data["adapter"], adapter_version=data["adapter_version"],
            detected_format=data["detected_format"],
            source_sha256=data["source_sha256"],
            source_bytes=data["source_bytes"],
            disposition_counts=data["disposition_counts"],
            diagnostics=diagnostics, limit_decisions=decisions,
            elapsed_ms=data["elapsed_ms"],
            worker_peak_memory_bytes=data.get("worker_peak_memory_bytes"),
            failure_stage=data["failure_stage"],
            committed_objects=data["committed_objects"],
            committed_assets=data["committed_assets"], limits=limits)
        stored = data["element_count"]
        if (isinstance(stored, bool) or not isinstance(stored, int)
                or stored != report.element_count):
            raise ValueError(
                "ImportReport.element_count %r does not equal the sum of its "
                "disposition counts (%d)" % (stored, report.element_count))
        return report

    def __eq__(self, other):
        return (isinstance(other, ImportReport)
                and other.to_dict() == self.to_dict())

    def __hash__(self):
        return hash((self.adapter, self.adapter_version, self.source_sha256,
                     self._counts, self.failure_stage))

    def __repr__(self):
        return "ImportReport(%r v%d, %d element(s), %s)" % (
            self.adapter, self.adapter_version, self.element_count,
            "ok" if self.succeeded else "failed at %s" % self.failure_stage)
