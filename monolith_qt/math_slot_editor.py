"""Shared, GUI-free in-place math-slot editing logic.

The math engine (``monolith_core.math_engine``) exposes every editable math
structure as named glyph-list slots with pixel geometry (``MathSlotBox``), caret
stops, recursive hit-testing and a functional edit (``with_slot_edit``).  This
module holds the LOCATION-AGNOSTIC interaction logic over that engine -- caret
navigation, slot tabbing, click-to-slot resolution, the one-keystroke edit
(insert / delete) and the caret / outline geometry -- so the two editors that
host an equation (the document page and the figure editor) drive IDENTICAL
behaviour from one place instead of each carrying its own copy.

It is deliberately Qt-free: it consumes the ``MathSlotBox`` list a consumer
produces from ``structure.layout(...)`` in its own coordinate space and returns
plain values / pixel tuples, leaving every widget concern -- focus, repaint,
painting the returned geometry, obtaining the structure's origin and metrics,
and committing the edited structure -- to the consumer.  That keeps the module
headlessly testable and the core engine untouched (this module never edits it,
only orchestrates its pure slot API).

The caret value is, throughout, an index into a slot's ``caret_xs`` stops (one
before each glyph and one after the last).  Because a slot's stop count is
``len(glyphs) + 1``, that same index is also the insertion index
``with_slot_edit`` expects, so one ``caret`` drives both navigation and editing.
"""

from monolith_core.math_engine import (
    slot_box_hit, slot_box_nearest, slot_box_by_id, with_slot_edit,
    slot_reference, slot_at_path)
from monolith_core.models import Glyph
from monolith_core.model_atoms import glyph_from_dict, style_template_dict
from monolith_core.math_glyph_edit import changes_for, ReplaceGlyphCharacter
from monolith_core.math_script_levels import glyph_level, level_changes


def active_box(boxes, slot_id):
    """The ``MathSlotBox`` for ``slot_id`` within ``boxes`` (recursing into
    nested slots), or None.  Thin alias over the engine's id lookup so every
    consumer re-finds the active slot the same way after a relayout."""
    return slot_box_by_id(boxes, slot_id)


def nearest_caret_stop(box, x_px):
    """Index into ``box.caret_xs`` of the stop nearest ``x_px`` -- the
    click-to-position rule.  0 when the box exposes no stops (defensive; every
    wired slot has at least one)."""
    xs = box.caret_xs
    if not xs:
        return 0
    return min(range(len(xs)), key=lambda i: abs(xs[i] - x_px))


def slot_and_caret_at(boxes, x_px, y_px, allow_nearest=False, *, use_paths=False):
    """Resolve a click to ``(slot_id, caret)`` within ``boxes``: the deepest
    slot containing the point (``slot_box_hit``); or, when ``allow_nearest`` and
    the point missed every box but the caller already knows it lies on the atom,
    the nearest slot (``slot_box_nearest``).  None when nothing resolves.  The
    caret is the stop nearest ``x_px`` within the chosen slot."""
    box = slot_box_hit(boxes, x_px, y_px, include_overflow=use_paths)
    if box is None and allow_nearest:
        box = slot_box_nearest(boxes, x_px, y_px)
    if box is None:
        return None
    reference = slot_reference(box) if use_paths else box.slot_id
    return (reference, nearest_caret_stop(box, x_px))


