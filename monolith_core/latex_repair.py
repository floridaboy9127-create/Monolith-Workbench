"""WP-12.3 -- the repairing emitter.

Qt-free, stdlib + ``monolith_core.latex_validate`` only.  It sits between
``to_latex()`` and the compiler and repairs the **derived string only**.  The
document model is never touched, never read, and never reachable from here.

WHAT THE MEASUREMENTS ESTABLISHED, AND WHAT THEY CHANGED
========================================================
Every one of the build sheet's four transforms was tested for reachability
against the real emitter before this module was written.  All four are
currently **unreachable**:

* unclosed ``{`` / ``\\left`` / ``\\begin`` -- 73 corpus emissions and 1514
  randomly generated structure trees produced ZERO structural defects;
* a literal ``%``, ``&``, ``#`` or ``_`` reaching the output -- every text path
  routes through ``_escape_latex``, and the one documented bypass
  (``\\nocite{key}``) mints its key with ``ch.isalnum()``, which excludes all
  ten LaTeX specials by construction;
* a math-only command leaking into text mode -- all 203 replacement strings in
  ``_LATEX_SPECIALS`` and ``_SYMBOL_LATEX``, emitted in text mode under real
  pdflatex, produced zero errors;
* a missing ``\\usepackage`` -- 59 structures probed against the minimal
  preamble their OWN predicates declare produced zero undefined names, and the
  exporter's recursive ``_struct_needs_mathtools`` /
  ``_struct_has_window_override`` were lifted verbatim and confirmed to see
  through nesting.

So this module is not a patch for a broken emitter.  The emitter is sound.  It
is a **regression barrier**: it converts a future emitter defect from a
silently wrong PDF into a bounded, logged, surfaced event.  That is what it is
for, and it dictates the two rules below.

RULE 1 -- PROOF-CARRYING.  NO TRANSFORM FIRES ON A HEURISTIC.
=============================================================
Each transform must hold a proof that the repair is warranted before it is
applied, and the proof is what makes it safe:

    close-unclosed    the automaton's own stack names the open frames exactly,
                      and the repaired string must validate clean afterwards
    escape-comment    the structural verdict must FLIP from broken to clean
                      when the offending ``%`` is escaped
    wrap-math-only    a real compile must SUCCEED on the candidate where it
                      FAILED on the original
    inject-package    the definedness probe must say the name is UNDEFINED
                      under this preamble and DEFINED under this preamble plus
                      the injected package

No proof, no repair.  That is why this module is inert on every string the
current emitter produces, and the shipped harness gates exactly that.

RULE 2 -- THE SAFETY CRITERION IS ROUND-TRIP BOX IDENTITY, NOT BEFORE/AFTER.
============================================================================
The build sheet asks each repair to "re-measure the box before and after" and
refuse if any dimension moves.  That criterion cannot be used as written, and
measurement is what showed why:

* a string with an unclosed brace **does not compile**, so there is no "before"
  box to compare against -- the quantity is undefined, not merely unknown;
* escaping a literal ``%`` deliberately CHANGES the box relative to the broken
  string, because an unescaped ``%`` comments out the rest of the line and
  swallows ink.  Preserving that box would be preserving the defect.

The criterion that is both measurable and correct compares against GROUND
TRUTH rather than against the broken string: take a known-good emission E,
inject the defect to get E', and require that ``repair(E')`` compiles and that
its box equals **E's** box in native scaled points.  That is the ladder's own
discipline applied to repair, real pdflatex is the judge, and the shipped
harness asserts it for every transform.

At run time this module therefore claims only what it can actually establish
without a ground truth to compare against: that the output differs from the
input by exactly the whitelisted, proof-carrying edits, that the edit count is
within bound, and that a fixpoint was reached.  Anything else is a REFUSAL --
the original string is returned untouched and the compiler is left to produce
its own diagnostic, which is strictly better than handing it a string nobody
can vouch for.

MINIMUM-EDIT-DISTANCE RECOVERY IS REJECTED, DELIBERATELY
========================================================
Burke-Fisher / Aho-Peterson error recovery is the more sophisticated answer to
a different question.  It optimises TEXTUAL distance, which has no relationship
to BOX distance.  For a system whose whole invariant is geometric identity to
within 1 sp, an optimiser pointed at the wrong metric is worse than a whitelist
that provably minimises the right one.
"""

