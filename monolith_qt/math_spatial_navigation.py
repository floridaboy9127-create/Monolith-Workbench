"""Cross-slot vertical navigation over already placed math geometry."""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from monolith_qt.math_row_navigation import vertical_target


@dataclass(frozen=True, slots=True)
class SpatialStop:
    path: tuple
    offset: int
    affinity: str
    x_px: float
    baseline_y_px: float


def _finite(value):
    return type(value) in (int, float) and isfinite(value)


def _flatten(boxes):
    result = []
    pending = list(reversed(tuple(boxes or ())))
    while pending:
        box = pending.pop()
        result.append(box)
        pending.extend(reversed(tuple(getattr(box, "children", ()) or ())))
    return result


def _path_key(path):
    return tuple((0, item) if type(item) is int else (1, str(item)) for item in path)


def _box_stops(box):
    path = getattr(box, "slot_path", None)
    if not isinstance(path, tuple) or not path:
        return ()
    try:
        native = tuple(box.navigation_stops())
    except (AttributeError, TypeError, ValueError, OverflowError):
        native = ()
    result = []
    for stop in native:
        if (type(getattr(stop, "offset", None)) is not int or stop.offset < 0
                or getattr(stop, "affinity", None) not in ("forward", "backward")
                or not _finite(getattr(stop, "x_px", None))
                or not _finite(getattr(stop, "baseline_y_px", None))):
            return ()
        result.append(SpatialStop(path, stop.offset, stop.affinity,
                                  float(stop.x_px), float(stop.baseline_y_px)))
    if result:
        return tuple(result)
    # Empty rows have no painted row items.  Their actual slot rectangle and
    # caret geometry still provide one exact, non-model navigation target.
    caret_xs = getattr(box, "caret_xs", ()) or ()
    x = caret_xs[0] if caret_xs and _finite(caret_xs[0]) else getattr(box, "x_px", None)
    top = getattr(box, "top_y_px", None)
    height = getattr(box, "height_px", None)
    if not (_finite(x) and _finite(top) and _finite(height) and height >= 0):
        return ()
    return (SpatialStop(path, 0, "forward", float(x), float(top) + float(height) / 2.0),)


def _current_stop(box, caret, affinity):
    stops = _box_stops(box)
    matching = [stop for stop in stops
                if stop.offset == caret and stop.affinity == affinity]
    if len(matching) == 1:
        return matching[0]
    offsets = [stop for stop in stops if stop.offset == caret]
    return offsets[0] if len(offsets) == 1 else None


def _scope_prefixes(path):
    # A slot path is slot,(atom,slot)*.  The owner prefixes are therefore
    # path without 1, 3, 5... trailing elements, innermost first.
    return tuple(path[:cut] for cut in range(len(path) - 1, -1, -2))


def _semantic_row_path(path, delta):
    slot_id = path[-1]
    if not isinstance(slot_id, str):
        return None
    parts = slot_id.split(":")
    try:
        if len(parts) == 3 and parts[0] == "cell":
            row = int(parts[1]) + delta
            return path[:-1] + (f"cell:{row}:{int(parts[2])}",) if row >= 0 else None
        if len(parts) == 2 and parts[0] in (
                "value", "condition", "left", "right", "row"):
            row = int(parts[1]) + delta
            return path[:-1] + (f"{parts[0]}:{row}",) if row >= 0 else None
    except ValueError:
        return None
    return None


def vertical_target_across_boxes(boxes, path, caret, affinity, delta,
                                 preferred_x=None):
    """Return ``(path, offset, affinity, preferred_x)`` or ``None``.

    Existing same-slot row navigation is authoritative and runs first.  Only
    when it has no target do we inspect immediate sibling slots, widening one
    containing structure at a time.  No layout or metric provider is called.
    """
    if (not isinstance(path, tuple) or not path or type(caret) is not int
            or caret < 0 or affinity not in ("forward", "backward")
            or type(delta) is not int or delta not in (-1, 1)
            or (preferred_x is not None and not _finite(preferred_x))):
        return None
    flat = _flatten(boxes)
    current_box = next((box for box in flat
                        if getattr(box, "slot_path", None) == path), None)
    if current_box is None:
        return None
    local = vertical_target(current_box, caret, affinity, delta, preferred_x)
    if local is not None:
        offset, next_affinity, retained_x = local
        return path, offset, next_affinity, retained_x
    current = _current_stop(current_box, caret, affinity)
    if current is None:
        return None
    retained_x = current.x_px if preferred_x is None else float(preferred_x)
    semantic_path = _semantic_row_path(path, delta)
    if semantic_path is not None:
        semantic_box = next((box for box in flat
                             if getattr(box, "slot_path", None) == semantic_path), None)
        semantic = [
            stop for stop in (_box_stops(semantic_box) if semantic_box is not None else ())
            if (stop.baseline_y_px < current.baseline_y_px if delta < 0
                else stop.baseline_y_px > current.baseline_y_px)
        ]
        if semantic:
            target = min(
                semantic,
                key=lambda stop: (abs(stop.x_px - retained_x), stop.offset,
                                  stop.affinity != "forward"),
            )
            return target.path, target.offset, target.affinity, retained_x
    all_stops = tuple(stop for box in flat for stop in _box_stops(box))
    for prefix in _scope_prefixes(path):
        candidates = [
            stop for stop in all_stops
            if stop.path != path
            and len(stop.path) == len(prefix) + 1
            and stop.path[:len(prefix)] == prefix
            and (stop.baseline_y_px < current.baseline_y_px if delta < 0
                 else stop.baseline_y_px > current.baseline_y_px)
        ]
        if not candidates:
            continue
        vertical_distance = min(abs(stop.baseline_y_px - current.baseline_y_px)
                                for stop in candidates)
        nearest_band = [stop for stop in candidates
                        if abs(stop.baseline_y_px - current.baseline_y_px)
                        == vertical_distance]
        target = min(
            nearest_band,
            key=lambda stop: (abs(stop.x_px - retained_x), _path_key(stop.path),
                              stop.offset, stop.affinity != "forward"),
        )
        return target.path, target.offset, target.affinity, retained_x
    return None

