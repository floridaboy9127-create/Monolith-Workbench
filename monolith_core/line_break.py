# -*- coding: utf-8 -*-
r"""monolith_core.line_break -- TeX's paragraph line breaker (Knuth-Plass).

The optimum-fit algorithm TeX runs (tex.web ``line_break``, sec.813 onward):
given a paragraph as a horizontal list of boxes, glue, kerns and penalties,
and a line width, it chooses the set of breakpoints that MINIMISES total
demerits over the whole paragraph -- not greedily, line by line, but
globally -- so the lines are as evenly spaced as LaTeX's and break where
LaTeX breaks; then it sets each line's glue as ``hpack`` does.

Reproduced from tex.web, piece by piece:

- the legal breakpoints (sec.866): a glue that follows a box (a character,
  a box) or a discretionary, a penalty under 10000, a kern followed by glue (``kern_break``:
  an explicit kern -- an italic correction, a formula's end -- and the glue
  after it is then no breakpoint of its own), a discretionary (a flagged
  penalty: an explicit hyphen's empty discretionary in every pass, the
  hyphenation's own only once hyphenation is attempted);
- what a break discards (sec.879): the glue, kerns and penalties after it,
  up to the next box;
- ``try_break`` (sec.829): every active node's line to the breakpoint, its
  shortfall and badness (sec.851-853: fil stretch makes a stretching line's
  badness 0; a shortfall past 7230584 sp with less than 1663497 sp of
  stretch is ``inf_bad``), its fitness class, the threshold test, the
  deactivation of a node whose line is overfull or ends at a forced break,
  the ARTIFICIAL demerits of the final pass's last resort (an overfull
  line from the one node left, so the final pass never fails), the
  demerits (sec.859: the line penalty and badness squared, the penalty's
  square, double and final hyphen demerits -- the paragraph's end is a
  hyphenated break for the latter -- and adjacent-fitness demerits), the
  best break per fitness class (``<=``: the last of equal demerits), and
  the new active nodes for the classes within ``adj_demerits`` of the best
  (sec.836);
- the passes (sec.863): without hyphenation at ``pretolerance``, with it at
  ``tolerance`` (the final pass unless ``emergency_stretch`` is positive),
  then with the emergency stretch added to every line;
- the paragraph's shape (\parshape, sec.847-850): each line its own width,
  the last given for every line after it; the active nodes kept apart by
  the number of the line beginning at each while lines of that number
  differ (up to ``easy_line``, the shape's last line but one), each such
  group's best breaks made new nodes when the walk leaves the group
  (sec.835), the lines past it one group (``ParShape``);
- the best chain (sec.874: the fewest demerits, the first of equals);
- each line's glue set (``hpack``, sec.656-664): the highest order of
  stretch the line holds takes its shortfall -- fil before finite -- or its
  finite shrink its excess (at most all of it);
- the ``background`` every line holds besides its own material (sec.827):
  \leftskip and \rightskip, which a ragged or centred paragraph sets to
  fil glue (LaTeX's \raggedright, \centering, \raggedleft).

Monolith's one departure, kept from before: an overfull LAST line is wrapped
at a legal breakpoint rather than run past the margin
(:func:`_wrap_overfull_tail_steps`), the margin-honouring choice the greedy
flow and the giant-word break-anywhere make; every other line is TeX's.
The same choice for a paragraph wrapped around a float, whose lines would
otherwise run behind it (``break_paragraph_shaped_steps``' ``loose``):
when TeX's passes leave a line overfull, the paragraph is broken as LaTeX
breaks one under ``\sloppy`` instead (``sloppy_params``: ``\tolerance``
9999, ``\emergencystretch`` 3em) -- LaTeX's own remedy for a narrow
measure, under which a line runs past its width only where no break can
bring it within (the giant word the break-anywhere splits).
Two extensions serve that break-anywhere and a float wrap, neither used
by a list TeX could be handed: a ``Penalty`` may be a breakpoint only for
a line narrower than its ``wider`` (the run a break-anywhere splits is
too wide for that line alone), and a ``ParShape`` may send a forced break
to a later line than the next (``forced_next``: a float wrap's visual line
of several segments, a forced break in one of them ending the visual
line).

CONSTITUTIONAL ROLE
-------------------
- DECOUPLING: pure ``monolith_core``, Qt-free.  It operates on an ABSTRACT
  item list (``Box`` / ``Glue`` / ``Kern`` / ``Penalty``) passed in by the
  caller -- it knows nothing of glyph metrics, the flow engine, the
  exporter, or Qt.
- NO DUPLICATE LOGIC: no line-breaking, badness, or demerit logic exists
  elsewhere in the tree.
- NO PROTECTED SURFACE: defines none of the nine protected classes.

All arithmetic is in scaled points (sp), TeX's integer unit, so badness and
demerits are bit-identical to TeX's.
"""

