"""monolith_core.import_adapter_latex -- LaTeX projects in the import pipeline.

Reads a LaTeX source package (``latex_project``) through the LaTeX reader
(``latex_reader``) and maps what Monolith supports to the import IR, keeping
everything else exactly: an unregistered command becomes a ``raw_inline``
and an unregistered environment a ``raw_block``, each holding its exact
source, located by its span -- a raw block, and a formula, carrying its
document's context (preamble, engine, counters) so it can be kept as a
LaTeX block compiled there. Nothing is executed or compiled; the author's
macros are expanded as data, by TeX's definition semantics
(``latex_macros``).

Mapped
    The title, author and date (and ``\\maketitle``, as paragraphs);
    sectioning commands as headings, levelled from the outermost one the
    document uses and aligned as the class sets them, the run-in ones
    (``\\paragraph``) as bold text opening their paragraph, a chapter's and
    a part's page breaks where the class starts their pages; paragraphs as
    TeX makes them -- ended by a paragraph break at any group depth, an
    ``\\input`` file's text continuing the paragraph it stands in -- each
    aligned as the alignment in force where it ends sets it (justified,
    unless ``\\centering`` / ``\\raggedright`` / ``\\raggedleft`` or the
    ``center`` / ``flushleft`` / ``flushright`` environments say otherwise);
    spaces, ``~``, ``\\\\`` (and what TeX discards after it) and page breaks;
    horizontal spacing (``\\quad``, ``\\,``, ``\\hspace``) as fixed spaces of
    its width (``fixed_spaces``), a fill (``\\hfill``) as an interword space;
    text styles (``\\textbf``, ``\\emph``, ``\\textit``, ``\\underline``,
    scripts, and the ``\\bfseries`` / ``\\itshape`` declarations, to the end
    of their group);
    accented and special characters (the very definitions pdflatex expands
    them to -- ``latex_escape._PDFLATEX_TEXT_COMMANDS`` and the text symbols of
    ``SYMBOL_LATEX``, read in reverse); TeX's punctuation ligatures (the
    ligature programme of Latin Modern's T1 font); lists; quotations;
    verbatim as code; every kind of math as an ``equation`` holding its exact
    source, in LaTeX's equal spellings (``latex_math_forms``) -- a display
    and an inline formula also holding their source with its delimiters
    (``display_source`` / ``inline_source``), what a formula the math reader
    cannot read is kept as; multi-line displays, and numbered displays
    whose numbers are known, as LaTeX blocks; labels, references and
    citations, with the numbers LaTeX gives them (``latex_numbering``);
    citations as their source writes them -- LaTeX's \\cite and \\nocite,
    natbib's commands, star and notes -- and how they print (natbib's
    options, \\bibpunct, \\setcitestyle, \\citestyle); the reference list,
    where \\bibliography or a ``thebibliography`` the source writes out
    stands, as the LaTeX blocks of its items BibTeX and LaTeX make of the
    databases it names, the style (the project's own ``.bst`` or the TeX
    distribution's) and the document's citations, in order
    (bibliography.DocumentReferences), in the document's context, with the
    ``bibliography`` that states what it is made from; the bibliography
    databases' entries as records; footnotes; figures with their pictures
    and captions;
    ``tabular``-family tables; included files, in place.

Kept exactly and reported
    Every other command, and every other environment -- theorem-like ones
    included -- when its preamble can be its context (``context_of``), an
    environment placed as a LaTeX block rendered in its document, and a
    construct in the text that stands on its own (``stands_alone``) as one
    set in its line.

Qt-free.
"""

import contextlib
import datetime
import re

from .import_adapter import DependencyInventory, FileReferences, ImportAdapter
from .import_ir import ImportIR, IRNode
from .import_report import ImportDiagnostic, SourceSpan
from .latex_characters import UNICODE_DEFINITIONS
from .latex_corrections import propose as propose_corrections
from .latex_escape import (
    PDFLATEX_TEXT_COMMANDS, BARE_ACCENTS, LATEX_SPECIALS, SYMBOL_LATEX)
from .fixed_spaces import TWELFTHS_PER_EM, em_share_text, twelfths
from .latex_security import ExternalIOError, reject_external_io
from .bibtex_reader import read_bib
from .bibliography import BibliographySetup, DocumentReferences
from .citation_text import (LATEX_CITATIONS, NATBIB_CITATIONS,
                            natbib_citestyle, natbib_configuration,
                            natbib_punctuation, natbib_setcitestyle)
from .reference_list import parse_reference_list
from .typesetting import Typesetting
from .latex_macros import (
    CONDITIONALS,
    ENGINE_CONDITIONALS,
    EXPANDING_DEFINITIONS,
    LATEX_DEFINITIONS,
    TEX_DEFINITIONS,
)
from . import page_builder as _page_builder
from .latex_classes import (
    SIZE_COMMANDS,
    SKIP_SIZES,
    body_em_ex_sp,
    class_metrics,
    setspace_stretch,
    stretched_sp,
)
from .latex_colors import ColorSpace
from .latex_vertical import (
    ALIGN_AMS,
    ALIGN_EQNARRAY,
    ALIGN_MULTLINE,
    LINE_BRACKET,
    LINE_EMPTY,
    LINE_TEXT,
    LatexVertical,
    class_params,
)
from .vertical_list import FILL, ZERO_GLUE, glue as vertical_glue
from .latex_math_forms import amsmath_loaded
from .latex_math_forms import mathtools_loaded
from .latex_math_forms import rewrite as rewrite_math
from .latex_numbering import Numbering, strip_numbering
from .latex_reference_names import ReferenceNames
from .model_atoms import LIST_DEPTHS
from . import number_styles as _numbers
from .latex_graphics_size import (
    SIZE_KEYS as GRAPHIC_SIZE_KEYS, graphic_geometry, natural_size_sp)
from .image_probe import ImageProbeError, probe_image
from .latex_validate import (
    TOKEN_CONTROL_WORD,
    TOKEN_GROUP_CLOSE,
    TOKEN_GROUP_OPEN,
    tokenize,
)
from .latex_geometry import (
    SP_PER_PT,
    PageLayout,
    layout as page_layout,
    print_scaled,
    scale_length,
    scan_factor,
    scan_length,
    to_bp,
)
from .latex_project import (
    EXCLUDED_TYPE,
    LatexPackage,
    tex_directives,
)
from .lm_text_faces import (
    BOLD_SERIES,
    MEDIUM_SERIES,
    MONO,
    ROMAN,
    SANS,
    GLYPH_SHAPE_OF_CODE,
    SHAPE_CODES,
    declaration_of,
    merge_shape,
)
from .latex_reader import (
    COMMAND,
    Node,
    COMMENT,
    ENVIRONMENT,
    GROUP,
    EXPANDED,
    INCLUDED,
    INFORMATIONAL_PROBLEMS,
    MATH,
    PAR,
    PROBLEM_INCLUDE_CASE,
    SPACE,
    SPECIAL,
    SYMBOL,
    TEXT,
    VERBATIM,
    key_values,
    member_candidates,
    read_fragment,
    read_package,
    resolve_member,
)
from .media_model import AssetId
from .zip_guard import PackageError, is_zip


LATEX_FORMAT = "application/x-latex"

# TeX's punctuation ligatures, as the ligature programme of ec-lmr10 (Latin
# Modern's T1 text font) forms them -- measured from the font: `` '' ,, --
# --- << >> !` ?` -- each the character its ligature glyph is. Longest first.
_LIGATURES = (
    ("---", "\u2014"), ("--", "\u2013"), ("``", "\u201c"), ("''", "\u201d"),
    (",,", "\u201e"), ("<<", "\u00ab"), (">>", "\u00bb"), ("!`", "\u00a1"),
    ("?`", "\u00bf"),
)
# In T1 the apostrophe and grave accent are the typographic quotes.
_T1_QUOTES = {"'": "\u2019", "`": "\u2018"}
_LIGATURE_RE = re.compile("|".join(re.escape(a) for a, _b in _LIGATURES)
                          + "|['`]")
_LIGATURE_MAP = dict(_LIGATURES)
_LIGATURE_MAP.update(_T1_QUOTES)
# Latin Modern's typewriter (ec-lmtt) forms every one of them but ``---``:
# its ligature programme has no en dash + hyphen, so ``---`` is an en dash
# and a hyphen (measured from the font).
_MONO_LIGATURE_RE = re.compile("|".join(re.escape(a) for a, _b in _LIGATURES
                                        if a != "---") + "|['`]")

# Characters by the LaTeX that sets them: pdflatex's own definitions read in
# reverse. ``_NAMED``: a control word alone (``\ss``, ``\textmu``,
# ``\textendash``); ``_ACCENTED``: (accent, base) -- the base a letter or a
# dotless ``\i`` / ``\j``.
_NAMED = {}
_ACCENTED = {}
# \textendash and \textemdash are the en and em dash (U+2013, U+2014),
# though pdflatex's definitions of the figure dash and the horizontal bar
# (U+2012, U+2015) are the same commands: named first, so no other reading
# replaces them.
_NAMED["textendash"] = "\u2013"
_NAMED["textemdash"] = "\u2014"


def _learn(definition, char):
    body = definition.strip()
    if body.endswith("{}"):
        body = body[:-2]
    match = re.fullmatch(r"\\([A-Za-z]+|[^A-Za-z])\s?(.*)", body)
    if match is None:
        return
    name, rest = match.group(1), match.group(2).strip()
    if not rest:
        _NAMED.setdefault(name, char)
        return
    if rest.startswith("{") and rest.endswith("}"):
        rest = rest[1:-1].strip()
    if re.fullmatch(r"[A-Za-z]|\\[ij]", rest):
        _ACCENTED.setdefault((name, rest), char)


for _code, _definition in PDFLATEX_TEXT_COMMANDS.items():
    _learn(_definition, chr(_code))
# T1 composes a plain ``i`` and a dotless ``\i`` into the same glyph under
# exactly these four accents (t1enc.def's \DeclareTextComposite entries);
# under any other accent a plain ``i`` keeps its dot, a different glyph.
for _accent in ("\"", "'", "^", "`"):
    if (_accent, "\\i") in _ACCENTED:
        _ACCENTED.setdefault((_accent, "i"), _ACCENTED[(_accent, "\\i")])
for _char, _definition in SYMBOL_LATEX.items():
    if not _definition.startswith("\\ensuremath"):
        _learn(_definition, _char)
# The specials' text commands (\textbackslash, \textasciitilde,
# \textasciicircum); their control symbols are _SYMBOL_TEXT's.
for _char, _definition in LATEX_SPECIALS.items():
    _learn(_definition, _char)
# The text commands that name a character without a definition of their own
# the sources above read: \aa and \AA (latex.ltx: \r a, \r A), \dots in text
# (latex.ltx: \textellipsis).
_NAMED.setdefault("aa", "\u00e5")
_NAMED.setdefault("AA", "\u00c5")
_NAMED.setdefault("dots", "\u2026")
# Then every other character LaTeX's own definitions name (\textnumero,
# \textleaf, ...), after the sources above so none of theirs changes.
for _code, _definition in UNICODE_DEFINITIONS.items():
    _learn(_definition, chr(_code))

# Control symbols that stand for a character in text; \- is TeX's
# discretionary hyphen, the soft hyphen (U+00AD) -- a hyphen only where the
# line breaks at it.
_SYMBOL_TEXT = {"&": "&", "%": "%", "$": "$", "#": "#", "_": "_", "{": "{",
                "}": "}", " ": " ", "-": "\u00ad", "@": ""}
_ACCENTS = frozenset(("'", "`", "^", "\"", "~", "=", ".", "u", "v", "H",
                      "c", "k", "r", "d", "b", "t"))
# The month names \today prints (latex.ltx).
_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")
# Sectioning, by LaTeX's own depth.
_SECTION_DEPTH = {"part": -1, "chapter": 0, "section": 1, "subsection": 2,
                  "subsubsection": 3, "paragraph": 4, "subparagraph": 5}
# The font, as NFSS selects it (latex.ltx): a text font command sets one of
# its values for its argument (\\DeclareTextFontCommand), a declaration for
# the rest of its group -- ("family", rm | sf | tt), ("series", md | bf) or
# ("shape", up | it | sl | sc | n), each merged with the font in force as
# \\selectfont merges it (lm_text_faces.merge_shape); ``normal`` is
# \\normalfont (the document's family, medium, upright), ``em`` the
# emphasis switch \\em (upright in a slanted font, else italic).
_TEXT_FONT_COMMANDS = {
    "textrm": ("family", "rm"), "textsf": ("family", "sf"),
    "texttt": ("family", "tt"), "textmd": ("series", "md"),
    "textbf": ("series", "bf"), "textup": ("shape", "up"),
    "textit": ("shape", "it"), "textsl": ("shape", "sl"),
    "textsc": ("shape", "sc"), "textnormal": ("normal", None),
    "emph": ("em", None)}
_FONT_SWITCHES = {
    "rmfamily": ("family", "rm"), "sffamily": ("family", "sf"),
    "ttfamily": ("family", "tt"), "mdseries": ("series", "md"),
    "bfseries": ("series", "bf"), "upshape": ("shape", "up"),
    "itshape": ("shape", "it"), "slshape": ("shape", "sl"),
    "scshape": ("shape", "sc"), "normalshape": ("shape", "n"),
    "normalfont": ("normal", None), "em": ("em", None)}
# LaTeX 2e's old font commands, as the standard classes declare them
# (\\DeclareOldFontCommand): \\normalfont, then the switch.
_OLD_FONT_COMMANDS = {
    "rm": ("family", "rm"), "sf": ("family", "sf"), "tt": ("family", "tt"),
    "bf": ("series", "bf"), "it": ("shape", "it"), "sl": ("shape", "sl"),
    "sc": ("shape", "sc")}
# The text commands that set their argument in a script, or underlined.
_SCRIPT_COMMANDS = {"textsuperscript": "super", "textsubscript": "sub"}
# The commands that box their argument without restyling it.
_BOX_COMMANDS = frozenset(("mbox", "fbox"))
# The NFSS family codes the families' names set: \\rmdefault,
# \\sfdefault and \\ttdefault under lmodern; the Computer Modern codes are
# lmodern's own (it maps cmr, cmss and cmtt to Latin Modern).
_FAMILY_NAMES = {"rm": ROMAN, "sf": SANS, "tt": MONO}
_NFSS_FAMILIES = {"lmr": ROMAN, "cmr": ROMAN, "lmss": SANS, "cmss": SANS,
                  "lmtt": MONO, "cmtt": MONO}
# The series \\bfseries and \\mdseries select (\\bfdefault,
# \\mddefault), and the NFSS series that are bold.
_SERIES_NAMES = {"bf": BOLD_SERIES, "md": MEDIUM_SERIES}
_BOLD_SERIES = frozenset(("b", "bx", "sb", "eb", "ub", "bc", "sbc", "ebc"))
# The size switches the classes define (latex_classes.SIZE_COMMANDS): each
# sets its size and \\baselineskip; \\begin{small} ... is the switch for
# its body.
_SIZE_SWITCHES = frozenset(SIZE_COMMANDS)
# The environments a switch makes, \\begin{small} ... \\end{small}: its body,
# a group, in the switch (no paragraph break of its own).
_STYLE_ENVIRONMENTS = _SIZE_SWITCHES | frozenset(_FONT_SWITCHES)
_FORMATTING = frozenset((
    "smallskip", "medskip", "bigskip", "vfill", "null", "protect",
    "relax",
    "nopagebreak", "sloppy", "fussy", "frenchspacing", "nonfrenchspacing",
    "leavevmode", "strut",
))
# The vertical-mode commands that end the paragraph they meet (TeX's \\vskip
# in horizontal mode inserts \\par; \\goodbreak and \\filbreak begin with
# one): between paragraphs, each its vertical material (latex_vertical).
_PARAGRAPH_VERTICAL = frozenset(("vfill", "vfil", "goodbreak", "filbreak"))
# The vertical commands that set their material where they stand -- in
# vertical mode in the vertical list, in a paragraph \\vadjust'ed below the
# line holding them: \\vspace, the skips (\\vspace of the class's
# \\smallskipamount ...), \\nopagebreak[n] and \\pagebreak[n] below 4;
# \\null in vertical mode (an empty box: in a paragraph it sets nothing).
_SKIP_AMOUNTS = {"smallskip": "smallskipamount", "medskip": "medskipamount",
                 "bigskip": "bigskipamount"}
_VERTICAL_COMMANDS = frozenset(("vspace", "nopagebreak", "pagebreak",
                                "null")) | frozenset(_SKIP_AMOUNTS)
# The commands that begin a paragraph in vertical mode while setting nothing
# of their own there (\\leavevmode, a \\strut: LaTeX's \\leavevmode first).
_BEGINS_PARAGRAPH = frozenset(("leavevmode", "strut"))
# The packages that set the vertical space of headings, lists or the title
# their own way: the class's material is stated, and they are reported.
_VERTICAL_PACKAGES = frozenset(("titlesec", "titling", "titleps", "paralist",
                                "mdwlist", "sectsty", "fncychap"))
_GENERATED = frozenset(("tableofcontents", "listoffigures", "listoftables",
                        "printindex", "includeonly", "pagestyle",
                        "thispagestyle", "pagenumbering"))
_LOGOS = {"LaTeX": "LaTeX", "TeX": "TeX", "LaTeXe": "LaTeX2e"}
# The NFSS values a command sets for the next \\selectfont.
_FONT_VALUES = frozenset(("fontfamily", "fontseries", "fontshape",
                          "fontsize", "fontencoding"))
# Spacing.
_SPACING = frozenset(("kern", "hspace", "vspace"))
# Paragraph alignment (TeX's \\leftskip and \\rightskip, read when a
# paragraph ends): LaTeX sets a paragraph justified unless an alignment
# declaration -- or an environment making one -- is in force where it ends.
_BODY_ALIGN = "justify"
_ALIGN_DECLARATIONS = {"centering": "center", "raggedright": "left",
                       "raggedleft": "right"}
# Horizontal spaces a share of the em wide, each share as LaTeX writes it
# (latex.ltx: \\quad \\hskip1em, \\qquad \\hskip2em, \\enskip
# \\hskip.5em; plain.tex's \\enspace \\kern.5em; in text \\tmspace's kerns
# -- \\, \\thinspace .16667em, \\: \\> \\medspace .2222em, \\;
# \\thickspace .2777em -- and the negative \\! \\negthinspace \\negmedspace
# \\negthickspace); the glue among them (TeX's \\hskip), the rest kerns.
_EM_SPACES = {"quad": "1", "qquad": "2", "enskip": ".5", "enspace": ".5",
              "thinspace": ".16667", "medspace": ".2222",
              "thickspace": ".2777", "negthinspace": "-.16667",
              "negmedspace": "-.2222", "negthickspace": "-.2777"}
_EM_SPACE_SYMBOLS = {",": ".16667", ":": ".2222", ">": ".2222",
                     ";": ".2777", "!": "-.16667"}
_EM_GLUE = frozenset(("quad", "qquad", "enskip"))
# The spaces that take up what their line leaves (TeX's fil and fill glue).
_FILLS = frozenset(("hfill", "hfil"))
# A length's stretch and shrink (glue), a length in ems, and the infinite
# glue a length can name.
_GLUE_RE = re.compile(r"\s(?:plus|minus)\b")
# The stretch part of a glue: what follows "plus", up to "minus".
_STRETCH_RE = re.compile(r"\splus\b(.*?)(?:\sminus\b|\Z)", re.S)
# The shrink part of a glue: what follows "minus".
_SHRINK_RE = re.compile(r"\sminus\b(.*)\Z", re.S)
# An infinite stretch or shrink: a factor of fil, fill or filll.
_INFINITE_RE = re.compile(r"\s*([+-]?)\s*(\d*(?:[.,]\d*)?)\s*(fil+)\s*\Z")
_INFINITE_ORDERS = {"fil": 1, "fill": 2, "filll": 3}
# The page-break penalties a preamble may assign (TeX's integer
# parameters), each with the section attribute it states, and latex.ltx's
# value of each.
_PAGE_PENALTIES = {
    "clubpenalty": "club_penalty", "widowpenalty": "widow_penalty",
    "displaywidowpenalty": "display_widow_penalty",
    "brokenpenalty": "broken_penalty",
    "interlinepenalty": "interline_penalty",
    "interfootnotelinepenalty": "interfootnoteline_penalty"}
_LATEX_PAGE_PENALTIES = {
    "clubpenalty": _page_builder.CLUB_PENALTY,
    "widowpenalty": _page_builder.WIDOW_PENALTY,
    "displaywidowpenalty": _page_builder.DISPLAY_WIDOW_PENALTY,
    "brokenpenalty": _page_builder.BROKEN_PENALTY,
    "interlinepenalty": _page_builder.INTERLINE_PENALTY,
    "interfootnotelinepenalty": _page_builder.INTERFOOTNOTELINE_PENALTY}
# LaTeX's count constants (latex.ltx \chardef / \mathchardef), as a count
# assignment may name them.
_COUNT_CONSTANTS = {"z@": 0, "@ne": 1, "tw@": 2, "thr@@": 3, "sixt@@n": 16,
                    "@cclv": 255, "@cclvi": 256, "@m": 1000, "@M": 10000,
                    "@MM": 20000}
# parskip.sty's \parskip stretch (.5\baselineskip plus 2pt), scaled points.
_PARSKIP_PACKAGE_STRETCH_SP = 2 * 65536
_EM_LENGTH_RE = re.compile(r"\s*([+-]?)\s*(\d*(?:[.,]\d*)?)\s*em\s*\Z")
_FILL_RE = re.compile(r"\\(?:fill|stretch)\b|\bfil+\b")
# Sectioning the standard classes set run in (\\@startsection's negative
# afterskip, -1em): the title opening the paragraph after it, then a space
# of 1em in that paragraph's font.
_RUN_IN_SECTIONS = frozenset(("paragraph", "subparagraph"))
# The classes that set \\chapter, and \\part, on pages of their own; and
# book's \\frontmatter, \\mainmatter and \\backmatter, each starting a page.
_PAGED_CLASSES = frozenset(("report", "book"))
_MATTER = frozenset(("frontmatter", "mainmatter", "backmatter"))
# What a node is to a paragraph: the constructs that typeset something where
# they stand (a run-in heading waiting for its paragraph is set before them,
# as LaTeX's \\if@noskipsec \\leavevmode sets it), and the rest of the
# kinds :meth:`_Converter._block_kind` names, which end a paragraph only.
_TYPESETTING_BLOCKS = frozenset(("heading", "page_break", "maketitle",
                                 "display", "code", "include", "environment",
                                 "matter"))
# The definition commands (latex_macros): LaTeX sets nothing for them.
_DEFINITIONS = LATEX_DEFINITIONS | TEX_DEFINITIONS | EXPANDING_DEFINITIONS
# amsmath's multi-line displays (and eqnarray): their full-width layout has
# no native counterpart, starred or not.
_MULTILINE_DISPLAYS = frozenset(("align", "gather", "multline", "flalign",
                                 "alignat", "eqnarray"))
# The display environments LaTeX numbers (their starred forms do not).
_NUMBERED_DISPLAYS = frozenset(("equation", "align", "gather", "multline",
                                "flalign", "alignat", "eqnarray"))
_PAGE_BREAKS = frozenset(("newpage", "clearpage", "cleardoublepage",
                          "pagebreak"))
_REFERENCES = frozenset(("ref", "eqref", "pageref", "autoref", "cref", "Cref",
                         "nameref"))
# The packages that define a reference command beyond the kernel's (and
# amsmath's \eqref, which the importer has always read): one loaded makes it
# a command of the document.
_REFERENCE_PACKAGES = {"cref": ("cleveref",), "Cref": ("cleveref",),
                       "autoref": ("hyperref",),
                       "nameref": ("nameref", "hyperref")}
# What nameref's title string drops (gettitlestring.sty,
# \GTS@DisablePredefinedCmds), and what it would set anew -- a reference
# holding one is kept as written.
_TITLE_DROPPED = frozenset(("label", "zlabel", "index", "glossary",
                            "markboth", "markright", "phantomsection",
                            "addcontentsline", "raggedright", "raggedleft",
                            "centering"))
_TITLE_KEPT = frozenset(("footnote", "footnotemark", "footnotetext", "thanks",
                         "marginpar", "todo"))
# Commands that make paragraphs, vertical material or notes -- lipsum's and
# blindtext's paragraphs, a rule across the page (\hrule), todonotes' notes
# and lists: kept as written, each a block of its own, as LaTeX ends the
# paragraph around it (never set inside a line, where they cannot be).
_KEPT_BLOCK_COMMANDS = frozenset((
    "hrule", "line", "leftline", "rightline", "centerline",
    "lipsum", "Lipsum", "blindtext", "Blindtext", "blinddocument",
    "Blinddocument", "todo", "missingfigure", "listoftodos"))
# The classes' list labels (article.cls, report.cls, book.cls): itemize's
# markers in \labelitemfont (\normalfont), enumerate's numbers, the
# counters' printed forms; and the class lengths of the list margins.
_ITEM_LABEL_NAMES = ("labelitemi", "labelitemii", "labelitemiii",
                     "labelitemiv")
_ITEM_LABEL_SOURCES = {
    "labelitemi": "\\normalfont\\textbullet",
    "labelitemii": "\\normalfont\\bfseries\\textendash",
    "labelitemiii": "\\normalfont\\textasteriskcentered",
    "labelitemiv": "\\normalfont\\textperiodcentered"}
_ENUM_COUNTERS = ("enumi", "enumii", "enumiii", "enumiv")
_ENUM_LABEL_SOURCES = {"labelenumi": "\\theenumi.",
                       "labelenumii": "(\\theenumii)",
                       "labelenumiii": "\\theenumiii.",
                       "labelenumiv": "\\theenumiv."}
_ENUM_THE_SOURCES = {"enumi": "\\arabic{enumi}", "enumii": "\\alph{enumii}",
                     "enumiii": "\\roman{enumiii}",
                     "enumiv": "\\Alph{enumiv}"}
_LABEL_DEFINITION_NAMES = frozenset(
    _ITEM_LABEL_NAMES + tuple(_ENUM_LABEL_SOURCES)
    + tuple("the" + counter for counter in _ENUM_COUNTERS))
_LIST_MARGIN_NAMES = ("leftmargini", "leftmarginii", "leftmarginiii",
                      "leftmarginiv", "leftmarginv", "leftmarginvi")
# The counter-printing commands, by the style each prints in.
_COUNTER_STYLES = {"arabic": _numbers.ARABIC, "alph": _numbers.ALPH,
                   "Alph": _numbers.UPPER_ALPH, "roman": _numbers.ROMAN,
                   "Roman": _numbers.UPPER_ROMAN,
                   "fnsymbol": _numbers.FNSYMBOL}
# enumitem's global list settings, which this does not read.
_ENUMITEM_GLOBAL = frozenset(("setlist", "setenumerate", "setitemize",
                              "setdescription", "newlist", "renewlist",
                              "SetEnumitemKey", "SetEnumitemValue",
                              "SetLabelAlign", "AddEnumerateCounter"))
# The citation commands: LaTeX's own, natbib's, and biblatex's own (set as
# LaTeX's \cite sets a citation: biblatex is not kept).
_NATBIB_CITATIONS = frozenset((
    "citet", "citep", "citealt", "citealp", "citeauthor", "Citet", "Citep",
    "Citealt", "Citealp", "Citeauthor", "citeyear", "citeyearpar",
    "citenum", "citefullauthor"))
# natbib's commands that take a star (\@ifstar: the full author list).
_NATBIB_STARRED = frozenset((
    "cite", "citet", "citep", "citealt", "citealp", "citeauthor", "Citet",
    "Citep", "Citealt", "Citealp", "Citeauthor"))
_BIBLATEX_CITATIONS = frozenset(("parencite", "textcite", "autocite",
                                 "footcite"))
_CITATIONS = (frozenset(("cite", "nocite")) | _NATBIB_CITATIONS
              | _BIBLATEX_CITATIONS)
# natbib's commands setting how its citations print.
_NATBIB_STYLE_COMMANDS = frozenset(("bibpunct", "setcitestyle", "citestyle"))
# The classes whose reference list opens a page of its own (thebibliography's
# \chapter*{\bibname}, natbib's \bibsection without ``sectionbib``).
_CHAPTER_CLASSES = frozenset(("report", "book"))
# natbib's settings a ``bibliography`` node states: its punctuation, and the
# switches its ``natbib_flags`` name.
_NATBIB_PUNCTUATION = ("open", "close", "sep", "aysep", "yrsep", "cmt")
_NATBIB_FLAGS = ("numbers", "super", "sort", "compress", "longnames",
                 "nonamebreak", "bibstyle")
# The family a document's \normalfont selects, as a bibliography node and
# the model name it.
_FAMILY_IR_NAMES = {SANS: "sans", MONO: "mono"}
_FAMILY_MODEL_NAMES = {SANS: "Latin Modern Sans", MONO: "Latin Modern Mono"}
_LISTS = {"itemize": False, "enumerate": True, "description": False}
_QUOTES = frozenset(("quote", "quotation", "verse"))
_ALIGNMENTS = {"center": "center", "flushleft": "left",
               "flushright": "right"}
_CODE_ENVIRONMENTS = frozenset(("verbatim", "verbatim*", "Verbatim",
                                "Verbatim*", "BVerbatim", "LVerbatim",
                                "lstlisting", "minted"))
_PREAMBLE_DATA = frozenset(("documentclass", "usepackage", "RequirePackage",
                            "title", "author", "date", "geometry",
                            "graphicspath", "bibliographystyle",
                            "addbibresource", "linespread", "setstretch",
                            "onehalfspacing", "doublespacing",
                            "singlespacing", "pagestyle", "definecolor",
                            "colorlet", "urlstyle"))
# The font url.sty sets a \\url in (\\UrlFont) under each \\urlstyle: a family
# (\\ttfamily, \\rmfamily, \\sffamily), or none -- ``same``, the text's own.
_URL_STYLES = {"tt": "tt", "rm": "rm", "sf": "sf", "same": None}
# url.sty's own style (its \\urlstyle{tt}).
_DEFAULT_URL_STYLE = "tt"
# The commands that set a URL as url.sty sets it (url_breaks): url.sty's
# \\url and \\path (\\DeclareUrlCommand\\path{\\urlstyle{tt}}), and
# hyperref's \\nolinkurl (\\Hurl, url.sty's \\Url); hyperref's \\url too,
# which it redefines.
_URL_COMMANDS = frozenset(("url", "path", "nolinkurl"))
# The packages that load url.sty: itself, hyperref (\\RequirePackage{url})
# and xurl, which passes it its own options.
_URL_LOADERS = frozenset(("url", "hyperref", "xurl"))
# url.sty's options that change what its formula holds (url_breaks):
# ``hyphens`` (a line may break after ``-``), ``spaces`` (and at a space)
# and ``obeyspaces`` (a space is kept).
_URL_OPTIONS = frozenset(("hyphens", "spaces", "obeyspaces"))
# What hyperref's \\hyper@normalise makes of the control sequences a URL may
# write for a character LaTeX would read otherwise.
_HYPERREF_URL_SYMBOLS = {"%": "%", "#": "#", "&": "&", "_": "_", "~": "~",
                         "\\": "\\"}
_HYPERREF_URL_WORDS = {"textunderscore": "_", "textasciitilde": "~"}
# Graphics: the extensions each engine's driver looks for, in its order (the
# \Gin@extensions of pdftex.def and xetex.def); the ones Monolith ingests;
# the packages that make a source an XeTeX one.
_PDFTEX_GRAPHICS = (".pdf", ".png", ".jpg", ".mps", ".jpeg", ".jbig2",
                    ".jb2", ".PDF", ".PNG", ".JPG", ".JPEG", ".JBIG2", ".JB2")
_XETEX_GRAPHICS = (".pdf", ".PDF", ".ai", ".AI", ".png", ".PNG", ".jpg",
                   ".JPG", ".jpeg", ".JPEG", ".jp2", ".JP2", ".jpf", ".JPF",
                   ".bmp", ".BMP", ".ps", ".PS", ".eps", ".EPS", ".mps",
                   ".MPS")
_GRAPHICS_EXTENSIONS = frozenset(_PDFTEX_GRAPHICS + _XETEX_GRAPHICS)
_INGESTIBLE_GRAPHICS = frozenset((".pdf", ".png", ".jpg", ".jpeg", ".bmp"))
_XETEX_PACKAGES = frozenset(("fontspec", "polyglossia", "unicode-math",
                             "xltxtra", "xunicode", "mathspec"))
_SIZE_RE = re.compile(r"\s*([0-9]*\.?[0-9]*)\s*\\(textwidth|linewidth|"
                      r"columnwidth|textheight)\s*\Z")
# The commands that only space or align the pieces of a float.
_FLOAT_SPACING = frozenset(("centering", "hfill", "hspace", "vspace", "quad",
                            "qquad", "medskip", "smallskip", "bigskip",
                            "noindent", "par", "raggedright", "raggedleft",
                            "\\"))
# The tabular environments, and the argument their column specification is.
_TABULARS = {"tabular": 1, "tabular*": 2, "tabularx": 1, "longtable": 1}
_RULES = frozenset(("hline", "toprule", "midrule", "bottomrule", "cmidrule",
                    "cline", "addlinespace", "specialrule", "morecmidrules",
                    "hhline"))
_LONGTABLE_PARTS = frozenset(("endfirsthead", "endfoot", "endlastfoot"))
# The lengths that set the page and text block, and the packages that set
# them without geometry: a preamble assigning one, or loading one, lays out
# a page the class table and geometry's options do not describe.
_LAYOUT_LENGTHS = frozenset((
    "paperwidth", "paperheight", "textwidth", "textheight", "oddsidemargin",
    "evensidemargin", "topmargin", "headheight", "headsep", "hoffset",
    "voffset", "columnsep", "columnwidth", "pdfpagewidth", "pdfpageheight"))
# The lengths the preamble may set that the page is set by but that leave
# its text block where it is (Typesetting): the paragraph indent and skip,
# the folio's distance below the text, the footnote and margin-note
# settings.
_TYPESETTING_LENGTHS = frozenset((
    "parindent", "parskip", "footskip", "footnotesep", "marginparsep",
    "marginparpush", "marginparwidth"))
# The page styles the standard classes define, and the folio each sets:
# plain's centred foot (empty sets none; headings and myheadings set it in
# the running head, which Monolith does not set -- kept as plain's, reported).
_PAGE_STYLES = {"plain": "plain", "empty": "empty", "headings": "plain",
                "myheadings": "plain"}
_LAYOUT_PACKAGES = frozenset(("fullpage", "a4wide", "a4", "anysize",
                              "vmargin", "typearea", "savetrees", "layaureo",
                              "vmargins", "a5comb", "a4dutch", "geometry"))


def _bare(node):
    """Whether ``node`` takes no argument but empty groups -- ``\\ss{}``,
    ``\\LaTeX{}``: the group only ends the command's name."""
    for _kind, argument in node.args:
        if argument is None or _kind != "{":
            return False
        if any(child.kind != SPACE for child in argument.children):
            return False
    return True


