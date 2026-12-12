"""
monolith_core.canonical_hash -- the one canonical serialisation of plain
values, and its SHA-256 digest.  Qt-free; imports nothing from the rest of
Monolith.

Two things key on values and must give equal keys for equal values in every
run, on every machine: the artifact keys of the cache, rendering and
compilation build sheet (monolith_core.artifact_key -- "never key from Python
object identity, unordered repr, wall-clock time") and the performance
ledger's key digests (monolith_core.perf_ledger).  Both use this module, so
the serialisation lives in one place.

CANONICAL VALUES are None, booleans, integers, floats, strings, bytes, tuples
and lists of canonical values, sets of canonical values (serialised in the
sorted order of their members' serialisations, so set order never matters),
and dicts whose keys are strings and whose values are canonical (serialised
in sorted key order).  Each value is tagged with its type and every
variable-length part is length-prefixed, so no two different values -- ``1``
and ``"1"``, ``True`` and ``1``, ``("ab",)`` and ``("a", "b")`` -- share a
serialisation.  Lists and tuples have distinct tags.  Finite floats are written
with ``repr`` after signed-zero normalization; NaN and infinities are rejected.
The byte stream has a schema-v2 prefix, and recursive containers are checked
for cycles and excessive depth.  Anything else -- an object compared by
identity, a pixmap, a page -- has no
canonical serialisation: :func:`canonical_bytes` raises TypeError for it and
:func:`try_canonical_bytes` returns None.
"""

import hashlib
import math


# Versioned prefix: consumers that persist digests must not reinterpret a
# version-1 digest under the corrected type/equality rules below.
CANONICAL_SCHEMA_VERSION = 2
_PREFIX = b"monolith-canonical-v2\x00"
MAX_CANONICAL_DEPTH = 64


def _encode(value, out, active, depth):
    if depth > MAX_CANONICAL_DEPTH:
        raise ValueError("canonical value exceeds the maximum nesting depth")
    if value is None:
        out.append(b"N")
    elif value is True:
        out.append(b"T")
    elif value is False:
        out.append(b"F")
    elif isinstance(value, int):
        out.append(b"i%d;" % value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite floats have no canonical serialisation")
        # Python considers positive and negative zero equal.  Their canonical
        # representation must therefore also be equal.
        if value == 0.0:
            value = 0.0
        out.append(b"f" + repr(value).encode("ascii") + b";")
    elif isinstance(value, str):
        data = value.encode("utf-8", "surrogatepass")
        out.append(b"s%d:" % len(data))
        out.append(data)
    elif isinstance(value, (bytes, bytearray)):
        out.append(b"b%d:" % len(value))
        out.append(bytes(value))
    elif isinstance(value, (tuple, list)):
        marker = id(value)
        if marker in active:
            raise ValueError("canonical value contains a cycle")
        active.add(marker)
        try:
            # Lists and tuples are not equal values and must not alias.
            out.append((b"[%d:" if isinstance(value, list) else b"(%d:")
                       % len(value))
            for item in value:
                _encode(item, out, active, depth + 1)
            out.append(b"]" if isinstance(value, list) else b")")
        finally:
            active.remove(marker)
    elif isinstance(value, (frozenset, set)):
        marker = id(value)
        if marker in active:
            raise ValueError("canonical value contains a cycle")
        active.add(marker)
        try:
            parts = []
            for item in value:
                sub = []
                _encode(item, sub, active, depth + 1)
                parts.append(b"".join(sub))
            parts.sort()
            out.append(b"{%d:" % len(parts))
            out.extend(parts)
            out.append(b"}")
        finally:
            active.remove(marker)
    elif isinstance(value, dict):
        marker = id(value)
        if marker in active:
            raise ValueError("canonical value contains a cycle")
        active.add(marker)
        try:
            keys = list(value)
            for key in keys:
                if not isinstance(key, str):
                    raise TypeError("a canonical dict has string keys, not %s"
                                    % type(key).__name__)
            keys.sort()
            out.append(b"<%d:" % len(keys))
            for key in keys:
                _encode(key, out, active, depth + 1)
                _encode(value[key], out, active, depth + 1)
            out.append(b">")
        finally:
            active.remove(marker)
    else:
        raise TypeError("%s has no canonical serialisation"
                        % type(value).__name__)


def canonical_bytes(value):
    """``value``'s canonical serialisation (see the module docstring).
    TypeError when it holds a value without one."""
    out = [_PREFIX]
    _encode(value, out, set(), 0)
    return b"".join(out)


def try_canonical_bytes(value):
    """``value``'s canonical serialisation, or None when it has none."""
    try:
        return canonical_bytes(value)
    except (TypeError, ValueError):
        return None


def digest(value):
    """The SHA-256 hex digest of ``value``'s canonical serialisation
    (TypeError when it has none)."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


__all__ = ("CANONICAL_SCHEMA_VERSION", "MAX_CANONICAL_DEPTH",
           "canonical_bytes", "try_canonical_bytes", "digest")
