"""Canonical Core transactions for changing a math object's body size.

This module is the orchestration seam between the pure atom model and the math
layout engine.  Neither lower layer imports it: hosts and persistence adapters
call down into it, preserving the one-way dependency graph while keeping the
coupled atom-size/structure-size rule in exactly one place.
"""
from __future__ import annotations

from .math_layout import structure_at_size
from .model_atoms import MathContainer
from .value_guards import finite_or


def _positive_size_pt(size_pt):
    target = finite_or(size_pt, None, floor=0.0, strict_floor=True)
    if target is None:
        raise ValueError("math body size must be finite and positive")
    return target


def canonical_structure_at_size(structure, size_pt):
    """Return ``structure`` rebuilt at the validated canonical body size."""
    return structure_at_size(structure, _positive_size_pt(size_pt))


def resized_math_container(atom, size_pt):
    """Return a canonical resized clone, or ``None`` for a non-math atom.

    TeX math is not a uniformly scalable picture: optical script sizes, rigid
    dimensions, extension-font metrics, rules, and nested structures must be
    recomputed at the requested body size.  The returned MathContainer keeps
    every other Glyph field and its stable equation identity.  ``atom`` is
    never mutated, preserving replace-on-commit undo snapshots.

    Returning ``None`` for another atom type lets a polymorphic host retain its
    existing non-math resize path without importing or naming MathContainer.
    """
    if not isinstance(atom, MathContainer):
        return None
    target = _positive_size_pt(size_pt)
    rebased = structure_at_size(atom.structure, target)
    result = atom.with_structure(rebased)
    # with_structure clones the source's complete Glyph state.  Replace only
    # the validated size override on the new object so the source remains an
    # immutable undo value and both size authorities agree.
    result.size_pt_override = target
    return result


__all__ = ("canonical_structure_at_size", "resized_math_container")
