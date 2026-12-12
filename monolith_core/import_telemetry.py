"""monolith_core.import_telemetry -- local, non-content-bearing measurements
of imports in preview (import specification Phase 10, release sequence step
1: "diagnostic and telemetry review using local, non-content-bearing
measurements"; the measured fields are the observability contract's, 2.6).

While a format is in preview (``import_release.STAGE_PREVIEW``), each import
of it -- committed, declined at the preview, cancelled, refused or failed --
is recorded here as one MEASUREMENT: what was read and how it went, never
what the source says. A measurement holds only:

* ``version`` (:data:`MEASUREMENT_VERSION`), ``recorded`` (the UTC date and
  time, to the second);
* ``route`` -- ``document``, ``image`` or ``attachment`` -- and ``format``,
  the format id (``import_release``) or None when the source was never
  recognized;
* ``outcome`` -- one of :data:`OUTCOMES` -- and ``stage``, the failure stage
  (``import_report.FAILURE_STAGES``) or the intake's refusal category;
* ``adapter_version``, ``source_bytes``, ``elements``, ``dispositions``
  (disposition -> count), ``codes`` (diagnostic code -> count),
  ``limits`` (each budget decision's resource, observed and allowed),
  ``elapsed_ms``, ``worker_peak_memory_bytes``, ``committed_objects`` and
  ``committed_assets``, each None when the import never reached it.

No file name, path, source hash, text, diagnostic parameter or message is
ever part of one: :func:`validate` refuses any other key, any free text where
an identifier stands, and any value of the wrong kind, and every measurement
is validated before it is written and when it is read back. Source hashes
are left out on purpose: a hash names the document it was taken from.

The measurements stay on this computer, in one file under the user's
Monolith folder (:func:`measurements_path`), rewritten atomically on each
record and holding the newest :data:`MAX_MEASUREMENTS`. Nothing here sends
anything anywhere.

Qt-free.
"""

import datetime
import json
import os
import re

from .doc_store import write_file_atomic
from .import_release import ATTACHMENT, all_formats
from .import_report import DISPOSITIONS, FAILURE_STAGES

MEASUREMENT_VERSION = 1
# The folder under the user's Monolith folder, and the file, measurements
# are kept in.
DIAGNOSTICS_DIRNAME = "diagnostics"
MEASUREMENTS_FILENAME = "import-measurements.jsonl"
# The most measurements kept; the oldest are dropped first.
MAX_MEASUREMENTS = 1000
# The most bytes read back (a file past it is read only to here).
MAX_MEASUREMENTS_BYTES = 4 * 1024 * 1024

ROUTES = ("document", "image", "attachment")
OUTCOMES = ("committed", "declined", "cancelled", "refused", "failed")
# An identifier where one stands: a diagnostic code, an intake refusal
# category, a budget's resource name -- lower-case words, digits, dots,
# underscores and single spaces, bounded.
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_.]*(?: [a-z0-9_.]+)*\Z")
_IDENTIFIER_CHARS = 96
_RECORDED = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_COUNT_FIELDS = ("adapter_version", "source_bytes", "elements", "elapsed_ms",
                 "worker_peak_memory_bytes", "committed_objects",
                 "committed_assets")
FIELDS = ("version", "recorded", "route", "format", "outcome", "stage",
          "dispositions", "codes", "limits") + _COUNT_FIELDS


def measurements_path(config_folder):
    """The measurements file under the user's Monolith folder
    ``config_folder`` (``settings.config_dir``)."""
    return os.path.join(config_folder, DIAGNOSTICS_DIRNAME,
                        MEASUREMENTS_FILENAME)


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _identifier(value):
    return (isinstance(value, str) and len(value) <= _IDENTIFIER_CHARS
            and _IDENTIFIER.match(value) is not None)


def _count(value):
    return (isinstance(value, int) and not isinstance(value, bool)
            and value >= 0)


def validate(measurement):
    """Refuse (``ValueError``) anything but a measurement of exactly
    :data:`FIELDS`, each of its kind -- so free text, a name or a path can
    never be written or read back as one."""
    if not isinstance(measurement, dict):
        raise ValueError("a measurement is an object")
    if set(measurement) != set(FIELDS):
        raise ValueError("a measurement has exactly the fields %s"
                         % ", ".join(FIELDS))
    if measurement["version"] != MEASUREMENT_VERSION:
        raise ValueError("measurement version %r" % (measurement["version"],))
    if not (isinstance(measurement["recorded"], str)
            and _RECORDED.match(measurement["recorded"])):
        raise ValueError("a measurement's time is a UTC date and time")
    if measurement["route"] not in ROUTES:
        raise ValueError("measurement route %r" % (measurement["route"],))
    if measurement["format"] is not None and \
            measurement["format"] not in all_formats():
        raise ValueError("measurement format %r" % (measurement["format"],))
    if measurement["outcome"] not in OUTCOMES:
        raise ValueError("measurement outcome %r"
                         % (measurement["outcome"],))
    if measurement["stage"] is not None and not (
            measurement["stage"] in FAILURE_STAGES
            or _identifier(measurement["stage"])):
        raise ValueError("measurement stage %r" % (measurement["stage"],))
    for name in _COUNT_FIELDS:
        if measurement[name] is not None and not _count(measurement[name]):
            raise ValueError("measurement %s is a count" % name)
    dispositions = measurement["dispositions"]
    if not isinstance(dispositions, dict) or not set(dispositions) <= set(
            DISPOSITIONS) or not all(_count(v) for v in dispositions.values()):
        raise ValueError("measurement dispositions are counts by disposition")
    codes = measurement["codes"]
    if not isinstance(codes, dict) or not all(
            _identifier(code) and _count(count)
            for code, count in codes.items()):
        raise ValueError("measurement codes are counts by code")
    limits = measurement["limits"]
    if not isinstance(limits, list) or not all(
            isinstance(entry, list) and len(entry) == 3
            and _identifier(entry[0]) and _count(entry[1])
            and _count(entry[2]) for entry in limits):
        raise ValueError("measurement limits are [resource, observed, "
                         "allowed]")
    return measurement


