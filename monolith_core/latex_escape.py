# -*- coding: utf-8 -*-
"""monolith_core.latex_escape -- the single shared text-to-LaTeX encoder.

Finding P2-H3, 2026-09-02 audit: table cells, figure labels, and text-box
runs each had their OWN local, ASCII-only escaping function -- three
independent reimplementations of the same ten-character LaTeX-special
table, none of them also consulting the Symbol-panel translation table
the main document body already used.  A Symbol-panel character such as
alpha or <= compiled correctly in ordinary body text but reached pdflatex
completely raw -- and aborted the compile -- from inside a table cell, a
figure label, or a text box.  This module is the ONE shared encoder every
text-bearing component now calls, so that gap cannot recur component by
component.

Qt-free: pure data tables plus a stateless per-character mapping function,
importable from monolith_core alone.  monolith_qt.commands (body text,
bibliography fields), monolith_core.table_model (table cells),
monolith_core.draw_primitives (figure labels), and
monolith_core.text_box_model (text-box runs, including its own
ligature-breaking wrapper) all import escape_latex from here rather than
each carrying its own copy.
"""

import contextlib
import contextvars
from types import MappingProxyType

from .fixed_spaces import FIXED_SPACES


# ============================================================================
# LaTeX text escaping tables
#
# Two disjoint maps drive _escape_latex.  LATEX_SPECIALS holds the ten ASCII
# characters that are syntactically special to LaTeX in text mode.  SYMBOL_LATEX
# holds every NON-ASCII glyph the Symbol panel (monolith_qt.symbol_panel) can
# insert -- Greek, blackboard sets, relations, set-theory, logic, operators,
# misc-math, arrows, the non-ASCII delimiters/dashes, and currency/misc text
# symbols.  pdflatex (T1/lmodern, text mode) cannot typeset those Unicode
# glyphs directly and aborts the whole compile on the first one ("Unicode
# character ... not set up for use with LaTeX"); each is therefore translated
# to its established LaTeX command.  Math glyphs use \ensuremath{...} so the
# replacement is valid whether the surrounding context is text or math; text
# symbols use their text-mode command.  Every replacement ends past any space
# the command could gobble.  The two currency glyphs without a standard
# command (won, bitcoin) resolve to the \Monolith* macros defined in the
# preamble.  The key sets are disjoint and every key is > U+007F, so ASCII
# text -- including the panel's ASCII members ( ) [ ] = < > + - . , etc. --
# is never touched and renders exactly as before.
# ============================================================================

LATEX_SPECIALS = {
    "\\": "\\textbackslash{}",
    "&":  "\\&",
    "%":  "\\%",
    "$":  "\\$",
    "#":  "\\#",
    "_":  "\\_",
    "{":  "\\{",
    "}":  "\\}",
    "~":  "\\textasciitilde{}",
    "^":  "\\textasciicircum{}",
}

# The accents LaTeX sets alone -- an accent over nothing, ``\\~{}`` and
# ``\\^{}`` -- each written as the character naming that spacing accent
# (U+02DC SMALL TILDE, U+02C6 MODIFIER LETTER CIRCUMFLEX ACCENT). pdflatex
# sets each with the T1 accent's own glyph (slot 3, slot 2: measured with
# \\showbox), which Latin Modern's OpenType faces hold at those code points;
# LaTeX's utf8 reading of the two characters (\\textasciitilde,
# \\textasciicircum, utf8enc.dfu) is another glyph, so the export writes the
# accent.
BARE_ACCENTS = {
    "\u02dc": "\\~{}",
    "\u02c6": "\\^{}",
}

