"""
monolith_qt.paint_recorder -- exact recording and replay of a QPainter call
stream.

A page's content is painted by Python code that walks every glyph and
recomputes, on every paint, a great deal that only changes when the page's
layout changes; Qt's own drawing is a small part of that cost.  This module
lets a view paint a layer ONCE through its existing painters while recording
every call they make, and then reproduce later frames by replaying the
recorded calls.

Exactness, by construction
--------------------------
* **The same calls, in the same order, with the same arguments.**  The
  recorder stands between the painting code and the real ``QPainter``: every
  state-changing or drawing call is forwarded to the real painter (so the
  recording pass paints its frame for real) and appended to the recording with
  its arguments held by value.  A replay issues exactly those calls on the
  target painter.  Nothing is re-derived or rounded -- unlike ``QPicture``,
  whose serialisation rounds pen widths and fill rectangles: a coordinate is
  kept as the very double or integer it was, and every other argument as a
  value copy (or as an earlier, equal copy -- see the tape below).
* **The painter's inherited state is checked, not assumed.**  A recorded
  stream depends on the state of the painter it was recorded on only where the
  painting code READ that state (``font()``, ``fontMetrics()``, ``pen()``,
  ``device()``, the bounding rectangle ``drawText`` returns, ...).  Each such
  read of a state the stream had not itself set is recorded as a requirement
  on the INHERITED value -- the value the painter held when recording began --
  and a recording is replayed only onto a painter whose current state meets
  every requirement.  Everything else the stream draws inherits the target
  painter's transform, clip and state, exactly as painting directly would.
* **Lookups with side effects are repeated, not skipped.**  Painting code that
  consults a cache with side effects (an LRU touch, a queued compile or decode)
  routes the query through ``paint_lookup``.  The recording keeps each query
  and the outcome the painting code acted on; before a replay every query is
  issued again -- so the cache sees what a direct paint would show it -- and the
  recording is replayed only if every outcome is unchanged.  A plain painter
  painting something kept for later (a page raster's band) has its lookups
  kept the same way while it is observed (``observe_lookups``), and what it
  painted is served only while ``lookups_hold`` holds for them.
* **Anything it cannot vouch for invalidates the recording.**  A painter
  method outside the known drawing / state / query sets, keyword arguments, an
  argument of a type it cannot copy by value, a ``restore()`` of a state saved
  before recording began, or a use of the paint device beyond its pixel ratio
  and resolution marks the recording invalid.  The call is still forwarded, so
  the frame being painted is unaffected; the recording is simply never
  replayed.

The tape
--------
A page paints thousands of calls, and a recording outlives many frames, so it
is kept as a compact tape rather than as thousands of Qt objects: each call's
form (its method and the kinds of its arguments) as a small integer, its
coordinates -- the doubles of every ``QPointF`` / ``QRectF`` / ``QLineF`` and
float, the integers of every ``QPoint`` / ``QRect`` and int -- in flat arrays,
and its other arguments in one list, where a font, pen, brush or colour equal to
one already on the tape is the earlier copy again.  Rebuilding a ``QPointF``
from its two doubles reproduces it exactly, and an equal font / pen / brush /
colour sets the painter to the same state, so the calls replayed are the calls
recorded.  The tape keeps a recording to a few dozen garbage-collected
objects instead of tens of thousands -- recordings held between frames would
otherwise lengthen every full collection the interpreter makes.

``RecordingCache`` keeps recordings per slot under a byte budget, evicting the
least recently used slots outside the range the view last painted.

Pure Qt-layer infrastructure: it knows nothing about documents, pages or
layout, and imports nothing from ``monolith_core``.
"""

import enum
from array import array
from collections import OrderedDict

from PySide6.QtCore import (
    QLine, QLineF, QPoint, QPointF, QRect, QRectF, QSize, QSizeF,
)
from PySide6.QtGui import (
    QBrush, QColor, QConicalGradient, QFont, QGlyphRun, QImage,
    QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygon,
    QPolygonF, QRadialGradient, QRegion, QStaticText, QTextOption, QTransform,
)

from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core.memory_budget import (
    EVICT_BUDGET, EVICT_CLEARED, EVICT_STALE, MemoryLedger)