def _last_option(options, choices, default):
    """The last of ``choices`` among the class ``options`` (in LaTeX the
    last one given wins), else ``default``."""
    return next((o for o in reversed(options) if o in choices), default)


def _switch_node(environment):
    """The bare declaration a size or font switch's environment
    (``\\begin{small}``) makes: the switch of its name, at the
    environment."""
    return Node(COMMAND, environment.part, environment.start,
                environment.start, environment.line, environment.column,
                name=environment.name)


def _ligatures(text, family=ROMAN):
    """``text`` with TeX's punctuation ligatures as their characters, as
    the Latin Modern face of ``family`` (an ``lm_text_faces`` family code)
    forms them."""
    pattern = _MONO_LIGATURE_RE if family == MONO else _LIGATURE_RE
    return pattern.sub(lambda m: _LIGATURE_MAP[m.group(0)], text)


def text_ligatures(text, family=ROMAN):
    """``text`` -- characters TeX reads in a row -- with TeX's punctuation
    ligatures as their characters, as the Latin Modern face of ``family``
    (an ``lm_text_faces`` family code) forms them: the importer's own
    reading, for another reader of LaTeX text (citation_text)."""
    return _ligatures(text, family)


def named_character(name):
    """The character the control word or symbol ``\\name`` sets alone in
    text (pdflatex's own definitions read in reverse), or None."""
    return _NAMED.get(name)


def accented_character(accent, base):
    """The character the accent command ``\\accent`` sets over ``base``
    (a letter, or ``\\i`` / ``\\j``), or None when pdflatex sets no one
    character for it."""
    return _ACCENTED.get((accent, base))


class _Style:
    """The text style in force.  The font, as NFSS holds it: ``family``
    (``lm_text_faces``' family code), ``series`` and ``shape`` (NFSS codes),
    ``size`` (None: the size of the text's container, ``base``; a size
    switch's name; or ``(size, baselineskip)`` in scaled points, from
    ``\\fontsize``) -- and ``pending``, the values ``\\fontfamily`` /
    ``\\fontseries`` / ``\\fontshape`` / ``\\fontsize`` set (name ->
    ``(value, the command that set it)``), which take effect at the next
    ``\\selectfont``.  ``color`` is the text colour (``'#RRGGBB'``, None for
    the default black); ``underline`` and ``script`` style the text;
    ``align`` is the paragraph alignment in force
    (:data:`_ALIGN_DECLARATIONS`), which a paragraph takes where it ends;
    ``url`` the \\urlstyle in force (:data:`_URL_STYLES`); ``skips`` the
    size switch whose list and display skips are in force (\\normalsize,
    \\small and \\footnotesize each set them: latex_vertical.SKIP_SIZES);
    ``centercr``: ``\\\\`` is \\@centercr there (center, flushleft,
    flushright, verse and the alignment declarations \\let it so), which
    ends its paragraph."""

    __slots__ = ("family", "series", "shape", "size", "base", "pending",
                 "color", "underline", "script", "align", "url", "skips",
                 "centercr")

    def __init__(self, family=ROMAN, series=MEDIUM_SERIES, shape="n",
                 size=None, base="normalsize", pending=None, color=None,
                 underline=False, script=None, align=_BODY_ALIGN,
                 url=_DEFAULT_URL_STYLE, skips="normalsize",
                 centercr=False):
        self.family = family
        self.series = series
        self.shape = shape
        self.size = size
        self.base = base
        self.pending = dict(pending or {})
        self.color = color
        self.underline = underline
        self.script = script
        self.align = align
        self.url = url
        self.skips = skips
        self.centercr = centercr

    def copy(self):
        return _Style(self.family, self.series, self.shape, self.size,
                      self.base, self.pending, self.color, self.underline,
                      self.script, self.align, self.url, self.skips,
                      self.centercr)

    def assign(self, other):
        """Take every value of ``other``: what a group's contents declared,
        kept where the group is not a TeX group (an author macro's
        expansion)."""
        for name in self.__slots__:
            value = getattr(other, name)
            setattr(self, name, dict(value) if name == "pending" else value)


class _Scope:
    """Where a group read in its list's stream (:meth:`_Converter.blocks`)
    opens or closes (``opens``); in a float (:meth:`_Converter.float_parts`)
    an opening one may set an alignment (``align``: a ``center``
    environment's). What the group declared is undone where it closes."""

    __slots__ = ("opens", "align")
    kind = "scope"

    def __init__(self, opens, align=None):
        self.opens = opens
        self.align = align


# Where an ``\include`` file's content ends in its list's stream.
_INCLUDE_END = object()


