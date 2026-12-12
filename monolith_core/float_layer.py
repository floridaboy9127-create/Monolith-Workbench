# -*- coding: utf-8 -*-
"""
monolith_core.float_layer -- pure view-geometry for the free-placement
float layer.

A ``FloatingObject`` (models.py) stores its position and size in DOCUMENT
POINTS relative to its owning page's top-left -- the one canonical float
space.  Turning that into on-screen pixels needs only three numbers from the
view: the owning page's top-left corner in widget pixels and the viewport
scale.  This module holds that conversion as pure functions -- no Qt, no
widget state -- so the overlay paint, the hit-test, and (later) the resize
math all share one tested implementation and the view layer stays a thin
caller.  It mirrors the role ``draw_model.resize_dims_from_br_drag`` already
plays for figures: the geometry lives in the core, the toolkit calls it.

Coordinate convention (matches ``FloatingObject``): origin at the page
top-left, +x to the right, +y downward; points are scaled to pixels by
``viewport_scale``.
"""

import math

# The single rotated-footprint source of truth lives in draw_model
# (``rotated_aabb``); the rotation-aware clamp below reuses it rather than
# re-deriving the footprint maths.  ``draw_model`` imports only ``ast`` /
# ``math`` / ``uuid`` (nothing from this module), so this is a one-way,
# acyclic edge inside the Qt-free core.
from monolith_core.draw_model import rotated_aabb


def float_screen_rect(page_left_px, page_top_px, viewport_scale,
                      x_pt, y_pt, w_pt, h_pt):
    """The float's bounding box in widget pixels as (left, top, right, bottom).

    ``page_left_px`` / ``page_top_px`` are the owning page's top-left corner
    in widget pixels (the view supplies these from its page records);
    ``viewport_scale`` converts points to pixels.  ``(x_pt, y_pt)`` is the
    float's top-left in page-relative points and ``(w_pt, h_pt)`` its extent.
    Pure arithmetic -- no clamping or rounding, so callers keep full
    precision for hit-testing and handle math.
    """
    vs = float(viewport_scale)
    left = float(page_left_px) + float(x_pt) * vs
    top = float(page_top_px) + float(y_pt) * vs
    right = left + float(w_pt) * vs
    bottom = top + float(h_pt) * vs
    return (left, top, right, bottom)


def float_document_point(page_left_px, page_top_px, viewport_scale, x_px, y_px):
    """The page-relative document point ``(x_pt, y_pt)`` for a widget-pixel point
    ``(x_px, y_px)`` on the page whose top-left corner is ``(page_left_px,
    page_top_px)`` in widget pixels -- the exact inverse of the top-left mapping
    :func:`float_screen_rect` applies, used to place a dropped float where the
    cursor released.  ``viewport_scale`` converts pixels back to points; a value
    <= 0 is treated as 1.0 defensively so a degenerate zoom never divides by zero
    (mirroring :func:`float_drag_position`).  Pure arithmetic -- no clamping or
    rounding, so the caller keeps full precision and does its own containment.
    """
    vs = float(viewport_scale)
    if vs <= 0:
        vs = 1.0
    x_pt = (float(x_px) - float(page_left_px)) / vs
    y_pt = (float(y_px) - float(page_top_px)) / vs
    return (x_pt, y_pt)


def float_content_origin(page_left_px, page_top_px, viewport_scale,
                         x_pt, y_pt, ascent_pt):
    """The ``(x_px, baseline_px)`` at which to invoke a wrapped structure's
    ``draw()`` so the structure's bounding box sits with its TOP-LEFT at the
    float's ``(x_pt, y_pt)``.

    A math/figure structure draws around a baseline: its ink rises
    ``ascent_pt`` above that baseline.  To place the box's top edge at the
    float's top, the baseline must sit ``ascent_pt`` (scaled to pixels) BELOW
    it.  ``ascent_pt`` is the wrapped structure's
    ``baseline_ascent_pt(size_pt)``; the caller reads it from the structure
    (which this pure module deliberately does not import) and passes it in.
    """
    vs = float(viewport_scale)
    x_px = float(page_left_px) + float(x_pt) * vs
    top_px = float(page_top_px) + float(y_pt) * vs
    baseline_px = top_px + float(ascent_pt) * vs
    return (x_px, baseline_px)


def float_fit_content_geometry(content_bounds, box_w_pt, box_h_pt,
                               padding_fraction=0.04):
    """Uniform FIT-and-CENTRE geometry for content inside a float box.

    Returns ``(left, top, right, bottom, scale)`` in box-local DOCUMENT
    points, where the rectangle is the exact painted content footprint and
    ``scale`` maps content-space points into box-space points.  ``None`` is
    returned for malformed/non-positive geometry.

    This is the single authority for the Figure float transform: the painter
    uses ``scale`` and the rectangle to seat the drawing, while selection uses
    the same rectangle as its visible interaction frame.  Keeping the transform
    here, Qt-free, prevents those two consumers from re-deriving the 4% breathing
    margin or letterbox arithmetic independently.
    """
    try:
        bx0, by0, bx1, by1 = (float(content_bounds[0]),
                              float(content_bounds[1]),
                              float(content_bounds[2]),
                              float(content_bounds[3]))
        bw = float(box_w_pt)
        bh = float(box_h_pt)
        frac = float(padding_fraction)
    except (TypeError, ValueError, IndexError):
        return None
    values = (bx0, by0, bx1, by1, bw, bh, frac)
    if not all(math.isfinite(v) for v in values):
        return None
    cw = bx1 - bx0
    ch = by1 - by0
    if cw <= 1e-6 or ch <= 1e-6 or bw <= 0.0 or bh <= 0.0:
        return None
    frac = max(0.0, frac)
    pad = frac * min(bw, bh)
    avail_w = max(1e-6, bw - 2.0 * pad)
    avail_h = max(1e-6, bh - 2.0 * pad)
    scale = min(avail_w / cw, avail_h / ch)
    painted_w = cw * scale
    painted_h = ch * scale
    left = (bw - painted_w) / 2.0
    top = (bh - painted_h) / 2.0
    return (left, top, left + painted_w, top + painted_h, scale)


def float_center(page_left_px, page_top_px, viewport_scale,
                 x_pt, y_pt, w_pt, h_pt):
    """Screen-pixel centre ``(cx_px, cy_px)`` of a float's box -- the pivot
    about which the float and its selection are rotated.  Pure geometry: the
    midpoint of ``float_screen_rect``."""
    left, top, right, bottom = float_screen_rect(
        page_left_px, page_top_px, viewport_scale, x_pt, y_pt, w_pt, h_pt)
    return ((left + right) / 2.0, (top + bottom) / 2.0)


def float_local_point(cx_px, cy_px, rot_deg, x_px, y_px):
    """Map a screen point into a rotated float's UNROTATED frame about its
    centre ``(cx_px, cy_px)``.

    Painting rotates the object by ``rot_deg`` clockwise about its centre
    (Qt ``rotate`` in a y-down space), so its handles and box edges land at
    rotated screen positions.  To hit-test them, rotate the cursor by the
    INVERSE (-``rot_deg``) about the same centre; the result is the screen
    point the cursor would occupy if the object were not rotated, so the
    axis-aligned ``float_handle_at`` / rect tests apply unchanged.  ``rot_deg``
    == 0 returns the point untouched, so unrotated hit-testing is identical.
    Pure geometry.
    """
    a = math.radians(float(rot_deg))
    ca = math.cos(a)
    sa = math.sin(a)
    dx = float(x_px) - float(cx_px)
    dy = float(y_px) - float(cy_px)
    # Inverse of Qt's rotate(a): (x',y') = (x ca - y sa, x sa + y ca);
    # its transpose maps screen-relative back to local-relative.
    lx = dx * ca + dy * sa
    ly = -dx * sa + dy * ca
    return (float(cx_px) + lx, float(cy_px) + ly)


