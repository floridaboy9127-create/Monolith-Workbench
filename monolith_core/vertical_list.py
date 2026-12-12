# -*- coding: utf-8 -*-
r"""monolith_core.vertical_list -- the vertical material TeX sets between
two paragraphs, as one immutable value the document carries.

TeX builds a page as a vertical list: the line boxes of its paragraphs and,
between two of them, glue (``\vskip``, ``\parskip``, a heading's space, a
list's ``\topsep``), penalties (a heading's ``\@secpenalty``, the
``\nobreak`` after it, a list's ``\@itempenalty``), rules, boxes and
whatsits, and the interline glue it puts above every box (tex.web
sec.679, append_to_vlist).  A source that states that material -- an
imported LaTeX document, whose class macros make it -- hands it to the
document as :class:`VerticalMaterial`, and the flow (layout.FlowEngine)
places the paragraphs by it and weighs a page's breaks by it, as TeX's page
builder does (page_builder).

The items, every length in scaled points (TeX's integer arithmetic):

``Glue(width, stretch, stretch_order, shrink, shrink_order)``
    a ``\vskip``; ``*_order`` is the stretch's or shrink's infinity
    (``NORMAL``, ``FIL``, ``FILL``, ``FILLL``: tex.web sec.150).  Glue is a
    legal breakpoint where the item before it is not discardable
    (sec.973: a box, a rule, a whatsit), and is discarded at a page's top.
``Penalty(value)``
    a ``\penalty``: a breakpoint of that cost (sec.974), none at
    ``INF_PENALTY`` or more, a forced one at ``EJECT_PENALTY`` or less;
    discarded at a page's top.
``Kern(width)``
    a ``\kern``: a breakpoint where glue follows it (sec.973); discarded at
    a page's top.
``Rule(height, depth, keeps_prev_depth)``
    an ``\hrule`` of no width that shows nothing (LaTeX's ``\vspace*``
    sets one of no height to keep its space at a page's top): no
    interline glue above it; TeX sets ``\prevdepth`` to ``IGNORE_DEPTH``
    after it (sec.1056), which ``keeps_prev_depth`` says the source undid
    (``\vspace*`` restores the depth before it).  Not discardable: at a
    page's top it is set, ``\topskip`` above it, and keeps what follows.
``Box(height, depth, baselineskip)``
    an empty box (LaTeX's ``\null``; the line of a paragraph a display
    begins, holding nothing but its indent): set as a line is, the
    interline glue of ``baselineskip`` above it (None: the next line's,
    whose paragraph it opens), ``\topskip`` above it at a page's top.
``Whatsit()``
    a ``\write`` (a heading's table-of-contents line, a ``\label``): it
    sets nothing, but is not discardable -- glue after it is a breakpoint
    -- and ends ``\lastskip``.
``DepthGlue(sign, positive_only)``
    glue of ``sign`` times the depth of the last box set (``\prevdepth``),
    \maxdepth at most, none after a rule -- as LaTeX's ``\addpenalty``
    backs up over it; ``positive_only``: none for a depth not above zero,
    as ``\newpage`` backs it off.
``PrevDepth(depth)``
    sets ``\prevdepth``: a depth, or ``IGNORE_DEPTH`` (``\nointerlineskip``:
    no interline glue above the next box).
``DisplaySkip(normal, short, pre_size, above)``
    the glue above a display (``above``) or below it -- ``normal``
    ``\abovedisplayskip`` (``\belowdisplayskip``), ``short`` the short
    skip, each a Glue -- of which TeX sets one by the display's clearance
    from the line before it (sec.1199): the normal skips where the
    display's left edge stands no further into its line than
    ``\predisplaysize``, the width of that line's text and two quads
    (sec.1146).  Above, ``pre_size`` is that width, measured from the line's
    start, when the source decides it (the line holds only what its macros
    set -- a paragraph's indent box -- or there is none: ``-MAX_DIMEN``);
    None when the flow, which sets the line, does.  Below, the skip the
    choice above the display took (``pre_size`` None).

A :class:`VerticalMaterial` is ``items`` in order and the overrides of a
paragraph that the source's macros set: its ``\clubpenalty``
and its ``\interlinepenalty`` (None: the document's), and the ``strut``
its lines are set with -- ``(height, depth)``, the least box each of its
lines is (a tabular's rows' \@arstrut; None for none) -- and the
``baselineskip`` its lines are set at (the \baselineskip in force where
TeX broke it into lines, its \par; None: each line's own text's).

``Glyph.vertical`` holds one: on a hard break its items are the whole list
between the paragraph the break ends and the one it begins -- the
``\parskip`` the source puts there among them, so the document's own is not
added -- and on a page break the list around the break, the break itself
its ``EJECT_PENALTY`` item; on any other glyph its items are ``\vadjust``
material, set below the line that holds the glyph.  The overrides of a
paragraph (:func:`paragraph_settings`) are held by the paragraph itself --
by its first glyph that is plain text (model_atoms.holds_paragraph_settings)
-- so a paragraph keeps them wherever its text stands: after the hard break
that opens it, at the document's start, or continued from the page before.

CONSTITUTIONAL ROLE
-------------------
- DECOUPLING: pure ``monolith_core``, Qt-free, no I/O; it knows TeX's
  vertical list, not LaTeX's macros (latex_vertical makes the material of a
  LaTeX source) nor how a page is flowed (layout).
- NO DUPLICATE LOGIC: the one home of the vertical items, their JSON form
  and the rules a list of them is read by (:func:`is_breakpoint`,
  :func:`discardable`).
- NO PROTECTED SURFACE: defines none of the nine protected classes.
"""