from collections import namedtuple

from monolith_core.resumable import ITEM_STRIDE, LINE_STRIDE, drive


# --- item model -------------------------------------------------------------
#
# Widths, stretch and shrink are scaled points.  A Glue's ``fil`` is its
# stretch of the first infinite order (``plus 1fil`` is 65536), which
# outranks every finite stretch on its line (\parfillskip, \hfil).
Box = namedtuple("Box", ("width",))
Glue = namedtuple("Glue", ("width", "stretch", "shrink", "fil"),
                  defaults=(0,))
# An explicit kern: its width is set on the line; a break may fall on it when
# glue follows, and then it is discarded with that glue.
Kern = namedtuple("Kern", ("width",))
# A Penalty is a potential breakpoint.  ``penalty``: EJECT (<=-10000) forces a
# break, INF (>=10000) forbids one, finite values cost that much.  ``width`` is
# the material added to the line IF it breaks here (a hyphen's width at a
# discretionary; 0 otherwise).  ``flagged`` marks a discretionary break, for
# the double- and final-hyphen demerits; ``auto`` one the hyphenation
# inserted, which exists only in the passes that attempt hyphenation.
# ``post`` is what a break here changes in the line after it: a
# discretionary's post-break text set in place of the material it replaces
# (TeX's break_width, sec.840-841: the replaced nodes' widths taken out, the
# post-break list's put in) -- the difference, in scaled points, which the
# next line's natural width takes (0: none).  ``wider``: when positive, the
# width of the run of boxes a break-anywhere splits (justify), and the
# penalty is a breakpoint only for a line narrower than that run -- a run
# that fits its line is never split (0: a breakpoint for every line).
Penalty = namedtuple("Penalty", ("penalty", "width", "flagged", "auto",
                                 "post", "wider"),
                     defaults=(False, 0, 0))

# A paragraph's shape, TeX's \parshape (sec.847-848): ``widths`` -- each
# line's width in scaled points, in order, the last the width of every
# line after it as well; ``forced_next`` -- None (a forced break ending a
# line begins the next, as in TeX), or for each line of ``widths`` the
# number of the line a forced break ending it begins (greater than its
# own; read for every line but the last of ``widths`` -- a line past them
# is followed by the next).  A plain line width is the shape of one line.
ParShape = namedtuple("ParShape", ("widths", "forced_next"),
                      defaults=(None,))

INF_PENALTY = 10000        # inf_penalty / eject_penalty magnitude (tex.web)
EJECT_PENALTY = -10000
INF_BAD = 10000            # inf_bad
AWFUL_BAD = 0o7777777777   # awful_bad: "more than any total demerits"

# Fitness classes, numbered as tex.web numbers them.
VERY_LOOSE_FIT = 0
LOOSE_FIT = 1
DECENT_FIT = 2
TIGHT_FIT = 3


TexParams = namedtuple("TexParams", (
    "pretolerance", "tolerance",
    "hyphen_penalty", "ex_hyphen_penalty",
    "line_penalty", "adj_demerits",
    "double_hyphen_demerits", "final_hyphen_demerits",
    "emergency_stretch",
))

# The values pdflatex reports (\showthe) for the exporter's document (article,
# no babel): the defaults the canvas must break under.  Confirmed live.
DEFAULT_PARAMS = TexParams(
    pretolerance=100, tolerance=200,
    hyphen_penalty=50, ex_hyphen_penalty=50,
    line_penalty=10, adj_demerits=10000,
    double_hyphen_demerits=10000, final_hyphen_demerits=5000,
    emergency_stretch=0,
)


def sloppy_params(params, em_sp):
    """``params`` under LaTeX's ``\\sloppy`` (latex.ltx: ``\\tolerance
    9999 \\emergencystretch 3em``), the em ``em_sp`` (the font's quad,
    fontdimen 6, in sp) as its font gives it."""
    return params._replace(tolerance=9999, emergency_stretch=3 * int(em_sp))


