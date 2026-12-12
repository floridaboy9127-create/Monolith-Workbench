# -*- coding: utf-8 -*-
r"""monolith_core.url_breaks -- the list url.sty sets a URL's characters in.

url.sty's ``\url`` and ``\path`` -- and hyperref's ``\url`` and
``\nolinkurl``, which hand their text to url.sty's ``\Url`` -- set their
argument's characters as a formula in the text font
(``\Url@FormatString``: ``$\fam\z@ \textfont\z@\font ...$``), each character
a math character of the class url.sty's lists give it
(``\Url@MathSetup``):

- ``\UrlBreaks`` -- ``. @ \ / ! _ | ; > ] ) , ? & ' + = #`` -- binary
  operations, and ``%`` (``\Url@percent``: ``\mathbin{\mathchar`\%}``,
  which TeX makes an operation whose nucleus is the character itself,
  sec.1186 -- and which, at the end of a line of the source, sets nothing:
  ``\@ifnextchar^^M{\@gobble}``, the reader's to drop);
- ``\UrlBigBreaks`` -- ``:``, and ``-`` under the package's ``hyphens``
  option -- relations;
- ``\UrlNoBreaks`` -- ``( [ { <`` -- openings;
- every other character ordinary.

In the formula ``\medmuskip``, ``\thickmuskip`` and ``\thinmuskip`` are
``0mu`` (no width between atoms), ``\binoppenalty`` is
``\UrlBreakPenalty`` and ``\relpenalty`` ``\UrlBigBreakPenalty`` (the
kernel's 700 and 500, as url.sty reads them when it is loaded:
``math_spacing``'s), and each character of the kernel's
``\verbatim@nolig@list`` -- `` ` < > , ' - `` -- is set with an empty
subscript (``\set@mathnolig``: ``\mathchar..\sb{\/}``), so that no
ligature or kern begins at it (one may still end at it: the character before
it, joining it, takes its subscript with it).  A space of the argument is a
space token, which a formula ignores, unless the package's ``obeyspaces``
option keeps it: then it is ``\Url@space`` -- ``\penalty\Url@sppen\ `` --
as a line end of the source is too (an active ``^^M``, ``\Url@space``
without the ``\ `` when ``obeyspaces`` is not given).  ``\Url@sppen`` is
10000, ``\UrlBreakPenalty`` under the ``spaces`` option.  The encoding is
T1's (``\Url@T1encSpecials`` remaps no ASCII character).  A line end that
stands before the argument's first character is ``\Url@space``'s penalty
at the formula's start, before its first box.

xurl.sty adds every ASCII letter and digit to ``\UrlBreaks`` (its ``:``,
already a relation of ``\UrlBigBreaks``, stays one: url.sty assigns the
relations after the operations) and sets ``\Urlmuskip`` -- the
``\medmuskip`` url.sty's ``\Url@MathSetup`` sets, and the
``\thickmuskip`` it copies from it (``\thinmuskip`` is ``0mu``) -- to
``0mu plus 1mu`` (:data:`XURL_MUSKIP`): glue of no width that stretches,
where TeX's table spaces two atoms by the medium or the thick space.

TeX sets the formula (tex.web sec.726-767): a binary operation after
nothing, an operation, a relation or an opening, or before a relation, or
ending the formula, is ordinary (sec.728-729); an ordinary character
followed by a character of its font forms ligatures and kerns with it
(``make_ord``, sec.752) and, a text font's character in mid-word, takes no
italic correction (sec.755); every other character -- an operation, a
relation, an opening, the last -- takes its italic correction, unless it has
a subscript; a subscript's box has ``\scriptspace`` after it (sec.756); and
after an operation or a relation, unless the formula ends there or a
relation or a penalty follows, TeX puts its penalty (sec.767): where a line
may break.  Nowhere else: a formula breaks at a penalty only (its glue is
no breakpoint, sec.866) and is never hyphenated.

A glyph states that it is a URL's character in its ``url`` (``URL_*``
flags); the formula a run of them makes is read from the glyphs, so a
glyph typed into one, or one taken out, leaves the rest set as TeX sets
what remains.

CONSTITUTIONAL ROLE
-------------------
- DECOUPLING: pure ``monolith_core``, Qt-free, no I/O; it reads a glyph's
  ``char`` and ``url`` only.
- NO DUPLICATE LOGIC: the one home of url.sty's list; the atom classes and
  the operation and relation penalties are ``math_spacing``'s, the infinite
  penalty ``line_break``'s.
- NO PROTECTED SURFACE: defines none of the nine protected classes.
"""

