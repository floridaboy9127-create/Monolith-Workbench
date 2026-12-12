# -*- coding: utf-8 -*-
"""Pure math serialization and operator-recognition helpers.

This module intentionally depends only on duck-typed glyph values and on
``math_alphabets``, the pure table of math alphabets (which a glyph's alphabet
decides: whether a letter is upright, and the command that writes it).  It does
not import rendering, layout, canvas, font, or structure modules.
"""

from .math_alphabets import alphabet_command, is_operator_letter, is_upright
# --------------------------------------------------------------------------
# Glyph-character -> LaTeX-command translation.
#
# Glyphs carry the literal Unicode character the user typed or picked
# (e.g. the symbol panel inserts a glyph whose .char is "\u2264").  When a
# math structure emits its slot content it sits inside math mode ($...$ /
# cases / matrix / etc.), and pdflatex's default setup has NO definition for
# raw Unicode math symbols, so a single such character aborts the whole
# compile ("Unicode character ... not set up for use with LaTeX").  Every
# character that the symbol panel can produce, plus the ASCII characters that
# are special to (La)TeX, is mapped here to a math-mode-safe command.  Control
# words carry a trailing space so a following letter/digit cannot glue onto
# the command name (e.g. "4\u2264" -> "4\\leq " not "4\\leqfoo").  Characters
# absent from this map (plain ASCII letters, digits, + - = < > ( ) [ ] . , and
# the like) are valid in math mode and pass through verbatim, so non-symbol
# slots are byte-for-byte unchanged.
# --------------------------------------------------------------------------
_MATH_UNICODE_TO_LATEX = {
    # ---- LaTeX-special ASCII (would break or misparse a math compile) ----
    "\\": r"\backslash ",
    "{":  r"\{",
    "}":  r"\}",
    "$":  r"\$",
    "&":  r"\&",
    "#":  r"\#",
    "%":  r"\%",
    "_":  r"\_",
    "^":  r"{\char94}",
    "~":  r"\sim ",
    # ---- Greek lowercase ----
    "\u03b1": r"\alpha ",   "\u03b2": r"\beta ",    "\u03b3": r"\gamma ",
    "\u03b4": r"\delta ",   "\u03b5": r"\varepsilon ", "\u03b6": r"\zeta ",
    "\u03b7": r"\eta ",     "\u03b8": r"\theta ",   "\u03b9": r"\iota ",
    "\u03ba": r"\kappa ",   "\u03bb": r"\lambda ",  "\u03bc": r"\mu ",
    "\u03bd": r"\nu ",      "\u03be": r"\xi ",      "\u03bf": r"o",
    "\u03c0": r"\pi ",      "\u03c1": r"\rho ",     "\u03c3": r"\sigma ",
    "\u03c4": r"\tau ",     "\u03c5": r"\upsilon ", "\u03c6": r"\varphi ",
    "\u03c7": r"\chi ",     "\u03c8": r"\psi ",     "\u03c9": r"\omega ",
    # ---- Greek uppercase (those without a command map to their Latin twin) ----
    "\u0391": r"A", "\u0392": r"B", "\u0393": r"\Gamma ", "\u0394": r"\Delta ",
    "\u0395": r"E", "\u0396": r"Z", "\u0397": r"H", "\u0398": r"\Theta ",
    "\u0399": r"I", "\u039a": r"K", "\u039b": r"\Lambda ", "\u039c": r"M",
    "\u039d": r"N", "\u039e": r"\Xi ", "\u039f": r"O", "\u03a0": r"\Pi ",
    "\u03a1": r"P", "\u03a3": r"\Sigma ", "\u03a4": r"T", "\u03a5": r"\Upsilon ",
    "\u03a6": r"\Phi ", "\u03a7": r"X", "\u03a8": r"\Psi ", "\u03a9": r"\Omega ",
    # ---- Variant Greek ----
    "\u03f5": r"\epsilon ", "\u03d1": r"\vartheta ", "\u03d6": r"\varpi ",
    "\u03f1": r"\varrho ",  "\u03c2": r"\varsigma ", "\u03d5": r"\phi ",
    "\u03f0": r"\varkappa ", "\u03f4": r"\varTheta ",
    # ---- Number sets ----
    "\u211d": r"\mathbb{R}", "\u2115": r"\mathbb{N}", "\u2124": r"\mathbb{Z}",
    "\u211a": r"\mathbb{Q}", "\u2102": r"\mathbb{C}", "\u2119": r"\mathbb{P}",
    "\u2135": r"\aleph ",    "\u2118": r"\wp ",
    # ---- Relations ----
    "\u2260": r"\neq ",   "\u2248": r"\approx ", "\u2261": r"\equiv ",
    "\u223c": r"\sim ",   "\u2243": r"\simeq ",  "\u2245": r"\cong ",
    "\u2264": r"\leq ",   "\u2265": r"\geq ",    "\u226a": r"\ll ",
    "\u226b": r"\gg ",    "\u227a": r"\prec ",   "\u227b": r"\succ ",
    "\u2aaf": r"\preceq ", "\u2ab0": r"\succeq ", "\u221d": r"\propto ",
    "\u22a5": r"\perp ",  "\u2225": r"\parallel ",
    # ---- Set theory ----
    "\u2208": r"\in ",    "\u2209": r"\notin ",  "\u220b": r"\ni ",
    "\u220c": r"\not\ni ", "\u2282": r"\subset ", "\u2283": r"\supset ",
    "\u2286": r"\subseteq ", "\u2287": r"\supseteq ", "\u228a": r"\subsetneq ",
    "\u228b": r"\supsetneq ", "\u222a": r"\cup ", "\u2229": r"\cap ",
    "\u2205": r"\emptyset ", "\u2216": r"\setminus ", "\u2294": r"\sqcup ",
    "\u2293": r"\sqcap ",
    # ---- Logic ----
    "\u2200": r"\forall ", "\u2203": r"\exists ", "\u2204": r"\nexists ",
    "\u00ac": r"\neg ",    "\u2227": r"\wedge ",  "\u2228": r"\vee ",
    "\u22a2": r"\vdash ",  "\u22a8": r"\models ", "\u2234": r"\therefore ",
    "\u2235": r"\because ",
    # ---- Operators ----
    "\u00b1": r"\pm ",    "\u2213": r"\mp ",     "\u00d7": r"\times ",
    "\u00b7": r"\cdot ",  "\u00f7": r"\div ",    "\u2217": r"\ast ",
    # DOT OPERATOR: same command as U+00B7 MIDDLE DOT.  Without this entry it
    # exports as the raw char and pdflatex aborts ("Unicode character not set
    # up for use with LaTeX"); every other classified operator already maps.
    "\u22c5": r"\cdot ",
    "\u2295": r"\oplus ", "\u2296": r"\ominus ", "\u2297": r"\otimes ",
    "\u2299": r"\odot ",  "\u2298": r"\oslash ", "\u2211": r"\sum ",
    "\u220f": r"\prod ",  "\u2210": r"\coprod ", "\u222b": r"\int ",
    "\u222e": r"\oint ",  "\u222c": r"\iint ",   "\u222d": r"\iiint ",
    "\u221a": r"\surd ",  "\u221b": r"\sqrt[3]{}", "\u221c": r"\sqrt[4]{}",
    "\u2207": r"\nabla ", "\u2202": r"\partial ", "\u2206": r"\Delta ",
    # ---- Misc math ----
    "\u221e": r"\infty ", "\u2220": r"\angle ",  "\u2221": r"\measuredangle ",
    "\u2222": r"\sphericalangle ", "\u2032": r"\prime ",
    "\u2033": r"{\prime\prime}", "\u2034": r"{\prime\prime\prime}",
    "\u2026": r"\ldots ", "\u22ef": r"\cdots ",  "\u22ee": r"\vdots ",
    "\u22f1": r"\ddots ", "\u2113": r"\ell ",    "\u210f": r"\hbar ",
    "\u211c": r"\Re ",    "\u2111": r"\Im ",
    # ---- Arrows ----
    "\u2192": r"\rightarrow ", "\u2190": r"\leftarrow ", "\u2191": r"\uparrow ",
    "\u2193": r"\downarrow ", "\u2194": r"\leftrightarrow ", "\u2195": r"\updownarrow ",
    "\u21d2": r"\Rightarrow ", "\u21d0": r"\Leftarrow ", "\u21d1": r"\Uparrow ",
    "\u21d3": r"\Downarrow ", "\u21d4": r"\Leftrightarrow ", "\u21d5": r"\Updownarrow ",
    "\u21a6": r"\mapsto ", "\u21aa": r"\hookrightarrow ", "\u21a9": r"\hookleftarrow ",
    "\u21cc": r"\rightleftharpoons ", "\u2197": r"\nearrow ", "\u2198": r"\searrow ",
    "\u2199": r"\swarrow ", "\u2196": r"\nwarrow ", "\u21a3": r"\rightarrowtail ",
    "\u21a0": r"\twoheadrightarrow ", "\u27f6": r"\longrightarrow ",
    "\u27f5": r"\longleftarrow ",
    # ---- Typographic punctuation that needs commands in math mode ----
    "\u27e8": r"\langle ", "\u27e9": r"\rangle ", "\u230a": r"\lfloor ",
    "\u230b": r"\rfloor ", "\u2308": r"\lceil ",  "\u2309": r"\rceil ",
    "\u2016": r"\|",       "\u2014": r"\text{---}", "\u2013": r"\text{--}",
    # ---- Currency & typographic (P2-M-01, 2026-09-12 audit fix) ----
    # These 15 characters are in the symbol palette (monolith_core.symbols)
    # and are fully covered by the ordinary-text encoder
    # (monolith_core.latex_escape.SYMBOL_LATEX), but were absent here, so
    # _char_to_latex's dict.get(ch, ch) fallback let them reach $...$ export
    # unmapped -- U+20BF (Bitcoin) aborted the pdflatex compile outright, and
    # the other 14 produced invalid-in-math-mode diagnostics.  None of the 15
    # is a math operator; each is a text-mode glyph, so -- exactly like the
    # \u2014/\u2013 dash entries immediately above -- it is wrapped in
    # \text{...} (amsmath, already loaded by every preamble in this project)
    # rather than given a bare math command.  \text{...} switches into text
    # mode locally, so the SAME command string already proven correct for
    # ordinary text in latex_escape.py's SYMBOL_LATEX table (\textcent,
    # \pounds, \textyen, \S, \textcopyright, \textregistered, \textdegree,
    # \P, \dag, \ddag, \textbullet, \texteuro, \texttrademark; all via the
    # textcomp package, already loaded) is reused verbatim rather than
    # re-derived, so the two tables cannot silently diverge on what a given
    # character means.  The Korean-won and Bitcoin glyphs have no standard
    # command; both resolve to the project's own \MonolithWon / \MonolithBtc
    # preamble macros (also already loaded by every preamble), which are
    # themselves defined as \mbox{...} and are therefore already math-mode-
    # safe unwrapped.  Real pdflatex compilation (amsmath, amssymb, textcomp,
    # lmodern preamble matching the exporter's own) confirms all 15 compile
    # cleanly in $...$, isolated and combined, with zero errors or
    # diagnostics.
    "\u00a2": r"\text{\textcent}", "\u00a3": r"\text{\pounds}",
    "\u00a5": r"\text{\textyen}", "\u00a7": r"\text{\S}",
    "\u00a9": r"\text{\textcopyright}", "\u00ae": r"\text{\textregistered}",
    "\u00b0": r"\text{\textdegree}", "\u00b6": r"\text{\P}",
    "\u2020": r"\text{\dag}", "\u2021": r"\text{\ddag}",
    "\u2022": r"\text{\textbullet}", "\u20a9": r"\MonolithWon",
    "\u20ac": r"\text{\texteuro}", "\u20bf": r"\MonolithBtc",
    "\u2122": r"\text{\texttrademark}",
}
# LaTeX's calligraphic capitals (\mathcal): each ASCII capital's Unicode
# MATHEMATICAL SCRIPT CAPITAL -- eight of them in the Letterlike Symbols block,
# where Unicode placed them before the Mathematical Alphanumerics -- mapped to
# its letter. The one source of this set: the vocabulary below, the glyph
# advance slots (math_layout: OMS, the capital's slot, from which \mathcal
# sets it), and the canvas's calligraphic face all derive from it.
_LETTERLIKE_SCRIPT = {"B": 0x212C, "E": 0x2130, "F": 0x2131, "H": 0x210B,
                      "I": 0x2110, "L": 0x2112, "M": 0x2133, "R": 0x211B}
