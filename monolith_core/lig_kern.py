# -*- coding: utf-8 -*-
r"""monolith_core.lig_kern -- TeX's ligature/kern machinery over one font.

Two procedures of tex.web, transcribed instruction by instruction, over a
font's lig/kern program (``LigKernProgram``, read from its TFM by
``tfm_widths.read_tfm_bytes``):

- THE MAIN LOOP (sec.1034-1040): how TeX turns a string of consecutive
  characters of one font into its horizontal list -- character nodes,
  ligature nodes and the font's kerns -- with the implicit left and right
  boundary characters of a font that has them (sec.545).  :func:`translate`.
- RECONSTITUTION (sec.903-918): how TeX rebuilds a word it has hyphenated --
  the main translation, and at each hyphen it keeps a discretionary whose
  pre-break text (the characters before the hyphen and the hyphen,
  ligated and kerned anew), post-break text (the characters after it, from
  a fresh start) and replaced text (the translation they stand in for)
  are each a translation of their own; a hyphen point TeX's procedure does
  not keep (a second one inside one ligature) has none.
  :func:`hyphenated_word`.

Monolith sets a text glyph per character of its model; a ligature node
covers several of them.  A translation is returned as UNITS -- each a
character or ligature node with the input positions it covers (its
components, consecutive) and the kern TeX sets after it -- which the
caller turns into its glyphs' advances (:func:`component_advances`: a
ligature's width shared among its components, the kern after it on its
last) and into what each glyph paints (:func:`unit_text`: a ligature its
character, as Unicode presents it, on its first component; nothing on the
others) -- or takes both at once, a run at a time (:func:`shape_run`).

Which ligatures the canvas forms is which the export lets pdflatex form:
the export writes an empty group (``{}``) wherever :func:`run_breaks` says a
run must be broken -- before a character a ligature that changes the text
(``--`` into an en dash, quotes) would take -- and the canvas translates
each piece between those breaks.  A ligature that only changes the glyph
(``ff``, ``fi``, ``fl``, ``ffi``, ``ffl``: Unicode's presentation forms,
whose compatibility decomposition is the characters they join) is formed
on both.

The font is handed in as a ``LigKernFont`` -- the program, the size it is
set at, which of the caller's characters the font sets at which code, and
how a code reads as text -- so this module never reads a file, a metric
provider or Qt.

CONSTITUTIONAL ROLE
-------------------
- DECOUPLING: pure ``monolith_core``, Qt-free, no I/O.
- NO DUPLICATE LOGIC: the one home of TeX's ligature and kern rules; the
  canvas, its notes and citations, the justify pass and the export all
  read them here.
- NO PROTECTED SURFACE: defines none of the nine protected classes.
"""

import unicodedata
from collections import namedtuple


# tex.web's constants (sec.545, sec.549).
NON_CHAR = 256          # |non_char|: no character
STOP_FLAG = 128         # |stop_flag|: the last instruction of a program
KERN_FLAG = 128         # |kern_flag|: an op_byte at or above it is a kern
LIG_TAG = 1             # |lig_tag|: a character with a lig/kern program
# |r_count| past which TeX forgets a discretionary (sec.918).
_MAX_REPLACE_COUNT = 127


