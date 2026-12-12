"""Word tokenisation over the glyph stream (Qt-free foundation -- F1).

Walks a sequence of glyphs (or a raw string) and yields the natural-language
*word spans* in it: ``(word, start, end)`` where ``start``/``end`` are the
half-open index range into the source, so ``end - start == len(word)`` and the
slice ``source[start:end]`` reproduces the word exactly.

A "word" is a maximal run of Unicode letters, optionally joined internally by a
single apostrophe or hyphen (so ``don't`` and ``well-known`` are one token
each, while a trailing apostrophe or a stray hyphen is a boundary). Everything
else -- spaces, punctuation, digits, newlines, and the ``\\u2588`` sentinel that
math / citation / figure / table atoms carry -- is a boundary, so those
non-text atoms are skipped automatically without this module needing to know
their concrete classes. This keeps the tokenizer fully decoupled from the model
class hierarchy: it reads only ``glyph.char``.

This is the shared substrate for spell check and autocomplete; it has
no Qt dependency and no spelling policy of its own -- callers decide which spans
to act on.
"""

# Characters that may join two letters into one word (straight and curly
# apostrophes, and the hyphen). They count as part of a word only when they sit
# BETWEEN two letters; otherwise they act as boundaries.
_JOINERS = ("'", "\u2019", "-")


def _is_alpha(ch):
    return isinstance(ch, str) and len(ch) == 1 and ch.isalpha()


def _is_joiner(ch):
    return ch in _JOINERS


def _spans_over_chars(chars):
    """Core scanner over a list of single-character strings. Returns a list of
    ``(word, start, end)`` tuples. Index positions correspond one-to-one to the
    elements of ``chars``."""
    spans = []
    n = len(chars)
    i = 0
    while i < n:
        if _is_alpha(chars[i]):
            j = i + 1
            while j < n:
                if _is_alpha(chars[j]):
                    j += 1
                elif (_is_joiner(chars[j]) and j + 1 < n
                      and _is_alpha(chars[j + 1])):
                    # Interior joiner: consume it and the letter after it.
                    j += 2
                else:
                    break
            spans.append(("".join(chars[i:j]), i, j))
            i = j
        else:
            i += 1
    return spans


def iter_word_spans(glyphs):
    """Word spans over a glyph sequence OR a raw string.

    Each glyph contributes ``glyph.char``; a glyph whose char is absent or
    not a single character is treated as a boundary. A raw ``str`` is
    walked character-by-character directly -- each character is already
    exactly the single-character-string shape ``_spans_over_chars``
    expects, so a string and the equivalent sequence of glyph-like objects
    (each exposing that same character as ``.char``) produce identical
    results. Returned indices are glyph indices (or, for a string, string
    indices), so a span maps directly back to the glyphs -- or the string
    slice -- that compose the word.

    Finding EXT-03 (2026-09-04 audit): this module's own docstring always
    documented the direct-string route ("Walks a sequence of glyphs (or a
    raw string)"), but the implementation only ever read ``.char`` off
    each element -- iterating a string yields bare characters, which have
    no ``.char`` attribute, so every position silently became the boundary
    default and zero spans were ever found. Implemented here rather than
    narrowing the docstring, since the documented contract was always the
    more useful one and no real caller's need is lost by keeping it."""
    if isinstance(glyphs, str):
        chars = list(glyphs)
    else:
        chars = []
        for g in glyphs:
            c = getattr(g, "char", "")
            chars.append(c if isinstance(c, str) else "")
    return _spans_over_chars(chars)
