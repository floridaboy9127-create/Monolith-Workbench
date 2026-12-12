"""WP-12.2 -- detection: structural and definedness validation of the LaTeX
this project emits.

Qt-free, stdlib-only, ADVISORY.  Nothing in this module changes a document, a
box, a glyph or an emission.  It reads LaTeX source and returns a list of
:class:`ValidationIssue` records.  It never raises on malformed input -- a
validator that crashes on the thing it was written to inspect is not a
validator.

TWO INDEPENDENT CHECKS
======================

**Structural** -- a pushdown automaton over the closed subset the emitter
actually produces.  Brace depth, math mode, environment stack, ``\\left`` /
``\\right`` delimiter stack, and the cross-nesting rules between them.

**Definedness** -- every control sequence and every environment the source
names must exist under the document's OWN preamble.  ``\\foo`` is
syntactically perfect, so no parser can catch it; the format has to be asked.

WHY THE GRAMMAR IS DERIVED BY DRIVING THE EMITTER, NOT BY READING IT
====================================================================

An AST scan of all 38 ``to_latex`` bodies in ``math_engine.py`` yields 25
control sequences and 3 environments.  Driving the real emitter across every
registered kind and option axis yields 37 control words and ELEVEN
environments -- ``bmatrix* pmatrix* vmatrix* Vmatrix* Bmatrix* matrix*``
are built character by character inside ``Matrix._matrix_env_latex`` and
``rcases`` inside ``Cases.to_latex``, so none of the six appears as a literal
anywhere.  The scan also yields ``r@@t`` and ``leqfoo``, which are docstring
artefacts, and ``\\r@@t`` is in fact a real, DEFINED internal LaTeX macro.

That is the measured reason the build sheet rejects a hand-maintained command
whitelist, and the reason this module asks the format instead.

WHAT THE MEASUREMENTS FORCED INTO THE DESIGN
============================================

Each of the following was measured against real pdflatex and the real emitter
before a line of this module was written.  Each one is a defect this module
would otherwise have shipped.

1.  **``\\ifcsname`` is the correct primitive, and it does not create the
    control sequence.**  503 names were probed in a single compile; afterwards
    ``\\ifdefined\\foo`` still reported UNDEFINED.  ``\\csname`` DOES create an
    undefined name as ``\\relax``, which would make every probe report DEFINED
    from the second run onward.  One compile, 503 names, 188 ms.

2.  **Environments probe by the same mechanism.**  ``\\begin{bmatrix*}``
    resolves ``\\bmatrix*``; it reads UNDEFINED under ``amsmath`` alone and
    DEFINED once ``mathtools`` is loaded.  One probe covers both token classes.

3.  **The preamble must be an input, never a constant.**  Under the exporter's
    static fallback preamble ``\\scalebox`` reads UNDEFINED (``graphicx`` is
    conditional) and ``\\oiint`` reads UNDEFINED (it is defined by the
    exporter's own macro block).  ``monolith_qt/commands.py::_build_preamble``
    is document-conditional, and this module is Qt-free and cannot import it,
    so the preamble text is a parameter.

4.  **``@`` is a letter only between ``\\makeatletter`` and ``\\makeatother``,
    and the exporter emits both.**  Its integral macro block is wrapped in
    them and contains ``\\m@th``, ``\\Monolith@oibox`` and ``\\@ifundefined``.
    A tokenizer that does not track that catcode state splits ``\\m@th`` into
    ``\\m`` + ``@th`` and reports ``m`` as an undefined command -- a false
    positive on the exporter's own preamble.  ``\\ifcsname`` itself resolves
    ``@``-bearing names with no ``\\makeatletter`` in force; that was measured
    too (``@arstrut`` D, ``m@th`` D, ``nosuch@thing`` U).

5.  **The exporter emits TeX comments.**  Seven ``%``-at-end-of-line
    continuations inside ``\\Monolith@oiring``.  Without comment handling the
    remainder of those lines is tokenized as live source.

6.  **Escaped specials must be single inert tokens.**  The exporter escapes
    ``\\ & % $ # _ { } ~ ^`` in text.  A tokenizer that treats ``\\{`` as a
    group open reports every document containing a literal brace in prose as
    unbalanced.

7.  **A delimiter is whatever token follows ``\\left``.**  The real emissions
    use ``\\left(``, ``\\left[``, ``\\left|``, ``\\left\\{``, ``\\left\\|`` and
    ``\\left\\langle``.  TeX takes the next token as the delimiter, so this
    module does the same rather than carrying a delimiter whitelist that would
    drift from the bracket tables.

8.  **A name defined by the source itself is not undefined.**  The exporter's
    preamble defines ``\\Monolith@oiring``, ``\\Monolith@oibox``, ``\\oiint``
    and ``\\oiiint`` with ``\\providecommand`` and ``\\newsavebox``.  Probing
    those against a preamble that does not yet contain them would report the
    exporter's own output as broken.  Definitions are collected from the source
    and excluded.

NEVER A FALSE POSITIVE ON DEFINEDNESS
=====================================

Where the format cannot be asked -- pdflatex absent, the probe failed to
compile, the name is not safely probeable -- the answer is :data:`UNKNOWN`,
never :data:`UNDEFINED`.  Only :data:`UNDEFINED` produces an issue.

RECORDS
=======

:class:`ValidationIssue` is this module's own record.  It does not reuse,
subclass or import ``CompilerDiagnostic``, which is protected and must stay
byte-identical.

OUT OF SCOPE, STATED RATHER THAN ASSUMED
========================================

* ``verbatim``-like environments and ``\\verb``.  The emitter produces neither
  -- every occurrence of the string "verb" in ``commands.py`` is the English
  word "verbatim" in a comment.  A ``\\verb`` in hand-written source would be
  tokenized as ordinary LaTeX; this module does not claim otherwise.
* Control SYMBOLS (``\\,``, ``\\;``, ``\\!``, ``\\\\``) are not definedness
  probed.  Their names are single non-letter characters and cannot be written
  into an ``\\ifcsname`` argument without catcode manipulation this module does
  not perform.  They are reported :data:`UNKNOWN` if asked, never UNDEFINED.
* Catcode changes other than ``\\makeatletter`` / ``\\makeatother``.  The
  emitter performs none.
"""

import hashlib
import os
import re
import shutil
import tempfile
import time

from monolith_core.latex_security import (
    PDFLATEX_SECURITY_ARGS, hardened_tex_environment)
from monolith_core.process_jobs import run_supervised_process

__all__ = [
    "TOKEN_TEXT", "TOKEN_CONTROL_WORD", "TOKEN_CONTROL_SYMBOL",
    "TOKEN_GROUP_OPEN", "TOKEN_GROUP_CLOSE", "TOKEN_MATH_SHIFT",
    "TOKEN_MATH_SHIFT_DISPLAY", "TOKEN_ALIGN", "TOKEN_SUPERSCRIPT",
    "TOKEN_SUBSCRIPT", "TOKEN_PARAMETER", "TOKEN_ACTIVE", "TOKEN_COMMENT",
    "Token", "tokenize",
    "SEVERITY_ERROR", "SEVERITY_WARNING",
    "ValidationIssue", "ValidationReport",
    "StackNode", "STACK_GROUP", "STACK_MATH", "STACK_ENVIRONMENT",
    "STACK_DELIMITER",
    "validate_structure", "IncrementalValidator",
    "collect_control_words", "collect_environment_names",
    "collect_defined_names",
    "DEFINED", "UNDEFINED", "UNKNOWN",
    "PROBE_RESULT_FILENAME", "probe_source", "default_pdflatex_compile",
    "DefinednessProbe", "probe_definedness",
    "validate",
]


# ---------------------------------------------------------------------------
# Token kinds
# ---------------------------------------------------------------------------

TOKEN_TEXT = "text"
TOKEN_CONTROL_WORD = "control_word"
TOKEN_CONTROL_SYMBOL = "control_symbol"
TOKEN_GROUP_OPEN = "group_open"
TOKEN_GROUP_CLOSE = "group_close"
TOKEN_MATH_SHIFT = "math_shift"
TOKEN_MATH_SHIFT_DISPLAY = "math_shift_display"
TOKEN_ALIGN = "align"
TOKEN_SUPERSCRIPT = "superscript"
TOKEN_SUBSCRIPT = "subscript"
TOKEN_PARAMETER = "parameter"
TOKEN_ACTIVE = "active"
TOKEN_COMMENT = "comment"
# A catcode-sensitive region, in ``tokenize``'s ``verbatim`` mode only: an
# inline verbatim command (``\\verb``, ``\\verb*``, ``\\lstinline``,
# ``\\mintinline``: ``value`` is the command's name, ``*`` included) or a
# verbatim environment (``value`` is the environment's name), its ``raw`` the
# exact region from the backslash through the closing delimiter or the
# ``\\end{...}``. What it holds is not LaTeX, so it is not tokenized.
TOKEN_VERBATIM = "verbatim"