class LigKernProgram:
    """A font's lig/kern program, as a TFM stores it (tex.web sec.545):

    ``instructions`` -- every ``(skip_byte, next_char, op_byte,
    remainder)`` of the lig_kern array; ``starts`` -- for each character
    code with a lig/kern program (tag 1), the remainder byte of its
    char_info word (where its program begins, or the indirection
    instruction's place); ``kerns`` -- the kern array, raw fix_words;
    ``exists`` -- the codes of the characters the font has; ``bchar`` --
    the font's boundary character (``NON_CHAR`` for none);
    ``bchar_label`` -- where the left boundary's program begins (None for
    none) -- as tex.web's |read_font_info| leaves them (sec.573, sec.576).
    ``widths`` -- each existing code's CHARWD, a raw fix_word."""

    __slots__ = ("instructions", "starts", "kerns", "exists", "bchar",
                 "bchar_label", "false_bchar", "widths")

    def __init__(self, instructions, starts, kerns, exists, widths,
                 bchar=NON_CHAR, bchar_label=None):
        self.instructions = tuple(instructions)
        self.starts = dict(starts)
        self.kerns = tuple(kerns)
        self.exists = frozenset(exists)
        self.widths = dict(widths)
        self.bchar = bchar
        self.bchar_label = bchar_label
        # font_false_bchar (sec.576): the boundary character, unless the
        # font has a character of that code -- then none.
        self.false_bchar = (NON_CHAR if bchar in self.exists else bchar)

    @classmethod
    def from_tfm(cls, instructions, char_tags, kerns, widths):
        """The program of a TFM whose lig_kern array is ``instructions``,
        whose characters' ``(tag, remainder)`` are ``char_tags`` (code ->
        pair, existing characters only), kern array ``kerns`` and widths
        ``widths`` (code -> fix_word) -- the boundary character and its
        program found as tex.web's |read_font_info| finds them (sec.573):
        the first instruction's ``next_char`` when its ``skip_byte`` is
        255, and the last instruction's ``256*op_byte+remainder`` when its
        is."""
        instructions = tuple(instructions)
        nl = len(instructions)
        bchar = NON_CHAR
        bch_label = None
        if nl:
            first = instructions[0]
            if first[0] == 255:
                bchar = first[1]
            last = instructions[-1]
            if last[0] == 255:
                bch_label = 256 * last[2] + last[3]
        if bch_label is not None and bch_label >= nl:
            bch_label = None
        starts = {code: rem for code, (tag, rem) in char_tags.items()
                  if tag == LIG_TAG}
        return cls(instructions, starts, kerns, char_tags.keys(), widths,
                   bchar=bchar, bchar_label=bch_label)

    # tex.web's |lig_kern_start| and |lig_kern_restart| (sec.557).
    def start(self, code):
        """Where the program of ``code`` begins (the indirection of a large
        program followed), or None when it has none."""
        rem = self.starts.get(code)
        if rem is None:
            return None
        k = rem
        if self.instructions[k][0] > STOP_FLAG:
            ins = self.instructions[k]
            k = 256 * ins[2] + ins[3]
        return k

    def first_steps(self, code):
        """The steps of ``code``'s program the main loop takes, one for each
        character that can follow it (sec.1039: the first step naming that
        character that is not a halt -- its ``skip_byte`` at most
        |stop_flag| -- the program walked by its skips to its last
        instruction): ``((next_char, op_byte, remainder), ...)`` in program
        order; empty for a character with no program."""
        k = self.start(code)
        count = len(self.instructions)
        seen = set()
        out = []
        while k is not None and k < count:
            skip, next_char, op, rem = self.instructions[k]
            if skip <= STOP_FLAG and next_char not in seen:
                seen.add(next_char)
                out.append((next_char, op, rem))
            if skip >= STOP_FLAG:
                break
            k += skip + 1
        return tuple(out)


class LigKernFont:
    """A font at a size, as the main loop reads it: its ``program``
    (``LigKernProgram``), its size ``z_sp`` (scaled points), ``codes`` --
    the caller's characters the font sets, each at its code -- ``texts``
    -- what a code reads as, as Unicode writes it (a ligature: its
    presentation form, U+FB00-U+FB04 for Latin Modern's f-ligatures) --
    ``hyphen_char``, the code of its hyphen character (its \\hyphenchar),
    or None when it has none, and ``scale(fix_word, z_sp)``: how TeX
    realises a design-relative length at the size (``tfm_widths.
    store_scaled``)."""

    __slots__ = ("program", "z_sp", "codes", "texts", "hyphen_char",
                 "_scale", "_widths", "_kerns")

    def __init__(self, program, z_sp, codes, texts, scale,
                 hyphen_char=None):
        self.program = program
        self.z_sp = int(z_sp)
        self.codes = codes
        self.texts = texts
        self.hyphen_char = hyphen_char
        self._scale = scale
        self._widths = {}
        self._kerns = {}

    def code_of(self, char):
        """The code ``char`` is set at in this font, or None when the font
        does not set it."""
        code = self.codes.get(char)
        if code is None or code not in self.program.exists:
            return None
        return code

    def width_sp(self, code):
        """The width of the character ``code`` at the font's size, as TeX
        realises its CHARWD (store_scaled)."""
        w = self._widths.get(code)
        if w is None:
            w = self._scale(self.program.widths.get(code, 0), self.z_sp)
            self._widths[code] = w
        return w

    def kern_sp(self, index):
        """The kern ``index`` of the kern array at the font's size."""
        k = self._kerns.get(index)
        if k is None:
            k = self._scale(self.program.kerns[index], self.z_sp)
            self._kerns[index] = k
        return k


