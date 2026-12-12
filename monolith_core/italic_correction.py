# -*- coding: utf-8 -*-
r"""monolith_core.italic_correction -- where LaTeX sets an italic correction.

LaTeX's text font commands (``\textit``, ``\textbf``, ``\texttt``, ``\emph``
and the rest of ``\DeclareTextFontCommand``, latex.ltx ltfntcmd) set their
argument between two checks:

- ``\check@icr``, after the group: when the font the command returns to is
  upright (``\fontdimen1`` zero) and the next token is not in
  ``\nocorrlist`` ("," and "."), ``\/`` -- the italic correction of the
  argument's last character, in that character's own font, even when it is
  upright (an upright "f" or "y" has one) and even when it is zero;
- ``\check@icl``, after the font switch: when the command's font is upright
  and the argument does not open with "," or ".", ``\/`` after the text
  before the command -- its last character's correction.

A list item's label is a box of its own (``\box\@labels``): no correction
is set at its end.

Either reaches back past one skip and one penalty (``\sw@slant``,
``\fix@penalty``: a space, a no-break space, a ``\linebreak``), not past the
``\hfil`` a ``\\`` ends in.  An ``\/`` after anything but a character sets
nothing.

The canvas keeps no record of which command set a run; its glyphs carry
their faces.  So the rule is read off the glyphs: where the face changes INTO
an upright one -- the start of an upright command's text, or the outer text
an upright font returns to -- unless the glyph after the change is "," or
".", the last character before the change takes its correction; and where a
slanted or bold run ends a paragraph, or meets a formula, an atom, a mark or
a ``\\`` (the text after a command), its last character takes it -- a URL
url.sty sets being a formula.  A face is
the declaration NFSS sets a Latin Modern glyph in (``lm_text_faces``), any
other family's glyph by its family, weight and shape; size is no part of it
(``\large`` is no text command).

Where the source says what LaTeX set -- an imported glyph's
``italic_correction`` mark (``Glyph.italic_correction``: True, ``\/`` after
it; False, none) -- the mark decides in the rule's place, at each point the
rule decides: a face change after the glyph, or the end of its run.  An
importer that reads its source's commands knows them (a declaration such as
``\itshape`` sets no correction where its group ends; an upright command's
``\check@icl`` corrects the text before it whatever face that command's
argument opens in; ``\/`` itself); the faces alone do not.  A True mark
also sets one where the text goes on in its face, where the rule sets none:
the source's ``\/`` between two characters of one face -- ``\textit{a}``
followed by ``\textit{b}`` (``\check@icr``'s ``\maybe@ic`` after the first
group, in the upright font it returns to), ``f\/i`` -- an explicit kern,
which ends TeX's main loop there (no ligature or font kern across it).  A
correction never stands at the end of a list item's label, a box of its
own.

The canvas folds the correction into the character's advance, the justify
pass sets it as TeX's explicit kern, and the export emits ``\/`` there -- one
rule, read by all three.

Pure core: no Qt, no I/O.
"""

from monolith_core.lm_text_faces import (
    BOLD_SERIES, MEDIUM_SERIES, SHAPE_CODES, SLANTED_SHAPES as _NFSS_SLANTED,
    declaration_of, family_code, merge_shape)
from monolith_core.url_breaks import is_url

# LaTeX's \nocorrlist: the characters no correction is set before.
NO_CORRECTION_BEFORE = frozenset((",", "."))

# The glyph shapes set in a slanted face (for a family that is not Latin
# Modern, whose declarations lm_text_faces does not hold).
_SLANTED_GLYPH_SHAPES = frozenset(("italic", "slanted", "smallcaps_slanted"))

# What \sw@slant reaches back past: an interword space (a skip), a no-break
# space (a penalty and a skip), a \linebreak (a penalty, and the skip it put
# back).
_LOOKED_PAST = frozenset((" ", " ", "\u000b"))

# The in-paragraph line breaks \\ and \newline (\@gnewline, as LaTeX sets
# them in a justified paragraph): each ends in \hfil.
_LINE_BREAKS = frozenset(("\u2028", "\u0085"))

# The soft hyphen (\-): a discretionary, no character -- \/ after it sets
# nothing.
_SOFT_HYPHEN = "­"


def _is_text(g):
    """Whether ``g`` is a character of text: not a formula's glyph (a URL's
    character is url.sty's formula's: url_breaks, which sets its italic
    corrections), not an atom (a structure), not a hard or line break."""
    if getattr(g, "math", False) or is_url(g):
        return False
    if hasattr(g, "structure"):
        return False
    try:
        if g.is_newline() or g.is_page_break():
            return False
    except AttributeError:
        return False
    return g.char not in _LINE_BREAKS