class _Converter:
    """One read project mapped to IR nodes and diagnostics."""

    def __init__(self, document, package, limits, build_numbers=None,
                 build_pages=None):
        self.document = document
        self.package = package
        self.limits = limits
        # The numbers a reference build of this source printed, read from its
        # .aux as data (latex_build_aux): a {label: printed_number} mapping used
        # to fill a reference number the source alone does not give (A8). Empty
        # when no build ran. A plain string per label, already vetted by the
        # reader (no command or math); it never overrides a number the importer
        # knows, and a disagreement between the two is reported, not silently
        # taken (_resolve_reference_number).
        self.build_labels = dict(build_numbers or {})
        # The page each label stood on in that build ({label: page}): what
        # \pageref prints (reference_spans).
        self.build_pages = dict(build_pages or {})
        self.diagnostics = []
        self._ids = 0
        self.labels = {}
        # The \footnotetext each \footnotemark pairs with, and the texts
        # paired (collect: pair_footnote_parts).
        self.footnote_pairs = {}
        self.paired_texts = set()
        self.placed = set()
        self.references = {}
        # The names a reference prints (latex_reference_names), set in run().
        self.reference_names = None
        # Whether a title is being set as \nameref prints it (title_spans).
        self.in_reference_title = False
        # Each construct kept inline (raw_inline's node id): its node and the
        # style in force there, should its paragraph be kept whole
        # (kept_paragraph).
        self.raw_sources = {}
        self.records = []
        self.top_depth = None
        self.title = None
        self.author = None
        self.date = None
        self.title_nodes = None
        self.author_nodes = None
        self.date_nodes = None
        # Whether the title, the authors or the date are being set (by
        # \maketitle): a \thanks -- and a \footnote, which \maketitle lets
        # be \thanks -- is then a lapped footnote (:meth:`thanks`).
        self.in_title = False
        self.document_class = None
        self.class_options = ""
        self.geometry = None
        self.packages = set()
        self.graphics_path = [""]
        # The engine the document targets (latex_numbering and the block
        # context use it), set in run() by resolve_engine() once the preamble
        # has named its packages.
        self.engine = "pdflatex"
        self.bib_style = None
        # The reference list: the databases \bibliography names, ``(name,
        # text)`` in its order; a ``thebibliography`` the source writes out
        # itself (its source); where the list stands -- ``(placeholder id,
        # node, state there)`` -- once a list command is met; natbib's
        # options (as \usepackage gives them) and the preamble's citation
        # style commands after it, in order; and whether cite.sty was loaded
        # before natbib (natbib then sorts).
        self.databases = []
        self.kept_list = None
        self.list_place = None
        self.natbib_options = []
        self.natbib_style_commands = []
        self.natbib_after_cite = False
        self.layout = None
        self.layout_changes = []
        # (preamble, engine) a raw block renders in, or None.
        self.block_context = None
        # LaTeX's numbers for this document (latex_numbering), set in run().
        self.numbering = None
        # Whether the document has amsmath / mathtools (latex_math_forms),
        # set in run().
        self.amsmath = False
        self.mathtools = False
        self.list_depth = 0
        # LaTeX's list depths where the conversion stands: \\@listdepth
        # (every list environment, quote, quotation and verse), itemize's
        # \\@itemdepth and enumerate's \\@enumdepth; each enumerate
        # counter's value now and the last value each depth's list ended at
        # (enumitem's ``resume``).
        self.latex_list_depth = 0
        self.item_depth = 0
        self.enum_depth = 0
        self.enum_values = {}
        self.enum_last = {}
        # The preamble's own label and counter forms (\\labelitemi ...,
        # \\labelenumi ..., \\theenumi ...): name -> its LaTeX; and whether
        # it sets enumitem's lists globally (\\setlist ...), which this does
        # not read.
        self.label_definitions = {}
        self.enumitem_global = False
        # \\reversemarginpar / \\normalmarginpar: the switch standing now
        # (LaTeX's \\if@reversemargin, a local assignment), and the side a
        # margin note being converted takes (_margin_note).
        self.marginpar_reverse = False
        self.marginpar_side = False
        # Whether the margin note being converted was met in vertical mode
        # with no line before it in its list (_margin_note reports it).
        self.marginpar_no_line_before = False
        # The ids of the inline nodes that are TeX's glue and kerns: those it
        # discards after a forced line break (every space but \\hspace*'s),
        # and those that are glue, the last of which a paragraph's \\par
        # removes (discard_after_breaks, drop_final_glue).
        self.discardable = set()
        self.glue = set()
        # The ids of the spans a diagnostic names, which keep their own node
        # (_merge).
        self.alone = set()
        # Whether the page LaTeX would start on a right-hand page was
        # reported (report_blank_page).
        self.blank_page_reported = False
        # The class's sizes and lengths (latex_classes), set in run() once
        # the preamble named the class and its size option; None for a class
        # the table does not hold.
        self.metrics = None
        # The document's family (\\familydefault), the colours it names
        # (None until a colour package is loaded), and the typesetting values
        # its preamble sets: \\baselinestretch (a decimal string), the
        # paragraph indent and skip, the page style, the folio distance and
        # the margin-note settings, each None where the class's stands.
        self.family_default = ROMAN
        # The \\urlstyle the preamble leaves in force (url.sty's tt unless
        # it sets another); whether url.sty is loaded (by a package that
        # loads it: _URL_LOADERS), the options it was loaded with
        # (_URL_OPTIONS of its own, those passed to it and the class's) and
        # those passed to it before it is loaded (\\PassOptionsToPackage);
        # and the ids of the reader's URL commands that stand in a
        # command's argument or an author macro's expansion, whose text TeX
        # has read as tokens before the command reads it (run()).
        self.url_style = _DEFAULT_URL_STYLE
        # The text encoding the preamble leaves in force: fontenc's last
        # option, LaTeX's OT1 without it.
        self.text_encoding = "OT1"
        self.url_loaded = False
        self.url_options = frozenset()
        self.url_passed_options = []
        self.tokenized_urls = frozenset()
        self.colors = None
        self.baselinestretch = None
        self.parindent_sp = None
        self.parskip_sp = None
        # \\parskip's finite stretch where the preamble sets it (None: the
        # class's), the page-break penalties it assigns (name -> value) and
        # its \\raggedbottom / \\flushbottom ("ragged" / "flush"; None:
        # the class's).
        self.parskip_stretch_sp = None
        self.page_penalties = {}
        self.bottom = None
        self.page_style = None
        self.footskip_sp = None
        self.footnotesep_sp = None
        self.marginparsep_sp = None
        self.marginparpush_sp = None
        self.marginparwidth_sp = None
        # The approximations of a font or size already reported: each
        # distinct one once.
        self.font_reported = set()
        # Paragraph indentation, as TeX sets it: whether the stream being
        # read indents its paragraphs (the body and a quotation do; a list
        # item, a note, a cell does not), whether the next paragraph follows
        # a heading (the classes' \\@afterheading leaves it unindented) and
        # whether it continues a paragraph a display or a list interrupted
        # (no new paragraph: no indent).
        self.indenting = True
        self.after_heading = False
        self.continues = False
        # indentfirst: the paragraph after a heading is indented.
        self.indent_first = False
        # LaTeX's vertical-mode macros as the conversion meets the source
        # (latex_vertical.LatexVertical), for a class whose values are
        # known (set in run(); None otherwise -- no vertical material is
        # stated, and the document's own spacing stands); how many texts
        # of their own -- a note's, a cell's, a caption's -- the conversion
        # is inside, which stand in no vertical list of the page's
        # (:meth:`off_page`); and what the line of the paragraph TeX holds
        # open holds: "text", or "empty" -- a display ended it, or a
        # \\noindent began it with nothing after -- read where a display
        # begins (:meth:`display_line`); None in vertical mode.
        self.vertical = None
        self.vertical_held = 0
        self.vertical_line = None
        # The \\listparindent of the list environment whose stream is being
        # read when it indents its paragraphs (quotation's 1.5em), in scaled
        # points; None outside one -- the document's \\parindent.
        self.list_parindent_sp = None
        # The \\@centercr breaks made (their node ids), each with the
        # material it holds when no text follows it in its paragraph.
        self.centercr_endings = {}
        # \\parskip's finite shrink where the preamble sets it (None: the
        # class's).
        self.parskip_shrink_sp = None
        # \\color ends with \\ignorespaces (xcolor's \\XC@display, color.sty's
        # \\@declaredcolor): the spaces after it set nothing.
        self.ignoring_spaces = False

    # -- ids, locations, diagnostics ------------------------------------------

    def new_id(self, prefix):
        self._ids += 1
        return "%s%d" % (prefix, self._ids)

    def location(self, node):
        if node is None:
            return None
        # What an author macro's expansion holds stands where the use does.
        while node.part in self.document.origins:
            node = self.document.origins[node.part]
        return SourceSpan(part=node.part, start=node.start, end=node.end,
                          unit="char", line=node.line, column=node.column)

    def diag(self, code, node=None, severity="warning", node_id=None,
             **params):
        if len(self.diagnostics) >= self.limits.max_diagnostics:
            return
        self.diagnostics.append(ImportDiagnostic(
            code=code, severity=severity, params=params or None,
            location=self.location(node), node_id=node_id))

    def source(self, node):
        return self.document.sources[node.part][node.start:node.end]

    # -- the whole document ---------------------------------------------------

    def run(self):
        document = self.document
        self.report_package()
        self.report_reader()
        self.preamble(document.preamble)
        self.engine = self.resolve_engine()
        if self.engine == "pdflatex" and self.text_encoding != "T1":
            # Monolith sets text in Latin Modern's T1 fonts: an encoding
            # whose glyphs, ligatures and kerns differ (OT1's ``<``, ``>``,
            # ``|`` and ``"``, the accents it builds) is reported.
            self.diag("latex.text.encoding_as_t1",
                      encoding=self.text_encoding)
        self.block_context = self.context_of(document)
        self.conditionals = self.conditionals_of(document)
        if self.layout_changes:
            # The preamble lays out its own page: sizes against it are not
            # computed, and so reported, rather than computed wrongly.
            self.layout = PageLayout(reasons=self.layout_changes)
            self.diag("latex.page.layout_unknown", severity="info",
                      changes=", ".join(sorted(set(self.layout_changes))))
        else:
            self.layout = page_layout(self.document_class,
                                      self.class_options, self.geometry)
        if document.body is None:
            self.diag("latex.document.no_body", severity="error")
            body = []
        else:
            body = document.body
        self.amsmath = amsmath_in_effect(document)
        self.mathtools = mathtools_in_effect(document)
        self.numbering = Numbering(self.document_class, document.preamble,
                                   document.body, document.sources)
        if not self.numbering.known and document.body is not None:
            self.diag("latex.numbering.unknown_class", severity="info",
                      document_class=self.document_class or "")
        self.reference_names = self.reference_names_of(document)
        self.tokenized_urls = _urls_in_arguments(
            list(document.preamble) + list(body))
        self.collect(body)
        self.vertical = self.vertical_machine()
        made = [self.resolve_references(block) for block in self.blocks(body)]
        made.extend(self.vertical_tail())
        blocks = self.without_edge_breaks(made)
        blocks, bibliography = self.reference_list(blocks)
        section = IRNode(node_id=self.new_id("s"), kind="section",
                         attrs=self.page_attrs(), children=tuple(blocks))
        children = [section] + self.records
        if bibliography is not None:
            children.append(bibliography)
        attrs = {}
        if self.title:
            attrs["title"] = self.title
        if self.author:
            attrs["author"] = self.author
        return IRNode(node_id="doc", kind="document", attrs=attrs,
                      children=tuple(children))

    def list_style(self):
        """The BibTeX style the reference list is made with: the document's
        \\bibliographystyle, as the new document takes it (a name
        Typesetting holds), else Typesetting's own default -- the style the
        document's list is made with once imported."""
        if self.bib_style:
            try:
                return Typesetting(
                    bibliography_style=self.bib_style).bibliography_style
            except (TypeError, ValueError):
                pass
        return Typesetting().bibliography_style

    def project_style(self, style):
        """The text of the style ``style``'s ``.bst`` the project carries
        (BibTeX finds it in the document's folder before the TeX
        distribution's), or None."""
        base = self.package.root.rpartition("/")[0]
        member, problem = resolve_member(self.package.members, base,
                                         style + ".bst", ("",))
        if member is None:
            return None
        self.note_case(problem, None, style + ".bst")
        data = self.package.read(member)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("latin-1")

    def citation_configuration(self, cites):
        """How the document's citations print (citation_text's
        configuration): natbib's settings -- its options (the class's it
        declares among them), cite.sty's ``sort``, then the preamble's
        \\bibpunct / \\setcitestyle / \\citestyle in order -- when it loads
        natbib, else LaTeX's own \\cite.  ``cites``: whether the document
        cites, when the packages that print citations otherwise than this
        sets them are reported (biblatex, cite.sty without natbib, mcite)
        and natbib's options that merge citations, which are not kept."""
        if "natbib" not in self.packages:
            if cites:
                for package in ("biblatex", "cite", "mcite"):
                    if package in self.packages:
                        self.diag("latex.citation.package_not_kept",
                                  package=package)
            return {"package": LATEX_CITATIONS}
        config, unknown = natbib_configuration(
            self.natbib_options,
            [o.strip() for o in self.class_options.split(",") if o.strip()],
            self.natbib_after_cite)
        for option in unknown:
            self.diag("latex.citation.option_unknown", option=option)
        if cites and config.get("merge"):
            self.diag("latex.citation.option_not_kept", option="merge")
        if cites and "mcite" in self.packages:
            self.diag("latex.citation.package_not_kept", package="mcite")
        for node in self.natbib_style_commands:
            if node.name == "bibpunct" and node.arg(6) is not None:
                values = [self.plain_raw(node.arg(k)) for k in range(1, 7)]
                cmt = (self.note_source(node.arg(0))
                       if node.arg(0) is not None else ", ")
                config = natbib_punctuation(config, *values, cmt=cmt)
            elif node.name == "setcitestyle" and node.arg(0) is not None:
                config = natbib_setcitestyle(config,
                                             self.note_source(node.arg(0)))
            elif node.name == "citestyle" and node.arg(0) is not None:
                config = natbib_citestyle(config, self.plain_raw(node.arg(0)))
        config["package"] = NATBIB_CITATIONS
        return config

    def reference_list(self, blocks):
        """``(blocks, bibliography)``: the document's blocks with its
        reference list where it stands (its placeholder,
        :meth:`list_placeholder`, replaced by the list's blocks, as
        bibliography.DocumentReferences makes them -- each a raw block in
        its role, set in the document's context under the state where the
        list stands, a page break before the first in a class whose list
        opens a page), and the ``bibliography`` node stating what the list
        is made from (None for a document with no citation, no list and no
        natbib)."""
        citations = _cited_keys(blocks)
        place = self.list_place
        if not citations and place is None and "natbib" not in self.packages:
            return blocks, None
        config = self.citation_configuration(bool(citations))
        natbib = config["package"] == NATBIB_CITATIONS
        style = self.list_style()
        if self.bib_style is None and self.databases:
            self.diag("latex.bibliography.no_style", style=style)
        style_source = self.project_style(style)
        package = dict(config)
        family = _FAMILY_MODEL_NAMES.get(self.family_default)
        if family is not None:
            package["default_family"] = family
        new_page = (self.document_class in _CHAPTER_CLASSES
                    and not (natbib and config.get("sectionbib")))
        state = place[2] if place is not None else ""
        made = []
        if place is not None:
            node = place[1]
            setup = BibliographySetup(self.databases, style_source,
                                      self.kept_list, None, package, new_page)
            refs = DocumentReferences(setup, style, [], citations)
            if refs.problem is not None:
                if style_source is None and refs.problem == "style not found":
                    self.diag("latex.bibliography.style_missing", node,
                              style=style)
                else:
                    self.diag("latex.bibliography.style_failed", node,
                              style=style, detail=refs.problem)
            sources = refs.blocks()
            if sources and self.block_context is None:
                self.diag("latex.bibliography.list_not_set", node)
                sources = []
            if sources:
                if new_page:
                    made.append(self.page_break(node))
                for index, source in enumerate(sources):
                    attrs = {"syntax": "latex", "source": source,
                             "align": "left", "role": "reference_list"}
                    attrs["context"], attrs["engine"] = self.block_context
                    if state:
                        attrs["state"] = state
                    made.append(IRNode(
                        node_id=self.new_id("ref"), kind="raw_block",
                        location=self.location(node), attrs=attrs))
                self.diag("latex.bibliography.list_set", node,
                          severity="info", items=len(sources), style=style)
        blocks = _replaced(blocks, place[0] if place is not None else None,
                           made)
        attrs = {"citations": "natbib" if natbib else "latex"}
        if natbib:
            attrs["natbib_punctuation"] = {name: config[name]
                                           for name in _NATBIB_PUNCTUATION}
            attrs["natbib_flags"] = [name for name in _NATBIB_FLAGS
                                     if config.get(name)]
        if style_source is not None:
            attrs["style_source"] = style_source
        if self.kept_list is not None:
            attrs["kept"] = self.kept_list
        if self.block_context is not None:
            attrs["context"], attrs["engine"] = self.block_context
            if state:
                attrs["state"] = state
        if family is not None:
            attrs["default_family"] = _FAMILY_IR_NAMES[self.family_default]
        if new_page:
            attrs["new_page"] = True
        databases = tuple(
            IRNode(node_id=self.new_id("bibdb"), kind="bibliography_database",
                   attrs={"name": name, "text": text})
            for name, text in self.databases)
        return blocks, IRNode(node_id=self.new_id("bibs"),
                              kind="bibliography", attrs=attrs,
                              children=databases)

    def without_edge_breaks(self, blocks):
        """``blocks`` without the page breaks before the first and after the
        last of the rest: a page break on a page holding nothing yet sets
        nothing in LaTeX (``\\clearpage`` and ``\\newpage`` ship out no empty
        page, ``\\end{document}`` ends the last), so none is kept there --
        each reported where the source has one."""
        def is_page_break(node):
            return node.kind == "break" and node.attr("kind") == "page"

        # The vertical material among them stands (a page's top discards
        # what it does not keep): only the page breaks go.
        first = 0
        while first < len(blocks) and (is_page_break(blocks[first])
                                       or blocks[first].kind == "vertical"):
            first += 1
        last = len(blocks)
        while last > first and (is_page_break(blocks[last - 1])
                                or blocks[last - 1].kind == "vertical"):
            last -= 1
        dropped = [node for node in blocks[:first] + blocks[last:]
                   if is_page_break(node)]
        for node in dropped:
            if node.location is not None and \
                    len(self.diagnostics) < self.limits.max_diagnostics:
                self.diagnostics.append(ImportDiagnostic(
                    code="latex.page.break_without_content", severity="info",
                    location=node.location))
        return ([node for node in blocks[:first] if not is_page_break(node)]
                + blocks[first:last]
                + [node for node in blocks[last:]
                   if not is_page_break(node)])

    def reference_names_of(self, document):
        """The names ``document``'s ``\\cref`` / ``\\Cref`` / ``\\autoref``
        print (latex_reference_names): its class and declarations, in
        document order, and its sources."""
        events = []
        for node in _in_document_order(
                list(document.preamble) + list(document.body or []),
                ("usepackage", "RequirePackage", "newtheorem")):
            if node.name == "newtheorem":
                events.append(("theorem", self.source(node), node.star))
            elif node.arg(1) is not None:
                options = self.plain_raw(node.arg(0)) \
                    if node.arg(0) is not None else ""
                events.append(("package", package_names(document, node),
                               options))
        return ReferenceNames(self.document_class, self.class_options, events,
                              list(document.sources.values()))

    def resolve_references(self, node):
        """``node`` with every cross_reference whose label was not placed as
        an IR anchor (it sits in content kept as raw source) turned into the
        text it prints -- its own spans -- with nothing to link to."""
        if not node.children:
            return node
        children = []
        changed = False
        for child in node.children:
            if child.kind == "cross_reference" \
                    and child.attr("target_id") not in self.placed:
                source = self.references[child.node_id]
                self.diag("latex.reference.as_text", source, severity="info",
                          label=self.plain_raw(source.args[-1][1]))
                children.extend(child.children)
                changed = True
                continue
            resolved = self.resolve_references(child)
            changed = changed or resolved is not child
            children.append(resolved)
        if not changed:
            return node
        return IRNode(node_id=node.node_id, kind=node.kind,
                      disposition=node.disposition, location=node.location,
                      attrs=dict(node.attrs), children=tuple(children))

    def report_package(self):
        for name, reason in self.package.excluded:
            if reason != EXCLUDED_TYPE:
                self.diag("latex.project.file_excluded", path=name,
                          reason=reason)
        for name, codec in sorted(self.document.encodings.items()):
            if codec != "utf-8":
                self.diag("latex.file.encoding", severity="info", path=name,
                          encoding=codec)

    def report_reader(self):
        for code, node, detail in self.document.problems:
            self.diag("latex.source." + code, node,
                      severity="info" if code in INFORMATIONAL_PROBLEMS
                      else "warning", detail=detail)

    def note_case(self, problem, node, target):
        """Report a file found only by ignoring capital letters in its name
        (:data:`~monolith_core.latex_reader.PROBLEM_INCLUDE_CASE`) as
        information, as the reader reports an include found that way."""
        if problem == PROBLEM_INCLUDE_CASE:
            self.diag("latex.source.include_case", node, severity="info",
                      detail=target)

    def preamble(self, nodes):
        """The document's metadata from its preamble, and the typesetting
        values it sets (:meth:`preamble_typesetting`); every other preamble
        command is setup, not content, and is reported by name once."""
        others = {}
        for index, node in enumerate(nodes):
            if node.kind != COMMAND:
                continue
            if self.preamble_typesetting(node, nodes, index):
                continue
            if self.store_title_part(node):
                continue
            if node.name == "documentclass" and node.arg(1) is not None:
                self.document_class = self.plain_raw(node.arg(1))
                if node.arg(0) is not None:
                    self.class_options = self.plain_raw(node.arg(0))
                self.metrics = class_metrics(self.document_class,
                                             self.size_option())
            elif node.name in ("usepackage", "RequirePackage") \
                    and node.arg(1) is not None:
                names = package_names(self.document, node)
                self.load_url(node, names)
                if "fontenc" in names and node.arg(0) is not None:
                    options = [o.strip() for o in
                               self.plain_raw(node.arg(0)).split(",")
                               if o.strip()]
                    if options:
                        self.text_encoding = options[-1]
                if "natbib" in names and "natbib" not in self.packages:
                    # natbib's options, as LaTeX gives them to it; cite.sty
                    # loaded before it (natbib then executes ``sort``).
                    self.natbib_after_cite = "cite" in self.packages
                    self.natbib_options = (
                        [o.strip() for o in
                         self.plain_raw(node.arg(0)).split(",") if o.strip()]
                        if node.arg(0) is not None else [])
                self.packages.update(names)
                self.package_typesetting(node, names)
                self.layout_changes.extend(
                    "package " + n for n in names
                    if n in _LAYOUT_PACKAGES and n != "geometry")
                if "geometry" in names:
                    self.geometry = (self.geometry or []) + [
                        self.plain_raw(node.arg(0))
                        if node.arg(0) is not None else ""]
            elif node.name == "PassOptionsToPackage" \
                    and self.pass_url_options(node):
                continue
            elif node.name == "geometry" and node.arg(0) is not None:
                self.geometry = (self.geometry or []) + [
                    self.plain_raw(node.arg(0))]
            elif node.name == "graphicspath" and node.arg(0) is not None:
                self.graphics_path = [""] + re.findall(
                    r"\{([^{}]*)\}", self.plain_raw(node.arg(0)))
            elif node.name == "bibliographystyle" and node.arg(0) is not None:
                self.bib_style = self.plain_raw(node.arg(0))
            elif node.name in _NATBIB_STYLE_COMMANDS \
                    and "natbib" in self.packages:
                # natbib's citation style, set in the preamble after it.
                self.natbib_style_commands.append(node)
            elif self.store_label_definition(node):
                # Read: the labels are made from it (or known not to be).
                continue
            elif node.name == "addbibresource" and node.args \
                    and node.args[-1][1] is not None:
                self.read_databases(node, [self.plain_raw(node.args[-1][1])])
            elif node.name in ("setlength", "addtolength") \
                    and node.arg(0) is not None \
                    and self.plain_raw(node.arg(0)).lstrip("\\") \
                    in _LAYOUT_LENGTHS:
                self.layout_changes.append(self.plain_raw(node.arg(0)))
                others[node.name] = others.get(node.name, 0) + 1
            elif node.name in _LAYOUT_LENGTHS:
                self.layout_changes.append("\\" + node.name)
                others[node.name] = others.get(node.name, 0) + 1
            elif node.name not in _PREAMBLE_DATA:
                others[node.name] = others.get(node.name, 0) + 1
        for name in sorted(others):
            self.diag("latex.preamble.not_imported", severity="info",
                      command=name, count=others[name])

    def load_url(self, node, names):
        """Note url.sty loaded by the ``\\usepackage`` / ``\\RequirePackage``
        ``node`` loading ``names`` (_URL_LOADERS), the first time: the
        options it is loaded with -- its own (or xurl's, which xurl passes
        on), those passed to it before (\\PassOptionsToPackage) and the
        class's global ones, each of _URL_OPTIONS url.sty declares."""
        if self.url_loaded or not set(names) & _URL_LOADERS:
            return
        self.url_loaded = True
        given = []
        if (("url" in names or "xurl" in names)
                and node.arg(0) is not None):
            given = self.plain_raw(node.arg(0)).split(",")
        given += self.url_passed_options
        given += self.class_options.split(",")
        self.url_options = frozenset(
            option.strip() for option in given
            if option.strip() in _URL_OPTIONS)

    def pass_url_options(self, node):
        """Read a ``\\PassOptionsToPackage{options}{packages}`` that names
        url.sty before it is loaded (its options then url.sty's, load_url);
        whether ``node`` was one (any other is not imported)."""
        if node.arg(0) is None or node.arg(1) is None:
            return False
        packages = [name.strip()
                    for name in self.plain_raw(node.arg(1)).split(",")]
        if "url" not in packages:
            return False
        if not self.url_loaded:
            self.url_passed_options.extend(
                self.plain_raw(node.arg(0)).split(","))
        return True

    def store_label_definition(self, node):
        """Keep a preamble definition of a list label or an enumerate
        counter's printed form (``\\renewcommand{\\labelitemi}{...}``,
        ``\\def\\theenumii{...}``: :data:`_LABEL_DEFINITION_NAMES`) as
        the LaTeX the labels are made from -- None for one that takes
        arguments or is not a body of its own (``\\let``), which makes
        those labels unknown -- and note enumitem's global settings; whether
        ``node`` was one."""
        name = node.name
        if name in _ENUMITEM_GLOBAL:
            self.enumitem_global = True
            return True
        if name in ("renewcommand", "newcommand", "providecommand") \
                and node.arg(0) is not None and node.args \
                and node.args[-1][1] is not None:
            defined = self.plain_raw(node.arg(0)).strip().lstrip("\\")
            if defined not in _LABEL_DEFINITION_NAMES:
                return False
            takes_arguments = any(kind == "[" and group is not None
                                  for kind, group in node.args[1:-1])
            self.label_definitions[defined] = (
                None if takes_arguments else self.plain_raw(node.args[-1][1]))
            return True
        if name in ("def", "gdef", "edef", "xdef", "let"):
            match = re.match(
                r"\\[gex]?def\s*\\([A-Za-z]+)\s*\{(.*)\}\s*\Z",
                self.source(node), re.S)
            if match is not None \
                    and match.group(1) in _LABEL_DEFINITION_NAMES:
                self.label_definitions[match.group(1)] = (
                    match.group(2) if name in ("def", "gdef") else None)
                return True
            let = re.match(r"\\let\s*\\([A-Za-z]+)", self.source(node))
            if let is not None and let.group(1) in _LABEL_DEFINITION_NAMES:
                self.label_definitions[let.group(1)] = None
                return True
        return False

    # -- the page's typesetting ---------------------------------------------

    def size_option(self):
        """The class's size option (``10pt``, ``11pt``, ``12pt``; the last
        given wins), or None for its default."""
        options = [key for key, _value in key_values(self.class_options)]
        return next((o for o in reversed(options)
                     if o in ("10pt", "11pt", "12pt")), None)

    def body_skip_sp(self):
        """The class's \\normalsize \\baselineskip, scaled points (None when
        the class is not known)."""
        return self.metrics.body()[1] if self.metrics is not None else None

    def length_sp(self, text):
        """The natural width, in scaled points, of the length or glue
        ``text`` a preamble assigns (``1.5em``, ``6pt plus 2pt``,
        ``.5\\baselineskip``, ``\\z@``): absolute units by TeX's own
        reading, ems and exes of the class's body font (latex_classes), a
        factor of the body \\baselineskip; None for anything else."""
        natural = _GLUE_RE.split(text.strip(), 1)[0].strip()
        if natural.startswith("="):
            natural = natural[1:].strip()
        if natural in ("\\z@", "\\z@skip", "0", "\\zskip"):
            return 0
        sp = scan_length(natural)
        if sp is not None:
            return sp
        match = re.fullmatch(r"([+-]?)\s*(\d*(?:[.,]\d*)?)\s*"
                             r"(em|ex|\\baselineskip)", natural)
        if match is None:
            return None
        factor = scan_factor(match.group(2) or "1")
        if factor is None:
            return None
        if match.group(3) == "\\baselineskip":
            base = self.body_skip_sp()
        else:
            em_ex = body_em_ex_sp(self.size_option(),
                                  "lmodern" in self.packages)
            base = None if em_ex is None else (
                em_ex[0] if match.group(3) == "em" else em_ex[1])
        if base is None:
            return None
        value = scale_length(factor, base)
        return -value if match.group(1) == "-" else value

    def glue_stretch_sp(self, text):
        """The finite stretch, in scaled points, of the glue ``text`` a
        preamble assigns (``6pt plus 2pt minus 1pt``: 2pt; none written, 0),
        its length read as :meth:`length_sp` reads a natural width; None
        for one it cannot read (an infinite stretch among them)."""
        match = _STRETCH_RE.search(text)
        if match is None:
            return 0
        part = match.group(1).strip()
        if _FILL_RE.search(part):
            return None
        sp = self.length_sp(part)
        return None if sp is None or sp < 0 else sp

    def glue_shrink_sp(self, text):
        """The finite shrink, in scaled points, of the glue ``text`` (``6pt
        plus 2pt minus 1pt``: 1pt; none written, 0), read as
        :meth:`glue_stretch_sp` reads its stretch; None for one it cannot
        read (an infinite shrink among them)."""
        match = _SHRINK_RE.search(text)
        if match is None:
            return 0
        part = match.group(1).strip()
        if _FILL_RE.search(part):
            return None
        sp = self.length_sp(part)
        return None if sp is None or sp < 0 else sp

    def glue_component(self, text, pattern):
        """``(scaled points, order)`` of a glue's stretch or shrink
        (``pattern``: _STRETCH_RE, _SHRINK_RE) as TeX scans it: a length
        (:meth:`length_sp`), or a factor of fil, fill or filll; ``(0, 0)``
        for none written, None for one this cannot read."""
        match = pattern.search(text)
        if match is None:
            return 0, 0
        part = match.group(1).strip()
        infinite = _INFINITE_RE.fullmatch(part)
        if infinite is not None:
            factor = scan_factor(infinite.group(2).replace(",", ".") or "1")
            if factor is None:
                return None
            value = scale_length(factor, SP_PER_PT)
            if infinite.group(1) == "-":
                value = -value
            return value, _INFINITE_ORDERS[infinite.group(3)]
        if _FILL_RE.search(part):
            return None
        sp = self.length_sp(part)
        return None if sp is None else (sp, 0)

    def set_typesetting_length(self, name, text, node):
        """Assign the length ``name`` (one of :data:`_TYPESETTING_LENGTHS`)
        the preamble's ``text``; one Monolith cannot measure is reported.
        \\parskip's stretch is read with it (:meth:`glue_stretch_sp`; one
        it cannot read reported, the class's kept)."""
        sp = self.length_sp(text)
        if sp is None:
            self.diag("latex.page.length_not_read", node, length=name,
                      value=text)
            return
        setattr(self, name + "_sp", sp)
        if name == "parskip":
            stretch = self.glue_stretch_sp(text)
            if stretch is None:
                self.diag("latex.page.stretch_part_not_read", node,
                          length=name, value=text)
                self.parskip_stretch_sp = None
            else:
                self.parskip_stretch_sp = stretch
            shrink = self.glue_shrink_sp(text)
            if shrink is None:
                self.diag("latex.page.stretch_part_not_read", node,
                          length=name, value=text)
                self.parskip_shrink_sp = None
            else:
                self.parskip_shrink_sp = shrink

    def assigned_integer(self, node, nodes, index):
        """The integer a TeX count assignment ``node`` (at ``index`` of
        ``nodes``: ``\\clubpenalty=10000``, ``\\widowpenalty 10000``,
        ``\\clubpenalty\\@M``) assigns, as TeX scans it: an optional
        ``=``, a signed decimal number or one of LaTeX's constants
        (latex.ltx's \\chardef'd and \\mathchardef'd counts); None for
        anything else."""
        text = []
        constant = None
        for follower in nodes[index + 1:]:
            if follower.kind == TEXT:
                text.append(follower.value)
            elif follower.kind == SPACE:
                text.append(" ")
            elif (follower.kind == COMMAND and not "".join(text).strip("= ")
                    and follower.name in _COUNT_CONSTANTS):
                constant = _COUNT_CONSTANTS[follower.name]
                break
            else:
                break
        written = "".join(text).strip()
        if written.startswith("="):
            written = written[1:].strip()
        if constant is not None:
            return constant if not written else None
        match = re.match(r"([+-]?)\s*(\d+)", written)
        if match is None:
            return None
        value = int(match.group(2))
        return -value if match.group(1) == "-" else value

    def package_typesetting(self, node, names):
        """What a loaded package sets the page by: setspace's spacing
        options, parskip's paragraph skip (half the body \\baselineskip plus
        2pt, its ``skip`` and ``indent`` options) and zero indent,
        indentfirst's indent after headings, and the colour packages'
        colours (their options with the class's)."""
        options = self.plain_raw(node.arg(0)) if node.arg(0) is not None \
            else ""
        keys = dict(key_values(options))
        if "setspace" in names:
            for key in keys:
                if key in ("onehalfspacing", "doublespacing"):
                    self.baselinestretch = setspace_stretch(
                        key, self.size_option())
                elif key == "singlespacing":
                    self.baselinestretch = None
        if "parskip" in names:
            skip = keys.get("skip")
            if skip:
                self.set_typesetting_length("parskip", skip, node)
            elif self.body_skip_sp() is not None:
                # parskip.sty: \\parskip=.5\\baselineskip plus 2pt.
                self.parskip_sp = scale_length(scan_factor(".5"),
                                               self.body_skip_sp())
                self.parskip_stretch_sp = _PARSKIP_PACKAGE_STRETCH_SP
            # Its indent option: absent, no indent; given alone, the
            # indent in force kept; given a length, that length.
            if "indent" not in keys:
                self.parindent_sp = 0
            elif keys["indent"] is not None:
                self.set_typesetting_length("parindent", keys["indent"],
                                            node)
        if "indentfirst" in names:
            self.indent_first = True
        for name in ("xcolor", "color"):
            if name in names and (self.colors is None or name == "xcolor"):
                class_keys = [key for key, _v in
                              key_values(self.class_options)]
                self.colors = ColorSpace(xcolor=name == "xcolor",
                                         options=set(keys) | set(class_keys))

    def preamble_typesetting(self, node, nodes, index):
        """Read the typesetting value the preamble command ``node`` (at
        ``index`` of ``nodes``) sets -- \\linespread, setspace's switches,
        \\baselinestretch and \\familydefault redefined, the paragraph indent
        and skip, \\footskip and the margin-note lengths, \\pagestyle, a
        colour defined; whether it was one."""
        name = node.name
        if name == "linespread" and node.arg(0) is not None:
            self.baselinestretch = self.plain_raw(node.arg(0))
        elif name == "setstretch" and node.arg(0) is not None:
            self.baselinestretch = self.plain_raw(node.arg(0))
        elif name in ("onehalfspacing", "doublespacing"):
            self.baselinestretch = setspace_stretch(name, self.size_option())
        elif name == "singlespacing":
            self.baselinestretch = None
        elif name == "urlstyle" and node.arg(0) is not None:
            self.url_style = self.url_style_named(node, self.url_style)
        elif name == "renewcommand" and node.args \
                and node.args[0][1] is not None:
            target = self.plain_raw(node.args[0][1])
            body = self.plain_raw(node.args[-1][1]) \
                if node.args[-1][1] is not None else ""
            if target == "\\baselinestretch":
                self.baselinestretch = body
            elif target == "\\familydefault":
                family = {"\\sfdefault": SANS, "\\ttdefault": MONO,
                          "\\rmdefault": ROMAN}.get(body)
                if family is None:
                    family = _NFSS_FAMILIES.get(body)
                if family is None:
                    self.diag("latex.text.declaration_dropped", node,
                              severity="info", command="familydefault")
                else:
                    self.family_default = family
            else:
                return False
        elif name in ("setlength", "addtolength") and node.arg(1) is not None:
            target = self.plain_raw(node.arg(0)).lstrip("\\")
            if target not in _TYPESETTING_LENGTHS:
                return False
            if name == "addtolength":
                self.diag("latex.page.length_not_read", node, length=target,
                          value=self.plain_raw(node.arg(1)))
            else:
                self.set_typesetting_length(target,
                                            self.plain_raw(node.arg(1)), node)
        elif name in _TYPESETTING_LENGTHS and not node.args:
            # A TeX assignment: \\parindent=0pt, \\parskip 6pt plus 2pt.
            text = []
            for follower in nodes[index + 1:]:
                if follower.kind == TEXT:
                    text.append(follower.value)
                elif follower.kind == SPACE:
                    text.append(" ")
                else:
                    break
            self.set_typesetting_length(name, "".join(text).strip(), node)
        elif name in _PAGE_PENALTIES and not node.args:
            # A TeX count assignment: \\clubpenalty=10000.
            value = self.assigned_integer(node, nodes, index)
            if value is None:
                self.diag("latex.page.penalty_not_read", node, penalty=name)
            else:
                self.page_penalties[name] = value
        elif name in ("raggedbottom", "flushbottom") and not node.args:
            self.bottom = "ragged" if name == "raggedbottom" else "flush"
        elif name == "pagestyle" and node.arg(0) is not None:
            style = self.plain_raw(node.arg(0))
            if style not in _PAGE_STYLES:
                self.diag("latex.page.style_not_kept", node, style=style)
            elif _PAGE_STYLES[style] != style:
                self.diag("latex.page.running_head_not_kept", node,
                          style=style)
            self.page_style = _PAGE_STYLES.get(style, "plain")
        elif name in ("definecolor", "colorlet"):
            self.define_color(node)
        else:
            return False
        return True

    def plain(self, group):
        """The text of ``group`` with its styles dropped -- a value (metadata,
        a list marker, a citation affix), not placed content: the nodes and
        node diagnostics mapping it would make are discarded, and anything
        it could not hold as text is reported once, at the group."""
        mark = len(self.diagnostics)
        reported = set(self.font_reported)
        nodes = self.inline(group.children, self.new_style())
        del self.diagnostics[mark:]
        self.font_reported = reported
        if any(node.kind != "span" for node in nodes):
            self.diag("latex.value.text_only", group,
                      kept=",".join(sorted({node.kind for node in nodes
                                            if node.kind != "span"})))
        # A space of a set width is a space in a value's text: its words stay
        # apart.
        return "".join(node.attr("text") if node.kind == "span" else " "
                       for node in nodes
                       if node.kind in ("span", "space")).strip()

    def collect(self, nodes):
        """First pass: every label's node id, the outermost sectioning depth
        the document uses, and the ``\\footnotetext`` each ``\\footnotemark``
        pairs with (:meth:`pair_footnote_parts`)."""
        stack = list(nodes)
        while stack:
            node = stack.pop()
            if node.kind == COMMAND and node.name == "label" \
                    and node.arg(0) is not None:
                name = self.plain_raw(node.arg(0))
                if name in self.labels:
                    self.diag("latex.label.duplicate", node, name=name)
                else:
                    self.labels[name] = self.new_id("lbl")
            if node.kind == COMMAND and node.name == "bibliographystyle" \
                    and node.arg(0) is not None:
                self.bib_style = self.plain_raw(node.arg(0))
            if node.kind == COMMAND and node.name in _SECTION_DEPTH:
                depth = _SECTION_DEPTH[node.name]
                if self.top_depth is None or depth < self.top_depth:
                    self.top_depth = depth
            stack.extend(reversed(node.children))
            for _kind, argument in node.args:
                if argument is not None:
                    stack.append(argument)
        self.pair_footnote_parts(_in_document_order(
            nodes, ("footnotemark", "footnotetext")))

    def pair_footnote_parts(self, parts):
        """Pair each ``\\footnotemark`` of ``parts`` (the marks and texts, in
        document order) with the first ``\\footnotetext`` after it that sets
        its note with the number the mark prints (latex_numbering): LaTeX
        prints the mark where it stands and the note where the text is
        given, and the two are one footnote -- its mark where the mark
        stands, its note the text's (``self.footnote_pairs``: mark node id
        -> text node; ``self.paired_texts``: the texts' node ids)."""
        self.footnote_pairs = {}
        self.paired_texts = set()
        for at, mark in enumerate(parts):
            if mark.name != "footnotemark":
                continue
            number = self.numbering.footnote_mark_number(mark)
            if number is None:
                continue
            for text in parts[at + 1:]:
                if (text.name == "footnotetext"
                        and id(text) not in self.paired_texts
                        and text.args and text.args[-1][1] is not None
                        and self.numbering.footnote_text_number(text)
                        == number):
                    self.footnote_pairs[id(mark)] = text
                    self.paired_texts.add(id(text))
                    break

    def plain_raw(self, group):
        """The exact source text inside an argument, trimmed (a key, a name,
        an option list): a braced argument without its braces, a bracketed
        one without its brackets."""
        return argument_text(self.document, group)

    # -- blocks ---------------------------------------------------------------

    def _margin_note(self, node):
        """A ``\\marginpar[left]{right}``: a ``margin_note`` holding its
        right text and, when the source gives one, its left text -- each a
        TeX group, converted as a note's blocks -- set on the side the
        switch standing where LaTeX places it gives (``marginpar_side``,
        set by ``blocks``). One met in vertical mode with no line before it
        in its list is set at the start of the paragraph after it:
        approximated, and reported."""
        # Read before the texts are converted, and set back after: their own
        # blocks set both, and the paragraph's other notes are placed by
        # the side its end gives.
        reverse = self.marginpar_side
        approximated = self.marginpar_no_line_before
        with self.stream(indenting=False), self.off_page():
            texts = [IRNode(node_id=self.new_id("mt"), kind="margin_text",
                            location=self.location(node.arg(1)),
                            attrs={"side": "right"},
                            children=tuple(self.blocks(
                                node.arg(1).children)))]
            if node.arg(0) is not None:
                texts.append(IRNode(
                    node_id=self.new_id("mt"), kind="margin_text",
                    location=self.location(node.arg(0)),
                    attrs={"side": "left"},
                    children=tuple(self.blocks(node.arg(0).children))))
        self.marginpar_side = reverse
        self.marginpar_no_line_before = approximated
        node_id = self.new_id("mn")
        if approximated:
            self.diag("latex.marginpar.no_line_before", node,
                      severity="info", node_id=node_id)
        return IRNode(node_id=node_id, kind="margin_note",
                      location=self.location(node),
                      attrs={"reverse": True} if reverse else {},
                      disposition="approximated" if approximated
                      else "exact",
                      children=tuple(texts))

    def blocks(self, nodes, style=None, group=True):
        """Block IR nodes for a node list, made into paragraphs as TeX makes
        them: a paragraph ends at a paragraph break, at any group depth, and
        at a construct that stands between paragraphs (:meth:`_block_kind`).
        ``style`` -- the text style and paragraph alignment in force at the
        list's start; a fresh one when None -- runs on from paragraph to
        paragraph and is changed in place: a declaration lasts to the end of
        its group, not of its paragraph, and a paragraph is aligned as the
        alignment in force where it ends sets it (TeX reads ``\\leftskip`` and
        ``\\rightskip`` when it breaks a paragraph into lines). A group
        holding a paragraph break or such a construct (:meth:`_holds_blocks`)
        is read in the list's own stream, its declarations undone where it
        closes; an ``\\input`` file's content continues the stream where it
        stands, and an ``\\include`` file's, between page breaks. A run-in
        heading (:meth:`run_in`) opens the paragraph after it -- or, when a
        construct that typesets comes first, or the list ends, stands as a
        paragraph of its own. ``group``: the list is a TeX group (an
        argument's, an environment's body), so a margin-note side switched
        inside it is undone at its end; an author macro's expansion is not
        one."""
        if style is None:
            style = self.new_style()
        styles = [style]
        # The margin-note switch where each group still open in the stream
        # opened (_margin_note_modes).
        opened = []
        out = []
        pending = []
        # A run-in heading's nodes, waiting for the paragraph they open, and
        # whether the class indents that paragraph (\@startsection's indent:
        # \subparagraph's is \parindent, \paragraph's none).
        run_in = []
        run_in_indent = [False]
        reverse_at_start = self.marginpar_reverse

        # \nocite citations met before any paragraph, for the next.
        carried = []
        # Whether a paragraph a display or a list interrupted is pending
        # (``self.continues``) where each group still open in the stream
        # opened: what \@doendpe's \everypar and \if@endpe are again where
        # it closes -- a paragraph begun inside a group resets them for that
        # group alone (\everypar{} and \@endpefalse are local).
        endpe = []

        def paragraph(children, indent):
            attrs = {"align": styles[-1].align}
            if indent and self.list_parindent_sp is not None:
                # A list's \\listparindent (quotation's), its indent box.
                attrs["indent_pt"] = to_bp(self.list_parindent_sp)
            elif indent:
                attrs["indent"] = True
            if carried:
                children = list(carried) + list(children)
                carried.clear()
            out.extend(self.paragraph_vertical(
                self.paragraph_skip(children, styles[-1])))
            out.append(IRNode(node_id=self.new_id("p"), kind="paragraph",
                              attrs=attrs, children=tuple(children)))
            # A paragraph made ends what a heading or an interrupted
            # paragraph left pending.
            self.after_heading = False
            self.continues = False

        def set_run_in():
            # No paragraph followed: LaTeX sets the run-in heading as a
            # paragraph of its own (\if@noskipsec \leavevmode), whose \par
            # removes the space after it.
            if run_in:
                paragraph(_merge(self.drop_final_glue(list(run_in)),
                                 self.alone), run_in_indent[0])
                run_in.clear()

        def flush():
            leading, sides, end_side = _margin_note_modes(
                pending, self.marginpar_reverse, opened)
            has_line_before = bool(out) and out[-1].kind == "paragraph"
            vertical = []
            for note, side in zip(leading, sides):
                # A margin note before the paragraph's text is met in
                # vertical mode: LaTeX places it at once, by the switch
                # standing at it, beside the line before it -- the last line
                # of the paragraph before.
                self.marginpar_side = side
                self.marginpar_no_line_before = not has_line_before
                vertical.extend(self.inline([note], self.new_style()))
            self.marginpar_no_line_before = False
            rest = [node for node in pending
                    if not any(node is note for note in leading)]
            # Every other margin note is placed when its paragraph ends, by
            # the switch standing there (LaTeX's \\@addmarginpar in the
            # output routine the paragraph's float penalty calls).
            self.marginpar_side = end_side
            converted = []
            mark = self.checkpoint()
            # How TeX begins the paragraph: the alignment in force where its
            # first material is set (\\centering, \\raggedright and
            # \\raggedleft set \\parindent to zero), and a \\noindent or an
            # \\indent before that material.
            start_align = None
            noindent = explicit_indent = False
            # Whether the paragraph continues one a display or a list
            # interrupted, as its first material finds it.
            start_continues = self.continues
            # What began TeX's paragraph before its first material, if
            # anything did: "noindent" (\\noindent: nothing in its line),
            # "box" (an indent box, or an empty box of the source's).
            began = None
            for item in rest:
                if isinstance(item, _Scope):
                    if item.opens:
                        styles.append(styles[-1].copy())
                        endpe.append(self.continues)
                    else:
                        styles.pop()
                        if endpe:
                            self.continues = endpe.pop()
                    continue
                vertical_mode = (start_align is None and began is None
                                 and self.vertical_active()
                                 and not self.vertical.horizontal)
                if start_align is None and item.kind == COMMAND \
                        and item.name in ("noindent", "indent") \
                        and _bare(item):
                    if item.name == "noindent":
                        noindent = True
                    else:
                        explicit_indent = True
                    if began is None:
                        began = "noindent" if noindent else "box"
                    continue
                if vertical_mode and item.kind == COMMAND \
                        and item.macro is None:
                    if item.name in _VERTICAL_COMMANDS:
                        # In vertical mode: the vertical list's.
                        self.vertical_command(item)
                        continue
                    if item.name == "label":
                        # Its \\write in the vertical list (and, after a
                        # heading, \\protected@write's \\nobreak).
                        self.vertical.label()
                    elif (item.name in _BEGINS_PARAGRAPH and _bare(item)) \
                            or item.name in _BOX_COMMANDS:
                        began = "box"
                align_before = styles[-1].align
                before = len(converted)
                self.inline_node(item, styles[-1], converted)
                # A space met in vertical mode is no material: TeX ignores
                # it there, so a \\noindent after it still opens the
                # paragraph.
                if start_align is None and item.kind != SPACE and any(
                        not _sets_nothing(n) for n in converted[before:]):
                    start_align = align_before
                    # The paragraph begins: \@doendpe's \everypar takes
                    # its indent away and ends it, in the group the
                    # paragraph begins in.
                    start_continues = self.continues
                    self.continues = False
            converted = self.drop_final_glue(
                self.discard_after_breaks(converted))
            converted = self.centercr_ending(converted)
            inline = _merge(converted, self.alone)
            self.marginpar_reverse = end_side
            pending.clear()
            if not vertical and not run_in:
                # The vertical material the paragraph's commands set before
                # it began stands whatever the paragraph is kept as.
                held = (self.vertical.snapshot() if self.vertical is not None
                        else None)
                whole = self.kept_paragraph(inline, mark, styles[-1])
                if whole is not None:
                    if held is not None:
                        self.vertical.restore(held)
                    out.extend(self.paragraph_vertical())
                    out.append(whole)
                    self.after_heading = False
                    self.continues = False
                    return
            if vertical:
                if has_line_before:
                    last = out[-1]
                    out[-1] = IRNode(
                        node_id=last.node_id, kind="paragraph",
                        location=last.location, attrs=dict(last.attrs),
                        disposition=last.disposition,
                        children=tuple(last.children) + tuple(vertical))
                else:
                    inline = vertical + inline
            if inline and began is None and any(
                    _sets_nothing(n) and n.kind in ("citation", "label")
                    for n in inline) and all(
                    (n.kind in ("citation", "label") and _sets_nothing(n))
                    or _blank_span(n)
                    for n in inline):
                # Only \nocite and \label: LaTeX writes their keys and sets
                # nothing -- no paragraph; they join the paragraph or the
                # heading before (after its last line, setting nothing
                # there), or the next when none comes before.
                marks = tuple(n for n in inline
                              if n.kind in ("citation", "label"))
                last_at = next((k for k in range(len(out) - 1, -1, -1)
                                if out[k].kind != "vertical"), None)
                if last_at is not None and out[last_at].kind in (
                        "paragraph", "heading"):
                    last = out[last_at]
                    out[last_at] = IRNode(
                        node_id=last.node_id, kind=last.kind,
                        location=last.location, attrs=dict(last.attrs),
                        disposition=last.disposition,
                        children=tuple(last.children) + marks)
                else:
                    carried.extend(marks)
                return
            if any(not _blank_span(n) for n in inline):
                children = _trim(inline)
                if run_in:
                    children = run_in + children
                    run_in.clear()
                    indent = run_in_indent[0]
                else:
                    indent = (self.indenting and not noindent
                              and start_align == _BODY_ALIGN
                              and (self.indent_first
                                   or not self.after_heading)
                              and (explicit_indent or not start_continues))
                paragraph(children, indent)
            elif began is not None and self.vertical_active() \
                    and not self.vertical.horizontal:
                # TeX began a paragraph that holds no text: its \\parskip
                # stands; its line, an empty box's (none after \\noindent,
                # nor after a heading, whose \\everypar takes the indent
                # box away), is set where it ends (vertical_line_ends).
                self.vertical.paragraph_starts()
                self.vertical_line = (
                    "empty" if began == "noindent" or (
                        self.after_heading and not self.indent_first
                        and not any(isinstance(item, Node)
                                    and item.kind == COMMAND
                                    and item.name in _BOX_COMMANDS
                                    for item in rest))
                    else "box")

        work = list(reversed(nodes))
        while work:
            node = work.pop()
            if isinstance(node, _Scope):
                pending.append(node)
                continue
            if node is _INCLUDE_END:
                flush()
                set_run_in()
                self.vertical_line_ends()
                self.page_break_vertical("clearpage")
                out.append(self.page_break(None))
                continue
            if node.kind == GROUP and self._holds_blocks(node):
                pending.append(_Scope(True))
                work.append(_Scope(False))
                work.extend(reversed(node.children))
                continue
            if node.kind == ENVIRONMENT and node.name in _STYLE_ENVIRONMENTS:
                # A size or font switch's environment: a group in the
                # list's stream, its switch first.
                pending.append(_Scope(True))
                pending.append(_switch_node(node))
                work.append(_Scope(False))
                work.extend(reversed(node.children))
                continue
            if node.kind == INCLUDED and node.value != "include":
                work.extend(reversed(node.children))
                continue
            if node.kind == EXPANDED:
                made = self.expansion_kind(node, styles[-1])
                if made == "inline":
                    pending.append(node)  # inline: joins the paragraph
                    continue
                flush()
                set_run_in()
                if made == "blocks":
                    out.extend(self.blocks(node.children, styles[-1],
                                           group=False))
                else:
                    out.append(self.raw_block(
                        node, "latex.macro.kept_as_block",
                        align=styles[-1].align, command=node.name))
                continue
            kind = self._block_kind(node)
            if (kind == "page_break" and node.name == "pagebreak"
                    and pending and self.paragraph_begun(pending,
                                                         styles[-1])):
                # \pagebreak in a paragraph: \vadjust{\penalty-10000}
                # below the line holding it, the paragraph going on
                # (latex.ltx \@no@pgbk) -- inline content.
                kind = None
            if kind is None:
                pending.append(node)
                continue
            flush()
            if kind != "display":
                self.vertical_line_ends()
            if kind == "par":
                # A paragraph break: the paragraph a display or a list
                # interrupted is over; what follows begins a new one.
                self.continues = False
                if self.vertical_active():
                    self.vertical.par()
                    self.vertical_line = None
            if kind == "run_in":
                set_run_in()
                if self.vertical_active():
                    self.vertical.section(node.name)
                    self.vertical.run_in()
                    self.vertical_line = None
                run_in.extend(self.run_in(node))
                run_in_indent[0] = node.name == "subparagraph"
                continue
            if kind in _TYPESETTING_BLOCKS:
                set_run_in()
            if kind == "include":
                self.page_break_vertical("clearpage")
                out.append(self.page_break(None))
                work.append(_INCLUDE_END)
                work.extend(reversed(node.children))
                continue
            out.extend(self.block(node, kind, styles[-1]))
        flush()
        set_run_in()
        self.vertical_line_ends()
        if carried:
            # No paragraph before or after: they stand in one of their own.
            out.append(IRNode(node_id=self.new_id("p"), kind="paragraph",
                              attrs={"align": styles[-1].align},
                              children=tuple(carried)))
            carried.clear()
        if group:
            self.marginpar_reverse = reverse_at_start
        return out

    def paragraph_begun(self, nodes, style):
        """Whether the nodes ``nodes`` of a paragraph, not yet converted, in
        ``style`` hold what begins TeX's paragraph -- horizontal mode where
        they end: a \\noindent or an \\indent, or a node whose conversion
        sets something (a space sets nothing in vertical mode) -- read by a
        conversion undone at once (:meth:`checkpoint`)."""
        mark = self.checkpoint()
        local = style.copy()
        converted = []
        try:
            for item in nodes:
                if isinstance(item, _Scope):
                    continue
                if item.kind == COMMAND and item.name in ("noindent",
                                                          "indent") \
                        and _bare(item):
                    return True
                if item.kind == SPACE:
                    continue
                before = len(converted)
                self.inline_node(item, local, converted)
                if any(not _sets_nothing(n) for n in converted[before:]):
                    return True
            return False
        finally:
            self.restore(mark)

    def kept_paragraph(self, inline, mark, style):
        """The paragraph whose inline content ``inline`` holds only
        constructs kept as written and spaces, as one block of its source --
        from its first such construct to its last, in one source file --
        compiled as LaTeX sets that paragraph; None for any other paragraph.
        ``mark``: the converter's state before the paragraph's content was
        converted, restored when it is kept whole (its constructs are not
        kept one by one); ``style``: the style in force where it ends."""
        kept = [node for node in inline if node.kind == "raw_inline"]
        if not kept or not all(
                node.kind == "raw_inline" or _blank_span(node)
                for node in inline):
            return None
        first = self.raw_sources.get(kept[0].node_id)
        last = self.raw_sources.get(kept[-1].node_id)
        if first is None or last is None:
            return None
        first_node, first_style = first
        last_node = last[0]
        if first_node.part != last_node.part \
                or first_node.part in self.document.origins \
                or last_node.end < first_node.start:
            return None
        self.restore(mark)
        whole = Node(COMMAND, first_node.part, first_node.start,
                     last_node.end, first_node.line, first_node.column,
                     name=first_node.name)
        return self.raw_block(whole, "latex.paragraph.kept_as_block",
                              align=style.align,
                              style=first_style if first_style is not None
                              else style, begins=first_node)

    def _holds_blocks(self, group):
        """Whether the group ``group`` holds, among its own nodes -- and those
        of the groups and ``\\input`` files it holds, which TeX reads in one
        stream with them -- a paragraph break or a construct standing between
        paragraphs (:meth:`_block_kind`): such a group is read in its list's
        stream (:meth:`blocks`)."""
        stack = list(group.children)
        while stack:
            node = stack.pop()
            if node.kind == GROUP or (node.kind == INCLUDED
                                      and node.value != "include") \
                    or (node.kind == ENVIRONMENT
                        and node.name in _STYLE_ENVIRONMENTS):
                stack.extend(node.children)
            elif self._block_kind(node) is not None:
                return True
        return False

    def _block_kind(self, node):
        """What ``node`` is between paragraphs: None for inline content, else
        the kind of block it makes (:meth:`block`) -- ``"par"`` (it ends a
        paragraph and sets nothing: a paragraph break, ``\\par``,
        ``\\appendix``), ``"include"`` (an ``\\include`` file, between page
        breaks), ``"display"``, ``"code"``, ``"comment"`` (a ``comment``
        environment), ``"heading"``, ``"run_in"`` (a run-in heading),
        ``"page_break"``, ``"matter"`` (book's ``\\frontmatter``,
        ``\\mainmatter``, ``\\backmatter``), ``"maketitle"``, ``"generated"``
        (content LaTeX makes when compiling), ``"bibliography"`` (a database
        to read) or ``"environment"``. The one classification :meth:`blocks`
        and :meth:`_holds_blocks` read."""
        kind = node.kind
        if kind == PAR:
            return "par"
        if kind == INCLUDED:
            return "include" if node.value == "include" else None
        if kind == MATH and node.display:
            return "display"
        if kind == VERBATIM and node.name in _CODE_ENVIRONMENTS:
            return "code"
        if kind == VERBATIM and node.name == "comment":
            return "comment"
        if kind == ENVIRONMENT and node.name in _STYLE_ENVIRONMENTS:
            return None
        if kind == ENVIRONMENT:
            return "environment"
        if kind != COMMAND or node.macro is not None:
            return None
        name = node.name
        if name in _SECTION_DEPTH:
            return "run_in" if name in _RUN_IN_SECTIONS else "heading"
        if name in _PAGE_BREAKS and not (name == "pagebreak"
                                         and self.page_level(node) < 4):
            return "page_break"
        if name in _PARAGRAPH_VERTICAL and _bare(node):
            return "vertical"
        if name in _MATTER and self.document_class == "book":
            return "matter"
        if name == "maketitle":
            return "maketitle"
        if name in _GENERATED:
            return "generated"
        if name == "bibliography" and node.arg(0) is not None:
            return "bibliography"
        if name == "addbibresource" and node.args \
                and node.args[-1][1] is not None:
            return "bibliography"
        if name == "printbibliography":
            return "bibliography"
        if name in ("par", "appendix"):
            return "par"
        if name in _KEPT_BLOCK_COMMANDS:
            return "kept"
        return None

    def expansion_kind(self, node, style):
        """What an author macro's use standing between blocks makes:
        ``"inline"`` -- its expansion is inline content, which joins the
        paragraph around it; ``"blocks"`` -- blocks it converts to wholly; or
        ``"kept"`` -- blocks that would keep something as written, so the use
        itself is kept, as a LaTeX block (a use converts wholly or not at
        all). Decided by converting it in a copy of ``style``, the
        conversion then undone."""
        checkpoint = self.checkpoint()
        blocks = self.blocks(node.children, style.copy(), group=False)
        typeset = [block for block in blocks if block.kind != "vertical"]
        if len(typeset) == 1 and typeset[0].kind == "paragraph":
            made = "inline"
        elif self.converted_cleanly(checkpoint, blocks):
            made = "blocks"
        else:
            made = "kept"
        self.restore(checkpoint)
        return made

    def checkpoint(self):
        """The converter's state, to undo a conversion that is not kept."""
        return (len(self.diagnostics), self._ids, set(self.placed),
                dict(self.references), len(self.records), self.list_depth,
                self.title, self.author, self.date, self.title_nodes,
                self.author_nodes, self.date_nodes, self.marginpar_reverse,
                set(self.discardable), set(self.glue), set(self.alone),
                self.blank_page_reported, set(self.font_reported),
                self.indenting, self.after_heading, self.continues,
                self.ignoring_spaces, dict(self.enum_values),
                dict(self.enum_last), len(self.databases), self.kept_list,
                self.list_place,
                self.vertical.snapshot() if self.vertical is not None
                else None, self.vertical_held, self.vertical_line)

    def restore(self, checkpoint):
        (diagnostics, self._ids, self.placed, self.references, records,
         self.list_depth, self.title, self.author, self.date,
         self.title_nodes, self.author_nodes, self.date_nodes,
         self.marginpar_reverse, self.discardable, self.glue, self.alone,
         self.blank_page_reported, self.font_reported, self.indenting,
         self.after_heading, self.continues,
         self.ignoring_spaces, self.enum_values, self.enum_last, databases,
         self.kept_list, self.list_place, vertical, self.vertical_held,
         self.vertical_line) = checkpoint
        del self.diagnostics[diagnostics:]
        del self.records[records:]
        del self.databases[databases:]
        if vertical is not None:
            self.vertical.restore(vertical)

    @contextlib.contextmanager
    def stream(self, indenting):
        """Convert, inside the ``with``, a stream of paragraphs of its own --
        a list item's, a note's, a cell's, a quotation's -- that indents its
        paragraphs or not (``indenting``), begins after no heading and
        continues no paragraph; the enclosing stream's state is restored
        after it."""
        saved = (self.indenting, self.after_heading, self.continues)
        self.indenting, self.after_heading, self.continues = (
            indenting, False, False)
        try:
            yield
        finally:
            self.indenting, self.after_heading, self.continues = saved

    @contextlib.contextmanager
    def off_page(self):
        """Convert, inside the ``with``, a text of its own -- a note's, a
        table cell's, a caption's -- which stands in no vertical list of the
        page's: no vertical material is stated in it, and the page's machine
        (``self.vertical``) is left as it stands."""
        self.vertical_held += 1
        try:
            yield
        finally:
            self.vertical_held -= 1

    # -- the vertical list (latex_vertical) ----------------------------------

    def vertical_machine(self):
        """The LatexVertical the body is converted with: the class's values
        (latex_vertical.class_params) with what the preamble sets in their
        stead -- its \\parskip, \\parindent and \\baselinestretch, its
        class's titlepage option -- for a class whose values are known
        (None otherwise).  A package that sets the vertical space its own
        way is reported."""
        metrics = self.metrics
        if metrics is None:
            return None
        em_ex = body_em_ex_sp(self.size_option(), "lmodern" in self.packages)
        if em_ex is None:
            return None
        parskip = None
        if self.parskip_sp is not None:
            natural, stretch, shrink = metrics.glue("parskip")
            if self.parskip_stretch_sp is not None:
                stretch = self.parskip_stretch_sp
            if self.parskip_shrink_sp is not None:
                shrink = self.parskip_shrink_sp
            parskip = vertical_glue(self.parskip_sp, stretch, shrink)
        baselineskip = metrics.body()[1]
        stretch_factor = self.baselinestretch
        if stretch_factor is not None:
            stretched = stretched_sp(baselineskip, stretch_factor)
            if stretched is not None:
                baselineskip = stretched
        options = [key for key, _value in key_values(self.class_options)]
        title_page = _last_option(options, ("titlepage", "notitlepage"),
                                  None)
        machine = LatexVertical(class_params(
            metrics, em_ex[0], em_ex[1], parskip=parskip,
            parindent=self.parindent_sp, baselineskip=baselineskip,
            title_page=None if title_page is None
            else title_page == "titlepage",
            parskip_package="parskip" in self.packages))
        own = sorted(self.packages & _VERTICAL_PACKAGES)
        if self.enumitem_global:
            own.append("enumitem")
        if own:
            self.diag("latex.vertical.package_spacing", severity="info",
                      packages=", ".join(own))
        return machine

    def vertical_active(self):
        """Whether vertical material is stated where the conversion stands:
        a machine, and the page's own text (:meth:`off_page`)."""
        return self.vertical is not None and not self.vertical_held

    def vertical_node(self, material):
        """The IR ``vertical`` node of ``material`` (a VerticalMaterial), or
        None for none -- no items and no penalty of the paragraph after."""
        if material is None or not (
                material.items or material.club_penalty is not None
                or material.interline_penalty is not None
                or material.strut is not None
                or material.baselineskip is not None):
            return None
        attrs = {"items": list(material.items)}
        if material.club_penalty is not None:
            attrs["club_penalty"] = material.club_penalty
        if material.interline_penalty is not None:
            attrs["interline_penalty"] = material.interline_penalty
        if material.strut is not None:
            attrs["strut"] = list(material.strut)
        if material.baselineskip is not None:
            attrs["baselineskip"] = material.baselineskip
        return IRNode(node_id=self.new_id("v"), kind="vertical", attrs=attrs)

    def vertical_taken(self, skip=None, strut=None):
        """The material the vertical list holds since the box before, taken
        (LatexVertical.take: ``strut`` the paragraph's lines', ``skip`` the
        \\baselineskip they are set at where it is not their text's own:
        :meth:`paragraph_skip`) as IR nodes: ``[vertical]``, or none."""
        node = self.vertical_node(self.vertical.take(strut, skip))
        return [node] if node is not None else []

    def paragraph_vertical(self, skip=None, strut=None):
        """TeX begins a paragraph (LatexVertical.paragraph_starts): the
        material before its first line, as IR nodes to stand before it
        (none where no vertical material is stated); ``skip`` and
        ``strut`` as :meth:`vertical_taken` takes them."""
        if not self.vertical_active():
            return []
        self.vertical.paragraph_starts()
        self.vertical_line = "text"
        return self.vertical_taken(skip, strut)

    def paragraph_skip(self, inline, style):
        """The \\baselineskip a paragraph of the inline nodes ``inline`` is
        set at, when it is not its text's own: ``style``'s
        (:meth:`style_baselineskip`, the style in force at its \\par) when
        any of its spans or formulas is set at another size than that
        style's (a size switch whose group ends before the paragraph does,
        or that changes in it), or when that \\baselineskip is not the
        class's for the style's size (\\fontsize's second argument); None
        when every one is set at it and it is the class's -- each line's
        text's leading is then the same."""
        size = self.size_pt(style, None) if self.metrics is not None \
            else None
        nodes = list(inline)
        while nodes:
            node = nodes.pop()
            if node.kind in ("span", "equation"):
                if node.attr("size_pt") != size:
                    return self.style_baselineskip(style)
            nodes.extend(node.children)
        skip = self.style_baselineskip(style) if self.metrics is not None \
            else None
        if skip is not None and skip != self.class_baselineskip(style):
            return skip
        return None

    def class_baselineskip(self, style):
        """The \\baselineskip the class's own size switch at ``style``'s
        size sets (under \\linespread's or setspace's stretch) -- the
        leading Monolith sets a line of that size at -- in scaled points;
        None when no switch of the class sets that size."""
        size = style.size if style.size is not None else style.base
        sized = self.size_sp(size)
        if sized is None:
            return None
        for _name, at, skip in self.metrics.sizes():
            if at == sized[0]:
                if self.baselinestretch is not None:
                    stretched = stretched_sp(skip, self.baselinestretch)
                    if stretched is not None:
                        skip = stretched
                return skip
        return None

    def style_baselineskip(self, style):
        """The \\baselineskip in force in ``style`` (its size's: the size
        switch's \\@setfontsize, or \\fontsize's, under \\linespread's or
        setspace's stretch), in scaled points; None when the class's sizes
        are not known."""
        size = style.size if style.size is not None else style.base
        sized = self.size_sp(size)
        if sized is None:
            return None
        skip = sized[1]
        if self.baselinestretch is not None:
            stretched = stretched_sp(skip, self.baselinestretch)
            if stretched is not None:
                skip = stretched
        return skip

    def tabular_strut(self, size):
        """The ``(height, depth)`` of the rows of a tabular set under the
        size switch ``size``: \\@arstrut, \\arraystretch (1) times the
        \\strutbox \\@setfontsize sets -- .7 and .3 of its \\baselineskip
        (under \\linespread's or setspace's stretch); None when the class's
        sizes are not known (``size_sp``)."""
        sized = self.size_sp(size)
        if sized is None:
            return None
        skip = sized[1]
        if self.baselinestretch is not None:
            stretched = stretched_sp(skip, self.baselinestretch)
            if stretched is not None:
                skip = stretched
        return (scale_length(scan_factor(".7"), skip),
                scale_length(scan_factor(".3"), skip))

    def centercr_ending(self, nodes):
        """``nodes`` (a paragraph's inline nodes) with a \\@centercr break
        that ends them -- nothing after it but what sets nothing --
        holding its material for no text after it: the paragraph's own
        end is the next block's to state."""
        for k in range(len(nodes) - 1, -1, -1):
            node = nodes[k]
            if _blank_span(node) or _sets_nothing(node):
                continue
            ending = (self.centercr_endings.get(node.node_id)
                      if node.kind == "break" else None)
            if ending is None:
                return nodes
            nodes = list(nodes)
            nodes[k] = IRNode(node_id=node.node_id, kind="break",
                              location=node.location,
                              attrs={"kind": "line",
                                     "items": list(ending.items)})
            return nodes
        return nodes

    def vertical_line_ends(self):
        """The paragraph TeX holds open with nothing in its line but an
        empty box (an indent box, \\leavevmode's) ends: that box is its line
        (LatexVertical.empty_line)."""
        if self.vertical_line == "box" and self.vertical_active():
            self.vertical.empty_line()
            self.vertical_line = "text"

    @contextlib.contextmanager
    def vertical_environment(self, style, trivlist=False, item=True,
                             **skips):
        """Convert, inside the ``with``, the body of a list environment --
        ``\\list`` with the environment's own ``skips`` (Glue values by
        name: ``topsep``, ``parsep``, ``itemsep``, ``partopsep``), or a
        ``\\trivlist`` (``trivlist``: center, flushleft, flushright) -- in
        its group, under the list and display skips of the size in force
        (``style``); ``item``: the environment opens with its own
        ``\\item`` (quote, quotation, verse and the trivlists do; a list's
        items are its source's).  \\endlist / \\endtrivlist after."""
        active = self.vertical_active()
        if active:
            vertical = self.vertical
            vertical.set_skips(style.skips)
            vertical.begingroup()
            if trivlist:
                vertical.trivlist()
            else:
                vertical.list(**skips)
            if item:
                vertical.item()
            self.vertical_line = None
        try:
            yield
        finally:
            if active:
                self.vertical_line_ends()
                if trivlist:
                    vertical.end_trivlist()
                else:
                    vertical.end_list()
                vertical.endgroup()
                self.vertical_line = None

    def vertical_tail(self):
        """The material the vertical list holds after the body's last
        paragraph, as IR nodes."""
        if self.vertical is None:
            return []
        node = self.vertical_node(self.vertical.leftover())
        return [node] if node is not None else []

    def skip_glue(self, text, node):
        """The glue ``text`` (a \\vspace's argument: ``12pt``, ``1em plus
        2pt minus 1pt``, ``.5\\baselineskip``, ``\\fill``, ``\\stretch{2}``,
        a skip register the class sets -- ``\\smallskipamount``,
        ``\\parskip`` ...) as a vertical_list Glue, or None for one this
        cannot read (reported)."""
        text = text.strip()
        fill = re.fullmatch(r"\\fill|\\stretch\s*\{\s*([+-]?\d*(?:\.\d*)?)"
                            r"\s*\}", text)
        if fill is not None:
            factor = fill.group(1) if text != "\\fill" else "1"
            value = scan_factor((factor or "1").lstrip("+-"))
            if value is not None:
                stretch = scale_length(value, SP_PER_PT)
                if factor and factor.startswith("-"):
                    stretch = -stretch
                return vertical_glue(0, stretch, 0, stretch_order=FILL)
        register = text.lstrip("\\")
        if text.startswith("\\") and register in (
                "smallskipamount", "medskipamount", "bigskipamount"):
            natural, stretch, shrink = self.metrics.glue(register)
            return vertical_glue(natural, stretch, shrink)
        if text == "\\parskip":
            return self.vertical.local.parskip
        natural = self.length_sp(text)
        stretch = self.glue_component(text, _STRETCH_RE)
        shrink = self.glue_component(text, _SHRINK_RE)
        if natural is None or stretch is None or shrink is None:
            self.diag("latex.vertical.length_not_read", node,
                      command=node.name, value=text)
            return None
        return vertical_glue(natural, stretch[0], shrink[0],
                             stretch_order=stretch[1],
                             shrink_order=shrink[1])

    def page_penalty_value(self, node):
        """The penalty ``\\pagebreak[n]`` (negative) or ``\\nopagebreak[n]``
        sets (LatexVertical.getpen; n 4 when not given); None for an ``n``
        that is not a digit (reported)."""
        level = 4
        if node.args and node.args[0][1] is not None:
            text = self.plain_raw(node.args[0][1]).strip()
            if not re.fullmatch(r"[0-4]", text):
                self.diag("latex.vertical.length_not_read", node,
                          command=node.name, value=text)
                return None
            level = int(text)
        value = self.vertical.getpen(level)
        return -value if node.name == "pagebreak" else value

    def vertical_command(self, node):
        """A vertical command (:data:`_VERTICAL_COMMANDS`) met in vertical
        mode: its material added to the vertical list."""
        name = node.name
        if name == "null":
            self.vertical.null()
            return
        if name in ("pagebreak", "nopagebreak"):
            value = self.page_penalty_value(node)
            if value is not None:
                self.vertical.penalty(value)
            return
        value = self.vertical_command_glue(node)
        if value is not None:
            self.vertical.vspace(value, star=bool(node.star)
                                 if name == "vspace" else False)

    def vertical_command_glue(self, node):
        """The glue of ``\\vspace{...}`` or of a skip command (\\smallskip
        ...), or None (reported)."""
        name = node.name
        if name in _SKIP_AMOUNTS:
            natural, stretch, shrink = self.metrics.glue(_SKIP_AMOUNTS[name])
            return vertical_glue(natural, stretch, shrink)
        argument = node.arg(0)
        if argument is None:
            self.diag("latex.vertical.length_not_read", node, command=name,
                      value="")
            return None
        return self.skip_glue(self.plain_raw(argument), node)

    def vadjust_command(self, node, out):
        """A vertical command met in a paragraph: its material
        ``\\vadjust``ed below the line holding it (an IR ``vadjust``);
        ``\\null`` there sets an empty box, nothing to see.  LaTeX wraps
        the \\vadjust in \\@bsphack ... \\@esphack: when the node before
        it is glue (\\lastskip above zero), the spaces after it are ignored
        -- it leaves one space where its two sides meet -- its
        ``\\nobreak\\hskip\\z@skip`` then the list's last node, so a
        second such command after it ignores none."""
        name = node.name
        if name == "null":
            return
        glue_before = bool(out) and out[-1].node_id in self.glue
        if name in ("pagebreak", "nopagebreak"):
            value = self.page_penalty_value(node)
            material = (None if value is None
                        else self.vertical.penalty_adjust(value))
        else:
            value = self.vertical_command_glue(node)
            material = (None if value is None else self.vertical.vspace_adjust(
                value, star=bool(node.star) if name == "vspace" else False))
        if material is not None:
            out.append(IRNode(node_id=self.new_id("va"), kind="vadjust",
                              location=self.location(node),
                              attrs={"items": list(material.items)}))
        if glue_before:
            self.ignoring_spaces = True

    def converted_cleanly(self, checkpoint, nodes):
        """Whether what was converted since ``checkpoint`` keeps nothing
        as written and loses nothing: no raw node, no warning."""
        if any(diag.severity != "info"
               for diag in self.diagnostics[checkpoint[0]:]):
            return False
        pending = list(nodes)
        while pending:
            node = pending.pop()
            if node.kind in ("raw_inline", "raw_block"):
                return False
            pending.extend(node.children)
        return True

    def block(self, node, kind, style):
        """The block IR nodes ``node`` makes -- of the kind
        :meth:`_block_kind` names -- in ``style``, the style in force where it
        stands."""
        if kind == "par":
            return []
        if kind == "display":
            # The text after a display continues its paragraph.
            made = self.display_blocks(node, style)
            self.continues = True
            return made
        if kind == "code":
            made = self.code_blocks(node, style)
            self.continues = True
            return made
        if kind == "vertical":
            # \\vfill, \\vfil, \\goodbreak, \\filbreak: the paragraph ends,
            # then their material.
            if self.vertical_active():
                if node.name == "vfill":
                    self.vertical.par()
                    self.vertical.vfill()
                elif node.name == "vfil":
                    self.vertical.par()
                    self.vertical.vfil()
                elif node.name == "goodbreak":
                    self.vertical.goodbreak()
                else:
                    self.vertical.filbreak()
                self.vertical_line = None
            else:
                self.diag("latex.formatting.dropped", node, severity="info",
                          command=node.name)
            return []
        if kind == "comment":
            self.diag("latex.comment_environment.dropped", node,
                      severity="info")
            return []
        if kind == "heading":
            blocks = self.heading(node)
            # The classes' \\@afterheading: the paragraph after a heading is
            # not indented.
            self.after_heading = True
            self.continues = False
            return blocks
        if kind == "page_break":
            if node.name == "cleardoublepage":
                self.report_blank_page(node, open_right=False)
            self.page_break_vertical(node.name)
            return [self.page_break(node)]
        if kind == "matter":
            # \frontmatter and \mainmatter \cleardoublepage; \backmatter
            # does where chapters open on the right.
            self.report_blank_page(node,
                                   open_right=node.name == "backmatter")
            self.page_break_vertical("cleardoublepage")
            return [self.page_break(node)]
        if kind == "maketitle":
            return self.maketitle(node)
        if kind == "kept":
            made = self.kept_block_vertical() + [self.raw_block(
                node, "latex.command.kept_as_block", align=style.align,
                style=style, command=node.name)]
            # The preserved source is compiled as a complete block. Its line
            # therefore ends here, before a following vertical command is
            # read; leaving the vertical model in horizontal mode would turn
            # that command into a paragraph adjustment.
            if self.vertical_active():
                self.vertical.par()
                self.vertical_line = None
            return made
        if kind == "generated":
            self.diag("latex.generated.dropped", node, command=node.name)
            return []
        if kind == "bibliography":
            if node.name == "addbibresource":
                self.read_databases(node, [self.plain_raw(node.args[-1][1])])
                return []
            if node.name == "bibliography":
                self.read_databases(node, [
                    n.strip() for n in self.plain_raw(node.arg(0)).split(",")
                    if n.strip()])
            return self.list_placeholder(node, style)
        return self.environment(node, style)

    def page_level(self, node):
        """The level ``\\pagebreak[n]`` / ``\\nopagebreak[n]`` is given (4
        when none is, and for one that is not a digit 0 to 4, which LaTeX's
        \\@getpen reads as no number)."""
        if node.args and node.args[0][1] is not None:
            text = self.plain_raw(node.args[0][1]).strip()
            if re.fullmatch(r"[0-4]", text):
                return int(text)
        return 4

    def page_break_vertical(self, name):
        """The vertical material of a page break the source makes --
        ``\\newpage``, ``\\clearpage`` (``\\cleardoublepage``, the page it may
        add reported), ``\\pagebreak`` -- in the vertical list."""
        if not self.vertical_active():
            return
        if name == "newpage":
            self.vertical.newpage()
        elif name == "pagebreak":
            self.vertical.pagebreak()
        else:
            self.vertical.clearpage()
        self.vertical_line = None

    def kept_block_vertical(self):
        """A construct kept as a block of its own begins a paragraph, as TeX
        sets one that typesets in vertical mode (its box in a line of its
        own): the material before it, as IR nodes."""
        return self.paragraph_vertical()

    def parindent_now(self, style):
        """The \\parindent in force for a paragraph begun now, in scaled
        points: none in a paragraph \\centering, \\raggedright or
        \\raggedleft set (``style``'s alignment) nor in a stream that does
        not indent (a list's \\listparindent); a quotation's \\listparindent
        (1.5em); else the document's."""
        if style.align != _BODY_ALIGN or not self.indenting:
            return 0
        if self.list_parindent_sp is not None:
            return self.list_parindent_sp
        if self.parindent_sp is not None:
            return self.parindent_sp
        return self.metrics.length("parindent")

    def display_line(self, node, style):
        """What TeX's line before a display holds, as
        LatexVertical.display_starts is told: in a paragraph, its text
        (LINE_TEXT), or nothing (LINE_EMPTY: a display just before ended it,
        a \\noindent began it), or an empty box (its width: the \\parindent
        in force); in vertical mode, LaTeX's own ``\\[`` (LINE_BRACKET:
        without amsmath, ``\\[`` and displaymath), the empty paragraph the
        \\everypar after a heading or a list leaves (LINE_EMPTY) -- it takes
        the indent box away -- else the indent box of the paragraph the
        display begins."""
        if self.vertical.horizontal:
            if self.vertical_line == "text":
                return LINE_TEXT
            if self.vertical_line == "box":
                return self.parindent_now(style)
            return LINE_EMPTY
        bracket = node.name == "displaymath" or (
            node.name is None and self.source(node).startswith("\\["))
        if bracket and not self.amsmath:
            return LINE_BRACKET
        if (self.after_heading and not self.indent_first) or self.continues:
            return LINE_EMPTY
        return self.parindent_now(style)

    def display_blocks(self, node, style):
        """A display's blocks (:meth:`display`) with the vertical material
        TeX sets before and after it: a display alignment's (amsmath's
        multi-line displays, eqnarray: LatexVertical.alignment_starts) or
        any other display's (display_starts), in the skips of the size in
        force (``style``)."""
        if not self.vertical_active():
            return [self.display(node, style)]
        name = (node.name or "").rstrip("*")
        self.vertical.set_skips(style.skips)
        line = self.display_line(node, style)
        alignment = None
        if name in _MULTILINE_DISPLAYS:
            alignment = (ALIGN_EQNARRAY if name == "eqnarray"
                         else ALIGN_MULTLINE if name == "multline"
                         else ALIGN_AMS)
            self.vertical.alignment_starts(alignment, line)
        else:
            self.vertical.display_starts(line)
        made = self.vertical_taken()
        made.append(self.display(node, style))
        if alignment is not None:
            self.vertical.alignment_ends(alignment)
        else:
            self.vertical.display_ends()
        self.vertical_line = "empty"
        return made

    def code_blocks(self, node, style):
        """A code environment's block (:meth:`code`) with the vertical
        material LaTeX's verbatim sets around it (\\@verbatim: a trivlist
        and its \\item, ``\\vskip\\parskip``, then \\parskip zero for its
        lines, each a paragraph; \\endtrivlist after) -- other code
        environments set theirs some other way: reported."""
        if not self.vertical_active():
            return [self.code(node)]
        if node.name not in ("verbatim", "verbatim*"):
            self.diag("latex.vertical.code_spacing", node, severity="info",
                      environment=node.name)
        vertical = self.vertical
        vertical.set_skips(style.skips)
        vertical.begingroup()
        vertical.trivlist()
        vertical.item()
        vertical.vskip(vertical.local.parskip)
        vertical.set_parskip(ZERO_GLUE)
        vertical.paragraph_starts()
        made = self.vertical_taken()
        code = self.code(node)
        interline = self.page_penalties.get("interlinepenalty", 0)
        text = code.attr("text")
        if text and "\n" in text:
            # Between its lines -- each a paragraph of \\parskip zero -- the
            # material after a line, and after an empty one (its box).
            code = IRNode(
                node_id=code.node_id, kind=code.kind, location=code.location,
                disposition=code.disposition,
                attrs=dict(code.attrs,
                           line_items=list(vertical.verbatim_between(
                               False, interline)),
                           empty_line_items=list(vertical.verbatim_between(
                               True, interline))),
                children=code.children)
        made.append(code)
        # The last line's \\par: its \\interlinepenalty (an empty last
        # line's box before it), then \\endtrivlist.
        if text is not None and (text == "" or text.endswith("\n")):
            vertical.empty_line()
        vertical.penalty(interline)
        vertical.end_trivlist()
        vertical.endgroup()
        self.vertical_line = None
        return made

    def list_placeholder(self, node, style):
        """Where the reference list stands (``\\bibliography``,
        biblatex's ``\\printbibliography``, a ``thebibliography`` the source
        writes out): a placeholder paragraph, replaced by the list's blocks
        once the whole document is converted (:meth:`reference_list`) --
        LaTeX's counters and the font in force here, which the blocks are
        set under, kept with it.  A second list is reported: LaTeX sets the
        list again there, which the document's one list does not."""
        if self.list_place is not None:
            self.diag("latex.bibliography.repeated", node, command=node.name)
            return []
        lead = []
        if self.vertical_active():
            # The material before the list stands; the list's own
            # (\\section* and \\list of thebibliography) is the document's
            # spacing: reported.
            lead = self.paragraph_vertical()
            self.diag("latex.vertical.reference_list", node, severity="info")
        node_id = self.new_id("biblist")
        self.list_place = (node_id, node, self.kept_state(node, style))
        return lead + [IRNode(node_id=node_id, kind="paragraph",
                              location=self.location(node))]

    def page_break(self, node):
        """A page break, at ``node`` (None: where none stands in the
        source)."""
        return IRNode(node_id=self.new_id("br"), kind="break",
                      attrs={"kind": "page"}, location=self.location(node))

    def report_blank_page(self, node, open_right=True):
        """Report, once, that a page LaTeX starts on a right-hand page is
        started on the next page: on a two-sided page (book's default, or
        the ``twoside`` option) LaTeX adds an empty page to reach a right-hand
        one, which needs the page it falls on. ``open_right``: the page starts
        on the right only where chapters open on the right (book's default,
        or the ``openright`` option)."""
        if self.blank_page_reported:
            return
        options = {option.strip() for option in self.class_options.split(",")}
        book = self.document_class == "book"
        two_sided = "twoside" in options or (book and "oneside" not in options)
        right = "openright" in options or (book and "openany" not in options)
        if two_sided and (right or not open_right):
            self.blank_page_reported = True
            self.diag("latex.page.blank_page_not_kept", node,
                      severity="info", command=node.name)

    def environment(self, node, style):
        """The blocks an environment makes, in ``style``, the style in force
        where it begins; its body is a group."""
        name = node.name
        if name in _LISTS:
            with self.vertical_environment(style, item=False), \
                    self.stream(indenting=False):
                made = [self.list(node, _LISTS[name], style)]
            # A list environment ends as a trivlist does (\\@endparenv): the
            # text after it continues the paragraph, unindented.
            self.continues = True
            return made
        if name in _QUOTES:
            # quotation indents its paragraphs (\\listparindent 1.5em, the
            # classes' \\parindent at 10 and 12 pt), quote and verse do not.
            # Each is a list (\\list): the lists inside it are a depth
            # deeper.
            self.latex_list_depth += 1
            try:
                # quote and quotation are \list{}{\rightmargin\leftmargin}:
                # their text in from the column by their depth's margin, on
                # either side.  verse's \rightmargin is its depth's margin,
                # its \leftmargin 1.5em more and its \itemindent and
                # \listparindent -1.5em: its lines hang -- each paragraph's
                # first (each verse line, \\ ending a paragraph there)
                # begins at its depth's margin, a line too long for its line
                # going on 1.5em in.  A depth past LaTeX's, or one
                # enumitem's \setlist may reset, states neither.
                attrs = {}
                if (self.latex_list_depth <= LIST_DEPTHS
                        and not self.enumitem_global):
                    attrs = {"level": self.latex_list_depth,
                             "right_margin": True}
                    if name == "verse":
                        attrs["hang"] = True
                # quotation's \\parsep \\z@ \\@plus\\p@, verse's \\itemsep
                # \\z@ (\\list's own).
                skips = {}
                if name == "quotation":
                    skips["parsep"] = vertical_glue(0, SP_PER_PT, 0)
                elif name == "verse":
                    skips["itemsep"] = ZERO_GLUE
                listparindent = self.list_parindent_sp
                hangs = bool(attrs.get("hang"))
                with self.vertical_environment(style, **skips), \
                        self.stream(indenting=(name == "quotation"
                                               or hangs)):
                    if name == "quotation" and self.metrics is not None:
                        self.list_parindent_sp = self.em_sp("1.5")
                    elif hangs and self.metrics is not None:
                        # verse's \itemindent and \listparindent.
                        self.list_parindent_sp = -self.em_sp("1.5")
                    inner = style.copy()
                    if name == "verse":
                        # verse's \\let\\\\\\@centercr.
                        inner.centercr = True
                    try:
                        made = [IRNode(
                            node_id=self.new_id("q"), kind="quotation",
                            location=self.location(node), attrs=attrs,
                            children=tuple(self.blocks(node.children,
                                                       inner)))]
                    finally:
                        self.list_parindent_sp = listparindent
            finally:
                self.latex_list_depth -= 1
            self.continues = True
            return made
        if name in _ALIGNMENTS:
            inner = style.copy()
            inner.align = _ALIGNMENTS[name]
            inner.centercr = True
            with self.vertical_environment(style, trivlist=True):
                made = self.blocks(node.children, inner)
            self.continues = True
            return made
        if name == "thebibliography":
            return self.bibliography(node, style)
        if name in ("figure", "figure*"):
            return [self.figure(node)]
        if name in ("table", "table*"):
            return [self.table_float(node)]
        if name in _TABULARS:
            # A tabular in vertical mode begins a paragraph: its box in it.
            return self.kept_block_vertical() + [self.table(node,
                                                            style=style)]
        if name == "document":
            return self.blocks(node.children, style.copy())
        return self.kept_block_vertical() + [self.raw_block(
            node, "latex.environment.unregistered", align=style.align,
            style=style, environment=name)]

    def context_of(self, document):
        """``(preamble, engine)`` -- the root's text before
        ``\\begin{document}`` and the engine it targets -- when it passes the
        external-I/O check a LaTeX block's context must pass; else None,
        reported."""
        if document.body_start is None:
            return None
        preamble = document.sources[document.root][:document.body_start]
        try:
            reject_external_io(preamble, where="the preamble")
        except ExternalIOError as ex:
            self.diag("latex.block.context_refused", detail=str(ex))
            return None
        return preamble, self.engine

    def resolve_engine(self):
        """The engine the document targets, by evidence: a ``% !TEX program``
        directive naming pdflatex or xelatex first, then the engine its
        packages imply (the shipped ``fontspec`` / ``polyglossia`` /
        ``unicode-math`` rule), then pdflatex. A directive naming an engine
        this build does not run (lualatex or anything else) is reported
        (``latex.engine.unsupported``) and ignored; a directive that
        disagrees with the packages wins, and the disagreement is reported
        (``latex.engine.directive_conflict``). The engine is never switched
        after a failure -- it is chosen once, here."""
        implied = "xelatex" if self.packages & _XETEX_PACKAGES else "pdflatex"
        head = self.document.sources.get(self.document.root, "")
        program = tex_directives(head)["program"]
        if program is None:
            return implied
        engine = program.lower()
        if engine not in ("pdflatex", "xelatex"):
            self.diag("latex.engine.unsupported", severity="info",
                      engine=program, used=implied)
            return implied
        if engine != implied:
            self.diag("latex.engine.directive_conflict", severity="info",
                      engine=engine, implied=implied)
        return engine

    def raw_block(self, node, code, align=None, style=None, begins=None,
                  **params):
        """A construct kept exactly as a block; ``align``: the paragraph
        alignment in force where it stands, which sets the box TeX makes of
        it on its line; ``style``: the text style in force there (None: the
        document's normal font), which it is set in; ``begins``: the node it
        begins with, when it is a span of the source rather than one node
        (LaTeX's counters stand where that node does)."""
        source = self.source(node)
        attrs = {"syntax": "latex", "source": source, "align": align}
        if self.block_context is not None:
            attrs["context"], attrs["engine"] = self.block_context
            # LaTeX's counters where the construct begins, so what it
            # numbers is numbered as it was in place, and the font in force
            # there, so it is set in it.
            state = self.kept_state(begins if begins is not None else node,
                                    style)
            if state:
                attrs["state"] = state
        raw = IRNode(node_id=self.new_id("raw"), kind="raw_block",
                     disposition="preserved_raw", location=self.location(node),
                     attrs=attrs)
        self.diag(code, node, node_id=raw.node_id, **params)
        return raw

    def kept_state(self, node, style):
        """The LaTeX that sets, before a construct kept as written, what
        stood in force where it begins: LaTeX's counters
        (latex_numbering) and the font of ``style`` (:meth:`font_state`)."""
        return (self.numbering.state(node) or "") + self.font_state(style)

    def font_state(self, style):
        """The declarations that set the font ``style`` holds in a construct
        compiled on its own, which begins in the document's normal font at
        \\normalsize: its family (\\rmfamily, \\sffamily, \\ttfamily), series
        (\\bfseries for the bold \\bfseries sets, else \\fontseries), shape
        (\\fontshape, NFSS's code for the shape the declarations in force
        merged to), size (its switch, or \\fontsize) and colour; empty for the
        normal font.  A text style the source applies by a command around
        its text (an underline, a script) is not a declaration and is not
        carried."""
        if style is None:
            return ""
        parts = []
        if style.family != self.family_default:
            for name, code in _FAMILY_NAMES.items():
                if code == style.family:
                    parts.append("\\%sfamily" % name)
                    break
        if style.series != MEDIUM_SERIES:
            parts.append("\\bfseries" if style.series == BOLD_SERIES
                         else "\\fontseries{%s}" % style.series)
        if style.shape != "n":
            parts.append("\\fontshape{%s}" % style.shape)
        size = style.size if style.size is not None else style.base
        if isinstance(size, tuple):
            parts.append("\\fontsize{%spt}{%spt}" % (print_scaled(size[0]),
                                                    print_scaled(size[1])))
        elif size != "normalsize":
            parts.append("\\%s" % size)
        if parts:
            parts.append("\\selectfont")
        if style.color is not None:
            red, green, blue = (int(style.color[k:k + 2], 16) / 255.0
                                for k in (1, 3, 5))
            parts.append("\\color[rgb]{%.6f,%.6f,%.6f}" % (red, green, blue))
        return "".join(parts)

    def raw_inline(self, node, code, standalone=True, style=None, **params):
        """An inline construct kept exactly. One that renders in its own
        document -- ``standalone``, as its site knows it is (a reference's
        text comes from LaTeX's ``.aux``, a special character is no
        construct), and standing alone by TeX's rules
        (:meth:`stands_alone`) -- carries that document's context, engine
        and counters, to be set in its line."""
        source = self.source(node)
        attrs = {"syntax": "latex", "source": source}
        if standalone and self.block_context is not None \
                and self.stands_alone(source):
            attrs["context"], attrs["engine"] = self.block_context
            state = self.kept_state(node, style)
            if state:
                attrs["state"] = state
        raw = IRNode(node_id=self.new_id("raw"), kind="raw_inline",
                     disposition="preserved_raw", location=self.location(node),
                     attrs=attrs)
        self.raw_sources[raw.node_id] = (
            node, style.copy() if style is not None else None)
        self.diag(code, node, node_id=raw.node_id, **params)
        return raw

    def conditionals_of(self, document):
        """The control words that are conditionals where the document is
        set: TeX's own (``latex_macros.CONDITIONALS``), its engine's, and
        those the document declares with ``\\newif``."""
        engine = self.block_context[1] if self.block_context is not None \
            else "pdflatex"
        names = set(CONDITIONALS | ENGINE_CONDITIONALS[engine])
        for text in list(document.sources.values()):
            tokens = tokenize(text, at_letter=True, verbatim=True)
            for index, token in enumerate(tokens[:-1]):
                if token.kind == TOKEN_CONTROL_WORD \
                        and token.value == "newif" \
                        and tokens[index + 1].kind == TOKEN_CONTROL_WORD:
                    names.add(tokens[index + 1].value)
        return frozenset(names)

    def stands_alone(self, source):
        """Whether ``source`` is a construct TeX can set on its own: it reads
        no file (the external-I/O check), it reads the same whether ``@`` is
        a letter or not (a block does not carry that catcode), its braces
        balance, and its conditionals (:attr:`conditionals`) open and close
        within it -- ``\\else`` and ``\\or`` only inside one, ``\\unless`` a
        prefix."""
        try:
            reject_external_io(source, where="LaTeX kept in its line")
        except ExternalIOError:
            return False
        tokens = tokenize(source, at_letter=True, verbatim=True)
        if [(t.kind, t.raw) for t in tokens] != [
                (t.kind, t.raw)
                for t in tokenize(source, at_letter=False, verbatim=True)]:
            return False
        depth = 0
        open_conditionals = 0
        for token in tokens:
            if token.kind == TOKEN_GROUP_OPEN:
                depth += 1
            elif token.kind == TOKEN_GROUP_CLOSE:
                depth -= 1
                if depth < 0:
                    return False
            elif token.kind == TOKEN_CONTROL_WORD \
                    and token.value in self.conditionals:
                if token.value == "fi":
                    open_conditionals -= 1
                    if open_conditionals < 0:
                        return False
                elif token.value in ("else", "or"):
                    if open_conditionals == 0:
                        return False
                elif token.value != "unless":
                    open_conditionals += 1
        return depth == 0 and open_conditionals == 0

    def heading(self, node):
        """The blocks a sectioning command makes: its heading, levelled from
        the outermost sectioning the document uses and aligned as its class
        sets it -- the sections justified, as LaTeX's ``\\@sect`` sets them;
        ``\\chapter`` ragged right; ``\\part`` centred in report and book,
        else ragged right -- and, in a class setting ``\\chapter`` and
        ``\\part`` on pages of their own (:data:`_PAGED_CLASSES`), the page
        break starting a chapter's page, and those around a part's."""
        depth = _SECTION_DEPTH[node.name]
        level = max(1, min(9, depth - (self.top_depth or 0) + 1))
        paged = self.document_class in _PAGED_CLASSES
        star = bool(node.star)
        active = self.vertical_active()
        lead = []
        title = node.arg(1)
        number_size, title_size = self.heading_sizes(node.name)
        # \\@makechapterhead's \\raggedright, \\@part's \\centering (report's
        # and book's) and \\raggedright (article's): \\\\ is \\@centercr.
        title_style = self.new_style(
            series=BOLD_SERIES, size=title_size,
            centercr=node.name in ("chapter", "part"))
        children = self.inline(title.children, title_style) \
            if title is not None else []
        number = self.numbering.heading(node)
        number_style = self.new_style(series=BOLD_SERIES, size=number_size)
        if active:
            # The class's macros up to the heading's first line: \\chapter's
            # and report's or book's \\part's page and the space at its head,
            # article's \\part's, \\@startsection's.
            vertical = self.vertical
            if node.name == "chapter" and paged:
                vertical.chapter_starts(star)
            elif node.name == "part" and paged:
                vertical.part_starts(star)
            elif node.name == "part":
                vertical.article_part_starts(star)
            else:
                vertical.section(node.name)
                vertical.heading_paragraph()
            lead = self.vertical_taken()
        if number:
            # LaTeX's number, as the classes set it: a part or chapter on a
            # line of its own ("Part~I", "Chapter 2", "Appendix A") in its
            # own size, a section before its title after a \quad (an em
            # space) in the title's font.
            if node.name in ("part", "chapter"):
                text = ("%s\u00a0%s" % ("Part", number)
                        if node.name == "part" else "%s %s" % (
                            self.numbering.chapter_name(node), number))
                # The number line is a paragraph of its own: the material
                # between it and the title's is the hard break's; the
                # title's, \\parindent zero.
                attrs = {"kind": "line", "indent": False}
                if active:
                    if node.name == "chapter" and paged:
                        between = self.vertical.chapter_number_ends()
                    elif paged:
                        between = self.vertical.part_number_ends()
                    else:
                        between = self.vertical.article_part_number_ends()
                    attrs["items"] = list(between.items)
                    attrs["interline_penalty"] = between.interline_penalty
                children = [
                    self.number_span(text, node, number_style),
                    IRNode(node_id=self.new_id("br"), kind="break",
                           attrs=attrs)] + _trim(children)
            else:
                children = [self.number_span(number + "\u2003", node,
                                             title_style)] \
                    + _trim(children)
            self.diag("latex.heading.number_as_text", node, severity="info",
                      number=number)
        if node.arg(0) is not None:
            self.diag("latex.heading.short_title_dropped", node,
                      severity="info")
        if node.name == "part":
            align = "center" if paged else "left"
        elif node.name == "chapter":
            align = "left"
        else:
            align = _BODY_ALIGN
        heading = IRNode(node_id=self.new_id("h"), kind="heading",
                         location=self.location(node),
                         attrs={"level": level, "align": align},
                         children=tuple(_trim(children)))
        if active:
            # After its last line: the space after it, \\@afterheading.
            vertical = self.vertical
            if node.name == "chapter" and paged:
                vertical.chapter_ends()
            elif node.name == "part" and paged:
                vertical.part_ends()
            elif node.name == "part":
                vertical.article_part_ends()
            else:
                vertical.heading_ends(node.name, star)
            self.vertical_line = None
        if not paged or node.name not in ("part", "chapter"):
            return lead + [heading]
        self.report_blank_page(node)
        if node.name == "chapter":
            return [self.page_break(node)] + lead + [heading]
        if not active:
            # A part's page: the class centres its title on it (\\vfil
            # above and below), which a heading at the head of its page
            # is not without the vertical material that does.
            self.diag("latex.part.page_layout_not_kept", node,
                      severity="info")
        return [self.page_break(node)] + lead + [heading,
                                                 self.page_break(node)]

    def heading_sizes(self, name):
        """``(number size, title size)`` -- size switch names -- the classes
        set a sectioning command's heading in (article.cls, report.cls,
        book.cls): \\section \\Large, \\subsection \\large, the rest
        \\normalsize; a chapter's number line \\huge and its title \\Huge;
        a part's \\huge and \\Huge in report and book, \\Large and \\huge in
        article. Bold, all of them."""
        if name == "section":
            return "Large", "Large"
        if name == "subsection":
            return "large", "large"
        if name == "chapter":
            return "huge", "Huge"
        if name == "part":
            if self.document_class in _PAGED_CLASSES:
                return "huge", "Huge"
            return "Large", "huge"
        return "normalsize", "normalsize"

    def run_in(self, node):
        """A run-in heading (``\\paragraph``, ``\\subparagraph``: the
        standard classes' :data:`_RUN_IN_SECTIONS`) as the inline nodes
        opening the paragraph after it: its number, with the em space of
        ``\\@seccntformat``'s ``\\quad``, and its title, bold, as the class
        sets them; then the 1em the class sets after it (its negative
        afterskip) in the paragraph's own font -- glue, which a paragraph's
        ``\\par`` removes when no text follows (:meth:`blocks`). Not a
        heading in the document's outline: reported."""
        title = node.arg(1)
        bold = self.new_style(series=BOLD_SERIES)
        children = self.inline(title.children, bold) \
            if title is not None else []
        number = self.numbering.heading(node)
        if number:
            children = [self.number_span(number + "\u2003", node,
                                         bold)] + _trim(children)
            self.diag("latex.heading.number_as_text", node, severity="info",
                      number=number)
        if node.arg(0) is not None:
            self.diag("latex.heading.short_title_dropped", node,
                      severity="info")
        self.diag("latex.heading.run_in", node, severity="info",
                  command=node.name)
        after = self.number_span("\u2003", node)
        self.discardable.add(after.node_id)
        self.glue.add(after.node_id)
        return _trim(children) + [after]

    def store_title_part(self, node):
        """Store the argument of ``\\title`` / ``\\author`` / ``\\date``
        ``node``, wherever it stands before ``\\maketitle`` (the classes'
        commands store it for \\maketitle; they set nothing where they
        stand); whether ``node`` was one."""
        name = node.name
        if name in ("title", "author"):
            argument = node.arg(1)
        elif name == "date":
            argument = node.arg(0)
        else:
            return False
        if argument is None:
            return False
        if name == "title":
            self.title_nodes = argument
            self.title = self.plain(argument)
        elif name == "author":
            self.author_nodes = argument
            self.author = self.plain(argument)
        else:
            self.date_nodes = argument
            self.date = self.plain(argument)
        return True

    @staticmethod
    def today():
        """LaTeX's ``\\today`` on the day of the import, as the standard
        classes print it (latex.ltx: the month's name, the day, a comma and
        the year)."""
        day = datetime.date.today()
        return "%s %d, %d" % (_MONTHS[day.month - 1], day.day, day.year)

    def maketitle(self, node):
        """The classes' ``\\@maketitle`` (article.cls; report's and book's
        own, without the title page): the title ``\\LARGE``, each author's
        block and the date ``\\large``, upright, centred -- each its own
        paragraph.  ``\\and`` separates the authors' blocks, which LaTeX sets
        side by side as the columns of one line and Monolith one under
        another (reported); a ``\\\\`` breaks a block's lines.  A date never
        given is LaTeX's default, ``\\today`` -- the day of the import, set
        as text (reported).  A ``\\thanks`` (and a ``\\footnote``) in them is
        a footnote whose mark \\maketitle prints in ``\\fnsymbol`` with no
        width (:meth:`thanks`).  The vertical space \\@maketitle sets around
        them is stated (LatexVertical.maketitle_starts ...): its
        ``\\newpage`` on a page holding something, and the page of its own
        a title page is (report's and book's, the titlepage option), page
        breaks; the authors' tabular is set as the paragraphs of its lines
        (reported)."""
        out = []
        active = self.vertical_active()
        if active:
            vertical = self.vertical
            if not vertical.page_empty:
                # \\@maketitle's \\newpage (the titlepage's), which breaks
                # the page what stands before it is on.
                out.append(self.page_break(node))
            vertical.maketitle_starts()
        date = self.date_nodes
        dated = date is not None
        parts = []
        if self.title_nodes is not None:
            parts.append(([self.title_nodes.children], "LARGE"))
        if self.author_nodes is not None:
            blocks = [[]]
            for child in self.author_nodes.children:
                if child.kind == COMMAND and child.name == "and":
                    blocks.append([])
                else:
                    blocks[-1].append(child)
            if len(blocks) > 1:
                self.diag("latex.title.authors_stacked", node,
                          authors=len(blocks))
            parts.append((blocks, "large"))
        # Where each part begins: the paragraph TeX begins for it (the
        # first, maketitle_starts'), the skip before it (\\vskip 1.5em
        # after the title, \\vskip 1em after the authors).
        begun = [False]

        def part_paragraph(inline, style, after_title=None, strut=None):
            if active:
                if begun[0]:
                    if after_title is not None:
                        vertical.maketitle_between(after_title)
                    else:
                        vertical.par()
                    out.extend(self.paragraph_vertical(
                        self.paragraph_skip(inline, style), strut))
                else:
                    out.extend(self.vertical_taken(
                        self.paragraph_skip(inline, style), strut))
                    begun[0] = True
            out.append(self.title_paragraph(inline))

        self.in_title = True
        try:
            for index, (blocks, size) in enumerate(parts):
                first_of_part = True
                for block in blocks:
                    inline = _trim(self.inline(block, self.new_style(
                        size=size, align="center", centercr=True)))
                    if inline:
                        after = None
                        strut = None
                        if size == "large":
                            # The authors' tabular: its rows' \\@arstrut.
                            strut = self.tabular_strut("large")
                            if first_of_part:
                                after = True
                        # Each part's \\par ends it within its size's group
                        # (\\@maketitle's ``{\\LARGE \\@title \\par}``).
                        part_paragraph(inline, self.new_style(size=size),
                                       after, strut)
                        first_of_part = False
            if dated:
                inline = _trim(self.inline(date.children, self.new_style(
                    size="large", align="center", centercr=True)))
            else:
                text = self.today()
                inline = []
                self.span(text, self.new_style(size="large"), node, inline)
                self.diag("latex.title.date_fixed", node, severity="info",
                          date=text)
            if inline:
                # ``{\\large \\@date}``: its paragraph ends past the group,
                # at \\end{center} -- at the \\baselineskip of the size
                # \\maketitle began in.
                part_paragraph(inline, self.new_style(), False)
            elif active and begun[0]:
                # An empty date: \\@maketitle's \\vskip 1em stands, its
                # paragraph sets nothing.
                vertical.maketitle_between(False)
        finally:
            self.in_title = False
        if active:
            vertical.maketitle_ends()
            self.vertical_line = None
            if vertical.params.title_page:
                # The title page's closing \\newpage.
                out.append(self.page_break(node))
        self.diag("latex.title.as_paragraphs", node)
        return out

    def title_paragraph(self, inline):
        """One centred paragraph of the title (:meth:`maketitle`)."""
        return IRNode(node_id=self.new_id("p"), kind="paragraph",
                      attrs={"align": "center"}, children=tuple(inline))

    def paired_footnote(self, mark):
        """A ``\\footnotemark`` and the ``\\footnotetext`` it pairs with
        (:meth:`pair_footnote_parts`): one footnote, its mark where the mark
        stands, numbered as it prints, its note the text's,
        ``\\footnotesize``."""
        text = self.footnote_pairs[id(mark)]
        attrs = {"note": "footnote"}
        number = self.numbering.footnote_mark_number(mark)
        if number is not None:
            attrs["number"] = number
        style = self.numbering.footnote_style()
        if style is not None:
            attrs["number_style"] = style
        elif self.numbering.known:
            self.diag("latex.footnote.number_style_unknown", mark)
        with self.stream(indenting=False), self.off_page():
            note = self.blocks(text.args[-1][1].children,
                               self.new_style(base="footnotesize"))
        return IRNode(
            node_id=self.new_id("fn"), kind="footnote",
            location=self.location(mark), attrs=attrs,
            disposition="exact" if style is not None
            or not self.numbering.known else "approximated",
            children=tuple(note))

    def thanks(self, node):
        """A ``\\thanks`` set by \\maketitle (or a ``\\footnote`` there,
        which \\maketitle lets be ``\\thanks``): a footnote numbered as
        \\maketitle numbers it (``Numbering.thanks_number``), its mark
        printed in ``\\fnsymbol`` in a box of no width (\\maketitle's
        \\@makefnmark: ``\\rlap``), its note ``\\footnotesize``."""
        attrs = {"note": "footnote", "number_style": "fnsymbol",
                 "lapped": True}
        number = self.numbering.thanks_number(node)
        if number is not None:
            attrs["number"] = number
        argument = node.args[-1][1]
        was = self.in_title
        self.in_title = False
        try:
            with self.stream(indenting=False), self.off_page():
                note = self.blocks(argument.children,
                                   self.new_style(base="footnotesize"))
        finally:
            self.in_title = was
        return IRNode(
            node_id=self.new_id("fn"), kind="footnote",
            location=self.location(node), attrs=attrs,
            disposition="exact" if number is not None
            or not self.numbering.known else "approximated",
            children=tuple(note))

    def _resolve_reference_number(self, label, node):
        """The printed number to use for a reference to ``label``: the
        importer's own (``latex_numbering``) when it knows a plain one; else the
        number the reference build printed for that label (A8,
        ``self.build_labels``) when it is plain; else None. Where both give a
        plain number and they differ, the importer's own is kept and the
        disagreement reported (``latex.number.build_disagreement``), never
        silently overwritten; a number taken from the build is reported as from
        the compiled document (``latex.number.from_build``). A number holding a
        command or math (``\\`` / ``$``) is not plain -- it is ignored here
        exactly as the importer ignores such a number of its own."""
        own = self.numbering.labels.get(label)
        own_plain = own if (own is not None and "\\" not in own
                            and "$" not in own) else None
        build = self.build_labels.get(label)
        build_plain = build if (build is not None and "\\" not in build
                                and "$" not in build) else None
        if own_plain is not None:
            if build_plain is not None and build_plain != own_plain:
                self.diag("latex.number.build_disagreement", node, label=label,
                          imported=own_plain, compiled=build_plain)
            return own_plain
        if build_plain is not None:
            self.diag("latex.number.from_build", node, severity="info",
                      label=label, number=build_plain)
            return build_plain
        return None

    def reference_spans(self, name, label, node, style):
        """The spans ``\\<name>{label}`` prints for the defined ``label`` in
        ``style``, as ``(spans, None)``, or ``(None, code)`` -- the reason it
        is kept as written -- when what it prints is not known here:

        * ``\\ref`` its number (nothing when it is empty: the label stands
          before anything numbered), ``\\eqref`` the number in parentheses;
        * ``\\pageref`` the page the label stood on in the reference build
          (its ``.aux``, the only source of LaTeX's pages), else LaTeX's
          bold ``??`` of a page not yet known;
        * ``\\cref`` / ``\\Cref`` / ``\\autoref`` the type's name and the
          number (latex_reference_names), a type cleveref has no name for
          a bold ``??`` and the number;
        * ``\\nameref`` (nameref, hyperref) the title of the sectioning
          command or the caption last before the label -- its short form
          when given -- set as its source sets it, a final period dropped
          (nameref's ``\\NR@strip@period``); nothing when none stands before
          it.

        A bold ``??`` is ``\\reset@font\\bfseries``: the normal font, bold,
        at the size in force."""
        if name == "pageref":
            page = self.build_pages.get(label)
            if page is None:
                self.diag("latex.reference.page_unknown", node, label=label)
                return [self.bold_unknown(node, style)], None
            # A page printed as nothing sets nothing.
            return ([self.number_span(page, node, style)] if page
                    else []), None
        if name == "nameref":
            if not self.numbering.known:
                return None, "latex.reference.name_unknown"
            if label not in self.numbering.label_names:
                return None, "latex.reference.name_unknown"
            title = self.numbering.label_names[label]
            if title is None:
                # No sectioning command or caption before it: nameref's
                # \@currentlabelname is empty.
                return [], None
            return self.title_spans(title, style)
        number = self._resolve_reference_number(label, node)
        if number is None:
            return None, "latex.reference.number_unknown"
        if name == "ref":
            # A label that stands before anything numbered has an empty
            # number, which \ref prints as nothing (\eqref sets its
            # parentheses around it: "()").
            return ([self.number_span(number, node, style)] if number
                    else []), None
        if name == "eqref":
            return [self.number_span("(%s)" % number, node, style)], None
        counter = self.numbering.label_counters.get(label)
        names = self.reference_names
        if name in ("cref", "Cref"):
            if "," in label:
                # cleveref's list of references (sorted, compressed, joined
                # by its conjunctions): kept as written.
                return None, "latex.reference.list_kept"
            if counter is not None or label in self.numbering.labels:
                pieces, code = names.cref(
                    name == "Cref", label, counter,
                    self.numbering.label_environments.get(label),
                    bool(self.numbering.label_appendix.get(label)), number)
            else:
                kind = _cref_type_in_build(self.build_labels.get(
                    label + "@cref"))
                if kind is None:
                    return None, "latex.reference.type_unknown"
                pieces, code = names.cref_typed(name == "Cref", label, kind,
                                                number)
        else:
            pieces, code = names.autoref(
                counter, bool(self.numbering.label_appendix.get(label)),
                number)
        if pieces is None:
            return None, code
        spans = []
        for text, bold in pieces:
            if bold:
                spans.append(self.bold_unknown(node, style, text))
            elif text:
                spans.append(self.number_span(text, node, style))
        return spans, None

    def bold_unknown(self, node, style, text="??"):
        """LaTeX's ``\\nfss@text{\\reset@font\\bfseries ??}`` -- what an
        undefined reference prints -- in ``style``'s size."""
        unknown = style.copy()
        self.apply_font(unknown, "normal", None)
        self.apply_font(unknown, "series", "bf")
        return self.number_span(text, node, unknown)

    def title_spans(self, group, style):
        """``(nodes, None)``: the title ``group`` nameref prints, set in
        ``style`` as its source sets it -- its text and its math -- without
        what nameref's title string drops (gettitlestring's
        ``\\GTS@DisablePredefinedCmds``: ``\\label``, ``\\index``, ...,
        :data:`_TITLE_DROPPED`) and without a final period; ``(None, code)``
        when it holds a construct nameref sets anew -- a footnote, a margin
        note: kept as written."""
        if _in_document_order(group.children, _TITLE_KEPT):
            return None, "latex.reference.name_not_text"
        mark = len(self.diagnostics)
        reported = set(self.font_reported)
        self.in_reference_title = True
        try:
            nodes = self.inline(group.children, style.copy())
        finally:
            self.in_reference_title = False
        del self.diagnostics[mark:]
        self.font_reported = reported
        if any(node.kind not in ("span", "equation") for node in nodes):
            return None, "latex.reference.name_not_text"
        nodes = list(nodes)
        if self.plain_raw(group).endswith(".") and nodes \
                and nodes[-1].kind == "span" \
                and nodes[-1].attr("text").endswith("."):
            last = nodes[-1]
            text = last.attr("text")[:-1]
            if text:
                attrs = dict(last.attrs)
                attrs["text"] = text
                nodes[-1] = IRNode(node_id=last.node_id, kind=last.kind,
                                   disposition=last.disposition,
                                   location=last.location, attrs=attrs,
                                   children=last.children)
            else:
                nodes.pop()
        return nodes, None

    def number_span(self, text, node, style=None):
        """A span holding a number LaTeX prints, located at its construct, in
        ``style`` (the body's when None)."""
        out = []
        self.span(text, style if style is not None else self.new_style(),
                  node, out)
        return out[0]

    def display(self, node, style=None):
        """A display: kept as a LaTeX block, compiled in its document with
        its counters and the font in force (``style``), when LaTeX's layout
        or numbers cannot be reproduced natively -- a multi-line display
        (amsmath's full-width alignment), or a numbered one whose numbers
        are known -- else an equation. A display is centred on its line
        whatever the paragraph alignment in force (TeX sets it in the
        \\displaywidth it centres in), so a kept one is a centred block."""
        name = node.name or ""
        numbered = name in _NUMBERED_DISPLAYS
        state_known = self.numbering.state(node) is not None
        if name.rstrip("*") in _MULTILINE_DISPLAYS:
            if numbered and not state_known:
                self.diag("latex.equation.number_unchecked", node,
                          environment=name)
            return self.raw_block(node, "latex.equation.kept_multiline",
                                  align="center", style=style,
                                  environment=name)
        if numbered and state_known:
            return self.raw_block(node, "latex.equation.kept_numbered",
                                  align="center", style=style,
                                  environment=name)
        return self.equation(node, style)

    def equation(self, node, style=None):
        numbered = bool(node.display and node.name
                        and node.name in _NUMBERED_DISPLAYS)
        if numbered:
            self.diag("latex.equation.number_not_shown", node,
                      severity="info", environment=node.name)
        attrs = {"syntax": "latex", "source": node.value,
                 "display": bool(node.display)}
        if style is not None:
            # The size of the text it stands in, which its formula is set
            # at (\\Large's, a heading's), as a span states its own.
            size = self.size_pt(style, node)
            if size is not None:
                attrs["size_pt"] = size
        body = node.value or ""
        if node.expansion is not None:
            if node.expansion.text is not None:
                # The author's macros expanded: what LaTeX typesets.
                body = node.expansion.text
            else:
                self.diag("latex.macro.not_expanded", node, severity="info",
                          command="", reason=node.expansion.problem)
        # LaTeX's own equal spellings, written as the math reader reads them.
        formed = rewrite_math(body, self.amsmath, self.mathtools)
        if formed is not None:
            body = formed
        body = strip_numbering(body)
        if body != node.value and body.strip():
            attrs["normalized_latex"] = body
        # What a formula the math reader cannot read is kept as: itself,
        # delimiters and all, compiled in its document -- a display on its
        # own, an inline formula set in its line.
        if node.display:
            attrs["display_source"] = self.source(node)
            attrs["numbered"] = numbered
        else:
            attrs["inline_source"] = self.source(node)
        if self.block_context is not None:
            attrs["context"], attrs["engine"] = self.block_context
            state = self.kept_state(node, style)
            if state:
                attrs["state"] = state
        return IRNode(node_id=self.new_id("eq"), kind="equation",
                      location=self.location(node), attrs=attrs)

    def code(self, node):
        raw = self.source(node)
        header = re.match(r"\\begin\{[^}]*\}", raw)
        closing = "\\end{%s}" % node.name
        body = raw[header.end():] if header else raw
        language = None
        if node.name == "lstlisting":
            options = re.match(r"\[([^\]]*)\]", body)
            if options:
                body = body[options.end():]
                found = re.search(r"language\s*=\s*([^,\]]+)",
                                  options.group(1))
                if found:
                    language = found.group(1).strip()
        elif node.name == "minted":
            options = re.match(r"(\[[^\]]*\])?\{([^}]*)\}", body)
            if options:
                body = body[options.end():]
                language = options.group(2).strip()
        elif node.name in ("Verbatim", "Verbatim*", "BVerbatim",
                           "LVerbatim"):
            options = re.match(r"\[[^\]]*\]", body)
            if options:
                body = body[options.end():]
        if body.endswith(closing):
            body = body[:-len(closing)]
        else:
            self.diag("latex.verbatim.unclosed", node)
        # The newline ending the \begin line and the one ending the last
        # line of code belong to the environment, not the code.
        if body.startswith("\r\n"):
            body = body[2:]
        elif body.startswith("\n"):
            body = body[1:]
        if body.endswith("\r\n"):
            body = body[:-2]
        elif body.endswith("\n"):
            body = body[:-1]
        attrs = {"text": body}
        if language:
            attrs["language"] = language
        return IRNode(node_id=self.new_id("code"), kind="code_block",
                      location=self.location(node), attrs=attrs)

    def list(self, node, ordered, style):
        """A list environment, in ``style``, the style in force where it
        begins."""
        self.list_depth += 1
        self.latex_list_depth += 1
        nested = {"itemize": "item_depth", "enumerate": "enum_depth"}.get(
            node.name)
        if nested is not None:
            setattr(self, nested, getattr(self, nested) + 1)
        try:
            return self._list(node, ordered, style)
        finally:
            self.list_depth -= 1
            self.latex_list_depth -= 1
            if nested is not None:
                setattr(self, nested, getattr(self, nested) - 1)

    def _list(self, node, ordered, style):
        """The IR ``list`` of a list environment.  Its items' labels are
        LaTeX's, set as LaTeX sets them (an ``item_label`` opening each
        item's first paragraph): itemize's markers by its depth
        (\\labelitemi ... \\labelitemiv, in \\labelitemfont), enumerate's
        numbers by its depth (\\labelenumi ... \\labelenumiv of the
        counters), description's terms (\\descriptionlabel: \\normalfont
        \\bfseries), an ``\\item[label]``'s own label (which steps no
        counter), as the preamble redefines them and as enumitem's
        ``label=`` / ``start=`` / ``resume`` set them; the list in from the
        column by its depth (\\@listdepth).  A list whose labels are not
        known here -- deeper than LaTeX allows, or a label this cannot read
        -- states no labels: its items keep their text markers (reported)."""
        items = []
        current = None
        leading = []
        for child in node.children:
            if child.kind == COMMAND and child.name == "item":
                current = (child, [])
                items.append(current)
            elif current is None:
                leading.append(child)
            else:
                current[1].append(child)
        for child in leading:
            if child.kind not in (SPACE, PAR, COMMENT):
                self.diag("latex.list.content_before_item", child)
                break
        mark = self.checkpoint()
        options = self.list_options(node)
        plan = self.list_label_plan(node, options)
        list_items = []
        # The environment is a group; its items are not: what one item
        # declares lasts into the next.
        list_style = style.copy()
        value = plan["start"] - 1 if plan is not None else 0
        for item, content in items:
            label = item.arg(0)
            attrs = {}
            body = list(content)
            label_nodes = None
            if plan is None:
                if label is not None:
                    marker = self.plain(label)
                    if ordered or node.name != "description":
                        if marker:
                            attrs["marker"] = marker
                    else:
                        body = [self.node_copy(label)] + body
            elif label is not None:
                # \item[label]: the label given, set as \makelabel sets it.
                label_style = list_style.copy()
                if node.name == "description":
                    self.apply_font(label_style, "normal", None)
                    self.apply_font(label_style, "series", "bf")
                label_nodes = self.label_inline(label.children, label_style)
            elif node.name == "description":
                # \item with no term: \descriptionlabel{} -- the \labelsep
                # space alone (below).
                label_nodes = []
            else:
                if node.name == "enumerate":
                    value += 1
                label_nodes = self.template_label(plan, value, list_style)
            if plan is not None and label_nodes is None:
                # A label this cannot set: the list keeps its text markers.
                self.restore(mark)
                self.diag("latex.list.labels_unknown", node,
                          environment=node.name)
                return self.text_marked_list(node, ordered, style)
            if plan is not None and plan["counter"] is not None:
                # What the item's own lists see of its counter.
                self.enum_values[plan["counter"]] = value
            if node.name == "description" and label_nodes is not None:
                # \descriptionlabel: \hspace\labelsep, then the term.
                label_nodes = [IRNode(
                    node_id=self.new_id("sp"), kind="space",
                    location=self.location(item),
                    attrs={"width_pt": to_bp(self.label_sep_sp())})] \
                    + list(label_nodes)
            lead, item_blocks = self.item_blocks(item, body, list_style,
                                                 label_nodes is not None)
            if label_nodes is not None:
                item_blocks = self.labelled_blocks(label_nodes, item_blocks,
                                                   item, lead)
            list_items.append(IRNode(
                node_id=self.new_id("li"), kind="list_item",
                location=self.location(item), attrs=attrs,
                children=tuple(item_blocks)))
        attrs = {"ordered": ordered}
        if plan is not None:
            attrs["labels"] = "term" if node.name == "description" else "box"
            attrs["level"] = self.latex_list_depth
            if node.name == "enumerate":
                self.enum_last[self.enum_depth] = value
        return IRNode(node_id=self.new_id("l"), kind="list",
                      location=self.location(node), attrs=attrs,
                      children=tuple(list_items))

    def text_marked_list(self, node, ordered, style):
        """The list ``node`` with its items' text markers -- the form a list
        whose labels are not known here keeps (:meth:`_list` without a
        plan)."""
        items = []
        current = None
        for child in node.children:
            if child.kind == COMMAND and child.name == "item":
                current = (child, [])
                items.append(current)
            elif current is not None:
                current[1].append(child)
        list_items = []
        list_style = style.copy()
        for item, content in items:
            label = item.arg(0)
            attrs = {}
            body = list(content)
            if label is not None:
                marker = self.plain(label)
                if ordered or node.name != "description":
                    if marker:
                        attrs["marker"] = marker
                else:
                    body = [self.node_copy(label)] + body
            _lead, item_blocks = self.item_blocks(item, body, list_style,
                                                  False)
            list_items.append(IRNode(
                node_id=self.new_id("li"), kind="list_item",
                location=self.location(item), attrs=attrs,
                children=tuple(item_blocks)))
        return IRNode(node_id=self.new_id("l"), kind="list",
                      location=self.location(node),
                      attrs={"ordered": ordered},
                      children=tuple(list_items))

    def item_blocks(self, item, body, style, labelled):
        """``(lead, blocks)``: an item's blocks, its ``\\item``'s vertical
        material met first (LatexVertical.item).  Its label set as LaTeX
        sets it (``labelled``) opens its first paragraph; when the item opens
        with another block -- a nested list, a display -- or holds none,
        Monolith sets the label on a line of its own (labelled_blocks): that
        line is a paragraph, begun before the blocks (``lead``: its
        material; the blocks converted again after it), and reported -- LaTeX
        sets the label in the line the block's first text begins."""
        active = self.vertical_active()
        if active:
            self.vertical.item()
            self.vertical_line = None
        mark = self.checkpoint() if active and labelled else None
        with self.stream(indenting=False):
            blocks = list(self.blocks(body, style))
        if mark is None or _first_block_kind(blocks) == "paragraph":
            return [], blocks
        self.restore(mark)
        self.diag("latex.list.label_own_line", item, severity="info")
        lead = self.paragraph_vertical()
        with self.stream(indenting=False):
            blocks = list(self.blocks(body, style))
        return lead, blocks

    def list_options(self, node):
        """The enumitem options a list environment is given (its bracketed
        argument, read as key-value pairs), ``[]`` for none.  Each one this
        does not set -- any but ``label``, ``start`` and ``resume`` -- is
        reported."""
        group = node.arg(0) if node.args else None
        if group is None:
            return []
        options = key_values(self.plain_raw(group))
        if "enumitem" not in self.packages:
            self.diag("latex.list.option_not_kept", node,
                      options=",".join(key for key, _value in options))
            return []
        unread = [key for key, _value in options
                  if key not in ("label", "start", "resume")]
        if unread:
            self.diag("latex.list.option_not_kept", node,
                      options=",".join(unread))
        return options

    def list_label_plan(self, node, options):
        """How the items of the list ``node`` are labelled, or None when
        that is not known here: ``{"template": the LaTeX of an item's label
        (None for description, whose items give theirs), "counter": the
        enumerate counter its depth steps (None for the others), "start":
        the value its first item takes}``."""
        name = node.name
        if self.latex_list_depth > LIST_DEPTHS or self.enumitem_global \
                or self.metrics is None:
            return None
        if name == "description":
            return {"template": None, "counter": None, "start": 1}
        given = dict(options)
        if name == "itemize":
            if self.item_depth > len(_ITEM_LABEL_NAMES):
                return None
            label_name = _ITEM_LABEL_NAMES[self.item_depth - 1]
            template = given.get("label")
            if template is None:
                template = self.label_definitions.get(
                    label_name, _ITEM_LABEL_SOURCES[label_name])
            if template is None:
                return None
            return {"template": template, "counter": None, "start": 1}
        if self.enum_depth > len(_ENUM_COUNTERS):
            return None
        counter = _ENUM_COUNTERS[self.enum_depth - 1]
        # A list's own counter starts again (the counters within it too).
        for inner in _ENUM_COUNTERS[self.enum_depth - 1:]:
            self.enum_values.pop(inner, None)
        label_name = "label" + counter
        template = given.get("label")
        if template is None:
            template = self.label_definitions.get(
                label_name, _ENUM_LABEL_SOURCES[label_name])
        if template is None or None in self.enum_templates().values():
            return None
        start = 1
        if "start" in given:
            text = (given["start"] or "").strip()
            if not re.match(r"-?\d+\Z", text):
                return None
            start = int(text)
        elif "resume" in given:
            start = self.enum_last.get(self.enum_depth, 0) + 1
        return {"template": template, "counter": counter, "start": start}

    def template_label(self, plan, value, style):
        """The inline nodes of an item's label made from the plan's template
        at the counter ``value`` (an enumerate item's), or None when the
        template cannot be read here."""
        values = dict(self.enum_values)
        if plan["counter"] is not None:
            values[plan["counter"]] = value
        source = _label_source(plan["template"], values,
                               self.enum_templates(), plan["counter"])
        if source is None:
            return None
        part = "label#%d" % len(self.document.sources)
        nodes, problems = read_fragment(source, part, self.limits)
        if problems:
            return None
        self.document.sources[part] = source
        return self.label_inline(nodes, style)

    def enum_templates(self):
        """Each enumerate counter's \\the form: the preamble's own, else
        the class's."""
        return {counter: self.label_definitions.get(
                    "the" + counter, _ENUM_THE_SOURCES[counter])
                for counter in _ENUM_COUNTERS}

    def label_inline(self, nodes, style):
        """The inline nodes of a label set in ``style``: its spans, formulas
        and fixed spaces; None when it holds anything else (a note, a
        construct kept as written), which a label cannot."""
        mark = len(self.diagnostics)
        reported = set(self.font_reported)
        inline = _trim(self.inline(nodes, style.copy()))
        if any(n.kind not in ("span", "equation", "space") for n in inline):
            del self.diagnostics[mark:]
            self.font_reported = reported
            return None
        del self.diagnostics[mark:]
        self.font_reported = reported
        return inline

    def labelled_blocks(self, label_nodes, blocks, item, lead=()):
        """An item's blocks with its label opening its first paragraph --
        past the vertical material before it -- or, when they open with
        another block (a nested list, a display) or hold none, a paragraph
        of the label alone before them, ``lead`` (its vertical material:
        item_blocks) before it."""
        label = IRNode(node_id=self.new_id("il"), kind="item_label",
                       location=self.location(item),
                       children=tuple(label_nodes))
        first_at = next((k for k, block in enumerate(blocks)
                         if block.kind != "vertical"), None)
        if not lead and first_at is not None \
                and blocks[first_at].kind == "paragraph":
            first = blocks[first_at]
            blocks[first_at] = IRNode(
                node_id=first.node_id, kind="paragraph",
                disposition=first.disposition, location=first.location,
                attrs=dict(first.attrs),
                children=(label,) + tuple(first.children))
            return blocks
        return list(lead) + [IRNode(node_id=self.new_id("p"),
                                    kind="paragraph",
                                    location=self.location(item),
                                    attrs={"align": _BODY_ALIGN},
                                    children=(label,))] + list(blocks)

    def bibliography(self, node, style):
        """``thebibliography`` the source writes out itself: each
        ``\\bibitem`` a record by its key (its formatted text, which is not
        fields, stays in the list); the list the document's reference list,
        where it stands (:meth:`list_placeholder`) -- its items set as LaTeX
        sets them, their labels what the citations print.  One this import
        cannot read as a list, or a list after the document's, is kept as
        written."""
        for child in node.children:
            if child.kind == COMMAND and child.name == "bibitem" \
                    and child.arg(1) is not None:
                key = self.plain_raw(child.arg(1))
                if key:
                    self.records.append(IRNode(
                        node_id=self.new_id("bib"),
                        kind="bibliography_record",
                        location=self.location(child),
                        attrs={"key": key, "entry_type": "misc",
                               "fields": {}}))
        source = self.source(node)
        ref = parse_reference_list(source, node.part)
        if ref is None or not ref.items or self.list_place is not None \
                or node.part in self.document.origins:
            return [self.raw_block(node,
                                   "latex.bibliography.formatted_entries")]
        self.kept_list = source
        return self.list_placeholder(node, style)

    # -- the page -------------------------------------------------------------

    def page_attrs(self):
        """The section's page: when the source's layout is fully known, its
        paper and the margins around its text block; when its class is, the
        values the class and the preamble set the page by
        (:meth:`typesetting_attrs`) -- in Monolith's points."""
        attrs = self.typesetting_attrs()
        if self.bib_style:
            # The style the reference list is made with, whatever the class.
            attrs["bibliography_style"] = self.bib_style
        page = self.layout
        values = (page.paper_width, page.paper_height, page.text_width,
                  page.text_height, page.left, page.top)
        if None in values:
            return attrs
        paper_w, paper_h, text_w, text_h, left, top = values
        right, bottom = paper_w - left - text_w, paper_h - top - text_h
        if min(left, top, right, bottom) < 0:
            return attrs
        attrs.update({"page_width_pt": to_bp(paper_w),
                      "page_height_pt": to_bp(paper_h),
                      "margin_left_pt": to_bp(left),
                      "margin_top_pt": to_bp(top),
                      "margin_right_pt": to_bp(right),
                      "margin_bottom_pt": to_bp(bottom)})
        if page.column_width is not None and page.column_width != text_w:
            attrs["columns"] = 2
        return attrs

    def typesetting_attrs(self):
        """The values the source's class -- at its size option -- and its
        preamble set its page by, as the section's attributes (IR schema
        15), in Monolith's points: the body size, every size switch's size
        and \\baselineskip (under \\linespread or setspace's stretch, as
        \\selectfont forms it), \\topskip, the paragraph indent and skip, the
        page style's folio (its size the body's) and \\footskip, the footnote
        size and spacing, the margin-note settings and the bibliography
        style. Empty for a class the table does not hold (reported)."""
        metrics = self.metrics
        if metrics is None:
            if self.document_class:
                self.diag("latex.page.class_typesetting_unknown",
                          severity="info", document_class=self.document_class)
            return {}
        geometry = {}
        for text in self.geometry or ():
            geometry.update(key_values(text))

        def length(name, own, key=None):
            """The preamble's (``own``) or geometry's (``key``) value of the
            length ``name``, else the class's."""
            if own is not None:
                return own
            if key is not None and geometry.get(key):
                sp = self.length_sp(geometry[key])
                if sp is not None:
                    return sp
                self.diag("latex.page.length_not_read", length=key,
                          value=geometry[key])
            return metrics.length(name)

        stretch = self.baselinestretch
        if stretch is not None and stretched_sp(SP_PER_PT, stretch) is None:
            self.diag("latex.page.stretch_not_read", stretch=stretch)
            stretch = None
        leading = []
        for _name, size, skip in metrics.sizes():
            if stretch is not None:
                skip = stretched_sp(skip, stretch)
            pair = [to_bp(size), to_bp(skip)]
            # Two size switches at one size with one \baselineskip are one
            # line rule (the 12pt classes' \huge and \Huge: both
            # \@setfontsize\huge\@xxvpt{30}).
            if pair not in leading:
                leading.append(pair)
        style = self.page_style
        if style is None:
            # book sets the headings style, whose folio is in the running
            # head; article and report plain's.
            style = "plain"
            if self.document_class == "book":
                self.diag("latex.page.running_head_not_kept",
                          style="headings")
        options = [key for key, _value in key_values(self.class_options)]
        twoside = _last_option(options, ("oneside", "twoside"),
                               "twoside" if metrics.twoside_default()
                               else "oneside") == "twoside"
        class_paper = page_layout(self.document_class, self.class_options,
                                  None).paper_width
        if self.marginparwidth_sp is not None:
            marginpar_width = self.marginparwidth_sp
        elif geometry.get("marginparwidth") \
                and self.length_sp(geometry["marginparwidth"]) is not None:
            marginpar_width = self.length_sp(geometry["marginparwidth"])
        elif class_paper is not None:
            marginpar_width = metrics.marginpar_width_sp(class_paper, twoside)
        else:
            marginpar_width = None
        attrs = {
            "body_size_pt": to_bp(metrics.body()[0]),
            "size_leading": leading,
            "topskip_pt": to_bp(metrics.length("topskip")),
            "paragraph_indent_pt": to_bp(
                length("parindent", self.parindent_sp)),
            "paragraph_skip_pt": to_bp(length("parskip", self.parskip_sp)),
            "page_numbers": style,
            "folio_size_pt": to_bp(metrics.body()[0]),
            "footskip_pt": to_bp(length("footskip", self.footskip_sp,
                                        "footskip")),
            "footnote_size_pt": to_bp(metrics.size("footnotesize")[0]),
            "footnote_sep_pt": to_bp(length("footnotesep",
                                            self.footnotesep_sp)),
            "footnote_skip_pt": to_bp(metrics.length("skipfootins")),
            "marginpar_sep_pt": to_bp(length("marginparsep",
                                             self.marginparsep_sp,
                                             "marginparsep")),
            "marginpar_push_pt": to_bp(length("marginparpush",
                                              self.marginparpush_sp)),
        }
        if marginpar_width is not None and marginpar_width > 0:
            attrs["marginpar_width_pt"] = to_bp(marginpar_width)
        # The list margins, depth by depth, and \labelsep (the class's).
        attrs["list_margins_pt"] = [to_bp(metrics.length(name))
                                    for name in _LIST_MARGIN_NAMES]
        # verse's 1.5em (its \advance\leftmargin and -\itemindent).
        attrs["verse_margin_pt"] = to_bp(self.em_sp("1.5"))
        attrs["label_sep_pt"] = to_bp(self.label_sep_sp())
        for name in ("paragraph_indent_pt", "paragraph_skip_pt"):
            if attrs[name] < 0:
                attrs[name] = 0.0
        # What TeX's page builder breaks the pages by: the glue's stretch
        # (\\parskip's as the preamble sets it, else the class's;
        # \\skip\\footins's the class's), the line penalties (latex.ltx's
        # unless the preamble assigns its own) and the bottom (\\flushbottom
        # when two-sided or in two columns, the classes' rule, unless the
        # preamble declares it).
        parskip_stretch = self.parskip_stretch_sp
        if parskip_stretch is None:
            parskip_stretch = metrics.glue("parskip")[1]
        _natural, foot_stretch, foot_shrink = metrics.glue("skipfootins")
        attrs["paragraph_skip_stretch_pt"] = to_bp(max(0, parskip_stretch))
        parskip_shrink = self.parskip_shrink_sp
        if parskip_shrink is None:
            parskip_shrink = metrics.glue("parskip")[2]
        attrs["paragraph_skip_shrink_pt"] = to_bp(max(0, parskip_shrink))
        attrs["footnote_skip_stretch_pt"] = to_bp(max(0, foot_stretch))
        attrs["footnote_skip_shrink_pt"] = to_bp(max(0, foot_shrink))
        for command, attr in _PAGE_PENALTIES.items():
            attrs[attr] = self.page_penalties.get(
                command, _LATEX_PAGE_PENALTIES[command])
        twocolumn = _last_option(options, ("onecolumn", "twocolumn"),
                                 "onecolumn") == "twocolumn"
        attrs["flush_bottom"] = (self.bottom == "flush" if self.bottom
                                 is not None else (twoside or twocolumn))
        # Its text states each italic correction LaTeX sets in it: its text
        # font commands' checks and its \/ (italic_correction nodes), its
        # declarations none.
        attrs["italic_corrections"] = True
        # Its lines are TeX's boxes, which its vertical material is set
        # against (latex_vertical).
        attrs["tex_line_boxes"] = True
        return attrs

    def em_sp(self, factor):
        """``factor`` (a decimal text) ems of the body font, in scaled
        points (latex_classes.body_em_ex_sp)."""
        em_ex = body_em_ex_sp(self.size_option(), "lmodern" in self.packages)
        return scale_length(scan_factor(factor), em_ex[0])

    def label_sep_sp(self):
        """\\labelsep, in scaled points: the class's (the classes do not let
        a list environment change it)."""
        return self.metrics.length("labelsep")

    def length(self, value, context):
        """``value`` -- an absolute length, or a factor of the text block's
        width, column, line or height -- in Monolith's points; None when it
        cannot be computed (:meth:`extent_sp`)."""
        sp = self.extent_sp(value, context)
        return None if sp is None else to_bp(sp)

    def extent_sp(self, value, context):
        """``value`` -- an absolute length, or a factor of the text block's
        width, column, line or height -- in scaled points, as TeX computes
        it; None when it cannot be computed (the layout is not known, or the
        line width is a list's)."""
        match = _SIZE_RE.match(value)
        if match is None:
            sp = scan_length(value)
        else:
            factor = scan_factor(match.group(1) or "1")
            page = self.layout
            base = {"textwidth": page.text_width,
                    "columnwidth": page.column_width,
                    "textheight": page.text_height}.get(match.group(2))
            if match.group(2) == "linewidth":
                if context == "figure*":
                    base = page.text_width
                elif self.list_depth == 0:
                    base = page.column_width
            if factor is None or base is None:
                return None
            sp = scale_length(factor, base)
        if sp is None or sp <= 0:
            return None
        return sp

    # -- graphics -------------------------------------------------------------

    def _graphic_lookup(self, name):
        """``(base, suffixes)`` for resolving ``\\includegraphics{name}``: the
        root file's directory, and the extensions the source's engine tries
        (only the empty suffix when the name already carries a graphics
        extension). The one home of the graphics name rule, shared by
        :meth:`graphic_member` and :meth:`graphic_candidates`."""
        engine = _XETEX_GRAPHICS if self.packages & _XETEX_PACKAGES \
            else _PDFTEX_GRAPHICS
        last = name.rsplit("/", 1)[-1]
        extension = "." + last.rsplit(".", 1)[1] if "." in last else ""
        suffixes = ("",) if extension in _GRAPHICS_EXTENSIONS else engine
        return self.package.root.rpartition("/")[0], suffixes

    def graphic_member(self, name):
        """The package member ``\\includegraphics{name}`` shows: under each
        ``\\graphicspath`` prefix in turn, the name as given when it carries a
        graphics extension, else with each extension in the order the
        source's engine tries them. ``(member, None)``;
        ``(member, PROBLEM_INCLUDE_CASE)`` for the one member that differs
        from the name only in capital letters; or ``(None, the diagnostic
        code)``."""
        base, suffixes = self._graphic_lookup(name)
        outside = False
        for prefix in self.graphics_path:
            member, problem = resolve_member(self.package.members, base,
                                             prefix + name, suffixes)
            if member is not None:
                return member, problem
            outside = outside or problem == "include_outside"
        return None, ("latex.graphics.outside" if outside
                      else "latex.graphics.missing")

    def graphic_candidates(self, name):
        """The ordered candidate member names ``\\includegraphics{name}`` could
        read, across every ``\\graphicspath`` prefix
        (:func:`~monolith_core.latex_reader.member_candidates`). The
        folder-reference probe's view of a graphic reference; it lists names
        whether or not the package holds them."""
        base, suffixes = self._graphic_lookup(name)
        names = []
        for prefix in self.graphics_path:
            names.extend(member_candidates(base, prefix + name, suffixes))
        return names

    def reference_candidates(self):
        """The candidate member names every reference in the document could
        read beside its root file -- ``\\input`` / ``\\include`` / ``\\subfile``
        includes, ``\\includegraphics`` graphics, ``\\bibliography`` /
        ``\\addbibresource`` databases, and a local ``\\documentclass`` or
        ``\\usepackage`` -- resolved by the same rules the import itself uses
        (:func:`~monolith_core.latex_reader.member_candidates`,
        :meth:`graphic_candidates`), listed whether or not the single-file
        package holds them. Deduplicated, in first-seen order, and bounded by
        ``FileReferences.MAX_FILE_REFERENCES``. The preamble is read first so
        the graphics paths and the engine's extension order are known."""
        self.preamble(self.document.preamble)
        base = self.package.root.rpartition("/")[0]
        cap = FileReferences.MAX_FILE_REFERENCES
        names = []

        def add(items):
            for item in items:
                if len(names) < cap:
                    names.append(item)

        def each_name(text):
            for one in text.split(","):
                one = one.strip()
                if one:
                    yield one

        def visit(node):
            if len(names) >= cap:
                return
            if node.kind == COMMAND:
                nm = node.name
                if nm in ("input", "include", "subfile") \
                        and node.arg(0) is not None:
                    add(member_candidates(base, self.plain_raw(node.arg(0)),
                                          (".tex", "")))
                elif nm == "includegraphics" and node.arg(2) is not None:
                    add(self.graphic_candidates(self.plain_raw(node.arg(2))))
                elif nm == "bibliography" and node.arg(0) is not None:
                    for one in each_name(self.plain_raw(node.arg(0))):
                        target = one if one.endswith(".bib") else one + ".bib"
                        add(member_candidates(base, target, ("",)))
                elif nm == "addbibresource" and node.args \
                        and node.args[-1][1] is not None:
                    for one in each_name(self.plain_raw(node.args[-1][1])):
                        target = one if one.endswith(".bib") else one + ".bib"
                        add(member_candidates(base, target, ("",)))
                elif nm == "documentclass" and node.arg(1) is not None:
                    add(member_candidates(base, self.plain_raw(node.arg(1)),
                                          (".cls",)))
                elif nm in ("usepackage", "RequirePackage") \
                        and node.arg(1) is not None:
                    for one in each_name(self.plain_raw(node.arg(1))):
                        add(member_candidates(base, one, (".sty",)))
            for _kind, group in node.args:
                if group is not None:
                    visit(group)
            for child in node.children:
                visit(child)

        for node in list(self.document.preamble) \
                + list(self.document.body or []):
            visit(node)
        seen = set()
        ordered = []
        for name in names:
            if name not in seen:
                seen.add(name)
                ordered.append(name)
        return ordered

    def dependency_components(self):
        """The external TeX components this document declares it needs -- its
        document class, the packages it loads and its bibliography style -- as
        ``(name, kind, local)`` triples (the names a TeX distribution is
        searched for: ``article.cls``, ``siunitx.sty``, ``plain.bst``), each
        ``local`` when the project itself supplies that file (a ``.cls`` /
        ``.sty`` / ``.bst`` member sits in the package, so the distribution
        need not provide it). The preamble must have been read first
        (:meth:`preamble`), which names the class, the packages and the style.
        Deterministic: read from the source alone, naming no path on this
        machine, each component once in a stable order (the class, then the
        packages in name order, then the style)."""
        local = set()
        for member in self.package.members:
            base = member.rsplit("/", 1)[-1]
            extension = ("." + base.rsplit(".", 1)[1].lower()) \
                if "." in base else ""
            if extension in (".cls", ".sty", ".bst"):
                local.add(base)
        components = []
        seen = set()

        def add(name, kind):
            if name and name not in seen:
                seen.add(name)
                components.append((name, kind, name in local))

        if self.document_class:
            add(self.document_class + ".cls", "class")
        for package in sorted(self.packages):
            add(package + ".sty", "package")
        if self.bib_style:
            add(self.bib_style + ".bst", "bibstyle")
        return components

    def image(self, node, context):
        """The IR ``image`` of ``\\includegraphics``, or ``(code, params)``
        when it cannot be one (the file is missing, or in a format Monolith
        does not read). ``context`` is where it stands: ``inline``,
        ``figure`` or ``figure*``."""
        if node.arg(0) is not None and node.arg(1) is not None:
            return "latex.graphics.bounding_box", {}
        name_group = node.arg(2)
        if name_group is None:
            return "latex.command.unregistered", {"command": node.name}
        name = self.plain_raw(name_group)
        member, problem = self.graphic_member(name)
        if member is None:
            return problem, {"file": name}
        self.note_case(problem, node, name)
        extension = "." + member.rsplit(".", 1)[-1].lower() \
            if "." in member.rsplit("/", 1)[-1] else ""
        if extension not in _INGESTIBLE_GRAPHICS:
            return "latex.graphics.format_unsupported", {"file": member}
        data = self.package.read(member)
        attrs = {"asset_id": AssetId.from_bytes(data), "media_ref": member}
        options = key_values(self.plain_raw(node.arg(0))) \
            if node.arg(0) is not None else []
        dropped = []
        sizing = []
        page = 1
        for key, value in options:
            if key == "page":
                if value is not None and value.strip().isdigit() \
                        and int(value) >= 1:
                    page = int(value)
                    attrs["page"] = page
                else:
                    dropped.append(key)
            elif key in GRAPHIC_SIZE_KEYS:
                sizing.append((key, value))
            else:
                dropped.append(key)
        natural = _graphic_natural_size(data, page, self.limits)
        if natural is None:
            # Its size cannot be read from the file: the picture keeps the
            # size Monolith reads it at.
            dropped.extend(key for key, _value in sizing)
        else:
            orientation, size = natural
            width, height, rotation, unread, problem = graphic_geometry(
                size, sizing, lambda value: self.extent_sp(value, context))
            dropped.extend(unread)
            if problem is not None:
                dropped.append("angle")
            attrs["width_pt"] = width
            attrs["height_pt"] = height
            if rotation % 360.0:
                attrs["rotation"] = -rotation
            if orientation != 1:
                # pdfTeX places the raster as stored.
                attrs["orientation"] = 1
        image = IRNode(node_id=self.new_id("img"), kind="image",
                       disposition="approximated" if dropped else "exact",
                       location=self.location(node), attrs=attrs)
        if dropped:
            self.diag("latex.graphics.option_not_kept", node,
                      node_id=image.node_id, options=",".join(dropped))
        return image

    # -- floats and tables ----------------------------------------------------

    def float_parts(self, node):
        """A float's pieces -- its graphics, captions, labels and tabulars,
        and anything else it holds (``others``) -- looking through groups,
        author macros' expansions and ``center``; and ``align``, the paragraph
        alignment in force at its first graphic or tabular: a float's box is
        set justified (``\\@parboxrestore``) until an alignment declaration
        or a ``center`` environment sets another, within its group."""
        parts = {"graphics": [], "captions": [], "labels": [],
                 "tabulars": [], "others": [], "align": None}
        aligns = [_BODY_ALIGN]

        def first_piece():
            if parts["align"] is None:
                parts["align"] = aligns[-1]

        pending = list(node.children)
        while pending:
            child = pending.pop(0)
            if isinstance(child, _Scope):
                if child.opens:
                    aligns.append(child.align or aligns[-1])
                else:
                    aligns.pop()
                continue
            if child.kind in (SPACE, PAR, COMMENT):
                continue
            if child.kind == EXPANDED:
                pending[0:0] = list(child.children)
            elif child.kind == GROUP or (
                    child.kind == ENVIRONMENT and child.name == "center"):
                pending[0:0] = ([_Scope(True, _ALIGNMENTS.get(child.name)
                                        if child.kind == ENVIRONMENT
                                        else None)]
                                + list(child.children) + [_Scope(False)])
            elif child.kind == COMMAND and child.name in _ALIGN_DECLARATIONS \
                    and _bare(child):
                aligns[-1] = _ALIGN_DECLARATIONS[child.name]
            elif child.kind == COMMAND and child.name == "includegraphics":
                first_piece()
                parts["graphics"].append(child)
            elif child.kind == COMMAND and child.name == "caption":
                parts["captions"].append(child)
            elif child.kind == COMMAND and child.name == "label":
                parts["labels"].append(child)
            elif child.kind == COMMAND and (child.name in _FLOAT_SPACING
                                            or child.name in _FORMATTING):
                continue
            elif child.kind == ENVIRONMENT and child.name in _TABULARS:
                first_piece()
                parts["tabulars"].append(child)
            else:
                parts["others"].append(child)
        if parts["align"] is None:
            parts["align"] = aligns[-1]
        return parts

    def caption_and_label(self, parts):
        """The IR ``caption`` and ``label`` children of a float. A caption
        is centred: LaTeX's ``\\@makecaption`` centres one that fits on its
        line; one longer it sets as a paragraph of the float, in the float's
        alignment -- the same unless that is not centred (then reported)."""
        out = []
        for command in parts["captions"]:
            text = command.arg(1)
            if command.arg(0) is not None:
                self.diag("latex.caption.short_dropped", command,
                          severity="info")
            if parts["align"] != "center":
                self.diag("latex.caption.centred", command, severity="info")
            with self.off_page():
                inline = _trim(self.inline(text.children,
                                           self.new_style())) \
                    if text is not None else []
            number = self.numbering.caption(command)
            if number:
                # The classes' caption: "Figure 3: text".
                inline = [self.number_span(number + ": ", command)] + inline
            out.append(IRNode(node_id=self.new_id("cap"), kind="caption",
                              location=self.location(command),
                              attrs={"align": "center"},
                              children=tuple(inline)))
        for command in parts["labels"]:
            if command.arg(0) is None:
                continue
            name = self.plain_raw(command.arg(0))
            node_id = self.labels.get(name)
            if node_id is not None and node_id not in self.placed:
                self.placed.add(node_id)
                out.append(IRNode(node_id=node_id, kind="label",
                                  location=self.location(command),
                                  attrs={"name": name}))
        return out

    def figure(self, node):
        """A ``figure`` float as its pictures, caption and label -- or, when
        it holds anything else or a picture Monolith cannot show, its exact
        source."""
        parts = self.float_parts(node)
        if parts["others"] or parts["tabulars"] or not parts["graphics"] \
                or len(parts["captions"]) > 1 or len(parts["labels"]) > 1:
            return self.raw_block(node, "latex.figure.kept_raw")
        images = []
        for command in parts["graphics"]:
            image = self.image(command, node.name)
            if isinstance(image, tuple):
                code, params = image
                return self.raw_block(node, code, **params)
            images.append(image)
        if node.arg(0) is not None:
            self.diag("latex.float.placement_dropped", node, severity="info")
        return IRNode(node_id=self.new_id("fig"), kind="figure",
                      location=self.location(node),
                      attrs={"align": parts["align"]},
                      children=tuple(images + self.caption_and_label(parts)))

    def table_float(self, node):
        """A ``table`` float as its one tabular with its caption and label --
        or its exact source when it holds anything else."""
        parts = self.float_parts(node)
        if parts["others"] or parts["graphics"] \
                or len(parts["tabulars"]) != 1 or len(parts["captions"]) > 1 \
                or len(parts["labels"]) > 1:
            return self.raw_block(node, "latex.table.kept_raw")
        if node.arg(0) is not None:
            self.diag("latex.float.placement_dropped", node, severity="info")
        return self.table(parts["tabulars"][0], whole=node, parts=parts)

    def table(self, node, whole=None, parts=None, style=None):
        """A tabular as an IR ``table``: its columns from its column
        specification, its rows at ``\\\\``, its cells at ``&``,
        ``\\multicolumn`` and ``\\multirow`` as spans (the cells a row span
        covers, which LaTeX writes empty, left out), booktabs' header rows --
        those between ``\\toprule`` and the first ``\\midrule`` -- as header
        rows, its rules reported. Its exact source (``whole``: the float
        around it) when its specification or structure is not one this
        reads, or when a cell holds a construct kept as written: a table's
        cells hold text, so that construct would be lost from its cell; the
        whole table kept renders as its author wrote it (the conversion
        undone, as :meth:`converted_cleanly`'s callers undo one). Aligned
        as the float around it sets it (``parts``), else as the paragraph
        alignment in force where it stands (``style``, which its cells begin
        in; a fresh style when None)."""
        if style is None:
            style = self.new_style()
        kept = whole if whole is not None else node
        align = parts["align"] if parts is not None else style.align
        # A whole float kept is a box of the float's width, aligned within.
        kept_align = None if whole is not None else align
        spec = node.arg(_TABULARS[node.name])
        columns = _columns(self.plain_raw(spec)) if spec is not None else None
        if not columns:
            return self.raw_block(kept, "latex.table.column_spec",
                                  align=kept_align)
        checkpoint = self.checkpoint()
        rows, row, cell = [], [], []
        header_rows = None
        toprule = rules = False
        for child in node.children:
            if child.kind == COMMAND and child.name in ("\\",
                                                        "tabularnewline"):
                row.append(cell)
                rows.append(row)
                row, cell = [], []
            elif child.kind == SPECIAL and child.name == "&":
                row.append(cell)
                cell = []
            elif child.kind == COMMAND and child.name in _RULES:
                rules = True
                if child.name == "toprule":
                    toprule = True
                elif child.name == "midrule" and toprule \
                        and header_rows is None:
                    header_rows = len(rows)
            elif child.kind == COMMAND and child.name == "endhead":
                header_rows = len(rows)
            elif child.kind == COMMAND and child.name in _LONGTABLE_PARTS:
                return self.raw_block(kept, "latex.table.longtable_parts",
                                      align=kept_align)
            else:
                cell.append(child)
        if row or any(n.kind not in (SPACE, PAR, COMMENT) for n in cell):
            row.append(cell)
            rows.append(row)
        extra = self.caption_and_label(parts) if parts is not None else []
        ir_rows = []
        covered = {}
        for cells in rows:
            ir_cells = []
            column = 0
            for content in cells:
                empty = not any(n.kind not in (SPACE, PAR, COMMENT)
                                for n in content)
                if covered.get(column, 0) > 0 and empty:
                    covered[column] -= 1
                    column += 1
                    continue
                cell_node, width, height = self.cell(content, style)
                for spanned in range(column, column + width):
                    if height > 1:
                        covered[spanned] = height - 1
                ir_cells.append(cell_node)
                column += width
            ir_rows.append(IRNode(node_id=self.new_id("tr"), kind="table_row",
                                  children=tuple(ir_cells)))
        if rules:
            self.diag("latex.table.rules_dropped", node, severity="info")
        attrs = {"columns": columns, "align": align}
        if header_rows:
            attrs["header_rows"] = header_rows
        table = IRNode(node_id=self.new_id("tbl"), kind="table",
                       location=self.location(kept), attrs=attrs,
                       children=tuple(extra + ir_rows))
        if any(sub.kind in ("raw_inline", "raw_block")
               for row_node in ir_rows
               for sub, _depth in row_node.iter_nodes()):
            self.restore(checkpoint)
            return self.raw_block(kept, "latex.table.kept_raw",
                                  align=kept_align)
        # A native table holds text cells on a plain grid: a cell spanning
        # columns or rows, or one holding anything but plain text (math,
        # formatting, a size of its own, a line break), would be flattened
        # -- the whole table is kept, as LaTeX sets it.
        if any(cell.attr("col_span") or cell.attr("row_span")
               for row_node in ir_rows for cell in row_node.children):
            self.restore(checkpoint)
            return self.raw_block(kept, "latex.table.kept_spans",
                                  align=kept_align)
        if not all(_plain_text_cell(cell)
                   for row_node in ir_rows for cell in row_node.children):
            self.restore(checkpoint)
            return self.raw_block(kept, "latex.table.kept_formatted",
                                  align=kept_align)
        return table

    def cell(self, content, style):
        """``(table_cell, column span, row span)`` of a cell's nodes; a cell
        is a group, beginning in ``style``, the style in force at its
        table."""
        def meaningful(nodes):
            return [n for n in nodes if n.kind not in (SPACE, PAR, COMMENT)]
        width = height = 1
        kept = meaningful(content)
        if len(kept) == 1 and kept[0].kind == COMMAND \
                and kept[0].name == "multicolumn" \
                and kept[0].arg(2) is not None:
            count = self.plain_raw(kept[0].arg(0))
            width = int(count) if count.isdigit() and int(count) > 0 else 1
            content = kept[0].arg(2).children
            kept = meaningful(content)
        if len(kept) == 1 and kept[0].kind == COMMAND \
                and kept[0].name == "multirow" \
                and kept[0].arg(5) is not None:
            count = self.plain_raw(kept[0].arg(1))
            height = int(count) if count.isdigit() and int(count) > 0 else 1
            content = kept[0].arg(5).children
        attrs = {}
        if width > 1:
            attrs["col_span"] = width
        if height > 1:
            attrs["row_span"] = height
        with self.stream(indenting=False), self.off_page():
            blocks = self.blocks(content, style.copy())
        return (IRNode(node_id=self.new_id("td"), kind="table_cell",
                       attrs=attrs, children=tuple(blocks)),
                width, height)

    # -- bibliography databases -----------------------------------------------

    def read_databases(self, node, names):
        """Each named ``.bib`` database, as it resolves in the package: its
        entries as bibliography records, their values as text."""
        base = self.package.root.rpartition("/")[0]
        for name in names:
            target = name if name.endswith(".bib") else name + ".bib"
            member, problem = resolve_member(self.package.members, base,
                                             target, ("",))
            if member is None:
                self.diag("latex.bibliography.database_missing", node,
                          file=name)
                continue
            self.note_case(problem, node, target)
            data = self.package.read(member)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = data.decode("latin-1")
                self.diag("latex.file.encoding", severity="info",
                          path=member, encoding="latin-1")
            # The database as BibTeX reads it, for the reference list.
            self.databases.append((name, text))
            database = read_bib(text, self.bib_style)
            for code, offset, detail in database.problems:
                if len(self.diagnostics) < self.limits.max_diagnostics:
                    self.diagnostics.append(ImportDiagnostic(
                        code="latex.bibliography." + code, severity="warning",
                        params={"detail": detail},
                        location=SourceSpan(part=member, start=offset,
                                            end=offset, unit="char")))
            for entry in database.entries:
                fields = {field: self.bib_text(member, entry, value)
                          for field, value in entry.fields.items()}
                self.records.append(IRNode(
                    node_id=self.new_id("bib"), kind="bibliography_record",
                    location=SourceSpan(part=member, start=entry.offset,
                                        end=entry.offset, unit="char"),
                    attrs={"key": entry.key, "entry_type": entry.entry_type,
                           "fields": fields, "database": name}))
            self.diag("latex.bibliography.read", node, severity="info",
                      file=member, entries=len(database.entries))

    def esphack(self, out):
        """LaTeX's \\@bsphack / \\@esphack around a construct that sets
        nothing (a \\label, a \\nocite), just appended to ``out``: when glue
        stood before it -- past what sets nothing -- the spaces after it are
        ignored, so it leaves one space where its two sides meet."""
        for previous in reversed(out[:-1]):
            if _sets_nothing(previous):
                continue
            if previous.node_id in self.glue:
                self.ignoring_spaces = True
            return

    def note_source(self, group):
        """A citation note's LaTeX: the optional argument's text, exactly --
        its spaces kept, as TeX keeps them in a delimited argument -- one
        pair of braces around the whole of it removed."""
        text = self.document.sources[group.part][group.start:group.end]
        if group.name == "[" and text.startswith("[") and text.endswith("]"):
            text = text[1:-1]
        return _unbraced_argument(text)

    def citation(self, node, name, out):
        """A citation command: a ``citation`` node of its keys (the key
        list's items, their spaces trimmed, as \\@citex trims them), its
        command -- natbib's under natbib; LaTeX's \\cite for a command the
        document does not define as natbib does (biblatex's, natbib's
        without natbib), reported --, its star and its notes as LaTeX:
        natbib's one optional argument its postnote, two its prenote and
        postnote; LaTeX's own \\cite takes one, its postnote (one it cannot
        take is kept as written).  A \\nocite sets nothing
        (:meth:`esphack`)."""
        keys = [key.strip() for key in
                self.plain_raw(node.args[-1][1]).split(",") if key.strip()]
        if not keys:
            out.append(self.raw_inline(node, "latex.citation.empty",
                                       standalone=False))
            return
        natbib = "natbib" in self.packages
        optional = [argument for kind, argument in node.args
                    if kind == "[" and argument is not None]
        command = name
        disposition = "exact"
        if name in _BIBLATEX_CITATIONS or (name in _NATBIB_CITATIONS
                                           and not natbib):
            self.diag("latex.citation.command_as_cite", node, command=name)
            command = "cite"
            disposition = "approximated"
        attrs = {"keys": keys, "command": command}
        if command == "nocite":
            pass
        elif natbib:
            if node.star and command not in _NATBIB_STARRED:
                out.append(self.raw_inline(node, "latex.citation.unreadable",
                                           standalone=False, command=name))
                return
            if node.star:
                attrs["star"] = True
            if len(optional) == 1:
                attrs["postnote"] = self.note_source(optional[0])
            elif len(optional) == 2:
                attrs["prenote"] = self.note_source(optional[0])
                attrs["postnote"] = self.note_source(optional[1])
        elif disposition == "approximated":
            # As LaTeX's \\cite: its one note after the labels, a note
            # before them the text before the citation.
            if len(optional) == 1:
                attrs["postnote"] = self.note_source(optional[0])
            elif len(optional) == 2:
                attrs["prefix"] = self.plain(optional[0])
                attrs["postnote"] = self.note_source(optional[1])
        else:
            if node.star or len(optional) > 1:
                # LaTeX's own \\cite takes no star and one note.
                out.append(self.raw_inline(node, "latex.citation.unreadable",
                                           standalone=False, command=name))
                return
            if optional:
                attrs["postnote"] = self.note_source(optional[0])
        out.append(IRNode(node_id=self.new_id("c"), kind="citation",
                          disposition=disposition,
                          location=self.location(node), attrs=attrs))
        if command == "nocite":
            self.esphack(out)

    def bib_text(self, member, entry, value):
        """A database value's LaTeX as text, read as the document's own."""
        part = "%s#%s" % (member, entry.key)
        nodes, _problems = read_fragment(value, part, self.limits)
        self.document.sources[part] = value
        group = Node(GROUP, member, entry.offset, entry.offset, 1, 1,
                     children=nodes)
        return self.plain(group)

    # -- inline ---------------------------------------------------------------

    def inline(self, nodes, style):
        """Inline IR nodes for ``nodes`` under ``style``: text merged into
        spans, one per run of equal style, without what TeX discards after a
        forced line break (:meth:`discard_after_breaks`)."""
        out = []
        style = style.copy()
        for node in nodes:
            self.inline_node(node, style, out)
        return _merge(self.discard_after_breaks(out), self.alone)

    def italic_correction(self, node, checked):
        """The italic correction LaTeX sets where ``node`` stands, as an
        ``italic_correction`` IR node: ``\\/`` (``checked`` False), or a
        text font command's \\maybe@ic (``checked``: none before a member
        of \\nocorrlist), which corrects the character before it."""
        return IRNode(node_id=self.new_id("ic"), kind="italic_correction",
                      location=self.location(node),
                      attrs={"checked": True} if checked else {})

    def url_command(self, node):
        """Whether the command ``node`` (one of _URL_COMMANDS, its argument
        given) is url.sty's: \\url always (url.sty's, or hyperref's);
        \\nolinkurl hyperref's, when hyperref is loaded; \\path url.sty's
        when url.sty is (TikZ's \\path is a picture's own, installed in a
        tikzpicture only), with its one braced argument -- the reader takes
        any command's attached groups for an unregistered one's, as it reads
        TikZ's ``\\path[draw]``."""
        if node.name == "nolinkurl":
            return "hyperref" in self.packages
        if node.name == "path":
            return (self.url_loaded and len(node.args) == 1
                    and node.args[0][0] == "{")
        return True

    def url(self, node, command, raw, style, out):
        """A URL url.sty sets -- \\url, \\path, hyperref's \\nolinkurl
        (``command``) whose argument's source is ``raw`` -- appended to
        ``out``: its characters as the command reads them
        (:func:`url_characters`: hyperref's \\url and \\nolinkurl through
        \\hyper@normalise; read as tokens already where it stands in an
        argument or an expansion, :attr:`tokenized_urls`) in url.sty's
        \\UrlFont -- the family the \\urlstyle in force selects (\\path's
        own: tt), the series and shape in force kept -- as spans of the
        URL's text, each its own node (never merged): the first beginning
        its formula, a line end of the source (\\Url@space's penalty, no
        ``obeyspaces``) ending one and the next continuing it.  A line end
        before any character is a penalty at the formula's start, which
        sets nothing unless url.sty's ``spaces`` option makes it a place a
        line may break: then the first span's (``url_line_start``).  Under
        xurl, its \\UrlBreaks and \\Urlmuskip (``url_xurl``,
        url_breaks); in a face other than the typewriter's, whose letters
        TeX's make_ord ligates and kerns across xurl's breaks (lmtt's carry
        no kern and no ligature of a letter or digit), reported."""
        inner = style.copy()
        family = _URL_STYLES["tt" if command == "path" else style.url]
        if family is not None:
            self.apply_font(inner, "family", family)
        hyperref = command != "path" and "hyperref" in self.packages
        items = url_characters(raw, hyperref,
                               id(node) in self.tokenized_urls,
                               "obeyspaces" in self.url_options)
        attrs = {}
        if "hyphens" in self.url_options:
            attrs["url_hyphens"] = True
        if "spaces" in self.url_options:
            attrs["url_spaces"] = True
        disposition = "exact"
        if "xurl" in self.packages:
            attrs["url_xurl"] = True
            if inner.family != MONO:
                self.diag("latex.url.approximated", node,
                          reason="xurl_face")
                disposition = "approximated"
        typed = "".join(item for item in items if item is not None)
        if _url_bytes_differ(typed, self.document.encodings.get(
                self.location(node).part, "utf-8")):
            self.diag("latex.url.approximated", node, reason="non_ascii")
            disposition = "approximated"
        if self.text_encoding == "OT1" and set(typed) & (
                _URL_OT1_TT_SPECIALS if inner.family == MONO
                else _URL_OT1_SPECIALS):
            self.diag("latex.url.approximated", node, reason="ot1_specials")
            disposition = "approximated"
        if hyperref and not _escaped_braces_paired(raw):
            # hyperref reads the argument with the backslash an escape: an
            # unpaired \{ or \} moves the brace that ends it from the one
            # url.sty's reading (latex_validate) ends it at.
            self.diag("latex.url.approximated", node, reason="escaped_brace")
            disposition = "approximated"
        text = []
        first = True
        # A line end before the first character: \Url@space's penalty at
        # the formula's start (a place a line may break only under the
        # ``spaces`` option: it sets nothing otherwise).
        line_start = False
        for item in items:
            if item is not None:
                text.append(item)
                continue
            if not text:
                if first and "spaces" in self.url_options:
                    line_start = True
                continue
            span = self.span("".join(text), inner, node, out, disposition,
                             url_attrs=self.url_attrs(
                                 attrs, first, line_start, line_end=True))
            self.alone.add(span.node_id)
            first = False
            line_start = False
            text = []
        if text:
            span = self.span("".join(text), inner, node, out, disposition,
                             url_attrs=self.url_attrs(attrs, first,
                                                      line_start))
            self.alone.add(span.node_id)
        if command == "url":
            self.diag("latex.link.as_text", node, severity="info")

    @staticmethod
    def url_attrs(attrs, first, line_start, line_end=False):
        """The URL attributes of a span of a URL's text (:meth:`url`):
        ``attrs`` (url.sty's options in force), whether it begins its
        formula (``url``), whether a line end of the source stands before
        its first character (``url_line_start``: its formula's first span
        only) and after its last (``url_line_end``)."""
        out = dict(attrs, url="first" if first else "continued")
        if first and line_start:
            out["url_line_start"] = True
        if line_end:
            out["url_line_end"] = True
        return out

    def span(self, text, style, node, out, disposition="exact",
             url_attrs=None):
        """Append a span of ``text`` in ``style`` to ``out``, located at
        ``node``; the span, or None for no text. Its font is the one NFSS
        sets for the style (:meth:`font_attrs`), its size the style's
        (:meth:`size_pt`), its colour the style's; ``url_attrs`` the URL
        attributes of a URL's text (:meth:`url`)."""
        if not text:
            return None
        attrs = {"text": text}
        if url_attrs is not None:
            attrs.update(url_attrs)
        font, exact = self.font_attrs(style, node)
        attrs.update(font)
        size = self.size_pt(style, node)
        if size is not None:
            attrs["size_pt"] = size
        if style.color is not None:
            attrs["color"] = style.color
        if style.underline:
            attrs["underline"] = True
        if style.script:
            attrs["script"] = style.script
        if not exact and disposition == "exact":
            disposition = "approximated"
        span = IRNode(node_id=self.new_id("r"), kind="span",
                      disposition=disposition, location=self.location(node),
                      attrs=attrs)
        out.append(span)
        return span

    # -- the font -------------------------------------------------------------

    def new_style(self, base="normalsize", **values):
        """A fresh text style in the document's normal font (its
        \\familydefault, medium, upright), its size ``base`` -- the size the
        text's container sets (\\normalsize in the body, \\footnotesize in a
        footnote)."""
        return _Style(family=self.family_default, base=base,
                      url=self.url_style, **values)

    def url_style_named(self, node, current):
        """The \\urlstyle ``node`` names (:data:`_URL_STYLES`), else
        ``current``: url.sty's \\urlstyle calls \\url@<name>style -- its
        argument as written, spaces and all -- which a name it does not
        define leaves \\relax: nothing changes (reported)."""
        group = node.arg(0)
        name = _unbraced_argument(
            self.document.sources[group.part][group.start:group.end])
        if name in _URL_STYLES:
            return name
        self.diag("latex.text.declaration_dropped", node, severity="info",
                  command="urlstyle")
        return current

    def slanted(self, style):
        """Whether the font NFSS sets for ``style`` is slanted
        (\\fontdimen1 > 0): an italic or slanted declaration, the small
        capitals' slanted one."""
        return declaration_of(style.family, style.series, style.shape)[2] \
            in ("it", "sl", "scsl", "scit")

    def apply_font(self, style, kind, value):
        """``style`` with the NFSS value a font command or declaration names
        (:data:`_FONT_SWITCHES`) set, as ``\\selectfont`` sets it: a family or
        a series replaced, a shape merged with the one in force
        (``lm_text_faces.merge_shape``); \\normalfont the document's family,
        medium, upright; \\em upright in a slanted font, else italic."""
        if kind == "normal":
            style.family, style.series, style.shape = (
                self.family_default, MEDIUM_SERIES, "n")
        elif kind == "family":
            style.family = _FAMILY_NAMES[value]
        elif kind == "series":
            style.series = _SERIES_NAMES[value]
        elif kind == "shape":
            style.shape = merge_shape(style.family, style.series,
                                      style.shape, value)
        elif kind == "em":
            style.shape = merge_shape(style.family, style.series, style.shape,
                                      "up" if self.slanted(style) else "it")

    def font_attrs(self, style, node):
        """``(attrs, exact)``: the span attributes -- ``bold``, ``shape``,
        ``family`` -- whose glyph Monolith sets in the font NFSS sets for
        ``style`` (``lm_text_faces``: the same declaration, so the same font
        at every size), and whether one does. The style's own boldness and
        shape are tried first, so a span keeps what its source asked for
        whenever that sets the same font (bold small capitals, which Latin
        Modern sets as bold upright, stay small capitals). Where no glyph
        sets the same font -- a series or shape Monolith has no glyph for
        (the demi \\fontseries{b}, \\fontshape{ui}) -- the nearest is taken,
        approximated and reported once."""
        source = declaration_of(style.family, style.series, style.shape)
        own_bold = style.series in _BOLD_SERIES
        own_shape = GLYPH_SHAPE_OF_CODE.get(style.shape)
        candidates = [(own_bold, own_shape)] + [
            (bold, shape) for bold in (own_bold, not own_bold)
            for shape in SHAPE_CODES if (bold, shape) != (own_bold, own_shape)]
        chosen = None
        for bold, shape in candidates:
            series = BOLD_SERIES if bold else MEDIUM_SERIES
            merged = merge_shape(style.family, series, "n",
                                 SHAPE_CODES[shape])
            if declaration_of(style.family, series, merged) == source:
                chosen = (bold, shape)
                break
        exact = chosen is not None
        if chosen is None:
            chosen = (own_bold, own_shape)
            key = ("font", style.family, style.series, style.shape)
            if key not in self.font_reported:
                self.font_reported.add(key)
                self.diag("latex.text.font_approximated", node,
                          font="%s/%s/%s" % (style.family, style.series,
                                             style.shape))
        bold, shape = chosen
        attrs = {}
        if bold:
            attrs["bold"] = True
        if shape is not None:
            attrs["shape"] = shape
        if style.family == SANS:
            attrs["family"] = "sans"
        elif style.family == MONO:
            attrs["family"] = "mono"
        return attrs, exact

    def size_sp(self, size):
        """``(size, baselineskip)`` scaled points of a style size -- a size
        switch's name (the class's ``\\@setfontsize``), or the pair
        ``\\fontsize`` gave -- or None when the class's sizes are not known."""
        if isinstance(size, tuple):
            return size
        if self.metrics is None:
            return None
        return self.metrics.size(size)

    def size_pt(self, style, node):
        """The size, in Monolith's points, a span in ``style`` is set at when
        it is not its container's own size (``style.base``); None when it is,
        or when the class's sizes are not known (reported once). A size set
        with \\fontsize whose \\baselineskip is not the class's for that size
        is reported outside the page's own text, where its paragraph's
        \\baselineskip is not stated (:meth:`paragraph_skip`): a line takes
        the class's leading there."""
        size = style.size if style.size is not None else style.base
        sized = self.size_sp(size)
        if sized is None:
            key = ("size", size)
            if key not in self.font_reported:
                self.font_reported.add(key)
                self.diag("latex.text.size_unknown_class", node,
                          severity="info", size=str(size),
                          document_class=self.document_class or "")
            return None
        if isinstance(size, tuple) and not self.vertical_active():
            # Outside the page's own text (a note, a cell) a paragraph's
            # \\baselineskip is not stated (paragraph_skip): a line takes
            # the class's leading.
            listed = [skip for _name, at, skip in self.metrics.sizes()
                      if at == size[0]] if self.metrics is not None else []
            if size[1] not in listed:
                key = ("leading", size)
                if key not in self.font_reported:
                    self.font_reported.add(key)
                    self.diag("latex.text.leading_not_kept", node,
                              size="%.5f" % (size[0] / 65536.0),
                              baselineskip="%.5f" % (size[1] / 65536.0))
        base = self.size_sp(style.base)
        if base is not None and sized[0] == base[0]:
            return None
        return to_bp(sized[0])

    def glue_span(self, text, style, node, out, disposition="exact",
                  glue=True, discardable=True):
        """A span that is TeX's glue (``glue``) or a kern: what TeX discards
        after a forced line break (``discardable``: all but ``\\hspace*``'s),
        and -- glue -- the last of which a paragraph's ``\\par`` removes."""
        span = self.span(text, style, node, out, disposition)
        if discardable:
            self.discardable.add(span.node_id)
        if glue:
            self.glue.add(span.node_id)
        return span

    def discard_after_breaks(self, nodes):
        """``nodes`` (inline IR, not yet merged) without what TeX discards
        after a forced line break: the glue and kerns (:attr:`discardable`)
        up to the next box, looking past labels, which set nothing."""
        out = []
        discarding = False
        for node in nodes:
            if node.kind == "break" and node.attr("kind") == "line":
                discarding = True
            elif discarding and not _sets_nothing(node):
                if node.node_id in self.discardable:
                    self.forget(node)
                    continue
                discarding = False
            out.append(node)
        return out

    def drop_final_glue(self, nodes):
        """``nodes`` (a paragraph's inline IR, not yet merged) without its
        last node when that is glue (:attr:`glue`), looking past labels: TeX's
        ``\\par`` removes a paragraph's final glue."""
        for index in range(len(nodes) - 1, -1, -1):
            if _sets_nothing(nodes[index]):
                continue
            if nodes[index].node_id in self.glue:
                self.forget(nodes[index])
                return nodes[:index] + nodes[index + 1:]
            break
        return nodes

    def forget(self, node):
        """Forget the inline node ``node``, not placed: the diagnostics that
        name it go with it."""
        self.diagnostics[:] = [diag for diag in self.diagnostics
                               if diag.node_id != node.node_id]

    def em_space(self, share, style, node, out, command, glue,
                 discardable=True):
        """A horizontal space ``share`` of an em wide (``"1"``, ``".16667"``,
        signed): the em-share fixed spaces making it (``fixed_spaces``), in
        the style in force, so they are set in its font, as TeX sets
        ``<share>em`` -- a share that is not a whole number of twelfths of at
        least two (``\\:``, ``\\;``) the nearest, approximated and reported;
        a negative one (``\\!``), which draws its neighbours together, and a
        zero one, left out and reported. ``command`` names it; ``glue``: it
        is TeX's glue, not a kern; ``discardable``: TeX discards it after a
        forced line break."""
        text = share.strip()
        factor = scan_factor(text.lstrip("+-").strip())
        if factor is None:
            self.as_interword(style, node, out, command, "length")
            return
        em = factor[0] + factor[1] / 65536.0
        if text.startswith("-") and em:
            self.diag("latex.spacing.dropped", node, severity="info",
                      command=command, reason="negative")
            return
        if not em:
            self.diag("latex.spacing.dropped", node, severity="info",
                      command=command, reason="zero")
            return
        count, exact = twelfths(em)
        span = self.glue_span(em_share_text(count), style, node, out,
                              "exact" if exact else "approximated", glue,
                              discardable)
        self.alone.add(span.node_id)
        if exact:
            self.diag("latex.spacing.fixed", node, severity="info",
                      node_id=span.node_id, command=command)
        else:
            self.diag("latex.spacing.approximated", node,
                      node_id=span.node_id, command=command,
                      requested="%.5f" % em,
                      set="%.5f" % (count / float(TWELFTHS_PER_EM)))

    def as_interword(self, style, node, out, command, reason):
        """A horizontal space Monolith has no width for -- glue filling what
        its line leaves (``\\hfill``: ``reason`` ``"fill"``), or a length it
        cannot compute (``"length"``) -- set as an interword space, so the
        words around it stay apart; approximated, reported."""
        span = self.glue_span(" ", style, node, out, "approximated")
        self.alone.add(span.node_id)
        self.diag("latex.spacing.as_interword", node, node_id=span.node_id,
                  command=command, reason=reason)

    def length_space(self, value, style, node, out, command, glue,
                     discardable=True):
        """The horizontal space a length ``value`` makes (``\\hspace``,
        ``\\kern``): in ems, the em-share fixed spaces (:meth:`em_space`);
        an absolute one -- or a share of the text block's width -- a
        ``space`` of its width in points, which the mapping sets against
        the size of its text; infinite glue (``\\fill``, ``\\stretch``)
        or a length that cannot be computed, an interword space
        (:meth:`as_interword`); a negative or zero one, left out. Glue's
        stretch and shrink are not kept (reported). ``discardable``: TeX
        discards it after a forced line break (every such space but
        ``\\hspace*``'s); ``glue``: it is glue, not a kern."""
        value = value.strip()
        if _FILL_RE.search(value):
            self.as_interword(style, node, out, command, "fill")
            return
        natural = _GLUE_RE.split(value, 1)[0].strip()
        if natural != value:
            self.diag("latex.spacing.stretch_dropped", node, severity="info",
                      command=command)
        em = _EM_LENGTH_RE.match(natural)
        if em is not None:
            self.em_space(em.group(1) + em.group(2), style, node, out,
                          command, glue, discardable)
            return
        if natural.startswith("-"):
            self.diag("latex.spacing.dropped", node, severity="info",
                      command=command, reason="negative")
            return
        if scan_length(natural) == 0:
            self.diag("latex.spacing.dropped", node, severity="info",
                      command=command, reason="zero")
            return
        width = self.length(natural, "inline")
        if width is None:
            self.as_interword(style, node, out, command, "length")
            return
        space = IRNode(node_id=self.new_id("sp"), kind="space",
                       location=self.location(node),
                       attrs={"width_pt": width})
        out.append(space)
        if discardable:
            self.discardable.add(space.node_id)
        if glue:
            self.glue.add(space.node_id)

    def inline_node(self, node, style, out):
        kind = node.kind
        if kind == SPACE and self.ignoring_spaces:
            return
        if kind not in (SPACE, COMMENT):
            self.ignoring_spaces = False
        if kind == TEXT:
            self.span(_ligatures(node.value, style.family), style, node,
                      out)
        elif kind == SPACE:
            self.glue_span(" ", style, node, out)
        elif kind == PAR:
            self.glue_span(" ", style, node, out)
        elif kind == COMMENT:
            return
        elif kind == SPECIAL:
            if node.name == "~":
                # \nobreakspace: a penalty, then interword glue.
                self.glue_span("\u00a0", style, node, out)
            else:
                out.append(self.raw_inline(node, "latex.character.special",
                                           standalone=False,
                                           character=node.name))
        elif kind == SYMBOL:
            if node.name == "\\":
                out.append(IRNode(node_id=self.new_id("br"), kind="break",
                                  location=self.location(node),
                                  attrs={"kind": "line"}))
            elif node.name in _EM_SPACE_SYMBOLS:
                self.em_space(_EM_SPACE_SYMBOLS[node.name], style, node, out,
                              node.name, glue=False)
            elif node.name == " ":
                # A control space: interword glue.
                self.glue_span(" ", style, node, out)
            elif node.name == "/":
                # \/: the italic correction of the character before it.
                out.append(self.italic_correction(node, checked=False))
            elif node.name in _SYMBOL_TEXT:
                self.span(_SYMBOL_TEXT[node.name], style, node, out)
            else:
                out.append(self.raw_inline(node, "latex.command.unregistered",
                                           style=style, command=node.name))
        elif kind == GROUP:
            inner = style.copy()
            for child in node.children:
                self.inline_node(child, inner, out)
        elif kind == MATH:
            out.append(self.equation(node, style))
        elif kind == VERBATIM and node.name in _URL_COMMANDS:
            # url.sty's delimited form, \\url|...| (latex_validate).
            raw = self.source(node)
            match = re.fullmatch(r"\\[A-Za-z]+\s*(.)(.*)\1", raw, re.S)
            if "hyperref" not in self.packages:
                self.url(node, node.name, match.group(2), style, out)
            else:
                # hyperref's \\url reads one undelimited argument: the
                # delimiter alone is the URL, and what follows it is text.
                self.url(node, node.name, match.group(1), style, out)
                part = "%s#%d" % (node.part, node.start)
                rest = raw[match.end(1):]
                nodes, _problems = read_fragment(rest, part, self.limits)
                self.document.sources[part] = rest
                for child in nodes:
                    self.inline_node(child, style, out)
        elif kind == VERBATIM:
            text = self.inline_verbatim(node)
            if text is None:
                out.append(self.raw_inline(node, "latex.verbatim.unregistered",
                                           style=style, command=node.name))
            else:
                self.span(text, style, node, out)
                self.diag("latex.verbatim.as_text", node, severity="info")
        elif kind == INCLUDED:
            for child in node.children:
                self.inline_node(child, style, out)
        elif kind == EXPANDED:
            # An author macro's use: converted wholly, in its place, or
            # kept as written.
            checkpoint = self.checkpoint()
            inner_style = style.copy()
            converted = []
            for child in node.children:
                self.inline_node(child, inner_style, converted)
            if self.converted_cleanly(checkpoint, converted):
                out.extend(converted)
                style.assign(inner_style)
            else:
                self.restore(checkpoint)
                out.append(self.raw_inline(
                    node, "latex.macro.kept_as_written",
                    standalone=node.macro.params_read, style=style,
                    command=node.name))
        elif kind == COMMAND:
            self.inline_command(node, style, out)
        elif kind == ENVIRONMENT and node.name in _STYLE_ENVIRONMENTS:
            # A size or font switch's environment: its body, a group, in
            # the switch.
            inner = style.copy()
            self.switch(_switch_node(node), inner, out)
            for child in node.children:
                self.inline_node(child, inner, out)
        elif kind == ENVIRONMENT:
            out.append(self.raw_inline(node, "latex.environment.unregistered",
                                       style=style, environment=node.name))

    def inline_verbatim(self, node):
        raw = self.source(node)
        match = re.fullmatch(r"\\verb\*?\s*(.)(.*)\1", raw, re.S)
        if match:
            return match.group(2)
        return None

    def inline_command(self, node, style, out):
        name = node.name
        if node.macro is not None:
            # An author macro whose use is not expanded: kept as written.
            problem = node.expansion.problem if node.expansion is not None \
                else "it is not expanded here"
            out.append(self.raw_inline(node, "latex.macro.not_expanded",
                                       standalone=node.macro.params_read,
                                       style=style, command=name,
                                       reason=problem))
            return
        if name in _DEFINITIONS:
            return  # a definition: LaTeX sets nothing for it
        if node.args and node.args[0][0] in ("d", "i") \
                and node.args[0][1] is not None:
            # A direct TeX parameter assignment sets no text. The reader
            # keeps its complete source in this node; this adapter has no IR
            # counterpart for these warning and line-breaking controls, so
            # report that formatting state rather than importing its value as
            # document content or creating an empty preserved-source object.
            self.diag("latex.formatting.dropped", node, severity="info",
                      command=name)
            return
        if name in _TEXT_FONT_COMMANDS and node.arg(0) is not None:
            inner = style.copy()
            self.apply_font(inner, *_TEXT_FONT_COMMANDS[name])
            children = node.arg(0).children
            left, right = _correction_checks(children)
            # \check@icl: \maybe@ic in the command's font -- in an upright
            # one, the text before the command is corrected (unless the
            # argument opens with a member of \nocorrlist).
            if left and out and not self.slanted(inner):
                out.append(self.italic_correction(node, checked=True))
            for child in children:
                self.inline_node(child, inner, out)
            # \check@icr: \aftergroup\maybe@ic -- in the font the command
            # returns to; in an upright one, the argument's last character
            # is corrected (unless a member of \nocorrlist follows).
            if right and not self.slanted(style):
                out.append(self.italic_correction(node, checked=True))
            return
        if name == "nocorr":
            # \let\nocorr\relax: it sets nothing; a text font command reads
            # it (_correction_checks).
            return
        if name in _SCRIPT_COMMANDS and node.arg(0) is not None:
            inner = style.copy()
            inner.script = _SCRIPT_COMMANDS[name]
            for child in node.arg(0).children:
                self.inline_node(child, inner, out)
            return
        if name == "underline" and node.arg(0) is not None:
            inner = style.copy()
            inner.underline = True
            for child in node.arg(0).children:
                self.inline_node(child, inner, out)
            return
        if name in _BOX_COMMANDS and node.arg(0) is not None:
            if name == "fbox":
                self.diag("latex.text.style_dropped", node, severity="info",
                          command=name)
            inner = style.copy()
            for child in node.arg(0).children:
                self.inline_node(child, inner, out)
            return
        if name in ("textcolor", "colorbox") and node.arg(2) is not None:
            inner = style.copy()
            if name == "colorbox":
                self.diag("latex.text.color_dropped", node, severity="info")
            else:
                self.set_color(inner, node)
                self.ignoring_spaces = True
            for child in node.arg(2).children:
                self.inline_node(child, inner, out)
            return
        if name == "color" and node.arg(1) is not None:
            self.set_color(style, node)
            self.ignoring_spaces = True
            return
        if name in ("definecolor", "colorlet"):
            self.define_color(node)
            return
        if name in _FONT_VALUES and node.args \
                and node.args[-1][1] is not None:
            self.font_value(node, style)
            return
        if name in ("selectfont", "usefont"):
            if name == "usefont":
                if node.arg(3) is None:
                    out.append(self.raw_inline(
                        node, "latex.command.unregistered", standalone=False,
                        command=name))
                    return
                for index, value_name in enumerate(
                        ("fontencoding", "fontfamily", "fontseries",
                         "fontshape")):
                    self.font_value(node, style, value_name,
                                    self.plain_raw(node.arg(index)))
            self.select_font(node, style)
            return
        if _bare(node) and self.switch(node, style, out):
            return
        if name in _ALIGN_DECLARATIONS and _bare(node):
            # Applied to the paragraph it is in force at the end of; \\\\ is
            # \\@centercr after it.
            style.align = _ALIGN_DECLARATIONS[name]
            style.centercr = True
            return
        if name in _EM_SPACES and _bare(node):
            self.em_space(_EM_SPACES[name], style, node, out, name,
                          glue=name in _EM_GLUE)
            return
        if name in _FILLS and _bare(node):
            self.as_interword(style, node, out, name, "fill")
            return
        if name == "hspace" and node.arg(0) is not None:
            self.length_space(self.plain_raw(node.arg(0)), style, node, out,
                              name, glue=not node.star,
                              discardable=not node.star)
            return
        if name == "kern" and node.arg(0) is not None:
            self.length_space(self.plain_raw(node.arg(0)), style, node, out,
                              name, glue=False)
            return
        if name in _VERTICAL_COMMANDS and (
                name in ("vspace", "pagebreak", "nopagebreak") or _bare(node)):
            # In a paragraph: \\vadjust'ed below the line holding it
            # (vertical mode is blocks' to read).
            if self.vertical_active():
                self.vadjust_command(node, out)
            else:
                self.diag("latex.formatting.dropped", node, severity="info",
                          command=name)
            return
        if name in _SPACING:
            self.diag("latex.formatting.dropped", node, severity="info",
                      command=name)
            return
        if name in ("noindent", "indent") and _bare(node):
            # At a paragraph's start they decide its indent (blocks); within
            # one, \\noindent sets nothing and \\indent its indent box.
            if name == "indent":
                width = self.parindent_bp()
                if width:
                    out.append(IRNode(node_id=self.new_id("sp"), kind="space",
                                      location=self.location(node),
                                      attrs={"width_pt": width}))
            return
        if name in _FORMATTING and _bare(node):
            self.diag("latex.formatting.dropped", node, severity="info",
                      command=name)
            return
        if name in _ACCENTS and len(node.args) == 1:
            argument = node.arg(0)
            base = self.accent_base(argument)
            char = _ACCENTED.get((name, base)) if base is not None else None
            if char is None and _empty_argument(argument):
                # The accent over nothing: LaTeX sets the accent's own glyph
                # (\~{}, \^{}: latex_escape.BARE_ACCENTS).
                char = _BARE_ACCENT_CHARS.get(name)
            if char is None:
                out.append(self.raw_inline(node, "latex.accent.unsupported",
                                           style=style, accent=name))
            else:
                self.span(char, style, node, out)
            return
        if name in _NAMED and _bare(node):
            self.span(_NAMED[name], style, node, out)
            return
        if name in _LOGOS and _bare(node):
            self.span(_LOGOS[name], style, node, out)
            self.diag("latex.logo.as_text", node, severity="info",
                      command=name)
            return
        if name in ("newline", "linebreak"):
            # \newline is \@gnewline, the line ending ragged wherever it
            # stands (in a paragraph set ragged or centred too, where \\ is
            # \@centercr); \linebreak a forced break (\penalty -10000) whose
            # line is set to the full width of a justified paragraph.
            # \linebreak[n] with n below 4 forces nothing: a penalty the
            # breaker weighs, which Monolith's does not hold (reported).
            if name == "linebreak" and node.args \
                    and node.args[0][1] is not None \
                    and self.plain_raw(node.args[0][1]).strip() != "4":
                self.diag("latex.break.penalty_dropped", node,
                          severity="info", command=name)
                return
            out.append(IRNode(node_id=self.new_id("br"), kind="break",
                              location=self.location(node),
                              attrs={"kind": "line",
                                     "set": ("stretched"
                                             if name == "linebreak"
                                             else "newline")}))
            return
        if name in ("reversemarginpar", "normalmarginpar") and _bare(node):
            # The switch is read where each margin note is placed
            # (blocks: _margin_note_modes); it sets nothing itself.
            return
        if name == "marginpar" and node.arg(1) is not None:
            out.append(self._margin_note(node))
            return
        if name in ("footnote", "thanks") and self.in_title \
                and node.args and node.args[-1][1] is not None:
            out.append(self.thanks(node))
            return
        if self.store_title_part(node):
            return
        if name == "today":
            text = self.today()
            self.span(text, style, node, out)
            self.diag("latex.text.today_fixed", node, severity="info",
                      date=text)
            return
        if name == "footnotemark" and id(node) in self.footnote_pairs:
            out.append(self.paired_footnote(node))
            return
        if name == "footnotetext" and id(node) in self.paired_texts:
            return  # its note is the paired \footnotemark's
        if name in ("footnotemark", "footnotetext"):
            out.append(self.raw_inline(node, "latex.footnote.unpaired",
                                       style=style, command=name))
            return
        if name == "footnote" and node.arg(1) is not None:
            attrs = {"note": "footnote"}
            number = self.numbering.footnote_number(node)
            if number is not None:
                attrs["number"] = number
            style = self.numbering.footnote_style()
            if style is not None:
                attrs["number_style"] = style
            elif self.numbering.known:
                # \thefootnote redefined: its numbers are shown in digits.
                self.diag("latex.footnote.number_style_unknown", node)
            # A footnote's text is set \\footnotesize (\\@footnotetext).
            with self.stream(indenting=False), self.off_page():
                note = self.blocks(node.arg(1).children,
                                   self.new_style(base="footnotesize"))
            out.append(IRNode(
                node_id=self.new_id("fn"), kind="footnote",
                location=self.location(node), attrs=attrs,
                disposition="exact" if style is not None
                or not self.numbering.known else "approximated",
                children=tuple(note)))
            return
        if self.in_reference_title and name in _TITLE_DROPPED:
            return
        if name == "label" and node.arg(0) is not None:
            label = self.plain_raw(node.arg(0))
            node_id = self.labels.get(label)
            if node_id is not None and node_id not in self.placed:
                self.placed.add(node_id)
                out.append(IRNode(node_id=node_id, kind="label",
                                  location=self.location(node),
                                  attrs={"name": label}))
            self.esphack(out)
            return
        if name in _REFERENCES and node.args and node.args[-1][1] is not None:
            label = self.plain_raw(node.args[-1][1])
            required = _REFERENCE_PACKAGES.get(name)
            if required and not (self.packages & set(required)):
                # Its package is not loaded: no command of the document.
                out.append(self.raw_inline(
                    node, "latex.reference.kind_not_supported",
                    standalone=False, command=name))
                return
            if name in ("cref", "Cref") and "," in label:
                out.append(self.raw_inline(node, "latex.reference.list_kept",
                                           standalone=False, label=label))
                return
            defined = (label in self.numbering.labels
                       or label in self.labels
                       or label in self.build_labels)
            if not defined:
                # LaTeX prints an undefined reference as a bold ??
                # (\ref, \pageref, \cref, \autoref, \nameref alike).
                out.append(self.bold_unknown(node, style))
                self.diag("latex.reference.undefined", node, label=label)
                return
            spans, code = self.reference_spans(name, label, node, style)
            if spans is None:
                out.append(self.raw_inline(node, code, standalone=False,
                                           label=label))
                return
            if not spans:
                self.diag("latex.reference.name_empty" if name == "nameref"
                          else "latex.reference.number_empty", node,
                          severity="info", label=label)
                return
            node_id = self.labels.get(label)
            if node_id is None or any(span.kind != "span" for span in spans):
                # Nothing to link to, or a text a link cannot hold (a
                # title's math): the text it prints.
                out.extend(spans)
                self.diag("latex.reference.as_text", node, severity="info",
                          label=label)
                return
            reference = IRNode(node_id=self.new_id("x"),
                               kind="cross_reference",
                               location=self.location(node),
                               attrs={"target_id": node_id},
                               children=tuple(spans))
            self.references[reference.node_id] = node
            out.append(reference)
            return
        if name in _NATBIB_STYLE_COMMANDS:
            # natbib's citation style set in the text: it governs the
            # citations after it, which the document's one setting does not.
            self.diag("latex.citation.style_in_text", node, command=name)
            return
        if name == "bibliographystyle":
            # The document's style (read by collect): it sets nothing here.
            return
        if name in _CITATIONS and node.args and node.args[-1][1] is not None:
            self.citation(node, name, out)
            return
        if name == "urlstyle" and node.arg(0) is not None:
            # A declaration: the style of the \\url's after it in its group.
            style.url = self.url_style_named(node, style.url)
            return
        if (name in _URL_COMMANDS and node.arg(0) is not None
                and self.url_command(node)):
            self.url(node, name, _argument_inside(self.source(node.arg(0))),
                     style, out)
            return
        if name == "href" and node.arg(2) is not None:
            for child in node.arg(2).children:
                self.inline_node(child, style, out)
            self.diag("latex.link.as_text", node, severity="info")
            return
        if name == "includegraphics":
            image = self.image(node, "inline")
            if isinstance(image, tuple):
                code, params = image
                out.append(self.raw_inline(node, code, standalone=False,
                                           **params))
            else:
                out.append(image)
            return
        if name in ("\\", "tabularnewline"):
            # \\ (\@gnewline): \unskip, then -- \\* a \vadjust{\nobreak},
            # \\[len] a \vadjust{\vskip len} -- \nobreak\hfil\break: the
            # line ends ragged and the paragraph goes on.
            length = (self.plain_raw(node.args[-1][1])
                      if node.args and node.args[-1][1] is not None
                      else None)
            if self.vertical_active() and name == "\\":
                value = None
                if length is not None:
                    value = self.skip_glue(length, node)
                if style.centercr:
                    # \\@centercr: the paragraph ends -- a hard break, its
                    # material the hard break's (the material when no text
                    # follows kept for blocks, centercr_endings).
                    between, ending = self.vertical.centercr(
                        value, star=bool(node.star))
                    # The paragraph after it: \\parindent zero (the
                    # alignment declarations'), or verse's \\listparindent
                    # (its indent box).
                    brk_attrs = {"kind": "line",
                                 "items": list(between.items)}
                    if (self.list_parindent_sp is not None
                            and self.indenting
                            and style.align == _BODY_ALIGN):
                        brk_attrs["indent_pt"] = to_bp(
                            self.list_parindent_sp)
                    else:
                        brk_attrs["indent"] = False
                    brk = IRNode(node_id=self.new_id("br"), kind="break",
                                 location=self.location(node),
                                 attrs=brk_attrs)
                    self.centercr_endings[brk.node_id] = ending
                    out.append(brk)
                    return
                material = self.vertical.newline_adjust(
                    value, star=bool(node.star))
                if material is not None:
                    out.append(IRNode(node_id=self.new_id("va"),
                                      kind="vadjust",
                                      location=self.location(node),
                                      attrs={"items": list(material.items)}))
            elif length is not None:
                self.diag("latex.formatting.dropped", node, severity="info",
                          command=name)
            out.append(IRNode(node_id=self.new_id("br"), kind="break",
                              location=self.location(node),
                              attrs={"kind": "line", "set": "ragged"}))
            return
        if name == "thanks":
            out.append(self.raw_inline(node, "latex.command.unregistered",
                                       style=style, command=name))
            return
        if name == "par":
            self.span(" ", style, node, out)
            return
        out.append(self.raw_inline(node, "latex.command.unregistered",
                                   style=style, command=name))

    def switch(self, node, style, out):
        """Apply the bare declaration ``node`` when it is a font switch
        (:data:`_FONT_SWITCHES`), an old font command (\\normalfont, then its
        switch) or a size switch; whether it was one."""
        name = node.name
        if name in _FONT_SWITCHES:
            self.apply_font(style, *_FONT_SWITCHES[name])
        elif name in _OLD_FONT_COMMANDS:
            self.apply_font(style, "normal", None)
            self.apply_font(style, *_OLD_FONT_COMMANDS[name])
        elif name in _SIZE_SWITCHES:
            style.size = name
            if name in SKIP_SIZES:
                style.skips = name
        else:
            return False
        return True

    def font_value(self, node, style, name=None, value=None):
        """Record the NFSS value ``\\fontfamily`` / ``\\fontseries`` /
        ``\\fontshape`` / ``\\fontsize`` / ``\\fontencoding`` sets (``name``
        and ``value``: one of \\usefont's), applied at the next
        ``\\selectfont``."""
        if name is None:
            name = node.name
            if name == "fontsize":
                if node.arg(1) is None:
                    return
                value = (self.plain_raw(node.arg(0)),
                         self.plain_raw(node.arg(1)))
            else:
                value = self.plain_raw(node.args[-1][1])
        style.pending[name] = (value, node)

    def select_font(self, node, style):
        """``\\selectfont``: the pending NFSS values take effect -- the
        encoding (only T1 and OT1 are text Monolith sets), the family (Latin
        Modern's and Computer Modern's three), the series, the shape (merged
        with the one in force) and the size; a value Monolith does not set
        reported at the command that set it."""
        pending = style.pending
        style.pending = {}
        if "fontencoding" in pending:
            encoding, source = pending["fontencoding"]
            if encoding not in ("T1", "OT1"):
                self.diag("latex.text.declaration_dropped", source,
                          severity="info", command="fontencoding")
        if "fontfamily" in pending:
            family, source = pending["fontfamily"]
            if family in _NFSS_FAMILIES:
                style.family = _NFSS_FAMILIES[family]
            else:
                self.diag("latex.text.declaration_dropped", source,
                          severity="info", command="fontfamily")
        if "fontseries" in pending:
            series, source = pending["fontseries"]
            if series:
                style.series = series
        if "fontshape" in pending:
            shape, source = pending["fontshape"]
            if shape:
                style.shape = merge_shape(style.family, style.series,
                                          style.shape, shape)
        if "fontsize" in pending:
            (size, skip), source = pending["fontsize"]
            size_sp = scan_length(size if size[-1:].isalpha() else size + "pt")
            skip_sp = scan_length(skip if skip[-1:].isalpha() else skip + "pt")
            if size_sp is None or skip_sp is None or size_sp <= 0:
                self.diag("latex.text.declaration_dropped", source,
                          severity="info", command="fontsize")
            else:
                style.size = (size_sp, skip_sp)

    def set_color(self, style, node):
        """The colour ``\\color[model]{spec}`` / ``\\textcolor[model]{spec}``
        names set in ``style`` -- black as the default colour -- or, when the
        document loads no colour package or names a colour it does not
        define, nothing, reported."""
        spec = self.plain_raw(node.arg(1))
        model = self.plain_raw(node.arg(0)) if node.arg(0) is not None \
            else None
        if self.colors is None:
            self.diag("latex.text.color_without_package", node,
                      color=spec)
            return
        color = self.colors.resolve(spec, model)
        if color is None:
            self.diag("latex.text.color_unknown", node, color=spec)
            return
        style.color = None if color == "#000000" else color

    def define_color(self, node):
        """``\\definecolor[type]{name}{model}{spec}`` or
        ``\\colorlet[type]{name}[model]{colour}``, in the document's colour
        space; one Monolith cannot read is reported."""
        if self.colors is None:
            return
        groups = [argument for kind, argument in node.args
                  if kind == "{" and argument is not None]
        if node.name == "definecolor" and len(groups) == 3:
            name, model, spec = (self.plain_raw(g) for g in groups)
            understood = self.colors.define(name, model, spec)
        elif node.name == "colorlet" and len(groups) == 2:
            name, expression = (self.plain_raw(g) for g in groups)
            understood = self.colors.colorlet(name, expression)
        else:
            understood = False
        if not understood:
            self.diag("latex.text.color_definition_unread", node,
                      command=node.name)

    def parindent_bp(self):
        """The paragraph indent, in Monolith's points: the preamble's
        \\parindent, else the class's; 0 when neither is known."""
        sp = self.parindent_sp
        if sp is None and self.metrics is not None:
            sp = self.metrics.length("parindent")
        return to_bp(sp) if sp else 0.0

    def accent_base(self, argument):
        """The base an accent's argument names: one letter, or ``\\i`` /
        ``\\j``; None otherwise."""
        if argument is None:
            return None
        children = [child for child in argument.children
                    if child.kind != SPACE]
        if len(children) != 1:
            return None
        child = children[0]
        if child.kind == TEXT and len(child.value) == 1:
            return child.value
        if child.kind == COMMAND and child.name in ("i", "j") \
                and not child.args:
            return "\\" + child.name
        if child.kind == GROUP:
            return self.accent_base(child)
        return None