CALLIGRAPHIC_CAPITALS = {
    chr(_LETTERLIKE_SCRIPT.get(letter, 0x1D49C + index)): letter
    for index, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ")}
_MATH_UNICODE_TO_LATEX.update(
    (char, "\\mathcal{%s}" % letter)
    for char, letter in CALLIGRAPHIC_CAPITALS.items())


def _char_to_latex(ch):
    """Translate a single glyph character to math-mode-safe LaTeX.

    Returns the mapped command for symbols in _MATH_UNICODE_TO_LATEX, and the
    character itself for everything else (plain ASCII that is already valid in
    math mode).  Pure and side-effect free.
    """
    return _MATH_UNICODE_TO_LATEX.get(ch, ch)


# ---------------------------------------------------------------------------
# WP-MM-3: inline operator-name recognition (typed \sin / \cos / ...)
# ---------------------------------------------------------------------------
# By WP-MM-2 a math-pen run of letters typed on the line -- s, i, n -- is a
# sequence of math-italic Ord glyphs, exported as $sin$ (italic s.i.n).  A
# multi-letter operator NAME must instead be set UPRIGHT and exported as its
# \-command (\sin), set as a single \mathop so TeX gives it the operator-class
# thin space to its operand -- the standard typography for function names.
#
# MATH_OPERATOR_NAMES is the single authority for which typed letter tokens are
# operator names and what command each emits.  It is deliberately its OWN data
# table, distinct from LIMIT_OPERATORS (the limit STRUCTURE, which carries
# under-slots and amsopn word gaps): two different input constructs, each with
# its own table -- no shared LOGIC to duplicate.
#
# Scope is the amsmath log-like operators that are ONE upright word with NO
# internal spacing, so a name's box width equals the sum of its upright-roman
# advances plus its trailing italic correction -- exactly what
# _operator_name_layout_pt reproduces to 0 sp against pdflatex.  The multi-word
# names (\limsup, \liminf and the var* forms) carry an internal amsopn \, and
# are intentionally EXCLUDED here; the Limit structure owns those.
MATH_OPERATOR_NAMES = {
    "arccos": "\\arccos", "arcsin": "\\arcsin", "arctan": "\\arctan",
    "arg": "\\arg", "cos": "\\cos", "cosh": "\\cosh", "cot": "\\cot",
    "coth": "\\coth", "csc": "\\csc", "deg": "\\deg", "det": "\\det",
    "dim": "\\dim", "exp": "\\exp", "gcd": "\\gcd", "hom": "\\hom",
    "inf": "\\inf", "ker": "\\ker", "lg": "\\lg", "lim": "\\lim",
    "ln": "\\ln", "log": "\\log", "max": "\\max", "min": "\\min",
    "Pr": "\\Pr", "sec": "\\sec", "sin": "\\sin", "sinh": "\\sinh",
    "sup": "\\sup", "tan": "\\tan", "tanh": "\\tanh",
}


def _math_glyph_level(g):
    """The super/subscript nesting level of a glyph (0 = on the baseline).

    Mirrors the level derivation used by the FlowEngine spacing pass and by
    math_spacing.atom_gaps, so the operator-name recognizer sees a token
    exactly as those paths do.  Pure and side-effect free.
    """
    sup = int(getattr(g, "superscript_level", 0) or 0)
    sub = int(getattr(g, "subscript_level", 0) or 0)
    return sup if sup > 0 else (sub if sub > 0 else 0)


def is_formula_space(glyph):
    """Whether ``glyph`` is a space in a formula -- the one a source's
    ``\\sin x`` keeps between an operator name and the letter after it
    (math_import), so the two are not read as one name: TeX's math mode sets
    nothing for a space, so it is no atom of the formula, has no width and
    sets no glue (the operator's spacing is the atoms' around it)."""
    return bool(getattr(glyph, "math", False)) \
        and getattr(glyph, "char", "") == " "


def operator_name_spans(glyphs):
    """Recognize inline math operator names in a glyph sequence.

    Returns a list of ``(start, end, name)`` tuples (``end`` exclusive), one per
    MAXIMAL token of consecutive glyphs that are ALL: a single ASCII letter, on
    the baseline (level 0), and at one common ``size_pt`` -- whose concatenated
    characters exactly equal a key of ``MATH_OPERATOR_NAMES``.  Any non-letter
    glyph, a level change or a size change bounds the token; a token that is not
    a known name yields no span (its letters stay math-italic).

    An operator name ``\\operatorname`` sets is marked on its letters
    (``math_alphabets.OPERATOR``) rather than known by name: every MAXIMAL run
    of such letters on the baseline at one ``size_pt`` is one span, whatever
    its letters (``name`` its text). A marked letter is upright, so it never
    joins a token of the default alphabet.

    Maximality is what makes the exported control word safe: the glyph after a
    recognized span is never another same-level same-size letter, so ``\\sin``
    is always terminated by a non-letter or the segment end -- never ``\\sinx``.

    Pure and side-effect free.  The SAME recognizer feeds the canvas advance,
    the canvas paint and the LaTeX export, so the three cannot disagree about
    which letters form an operator name.
    """
    spans = []
    n = len(glyphs)
    i = 0
    while i < n:
        g = glyphs[i]
        ch = getattr(g, "char", "")
        if is_operator_letter(g) and _math_glyph_level(g) == 0:
            size0 = getattr(g, "size_pt", None)
            j = i + 1
            while j < n and is_operator_letter(glyphs[j]) \
                    and _math_glyph_level(glyphs[j]) == 0 \
                    and getattr(glyphs[j], "size_pt", None) == size0:
                j += 1
            spans.append((i, j, "".join(getattr(glyphs[k], "char", "")
                                        for k in range(i, j))))
            i = j
            continue
        # A letter of an upright math alphabet (\mathrm{sin}) is set as
        # letters, not as an operator name: it bounds a token.
        if not (len(ch) == 1 and ch.isascii() and ch.isalpha()
                and _math_glyph_level(g) == 0 and not is_upright(g)):
            i += 1
            continue
        size0 = getattr(g, "size_pt", None)
        j = i + 1
        while j < n:
            gj = glyphs[j]
            cj = getattr(gj, "char", "")
            if not (len(cj) == 1 and cj.isascii() and cj.isalpha()
                    and _math_glyph_level(gj) == 0 and not is_upright(gj)
                    and getattr(gj, "size_pt", None) == size0):
                break
            j += 1
        token = "".join(getattr(glyphs[k], "char", "") for k in range(i, j))
        if token in MATH_OPERATOR_NAMES:
            spans.append((i, j, token))
        i = j
    return spans


def math_run_to_latex(glyphs):
    """LaTeX math body for one inline-math ``$...$`` segment (space-free).

    A recognized operator name emits its ``\\command`` (one \\mathop) -- a
    marked one (``math_alphabets.OPERATOR``) ``\\operatorname{name}``; every
    other glyph emits via ``_char_to_latex`` -- the SAME per-character converter
    WP-MM-2 already used -- so a segment with NO operator name is byte-for-byte
    identical to before.  The recognizer is ``operator_name_spans``, the
    identical one the canvas advance and paint consult.
    """
    spans = operator_name_spans(glyphs)
    start_cmd = {a: ("\\operatorname{%s}" % name
                     if is_operator_letter(glyphs[a])
                     else MATH_OPERATOR_NAMES[name])
                 for (a, _b, name) in spans}
    interior = set()
    for (a, b, _name) in spans:
        interior.update(range(a + 1, b))
    out = []
    i = 0
    while i < len(glyphs):
        g = glyphs[i]
        command = alphabet_command(g)
        if i in start_cmd:
            out.append(start_cmd[i])
        elif i in interior:
            pass
        elif command is not None:
            # A run of one math alphabet: \mathrm{...} / \mathbf{...}.
            j = i
            while j < len(glyphs) and alphabet_command(glyphs[j]) == command:
                j += 1
            out.append(command + "{" + "".join(
                _char_to_latex(getattr(glyphs[k], "char", ""))
                for k in range(i, j)) + "}")
            i = j
            continue
        else:
            out.append(_char_to_latex(getattr(g, "char", "")))
        i += 1
    return "".join(out)


# --------------------------------------------------------------------------
# Shared structure-content recipes.
#
# The InsertEllipsisMatrix / InsertNestedRadical commands (monolith_qt.commands)
# and the figure editor's math-figure builders (monolith_qt.figure_editor) each
# assemble the SAME textual content from the same dialog fields; before the
# 2026-09-07 audit (D-14) each side carried its own copy of these rules.  They
# are pure text/dict helpers, so they live here in the Qt-free syntax layer and
# both callers wrap the result in Glyphs themselves.
# --------------------------------------------------------------------------

# Ellipsis characters (already mapped to \cdots / \vdots / \ddots by the
# glyph -> LaTeX table above).
ELLIPSIS_CDOTS = "\u22ef"   # horizontal (midline)  -> \cdots
ELLIPSIS_VDOTS = "\u22ee"   # vertical              -> \vdots
ELLIPSIS_DDOTS = "\u22f1"   # diagonal              -> \ddots


def ellipsis_subscript(i, n):
    """The displayed subscript for position ``i`` in a run of ``n``: ``'1'``
    at the start, ``'n'`` at the end, otherwise the 1-based number."""
    if i == 0:
        return "1"
    if i == n - 1:
        return "n"
    return str(i + 1)


def ellipsis_matrix_cells(rows, cols, symbol):
    r"""The conventional ``rows x cols`` ellipsis-matrix content as a grid of
    cell TEXT (``list[list[str]]``): the penultimate row holds ``\vdots``,
    the penultimate column ``\cdots``, their crossing ``\ddots``, and every
    other cell ``symbol`` followed by its row and column subscripts.  The
    caller converts each text to glyphs.  Requires ``rows >= 3`` and
    ``cols >= 3`` (the callers validate; below that the ellipsis row / column
    index would collide with a corner)."""
    er = rows - 2   # ellipsis row index
    ec = cols - 2   # ellipsis column index
    grid = []
    for r in range(rows):
        row = []
        for c in range(cols):
            if r == er and c == ec:
                text = ELLIPSIS_DDOTS
            elif r == er:
                text = ELLIPSIS_VDOTS
            elif c == ec:
                text = ELLIPSIS_CDOTS
            else:
                text = (symbol + ellipsis_subscript(r, rows)
                        + ellipsis_subscript(c, cols))
            row.append(text)
        grid.append(row)
    return grid


def nested_radical_level_index(level):
    """A nested-radical level's nth-root index as a fresh glyph list, or
    ``None`` when the level has none (a plain square root there).  ``level``
    is the dialog's per-level dict; its ``"index"`` entry is a glyph sequence
    or empty."""
    idx = level.get("index")
    if idx and len(idx) > 0:
        return list(idx)
    return None


# Stable public protocol for serializers/importers. The immutable mapping keeps
# callers from mutating the engine's canonical Unicode conversion registry.
from types import MappingProxyType as _MappingProxyType

MATH_UNICODE_TO_LATEX = _MappingProxyType(dict(_MATH_UNICODE_TO_LATEX))
char_to_latex = _char_to_latex
math_glyph_level = _math_glyph_level


__all__ = (
    'char_to_latex', 'math_glyph_level', 'MATH_UNICODE_TO_LATEX',
    'MATH_OPERATOR_NAMES',
    'operator_name_spans', 'math_run_to_latex',
    'ELLIPSIS_CDOTS', 'ELLIPSIS_VDOTS', 'ELLIPSIS_DDOTS',
    'ellipsis_subscript', 'ellipsis_matrix_cells',
    'nested_radical_level_index',
)