# A unit of a translation: a character node or a ligature node
# (``ligature``), the input positions it covers (``first`` .. ``last``,
# consecutive; a character node covers one), the code of its character (a
# ligature's: the ligature character), the kern TeX sets after it (0 for
# none), and, for a ligature, the input position whose character's arrival
# formed it last (``trigger``: the right character of the step that made
# it; None when no input character's arrival did).
Unit = namedtuple("Unit", ("first", "last", "code", "kern_sp", "trigger",
                           "ligature"))

# A discretionary of a hyphenated word (sec.913-918): ``after`` -- the
# input position of the letter the hyphen follows; ``pre`` -- the units of
# the pre-break text, its hyphen character standing at position ``after +
# 1`` (the position of the letter it is set in place of, sec.915);
# ``post`` -- the units of the post-break text; ``replace`` -- the units of
# the text the discretionary replaces (empty for a hyphen between two
# units no kern joins).  The units of ``pre`` begin at the first position
# ``replace`` covers, and those of ``post`` end at its last.
Discretionary = namedtuple("Discretionary",
                           ("after", "pre", "post", "replace"))

# One character of a run as TeX's main loop sets it (:func:`shape_run`):
# ``advance_sp`` -- its share of its unit's width (a ligature's shared
# among its components) with the kern after the unit on the unit's last;
# ``kern_sp`` -- that kern (0 elsewhere); ``paint`` -- what it paints, None
# for its own character (a ligature's text on its first component, ``""``
# on the others); ``join`` -- whether the translation goes on from it to
# the next character; ``ligature`` -- on the last component of a ligature
# of several characters, the ligature's text (unit_text; None when the
# font names none), None elsewhere.
Shaped = namedtuple("Shaped", ("advance_sp", "kern_sp", "paint", "join",
                               "ligature"))


class UnrepresentableTranslation(ValueError):
    """A translation holding a node no input character stands for (a kern
    before the first character, from a left boundary program; a character
    a ligature inserted that consumes none) -- something a model of one
    glyph per character cannot carry.  :func:`run_breaks` breaks a run
    before every inserted character; no Latin Modern text font has a
    boundary character."""


# --- the main loop (sec.1034-1040) -------------------------------------------

class _Node:
    """A node of the list the main loop builds: a character (``code``,
    its input position ``pos``), a ligature (``code``, its components'
    positions, its ``trigger``), or a kern (``kern_sp``)."""

    __slots__ = ("kind", "code", "pos", "parts", "kern_sp", "trigger")

    def __init__(self, kind, code=NON_CHAR, pos=None, parts=None,
                 kern_sp=0, trigger=None):
        self.kind = kind
        self.code = code
        self.pos = pos
        self.parts = parts
        self.kern_sp = kern_sp
        self.trigger = trigger


class _Item:
    """A ``lig_stack`` entry: a character node of the input (``pos`` its
    position) or a pseudo-ligature (``pos`` None) whose ``ptr`` is the
    input character it carries, or None."""

    __slots__ = ("code", "pos", "ptr")

    def __init__(self, code, pos=None, ptr=None):
        self.code = code
        self.pos = pos
        self.ptr = ptr

    def is_char(self):
        return self.pos is not None