def _label_source(template, values, the_sources, counter):
    """The LaTeX of an item's label: ``template`` (a label's LaTeX --
    \\labelenumi's, enumitem's ``label=``) with each enumerate counter
    printed -- ``\\the<counter>`` by its form (``the_sources``), the counter
    commands (``\\arabic{c}``, ``\\@alph\\c@c``, ...) and enumitem's
    starred ones (``\\arabic*``: ``counter``'s) by ``values`` (counter ->
    value) -- or None when it names a counter or a value this does not
    know."""
    text = template
    for _ in range(len(the_sources) + 1):
        expanded = re.sub(
            r"\\the(enum(?:iv|iii|ii|i))(?![A-Za-z@])",
            lambda match: "{" + the_sources[match.group(1)] + "}", text)
        if expanded == text:
            break
        text = expanded
    else:
        return None
    unknown = []

    def printed(style_name, name):
        value = values.get(name) if name is not None else None
        shown = (_numbers.format_value(value, _COUNTER_STYLES[style_name])
                 if value is not None else None)
        if shown is None:
            unknown.append(name)
            return ""
        return shown

    text = re.sub(
        r"\\(arabic|alph|Alph|roman|Roman|fnsymbol)\s*\{\s*([A-Za-z]+)\s*\}",
        lambda match: printed(match.group(1), match.group(2)), text)
    text = re.sub(
        r"\\@(arabic|alph|Alph|roman|Roman|fnsymbol)\s*\\c@([A-Za-z]+)",
        lambda match: printed(match.group(1), match.group(2)), text)
    text = re.sub(r"\\(arabic|alph|Alph|roman|Roman)\*",
                  lambda match: printed(match.group(1), counter), text)
    if unknown or re.search(
            r"\\(?:the[A-Za-z]|arabic|alph|Alph|roman|Roman|fnsymbol|"
            r"c@|value)", text):
        return None
    return text