def float_centered_scale_factor(cx_px, cy_px, handle_x_px, handle_y_px,
                                rot_deg, down_x_px, down_y_px,
                                cur_x_px, cur_y_px):
    """Uniform scale implied by dragging a visual handle about a fixed centre.

    The object rotates about ``(cx_px, cy_px)``.  ``handle_*`` is the handle's
    centre in the unrotated frame; down/current are screen points.  Both cursor
    points are inverse-rotated, their delta is applied to the exact handle
    centre (so grabbing anywhere inside the handle produces factor 1 at zero
    motion), and the moved handle vector is projected onto the original corner
    vector.  Projection makes a diagonal drag stable when the pointer is not
    perfectly radial while preserving the object's single uniform scale.
    """
    hx = float(handle_x_px)
    hy = float(handle_y_px)
    cx = float(cx_px)
    cy = float(cy_px)
    old_x = hx - cx
    old_y = hy - cy
    denom = old_x * old_x + old_y * old_y
    if not math.isfinite(denom) or denom <= 1e-12:
        return 1.0
    dlx, dly = float_local_point(
        cx, cy, rot_deg, down_x_px, down_y_px)
    clx, cly = float_local_point(
        cx, cy, rot_deg, cur_x_px, cur_y_px)
    moved_x = (hx + (clx - dlx)) - cx
    moved_y = (hy + (cly - dly)) - cy
    factor = (moved_x * old_x + moved_y * old_y) / denom
    if not math.isfinite(factor):
        return 1.0
    return max(0.0, factor)


def float_rotate_angle(cx_px, cy_px, down_x_px, down_y_px,
                       cur_x_px, cur_y_px, orig_rot, snap_deg=0.0):
    """New rotation (degrees) for a float whose rotation handle is dragged
    from the mouse-DOWN point to the current point about its centre.

    The angle turned is the change in the bearing of the cursor from the
    centre between down and now, added to the float's original rotation.
    Bearings use ``atan2`` in the y-down screen space, where increasing angle
    is clockwise -- matching ``FloatingObject``'s clockwise-degrees convention
    and the painter's ``rotate``.  Normalisation into [0, 360) is left to
    ``FloatingObject`` at commit.  Pure; the caller previews the raw result.

    When ``snap_deg`` is positive the resulting ABSOLUTE angle is rounded to
    the nearest multiple of it (the Shift-to-snap behaviour, e.g. 15 deg), so
    the object lands on clean orientations regardless of where the drag began.
    The default ``0.0`` leaves the angle untouched, so free rotation is exactly
    as before.
    """
    a_down = math.degrees(math.atan2(float(down_y_px) - float(cy_px),
                                     float(down_x_px) - float(cx_px)))
    a_cur = math.degrees(math.atan2(float(cur_y_px) - float(cy_px),
                                    float(cur_x_px) - float(cx_px)))
    result = float(orig_rot) + (a_cur - a_down)
    if snap_deg and float(snap_deg) > 0.0:
        step = float(snap_deg)
        result = round(result / step) * step
    return result


def floats_in_paint_order_indexed(floats):
    """``(original_index, FloatingObject)`` pairs, ascending ``z``, ties
    broken by original index -- the same sort ``floats_in_paint_order``
    returns stripped of indices, and the same one ``float_hit_test``
    reverses internally for its own front-to-back order.

    Factored out (M-11, 2026-09-11 audit fix) so a caller that needs the
    indices too -- PageView's per-page paint-order cache, shared between
    painting and hit-testing -- has exactly one place this sort key is
    written, instead of a second copy drifting out of step with this one.
    Returns a NEW list; the input sequence is not mutated."""
    indexed = list(enumerate(floats))
    indexed.sort(key=lambda pair: (pair[1].z, pair[0]))
    return indexed


def floats_in_paint_order(floats):
    """Floats ordered back-to-front for painting: ascending ``z``, ties
    broken by original index so the order is stable and deterministic and a
    higher-``z`` float paints over a lower-``z`` one.  Returns a NEW list;
    the input sequence is not mutated.
    """
    return [fo for _, fo in floats_in_paint_order_indexed(floats)]


def float_restack_z(floats, pos, op):
    """New integer z-values (parallel to ``floats``) that realise a z-order
    operation on the float at index ``pos`` -- or ``None`` when the operation
    would change nothing.

    ``op`` is one of ``"front"``, ``"back"``, ``"forward"``, ``"backward"``.
    The current paint order (ascending ``z``, ties by index -- exactly
    ``floats_in_paint_order``) is treated as the bottom->top stack; the target
    is moved to an end (``front``/``back``) or by one step toward the top/
    bottom (``forward``/``backward``).  Each float's z is then reassigned to
    its 0-based position in the new stack, which NORMALISES z to ``0..n-1``:
    repeated restacking never lets z drift, and ties resolve deterministically
    by the prior order.  The result is parallel to the ORIGINAL ``floats`` (so
    ``result[i]`` is the new z of ``floats[i]``); the caller replaces only the
    floats whose z actually changed, all under one undo checkpoint.

    Returns ``None`` (a no-op the caller skips, adding no undo step) when the
    inputs are invalid, there is fewer than one movable pair, the target is
    already at the requested end, or the reorder leaves every z unchanged.
    Pure; ``floats`` is not mutated.
    """
    if op not in ("front", "back", "forward", "backward"):
        return None
    if not floats:
        return None
    n = len(floats)
    if not (0 <= pos < n) or n < 2:
        return None
    # Bottom->top stack of ORIGINAL indices (ascending z, ties by index),
    # matching floats_in_paint_order exactly.
    order = sorted(range(n), key=lambda i: (floats[i].z, i))
    cur = order.index(pos)
    if op == "front":
        if cur == n - 1:
            return None
        order.pop(cur)
        order.append(pos)
    elif op == "back":
        if cur == 0:
            return None
        order.pop(cur)
        order.insert(0, pos)
    elif op == "forward":
        if cur == n - 1:
            return None
        order[cur], order[cur + 1] = order[cur + 1], order[cur]
    else:  # "backward"
        if cur == 0:
            return None
        order[cur], order[cur - 1] = order[cur - 1], order[cur]
    new_z = [0] * n
    for stack_pos, orig_idx in enumerate(order):
        new_z[orig_idx] = stack_pos
    if all(new_z[i] == floats[i].z for i in range(n)):
        return None
    return new_z