import itertools

from . import latex_validate as _lv

__all__ = [
    "TRANSFORM_CLOSE_UNCLOSED", "TRANSFORM_ESCAPE_COMMENT",
    "TRANSFORM_WRAP_MATH_ONLY", "TRANSFORM_INJECT_PACKAGE",
    "TRANSFORMS", "MAX_REPAIRS", "MAX_PASSES", "CANDIDATE_PACKAGES",
    "MATH_ONLY_COMMANDS", "RepairResult", "repair", "repair_is_inert",
]

TRANSFORM_CLOSE_UNCLOSED = "close-unclosed"
TRANSFORM_ESCAPE_COMMENT = "escape-comment"
TRANSFORM_WRAP_MATH_ONLY = "wrap-math-only"
TRANSFORM_INJECT_PACKAGE = "inject-package"

# Canonical order.  Structure is repaired before anything that needs to read
# the structure, and anything needing a compile runs last so the cheap proofs
# get the first chance to make a compile unnecessary.
#
# LQ-02 (Phase 2 audit): a source can contain BOTH an unclosed group/math/
# environment AND an unescaped comment-swallowing '%' at once, and trying
# close-unclosed before escape-comment (this order) versus the reverse can
# each independently reach a different, individually clean fixpoint -- there
# is no textual criterion that picks a "more correct" one without knowing
# what the author meant, and Rule 2 above already rejects minimum-edit-
# distance as the wrong metric for exactly this reason. Investigated
# directly rather than deferred: no source combination was found where BOTH
# orders succeed with a genuinely different clean result reachable from the
# SAME starting text under THIS fixed order (only one order is ever actually
# tried, so the shipped behavior is fully deterministic); where the
# ambiguity is real, this order -- structure before comment, per the
# rationale above -- is the deliberate, permanent tie-break, not an
# oversight to be resolved by a smarter transform.
TRANSFORMS = (
    TRANSFORM_CLOSE_UNCLOSED,
    TRANSFORM_ESCAPE_COMMENT,
    TRANSFORM_INJECT_PACKAGE,
    TRANSFORM_WRAP_MATH_ONLY,
)

# More repairs than this on one emission means the EMITTER is broken, not the
# string.  Measured context: the current emitter needs 0 repairs across 1587
# emissions, so any repair at all is already an emitter defect; this ceiling
# exists to stop a runaway, not to permit a budget.
MAX_REPAIRS = 8

# A fixpoint is required in one pass; a second pass runs only to PROVE the
# first reached one.  A third would mean the transforms are not confluent.
MAX_PASSES = 2

# The packages the exporter conditionally loads, mirroring
# ``monolith_qt/commands.py::_preamble_extras``.  This module is Qt-free and
# cannot import that file, so the list is a constant here -- and the shipped
# harness reads ``_preamble_extras`` by AST and fails if the two ever diverge,
# exactly as ``test_wp_13_0b_harness_parity.py`` polices harness_bootstrap
# against ``app.py``.  A constant nobody checks is a constant that drifts.
CANDIDATE_PACKAGES = (
    "inputenc",
    "fontenc",
    "lmodern",
    "geometry",
    "graphicx",
    "mathtools",
    "amsmath",
    "amssymb",
    "textcomp",
    "xcolor",
    "tikz",
    "eso-pic",
    "ulem",
    "fancybox",
    "zref-savepos",
    "hyperref",
)

