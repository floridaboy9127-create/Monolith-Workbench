# -*- coding: utf-8 -*-
r"""monolith_core.page_builder -- TeX's page builder: where a page breaks.

TeX does not end a page at the first line that does not fit.  Its page
builder (tex.web sec.980-1028) weighs every legal breakpoint the page
reaches -- a penalty, or glue that follows a box -- by its COST, and when
the page can take no more (a breakpoint whose cost is ``awful_bad``: the
page's content past its goal by more than its glue can shrink, or a forced
break) it ends the page at the least costly breakpoint seen, the later one
on a tie.  A breakpoint's cost is the page's badness there -- how far its
glue must stretch to fill the page, or shrink to fit it -- plus the penalty
of the break and the penalties the page's insertions have run up
(sec.1005):

    if pi <= eject_penalty:  c = pi
    elif b < inf_bad:        c = b + pi + insert_penalties
    else:                    c = deplorable
    (b == awful_bad):        c = awful_bad
    insert_penalties >= 10000: c = awful_bad

with ``b`` the badness of the page's natural height against its goal
(sec.1007): 0 when its glue holds infinite stretch, else ``badness`` of the
shortfall against the finite stretch; past the goal, ``badness`` of the
excess against the shrink, ``awful_bad`` beyond it.  A breakpoint whose
penalty is at least ``inf_penalty`` is no breakpoint.

The penalties between the lines of a paragraph are the ones TeX's line
breaker puts there (sec.890): ``\interlinepenalty``, and ``\clubpenalty``
after a paragraph's first line, ``\widowpenalty`` (``\displaywidowpenalty``
when the paragraph's lines end at a display) before its last, and
``\brokenpenalty`` after a line that ends at a discretionary (a hyphen).
LaTeX sets them (latex.ltx): 150, 150, 50 and 100, the interline 0; a
footnote's lines are set with ``\interfootnotelinepenalty``, 100.

The page builder is told the page's numbers -- its goal, its natural height
at each breakpoint, its glue's stretch and shrink, the penalties -- by its
caller, which knows the page (layout.FlowEngine); this module only weighs
them, in TeX's own integer arithmetic (scaled points).

CONSTITUTIONAL ROLE
-------------------
- DECOUPLING: pure ``monolith_core``, Qt-free, no I/O.
- NO DUPLICATE LOGIC: the one home of TeX's page-break cost and of the
  penalties a paragraph's lines are separated by; tex.web's constants and
  ``badness`` it takes from ``line_break`` (and offers on, for its callers).
- NO PROTECTED SURFACE: defines none of the nine protected classes.
"""

from collections import namedtuple

# tex.web's constants (sec.108, sec.157, sec.833) and badness (sec.108) are
# the line breaker's own (line_break), the one home of both; the page
# builder adds |deplorable| (sec.974).
from monolith_core.line_break import (
    AWFUL_BAD, EJECT_PENALTY, INF_BAD, INF_PENALTY, badness)

DEPLORABLE = 100000         # |deplorable|: worse than inf_bad, not awful

# The penalties LaTeX's kernel sets (latex.ltx): \clubpenalty,
# \widowpenalty, \displaywidowpenalty, \brokenpenalty; \interlinepenalty
# keeps INITEX's 0; \interfootnotelinepenalty is a footnote's own.
CLUB_PENALTY = 150
WIDOW_PENALTY = 150
DISPLAY_WIDOW_PENALTY = 50
BROKEN_PENALTY = 100
INTERLINE_PENALTY = 0
INTERFOOTNOTELINE_PENALTY = 100
# The \floatingpenalty a footnote's insertion carries (\@footnotetext:
# \floatingpenalty\@MM): what a note held over behind a split one adds to
# the page's insert_penalties (sec.1008).
FOOTNOTE_FLOATING_PENALTY = 10000

# The penalties a paragraph's lines are separated by (``line_penalty``).
LinePenalties = namedtuple(
    "LinePenalties",
    ("interline", "club", "widow", "display_widow", "broken"))