def float_hit_test(floats, page_left_px, page_top_px, viewport_scale,
                   x_px, y_px, order=None):
    """Index into ``floats`` of the TOP-MOST float whose screen rect contains
    ``(x_px, y_px)``, or ``None`` if the point hits no float.

    Top-most is the float the user sees on top: the LAST one painted, i.e.
    the reverse of ``floats_in_paint_order`` -- highest ``z``, ties broken by
    the later original index.  The returned value is the index into the
    ORIGINAL ``floats`` list (the caller's stable handle), not the paint-order
    position.  ``page_left_px`` / ``page_top_px`` are the owning page's
    top-left in widget pixels.  A rotated float is tested by mapping the
    cursor into that float's unrotated frame (its rotation is painted, so the
    visible shape is the axis-aligned box turned about its centre); an
    unrotated float is unaffected.  Pure geometry; inclusive of the rect edges.

    ``order`` (M-11, 2026-09-11 audit fix): an optional pre-computed
    front-to-back list of ``(index, FloatingObject)`` pairs -- exactly what
    this function otherwise computes internally (see below). A caller that
    already maintains this order (e.g. a per-page cache invalidated only
    when the float set actually changes -- see PageView's paint-order
    cache, which this is the exact reverse of) can pass it directly to skip
    the redundant re-sort. ``None`` (the default) preserves this function's
    exact prior behaviour byte-for-byte -- every existing caller is
    unaffected.

    The internal fallback reverses ``floats_in_paint_order_indexed``'s
    ascending order rather than sorting a second time with the key
    reversed: ``(z, index)`` is a unique key (``index`` never repeats), so
    for a unique key ``sorted(x, key=k, reverse=True)`` and
    ``list(reversed(sorted(x, key=k)))`` are the same list -- there are no
    ties for stability to matter for either way. This keeps the sort key
    itself written in exactly one place (M-11's own de-duplication)."""
    front_first = (order if order is not None
                  else list(reversed(floats_in_paint_order_indexed(floats))))
    for i, fo in front_first:
        left, top, right, bottom = float_screen_rect(
            page_left_px, page_top_px, viewport_scale,
            fo.x_pt, fo.y_pt, fo.w_pt, fo.h_pt)
        rot = float(getattr(fo, "rot", 0.0) or 0.0)
        if rot:
            cx, cy = float_center(page_left_px, page_top_px, viewport_scale,
                                  fo.x_pt, fo.y_pt, fo.w_pt, fo.h_pt)
            px, py = float_local_point(cx, cy, rot, x_px, y_px)
        else:
            px, py = x_px, y_px
        if left <= px <= right and top <= py <= bottom:
            return i
    return None


def float_drag_position(orig_x_pt, orig_y_pt, down_x_px, down_y_px,
                        cur_x_px, cur_y_px, viewport_scale):
    """The new ``(x_pt, y_pt)`` for a float being dragged: its original
    page-relative position plus the mouse movement converted from pixels to
    points.

    The move is measured from the mouse-DOWN point, so the float tracks the
    cursor while preserving wherever inside it the user grabbed (it does not
    jump its top-left to the pointer).  Pure; the caller commits the result
    once, on release, via ``replace_float``.  ``viewport_scale`` <= 0 is
    treated as 1.0 defensively so a degenerate zoom never divides by zero.
    """
    vs = float(viewport_scale)
    if vs <= 0:
        vs = 1.0
    dx_pt = (float(cur_x_px) - float(down_x_px)) / vs
    dy_pt = (float(cur_y_px) - float(down_y_px)) / vs
    return (float(orig_x_pt) + dx_pt, float(orig_y_pt) + dy_pt)


def float_clamp_box(x_pt, y_pt, w_pt, h_pt, left, top, right, bottom,
                    min_pt=1.0, cap_size=True):
    """Force a float's box to lie WHOLLY within the rectangle
    ``[left, right] x [top, bottom]`` (the page's printable area, inside the
    margins) and return the corrected ``(x, y, w, h)``.

    The single geometric rule behind 'a float can never leave the margins':
    the box's size is first capped to the available region (a float can never
    be wider or taller than the printable area, but never shrinks below
    ``min_pt``), then its position is pinned so no edge crosses a margin.  Pure
    arithmetic -- the document model calls this at the one sink every float
    passes through, so insert / drag / resize / paste / load are all contained
    by construction.  A degenerate region (right <= left or bottom <= top)
    pins the box to the region's top-left at ``min_pt`` so the result is still
    well-defined.

    CQ20-M-02 (2026-09-20 audit) fix: ``cap_size``, when False, skips ONLY
    the size-capping step above -- position pinning still runs exactly as
    before, so the box is still slid fully onto the page whenever its size
    allows and pinned to the region's near edge (the existing "region
    narrower/shorter than the box" rule) when it does not. This is for
    content -- currently only a table, via ``is_width_budgeted_content`` --
    whose real (already content-fit) size must survive being pinned onto the
    page; the caller already computed that real size and must not have it
    silently shrunk back down here. Every other float continues to pass
    ``cap_size=True`` (the default) and is contained exactly as before --
    only a caller that explicitly opts out sees any change."""
    left = float(left)
    top = float(top)
    right = float(right)
    bottom = float(bottom)
    min_pt = float(min_pt)
    avail_w = right - left
    avail_h = bottom - top
    w = max(min_pt, float(w_pt))
    h = max(min_pt, float(h_pt))
    # Cap size to the printable region (never below min_pt).
    if cap_size:
        if avail_w >= min_pt:
            w = min(w, avail_w)
        else:
            w = min_pt
        if avail_h >= min_pt:
            h = min(h, avail_h)
        else:
            h = min_pt
    # Pin position so the (possibly capped) box sits inside the region.
    x = float(x_pt)
    y = float(y_pt)
    if x < left:
        x = left
    elif x + w > right:
        x = right - w
    if x < left:                 # region narrower than the box: pin to left
        x = left
    if y < top:
        y = top
    elif y + h > bottom:
        y = bottom - h
    if y < top:                  # region shorter than the box: pin to top
        y = top
    return (x, y, w, h)


def is_width_budgeted_content(content):
    """True iff ``content`` (a float's wrapped atom) is content whose real
    size is computed by wrapping to an assigned width budget rather than
    being an independent, freely-scalable box -- currently only a table.

    CQ20-M-01/CQ20-M-02 (2026-09-20 audit) shared predicate: a table's
    columns are fit to a width budget with an unscalable per-column floor
    (see ``TableModel._fit_columns``), so when that floor cannot fit the
    budget, the table's real size legitimately exceeds it -- and once it
    does, the SAME real size must survive both the document's own
    containment sink (``Document.contain_float``) and the page view's live
    drag/resize-preview mirror (``PageView._clamp_float_box_to_margins``),
    or the two would disagree: a table correctly left wider than the page by
    one would be silently shrunk back below its own content floor by the
    other the next time it is merely moved. Duck-typed on the exact
    ``with_structure`` / ``with_max_width`` / ``get_size`` contract
    ``_contain_float`` already probes to apply the width budget in the first
    place (only the table model implements ``with_max_width``), so this is
    one predicate shared by both call sites rather than the same duck-type
    check written out twice. Every other float type (a figure, a math atom,
    a text box) answers False here and is contained exactly as before."""
    structure = getattr(content, "structure", None)
    return (structure is not None
            and callable(getattr(content, "with_structure", None))
            and callable(getattr(structure, "with_max_width", None))
            and callable(getattr(structure, "get_size", None)))