# The environments whose body LaTeX reads verbatim, each closed by exactly
# ``\\end{<name>}`` (the kernel's verbatim, fancyvrb and listings all search
# for that string): the kernel's two, fancyvrb's, listings', minted's and the
# comment package's.
VERBATIM_ENVIRONMENTS = frozenset((
    "verbatim", "verbatim*", "Verbatim", "Verbatim*", "BVerbatim",
    "LVerbatim", "lstlisting", "minted", "comment",
))
# The inline verbatim commands, each with its arguments before the
# verbatim text: ``[`` an optional argument, ``{`` a mandatory one.
_INLINE_VERBATIM = {"verb": "", "lstinline": "[", "mintinline": "[{"}
# The commands that read a braced argument under catcodes of their own, so
# that no comment, math shift or other special character in it is read as
# LaTeX: url.sty's \url and \path (\Url: every special character made other
# but the braces) and hyperref's \nolinkurl (\hyper@normalise: % and # made
# active, the line ends active), and the first argument of hyperref's \href
# (\hyper@normalise too) -- ``[`` an optional argument before it.  The
# braces still nest, and a backslash escapes none of them (_url_group_end).
# In ``tokenize``'s ``verbatim`` mode only.
_URL_ARGUMENT = {"url": "", "path": "", "nolinkurl": "", "href": "["}
# url.sty also reads a \url whose argument is not braced: from its first
# character, the delimiter, up to that character's next occurrence
# (\Url@y) -- one TOKEN_VERBATIM region, as \verb's.  Not \path's: TikZ's
# \path takes its options and coordinates unbraced.
_URL_DELIMITED = frozenset(("url",))

# TeX's own catcode-13 character.  Inert here.
_ACTIVE_CHARS = frozenset("~")

_LETTERS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")

# The three control words after which the very next token is a DELIMITER
# rather than ordinary source (TeX takes the next token, whatever it is).
DELIMITER_INTRODUCERS = frozenset(("left", "right", "middle"))

# Inline / display math opened and closed by a control symbol rather than a
# math shift character.  The emitter uses ``$...$`` only, but the build
# sheet's grammar names these and hand-written source uses them.
_MATH_OPEN_SYMBOLS = {"(": "inline-paren", "[": "display-bracket"}
_MATH_CLOSE_SYMBOLS = {")": "inline-paren", "]": "display-bracket"}


class Token(object):
    """One lexical token, carrying its exact character-index span and
    line/column.

    LQ-01 (Phase 2 audit): ``start``/``end`` were documented as a "byte
    span" here and on every other position field in this module, but they
    are Python string (codepoint) indices -- ``tokenize`` walks ``source``
    with ``source[index]``/``len(source)``, native Python character
    indexing, never UTF-8 byte counting. The two coincide only for pure
    ASCII source; for any accented character, emoji, or astral-plane math
    symbol, a true UTF-8 byte offset and this value diverge (confirmed
    directly: in ``tokenize("é\\alpha")``, ``\\alpha`` is reported starting
    at index 1, but the true UTF-8 byte offset of that backslash is 2,
    since "é" is 2 bytes). No current Qt consumer treats these as byte
    offsets, so this is a documentation correction, not a behavior change:
    ``source[tok.start:tok.end] == tok.raw`` continues to hold exactly as
    before, because both sides already used the same (character) indexing.

    ``value`` is the token's meaning, not its raw text: for a control word it
    is the name without the backslash, for a control symbol the single
    character after the backslash, for text the raw run.  ``raw`` is always
    the exact source slice, so ``source[tok.start:tok.end] == tok.raw`` holds
    for every token.
    """

    __slots__ = ("kind", "value", "raw", "start", "end", "line", "column",
                 "at_letter", "delimiter_pending")

    def __init__(self, kind, value, raw, start, end, line, column, at_letter,
                 delimiter_pending=False):
        self.kind = kind
        self.value = value
        self.raw = raw
        self.start = int(start)
        self.end = int(end)
        self.line = int(line)
        self.column = int(column)
        # The catcode state of ``@`` in force AFTER this token.  Retained so
        # an incremental re-scan can resume with the right lexer state instead
        # of re-reading the prefix to rediscover it.
        self.at_letter = bool(at_letter)
        # Whether the NEXT token is a \left / \right / \middle delimiter.  The
        # lexer emits a delimiter as its own single-character token rather than
        # merging it into a text run, so this is lexer state and must be
        # carried across an incremental resume exactly like ``at_letter``.
        self.delimiter_pending = bool(delimiter_pending)

    def __repr__(self):
        return "Token(%s, %r, %d:%d)" % (self.kind, self.value,
                                         self.line, self.column)

    def __eq__(self, other):
        """Complete resume-state equality: two tokens are equal only when
        every field a resumed incremental scan depends on matches, not just
        their lexical content (P6-N-03 audit fix -- delimiter_pending was
        previously omitted despite its own comment stating it must be
        carried across a resume exactly like at_letter, which was already
        included)."""
        if not isinstance(other, Token):
            return NotImplemented
        return (self.kind == other.kind and self.value == other.value
                and self.raw == other.raw and self.start == other.start
                and self.end == other.end and self.line == other.line
                and self.column == other.column
                and self.at_letter == other.at_letter
                and self.delimiter_pending == other.delimiter_pending)

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self):
        return hash((self.kind, self.value, self.start, self.end))


def _line_column(source, index, line_starts):
    """1-based line and column for a character index (LQ-01, Phase 2 audit:
    a Python string index, not a UTF-8 byte offset -- see Token's
    docstring), by binary search."""
    low, high = 0, len(line_starts) - 1
    while low < high:
        mid = (low + high + 1) // 2
        if line_starts[mid] <= index:
            low = mid
        else:
            high = mid - 1
    return low + 1, index - line_starts[low] + 1


def _line_starts(source):
    starts = [0]
    for match in re.finditer("\n", source):
        starts.append(match.end())
    return starts


def _matching_end(source, index, opener, closer, escapes, memo):
    """The index just past the ``closer`` balancing the ``opener`` at
    ``index`` (which must hold it), or None when the source ends first; with
    ``escapes`` a backslash hides the character after it (``\\{`` opens
    nothing), else every ``opener`` and ``closer`` counts.

    The pass that decides ``index`` passes every opener nested in it, and so
    decides each of theirs as well -- the closer that balances it, or None if
    the source ends with it still open. ``memo`` (one per ``tokenize`` call,
    since its answers belong to one ``source``) keeps them, so an opener
    never closed costs one pass over the rest of the source, not one pass for
    each opener that follows it."""
    table = memo.setdefault((opener, closer, escapes), {})
    if index in table:
        return table[index]
    if source[index:index + 1] != opener:
        raise ValueError("no %r at %d to balance" % (opener, index))
    open_at = []
    length = len(source)
    at = index
    while at < length:
        char = source[at]
        if escapes and char == "\\":
            at += 2
            continue
        if char == opener:
            open_at.append(at)
        elif char == closer:
            opened = open_at.pop()
            table[opened] = at + 1
            if opened == index:
                return at + 1
        at += 1
    for opened in open_at:
        table[opened] = None
    return None


def _balanced_end(source, index, opener, closer, memo):
    """The index just past the ``closer`` balancing the ``opener`` at
    ``index``, a backslash hiding the character after it, or None when the
    source ends first (:func:`_matching_end`)."""
    return _matching_end(source, index, opener, closer, True, memo)


def _inline_verbatim_end(source, index, name, memo):
    """The end of the inline verbatim command ``name`` whose name ends at
    ``index`` (spaces after it already skipped, as TeX skips them): its
    arguments (``_INLINE_VERBATIM``), then the verbatim text between a
    delimiter character and its next occurrence on the same line -- or, for
    ``\\lstinline`` / ``\\mintinline``, in braces. None when the source
    does not hold a complete one, which LaTeX would refuse too."""
    length = len(source)
    if name == "verb" and index < length and source[index] == "*":
        index += 1
    for arg in _INLINE_VERBATIM[name]:
        if arg == "[":
            if index < length and source[index] == "[":
                index = _balanced_end(source, index, "[", "]", memo)
        else:
            if index < length and source[index] == "{":
                index = _balanced_end(source, index, "{", "}", memo)
            else:
                return None
        if index is None:
            return None
    if index >= length:
        return None
    delimiter = source[index]
    if delimiter == "{" and name != "verb":
        return _balanced_end(source, index, "{", "}", memo)
    if delimiter in " \t\r\n" or delimiter.isalpha():
        return None
    close = source.find(delimiter, index + 1)
    newline = source.find("\n", index + 1)
    if close == -1 or (newline != -1 and newline < close):
        return None
    return close + 1


def _argument_start(source, index):
    """Where the argument of a control word whose name ends at ``index``
    begins: past the spaces TeX skips after the name, and one line end with
    the spaces after it (TeX skips them too: a line end after a control word
    is no space)."""
    length = len(source)
    while index < length and source[index] in " \t":
        index += 1
    if index < length and source[index] == "\n":
        index += 1
        while index < length and source[index] in " \t":
            index += 1
    return index


def _url_delimited_end(source, index):
    """The end of url.sty's delimited argument (``\\url|...|``) whose
    delimiter is at ``index``: just past that character's next occurrence,
    or None when there is none (or ``index`` holds no delimiter: a brace or
    a space -- \\Url reads a braced argument, a closing brace is no
    argument, the spaces it skips -- or a letter, which the control word's
    name has taken).  Every other character is one: \\Url has made it other
    (``%`` and ``\\`` too) before it reads the delimiter."""
    if index >= len(source):
        return None
    delimiter = source[index]
    if delimiter in "{} \t\r\n" or delimiter.isalpha():
        return None
    close = source.find(delimiter, index + 1)
    if close == -1:
        return None
    return close + 1