LATEX_LINE_PENALTIES = LinePenalties(
    INTERLINE_PENALTY, CLUB_PENALTY, WIDOW_PENALTY, DISPLAY_WIDOW_PENALTY,
    BROKEN_PENALTY)


def line_penalty(line, lines, disc_break, before_display, penalties):
    """The penalty TeX's line breaker puts after line ``line`` (1-based) of
    a paragraph's ``lines`` lines (sec.890) -- 0 when it puts none, the
    break then the interline glue's: ``penalties.interline``, with
    ``club`` after the first line, ``widow`` -- ``display_widow`` when the
    lines end at a display (``before_display``) -- before the last, and
    ``broken`` after a line ending at a discretionary (``disc_break``).
    ``line`` must stand before the last line."""
    if not 1 <= line < lines:
        raise ValueError("line_penalty: no break after line %r of %r"
                         % (line, lines))
    pen = penalties.interline
    if line == 1:
        pen += penalties.club
    if line + 1 == lines:
        pen += (penalties.display_widow if before_display
                else penalties.widow)
    if disc_break:
        pen += penalties.broken
    return pen


def page_badness(goal, total, stretch, infinite_stretch, shrink):
    """The badness of a page whose natural height is ``total`` against its
    ``goal``, its glue holding ``stretch`` finite stretch (and infinite
    stretch when ``infinite_stretch``) and ``shrink`` (sec.1007); scaled
    points.  ``AWFUL_BAD`` when it is past its goal by more than it can
    shrink."""
    goal = int(goal)
    total = int(total)
    if total < goal:
        if infinite_stretch:
            return 0
        return badness(goal - total, int(stretch))
    if total - goal > int(shrink):
        return AWFUL_BAD
    return badness(total - goal, int(shrink))


def break_cost(b, pi, insert_penalties):
    """The cost of a breakpoint of penalty ``pi`` on a page of badness ``b``
    whose insertions have run up ``insert_penalties`` (sec.1005); None for
    no breakpoint (``pi >= inf_penalty``)."""
    if pi >= INF_PENALTY:
        return None
    if b < AWFUL_BAD:
        if pi <= EJECT_PENALTY:
            c = pi
        elif b < INF_BAD:
            c = b + pi + insert_penalties
        else:
            c = DEPLORABLE
    else:
        c = b
    if insert_penalties >= 10000:
        c = AWFUL_BAD
    return c


class BestBreak:
    """The least costly breakpoint a page has reached (sec.1005: the later
    one on a tie), as the page builder keeps it: ``offer`` each breakpoint
    in order; ``best`` the caller's key of the best one, None before any;
    ``cost`` its cost.  An immutable step: ``offer`` returns the new
    state."""

    __slots__ = ("best", "cost")

    def __init__(self, best=None, cost=AWFUL_BAD):
        object.__setattr__(self, "best", best)
        object.__setattr__(self, "cost", cost)

    def __setattr__(self, name, value):
        raise AttributeError("BestBreak is immutable")

    def offer(self, key, cost):
        """The state after a breakpoint ``key`` of ``cost`` (None: no
        breakpoint) is reached."""
        if cost is None or cost > self.cost:
            return self
        return BestBreak(key, cost)

    def __eq__(self, other):
        return (isinstance(other, BestBreak) and self.best == other.best
                and self.cost == other.cost)

    def __hash__(self):
        return hash((self.best, self.cost))

    def __repr__(self):
        return "BestBreak(%r, %r)" % (self.best, self.cost)


__all__ = ("INF_BAD", "INF_PENALTY", "EJECT_PENALTY", "AWFUL_BAD",
           "DEPLORABLE", "CLUB_PENALTY", "WIDOW_PENALTY",
           "DISPLAY_WIDOW_PENALTY", "BROKEN_PENALTY", "INTERLINE_PENALTY",
           "INTERFOOTNOTELINE_PENALTY", "FOOTNOTE_FLOATING_PENALTY",
           "LinePenalties",
           "LATEX_LINE_PENALTIES", "badness", "line_penalty", "page_badness",
           "break_cost", "BestBreak")