SYMBOL_LATEX = {
    # -- Greek lowercase (U+03B1..) ---------------------------------------
    "\u03b1": "\\ensuremath{\\alpha}",
    "\u03b2": "\\ensuremath{\\beta}",
    "\u03b3": "\\ensuremath{\\gamma}",
    "\u03b4": "\\ensuremath{\\delta}",
    "\u03b5": "\\ensuremath{\\varepsilon}",
    "\u03b6": "\\ensuremath{\\zeta}",
    "\u03b7": "\\ensuremath{\\eta}",
    "\u03b8": "\\ensuremath{\\theta}",
    "\u03b9": "\\ensuremath{\\iota}",
    "\u03ba": "\\ensuremath{\\kappa}",
    "\u03bb": "\\ensuremath{\\lambda}",
    "\u03bc": "\\ensuremath{\\mu}",
    "\u03bd": "\\ensuremath{\\nu}",
    "\u03be": "\\ensuremath{\\xi}",
    "\u03bf": "\\ensuremath{o}",
    "\u03c0": "\\ensuremath{\\pi}",
    "\u03c1": "\\ensuremath{\\rho}",
    "\u03c3": "\\ensuremath{\\sigma}",
    "\u03c4": "\\ensuremath{\\tau}",
    "\u03c5": "\\ensuremath{\\upsilon}",
    "\u03c6": "\\ensuremath{\\varphi}",
    "\u03c7": "\\ensuremath{\\chi}",
    "\u03c8": "\\ensuremath{\\psi}",
    "\u03c9": "\\ensuremath{\\omega}",
    # -- Greek uppercase (U+0391..) ---------------------------------------
    "\u0391": "\\ensuremath{\\mathrm{A}}",
    "\u0392": "\\ensuremath{\\mathrm{B}}",
    "\u0393": "\\ensuremath{\\Gamma}",
    "\u0394": "\\ensuremath{\\Delta}",
    "\u0395": "\\ensuremath{\\mathrm{E}}",
    "\u0396": "\\ensuremath{\\mathrm{Z}}",
    "\u0397": "\\ensuremath{\\mathrm{H}}",
    "\u0398": "\\ensuremath{\\Theta}",
    "\u0399": "\\ensuremath{\\mathrm{I}}",
    "\u039a": "\\ensuremath{\\mathrm{K}}",
    "\u039b": "\\ensuremath{\\Lambda}",
    "\u039c": "\\ensuremath{\\mathrm{M}}",
    "\u039d": "\\ensuremath{\\mathrm{N}}",
    "\u039e": "\\ensuremath{\\Xi}",
    "\u039f": "\\ensuremath{\\mathrm{O}}",
    "\u03a0": "\\ensuremath{\\Pi}",
    "\u03a1": "\\ensuremath{\\mathrm{P}}",
    "\u03a3": "\\ensuremath{\\Sigma}",
    "\u03a4": "\\ensuremath{\\mathrm{T}}",
    "\u03a5": "\\ensuremath{\\Upsilon}",
    "\u03a6": "\\ensuremath{\\Phi}",
    "\u03a7": "\\ensuremath{\\mathrm{X}}",
    "\u03a8": "\\ensuremath{\\Psi}",
    "\u03a9": "\\ensuremath{\\Omega}",
    # -- Variant Greek ----------------------------------------------------
    "\u03f5": "\\ensuremath{\\epsilon}",
    "\u03d1": "\\ensuremath{\\vartheta}",
    "\u03d6": "\\ensuremath{\\varpi}",
    "\u03f1": "\\ensuremath{\\varrho}",
    "\u03c2": "\\ensuremath{\\varsigma}",
    "\u03d5": "\\ensuremath{\\phi}",
    "\u03f0": "\\ensuremath{\\varkappa}",
    "\u03f4": "\\ensuremath{\\varTheta}",
    # -- Number sets (blackboard bold) ------------------------------------
    "\u211d": "\\ensuremath{\\mathbb{R}}",
    "\u2115": "\\ensuremath{\\mathbb{N}}",
    "\u2124": "\\ensuremath{\\mathbb{Z}}",
    "\u211a": "\\ensuremath{\\mathbb{Q}}",
    "\u2102": "\\ensuremath{\\mathbb{C}}",
    "\u2119": "\\ensuremath{\\mathbb{P}}",
    "\u2135": "\\ensuremath{\\aleph}",
    "\u2118": "\\ensuremath{\\wp}",
    # -- Relations --------------------------------------------------------
    "\u2260": "\\ensuremath{\\neq}",
    "\u2248": "\\ensuremath{\\approx}",
    "\u2261": "\\ensuremath{\\equiv}",
    "\u223c": "\\ensuremath{\\sim}",
    "\u2243": "\\ensuremath{\\simeq}",
    "\u2245": "\\ensuremath{\\cong}",
    "\u2264": "\\ensuremath{\\leq}",
    "\u2265": "\\ensuremath{\\geq}",
    "\u226a": "\\ensuremath{\\ll}",
    "\u226b": "\\ensuremath{\\gg}",
    "\u227a": "\\ensuremath{\\prec}",
    "\u227b": "\\ensuremath{\\succ}",
    "\u2aaf": "\\ensuremath{\\preceq}",
    "\u2ab0": "\\ensuremath{\\succeq}",
    "\u221d": "\\ensuremath{\\propto}",
    "\u22a5": "\\ensuremath{\\perp}",
    "\u2225": "\\ensuremath{\\parallel}",
    # -- Set theory -------------------------------------------------------
    "\u2208": "\\ensuremath{\\in}",
    "\u2209": "\\ensuremath{\\notin}",
    "\u220b": "\\ensuremath{\\ni}",
    "\u220c": "\\ensuremath{\\not\\ni}",
    "\u2282": "\\ensuremath{\\subset}",
    "\u2283": "\\ensuremath{\\supset}",
    "\u2286": "\\ensuremath{\\subseteq}",
    "\u2287": "\\ensuremath{\\supseteq}",
    "\u228a": "\\ensuremath{\\subsetneq}",
    "\u228b": "\\ensuremath{\\supsetneq}",
    "\u222a": "\\ensuremath{\\cup}",
    "\u2229": "\\ensuremath{\\cap}",
    "\u2205": "\\ensuremath{\\emptyset}",
    "\u2216": "\\ensuremath{\\setminus}",
    "\u2294": "\\ensuremath{\\sqcup}",
    "\u2293": "\\ensuremath{\\sqcap}",
    # -- Logic ------------------------------------------------------------
    "\u2200": "\\ensuremath{\\forall}",
    "\u2203": "\\ensuremath{\\exists}",
    "\u2204": "\\ensuremath{\\nexists}",
    "\u00ac": "\\ensuremath{\\neg}",
    "\u2227": "\\ensuremath{\\wedge}",
    "\u2228": "\\ensuremath{\\vee}",
    "\u21d2": "\\ensuremath{\\Rightarrow}",
    "\u21d0": "\\ensuremath{\\Leftarrow}",
    "\u21d4": "\\ensuremath{\\Leftrightarrow}",
    "\u22a2": "\\ensuremath{\\vdash}",
    "\u22a8": "\\ensuremath{\\models}",
    "\u2234": "\\ensuremath{\\therefore}",
    "\u2235": "\\ensuremath{\\because}",
    # -- Operators --------------------------------------------------------
    "\u00b1": "\\ensuremath{\\pm}",
    "\u2213": "\\ensuremath{\\mp}",
    "\u00d7": "\\ensuremath{\\times}",
    # The middle dot in text is LaTeX's own reading of it (utf8enc.dfu:
    # \textperiodcentered, TS1 slot 0xB7 -- Latin Modern's wide-boxed
    # centred dot, the glyph the canvas measures and paints); inside an
    # equation it stays the dot product, \cdot (math_syntax).
    "\u00b7": "\\textperiodcentered{}",
    "\u00f7": "\\ensuremath{\\div}",
    "\u2217": "\\ensuremath{\\ast}",
    "\u2295": "\\ensuremath{\\oplus}",
    "\u2296": "\\ensuremath{\\ominus}",
    "\u2297": "\\ensuremath{\\otimes}",
    "\u2299": "\\ensuremath{\\odot}",
    "\u2298": "\\ensuremath{\\oslash}",
    "\u2211": "\\ensuremath{\\sum}",
    "\u220f": "\\ensuremath{\\prod}",
    "\u2210": "\\ensuremath{\\coprod}",
    "\u222b": "\\ensuremath{\\int}",
    "\u222e": "\\ensuremath{\\oint}",
    "\u222c": "\\ensuremath{\\iint}",
    "\u222d": "\\ensuremath{\\iiint}",
    "\u221a": "\\ensuremath{\\surd}",
    "\u221b": "\\ensuremath{\\sqrt[3]{}}",
    "\u221c": "\\ensuremath{\\sqrt[4]{}}",
    "\u2207": "\\ensuremath{\\nabla}",
    "\u2202": "\\ensuremath{\\partial}",
    "\u2206": "\\ensuremath{\\Delta}",
    # -- Misc math --------------------------------------------------------
    "\u221e": "\\ensuremath{\\infty}",
    "\u2220": "\\ensuremath{\\angle}",
    "\u2221": "\\ensuremath{\\measuredangle}",
    "\u2222": "\\ensuremath{\\sphericalangle}",
    "\u2032": "\\ensuremath{{}^{\\prime}}",
    "\u2033": "\\ensuremath{{}^{\\prime\\prime}}",
    "\u2034": "\\ensuremath{{}^{\\prime\\prime\\prime}}",
    "\u2026": "\\ldots{}",
    "\u22ef": "\\ensuremath{\\cdots}",
    "\u22ee": "\\ensuremath{\\vdots}",
    "\u22f1": "\\ensuremath{\\ddots}",
    "\u2113": "\\ensuremath{\\ell}",
    "\u210f": "\\ensuremath{\\hbar}",
    "\u211c": "\\ensuremath{\\Re}",
    "\u2111": "\\ensuremath{\\Im}",
    # -- Arrows -----------------------------------------------------------
    "\u2192": "\\ensuremath{\\rightarrow}",
    "\u2190": "\\ensuremath{\\leftarrow}",
    "\u2191": "\\ensuremath{\\uparrow}",
    "\u2193": "\\ensuremath{\\downarrow}",
    "\u2194": "\\ensuremath{\\leftrightarrow}",
    "\u2195": "\\ensuremath{\\updownarrow}",
    "\u21d1": "\\ensuremath{\\Uparrow}",
    "\u21d3": "\\ensuremath{\\Downarrow}",
    "\u21d5": "\\ensuremath{\\Updownarrow}",
    "\u21a6": "\\ensuremath{\\mapsto}",
    "\u21aa": "\\ensuremath{\\hookrightarrow}",
    "\u21a9": "\\ensuremath{\\hookleftarrow}",
    "\u21cc": "\\ensuremath{\\rightleftharpoons}",
    "\u2197": "\\ensuremath{\\nearrow}",
    "\u2198": "\\ensuremath{\\searrow}",
    "\u2199": "\\ensuremath{\\swarrow}",
    "\u2196": "\\ensuremath{\\nwarrow}",
    "\u21a3": "\\ensuremath{\\rightarrowtail}",
    "\u21a0": "\\ensuremath{\\twoheadrightarrow}",
    "\u27f6": "\\ensuremath{\\longrightarrow}",
    "\u27f5": "\\ensuremath{\\longleftarrow}",
    # -- Punctuation (non-ASCII delimiters and dashes) --------------------
    "\u27e8": "\\ensuremath{\\langle}",
    "\u27e9": "\\ensuremath{\\rangle}",
    "\u230a": "\\ensuremath{\\lfloor}",
    "\u230b": "\\ensuremath{\\rfloor}",
    "\u2308": "\\ensuremath{\\lceil}",
    "\u2309": "\\ensuremath{\\rceil}",
    "\u2016": "\\textbardbl{}",
    "\u2014": "\\textemdash{}",
    "\u2013": "\\textendash{}",
    # -- Currency & misc (text symbols) -----------------------------------
    "\u20ac": "\\texteuro{}",
    "\u00a3": "\\pounds{}",
    "\u00a5": "\\textyen{}",
    "\u00a2": "\\textcent{}",
    "\u20a9": "\\MonolithWon{}",
    "\u20bf": "\\MonolithBtc{}",
    "\u00a7": "\\S{}",
    "\u00b6": "\\P{}",
    "\u2020": "\\dag{}",
    "\u2021": "\\ddag{}",
    "\u2022": "\\textbullet{}",
    "\u00b0": "\\textdegree{}",
    "\u00a9": "\\textcopyright{}",
    "\u00ae": "\\textregistered{}",
    "\u2122": "\\texttrademark{}",
}