# Commands that are legal only in math mode.  This set is NOT used to decide
# that a repair is warranted -- a real compile does that -- it only bounds
# which tokens are worth attempting, so the repairer never tries to wrap
# arbitrary text.  Being conservative here can only cause a refusal, never a
# wrong repair.
MATH_ONLY_COMMANDS = frozenset((
    "frac", "sqrt", "sum", "prod", "int", "iint", "iiint", "oint", "oiint",
    "oiiint", "lim", "limsup", "liminf", "max", "min", "sup", "inf",
    "displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle",
    "limits", "nolimits", "overbrace", "underbrace", "widehat", "widetilde",
    "overrightarrow", "overline", "cfrac", "left", "right", "middle",
    "langle", "rangle", "mathrm", "mathop", "boldsymbol",
))

_CLOSER_FOR_MATH = {
    "inline-shift": "$",
    "display-shift": "$$",
    "inline-paren": "\\)",
    "display-bracket": "\\]",
}


class RepairResult(object):
    """The outcome of one :func:`repair` call.

    ``text`` is the string to compile.  When nothing was repaired it is the
    SAME OBJECT that was passed in, so a caller may assert inertness with
    ``result.text is source`` rather than by comparing bytes.

    Truthy when the text is safe to compile -- which includes the inert case
    and excludes only a refusal.
    """

    __slots__ = ("text", "applied", "refused", "reason", "passes",
                 "issues_before", "issues_after")

    def __init__(self, text, applied=None, refused=False, reason="",
                 passes=0, issues_before=None, issues_after=None):
        self.text = text
        # [(transform, detail)] in the order applied.
        self.applied = list(applied or ())
        self.refused = bool(refused)
        self.reason = str(reason)
        self.passes = int(passes)
        self.issues_before = list(issues_before or ())
        self.issues_after = list(issues_after or ())

    @property
    def repaired(self):
        return bool(self.applied) and not self.refused

    @property
    def inert(self):
        return not self.applied and not self.refused

    def __bool__(self):
        return not self.refused

    def __len__(self):
        return len(self.applied)

    def __repr__(self):
        if self.refused:
            return "RepairResult(REFUSED, %r)" % self.reason
        if not self.applied:
            return "RepairResult(inert)"
        return "RepairResult(%s)" % ", ".join(t for t, _d in self.applied)


def repair_is_inert(source, preamble=None, probe=None):
    """True iff :func:`repair` would return ``source`` untouched, given the
    same preamble/probe (and no compile_fn -- this helper has no such
    parameter, so it cannot also check the compile-driven math-wrap
    transform _repair applies when one is supplied).

    P6-N-02 (audit fix): previously ignored preamble/probe entirely,
    checking only structural validity -- so it reported inert for a
    document using \\includegraphics without \\usepackage{graphicx} even
    though repair() itself would insert the missing package for exactly
    that preamble. Now shares _needs_definedness with repair()'s own
    inertness check (the same function _repair calls), so the two can no
    longer disagree about the definedness-driven case. Cheap when
    preamble/probe are omitted -- _needs_definedness itself returns False
    immediately with nothing to ask -- so the default call remains the
    same fast structural-only check it always was.
    """
    if _lv.validate_structure(source):
        return False
    return not _needs_definedness(source, preamble, probe, None)


def repair(source, preamble=None, compile_fn=None, probe=None, log=None,
           kind=None, size_pt=None):
    """Repair ``source`` if -- and only if -- a proof warrants it.

    Returns a :class:`RepairResult`.  Never raises: a repairer that can throw
    on the export path is a repairer that can lose a document.

    With ``preamble`` None the definedness-driven transform is not attempted.
    With ``compile_fn`` None the compile-driven transform is not attempted.
    Neither omission can produce a wrong repair -- only fewer repairs, and a
    refusal instead of a guess.
    """
    try:
        return _repair(source, preamble, compile_fn, probe, log, kind,
                       size_pt)
    except Exception as exc:
        # An unexpected failure inside the repairer must never reach the
        # export.  Hand back exactly what was passed in.
        return RepairResult(source, refused=True,
                            reason="repairer raised %s: %s"
                                   % (exc.__class__.__name__, exc))