def float_clamp_box_rotated(x_pt, y_pt, w_pt, h_pt, rot_deg, left, top,
                            right, bottom, min_pt=1.0):
    """Force a ROTATED float's painted FOOTPRINT to lie wholly within the
    rectangle ``[left, right] x [top, bottom]`` (the printable area, inside the
    margins) and return the corrected ``(x, y, w, h)`` -- the UNROTATED box's
    top-left and size.  The box is repositioned, never resized or unrotated.

    A float is painted turned by ``rot_deg`` about its centre, so the shape that
    must stay inside the margins is its rotated footprint, not the axis-aligned
    box.  This reads that footprint's half-extents from the single
    ``rotated_aabb`` source of truth, then slides the box's CENTRE so the
    footprint sits inside the region and backs out the corresponding top-left.
    The size is preserved: rotation turns the object about its centre as a unit
    (the page knob and ``rotated_aabb``-based content crop agree), so containment
    is a placement correction, not a resize.

    ``rot_deg`` == 0 reduces EXACTLY to ``float_clamp_box`` (same return), so the
    unrotated case is contained identically and the caller's unrotated path is
    free to keep calling ``float_clamp_box`` directly with byte-identical
    results.  A footprint larger than the region pins its min (top-left) edge to
    the region's min edge -- the rotated analogue of ``float_clamp_box``'s
    degenerate rule -- so the result is always well-defined.  Pure geometry,
    Qt-free."""
    if not rot_deg:
        return float_clamp_box(x_pt, y_pt, w_pt, h_pt, left, top, right,
                               bottom, min_pt)
    left = float(left)
    top = float(top)
    right = float(right)
    bottom = float(bottom)
    min_pt = float(min_pt)
    w = max(min_pt, float(w_pt))
    h = max(min_pt, float(h_pt))
    x0 = float(x_pt)
    y0 = float(y_pt)
    # Footprint half-extents about the box centre, from the one rotated-footprint
    # helper, so the page-side clamp, the (future) editor-side clamp, and the
    # content crop all measure a rotated object identically.
    f_min_x, f_min_y, f_max_x, f_max_y = rotated_aabb(
        x0, y0, x0 + w, y0 + h, rot_deg)
    half_w = (f_max_x - f_min_x) / 2.0
    half_h = (f_max_y - f_min_y) / 2.0
    cx = x0 + w / 2.0
    cy = y0 + h / 2.0
    avail_w = right - left
    avail_h = bottom - top
    # Slide the centre so the footprint fits; if the footprint is wider/taller
    # than the region, pin its min edge to the region's min edge.
    if 2.0 * half_w <= avail_w:
        if cx - half_w < left:
            cx = left + half_w
        elif cx + half_w > right:
            cx = right - half_w
    else:
        cx = left + half_w
    if 2.0 * half_h <= avail_h:
        if cy - half_h < top:
            cy = top + half_h
        elif cy + half_h > bottom:
            cy = bottom - half_h
    else:
        cy = top + half_h
    return (cx - w / 2.0, cy - h / 2.0, w, h)


def _subtract_intervals(base_lo, base_hi, blockers):
    """The free sub-intervals of ``[base_lo, base_hi]`` left after removing
    every ``(lo, hi)`` blocker in ``blockers``.

    Blockers may overlap, nest, or arrive unsorted; they are clipped to the
    base span and merged before the gaps between them are walked.  Returns the
    free intervals as ``(lo, hi)`` pairs in ascending order -- the whole base
    when nothing overlaps it, and an empty list when it is fully covered.  Pure
    geometry, so it is shared by the placement scan below and unit-tested
    headless."""
    base_lo = float(base_lo)
    base_hi = float(base_hi)
    if base_hi <= base_lo:
        return []
    clipped = []
    for lo, hi in blockers:
        lo = max(base_lo, float(lo))
        hi = min(base_hi, float(hi))
        if hi > lo:
            clipped.append((lo, hi))
    if not clipped:
        return [(base_lo, base_hi)]
    clipped.sort()
    merged = [clipped[0]]
    for lo, hi in clipped[1:]:
        m_lo, m_hi = merged[-1]
        if lo <= m_hi:
            merged[-1] = (m_lo, max(m_hi, hi))
        else:
            merged.append((lo, hi))
    free = []
    cursor = base_lo
    for lo, hi in merged:
        if lo > cursor:
            free.append((cursor, lo))
        cursor = max(cursor, hi)
    if cursor < base_hi:
        free.append((cursor, base_hi))
    return free


