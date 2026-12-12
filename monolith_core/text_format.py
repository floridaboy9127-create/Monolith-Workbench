#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monolith_core.text_format -- the single, Qt-free definition of a glyph's
CHARACTER-APPEARANCE format, used by the Format Painter.

A "format" here is the subset of a glyph's attributes that describe how a run of
text *looks* -- its size, weight, shape, font family, colour, and text decorations --
as opposed to its position (super/subscript level), its line-level attributes
(alignment, bullet), its modes (gate / layout), or its content (the character
itself, or a math atom's structure). Copying formatting must transfer exactly
this appearance subset and nothing else, so it is defined once, here, and every
consumer (the Document copy/apply methods, the controller, the tests) reads it
from this one place.

The keys mirror the character-appearance fields that ``glyph_to_dict`` emits:

    scale_idx          discrete size token (0..9); always present
    bold               weight; always present
    shape              type shape: italic / slanted / small caps (None ==
                       upright)
    family             font family (None == the document default)
    size_pt_override   continuous size override in points (None == derive from
                       scale_idx); pairs with scale_idx so copying "size" is
                       lossless whether the source used a preset or a custom size
    color              text colour hex (None == the theme default)
    underline          underline / strike / cross-out style token (None == none)
    box                highlight / frame style token (None == none)

Deliberately EXCLUDED (not appearance, or not a per-character attribute):
``char``, ``superscript_level``, ``subscript_level``,
``layout_mode``, ``align``, ``bullet``, and ``math_structure`` / ``figure`` /
``table`` / ``cite_key`` / ``eq_ref`` payloads.

Pure dict manipulation: this module imports nothing from the model or from Qt,
so it sits at the base of the core layer with no cycle risk. Consumers pass in
glyph *dicts* (produced by ``glyph_to_dict``) rather than live glyphs, keeping
this module free of any Glyph class knowledge.
"""

# The character-appearance keys, in a stable order. This tuple is the authority:
# adding a new appearance attribute to the model means adding it here (and to the
# serialiser) and every format-painter consumer picks it up automatically.
FORMAT_KEYS = (
    "scale_idx",
    "size_pt_override",
    "bold",
    "shape",
    "family",
    "color",
    "underline",
    "box",
)

# Keys the serialiser OMITS when they are None (to keep saves small). A merged
# dict must drop them when the copied value is None, so the round-tripped glyph
# carries the default rather than a stale value.
_OPTIONAL = ("size_pt_override", "shape", "color", "underline", "box")

# The discrete-size default, mirroring monolith_core.models.DEFAULT_SCALE_IDX.
# Duplicated as a plain literal (not imported) so this module stays free of a
# models import cycle; it is only ever reached as a defensive fallback, because
# glyph_to_dict always emits an integer scale_idx for a real glyph.
_SCALE_IDX_DEFAULT = 4


def extract_format(glyph_dict):
    """Return the character-appearance bundle of a glyph dict.

    ``glyph_dict`` is the output of ``glyph_to_dict``. The returned bundle is a
    fully specified dict with every key in :data:`FORMAT_KEYS`: the optional
    keys read as ``None`` when the source omitted them, and ``scale_idx`` /
    ``bold`` are normalised to their concrete types (with the discrete-size
    default as a defensive fallback). Two glyphs with the same appearance yield
    equal bundles, so ``==`` is a correct "same formatting" test.
    """
    scale_idx = glyph_dict.get("scale_idx")
    if scale_idx is None:
        scale_idx = _SCALE_IDX_DEFAULT
    return {
        "scale_idx": int(scale_idx),
        "size_pt_override": glyph_dict.get("size_pt_override"),
        "bold": bool(glyph_dict.get("bold", False)),
        "shape": glyph_dict.get("shape"),
        "family": glyph_dict.get("family"),
        "color": glyph_dict.get("color"),
        "underline": glyph_dict.get("underline"),
        "box": glyph_dict.get("box"),
    }


def merge_format(glyph_dict, fmt):
    """Return a new glyph dict with ``fmt``'s appearance applied over
    ``glyph_dict``, leaving every non-appearance field untouched.

    The result matches ``glyph_to_dict``'s output shape exactly: the always-
    present keys (``scale_idx``, ``bold``, ``family``) are set explicitly (a
    ``None`` family is kept as ``None``, as the serialiser does), and the
    optional keys are set when the copied value is non-``None`` or dropped when
    it is ``None`` (so the round-tripped glyph carries the default instead of a
    stale value). ``glyph_dict`` is not mutated.
    """
    out = dict(glyph_dict)
    # Always-present appearance keys.
    scale_idx = fmt.get("scale_idx")
    if scale_idx is None:
        scale_idx = _SCALE_IDX_DEFAULT
    out["scale_idx"] = int(scale_idx)
    out["bold"] = bool(fmt.get("bold", False))
    out["family"] = fmt.get("family")   # None preserved, matching glyph_to_dict
    # Optional appearance keys: present only when non-None.
    for key in _OPTIONAL:
        value = fmt.get(key)
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out


def format_matches(glyph_dict, fmt):
    """True iff the glyph dict already carries exactly the appearance in ``fmt``.

    Used to skip glyphs a paint would not change, so applying a format to a run
    that already has it pushes no undo step and emits no event.
    """
    return extract_format(glyph_dict) == extract_format(fmt)