from collections import namedtuple

from .line_break import INF_PENALTY
from .math_spacing import (BIN, BIN_OP_PENALTY, MED_MU, OPEN, ORD, REL,
                           REL_PENALTY, THICK_MU, mu_glue_sp, space_magnitude,
                           symbol_quad_pt)

# A glyph's ``url`` flags.  URL_TEXT: it is a character of a url.sty
# formula (every other flag needs it); URL_FIRST: it begins its formula (the
# glyph before it, a URL's character too, ends another); URL_HYPHENS: the
# package's ``hyphens`` option is in force (``-`` a relation); URL_SPACES:
# its ``spaces`` option (\Url@sppen \UrlBreakPenalty); URL_LINE_END: the
# source's line ends after the character, \Url@space's penalty after it (no
# glue: ``obeyspaces`` makes the line end a space, a glyph of its own).
# URL_XURL: xurl.sty is loaded (its \UrlBreaks and \Urlmuskip);
# URL_LINE_START: the source's line ends before the character, the first of
# its formula -- \Url@space's penalty before its box.
URL_TEXT = 1
URL_FIRST = 2
URL_HYPHENS = 4
URL_SPACES = 8
URL_LINE_END = 16
URL_XURL = 32
URL_LINE_START = 64
URL_FLAGS = (URL_TEXT | URL_FIRST | URL_HYPHENS | URL_SPACES | URL_LINE_END
             | URL_XURL | URL_LINE_START)