# Value types whose copy constructor yields an independent value -- or, for
# Qt's implicitly-shared types (pixmaps, images, fonts, pens, paths, ...), a
# copy that detaches the moment either side is written -- so a recorded
# argument can never change after it was recorded.
_VALUE_TYPES = {
    QPen: QPen, QBrush: QBrush, QFont: QFont, QColor: QColor,
    QPainterPath: QPainterPath, QPolygonF: QPolygonF, QPolygon: QPolygon,
    QTransform: QTransform, QRegion: QRegion,
    QRectF: QRectF, QRect: QRect, QPointF: QPointF, QPoint: QPoint,
    QLineF: QLineF, QLine: QLine, QSizeF: QSizeF, QSize: QSize,
    QPixmap: QPixmap, QImage: QImage, QGlyphRun: QGlyphRun,
    QStaticText: QStaticText, QTextOption: QTextOption,
    QLinearGradient: QLinearGradient, QRadialGradient: QRadialGradient,
    QConicalGradient: QConicalGradient,
}
_IMMUTABLE_TYPES = frozenset((bool, int, float, str, bytes, type(None)))

# The painter states this module tracks.  A setter either SETS a state outright
# (the state's value afterwards no longer depends on what the painter held) or
# MODIFIES it relative to its current value (a transform composed onto the
# current one, a clip intersected with the current one, one render hint turned
# on among the others).  Only an outright set frees a later read of that state
# from depending on the painter's inherited value.
_SET = "set"
_MODIFY = "modify"

# The recorded painter methods: name -> (state, how) for a state-changing
# call, or None for a drawing call.  save() / restore() are handled apart.
_RECORDED = {
    "setPen": ("pen", _SET), "setBrush": ("brush", _SET),
    "setFont": ("font", _SET), "setBackground": ("background", _SET),
    "setBackgroundMode": ("background_mode", _SET),
    "setBrushOrigin": ("brush_origin", _SET),
    "setCompositionMode": ("composition", _SET),
    "setOpacity": ("opacity", _SET),
    "setLayoutDirection": ("layout_direction", _SET),
    "setRenderHint": ("hints", _MODIFY), "setRenderHints": ("hints", _MODIFY),
    "setClipRect": ("clip", _MODIFY), "setClipRegion": ("clip", _MODIFY),
    "setClipPath": ("clip", _MODIFY), "setClipping": ("clip", _MODIFY),
    "setTransform": ("transform", _MODIFY),
    "setWorldTransform": ("transform", _MODIFY),
    "resetTransform": ("transform", _MODIFY),
    "translate": ("transform", _MODIFY), "rotate": ("transform", _MODIFY),
    "scale": ("transform", _MODIFY), "shear": ("transform", _MODIFY),
    "setWorldMatrixEnabled": ("transform", _MODIFY),
    "setViewTransformEnabled": ("transform", _MODIFY),
    "setViewport": ("transform", _MODIFY), "setWindow": ("transform", _MODIFY),
    "drawArc": None, "drawChord": None, "drawConvexPolygon": None,
    "drawEllipse": None, "drawGlyphRun": None, "drawImage": None,
    "drawLine": None, "drawLines": None, "drawPath": None, "drawPie": None,
    "drawPixmap": None, "drawPoint": None, "drawPoints": None,
    "drawPolygon": None, "drawPolyline": None, "drawRect": None,
    "drawRects": None, "drawRoundedRect": None, "drawStaticText": None,
    "drawText": None, "drawTiledPixmap": None, "eraseRect": None,
    "fillPath": None, "fillRect": None, "strokePath": None,
}

# A drawing call that also RETURNS something the painting code may use: the
# bounding rectangle ``drawText`` lays its text out in, which depends on the
# font and on the paint device's resolution.
_RETURNING_DRAW_STATES = {"drawText": ("font", "device_dpi")}

# The read-only painter methods: name -> the painter states its answer
# depends on.  The clip is held in device space, so reading it back depends on
# the transform as well; text metrics depend on the device's logical
# resolution (the one Qt resolves font sizes against on every paint device).
_QUERIES = {
    "font": ("font",),
    "fontMetrics": ("font", "device_dpi"),
    "fontInfo": ("font", "device_dpi"),
    "boundingRect": ("font", "device_dpi"),
    "pen": ("pen",), "brush": ("brush",), "background": ("background",),
    "backgroundMode": ("background_mode",),
    "brushOrigin": ("brush_origin",), "brushOriginF": ("brush_origin",),
    "clipRegion": ("clip", "transform"), "clipPath": ("clip", "transform"),
    "clipBoundingRect": ("clip", "transform"), "hasClipping": ("clip",),
    "compositionMode": ("composition",), "opacity": ("opacity",),
    "renderHints": ("hints",), "testRenderHint": ("hints",),
    "layoutDirection": ("layout_direction",),
    "transform": ("transform",), "worldTransform": ("transform",),
    "deviceTransform": ("transform", "dpr"),
    "combinedTransform": ("transform",),
    "worldMatrixEnabled": ("transform",),
    "viewTransformEnabled": ("transform",),
    "viewport": ("transform",), "window": ("transform",),
    "isActive": (),
}


