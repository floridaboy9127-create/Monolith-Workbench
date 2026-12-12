#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_core.style_guide -- the Qt-free definition of a DOCUMENT STYLE GUIDE,
the value object a document carries to say "this is what the body of
this manuscript is supposed to look like".

A guide has exactly two halves, and they are deliberately disjoint:

  DOCUMENT HALF -- the four document-level spacing fields the layout engine
  reads through ``Document.margins_pt`` and ``layout.flow``:

      line_height_factor   multiple of the font size used as the line advance
      paragraph_gap_pt     vertical space inserted at a paragraph break
      side_margin_pt       LEFT and RIGHT page margins (linked)
      vert_margin_pt       TOP and BOTTOM page margins (linked)

  APPEARANCE HALF -- a COMPLETE character-appearance bundle in the shape
  ``monolith_core.text_format`` defines, i.e. every key in ``FORMAT_KEYS``:

      scale_idx  size_pt_override  bold  shape  family  color  underline  box

The appearance half is complete rather than partial on purpose.
``text_format.format_matches`` compares canonicalised eight-key bundles, so a
partial baseline would never equal a real glyph's bundle and the baseline-match
test at the heart of this feature would silently match nothing.

WHY A DOCUMENT NEEDS THIS AS A STORED VALUE, NOT JUST AS AN ACTION
-----------------------------------------------------------------
Applying a guide re-stamps only the glyphs that still match the OUTGOING
guide's appearance -- that is what distinguishes "this text looks like this
because the guide said so" from "this text looks like this because I chose it".
That test is only possible if the document remembers which guide it is
currently under, so the guide is stored on the Document and serialised with it.

ROUND-TRIP STABILITY IS A HARD REQUIREMENT, AND IT IS WHY THIS MODULE CLAMPS
---------------------------------------------------------------------------
A re-stamped glyph is rebuilt through ``glyph_from_dict``, whose ``Glyph``
constructor clamps ``scale_idx`` into [0, 9], drops a non-positive
``size_pt_override`` to ``None``, and drops an unknown ``underline`` / ``box``
key to ``None``.  If a guide were allowed to hold a value the constructor would
alter, then a glyph stamped FROM that guide would not MATCH that guide on the
next application, and the baseline test would decay: the guide's own text would
start reading as hand-styled and would stop being maintained.

So this module applies exactly the same clamps the ``Glyph`` constructor
applies, at construction time.  The property that matters, and that the module
exists to guarantee, is:

    extract_format(glyph_to_dict(glyph_from_dict(
        merge_format(d, guide.appearance)))) == guide.appearance

for any plain-text glyph dict ``d``.  Everything else here follows from it.

NO DEFAULTS LIVE HERE
---------------------
This module deliberately defines no default guide and duplicates no project
constant.  ``LINE_HEIGHT_FACTOR``, ``PARAGRAPH_GAP_PT``, ``PAGE_MARGIN_L_PT``
and ``PAGE_MARGIN_T_PT`` belong to ``monolith_core.models``, and models imports
this module (not the other way round), so restating their values here would
create a second authority that could drift.  ``Document.default_style_guide()``
builds the default from the real constants and hands it in.