def _graphic_natural_size(data, page, limits):
    """``(orientation, (width, height))`` of the picture file ``data`` (page
    ``page`` of a PDF): the Exif orientation its file records and the size
    pdfTeX places it at (latex_graphics_size), or None when the file's size
    cannot be read."""
    try:
        probe = probe_image(data, import_limits=limits, page=page)
    except (ImageProbeError, ValueError):
        return None
    return probe.orientation, natural_size_sp(probe)


def _plain_text_cell(cell):
    """Whether the IR ``table_cell`` holds plain text only: paragraphs of
    spans carrying nothing but their text (the body's font, size and
    colour), and nothing else."""
    for block in cell.children:
        if block.kind != "paragraph":
            return False
        for inline in block.children:
            if inline.kind != "span" \
                    or any(name != "text" for name, _value in inline.attrs):
                return False
    return True


def _cref_type_in_build(entry):
    """The type cleveref wrote for a label to the reference build's ``.aux``
    -- its ``label@cref`` entry's number, ``[type][...]...`` -- or None."""
    if not entry or not entry.startswith("["):
        return None
    end = entry.find("]")
    if end <= 1:
        return None
    return entry[1:end]


def _in_document_order(nodes, names):
    """The commands named in ``names`` among ``nodes`` and everything within
    them -- each command's arguments, each environment's arguments and
    contents, each group's, included file's and expansion's contents -- in
    document order."""
    found = []

    def visit(sequence):
        for node in sequence:
            if node.kind == COMMAND and node.name in names:
                found.append(node)
            for _kind, argument in node.args:
                if argument is not None:
                    visit(argument.children)
            visit(node.children)

    visit(nodes)
    return found


