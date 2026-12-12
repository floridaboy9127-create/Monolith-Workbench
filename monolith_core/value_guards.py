#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_core.value_guards -- Qt-free, dependency-free primitives for
keeping a malformed value -- a NaN, an Infinity, a lone UTF-16 surrogate,
a wrong-typed persisted field, an unhashable collection member -- out of
document state built from untrusted input: a hand-edited or corrupted
.mono file, or a live path that never passed through JSON parsing at all
(finding I-06, 2026-09-04 audit; C19-M-02 and C19-M-03, 2026-09-19 audit).

Every value this module guards shares the same failure shape everywhere in
this codebase it was found: a value is accepted at construction, load, or
mutation time, sits quietly in the model and in memory, and only fails --
or silently corrupts a persisted preference -- much later and far from its
origin, with no indication of which field or edit caused it. doc_store.py
already closes the non-finite-number and lone-surrogate cases at the
FILE-LOAD boundary (_reject_nonfinite_json_constant,
_check_unicode_scalars). What neither of those two functions can reach is
a value that enters the model WITHOUT ever passing through JSON parsing at
all -- typed at the keyboard, decoded from a clipboard payload, handed
directly to a public constructor or setter -- or a value that DID pass
through JSON parsing but decoded to the wrong TYPE for the field it fills
(a string where a boolean was expected, most commonly). This module is the
single, reused choke point for exactly those paths, so every call site
that used to restate its own try/float()/except plus a bare comparison --
which rejects NaN only by accident (every comparison against NaN is
False) and never rejects +/-Infinity (`float('inf') > 0.0` is True) -- or
its own naive `bool(value)` coercion -- which accepts any nonempty string,
including the string "false" -- can route through one correct
implementation instead.

Imports nothing but the standard library, so it sits at the base of the
core layer with no cycle risk -- the same position text_format.py and
text_styles.py already occupy -- and is safe for any monolith_core module
to import.
"""

import math


def finite_or(value, default, *, floor=None, strict_floor=False):
    """Coerce ``value`` to a finite ``float``, honoring an optional lower
    bound, or return ``default`` when it cannot.

    Three independent ways a value is rejected, all landing on the same
    ``default``:

    - it cannot convert to ``float`` at all (``TypeError`` / ``ValueError``,
      including when ``value`` is ``None``);
    - it converts but is NaN or +/-Infinity (``math.isfinite`` is False);
    - a ``floor`` was given and the value does not clear it: ``>= floor``
      by default, or strictly ``> floor`` when ``strict_floor`` is True.

    A valid value that clears every check is returned as a plain float,
    unchanged in value -- so every existing caller's accept path is
    byte-for-byte what it was before this function existed; only the
    reject path gained the missing ``math.isfinite`` test.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(v):
        return default
    if floor is not None:
        if strict_floor:
            if not (v > floor):
                return default
        else:
            if not (v >= floor):
                return default
    return v


