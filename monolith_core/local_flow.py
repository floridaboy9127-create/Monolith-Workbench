"""
monolith_core.local_flow -- the local-flow cursor of the Sub-100 ms Latency
Hardening build sheet (its 4.3): the layout of one edited page, done in
bounded steps so that a key never waits for more of it than its edit
nucleus.  Qt-free.

R0 AND R1.  An edit changes the glyphs of the page holding the caret.  What
the next key needs is the edit committed and the caret where it belongs
(R0); the page's exact layout (R1) may follow in the slices after it.  The
cursor lays the page out in two phases, both resumable step generators
(monolith_core.resumable), so a slice budget can stop it at any pause point:

  PREFIX  the page's glyphs up to and including the hard break that ends
          the caret's paragraph -- the caret's line and every line above it.
          The FlowEngine lays every paragraph out from the state the lines
          above it leave, so the lines of a paragraph-aligned prefix are the
          very lines the whole page's flow gives them (the property its own
          incremental resume rests on: the glyphs above a checkpoint decide
          everything the walk produced and carries on reaching it).  The
          prefix flow therefore places the caret exactly before the rest of
          the page is laid out.
  PAGE    the whole page.  Its flow resumes, on the same engine, at the
          checkpoint the prefix flow ended on (the engine remembers the
          prefix flow), so the page costs the rest of the page, never the
          prefix again.

The prefix phase is skipped -- the page phase alone places the caret --
where the engine's resume rule says a prefix's lines may differ from the
page's: on a page with floats (the justify pass sizes its float wrap by the
page's final line height, known only at its end) and on a page whose glyphs
after the prefix hold inline math while the prefix holds none (the greedy
pass adds the inline-math gap to every advance of a page holding any).  It
is also skipped when the caret's paragraph is the page's last: the prefix is
then the page.

The cursor never publishes anything itself: its caller reads ``flow_for``
(the flow a caret slot is exact in, once the prefix -- or the page -- is
laid out), ``caret_slot`` and ``page_flow`` (the page's exact flow) and
decides what to publish, after checking the page still holds the glyphs the
cursor laid out.  ``cancel`` closes the flow under way; nothing of it is
kept.
"""

from .resumable import STEP_DONE, STEP_MORE, advance

# The phases (see the module docstring).
PHASE_PREFIX = "prefix"
PHASE_PAGE = "page"
PHASE_DONE = "done"
PHASE_CANCELLED = "cancelled"

_HARD_BREAK = "\n"


def paragraph_end(glyphs, caret):
    """The index of the hard break that ends the paragraph holding caret
    slot ``caret`` (the first ``"\\n"`` glyph at or after it), or None when
    the caret's paragraph runs to the end of ``glyphs``."""
    for i in range(max(0, caret), len(glyphs)):
        if getattr(glyphs[i], "char", None) == _HARD_BREAK:
            return i
    return None


def _holds_inline_math(glyphs, start, stop):
    for i in range(start, stop):
        if getattr(glyphs[i], "math", False):
            return True
    return False