# ============================================================================
# The characters pdflatex sets as they stand
#
# Beyond printable ASCII and the two tables above, pdflatex (inputenc utf8 +
# fontenc T1 + lmodern, Monolith's pdflatex preamble) sets exactly these code
# points as they stand. Measured, not assumed: every candidate from U+00A0 to
# U+024F and U+2000 to U+206F that neither table maps was compiled on its own
# under the export's real pdflatex preamble (LaTeX 2023-11-01), and these are
# the ones that compiled; each range is inclusive. The no-break space and the
# soft hyphen set no glyph of their own: inputenc defines them as
# ``\nobreakspace`` (a penalty 10000 and the font's interword glue -- LaTeX's
# ``~``) and ``\-`` (a discretionary of the font's hyphen), exactly what the
# canvas sets for them.
# ============================================================================
_PDFLATEX_TEXT_RANGES = (
    (0x00A0, 0x00A1), (0x00A4, 0x00A4), (0x00A6, 0x00A6), (0x00A8, 0x00A8),
    (0x00AA, 0x00AB), (0x00AD, 0x00AD), (0x00AF, 0x00AF), (0x00B2, 0x00B5), (0x00B8, 0x00D6),
    (0x00D8, 0x00F6), (0x00F8, 0x0125), (0x0128, 0x0137), (0x0139, 0x013E),
    (0x0141, 0x0148), (0x014A, 0x0165), (0x0168, 0x017E), (0x0192, 0x0192),
    (0x01C4, 0x01D4), (0x01E2, 0x01E3), (0x01E6, 0x01EB), (0x01F0, 0x01F0),
    (0x01F4, 0x01F5), (0x0218, 0x021B), (0x0232, 0x0233), (0x0237, 0x0237),
    (0x2010, 0x2012), (0x2015, 0x2015), (0x2018, 0x201A), (0x201C, 0x201E),
    (0x2030, 0x2031), (0x2039, 0x203B), (0x203D, 0x203D), (0x2044, 0x2044),
    (0x204E, 0x204E), (0x2052, 0x2052),
)