def clamp_finite(value, lo, default):
    """Coerce ``value`` to a finite ``float`` clamped up to at least ``lo``,
    or return ``default`` when it cannot convert or is not finite.

    QA-H1 (2026-09-06 audit): ``Figure``'s ``width_pt``/``height_pt`` used a
    bare ``max(_MIN_FIGURE_PT, float(value))`` with no ``math.isfinite``
    check, so ``float('inf')`` passed straight through ``max()`` unclamped
    and later failed the strict JSON writer far from where it was set. This
    is the same clamp-on-construction discipline ``TextBoxModel.width_pt``
    already carried in a private ``_clampf`` -- promoted here so every
    intrinsic-geometry field that clamps to a floor shares this ONE audited
    implementation (``TextBoxModel`` now calls it directly; the private copy
    was retired in the 2026-09-07 audit, D-08). Distinct from ``finite_or``'s ``floor``: ``finite_or`` REJECTS a
    value below its floor (falls to ``default``), while this CLAMPS it up
    to ``lo`` -- the two are not interchangeable, and using ``finite_or`` in
    ``Figure`` would have silently changed the accept path for every
    legitimate width already below ``_MIN_FIGURE_PT``, not just closed the
    non-finite gap.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(v):
        return float(default)
    return v if v >= lo else float(lo)


def strict_bool(value, default):
    """Return ``value`` unchanged when it is an actual ``bool``, otherwise
    ``default``.

    C19-M-02 (2026-09-19 audit): a malformed or hand-edited save can put ANY
    JSON scalar where a boolean was expected -- most commonly the STRING
    ``"false"``, which a naive ``bool(value)`` call accepts as truthy (every
    nonempty string is truthy in Python), silently flipping a persisted
    "off" setting to "on" on load. The audit's own boundary matrix supplied
    the string ``"false"`` to 35 persisted boolean fields across six modules
    and all 35 came back ``True``; the real JSON boolean ``false`` was
    unaffected, isolating the naive coercion itself as the defect.

    This closes it the same way this module's other guards close their own
    boundary: a value that is not already the expected TYPE falls back to
    the caller-supplied ``default`` -- the field's own documented default --
    rather than being coerced through a wider truthiness test that cannot
    tell a deliberate JSON ``false`` from a stray, meaningless string. This
    is deliberately a type check, not a string parse: attempting to
    special-case ``"false"``/``"description"``/``"0"`` etc. as recognized
    spellings of boolean values would still leave every OTHER malformed
    scalar (an int, a list, a null where a value was expected) needing the
    same default fallback, so the single type check already covers the
    complete failure space this module's other guards are built around,
    with no wider surface to get wrong. An actual ``bool`` is returned
    unchanged; ``isinstance`` correctly excludes plain ``0``/``1`` ints
    (which are truthy of a different kind) despite ``bool`` being an ``int``
    subclass in Python, so a persisted integer flag is not mistaken for one
    already-decoded boolean.
    """
    return value if isinstance(value, bool) else default


def safe_choice(value, valid_values, default=None):
    """Return ``value`` unchanged when it is a member of ``valid_values``,
    otherwise ``default``.

    Guards the ``value in valid_values`` test itself: membership in a
    ``set``/``frozenset``/``dict`` requires ``value`` to be hashable, so an
    unhashable value (a list or dict, typically from a malformed or
    hand-edited save file) raises ``TypeError`` computing that hash instead
    of simply failing to match -- the same failure shape this module's other
    two functions already close for a non-finite number and a lone
    surrogate. Any other non-membership (an unknown-but-hashable value)
    falls back to ``default`` exactly as the bare ``value if value in
    valid_values else default`` idiom already did; only the unhashable case
    is new."""
    try:
        return value if value in valid_values else default
    except TypeError:
        return default


def is_hashable(value):
    """True iff ``value`` can be hashed without raising.

    C19-M-03 (2026-09-19 audit): membership in a set/frozenset/dict, or use
    as a dict key or a set element, all compute ``hash(value)`` first -- a
    mapping (or any other unhashable type) supplied where a hashable
    scalar identifier was expected (a malformed or hand-edited save's PMID
    list, source-name list, ...) raises ``TypeError`` doing so, rather than
    simply failing to match or being skipped as invalid the way an
    ordinary wrong-shaped scalar already is elsewhere in this codebase.

    This is the same failure shape ``safe_choice`` immediately above
    already closes for a ``value in valid_values`` membership test; this is
    the analogous guard for the two constructs ``safe_choice`` cannot
    cover -- ``dict[key]`` / ``dict.get(key)`` keying and ``set.add(value)``
    insertion -- neither of which has an ``in`` expression of its own to
    wrap, so the hashability check has to be made explicit BEFORE the call
    instead of caught around it.

    Deliberately does not attempt to coerce an unhashable value into some
    canonical hashable form (e.g. serialising a dict to use as a key): a
    malformed collection member has no defensible canonical identity to
    invent, so the correct, safe response is the same one this module's
    other guards already give a wrong-shaped value -- the caller skips it --
    not a fabricated substitute."""
    try:
        hash(value)
    except TypeError:
        return False
    return True


def safe_list(value, default=()):
    """Return ``value`` unchanged when it is a ``list`` or ``tuple``,
    otherwise ``default``.

    A malformed or hand-edited save can carry any JSON type where an array
    was expected -- a bare number, ``null``, a boolean -- and a plain ``for
    row in value`` loop raises ``TypeError`` immediately on such a value,
    before any per-element validation the caller already does gets a chance
    to run. ``dict.get(key, [])`` alone does not close this: that default
    only ever applies when the key is ABSENT, not when it is present with
    the wrong type -- exactly the gap this closes."""
    return value if isinstance(value, (list, tuple)) else default


def valid_text(value, default=""):
    """Return ``value`` unchanged when it is a ``str`` containing no lone
    UTF-16 surrogate codepoint (U+D800-U+DFFF), otherwise ``default``.

    A lone surrogate cannot arrive through a file's raw bytes -- those are
    decoded with strict UTF-8, which already refuses one encoded directly
    (see ``doc_store._check_unicode_scalars``, which guards that exact
    boundary for every LOADED document).  It CAN arrive through a live
    path that never touches JSON decoding at all: a raw keystroke from a
    malformed IME sequence reaching ``Document.insert_char``, or a
    clipboard payload decoded by ``json.loads()`` elsewhere, whose
    unpaired ``\\uD800``-``\\uDFFF`` escape is combined into a genuine
    surrogate codepoint by the exact mechanism ``_check_unicode_scalars``
    was written to catch at load -- just never caught here, because these
    live paths never call it.

    A non-``str`` value fails the ``isinstance`` check and also falls
    through to ``default``, so this doubles as a defensive type guard for
    a call site that received the wrong type entirely.
    """
    if not isinstance(value, str):
        return default
    for ch in value:
        if 0xD800 <= ord(ch) <= 0xDFFF:
            return default
    return value