def _url_group_end(source, index, memo):
    """The index just past the brace closing the braced argument of a
    _URL_ARGUMENT command opening at ``index``, or None when the source ends
    first: the braces nest, a backslash escaping none of them -- url.sty's
    \\Url has made the backslash other, so ``\\path{C:\\temp\\}`` ends at its
    last brace.  hyperref reads its arguments with the backslash an escape:
    the same brace closes them unless a ``\\{`` or ``\\}`` stands unpaired in
    them (the importer reports such a URL: import_adapter_latex)."""
    return _matching_end(source, index, "{", "}", False, memo)


def _url_argument_tokens(source, index, before, at_letter, line_starts, emit,
                         tokens, memo):
    """The tokens of a :data:`_URL_ARGUMENT` command's argument, the
    command's name (and the spaces after it) ending at ``index``: its
    optional argument when ``before`` is ``[`` and one is given, tokenized
    as LaTeX (appended to ``tokens``), then its braced argument as the
    command reads it -- its braces (``emit``) and, between them, its text
    as one TOKEN_TEXT, comment characters, math shifts and the rest as
    written.  Returns where tokenizing goes on: past the braced argument,
    or, with none (no brace, or one never closed), where it stood."""
    length = len(source)
    start = _argument_start(source, index)
    if before == "[" and start < length and source[start] == "[":
        end = _balanced_end(source, start, "[", "]", memo)
        if end is None:
            return index
        tokens.extend(tokenize(source[:end], index, at_letter, line_starts,
                               verbatim=True))
        index = end
        start = _argument_start(source, end)
    if start >= length or source[start] != "{":
        return index
    close = _url_group_end(source, start, memo)
    if close is None:
        return index
    emit(TOKEN_GROUP_OPEN, "{", start, start + 1)
    if close - 1 > start + 1:
        emit(TOKEN_TEXT, source[start + 1:close - 1], start + 1, close - 1)
    emit(TOKEN_GROUP_CLOSE, "}", close - 1, close)
    return close


_BEGIN_NAME = re.compile(r"[ \t]*\{([A-Za-z]+\*?)\}")


def tokenize(source, start_offset=0, at_letter=False, line_starts=None,
             delimiter_pending=False, verbatim=False):
    """Tokenize ``source[start_offset:]`` and return a list of :class:`Token`.

    ``at_letter`` is the catcode state of ``@`` in force at ``start_offset``;
    it is threaded through so an incremental re-scan can resume mid-document
    without re-reading the prefix.  ``line_starts`` may be supplied to avoid
    recomputing line boundaries on every call.

    Whitespace outside a text run produces no token.  Every other byte of the
    source belongs to exactly one token, so the token list is a partition of
    the scanned range and positions are exact.

    With ``verbatim``, each catcode-sensitive region -- an inline verbatim
    command, url.sty's delimited ``\\url|...|`` or a
    :data:`VERBATIM_ENVIRONMENTS` environment -- is one
    :data:`TOKEN_VERBATIM` token instead of being read as LaTeX (the reading
    author-written source needs; the emitter's own output holds none, and
    without the flag the scan is exactly as before), and the braced argument
    of a :data:`_URL_ARGUMENT` command is its braces with its text between
    them as one :data:`TOKEN_TEXT` (_url_argument_tokens). A region LaTeX
    itself could not close -- ``\\verb`` running into the end of its line,
    an environment with no ``\\end`` -- is not one: ``\\verb`` is then read
    as a command, and an unclosed environment runs to the end of the source.
    """
    if line_starts is None:
        line_starts = _line_starts(source)

    # What the scans for a closing brace or bracket decided about this
    # source (_matching_end).
    memo = {}
    tokens = []
    length = len(source)
    index = int(start_offset)
    at_letter = bool(at_letter)
    # Set when the previous emitted token was \left / \right / \middle, so the
    # single character that follows is emitted as its own token rather than
    # being merged into a text run.  TeX takes exactly one token there.
    delimiter_pending = bool(delimiter_pending)

    def emit(kind, value, start, end, pending=False):
        line, column = _line_column(source, start, line_starts)
        tokens.append(Token(kind, value, source[start:end], start, end,
                            line, column, at_letter, pending))

    while index < length:
        char = source[index]

        if char == "\\":
            start = index
            index += 1
            if index >= length:
                # A lone trailing backslash.  Emitted as a control symbol with
                # an empty value; validate_structure reports it.
                emit(TOKEN_CONTROL_SYMBOL, "", start, index)
                delimiter_pending = False
                continue
            following = source[index]
            is_letter = following in _LETTERS or (at_letter
                                                  and following == "@")
            if is_letter:
                while index < length:
                    nxt = source[index]
                    if nxt in _LETTERS or (at_letter and nxt == "@"):
                        index += 1
                    else:
                        break
                name = source[start + 1:index]
                if verbatim:
                    region_end = None
                    region_value = name
                    if name in _INLINE_VERBATIM:
                        after = index
                        while after < length and source[after] in " \t":
                            after += 1
                        region_end = _inline_verbatim_end(source, after, name,
                                                          memo)
                        if (region_end is not None and name == "verb"
                                and source[after] == "*"):
                            region_value = "verb*"
                    elif name == "begin":
                        match = _BEGIN_NAME.match(source, index)
                        if match and match.group(1) in VERBATIM_ENVIRONMENTS:
                            region_value = match.group(1)
                            closing = "\\end{%s}" % region_value
                            found = source.find(closing, match.end())
                            region_end = (length if found == -1
                                          else found + len(closing))
                    elif name in _URL_DELIMITED:
                        region_end = _url_delimited_end(
                            source, _argument_start(source, index))
                    if region_end is not None:
                        emit(TOKEN_VERBATIM, region_value, start, region_end)
                        index = region_end
                        delimiter_pending = False
                        continue
                delimiter_pending = name in DELIMITER_INTRODUCERS
                emit(TOKEN_CONTROL_WORD, name, start, index,
                     delimiter_pending)
                if name == "makeatletter":
                    at_letter = True
                    tokens[-1].at_letter = True
                elif name == "makeatother":
                    at_letter = False
                    tokens[-1].at_letter = False
                # TeX discards the spaces after a control word.  They carry no
                # structure, and skipping them here keeps a delimiter that is
                # separated from its introducer by a space -- which the real
                # emissions contain, e.g. ``\left\langle `` -- from being read
                # as the delimiter itself.
                while index < length and source[index] in " \t":
                    index += 1
                if verbatim and name in _URL_ARGUMENT:
                    index = _url_argument_tokens(
                        source, index, _URL_ARGUMENT[name], at_letter,
                        line_starts, emit, tokens, memo)
                    if tokens:
                        at_letter = tokens[-1].at_letter
                continue
            index += 1
            emit(TOKEN_CONTROL_SYMBOL, following, start, index)
            delimiter_pending = False
            continue

        if char == "%":
            start = index
            while index < length and source[index] != "\n":
                index += 1
            emit(TOKEN_COMMENT, source[start + 1:index], start, index,
                 delimiter_pending)
            # TeX also discards the newline and the following line's leading
            # whitespace.  Neither carries structure; both are skipped here so
            # a comment cannot separate a delimiter from its introducer.
            if index < length:
                index += 1
            continue

        if char == "{":
            emit(TOKEN_GROUP_OPEN, "{", index, index + 1)
            index += 1
            delimiter_pending = False
            continue

        if char == "}":
            emit(TOKEN_GROUP_CLOSE, "}", index, index + 1)
            index += 1
            delimiter_pending = False
            continue

        if char == "$":
            if index + 1 < length and source[index + 1] == "$":
                # N-19 (2026-09-11 audit): this greedy $$ -> one display-math
                # token rule is why latex_repair._close_unclosed's bare "$"
                # closer for an unclosed inline shift cannot repair a source
                # whose final character is already an unmatched "$" -- see
                # that function's STACK_MATH branch for the full mechanism.
                emit(TOKEN_MATH_SHIFT_DISPLAY, "$$", index, index + 2)
                index += 2
            else:
                emit(TOKEN_MATH_SHIFT, "$", index, index + 1)
                index += 1
            delimiter_pending = False
            continue

        if char == "&":
            emit(TOKEN_ALIGN, "&", index, index + 1)
            index += 1
            delimiter_pending = False
            continue

        if char == "^":
            emit(TOKEN_SUPERSCRIPT, "^", index, index + 1)
            index += 1
            delimiter_pending = False
            continue

        if char == "_":
            emit(TOKEN_SUBSCRIPT, "_", index, index + 1)
            index += 1
            delimiter_pending = False
            continue

        if char == "#":
            emit(TOKEN_PARAMETER, "#", index, index + 1)
            index += 1
            delimiter_pending = False
            continue

        if char in _ACTIVE_CHARS:
            emit(TOKEN_ACTIVE, char, index, index + 1)
            index += 1
            delimiter_pending = False
            continue

        if char in " \t\r\n":
            index += 1
            continue

        if delimiter_pending:
            # Exactly one character is the delimiter.  Emitting it alone keeps
            # ``\left(\frac...`` from swallowing ``(\frac`` as one run.
            emit(TOKEN_TEXT, char, index, index + 1)
            index += 1
            delimiter_pending = False
            continue

        start = index
        while index < length:
            nxt = source[index]
            if nxt in "\\%{}$&^_#" or nxt in _ACTIVE_CHARS:
                break
            index += 1
        # A run may end on whitespace; trim it off the token so the recorded
        # span covers only the characters the run actually claims.
        end = index
        while end > start and source[end - 1] in " \t\r\n":
            end -= 1
        if end > start:
            emit(TOKEN_TEXT, source[start:end], start, end)
        delimiter_pending = False

    return tokens


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"