def _translate_nodes(font, codes, left=True):
    """The main loop over ``codes`` (each a code the font has), its
    left boundary processed unless ``left`` is False (TeX's
    \\noboundary), the font's right boundary after the last: the list it
    builds, as ``_Node`` objects."""
    prog = font.program
    instr = prog.instructions
    n = len(codes)
    out = []
    if not n:
        return out
    bchar = prog.bchar
    false_bchar = prog.false_bchar
    st = {"ligature_present": False, "lft_hit": False, "rt_hit": False,
          "cur_l": codes[0], "cur_r": NON_CHAR, "cur_q": 0,
          "trigger": None}
    lig_stack = [_Item(codes[0], 0)]
    nxt = 1                       # the next input position to look ahead at

    def pack_lig(x):
        parts = []
        for node in out[st["cur_q"]:]:
            parts.append(node.pos)
        node = _Node("lig", code=st["cur_l"], parts=parts,
                     trigger=st["trigger"])
        if st["lft_hit"]:
            st["lft_hit"] = False
        if x and not lig_stack:
            st["rt_hit"] = False
        del out[st["cur_q"]:]
        out.append(node)
        st["ligature_present"] = False

    def wrapup(x):
        if st["cur_l"] < NON_CHAR:
            if st["ligature_present"]:
                pack_lig(x)

    main_i = None                 # the code whose char_info main_i holds
    main_k = None
    main_j = None
    if left and prog.bchar_label is not None:
        st["cur_r"] = st["cur_l"]
        st["cur_l"] = NON_CHAR
        main_k = prog.bchar_label
        label = "lig1"
    else:
        label = "move2"
    guard = 0
    while True:
        guard += 1
        if guard > 1000000:
            raise RuntimeError("ligature loop does not end")
        if label == "wrapup":
            wrapup(st["rt_hit"])
            label = "move"
        if label == "move":
            if not lig_stack:
                return out
            st["cur_q"] = len(out)
            st["cur_l"] = lig_stack[0].code
            st["trigger"] = None
            label = "move1"
        if label == "move1":
            if not lig_stack[0].is_char():
                label = "move_lig"
            else:
                label = "move2"
        if label == "move2":
            main_i = st["cur_l"]
            item = lig_stack.pop(0)
            out.append(_Node("char", code=item.code, pos=item.pos))
            label = "lookahead"
        if label == "move_lig":
            item = lig_stack.pop(0)
            main_p = item.ptr
            if main_p is not None:
                out.append(_Node("char", code=main_p.code, pos=main_p.pos))
            main_i = st["cur_l"]
            st["ligature_present"] = True
            if not lig_stack:
                if main_p is not None:
                    label = "lookahead"
                else:
                    st["cur_r"] = bchar
                    label = "lig"
            else:
                st["cur_r"] = lig_stack[0].code
                label = "lig"
        if label == "lookahead":
            if nxt < n:
                code = codes[nxt]
                lig_stack.insert(0, _Item(code, nxt))
                nxt += 1
                st["cur_r"] = code
                if st["cur_r"] == false_bchar:
                    st["cur_r"] = NON_CHAR
            else:
                st["cur_r"] = bchar
                lig_stack.clear()
            label = "lig"
        if label == "lig":
            k = prog.start(main_i) if main_i is not None else None
            if k is None or st["cur_r"] == NON_CHAR:
                label = "wrapup"
                continue
            main_k = k
            label = "lig1"
        if label == "lig1":
            main_j = instr[main_k]
            label = "lig2"
        if label == "lig2":
            skip, next_char, op, rem = main_j
            if next_char == st["cur_r"] and skip <= STOP_FLAG:
                label = _do_command(font, st, lig_stack, out, main_j,
                                    wrapup)
                if label == "lig_main_i":
                    main_i = st["cur_l"]
                    label = "lig"
                elif label == "lig1_bchar":
                    main_k = prog.bchar_label
                    if main_k is None:
                        label = "wrapup"
                    else:
                        label = "lig1"
                elif label == "lig_keep":
                    label = "lig"
                continue
            if skip == 0:
                main_k += 1
            else:
                if skip >= STOP_FLAG:
                    label = "wrapup"
                    continue
                main_k += skip + 1
            label = "lig1"
            continue


def _do_command(font, st, lig_stack, out, main_j, wrapup):
    """<Do ligature or kern command> (sec.1040) on the main loop's state;
    returns the label it goes to: "move", "wrapup", "move1", "lig_main_i"
    (main_lig_loop, |main_i| the new |cur_l|'s), "lig_keep"
    (main_lig_loop, |main_i| unchanged) or "lig1_bchar"."""
    skip, next_char, op, rem = main_j
    if op >= KERN_FLAG:
        wrapup(st["rt_hit"])
        out.append(_Node("kern", kern_sp=font.kern_sp(
            256 * (op - KERN_FLAG) + rem)))
        return "move"
    if st["cur_l"] == NON_CHAR:
        st["lft_hit"] = True
    elif not lig_stack:
        st["rt_hit"] = True
    # The input position of the character the step consumed or kept on
    # its right: the trigger of the ligature it forms.
    st["trigger"] = (lig_stack[0].pos if lig_stack and lig_stack[0].is_char()
                     else st["trigger"])
    main_i_changed = False
    if op in (1, 5):
        st["cur_l"] = rem
        st["ligature_present"] = True
        main_i_changed = True
    elif op in (2, 6):
        st["cur_r"] = rem
        if not lig_stack:
            lig_stack.append(_Item(rem))
        elif lig_stack[0].is_char():
            carried = lig_stack[0]
            lig_stack[0] = _Item(rem, ptr=carried)
        else:
            lig_stack[0].code = rem
    elif op == 3:
        st["cur_r"] = rem
        lig_stack.insert(0, _Item(rem))
    elif op in (7, 11):
        wrapup(False)
        st["cur_q"] = len(out)
        st["cur_l"] = rem
        st["ligature_present"] = True
        main_i_changed = True
    else:
        st["cur_l"] = rem
        st["ligature_present"] = True
        if not lig_stack:
            return "wrapup"
        return "move1"
    if op > 4 and op != 7:
        return "wrapup"
    if st["cur_l"] < NON_CHAR:
        return "lig_main_i" if main_i_changed else "lig_keep"
    return "lig1_bchar"


