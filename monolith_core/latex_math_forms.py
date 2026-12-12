"""monolith_core.latex_math_forms -- an author's formula written the way the
math reader reads it.

LaTeX spells many things more than one way, by its own definitions: the
kernel declares ``\\le`` exactly as it declares ``\\leq``; amsmath makes
``\\lvert`` the ``|`` delimiter and ``\\Hat`` ``\\hat``, and its ``\\dots``
decides, from the token after it, to be ``\\ldots`` or ``\\cdots``.
:func:`rewrite` writes a formula in the spellings the math reader
(``math_import``) reads, and only where the two are the same by those
definitions (:mod:`latex_math_symbols`); what is left as written the reader
reads or names as before:

* a symbol alias (``\\to`` -> ``\\rightarrow``);
* a delimiter alias after ``\\left`` / ``\\middle`` / ``\\right`` (``\\vert``,
  and amsmath's ``\\lvert`` ... -> ``|``) -- elsewhere amsmath's are opening
  or closing symbols, not ``|``, and are left;
* amsmath's capital accents (``\\Hat`` -> ``\\hat``);
* amsmath's ``\\dfrac{a}{b}`` -> ``{\\displaystyle\\frac{a}{b}}`` (its
  definition, ``\\genfrac{}{}{}{0}``);
* the calligraphic alphabet's argument when it is one capital
  (``\\mathcal A`` -> ``\\mathcal{A}``) -- several capitals are one math
  list, kerned in their font (measured: ``\\mathcal{XYZ}`` puts a kern between
  X and Y that separate groups cannot), and are left;
* the kernel's ``\\overbrace`` / ``\\underbrace`` -- what a document sets
  without mathtools, which replaces them -- written in the names mathtools
  keeps them under, ``\\LaTeXoverbrace`` / ``\\LaTeXunderbrace``, so the
  reader tells the two apart (they kern the brace differently);
* amsmath's dots: ``\\dotsb`` / ``\\dotsm`` are its ``\\cdots``; ``\\dots``
  before a comma, or before a character or symbol it takes as binary or
  relation, is ``\\ldots`` / ``\\cdots``, as are ``\\dots`` / ``\\dotsc`` /
  ``\\dotso`` before a letter or digit and ``\\dotsc`` before a comma --
  everywhere else amsmath adds a thin space, or decides by what the reader
  does not model, and they are left; without amsmath, the kernel's ``\\dots``
  is its ``\\ldots``.

Text inside a formula (``\\text{...}`` and its kind) is text, left as
written. Qt-free. Pure.
"""

from .latex_macros import CHAR, CLOSE, OPEN, SPACE, WORD, text_of, tokens_of
from .latex_math_symbols import (
    AMSMATH_CAPITAL_ACCENTS,
    AMSMATH_DELIMITER_ALIASES,
    AMSMATH_KEYBIN,
    BINARY_OR_RELATION,
    DELIMITER_ALIASES,
    SYMBOL_ALIASES,
)

# The packages and classes that load amsmath.
_AMSMATH_PACKAGES = frozenset(("amsmath", "mathtools"))
# The packages that load mathtools (the mathtools bundle's own), which
# replaces the kernel's \\overbrace and \\underbrace.
_MATHTOOLS_PACKAGES = frozenset(("mathtools", "empheq"))
# The kernel's brace commands, and the names mathtools keeps them under.
_KERNEL_BRACE_NAMES = {"overbrace": "LaTeXoverbrace",
                       "underbrace": "LaTeXunderbrace"}
_AMSMATH_CLASSES = frozenset(("amsart", "amsbook", "amsproc"))
# The commands a delimiter follows.
_DELIMITER_COMMANDS = frozenset(("left", "middle", "right"))
# The commands whose argument, inside a formula, is text.
_TEXT_COMMANDS = frozenset((
    "text", "mbox", "hbox", "textrm", "textit", "textbf", "textsf",
    "texttt", "textup", "textsl", "textsc", "textnormal", "textmd", "emph"))


def amsmath_loaded(document_class, packages):
    """Whether a document of ``document_class`` loading ``packages`` has
    amsmath (loaded itself, by mathtools, or by an AMS class)."""
    return bool(_AMSMATH_PACKAGES & set(packages)) \
        or document_class in _AMSMATH_CLASSES


def mathtools_loaded(packages):
    """Whether a document loading ``packages`` has mathtools."""
    return bool(_MATHTOOLS_PACKAGES & set(packages))


def rewrite(source, amsmath, mathtools=False):
    """``source`` -- a formula's body -- written in the spellings the math
    reader reads where LaTeX makes them the same, or None when nothing
    changes. ``amsmath`` / ``mathtools``: whether the document has
    amsmath / mathtools."""
    tokens = tokens_of(source)
    out = []
    changed = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token == (WORD, "dfrac"):
            first = _argument(tokens, index)
            second = _argument(tokens, first[1]) if first is not None else None
            if second is not None:
                # amsmath's \\dfrac is \\genfrac{}{}{}{0}: a \\displaystyle
                # fraction in a group of its own.
                out.extend([(OPEN, "{"), (WORD, "displaystyle"),
                            (WORD, "frac"), (OPEN, "{")] + first[0]
                           + [(CLOSE, "}"), (OPEN, "{")] + second[0]
                           + [(CLOSE, "}"), (CLOSE, "}")])
                changed = True
                index = second[1]
                continue
        if token == (WORD, "mathcal"):
            letters, after = _calligraphic_argument(tokens, index)
            if letters is not None:
                written = []
                for letter in letters:
                    written += [(WORD, "mathcal"), (OPEN, "{"), (CHAR, letter),
                                (CLOSE, "}")]
                changed = changed or written != tokens[index - 1:after]
                out.extend(written)
                index = after
                continue
        if token[0] == WORD and token[1] in _TEXT_COMMANDS:
            # Text: its argument goes through as written.
            out.append(token)
            index = _copy_group(tokens, index, out)
            continue
        if token[0] != WORD:
            out.append(token)
            continue
        if not mathtools and token[1] in _KERNEL_BRACE_NAMES:
            # The kernel's brace, which mathtools would have replaced.
            out.append((WORD, _KERNEL_BRACE_NAMES[token[1]]))
            changed = True
            continue
        replacement = _replacement(token[1], _last(out), _next(tokens, index),
                                   amsmath)
        if replacement is None:
            out.append(token)
        else:
            out.extend(replacement)
            changed = True
    return text_of(out, math=True) if changed else None