def _device_pixel_ratio(painter):
    device = painter.device()
    return float(device.devicePixelRatioF()) if device is not None else None


def _device_dpi(painter):
    device = painter.device()
    if device is None:
        return None
    return (device.logicalDpiX(), device.logicalDpiY())


def _device_physical_dpi(painter):
    device = painter.device()
    if device is None:
        return None
    return (device.physicalDpiX(), device.physicalDpiY())


# How to read each tracked state from a live painter, as a value that compares
# equal exactly when the state is the same.
_STATE_READERS = {
    "font": lambda p: QFont(p.font()),
    "pen": lambda p: QPen(p.pen()),
    "brush": lambda p: QBrush(p.brush()),
    "background": lambda p: QBrush(p.background()),
    "background_mode": lambda p: p.backgroundMode(),
    "brush_origin": lambda p: QPointF(p.brushOriginF()),
    "clip": lambda p: (p.hasClipping(), QRegion(p.clipRegion())),
    "composition": lambda p: p.compositionMode(),
    "opacity": lambda p: float(p.opacity()),
    "hints": lambda p: p.renderHints(),
    "layout_direction": lambda p: p.layoutDirection(),
    "transform": lambda p: (QTransform(p.worldTransform()),
                            p.worldMatrixEnabled(),
                            p.viewTransformEnabled(),
                            QRect(p.viewport()), QRect(p.window())),
    "dpr": _device_pixel_ratio,
    "device_dpi": _device_dpi,
    "device_physical_dpi": _device_physical_dpi,
}


class _Invalid(Exception):
    """Raised while copying arguments: the value cannot be recorded."""


def _copy_value(value):
    """A value copy of one recorded argument (recursing into lists and
    tuples); raises ``_Invalid`` for a value that cannot be copied by value."""
    kind = type(value)
    if kind in _IMMUTABLE_TYPES:
        return value
    ctor = _VALUE_TYPES.get(kind)
    if ctor is not None:
        return ctor(value)
    if isinstance(value, enum.Enum):
        return value
    if kind is list:
        return [_copy_value(v) for v in value]
    if kind is tuple:
        return tuple(_copy_value(v) for v in value)
    raise _Invalid(kind.__name__)


# -- the tape ----------------------------------------------------------------
#
# Argument kinds: 'f' a float and 'P' / 'R' / 'L' a QPointF / QRectF / QLineF
# (one, two, four, four doubles); 'i' an int, 'b' a bool and 'p' / 'r' a QPoint
# / QRect (one, one, two, four integers -- a QRect by its left, top, right and
# bottom, the four integers it holds); 'o' any other argument, in the object
# list.  A call's FORM is its method with its argument kinds; every form met is
# numbered once for the process.

_FORMS = []          # code -> (unbound method, kinds, shape)
_FORM_CODES = {}     # (method name, kinds) -> code

# Replay shapes: the two forms a page paints most (a text run's font or pen,
# then the run at a point) are rebuilt inline; every other form goes through
# _decode.
_SHAPE_NONE = 0      # no arguments
_SHAPE_O = 1         # one 'o' argument
_SHAPE_PO = 2        # a QPointF, then one 'o' argument
_SHAPE_ANY = 3
_SHAPES = {"": _SHAPE_NONE, "o": _SHAPE_O, "Po": _SHAPE_PO}


def _form_code(name, kinds):
    """The number of the form ``name`` called with argument ``kinds``."""
    key = (name, kinds)
    code = _FORM_CODES.get(key)
    if code is None:
        code = len(_FORMS)
        _FORMS.append((getattr(QPainter, name), kinds,
                       _SHAPES.get(kinds, _SHAPE_ANY)))
        _FORM_CODES[key] = code
    return code