def _units(nodes):
    """The units of a list the main loop or reconstitution built (see
    ``Unit``)."""
    units = []
    for node in nodes:
        if node.kind == "kern":
            if not units:
                raise UnrepresentableTranslation(
                    "a kern before the first character")
            last = units[-1]
            units[-1] = last._replace(kern_sp=last.kern_sp + node.kern_sp)
            continue
        if node.kind == "char":
            units.append(Unit(node.pos, node.pos, node.code, 0, None,
                              False))
            continue
        parts = [p for p in node.parts if p is not None]
        if not parts:
            raise UnrepresentableTranslation(
                "a ligature character no input character stands for")
        units.append(Unit(min(parts), max(parts), node.code, 0,
                          node.trigger, True))
    return units


def translate(font, codes, left=True):
    """The units of TeX's main loop over ``codes`` -- consecutive
    characters of ``font``, each a code it has -- with the font's left
    boundary before them (unless ``left`` is False) and its right boundary
    after them (sec.1034-1040).  Raises UnrepresentableTranslation for a
    translation holding a node no input character stands for."""
    return _units(_translate_nodes(font, list(codes), left))


def unit_text(font, unit, chars):
    """What the unit ``unit`` of a translation of ``chars`` (the caller's
    characters, by input position) reads as: a character node its own
    character; a ligature its code's text (``font.texts``), or None when
    the font names none."""
    if not unit.ligature:
        return chars[unit.first]
    return font.texts.get(unit.code)


def preserves_text(font, unit, chars):
    """Whether the unit ``unit`` of a translation of ``chars`` reads as
    the characters it covers: a character node does; a ligature does when
    its text's compatibility decomposition (NFKC) is theirs -- an
    f-ligature does, ``--`` set as an en dash does not."""
    if not unit.ligature:
        return True
    text = font.texts.get(unit.code)
    if text is None:
        return False
    covered = "".join(chars[unit.first:unit.last + 1])
    return (unicodedata.normalize("NFKC", text)
            == unicodedata.normalize("NFKC", covered))


def run_breaks(font, chars, left=True):
    """Where the export breaks the run of ``chars`` (consecutive
    characters of ``font``, each one it sets) with an empty group, so
    that every ligature pdflatex forms in it reads as the characters it
    joins: the positions ``k`` before which a break stands, in order --
    before the character whose arrival formed a ligature that changes the
    text, the translation begun again there (sec.1034: a non-character
    ends TeX's main loop, and the next character begins it anew).  A
    sorted tuple."""
    codes = [font.code_of(c) for c in chars]
    if any(c is None for c in codes):
        raise ValueError("run_breaks: a character the font does not set")
    breaks = []
    start = 0
    n = len(chars)
    while start < n:
        nodes = _translate_nodes(font, codes[start:], left)
        cut = None
        for node in nodes:
            if node.kind != "lig":
                continue
            parts = [p for p in node.parts if p is not None]
            if not parts:
                # A character a ligature inserted: break before the
                # character that brought it.
                trigger = node.trigger
                cut = (trigger + start) if trigger is not None else None
                if cut is None or cut <= start:
                    raise UnrepresentableTranslation(
                        "an inserted ligature character at the run's start")
                break
            unit = Unit(min(parts) + start, max(parts) + start, node.code, 0,
                        node.trigger, True)
            if not preserves_text(font, unit, chars):
                cut = (node.trigger + start if node.trigger is not None
                       else unit.first + 1)
                if cut <= start:
                    cut = unit.first + 1
                break
        if cut is None:
            break
        breaks.append(cut)
        start = cut
    return tuple(breaks)


def pieces(chars, breaks):
    """``chars`` cut at ``breaks`` (run_breaks): ``[(start, end), ...]``,
    end exclusive."""
    out = []
    start = 0
    for cut in breaks:
        out.append((start, cut))
        start = cut
    out.append((start, len(chars)))
    return out


def component_advances(font, units, count, offset=0):
    """Each input position's advance, in scaled points, for the units of a
    translation of ``count`` positions from ``offset``: a character its
    width, a ligature's width shared among its components (each the
    width's integer share, the last the rest), the kern after a unit on
    its last component.  A list of ``count`` values (position ``offset +
    i`` at ``i``)."""
    adv = [0] * count
    for unit in units:
        width = font.width_sp(unit.code)
        first = unit.first - offset
        last = unit.last - offset
        parts = last - first + 1
        share = width // parts
        for k in range(first, last):
            adv[k] = share
        adv[last] = width - share * (parts - 1) + unit.kern_sp
    return adv