def _repair(source, preamble, compile_fn, probe, log, kind, size_pt):
    if not isinstance(source, str) or not source:
        return RepairResult(source)

    issues_before = _lv.validate_structure(source)

    # The inert path, which is the only path the current emitter takes.
    # Returning the SAME OBJECT makes inertness assertable by identity.
    # Must not fire while a compile-driven transform could still apply
    # (finding P3-L3, 2026-09-02 audit): _needs_definedness only catches
    # UNDEFINED commands, so a well-defined math-only command sitting in
    # text mode (e.g. \frac{1}{2} outside $...$) previously returned
    # unchanged here, never reaching TRANSFORM_WRAP_MATH_ONLY below even
    # though it is registered in TRANSFORMS and would have proven the fix
    # via a real compile.
    if (not issues_before
            and not _needs_definedness(source, preamble, probe, compile_fn)
            and not (compile_fn is not None and _needs_math_wrap(source))):
        return RepairResult(source, issues_before=issues_before,
                            issues_after=issues_before)

    text = source
    applied = []
    edits = 0
    passes = 0

    while passes < MAX_PASSES:
        passes += 1
        progressed = False
        for transform in TRANSFORMS:
            candidate, detail, weight = _attempt(transform, text, preamble,
                                                 compile_fn, probe)
            if candidate is None:
                continue
            if edits + weight > MAX_REPAIRS:
                return RepairResult(
                    source, refused=True, passes=passes,
                    reason="more than %d repairs on one emission -- the "
                           "emitter is broken, not the string" % MAX_REPAIRS,
                    issues_before=issues_before)
            text = candidate
            edits += weight
            applied.append((transform, detail))
            progressed = True
        if not progressed:
            break

    if not applied:
        # Something was wrong and nothing could be proven.  Hand the original
        # to the compiler so it produces its own diagnostic.
        return RepairResult(source, refused=True, passes=passes,
                            reason="no transform could prove a repair",
                            issues_before=issues_before)

    # A fixpoint is required: a further pass must change nothing.
    fixpoint, _detail = _one_pass(text, preamble, compile_fn, probe)
    if fixpoint is not None:
        return RepairResult(source, refused=True, passes=passes,
                            reason="repairs did not reach a fixpoint",
                            issues_before=issues_before)

    issues_after = _lv.validate_structure(text)
    if issues_after:
        return RepairResult(source, refused=True, passes=passes,
                            reason="the repaired string is still structurally "
                                   "broken",
                            issues_before=issues_before,
                            issues_after=issues_after)

    if log is not None:
        for transform, detail in applied:
            try:
                log.record(transform, kind=kind, detail=detail,
                           size_pt=size_pt, fragment=source)
            except Exception:
                pass

    return RepairResult(text, applied=applied, passes=passes,
                        issues_before=issues_before,
                        issues_after=issues_after)


def _one_pass(text, preamble, compile_fn, probe):
    """The first transform that would still fire, or ``(None, None)``."""
    for transform in TRANSFORMS:
        candidate, detail, _weight = _attempt(transform, text, preamble,
                                              compile_fn, probe)
        if candidate is not None:
            return candidate, detail
    return None, None


def _attempt(transform, text, preamble, compile_fn, probe):
    """``(candidate, detail, weight)``.  ``weight`` is the number of ATOMIC
    edits the candidate carries, which is what the runaway bound counts: one
    application of close-unclosed may close many frames, and twelve unclosed
    braces must not read as a single repair."""
    candidate, detail = _attempt_raw(transform, text, preamble, compile_fn,
                                     probe)
    if candidate is None:
        return None, None, 0
    if isinstance(detail, tuple):
        return candidate, detail[0], int(detail[1])
    return candidate, detail, 1