Imports only the standard library plus ``text_format`` and ``text_styles``
-- both leaf modules that import nothing from the model -- so this sits at
the base of the core layer with no cycle risk, exactly like ``text_format``
itself.
"""

import math

from monolith_core.text_format import FORMAT_KEYS, extract_format
from monolith_core.text_styles import (
    UNDERLINE_KEYS as _UNDERLINE_KEYS,
    BOX_KEYS as _BOX_KEYS,
    GLYPH_SHAPES as _GLYPH_SHAPES,
)
from monolith_core.value_guards import strict_bool

# The document-level spacing field names a guide governs, in a stable order.
# This tuple is the authority for "which document fields does a guide own":
# Document.apply_style_guide iterates it rather than restating the four names,
# so the two can never disagree.
GUIDE_DOC_KEYS = (
    "line_height_factor",
    "paragraph_gap_pt",
    "side_margin_pt",
    "vert_margin_pt",
)

# Mirrors monolith_core.models.DEFAULT_SCALE_IDX and the [0, 9] range the Glyph
# constructor clamps to.  Duplicated as plain literals for the same reason
# text_format duplicates _SCALE_IDX_DEFAULT: importing models here would be a
# cycle.  These are structural bounds of the scale-token type (a ten-entry
# table indexed 0..9), not tunable geometry, and they are asserted against the
# real models constants by the proof harness.
_SCALE_IDX_DEFAULT = 4
_SCALE_IDX_MIN = 0
_SCALE_IDX_MAX = 9


def _clamp_scale_idx(value):
    """Normalise a scale token exactly as ``Glyph.__init__`` does: coerce to
    int, clamp into [0, 9], and fall back to the body default when the value is
    absent or not numeric."""
    if value is None:
        return _SCALE_IDX_DEFAULT
    try:
        i = int(value)
    except (TypeError, ValueError):
        return _SCALE_IDX_DEFAULT
    if i < _SCALE_IDX_MIN:
        return _SCALE_IDX_MIN
    if i > _SCALE_IDX_MAX:
        return _SCALE_IDX_MAX
    return i


def _clamp_size_override(value):
    """Normalise a continuous size override exactly as ``Glyph.__init__`` does:
    ``None`` stays ``None``; anything non-numeric or non-positive becomes
    ``None``; otherwise a plain float."""
    if value is None:
        return None
    try:
        ov = float(value)
    except (TypeError, ValueError):
        return None
    return ov if ov > 0.0 else None


def _clamp_family(value):
    """Normalise a font family: ``None`` means "follow the document default".
    A non-string, or a string that is empty once stripped, is the same thing as
    no family at all -- the normalisation ``SetPenFamilyCommand`` already
    performs before stamping the pen -- so it collapses to ``None``."""
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _clamp_color(value):
    """Normalise a colour spec: ``None`` means "the renderer's default".  A
    non-string, or a blank string, collapses to ``None``.  The exact spelling of
    a non-blank string is preserved, because the renderer -- not this module --
    is the authority on which colour specs it understands."""
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _clamp_style_key(value, valid_keys):
    """Normalise a text-decoration key exactly as ``Glyph.__init__`` does: an
    unknown or non-string key is silently dropped to ``None``, so a guide can
    never hold a decoration the painter and exporter do not understand."""
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    return value if value in valid_keys else None


def positive_float(value, field):
    """Validate a strictly-positive, FINITE numeric field, raising
    ``ValueError`` with the same message shape ``Document.set_spacing``
    raises.

    Public because ``Document.apply_spacing`` shares it: the
    dropdowns, the Reset button and a StyleGuide all reject a bad spacing value
    for the same reasons, so they reject it through the same function and
    report it in the same words.

    Finding I-06 (2026-09-04 audit): the finiteness check used to be
    absent, and ``out <= 0.0`` alone rejects NaN only by accident (every
    comparison against NaN is False, which happens to trip this ``raise``)
    while letting +Infinity straight through (``float('inf') <= 0.0`` is
    also False) -- so a document could accept an infinite line-height
    factor or margin that ``json.dumps(allow_nan=False)`` could never
    actually save.  ``math.isfinite`` closes both gaps at the one place
    every positive-field caller already shares."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be numeric, got {value!r}")
    if not math.isfinite(out) or out <= 0.0:
        raise ValueError(f"{field} must be positive, got {out}")
    return out