def tab_target(boxes, slot_id, forward):
    """Tab / Shift+Tab target among ``boxes`` (``editable_slots`` order):
    ``("move", slot_id, caret)`` for the next / previous slot -- caret at the
    START of a forward target, the END of a backward one -- or
    ``("exit", forward)`` past the last (forward) / before the first (backward)
    slot, or None when ``boxes`` is empty.  Pure: the consumer performs the move
    or the exit.  A ``slot_id`` not found among ``boxes`` is treated as position
    0, matching the document editor's prior behaviour exactly."""
    if not boxes:
        return None
    if isinstance(slot_id, tuple):
        # Navigate the nested structure's OWN ordered slots. At its boundary
        # return to the containing glyph's before/after stop, without deleting
        # content or confusing identically named slots in another structure.
        def level_for(level):
            if any(b.slot_path == slot_id for b in level):
                return level
            for box in level:
                found = level_for(box.children)
                if found is not None:
                    return found
            return None
        level = level_for(boxes)
        if level is None:
            return None
        # A containing row merges boxes from all of its nested glyphs.
        # Only this glyph's sibling slots belong to its local Tab order.
        level = [box for box in level if box.slot_path[:-1] == slot_id[:-1]]
        pos = next(i for i, box in enumerate(level) if box.slot_path == slot_id)
        nxt = pos + (1 if forward else -1)
        if 0 <= nxt < len(level):
            target = level[nxt]
            caret = 0 if forward else max(0, len(target.caret_xs) - 1)
            return ("move", slot_reference(target), caret)
        parent = slot_id[:-2]
        if parent:
            reference = parent[0] if len(parent) == 1 else parent
            return ("move", reference, slot_id[-2] + (1 if forward else 0))
        return ("exit", forward)
    ids = [b.slot_id for b in boxes]
    try:
        pos = ids.index(slot_id)
    except ValueError:
        pos = 0
    nxt = pos + (1 if forward else -1)
    if 0 <= nxt < len(boxes):
        target = boxes[nxt]
        caret = 0 if forward else max(0, len(target.caret_xs) - 1)
        return ("move", target.slot_id, caret)
    return ("exit", forward)


def move_caret_within(box, caret, delta):
    """New caret index after moving ``delta`` stops within ``box``, clamped to
    its stops -- intra-slot only.  None when the box exposes no stops or the
    caret would not move (so the consumer can no-op without a repaint)."""
    xs = box.caret_xs
    if not xs:
        return None
    last = len(xs) - 1
    new_caret = max(0, min(caret + delta, last))
    return new_caret if new_caret != caret else None


def present_empty_slot_ids(structure):
    """``slot_id``s of ``structure``'s optional slots that are present-but-empty
    (``[]``) -- the placeholder boxes the overlay outlines as enterable empty
    targets.  Absent (None) optional slots have no box and are excluded;
    required slots (matrix cells, case fields) are not optional and excluded
    too."""
    return {s.slot_id for s in structure.editable_slots()
            if s.optional and s.get() == []}


def _slot_input_reference(structure, reference, caret, affinity="backward"):
    """The immediately adjacent plain glyph; never cross an intervening atom."""
    if type(caret) is not int:
        raise ValueError("A math input caret must be an integer")
    if type(affinity) is not str or affinity not in ("backward", "forward"):
        raise ValueError("Math input affinity must be backward or forward")
    slot = slot_at_path(structure, reference)
    if slot is None:
        raise ValueError("Unknown math input slot")
    glyphs = slot.get() or ()
    if not 0 <= caret <= len(glyphs):
        raise ValueError("Math input caret is outside the slot")
    before = glyphs[caret - 1] if caret else None
    after = glyphs[caret] if caret < len(glyphs) else None
    primary, fallback = ((before, after) if affinity == "backward"
                         else (after, before))
    if type(primary) is Glyph:
        return primary
    return fallback if type(fallback) is Glyph else None


def slot_input_level(structure, reference, caret, affinity="backward"):
    """Signed input level from the same adjacent glyph that supplies style.

    The model's defensive primary-axis rule prefers superscript when both
    stored axes are nonzero. Core command validation owns axis bounds/types.
    """
    ref = _slot_input_reference(structure, reference, caret, affinity)
    if ref is None:
        return 0
    return glyph_level(ref)


def _caret_slot_glyph(structure, reference, ch, caret, script_level=None, affinity="backward"):
    """Inherit Core's complete style template; vertical material is content."""
    char_change = changes_for(ReplaceGlyphCharacter(ch))
    script_change = level_changes(script_level) if script_level is not None else {}
    ref = _slot_input_reference(structure, reference, caret, affinity)
    return _glyph_from_reference_changes(ref, char_change, script_change)


