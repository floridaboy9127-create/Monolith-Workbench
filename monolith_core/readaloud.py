"""
monolith_core.readaloud -- turning a document into speakable utterances.

Qt-FREE BY CONSTRUCTION. This module holds the part of read-aloud that actually
needs to be right and needs to be testable without audio: deciding WHAT is
spoken, in what order, and which glyphs each spoken fragment corresponds to.
The speaker itself (QTextToSpeech) lives in monolith_qt.readaloud_controller,
because core never imports Qt. That split is the whole design: putting the
reader in core would force a Qt import into the Qt-free layer, and putting the
segmentation in the Qt layer would bury the one part that deserves headless
tests inside a widget.

WHY MATH SPEECH IS THE CENTREPIECE
----------------------------------
A general-purpose reader meeting a display equation does one of three things:
skips it, reads the LaTeX aloud, or says "sum". For the audience this
application serves, all three are useless, and the third is the worst because
it sounds like it worked. The correct rendering of

    \\sum_{n=1}^{\\infty} 1/n^2

is "the sum from n equals 1 to infinity of 1 over n squared". This module
renders that from the REAL structure tree -- math_engine's to_dict() output,
the same serialisation the .mono format uses -- and never from the LaTeX
string. Parsing back out of LaTeX would be reconstructing information the
structure already holds exactly.

The phrasing follows the conventions established by MathSpeak / ClearSpeak: a
leading article before a named structure ("the sum of", "the square root of"),
explicit bounds ("from ... to ..."), and explicit bracketing of a nested
fraction so "1 over n squared" cannot be confused with "1 over n, squared".

There is no pre-existing description surface anywhere in the model -- verified
by reading models.py, notation.py and math_engine.py rather than assumed -- so
this module defines one. It is built entirely from the structure tree's own
declared slots.

SYMBOLS
-------
Common academic symbols are spoken from a curated table. Anything not in it
falls back to its real Unicode name, cleaned up (so an unlisted glyph is spoken
as something true rather than skipped or guessed at), and only if that fails is
the character itself emitted. Nothing here invents a pronunciation.
"""

import re
import unicodedata
from collections import namedtuple

# One speakable fragment and the glyph range it came from. `page_idx` plus the
# half-open [start_glyph, end_glyph) span is exactly the shape page_view's find
# overlay already uses for its highlight spans, so the canvas needs no new
# coordinate concept to highlight what is being spoken.
Utterance = namedtuple("Utterance", "text page_idx start_glyph end_glyph")

# Reading options. Every default is the behaviour a scholar proofreading by ear
# would expect; each is separately switchable because the right answer differs
# between proofreading prose and checking a derivation.
ReadOptions = namedtuple(
    "ReadOptions",
    "speak_math speak_citations speak_equation_numbers")

DEFAULT_OPTIONS = ReadOptions(speak_math=True,
                              speak_citations=True,
                              speak_equation_numbers=True)

# The math sentinel character MathContainer puts in the glyph stream. Declared
# here as a literal rather than imported so this module stays free of a models
# import; it is cross-checked against models.MathContainer.MATH_SENTINEL_CHAR
# in the shipment proofs.
MATH_SENTINEL_CHAR = "\u2588"

# Curated pronunciations for the symbols that actually appear in academic
# writing. Unicode's own names are correct but clumsy for these ("greek small
# letter pi"), and they are frequent enough to be worth saying well.
SYMBOL_WORDS = {
    "+": "plus", "-": "minus", "\u2212": "minus", "=": "equals",
    "\u00d7": "times", "\u00f7": "divided by", "\u00b1": "plus or minus",
    "<": "less than", ">": "greater than",
    "\u2264": "less than or equal to", "\u2265": "greater than or equal to",
    "\u2260": "not equal to", "\u2248": "approximately equal to",
    "\u2261": "identical to", "\u221d": "proportional to",
    "\u221e": "infinity", "\u2202": "partial", "\u2207": "nabla",
    "\u222b": "integral", "\u2211": "sum", "\u220f": "product",
    "\u221a": "square root", "\u2032": "prime", "\u2033": "double prime",
    "\u00b0": "degrees", "\u2032\u2032": "double prime",
    "\u2208": "in", "\u2209": "not in", "\u2282": "subset of",
    "\u2286": "subset of or equal to", "\u222a": "union",
    "\u2229": "intersection", "\u2205": "the empty set",
    "\u2200": "for all", "\u2203": "there exists",
    "\u2192": "goes to", "\u2190": "from", "\u2194": "if and only if",
    "\u21d2": "implies", "\u21d4": "if and only if",
    "\u2227": "and", "\u2228": "or", "\u00ac": "not",
    "\u2234": "therefore", "\u2235": "because",
    "\u22c5": "dot", "\u2218": "composed with", "\u2295": "circle plus",
    "\u2297": "circle times", "\u2225": "parallel to", "\u22a5": "perpendicular to",
    "\u210f": "h bar", "\u2113": "script l", "\u2118": "Weierstrass p",
    "\u211d": "the reals", "\u2115": "the naturals", "\u2124": "the integers",
    "\u211a": "the rationals", "\u2102": "the complexes",
    "(": "open paren", ")": "close paren",
    "[": "open bracket", "]": "close bracket",
    "{": "open brace", "}": "close brace",
    "|": "bar", "\u2016": "double bar",
}