def _measurement(*, route, format_id, outcome, stage=None, report=None,
                 diagnostics=(), limits=()):
    """One measurement; ``report`` (an ``ImportReport``) supplies every
    field it holds, ``diagnostics`` the codes and ``limits`` the budget
    decisions (``(resource, observed, allowed)``) when there is no
    report."""
    codes = {}
    for diagnostic in (report.diagnostics if report is not None
                       else diagnostics):
        codes[diagnostic.code] = codes.get(diagnostic.code, 0) + 1
    measurement = {
        "version": MEASUREMENT_VERSION, "recorded": _now(), "route": route,
        "format": format_id, "outcome": outcome, "stage": stage,
        "dispositions": {}, "codes": codes,
        "limits": [[resource, observed, allowed]
                   for resource, observed, allowed in limits],
        "adapter_version": None, "source_bytes": None, "elements": None,
        "elapsed_ms": None, "worker_peak_memory_bytes": None,
        "committed_objects": None, "committed_assets": None}
    if report is not None:
        measurement.update({
            "dispositions": {disposition: count for disposition, count
                             in report.disposition_counts.items() if count},
            "limits": [[decision.resource, decision.observed,
                        decision.allowed]
                       for decision in report.limit_decisions],
            "adapter_version": report.adapter_version,
            "source_bytes": report.source_bytes,
            "elements": report.element_count,
            "elapsed_ms": report.elapsed_ms,
            "worker_peak_memory_bytes": report.worker_peak_memory_bytes,
            "committed_objects": report.committed_objects,
            "committed_assets": report.committed_assets,
            "stage": stage if stage is not None else report.failure_stage})
    return validate(measurement)


def document_measurement(*, format_id, outcome, report=None, stage=None,
                         diagnostics=(), limits=()):
    """The measurement of one document import (Import Document, Import
    LaTeX): its ``report`` when it reached one, else the failure ``stage``,
    its ``diagnostics``' codes and the budget it exceeded (``limits``)."""
    return _measurement(route="document", format_id=format_id,
                        outcome=outcome, stage=stage, report=report,
                        diagnostics=diagnostics, limits=limits)


def image_measurement(*, format_id, outcome, source_bytes=None,
                      category=None):
    """The measurement of one picture intake: its format, the bytes it held
    and, refused, the intake's refusal ``category``
    (``media_ingest.INGEST_*``)."""
    measurement = _measurement(route="image", format_id=format_id,
                               outcome=outcome, stage=category)
    measurement["source_bytes"] = source_bytes
    return validate(measurement)


def attachment_measurement(*, outcome, source_bytes=None, stage=None,
                           diagnostics=()):
    """The measurement of one Attach Source File."""
    measurement = _measurement(route="attachment", format_id=ATTACHMENT,
                               outcome=outcome, stage=stage,
                               diagnostics=diagnostics)
    measurement["source_bytes"] = source_bytes
    return validate(measurement)


def read_measurements(path):
    """The valid measurements in the file at ``path``, oldest first (none
    when it does not exist); a line that is not one is skipped."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_MEASUREMENTS_BYTES)
    except FileNotFoundError:
        return []
    out = []
    for line in data.decode("utf-8", "replace").splitlines():
        try:
            out.append(validate(json.loads(line)))
        except ValueError:
            continue
    return out


def record_measurement(path, measurement):
    """Add ``measurement`` to the file at ``path``, keeping the newest
    :data:`MAX_MEASUREMENTS`, rewritten atomically (its folder made when
    missing). Returns whether it was written; never raises for a file that
    cannot be written -- a measurement is never worth an import."""
    try:
        kept = read_measurements(path) + [validate(measurement)]
    except ValueError:
        return False
    kept = kept[-MAX_MEASUREMENTS:]
    payload = "".join(json.dumps(entry, sort_keys=True,
                                 separators=(",", ":")) + "\n"
                      for entry in kept).encode("utf-8")
    try:
        write_file_atomic(path, lambda handle: handle.write(payload))
    except OSError:
        return False
    return True