def component_paints(font, units, chars, count, offset=0):
    """What each input position paints, for the units of a translation of
    ``chars`` (``count`` positions from ``offset``): a character node its
    character, a ligature its text on its first component and nothing
    (``""``) on the others.  A list of ``count`` strings."""
    paints = [None] * count
    for unit in units:
        text = unit_text(font, unit, chars)
        first = unit.first - offset
        last = unit.last - offset
        paints[first] = text if text is not None else chars[unit.first]
        for k in range(first + 1, last + 1):
            paints[k] = ""
    return paints


def shape_run(font, chars, breaks=True):
    """Each of ``chars`` (the caller's characters, consecutive in one
    font) as TeX's main loop sets it: a list of ``len(chars)`` Shaped, or
    None for a character the font does not set.  Each stretch of
    characters the font sets is translated (:func:`translate`) -- broken
    first where the export breaks it (:func:`run_breaks`) when ``breaks``,
    each piece translated on its own; whole when not (a formula's
    make_ord forms every ligature) -- and a stretch whose translation one
    glyph per character cannot carry (UnrepresentableTranslation) is None
    throughout: its characters keep their own advances."""
    out = [None] * len(chars)
    count = len(chars)
    k = 0
    while k < count:
        if font.code_of(chars[k]) is None:
            k += 1
            continue
        j = k
        while j < count and font.code_of(chars[j]) is not None:
            j += 1
        stretch = list(chars[k:j])
        try:
            cuts = run_breaks(font, stretch) if breaks else ()
            shaped = []
            for a, b in pieces(stretch, cuts):
                piece = stretch[a:b]
                units = translate(font, [font.code_of(c) for c in piece])
                adv = component_advances(font, units, b - a)
                paints = component_paints(font, units, piece, b - a)
                kerns = [0] * (b - a)
                ligatures = [None] * (b - a)
                for unit in units:
                    kerns[unit.last] = unit.kern_sp
                    if unit.last > unit.first:
                        ligatures[unit.last] = unit_text(font, unit, piece)
                for m in range(b - a):
                    shaped.append(Shaped(
                        adv[m], kerns[m],
                        None if paints[m] == piece[m] else paints[m],
                        m + 1 < b - a, ligatures[m]))
        except UnrepresentableTranslation:
            shaped = None
        if shaped is not None:
            out[k:j] = shaped
        k = j
    return out


# --- reconstitution (sec.903-918) --------------------------------------------