# \UrlBreaks, \UrlBigBreaks (without the hyphens option's ``-``),
# \UrlNoBreaks; ``%`` is \Url@percent's operation.
BREAKS = frozenset(".@\\/!_|;>]),?&'+=#")
BIG_BREAKS = frozenset(":")
NO_BREAKS = frozenset("([{<")
PERCENT = "%"
# The kernel's \verbatim@nolig@list: each set with an empty subscript.
NO_LIGATURES = frozenset("`<>,'-")
# What xurl.sty's \UrlBreaks adds to url.sty's: the ASCII letters and
# digits; and its \Urlmuskip, (width, stretch, shrink) in mu.
XURL_BREAKS = frozenset("abcdefghijklmnopqrstuvwxyz"
                        "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
XURL_MUSKIP = (0, 1, 0)

# What TeX's list holds for a URL's glyph:
# - ``penalty``: the penalty after the character's box -- an operation's or
#   a relation's (sec.767), or \Url@space's for a line end after it -- or
#   None for none;
# - ``joins``: whether ``make_ord`` goes on from the character to the next
#   (its ligatures and kerns: the two characters one font's);
# - ``script_space``: whether \scriptspace follows its box (an empty
#   subscript's: math_spacing.SCRIPT_SPACE_SP);
# - ``italic``: whether its italic correction follows it;
# - ``space_penalty``: for a space (``obeyspaces``), the penalty before its
#   glue (\Url@sppen); None for a character;
# - ``glue``: whether \Urlmuskip's glue stands before the character's box
#   (sec.766: the medium or thick space TeX's table puts between the noad
#   before it and it), xurl's (:data:`XURL_MUSKIP`) -- url.sty's own
#   \Urlmuskip, 0mu, sets nothing;
# - ``before``: the penalty before the character's box, \Url@space's for a
#   line end of the source before the formula's first character; None for
#   none.
UrlAtom = namedtuple("UrlAtom", ("penalty", "joins", "script_space",
                                 "italic", "space_penalty", "glue",
                                 "before"),
                     defaults=(False, None))


def url_flags(value):
    """``value`` as a glyph's ``url`` flags: an int of URL_FLAGS that holds
    URL_TEXT, else 0 (a glyph that is no URL's character)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    if value < 0 or value & ~URL_FLAGS or not value & URL_TEXT:
        return 0
    return value


def is_url(glyph):
    """Whether ``glyph`` is a URL's character (``url`` holds URL_TEXT)."""
    return bool(getattr(glyph, "url", 0) & URL_TEXT)


def char_class(char, flags):
    """The class url.sty gives ``char`` in a formula whose glyph's ``url``
    is ``flags``: BIN, REL, OPEN or ORD (math_spacing's)."""
    if char == PERCENT or char in BREAKS or (
            flags & URL_XURL and char in XURL_BREAKS):
        return BIN
    if char in BIG_BREAKS or (char == "-" and flags & URL_HYPHENS):
        return REL
    if char in NO_BREAKS:
        return OPEN
    return ORD


def space_penalty(flags):
    """\\Url@sppen for a glyph whose ``url`` is ``flags``."""
    return BIN_OP_PENALTY if flags & URL_SPACES else INF_PENALTY


def muskip_glue_sp(size_pt):
    """xurl's \\Urlmuskip (:data:`XURL_MUSKIP`) in a URL set at
    ``size_pt``, as ``(width, stretch, shrink)`` scaled points: its mu the
    math symbol font's quad at that size (math_spacing.symbol_quad_pt, the
    \\textfont2 LaTeX's math setup selects for it) over 18
    (math_spacing.mu_glue_sp)."""
    quad_sp = int(round(symbol_quad_pt(size_pt) * 65536))
    return mu_glue_sp(XURL_MUSKIP, quad_sp)


def breaks_before(glyph):
    """Whether a line may break before the URL glyph ``glyph``: \\Url@space's
    penalty at its formula's start, for a line end of the source before it
    (URL_LINE_START), below INF_PENALTY."""
    flags = getattr(glyph, "url", 0)
    return bool(flags & URL_TEXT and flags & URL_LINE_START
                and space_penalty(flags) < INF_PENALTY)


class _Run:
    """The glyphs around one: ``before`` (the glyphs standing before
    ``glyphs``, in order), ``glyphs``, ``after`` (those after them), read as
    one sequence by position (``before``'s at negative ones)."""

    __slots__ = ("before", "glyphs", "after", "low", "high")

    def __init__(self, glyphs, before, after):
        self.before = before
        self.glyphs = glyphs
        self.after = after
        self.low = -len(before)
        self.high = len(glyphs) + len(after)

    def at(self, position):
        if position < 0:
            return self.before[len(self.before) + position]
        if position < len(self.glyphs):
            return self.glyphs[position]
        return self.after[position - len(self.glyphs)]

    def previous(self, position):
        """The glyph before ``position`` in its formula (a URL's character
        not beginning one), or None."""
        if position - 1 < self.low or (
                getattr(self.at(position), "url", 0) & URL_FIRST):
            return None
        g = self.at(position - 1)
        return position - 1 if is_url(g) else None

    def next(self, position):
        """The glyph after ``position`` in its formula, or None."""
        if position + 1 >= self.high:
            return None
        g = self.at(position + 1)
        if not is_url(g) or getattr(g, "url", 0) & URL_FIRST:
            return None
        return position + 1

    def noad(self, position):
        """Whether the glyph at ``position`` is a noad (a character, not a
        space's penalty and glue)."""
        return self.at(position).char != " "

    def previous_noad(self, position):
        p = self.previous(position)
        while p is not None and not self.noad(p):
            p = self.previous(p)
        return p

    def next_noad(self, position):
        n = self.next(position)
        while n is not None and not self.noad(n):
            n = self.next(n)
        return n

    def raw(self, position):
        g = self.at(position)
        return char_class(g.char, getattr(g, "url", 0))


def _processed(run, position):
    """The class TeX's first pass gives the noad at ``position`` when it
    reaches it (sec.728): a binary operation after nothing, an operation, a
    relation or an opening is ordinary."""
    if run.raw(position) != BIN:
        return run.raw(position)
    chain = [position]
    p = run.previous_noad(position)
    while p is not None and run.raw(p) == BIN:
        chain.append(p)
        p = run.previous_noad(p)
    # The noad before the chain of operations: none (TeX's r_type starts as
    # an operator's), or an ordinary character, a relation or an opening,
    # which keep their class.
    kind = ORD if p is None or run.raw(p) != ORD else BIN
    for _q in range(len(chain) - 1):
        kind = BIN if kind == ORD else ORD
    return kind


def _final(run, position):
    """The class the noad at ``position`` has once TeX's first pass is done
    (sec.729): a binary operation before a relation, or ending the formula,
    is ordinary."""
    kind = _processed(run, position)
    if kind != BIN:
        return kind
    n = run.next_noad(position)
    if n is None or run.raw(n) == REL:
        return ORD
    return kind


def _joins(run, position):
    """Whether make_ord goes on from the noad at ``position`` to the next
    (sec.752): it is ordinary when TeX reaches it and has no subscript, and
    the next node is a noad -- every one's nucleus a character of the font
    (``%``'s too, sec.1186), a subscript of its own no hindrance."""
    g = run.at(position)
    if g.char in NO_LIGATURES:
        return False
    if _processed(run, position) != ORD:
        return False
    if getattr(g, "url", 0) & URL_LINE_END:
        return False
    n = run.next(position)
    return n is not None and run.noad(n)


def url_atom(glyphs, index, before=(), after=()):
    """The UrlAtom of ``glyphs[index]``, or None when it is no URL's
    character.  ``before`` and ``after`` are the glyphs standing before and
    after ``glyphs`` (a paragraph's text on the page before, and on the
    page after), read where its formula runs on into them."""
    g = glyphs[index]
    if not is_url(g):
        return None
    flags = getattr(g, "url", 0)
    if g.char == " ":
        return UrlAtom(None, False, False, False, space_penalty(flags))
    run = _Run(glyphs, before, after)
    joins = _joins(run, index)
    script_space = g.char in NO_LIGATURES
    italic = not joins and not script_space
    penalty = None
    kind = _final(run, index)
    if flags & URL_LINE_END:
        penalty = space_penalty(flags)
    else:
        n = run.next(index)
        if (kind in (BIN, REL) and n is not None and run.noad(n)
                and run.raw(n) != REL):
            penalty = BIN_OP_PENALTY if kind == BIN else REL_PENALTY
    glue = False
    if flags & URL_XURL:
        p = run.previous_noad(index)
        glue = p is not None and space_magnitude(
            _final(run, p), kind) in (MED_MU, THICK_MU)
    starts = (flags & URL_LINE_START and run.previous(index) is None)
    return UrlAtom(penalty, joins, script_space, italic, None, glue,
                   space_penalty(flags) if starts else None)


def breaks_at(atom):
    """Whether a line may break at the URL glyph whose UrlAtom is ``atom``:
    at the penalty after a character, or a space's before its glue -- one
    below INF_PENALTY."""
    penalty = (atom.space_penalty if atom.space_penalty is not None
               else atom.penalty)
    return penalty is not None and penalty < INF_PENALTY


__all__ = ("URL_TEXT", "URL_FIRST", "URL_HYPHENS", "URL_SPACES",
           "URL_LINE_END", "URL_XURL", "URL_LINE_START", "URL_FLAGS",
           "BREAKS", "BIG_BREAKS", "NO_BREAKS", "PERCENT", "NO_LIGATURES",
           "XURL_BREAKS", "XURL_MUSKIP", "UrlAtom",
           "url_flags", "is_url", "char_class", "space_penalty",
           "muskip_glue_sp", "breaks_before", "url_atom", "breaks_at")
