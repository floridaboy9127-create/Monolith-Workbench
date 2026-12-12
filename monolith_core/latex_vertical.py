# -*- coding: utf-8 -*-
r"""monolith_core.latex_vertical -- the vertical material LaTeX's macros set
between paragraphs, as the standard classes define them.

A LaTeX source never writes most of the space between its paragraphs: its
class's macros do -- ``\section``'s ``\@startsection`` adds a penalty and
glue before the heading and after it, a list's ``\@trivlist`` and ``\@item``
its ``\topsep``, ``\itemsep`` and ``\parsep``, ``\vspace`` its glue, every
paragraph its ``\parskip`` -- reading TeX's own state as they go: the glue
the vertical list ends with (``\lastskip``: ``\addvspace`` keeps the larger
of two skips, ``\addpenalty`` slips its penalty in before the last skip),
the flags the macros set for each other (``\if@nobreak`` after a heading,
``\if@newlist``, ``\if@inlabel``, ``\if@noskipsec``) and the registers each
environment sets in its group (``\parskip``, ``\topsep``, ``\@topsep``,
``\@topsepadd``, ``\@outerparskip``, ``\everypar``, ``\clubpenalty``).

:class:`LatexVertical` is that machine: each method a transcription of one
macro of latex.ltx (its 2023 paragraph hooks, ltpara.dtx, among them) or of
the standard classes (article.cls, report.cls, book.cls with size1X.clo /
bk1X.clo), its glue arithmetic TeX's own (vertical_list.add_glue,
negate_glue; widths compared as ``\ifdim`` compares them).  The importer
calls it in the order TeX meets the source -- a paragraph's start, its end,
a heading, a list's items, a ``\vspace`` -- and takes, at each paragraph's
start, the material the list holds since the box before it
(:meth:`LatexVertical.take`): a ``vertical_list.VerticalMaterial`` whose
items are the very nodes TeX's ``\showbox`` lists there, with the
``\clubpenalty`` and ``\interlinepenalty`` the paragraph is broken with.
What only the typesetting of the lines decides -- the depth of the line box
before (``\prevdepth``, which ``\addpenalty`` backs up over) and the
clearance of a display from the line before it -- stays symbolic in the
items (``DepthGlue``, ``DisplaySkip``) for the flow, which sets the lines,
to resolve.

The class's values are :class:`VerticalParams` -- for the standard classes
measured with pdflatex (latex_classes), made by :func:`class_params`.  A
source that redefines one of these macros, or a class whose macros differ,
is the importer's to report.

CONSTITUTIONAL ROLE
-------------------
- DECOUPLING: pure ``monolith_core``, Qt-free, no I/O; it knows LaTeX's
  vertical-mode macros and TeX's vertical list (vertical_list), never the
  IR, the document model or the flow.
- NO DUPLICATE LOGIC: the one home of LaTeX's vertical-mode macros; the
  glue arithmetic is vertical_list's, the class values latex_classes'.
- NO PROTECTED SURFACE: defines none of the nine protected classes.
"""

from collections import namedtuple

from .latex_classes import SKIP_SIZES
from .latex_geometry import scale_length, scan_factor
from .page_builder import EJECT_PENALTY, INF_PENALTY
from .vertical_list import (
    FIL, FILL, IGNORE_DEPTH, MAX_DIMEN, ZERO_GLUE, Box, DepthGlue,
    DisplaySkip, Glue, Penalty, PrevDepth, Rule, VerticalMaterial, Whatsit,
    add_glue, glue, negate_glue)

SP_PER_PT = 65536

# One list depth's skips (\@listi ... \@listiii): \topsep, \parsep,
# \itemsep, and the \partopsep the depth sets (None: it keeps the one in
# force).
ListSkips = namedtuple("ListSkips",
                       ("topsep", "parsep", "itemsep", "partopsep"))

# The display skips one size sets: \abovedisplayskip, \belowdisplayskip,
# \abovedisplayshortskip, \belowdisplayshortskip.
DisplaySkips = namedtuple("DisplaySkips",
                          ("above", "below", "above_short", "below_short"))

# A sectioning command's skips as its class's \@startsection gives them:
# before and after the heading, each ``(natural, stretch, shrink)`` with
# each part ``(factor, unit)`` -- ems or exes of the font in force -- or
# None for none.
SectionSpec = namedtuple("SectionSpec", ("level", "before", "after"))

# The standard classes' sectioning (article.cls, report.cls, book.cls --
# the same in each).
_SECTIONS = {
    "section": SectionSpec(1, (("-3.5", "ex"), ("-1", "ex"), ("-.2", "ex")),
                           (("2.3", "ex"), (".2", "ex"), None)),
    "subsection": SectionSpec(2, (("-3.25", "ex"), ("-1", "ex"),
                                  ("-.2", "ex")),
                              (("1.5", "ex"), (".2", "ex"), None)),
    "subsubsection": SectionSpec(3, (("-3.25", "ex"), ("-1", "ex"),
                                     ("-.2", "ex")),
                                 (("1.5", "ex"), (".2", "ex"), None)),
    "paragraph": SectionSpec(4, (("3.25", "ex"), ("1", "ex"), (".2", "ex")),
                             (("-1", "em"), None, None)),
    "subparagraph": SectionSpec(5, (("3.25", "ex"), ("1", "ex"),
                                    (".2", "ex")),
                                (("-1", "em"), None, None)),
}
SECTION_COMMANDS = frozenset(_SECTIONS)

# \everypar as LaTeX's macros set it: nothing; \@afterheading's; \@item's;
# \@xsect's for a run-in heading.
_EVERY_NONE = None
_EVERY_AFTERHEADING = "afterheading"
_EVERY_ITEM = "item"
_EVERY_RUNIN = "runin"

# What a display's line before it holds, as display_starts is told: text
# the flow sets (its width the flow's to measure); nothing at all (TeX's
# empty paragraph: \predisplaysize -\maxdimen); LaTeX's own \[ in vertical
# mode (\nointerlineskip and an empty box .6\linewidth wide).  Otherwise a
# width: the line of a paragraph begun for the display holding only that
# much (its indent box, an item's label).
LINE_TEXT = "text"
LINE_EMPTY = "empty"
LINE_BRACKET = "bracket"