def _attempt_raw(transform, text, preamble, compile_fn, probe):
    if transform == TRANSFORM_CLOSE_UNCLOSED:
        return _close_unclosed(text)
    if transform == TRANSFORM_ESCAPE_COMMENT:
        return _escape_comment(text)
    if transform == TRANSFORM_INJECT_PACKAGE:
        return _inject_package(text, preamble, probe, compile_fn)
    if transform == TRANSFORM_WRAP_MATH_ONLY:
        return _wrap_math_only(text, preamble, compile_fn)
    return None, None


# ---------------------------------------------------------------------------
# Transform 1 -- close an unclosed group, math, environment or \left
# ---------------------------------------------------------------------------

def _close_unclosed(text):
    """Append the exact closers the automaton's own stack names.

    PROOF: the stack is not inferred from the text, it is the state the
    validator ended in, and it names every open frame with its kind, its name
    and the position it was opened at.  The closers are appended innermost
    first, which is the only order that can close them.  The repaired string
    must then validate clean, or the candidate is discarded.
    """
    validator = _lv.IncrementalValidator(text)
    if not validator.snapshots:
        return None, None
    stack = validator.snapshots[-1]
    if stack is None:
        return None, None

    closers = []
    described = []
    for node in stack.to_list():
        if node.kind == _lv.STACK_GROUP:
            closers.append("}")
            described.append("{ at %d:%d" % (node.line, node.column))
        elif node.kind == _lv.STACK_MATH:
            closer = _CLOSER_FOR_MATH.get(node.name)
            if closer is None:
                return None, None
            closers.append(closer)
            described.append("%s at %d:%d" % (node.name, node.line,
                                              node.column))
            # N-19 (2026-09-11 audit): an "inline-shift" closer is a bare
            # "$", and tokenize() (latex_validate.py) greedily lexes two
            # adjacent "$" characters as ONE TOKEN_MATH_SHIFT_DISPLAY ("$$"),
            # never as two separate inline shifts. When the unclosed
            # inline math is also the LAST open frame and the source's own
            # unmatched "$" is the final character (e.g. "$", "x$", "{x$"),
            # appending this closer does not produce a second, independent
            # inline shift -- it retokenizes the pair into one display-math
            # open with no matching "$$" close of its own, so the candidate
            # is itself unclosed math under a different name. The
            # round-trip check below (``validate_structure(candidate)``)
            # already catches this and declines correctly, returning the
            # original text unchanged with the compiler's own honest
            # unclosed-math diagnostic -- confirmed for exactly this case:
            # "$", "x$", and "{x$" all decline, 9/9 runs.
            #
            # This hazard is unique to "inline-shift" among the four
            # entries in _CLOSER_FOR_MATH: "$" is the only math delimiter
            # that is also a prefix of a DIFFERENT, longer token: "display-
            # shift" ("$$"), "inline-paren" ("\\)") and "display-bracket"
            # ("\\]") cannot collide with themselves this way. A correct
            # repair would need to insert something between the source's
            # trailing "$" and this closer (e.g. an empty group) to force
            # two separate tokens -- deliberately not attempted here: Rule
            # 1 (no heuristics) rules out guessing that boundary is safe
            # without checking it changes nothing visually, and confirming
            # that is exactly the "structural and render-parity validation"
            # this module does not currently have the tooling to perform,
            # in a project whose whole invariant is 1 sp. Refusing and
            # reporting the real diagnostic is strictly safer than shipping
            # an unverified boundary insertion.
        elif node.kind == _lv.STACK_ENVIRONMENT:
            if not node.name:
                return None, None
            closers.append("\\end{%s}" % node.name)
            described.append("\\begin{%s} at %d:%d" % (node.name, node.line,
                                                       node.column))
        elif node.kind == _lv.STACK_DELIMITER:
            # REFUSED, and this is the one case the round-trip criterion
            # caught in development.  ``\right.`` is the NULL delimiter: it
            # closes the pair and paints nothing.  The candidate therefore
            # compiles and validates clean while measuring 6.16 pt NARROWER
            # than ground truth at 12 pt, because the delimiter the author
            # actually had is not there.
            #
            # Guessing the mate from the opener would be a heuristic, and this
            # module does not act on heuristics (Rule 1).  There is no proof of
            # which delimiter was intended, so there is no repair -- the
            # original is returned and the compiler raises its own diagnostic,
            # which is strictly better than a silently narrower box in a
            # project whose invariant is 1 sp.
            return None, None
        else:
            return None, None

    if not closers:
        return None, None

    candidate = text + "".join(closers)
    if _lv.validate_structure(candidate):
        return None, None
    return candidate, ("closed %s" % ", ".join(described), len(closers))