class ValidationIssue(object):
    """One detected problem.

    This module's own record.  It deliberately does NOT reuse or subclass
    ``monolith_core.compiler.CompilerDiagnostic``, which is protected and must
    remain byte-identical; the two describe different things anyway -- that one
    reports what a compiler said about a run, this one reports what a reader
    can tell about source without running anything.

    A position is always present.  ``start`` and ``end`` are Python
    character (codepoint) indices into the validated source -- NOT UTF-8
    byte offsets (LQ-01, Phase 2 audit: this field was documented as byte
    offsets, but every position in this module is produced by ordinary
    Python string indexing over ``source``, which only coincides with a
    byte offset for pure-ASCII text; see Token's docstring for the
    confirming example and rationale). ``line`` and ``column`` are 1-based.
    """

    __slots__ = ("code", "severity", "message", "start", "end", "line",
                 "column", "context")

    def __init__(self, code, message, start, end, line, column,
                 severity=SEVERITY_ERROR, context=""):
        self.code = str(code)
        self.severity = str(severity)
        self.message = str(message)
        self.start = int(start)
        self.end = int(end)
        self.line = int(line)
        self.column = int(column)
        self.context = str(context)

    def __repr__(self):
        return ("ValidationIssue(%s, %d:%d, %r)"
                % (self.code, self.line, self.column, self.message))

    def __eq__(self, other):
        if not isinstance(other, ValidationIssue):
            return NotImplemented
        return (self.code == other.code and self.severity == other.severity
                and self.message == other.message
                and self.start == other.start and self.end == other.end
                and self.line == other.line and self.column == other.column
                and self.context == other.context)

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self):
        return hash((self.code, self.start, self.end, self.message))

    def as_line(self):
        return "%s:%d:%d: %s: %s [%s]" % (
            self.context or "<source>", self.line, self.column,
            self.severity, self.message, self.code)


class ValidationReport(object):
    """The outcome of one :func:`validate` call.

    Falsy when any issue was raised, so a caller may gate on the report
    itself.  Warnings do not make a report falsy -- only errors do.
    """

    __slots__ = ("issues", "definedness", "probe_state")

    def __init__(self, issues=None, definedness=None, probe_state=None):
        self.issues = list(issues or ())
        # {name: DEFINED / UNDEFINED / UNKNOWN} for every name looked up.
        self.definedness = dict(definedness or {})
        # Why the definedness check produced what it produced.
        self.probe_state = str(probe_state or UNKNOWN)

    @property
    def errors(self):
        return [i for i in self.issues if i.severity == SEVERITY_ERROR]

    @property
    def warnings(self):
        return [i for i in self.issues if i.severity == SEVERITY_WARNING]

    @property
    def ok(self):
        return not self.errors

    def __bool__(self):
        return self.ok

    def __len__(self):
        return len(self.issues)

    def lines(self):
        return [issue.as_line() for issue in self.issues]

    def __str__(self):
        return "\n".join(self.lines())


# ---------------------------------------------------------------------------
# The persistent stack
# ---------------------------------------------------------------------------

STACK_GROUP = "group"
STACK_MATH = "math"
STACK_ENVIRONMENT = "environment"
STACK_DELIMITER = "delimiter"


class StackNode(object):
    """One immutable frame of the automaton's stack.

    Nodes are never mutated and never popped in place: pushing returns a new
    node whose ``parent`` is the old top, and popping simply reads ``parent``.
    Every prefix of the walk therefore keeps its own live stack at no copying
    cost, which is what makes the incremental resume in
    :class:`IncrementalValidator` possible.
    """

    __slots__ = ("kind", "name", "token_index", "start", "line", "column",
                 "parent", "depth")

    def __init__(self, kind, name, token_index, start, line, column, parent):
        self.kind = kind
        self.name = name
        self.token_index = int(token_index)
        self.start = int(start)
        self.line = int(line)
        self.column = int(column)
        self.parent = parent
        self.depth = 1 if parent is None else parent.depth + 1

    def __repr__(self):
        return "StackNode(%s, %r, depth=%d)" % (self.kind, self.name,
                                                self.depth)

    def to_list(self):
        """Innermost-first list of the frames from this node to the root."""
        out = []
        node = self
        while node is not None:
            out.append(node)
            node = node.parent
        return out


def _describe(node):
    if node.kind == STACK_GROUP:
        return "the brace group opened at %d:%d" % (node.line, node.column)
    if node.kind == STACK_MATH:
        return "the %s math opened at %d:%d" % (node.name, node.line,
                                                node.column)
    if node.kind == STACK_ENVIRONMENT:
        return "\\begin{%s} at %d:%d" % (node.name, node.line, node.column)
    return "the \\left at %d:%d" % (node.line, node.column)


# ---------------------------------------------------------------------------
# The structural automaton
# ---------------------------------------------------------------------------