def _replacement(name, before, after, amsmath):
    """The tokens ``\\name`` is written as, between ``before`` and ``after``
    (the significant tokens around it), or None."""
    if before is not None and before[0] == WORD \
            and before[1] in _DELIMITER_COMMANDS:
        delimiter = DELIMITER_ALIASES.get(name)
        if delimiter is None and amsmath:
            delimiter = AMSMATH_DELIMITER_ALIASES.get(name)
        if delimiter is not None:
            return tokens_of(delimiter)
    if name in SYMBOL_ALIASES:
        return [(WORD, SYMBOL_ALIASES[name])]
    if amsmath and name in AMSMATH_CAPITAL_ACCENTS:
        return [(WORD, AMSMATH_CAPITAL_ACCENTS[name])]
    dots = _dots(name, after, amsmath)
    if dots is not None:
        return [(WORD, dots)]
    return None


def _dots(name, after, amsmath):
    """``ldots`` / ``cdots`` where a dots command is exactly that."""
    if not amsmath:
        return "ldots" if name == "dots" else None
    if name in ("dotsb", "dotsm"):
        return "cdots"  # amsmath: \let\dotsb\cdots, \let\dotsm\cdots
    alphanumeric = after is not None and after[0] == CHAR \
        and after[1].isascii() and after[1].isalnum()
    comma = after == (CHAR, ",")
    if name == "dots":
        if comma or alphanumeric:
            return "ldots"
        if after is not None and (
                (after[0] == CHAR and after[1] in AMSMATH_KEYBIN)
                or after == (WORD, "not")
                or (after[0] == WORD
                    and "\\" + after[1] in BINARY_OR_RELATION)):
            return "cdots"
        return None
    if name == "dotsc" and (comma or alphanumeric):
        return "ldots"
    if name == "dotso" and alphanumeric:
        return "ldots"
    return None


def _calligraphic_argument(tokens, index):
    """``([letter], index after)`` of ``\\mathcal``'s argument at ``index``
    when it is one capital -- unbraced (TeX's single-token argument) or
    braced -- or ``(None, index)``: several capitals are one math list,
    kerned in their font, and lmsy has no calligraphic lower case or
    digits."""
    while index < len(tokens) and tokens[index][0] == SPACE:
        index += 1
    if index >= len(tokens):
        return None, index
    kind, value = tokens[index]
    if kind == CHAR:
        return ([value], index + 1) if _capital(value) else (None, index)
    if kind != OPEN:
        return None, index
    letters = []
    cursor = index + 1
    while cursor < len(tokens) and tokens[cursor][0] != CLOSE:
        kind, value = tokens[cursor]
        if kind == CHAR and _capital(value):
            letters.append(value)
        elif kind != SPACE:
            return None, index
        cursor += 1
    if cursor >= len(tokens) or len(letters) != 1:
        return None, index
    return letters, cursor + 1


def _argument(tokens, index):
    """``(tokens, index after)`` of the undelimited argument at ``index``, as
    TeX reads one -- spaces skipped, a braced group without its braces, or
    else the single next token -- or None when there is none."""
    while index < len(tokens) and tokens[index][0] == SPACE:
        index += 1
    if index >= len(tokens) or tokens[index][0] == CLOSE:
        return None
    if tokens[index][0] != OPEN:
        return [tokens[index]], index + 1
    depth = 0
    for end in range(index, len(tokens)):
        if tokens[end][0] == OPEN:
            depth += 1
        elif tokens[end][0] == CLOSE:
            depth -= 1
            if depth == 0:
                return list(tokens[index + 1:end]), end + 1
    return None


def _capital(char):
    return len(char) == 1 and "A" <= char <= "Z"


def _last(out):
    """The last significant token written."""
    for token in reversed(out):
        if token[0] != SPACE:
            return token
    return None


def _next(tokens, index):
    """The next significant token from ``index``."""
    while index < len(tokens) and tokens[index][0] == SPACE:
        index += 1
    return tokens[index] if index < len(tokens) else None


def _copy_group(tokens, index, out):
    """Copy the braced group at ``index`` (after spaces) as written; the
    index after it."""
    while index < len(tokens) and tokens[index][0] == SPACE:
        out.append(tokens[index])
        index += 1
    if index >= len(tokens) or tokens[index][0] != OPEN:
        return index
    depth = 0
    while index < len(tokens):
        token = tokens[index]
        out.append(token)
        index += 1
        if token[0] == OPEN:
            depth += 1
        elif token[0] == CLOSE:
            depth -= 1
            if depth == 0:
                break
    return index


__all__ = ("rewrite", "amsmath_loaded")