def _decode(kinds, numbers, ni, ints, ii, objects, oi):
    """Rebuild one call's arguments from the tape: ``(args, ni, ii, oi)``,
    the read positions advanced past them."""
    args = []
    for kind in kinds:
        if kind == "o":
            args.append(objects[oi])
            oi += 1
        elif kind == "P":
            args.append(QPointF(numbers[ni], numbers[ni + 1]))
            ni += 2
        elif kind == "f":
            args.append(numbers[ni])
            ni += 1
        elif kind == "R":
            args.append(QRectF(numbers[ni], numbers[ni + 1],
                               numbers[ni + 2], numbers[ni + 3]))
            ni += 4
        elif kind == "L":
            args.append(QLineF(numbers[ni], numbers[ni + 1],
                               numbers[ni + 2], numbers[ni + 3]))
            ni += 4
        elif kind == "i":
            args.append(ints[ii])
            ii += 1
        elif kind == "b":
            args.append(bool(ints[ii]))
            ii += 1
        elif kind == "p":
            args.append(QPoint(ints[ii], ints[ii + 1]))
            ii += 2
        else:   # "r"
            args.append(QRect(QPoint(ints[ii], ints[ii + 1]),
                              QPoint(ints[ii + 2], ints[ii + 3])))
            ii += 4
    return args, ni, ii, oi


# Value types shared on a tape: an argument equal to one already on it is
# stored as that earlier copy.  Each maps to a key that equal values share, so
# only same-key candidates are compared.  A font's key carries its resolve
# mask -- which attributes it sets rather than inherits from the device font --
# because QFont equality compares the attributes alone and the painter resolves
# a font against the device's by that mask.
_SHARED_KEYS = {
    QFont: lambda f: (f.resolveMask(), f.family(), f.pointSizeF(),
                      f.pixelSize(), f.weight(), f.italic()),
    QPen: lambda p: (p.widthF(), p.color().rgba(), p.style()),
    QBrush: lambda b: (b.style(), b.color().rgba()),
    QColor: lambda c: (c.spec(), c.rgba()),
}


def _same_shared(stored, value):
    """Whether a stored shared value sets the painter exactly as ``value``."""
    if not stored == value:
        return False
    if type(value) is QFont:
        return stored.resolveMask() == value.resolveMask()
    return True


# The outcome recorded for a lookup that raised.
_RAISED = object()


def _lookup_outcome(fn, args, kwargs, outcome):
    """Perform one lookup and reduce its result to the recorded outcome."""
    try:
        result = fn(*args, **kwargs)
    except Exception:
        return _RAISED
    return outcome(result)


# Painters whose lookups are observed without being recorded
# (observe_lookups): id(painter) -> the list they are appended to.
_OBSERVED = {}


def observe_lookups(painter):
    """Begin keeping every ``paint_lookup`` made on ``painter`` -- a plain
    QPainter painting something kept for later, such as a raster -- and
    return the list they are kept in, each ``(fn, args, kwargs, outcome,
    recorded)`` exactly as a recording keeps its own: what painted is valid
    later only while ``lookups_hold`` holds for them.  End with
    ``end_observing``."""
    lookups = []
    _OBSERVED[id(painter)] = lookups
    return lookups


def end_observing(painter):
    """Stop keeping ``painter``'s lookups (observe_lookups)."""
    _OBSERVED.pop(id(painter), None)


def lookups_hold(lookups):
    """Repeat every kept lookup, in order -- so each cache sees what a direct
    paint would show it -- and say whether each outcome is the one kept.
    Stops at the first that differs (the caller then paints again, which
    performs every lookup itself)."""
    for fn, args, kwargs, outcome, recorded in lookups:
        current = _lookup_outcome(fn, args, kwargs, outcome)
        if current is _RAISED or recorded is _RAISED:
            if current is not recorded:
                return False
        elif current != recorded:
            return False
    return True


def paint_lookup(painter, outcome, fn, *args, **kwargs):
    """Perform ``fn(*args, **kwargs)`` -- a query the painting code makes of a
    cache with side effects -- and return its result.

    ``outcome`` maps the result to a comparable value naming everything the
    painting code does with it (which raster it draws, or which placeholder);
    two results with equal outcomes must paint identically.  When ``painter``
    is recording, the query and its outcome become part of the recording: a
    replay first repeats the query and replays only if the outcome is unchanged.
    When ``painter``'s lookups are observed (observe_lookups) they are kept
    the same way.  For any other painter this is exactly
    ``fn(*args, **kwargs)``."""
    if type(painter) is RecordingPainter:
        kept = painter._lookups
    else:
        kept = _OBSERVED.get(id(painter)) if _OBSERVED else None
    if kept is None:
        return fn(*args, **kwargs)
    try:
        result = fn(*args, **kwargs)
    except Exception:
        kept.append((fn, args, kwargs, outcome, _RAISED))
        raise
    kept.append((fn, args, kwargs, outcome, outcome(result)))
    return result