class _StructureWalk(object):
    """The pushdown automaton, exposed as a resumable object.

    Walking is a pure function of (tokens, entry stack).  The walk records one
    stack snapshot per token index, which is free because the stack is
    persistent.
    """

    __slots__ = ("tokens", "issues", "snapshots", "stack", "context",
                 "_index", "resume_points", "issue_origins", "_finishing",
                 "_reach", "end_sensitive_start")

    def __init__(self, tokens, stack=None, context=""):
        self.tokens = tokens
        self.issues = []
        # ``snapshots[i]`` is the stack AFTER token i.
        self.snapshots = []
        # ``resume_points[i]`` is True iff a walk may legitimately be entered
        # at token i.  That needs BOTH of:
        #   * a step began at i -- \begin, \end, \left, \right and \middle
        #     consume tokens that follow them, so a consumed token is not an
        #     entry point; the stack alone does not capture "part way through
        #     an environment name";
        #   * no earlier step INSPECTED a token at or after i.  A step may look
        #     at a token it does not consume -- \end{a$ reads the ``$`` to
        #     decide the name is malformed, then leaves it for the normal
        #     handler -- and an issue that step raised would go stale if that
        #     token were allowed to change underneath it.
        self.resume_points = []
        # The token index that produced each issue, parallel to ``issues``.
        # -1 marks an issue produced by ``_finish`` from a frame left open at
        # the end of the walk; those belong to no prefix and are always
        # regenerated.
        self.issue_origins = []
        self.stack = stack
        self.context = context
        self._index = 0
        self._finishing = False
        self._reach = 0
        # N-17 (audit fix): set at the position of a step's own initiating
        # token whenever that step's outcome was decided BECAUSE the token
        # stream ran out (a never-closed \begin{/\end{ name scan, a
        # \begin{/\end{ with nothing at all after it, or a \left/\right/
        # \middle with nothing after it) -- never by any real delimiting
        # content. Such an outcome depends on "nothing more was typed from
        # here to the old end of source", a dependency the per-token
        # resume_points/reach bookkeeping does not express (it marks these
        # positions as ordinary safe entry points). See
        # IncrementalValidator.apply_edit for how this is used.
        self.end_sensitive_start = None

    # -- issue helpers ----------------------------------------------------

    def _see(self, token_index):
        """Record that the current step INSPECTED token ``token_index``.

        Inspection, not just consumption, is what bounds a safe resume point:
        a step that read a token it left behind has an outcome that depends on
        that token, so the token may not change while the step's result is
        kept.
        """
        if token_index > self._reach:
            self._reach = token_index

    def _origin(self):
        return -1 if self._finishing else self._index

    def _issue(self, code, message, token, severity=SEVERITY_ERROR):
        self.issues.append(ValidationIssue(
            code, message, token.start, token.end, token.line, token.column,
            severity=severity, context=self.context))
        self.issue_origins.append(self._origin())

    def _issue_at(self, code, message, node, severity=SEVERITY_ERROR):
        self.issues.append(ValidationIssue(
            code, message, node.start, node.start + 1, node.line, node.column,
            severity=severity, context=self.context))
        self.issue_origins.append(self._origin())

    # -- stack helpers ----------------------------------------------------

    def _push(self, kind, name, token):
        self.stack = StackNode(kind, name, self._index, token.start,
                               token.line, token.column, self.stack)

    def _pop(self):
        node = self.stack
        self.stack = node.parent
        return node

    # -- the walk ---------------------------------------------------------

    def run(self):
        tokens = self.tokens
        total = len(tokens)
        index = 0
        max_reach = -1
        while index < total:
            entrable = max_reach < index
            self._index = index
            self._reach = index
            token = tokens[index]
            consumed = self._step(token, index)
            max_reach = max(max_reach, self._reach, index + consumed)
            # ``_step`` returns how many tokens it consumed beyond its own, so
            # \begin{name} lands one snapshot per source token either way.
            for offset in range(consumed + 1):
                if index + offset < total:
                    self.snapshots.append(self.stack)
                    self.resume_points.append(entrable and offset == 0)
            index += consumed + 1
        self._finishing = True
        self._finish()
        self._finishing = False
        return self

    def _step(self, token, index):
        kind = token.kind

        if kind == TOKEN_COMMENT:
            return 0

        if kind == TOKEN_GROUP_OPEN:
            self._push(STACK_GROUP, None, token)
            return 0

        if kind == TOKEN_GROUP_CLOSE:
            if self.stack is None:
                self._issue("unmatched-group-close",
                            "'}' with no matching '{'", token)
                return 0
            if self.stack.kind != STACK_GROUP:
                self._issue(
                    "group-close-crosses-%s" % self.stack.kind,
                    "'}' closes a brace group, but %s is still open"
                    % _describe(self.stack), token)
                return 0
            self._pop()
            return 0

        if kind in (TOKEN_MATH_SHIFT, TOKEN_MATH_SHIFT_DISPLAY):
            name = ("display-shift" if kind == TOKEN_MATH_SHIFT_DISPLAY
                    else "inline-shift")
            if self.stack is not None and self.stack.kind == STACK_MATH \
                    and self.stack.name == name:
                self._pop()
                return 0
            if self.stack is not None and self.stack.kind == STACK_MATH:
                self._issue(
                    "math-shift-mismatch",
                    "%r closes a different math mode than %s"
                    % (token.raw, _describe(self.stack)), token)
                return 0
            self._push(STACK_MATH, name, token)
            return 0

        if kind == TOKEN_CONTROL_SYMBOL:
            return self._control_symbol(token)

        if kind == TOKEN_CONTROL_WORD:
            return self._control_word(token, index)

        return 0

    def _control_symbol(self, token):
        value = token.value
        if value == "":
            self._issue("trailing-backslash",
                        "a backslash ends the source with no control "
                        "sequence after it", token)
            self.end_sensitive_start = token.start
            return 0
        if value in _MATH_OPEN_SYMBOLS:
            self._push(STACK_MATH, _MATH_OPEN_SYMBOLS[value], token)
            return 0
        if value in _MATH_CLOSE_SYMBOLS:
            name = _MATH_CLOSE_SYMBOLS[value]
            if self.stack is None or self.stack.kind != STACK_MATH:
                self._issue(
                    "unmatched-math-close",
                    "%r closes math that was never opened" % token.raw, token)
                return 0
            if self.stack.name != name:
                self._issue(
                    "math-shift-mismatch",
                    "%r closes a different math mode than %s"
                    % (token.raw, _describe(self.stack)), token)
                return 0
            self._pop()
            return 0
        # Every other control symbol -- \\ \{ \} \, \; \! \| \% -- is inert.
        return 0

    def _control_word(self, token, index):
        name = token.value

        if name == "begin":
            return self._environment(token, index, opening=True)
        if name == "end":
            return self._environment(token, index, opening=False)

        if name == "left":
            self._push(STACK_DELIMITER, "left", token)
            return self._delimiter(token, index)
        if name == "right":
            if self.stack is None:
                self._issue("unmatched-right",
                            "\\right with no matching \\left", token)
                return self._delimiter(token, index)
            if self.stack.kind != STACK_DELIMITER:
                self._issue(
                    "right-crosses-%s" % self.stack.kind,
                    "\\right closes a \\left pair, but %s is still open"
                    % _describe(self.stack), token)
                return self._delimiter(token, index)
            self._pop()
            return self._delimiter(token, index)
        if name == "middle":
            node = self.stack
            if node is None or node.kind != STACK_DELIMITER:
                self._issue(
                    "middle-outside-left",
                    "\\middle is only permitted between \\left and \\right",
                    token)
            return self._delimiter(token, index)

        return 0

    def _delimiter(self, token, index):
        """Consume the one token that is the delimiter, and report when the
        thing that follows cannot be one."""
        tokens = self.tokens
        if index + 1 >= len(tokens):
            self._issue("missing-delimiter",
                        "%s is not followed by a delimiter" % token.raw,
                        token)
            self.end_sensitive_start = token.start
            return 0
        self._see(index + 1)
        following = tokens[index + 1]
        if following.kind in (TOKEN_GROUP_OPEN, TOKEN_GROUP_CLOSE,
                              TOKEN_MATH_SHIFT, TOKEN_MATH_SHIFT_DISPLAY,
                              TOKEN_ALIGN):
            # Consuming one of these would desynchronise the stack, so it is
            # reported and left for the normal handler.
            self._issue(
                "missing-delimiter",
                "%s is followed by %r, which cannot be a delimiter"
                % (token.raw, following.raw), following)
            return 0
        return 1

    def _environment(self, token, index, opening):
        """Handle ``\\begin{name}`` / ``\\end{name}``.

        The braces around the environment name are consumed here rather than
        pushed as a group, because they are the command's argument delimiters
        and not a brace group the source may nest inside.
        """
        tokens = self.tokens
        word = "\\begin" if opening else "\\end"
        if index + 1 < len(tokens):
            self._see(index + 1)
        if index + 1 >= len(tokens):
            self._issue("malformed-environment",
                        "%s is not followed by '{'" % word, token)
            self.end_sensitive_start = token.start
            return 0
        if tokens[index + 1].kind != TOKEN_GROUP_OPEN:
            self._issue("malformed-environment",
                        "%s is not followed by '{'" % word, token)
            return 0
        cursor = index + 2
        parts = []
        while cursor < len(tokens) and tokens[cursor].kind != \
                TOKEN_GROUP_CLOSE:
            self._see(cursor)
            part = tokens[cursor]
            if part.kind in (TOKEN_TEXT, TOKEN_CONTROL_WORD):
                parts.append(part.value)
            elif part.kind == TOKEN_COMMENT:
                pass
            else:
                self._issue(
                    "malformed-environment",
                    "%s{...} contains %r, which is not an environment name"
                    % (word, part.raw), part)
                return cursor - index - 1
            cursor += 1
        if cursor < len(tokens):
            self._see(cursor)
        if cursor >= len(tokens):
            self._issue("malformed-environment",
                        "%s{ is never closed" % word, token)
            self.end_sensitive_start = token.start
            return len(tokens) - index - 1
        env_name = "".join(parts)
        consumed = cursor - index      # through the closing brace

        if opening:
            self._push(STACK_ENVIRONMENT, env_name, token)
            return consumed

        if self.stack is None:
            self._issue("end-without-begin",
                        "\\end{%s} with no matching \\begin" % env_name,
                        token)
            return consumed
        if self.stack.kind != STACK_ENVIRONMENT:
            self._issue(
                "environment-crosses-%s" % self.stack.kind,
                "\\end{%s} closes an environment, but %s is still open"
                % (env_name, _describe(self.stack)), token)
            return consumed
        if self.stack.name != env_name:
            self._issue(
                "environment-mismatch",
                "\\end{%s} does not match %s"
                % (env_name, _describe(self.stack)), token)
            return consumed
        self._pop()
        return consumed

    def _finish(self):
        node = self.stack
        while node is not None:
            if node.kind == STACK_GROUP:
                self._issue_at("unclosed-group",
                               "'{' is never closed", node)
            elif node.kind == STACK_MATH:
                self._issue_at("unclosed-math",
                               "math opened here is never closed", node)
            elif node.kind == STACK_ENVIRONMENT:
                self._issue_at("unclosed-environment",
                               "\\begin{%s} is never closed" % node.name,
                               node)
            else:
                self._issue_at("unclosed-left",
                               "\\left has no matching \\right", node)
            node = node.parent


def validate_structure(source, context=""):
    """Structural issues in ``source``, in source order.

    Returns a list of :class:`ValidationIssue`.  An empty list means the
    source is structurally well formed under the closed subset this project
    emits.  Never raises.
    """
    tokens = tokenize(source)
    walk = _StructureWalk(tokens, context=context).run()
    return walk.issues


# ---------------------------------------------------------------------------
# Incremental validation
# ---------------------------------------------------------------------------