def float_free_placement(w_pt, h_pt, left, top, right, bottom,
                         content_bottom_pt, existing_boxes, gap_pt=0.0,
                         text_boxes=None):
    """Placement ``(x_pt, y_pt, w_pt, h_pt)`` at which to drop a freshly
    inserted float so it lands in EMPTY page space -- below the text and clear
    of every existing float -- rather than on top of either, or ``None`` when
    there is nothing to place beneath / clear of (an empty page) or no
    positive-area slot at all remains in the region at or below the text.

    The returned width/height equal the requested size when the float fits the
    empty space at full size; when it does not, they are the ASPECT-LOCKED
    shrunk size that fits the best available slot at or below the text (see
    below), so the caller always receives a box that is legal on the page.

    The occupied geometry is modelled as axis-aligned rectangles in the one
    canonical float space (page-relative points, origin top-left, +x right, +y
    down).  The text occupancy is supplied one of two ways: when ``text_boxes``
    is given (the caller measured the flow's real per-line ink rectangles), those
    ARE the occupancy, so an empty band the user left mid-page and the room a
    short line leaves are both visible; when it is ``None`` (a headless / legacy
    caller), the text is the historic single FULL-WIDTH block ``[left, right] x
    [top, content_bottom_pt]``.  Each existing float's ``(x, y, w, h)`` box is
    added in either case.  Every occupied rectangle is inflated by ``gap_pt`` on
    all sides, so the placed float keeps the same clearance the text-wrap gutter
    reserves around a float.

    Two tiers, in order, and BOTH scan the identical occupied geometry -- text
    and every existing float alike -- so a fallback placement can never land on
    top of an existing float any more than it can land on top of the text:

    * **Fits clear.**  A deterministic top-to-bottom shelf scan.  The candidate
      row tops are the printable top and the bottom edge of every inflated
      occupied rectangle; taken ascending they yield the HIGHEST row where the
      float fits at full size, so a three-quarters-full page drops it flush
      under the text into the empty lower band.  At each row the free horizontal
      intervals across ``[left, right]`` are found by removing the x-spans of the
      rectangles that straddle it; the wide-enough interval nearest the column
      centre is chosen and the float is CENTRED within it.

    * **Too big to fit clear.**  When no full-size clear slot exists anywhere,
      every candidate shelf AT OR BELOW the text's deepest extent + ``gap_pt``
      is tried (the same shelf set Tier 1 already built, restricted to that
      region so the float can still never land on top of the text itself).  At
      each shelf the free horizontal intervals are found exactly as Tier 1
      finds them (removing the x-spans of every rectangle -- text OR an
      existing float -- straddling that row), and each interval's true
      available height is separately bounded by the top edge of the nearest
      rectangle that starts below that shelf within the interval's x-span, so a
      float sitting deeper in the band can never be sized to cover one still
      lower down.  Among every (shelf, interval) combination the one admitting
      the LARGEST aspect-locked shrink factor is chosen -- ties resolve to the
      shallowest shelf, then the column centre, then the left -- so an object
      too large to fit clear still lands in the empty lower region, at the
      largest size that avoids every existing occupant, never on top of any of
      them.  Shrinking is never an enlargement.

    ``None`` is returned only when there is nothing occupied to place beneath or
    clear of (an empty page, the caller then keeps its centred default) or when
    every shelf at or below the text is left with no positive-area room at all
    (the band is completely occupied end to end) -- vanishingly rare, and the
    caller's centred default remains the fallback exactly as it always has been
    for this case.  Ties resolve toward the column centre then the left, so the
    result is independent of input order and fully unit-testable headless.

    ``text_boxes`` (optional): an iterable of ``(x, y, w, h)`` page-relative ink
    rectangles for the page's text; ``None`` selects the legacy single-block
    model above, so every existing caller is unaffected.  Pure geometry,
    Qt-free."""
    w = float(w_pt)
    h = float(h_pt)
    left = float(left)
    top = float(top)
    right = float(right)
    bottom = float(bottom)
    gap = max(0.0, float(gap_pt))
    eps = 1e-6
    avail_w = right - left
    avail_h = bottom - top
    # Degenerate box / region: nothing sensible to do.
    if w <= 0.0 or h <= 0.0 or avail_w <= eps or avail_h <= eps:
        return None

    # Text occupancy + the reference the too-big fallback reserves beneath.
    # Two models, selected by the caller:
    #   * text_boxes is not None -- the REAL per-line ink rectangles the canvas
    #     measured off the flow.  Genuinely empty vertical bands (blank lines the
    #     user left) and the horizontal room a short line leaves are therefore
    #     visible, so the shelf scan can drop the float into a gap ANYWHERE on the
    #     page, not only below the last line.  text_bottom is the deepest of them.
    #   * text_boxes is None (a headless / legacy caller) -- the historic single
    #     full-width block [left, right] x [top, content_bottom_pt], counted only
    #     when there IS text.  This branch is byte-for-byte the prior behaviour.
    occupied = []
    if text_boxes is not None:
        text_bottom = top
        for box in text_boxes:
            try:
                tx = float(box[0])
                ty = float(box[1])
                tw = float(box[2])
                th = float(box[3])
            except (TypeError, ValueError, IndexError):
                continue
            if tw <= 0.0 or th <= 0.0:
                continue
            occupied.append((tx - gap, ty - gap, tx + tw + gap, ty + th + gap))
            if ty + th > text_bottom:
                text_bottom = ty + th
    else:
        cb = float(content_bottom_pt) if content_bottom_pt is not None else top
        text_bottom = cb
        if cb > top + eps:
            occupied.append((left - gap, top - gap, right + gap, cb + gap))
    for box in existing_boxes or ():
        try:
            fx = float(box[0])
            fy = float(box[1])
            fw = float(box[2])
            fh = float(box[3])
        except (TypeError, ValueError, IndexError):
            continue
        if fw <= 0.0 or fh <= 0.0:
            continue
        occupied.append((fx - gap, fy - gap, fx + fw + gap, fy + fh + gap))

    # Nothing to avoid (an empty page): the caller keeps its centred default.
    if not occupied:
        return None

    # Candidate shelf tops shared by BOTH tiers: the printable top plus the
    # bottom of every inflated occupied rectangle -- text and existing floats
    # alike (never above the printable top).  Computed once, up front, because
    # Tier 2 needs the same complete candidate set even when Tier 1's own
    # "does the box fit inside the printable area at all" guard below is
    # false (an object wider or taller than the whole page never enters
    # Tier 1, but must still see every shelf here).
    shelves = {top}
    for _x0, _y0, _x1, y1 in occupied:
        shelves.add(max(top, y1))
    col_center = (left + right) / 2.0

    # -- Tier 1: a clear slot at full size ---------------------------------
    # Only meaningful when the box can actually fit inside the printable area.
    if w <= avail_w + eps and h <= avail_h + eps:
        # COMPLETE for topmost placement: feasibility is gained only as a
        # blocker leaves the band (y crossing a rectangle bottom) or at the
        # very top.
        for cy in sorted(shelves):
            if cy + h > bottom + eps:
                continue
            band_lo = cy
            band_hi = cy + h
            blockers = [(x0, x1) for (x0, y0, x1, y1) in occupied
                        if y0 < band_hi - eps and y1 > band_lo + eps]
            free = _subtract_intervals(left, right, blockers)
            best = None   # (centre_distance, interval_lo, interval_hi)
            for lo, hi in free:
                if (hi - lo) >= w - eps:
                    interval_center = (lo + hi) / 2.0
                    key = (abs(interval_center - col_center), lo, hi)
                    if best is None or key < best:
                        best = key
            if best is not None:
                _dist, lo, hi = best
                cx = (lo + hi) / 2.0 - w / 2.0
                if cx < lo:
                    cx = lo
                elif cx + w > hi:
                    cx = hi - w
                return (cx, cy, w, h)

    # -- Tier 2: no full-size clear slot anywhere -- occupancy-aware shrink --
    # Finding O-01 (2026-09-05 audit): the prior version anchored here at
    # ``text_bottom + gap`` and shrank to fit the WHOLE remaining band
    # ``[text_bottom + gap, bottom] x [left, right]`` unconditionally -- it
    # reserved the band below the text but never re-subtracted the SAME
    # existing-float occupancy the Tier 1 scan above already builds, so a
    # float already sitting in that band was silently painted over by the new
    # one.  This tier now runs the identical shelf-and-interval scan Tier 1
    # uses -- same ``shelves``, same ``_subtract_intervals`` call -- just
    # restricted to shelves at or below the text (so the object still never
    # lands on top of the text itself) and without requiring the interval to
    # fit the FULL width: each candidate (shelf, interval) is scored by the
    # largest aspect-locked shrink factor it admits, and the best-scoring one
    # wins.
    band_top = text_bottom + gap
    best2 = None   # (sort_key, shelf_cy, interval_lo, interval_hi, factor)
    for cy in sorted(shelves):
        if cy < band_top - eps or cy >= bottom - eps:
            continue
        # Rectangles already straddling this exact shelf line block it for a
        # box of ANY height starting there -- the same test Tier 1 runs
        # against a specific candidate height, evaluated at this shelf's own
        # leading edge since the height here is not yet known (it is what
        # this tier is solving for).
        row_blockers = [(x0, x1) for (x0, y0, x1, y1) in occupied
                        if y0 <= cy + eps and y1 > cy + eps]
        free = _subtract_intervals(left, right, row_blockers)
        for lo, hi in free:
            iw = hi - lo
            if iw <= eps:
                continue
            # Vertical room below this shelf, independently bounded by the
            # nearest rectangle -- text or float -- that starts lower down
            # and overlaps this interval's x-span, so the shrunk box can
            # never be tall enough to reach into an occupant sitting deeper
            # in the same column.
            avail_h_here = bottom - cy
            for (x0, y0, x1, y1) in occupied:
                if x0 < hi - eps and x1 > lo + eps and y0 > cy + eps:
                    avail_h_here = min(avail_h_here, y0 - cy)
            if avail_h_here <= eps:
                continue
            k = min(1.0, iw / w, avail_h_here / h)
            if k <= eps:
                continue
            interval_center = (lo + hi) / 2.0
            # Larger k wins; ties favour the shallowest shelf, then the
            # column centre, then the left -- the same tie-break language
            # this function has always documented.
            key = (k, -cy, -abs(interval_center - col_center), -lo)
            if best2 is None or key > best2[0]:
                best2 = (key, cy, lo, hi, k)
    if best2 is not None:
        _key, cy, lo, hi, k = best2
        nw = w * k
        nh = h * k
        interval_center = (lo + hi) / 2.0
        cx = interval_center - nw / 2.0
        if cx < lo:
            cx = lo
        elif cx + nw > hi:
            cx = hi - nw
        return (cx, cy, nw, nh)

    return None


def float_handle_at(left, top, right, bottom, x_px, y_px, grab_px):
    """Which resize handle of the rect ``[left, top, right, bottom]`` (widget
    pixels) the point is on, or ``None``.

    Eight handles: corners ``'nw'``/``'ne'``/``'sw'``/``'se'`` and edge
    midpoints ``'n'``/``'s'``/``'e'``/``'w'``.  Corners take priority over
    edges where their catch zones overlap on a small object.  ``grab_px`` is
    the catch radius around each handle point.  Pure geometry -- a free float
    owns its origin, so every handle is live (unlike a flow-anchored figure,
    which only offers the bottom-right cluster).
    """
    g = float(grab_px)
    midx = (float(left) + float(right)) / 2.0
    midy = (float(top) + float(bottom)) / 2.0

    def near(a, b):
        return abs(float(a) - float(b)) <= g

    # Corners first (priority over edges on small objects).
    if near(x_px, left) and near(y_px, top):
        return "nw"
    if near(x_px, right) and near(y_px, top):
        return "ne"
    if near(x_px, left) and near(y_px, bottom):
        return "sw"
    if near(x_px, right) and near(y_px, bottom):
        return "se"
    # Edge midpoints.
    if near(x_px, midx) and near(y_px, top):
        return "n"
    if near(x_px, midx) and near(y_px, bottom):
        return "s"
    if near(x_px, left) and near(y_px, midy):
        return "w"
    if near(x_px, right) and near(y_px, midy):
        return "e"
    return None