from collections import namedtuple

from .page_builder import EJECT_PENALTY, INF_PENALTY

# The orders of a glue's stretch and shrink (tex.web sec.150).
NORMAL, FIL, FILL, FILLL = 0, 1, 2, 3
_ORDERS = (NORMAL, FIL, FILL, FILLL)

# TeX's |ignore_depth| (sec.212): -1000pt, the \prevdepth after a rule.
IGNORE_DEPTH = -65536000

# |max_dimen| (sec.421): the largest length TeX holds.
MAX_DIMEN = 0o7777777777

Glue = namedtuple("Glue", ("width", "stretch", "stretch_order", "shrink",
                           "shrink_order"))
Penalty = namedtuple("Penalty", ("value",))
Kern = namedtuple("Kern", ("width",))
Rule = namedtuple("Rule", ("height", "depth", "keeps_prev_depth"))
Box = namedtuple("Box", ("height", "depth", "baselineskip"))
Whatsit = namedtuple("Whatsit", ())
DepthGlue = namedtuple("DepthGlue", ("sign", "positive_only"))
PrevDepth = namedtuple("PrevDepth", ("depth",))
DisplaySkip = namedtuple("DisplaySkip", ("normal", "short", "pre_size",
                                         "above"))

ZERO_GLUE = Glue(0, 0, NORMAL, 0, NORMAL)

_KINDS = {Glue: "glue", Penalty: "penalty", Kern: "kern", Rule: "rule",
          Box: "box", Whatsit: "whatsit", DepthGlue: "depth",
          PrevDepth: "prevdepth", DisplaySkip: "display"}
_TYPES = {name: kind for kind, name in _KINDS.items()}


def glue(width=0, stretch=0, shrink=0, stretch_order=NORMAL,
         shrink_order=NORMAL):
    """A Glue item, its parts given by name."""
    return Glue(int(width), int(stretch), int(stretch_order), int(shrink),
                int(shrink_order))


def add_glue(register, value):
    """TeX's ``\\advance<register> by <value>`` on glue (tex.web sec.1239):
    the widths summed; a stretch (shrink) of the same order summed, else
    the higher order's kept where it is not zero, a zero one's order
    reset to normal first."""
    width = value.width + register.width
    stretch, stretch_order = value.stretch, value.stretch_order
    if stretch == 0:
        stretch_order = NORMAL
    if stretch_order == register.stretch_order:
        stretch += register.stretch
    elif stretch_order < register.stretch_order and register.stretch != 0:
        stretch, stretch_order = register.stretch, register.stretch_order
    shrink, shrink_order = value.shrink, value.shrink_order
    if shrink == 0:
        shrink_order = NORMAL
    if shrink_order == register.shrink_order:
        shrink += register.shrink
    elif shrink_order < register.shrink_order and register.shrink != 0:
        shrink, shrink_order = register.shrink, register.shrink_order
    return Glue(width, stretch, stretch_order, shrink, shrink_order)


def negate_glue(value):
    """The glue TeX scans for ``-<glue>`` (sec.461): every part negated,
    the orders kept."""
    return Glue(-value.width, -value.stretch, value.stretch_order,
                -value.shrink, value.shrink_order)