class IncrementalValidator(object):
    """Structural validation that resumes instead of restarting.

    One immutable stack snapshot is retained per token index.  After an edit
    at character index ``k`` (LQ-01, Phase 2 audit: a Python string index,
    not a UTF-8 byte offset -- see Token's docstring) the validator finds
    the last token that ends at or before ``k``, and resumes tokenizing and
    walking from there with that token's stack and catcode state.

    The honest cost statement: the work is proportional to the SUFFIX of the
    document from the first changed character, not to the whole document.
    An edit at the end costs O(edit); an edit at index 0 costs a full
    re-scan, which is unavoidable because everything after it may have
    shifted.  Nothing here re-walks the prefix, which is what the
    persistent stack buys.

    :attr:`resume_token_index` and :attr:`tokens_rescanned` are exposed so a
    harness can assert the resume actually happened rather than take it on
    trust.
    """

    __slots__ = ("source", "context", "tokens", "snapshots", "resume_points",
                 "issues", "issue_origins", "resume_token_index",
                 "tokens_rescanned", "end_sensitive_start")

    def __init__(self, source="", context=""):
        self.context = context
        self.source = ""
        self.tokens = []
        self.snapshots = []
        self.resume_points = []
        self.issues = []
        self.issue_origins = []
        self.resume_token_index = 0
        self.tokens_rescanned = 0
        self.set_source(source)

    def set_source(self, source):
        """Replace the source outright and validate it from scratch."""
        self.source = source or ""
        tokens = tokenize(self.source)
        walk = _StructureWalk(tokens, context=self.context).run()
        self.tokens = tokens
        self.snapshots = walk.snapshots
        self.resume_points = walk.resume_points
        self.issues = walk.issues
        self.issue_origins = walk.issue_origins
        self.resume_token_index = 0
        self.tokens_rescanned = len(tokens)
        self.end_sensitive_start = walk.end_sensitive_start
        return self.issues

    def _safe_resume(self, first_changed_byte):
        """The largest token index that is BOTH provably unaffected by the edit
        and a step start.

        Two conditions, both load-bearing, both established by differential
        testing against the full scan rather than by reasoning alone.

        **Strictly before, not at.**  Lexing a token reads the bytes of its own
        span AND the one terminating byte at ``token.end`` -- ``$`` becomes
        ``$$`` when the next byte is another ``$``, and ``\\fra`` becomes
        ``\\frac`` when the next byte is another letter.  A token is therefore
        only safe to keep when the whole closed range ``[0, token.end]`` is
        unchanged, which is ``token.end < first_changed_byte``.  With ``<=``
        the edit ``abc $x$ def`` -> ``abc $$f`` keeps a ``$`` token that the
        full scan lexes as ``$$``, and the unclosed math goes unreported.

        **An entrable point, not any token.**  ``\\begin``, ``\\end``,
        ``\\left``, ``\\right`` and ``\\middle`` consume tokens that follow
        them, and may additionally INSPECT a token they leave behind -- an
        ``\\end{a$`` reads the ``$`` to decide the name is malformed and then
        leaves it for the normal handler.  A resume point must therefore be a
        step start that no earlier step reached into, or an issue raised by
        that earlier step goes stale while being kept as prefix.  Resuming at
        the ``{`` of an ``\\end{aligned}`` reads that brace as a group open;
        resuming just past a malformed ``\\end`` keeps its message describing
        a token the edit has since replaced.  ``_StructureWalk.resume_points``
        records exactly the indices where neither can happen.
        """
        resume = 0
        tokens = self.tokens
        while resume < len(tokens) and tokens[resume].end < \
                first_changed_byte:
            resume += 1
        while resume > 0 and resume < len(tokens) \
                and not self.resume_points[resume]:
            resume -= 1
        return resume

    def apply_edit(self, start, end, replacement):
        """Replace ``source[start:end]`` with ``replacement`` and revalidate.

        ``start``/``end`` are Python character (codepoint) indices, not
        UTF-8 byte offsets (LQ-01, Phase 2 audit -- see Token's docstring);
        a caller computing a position via byte-oriented or UTF-16 math
        against a source containing any multi-byte character could compute
        a value past the true end of ``source``.

        Returns the new issue list.  The result is required to be IDENTICAL to
        a full revalidation of the new source; the shipped harness asserts
        exactly that over randomized edits, and that differential is what
        found the resume rule above.

        LQ-05 (Phase 2 audit): ``start``/``end`` are clamped to
        ``len(self.source)`` here, in addition to the existing ``start >= 0``
        clamp. Without an upper clamp, a ``start`` past the true end let
        _safe_resume's forward scan advance ``resume`` all the way to
        ``len(tokens)`` -- past every real token -- and its own back-off
        loop's bounds guard (``resume < len(tokens)``), meant only to avoid
        indexing ``resume_points`` out of range, then never runs at
        ``resume == len(tokens)``, silently skipping the safety net it
        exists to provide. The result: an issue raised by an as-yet-
        unterminated construct at the OLD end of input (e.g. an unclosed
        ``\\begin{name`` with no closing brace yet) was kept verbatim as
        stale ``prefix_issues`` while the truly new suffix was walked in
        isolation, never re-establishing it -- confirmed by a live
        differential against a full revalidation of the same final text,
        which correctly reports the new state. Clamping here removes the
        out-of-range input at its source: with ``first_changed_byte`` never
        exceeding ``len(self.source)``, and the last token's ``.end``
        always equal to ``len(self.source)``, _safe_resume's forward scan
        can never advance past ``len(tokens) - 1``, so its back-off loop is
        always reached exactly as it always was for an in-range edit.
        """
        start = max(0, min(int(start), len(self.source)))
        end = max(start, min(int(end), len(self.source)))
        new_source = self.source[:start] + (replacement or "") \
            + self.source[end:]

        resume = self._safe_resume(start)
        # N-17 (audit fix): an edit at or after the start of a trailing
        # end-sensitive construct (see _StructureWalk.end_sensitive_start)
        # must not reuse ANY resume point within or after it -- that
        # construct's outcome was decided only because the OLD source ran
        # out at exactly this edit's neighbourhood, and this edit is
        # changing that.
        if (self.end_sensitive_start is not None
                and start >= self.end_sensitive_start):
            resume = 0

        if resume == 0 or resume > len(self.snapshots):
            self.source = new_source
            issues = self.set_source(new_source)
            self.resume_token_index = 0
            return issues

        previous = self.tokens[resume - 1]
        prefix_tokens = self.tokens[:resume]
        prefix_stack = self.snapshots[resume - 1]
        offset = previous.end

        suffix_tokens = tokenize(new_source, start_offset=offset,
                                 at_letter=previous.at_letter,
                                 delimiter_pending=previous.delimiter_pending)

        # The prefix's issues are exactly those a token in the prefix raised.
        # Provenance is recorded, so this is a fact rather than an inference
        # from positions -- an issue can be POSITIONED in the prefix and
        # PRODUCED by the suffix, which is what every ``unclosed-*`` issue is.
        prefix_issues = []
        prefix_origins = []
        for issue, origin in zip(self.issues, self.issue_origins):
            if 0 <= origin < resume:
                prefix_issues.append(issue)
                prefix_origins.append(origin)

        walk = _StructureWalk(suffix_tokens, stack=prefix_stack,
                              context=self.context).run()

        self.source = new_source
        self.tokens = prefix_tokens + suffix_tokens
        self.snapshots = self.snapshots[:resume] + walk.snapshots
        self.resume_points = self.resume_points[:resume] + walk.resume_points
        self.issues = prefix_issues + walk.issues
        self.issue_origins = prefix_origins + [
            origin if origin < 0 else origin + resume
            for origin in walk.issue_origins]
        self.resume_token_index = resume
        self.tokens_rescanned = len(suffix_tokens)
        self.end_sensitive_start = walk.end_sensitive_start
        return self.issues


# ---------------------------------------------------------------------------
# Definedness
# ---------------------------------------------------------------------------

DEFINED = "defined"
UNDEFINED = "undefined"
UNKNOWN = "unknown"

PROBE_RESULT_FILENAME = "monolith_validate_probe.txt"

# The TeX JOB name -- a filename, so underscores are fine here.
_PROBE_JOB = "monolith_validate_probe"

# The two CONTROL SEQUENCES the probe defines.  These must be letters only:
# ``_`` is not a letter, so ``\monolith_validate_probeout`` is the control word
# ``\monolith`` followed by a subscript, which opens math mode in the preamble
# and takes the whole probe down with "Missing $ inserted".  That was measured
# against real pdflatex, not reasoned about.
_PROBE_CS = "MonolithValidateProbe"
_PROBE_WRITE_CS = "MonolithValidateOut"

# A name is probeable when it can be written into ``\ifcsname ...\endcsname``
# and into a ``\write`` argument without expanding or breaking either.  Bare
# letters, ``@`` and a trailing ``*`` (the starred environments) qualify;
# nothing else does, and anything else is reported UNKNOWN rather than guessed.
_PROBEABLE = re.compile(r"^[A-Za-z@][A-Za-z@0-9]*\*?$")

# Commands that DEFINE the name they are given, with whether that name arrives
# braced, bare, or either.  Collected from the source so a document that
# defines its own macro is not reported as using an undefined one.  The
# exporter's own preamble uses \providecommand, \newsavebox and \makeatletter,
# so this is required for its output to validate clean.
_DEFINERS_CS = {
    "def": "bare",
    "gdef": "bare",
    "edef": "bare",
    "xdef": "bare",
    "let": "bare",
    "newcommand": "either",
    "renewcommand": "either",
    "providecommand": "either",
    "DeclareRobustCommand": "either",
    "DeclareMathOperator": "either",
    "newsavebox": "either",
    "newwrite": "bare",
    "newread": "bare",
    "newbox": "bare",
    "newcount": "bare",
    "newdimen": "bare",
    "newskip": "bare",
    "newmuskip": "bare",
    "newtoks": "bare",
    "newlength": "either",
    "newif": "bare",
}
_DEFINERS_ENV = frozenset(("newenvironment", "renewenvironment",
                           "DeclarePairedDelimiter"))

# The box's own dimensions LaTeX defines while it reads a box command's
# dimension arguments -- and nowhere else: latex.ltx's \@begin@tempboxa sets
# the box first, then defines \width, \height, \depth and \totalheight inside
# the command's group, where the arguments that follow are read.
_BOX_DIMENSIONS = frozenset(("width", "height", "depth", "totalheight"))

# The commands that read arguments inside that group, each with its arguments
# in order -- "[" an optional argument, "{" a mandatory one, "*" an optional
# star -- and whether the box's dimensions are defined while TeX reads it, as
# latex.ltx and graphics.sty read them:
#   \raisebox{lift}[height][depth]{text}    \@irsbox / \@iirsbox
#   \makebox[width][pos]{text}              \@imakebox
#   \framebox[width][pos]{text}             \@iframebox
#   \savebox{box}[width][pos]{text}         \@isavebox -> \@imakebox
#   \parbox[pos][height][inner]{width}{text}  \@iiiparbox (the width is set
#                                           before the box exists)
#   \resizebox*{width}{height}{text}        \Gscale@box@dd / @dddd
# The text argument is the box's content, set before the dimensions exist.
_BOX_DIMENSION_BINDERS = {
    "raisebox": (("{", True), ("[", True), ("[", True), ("{", False)),
    "makebox": (("[", True), ("[", False), ("{", False)),
    "framebox": (("[", True), ("[", False), ("{", False)),
    "savebox": (("{", False), ("[", True), ("[", False), ("{", False)),
    "parbox": (("[", False), ("[", True), ("[", False), ("{", False),
               ("{", False)),
    "resizebox": (("*", False), ("{", True), ("{", True), ("{", False)),
}