# ============================================================================
# The same characters under the Unicode engine
#
# XeTeX reads its source as Unicode and ignores inputenc, so under the
# xelatex path that keeps pdflatex's own fonts (T1 + lmodern) a character of
# :data:`_PDFLATEX_TEXT_RANGES` is written as the definition pdflatex itself
# expands it to. Each entry is exactly what pdflatex (inputenc utf8, T1,
# lmodern) reports as the character's meaning, its \IeC wrapper removed and
# its internal \@tabacckludge written as the public accent command; each
# was measured to set the same box, to 1 sp, under both engines. Emitted
# verbatim -- no braces, which would break the kerning with the letters
# beside it; a control word's own trailing space terminates it.
# ============================================================================
_PDFLATEX_TEXT_COMMANDS = {
    0x00A0: '\\nobreakspace ',
    0x00A1: '\\textexclamdown ',
    0x00A4: '\\textcurrency ',
    0x00A6: '\\textbrokenbar ',
    0x00A8: '\\textasciidieresis ',
    0x00AA: '\\textordfeminine ',
    0x00AB: '\\guillemetleft ',
    0x00AD: '\\-',
    0x00AF: '\\textasciimacron ',
    0x00B2: '\\texttwosuperior ',
    0x00B3: '\\textthreesuperior ',
    0x00B4: '\\textasciiacute ',
    0x00B5: '\\textmu ',
    0x00B8: '\\c \\ ',
    0x00B9: '\\textonesuperior ',
    0x00BA: '\\textordmasculine ',
    0x00BB: '\\guillemetright ',
    0x00BC: '\\textonequarter ',
    0x00BD: '\\textonehalf ',
    0x00BE: '\\textthreequarters ',
    0x00BF: '\\textquestiondown ',
    0x00C0: '\\`A',
    0x00C1: "\\'A",
    0x00C2: '\\^A',
    0x00C3: '\\~A',
    0x00C4: '\\"A',
    0x00C5: '\\r A',
    0x00C6: '\\AE ',
    0x00C7: '\\c C',
    0x00C8: '\\`E',
    0x00C9: "\\'E",
    0x00CA: '\\^E',
    0x00CB: '\\"E',
    0x00CC: '\\`I',
    0x00CD: "\\'I",
    0x00CE: '\\^I',
    0x00CF: '\\"I',
    0x00D0: '\\DH ',
    0x00D1: '\\~N',
    0x00D2: '\\`O',
    0x00D3: "\\'O",
    0x00D4: '\\^O',
    0x00D5: '\\~O',
    0x00D6: '\\"O',
    0x00D8: '\\O ',
    0x00D9: '\\`U',
    0x00DA: "\\'U",
    0x00DB: '\\^U',
    0x00DC: '\\"U',
    0x00DD: "\\'Y",
    0x00DE: '\\TH ',
    0x00DF: '\\ss ',
    0x00E0: '\\`a',
    0x00E1: "\\'a",
    0x00E2: '\\^a',
    0x00E3: '\\~a',
    0x00E4: '\\"a',
    0x00E5: '\\r a',
    0x00E6: '\\ae ',
    0x00E7: '\\c c',
    0x00E8: '\\`e',
    0x00E9: "\\'e",
    0x00EA: '\\^e',
    0x00EB: '\\"e',
    0x00EC: '\\`\\i ',
    0x00ED: "\\'\\i ",
    0x00EE: '\\^\\i ',
    0x00EF: '\\"\\i ',
    0x00F0: '\\dh ',
    0x00F1: '\\~n',
    0x00F2: '\\`o',
    0x00F3: "\\'o",
    0x00F4: '\\^o',
    0x00F5: '\\~o',
    0x00F6: '\\"o',
    0x00F8: '\\o ',
    0x00F9: '\\`u',
    0x00FA: "\\'u",
    0x00FB: '\\^u',
    0x00FC: '\\"u',
    0x00FD: "\\'y",
    0x00FE: '\\th ',
    0x00FF: '\\"y',
    0x0100: '\\=A',
    0x0101: '\\=a',
    0x0102: '\\u A',
    0x0103: '\\u a',
    0x0104: '\\k A',
    0x0105: '\\k a',
    0x0106: "\\'C",
    0x0107: "\\'c",
    0x0108: '\\^C',
    0x0109: '\\^c',
    0x010A: '\\.C',
    0x010B: '\\.c',
    0x010C: '\\v C',
    0x010D: '\\v c',
    0x010E: '\\v D',
    0x010F: '\\v d',
    0x0110: '\\DJ ',
    0x0111: '\\dj ',
    0x0112: '\\=E',
    0x0113: '\\=e',
    0x0114: '\\u E',
    0x0115: '\\u e',
    0x0116: '\\.E',
    0x0117: '\\.e',
    0x0118: '\\k E',
    0x0119: '\\k e',
    0x011A: '\\v E',
    0x011B: '\\v e',
    0x011C: '\\^G',
    0x011D: '\\^g',
    0x011E: '\\u G',
    0x011F: '\\u g',
    0x0120: '\\.G',
    0x0121: '\\.g',
    0x0122: '\\c G',
    0x0123: '\\c g',
    0x0124: '\\^H',
    0x0125: '\\^h',
    0x0128: '\\~I',
    0x0129: '\\~\\i ',
    0x012A: '\\=I',
    0x012B: '\\=\\i ',
    0x012C: '\\u I',
    0x012D: '\\u \\i ',
    0x012E: '\\k I',
    0x012F: '\\k i',
    0x0130: '\\.I',
    0x0131: '\\i ',
    0x0132: '\\IJ ',
    0x0133: '\\ij ',
    0x0134: '\\^J',
    0x0135: '\\^\\j ',
    0x0136: '\\c K',
    0x0137: '\\c k',
    0x0139: "\\'L",
    0x013A: "\\'l",
    0x013B: '\\c L',
    0x013C: '\\c l',
    0x013D: '\\v L',
    0x013E: '\\v l',
    0x0141: '\\L ',
    0x0142: '\\l ',
    0x0143: "\\'N",
    0x0144: "\\'n",
    0x0145: '\\c N',
    0x0146: '\\c n',
    0x0147: '\\v N',
    0x0148: '\\v n',
    0x014A: '\\NG ',
    0x014B: '\\ng ',
    0x014C: '\\=O',
    0x014D: '\\=o',
    0x014E: '\\u O',
    0x014F: '\\u o',
    0x0150: '\\H O',
    0x0151: '\\H o',
    0x0152: '\\OE ',
    0x0153: '\\oe ',
    0x0154: "\\'R",
    0x0155: "\\'r",
    0x0156: '\\c R',
    0x0157: '\\c r',
    0x0158: '\\v R',
    0x0159: '\\v r',
    0x015A: "\\'S",
    0x015B: "\\'s",
    0x015C: '\\^S',
    0x015D: '\\^s',
    0x015E: '\\c S',
    0x015F: '\\c s',
    0x0160: '\\v S',
    0x0161: '\\v s',
    0x0162: '\\c T',
    0x0163: '\\c t',
    0x0164: '\\v T',
    0x0165: '\\v t',
    0x0168: '\\~U',
    0x0169: '\\~u',
    0x016A: '\\=U',
    0x016B: '\\=u',
    0x016C: '\\u U',
    0x016D: '\\u u',
    0x016E: '\\r U',
    0x016F: '\\r u',
    0x0170: '\\H U',
    0x0171: '\\H u',
    0x0172: '\\k U',
    0x0173: '\\k u',
    0x0174: '\\^W',
    0x0175: '\\^w',
    0x0176: '\\^Y',
    0x0177: '\\^y',
    0x0178: '\\"Y',
    0x0179: "\\'Z",
    0x017A: "\\'z",
    0x017B: '\\.Z',
    0x017C: '\\.z',
    0x017D: '\\v Z',
    0x017E: '\\v z',
    0x0192: '\\textflorin ',
    0x01C4: 'D\\v Z',
    0x01C5: 'D\\v z',
    0x01C6: 'd\\v z',
    0x01C7: 'LJ',
    0x01C8: 'Lj',
    0x01C9: 'lj',
    0x01CA: 'NJ',
    0x01CB: 'Nj',
    0x01CC: 'nj',
    0x01CD: '\\v A',
    0x01CE: '\\v a',
    0x01CF: '\\v I',
    0x01D0: '\\v \\i ',
    0x01D1: '\\v O',
    0x01D2: '\\v o',
    0x01D3: '\\v U',
    0x01D4: '\\v u',
    0x01E2: '\\=\\AE ',
    0x01E3: '\\=\\ae ',
    0x01E6: '\\v G',
    0x01E7: '\\v g',
    0x01E8: '\\v K',
    0x01E9: '\\v k',
    0x01EA: '\\k O',
    0x01EB: '\\k o',
    0x01F0: '\\v \\j ',
    0x01F4: "\\'G",
    0x01F5: "\\'g",
    0x0218: '\\textcommabelow S',
    0x0219: '\\textcommabelow s',
    0x021A: '\\textcommabelow T',
    0x021B: '\\textcommabelow t',
    0x0232: '\\=Y',
    0x0233: '\\=y',
    0x0237: '\\j ',
    0x2010: '-',
    0x2011: '\\mbox {-}',
    0x2012: '\\textendash ',
    0x2015: '\\textemdash ',
    0x2018: '\\textquoteleft ',
    0x2019: '\\textquoteright ',
    0x201A: '\\quotesinglbase ',
    0x201C: '\\textquotedblleft ',
    0x201D: '\\textquotedblright ',
    0x201E: '\\quotedblbase ',
    0x2030: '\\textperthousand ',
    0x2031: '\\textpertenthousand ',
    0x2039: '\\guilsinglleft ',
    0x203A: '\\guilsinglright ',
    0x203B: '\\textreferencemark ',
    0x203D: '\\textinterrobang ',
    0x2044: '\\textfractionsolidus ',
    0x204E: '\\textasteriskcentered ',
    0x2052: '\\textdiscount ',
}