class _Reconstituter:
    """The state reconstitution shares across its calls (sec.905-911):
    the word ``hu`` (codes, ``hu[0]`` the character before the word or
    256 -- its left boundary -- and ``hu[1..hn]`` its letters), the
    hyphen values ``hyf``, the font, and the |init_list| of a word
    ``hu[0]`` stands before."""

    def __init__(self, font, hu, hyf, init_list, init_lig, init_lft):
        self.font = font
        self.hu = hu
        self.hyf = hyf
        self.init_list = init_list
        self.init_lig = init_lig
        self.init_lft = init_lft
        self.hyphen_passed = 0
        self.ligature_present = False
        self.lft_hit = False
        self.rt_hit = False
        # hold_head's list: the translation the last call built.
        self.t = []

    def reconstitute(self, j, n, bchar, hchar):
        """|reconstitute(j, n, bchar, hchar)| (sec.905-911): the
        translation of ``hu[j..n]``'s cut prefix into ``self.t``; returns
        the cut prefix's last index."""
        font = self.font
        prog = font.program
        instr = prog.instructions
        hu = self.hu
        hyf = self.hyf
        self.hyphen_passed = 0
        t = []
        self.t = t
        w = 0
        state = {"cur_l": hu[j], "cur_r": NON_CHAR, "cur_rh": NON_CHAR,
                 "cur_q": 0, "j": j, "bchar": bchar, "hchar": hchar,
                 "trigger": None}
        lig_stack = []

        def append_char(code, pos):
            t.append(_Node("char", code=code, pos=pos))

        def set_cur_r():
            jj = state["j"]
            if jj < n:
                state["cur_r"] = hu[jj + 1]
            else:
                state["cur_r"] = state["bchar"]
            if hyf[jj] % 2 == 1:
                state["cur_rh"] = state["hchar"]
            else:
                state["cur_rh"] = NON_CHAR

        # <Set up data structures with the cursor following position j>.
        state["cur_q"] = len(t)
        if j == 0:
            self.ligature_present = self.init_lig
            if self.ligature_present:
                self.lft_hit = self.init_lft
            for code, pos in self.init_list:
                append_char(code, pos)
        elif state["cur_l"] < NON_CHAR:
            append_char(state["cur_l"], j)
        set_cur_r()

        def wrap_lig(x):
            if self.ligature_present:
                parts = [node.pos for node in t[state["cur_q"]:]]
                node = _Node("lig", code=state["cur_l"], parts=parts,
                             trigger=state["trigger"])
                if self.lft_hit:
                    self.lft_hit = False
                if x and not lig_stack:
                    self.rt_hit = False
                del t[state["cur_q"]:]
                t.append(node)
                self.ligature_present = False

        def pop_lig_stack():
            item = lig_stack[0]
            if item.ptr is not None:
                t.append(_Node("char", code=item.ptr.code,
                               pos=item.ptr.pos))
                state["j"] += 1
            lig_stack.pop(0)
            if not lig_stack:
                set_cur_r()
            else:
                state["cur_r"] = lig_stack[0].code

        guard = 0
        while True:
            # continue:
            guard += 1
            if guard > 1000000:
                raise RuntimeError("ligature loop does not end")
            done = False
            k = None
            q = None
            if state["cur_l"] == NON_CHAR:
                k = prog.bchar_label
                if k is None:
                    done = True
                else:
                    q = instr[k]
            else:
                k = prog.start(state["cur_l"])
                if k is None:
                    done = True
                else:
                    q = instr[k]
            go_continue = False
            if not done:
                test_char = (state["cur_rh"] if state["cur_rh"] < NON_CHAR
                             else state["cur_r"])
                while True:
                    skip, next_char, op, rem = q
                    if next_char == test_char and skip <= STOP_FLAG:
                        if state["cur_rh"] < NON_CHAR:
                            self.hyphen_passed = state["j"]
                            state["hchar"] = NON_CHAR
                            state["cur_rh"] = NON_CHAR
                            go_continue = True
                            break
                        if (state["hchar"] < NON_CHAR
                                and hyf[state["j"]] % 2 == 1):
                            self.hyphen_passed = state["j"]
                            state["hchar"] = NON_CHAR
                        if op < KERN_FLAG:
                            # <Carry out a ligature replacement> (sec.911).
                            if state["cur_l"] == NON_CHAR:
                                self.lft_hit = True
                            if state["j"] == n and not lig_stack:
                                self.rt_hit = True
                            if op in (1, 5):
                                state["cur_l"] = rem
                                self.ligature_present = True
                            elif op in (2, 6):
                                state["cur_r"] = rem
                                if lig_stack:
                                    lig_stack[0].code = rem
                                else:
                                    if state["j"] == n:
                                        lig_stack.append(_Item(rem))
                                        state["bchar"] = NON_CHAR
                                    else:
                                        jj = state["j"] + 1
                                        lig_stack.append(_Item(
                                            rem, ptr=_Item(hu[jj], jj)))
                            elif op == 3:
                                state["cur_r"] = rem
                                lig_stack.insert(0, _Item(rem))
                            elif op in (7, 11):
                                wrap_lig(False)
                                state["cur_q"] = len(t)
                                state["cur_l"] = rem
                                self.ligature_present = True
                            else:
                                state["cur_l"] = rem
                                self.ligature_present = True
                                if lig_stack:
                                    pop_lig_stack()
                                elif state["j"] == n:
                                    state["trigger"] = None
                                    done = True
                                    break
                                else:
                                    jj = state["j"] + 1
                                    state["trigger"] = jj
                                    append_char(state["cur_r"], jj)
                                    state["j"] = jj
                                    set_cur_r()
                            if op > 4 and op != 7:
                                done = True
                                break
                            go_continue = True
                            break
                        w = font.kern_sp(256 * (op - KERN_FLAG) + rem)
                        done = True
                        break
                    if skip >= STOP_FLAG:
                        if state["cur_rh"] == NON_CHAR:
                            done = True
                            break
                        state["cur_rh"] = NON_CHAR
                        go_continue = True
                        break
                    k = k + skip + 1
                    q = instr[k]
            if go_continue:
                continue
            # done: <Append a ligature and/or kern to the translation>.
            wrap_lig(self.rt_hit)
            if w != 0:
                t.append(_Node("kern", kern_sp=w))
                w = 0
            if lig_stack:
                state["cur_q"] = len(t)
                state["cur_l"] = lig_stack[0].code
                state["trigger"] = None
                self.ligature_present = True
                pop_lig_stack()
                continue
            return state["j"]