# Greek letters are spoken by their bare name, which Unicode buries inside
# "greek small letter alpha". Built programmatically from the real Unicode
# names so the table cannot disagree with the standard.
_GREEK_RANGES = ((0x0391, 0x03A9), (0x03B1, 0x03C9))


def _build_greek():
    out = {}
    for lo, hi in _GREEK_RANGES:
        for code in range(lo, hi + 1):
            ch = chr(code)
            try:
                name = unicodedata.name(ch)
            except ValueError:
                continue
            if not name.startswith("GREEK "):
                continue
            word = name.split()[-1].lower()
            if "CAPITAL" in name:
                word = "capital " + word
            out[ch] = word
    return out


GREEK_WORDS = _build_greek()


def symbol_word(char):
    """The spoken form of a single character.

    Curated table first, then the real Unicode name cleaned of its
    classification prefix, then the character itself. The Unicode fallback
    matters: it means a symbol nobody anticipated is spoken as something TRUE
    rather than silently dropped or guessed at."""
    if char in SYMBOL_WORDS:
        return SYMBOL_WORDS[char]
    if char in GREEK_WORDS:
        return GREEK_WORDS[char]
    try:
        name = unicodedata.name(char)
    except (ValueError, TypeError):
        return char
    for prefix in ("MATHEMATICAL ", "N-ARY ", "SCRIPT ", "BLACK-LETTER ",
                   "DOUBLE-STRUCK "):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name.lower().replace("-", " ")


# Punctuation a speech engine already interprets. It must be PASSED THROUGH
# literally in prose rather than named: a full stop shapes the engine's own
# prosody, whereas speaking the words "full stop" at the end of every sentence
# is both wrong and maddening to listen to. In MATH, by contrast, the same
# characters carry meaning and are named -- "open paren" really does need
# saying. That is why speak_text has two modes rather than one behaviour.
PROSE_PUNCTUATION = frozenset(".,;:!?'\"‘’“”-–—()[]/%$&@#*")


def _is_plain_text(char, math=False):
    if char.isalnum() or char.isspace():
        return True
    return (not math) and char in PROSE_PUNCTUATION


def speak_text(text, math=False):
    """A run of characters as speech.

    Prose mode (the default) keeps letters, digits and ordinary punctuation
    exactly as written, so the engine phrases the sentence itself, and names
    only the symbols it could not otherwise pronounce. Math mode names every
    non-alphanumeric character, because inside an equation a parenthesis or a
    slash is content, not typography."""
    out = []
    for char in text:
        if _is_plain_text(char, math):
            out.append(char)
        else:
            word = symbol_word(char)
            out.append(" " + word + " " if word != char else char)
    return _tidy(" ".join("".join(out).split()))


def _tidy(text):
    """Collapse whitespace and clean the punctuation that phrase assembly
    leaves behind, so the engine never has to voice a doubled comma."""
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"\s+([,.;:?!])", r"\1", text)
    text = re.sub(r",\s*,+", ",", text)
    return text.strip(" ,").strip()


# ---------------------------------------------------------------------------
# Math speech
# ---------------------------------------------------------------------------

