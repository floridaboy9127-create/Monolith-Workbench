"""Validation for lowercase SHA-256 identifiers used as path components."""

_HEX = frozenset("0123456789abcdef")


def require_sha256_hex(value, *, name="SHA-256 digest"):
    if (type(value) is not str or len(value) != 64
            or any(character not in _HEX for character in value)):
        raise ValueError("%s must be 64 lowercase hexadecimal characters" % name)
    return value


__all__ = ("require_sha256_hex",)