# ---------------------------------------------------------------------------
# Transform 2 -- escape a literal % that is swallowing structure
# ---------------------------------------------------------------------------

def _escape_comment(text):
    """Escape one unescaped ``%`` whose comment is swallowing structure.

    PROOF: the structural verdict must FLIP from broken to clean when that one
    comment is escaped.  Nothing is inferred about the author's intent -- a
    comment that is genuinely a comment cannot flip the verdict, because the
    structure was already sound without the text it hides.

    This is the transform whose safety the build sheet's before/after box rule
    could not express: escaping the ``%`` deliberately CHANGES the box relative
    to the broken string, because the unescaped form swallows ink to end of
    line.  It restores the box relative to the CORRECT string, which is what
    the shipped harness gates by round trip.
    """
    if not _lv.validate_structure(text):
        return None, None
    tokens = _lv.tokenize(text)
    for token in tokens:
        if token.kind != _lv.TOKEN_COMMENT:
            continue
        candidate = text[:token.start] + "\\%" + text[token.start + 1:]
        if _lv.validate_structure(candidate):
            continue
        return candidate, ("escaped %% at %d:%d"
                           % (token.line, token.column), 1)
    return None, None


# ---------------------------------------------------------------------------
# Transform 3 -- inject a \usepackage the emission requires
# ---------------------------------------------------------------------------

def _inject_package(text, preamble, probe, compile_fn):
    """Add the one package that turns an UNDEFINED name into a DEFINED one.

    PROOF: the definedness probe reports the name UNDEFINED under this
    preamble, and DEFINED under this preamble plus the candidate package.  The
    format answers both questions; nothing here decides which package provides
    what.
    """
    effective = _effective_preamble(text, preamble)
    if effective is None:
        return None, None
    engine = probe if probe is not None else _lv.DefinednessProbe(
        compile_fn=compile_fn)

    defined_cs, defined_env = _lv.collect_defined_names(text)
    names = (_lv.collect_control_words(text)
             | _lv.collect_environment_names(text)) - defined_cs - defined_env
    if not names:
        return None, None
    states = engine.probe(sorted(names), effective)
    missing = sorted(n for n, state in states.items()
                     if state == _lv.UNDEFINED)
    if not missing:
        return None, None

    for package in CANDIDATE_PACKAGES:
        if ("\\usepackage{%s}" % package) in effective:
            continue
        extended = effective + "\\usepackage{%s}\n" % package
        resolved = engine.probe(missing, extended)
        if all(resolved.get(n) == _lv.DEFINED for n in missing):
            # The preamble is the caller's, not part of ``text``; the repair is
            # reported so the caller can add it, and the text is returned
            # unchanged only when the package is already there.  Injecting into
            # the emission itself would put a \usepackage after
            # \begin{document}, which is an error, so the injection point is
            # the preamble and the candidate carries it.
            carried = _with_preamble_package(text, package)
            if carried is None:
                return None, None
            return carried, ("injected \\usepackage{%s} for %s"
                             % (package, ", ".join(missing)), 1)
    return None, None