# Ordinals for root indices, so a fourth root is spoken as one.
_ORDINALS = {2: "square", 3: "cube", 4: "fourth", 5: "fifth", 6: "sixth",
             7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth"}

# Integral variants, keyed by the `variant` slot math_engine's Integral
# serialises. Unknown variants fall back to the plain word rather than being
# invented.
_INTEGRAL_WORDS = {
    "single": "the integral", "double": "the double integral",
    "triple": "the triple integral", "contour": "the contour integral",
    "surface": "the surface integral", "volume": "the volume integral",
}


def _slot_text(slot, options, depth):
    """A structure slot -- always a list of glyph dicts -- as speech.

    A consecutive run of glyph dicts sharing the same nonzero
    superscript_level or subscript_level is spoken as ONE exponent or
    subscript phrase built from the run's actual characters, not per glyph
    (finding P2-H6, 2026-09-02 audit: nesting LEVEL was previously spoken as
    if it were the exponent's VALUE, in addition to each digit already being
    spoken on its own -- so the serialised "x^2" came out "x 2 to the power
    of 1"). A single-digit exponent still comes out "squared"/"cubed"; the
    grouping is what makes a multi-character exponent like "x^12" correct
    too, which per-glyph phrasing could never be."""
    if not slot:
        return ""
    if isinstance(slot, str):
        return speak_text(slot, math=True)
    parts = []
    i, n = 0, len(slot)
    while i < n:
        item = slot[i]
        key = _dict_script_key(item)
        if key is None:
            parts.append(_glyph_dict_speech(item, options, depth))
            i += 1
            continue
        run = [item]
        j = i + 1
        while j < n and _dict_script_key(slot[j]) == key:
            run.append(slot[j])
            j += 1
        kind, _level = key
        parts.append(_script_phrase(
            kind, [g.get("char", "") for g in run]))
        i = j
    return _tidy(" ".join(p for p in parts if p))


def _dict_script_key(glyph_dict):
    """(('sup'|'sub'), level) for a plain scripted glyph dict, groupable with
    its neighbours by _slot_text; None for anything else (an unscripted
    glyph, or one carrying a nested math_structure, which is recursed into
    speak_math whole and was never subject to the level/value confusion this
    fixes). Superscript wins over subscript when a glyph dict somehow carries
    both nonzero, the same priority the old per-glyph phrasing used."""
    if not isinstance(glyph_dict, dict):
        return None
    if isinstance(glyph_dict.get("math_structure"), dict):
        return None
    sup = glyph_dict.get("superscript_level") or 0
    sub = glyph_dict.get("subscript_level") or 0
    if sup:
        return ("sup", sup)
    if sub:
        return ("sub", sub)
    return None


def _glyph_dict_speech(glyph_dict, options, depth):
    """One serialised glyph as speech, recursing into nested math.

    A glyph dict carrying a 'math_structure' field IS a nested MathContainer --
    that is how models.glyph_to_dict serialises one -- so a fraction inside a
    fraction is spoken by re-entering this renderer rather than being flattened
    into its sentinel character.

    Superscript/subscript phrasing is handled by the caller (_slot_text),
    which groups a consecutive run of scripted glyph dicts into one exponent
    or subscript phrase (finding P2-H6, 2026-09-02 audit) -- a single glyph
    dict in isolation has no way to know whether it is one digit of a
    multi-character exponent, only _slot_text sees the whole run."""
    if not isinstance(glyph_dict, dict):
        return speak_text(str(glyph_dict), math=True)
    nested = glyph_dict.get("math_structure")
    if isinstance(nested, dict):
        return speak_math(nested, options, depth + 1)
    char = glyph_dict.get("char", "")
    if char == MATH_SENTINEL_CHAR:
        return ""
    return speak_text(char, math=True)


def _script_phrase(kind, chars):
    """A run of characters (`chars`, already extracted from a scripted glyph
    run, in order) spoken as ONE exponent ("sup") or subscript ("sub")
    phrase, from their actual joined CONTENT (finding P2-H6, 2026-09-02
    audit) -- never from how many glyphs were in the run or what nesting
    level identified it. Shared by both the serialised-math path
    (_slot_text) and the live inline path (segment_document) so the phrasing
    rule is defined exactly once."""
    content = "".join(
        str(c) for c in chars if c and c != MATH_SENTINEL_CHAR)
    if not content:
        return ""
    if kind == "sup":
        return _power_phrase(content)
    return "sub %s" % speak_text(content, math=True)


def _power_phrase(content):
    """Exponent phrasing from the exponent's actual CONTENT string (finding
    P2-H6, 2026-09-02 audit: this previously took the superscript NESTING
    LEVEL and spoke it as though it were the exponent's value -- e.g. one
    level of superscript nesting around the digit "2" was phrased "to the
    power of 1", the depth, not the digit). Squared and cubed are named
    because that is how they are read aloud; everything else takes the
    explicit form, run through speak_text so a multi-character or symbolic
    exponent ("12", "n") is phrased correctly rather than assumed numeric."""
    if content == "2":
        return "squared"
    if content == "3":
        return "cubed"
    return "to the power of %s" % speak_text(content, math=True)


def _is_simple(text):
    """True when a rendered slot is short enough to need no audible bracketing.

    This is the ClearSpeak distinction that makes "1 over n squared"
    unambiguous: a compound slot gets explicit start/end phrasing, a single
    token does not."""
    return bool(text) and len(text.split()) <= 2


def speak_math(structure, options=DEFAULT_OPTIONS, depth=0):
    """A math structure dict -- math_engine's to_dict() output -- as speech.

    Dispatches on the 'kind' tag, exactly as MathStructure.from_dict does, so
    this renderer and the deserialiser agree on what each structure IS. An
    unknown kind returns a truthful generic phrase rather than silence or a
    fabricated reading."""
    if not isinstance(structure, dict):
        return ""
    kind = structure.get("kind", "")
    handler = _MATH_HANDLERS.get(kind)
    if handler is None:
        return "a math structure" if kind else ""
    return _tidy(handler(structure, options, depth))


def _speak_fraction(s, options, depth):
    num = _slot_text(s.get("numerator"), options, depth)
    den = _slot_text(s.get("denominator"), options, depth)
    if not num and not den:
        return "a fraction"
    if _is_simple(num) and _is_simple(den):
        body = "%s over %s" % (num, den)
    else:
        body = "the fraction %s over %s, end fraction" % (num, den)
    return _with_brackets(s, body, options, depth)


def _speak_sqrt(s, options, depth):
    radicand = _slot_text(s.get("radicand"), options, depth)
    index = _slot_text(s.get("index"), options, depth)
    if not index:
        name = "the square root of"
    else:
        stripped = index.strip()
        if stripped.isdigit() and int(stripped) in _ORDINALS:
            name = "the %s root of" % _ORDINALS[int(stripped)]
        else:
            name = "the root of index %s of" % index
    body = "%s %s" % (name, radicand)
    if not _is_simple(radicand):
        body += ", end root"
    return _with_brackets(s, body, options, depth)


def _speak_vector(s, options, depth):
    content = _slot_text(s.get("content"), options, depth)
    accent = (s.get("accent") or "vector")
    extra = _slot_text(s.get("extra"), options, depth)
    body = "%s %s" % (str(accent).replace("_", " "), content)
    if extra:
        body += " %s" % extra
    return _with_brackets(s, body, options, depth)


def _speak_brace(s, options, depth):
    content = _slot_text(s.get("content"), options, depth)
    label = _slot_text(s.get("label"), options, depth)
    where = "under" if str(s.get("orientation", "under")) == "under" else "over"
    body = "%s, %s braced %s" % (content, where, label) if label \
        else "%s, %s braced" % (content, where)
    return _with_brackets(s, body, options, depth)


def _speak_stack(s, options, depth):
    base = _slot_text(s.get("base"), options, depth)
    over = _slot_text(s.get("over"), options, depth)
    under = _slot_text(s.get("under"), options, depth)
    parts = [base or "a symbol"]
    if over:
        parts.append("with %s above" % over)
    if under:
        parts.append("%s %s below" % ("and" if over else "with", under))
    return " ".join(parts)


def _speak_sized_delimiter(s, options, depth):
    """A delimiter at a fixed size, in the words a bracketed structure's
    delimiters are spoken in (_with_brackets): opening or closing by its
    role."""
    word = _bracket_word(s.get("delimiter") or "delimiter", 0)
    side = {"l": "open ", "r": "close "}.get(s.get("role"), "")
    return side + word


def _bounds_phrase(s, options, depth):
    lower = _slot_text(s.get("lower"), options, depth)
    upper = _slot_text(s.get("upper"), options, depth)
    if lower and upper:
        return " from %s to %s" % (lower, upper)
    if lower:
        return " over %s" % lower
    if upper:
        return " to %s" % upper
    return ""


def _speak_integral(s, options, depth):
    name = _INTEGRAL_WORDS.get(str(s.get("variant", "single")),
                               "the integral")
    body = "%s%s of %s" % (name, _bounds_phrase(s, options, depth),
                           _slot_text(s.get("integrand"), options, depth))
    return _with_brackets(s, body, options, depth)


def _speak_sum(s, options, depth):
    body = "the sum%s of %s" % (_bounds_phrase(s, options, depth),
                                _slot_text(s.get("summand"), options, depth))
    return _with_brackets(s, body, options, depth)


def _speak_product(s, options, depth):
    body = "the product%s of %s" % (
        _bounds_phrase(s, options, depth),
        _slot_text(s.get("multiplicand"), options, depth))
    return _with_brackets(s, body, options, depth)


def _speak_limit(s, options, depth):
    approach = _slot_text(s.get("approach"), options, depth)
    function = _slot_text(s.get("function"), options, depth)
    body = "the limit as %s of %s" % (approach, function) if approach \
        else "the limit of %s" % function
    return _with_brackets(s, body, options, depth)


def _speak_differential(s, options, depth):
    op = _slot_text(s.get("op"), options, depth) or "d"
    operand = _slot_text(s.get("operand"), options, depth)
    return _with_brackets(s, "%s %s" % (op, operand), options, depth)


def _rows_speech(rows, options, depth, label, row_is_slot=False):
    """Row-major reading of a grid, announced by position.

    Announcing "row 1", "row 2" is not decoration: without it a listener cannot
    tell where one row ends and the next begins, which makes a matrix
    unreadable by ear.

    `row_is_slot` (P6-N-06 audit fix): when True, each row IS the complete
    glyph-list (or string) content for that row -- Gathered's shape, one
    flat slot per row, not a list of per-column cells -- so it is passed to
    _slot_text ONCE as a whole rather than iterated cell-by-cell. Iterating
    it as cells was the actual defect this route had for Gathered: a row's
    own individual glyph-dict elements were each handed to _slot_text as if
    they were separate cells, and _slot_text indexes its argument
    positionally (`slot[i]`), so passing it one bare glyph dict raised
    `KeyError(0)` (a dict has no integer key 0). Matrix/Cases/Aligned rows
    genuinely are lists of cells and keep the unchanged default path."""
    if not rows:
        return ""
    parts = []
    for r_idx, row in enumerate(rows, 1):
        if row_is_slot:
            row_text = _slot_text(row, options, depth)
            if row_text:
                parts.append("%s %d, %s" % (label, r_idx, row_text))
            continue
        cells = row if isinstance(row, (list, tuple)) else [row]
        cell_texts = [_slot_text(c, options, depth) for c in cells]
        cell_texts = [c for c in cell_texts if c]
        if not cell_texts:
            continue
        parts.append("%s %d, %s" % (label, r_idx, ", ".join(cell_texts)))
    return "; ".join(parts)


def _speak_matrix(s, options, depth):
    rows = s.get("cells") or s.get("rows") or []
    n_rows = len(rows)
    n_cols = max((len(r) if isinstance(r, (list, tuple)) else 1)
                 for r in rows) if rows else 0
    head = "a %d by %d matrix" % (n_rows, n_cols)
    body = _rows_speech(rows, options, depth, "row")
    return "%s, %s, end matrix" % (head, body) if body else head


def _speak_cases(s, options, depth):
    rows = s.get("rows") or []
    body = _rows_speech(rows, options, depth, "case")
    return "cases, %s, end cases" % body if body else "cases"


def _speak_aligned(s, options, depth):
    rows = s.get("rows") or []
    body = _rows_speech(rows, options, depth, "line")
    return body or ""


def _speak_gathered(s, options, depth):
    """Gathered's rows are each a single flat slot (one expression per
    line), not a list of per-column cells like Aligned's -- P6-N-06 audit
    fix: this used to share _speak_aligned, whose row-of-cells reading
    raised KeyError(0) the moment it iterated a Gathered row's own glyph
    dicts as if each one were a separate cell."""
    rows = s.get("rows") or []
    body = _rows_speech(rows, options, depth, "line", row_is_slot=True)
    return body or ""


def _speak_line_break(s, options, depth):
    return ""


def _with_brackets(s, body, options, depth):
    """Wrap a structure's reading in its delimiters and trailing scripts.

    A bracketed structure carrying an exponent is the exact case where a naive
    reader goes wrong: "(a over b) squared" must not collapse to "a over b
    squared"."""
    brackets = s.get("brackets")
    if brackets:
        body = "open %s %s close %s" % (
            _bracket_word(brackets, 0), body, _bracket_word(brackets, 1))
    exponent = _slot_text(s.get("bracket_exponent"), options, depth)
    subscript = _slot_text(s.get("bracket_subscript"), options, depth)
    if exponent:
        body += " to the power of %s" % exponent
    if subscript:
        body += " sub %s" % subscript
    return body


def _bracket_word(brackets, side):
    """The spoken name of one side of a delimiter pair. `brackets` may be a
    pair, or a single name meaning a matched pair."""
    try:
        if isinstance(brackets, (list, tuple)) and len(brackets) > side:
            token = brackets[side]
        else:
            token = brackets
    except (TypeError, IndexError):
        return "bracket"
    token = str(token)
    if len(token) == 1:
        word = SYMBOL_WORDS.get(token)
        if word:
            return word.replace("open ", "").replace("close ", "")
    return token.replace("_", " ")


_MATH_HANDLERS = {
    "fraction": _speak_fraction,
    "sqrt": _speak_sqrt,
    "vector": _speak_vector,
    "brace": _speak_brace,
    "integral": _speak_integral,
    "sum": _speak_sum,
    "product": _speak_product,
    "limit": _speak_limit,
    "differential": _speak_differential,
    "matrix": _speak_matrix,
    "array": _speak_matrix,
    "cases": _speak_cases,
    "aligned": _speak_aligned,
    "gathered": _speak_gathered,
    "line_break": _speak_line_break,
    "stack": _speak_stack,
    "sized_delimiter": _speak_sized_delimiter,
}

# Every kind math_engine declares must have a handler, or a structure would be
# spoken as a generic phrase without anyone noticing. Cross-checked against the
# real KIND constants in the shipment proofs.
KNOWN_MATH_KINDS = frozenset(_MATH_HANDLERS)


# ---------------------------------------------------------------------------
# Segmentation
# ---------------------------------------------------------------------------

# Sentence-ending punctuation. The abbreviation guard below stops "Fig. 4" and
# "et al." from being split into fragments, which would make the reading stutter
# in precisely the documents this application is for.
_SENTENCE_END = ".?!"
_ABBREVIATIONS = frozenset([
    "fig", "figs", "eq", "eqs", "ref", "refs", "sec", "ch", "vol", "no",
    "pp", "p", "al", "cf", "e.g", "i.e", "viz", "etc", "approx", "resp",
    "dr", "prof", "mr", "mrs", "ms", "st", "vs", "ed", "eds", "trans",
])


# M-09 (2026-09-11 audit) fix: the same delimiter class re.split(r"[\s(\[]",
# ...) already used, kept here so _extend_trailing_token's manual scan and
# _ends_abbreviation's own reasoning about what counts as a delimiter can
# never drift apart from each other.
def _is_token_delimiter(ch):
    return ch.isspace() or ch in "(["


def _extend_trailing_token(token, fragment):
    """Incrementally extend the "trailing lexical token" _ends_abbreviation
    inspects, given a new spoken-text fragment about to be appended to the
    utterance buffer -- the M-09 (2026-09-11 audit) fix.

    Equivalent to re-deriving re.split(r"[\\s(\\[]", token + fragment)[-1]
    from scratch every time, but O(len(fragment)) instead of O(len of the
    whole buffer accumulated so far): a delimiter (whitespace, "(", or "[")
    anywhere in `fragment` resets the token to whatever follows the LAST
    such delimiter WITHIN fragment -- discarding everything before it,
    including the entire prior token, exactly as a fresh split would, since
    a delimiter always starts a fresh word. With no delimiter in
    `fragment`, the token simply grows by `fragment`. Periods are never
    delimiters, so a run of trailing periods (an abbreviation's own dots,
    or the sentence-ending period itself) always ends up IN the token,
    exactly as the substring-based version would have kept them for
    _ends_abbreviation's own rstrip(".") to strip."""
    if not fragment:
        return token
    last_delim = -1
    for i, ch in enumerate(fragment):
        if _is_token_delimiter(ch):
            last_delim = i
    if last_delim == -1:
        return token + fragment
    return fragment[last_delim + 1:]


def _ends_abbreviation(trailing_token):
    """True when a period follows a known abbreviation rather than ending a
    sentence.

    M-09 (2026-09-11 audit) fix: takes the trailing word-like token
    immediately before the period (see _extend_trailing_token), not the
    whole accumulated utterance buffer -- the abbreviation check never
    needed more than that one short token, and re-deriving it from the
    complete buffer at every candidate period (which only resets at a
    GENUINE sentence boundary, so it can grow across many rejected
    candidates first) was the measured O(document-length^2) cost. Every
    caller is responsible for keeping `trailing_token` in exact lockstep
    with what it would have joined into that buffer; the check itself
    (rstrip trailing periods, lowercase, strip surrounding .,;: , membership
    in _ABBREVIATIONS) is byte-for-byte unchanged."""
    tail = trailing_token.rstrip(".")
    return tail.lower().strip(".,;:") in _ABBREVIATIONS


def _glyph_speech(glyph, options, number_for):
    """One live Glyph as speech, or "" when it contributes nothing spoken."""
    # The two indivisible reference atoms are dispatched by identity FIRST.
    # Each carries its own display ``structure`` (a citation / equation-ref
    # metrics object, NOT a math structure), so the generic structure ->
    # speak_math branch below would otherwise intercept them and voice both as
    # the "a math structure" fallback.  A MathContainer -- and every other
    # structure-bearing atom -- is not one of these types, so it still falls
    # through to the structure branch unchanged.
    kind = type(glyph).__name__
    if kind == "CitationGlyph":
        if not options.speak_citations:
            return ""
        # What the page prints for it (its structure's display: the list the
        # numbering pass resolved -- a \nocite prints, and says, nothing);
        # before the pass has resolved it, its keys.
        structure = getattr(glyph, "structure", None)
        if getattr(structure, "list", None) is not None:
            return structure.display
        if getattr(structure, "display", None) == "":
            return ""
        keys = getattr(glyph, "cite_keys", None) or (
            (glyph.cite_key,) if getattr(glyph, "cite_key", None) else ())
        return "citation %s" % ", ".join(keys) if keys else ""
    if kind == "EquationRefGlyph":
        if not options.speak_equation_numbers:
            return ""
        number = number_for(getattr(glyph, "eq_key", None)
                            or getattr(glyph, "key", None))
        return "equation %s" % number if number is not None else "an equation"
    structure = getattr(glyph, "structure", None)
    if structure is not None:
        if not options.speak_math:
            return ""
        try:
            spoken = speak_math(structure.to_dict(), options)
        except Exception:
            spoken = "a math structure"
        if options.speak_equation_numbers and getattr(glyph, "eq_numbered",
                                                      False):
            number = number_for(getattr(glyph, "eq_key", None))
            if number is not None:
                return "equation %s, %s" % (number, spoken)
        return spoken
    char = getattr(glyph, "char", "")
    return char if isinstance(char, str) else ""


def _live_script_key(glyph):
    """(('sup'|'sub'), level) for a plain scripted live Glyph, groupable with
    its neighbours by segment_document; None for anything else.

    A CitationGlyph or EquationRefGlyph, or any glyph carrying its own math
    `structure`, already returns one complete phrase from _glyph_speech on
    its own and is never grouped -- this fixes script state being ignored
    for a plain scripted glyph run (finding P2-H6, 2026-09-02 audit: live
    inline "x^2" was previously spoken as plain "x2", with the superscript
    dropped entirely), not the reference/structure dispatch above it, which
    was already correct and stays untouched."""
    kind = type(glyph).__name__
    if kind in ("CitationGlyph", "EquationRefGlyph"):
        return None
    if getattr(glyph, "structure", None) is not None:
        return None
    sup = getattr(glyph, "superscript_level", None) or 0
    sub = getattr(glyph, "subscript_level", None) or 0
    if sup:
        return ("sup", sup)
    if sub:
        return ("sub", sub)
    return None


def _equation_numbers(pages):
    """A resolver from an equation key to its document number, from the module
    that owns numbering.

    Returns a callable ``number_for(eq_key)`` giving the 1-based number of a
    numbered equation, or ``None`` for an unnumbered or dangling key.  Reusing
    monolith_core.equation_numbering -- both its ``assign_numbers`` and its
    ``resolve``, which normalises the key exactly as the canvas does -- means a
    spoken number can never disagree with the number on the page.  Guarded: any
    numbering failure degrades to a resolver that returns ``None`` for every
    key, i.e. unnumbered reading."""
    try:
        from monolith_core.equation_numbering import assign_numbers, resolve
        _ordered, mapping = assign_numbers(pages)
        return lambda eq_key: resolve(eq_key, mapping)
    except Exception:
        return lambda eq_key: None


def _peek_char(glyphs, index):
    """The plain character at `glyphs[index]`, or "" when that position is
    out of range, a citation/equation-ref glyph, or one carrying its own
    math structure -- none of which are ordinary prose characters, so none
    can ever continue a decimal number, an ellipsis run, or an
    abbreviation's internal period (finding P2-M8, 2026-09-02 audit).  Used
    only to decide whether a NEARBY period is a genuine sentence boundary,
    never to speak anything: returning "" for an ambiguous position always
    means "treat the period as ending a sentence", which is the existing,
    already-correct default this function only ever narrows, never widens."""
    if not (0 <= index < len(glyphs)):
        return ""
    g = glyphs[index]
    if type(g).__name__ in ("CitationGlyph", "EquationRefGlyph"):
        return ""
    if getattr(g, "structure", None) is not None:
        return ""
    c = getattr(g, "char", "")
    return c if isinstance(c, str) and len(c) == 1 else ""


def _decimal_or_abbrev_period(glyphs, end_index):
    """True when the "." at `glyphs[end_index]` is a decimal point, part of
    an ellipsis run, or the first period of a multi-period
    abbreviation/initialism like "e.g." or "i.e." -- and therefore NOT a
    sentence boundary even though "." is sentence-ending punctuation on its
    own (finding P2-M8, 2026-09-02 audit: digit-dot-digit split into two
    utterances, each period of an ellipsis became its own utterance, and
    "e.g."'s FIRST period split before the abbreviation was even complete,
    since the existing backward-only check can only recognise "e.g" once
    the buffer reaches its final period).  Only called once the caller
    already knows `glyphs[end_index]` IS ".": "?" and "!" are unambiguous in
    this application's technical/academic prose and were never part of the
    reported failures, so they keep exactly their previous behaviour."""
    nxt = _peek_char(glyphs, end_index + 1)
    if not nxt:
        return False
    if nxt.isdigit() and _peek_char(glyphs, end_index - 1).isdigit():
        return True                # e.g. "3.14"
    if nxt == ".":
        return True                # mid-ellipsis; only the run's LAST
                                    # period is ever a candidate
    if nxt.isalpha() and nxt.islower():
        return True                # e.g. "e.g." / "i.e." -- an internal
                                    # abbreviation period, not a sentence end
    return False


def segment_document(pages, options=DEFAULT_OPTIONS, start=None):
    """Every page of `pages` as an ordered tuple of Utterance.

    `start` is an optional (page_idx, glyph_idx) to begin from, so reading can
    start at the caret instead of always at the top.

    Each Utterance carries the half-open glyph span it was built from, which is
    what lets the canvas highlight exactly the text being spoken. Reading is
    strictly non-mutating: nothing here writes to a glyph, a page or the
    document.
    """
    number_for = _equation_numbers(pages)
    start_page, start_glyph = (start if start else (0, 0))
    out = []
    for page_idx, page in enumerate(pages or []):
        if page_idx < start_page:
            continue
        glyphs = list(getattr(page, "glyphs", ()) or ())
        # Always segment the page from its beginning, then drop what precedes
        # the start point. Beginning mid-run instead would start the reader in
        # the middle of a word and hand back a fragment; a listener asking to
        # read "from here" means from the sentence they are sitting in.
        first = 0
        buffer_parts = []
        # M-09 (2026-09-11 audit) fix: the trailing word-like token before
        # the current position, maintained incrementally in exact lockstep
        # with buffer_parts (same append site, same reset site) -- see
        # _extend_trailing_token / _ends_abbreviation for why this replaces
        # re-deriving it from the whole buffer at every candidate period.
        trailing_token = ""
        span_start = None
        index = first
        while index < len(glyphs):
            glyph = glyphs[index]
            key = _live_script_key(glyph)
            if key is None:
                spoken = _glyph_speech(glyph, options, number_for)
                run_len = 1
                last_glyph = glyph
            else:
                run = [glyph]
                j = index + 1
                while (j < len(glyphs)
                       and _live_script_key(glyphs[j]) == key):
                    run.append(glyphs[j])
                    j += 1
                kind, _level = key
                spoken = _script_phrase(
                    kind, [getattr(g, "char", "") for g in run])
                run_len = len(run)
                last_glyph = run[-1]
            if spoken:
                if span_start is None:
                    span_start = index
                buffer_parts.append(spoken)
                trailing_token = _extend_trailing_token(trailing_token, spoken)
            raw = getattr(last_glyph, "char", "")
            end_index = index + run_len - 1
            if (isinstance(raw, str) and raw in _SENTENCE_END
                    and span_start is not None
                    and not (raw == "."
                             and _decimal_or_abbrev_period(glyphs, end_index))
                    and not _ends_abbreviation(trailing_token)):
                text = _tidy(speak_text("".join(buffer_parts))
                             if _all_plain(buffer_parts)
                             else " ".join(buffer_parts))
                if text:
                    out.append(
                        Utterance(text, page_idx, span_start, end_index + 1))
                buffer_parts = []
                trailing_token = ""
                span_start = None
            index += run_len
        if span_start is not None and buffer_parts:
            text = _tidy(speak_text("".join(buffer_parts))
                         if _all_plain(buffer_parts)
                         else " ".join(buffer_parts))
            if text:
                out.append(Utterance(text, page_idx, span_start, len(glyphs)))
    if start:
        out = [u for u in out
               if u.page_idx > start_page
               or (u.page_idx == start_page and u.end_glyph > start_glyph)]
    return tuple(out)


def _all_plain(parts):
    """True when every buffered fragment is a single raw character, meaning the
    buffer is ordinary prose and should be spoken as one run rather than as
    space-separated tokens."""
    return all(isinstance(p, str) and len(p) == 1 for p in parts)


def utterance_at(utterances, page_idx, glyph_idx):
    """The index of the utterance covering a glyph position, or None. Used to
    resume reading from the caret."""
    for position, utt in enumerate(utterances):
        if (utt.page_idx == page_idx
                and utt.start_glyph <= glyph_idx < utt.end_glyph):
            return position
    return None


def first_utterance_at_or_after(utterances, page_idx, glyph_idx):
    """The index of the first utterance beginning at or after
    (page_idx, glyph_idx), or None when no utterance remains from there
    onward (P4-N-02 audit fix).

    utterance_at only ever matches an utterance the position falls STRICTLY
    inside; a position sitting between utterances -- most commonly the
    document's own end, but also any gap the segmenter didn't include in an
    utterance's span -- returns None from that lookup with no further
    guidance. This is the "keep going from here" fallback for exactly that
    case: it assumes utterances are in document order (page, then position
    within the page), which segment_document already guarantees, and
    returns the first one that has not already finished by this point."""
    for position, utt in enumerate(utterances):
        if utt.page_idx > page_idx:
            return position
        if utt.page_idx == page_idx and utt.start_glyph >= glyph_idx:
            return position
    return None


def word_span(utterance, start, length):
    """Map a word boundary inside an utterance back to a glyph span.

    QTextToSpeech reports progress as a character offset into the text it was
    given; the canvas needs a glyph range. The mapping is proportional across
    the utterance's span, which is exact for plain prose and a close
    approximation where one glyph expanded into several spoken words (a math
    structure). It is deliberately clamped to the utterance's own span so a
    highlight can never escape the sentence being read.
    """
    total = max(1, len(utterance.text))
    width = max(1, utterance.end_glyph - utterance.start_glyph)
    try:
        begin = int(start)
        size = max(1, int(length))
    except (TypeError, ValueError):
        return (utterance.start_glyph, utterance.end_glyph)
    first = utterance.start_glyph + int(width * (begin / total))
    last = utterance.start_glyph + int(width * ((begin + size) / total)) + 1
    first = max(utterance.start_glyph, min(first, utterance.end_glyph - 1))
    last = max(first + 1, min(last, utterance.end_glyph))
    return (first, last)