def _as_shape(line_width):
    """``line_width`` as a ``ParShape``: a shape as it is, a single width
    the shape of one line (TeX's ``hsize`` without \\parshape)."""
    if isinstance(line_width, ParShape):
        return line_width
    return ParShape((int(line_width),))


def _shape_width(shape, line):
    """The width of line ``line`` (numbered from 1) of ``shape``
    (sec.850)."""
    widths = shape.widths
    return widths[line - 1] if line < len(widths) else widths[-1]


def _shape_next(shape, line, forced):
    """The number of the line a break ending line ``line`` begins: the
    next, or for a ``forced`` break the shape's ``forced_next`` of it."""
    if (forced and shape.forced_next is not None
            and line < len(shape.widths)):
        return shape.forced_next[line - 1]
    return line + 1


def _allows(item, width):
    """Whether a break at ``item`` may end a line ``width`` sp wide: a
    penalty whose ``wider`` run fits that line is no breakpoint for it."""
    return not (isinstance(item, Penalty) and item.wider
                and width >= item.wider)


def badness(t, s):
    """TeX's ``badness`` (tex.web sec.108): the badness of stretching/shrinking a
    line by ``t`` sp when its available stretch/shrink is ``s`` sp -- an integer
    approximation of ``100 * (t/s)**3``, capped at ``inf_bad`` (10000).  ``t`` is
    the (non-negative) shortfall or excess; ``s`` the available stretch or shrink.
    Reproduced in TeX's exact integer arithmetic (the 297 factor is the cube root
    of ~100 scaled by 2**18) so the result is bit-identical."""
    if t == 0:
        return 0
    if s <= 0:
        return INF_BAD
    if t <= 7230584:
        r = (t * 297) // s
    elif s >= 1663497:
        r = t // (s // 297)
    else:
        r = t
    if r > 1290:
        return INF_BAD
    return (r * r * r + 0o400000) // 0o1000000


def _discardable(item):
    """Whether ``item`` is discarded after a line break (sec.879): glue, a
    kern, a penalty."""
    return isinstance(item, (Glue, Kern, Penalty))


def _legal_breakpoint(items, i, hyphenating):
    """``(legal, penalty, hyphenated)`` for a break at ``items[i]``
    (sec.866): a glue after a box; a kern followed by glue; a penalty under
    10000 -- a flagged one a discretionary, the hyphenation's own only when
    ``hyphenating``."""
    it = items[i]
    if isinstance(it, Glue):
        # A glue after a box, or after a discretionary (TeX's precedes_break:
        # a box, rule or discretionary node); never after glue, a kern or a
        # penalty.
        if i == 0:
            return False, 0, False
        prev = items[i - 1]
        return (isinstance(prev, Box)
                or (isinstance(prev, Penalty) and prev.flagged
                    and (hyphenating or not prev.auto))), 0, False
    if isinstance(it, Kern):
        return (i + 1 < len(items) and isinstance(items[i + 1], Glue)), 0, \
            False
    if isinstance(it, Penalty):
        if it.penalty >= INF_PENALTY:
            return False, 0, False
        if it.auto and not hyphenating:
            return False, 0, False
        return True, it.penalty, it.flagged
    return False, 0, False


def _prefixes_steps(items):
    """The running natural width, finite stretch, fil stretch and shrink of
    ``items`` (each list one longer than ``items``; a penalty's width is the
    break's, never the line's), and for every index the first item at or
    after it that a break does not discard (``len(items)`` past the last), as
    a step generator (monolith_core.resumable)."""
    n = len(items)
    pw = [0] * (n + 1)
    py = [0] * (n + 1)
    pf = [0] * (n + 1)
    pz = [0] * (n + 1)
    kept = [n] * (n + 1)
    for lo in range(0, n, ITEM_STRIDE):
        if lo:
            yield
        for i in range(lo, min(n, lo + ITEM_STRIDE)):
            it = items[i]
            if isinstance(it, Glue):
                pw[i + 1] = pw[i] + it.width
                py[i + 1] = py[i] + it.stretch
                pf[i + 1] = pf[i] + it.fil
                pz[i + 1] = pz[i] + it.shrink
                continue
            pw[i + 1] = pw[i] + (it.width if isinstance(it, (Box, Kern))
                                 else 0)
            py[i + 1] = py[i]
            pf[i + 1] = pf[i]
            pz[i + 1] = pz[i]
    for hi in range(n, 0, -ITEM_STRIDE):
        yield
        for i in range(hi - 1, max(-1, hi - 1 - ITEM_STRIDE), -1):
            kept[i] = kept[i + 1] if _discardable(items[i]) else i
    return pw, py, pf, pz, kept


