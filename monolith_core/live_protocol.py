"""Validated, deterministic wire values for live document collaboration.

This module deliberately does *not* expose JSON Patch, JSON Pointer, or a
generic JSON-tree CRDT.  ``Document.to_dict()`` is a compact persistence
encoding (including run-encoded glyphs and derived physical pages), not the
document's stable editing identity.  Live edits therefore use a small set of
domain operations whose payloads are reconstructed through the normal model
code.

The protocol is Qt- and transport-independent.  A service may assign
``server_seq`` and carry the dictionaries over any authenticated channel; the
core only accepts a contiguous, versioned stream.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import uuid


WIRE_NAME = "monolith.live.op"
WIRE_VERSION = 1
LEASE_WIRE_NAME = "monolith.live.lease"

MAX_SAFE_INTEGER = 9_007_199_254_740_991
MAX_ENVELOPE_BYTES = 1_048_576
MAX_BODY_BYTES = 786_432
MAX_DEPTH = 64
MAX_NODES = 200_000
MAX_OBJECT_KEYS = 4_096
MAX_ARRAY_ITEMS = 100_000
MAX_STRING_CHARS = 262_144
MAX_DEPENDENCIES = 64
MAX_SPLICE_ITEMS = 100_000
MAX_REGION_LINE_IDS = 4_096

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,256}\Z")
_UTC_TIME_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"\.[0-9]{3}Z\Z")
_ENTITY_ID_RE = re.compile(
    r"(?P<kind>[afp]):(?:(?:b:(?P<base>0|[1-9][0-9]{0,6}))|"
    r"(?:i:(?P<op>[0-9a-f]{8}-[0-9a-f]{4}-[47][0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}):(?P<index>0|[1-9][0-9]{0,6})))\Z"
)

OP_KINDS = frozenset((
    "flow.splice",
    "atom.replace",
    "float.put",
    "float.delete",
    "float.reparent",
    "page.put",
    "page.delete",
    "page.move",
    "document.set",
    "checkpoint.restore",
))

DOCUMENT_FIELDS = frozenset((
    "page_setup", "spacing", "styles", "bibliography", "imports", "pen",
    "nonprinting", "topology", "checkpoint",
))

LEASE_STATUSES = frozenset((
    "granted", "renewed", "released", "expired", "revoked",
))


class LiveProtocolError(ValueError):
    """A live-collaboration value is malformed or exceeds a hard limit."""


class LiveDigestMismatch(LiveProtocolError):
    """A supplied canonical digest does not describe its value."""


class _FrozenDict(dict):
    """A JSON object that remains ``dict``-compatible but cannot mutate."""

    @staticmethod
    def _immutable(*_args, **_kwargs):
        raise TypeError("live protocol values are immutable")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = _immutable
    __ior__ = _immutable


class _FrozenList(list):
    """A JSON array that remains ``list``-compatible but cannot mutate."""

    @staticmethod
    def _immutable(*_args, **_kwargs):
        raise TypeError("live protocol values are immutable")

    __setitem__ = __delitem__ = append = clear = extend = insert = pop = remove = _immutable
    reverse = sort = __iadd__ = __imul__ = _immutable


def _freeze_json(value):
    if isinstance(value, dict):
        return _FrozenDict((key, _freeze_json(item))
                           for key, item in value.items())
    if isinstance(value, list):
        return _FrozenList(_freeze_json(item) for item in value)
    return value


def _thaw_json(value):
    if isinstance(value, dict):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_thaw_json(item) for item in value]
    return value


def _detach_json(value, *, max_bytes=MAX_ENVELOPE_BYTES):
    """Validate and detach one JSON graph through its canonical wire form."""
    return parse_json_bytes(canonical_json_bytes(value, max_bytes=max_bytes))


def _exact_keys(value, required, optional=(), *, where="object"):
    if not isinstance(value, dict):
        raise LiveProtocolError("%s must be an object" % where)
    required = frozenset(required)
    allowed = required | frozenset(optional)
    missing = required - value.keys()
    unknown = value.keys() - allowed
    if missing:
        raise LiveProtocolError(
            "%s is missing %s" % (where, ", ".join(sorted(missing))))
    if unknown:
        raise LiveProtocolError(
            "%s has unknown keys %s" % (where, ", ".join(sorted(unknown))))


def _safe_int(value, *, where, minimum=0, maximum=MAX_SAFE_INTEGER):
    if type(value) is not int or not minimum <= value <= maximum:
        raise LiveProtocolError(
            "%s must be an integer in [%d, %d]" %
            (where, minimum, maximum))
    return value


def canonical_uuid(value, *, where="uuid"):
    """Return a canonical lower-case UUIDv4/v7 string or raise."""
    if not isinstance(value, str) or len(value) != 36:
        raise LiveProtocolError("%s must be a canonical UUID" % where)
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise LiveProtocolError("%s must be a canonical UUID" % where) from None
    if str(parsed) != value or value[14] not in "47" or value[19] not in "89ab":
        raise LiveProtocolError("%s must be a lower-case UUIDv4 or UUIDv7" % where)
    return value


def canonical_service_id(value, *, where="service id"):
    """Validate the UUIDv4 identity grammar used by project/document routes."""
    canonical_uuid(value, where=where)
    if value[14] != "4":
        raise LiveProtocolError("%s must be a canonical UUIDv4" % where)
    return value


def digest_string(value, *, where="digest"):
    if not isinstance(value, str) or _DIGEST_RE.fullmatch(value) is None:
        raise LiveProtocolError("%s must be sha256:<64 lower-case hex>" % where)
    return value


def _identifier(value, *, kind, where):
    if not isinstance(value, str) or len(value) > 96:
        raise LiveProtocolError("%s must be a bounded entity id" % where)
    match = _ENTITY_ID_RE.fullmatch(value)
    if match is None or match.group("kind") != kind:
        raise LiveProtocolError("%s has the wrong entity-id grammar" % where)
    ordinal = match.group("base") or match.group("index")
    if int(ordinal) > 4_000_000:
        raise LiveProtocolError("%s ordinal exceeds 4000000" % where)
    return value


def atom_id(value, *, where="atom_id"):
    return _identifier(value, kind="a", where=where)


def float_id(value, *, where="float_id"):
    return _identifier(value, kind="f", where=where)


def page_id(value, *, where="page_id"):
    return _identifier(value, kind="p", where=where)


def line_id(value, *, where="line_id"):
    """Validate an epoch-local logical-line key.

    The first line is ``l:start``.  Every later line is named by the stable
    atom id of the hard newline or page-break immediately before it:
    ``l:<atom-id>``.
    """
    if value == "l:start":
        return value
    if not isinstance(value, str) or not value.startswith("l:") or len(value) > 100:
        raise LiveProtocolError("%s has the wrong logical-line grammar" % where)
    atom_id(value[2:], where=where + " newline atom")
    return value


def line_id_for_break(identifier):
    return "l:" + atom_id(identifier)


def line_id_for_newline(identifier):
    """Backward-compatible alias for :func:`line_id_for_break`."""
    return line_id_for_break(identifier)


def _line_ids(value, *, where, exactly_one=False):
    if (not isinstance(value, list) or not value
            or len(value) > MAX_REGION_LINE_IDS):
        raise LiveProtocolError(
            "%s must be an array of 1..%d line ids" %
            (where, MAX_REGION_LINE_IDS))
    if exactly_one and len(value) != 1:
        raise LiveProtocolError("%s must contain exactly one line id" % where)
    result = []
    seen = set()
    for i, identifier in enumerate(value):
        identifier = line_id(identifier, where="%s[%d]" % (where, i))
        if identifier in seen:
            raise LiveProtocolError("%s contains a duplicate" % where)
        seen.add(identifier)
        result.append(identifier)
    return result


def inserted_entity_id(kind, op_id, index):
    if kind not in ("a", "f", "p"):
        raise ValueError("unknown live entity kind")
    op_id = canonical_uuid(op_id, where="op_id")
    _safe_int(index, where="item index", maximum=4_000_000)
    return "%s:i:%s:%d" % (kind, op_id, index)


def baseline_entity_id(kind, ordinal):
    if kind not in ("a", "f", "p"):
        raise ValueError("unknown live entity kind")
    _safe_int(ordinal, where="baseline ordinal", maximum=4_000_000)
    return "%s:b:%d" % (kind, ordinal)


def _validate_json_value(value, *, max_bytes=None):
    """Validate the bounded JSON subset accepted by canonical_json_bytes."""
    nodes = 0
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > MAX_NODES:
            raise LiveProtocolError("JSON value exceeds the node limit")
        if depth > MAX_DEPTH:
            raise LiveProtocolError("JSON value exceeds the nesting limit")
        if item is None or type(item) is bool:
            continue
        if type(item) is int:
            _safe_int(item, where="JSON integer", minimum=-MAX_SAFE_INTEGER)
            continue
        if type(item) is float:
            if (not math.isfinite(item)
                    or (item == 0.0 and math.copysign(1.0, item) < 0.0)):
                raise LiveProtocolError(
                    "JSON number is not finite or is negative zero")
            continue
        if isinstance(item, str):
            if len(item) > MAX_STRING_CHARS:
                raise LiveProtocolError("JSON string exceeds the character limit")
            if any(0xD800 <= ord(ch) <= 0xDFFF for ch in item):
                raise LiveProtocolError("JSON string contains a lone surrogate")
            continue
        if isinstance(item, list):
            if len(item) > MAX_ARRAY_ITEMS:
                raise LiveProtocolError("JSON array exceeds the item limit")
            stack.extend((child, depth + 1) for child in reversed(item))
            continue
        if isinstance(item, dict):
            if len(item) > MAX_OBJECT_KEYS:
                raise LiveProtocolError("JSON object exceeds the key limit")
            for key, child in item.items():
                if not isinstance(key, str):
                    raise LiveProtocolError("JSON object keys must be strings")
                if len(key) > MAX_STRING_CHARS:
                    raise LiveProtocolError("JSON key exceeds the character limit")
                if any(0xD800 <= ord(ch) <= 0xDFFF for ch in key):
                    raise LiveProtocolError("JSON key contains a lone surrogate")
                stack.append((child, depth + 1))
            continue
        raise LiveProtocolError(
            "unsupported JSON value %s" % type(item).__name__)


def _javascript_number(value):
    """ECMAScript ``Number::toString`` spelling used by ``JSON.stringify``.

    CPython and JavaScript choose the same shortest round-tripping decimal
    digits, but switch between fixed and exponent notation at different
    magnitudes and spell exponents differently.  Re-layout Python's shortest
    representation using ECMA-262's decimal-placement rules so body hashes are
    byte-identical to the collaboration service even for geometric floats.
    """
    if type(value) is int:
        return str(value)
    if (not math.isfinite(value)
            or (value == 0.0 and math.copysign(1.0, value) < 0.0)):
        raise LiveProtocolError("JSON number is not finite or is negative zero")
    if value == 0.0:
        return "0"
    sign = "-" if value < 0.0 else ""
    rendered = repr(abs(value)).lower()
    if "e" in rendered:
        coefficient, exponent_text = rendered.split("e", 1)
        exponent = int(exponent_text)
    else:
        coefficient, exponent = rendered, 0
    if "." in coefficient:
        whole, fraction = coefficient.split(".", 1)
    else:
        whole, fraction = coefficient, ""
    digits = whole + fraction
    decimal_position = len(whole) + exponent
    leading = len(digits) - len(digits.lstrip("0"))
    if leading:
        digits = digits[leading:]
        decimal_position -= leading
    digits = digits.rstrip("0") or "0"
    k = len(digits)
    n = decimal_position
    if k <= n <= 21:
        result = digits + ("0" * (n - k))
    elif 0 < n <= 21:
        result = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        result = "0." + ("0" * -n) + digits
    else:
        significand = digits[0]
        if k > 1:
            significand += "." + digits[1:]
        power = n - 1
        result = significand + "e" + ("+" if power >= 0 else "") + str(power)
    return sign + result


def _canonical_json_text(value):
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if type(value) in (int, float):
        return _javascript_number(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    if isinstance(value, list):
        return "[" + ",".join(_canonical_json_text(item) for item in value) + "]"
    if isinstance(value, dict):
        # JavaScript Array.prototype.sort compares UTF-16 code units, not
        # Unicode scalar values.  This differs only for unusual astral keys,
        # but matching it keeps the canonicalizer correct for every JSON key.
        keys = sorted(value, key=lambda key: key.encode("utf-16-be"))
        return "{" + ",".join(
            _canonical_json_text(key) + ":" + _canonical_json_text(value[key])
            for key in keys
        ) + "}"
    raise LiveProtocolError(
        "unsupported JSON value %s" % type(value).__name__)


def canonical_json_bytes(value, *, max_bytes=MAX_ENVELOPE_BYTES):
    """Return Monolith's deterministic UTF-8 JSON encoding of ``value``.

    Object keys use JavaScript's UTF-16 code-unit order, insignificant
    whitespace is absent, numbers use the exact ``JSON.stringify`` spelling,
    non-finite/negative-zero/non-JSON values are rejected, and integers are
    limited to the interoperable JSON safe range.  Producers must hash the
    semantic values emitted by this function rather than an input byte string.
    """
    _validate_json_value(value)
    try:
        encoded = _canonical_json_text(value).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise LiveProtocolError("value is not canonical JSON: %s" % exc) from None
    if max_bytes is not None and len(encoded) > max_bytes:
        raise LiveProtocolError(
            "canonical JSON is %d bytes; limit is %d" %
            (len(encoded), max_bytes))
    return encoded


def canonical_digest(value, *, max_bytes=MAX_ENVELOPE_BYTES):
    encoded = canonical_json_bytes(value, max_bytes=max_bytes)
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _pairs_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LiveProtocolError("JSON object contains duplicate key %r" % key)
        result[key] = value
    return result


def _parse_json_int(token):
    if token == "-0":
        raise LiveProtocolError("JSON number is negative zero")
    try:
        return int(token)
    except ValueError:
        raise LiveProtocolError("invalid JSON integer") from None


def parse_json_bytes(payload):
    if isinstance(payload, str):
        try:
            payload = payload.encode("utf-8")
        except UnicodeError:
            raise LiveProtocolError("wire JSON is not UTF-8") from None
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise LiveProtocolError("wire JSON must be bytes or text")
    payload = bytes(payload)
    if len(payload) > MAX_ENVELOPE_BYTES:
        raise LiveProtocolError("wire JSON exceeds the envelope limit")
    try:
        value = json.loads(
            payload.decode("utf-8"), object_pairs_hook=_pairs_object,
            parse_int=_parse_json_int,
            parse_constant=lambda token: (_ for _ in ()).throw(
                LiveProtocolError("invalid JSON constant %s" % token)),
        )
        _validate_json_value(value)
        return value
    except LiveProtocolError:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise LiveProtocolError("malformed wire JSON: %s" % exc) from None


@dataclass(frozen=True)
class LiveEpoch:
    checkpoint_id: str
    checkpoint_digest: str

    def __post_init__(self):
        canonical_uuid(self.checkpoint_id, where="checkpoint_id")
        digest_string(self.checkpoint_digest, where="checkpoint_digest")

    @classmethod
    def from_dict(cls, value):
        _exact_keys(value, ("checkpoint_id", "checkpoint_digest"), where="epoch")
        return cls(value["checkpoint_id"], value["checkpoint_digest"])

    def to_dict(self):
        return {
            "checkpoint_id": self.checkpoint_id,
            "checkpoint_digest": self.checkpoint_digest,
        }


@dataclass(frozen=True)
class LiveLeaseRef:
    lease_id: str
    token: str | None
    region_rev: int

    def __post_init__(self):
        canonical_uuid(self.lease_id, where="lease_id")
        if (self.token is not None
                and (not isinstance(self.token, str)
                     or _TOKEN_RE.fullmatch(self.token) is None)):
            raise LiveProtocolError(
                "lease token must be null or 32..256 base64url characters")
        _safe_int(self.region_rev, where="region_rev")

    @classmethod
    def from_dict(cls, value):
        _exact_keys(value, ("lease_id", "token", "region_rev"), where="lease")
        return cls(value["lease_id"], value["token"], value["region_rev"])

    def to_dict(self):
        return {
            "lease_id": self.lease_id,
            "token": self.token,
            "region_rev": self.region_rev,
        }


def _canonical_utc_time(value, *, where):
    if not isinstance(value, str) or _UTC_TIME_RE.fullmatch(value) is None:
        raise LiveProtocolError("%s must be canonical RFC3339 UTC" % where)
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise LiveProtocolError("%s is not a valid UTC timestamp" % where) from None
    if parsed.tzinfo != timezone.utc:
        raise LiveProtocolError("%s must use UTC" % where)
    return parsed


@dataclass(frozen=True)
class LiveLeaseGrant:
    """The authoritative full lease record used by REST/lease WS messages.

    Operation envelopes carry only :class:`LiveLeaseRef`; the service looks
    that reference up against this authoritative record.  ``token=None`` is
    the explicit redacted representation used in broadcasts/notices and is
    accepted only by :meth:`from_notice_dict`, not the default parser.
    """

    lease_id: str
    project_id: str
    document_id: str
    epoch: LiveEpoch
    holder_actor_id: str
    region: dict
    region_rev: int
    granted_server_seq: int
    issued_at: str
    expires_at: str
    status: str
    token: str | None

    def __post_init__(self):
        canonical_uuid(self.lease_id, where="lease_id")
        canonical_service_id(self.project_id, where="project_id")
        canonical_service_id(self.document_id, where="document_id")
        if not isinstance(self.epoch, LiveEpoch):
            raise LiveProtocolError("lease epoch must be a LiveEpoch")
        canonical_uuid(self.holder_actor_id, where="holder_actor_id")
        canonical_region = validate_region(self.region)
        if canonical_region != self.region:
            raise LiveProtocolError("lease region is not canonical")
        object.__setattr__(self, "region", _freeze_json(canonical_region))
        _safe_int(self.region_rev, where="region_rev")
        _safe_int(self.granted_server_seq, where="granted_server_seq")
        issued = _canonical_utc_time(self.issued_at, where="issued_at")
        expires = _canonical_utc_time(self.expires_at, where="expires_at")
        lifetime = (expires - issued).total_seconds()
        if not 0 < lifetime <= 60:
            raise LiveProtocolError("lease lifetime must be in (0, 60] seconds")
        if self.status not in LEASE_STATUSES:
            raise LiveProtocolError("unknown lease status %r" % self.status)
        if (self.token is not None
                and (not isinstance(self.token, str)
                     or _TOKEN_RE.fullmatch(self.token) is None)):
            raise LiveProtocolError(
                "lease token must be null or 32..256 base64url characters")

    @classmethod
    def from_dict(cls, value, *, allow_redacted=False):
        _exact_keys(value, (
            "wire", "version", "lease_id", "project_id", "document_id",
            "epoch", "holder_actor_id", "region", "region_rev",
            "granted_server_seq", "issued_at", "expires_at", "status",
            "token",
        ), where="lease grant")
        if (value["wire"] != LEASE_WIRE_NAME
                or value["version"] != WIRE_VERSION):
            raise LiveProtocolError("unsupported live lease wire version")
        if value["token"] is None and not allow_redacted:
            raise LiveProtocolError("authoritative lease grant has no token")
        return cls(
            lease_id=value["lease_id"], project_id=value["project_id"],
            document_id=value["document_id"],
            epoch=LiveEpoch.from_dict(value["epoch"]),
            holder_actor_id=value["holder_actor_id"],
            region=validate_region(value["region"]),
            region_rev=value["region_rev"],
            granted_server_seq=value["granted_server_seq"],
            issued_at=value["issued_at"], expires_at=value["expires_at"],
            status=value["status"], token=value["token"],
        )

    @classmethod
    def from_notice_dict(cls, value):
        return cls.from_dict(value, allow_redacted=True)

    @classmethod
    def from_json(cls, payload, *, allow_redacted=False):
        return cls.from_dict(
            parse_json_bytes(payload), allow_redacted=allow_redacted)

    def to_dict(self, *, redact_token=False):
        return {
            "wire": LEASE_WIRE_NAME,
            "version": WIRE_VERSION,
            "lease_id": self.lease_id,
            "project_id": self.project_id,
            "document_id": self.document_id,
            "epoch": self.epoch.to_dict(),
            "holder_actor_id": self.holder_actor_id,
            "region": _thaw_json(self.region),
            "region_rev": self.region_rev,
            "granted_server_seq": self.granted_server_seq,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "status": self.status,
            "token": None if redact_token else self.token,
        }

    def to_json(self, *, redact_token=False):
        return canonical_json_bytes(self.to_dict(redact_token=redact_token))

    def to_ref(self, *, redact_token=False):
        return LiveLeaseRef(
            self.lease_id, None if redact_token else self.token,
            self.region_rev)


def _anchor(value, *, where):
    _exact_keys(value, ("atom_id", "affinity"), where=where)
    reference = value["atom_id"]
    if reference is not None:
        atom_id(reference, where=where + ".atom_id")
    affinity = value["affinity"]
    if affinity not in ("before", "after"):
        raise LiveProtocolError(where + ".affinity is invalid")
    return {"atom_id": reference, "affinity": affinity}


def validate_region(value):
    if not isinstance(value, dict):
        raise LiveProtocolError("region must be an object")
    kind = value.get("type")
    if kind == "flow_gap":
        _exact_keys(
            value, ("type", "left_atom_id", "right_atom_id", "line_ids"),
            where="region")
        left, right = value["left_atom_id"], value["right_atom_id"]
        if left is not None:
            atom_id(left, where="region.left_atom_id")
        if right is not None:
            atom_id(right, where="region.right_atom_id")
        return {**value, "line_ids": _line_ids(
            value["line_ids"], where="region.line_ids", exactly_one=True)}
    if kind == "flow_span":
        _exact_keys(
            value, ("type", "start", "end", "line_ids"), where="region")
        start = _anchor(value["start"], where="region.start")
        end = _anchor(value["end"], where="region.end")
        if start["atom_id"] is None and start["affinity"] != "before":
            raise LiveProtocolError("null span start must have before affinity")
        if end["atom_id"] is None and end["affinity"] != "after":
            raise LiveProtocolError("null span end must have after affinity")
        return {"type": kind, "start": start, "end": end,
                "line_ids": _line_ids(
                    value["line_ids"], where="region.line_ids")}
    if kind == "atom":
        _exact_keys(value, ("type", "atom_id", "line_ids"), where="region")
        atom_id(value["atom_id"], where="region.atom_id")
        return {**value, "line_ids": _line_ids(
            value["line_ids"], where="region.line_ids", exactly_one=True)}
    if kind == "float":
        _exact_keys(value, ("type", "float_id"), where="region")
        float_id(value["float_id"], where="region.float_id")
        return dict(value)
    if kind == "page":
        _exact_keys(value, ("type", "page_id"), where="region")
        page_id(value["page_id"], where="region.page_id")
        return dict(value)
    if kind == "document":
        _exact_keys(value, ("type", "field"), where="region")
        if value["field"] not in DOCUMENT_FIELDS:
            raise LiveProtocolError("unknown document region field")
        return dict(value)
    raise LiveProtocolError("unknown region type %r" % kind)


def _validate_body(kind, body, op_id_value):
    if not isinstance(body, dict):
        raise LiveProtocolError("body must be an object")
    if len(canonical_json_bytes(body, max_bytes=MAX_BODY_BYTES)) > MAX_BODY_BYTES:
        raise LiveProtocolError("body exceeds the byte limit")
    if kind == "flow.splice":
        _exact_keys(
            body, ("delete_atom_ids", "insert", "line_changes"), where="body")
        deleted, inserted = body["delete_atom_ids"], body["insert"]
        if not isinstance(deleted, list) or len(deleted) > MAX_SPLICE_ITEMS:
            raise LiveProtocolError("delete_atom_ids is not a bounded array")
        if not isinstance(inserted, list) or len(inserted) > MAX_SPLICE_ITEMS:
            raise LiveProtocolError("insert is not a bounded array")
        if len(set(deleted)) != len(deleted):
            raise LiveProtocolError("delete_atom_ids contains a duplicate")
        for i, identifier in enumerate(deleted):
            atom_id(identifier, where="body.delete_atom_ids[%d]" % i)
        seen = set()
        for i, item in enumerate(inserted):
            _exact_keys(item, ("atom_id", "glyph"), where="body.insert[%d]" % i)
            expected = inserted_entity_id("a", op_id_value, i)
            if item["atom_id"] != expected:
                raise LiveProtocolError(
                    "inserted atom id must be %s" % expected)
            if item["atom_id"] in seen:
                raise LiveProtocolError("insert contains a duplicate atom id")
            seen.add(item["atom_id"])
            if not isinstance(item["glyph"], dict):
                raise LiveProtocolError("inserted glyph must be an object")
        changes = body["line_changes"]
        _exact_keys(changes, ("created", "retired"), where="body.line_changes")
        created = _line_ids(
            changes["created"], where="body.line_changes.created") \
            if changes["created"] else []
        retired = _line_ids(
            changes["retired"], where="body.line_changes.retired") \
            if changes["retired"] else []
        if not isinstance(changes["created"], list):
            raise LiveProtocolError("body.line_changes.created must be an array")
        if not isinstance(changes["retired"], list):
            raise LiveProtocolError("body.line_changes.retired must be an array")
        inserted_set = {item["atom_id"] for item in inserted}
        deleted_set = set(deleted)
        if any(identifier[2:] not in inserted_set for identifier in created):
            raise LiveProtocolError("created line id is not an inserted atom")
        if any(identifier == "l:start" or identifier[2:] not in deleted_set
               for identifier in retired):
            raise LiveProtocolError("retired line id is not a deleted atom")
        return
    if kind == "atom.replace":
        _exact_keys(body, ("atom_id", "glyph"), where="body")
        atom_id(body["atom_id"], where="body.atom_id")
        if not isinstance(body["glyph"], dict):
            raise LiveProtocolError("replacement glyph must be an object")
        return
    if kind == "float.put":
        _exact_keys(body, ("float_id", "float"), where="body")
        float_id(body["float_id"], where="body.float_id")
        if not isinstance(body["float"], dict):
            raise LiveProtocolError("float payload must be an object")
        return
    if kind == "float.delete":
        _exact_keys(body, ("float_id",), where="body")
        float_id(body["float_id"], where="body.float_id")
        return
    if kind == "float.reparent":
        _exact_keys(
            body, ("float_id", "page_id", "placement"), where="body")
        float_id(body["float_id"], where="body.float_id")
        page_id(body["page_id"], where="body.page_id")
        if not isinstance(body["placement"], dict):
            raise LiveProtocolError("placement must be an object")
        return
    if kind == "page.put":
        _exact_keys(body, ("page_id", "page"), where="body")
        page_id(body["page_id"], where="body.page_id")
        if not isinstance(body["page"], dict):
            raise LiveProtocolError("page payload must be an object")
        return
    if kind == "page.delete":
        _exact_keys(body, ("page_id",), where="body")
        page_id(body["page_id"], where="body.page_id")
        return
    if kind == "page.move":
        _exact_keys(body, ("page_id", "after_page_id"), where="body")
        page_id(body["page_id"], where="body.page_id")
        if body["after_page_id"] is not None:
            page_id(body["after_page_id"], where="body.after_page_id")
        return
    if kind == "document.set":
        _exact_keys(body, ("field", "value"), where="body")
        if body["field"] not in DOCUMENT_FIELDS - {"checkpoint"}:
            raise LiveProtocolError("unknown document.set field")
        return
    if kind == "checkpoint.restore":
        _exact_keys(
            body, ("checkpoint_id", "checkpoint_digest"), where="body")
        canonical_uuid(body["checkpoint_id"], where="body.checkpoint_id")
        digest_string(body["checkpoint_digest"], where="body.checkpoint_digest")
        return
    raise LiveProtocolError("unknown operation kind")


@dataclass(frozen=True)
class LiveOperation:
    project_id: str
    document_id: str
    epoch: LiveEpoch
    op_id: str
    actor_id: str
    client_seq: int
    base_server_seq: int
    server_seq: int | None
    lease: LiveLeaseRef
    region: dict
    before_hash: str
    kind: str
    body: dict
    deps: tuple[str, ...]
    body_digest: str

    def __post_init__(self):
        canonical_service_id(self.project_id, where="project_id")
        canonical_service_id(self.document_id, where="document_id")
        canonical_uuid(self.op_id, where="op_id")
        canonical_uuid(self.actor_id, where="actor_id")
        _safe_int(self.client_seq, where="client_seq", minimum=1)
        _safe_int(self.base_server_seq, where="base_server_seq")
        if self.server_seq is not None:
            _safe_int(self.server_seq, where="server_seq", minimum=1)
            if self.lease.token is not None:
                raise LiveProtocolError(
                    "an assigned operation must carry a redacted lease token")
        elif self.lease.token is None:
            raise LiveProtocolError(
                "an unassigned operation submission requires a lease token")
        region = validate_region(self.region)
        if region != self.region:
            raise LiveProtocolError("region is not canonical")
        object.__setattr__(self, "region", _freeze_json(region))
        digest_string(self.before_hash, where="before_hash")
        if self.kind not in OP_KINDS:
            raise LiveProtocolError("unknown operation kind %r" % self.kind)
        if not isinstance(self.deps, tuple) or len(self.deps) > MAX_DEPENDENCIES:
            raise LiveProtocolError("deps.assets is not a bounded array")
        if tuple(sorted(set(self.deps))) != self.deps:
            raise LiveProtocolError("deps.assets must be sorted and unique")
        for i, dependency in enumerate(self.deps):
            digest_string(dependency, where="deps.assets[%d]" % i)
        detached_body = _detach_json(self.body, max_bytes=MAX_BODY_BYTES)
        _validate_body(self.kind, detached_body, self.op_id)
        object.__setattr__(self, "body", _freeze_json(detached_body))
        digest_string(self.body_digest, where="body_digest")
        expected = canonical_digest(detached_body, max_bytes=MAX_BODY_BYTES)
        if self.body_digest != expected:
            raise LiveDigestMismatch("body_digest does not match body")
        # Cross-field region/body invariants are cheap enough to reject here.
        rtype = self.region["type"]
        allowed_regions = {
            "flow.splice": {"flow_gap", "flow_span"},
            "atom.replace": {"atom"},
            "float.put": {"float"},
            "float.delete": {"float"},
            "float.reparent": {"float"},
            "page.put": {"page"},
            "page.delete": {"page"},
            "page.move": {"page"},
            "document.set": {"document"},
            "checkpoint.restore": {"document"},
        }[self.kind]
        if rtype not in allowed_regions:
            raise LiveProtocolError("operation kind does not match its region")
        named_id = {
            "atom.replace": ("atom_id", "atom_id"),
            "float.put": ("float_id", "float_id"),
            "float.delete": ("float_id", "float_id"),
            "float.reparent": ("float_id", "float_id"),
            "page.put": ("page_id", "page_id"),
            "page.delete": ("page_id", "page_id"),
            "page.move": ("page_id", "page_id"),
        }.get(self.kind)
        if named_id is not None:
            region_key, body_key = named_id
            if self.region[region_key] != self.body[body_key]:
                raise LiveProtocolError("region id does not match body id")
        if self.kind == "document.set" and self.region["field"] != self.body["field"]:
            raise LiveProtocolError("document field does not match region")
        if (self.kind == "checkpoint.restore"
                and self.region["field"] != "checkpoint"):
            raise LiveProtocolError("checkpoint.restore needs checkpoint region")

    @classmethod
    def create(cls, *, project_id, document_id, epoch, op_id, actor_id,
               client_seq, base_server_seq, lease, region, before_hash, kind,
               body, deps=(), server_seq=None):
        if not isinstance(epoch, LiveEpoch):
            epoch = LiveEpoch.from_dict(epoch)
        if not isinstance(lease, LiveLeaseRef):
            lease = LiveLeaseRef.from_dict(lease)
        deps = tuple(sorted(set(deps)))
        detached_body = _detach_json(body, max_bytes=MAX_BODY_BYTES)
        return cls(
            project_id=project_id, document_id=document_id, epoch=epoch,
            op_id=op_id, actor_id=actor_id, client_seq=client_seq,
            base_server_seq=base_server_seq, server_seq=server_seq,
            lease=lease, region=validate_region(region),
            before_hash=before_hash, kind=kind, body=detached_body, deps=deps,
            body_digest=canonical_digest(
                detached_body, max_bytes=MAX_BODY_BYTES),
        )

    @classmethod
    def from_dict(cls, value):
        _exact_keys(value, (
            "wire", "version", "project_id", "document_id", "epoch",
            "op_id", "actor_id", "client_seq", "base_server_seq",
            "server_seq", "lease", "region", "before_hash", "kind",
            "body", "deps", "body_digest",
        ), where="operation")
        if value["wire"] != WIRE_NAME or value["version"] != WIRE_VERSION:
            raise LiveProtocolError("unsupported live operation wire version")
        deps = value["deps"]
        _exact_keys(deps, ("assets",), where="deps")
        if not isinstance(deps["assets"], list):
            raise LiveProtocolError("deps.assets must be an array")
        return cls(
            project_id=value["project_id"],
            document_id=value["document_id"],
            epoch=LiveEpoch.from_dict(value["epoch"]),
            op_id=value["op_id"], actor_id=value["actor_id"],
            client_seq=value["client_seq"],
            base_server_seq=value["base_server_seq"],
            server_seq=value["server_seq"],
            lease=LiveLeaseRef.from_dict(value["lease"]),
            region=validate_region(value["region"]),
            before_hash=value["before_hash"], kind=value["kind"],
            body=value["body"], deps=tuple(deps["assets"]),
            body_digest=value["body_digest"],
        )

    @classmethod
    def from_json(cls, payload):
        return cls.from_dict(parse_json_bytes(payload))

    def to_dict(self):
        return {
            "wire": WIRE_NAME,
            "version": WIRE_VERSION,
            "project_id": self.project_id,
            "document_id": self.document_id,
            "epoch": self.epoch.to_dict(),
            "op_id": self.op_id,
            "actor_id": self.actor_id,
            "client_seq": self.client_seq,
            "base_server_seq": self.base_server_seq,
            "server_seq": self.server_seq,
            "lease": self.lease.to_dict(),
            "region": _thaw_json(self.region),
            "before_hash": self.before_hash,
            "kind": self.kind,
            "body": _thaw_json(self.body),
            "deps": {"assets": list(self.deps)},
            "body_digest": self.body_digest,
        }

    def to_json(self):
        return canonical_json_bytes(self.to_dict())

    def assigned(self, server_seq, *, redact_token=True):
        """Return the service-assigned operation, redacting capability by default."""
        _safe_int(server_seq, where="server_seq", minimum=1)
        lease = (LiveLeaseRef(self.lease.lease_id, None, self.lease.region_rev)
                 if redact_token else self.lease)
        return replace(self, server_seq=server_seq, lease=lease)


__all__ = [
    "WIRE_NAME", "WIRE_VERSION", "LEASE_WIRE_NAME", "MAX_ENVELOPE_BYTES",
    "MAX_BODY_BYTES", "MAX_REGION_LINE_IDS", "LiveProtocolError",
    "LiveDigestMismatch", "LiveEpoch", "LiveLeaseRef", "LiveLeaseGrant",
    "LiveOperation", "canonical_json_bytes", "canonical_digest",
    "canonical_uuid", "canonical_service_id", "digest_string",
    "validate_region", "atom_id",
    "float_id", "page_id", "line_id", "line_id_for_break",
    "line_id_for_newline",
    "baseline_entity_id", "inserted_entity_id",
]