# The display alignments (:meth:`LatexVertical.alignment_starts`): amsmath's
# align, gather, flalign and alignat (\displ@y@'s \vskip-\lineskiplimit
# after the skip above, \lineskiplimit \jot under its \openup), its
# multline (\interdisplaylinepenalty after the skip above) and LaTeX's own
# eqnarray (none).
ALIGN_AMS = "ams"
ALIGN_MULTLINE = "multline"
ALIGN_EQNARRAY = "eqnarray"


def _pt(text):
    """``text`` points (``"8"``, ``"-4.5"``) in scaled points, as TeX
    reads a decimal before ``pt``."""
    negative = text.startswith("-")
    value = scale_length(scan_factor(text.lstrip("-")), SP_PER_PT)
    return -value if negative else value


def pt_glue(width, stretch="0", shrink="0"):
    """A Glue of ``width plus stretch minus shrink`` points (decimal
    texts)."""
    return glue(_pt(width), _pt(stretch), _pt(shrink))


def _times(factor_text, length):
    """``factor_text`` (a decimal, possibly negative) times ``length``, as
    TeX scans ``<factor><unit>``."""
    negative = factor_text.startswith("-")
    value = scale_length(scan_factor(factor_text.lstrip("-")), length)
    return -value if negative else value


class VerticalParams:
    """What a document's class sets its vertical material by, in scaled
    points: ``parskip`` (\\parskip, a Glue), ``partopsep`` (the class's
    \\partopsep), ``lists`` -- size (SKIP_SIZES) -> the ListSkips of
    \\@listi -- and ``deeper``, the ListSkips of \\@listii and \\@listiii
    (the deeper depths set none); ``displays`` -- size -> DisplaySkips;
    the \\parindent; the body font's ``em`` and ``ex`` and its
    \\baselineskip; the class's
    penalties (\\@lowpenalty, \\@medpenalty, \\@highpenalty,
    \\@secpenalty) and the display penalties; ``chapters``: the class sets
    \\chapter and \\part as report and book do, on pages of their own;
    ``title_page``: \\maketitle sets the title on a page of its own
    (report's and book's default, the titlepage option); ``jot`` the
    class's \\jot; ``parskip_package``: parskip.sty's adjustments stand --
    \\@startsection's skip before a heading and \\@xsect's after it each
    less the \\parskip in force (its lists' skips are in ``lists`` and
    ``deeper``)."""

    __slots__ = ("parskip", "partopsep", "lists", "deeper", "displays",
                 "parindent", "em", "ex", "baselineskip", "chapters",
                 "title_page", "jot", "parskip_package",
                 "low_penalty", "med_penalty", "high_penalty",
                 "sec_penalty", "predisplay_penalty", "postdisplay_penalty")

    def __init__(self, parskip, partopsep, lists, deeper, displays,
                 parindent, em, ex, baselineskip, chapters=False,
                 title_page=False, jot=3 * SP_PER_PT, parskip_package=False,
                 low_penalty=51, med_penalty=151, high_penalty=301,
                 sec_penalty=-300, predisplay_penalty=INF_PENALTY,
                 postdisplay_penalty=0):
        self.parskip = parskip
        self.partopsep = partopsep
        self.lists = dict(lists)
        self.deeper = tuple(deeper)
        self.displays = dict(displays)
        self.parindent = parindent
        self.em = em
        self.ex = ex
        self.baselineskip = baselineskip
        self.chapters = bool(chapters)
        self.title_page = bool(title_page)
        self.jot = jot
        self.parskip_package = bool(parskip_package)
        self.low_penalty = low_penalty
        self.med_penalty = med_penalty
        self.high_penalty = high_penalty
        self.sec_penalty = sec_penalty
        self.predisplay_penalty = predisplay_penalty
        self.postdisplay_penalty = postdisplay_penalty

    def section_glue(self, spec_part, em=None, ex=None):
        """One of a sectioning command's skips (``SectionSpec.before`` /
        ``after``) as TeX scans it in the font in force -- its em and ex
        ``em`` / ``ex``, the body font's when None: a Glue."""
        em = self.em if em is None else em
        ex = self.ex if ex is None else ex
        values = []
        for part in spec_part:
            if part is None:
                values.append(0)
                continue
            factor_text, unit = part
            values.append(_times(factor_text, em if unit == "em" else ex))
        return glue(values[0], values[1], values[2])


def class_params(metrics, em, ex, parskip=None, parindent=None,
                 baselineskip=None, title_page=None, parskip_package=False):
    """The VerticalParams of a standard class (``metrics``: its
    latex_classes.ClassMetrics) -- every skip, list and display value the
    class sets, as measured -- with what the source sets in their stead:
    ``em`` and ``ex`` of its body font, its ``parskip`` (a Glue; None: the
    class's), ``parindent`` (scaled points; None: the class's), body
    ``baselineskip`` (None: the class's \\normalsize one) and whether
    \\maketitle sets a page of its own (``title_page``; None: the class's
    default, report's and book's).  ``parskip_package``: parskip.sty is
    loaded -- with a \\parskip above zero its \\@listI, \\@listii and
    \\@listiii (\\topsep and \\itemsep zero, \\parsep the \\parskip) and
    \\partopsep zero, and its patches of \\@startsection and \\@xsect."""
    def as_glue(parts):
        natural, stretch, shrink = parts
        return glue(natural, stretch, shrink)

    lists = {}
    displays = {}
    for size in SKIP_SIZES:
        topsep, parsep, itemsep = metrics.list_skips(size)
        lists[size] = ListSkips(as_glue(topsep), as_glue(parsep),
                                as_glue(itemsep), None)
        displays[size] = DisplaySkips(*(as_glue(value) for value in
                                        metrics.display_skips(size)))
    second, third = metrics.deeper_list_skips()
    deeper = (ListSkips(as_glue(second[0]), as_glue(second[1]),
                        as_glue(second[2]), None),
              ListSkips(as_glue(third[0]), as_glue(third[1]),
                        as_glue(third[2]), as_glue(third[3])))
    chapters = metrics.document_class in ("report", "book")
    parskip = as_glue(metrics.glue("parskip")) if parskip is None else parskip
    partopsep = as_glue(metrics.glue("partopsep"))
    if parskip_package and parskip.width > 0:
        # parskip.sty: \@listI (\let\@listi\@listI, which \small and
        # \footnotesize define anew), \@listii, \@listiii; \partopsep\z@.
        lists["normalsize"] = ListSkips(ZERO_GLUE, parskip, ZERO_GLUE, None)
        deeper = (ListSkips(ZERO_GLUE, parskip, ZERO_GLUE, None),
                  ListSkips(ZERO_GLUE, parskip, ZERO_GLUE, None))
        partopsep = ZERO_GLUE
    return VerticalParams(
        parskip=parskip,
        partopsep=partopsep,
        lists=lists, deeper=deeper, displays=displays,
        parindent=(metrics.length("parindent") if parindent is None
                   else parindent),
        em=em, ex=ex,
        baselineskip=(metrics.body()[1] if baselineskip is None
                      else baselineskip),
        chapters=chapters,
        title_page=chapters if title_page is None else bool(title_page),
        jot=metrics.length("jot"), parskip_package=parskip_package)