def _prefixes(items):
    """_prefixes_steps run to its end."""
    return drive(_prefixes_steps(items))


def _break_start(prefixes, a_pos):
    """Where the material after a break at ``a_pos`` begins, as the breaker
    measures it (TeX's ``break_width``, sec.837): past every glue, kern and
    penalty after the break, up to the next box -- even past a later
    breakpoint, whose line from ``a_pos`` then measures negative (a glue
    straight after a taken discretionary makes an empty line, as in TeX).
    The paragraph's start discards nothing."""
    return 0 if a_pos < 0 else prefixes[4][a_pos + 1]


def _line_start(prefixes, a_pos, b_pos):
    """The first item of the line set from the break at ``a_pos`` to the break
    at ``b_pos``: the discards after ``a_pos`` pruned, never past ``b_pos``
    (``post_line_break``, sec.879)."""
    return min(_break_start(prefixes, a_pos), b_pos)


# No background: a line holds its own material alone (\leftskip and
# \rightskip 0pt).
NO_BACKGROUND = Glue(0, 0, 0, 0)


def _line_measure(items, prefixes, a_pos, b_pos, background=NO_BACKGROUND):
    """``(natural, stretch, fil, shrink)`` sp the breaker charges the line
    from the break at ``a_pos`` to the break at ``b_pos``: from
    ``_break_start`` up to ``b_pos`` (whose glue or kern is discarded), and a
    penalty at ``b_pos``'s pre-break width (a hyphen) -- with the
    ``background`` every line holds (sec.827)."""
    pw, py, pf, pz, _kept = prefixes
    start = _break_start(prefixes, a_pos)
    natural = pw[b_pos] - pw[start] + background.width
    b_item = items[b_pos]
    if isinstance(b_item, Penalty):
        natural += b_item.width
    natural += _post_width(items, a_pos, b_pos)
    return (natural, py[b_pos] - py[start] + background.stretch,
            pf[b_pos] - pf[start] + background.fil,
            pz[b_pos] - pz[start] + background.shrink)


def _set_measure(items, prefixes, a_pos, b_pos, background=NO_BACKGROUND):
    """``(natural, stretch, fil, shrink)`` of the line as ``hpack`` sets it:
    its material from ``_line_start`` to ``b_pos``, the pre-break width and
    the ``background``."""
    pw, py, pf, pz, _kept = prefixes
    start = _line_start(prefixes, a_pos, b_pos)
    natural = pw[b_pos] - pw[start] + background.width
    b_item = items[b_pos]
    if isinstance(b_item, Penalty):
        natural += b_item.width
    natural += _post_width(items, a_pos, b_pos)
    return (natural, py[b_pos] - py[start] + background.stretch,
            pf[b_pos] - pf[start] + background.fil,
            pz[b_pos] - pz[start] + background.shrink)


def _post_width(items, a_pos, b_pos):
    """What the break at ``a_pos`` changes in the line from it to
    ``b_pos``: the penalty's ``post`` (a discretionary's post-break text in
    place of what it replaces), when the line holds that material -- 0 for
    the paragraph's start, a break that is no penalty, and a line that ends
    before its first box."""
    if a_pos < 0:
        return 0
    a_item = items[a_pos]
    if not isinstance(a_item, Penalty) or not a_item.post:
        return 0
    if b_pos <= a_pos + 1:
        return 0
    return a_item.post


def _badness_and_fit(shortfall, stretch, fil, shrink):
    """``(badness, fitness class)`` of a line short of its width by
    ``shortfall`` sp (negative: too long) with ``stretch`` / ``fil`` /
    ``shrink`` to spend (sec.852-853); a badness past ``inf_bad`` is an
    overfull line."""
    if shortfall > 0:
        if fil:
            return 0, DECENT_FIT
        if shortfall > 7230584 and stretch < 1663497:
            return INF_BAD, VERY_LOOSE_FIT
        b = badness(shortfall, stretch)
        if b > 12:
            return b, (VERY_LOOSE_FIT if b > 99 else LOOSE_FIT)
        return b, DECENT_FIT
    if -shortfall > shrink:
        return INF_BAD + 1, TIGHT_FIT
    b = badness(-shortfall, shrink)
    return b, (TIGHT_FIT if b > 12 else DECENT_FIT)