class Recording:
    """One recorded call stream, as a tape (see the module docstring).

    ``requirements`` -- painter state name -> the inherited value the stream
    read; ``lookups`` -- each a repeated query, its arguments, its outcome
    reducer and the outcome recorded.  ``len()`` is the number of calls."""

    __slots__ = ("_codes", "_numbers", "_ints", "_objects", "requirements",
                 "lookups")

    def __init__(self, codes, numbers, ints, objects, requirements, lookups):
        self._codes = codes
        self._numbers = numbers
        self._ints = ints
        self._objects = objects
        self.requirements = requirements
        self.lookups = lookups

    def __len__(self):
        return len(self._codes)

    def calls(self):
        """Every recorded call, in order, as ``(unbound method, args)``."""
        numbers, ints, objects = self._numbers, self._ints, self._objects
        ni = ii = oi = 0
        for code in self._codes:
            method, kinds, _shape = _FORMS[code]
            args, ni, ii, oi = _decode(kinds, numbers, ni, ints, ii, objects,
                                       oi)
            yield method, tuple(args)

    def state_matches(self, painter):
        """Whether ``painter``'s current state meets every requirement."""
        for name, value in self.requirements.items():
            if _STATE_READERS[name](painter) != value:
                return False
        return True

    def lookups_hold(self):
        """Repeat every recorded lookup, in recording order; whether each
        outcome is the one recorded (the module's ``lookups_hold``)."""
        return lookups_hold(self.lookups)

    def replay(self, painter):
        """Issue every recorded call on ``painter``, in order -- the calls
        ``calls()`` yields, the two commonest forms rebuilt inline."""
        numbers, ints, objects = self._numbers, self._ints, self._objects
        forms = _FORMS
        ni = ii = oi = 0
        for code in self._codes:
            method, kinds, shape = forms[code]
            if shape == _SHAPE_O:
                method(painter, objects[oi])
                oi += 1
            elif shape == _SHAPE_PO:
                method(painter, QPointF(numbers[ni], numbers[ni + 1]),
                       objects[oi])
                ni += 2
                oi += 1
            elif shape == _SHAPE_NONE:
                method(painter)
            else:
                args, ni, ii, oi = _decode(kinds, numbers, ni, ints, ii,
                                           objects, oi)
                method(painter, *args)


class _DeviceView:
    """What the painting code sees for ``painter.device()`` while recording:
    the device's pixel ratio and resolution (each recorded as a requirement),
    and nothing else -- any other use of the device invalidates the recording
    and is forwarded to the real device."""

    __slots__ = ("_recorder", "_device")

    def __init__(self, recorder, device):
        self._recorder = recorder
        self._device = device

    def devicePixelRatioF(self):
        self._recorder._require(("dpr",))
        return self._device.devicePixelRatioF()

    def devicePixelRatio(self):
        self._recorder._require(("dpr",))
        return self._device.devicePixelRatio()

    def logicalDpiX(self):
        self._recorder._require(("device_dpi",))
        return self._device.logicalDpiX()

    def logicalDpiY(self):
        self._recorder._require(("device_dpi",))
        return self._device.logicalDpiY()

    def physicalDpiX(self):
        self._recorder._require(("device_physical_dpi",))
        return self._device.physicalDpiX()

    def physicalDpiY(self):
        self._recorder._require(("device_physical_dpi",))
        return self._device.physicalDpiY()

    def __getattr__(self, name):
        self._recorder._valid = False
        return getattr(self._device, name)