def float_resized_rect(handle, x_pt, y_pt, w_pt, h_pt, dx_pt, dy_pt, min_pt,
                       lock_aspect=False):
    """New ``(x_pt, y_pt, w_pt, h_pt)`` for a float resized by dragging
    ``handle`` by ``(dx_pt, dy_pt)`` document points.

    The handle moves one or two edges; the opposite edge(s) stay fixed (the
    anchor), so dragging a left/top handle moves the float's origin while a
    right/bottom handle does not -- which is exactly why a free object needs
    all eight handles.  Width and height are clamped to ``min_pt`` by pinning
    the anchored edge and stopping the moving edge (no flip past the anchor).

    When ``lock_aspect`` is set and ``handle`` is a CORNER, the original
    aspect ratio is preserved: the dominant axis (the one that changed most
    relative to its original extent) drives a uniform scale and the other
    dimension follows, still anchored on the opposite corner.  Edge handles
    are inherently one-dimensional, so the flag is ignored for them.  Pure
    geometry.
    """
    left = float(x_pt)
    top = float(y_pt)
    w0 = float(w_pt)
    h0 = float(h_pt)
    right = left + w0
    bottom = top + h0
    h = str(handle)

    moves_left = h in ("w", "nw", "sw")
    moves_right = h in ("e", "ne", "se")
    moves_top = h in ("n", "nw", "ne")
    moves_bottom = h in ("s", "sw", "se")
    is_corner = h in ("nw", "ne", "sw", "se")

    if moves_left:
        left += float(dx_pt)
    if moves_right:
        right += float(dx_pt)
    if moves_top:
        top += float(dy_pt)
    if moves_bottom:
        bottom += float(dy_pt)

    mn = float(min_pt)
    # Clamp width: keep the anchored edge, stop the moving edge at min.
    if moves_left and (right - left) < mn:
        left = right - mn
    elif moves_right and (right - left) < mn:
        right = left + mn
    # Clamp height likewise.
    if moves_top and (bottom - top) < mn:
        top = bottom - mn
    elif moves_bottom and (bottom - top) < mn:
        bottom = top + mn

    if lock_aspect and is_corner and w0 > 0 and h0 > 0:
        # Scale uniformly off the (already min-clamped, no-flip) candidate so
        # the dominant axis wins and both dimensions stay >= min; re-anchor on
        # the fixed corner (the edges this handle did NOT move).
        cw = right - left
        ch = bottom - top
        s = max(cw / w0, ch / h0)
        lw = w0 * s
        lh = h0 * s
        if moves_left:
            left = right - lw
        else:
            right = left + lw
        if moves_top:
            top = bottom - lh
        else:
            bottom = top + lh

    return (left, top, right - left, bottom - top)


def _float_anchor_point(handle, x_pt, y_pt, w_pt, h_pt):
    """The local point that ``float_resized_rect`` holds FIXED for ``handle``
    -- the opposite corner for a corner handle, the opposite edge's midpoint
    for an edge handle.  Used to keep that point fixed on screen when a
    rotated float is resized."""
    left = float(x_pt)
    top = float(y_pt)
    right = left + float(w_pt)
    bottom = top + float(h_pt)
    midx = (left + right) / 2.0
    midy = (top + bottom) / 2.0
    return {
        "se": (left, top), "sw": (right, top),
        "ne": (left, bottom), "nw": (right, bottom),
        "e": (left, midy), "w": (right, midy),
        "s": (midx, top), "n": (midx, bottom),
    }.get(str(handle), (left, top))


def float_rotated_resize(handle, x_pt, y_pt, w_pt, h_pt, rot_deg,
                         screen_dx_pt, screen_dy_pt, min_pt,
                         lock_aspect=False):
    """New ``(x_pt, y_pt, w_pt, h_pt)`` for resizing a ROTATED float by
    dragging ``handle``, given the cursor's screen-space movement in points.

    The drag is interpreted along the object's OWN (rotated) axes -- the
    screen delta is rotated into the local frame before ``float_resized_rect``
    -- and the anchor (the corner/edge opposite the handle, which
    ``float_resized_rect`` holds fixed in local space) is kept fixed ON SCREEN
    by translating the resized rect to compensate for the centre shift under
    rotation.  Because translating the whole rect moves its centre and anchor
    together, the compensating shift is simply the difference of the anchor's
    rotated positions before and after -- no matrix inverse.  Reduces EXACTLY
    to ``float_resized_rect`` when ``rot_deg`` == 0 (no rotation, zero shift).
    Pure geometry.
    """
    a = math.radians(float(rot_deg))
    ca = math.cos(a)
    sa = math.sin(a)
    # Screen-space delta -> object-local delta (inverse rotation).
    dlx = float(screen_dx_pt) * ca + float(screen_dy_pt) * sa
    dly = -float(screen_dx_pt) * sa + float(screen_dy_pt) * ca
    nx, ny, nw, nh = float_resized_rect(
        handle, x_pt, y_pt, w_pt, h_pt, dlx, dly, min_pt,
        lock_aspect=lock_aspect)
    if not rot_deg:
        return (nx, ny, nw, nh)
    ax, ay = _float_anchor_point(handle, x_pt, y_pt, w_pt, h_pt)

    def rotated_about(px, py, cx, cy):
        ox = px - cx
        oy = py - cy
        return (cx + (ox * ca - oy * sa), cy + (ox * sa + oy * ca))

    ra_old = rotated_about(ax, ay, float(x_pt) + float(w_pt) / 2.0,
                           float(y_pt) + float(h_pt) / 2.0)
    ra_new = rotated_about(ax, ay, nx + nw / 2.0, ny + nh / 2.0)
    return (nx + (ra_old[0] - ra_new[0]),
            ny + (ra_old[1] - ra_new[1]), nw, nh)