def non_negative_float(value, field):
    """Validate a non-negative, FINITE numeric field, raising ``ValueError``
    with the same message shape ``Document.set_spacing`` raises.  Public for
    the same reason :func:`positive_float` is.

    Finding I-06 (2026-09-04 audit): same gap and same fix as
    :func:`positive_float` -- ``math.isfinite`` now rejects NaN and
    +/-Infinity explicitly instead of relying on ``out < 0.0`` to catch
    NaN by accident while missing +Infinity entirely."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be numeric, got {value!r}")
    if not math.isfinite(out) or out < 0.0:
        raise ValueError(f"{field} must be non-negative, got {out}")
    return out


class StyleGuide:
    """An immutable document style guide: four spacing values plus one complete
    character-appearance bundle.

    Immutable by construction -- every attribute is exposed as a read-only
    property over a private slot, and :meth:`appearance` hands back a fresh dict
    each call so a caller cannot reach in and mutate the stored bundle.  That
    matters because a guide is stored in undo snapshots by reference, exactly as
    ``Glyph`` and ``FloatingObject`` are; a mutable guide would let an edit made
    after a snapshot reach backwards into it.

    The spacing half is validated (and raises ``ValueError`` on nonsense, with
    the same message shapes ``Document.set_spacing`` uses).  The appearance half
    is CLAMPED rather than rejected, because every clamp here mirrors one the
    ``Glyph`` constructor performs unconditionally: rejecting a value the model
    would silently normalise would make this class stricter than the model it
    describes, while accepting it unnormalised would break the round-trip
    stability property documented at the top of this module.
    """

    __slots__ = ("_line_height_factor", "_paragraph_gap_pt",
                 "_side_margin_pt", "_vert_margin_pt", "_appearance")

    def __init__(self, line_height_factor, paragraph_gap_pt,
                 side_margin_pt, vert_margin_pt,
                 scale_idx=None, size_pt_override=None, bold=False,
                 family=None, color=None, underline=None, box=None,
                 shape=None):
        self._line_height_factor = positive_float(
            line_height_factor, "line_height_factor")
        self._paragraph_gap_pt = non_negative_float(
            paragraph_gap_pt, "paragraph_gap_pt")
        self._side_margin_pt = non_negative_float(
            side_margin_pt, "side_margin_pt")
        self._vert_margin_pt = non_negative_float(
            vert_margin_pt, "vert_margin_pt")
        # Built key by key, then canonicalised through the same public helper
        # every consumer of a format bundle uses, so the stored bundle is
        # byte-comparable with extract_format's output by construction.
        # C19-M-02 (2026-09-19 audit) fix: "bold" is fed here from
        # from_dict's own appearance.get("bold", False) -- a raw persisted
        # value that can be a malformed non-bool (most commonly the string
        # "false", which a naive bool(bold) accepted as truthy). strict_bool
        # accepts an already-real bool unchanged (every live caller already
        # passes one) and falls back to the documented default (False) for
        # anything else -- the same guard model_atoms.Glyph's own bold/math
        # fields and MathContainer's eq_numbered now use for the identical
        # failure shape.
        self._appearance = extract_format({
            "scale_idx": _clamp_scale_idx(scale_idx),
            "size_pt_override": _clamp_size_override(size_pt_override),
            "bold": strict_bool(bold, False),
            "shape": _clamp_style_key(shape, _GLYPH_SHAPES),
            "family": _clamp_family(family),
            "color": _clamp_color(color),
            "underline": _clamp_style_key(underline, _UNDERLINE_KEYS),
            "box": _clamp_style_key(box, _BOX_KEYS),
        })

    # -- the document half ---------------------------------------------

    @property
    def line_height_factor(self):
        return self._line_height_factor

    @property
    def paragraph_gap_pt(self):
        return self._paragraph_gap_pt

    @property
    def side_margin_pt(self):
        return self._side_margin_pt

    @property
    def vert_margin_pt(self):
        return self._vert_margin_pt

    def doc_fields(self):
        """The document half as a dict keyed by :data:`GUIDE_DOC_KEYS`.  A
        fresh dict each call; the caller may do as it likes with it."""
        return {
            "line_height_factor": self._line_height_factor,
            "paragraph_gap_pt": self._paragraph_gap_pt,
            "side_margin_pt": self._side_margin_pt,
            "vert_margin_pt": self._vert_margin_pt,
        }

    # -- the appearance half -------------------------------------------

    @property
    def appearance(self):
        """The complete character-appearance bundle, in the exact shape
        ``text_format.extract_format`` returns.  A fresh dict each call, so the
        guide stays immutable no matter what the caller does with it."""
        return dict(self._appearance)

    @property
    def scale_idx(self):
        return self._appearance["scale_idx"]

    @property
    def size_pt_override(self):
        return self._appearance["size_pt_override"]

    @property
    def bold(self):
        return self._appearance["bold"]

    @property
    def shape(self):
        return self._appearance["shape"]

    @property
    def family(self):
        return self._appearance["family"]

    @property
    def color(self):
        return self._appearance["color"]

    @property
    def underline(self):
        return self._appearance["underline"]

    @property
    def box(self):
        return self._appearance["box"]

    # -- value semantics -----------------------------------------------

    def __eq__(self, other):
        if not isinstance(other, StyleGuide):
            return NotImplemented
        return (self._line_height_factor == other._line_height_factor
                and self._paragraph_gap_pt == other._paragraph_gap_pt
                and self._side_margin_pt == other._side_margin_pt
                and self._vert_margin_pt == other._vert_margin_pt
                and self._appearance == other._appearance)

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self):
        return hash((
            self._line_height_factor, self._paragraph_gap_pt,
            self._side_margin_pt, self._vert_margin_pt,
            tuple(self._appearance[k] for k in FORMAT_KEYS),
        ))

    def __repr__(self):
        return ("StyleGuide(line_height_factor={0!r}, paragraph_gap_pt={1!r}, "
                "side_margin_pt={2!r}, vert_margin_pt={3!r}, "
                "appearance={4!r})".format(
                    self._line_height_factor, self._paragraph_gap_pt,
                    self._side_margin_pt, self._vert_margin_pt,
                    {k: self._appearance[k] for k in FORMAT_KEYS}))

    # -- persistence ---------------------------------------------------

    def to_dict(self):
        """Serialise to a JSON-safe dict.  Lossless round-trip with
        :meth:`from_dict`.  Both halves are written in full -- including
        appearance keys whose value is ``None`` -- because a guide is a
        SPECIFICATION: "the body carries no underline" is a positive statement
        about the manuscript, not an absent field, and dropping it would make a
        reader guess."""
        out = {
            "line_height_factor": float(self._line_height_factor),
            "paragraph_gap_pt": float(self._paragraph_gap_pt),
            "side_margin_pt": float(self._side_margin_pt),
            "vert_margin_pt": float(self._vert_margin_pt),
        }
        appearance = {}
        for key in FORMAT_KEYS:
            if key == "shape" and self._appearance[key] is None:
                # The shape is written only when it is not upright: a guide
                # saved before shapes existed states upright by omission,
                # and an upright guide saves byte for byte as it did.
                continue
            appearance[key] = self._appearance[key]
        out["appearance"] = appearance
        return out

    @classmethod
    def from_dict(cls, data):
        """Rebuild a guide from a dict produced by :meth:`to_dict`.

        Raises ``ValueError`` when ``data`` is not a dict or when a spacing
        field is missing or malformed -- a guide with no defensible spacing is
        not a guide, and the caller (``Document.from_dict``) treats that as
        "this document has no guide" rather than corrupting a real one.
        Appearance keys are absorbed through the same clamps the constructor
        applies, so an unknown decoration or an out-of-range token degrades to
        the default instead of poisoning the baseline test."""
        if not isinstance(data, dict):
            raise ValueError("style guide data is not a dict")
        appearance = data.get("appearance")
        if not isinstance(appearance, dict):
            appearance = {}
        return cls(
            line_height_factor=data.get("line_height_factor"),
            paragraph_gap_pt=data.get("paragraph_gap_pt"),
            side_margin_pt=data.get("side_margin_pt"),
            vert_margin_pt=data.get("vert_margin_pt"),
            scale_idx=appearance.get("scale_idx"),
            size_pt_override=appearance.get("size_pt_override"),
            bold=appearance.get("bold", False),
            family=appearance.get("family"),
            color=appearance.get("color"),
            underline=appearance.get("underline"),
            box=appearance.get("box"),
            shape=appearance.get("shape"),
        )
