# -*- coding: utf-8 -*-
r"""monolith_core.citation_layout -- a citation's horizontal list
(citation_text.CitationList) measured and set: every character's face,
size, place and lift, every glue's natural width, stretch and shrink, as TeX
packs them, and the list the paragraph's line breaker reads.  Qt-free.
Pure: the fonts' metrics are handed in.

MEASURING.  :func:`measure_citation` walks the list in the citation glyph's
own face (family, weight, shape) and size, each face change of the list
applied (:func:`resolve_face`): a run of characters is set glyph by glyph at
its font's advances, the kern its font's TFM puts between two of its
characters added (never across runs: TeX's main loop does not join them);
a glue is its font's interword glue under the space factor it is set at
(tex_glue.interword_glue), a control space its normal glue; a kern its
amount; a raised box its characters at the script size, lifted as
``\textsuperscript`` lifts them; a box is its items, its glue at its natural
width (an ``\hbox`` is set to its natural width).  Everything is summed in
scaled points, as TeX sums it.

THE LINE BREAKER'S LIST.  A citation is part of its paragraph's horizontal
list, as TeX's macros leave it there: :attr:`CitationBox.items` is that list
-- each character outside a box a box of its own (its advance with the kern
to the character after it, and an italic correction after it, folded in, as
the paragraph's own characters are: :class:`ItemChar`), each box (``\hbox``,
``\mbox``, a superscript) one rigid box (:class:`ItemBox`), each glue, kern
and penalty itself (:class:`ItemGlue`, :class:`ItemKern`,
:class:`ItemPenalty`) -- so the paragraph breaks a line inside a citation
where TeX breaks it (a glue after a box, a penalty), hyphenates its words
as TeX hyphenates them, and sets its glue with its line's.
:attr:`CitationBox.char_items` places each character on its item: the item
and the character's offset in it.

SETTING UNBROKEN.  A citation a paragraph does not break and whose line the
line breaker did not set (a line set otherwise than justified) is one box at
a width its line gives it: :meth:`CitationBox.offsets` places its characters
in it, the difference from its natural width shared among its glue outside
its boxes by their stretch (wider) or shrink (narrower).
"""

from collections import namedtuple

from .citation_text import (Box, Chars, Glue, ItalicCorrection, Kern,
                            Penalty, Raised)
from .tex_glue import interword_glue
from . import lig_kern as _lig_kern

SP = 65536

# A character of a set citation: the character, the face it is drawn in
# (``(family, bold, shape)``: a glyph's own fields), its size (points), its
# x from the citation's left edge at its natural width (scaled points), how
# far it is lifted above the baseline (points), and what it paints where
# that is not the character itself (``paint``: a ligature TeX's main loop
# makes -- its text on its first character, ``""`` on the others --; None).
CitationChar = namedtuple("CitationChar",
                          ("char", "face", "size_pt", "x_sp", "lift_pt",
                           "paint"),
                          defaults=(None,))
# A glue of a set citation: its natural width, stretch and shrink (scaled
# points), how many of the citation's characters stand before it, and
# whether it is inside a box (``rigid``: set at its natural width).
CitationGlue = namedtuple("CitationGlue",
                          ("natural_sp", "stretch_sp", "shrink_sp",
                           "chars_before", "rigid"),
                          defaults=(False,))

# The line breaker's list (see THE LINE BREAKER'S LIST), in scaled points.
# A character outside a box: its index among the citation's characters,
# the character, its advance (the kern to the next character and the italic
# correction after it folded in), that kern, the italic correction (None for
# none),
# its font (``(family, bold, shape, size_pt)``, the key the paragraph's own
# characters have), its font's hyphen width (None: the paragraph's),
# whether its font hyphenates, and whether TeX's main loop goes on from it
# to the next character (``join``: one font's run, translated in one).
ItemChar = namedtuple("ItemChar", ("index", "char", "advance_sp",
                                   "kern_sp", "italic_sp", "font",
                                   "hyphen_sp", "hyphenate", "join"),
                      defaults=(False,))
# A box: its width and the citation's characters inside it, ``first`` ..
# ``end`` (end exclusive).
ItemBox = namedtuple("ItemBox", ("width_sp", "first", "end"))
ItemGlue = namedtuple("ItemGlue", ("natural_sp", "stretch_sp", "shrink_sp"))
ItemKern = namedtuple("ItemKern", ("width_sp",))
ItemPenalty = namedtuple("ItemPenalty", ("value",))

# The families a face change names (import_delta's span families).
FAMILIES = {"serif": None, "sans": "Latin Modern Sans",
            "mono": "Latin Modern Mono"}