def hyphenated_word(font, hu, hn, hyf, bchar, hyf_char, init=None):
    """TeX's reconstitution of a hyphenated word (sec.903, sec.913-918):
    ``hu`` -- the word's codes, ``hu[1..hn]`` its letters and ``hu[0]``
    the character before it (its code, when it is a character of the
    font standing right before the first letter -- TeX's |ha| -- else
    256); ``hyf`` -- the hyphen values, odd after a letter a hyphen may
    follow (``hyf[0]`` and ``hyf[hn]`` zero; ``len(hyf) >= hn + 1``);
    ``bchar`` -- the character after the word (|hyf_bchar|) or
    ``NON_CHAR``; ``hyf_char`` -- the font's hyphen character code, or
    None; ``init`` -- for a word ``hu[0]`` stands before, its
    ``(init_list, init_lig, init_lft)`` (the characters of ``hu[0]``'s
    node as ``(code, position)``, whether it is a ligature and whether it
    took a left boundary), None when ``hu[0]`` is not part of the
    reconstruction.

    Returns ``(major, discretionaries)``: the units of the word's main
    translation (from ``hu[0]`` or ``hu[1]``) and, in order, each
    ``Discretionary`` TeX keeps -- the units of their ``replace`` text
    among ``major``."""
    hu = list(hu)
    hyf = list(hyf) + [0] * max(0, hn + 2 - len(hyf))
    prog = font.program
    if init is not None:
        init_list, init_lig, init_lft = init
        j = 0
    else:
        init_list, init_lig, init_lft = [], False, False
        j = 1
    r = _Reconstituter(font, hu, hyf, init_list, init_lig, init_lft)
    major = []
    discs = []
    hyphen_code = hyf_char if (hyf_char is not None
                               and hyf_char in prog.exists) else None
    while True:
        # repeat ... until j > hn (sec.913)
        l = j
        j = r.reconstitute(j, hn, bchar, hyf_char if hyf_char is not None
                           else NON_CHAR) + 1
        if r.hyphen_passed == 0:
            major.extend(r.t)
            if hyf[j - 1] % 2 == 1:
                l = j
                r.hyphen_passed = j - 1
                r.t = []
        if r.hyphen_passed > 0:
            while True:
                # <Create and append a discretionary node> (sec.914).
                replace = list(r.t)
                i = r.hyphen_passed
                after = i
                hyf[i] = 0
                # <Put the characters hu[l..i] and a hyphen into
                # pre_break(r)> (sec.915).
                pre = []
                c = None
                if hyphen_code is not None:
                    i += 1
                    c = hu[i]
                    hu[i] = hyphen_code
                while l <= i:
                    l = r.reconstitute(l, i, prog.bchar, NON_CHAR) + 1
                    pre.extend(r.t)
                if hyphen_code is not None:
                    hu[i] = c
                    l = i
                    i -= 1
                # <Put the characters hu[i+1..] into post_break(r),
                # appending to this list and to major_tail until
                # synchronization has been achieved> (sec.916).
                post = []
                c_loc = 0
                saved = None
                if prog.bchar_label is not None:
                    l -= 1
                    saved = hu[l]
                    c_loc = l
                    hu[l] = NON_CHAR
                while l < j:
                    while True:
                        l = r.reconstitute(l, hn, bchar, NON_CHAR) + 1
                        if c_loc > 0:
                            hu[c_loc] = saved
                            c_loc = 0
                        post.extend(r.t)
                        if l >= j:
                            break
                    while l > j:
                        j = r.reconstitute(j, hn, bchar, NON_CHAR) + 1
                        replace.extend(r.t)
                # <Move pointer s to the end of the current list, and set
                # replace_count(r) appropriately> (sec.918).
                if len(replace) > _MAX_REPLACE_COUNT:
                    major.extend(replace)
                else:
                    discs.append((after, pre, post, replace))
                    major.extend(replace)
                r.hyphen_passed = j - 1
                r.t = []
                if not hyf[j - 1] % 2 == 1:
                    break
        if j > hn:
            break
    return _units(major), [
        Discretionary(after, _units(pre), _units(post), _units(replace))
        for after, pre, post, replace in discs]


__all__ = ("NON_CHAR", "LigKernProgram", "LigKernFont", "Unit",
           "Discretionary", "Shaped", "UnrepresentableTranslation",
           "translate", "unit_text", "preserves_text", "run_breaks",
           "pieces", "component_advances", "component_paints", "shape_run",
           "hyphenated_word")