# The registers an environment's group holds (TeX restores them where the
# group ends): \parskip, the list skips in force (\topsep, \partopsep,
# \itemsep, \parsep), LaTeX's \@topsep, \@topsepadd and \@outerparskip,
# \everypar, \clubpenalty (None: the document's), the size whose list and
# display skips are in force, \if@noparitem and \if@noparlist.
_Locals = namedtuple("_Locals", (
    "parskip", "topsep", "partopsep", "itemsep", "parsep", "at_topsep",
    "at_topsepadd", "at_outerparskip", "everypar", "club", "skips",
    "noparitem", "noparlist"))


class LatexVertical:
    """LaTeX's vertical-mode macros over TeX's state (module docstring).
    ``params`` is the class's VerticalParams."""

    def __init__(self, params):
        self.params = params
        skips = params.lists["normalsize"]
        self.local = _Locals(
            parskip=params.parskip, topsep=skips.topsep,
            partopsep=params.partopsep, itemsep=skips.itemsep,
            parsep=skips.parsep, at_topsep=ZERO_GLUE,
            at_topsepadd=ZERO_GLUE, at_outerparskip=params.parskip,
            everypar=_EVERY_NONE, club=None, skips="normalsize",
            noparitem=False, noparlist=False)
        self.groups = []
        # The vertical list since the last paragraph's box, and what TeX
        # reads of it: \lastskip (the Glue the list ends with, None for
        # none) and whether TeX is in a paragraph (horizontal mode).
        self.items = []
        self.lastskip = None
        self.horizontal = False
        # The global flags (LaTeX sets them \global), \@listdepth.
        self.at_nobreak = False
        self.noskipsec = False
        self.inlabel = False
        self.newlist = False
        self.listdepth = 0
        # The \interlinepenalty the paragraph begun last is set with (a
        # heading's), and whether the display begun last took the normal
        # skips (True), the short ones (False) or the flow's choice (None).
        self.interline = None
        self.display_normal = None
        # Whether the page being built holds no box or rule yet (TeX's
        # page_contents empty: the document's start, after a forced break),
        # on which a \newpage breaks no page.
        self.page_empty = True

    # -- the state, for a conversion undone --------------------------------

    def snapshot(self):
        """The machine's whole state, for :meth:`restore`."""
        return (self.local, tuple(self.groups), tuple(self.items),
                self.lastskip, self.horizontal, self.at_nobreak,
                self.noskipsec, self.inlabel, self.newlist, self.listdepth,
                self.interline, self.display_normal, self.page_empty)

    def restore(self, state):
        """Put back the state :meth:`snapshot` returned."""
        (self.local, groups, items, self.lastskip, self.horizontal,
         self.at_nobreak, self.noskipsec, self.inlabel, self.newlist,
         self.listdepth, self.interline, self.display_normal,
         self.page_empty) = state
        self.groups = list(groups)
        self.items = list(items)

    # -- TeX's primitives ----------------------------------------------------

    def _set(self, **values):
        self.local = self.local._replace(**values)

    def begingroup(self):
        """TeX's group begins (an environment's ``\\begin``)."""
        self.groups.append(self.local)

    def endgroup(self):
        """The group ends: its local registers are restored."""
        if self.groups:
            self.local = self.groups.pop()

    def _append(self, item):
        self.items.append(item)
        kind = type(item)
        if kind in (Box, Rule):
            self.page_empty = False
        elif kind is Penalty and item.value <= EJECT_PENALTY:
            self.page_empty = True
        if kind is Glue:
            self.lastskip = item
        elif kind is not PrevDepth:
            # A DepthGlue's length is the flow's: no macro transcribed here
            # reads \lastskip after one (an \addpenalty's is always
            # followed by the skip it backs up over, a \newpage's by its
            # \vfil).
            self.lastskip = None

    def _lastskip(self):
        """\\lastskip: the glue the list ends with, ZERO_GLUE for none."""
        return self.lastskip if self.lastskip is not None else ZERO_GLUE

    def vskip(self, value):
        """TeX's ``\\vskip`` in vertical mode."""
        self._append(value)

    def penalty(self, value):
        """TeX's ``\\penalty`` in vertical mode."""
        self._append(Penalty(int(value)))

    def nobreak(self):
        """``\\nobreak``: ``\\penalty\\@M``."""
        self.penalty(INF_PENALTY)

    def whatsit(self):
        """A ``\\write`` (a heading's table-of-contents line, a
        ``\\label``): it sets nothing and ends ``\\lastskip``."""
        self._append(Whatsit())

    def nointerlineskip(self):
        """``\\nointerlineskip``: ``\\prevdepth -1000pt``."""
        self._append(PrevDepth(IGNORE_DEPTH))

    # -- paragraphs ----------------------------------------------------------

    def paragraph_starts(self):
        """TeX begins a paragraph (new_graf, sec.1091): ``\\parskip`` is
        added to the vertical list; then LaTeX's paragraph hook
        (ltpara.dtx) ends that empty paragraph and begins it again with
        ``\\parskip`` zero, adding a second, empty skip; then the
        ``\\everypar`` in force (:meth:`_everypar`).  In a paragraph
        already, nothing."""
        if self.horizontal:
            return
        self._append(self.local.parskip)
        self._append(ZERO_GLUE)
        self.horizontal = True
        self.page_empty = False
        self._everypar()

    def _everypar(self):
        """The ``\\everypar`` LaTeX's macros set, run at a paragraph's
        start: \\@afterheading's, \\@item's and \\@xsect's for a run-in
        heading set \\clubpenalty \\@M for the first paragraph after a
        heading (``\\if@nobreak``) -- or the run-in heading's own
        (``\\if@noskipsec``) -- and \\@clubpenalty, clearing themselves,
        for the next; \\@item's clears \\if@newlist and \\if@inlabel."""
        every = self.local.everypar
        if every is _EVERY_NONE:
            return
        if every == _EVERY_ITEM:
            self.newlist = False
            self.inlabel = False
        flag = self.noskipsec if every == _EVERY_RUNIN else self.at_nobreak
        if flag:
            if every == _EVERY_RUNIN:
                self.noskipsec = False
            else:
                self.at_nobreak = False
            self._set(club=INF_PENALTY)
        else:
            self._set(club=None, everypar=_EVERY_NONE)

    def set_parskip(self, value):
        """``\\parskip`` set (a Glue), in the group in force."""
        self._set(parskip=value)

    def empty_line(self):
        """The line of a paragraph begun with nothing but an empty box in
        it (an indent box, \\leavevmode's, a \\null): a box of no height
        and depth, set as a line is -- the paragraph's \\par makes it."""
        self._append(Box(0, 0, None))

    def verbatim_between(self, empty, interline=0):
        """The material between two lines of a verbatim (each line a
        paragraph whose \\par is \\@verbatim's ``\\leavevmode\\null\\@@par
        \\penalty\\interlinepenalty``): the empty line's box when the line
        before is ``empty`` (an empty one is set: \\null), the
        ``\\interlinepenalty`` (``interline``), then the next line's
        \\parskip -- zero in a verbatim -- and the empty one after it; the
        list is left as it stands."""
        items = [Box(0, 0, None)] if empty else []
        items.extend((Penalty(int(interline)), self.local.parskip,
                      ZERO_GLUE))
        return tuple(items)

    def take(self, strut=None, baselineskip=None):
        """The material the vertical list holds since the box before -- its
        items, the \\clubpenalty and \\interlinepenalty of the paragraph
        begun now, the ``strut`` its lines hold (``(height, depth)``: a
        tabular's rows' \\@arstrut) and the ``baselineskip`` they are set
        at (the one in force at its \\par), each the importer's to say --
        the list then cleared: what stands between that box and the
        paragraph's first line."""
        material = VerticalMaterial(tuple(self.items), self.local.club,
                                    self.interline, strut, baselineskip)
        self.items = []
        return material

    def leftover(self):
        """The material the list holds after the document's last paragraph
        (None for none), the list then cleared."""
        if not self.items:
            return None
        material = VerticalMaterial(tuple(self.items))
        self.items = []
        return material

    def par(self):
        """``\\par``: the paragraph ends -- its lines are the boxes the list
        ends with now (\\lastskip none, \\prevdepth its last line's depth,
        the flow's); in vertical mode, nothing."""
        if not self.horizontal:
            return
        self.horizontal = False
        self.lastskip = None
        self.interline = None

    # -- LaTeX's skips and penalties (latex.ltx) -----------------------------

    def addvspace(self, value):
        """``\\addvspace``: the skip, where none ends the list (a skip of
        no width counts as none); else \\@xaddvskip: the larger of the two
        -- a negative one added to a non-negative one."""
        if self.horizontal:
            return
        last = self._lastskip()
        if last.width == 0:
            self.vskip(value)
        elif last.width < value.width:
            self.vskip(negate_glue(last))
            self.vskip(value)
        elif value.width < 0 and last.width >= 0:
            total = add_glue(value, last)
            self.vskip(negate_glue(last))
            self.vskip(total)

    def addpenalty(self, value):
        """``\\addpenalty``: the penalty -- after a skip, slipped in before
        it: the list backed up over the skip and the depth of the box
        before it (``\\prevdepth``, at most \\maxdepth: a DepthGlue), the
        penalty, the depth and the skip set again; none after a heading
        (``\\if@nobreak``)."""
        if self.horizontal or self.at_nobreak:
            return
        last = self._lastskip()
        if last.width == 0:
            self.penalty(value)
            return
        self.vskip(negate_glue(last))
        self._append(DepthGlue(-1, False))
        self.penalty(value)
        self._append(DepthGlue(1, False))
        self.vskip(last)

    def vspace(self, value, star=False):
        """``\\vspace`` (``\\vspace*``) in vertical mode: the skip and an
        empty one after it (``\\vskip\\z@skip``); starred, first a rule of
        no height -- kept at a page's top -- and a ``\\nobreak``,
        \\prevdepth as it stood before the rule."""
        if star:
            self._append(Rule(0, 0, True))
            self.nobreak()
        self.vskip(value)
        self.vskip(ZERO_GLUE)

    @staticmethod
    def vspace_adjust(value, star=False):
        """``\\vspace`` in a paragraph: the same material, ``\\vadjust``ed
        below the line that holds it."""
        items = []
        if star:
            items.append(Rule(0, 0, True))
            items.append(Penalty(INF_PENALTY))
        items.append(value)
        items.append(ZERO_GLUE)
        return VerticalMaterial(tuple(items))

    def centercr(self, value=None, star=False):
        """``\\\\`` where it is \\@centercr (center, flushleft, flushright,
        verse, after \\centering, \\raggedright, \\raggedleft): the
        paragraph ends, then -- starred ``\\nobreak`` -- \\@xcentercr's
        ``\\addvspace{-\\parskip}`` (a box ends the list: the skip itself)
        and, with a length, ``\\vskip`` of it; the text after it begins a
        paragraph.  ``(between, ending)``: the material at the hard break
        when text follows it in the paragraph (its \\parskip and the empty
        skip after it among the items), and when none does; the list is left
        as it stands."""
        items = []
        if star:
            items.append(Penalty(INF_PENALTY))
        items.append(negate_glue(self.local.parskip))
        if value is not None:
            items.append(value)
        ending = tuple(items)
        between = ending + (self.local.parskip, ZERO_GLUE)
        return VerticalMaterial(between), VerticalMaterial(ending)

    @staticmethod
    def newline_adjust(value=None, star=False):
        """The ``\\vadjust`` a ``\\\\`` sets below its line (\\@gnewline):
        starred a ``\\nobreak``, with a length the glue; None for none."""
        items = []
        if star:
            items.append(Penalty(INF_PENALTY))
        if value is not None:
            items.append(value)
        if not items:
            return None
        return VerticalMaterial(tuple(items))

    def getpen(self, value):
        """``\\@getpen``: 0, \\@lowpenalty, \\@medpenalty, \\@highpenalty,
        \\@M for 0 .. 4 (\\pagebreak[n] sets its negative, \\nopagebreak[n]
        it)."""
        p = self.params
        table = (0, p.low_penalty, p.med_penalty, p.high_penalty,
                 INF_PENALTY)
        return table[min(4, max(0, int(value)))]

    @staticmethod
    def penalty_adjust(value):
        """A penalty in a paragraph (``\\pagebreak[n]``,
        ``\\nopagebreak[n]``): ``\\vadjust{\\penalty ...}``."""
        return VerticalMaterial((Penalty(int(value)),))

    def goodbreak(self):
        """``\\goodbreak``: ``\\par\\penalty-500``."""
        self.par()
        self.penalty(-500)

    def filbreak(self):
        """``\\filbreak``: ``\\par\\vfil\\penalty-200\\vfilneg``."""
        self.par()
        self.vfil()
        self.penalty(-200)
        self.vskip(glue(0, -SP_PER_PT, 0, FIL))

    def label(self):
        """``\\label`` (any \\protected@write in vertical mode between
        \\@bsphack and \\@esphack): its \\write, then -- after a heading --
        \\protected@write's ``\\nobreak`` and \\@esphack's, or \\@esphack's
        after a run-in heading.  In a paragraph, nothing vertical."""
        if self.horizontal:
            return
        self.whatsit()
        if self.at_nobreak:
            self.nobreak()
            self.nobreak()
        elif self.noskipsec:
            self.nobreak()

    def vfill(self):
        """``\\vfill``: ``\\vskip 0pt plus 1fill``."""
        self.vskip(glue(0, SP_PER_PT, 0, FILL))

    def vfil(self):
        """``\\vfil``: ``\\vskip 0pt plus 1fil``."""
        self.vskip(glue(0, SP_PER_PT, 0, FIL))

    def null(self):
        """``\\null`` in vertical mode: an empty box, the body's
        \\baselineskip above it."""
        self._append(Box(0, 0, self.params.baselineskip))

    # -- pages ---------------------------------------------------------------

    def newpage(self):
        """``\\newpage``: a run-in heading's and an item's pending state
        cleared, \\if@nobreak cleared with its \\everypar; the paragraph
        ends; the depth of its last line backed off (``\\vskip
        -\\prevdepth``, at most \\maxdepth); ``\\vfil`` and the forced
        break."""
        self.noskipsec = False
        self.inlabel = False
        if self.at_nobreak:
            self.at_nobreak = False
            self._set(everypar=_EVERY_NONE)
        self.par()
        self._append(DepthGlue(-1, True))
        self.vfil()
        self.penalty(EJECT_PENALTY)

    def clearpage(self):
        """``\\clearpage``: ``\\newpage``, a ``\\write``, and the empty box
        and penalty the output routine flushes the floats with -- that page
        never shipped, the empty box's depth (0) the \\prevdepth the next
        page goes on from."""
        self.newpage()
        self.whatsit()
        self._append(PrevDepth(0))

    def pagebreak(self):
        """``\\pagebreak`` (``[4]``) in vertical mode: the forced break,
        and nothing more."""
        self.par()
        self.penalty(EJECT_PENALTY)

    # -- sectioning (latex.ltx \@startsection, \@sect, \@xsect) --------------

    def section(self, name, em=None, ex=None):
        """``\\section`` ... ``\\subparagraph`` up to the heading's own
        paragraph (\\@startsection): the paragraph before ends; after a
        heading (``\\if@nobreak``) nothing but its \\everypar cleared, else
        ``\\addpenalty\\@secpenalty`` and ``\\addvspace`` of the skip
        before.  A display heading's paragraph follows
        (:meth:`heading_paragraph`, :meth:`heading_ends`); a run-in one is
        set into the paragraph after it (:meth:`run_in`).  ``em`` / ``ex``:
        the font in force (the body font's when None)."""
        spec = _SECTIONS[name]
        self.par()
        before = self.params.section_glue(spec.before, em, ex)
        if before.width < 0:
            before = negate_glue(before)
        if self.at_nobreak:
            self._set(everypar=_EVERY_NONE)
        else:
            self.addpenalty(self.params.sec_penalty)
            if self.params.parskip_package:
                # parskip.sty: \advance\@tempskipa-\parskip.
                before = add_glue(before, negate_glue(self.local.parskip))
            self.addvspace(before)

    def heading_paragraph(self):
        """A display heading's own paragraph begins (\\@sect's
        ``\\interlinepenalty\\@M``: no page break between its lines)."""
        self.paragraph_starts()
        self.interline = INF_PENALTY

    def heading_ends(self, name, star=False, em=None, ex=None):
        """After a display heading's paragraph: its table-of-contents line
        (\\addcontentsline's \\write, unstarred, with \\protected@write's
        ``\\nobreak`` after a heading), then \\@xsect: ``\\par\\nobreak``,
        the skip after the heading and \\@afterheading."""
        spec = _SECTIONS[name]
        self.par()
        if not star:
            self.whatsit()
            if self.at_nobreak:
                self.nobreak()
        self.nobreak()
        after = self.params.section_glue(spec.after, em, ex)
        if self.params.parskip_package:
            # parskip.sty: \advance\@tempskipa-\parskip.
            after = add_glue(after, negate_glue(self.local.parskip))
        self.vskip(after)
        self.afterheading()

    def run_in(self):
        """After a run-in heading's \\@startsection (\\@xsect with a
        negative skip after it): \\if@nobreak cleared, \\if@noskipsec set,
        and the \\everypar that sets the heading into the paragraph after
        it -- its table-of-contents line written there, in the paragraph."""
        self.at_nobreak = False
        self.noskipsec = True
        self._set(everypar=_EVERY_RUNIN)

    def afterheading(self):
        """``\\@afterheading``: ``\\@nobreaktrue`` and its \\everypar."""
        self.at_nobreak = True
        self._set(everypar=_EVERY_AFTERHEADING)

    # -- report's and book's \chapter and \part; article's \part -------------

    def chapter_starts(self, star=False):
        """``\\chapter`` up to its heading's first line: ``\\clearpage``
        (or ``\\cleardoublepage`` -- the empty page it may add is the
        importer's to report), the ``\\write``\\s of \\addcontentsline and
        of the lists of figures and tables (unstarred: \\@chapter), then
        \\@makechapterhead's (\\@makeschapterhead's) ``\\vspace*{50pt}``
        and the paragraph of the heading's first line, its lines unbroken
        (``\\interlinepenalty\\@M`` for the title; the number line, a
        paragraph of its own in TeX, ends in a ``\\nobreak``)."""
        self.clearpage()
        if not star:
            self.whatsit()
            self.whatsit()
            self.whatsit()
        self.vspace(pt_glue("50"), star=True)
        self.paragraph_starts()
        self.interline = INF_PENALTY

    def chapter_number_ends(self):
        """Between a chapter's number line and its title
        (\\@makechapterhead: ``\\par\\nobreak\\vskip 20\\p@``, then the
        title's paragraph, ``\\interlinepenalty\\@M``): the material at the
        hard break between them."""
        return VerticalMaterial((Penalty(INF_PENALTY), pt_glue("20"),
                                 self.local.parskip, ZERO_GLUE),
                                None, INF_PENALTY)

    def chapter_ends(self):
        """After a chapter's title: ``\\par\\nobreak\\vskip 40\\p@`` and
        \\@afterheading."""
        self.par()
        self.nobreak()
        self.vskip(pt_glue("40"))
        self.afterheading()

    def part_starts(self, star=False):
        """report's and book's ``\\part`` up to its heading's first line:
        ``\\clearpage`` (or ``\\cleardoublepage``), ``\\null\\vfil``,
        \\addcontentsline's ``\\write`` (unstarred), and the paragraph of
        its first line, ``\\interlinepenalty\\@M``."""
        self.clearpage()
        self.null()
        self.vfil()
        if not star:
            self.whatsit()
        self.paragraph_starts()
        self.interline = INF_PENALTY

    def part_number_ends(self):
        """Between a part's number line and its title (\\@part:
        ``\\par\\vskip 20\\p@``, then the title's paragraph, under the
        part's ``\\interlinepenalty\\@M``)."""
        return VerticalMaterial((pt_glue("20"), self.local.parskip,
                                 ZERO_GLUE), None, INF_PENALTY)

    def part_ends(self):
        """After a part's title (\\@endpart): ``\\vfil\\newpage`` (the
        empty page two-sided printing adds after it is the importer's to
        report)."""
        self.par()
        self.vfil()
        self.newpage()

    def article_part_starts(self, star=False, ex=None):
        """article's ``\\part`` up to its heading's first line: the
        paragraph before ends, ``\\addvspace{4ex}``, \\addcontentsline's
        ``\\write`` (unstarred), the paragraph of its first line,
        ``\\interlinepenalty\\@M``."""
        self.par()
        ex = self.params.ex if ex is None else ex
        self.addvspace(glue(_times("4", ex)))
        if not star:
            self.whatsit()
            if self.at_nobreak:
                self.nobreak()
        self.paragraph_starts()
        self.interline = INF_PENALTY

    def article_part_number_ends(self):
        """Between article's part number line and its title
        (``\\par\\nobreak``, then the title's paragraph, under the part's
        ``\\interlinepenalty\\@M``)."""
        return VerticalMaterial((Penalty(INF_PENALTY), self.local.parskip,
                                 ZERO_GLUE), None, INF_PENALTY)

    def article_part_ends(self, ex=None):
        """After article's part title: ``\\par\\nobreak\\vskip 3ex`` and
        \\@afterheading."""
        self.par()
        ex = self.params.ex if ex is None else ex
        self.nobreak()
        self.vskip(glue(_times("3", ex)))
        self.afterheading()

    # -- \maketitle (\@maketitle; the titlepage one) ---------------------------

    def maketitle_starts(self):
        """``\\maketitle`` up to the title's paragraph: \\@maketitle's
        ``\\newpage`` (on a page holding nothing yet, nothing), ``\\null``,
        ``\\vskip 2em``, the ``center`` environment's trivlist and its
        \\item -- or, on a title page of its own (the titlepage
        environment), ``\\newpage``, ``\\null\\vfil\\vskip 60\\p@`` and the
        same ``center``."""
        self.par()
        # \maketitle's \newpage (article's; the titlepage's), then
        # \@maketitle's -- on the page the first leaves empty, nothing.
        self.newpage()
        self.newpage()
        self.null()
        if self.params.title_page:
            self.vfil()
            self.vskip(pt_glue("60"))
        else:
            self.vskip(glue(_times("2", self.params.em)))
        self.begingroup()
        self.trivlist()
        self.item()
        self.paragraph_starts()

    def maketitle_between(self, after_title):
        """Between two parts of the title: the paragraph ends, then
        \\@maketitle's ``\\vskip 1.5em`` after the title and ``\\vskip
        1em`` after the authors -- the titlepage's ``\\vskip 3em`` and
        ``\\vskip 1.5em`` -- in the body font's ems."""
        self.par()
        if self.params.title_page:
            factor = "3" if after_title else "1.5"
        else:
            factor = "1.5" if after_title else "1"
        self.vskip(glue(_times(factor, self.params.em)))

    def maketitle_ends(self):
        """After the date: ``\\end{center}``, ``\\par``, then
        \\@maketitle's ``\\vskip 1.5em`` -- on a title page,
        ``\\vfil\\null`` and the titlepage's ``\\newpage``."""
        self.end_trivlist()
        self.endgroup()
        self.par()
        if self.params.title_page:
            self.vfil()
            self.null()
            self.newpage()
        else:
            self.vskip(glue(_times("1.5", self.params.em)))

    # -- lists (latex.ltx \list, \@trivlist, \@item, \endtrivlist) -----------

    def set_skips(self, size):
        """A size command: \\normalsize, \\small and \\footnotesize set the
        list and display skips in force (SKIP_SIZES); the others keep
        them."""
        if size in SKIP_SIZES:
            self._set(skips=size)

    def list(self, topsep=None, parsep=None, itemsep=None, partopsep=None):
        """``\\list`` (in its environment's group): the depth one deeper,
        \\@list<depth>'s skips -- \\@listi the size in force's, \\@listii
        and \\@listiii the class's, the deeper depths none -- then the
        environment's own (each a Glue, None for none), then \\@trivlist
        and ``\\parskip\\parsep``."""
        if self.listdepth <= 5:
            self.listdepth += 1
        depth = self.listdepth
        if depth == 1:
            skips = self.params.lists[self.local.skips]
        elif depth <= 3:
            skips = self.params.deeper[depth - 2]
        else:
            skips = None
        if skips is not None:
            values = {"topsep": skips.topsep, "parsep": skips.parsep,
                      "itemsep": skips.itemsep}
            if skips.partopsep is not None:
                values["partopsep"] = skips.partopsep
            self._set(**values)
        own = {name: value for name, value in (
            ("topsep", topsep), ("parsep", parsep), ("itemsep", itemsep),
            ("partopsep", partopsep)) if value is not None}
        if own:
            self._set(**own)
        self._at_trivlist()
        self._set(parskip=self.local.parsep)

    def trivlist(self):
        """``\\trivlist`` (``center``, ``flushleft``, ``flushright``, a
        theorem's, ``verbatim``'s): ``\\parsep\\parskip``, then
        \\@trivlist."""
        self._set(parsep=self.local.parskip)
        self._at_trivlist()

    def _at_trivlist(self):
        """``\\@trivlist``: \\@topsepadd is \\topsep, \\partopsep more in
        vertical mode -- else the paragraph ends; inside an item's label
        (\\if@inlabel) no skip of its own (\\@noparitem, \\@noparlist),
        else \\@topsep is \\@topsepadd; \\@topsep \\parskip more;
        \\@newlist; \\@outerparskip is \\parskip."""
        self.noskipsec = False
        topsepadd = self.local.topsep
        if not self.horizontal:
            topsepadd = add_glue(topsepadd, self.local.partopsep)
        else:
            self.par()
        values = {"at_topsepadd": topsepadd}
        if self.inlabel:
            values["noparitem"] = True
            values["noparlist"] = True
        else:
            values["noparlist"] = False
            values["at_topsep"] = topsepadd
        self._set(**values)
        self._set(at_topsep=add_glue(self.local.at_topsep,
                                     self.local.parskip))
        self.newlist = True
        self._set(at_outerparskip=self.local.parskip)

    def item(self):
        """``\\item`` (\\@item) up to its paragraph: in the label of an item
        whose list this one opens, \\@donoparitem's skip; else the
        paragraph before ends, and -- the list's first item -- after a
        heading \\@nbitem's skip, else ``\\addpenalty\\@beginparpenalty``,
        ``\\addvspace\\@topsep`` and ``\\addvspace{-\\parskip}``; a later
        one ``\\addpenalty\\@itempenalty`` and ``\\addvspace\\itemsep``;
        then \\@inlabel, and \\@item's \\everypar for the item's paragraph.
        An item before with no text is the importer's paragraph of its own
        (\\@item's ``\\indent\\par``), made before this one."""
        if self.local.noparitem:
            self._donoparitem()
        else:
            self.par()
            if self.newlist:
                if self.at_nobreak:
                    self._nbitem()
                else:
                    self.addpenalty(-self.params.low_penalty)
                    self.addvspace(self.local.at_topsep)
                    self.addvspace(negate_glue(self.local.parskip))
            else:
                self.addpenalty(-self.params.low_penalty)
                self.addvspace(self.local.itemsep)
            self.inlabel = True
        self._set(everypar=_EVERY_ITEM)

    def _donoparitem(self):
        """``\\@donoparitem``: the skip before -- the outer item's -- set
        again adjusted by this list's \\@outerparskip against its
        \\parskip."""
        self._set(noparitem=False)
        last = self._lastskip()
        self.vskip(negate_glue(last))
        skip = add_glue(last, self.local.at_outerparskip)
        skip = add_glue(skip, negate_glue(self.local.parskip))
        self.vskip(skip)

    def _nbitem(self):
        """``\\@nbitem``: ``\\addvspace`` of \\@outerparskip less
        \\parskip."""
        skip = add_glue(self.local.at_outerparskip,
                        negate_glue(self.local.parskip))
        self.addvspace(skip)

    def end_list(self):
        """``\\endlist``: the depth one shallower, then
        :meth:`end_trivlist`."""
        if self.listdepth > 0:
            self.listdepth -= 1
        self.end_trivlist()

    def end_trivlist(self):
        """``\\endtrivlist``: the paragraph ends (an item with no text is
        the importer's paragraph of its own, made before); unless the list
        opened inside a label (\\@noparlist), a skip the list ends with is
        set again adjusted from its \\parskip to the outer one, then
        \\@endparenv: ``\\addpenalty\\@endparpenalty`` and
        ``\\addvspace\\@topsepadd``.  The environment's group ends after
        (:meth:`endgroup`)."""
        self.inlabel = False
        self.newlist = False
        self.par()
        if self.local.noparlist:
            return
        last = self._lastskip()
        if last.width > 0:
            self.vskip(negate_glue(last))
            skip = add_glue(last, self.local.parskip)
            skip = add_glue(skip, negate_glue(self.local.at_outerparskip))
            self.vskip(skip)
        self.addpenalty(-self.params.low_penalty)
        self.addvspace(self.local.at_topsepadd)

    # -- displays (tex.web sec.1145, sec.1199) ---------------------------------

    def _display_skips(self):
        return self.params.displays[self.local.skips]

    def display_starts(self, line=LINE_TEXT, em=None):
        """A display (``$$``, ``\\[``, ``equation`` and amsmath's) up to its
        box.  ``line`` is what TeX's line before it holds: ``LINE_TEXT``,
        the paragraph's text -- the flow measures it (``DisplaySkip`` with
        no ``pre_size``); ``LINE_EMPTY``, nothing (an empty paragraph:
        \\predisplaysize -\\maxdimen, the short skips); ``LINE_BRACKET``,
        LaTeX's own ``\\[`` in vertical mode (``\\nointerlineskip`` and an
        empty box .6\\linewidth wide, which always clears the display: the
        normal skips); or the width of a paragraph's first line holding no
        text (its indent box, an item's label: a line of no height or depth,
        \\predisplaysize that width and two quads of ``em``, the body
        font's when None).  In vertical mode a paragraph begins first.
        Then ``\\predisplaypenalty`` and the skip above."""
        skips = self._display_skips()
        p = self.params
        quad = p.em if em is None else em
        pre = self._display_line(line)
        if line not in (LINE_BRACKET, LINE_EMPTY, LINE_TEXT):
            pre += 2 * quad
        self.penalty(p.predisplay_penalty)
        if pre == MAX_DIMEN:
            self.vskip(skips.above)
            self.display_normal = True
        elif pre == -MAX_DIMEN:
            self.vskip(skips.above_short)
            self.display_normal = False
        else:
            self._append(DisplaySkip(skips.above, skips.above_short, pre,
                                     True))
            self.display_normal = None

    def display_ends(self):
        """After a display's box: ``\\postdisplaypenalty`` and the skip
        below it -- the one its choice above took; the paragraph goes on
        after it (horizontal mode, an empty paragraph part)."""
        skips = self._display_skips()
        self.penalty(self.params.postdisplay_penalty)
        if self.display_normal is True:
            self.vskip(skips.below)
        elif self.display_normal is False:
            self.vskip(skips.below_short)
        else:
            self._append(DisplaySkip(skips.below, skips.below_short, None,
                                     False))
        self.display_normal = None
        self.horizontal = True

    def _display_line(self, line):
        """In vertical mode, the paragraph a display begins (its \\parskip,
        its \\everypar) and the line TeX sets of what it holds before the
        display (``line`` as display_starts is told); in a paragraph,
        nothing.  The display's \\predisplaysize: None for the flow's to
        measure, else a length."""
        if not self.horizontal:
            self.paragraph_starts()
        if line == LINE_BRACKET:
            self.nointerlineskip()
            self._append(Box(0, 0, None))
            return MAX_DIMEN
        if line == LINE_EMPTY:
            return -MAX_DIMEN
        if line == LINE_TEXT:
            return None
        self._append(Box(0, 0, None))
        return int(line)

    def alignment_starts(self, kind, line=LINE_TEXT):
        """A display alignment (``kind``: ALIGN_AMS, ALIGN_MULTLINE,
        ALIGN_EQNARRAY) up to its first row, ``line`` as display_starts is
        told: ``\\predisplaypenalty`` and the normal skip above -- TeX sets
        a display alignment so whatever stands before it (sec.1206) --
        then amsmath's ``\\vskip-\\lineskiplimit\\vskip
        \\normallineskiplimit`` (ALIGN_AMS, under its ``\\openup\\jot``) or
        multline's ``\\penalty\\interdisplaylinepenalty`` (ALIGN_MULTLINE);
        eqnarray sets none."""
        skips = self._display_skips()
        self._display_line(line)
        self.penalty(self.params.predisplay_penalty)
        self.vskip(skips.above)
        if kind == ALIGN_AMS:
            self.vskip(glue(-self.params.jot))
            self.vskip(ZERO_GLUE)
        elif kind == ALIGN_MULTLINE:
            self.penalty(INF_PENALTY)
        self.display_normal = True

    def alignment_ends(self, kind):
        """After a display alignment's last row: amsmath's (ALIGN_AMS,
        ALIGN_MULTLINE) ``\\penalty\\interdisplaylinepenalty`` and
        ``\\vskip\\normallineskiplimit`` its last row ends with, then
        ``\\postdisplaypenalty`` and the normal skip below; the paragraph
        goes on after it."""
        skips = self._display_skips()
        if kind in (ALIGN_AMS, ALIGN_MULTLINE):
            self.penalty(INF_PENALTY)
            self.vskip(ZERO_GLUE)
        self.penalty(self.params.postdisplay_penalty)
        self.vskip(skips.below)
        self.display_normal = None
        self.horizontal = True


__all__ = ("SKIP_SIZES", "ListSkips", "DisplaySkips", "SectionSpec",
           "SECTION_COMMANDS", "LINE_TEXT", "LINE_EMPTY", "LINE_BRACKET",
           "ALIGN_AMS", "ALIGN_MULTLINE", "ALIGN_EQNARRAY",
           "pt_glue", "class_params", "VerticalParams", "LatexVertical")