def float_model_box_from_visual_resize(
        handle, model_x, model_y, model_w, model_h,
        visual_x, visual_y, visual_w, visual_h, rot_deg,
        screen_dx, screen_dy, min_visual, lock_aspect=False):
    """Resize a semantic box from a drag on an inset visual rectangle.

    ``model_*`` is the persisted/layout box and ``visual_*`` the unrotated
    painted footprint inside it, in the SAME coordinate space.  The visual
    rectangle is resized by the ordinary handle rule, then the affine mapping
    from old visual rectangle to new visual rectangle is applied to the model
    box.  Rotation compensation uses the MODEL centres, so an asymmetric visual
    extent still holds the grabbed handle's opposite anchor fixed on screen.

    This is the exact geometry needed when chrome hugs paint but layout/export
    retain a larger typographic frame; no caller has to duplicate inset ratios
    or infer them from a content type.
    """
    mw = float(model_w)
    mh = float(model_h)
    vx = float(visual_x)
    vy = float(visual_y)
    vw = float(visual_w)
    vh = float(visual_h)
    if mw <= 0.0 or mh <= 0.0 or vw <= 0.0 or vh <= 0.0:
        return (float(model_x), float(model_y), mw, mh)
    a = math.radians(float(rot_deg))
    ca = math.cos(a)
    sa = math.sin(a)
    dlx = float(screen_dx) * ca + float(screen_dy) * sa
    dly = -float(screen_dx) * sa + float(screen_dy) * ca
    nvx, nvy, nvw, nvh = float_resized_rect(
        handle, vx, vy, vw, vh, dlx, dly, min_visual,
        lock_aspect=lock_aspect)
    sx = nvw / vw
    sy = nvh / vh
    mx = float(model_x)
    my = float(model_y)
    nmx = nvx + (mx - vx) * sx
    nmy = nvy + (my - vy) * sy
    nmw = mw * sx
    nmh = mh * sy
    if not rot_deg:
        return (nmx, nmy, nmw, nmh)

    old_anchor = _float_anchor_point(handle, vx, vy, vw, vh)
    new_anchor = _float_anchor_point(handle, nvx, nvy, nvw, nvh)

    def rotated_about(px, py, cx, cy):
        ox = px - cx
        oy = py - cy
        return (cx + (ox * ca - oy * sa), cy + (ox * sa + oy * ca))

    old_pivot = (mx + mw / 2.0, my + mh / 2.0)
    new_pivot = (nmx + nmw / 2.0, nmy + nmh / 2.0)
    ra_old = rotated_about(old_anchor[0], old_anchor[1],
                           old_pivot[0], old_pivot[1])
    ra_new = rotated_about(new_anchor[0], new_anchor[1],
                           new_pivot[0], new_pivot[1])
    return (nmx + (ra_old[0] - ra_new[0]),
            nmy + (ra_old[1] - ra_new[1]), nmw, nmh)


def float_refit_size(x_pt, y_pt, w_pt, h_pt, rot_deg, new_w_pt, new_h_pt):
    """New ``(x_pt, y_pt, w_pt, h_pt)`` for a float whose CONTENT changed
    size and whose box must be refit to ``(new_w_pt, new_h_pt)`` while its
    TOP-LEFT corner stays fixed ON SCREEN -- the inverse of a resize drag.

    A resize drag changes the box and lets the content follow; an in-place
    content edit (typing into a math float) changes the content and the box
    must follow it.  The float's canonical position is its top-left
    ``(x_pt, y_pt)`` (the convention ``moved_to`` and float
    creation all use), so refit grows/shrinks the box toward the bottom-right
    from that anchor.  For a ROTATED float the painter spins the box about its
    centre, so a naive top-left-anchored grow would shift the centre and swing
    the visible object; this keeps the top-left corner fixed in SCREEN space by
    the same anchor-compensation ``float_rotated_resize`` uses -- the anchor's
    rotated position about the old centre versus the new centre, shifted by the
    difference, no matrix inverse.  At ``rot_deg`` == 0 the compensation is zero
    and the result is exactly ``(x_pt, y_pt, new_w_pt, new_h_pt)``.  Width and
    height are not clamped here (the content's own ``get_size`` supplies them);
    pure geometry.
    """
    x = float(x_pt)
    y = float(y_pt)
    nw = float(new_w_pt)
    nh = float(new_h_pt)
    if not rot_deg:
        return (x, y, nw, nh)
    a = math.radians(float(rot_deg))
    ca = math.cos(a)
    sa = math.sin(a)

    def rotated_about(px, py, cx, cy):
        ox = px - cx
        oy = py - cy
        return (cx + (ox * ca - oy * sa), cy + (ox * sa + oy * ca))

    # The top-left corner is the anchor held fixed on screen.  Its rotated
    # position about the OLD centre must equal its rotated position about the
    # NEW centre after the box grew; shift the (still top-left-anchored) new
    # rect by that difference.
    ra_old = rotated_about(x, y, x + float(w_pt) / 2.0, y + float(h_pt) / 2.0)
    ra_new = rotated_about(x, y, x + nw / 2.0, y + nh / 2.0)
    return (x + (ra_old[0] - ra_new[0]),
            y + (ra_old[1] - ra_new[1]), nw, nh)


def _fmt_num(value):
    """Trim a number for clean LaTeX output (160.0 -> '160', 99.5 -> '99.5',
    -0.0 -> '0').  A local formatter so this pure module needs no import of
    the content layer (which has its own equivalent)."""
    f = float(value)
    if f == 0.0:
        return "0"
    if f == int(f):
        return str(int(f))
    return ("%.4f" % f).rstrip("0").rstrip(".")


def float_export_node(content_latex, x_pt, y_pt, w_pt, h_pt, rot_deg,
                      page_h_pt):
    """A single TikZ ``\\node`` placing a float's content at its page-relative
    position and rotation, for an overlay whose coordinate system is the
    page's LOWER-LEFT corner with y UP and pt units -- the same convention the
    page-border shipout overlay uses.

    The float's centre (its top-left ``(x_pt, y_pt)`` plus half its size) is
    mapped into that system: ``x`` is unchanged, ``y`` flips because the
    canvas measures it downward from the page top while the overlay measures
    it upward from the bottom.  The content is rotated about that centre;
    canvas rotation is clockwise in a y-down space, so the TikZ angle
    (counter-clockwise, y-up) is the negation.  ``anchor=center`` is required
    so the rotated node stays centred on the point.  ``content_latex`` is the
    wrapped content's own ``to_latex()`` (a ``tikzpicture`` whose bounding box
    is already ``w_pt`` x ``h_pt``), embedded verbatim.  Pure string assembly;
    the caller groups a page's nodes into one foreground overlay.
    """
    cx = float(x_pt) + float(w_pt) / 2.0
    cy = float(page_h_pt) - (float(y_pt) + float(h_pt) / 2.0)
    angle = -float(rot_deg)
    return (
        "  \\node[anchor=center, rotate=%s, inner sep=0pt] at (%s,%s) {%%\n"
        "%s\n"
        "  };\n"
        % (_fmt_num(angle), _fmt_num(cx), _fmt_num(cy), content_latex)
    )


def float_export_node_anchored(content_latex, cx_pt, dy_pt, mark_id, rot_deg):
    """A single TikZ float node whose HORIZONTAL position is page-absolute
    (``cx_pt`` in the overlay's lower-left / y-up / pt frame, exactly as
    ``float_export_node`` computes it) but whose VERTICAL position is anchored
    to a ``\\tikzmark`` dropped in the body text at the float's nearest line.

    The PDF body is set on TeX's own vertical rhythm, which differs slightly
    from the canvas's, so a page-absolute float drifts away from the
    surrounding text further down the page.  Pinning the float's vertical
    placement to the real typeset position of its nearest line -- the
    ``pic cs:<mark_id>`` coordinate, resolved on the second pass -- makes the
    float follow that line, preserving the float-to-text relationship the
    canvas drew.  Horizontal placement does not drift (it is reconciled
    elsewhere) and so stays page-absolute, identical to ``float_export_node``.

    ``cx_pt`` is the float centre's x in the overlay frame.  ``dy_pt`` is the
    SIGNED vertical offset, same pt unit, from the anchored line's baseline UP
    to the float centre (canvas baseline minus canvas centre, y-up), so the
    node centre lands at ``y = (mark baseline) + dy_pt``.  ``mark_id`` is the
    ``\\tikzmark`` name on that line; rotation matches ``float_export_node``
    (canvas clockwise -> TikZ counter-clockwise, negated); ``anchor=center``
    keeps the rotated node centred on the point.  Requires the enclosing
    ``tikzpicture`` to carry ``remember picture`` and the document to run two
    passes (so the mark settles).  ``\\p1``/``\\y1`` are the ``let`` syntax of
    the TikZ ``calc`` library.  Pure string assembly.
    """
    angle = -float(rot_deg)
    dy = float(dy_pt)
    if dy >= 0.0:
        yterm = "\\y1+%spt" % _fmt_num(dy)
    else:
        yterm = "\\y1-%spt" % _fmt_num(-dy)
    return (
        "  \\path let \\p1=(pic cs:%s) in\n"
        "    node[anchor=center, rotate=%s, inner sep=0pt] at (%s,{%s}) {%%\n"
        "%s\n"
        "  };\n"
        % (mark_id, _fmt_num(angle), _fmt_num(cx_pt), yterm, content_latex)
    )


