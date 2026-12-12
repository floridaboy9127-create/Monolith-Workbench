"""Pure vertical movement over Core's already placed insertion affinities."""
from math import isfinite


def _finite_number(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def vertical_target(box, caret, affinity, delta, preferred_x=None):
    """Return a same-slot target at the nearest actual baseline in direction.

    The first move retains its current x for subsequent moves. At a shared
    insertion offset, affinity selects the current row-item baseline. An outer
    boundary has only one affinity and uses that unique stop. Target ties use
    lower offset, then forward affinity, independently of row traversal order.
    Missing/unsupported geometry and a row boundary return None.
    """
    if type(caret) is not int or caret < 0 or affinity not in ('forward', 'backward'):
        return None
    if type(delta) is not int or delta not in (-1, 1):
        return None
    if preferred_x is not None and not _finite_number(preferred_x):
        return None
    try:
        stops = box.navigation_stops()
        if not stops:
            return None
        for stop in stops:
            if (type(stop.offset) is not int or stop.offset < 0
                    or stop.affinity not in ('forward', 'backward')
                    or not _finite_number(stop.x_px)
                    or not _finite_number(stop.baseline_y_px)):
                return None
        current = [stop for stop in stops if stop.offset == caret]
        matching = [stop for stop in current if stop.affinity == affinity]
        if len(matching) == 1:
            current = matching[0]
        elif not matching and len(current) == 1:
            current = current[0]
        else:
            return None
        if preferred_x is None:
            preferred_x = current.x_px
        candidates = [stop for stop in stops
                      if (stop.baseline_y_px < current.baseline_y_px if delta < 0
                          else stop.baseline_y_px > current.baseline_y_px)]
        if not candidates:
            return None
        baselines = (stop.baseline_y_px for stop in candidates)
        baseline = max(baselines) if delta < 0 else min(baselines)
        candidates = [stop for stop in candidates if stop.baseline_y_px == baseline]
        target = min(candidates, key=lambda stop: (abs(stop.x_px - preferred_x),
                                                   stop.offset, stop.affinity != 'forward'))
        return target.offset, target.affinity, preferred_x
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