def _demerits(params, b, pi, hyphenated, previous_hyphenated, at_end,
              fit_class, previous_fit):
    """The demerits TeX charges a line (sec.859), given its badness ``b``,
    the break's penalty ``pi``, whether this break and the one before are
    discretionaries (the paragraph's end, ``at_end``, counts as one: a
    hyphenated line before the last costs ``final_hyphen_demerits``), and
    the two fitness classes."""
    d = params.line_penalty + b
    d = 100000000 if abs(d) >= 10000 else d * d
    if pi != 0:
        if pi > 0:
            d += pi * pi
        elif pi > EJECT_PENALTY:
            d -= pi * pi
    if hyphenated and previous_hyphenated:
        d += (params.final_hyphen_demerits if at_end
              else params.double_hyphen_demerits)
    if abs(fit_class - previous_fit) > 1:
        d += params.adj_demerits
    return d


_Active = namedtuple("_Active", (
    "position",       # index in items of this breakpoint (-1 == paragraph start)
    "line",           # how many lines end at or before this breakpoint
    "fitness",        # fitness class of that line
    "demerits",       # total demerits of the best path to here
    "previous",       # the _Active this one extends (None at the start)
    "hyphenated",     # whether the line ending here ended at a discretionary
    "begins",         # number of the line BEGINNING here (TeX's line_number)
), defaults=(1,))

# TeX's max_halfword as the walk compares line numbers with it (sec.835):
# the number past every node's (the end of the active list), and the group
# of the lines past the shape's ``easy_line`` one below it.
_PAST_LINES = 1 << 62
_EASY_GROUP = _PAST_LINES - 1


def _break_pass_steps(items, line_width, params, threshold, hyphenating,
                      final_pass, emergency_stretch=0,
                      background=NO_BACKGROUND):
    """One pass of TeX's line breaking at ``threshold`` (sec.863-873):
    ``hyphenating`` -- the hyphenation's discretionaries are breakpoints;
    ``final_pass`` -- the last resort's artificial demerits apply, so the
    pass cannot fail; ``emergency_stretch`` is added to every line's finite
    stretch (the third pass); every line holds the ``background`` besides
    its own material.  ``line_width``: the width of every line, or the
    paragraph's ``ParShape``.  Returns the chosen chain's end node, or None
    when no feasible set of breaks reaches the paragraph's end.  A step
    generator (monolith_core.resumable): it pauses every ITEM_STRIDE items
    of each of its walks.

    The active nodes stand in the order of the number of the line beginning
    at each (sec.819, 835): a run of nodes of one number is a group while
    that number is at most the shape's ``easy_line`` (its last line but
    one), and the nodes past it are one group, their lines all of one
    width.  Walking the nodes at a breakpoint, leaving a group makes the
    group's best breaks new nodes, ahead of the next group's -- save that
    the ``easy_line`` group's wait for the group past it, the two then
    compared as one (the lines they begin are past ``easy_line``)."""
    n = len(items)
    shape = _as_shape(line_width)
    easy_line = len(shape.widths) - 1
    second_width = shape.widths[-1]
    prefixes = yield from _prefixes_steps(items)
    active = [_Active(position=-1, line=0, fitness=DECENT_FIT, demerits=0,
                      previous=None, hyphenated=False, begins=1)]
    for lo in range(0, n, ITEM_STRIDE):
        if lo:
            yield
        for b_pos in range(lo, min(n, lo + ITEM_STRIDE)):
            legal, pi, hyphenated = _legal_breakpoint(items, b_pos,
                                                      hyphenating)
            if not legal:
                continue
            at_end = b_pos == n - 1
            if at_end:
                # The paragraph's end: try_break(eject_penalty, hyphenated).
                pi, hyphenated = EJECT_PENALTY, True
            if pi <= EJECT_PENALTY:
                pi = EJECT_PENALTY
            forced = pi == EJECT_PENALTY
            b_item = items[b_pos]
            minimal = [AWFUL_BAD] * 4
            best = [None] * 4
            minimum_demerits = AWFUL_BAD
            # The active list after this breakpoint, in order: the nodes
            # that stay and the new ones, each group's ahead of the next.
            listed = []
            old_l = 0
            width = second_width
            last = len(active) - 1
            for index in range(last + 2):
                r = active[index] if index <= last else None
                l = r.begins if r is not None else _PAST_LINES
                if l > old_l:
                    # Leaving a group (sec.835): its best breaks become new
                    # nodes here -- the easy_line group's only once no node
                    # past it is left.
                    if minimum_demerits < AWFUL_BAD and (
                            old_l != easy_line or r is None):
                        limit = minimum_demerits + abs(params.adj_demerits)
                        if (abs(params.adj_demerits)
                                >= AWFUL_BAD - minimum_demerits):
                            limit = AWFUL_BAD - 1
                        for fit_class in (VERY_LOOSE_FIT, LOOSE_FIT,
                                          DECENT_FIT, TIGHT_FIT):
                            if minimal[fit_class] <= limit:
                                q = best[fit_class]
                                listed.append(_Active(
                                    position=b_pos, line=q.line + 1,
                                    fitness=fit_class,
                                    demerits=minimal[fit_class],
                                    previous=q, hyphenated=hyphenated,
                                    begins=_shape_next(shape, q.begins,
                                                       forced)))
                            minimal[fit_class] = AWFUL_BAD
                        minimum_demerits = AWFUL_BAD
                    if r is None:
                        break
                    if l > easy_line:
                        width = second_width
                        old_l = _EASY_GROUP
                    else:
                        old_l = l
                        width = _shape_width(shape, l)
                if not _allows(b_item, width):
                    # No breakpoint for a line this wide: the node stands,
                    # untried.
                    listed.append(r)
                    continue
                natural, stretch, fil, shrink = _line_measure(
                    items, prefixes, r.position, b_pos, background)
                b, fit_class = _badness_and_fit(
                    width - natural, stretch + emergency_stretch, fil,
                    shrink)
                artificial = False
                if b > INF_BAD or forced:
                    # The last resort (sec.854): the final pass, nothing
                    # feasible yet, and this node the only one listed.
                    if (final_pass and minimum_demerits == AWFUL_BAD
                            and index == last and not listed):
                        artificial = True
                    elif b > threshold:
                        continue                    # deactivated
                    stays = False
                else:
                    if b > threshold:
                        listed.append(r)
                        continue
                    stays = True
                if artificial:
                    d = 0
                else:
                    d = _demerits(params, b, pi, hyphenated, r.hyphenated,
                                  at_end, fit_class, r.fitness)
                d += r.demerits
                if d <= minimal[fit_class]:
                    minimal[fit_class] = d
                    best[fit_class] = r
                    if d < minimum_demerits:
                        minimum_demerits = d
                if stays:
                    listed.append(r)
            active = listed
            if not active:
                return None
    end_nodes = [a for a in active if a.position == n - 1]
    best_end = None
    for node in end_nodes:
        if best_end is None or node.demerits < best_end.demerits:
            best_end = node
    return best_end