def collect_control_words(tokens_or_source):
    """The set of control-word names the source uses.

    ``\\begin`` / ``\\end`` argument text is excluded -- an environment name is
    not a control word in the source, and is collected separately by
    :func:`collect_environment_names`.
    """
    tokens = _as_tokens(tokens_or_source)
    names = set()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind == TOKEN_CONTROL_WORD:
            names.add(token.value)
            if token.value in ("begin", "end"):
                index = _skip_braced_argument(tokens, index + 1)
                continue
        index += 1
    return names


def collect_environment_names(tokens_or_source):
    """The set of environment names named by ``\\begin`` in the source."""
    tokens = _as_tokens(tokens_or_source)
    names = set()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind == TOKEN_CONTROL_WORD and token.value in ("begin",
                                                                "end"):
            name, after = _read_braced_name(tokens, index + 1)
            if name:
                names.add(name)
            index = after
            continue
        index += 1
    return names


def collect_defined_names(tokens_or_source):
    """``(control_words, environments)`` the source itself defines.

    These are excluded from the definedness probe.  A name a document defines
    is not an undefined name, and probing it against a preamble that predates
    the definition would report the exporter's own preamble as broken.  A
    box's own dimension (``\\width``, ``\\height``, ``\\depth``,
    ``\\totalheight``) is among them when the source uses it only where a box
    command defines it -- in the dimension arguments of ``\\raisebox``,
    ``\\makebox`` and the rest (:data:`_BOX_DIMENSION_BINDERS`); defined by no
    package, it is undefined anywhere else.
    """
    tokens = _as_tokens(tokens_or_source)
    commands = set()
    environments = set()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind != TOKEN_CONTROL_WORD:
            index += 1
            continue
        name = token.value
        if name in _DEFINERS_ENV:
            env, after = _read_braced_name(tokens, index + 1)
            if env:
                environments.add(env)
                # \newenvironment{x} defines both \x and \endx.
                commands.add(env)
                commands.add("end" + env)
            index = max(after, index + 1)
            continue
        style = _DEFINERS_CS.get(name)
        if style is None:
            index += 1
            continue
        cursor = index + 1
        if style in ("either", "braced") and cursor < len(tokens) \
                and tokens[cursor].kind == TOKEN_GROUP_OPEN:
            cursor += 1
        if cursor < len(tokens) and tokens[cursor].kind == \
                TOKEN_CONTROL_WORD:
            defined = tokens[cursor].value
            commands.add(defined)
            if name == "newif" and defined.startswith("if"):
                # \newif\iffoo additionally defines \footrue and \foofalse.
                stem = defined[2:]
                commands.add(stem + "true")
                commands.add(stem + "false")
        index = cursor + 1
    # A box's own dimension (\width, \height, \depth, \totalheight) is
    # defined by the source when every use of it lies in an argument a box
    # command reads with it defined (_bound_box_dimension_uses).
    bound = _bound_box_dimension_uses(tokens)
    uses = {}
    for index, token in enumerate(tokens):
        if token.kind == TOKEN_CONTROL_WORD and token.value in _BOX_DIMENSIONS:
            uses.setdefault(token.value, []).append(index)
    for name, indices in uses.items():
        if all(index in bound for index in indices):
            commands.add(name)
    return commands, environments


def _bound_box_dimension_uses(tokens):
    """The indices in ``tokens`` of the uses of a box's own dimensions
    (:data:`_BOX_DIMENSIONS`) that lie in an argument a box command reads
    with them defined (:data:`_BOX_DIMENSION_BINDERS`) -- every argument of
    every such command read as TeX reads it (:class:`_ArgumentReader`)."""
    bound = set()
    for index, token in enumerate(tokens):
        if token.kind != TOKEN_CONTROL_WORD:
            continue
        signature = _BOX_DIMENSION_BINDERS.get(token.value)
        if signature is not None:
            _ArgumentReader(tokens, index + 1).read(signature, bound)
    return bound


class _ArgumentReader(object):
    """Reads a command's arguments from ``tokens`` as TeX does, from the
    token at ``index``: an optional star or an optional argument is present
    when the next character, spaces and comments skipped, is ``*`` or ``[``
    (LaTeX's \\@ifstar / \\@ifnextchar); an optional argument runs to the
    first ``]`` outside braces; a mandatory argument is a braced group or
    else the single next token -- one character of a text run, or one
    control sequence.  The position is a token index and, inside a text run,
    a character offset into it."""

    def __init__(self, tokens, index):
        self._tokens = tokens
        self._index = index
        self._offset = 0

    def _advance_token(self):
        self._index += 1
        self._offset = 0

    def _settle(self, skip_spaces):
        """Move past comments, spent text runs and -- with ``skip_spaces``
        -- spaces; True while a token remains."""
        tokens = self._tokens
        while self._index < len(tokens):
            token = tokens[self._index]
            if token.kind == TOKEN_COMMENT:
                self._advance_token()
                continue
            if token.kind == TOKEN_TEXT:
                if self._offset >= len(token.value):
                    self._advance_token()
                    continue
                if skip_spaces and token.value[self._offset] in " \t\r\n":
                    self._offset += 1
                    continue
            return True
        return False

    def _next_char(self):
        """The next character, spaces and comments skipped, when it begins
        or continues a text run; else None."""
        if not self._settle(True):
            return None
        token = self._tokens[self._index]
        if token.kind == TOKEN_TEXT:
            return token.value[self._offset]
        return None

    def read(self, signature, bound):
        """Read the arguments ``signature`` names; add to ``bound`` the
        index of every box-dimension use inside an argument that binds them.
        A use counts only once its argument is read to its end: an argument
        TeX could not read (unbalanced, or cut off by the end of the source
        or of the enclosing group) ends the reading, its uses not counted."""
        for kind, binds in signature:
            if kind == "*":
                if self._next_char() == "*":
                    self._offset += 1
                continue
            if kind == "[":
                if self._next_char() != "[":
                    continue
                self._offset += 1
                uses = self._read_optional()
            else:
                uses = self._read_mandatory()
            if uses is None:
                return
            if binds:
                bound.update(uses)

    def _read_optional(self):
        """The box-dimension uses in an optional argument whose ``[`` was
        just read, to its first ``]`` outside braces; None when it has no
        such end."""
        tokens = self._tokens
        uses = []
        depth = 0
        while self._settle(False):
            token = tokens[self._index]
            if token.kind == TOKEN_TEXT:
                char = token.value[self._offset]
                self._offset += 1
                if char == "]" and depth == 0:
                    return uses
                continue
            if token.kind == TOKEN_GROUP_OPEN:
                depth += 1
            elif token.kind == TOKEN_GROUP_CLOSE:
                if depth == 0:
                    return None
                depth -= 1
            elif (token.kind == TOKEN_CONTROL_WORD
                    and token.value in _BOX_DIMENSIONS):
                uses.append(self._index)
            self._advance_token()
        return None

    def _read_mandatory(self):
        """The box-dimension uses in the mandatory argument that comes
        next: a braced group, or the single next token; None when there is
        none."""
        tokens = self._tokens
        if not self._settle(True):
            return None
        token = tokens[self._index]
        if token.kind == TOKEN_TEXT:
            self._offset += 1
            return []
        if token.kind == TOKEN_GROUP_CLOSE:
            return None
        if token.kind != TOKEN_GROUP_OPEN:
            uses = ([self._index] if token.kind == TOKEN_CONTROL_WORD
                    and token.value in _BOX_DIMENSIONS else [])
            self._advance_token()
            return uses
        self._advance_token()
        uses = []
        depth = 0
        while self._index < len(tokens):
            token = tokens[self._index]
            if token.kind == TOKEN_GROUP_OPEN:
                depth += 1
            elif token.kind == TOKEN_GROUP_CLOSE:
                if depth == 0:
                    self._advance_token()
                    return uses
                depth -= 1
            elif (token.kind == TOKEN_CONTROL_WORD
                    and token.value in _BOX_DIMENSIONS):
                uses.append(self._index)
            self._advance_token()
        return None


def _as_tokens(tokens_or_source):
    if isinstance(tokens_or_source, str):
        return tokenize(tokens_or_source)
    return list(tokens_or_source)


def _read_braced_name(tokens, index):
    """``(name, index_after)`` for a ``{name}`` argument starting at ``index``.

    Returns ``("", index)`` when the argument is not a well-formed braced name,
    so a malformed ``\\begin`` never derails collection.
    """
    if index >= len(tokens) or tokens[index].kind != TOKEN_GROUP_OPEN:
        return "", index
    cursor = index + 1
    parts = []
    while cursor < len(tokens) and tokens[cursor].kind != TOKEN_GROUP_CLOSE:
        part = tokens[cursor]
        if part.kind in (TOKEN_TEXT, TOKEN_CONTROL_WORD):
            parts.append(part.value)
        elif part.kind == TOKEN_COMMENT:
            pass
        else:
            return "", index
        cursor += 1
    if cursor >= len(tokens):
        return "", index
    return "".join(parts), cursor + 1


def _skip_braced_argument(tokens, index):
    _name, after = _read_braced_name(tokens, index)
    return after if after > index else index