def _effective_preamble(text, preamble):
    """The preamble the repair will actually be judged against.

    When ``text`` is a FULL document its own preamble is what governs it, and
    that is what the transform edits.  Proving against the caller's copy while
    editing the document's own is how the transform fired forever without
    reaching a fixpoint -- the proof never saw its own effect.  Returns None
    when there is nothing to judge against.
    """
    marker = "\\begin{document}"
    index = text.find(marker)
    if index >= 0:
        return text[:index]
    return preamble


def _with_preamble_package(text, package):
    """Insert ``\\usepackage{package}`` immediately before ``\\begin{document}``.

    Only meaningful when ``text`` is a FULL document.  A fragment has no
    ``\\begin{document}`` and cannot carry a package line, so the candidate is
    rejected rather than mangled -- the caller's preamble is the right place
    and this transform declines rather than writing an illegal one.
    """
    marker = "\\begin{document}"
    index = text.find(marker)
    if index < 0:
        return None
    return text[:index] + "\\usepackage{%s}\n" % package + text[index:]


# ---------------------------------------------------------------------------
# Transform 4 -- wrap a math-only command that leaked into text mode
# ---------------------------------------------------------------------------

def _wrap_math_only(text, preamble, compile_fn):
    """Wrap a math-only command sitting in text mode in ``$...$``.

    PROOF: a real compile SUCCEEDS on the candidate where it FAILED on the
    original.  ``MATH_ONLY_COMMANDS`` only bounds which tokens are worth
    trying; it never decides that a repair is warranted.
    """
    if compile_fn is None or preamble is None:
        return None, None
    tokens = _lv.tokenize(text)
    if not _compiles(text, preamble, compile_fn) is False:
        return None, None

    depth = 0
    for index, token in enumerate(tokens):
        if token.kind in (_lv.TOKEN_MATH_SHIFT,
                          _lv.TOKEN_MATH_SHIFT_DISPLAY):
            depth = 0 if depth else 1
            continue
        if token.kind == _lv.TOKEN_CONTROL_SYMBOL and token.value in "()[]":
            depth = 1 if token.value in "([" else 0
            continue
        if depth:
            continue
        if token.kind != _lv.TOKEN_CONTROL_WORD:
            continue
        if token.value not in MATH_ONLY_COMMANDS:
            continue
        end = _argument_end(tokens, index)
        candidate = (text[:token.start] + "$"
                     + text[token.start:end] + "$" + text[end:])
        if _lv.validate_structure(candidate):
            continue
        if _compiles(candidate, preamble, compile_fn) is True:
            return candidate, ("wrapped \\%s at %d:%d in $...$"
                               % (token.value, token.line, token.column), 1)
    return None, None


def _argument_end(tokens, index):
    """The end offset of the command at ``index`` plus its braced arguments."""
    end = tokens[index].end
    cursor = index + 1
    while cursor < len(tokens) and tokens[cursor].kind == _lv.TOKEN_GROUP_OPEN:
        depth = 0
        while cursor < len(tokens):
            if tokens[cursor].kind == _lv.TOKEN_GROUP_OPEN:
                depth += 1
            elif tokens[cursor].kind == _lv.TOKEN_GROUP_CLOSE:
                depth -= 1
                if depth == 0:
                    end = tokens[cursor].end
                    cursor += 1
                    break
            cursor += 1
        else:
            break
    return end