# The accents whose glyph alone LaTeX sets for an accent over nothing, by
# their control symbol (latex_escape.BARE_ACCENTS read in reverse).
_BARE_ACCENT_CHARS = {definition[1]: char
                      for char, definition in BARE_ACCENTS.items()}


def _empty_argument(argument):
    """Whether an accent's ``argument`` is empty (``{}``, spaces only)."""
    if argument is None:
        return False
    return all(child.kind == SPACE or (child.kind == GROUP
                                       and _empty_argument(child))
               for child in argument.children)


def _columns(spec):
    """The number of columns a tabular column specification makes -- ``l``
    ``c`` ``r`` ``X`` and ``p{}`` ``m{}`` ``b{}`` one each; ``|`` and
    ``@{}`` ``!{}`` ``>{}`` ``<{}`` none; ``*{n}{...}`` n times its own --
    or None for a specification holding anything else."""
    length = len(spec)

    def group_end(at):
        if at >= length or spec[at] != "{":
            return None
        depth = 0
        for end in range(at, length):
            if spec[end] == "{":
                depth += 1
            elif spec[end] == "}":
                depth -= 1
                if depth == 0:
                    return end + 1
        return None

    count = 0
    index = 0
    while index < length:
        char = spec[index]
        if char in " \t\r\n|":
            index += 1
        elif char in "lcrX":
            count += 1
            index += 1
        elif char in "pmb" or char in "@!><":
            end = group_end(index + 1)
            if end is None:
                return None
            if char in "pmb":
                count += 1
            index = end
        elif char == "*":
            first = group_end(index + 1)
            second = group_end(first) if first is not None else None
            if second is None:
                return None
            repeat = spec[index + 2:first - 1].strip()
            inner = _columns(spec[first + 1:second - 1])
            if not repeat.isdigit() or inner is None:
                return None
            count += int(repeat) * inner
            index = second
        else:
            return None
    return count