PDFLATEX_TEXT_COMMANDS = MappingProxyType(_PDFLATEX_TEXT_COMMANDS)


# ============================================================================
# The fixed-width spaces
#
# Unicode's spaces of a set width (``fixed_spaces.FIXED_SPACES``). No font
# Monolith exports with has a glyph for them under pdflatex, and none needs
# one: each is an empty advance, written on either engine as a space of
# exactly the width the canvas gives it -- the width its own metrics measure
# for the character at the run's size -- by the export's encoder
# (:func:`encoding_scripts`), so a document holding them stays on pdflatex.
# ============================================================================


def pdflatex_can_set(ch):
    """Whether pdflatex, under Monolith's pdflatex preamble, sets the single
    character ``ch``: printable ASCII (a LaTeX special through its escape),
    a character the symbol table translates, an accent set alone
    (:data:`BARE_ACCENTS`), one of the measured
    :data:`_PDFLATEX_TEXT_RANGES`, or a fixed-width space
    (:data:`FIXED_SPACES`: written as a space of its canvas width,
    :func:`encoder_sets`). Anything else needs the Unicode engine."""
    if (ch in LATEX_SPECIALS or ch in SYMBOL_LATEX or ch in BARE_ACCENTS
            or ch in FIXED_SPACES):
        return True
    code = ord(ch)
    if 0x20 <= code <= 0x7E or ch == "\n":
        return True
    return any(low <= code <= high for low, high in _PDFLATEX_TEXT_RANGES)