def _compiles(text, preamble, compile_fn):
    """True / False from a real compile, or None when it could not be run."""
    import shutil
    import tempfile
    if compile_fn is None:
        return None
    body = text
    source = (body if "\\begin{document}" in body
              else preamble + "\\begin{document}\n" + body
              + "\n\\end{document}\n")
    workdir = tempfile.mkdtemp(prefix="monolith_repair_")
    try:
        return bool(compile_fn(source, workdir))
    except Exception:
        return None
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _needs_definedness(source, preamble, probe, compile_fn):
    """True iff a definedness-driven repair could possibly apply.

    Kept cheap and conservative: with no preamble and no probe there is
    nothing to ask, so the inert path is taken.  Being conservative here can
    only cause a refusal, never a wrong repair.

    LQ-07 (Phase 2 audit): this used to probe against the raw ``preamble``
    parameter -- the CALLER's own separate copy -- instead of
    ``_effective_preamble(source, preamble)``, which ``_inject_package``
    below already correctly uses (a fix made once before, per that
    function's own docstring, for the identical "proving against the
    caller's copy while editing the document's own" defect). When
    ``source`` is a full document, ITS OWN embedded preamble is what
    actually governs it once ``_inject_package`` has edited it there -- so
    a second ``repair()`` call on an already-repaired document found this
    gate still testing the caller's stale, separate ``preamble`` copy
    (never updated by the first call, since the injected package lives in
    the returned TEXT, not in the caller's variable), wrongly concluding a
    repair was still needed, entering the loop, finding nothing left to
    prove, and refusing -- confirmed directly with a controlled probe: a
    full document needing one package repairs cleanly on the first call,
    then refuses ("no transform could prove a repair") on an identical
    second call over its own already-correct output, where the correct
    result is inert. Using the same effective-preamble resolution here
    that the transform itself already uses closes that gap by construction
    -- the gate and the transform can no longer disagree about which
    preamble governs.
    """
    if preamble is None:
        return False
    if probe is None and compile_fn is None:
        return False
    try:
        effective = _effective_preamble(source, preamble)
        if effective is None:
            return False
        engine = probe if probe is not None else _lv.DefinednessProbe(
            compile_fn=compile_fn)
        defined_cs, defined_env = _lv.collect_defined_names(source)
        names = (_lv.collect_control_words(source)
                 | _lv.collect_environment_names(source)) \
            - defined_cs - defined_env
        if not names:
            return False
        states = engine.probe(sorted(names), effective)
        return any(state == _lv.UNDEFINED for state in states.values())
    except Exception:
        return False


def _needs_math_wrap(source):
    """True iff a math-only command appears outside math mode -- the cheap,
    lexical pre-check that decides whether the inert path may be taken
    (finding P3-L3, 2026-09-02 audit), without paying for a real compile on
    every emission.

    Mirrors the depth-tracking _wrap_math_only already does when it commits
    to a candidate; MATH_ONLY_COMMANDS only bounds which tokens are worth a
    compile-driven proof -- this never decides on its own that a repair is
    warranted, exactly like _needs_definedness above.
    """
    try:
        tokens = _lv.tokenize(source)
    except Exception:
        return False
    depth = 0
    for token in tokens:
        if token.kind in (_lv.TOKEN_MATH_SHIFT, _lv.TOKEN_MATH_SHIFT_DISPLAY):
            depth = 0 if depth else 1
            continue
        if token.kind == _lv.TOKEN_CONTROL_SYMBOL and token.value in "()[]":
            depth = 1 if token.value in "([" else 0
            continue
        if depth:
            continue
        if (token.kind == _lv.TOKEN_CONTROL_WORD
                and token.value in MATH_ONLY_COMMANDS):
            return True
    return False


def confluent(source, preamble=None, compile_fn=None, probe=None):
    """True iff every ordering of the applicable transforms gives one result.

    Exposed so the shipped harness can assert order independence directly
    rather than taking the canonical order on trust.  Returns True when fewer
    than two transforms apply, since a single transform is trivially
    confluent.
    """
    results = set()
    for order in itertools.permutations(TRANSFORMS):
        text = source
        for _ in range(MAX_PASSES):
            progressed = False
            for transform in order:
                candidate, _detail, _w = _attempt(transform, text, preamble,
                                                  compile_fn, probe)
                if candidate is not None:
                    text = candidate
                    progressed = True
            if not progressed:
                break
        results.add(text)
    return len(results) <= 1