def _chain_to_breaks(end):
    """The chosen breakpoints, paragraph start -> end, as a list of item indices
    (each the position where a line ends)."""
    out = []
    node = end
    while node is not None and node.position >= 0:
        out.append(node.position)
        node = node.previous
    out.reverse()
    return out


def _chain_to_numbers(end):
    """The number of each line of the chosen chain, paragraph start -> end:
    the line beginning at the break before it (TeX's line_number)."""
    out = []
    node = end
    while node is not None and node.position >= 0:
        out.append(node.previous.begins)
        node = node.previous
    out.reverse()
    return out


def break_paragraph(items, line_width, params=DEFAULT_PARAMS,
                    background=NO_BACKGROUND):
    """Choose the optimal breakpoints for ``items`` (a horizontal list of
    ``Box`` / ``Glue`` / ``Kern`` / ``Penalty`` in scaled points, ending with
    the paragraph's forced break) at ``line_width`` sp, every line holding
    the ``background`` glue besides its own material (TeX's \\leftskip
    plus \\rightskip), running TeX's passes (sec.863), and set each line's
    glue.  Returns ``(break_positions, lines)``: the item indices at which
    lines end, and per line ``(start, end, ratio, fil)`` -- its first item,
    its break, its glue-set ratio (> 0 stretched, < 0 shrunk; the
    background's glue set at it too) and whether the ratio sets its fil
    glue (the finite glue then stays natural).  Runs break_paragraph_steps
    to its end."""
    return drive(break_paragraph_steps(items, line_width, params,
                                       background))


def break_paragraph_steps(items, line_width, params=DEFAULT_PARAMS,
                          background=NO_BACKGROUND):
    """``break_paragraph`` as a step generator (monolith_core.resumable): the
    same passes, pausing inside each; its value is ``(break_positions,
    lines)``."""
    breaks, lines, _numbers = yield from _break_steps(
        items, int(line_width), params, background)
    return breaks, lines