def face(g):
    """The face of the text glyph ``g`` for this rule: ``(declaration,
    slanted, bold)``, the declaration being the NFSS shape lmodern sets it
    from (``lm_text_faces.declaration_of``) or, for any other family, its
    family, weight and shape."""
    family = getattr(g, "family", None)
    bold = bool(getattr(g, "bold", False))
    shape = getattr(g, "shape", None)
    code = family_code(family)
    if code is None:
        return ((family, bold, shape), shape in _SLANTED_GLYPH_SHAPES, bold)
    series = BOLD_SERIES if bold else MEDIUM_SERIES
    declaration = declaration_of(code, series, merge_shape(
        code, series, "n", SHAPE_CODES.get(shape, "n")))
    return (declaration, declaration[2] in _NFSS_SLANTED,
            declaration[1] == BOLD_SERIES)


def _correctable(glyphs, i):
    """Whether an italic correction can stand after glyph ``i`` of
    ``glyphs``: a character of text, not a space, a no-break space, a
    ``\\linebreak`` or a soft hyphen (what ``\\/`` after them sets is
    nothing, or reaches back past them), nor the last character of a list
    item's label (a box of its own, ``\\box\\@labels``: no correction
    reaches past its end)."""
    g = glyphs[i]
    if not _is_text(g) or g.char in _LOOKED_PAST or g.char == _SOFT_HYPHEN:
        return False
    label = getattr(g, "list_label", None)
    if label is not None and (i + 1 >= len(glyphs) or getattr(
            glyphs[i + 1], "list_label", None) != label):
        return False
    return True


def _decision(glyphs, i):
    """The rule's reading of glyph ``i`` of ``glyphs``: ``(decides,
    corrected)`` -- whether the glyph stands where the rule decides (a face
    change after it, past what ``\\sw@slant`` reaches back over, or the end
    of its run), and whether the rule sets a correction after it."""
    g = glyphs[i]
    if not _correctable(glyphs, i):
        return False, False
    own = face(g)
    previous = own
    count = len(glyphs)
    j = i + 1
    while j < count:
        h = glyphs[j]
        if not _is_text(h):
            break
        h_face = face(h)
        if h_face[0] != previous[0]:
            # The face changes here: into an upright face, before anything
            # but "," or ".", the character before takes its correction.
            return True, (not h_face[1]
                          and h.char not in NO_CORRECTION_BEFORE)
        if h.char not in _LOOKED_PAST:
            return False, False
        previous = h_face
        j += 1
    # The paragraph's end, a formula, an atom, a mark or a \\: the text after
    # a command; a slanted or bold run ending there is corrected.
    return True, own[1] or own[2]


def corrected(glyphs, i):
    """Whether LaTeX sets an italic correction (``\\/``) after glyph ``i``
    of ``glyphs`` (see the module docstring): where the rule decides, the
    glyph's own mark (``italic_correction``) when it carries one, else the
    rule; where its text goes on in its face, a True mark."""
    decides, rule = _decision(glyphs, i)
    mark = getattr(glyphs[i], "italic_correction", None)
    if decides:
        return rule if mark is None else mark
    return mark is True and _correctable(glyphs, i)


def correction_target(glyphs):
    """The index of the glyph of ``glyphs`` an italic correction set after
    the last of them corrects -- LaTeX's ``\\/`` reaching back past one
    skip and one penalty (``\\sw@slant``, ``\\fix@penalty``: a space, a
    no-break space, a ``\\linebreak``) to a character -- or None: what
    stands there is no character of text (``\\/`` sets nothing)."""
    k = len(glyphs) - 1
    if k >= 0 and _is_text(glyphs[k]) and glyphs[k].char in _LOOKED_PAST:
        k -= 1
    if k < 0:
        return None
    g = glyphs[k]
    if (not _is_text(g) or g.char in _LOOKED_PAST
            or g.char == _SOFT_HYPHEN):
        return None
    return k


def stated_points(glyphs, start=0, stop=None):
    """The indices in ``range(start, stop)`` (``stop`` None: to the end) of
    the glyphs where the rule decides (see :func:`corrected`) that carry no
    mark: where a source stating each correction it sets sets none."""
    end = len(glyphs) if stop is None else min(stop, len(glyphs))
    return [i for i in range(max(0, start), end)
            if getattr(glyphs[i], "italic_correction", None) is None
            and _decision(glyphs, i)[0]]


def corrected_indices(glyphs, start=0, stop=None):
    """The indices in ``range(start, stop)`` (``stop`` None: to the end)
    after whose glyph LaTeX sets an italic correction, in order."""
    end = len(glyphs) if stop is None else min(stop, len(glyphs))
    return [i for i in range(max(0, start), end) if corrected(glyphs, i)]


__all__ = ("NO_CORRECTION_BEFORE", "face", "corrected", "corrected_indices",
           "correction_target", "stated_points")
