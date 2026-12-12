"""Validation for values that cross the collaboration service boundary."""

import unicodedata
from uuid import UUID


_BADGE_PADDING = " \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000"
_BIDI_CONTROLS = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"


def normalize_project_badge(value):
    if not isinstance(value, str):
        return None
    badge = unicodedata.normalize("NFC", value).strip(_BADGE_PADDING)
    if not 1 <= len(badge) <= 25 or any(char in _BIDI_CONTROLS for char in badge):
        return None
    categories = [unicodedata.category(char) for char in badge]
    if any(category in ("Cc", "Cs", "Zl", "Zp") for category in categories):
        return None
    return badge if any(category[0] in "LNPS" for category in categories) else None


def is_id(value):
    try:
        parsed = UUID(value)
        return parsed.version == 4 and str(parsed) == value
    except (ValueError, TypeError, AttributeError):
        return False