class RecordingPainter:
    """Stands in for a live ``QPainter`` while a layer is painted: forwards
    every call to the real painter and records it.  ``finish()`` returns the
    ``Recording``, or None when anything during the pass made it
    unrecordable."""

    def __init__(self, painter):
        self._painter = painter
        # The tape (see the module docstring).
        self._codes = array("I")
        self._numbers = array("d")
        self._ints = array("q")
        self._objects = []
        # Shared values already on the tape: (type, key) -> the copies; the
        # font each source object was last stored as (painters pass the same
        # cached QFont object for every glyph of a run); and the copy of each
        # type stored last (consecutive glyphs mostly share font and colour).
        self._shared_buckets = {}
        self._font_by_source = {}
        self._last_shared = {}
        self._lookups = []
        self._requirements = {}
        # The inherited value of each state modified relative to itself before
        # any read of it, captured just before that first modification.
        self._inherited = {}
        # States the stream has set outright, and the save() stack of them.
        self._set_states = set()
        self._saved_sets = []
        self._valid = True

    # -- bookkeeping -----------------------------------------------------

    def _require(self, states):
        """The painting code read something that depends on ``states``: each
        one the stream has not set outright depends on the inherited value."""
        for state in states:
            if state in self._set_states or state in self._requirements:
                continue
            if state in self._inherited:
                self._requirements[state] = self._inherited[state]
            else:
                self._requirements[state] = _STATE_READERS[state](
                    self._painter)

    def _write(self, name, args):
        """Append one call to the tape: its arguments by kind, then its form.
        An argument the tape cannot hold by value invalidates the
        recording."""
        numbers, ints, objects = self._numbers, self._ints, self._objects
        kinds = []
        try:
            for a in args:
                kind = type(a)
                if kind is float:
                    numbers.append(a)
                    kinds.append("f")
                elif kind is QPointF:
                    numbers.append(a.x())
                    numbers.append(a.y())
                    kinds.append("P")
                elif kind is str or a is None:
                    objects.append(a)
                    kinds.append("o")
                elif kind is int:
                    ints.append(a)
                    kinds.append("i")
                elif kind is QRectF:
                    numbers.append(a.x())
                    numbers.append(a.y())
                    numbers.append(a.width())
                    numbers.append(a.height())
                    kinds.append("R")
                elif kind is bool:
                    ints.append(1 if a else 0)
                    kinds.append("b")
                elif kind is QLineF:
                    numbers.append(a.x1())
                    numbers.append(a.y1())
                    numbers.append(a.x2())
                    numbers.append(a.y2())
                    kinds.append("L")
                elif kind is QPoint:
                    ints.append(a.x())
                    ints.append(a.y())
                    kinds.append("p")
                elif kind is QRect:
                    ints.append(a.left())
                    ints.append(a.top())
                    ints.append(a.right())
                    ints.append(a.bottom())
                    kinds.append("r")
                elif kind in _SHARED_KEYS:
                    objects.append(self._shared(a))
                    kinds.append("o")
                else:
                    objects.append(_copy_value(a))
                    kinds.append("o")
        except (_Invalid, OverflowError):
            self._valid = False
            return
        self._codes.append(_form_code(name, "".join(kinds)))

    def _shared(self, value):
        """The copy of a font / pen / brush / colour the tape holds for
        ``value``: an earlier, equal copy when there is one, else a new one."""
        kind = type(value)
        last = self._last_shared.get(kind)
        if last is not None and _same_shared(last, value):
            return last
        if kind is QFont:
            known = self._font_by_source.get(id(value))
            if (known is not None and known[0] is value
                    and _same_shared(known[1], value)):
                self._last_shared[kind] = known[1]
                return known[1]
        bucket = self._shared_buckets.setdefault(
            (kind, _SHARED_KEYS[kind](value)), [])
        for stored in bucket:
            if _same_shared(stored, value):
                break
        else:
            stored = kind(value)
            bucket.append(stored)
        if kind is QFont:
            self._font_by_source[id(value)] = (value, stored)
        self._last_shared[kind] = stored
        return stored

    def _before_change(self, state, how):
        """Bookkeeping for a call about to change ``state``."""
        if how is _SET:
            self._set_states.add(state)
        elif (state not in self._set_states
                and state not in self._inherited
                and state not in self._requirements):
            self._inherited[state] = _STATE_READERS[state](self._painter)

    # -- the painter surface ---------------------------------------------

    def save(self):
        if self._valid:
            self._write("save", ())
        self._saved_sets.append(frozenset(self._set_states))
        return self._painter.save()

    def restore(self):
        if self._saved_sets:
            if self._valid:
                self._write("restore", ())
            self._set_states = set(self._saved_sets.pop())
        else:
            # Restoring a state saved before recording began: the stream would
            # depend on the painter's own save stack.
            self._valid = False
        return self._painter.restore()

    def device(self):
        return _DeviceView(self, self._painter.device())

    def __getattr__(self, name):
        target = getattr(self._painter, name)
        if isinstance(target, type):
            # An enum or nested class reached through the instance
            # (``painter.RenderHint``) -- not a painter call.
            return target
        if name in _RECORDED:
            wrapper = self._recorded_wrapper(name, target)
        elif name in _QUERIES:
            wrapper = self._query_wrapper(_QUERIES[name], target)
        elif callable(target):
            def wrapper(*args, **kwargs):
                self._valid = False
                return target(*args, **kwargs)
        else:
            return target
        # Stored on the instance, so later accesses bypass __getattr__.
        setattr(self, name, wrapper)
        return wrapper

    def _recorded_wrapper(self, name, target):
        change = _RECORDED[name]
        returning_states = _RETURNING_DRAW_STATES.get(name)

        def wrapper(*args, **kwargs):
            if self._valid:
                if kwargs:
                    self._valid = False
                else:
                    self._write(name, args)
            if change is not None:
                self._before_change(*change)
            result = target(*args, **kwargs)
            if result is not None and returning_states is not None:
                self._require(returning_states)
            return result
        return wrapper

    def _query_wrapper(self, states, target):
        def wrapper(*args, **kwargs):
            self._require(states)
            return target(*args, **kwargs)
        return wrapper

    def finish(self):
        """The recording made, or None if it must not be replayed."""
        self._shared_buckets = {}
        self._font_by_source = {}
        self._last_shared = {}
        if not self._valid:
            return None
        return Recording(self._codes, self._numbers, self._ints,
                         self._objects, self._requirements, self._lookups)