def _require_int(value, name, minimum=None, maximum=None):
    if type(value) is not int:
        raise ValueError("%s must be an integer, got %r" % (name, value))
    if minimum is not None and value < minimum:
        raise ValueError("%s must be >= %d, got %d" % (name, minimum, value))
    if maximum is not None and value > maximum:
        raise ValueError("%s must be <= %d, got %d" % (name, maximum, value))
    return value


def _dimen(value, name):
    """A length TeX holds: |value| <= max_dimen scaled points."""
    return _require_int(value, name, -MAX_DIMEN, MAX_DIMEN)


def _valid_glue(item, name):
    if not isinstance(item, Glue):
        raise ValueError("%s must be a Glue, got %r" % (name, item))
    _dimen(item.width, name + ".width")
    _dimen(item.stretch, name + ".stretch")
    _dimen(item.shrink, name + ".shrink")
    if item.stretch_order not in _ORDERS or item.shrink_order not in _ORDERS:
        raise ValueError("%s has an order outside 0..3: %r" % (name, item))
    return item


def _valid_item(item, name):
    """``item``, checked: one of the item types with values TeX holds."""
    kind = type(item)
    if kind is Glue:
        return _valid_glue(item, name)
    if kind is Penalty:
        _require_int(item.value, name + ".value")
        return item
    if kind is Kern:
        _dimen(item.width, name + ".width")
        return item
    if kind is Rule:
        _dimen(item.height, name + ".height")
        _dimen(item.depth, name + ".depth")
        if type(item.keeps_prev_depth) is not bool:
            raise ValueError("%s.keeps_prev_depth must be a bool" % name)
        return item
    if kind is Box:
        _dimen(item.height, name + ".height")
        _dimen(item.depth, name + ".depth")
        if item.baselineskip is not None:
            _dimen(item.baselineskip, name + ".baselineskip")
        return item
    if kind is Whatsit:
        return item
    if kind is DepthGlue:
        if item.sign not in (1, -1) or type(item.sign) is not int:
            raise ValueError("%s.sign must be 1 or -1, got %r"
                             % (name, item.sign))
        if type(item.positive_only) is not bool:
            raise ValueError("%s.positive_only must be a bool" % name)
        return item
    if kind is PrevDepth:
        _dimen(item.depth, name + ".depth")
        return item
    if kind is DisplaySkip:
        _valid_glue(item.normal, name + ".normal")
        _valid_glue(item.short, name + ".short")
        if item.pre_size is not None:
            _dimen(item.pre_size, name + ".pre_size")
        if type(item.above) is not bool:
            raise ValueError("%s.above must be a bool" % name)
        if not item.above and item.pre_size is not None:
            raise ValueError("%s: a skip below a display has no pre_size"
                             % name)
        return item
    raise ValueError("%s is not a vertical item: %r" % (name, item))


