"""Canonical, Qt-free TeX reference-key validation."""

import re


_UNSAFE_TEX_KEY = re.compile(r"[^A-Za-z0-9:_.-]+")


def tex_safe_key(raw, fallback="ref"):
    """Return a key safe for unescaped ``cite``, ``label``, and ``ref`` use.

    Characters outside the conventional BibTeX-safe ASCII alphabet are
    removed. Uniqueness remains the caller's responsibility because callers
    own their respective citation/equation key spaces.
    """
    value = _UNSAFE_TEX_KEY.sub("", str(raw or ""))
    return value or fallback


__all__ = ("tex_safe_key",)