# ---------------------------------------------------------------------------
# Float alignment guides (pure)
# ---------------------------------------------------------------------------
#
# Smart-guide geometry for the drag-time ghost alignment grid on the main page
# canvas: as a float is dragged, its edges and centres are compared against the
# same references of every OTHER float on the page, and the shared lines light
# up so a baseline or a vertical axis can be lined up exactly.  Pure and Qt-free
# (points in, points out); the view supplies the boxes and paints the result.

FLOAT_ALIGN_TOL_PT = 3.0   # pull radius for edge/centre alignment, in points
#                             (matches the figure editor's snap radius, so the
#                             alignment "feel" is consistent across surfaces)


def float_alignment_refs(x_pt, y_pt, w_pt, h_pt, rot_deg=0.0):
    """The six alignment reference values of a float's VISIBLE box, in
    page-relative points: the vertical guides ``(left, centre, right)`` as
    x-values and the horizontal guides ``(top, middle, bottom)`` as y-values.

    The box is taken rotation-aware -- a rotated float aligns by the box the
    viewer actually sees, so its references come from the rotated axis-aligned
    bounding box (``rotated_aabb``), not the unrotated placement rectangle.  For
    an unrotated float the visible box IS the placement rectangle, so the
    references are exactly its edges and centres.  Pure geometry.

    Returns ``((left_x, centre_x, right_x), (top_y, middle_y, bottom_y))``.
    """
    lo_x, lo_y, hi_x, hi_y = rotated_aabb(
        float(x_pt), float(y_pt),
        float(x_pt) + float(w_pt), float(y_pt) + float(h_pt),
        float(rot_deg))
    centre_x = (lo_x + hi_x) / 2.0
    middle_y = (lo_y + hi_y) / 2.0
    return ((lo_x, centre_x, hi_x), (lo_y, middle_y, hi_y))


def _axis_alignment(edges, candidates, tol):
    """``(active_candidates, snap_delta)`` for one axis.

    ``active_candidates`` is the set of candidate values a dragged ``edge`` sits
    within ``tol`` of (the lines to illuminate).  ``snap_delta`` is the signed
    offset that lands the NEAREST such (edge, candidate) pairing exactly on its
    candidate -- ``candidate - edge`` -- so applying it to the float's position
    shifts every edge rigidly and makes the nearest one coincide; it is ``0.0``
    when the axis has no alignment.  Ties resolve by smaller ``|delta|`` then
    smaller ``candidate``, so the result is independent of iteration order and
    fully deterministic.
    """
    active = set()
    best = None   # (abs_delta, delta, candidate) -- total order for determinism
    for cand in candidates:
        for edge in edges:
            delta = cand - edge
            if abs(delta) <= tol:
                active.add(cand)
                key = (abs(delta), delta, cand)
                if best is None or key < best:
                    best = key
    snap = best[1] if best is not None else 0.0
    return (active, snap)


def float_alignment_guides(drag_box, sibling_boxes, tol_pt=FLOAT_ALIGN_TOL_PT):
    """Alignment guides between a dragged float and its page siblings, all in
    page-relative points.

    ``drag_box`` and each entry of ``sibling_boxes`` are ``(x_pt, y_pt, w_pt,
    h_pt, rot_deg)`` tuples.  The caller excludes the dragged float from
    ``sibling_boxes`` (a float never aligns to itself).  ``tol_pt`` is the pull
    radius: a dragged edge/centre within it of a sibling edge/centre counts as
    aligned.

    Returns ``(active_v_xs, active_h_ys, candidate_v_xs, candidate_h_ys,
    snap_dx_pt, snap_dy_pt)``:

      * ``candidate_v_xs`` / ``candidate_h_ys`` -- every sibling vertical /
        horizontal reference (deduplicated, sorted): the faint 'ghost grid' the
        caller paints across the page while dragging.
      * ``active_v_xs`` / ``active_h_ys`` -- the subset a dragged edge/centre
        currently coincides with within ``tol_pt`` (deduplicated, sorted): the
        lines the caller illuminates in the accent.
      * ``snap_dx_pt`` / ``snap_dy_pt`` -- the per-axis offset that lands the
        nearest aligned dragged edge exactly on its guide (``0.0`` when that
        axis has no alignment), for the caller to apply on release.

    Deterministic and pure, so it is fully unit-testable headless.
    """
    dxs, dys = float_alignment_refs(*drag_box)

    cand_x = set()
    cand_y = set()
    for box in sibling_boxes:
        sxs, sys_ = float_alignment_refs(*box)
        cand_x.update(sxs)
        cand_y.update(sys_)

    active_x, snap_dx = _axis_alignment(dxs, cand_x, float(tol_pt))
    active_y, snap_dy = _axis_alignment(dys, cand_y, float(tol_pt))

    return (sorted(active_x), sorted(active_y),
            sorted(cand_x), sorted(cand_y),
            snap_dx, snap_dy)


def float_fit_box_aspect_locked(handle, x_pt, y_pt, w_pt, h_pt,
                                avail_w, avail_h):
    """Uniformly scale an aspect-locked box DOWN so it fits within
    ``(avail_w, avail_h)``, holding the handle's anchor -- the corner/edge
    ``float_resized_rect`` keeps fixed -- in place.  Returns
    ``(x_pt, y_pt, w_pt, h_pt)``.

    Width and height scale by ONE factor, so the box's aspect ratio is
    preserved EXACTLY: a raster fit to the box (a Package Block re-rastered to
    its float box) can never smear.  This is the aspect-locked companion to
    ``float_clamp_box``, which caps the two axes INDEPENDENTLY and so must run
    AFTER this -- only to pin the position, never to break the aspect this has
    just fixed.  The minimum-extent floor is the resize step's job upstream
    (``float_rotated_resize``) and the margin clamp's job downstream
    (``float_clamp_box``); this function only removes overflow, so it never
    grows a box and never pushes one below its minimum.

    A box that already fits, or any degenerate input (a non-positive box or
    available region), is returned unchanged.  Pure geometry -- no state, so it
    is shared by the live preview and the commit and unit-tested headlessly."""
    w = float(w_pt)
    h = float(h_pt)
    aw = float(avail_w)
    ah = float(avail_h)
    if not (w > 1e-9 and h > 1e-9 and aw > 1e-9 and ah > 1e-9):
        return (float(x_pt), float(y_pt), w, h)
    k = min(1.0, aw / w, ah / h)
    if k >= 1.0:
        return (float(x_pt), float(y_pt), w, h)
    sw = w * k
    sh = h * k
    # The anchor is the corner/edge float_resized_rect holds fixed for this
    # handle; re-place the shrunk box so that same point stays put.
    ax, ay = _float_anchor_point(handle, x_pt, y_pt, w, h)
    rel = {
        "se": (0.0, 0.0), "sw": (1.0, 0.0),
        "ne": (0.0, 1.0), "nw": (1.0, 1.0),
        "e": (0.0, 0.5), "w": (1.0, 0.5),
        "s": (0.5, 0.0), "n": (0.5, 1.0),
    }.get(str(handle), (0.0, 0.0))
    rx, ry = rel
    return (ax - rx * sw, ay - ry * sh, sw, sh)