def _valid_strut(value, name):
    """``value`` as a strut: ``(height, depth)``, each a length TeX holds
    and not below zero, as a tuple."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("%s must be (height, depth), got %r" % (name, value))
    height = _require_int(value[0], name + ".height", 0, MAX_DIMEN)
    depth = _require_int(value[1], name + ".depth", 0, MAX_DIMEN)
    return (height, depth)


class VerticalMaterial(namedtuple("VerticalMaterial",
                                  ("items", "club_penalty",
                                   "interline_penalty", "strut",
                                   "baselineskip"))):
    """The vertical list between two paragraphs (or below a line): its
    ``items`` in order, and the ``\\clubpenalty`` and
    ``\\interlinepenalty`` a paragraph is broken with (None: the
    document's), the ``strut`` its lines are set with
    (``(height, depth)``: each line's box at least that tall and that deep;
    None for none) and the ``baselineskip`` they are set at (scaled points;
    None: each line's own text's).  Immutable and hashable; every value
    checked at construction (ValueError)."""

    __slots__ = ()

    def __new__(cls, items=(), club_penalty=None, interline_penalty=None,
                strut=None, baselineskip=None):
        items = tuple(items)
        for index, item in enumerate(items):
            _valid_item(item, "items[%d]" % index)
        if club_penalty is not None:
            _require_int(club_penalty, "club_penalty")
        if interline_penalty is not None:
            _require_int(interline_penalty, "interline_penalty")
        if strut is not None:
            strut = _valid_strut(strut, "strut")
        if baselineskip is not None:
            _dimen(baselineskip, "baselineskip")
        return super().__new__(cls, items, club_penalty, interline_penalty,
                               strut, baselineskip)

    def to_json(self):
        """The JSON form :func:`material_from_json` reads back."""
        out = {"items": [item_to_json(item) for item in self.items]}
        if self.club_penalty is not None:
            out["club_penalty"] = self.club_penalty
        if self.interline_penalty is not None:
            out["interline_penalty"] = self.interline_penalty
        if self.strut is not None:
            out["strut"] = list(self.strut)
        if self.baselineskip is not None:
            out["baselineskip"] = self.baselineskip
        return out


def joined_material(materials):
    """The VerticalMaterial of ``materials`` one after the other: their
    items in order; the \\clubpenalty, \\interlinepenalty, strut and
    \\baselineskip the last that sets one sets."""
    items = []
    club = interline = strut = baselineskip = None
    for material in materials:
        items.extend(material.items)
        if material.club_penalty is not None:
            club = material.club_penalty
        if material.interline_penalty is not None:
            interline = material.interline_penalty
        if material.strut is not None:
            strut = material.strut
        if material.baselineskip is not None:
            baselineskip = material.baselineskip
    return VerticalMaterial(tuple(items), club, interline, strut,
                            baselineskip)


def item_to_json(item):
    """One item as JSON: ``[kind, value...]``."""
    kind = _KINDS[type(item)]
    if type(item) is DisplaySkip:
        return [kind, list(item.normal), list(item.short), item.pre_size,
                item.above]
    return [kind] + list(item)


def item_from_json(data, name="item"):
    """The item :func:`item_to_json` wrote; ValueError for anything
    else."""
    if not isinstance(data, (list, tuple)) or not data \
            or data[0] not in _TYPES:
        raise ValueError("%s is not a vertical item: %r" % (name, data))
    kind = _TYPES[data[0]]
    values = list(data[1:])
    if len(values) != len(kind._fields):
        raise ValueError("%s has %d values, a %s has %d"
                         % (name, len(values), data[0], len(kind._fields)))
    if kind is DisplaySkip:
        parts = []
        for part, label in zip(values[:2], ("normal", "short")):
            if not isinstance(part, (list, tuple)) or len(part) != 5:
                raise ValueError("%s.%s is not a glue" % (name, label))
            parts.append(Glue(*part))
        values = parts + values[2:]
    return _valid_item(kind(*values), name)


def as_item(value, name="item"):
    """``value`` as an item: an item (checked) or its JSON form
    (:func:`item_from_json`); ValueError for anything else."""
    if type(value) in _KINDS:
        return _valid_item(value, name)
    return item_from_json(value, name)


def material_from_json(data):
    """The VerticalMaterial :meth:`VerticalMaterial.to_json` wrote;
    ValueError for anything else."""
    if not isinstance(data, dict):
        raise ValueError("vertical material must be an object, got %r"
                         % (data,))
    unknown = set(data) - {"items", "club_penalty", "interline_penalty",
                           "strut", "baselineskip"}
    if unknown:
        raise ValueError("vertical material has unknown keys %s"
                         % sorted(unknown))
    items = data.get("items", [])
    if not isinstance(items, (list, tuple)):
        raise ValueError("vertical material items must be a list")
    return VerticalMaterial(
        tuple(item_from_json(item, "items[%d]" % index)
              for index, item in enumerate(items)),
        data.get("club_penalty"), data.get("interline_penalty"),
        data.get("strut"), data.get("baselineskip"))


def paragraph_settings(material):
    """The overrides ``material`` sets for the paragraph that holds it -- its
    \\clubpenalty, \\interlinepenalty, strut and \\baselineskip -- as a
    VerticalMaterial of no items; None when it sets none (or is None)."""
    if material is None or (material.club_penalty is None
                            and material.interline_penalty is None
                            and material.strut is None
                            and material.baselineskip is None):
        return None
    return VerticalMaterial((), material.club_penalty,
                            material.interline_penalty, material.strut,
                            material.baselineskip)


def valid_material(value):
    """``value`` when it is a VerticalMaterial, else None -- the clamp a
    glyph applies to what it is given."""
    return value if isinstance(value, VerticalMaterial) else None


def discardable(item):
    """Whether TeX discards ``item`` at a page's top and counts it as
    discardable before glue (sec.148: glue, kern, penalty); every item that
    sets or sizes nothing on its own is read with them -- a ``DepthGlue``
    and a ``DisplaySkip`` are glue, a ``PrevDepth`` no node."""
    return type(item) in (Glue, Penalty, Kern, DepthGlue, DisplaySkip,
                          PrevDepth)


def is_breakpoint(items, index, after_box):
    """Whether ``items[index]`` is a legal page breakpoint (sec.973): a
    penalty below ``INF_PENALTY``; glue whose preceding node is not
    discardable -- the item before it, or, for the first item, the box the
    list follows when ``after_box``; a kern followed by glue.  A
    ``PrevDepth`` is no node: the node before it is looked through."""
    item = items[index]
    kind = type(item)
    if kind is Penalty:
        return item.value < INF_PENALTY
    if kind in (Glue, DepthGlue, DisplaySkip):
        k = index - 1
        while k >= 0 and type(items[k]) is PrevDepth:
            k -= 1
        if k < 0:
            return bool(after_box)
        return not discardable(items[k])
    if kind is Kern:
        k = index + 1
        while k < len(items) and type(items[k]) is PrevDepth:
            k += 1
        return k < len(items) and type(items[k]) in (Glue, DepthGlue,
                                                     DisplaySkip)
    return False


def after_break(material):
    """The part of a page break's ``material`` set at the top of the page
    after it: its items after its forced break (``forced_at``) -- all of
    them when it holds none -- as VerticalMaterial; None when nothing
    remains."""
    if material is None:
        return None
    index = forced_at(material)
    items = material.items if index is None else material.items[index + 1:]
    if not items:
        return None
    return VerticalMaterial(items)


def before_break(material):
    """The part of a page break's ``material`` set on its own page, below
    its text: its items before its forced break -- none when it holds no
    forced break (Monolith's own page break: ``\\newpage``'s ``\\vfil``,
    which the flow sets itself) -- as a tuple."""
    index = forced_at(material)
    if index is None:
        return ()
    return material.items[:index]


def natural_extent(items):
    """The natural vertical extent of ``items`` in scaled points, read
    without the list they stand in: each glue's, kern's and normal display
    skip's width, each rule's and box's height and depth.  No interline glue
    and no ``DepthGlue`` (both read the boxes around the items, which a list
    alone does not hold): an estimate for a pass that places lines before
    the vertical list is built (layout's greedy placement), never a page's
    measure."""
    total = 0
    for item in items:
        kind = type(item)
        if kind in (Glue, Kern):
            total += item.width
        elif kind is DisplaySkip:
            total += item.normal.width
        elif kind in (Rule, Box):
            total += item.height + item.depth
    return total


def kept_at_top(items):
    """The items of ``items`` a page's top keeps when they open it: those
    from its first rule or box on -- TeX's page builder discards glue, kerns
    and penalties while no box or rule is on the page (sec.1000), and a
    whatsit, set there, sizes nothing -- as a tuple (empty for none)."""
    for index, item in enumerate(items):
        if type(item) in (Rule, Box):
            return tuple(items[index:])
    return ()


def keeps_prev_depth_at_top(material):
    """Whether the first of ``material``'s items that places a node or sets
    \\prevdepth -- a rule, a box, a ``PrevDepth`` -- is a rule that keeps
    \\prevdepth (``\\vspace*``'s): the box after it, at a page's top, is
    then set by the interline glue the \\prevdepth before the page break
    gives it.  False for no material and for none such."""
    if material is None:
        return False
    for item in material.items:
        kind = type(item)
        if kind is Rule:
            return bool(item.keeps_prev_depth)
        if kind is Box or kind is PrevDepth:
            return False
    return False


def forced_at(material):
    """The index of ``material``'s forced break (a penalty at
    ``EJECT_PENALTY`` or less), or None for none."""
    if material is None:
        return None
    for index, item in enumerate(material.items):
        if type(item) is Penalty and item.value <= EJECT_PENALTY:
            return index
    return None


__all__ = ("NORMAL", "FIL", "FILL", "FILLL", "IGNORE_DEPTH", "MAX_DIMEN",
           "Glue", "Penalty", "Kern", "Rule", "Box", "Whatsit", "DepthGlue",
           "PrevDepth", "DisplaySkip", "ZERO_GLUE", "glue", "add_glue",
           "keeps_prev_depth_at_top",
           "negate_glue",
           "VerticalMaterial", "joined_material", "item_to_json",
           "item_from_json", "as_item",
           "material_from_json", "paragraph_settings", "valid_material",
           "discardable",
           "is_breakpoint", "natural_extent", "kept_at_top", "forced_at",
           "after_break", "before_break")