class LocalFlowCursor:
    """The layout of one edited page in bounded steps (see the module
    docstring).

    ``page`` the page, ``glyphs`` the glyph list it holds (laid out as they
    stand; the caller restarts the cursor when they change), ``caret`` the
    caret's slot on the page, ``revision`` and ``layout_key`` what the
    layout is for, ``has_floats`` whether the page carries floats, and
    ``flow_steps(glyphs, page)`` a flow step generator on an engine of the
    cursor's own (its value the FlowResult).  ``on_flow(phase, flow)``
    (optional) is called the moment a phase's flow ends, before the engine
    lays anything else out -- what the caller takes from the engine with
    the flow (its justified-line hyphens) is still the flow's then."""

    __slots__ = ("page", "glyphs", "caret", "revision", "layout_key",
                 "prefix_end", "prefix_flow", "page_flow", "phase",
                 "_flow_steps", "_on_flow", "_steps", "slices")

    def __init__(self, page, glyphs, caret, revision, layout_key,
                 has_floats, flow_steps, on_flow=None):
        self.page = page
        self.glyphs = glyphs
        n = len(glyphs)
        self.caret = max(0, min(int(caret), n))
        self.revision = revision
        self.layout_key = layout_key
        end = paragraph_end(glyphs, self.caret)
        if (end is None or end + 1 >= n or has_floats
                or (_holds_inline_math(glyphs, end + 1, n)
                    and not _holds_inline_math(glyphs, 0, end + 1))):
            end = None
        self.prefix_end = end
        self.prefix_flow = None
        self.page_flow = None
        self.phase = PHASE_PREFIX if end is not None else PHASE_PAGE
        self._flow_steps = flow_steps
        self._on_flow = on_flow
        self._steps = self._run()
        self.slices = 0

    def _run(self):
        if self.prefix_end is not None:
            prefix = self.glyphs[:self.prefix_end + 1]
            self.prefix_flow = yield from self._flow_steps(prefix, self.page)
            if self._on_flow is not None:
                self._on_flow(PHASE_PREFIX, self.prefix_flow)
            self.phase = PHASE_PAGE
            # A pause between the phases: the caret is placed now.
            yield
        self.page_flow = yield from self._flow_steps(self.glyphs, self.page)
        if self._on_flow is not None:
            self._on_flow(PHASE_PAGE, self.page_flow)
        self.phase = PHASE_DONE

    def step(self, budget):
        """Advance within ``budget`` (resumable.Budget); STEP_DONE once the
        page is laid out, STEP_MORE otherwise.  A cancelled cursor is
        done."""
        if self.phase in (PHASE_DONE, PHASE_CANCELLED):
            return STEP_DONE
        self.slices += 1
        ended, _value = advance(self._steps, budget)
        return STEP_DONE if ended else STEP_MORE

    def resume_steps(self):
        """What is left of the layout as a step generator to delegate to
        (``yield from``), so the caller's own slice budget -- the one
        deadline of its slice -- stops it at the cursor's pause points."""
        if self.phase in (PHASE_DONE, PHASE_CANCELLED):
            return
        self.slices += 1
        yield from self._steps

    def run_to_end(self):
        """Lay out whatever is left at once (a reader that needs the page
        exact now)."""
        if self.phase in (PHASE_DONE, PHASE_CANCELLED):
            return
        for _ in self._steps:
            pass

    def flow_for(self, caret):
        """The flow caret slot ``caret`` is exact in -- the page's once laid
        out, else the prefix's for a slot at or before the prefix's closing
        break -- or None.  A slot at or past a flow's overflow (a positive
        overflow_start_idx: the page is to be cut there) is placed by no
        flow of this page: it belongs to the page after it, which only
        pagination decides."""
        flow = self.page_flow
        if flow is None:
            flow = self.prefix_flow
            if flow is None or caret > self.prefix_end:
                return None
        overflow = getattr(flow, "overflow_start_idx", None)
        if overflow is not None and 0 < overflow <= caret:
            return None
        return flow

    def caret_flow(self):
        """The flow the cursor's own caret (``caret``) is exact in
        (flow_for), or None."""
        return self.flow_for(self.caret)

    def caret_slot(self):
        """The caret's ``(x_pt, line_top_pt, line_h_pt)`` on the page, or
        None while its line is not yet exact (see caret_flow)."""
        flow = self.caret_flow()
        if flow is None:
            return None
        positions = getattr(flow, "caret_positions", None)
        if not positions:
            return None
        return positions[min(self.caret, len(positions) - 1)]

    def done(self):
        return self.phase == PHASE_DONE

    def cancel(self):
        """Close the flow under way; nothing of it is kept."""
        if self.phase in (PHASE_DONE, PHASE_CANCELLED):
            return
        self.phase = PHASE_CANCELLED
        self._steps.close()
        self.prefix_flow = None


__all__ = ("PHASE_PREFIX", "PHASE_PAGE", "PHASE_DONE", "PHASE_CANCELLED",
           "paragraph_end", "LocalFlowCursor")