def break_paragraph_shaped_steps(items, shape, params=DEFAULT_PARAMS,
                                 background=NO_BACKGROUND, loose=None):
    """``break_paragraph_steps`` for a paragraph of the ``ParShape``
    ``shape`` (TeX's \\parshape): each line broken and set at its own
    width.  Its value is ``(break_positions, lines, numbers)``: besides the
    two ``break_paragraph`` gives, the number of each line in the shape
    (from 1).  ``loose``: None, or the parameters (``sloppy_params``) the
    paragraph is broken under when ``params`` leave a line overfull (see
    the module docstring) -- a paragraph wrapped around a float."""
    if not isinstance(shape, ParShape) or not shape.widths:
        raise ValueError("break_paragraph_shaped_steps: shape %r" % (shape,))
    result = yield from _break_steps(items, shape, params, background,
                                     loose)
    return result


def _overfull_steps(items, line_width, breaks, numbers, background):
    """Whether a line of the chain ending at ``breaks`` -- each its number
    in ``numbers`` -- is overfull: longer than its width (``line_width``,
    or of the ``ParShape``) by more than it can shrink, as the breaker
    measures it.  A step generator (monolith_core.resumable)."""
    shape = _as_shape(line_width)
    prefixes = yield from _prefixes_steps(items)
    prev = -1
    for k, b_pos in enumerate(breaks):
        if not k % LINE_STRIDE:
            yield
        natural, _stretch, _fil, shrink = _line_measure(
            items, prefixes, prev, b_pos, background)
        if natural - _shape_width(shape, numbers[k]) > shrink:
            return True
        prev = b_pos
    return False


def _passes_steps(items, line_width, params, background):
    """TeX's passes over ``items`` at ``line_width`` (a width, or a
    ``ParShape``) under ``params`` (sec.863): the chosen chain's end
    node."""
    end = None
    if params.pretolerance >= 0:
        end = yield from _break_pass_steps(
            items, line_width, params, params.pretolerance, False, False,
            background=background)
    if end is None:
        final = params.emergency_stretch <= 0
        end = yield from _break_pass_steps(
            items, line_width, params, params.tolerance, True, final,
            background=background)
        if end is None:
            end = yield from _break_pass_steps(
                items, line_width, params, params.tolerance, True, True,
                emergency_stretch=params.emergency_stretch,
                background=background)
    return end


def _break_steps(items, line_width, params, background, loose=None):
    """TeX's passes over ``items`` at ``line_width`` (a width, or a
    ``ParShape``) -- again under ``loose`` when it is given and they leave
    a line overfull -- the overfull last line wrapped and every line's
    glue set: ``(break_positions, lines, numbers)``."""
    end = yield from _passes_steps(items, line_width, params, background)
    breaks = _chain_to_breaks(end)
    numbers = _chain_to_numbers(end)
    if loose is not None:
        overfull = yield from _overfull_steps(items, line_width, breaks,
                                              numbers, background)
        if overfull:
            end = yield from _passes_steps(items, line_width, loose,
                                           background)
            breaks = _chain_to_breaks(end)
            numbers = _chain_to_numbers(end)
    last_line = numbers[-1] if numbers else 1
    wrapped = yield from _wrap_overfull_tail_steps(
        items, line_width, breaks, background, last_line)
    if len(wrapped) > len(breaks):
        # The pieces the last line was wrapped into, each the line after
        # the one before.
        numbers = numbers[:-1] + [last_line + k for k in range(
            len(wrapped) - len(breaks) + 1)]
    lines = yield from _lines_with_ratios_steps(items, line_width, wrapped,
                                                background, numbers)
    return wrapped, lines, numbers


def _last_box_index(items, lo, hi):
    """Index of the last ``Box`` in the half-open range ``[lo, hi)``, or -1 when
    the range holds no box (an all-glue/penalty run)."""
    j = hi - 1
    while j >= lo and not isinstance(items[j], Box):
        j -= 1
    return j if j >= lo else -1


