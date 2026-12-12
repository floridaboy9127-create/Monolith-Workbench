"""monolith_core.fixed_spaces -- Unicode's spaces of a set width.

The one home of what Monolith knows about them: which characters they are,
which of them do not break a line, which are a share of the em, and how a
width in ems is made of those.

* :data:`FIXED_SPACES` -- the en and em quads and spaces, the three-, four-
  and six-per-em spaces, the figure, punctuation, thin and hair spaces
  (U+2000-U+200A), the narrow no-break space (U+202F) and the medium
  mathematical space (U+205F). No font Monolith exports with has a glyph for
  them under pdflatex, and none needs one: each is an empty advance, which
  the export writes on either engine as a space of exactly the width the
  canvas gives it (``latex_escape.encoding_scripts``).
* :data:`NO_BREAK_FIXED_SPACES` -- the figure space and the narrow no-break
  space, which do not break a line.
* :data:`EM_SHARE_SPACES` -- the fixed spaces whose Unicode width is a share
  of the em (the em space one em, the en space a half, the three-, four- and
  six-per-em spaces a third, a quarter and a sixth), each with that share
  written as LaTeX writes it -- ``\\quad`` is ``1em``, ``\\enskip`` ``.5em``,
  ``\\thinspace`` ``.16667em``; the third and the quarter to the same five
  places. TeX's em is the font's quad (fontdimen 6), which for a bold cut is
  wider than its size: the canvas sets each of these spaces as TeX sets
  ``<share>em`` in its font (``tfm_widths``). The other fixed spaces are as
  wide as their font draws them.
* :func:`twelfths` and :func:`em_share_text` -- a width in ems as those
  spaces make it: in twelfths of an em (their shares are 12, 6, 4, 3 and 2
  twelfths), as few of them as make it.

Qt-free; the standard library only.
"""

FIXED_SPACES = frozenset(chr(code) for code in
                         tuple(range(0x2000, 0x200B)) + (0x202F, 0x205F))
NO_BREAK_FIXED_SPACES = frozenset((" ", " "))
EM_SHARE_SPACES = {
    " ": "1",
    " ": "0.5",
    " ": "0.33333",
    " ": "0.25",
    " ": "0.16667",
}

# The em-share spaces by their width in twelfths of an em, widest first.
TWELFTHS_PER_EM = 12
_BY_TWELFTHS = tuple(sorted(
    ((int(round(float(share) * TWELFTHS_PER_EM)), char)
     for char, share in EM_SHARE_SPACES.items()), reverse=True))
if [n for n, _c in _BY_TWELFTHS] != [12, 6, 4, 3, 2]:
    raise ImportError("EM_SHARE_SPACES must be the em, en, three-, four- and "
                      "six-per-em spaces")
_EM_SPACE = _BY_TWELFTHS[0][1]
# How near a width in ems must be to a whole number of twelfths to be that
# many: LaTeX writes an em's share to five places (\thinspace .16667em).
EM_SHARE_TOLERANCE = 1e-4


def twelfths(em):
    """``(count, exact)``: the whole number of twelfths of an em, at least
    two (the narrowest em-share space), nearest the positive width ``em``;
    and whether that is ``em`` itself, within :data:`EM_SHARE_TOLERANCE`."""
    count = max(2, int(round(em * TWELFTHS_PER_EM)))
    return count, abs(count / float(TWELFTHS_PER_EM) - em) <= \
        EM_SHARE_TOLERANCE


def em_share_text(count):
    """The em-share spaces making ``count`` (at least two) twelfths of an
    em, widest first, the fewest that do: as many em spaces as fit, the rest
    by the narrower ones -- a remainder of one twelfth taking one em space
    back (thirteen twelfths are an en, a three- and a four-per-em space).
    ``ValueError`` for fewer than two twelfths, which none makes."""
    if count < 2:
        raise ValueError("no em-share spaces make %d twelfths of an em"
                         % count)
    ems, rest = divmod(count, TWELFTHS_PER_EM)
    if rest == 1:
        ems, rest = ems - 1, rest + TWELFTHS_PER_EM
    parts = [_EM_SPACE] * ems
    for width, char in _BY_TWELFTHS[1:]:
        while rest >= width and rest - width != 1:
            parts.append(char)
            rest -= width
    if rest:
        raise ValueError("no em-share spaces make %d twelfths of an em"
                         % count)
    return "".join(parts)