def encoder_sets(ch):
    """Whether the export's encoder (:func:`encoding_scripts`) writes the
    single character ``ch``, rather than the character standing in the
    source as it is: a character pdflatex cannot set, or a fixed-width space
    (:data:`FIXED_SPACES`), written as a space of its canvas width on either
    engine."""
    return ch in FIXED_SPACES or not pdflatex_can_set(ch)


# The script encoder of the export being built (None outside one): a callable
# ``encoder(ch, size_pt, scale)`` returning the LaTeX for a character pdflatex
# cannot set -- the Qt export layer's, installed only for the build that owns
# it by :func:`encoding_scripts`. A context variable, so a build on another
# thread or task never sees it.
_SCRIPT_ENCODER = contextvars.ContextVar("monolith_script_encoder",
                                         default=None)
# Whether the export being built writes pdflatex's characters as their
# commands (:data:`_PDFLATEX_TEXT_COMMANDS`): true under the xelatex path
# that keeps pdflatex's fonts.
_TEXT_COMMANDS = contextvars.ContextVar("monolith_text_commands",
                                        default=False)


@contextlib.contextmanager
def encoding_scripts(encoder, text_commands=False):
    """While the block runs, :func:`escape_latex` hands every character the
    encoder writes (:func:`encoder_sets`: one pdflatex cannot set, or a
    fixed-width space) to ``encoder(ch, size_pt, scale)`` -- the export's
    own script setter -- instead of passing it through raw; with
    ``text_commands``, it also writes every other non-ASCII character
    pdflatex sets as the command pdflatex itself expands it to, as the
    xelatex path that keeps pdflatex's fonts needs."""
    token = _SCRIPT_ENCODER.set(encoder)
    commands = _TEXT_COMMANDS.set(bool(text_commands))
    try:
        yield
    finally:
        _TEXT_COMMANDS.reset(commands)
        _SCRIPT_ENCODER.reset(token)