def probe_source(names, preamble, result_filename=PROBE_RESULT_FILENAME):
    """The complete ``.tex`` source of one batched definedness probe.

    Exposed so a harness can inspect exactly what will be compiled instead of
    inferring it.

    ``\\ifcsname`` is used rather than ``\\ifdefined`` for two measured
    reasons: it takes a name built from character tokens, so a name held as a
    string can be asked about at all; and it does NOT create the control
    sequence, where ``\\csname`` defines an unknown name as ``\\relax`` and
    would make every name report DEFINED from the second probe onward.  Both
    were verified against real pdflatex before this module was written.
    """
    ordered = [n for n in names]
    body = "".join("\\%s{%s}" % (_PROBE_CS, name) for name in ordered)
    return (
        preamble
        + "\n\\makeatletter\n"
        + "\\newwrite\\%s\n" % _PROBE_WRITE_CS
        + "\\immediate\\openout\\%s=%s\n" % (_PROBE_WRITE_CS, result_filename)
        + "\\def\\%s#1{\\immediate\\write\\%s{#1 "
          "\\ifcsname #1\\endcsname D\\else U\\fi}}\n"
          % (_PROBE_CS, _PROBE_WRITE_CS)
        + "\\makeatother\n"
        + "\\begin{document}\n"
        + body
        + "\n\\immediate\\closeout\\%s\n" % _PROBE_WRITE_CS
        + "\\mbox{}\n\\end{document}\n")


def default_pdflatex_compile(tex_source, workdir, timeout=300,
                             cancelled=None):
    """Compile ``tex_source`` in ``workdir`` with real pdflatex.

    Returns True when pdflatex completed cleanly and produced a PDF -- an
    ordinary compile-success signal, independent of whatever ``tex_source``
    contains.  Returns False when pdflatex is absent, the run failed, or
    pdflatex reported a fatal error, which the caller turns into
    :data:`UNKNOWN` -- never into :data:`UNDEFINED`.

    Checking the process's own return code, rather than the definedness
    probe's result-file marker (finding P3-L3, 2026-09-02 audit), means this
    callback reports real compile success for ANY document passed to it, not
    only a ``probe_source``-formatted one.  ``-interaction=nonstopmode``
    error recovery can still emit a PDF after a fatal error (verified
    directly: a math-only command left in text mode produces a garbled PDF
    at exit code 1) -- checking existence of the PDF alone would have missed
    exactly the failure this callback exists to detect, so both the return
    code and the PDF are required.  ``DefinednessProbe._run`` already checks
    for its own result file independently right after calling this, so the
    probe's own correctness never depended on this function knowing
    anything about it.

    ``workdir`` is supplied by the caller and is always a fresh system-temp
    directory (see :meth:`DefinednessProbe.probe`); nothing is written under
    the repository, which a sync client can lock.
    """
    binary = shutil.which("pdflatex")
    if binary is None:
        return False
    if cancelled is not None:
        try:
            if cancelled():
                return False
        except Exception:
            return False
    path = os.path.join(workdir, _PROBE_JOB + ".tex")
    try:
        timeout = float(timeout)
        if timeout <= 0.0:
            return False
        deadline = time.monotonic() + timeout
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(tex_source)
        environment = hardened_tex_environment()
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        version = run_supervised_process(
            [binary, "--version"], cwd=workdir, env=environment,
            timeout_s=min(10.0, remaining), cancelled=cancelled,
            max_stdout_bytes=1024 * 1024,
            max_stderr_bytes=1024 * 1024)
        if version.reason or version.exit_code != 0:
            return False
        command = [binary, *PDFLATEX_SECURITY_ARGS,
                   "-interaction=nonstopmode"]
        if b"miktex" in (version.stdout + version.stderr).lower():
            command.append("--disable-installer")
        command.append(_PROBE_JOB + ".tex")
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        proc = run_supervised_process(
            command, cwd=workdir, env=environment,
            timeout_s=remaining, cancelled=cancelled,
            max_stdout_bytes=8 * 1024 * 1024,
            max_stderr_bytes=8 * 1024 * 1024)
    except Exception:
        return False
    return (not proc.reason and proc.exit_code == 0
            and os.path.exists(os.path.join(workdir, _PROBE_JOB + ".pdf")))


class DefinednessProbe(object):
    """Batched ``\\ifcsname`` probing, cached on the preamble.

    One compile answers any number of names -- 503 names in 188 ms, measured.
    Results are cached under the SHA-256 of the preamble text, because a name's
    definedness is a property of the preamble and of nothing else; a second
    call under the same preamble compiles only the names not already answered,
    and compiles nothing at all when there are none.
    """

    __slots__ = ("compile_fn", "_cache", "compiles")

    def __init__(self, compile_fn=None):
        self.compile_fn = compile_fn or default_pdflatex_compile
        self._cache = {}
        # How many compiles this probe has actually run.  Exposed so a harness
        # can assert the cache works instead of assuming it.
        self.compiles = 0

    @staticmethod
    def preamble_key(preamble):
        return hashlib.sha256((preamble or "").encode("utf-8")).hexdigest()

    def probe(self, names, preamble):
        """``{name: DEFINED / UNDEFINED / UNKNOWN}`` for every requested name.

        Names that cannot be written safely into ``\\ifcsname`` are reported
        UNKNOWN without being sent to the format.
        """
        requested = [n for n in dict.fromkeys(names) if n]
        answers = {}
        askable = []
        for name in requested:
            if _PROBEABLE.match(name):
                askable.append(name)
            else:
                answers[name] = UNKNOWN

        key = self.preamble_key(preamble)
        cached = self._cache.setdefault(key, {})
        missing = [n for n in askable if n not in cached]

        if missing:
            resolved = self._run(missing, preamble)
            if resolved is None:
                for name in missing:
                    answers[name] = UNKNOWN
            else:
                for name in missing:
                    cached[name] = resolved.get(name, UNKNOWN)

        for name in askable:
            if name in answers:
                continue
            answers[name] = cached.get(name, UNKNOWN)
        return answers

    def _run(self, names, preamble):
        """One compile.  ``None`` when the format could not be asked."""
        source = probe_source(names, preamble or "")
        workdir = tempfile.mkdtemp(prefix="monolith_validate_")
        try:
            self.compiles += 1
            if not self.compile_fn(source, workdir):
                return None
            result_path = os.path.join(workdir, PROBE_RESULT_FILENAME)
            if not os.path.exists(result_path):
                return None
            out = {}
            with open(result_path, "r", encoding="utf-8",
                      errors="replace") as handle:
                for line in handle:
                    parts = line.strip().rsplit(" ", 1)
                    if len(parts) != 2:
                        continue
                    name, verdict = parts[0].strip(), parts[1].strip()
                    if verdict == "D":
                        out[name] = DEFINED
                    elif verdict == "U":
                        out[name] = UNDEFINED
            return out
        except Exception:
            return None
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


def probe_definedness(names, preamble, compile_fn=None):
    """One-shot convenience wrapper around :class:`DefinednessProbe`."""
    return DefinednessProbe(compile_fn=compile_fn).probe(names, preamble)


# ---------------------------------------------------------------------------
# The public entry point
# ---------------------------------------------------------------------------

def validate(source, preamble=None, compile_fn=None, probe=None, context=""):
    """Validate ``source`` and return a :class:`ValidationReport`.

    With ``preamble`` None the definedness check is not attempted at all and
    :attr:`ValidationReport.probe_state` is :data:`UNKNOWN`; only the
    structural check runs.  With a preamble, every control word and every
    environment the source names -- less the ones the source itself defines --
    is resolved against that preamble in a single compile.

    Only :data:`UNDEFINED` produces an issue.  :data:`UNKNOWN` never does, so
    a machine without pdflatex reports exactly what a machine with it reports,
    minus the names it could not ask about.
    """
    source = source or ""
    tokens = tokenize(source)
    walk = _StructureWalk(tokens, context=context).run()
    issues = list(walk.issues)

    definedness = {}
    probe_state = UNKNOWN

    if preamble is not None:
        defined_cs, defined_env = collect_defined_names(tokens)
        used_cs = collect_control_words(tokens) - defined_cs
        used_env = collect_environment_names(tokens) - defined_env
        wanted = sorted(used_cs | used_env)
        if wanted:
            engine = probe or DefinednessProbe(compile_fn=compile_fn)
            definedness = engine.probe(wanted, preamble)
            if any(state != UNKNOWN for state in definedness.values()):
                probe_state = DEFINED
            for issue in _definedness_issues(tokens, definedness, used_env,
                                             context):
                issues.append(issue)
        else:
            probe_state = DEFINED

    issues.sort(key=lambda i: (i.start, i.code))
    return ValidationReport(issues, definedness, probe_state)


def _definedness_issues(tokens, definedness, environment_names, context):
    """One issue per USE of an undefined name, positioned at that use."""
    out = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.kind != TOKEN_CONTROL_WORD:
            index += 1
            continue
        if token.value in ("begin", "end"):
            name, after = _read_braced_name(tokens, index + 1)
            if name and definedness.get(name) == UNDEFINED \
                    and name in environment_names:
                out.append(ValidationIssue(
                    "undefined-environment",
                    "environment %r is not defined by this preamble" % name,
                    token.start, token.end, token.line, token.column,
                    context=context))
            index = max(after, index + 1)
            continue
        if definedness.get(token.value) == UNDEFINED:
            out.append(ValidationIssue(
                "undefined-control-sequence",
                "\\%s is not defined by this preamble" % token.value,
                token.start, token.end, token.line, token.column,
                context=context))
        index += 1
    return out