# Every attribute of a span but its text: spans equal in all merge.
_SPAN_STYLE_KEYS = ("bold", "italic", "underline", "strike", "script",
                    "shape", "family", "size_pt", "color")


def _first_block_kind(blocks):
    """The kind of the first of ``blocks`` that is no vertical material,
    None when none is."""
    return next((block.kind for block in blocks if block.kind != "vertical"),
                None)


def _replaced(blocks, node_id, made):
    """``blocks`` (IR) with the node ``node_id`` names -- at any depth --
    replaced by the nodes ``made`` (none: removed); ``blocks`` itself when
    ``node_id`` is None."""
    if node_id is None:
        return blocks
    out = []
    for block in blocks:
        if block.node_id == node_id:
            out.extend(made)
            continue
        if block.children:
            children = _replaced(list(block.children), node_id, made)
            if children != list(block.children):
                block = IRNode(node_id=block.node_id, kind=block.kind,
                               disposition=block.disposition,
                               location=block.location,
                               attrs=dict(block.attrs),
                               children=tuple(children))
        out.append(block)
    return out


def _merge(nodes, alone=frozenset()):
    """Adjacent spans of the same style and disposition merged into one --
    but for those ``alone`` names (a diagnostic names them), which keep
    their own node."""
    out = []
    for node in nodes:
        if out and node.kind == "span" and out[-1].kind == "span" \
                and node.node_id not in alone \
                and out[-1].node_id not in alone:
            previous = out[-1]
            same = previous.disposition == node.disposition and all(
                previous.attr(key) == node.attr(key)
                for key in _SPAN_STYLE_KEYS)
            if same:
                out[-1] = IRNode(
                    node_id=previous.node_id, kind="span",
                    disposition=previous.disposition,
                    location=_joined(previous.location, node.location),
                    attrs=dict(previous.attrs,
                               text=previous.attr("text")
                               + node.attr("text")))
                continue
        out.append(node)
    return out