def escape_latex(s, size_pt=None, scale=1.0):
    """Escape LaTeX-special characters AND translate every non-ASCII
    Symbol-panel glyph to its LaTeX command, in a single left-to-right
    pass.  The ten ASCII specials map through LATEX_SPECIALS; the Greek /
    math / currency Unicode glyphs map through SYMBOL_LATEX (see those
    tables for the full rationale).  A single pass -- each input character
    is emitted exactly once and its replacement is never re-scanned -- is
    required for correctness: a prior sequential ``s.replace`` chain first
    turned ``\\`` into ``\\textbackslash{}`` and then turned the
    ``{``/``}`` of that very replacement into ``\\{``/``\\}``, corrupting a
    literal backslash (and likewise ``~`` and ``^``).  Characters in
    neither table -- ASCII letters/digits/punctuation and accented Latin
    letters that T1+inputenc already handle -- pass through unchanged, so
    ordinary text is byte-for-byte identical to before.

    Inside :func:`encoding_scripts`, a character the encoder writes
    (:func:`encoder_sets`: one pdflatex cannot set, or a fixed-width space)
    is encoded by the export's script encoder instead, at ``size_pt`` -- the
    point size the canvas measured it at, when the caller knows it (None
    for text the canvas does not lay out, such as bibliography entries) --
    and ``scale``, the factor the caller's own output scales it by (a table
    cell's ``\\scalebox``), so the character still lands on its canvas
    advance.
    Outside it, such a character passes through unchanged, as before.

    Works correctly on a single-character string too (``len(s) == 1``),
    which text_box_model.py's ligature-breaking wrapper
    (``_escape_latex_lig``) relies on: it calls this function once per
    character to interleave an empty group between font-fused pairs."""
    encoder = _SCRIPT_ENCODER.get()
    commands = _TEXT_COMMANDS.get()
    out = []
    for ch in s:
        repl = LATEX_SPECIALS.get(ch)
        if repl is None:
            repl = SYMBOL_LATEX.get(ch)
        if repl is None:
            repl = BARE_ACCENTS.get(ch)
        if repl is None and commands:
            repl = _PDFLATEX_TEXT_COMMANDS.get(ord(ch))
        if repl is None and encoder is not None and encoder_sets(ch):
            repl = encoder(ch, size_pt, scale)
        out.append(repl if repl is not None else ch)
    return "".join(out)
