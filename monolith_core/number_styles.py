"""
monolith_core.number_styles -- the styles a number is printed in, and the
printing -- pure, Qt-free.

LaTeX's ``\\arabic``, ``\\roman``, ``\\Roman``, ``\\alph``, ``\\Alph`` and
``\\fnsymbol``: the style names, and :func:`format_value`, which prints a
value in one as LaTeX does. The LaTeX numbering emulator (``latex_numbering``) numbers
counters with it, and a note's mark (``footnote_model``) is displayed with
it, so a note and the counter it came from are printed by one rule.

The sequences themselves are held once, for every numbering that prints
them: :func:`roman_numeral`, and the two letter sequences a document format
may define -- :func:`letters_repeated` (``a ... z, aa, bb``: Word's letter
formats, and OpenDocument's without letter synchronization) and
:func:`letters_positional` (``a ... z, aa, ab``: OpenDocument's with it,
ODF 1.3 Part 3 section 19.505).
"""

# The Roman numerals, largest first, with the subtractive pairs.
_ROMAN_NUMERALS = ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"),
                   (100, "c"), (90, "xc"), (50, "l"), (40, "xl"), (10, "x"),
                   (9, "ix"), (5, "v"), (4, "iv"), (1, "i"))


class LabelTooLong(ValueError):
    """A letter label longer than the length a caller allows; ``length`` is
    the length it would have."""

    def __init__(self, length, limit):
        super().__init__("a letter label of %d characters (at most %d)"
                         % (length, limit))
        self.length = length


def roman_numeral(value):
    """The positive integer ``value`` in lower-case Roman numerals (a
    thousand and more as repeated ``m``)."""
    numerals = []
    for amount, symbol in _ROMAN_NUMERALS:
        while value >= amount:
            numerals.append(symbol)
            value -= amount
    return "".join(numerals)


def letters_repeated(value, max_chars=None):
    """The positive integer ``value`` in the lower-case letter sequence that
    repeats one letter past ``z``: ``a ... z, aa, bb ... zz, aaa``.
    :class:`LabelTooLong` when longer than ``max_chars`` -- found before the
    label is built."""
    repeats = (value - 1) // 26 + 1
    if max_chars is not None and repeats > max_chars:
        raise LabelTooLong(repeats, max_chars)
    return chr(ord("a") + (value - 1) % 26) * repeats


def letters_positional(value, max_chars=None):
    """The positive integer ``value`` in the lower-case letter sequence that
    counts in letters past ``z``: ``a ... z, aa, ab ... az, ba ... zz,
    aaa``. :class:`LabelTooLong` when longer than ``max_chars``."""
    digits = []
    while value > 0:
        value -= 1
        digits.append(chr(ord("a") + value % 26))
        value //= 26
    if max_chars is not None and len(digits) > max_chars:
        raise LabelTooLong(len(digits), max_chars)
    return "".join(reversed(digits))


# A counter's printed form: ``style`` of its own value.
ARABIC, ROMAN, UPPER_ROMAN, ALPH, UPPER_ALPH, FNSYMBOL = (
    "arabic", "roman", "Roman", "alph", "Alph", "fnsymbol")
STYLES = (ARABIC, ROMAN, UPPER_ROMAN, ALPH, UPPER_ALPH, FNSYMBOL)

# LaTeX's \@fnsymbol (latex.ltx) in text, 1 to 9: \textasteriskcentered,
# \textdagger, \textdaggerdbl, \textsection, \textparagraph,
# \textbardbl, then the first three doubled -- each as the character LaTeX's
# utf8 input encoding reads as that command (utf8enc.dfu: U+204E, U+2020,
# U+2021, U+00A7, U+00B6, U+2016), so the canvas and the export set it with
# that command's glyph.
_FNSYMBOLS = ("\u204e", "\u2020", "\u2021", "\u00a7", "\u00b6", "\u2016",
              "\u204e\u204e", "\u2020\u2020", "\u2021\u2021")


def format_value(value, style):
    """``value`` as LaTeX prints it in ``style``; None where LaTeX would not
    print one (a letter or a Roman numeral out of range, a negative
    value), ``""`` for zero in the letter and Roman styles, as LaTeX does."""
    if style == ARABIC:
        return str(value)
    if value == 0 and style in (ALPH, UPPER_ALPH, ROMAN, UPPER_ROMAN,
                                FNSYMBOL):
        return ""
    if value < 0:
        return None
    if style == FNSYMBOL:
        if value > len(_FNSYMBOLS):
            return None
        return _FNSYMBOLS[value - 1]
    if style in (ALPH, UPPER_ALPH):
        if value > 26:
            return None
        letter = "abcdefghijklmnopqrstuvwxyz"[value - 1]
        return letter.upper() if style == UPPER_ALPH else letter
    if style in (ROMAN, UPPER_ROMAN):
        text = roman_numeral(value)
        return text.upper() if style == UPPER_ROMAN else text
    return None



__all__ = ("ARABIC", "ROMAN", "UPPER_ROMAN", "ALPH", "UPPER_ALPH",
           "FNSYMBOL", "STYLES", "format_value", "roman_numeral", "letters_repeated",
           "letters_positional", "LabelTooLong")