class RecordingCache:
    """Recordings kept per slot, each valid for one exact set of inputs.

    A slot is any hashable the caller names a recorded layer by.  An entry is
    served only when the caller's inputs match the ones it was recorded under:
    ``identities`` compared object by object with ``is`` (the live objects the
    layer was painted from) and ``values`` compared with ``==``.  Entries are
    weighed by ``bytes_per_op`` times their length; past ``budget_bytes`` the
    least recently used entries -- an entry is used when it is stored and
    whenever ``get`` serves it -- are evicted first, except that an entry
    whose ``position`` lies inside the last ``focus`` range (a layer on screen
    now) never is, and neither is one at the ``active`` position ``focus``
    named (the page being edited, on screen or not).  So the cache is
    segmented as the cache, rendering and compilation build sheet's Phase 2
    asks: the active page's layers outrank the visible pages', which outrank
    every other (prefetched or scrolled past) page's, and only the last are
    evicted to keep the budget.  Recency is the order the entries are kept in, so a use
    and a store are O(1) and an eviction visits the entries oldest first,
    stopping as soon as the cache is within its budget.

    The cache also notes, per slot, the inputs a frame last painted a layer
    from without recording it (``painted_again``), so a caller can record a
    layer only once it holds still -- a note is kept while its position lies
    inside the focus range, and goes when the layer is recorded, discarded,
    retained out, or leaves the range.

    While the performance counters are enabled, every ``get`` is a lookup in
    the performance ledger under the cache's ``name`` -- ``hit``, ``miss``
    (nothing recorded for the slot) or ``stale`` (recorded under other
    inputs) -- and every ``put`` a build of the recording's bytes."""

    def __init__(self, budget_bytes, bytes_per_op, name="paint_recordings"):
        self._name = str(name)
        self._budget = max(0, int(budget_bytes))
        self._bytes_per_op = max(1, int(bytes_per_op))
        # slot -> (identities, values, recording, position, nbytes), least
        # recently used first.
        self._entries = OrderedDict()
        self._bytes = 0
        self._focus = (0, 0)
        self._active = None
        # slot -> (identities, values, position): the inputs a frame last
        # painted the slot's layer from without recording it (painted_again).
        self._painted = {}
        # The resident estimate and eviction reasons, for the diagnostics
        # report (monolith_core.memory_budget, Phase 8).
        self.ledger = MemoryLedger(name, self._budget)

    def __len__(self):
        return len(self._entries)

    @property
    def nbytes(self):
        return self._bytes

    def get(self, slot, identities, values):
        """The recording stored for ``slot`` under exactly these inputs, or
        None."""
        entry = self._entries.get(slot)
        if entry is None:
            if _perf.ENABLED:
                _ledger.lookup(self._name, _ledger.MISS, key=slot)
            return None
        stored_ids, stored_values = entry[0], entry[1]
        if len(stored_ids) != len(identities):
            return self._stale(slot)
        for a, b in zip(stored_ids, identities):
            if a is not b:
                return self._stale(slot)
        if stored_values != values:
            return self._stale(slot)
        self._entries.move_to_end(slot)
        if _perf.ENABLED:
            _ledger.lookup(self._name, _ledger.HIT, key=slot,
                           nbytes=entry[4])
        return entry[2]

    def _stale(self, slot):
        """``get``'s answer for a slot recorded under other inputs: None,
        reported as a ``stale`` lookup while the counters are enabled."""
        if _perf.ENABLED:
            _ledger.lookup(self._name, "stale", key=slot)
        return None

    def painted_again(self, slot, identities, values, position):
        """Whether the frame that last painted ``slot``'s layer without
        recording it painted it from exactly these inputs (``identities``
        by ``is``, ``values`` by ``==``) -- the layer holds still, so it is
        worth recording now.  When not, these inputs are noted as the ones
        painted now, at ``position``, and False is returned."""
        note = self._painted.get(slot)
        if note is not None:
            stored_ids, stored_values = note[0], note[1]
            if (len(stored_ids) == len(identities)
                    and all(a is b for a, b in zip(stored_ids, identities))
                    and stored_values == values):
                return True
        self._painted[slot] = (tuple(identities), values, position)
        return False

    def put(self, slot, identities, values, recording, position):
        """Store ``recording`` for ``slot`` (replacing any older one) as the
        most recently used entry, then evict past the budget."""
        self._painted.pop(slot, None)
        self._remove(slot, None)
        nbytes = len(recording) * self._bytes_per_op
        self._entries[slot] = (tuple(identities), values, recording,
                               position, nbytes)
        self._bytes += nbytes
        self.ledger.charge(nbytes)
        if _perf.ENABLED:
            _ledger.build(self._name, nbytes=nbytes, key=slot)
        self._evict()

    def discard(self, slot):
        """Drop the entry for ``slot``, if any: its inputs no longer hold."""
        self._painted.pop(slot, None)
        self._remove(slot, EVICT_STALE)

    def _remove(self, slot, reason):
        """Drop the entry for ``slot``, if any, as an eviction for
        ``reason`` (None: replaced, not evicted)."""
        entry = self._entries.pop(slot, None)
        if entry is not None:
            self._bytes -= entry[4]
            if reason is None:
                self.ledger.release(entry[4])
            else:
                self.ledger.evicted(entry[4], reason)

    def retain(self, keep):
        """Drop every entry, and every painted note, for which
        ``keep(slot, identities)`` is false."""
        for slot in [s for s, e in self._entries.items() if not keep(s, e[0])]:
            self.discard(slot)
        for slot in [s for s, n in self._painted.items() if not keep(s, n[0])]:
            del self._painted[slot]

    def clear(self):
        self._entries.clear()
        self._painted.clear()
        self._bytes = 0
        self.ledger.reset(EVICT_CLEARED)

    def focus(self, lo, hi, active=None):
        """Record the range of positions last painted and the ``active``
        position (eviction never takes an entry inside the range or at the
        active position); the painted notes of layers outside the range
        go."""
        self._focus = (lo, hi)
        self._active = active
        painted = self._painted
        if painted:
            for slot in [s for s, n in painted.items()
                         if not lo <= n[2] <= hi]:
                del painted[slot]

    def _in_focus(self, position):
        lo, hi = self._focus
        return lo <= position <= hi or (self._active is not None
                                        and position == self._active)

    def _evict(self):
        """Evict the least recently used entries outside the focus range
        until within the budget.  An entry inside the focus range -- a layer
        on screen now -- is never evicted, so the budget bounds what is kept
        off screen."""
        excess = self._bytes - self._budget
        if excess <= 0:
            return
        # Choose the victims oldest first, stopping at the first sufficient
        # prefix, then drop them: no copy of every entry per eviction.
        victims = []
        for slot, entry in self._entries.items():
            if excess <= 0:
                break
            if not self._in_focus(entry[3]):
                victims.append(slot)
                excess -= entry[4]
        for slot in victims:
            self._remove(slot, EVICT_BUDGET)