def _joined(first, second):
    """One span covering two, when they are in the same member."""
    if first is None or second is None or first.part != second.part:
        return first
    return SourceSpan(part=first.part, start=min(first.start, second.start),
                      end=max(first.end, second.end), unit="char",
                      line=first.line, column=first.column)


def _margin_note_modes(nodes, reverse, opened):
    """How LaTeX places the margin notes of one paragraph's node list, given
    the ``reverse`` switch (``\\reversemarginpar``) standing at its start:
    ``(leading, sides, end_side)``. ``leading`` are the ``\\marginpar``
    commands met before any horizontal material -- in vertical mode, placed
    at once -- and ``sides`` the switch standing at each; ``end_side`` is the
    switch standing at the paragraph's end, by which every other note of the
    paragraph is placed. The switches are read at the list's own level and
    inside an author macro's expansion (which is not a group); one inside a
    group is undone before the paragraph ends -- a group read in the list's
    stream (``_Scope``) where it closes: ``opened`` holds the switch standing
    where each such group still open opened, and is kept up to date, as the
    groups ``nodes`` opens and closes are read (a group may open in one
    paragraph and close in another)."""
    leading = []
    sides = []
    horizontal = False
    stack = [(node, True) for node in reversed(nodes)]
    while stack:
        node, top = stack.pop()
        if isinstance(node, _Scope):
            if node.opens:
                opened.append(reverse)
            else:
                reverse = opened.pop()
            continue
        if node.kind == EXPANDED:
            stack.extend((child, False) for child in reversed(node.children))
            continue
        if node.kind in (SPACE, COMMENT, PAR):
            continue
        if node.kind == COMMAND and node.name in (
                "reversemarginpar", "normalmarginpar") and _bare(node):
            reverse = node.name == "reversemarginpar"
            continue
        if node.kind == COMMAND and node.name == "marginpar" \
                and node.arg(1) is not None:
            if top and not horizontal:
                leading.append(node)
                sides.append(reverse)
            # One inside a macro's expansion is converted with it, and so
            # placed with the paragraph's other notes.
            continue
        horizontal = True
    return leading, sides, reverse


def _sets_nothing(node):
    """Whether the inline IR node ``node`` sets nothing in its line: a label
    (an anchor), a ``\\nocite`` (LaTeX's \\@bsphack / \\@esphack), or an
    italic correction (set after the character before it, by the
    mapper)."""
    return node.kind in ("label", "italic_correction") or (
        node.kind == "citation" and node.attr("command") == "nocite")


def _correction_checks(children):
    """Whether a text font command whose argument's nodes are
    ``children`` checks for an italic correction before its argument and
    after it (``\\text@command``, ``\\check@nocorr@``): neither for an
    empty argument or one that is a single space; none before an argument
    opening with ``\\nocorr``, none after one holding a ``\\nocorr``
    past its first token."""
    if not children or (len(children) == 1 and children[0].kind == SPACE):
        return False, False

    def nocorr(child):
        return child.kind == COMMAND and child.name == "nocorr"
    left = not nocorr(children[0])
    right = not any(nocorr(child) for child in children[1:])
    return left, right


def _blank_span(node):
    """Whether the inline IR ``node`` is a span of spaces alone, which
    starts no paragraph -- not a URL's (its \\leavevmode starts one)."""
    return (node.kind == "span" and node.attr("url") is None
            and not node.attr("text").strip())


def _argument_inside(text):
    """A mandatory argument's source as the command reads it: what its
    braces hold when it is braced, else the one token it is."""
    if len(text) >= 2 and text[0] == "{" and text[-1] == "}":
        return text[1:-1]
    return text


def url_characters(raw, hyperref, tokenized, obeyspaces):
    """The characters url.sty sets for a URL whose argument's source is
    ``raw``, in order: each a one-character string -- a space kept ``" "``
    -- or None for a line end that sets \\Url@space's penalty alone.

    A line of the source ends at a line feed, a carriage return or the two
    together, as TeX reads its lines.

    url.sty reading its argument itself (``tokenized`` False, no
    ``hyperref``): every character as written, \\Url having made it other,
    but a space, which the formula ignores unless ``obeyspaces`` keeps it
    (\\obeyspaces makes each one a character; a tab is a space token,
    skipped after another and at a line's start), and a line end,
    \\Url@space -- a space under ``obeyspaces``, else None -- unless a ``%``
    ends the line: \\Url@percent (``\\@ifnextchar^^M{\\@gobble}``) sets
    nothing for the two; TeX deletes the spaces that end a line.

    Read as tokens before url.sty reads it (``tokenized``: in a command's
    argument, an author macro's expansion), or by hyperref's
    \\hyper@normalise (``hyperref``): TeX's reading of text -- from ``%`` to
    the line's end a comment (``tokenized``; else, hyperref making ``%`` a
    character, a ``%`` ending a line is removed with the line end:
    \\Hy@RemovePercentCr), a run of spaces one space, as a line end is
    (hyperref's active ^^M one always; a blank line, read as tokens, \\par),
    a line's leading spaces none, the spaces after a control word skipped --
    and the tokens as \\meaning writes them: a control word ``\\name``
    followed by a space, a control symbol ``\\x``; hyperref's \\%, \\#,
    \\&, \\_, \\~, \\\\, \\textunderscore and \\textasciitilde their
    characters.  A space is kept only under ``obeyspaces``."""
    out = []

    def space():
        if obeyspaces:
            out.append(" ")

    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not tokenized and not hyperref:
        for number, line in enumerate(lines):
            ends = number + 1 < len(lines)
            gobbled = False
            if ends:
                line = line.rstrip(" ")
                if line.endswith("%"):
                    line = line[:-1]
                    gobbled = True
            state = "N"
            for char in line:
                if char == "\t":
                    if state == "M":
                        space()
                        state = "S"
                    continue
                if char == " ":
                    space()
                else:
                    out.append(char)
                state = "M"
            if ends and not gobbled:
                out.append(" " if obeyspaces else None)
        return out

    def control(name, word):
        # A control sequence as \\meaning writes it (hyperref's first
        # made its character).
        if hyperref:
            made = (_HYPERREF_URL_WORDS if word
                    else _HYPERREF_URL_SYMBOLS).get(name)
            if made is not None:
                out.append(made)
                return
        if name == " ":
            out.append("\\")
            space()
            return
        out.extend("\\" + name)
        if word:
            space()

    # Each line's end is TeX's end-of-line character, the spaces before it
    # deleted; the last line's end is the argument's.
    text = "".join(line.rstrip(" ") + "\n" for line in lines[:-1]) + lines[-1]
    index = 0
    length = len(text)
    state = "M"
    while index < length:
        char = text[index]
        if char == "\\":
            index += 1
            if index < length and text[index].isascii() \
                    and text[index].isalpha():
                start = index
                while index < length and text[index].isascii() \
                        and text[index].isalpha():
                    index += 1
                control(text[start:index], True)
                state = "S"
                continue
            if index < length:
                symbol = " " if text[index] in " \t\n" else text[index]
                index += 1
            else:
                symbol = ""
            control(symbol, False)
            state = "S" if symbol == " " else "M"
            continue
        if char == "%":
            if tokenized:
                while index < length and text[index] != "\n":
                    index += 1
                index += 1
                state = "N"
                continue
            if index + 1 < length and text[index + 1] == "\n":
                index += 2
                state = "N"
                continue
            out.append("%")
            state = "M"
            index += 1
            continue
        if char == "\n":
            if hyperref and not tokenized:
                space()
            elif state == "N":
                control("par", True)
            elif state == "M":
                space()
            state = "N"
            index += 1
            continue
        if char in " \t":
            if state == "M":
                space()
                state = "S"
            index += 1
            continue
        out.append(char)
        state = "M"
        index += 1
    return out


# The ASCII characters url.sty's \\Url@OT1encSpecials sets otherwise in an
# OT1 font: in a monospaced one (\\fontdimen3 zero) the tilde, lowered;
# in any other \\Url@OTnonTT's math symbols too (\\langle, \\rangle,
# \\_\\penalty\\@m, \\mid, \\lbrace, \\rbrace, \\backslash, a raised
# \\sim).
_URL_OT1_TT_SPECIALS = frozenset("~")
_URL_OT1_SPECIALS = frozenset("<>_|{}\\~")
# The latin-1 characters whose byte url.sty sets as that character in T1:
# \\Url@T1encSpecials's ß and ÿ (and its \\mu for µ, the math italic
# letter, which is not), and the characters of the upper half T1 holds at
# their latin-1 places (its × and ÷ places hold Œ and œ).
_URL_LATIN1_EXACT = frozenset(chr(c) for c in range(0xC0, 0x100)
                              if c not in (0xD7, 0xF7))


def _url_bytes_differ(text, codec):
    """Whether url.sty sets a URL's characters ``text``, read from a file
    in ``codec``, otherwise than as those characters: it reads the file's
    bytes and sets each as the T1 character of its code (its argument made
    other characters, \\Url@T1encSpecials remapping a few) -- for a
    non-ASCII character of a UTF-8 file, the characters of its bytes; of a
    file of one byte a character (latin-1, cp1252 ...), each but one whose
    byte is its latin-1 code and T1 holds at that place
    (:data:`_URL_LATIN1_EXACT`)."""
    wide = [ch for ch in text if ord(ch) >= 128]
    if not wide:
        return False
    if codec.replace("_", "-").lower() in ("utf-8", "utf8"):
        return True
    for ch in wide:
        try:
            data = ch.encode(codec)
        except (LookupError, UnicodeError):
            return True
        if (len(data) != 1 or data.decode("latin-1") != ch
                or ch not in _URL_LATIN1_EXACT):
            return True
    return False


def _escaped_braces_paired(raw):
    """Whether the braces of a URL argument's source ``raw`` nest as TeX
    reads them with the backslash an escape (hyperref's reading): every
    ``\\{`` and ``\\}`` paired, so that the argument ends at the brace
    url.sty's reading -- the backslash escaping nothing -- ends it at."""
    depth = 0
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                return False
        index += 1
    return depth == 0


def _urls_in_arguments(nodes):
    """The ids of the reader's URL commands among ``nodes`` (_URL_COMMANDS,
    their delimited forms) that TeX reads as tokens before the command does:
    those standing in a command's argument or an author macro's expansion,
    at any depth (url_characters' ``tokenized``)."""
    found = set()
    stack = [(node, False) for node in nodes]
    while stack:
        node, inside = stack.pop()
        if inside and node.kind in (COMMAND, VERBATIM) \
                and node.name in _URL_COMMANDS:
            found.add(id(node))
        for _kind, argument in node.args:
            if argument is not None:
                stack.append((argument, True))
        within = inside or node.kind == EXPANDED
        for child in node.children:
            stack.append((child, within))
    return frozenset(found)


def _unbraced_argument(text):
    """A delimited macro argument as TeX takes it: one pair of braces
    around the whole of it removed."""
    if len(text) >= 2 and text[0] == "{" and text[-1] == "}":
        depth = 0
        for index, char in enumerate(text):
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0 and index != len(text) - 1:
                    return text
        return text[1:-1]
    return text


def _cited_keys(blocks):
    """The keys the ``citation`` nodes of ``blocks`` (IR, in reading order)
    cite, in the order LaTeX writes them to the ``.aux`` -- a margin note's
    left text before its right, as \\marginpar boxes them."""
    keys = []
    stack = list(reversed(blocks))
    while stack:
        node = stack.pop()
        if node.kind == "citation":
            keys.extend(node.attr("keys"))
            continue
        children = list(node.children)
        if node.kind == "margin_note":
            children.sort(key=lambda child: child.attr("side") != "left")
        stack.extend(reversed(children))
    return keys


def _trim(nodes):
    """Inline nodes without the spaces that open or close a block: the
    first and the last span, looking past what sets nothing (labels,
    \\nocite: :func:`_sets_nothing`) -- a URL's text keeping its own."""
    nodes = list(nodes)
    for leading in (True, False):
        while True:
            order = range(len(nodes)) if leading \
                else range(len(nodes) - 1, -1, -1)
            index = next((i for i in order if not _sets_nothing(nodes[i])),
                         None)
            if index is None or nodes[index].kind != "span" \
                    or nodes[index].attr("url") is not None:
                # A URL's spaces are its formula's (url_breaks): TeX keeps
                # them where the formula opens or closes a block.
                break
            text = nodes[index].attr("text")
            stripped = text.lstrip(" ") if leading else text.rstrip(" ")
            if stripped == text:
                break
            if stripped:
                nodes[index] = IRNode(
                    node_id=nodes[index].node_id, kind="span",
                    location=nodes[index].location,
                    attrs=dict(nodes[index].attrs, text=stripped))
                break
            del nodes[index]
    return nodes


def argument_text(document, group):
    """The exact source text inside an argument, trimmed (a key, a name, an
    option list): a braced argument without its braces, a bracketed one
    without its brackets."""
    text = document.sources[group.part][group.start:group.end]
    if group.name == "[" and text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    elif text.startswith("{") and text.endswith("}"):
        text = text[1:-1]
    return text.strip()


def package_names(document, node):
    """The packages a ``\\usepackage`` / ``\\RequirePackage`` loads."""
    return [name.strip() for name in
            argument_text(document, node.arg(1)).split(",") if name.strip()]


def mathtools_in_effect(document):
    """Whether the document has mathtools: a package it loads brings it
    (``latex_math_forms.mathtools_loaded``)."""
    packages = set()
    for node in document.preamble:
        if node.kind != COMMAND or node.arg(1) is None:
            continue
        if node.name in ("usepackage", "RequirePackage"):
            packages.update(package_names(document, node))
    return mathtools_loaded(packages)


def amsmath_in_effect(document):
    """Whether the document has amsmath: its class or a package it loads
    brings it (``latex_math_forms.amsmath_loaded``)."""
    document_class = None
    packages = set()
    for node in document.preamble:
        if node.kind != COMMAND or node.arg(1) is None:
            continue
        if node.name == "documentclass":
            document_class = argument_text(document, node.arg(1))
        elif node.name in ("usepackage", "RequirePackage"):
            packages.update(package_names(document, node))
    return amsmath_loaded(document_class, packages)


class LatexAdapter(ImportAdapter):
    """LaTeX projects, as the source packages ``latex_project`` builds.
    :attr:`EXTENSIONS` is empty: a LaTeX project is chosen as a project (its
    folder and root file) by its own import command, never through the
    document file picker."""

    NAME = "latex"
    # 12: a tabular whose cells hold a construct kept as written is kept whole.
    # 13: paragraphs as TeX makes them (a paragraph break at any group depth;
    #     an \\input file's text continuing its paragraph; a declaration
    #     lasting to the end of its group), aligned as LaTeX sets them (body
    #     text justified; the alignment declarations and environments;
    #     headings as their class; floats, captions, tables and kept blocks);
    #     run-in headings; the class's page breaks around chapters and parts;
    #     horizontal spacing as fixed spaces; what TeX discards after a forced
    #     line break left out (IR schema 14).
    # 14: the page, the sizes and the spacing as the class and preamble set
    #     them; sans, mono, colour, italic, slanted and small-capital spans;
    #     the paragraph indent (IR schema 15); the title block as the class
    #     sets it, \\thanks as lapped symbol-numbered footnotes, a
    #     \\footnotemark paired with its \\footnotetext, the \\\\ and
    #     \\linebreak lines' set (IR schema 16); cleveref's, hyperref's and
    #     nameref's printed references, undefined ones as bold ??; lists'
    #     own labels and margins (nested, description terms, enumitem
    #     label/start/resume); tables kept whole unless every cell is plain
    #     text; \\includegraphics sized by graphicx's own rules; vertical
    #     commands and paragraphs of only kept commands kept as display
    #     blocks, with the font in force; each citation as its command,
    #     star and notes, a \\nocite setting nothing (\\@esphack), and the
    #     document's bibliography -- its databases, style, a list it writes
    #     out itself, how its citations print (IR schema 17); a \\url in
    #     its \\urlstyle's family; a formula at the size of the text it
    #     stands in (IR schema 18).
    # 15: what the page builder breaks the pages by -- the stretch of the
    #     glue between paragraphs and above the footnotes, the page-break
    #     penalties the preamble assigns, \\raggedbottom / \\flushbottom; the
    #     paragraph after an environment indented as \\@doendpe leaves it,
    #     its \\everypar local to the group that set it; quote and quotation
    #     as a level of the source's lists, their right margin their left;
    #     the italic corrections LaTeX's text font commands and \\/ set, the
    #     section stating each; a URL (\\url, \\path, hyperref's \\url and
    #     \\nolinkurl) as url.sty sets it -- its argument read as the command
    #     reads it (verbatim, through hyperref's \\hyper@normalise, or as
    #     tokens already in an argument), its spaces and line ends as
    #     url.sty's options keep them, the options its formula is set under
    #     (IR schema 19).
    # 16: the vertical material LaTeX's macros set -- each paragraph's
    #     \\parskip, a heading's penalty and skips, \\chapter's and \\part's
    #     pages, the title's skips, lists' and quotations' \\topsep,
    #     \\itemsep and \\parsep, the trivlists' (center, flushleft,
    #     flushright, verbatim), a display's penalties and skips, \\vspace,
    #     \\smallskip / \\medskip / \\bigskip, \\vfill, \\goodbreak,
    #     \\filbreak, \\pagebreak[n] and \\nopagebreak[n], \\null, a
    #     \\label's \\write, \\\\[len] and \\\\* -- as TeX's vertical list
    #     holds it (latex_vertical); a paragraph of only \\label and \\nocite
    #     joining the block before; \\parskip's shrink (IR schema 20).
    # 17: a \ref (or \pageref) to a label standing before anything numbered
    #     prints nothing, as LaTeX prints it, instead of ending the import;
    #     an include, a graphic, a database or a bibliography style found
    #     only by ignoring capital letters is read and reported; an
    #     ``inputenc`` declaration counts only when it is active -- not in a
    #     comment, a verbatim region or the replacement text of a macro
    #     definition -- and an included file is read under the encoding in
    #     force where it is included; a source whose lines end in a carriage
    #     return alone is read as TeX reads it, line by line, not as one
    #     comment; a ``\\documentclass`` in a macro's replacement text is not
    #     the root file's.
    # 18: the plain-TeX line boxes kept as blocks remain blocks when vertical
    #     material follows; direct warning and line-breaking assignments are
    #     read whole and do not print their values; a malformed braced macro
    #     name does not hide later active head declarations.
    VERSION = 18
    FORMATS = (LATEX_FORMAT,)
    EXTENSIONS = ()

    def probe(self, header, filename, path, limits):
        if not is_zip(header):
            return None
        if LatexPackage.is_package(path, limits=limits):
            return self.probe_result(LATEX_FORMAT, 1.0)
        return None

    @contextlib.contextmanager
    def media_reader(self, stream, *, limits):
        """The package opened once; ``read`` gives the bytes of the package
        member ``media_ref`` names. A package that cannot be read, or holds
        no such member, is refused (``ValueError``)."""
        try:
            package = LatexPackage.open_stream(stream, limits=limits)
        except PackageError as ex:
            raise ValueError(str(ex)) from None

        def read(media_ref):
            try:
                return package.read(media_ref)
            except PackageError as ex:
                raise ValueError(str(ex)) from None
            except KeyError:
                raise ValueError("the LaTeX project holds no file %r"
                                 % media_ref) from None
        with package:
            yield read

    def file_references(self, stream, *, options, limits):
        """The files this LaTeX source refers to beside its root file (a
        :class:`~monolith_core.import_adapter.FileReferences`), read in the
        confined worker. Used before import, when a single file is chosen, to
        learn whether reading the whole folder with it should be offered."""
        self.resolve_options(options)
        try:
            package = LatexPackage.open_stream(stream, limits=limits)
        except PackageError as ex:
            raise ValueError(str(ex)) from None
        with package:
            document = read_package(package, limits)
            converter = _Converter(document, package, limits)
            return FileReferences(names=tuple(converter.reference_candidates()))

    def needs_dependency_check(self, options):
        """A LaTeX project always declares external components -- at least its
        document class -- that the installed TeX distribution must provide."""
        self.resolve_options(options)
        return True

    def dependency_inventory(self, stream, *, options, limits):
        """The TeX components this LaTeX source declares it needs, as a
        :class:`~monolith_core.import_adapter.DependencyInventory` -- its
        document class, packages and bibliography style, and the engine it
        targets -- read in the confined worker. Read from the source alone
        (:meth:`_Converter.dependency_components`), so it names no path on
        this machine and is the same for the same source on every machine;
        whether a component is installed here is answered outside the worker
        (``latex_dependencies``), never in it."""
        self.resolve_options(options)
        try:
            package = LatexPackage.open_stream(stream, limits=limits)
        except PackageError as ex:
            raise ValueError(str(ex)) from None
        with package:
            document = read_package(package, limits)
            converter = _Converter(document, package, limits)
            converter.preamble(document.preamble)
            engine = converter.resolve_engine()
            return DependencyInventory(
                components=tuple(converter.dependency_components()),
                engine=engine)

    def build_corrections(self, stream, *, options, limits):
        """The corrections a reference build of this LaTeX source may apply
        to its own copy -- a tuple of at most one
        :class:`~monolith_core.import_adapter.RepairLedgerEntry`, proven from
        the reader's structure by ``latex_corrections``' whitelist (an
        environment or a group left open at the end of the file that opened
        it, closed there, the whole project then reading with no structural
        problem) -- read in the confined worker. The source and the editable
        import are never corrected; the build applies an entry to its copy
        only."""
        self.resolve_options(options)
        try:
            package = LatexPackage.open_stream(stream, limits=limits)
        except PackageError as ex:
            raise ValueError(str(ex)) from None
        with package:
            document = read_package(package, limits)
            return propose_corrections(package, document, limits)

    def parse(self, stream, *, source_sha256, source_bytes, filename, options,
              limits, cancelled, build_numbers=None, build_pages=None):
        self.resolve_options(options)
        try:
            package = LatexPackage.open_stream(stream, limits=limits)
        except PackageError as ex:
            raise ValueError(str(ex)) from None
        with package:
            document = read_package(package, limits)
            converter = _Converter(document, package, limits,
                                   build_numbers=build_numbers,
                                   build_pages=build_pages)
            root = converter.run()
            return ImportIR(adapter=self.NAME, adapter_version=self.VERSION,
                            source_sha256=source_sha256,
                            source_format=LATEX_FORMAT,
                            source_bytes=source_bytes, root=root,
                            diagnostics=tuple(converter.diagnostics),
                            limits=limits)