_SLANTED = ("italic", "slanted", "smallcaps_slanted")


def resolve_face(base, face, default_family=None):
    """The ``(family, bold, shape)`` a citation's run of ``face``
    (citation_text.Face) is set in, the citation glyph's own being
    ``base``: each change applied in order -- ``\\em`` upright in a slanted
    face, italic in any other (LaTeX's test of \\fontdimen1); ``\\normalfont``
    the document's family (``default_family``), medium, upright."""
    family, bold, shape = base
    for change in face.changes:
        kind = change[0]
        if kind == "em":
            shape = None if shape in _SLANTED else "italic"
        elif kind == "shape":
            shape = change[1]
        elif kind == "series":
            bold = bool(change[1])
        elif kind == "family":
            family = FAMILIES.get(change[1], family)
        elif kind == "normal":
            family, bold, shape = default_family, False, None
    return family, bold, shape


class CitationBox:
    """A citation measured (see the module docstring): ``width_sp`` (its
    natural width), ``chars`` (:data:`CitationChar`), ``glues``
    (:data:`CitationGlue`, every glue of its list, a box's among them),
    ``items`` (the line breaker's list), ``char_items`` (for each character,
    ``(item index, offset_sp)``: the item it is set on and where in it) and
    ``breakable`` (whether TeX could break a line inside it)."""

    __slots__ = ("width_sp", "chars", "glues", "items", "char_items",
                 "breakable")

    def __init__(self, width_sp, chars, glues, items, char_items, breakable):
        self.width_sp = width_sp
        self.chars = tuple(chars)
        self.glues = tuple(glues)
        self.items = tuple(items)
        self.char_items = tuple(char_items)
        self.breakable = breakable

    @property
    def width_pt(self):
        return self.width_sp / float(SP)

    def char_advance_sp(self, index):
        """How far character ``index`` reaches before what follows it on
        its item: a character outside a box its advance (the kern and the
        italic correction after it included); one in a box up to the next
        character of the box, or to the box's end."""
        item_index, offset = self.char_items[index]
        item = self.items[item_index]
        if isinstance(item, ItemChar):
            return item.advance_sp
        if index + 1 < item.end:
            return self.char_items[index + 1][1] - offset
        return item.width_sp - offset

    def glue_widths(self, set_width_sp):
        """Each glue's width once the citation is set ``set_width_sp`` wide:
        the difference from its natural width shared among its glues outside
        its boxes by their stretch (wider) or shrink (narrower), as TeX's
        glue set shares it -- the cumulative share rounded (hlist_out), so
        the glues fill the width to the scaled point; a glue inside a box
        keeps its natural width."""
        extra = int(set_width_sp) - self.width_sp
        free = [g for g in self.glues if not g.rigid]
        if not free or extra == 0:
            return [g.natural_sp for g in self.glues]
        if extra > 0:
            total = sum(g.stretch_sp for g in free)
        else:
            total = sum(g.shrink_sp for g in free)
            # A glue never shrinks below its natural width less its shrink.
            extra = max(extra, -total)
        if total <= 0:
            return [g.natural_sp for g in self.glues]
        out = []
        done = 0
        acc = 0
        for glue in self.glues:
            if glue.rigid:
                out.append(glue.natural_sp)
                continue
            acc += glue.stretch_sp if extra > 0 else glue.shrink_sp
            share = int(round(extra * acc / float(total))) - done
            done += share
            out.append(glue.natural_sp + share)
        return out

    def offsets(self, set_width_sp=None):
        """The x (scaled points, from the citation's left edge) of each of
        its characters when it is set ``set_width_sp`` wide (its natural
        width when None)."""
        if set_width_sp is None or not self.glues:
            return [c.x_sp for c in self.chars]
        widths = self.glue_widths(set_width_sp)
        shift = 0
        index = 0
        glues = self.glues
        out = []
        for k, char in enumerate(self.chars):
            while index < len(glues) and glues[index].chars_before <= k:
                shift += widths[index] - glues[index].natural_sp
                index += 1
            out.append(char.x_sp + shift)
        return out


# Monolith's points (big points) in a TeX point: an absolute TeX length (a
# \kern1pt, \scriptspace) on the canvas, which sets pdflatex's 72.27 points
# to its inch as 72.
CANVAS_POINTS_PER_TEX_POINT = 72.0 / 72.27