def _wrap_overfull_tail_steps(items, line_width, breaks,
                              background=NO_BACKGROUND, last_line=1):
    """Wrap an overfull LAST line at legal breakpoints instead of letting it
    run past the column (Monolith's one departure from TeX, see the module
    docstring).  A line is overfull when it is longer than the column by more
    than it can shrink.  The span is split at the last legal breakpoint whose
    leading segment still fits the column (its shrink spent, as the passes
    would judge it) and after which a box still remains, the overflowing tail
    dropped to its own line; repeated until the final segment fits, or no
    breakpoint keeps a segment within the column (a lone glyph wider than the
    column, which the giant-word break-anywhere otherwise pre-empts) -- then
    the break set is returned as it stands.  A step generator
    (monolith_core.resumable).  Every line holds the ``background``.
    ``line_width``: the width of every line, or the paragraph's
    ``ParShape`` -- the last line its line ``last_line``, each piece it is
    wrapped into the line after the one before."""
    if not breaks:
        return breaks
    shape = _as_shape(line_width)
    prefixes = yield from _prefixes_steps(items)
    last_end = breaks[-1]
    prev = breaks[-2] if len(breaks) >= 2 else -1

    def piece_width(k):
        # The width of the k-th piece (from 0) the last line is set in.
        return _shape_width(shape, last_line + k)

    def overfull(a_pos, k):
        natural, _stretch, _fil, shrink = _line_measure(
            items, prefixes, a_pos, last_end, background)
        return natural - piece_width(k) > shrink

    if not overfull(prev, 0):
        return breaks
    last_box = _last_box_index(items, prev + 1, last_end)
    inserted = []
    seg_start = prev
    last_fit = -1
    i = prev + 1
    walked = 0
    while i < last_end:
        walked += 1
        if not walked % ITEM_STRIDE:
            yield
        width = piece_width(len(inserted))
        if (_legal_breakpoint(items, i, True)[0]
                and _allows(items[i], width)):
            natural, _stretch, _fil, shrink = _line_measure(
                items, prefixes, seg_start, i, background)
            if natural - width <= shrink and last_box > i:
                last_fit = i
            elif last_fit > seg_start:
                inserted.append(last_fit)
                seg_start = last_fit
                last_fit = -1
                continue
        i += 1
    if overfull(seg_start, len(inserted)) and last_fit > seg_start:
        inserted.append(last_fit)
    if not inserted:
        return breaks
    return breaks[:-1] + inserted + [last_end]


def _lines_with_ratios_steps(items, line_width, breaks,
                             background=NO_BACKGROUND, numbers=None):
    """For each chosen line, ``(start, end, ratio, fil)`` as ``hpack`` sets
    it (sec.656-664), the ``background`` held in it: a line short of its
    width stretches its fil glue when it holds any (``fil`` True; the finite
    glue stays natural), else its finite glue -- an underfull line with none
    stays natural; a line too long shrinks its finite glue, by at most all
    of it (``ratio`` -1).  ``line_width``: the width of every line, or the
    paragraph's ``ParShape``, each line set at the width of its number in
    ``numbers`` (the lines numbered from 1 in order when None).  A step
    generator (monolith_core.resumable)."""
    shape = _as_shape(line_width)
    prefixes = yield from _prefixes_steps(items)
    lines = []
    prev = -1
    for k, b_pos in enumerate(breaks):
        if not k % LINE_STRIDE:
            yield
        natural, stretch, fil, shrink = _set_measure(items, prefixes, prev,
                                                     b_pos, background)
        shortfall = _shape_width(
            shape, numbers[k] if numbers is not None else k + 1) - natural
        on_fil = False
        if shortfall > 0:
            if fil:
                ratio = shortfall / float(fil)
                on_fil = True
            else:
                ratio = shortfall / float(stretch) if stretch > 0 else 0.0
        elif shortfall < 0:
            ratio = shortfall / float(shrink) if shrink > 0 else 0.0
            if ratio < -1.0:
                ratio = -1.0
        else:
            ratio = 0.0
        lines.append((_line_start(prefixes, prev, b_pos), b_pos, ratio,
                      on_fil))
        prev = b_pos
    return lines


__all__ = (
    "Box", "Glue", "Kern", "Penalty",
    "INF_PENALTY", "EJECT_PENALTY", "INF_BAD", "AWFUL_BAD",
    "VERY_LOOSE_FIT", "LOOSE_FIT", "DECENT_FIT", "TIGHT_FIT",
    "TexParams", "DEFAULT_PARAMS", "NO_BACKGROUND", "ParShape",
    "badness", "break_paragraph", "break_paragraph_steps",
    "break_paragraph_shaped_steps", "sloppy_params",
)