def _new_slot_glyph(structure, slot_id, ch, caret=None, script_level=None,
                    affinity="backward"):
    """A ``Glyph`` for a newly typed character, matching the style of the slot's
    existing last glyph, or plain defaults for an empty slot (the same
    normalisation a string-built slot uses)."""
    if caret is not None:
        return _caret_slot_glyph(structure, slot_id, ch, caret, script_level, affinity)
    ref = None
    slot = slot_at_path(structure, slot_id)
    if slot is not None:
        cur = slot.get()
        if cur:
            ref = cur[-1]
    if ref is None:
        return Glyph(ch)
    return Glyph(
        ch,
        scale_idx=getattr(ref, "scale_idx", 0),
        bold=getattr(ref, "bold", False),
        family=getattr(ref, "family", None),
        superscript_level=getattr(ref, "superscript_level", None),
        subscript_level=getattr(ref, "subscript_level", None),
        layout_mode=getattr(ref, "layout_mode", "margin"),
        color=getattr(ref, "color", None),
    )


def slot_glyph_count(structure, reference):
    slot = slot_at_path(structure, reference)
    return len(slot.get() or []) if slot is not None else 0


def slot_edit(structure, slot_id, caret, insert_char=None, delete=False):
    """Apply one in-slot edit and return ``(new_structure, new_caret)``.  Inserts
    a style-matched ``Glyph`` for ``insert_char`` at the caret, or deletes the
    glyph before it.  Functional: ``with_slot_edit`` edits a clone, so
    ``structure`` is left intact (undo restores it verbatim) and an identity
    return (``structure`` unchanged) signals a no-op -- a delete at caret 0.
    Exactly one of ``insert_char`` / ``delete`` must be given."""
    if (insert_char is not None) == bool(delete):
        raise ValueError(
            "slot_edit: pass exactly one of insert_char or delete")
    if insert_char is not None:
        ins = _new_slot_glyph(structure, slot_id, insert_char)
        return with_slot_edit(structure, slot_id, caret, insert_glyph=ins)
    return with_slot_edit(structure, slot_id, caret, delete=True)


def caret_segment(box, caret):
    """Caret segment ``(x_px, y0_px, y1_px)`` at ``caret`` within ``box`` --
    pixel-exact from the layout's caret stops, or the box right edge when the
    slot exposes no stops."""
    xs = box.caret_xs
    if xs:
        x = xs[max(0, min(int(caret), len(xs) - 1))]
    else:
        x = box.x_px + box.width_px
    return (x, box.top_y_px, box.top_y_px + box.height_px)


def outline_rect(box, pad_px):
    """Visible outline rect ``(x, y, w, h)`` for a slot: its tight glyph ink
    (``box.ink``) grown by ``pad_px`` on every side so the frame sits off the
    glyphs; or its hit rectangle when the slot has no ink (an empty slot, or a
    metrics backend without tight bounds), reproducing the prior outline
    exactly.  The consumer wraps the tuple in its toolkit's rect type.
    ``pad_px`` is the already-scaled pad (the caller multiplies its base pad by
    the viewport scale)."""
    if box.ink is not None:
        x, y, w, h = box.ink
        return (x - pad_px, y - pad_px, w + 2.0 * pad_px, h + 2.0 * pad_px)
    return (box.x_px, box.top_y_px, box.width_px, box.height_px)

def _glyph_from_reference_changes(ref, char_change, script_change):
    template = style_template_dict(ref) if ref is not None else {}
    template.update(char_change)
    template.update(script_change)
    return glyph_from_dict(template)


from dataclasses import dataclass as _input_dataclass


@_input_dataclass(frozen=True, slots=True)
class SlotInputSnapshot:
    adjacent_glyph: object
    level: int


def resolve_slot_input(structure, reference, caret, affinity='backward'):
    """One dispatch-local reference; Core still owns levels and glyph style."""
    glyph = _slot_input_reference(structure, reference, caret, affinity)
    return SlotInputSnapshot(glyph, 0 if glyph is None else glyph_level(glyph))


def glyph_from_slot_input(snapshot, ch, script_level):
    if type(snapshot) is not SlotInputSnapshot:
        raise TypeError('A native slot input snapshot is required')
    char_change = changes_for(ReplaceGlyphCharacter(ch))
    script_change = level_changes(script_level)
    return _glyph_from_reference_changes(snapshot.adjacent_glyph, char_change, script_change)


_NATIVE_SLOT_INPUT_LEVEL = slot_input_level
_NATIVE_NEW_SLOT_GLYPH = _new_slot_glyph
_NATIVE_SLOT_INPUT_REFERENCE = _slot_input_reference
_NATIVE_CARET_SLOT_GLYPH = _caret_slot_glyph