def measure_citation(clist, base_face, size_pt, metrics, glue, script,
                     quad, italic, default_family=None,
                     tex_point=CANVAS_POINTS_PER_TEX_POINT, hyphen=None,
                     lig_kern=None):
    """The :class:`CitationBox` of ``clist`` (citation_text.CitationList)
    set in the face ``base_face`` (``(family, bold, shape)``) at
    ``size_pt``.  ``metrics(face)`` is the font metrics of a face -- an
    object whose ``measure_pt(char, size_pt, bold)`` and ``kern_pt(a, b,
    size_pt, bold)`` give its advances and kerns in points; ``glue(face,
    size_pt)`` its interword glue (``justify.FontGlue``, scaled points) or
    None; ``quad(face, size_pt)`` its quad (scaled points) or None;
    ``italic(face, size_pt, char)`` a character's italic correction
    (points) or None; ``script(face, size_pt, char)`` the ``(size_pt,
    lift_pt)`` a superscript's character is set at; ``hyphen(face,
    size_pt)`` -- the face's hyphen width (scaled points, None: the
    paragraph's) and whether it hyphenates -- or None (every face the
    paragraph's hyphen, hyphenating); ``lig_kern(face, size_pt)`` -- the
    face as TeX's main loop reads it (lig_kern.LigKernFont), or None: a run
    of characters of a face that has one is set as its translation, its
    ligatures and kerns as pdflatex sets the citation's text (every
    ligature: the text is the style's, not one the export writes), or None
    (each character its advance, the kern to the next).
    ``default_family`` is the document's family (\\normalfont's);
    ``tex_point`` the size of a TeX point in the sizes' unit (an absolute
    TeX length's)."""
    chars = []
    glues = []
    # The breaker's items, each a list while it may still grow (a kern or
    # an italic correction after its character), and each character's
    # place on them.
    items = []
    char_items = []
    state = {"x": 0, "depth": 0, "box_x": 0, "box_first": 0}
    # Where each box item begins (its index -> x, scaled points).
    box_starts = {}
    # The kinds of the items set, last last, as TeX's list holds them for
    # \lastskip / \lastpenalty / \/ : ("char", character index), "glue",
    # "penalty", or "other" (a kern, a box).
    trail = []
    hyphens = {}

    def hyphen_of(face, size):
        key = (face, size)
        hit = hyphens.get(key)
        if hit is None:
            hit = hyphen(face, size) if hyphen is not None else (None, True)
            hyphens[key] = hit
        return hit

    def top():
        return state["depth"] == 0

    def translated(text, face, size):
        """Each character of ``text`` (one face's run) as TeX's main loop
        translates it -- ``(width_sp, kern_sp after it, paint, join)`` --
        or None for a character the face's program does not set
        (lig_kern.shape_run, each stretch of the run translated whole)."""
        font = lig_kern(face, size) if lig_kern is not None else None
        if font is None:
            return [None] * len(text)
        return [None if unit is None
                else (unit.advance_sp - unit.kern_sp, unit.kern_sp,
                      unit.paint, unit.join)
                for unit in _lig_kern.shape_run(font, text, breaks=False)]

    def set_run(text, face, size, lift):
        m = metrics(face)
        family, bold, shape = face
        shaped = translated(text, face, size)
        previous = None
        for at, ch in enumerate(text):
            if previous is not None:
                before = shaped[at - 1]
                if before is not None and shaped[at] is not None:
                    # The translation's kern after the character before
                    # (0 inside a ligature, or between two units no kern
                    # joins).
                    amount = before[1]
                else:
                    try:
                        kern = float(m.kern_pt(previous, ch, size, bold))
                    except Exception:
                        kern = 0.0
                    amount = int(round(kern * SP)) if kern else 0
                if amount:
                    state["x"] += amount
                    if top():
                        # The kern is the character before's, folded into
                        # its advance (a break between the two takes it out).
                        item = items[-1]
                        item[3] += amount
                        item[4] += amount
            index = len(chars)
            own = shaped[at]
            chars.append(CitationChar(ch, face, size, state["x"], lift,
                                      own[2] if own is not None else None))
            if own is not None:
                width_sp = own[0]
            else:
                try:
                    width = float(m.measure_pt(ch, size, bold))
                except Exception:
                    width = 0.5 * size
                width_sp = int(round(width * SP))
            if top():
                hyphen_sp, hyphenate = hyphen_of(face, size)
                items.append(["char", index, ch, width_sp, 0, None,
                              (family, bold, shape, size), hyphen_sp,
                              hyphenate,
                              bool(own is not None and own[3])])
                char_items.append([len(items) - 1])
            else:
                char_items.append([None])
            state["x"] += width_sp
            trail.append(("char", index))
            previous = ch

    def italic_correction():
        """LaTeX's \\sw@slant: TeX's \\/ after the last character -- before
        the glue and the penalty that may follow it (\\unskip,
        \\unpenalty, \\/, and they put back) -- adding nothing when the
        item before them is no character."""
        k = len(trail) - 1
        if k >= 0 and trail[k][0] == "glue":
            k -= 1
        if k >= 0 and trail[k][0] == "penalty":
            k -= 1
        if k < 0 or trail[k][0] != "char":
            return
        last = chars[trail[k][1]]
        correction = italic(last.face, last.size_pt, last.char)
        amount = int(round(float(correction or 0.0) * SP))
        trail.insert(k + 1, ("other", None))
        if not amount:
            return
        # The correction stands right after the character (no character
        # follows it yet: only the glue and the penalty it is put before).
        state["x"] += amount
        item_index = char_items[trail[k][1]][0]
        if item_index is not None:
            item = items[item_index]
            item[3] += amount
            item[5] = (item[5] or 0) + amount

    def walk(sequence, size, lift, script_mode):
        for item in sequence:
            if isinstance(item, Chars):
                face = resolve_face(base_face, item.face, default_family)
                if script_mode:
                    s, l = script(face, size_pt, item.text[:1] or "0")
                    set_run(item.text, face, s, l)
                else:
                    set_run(item.text, face, size, lift)
            elif isinstance(item, Glue):
                face = resolve_face(base_face, item.face, default_family)
                # A superscript's glue is its script font's.
                at = (script(face, size_pt, "0")[0] if script_mode
                      else size)
                fg = glue(face, at)
                if fg is None:
                    continue
                if item.sf is None:
                    natural, stretch, shrink = fg.space, fg.stretch, \
                        fg.shrink
                else:
                    g = interword_glue(fg.space, fg.stretch, fg.shrink,
                                       fg.extra, item.sf)
                    natural, stretch, shrink = (g.natural_sp, g.stretch_sp,
                                                g.shrink_sp)
                glues.append(CitationGlue(natural, stretch, shrink,
                                          len(chars), not top()))
                if top():
                    items.append(["glue", natural, stretch, shrink])
                state["x"] += natural
                trail.append(("glue", None))
            elif isinstance(item, Kern):
                if item.em:
                    face = resolve_face(base_face, item.face,
                                        default_family)
                    at = (script(face, size_pt, "0")[0] if script_mode
                          else size)
                    em_sp = quad(face, at)
                    if em_sp is None:
                        em_sp = int(round(size * SP))
                    amount_sp = int(round(item.amount * em_sp))
                else:
                    amount_sp = int(round(item.amount * tex_point * SP))
                if top():
                    items.append(["kern", amount_sp])
                state["x"] += amount_sp
                trail.append(("other", None))
            elif isinstance(item, Penalty):
                if top():
                    items.append(["penalty", item.value])
                trail.append(("penalty", None))
            elif isinstance(item, ItalicCorrection):
                # \maybe@ic: nothing in a slanted font.
                face = resolve_face(base_face, item.face, default_family)
                if face[2] not in _SLANTED:
                    italic_correction()
            elif isinstance(item, (Raised, Box)):
                outer = top()
                if outer:
                    state["box_x"] = state["x"]
                    state["box_first"] = len(chars)
                state["depth"] += 1
                walk(item.items, size, lift,
                     True if isinstance(item, Raised) else script_mode)
                state["depth"] -= 1
                if outer:
                    items.append(["box", state["x"] - state["box_x"],
                                  state["box_first"], len(chars)])
                    box_starts[len(items) - 1] = state["box_x"]
                    for index in range(state["box_first"], len(chars)):
                        char_items[index][0] = len(items) - 1
                trail.append(("other", None))

    walk(clist.items, size_pt, 0.0, False)
    out = []
    for item in items:
        kind = item[0]
        if kind == "char":
            out.append(ItemChar(*item[1:]))
        elif kind == "box":
            out.append(ItemBox(*item[1:]))
        elif kind == "glue":
            out.append(ItemGlue(*item[1:]))
        elif kind == "kern":
            out.append(ItemKern(*item[1:]))
        else:
            out.append(ItemPenalty(*item[1:]))
    # A character outside a box is its item's start; one inside a box sits
    # its offset from the box's own start.
    places = []
    for index, (item_index,) in enumerate(char_items):
        offset = (chars[index].x_sp - box_starts[item_index]
                  if item_index in box_starts else 0)
        places.append((item_index, offset))
    return CitationBox(state["x"], chars, glues, out, places,
                       clist.breakable)


__all__ = ("CitationBox", "CitationChar", "CitationGlue", "FAMILIES",
           "ItemBox", "ItemChar", "ItemGlue", "ItemKern", "ItemPenalty",
           "measure_citation", "resolve_face")
