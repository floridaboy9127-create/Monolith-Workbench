# -*- coding: utf-8 -*-
"""monolith_core.footnote_model -- a note: a footnote (its mark in the text,
its note) and a margin note (``\\marginpar``: its note beside its line).

A footnote is ONE atom in its page's glyph stream
(``model_atoms.FootnoteContainer``) wrapping a :class:`FootnoteNote`: the
note's content -- the document's own ``Glyph`` atoms, a ``"\\n"`` glyph
between paragraphs -- and ``display``, the mark's visible number.

The number is not stored. As LaTeX's ``footnote`` counter numbers them in the
``article`` class, footnotes are numbered 1, 2, 3, ... in document order and
never reset; :func:`number_footnotes` derives the numbers on demand and hands
each note its ``display`` -- a render-time value, never saved, exactly as an
equation reference's number is (``equation_numbering``). Adding or removing a
footnote therefore renumbers every later one, and the atom itself never
changes.

The mark is set the way LaTeX's ``\\@makefnmark`` sets it --
``\\@textsuperscript{\\normalfont n}``: the number as a prose superscript. The
FlowEngine places it through its own prose-superscript path (the script size
of ``math_declared_script_size_pt``, raised by TeX's rule 18a), so this
structure deliberately has no ``get_size``: it is never taken for a sized
atom, and no script geometry is restated here.

The note's glyphs round-trip through the ONE glyph model and serialiser
(``model_atoms.glyph_to_dict`` / ``glyph_from_dict``), fetched lazily at this
seam, as ``text_box_model`` fetches them, so this module imports nothing from
``model_atoms`` at load and the model tier's order stays one-way. A note holds
text -- plain glyphs, formatted as the page's are -- and never a footnote:
LaTeX sets no footnote inside a footnote's text.

A margin note is ONE atom too (``model_atoms.MarginNoteContainer``) wrapping a
:class:`MarginNote`: LaTeX's ``\\marginpar[left]{right}`` -- the text set when
the note stands in the right margin, the text for the left margin (the same
text when the source gives none), and whether ``\\reversemarginpar`` was in
force at it. It puts nothing in its line (LaTeX's ``\\marginpar`` sets no mark
and keeps its line's spacing, ``\\@bsphack`` / ``\\@esphack``); its note is set
beside that line by ``FlowEngine.margin_notes``. A margin note's content is a
note's content, by the same rule -- and it holds neither a footnote (TeX's
insertion inside the note's ``\\vtop`` never reaches the page) nor a margin
note (``\\marginpar`` in inner mode is LaTeX's ``\\@parmoderr``).

Qt-free. Pure.
"""

from .glyph_edit import edit_glyphs
from .number_styles import ARABIC, STYLES, format_value

KIND = "footnote"
MARGIN_NOTE_KIND = "margin_note"

# A note's type: Monolith's \\footnotesize token (an index of
# ``model_atoms.SCALE_POINTS_PT``), the size LaTeX's \\@footnotetext sets a
# note in.
FOOTNOTE_SCALE_IDX = 2


def _model_glyph_types():
    """The document's Glyph model and its serialisers, fetched lazily --
    the same seam ``text_box_model._model_glyph_types`` is, for the same
    reason (one glyph model, one serialiser, one-way load order)."""
    from monolith_core.model_atoms import (
        Glyph, glyph_to_dict, glyph_from_dict)
    return Glyph, glyph_to_dict, glyph_from_dict


def _coerce_note_glyphs(value, what="a footnote's note"):
    """The note's content as a list of glyphs: text (a formula's glyphs
    included) and the inline atoms a line holds -- a formula's structure, a
    citation, an equation reference. ``ValueError`` for anything else: a
    non-sequence, a block, a picture, a kept LaTeX block (compiled at the
    body's size, not the note's), or a note -- a footnote or a margin note --
    inside the note. ``what`` names the note in the message."""
    if value is None:
        return []
    try:
        items = list(value)
    except TypeError:
        raise ValueError("%s is a sequence of glyphs" % what) from None
    Glyph, _to, _from = _model_glyph_types()
    from .model_atoms import CitationGlyph, EquationRefGlyph, MathContainer
    for item in items:
        if isinstance(getattr(item, "structure", None), FootnoteNote):
            raise ValueError("%s may not hold a footnote" % what)
        if isinstance(getattr(item, "structure", None), MarginNote):
            raise ValueError("%s may not hold a margin note" % what)
        if type(item) is not Glyph and not isinstance(
                item, (MathContainer, CitationGlyph, EquationRefGlyph)):
            raise ValueError("%s holds text and inline atoms, not %s"
                             % (what, type(item).__name__))
    return items


class FootnoteNote:
    """The note of one footnote: ``glyphs`` (its content, in order),
    ``restart_at`` (the number its mark takes when the numbering restarts
    at it -- a class resetting the counter per chapter, an explicit number --
    or None when it continues the sequence), ``number_style`` (the style its
    number is printed in, ``number_styles``), ``lapped`` (its mark is set in
    a box of no width, the text after it set where the mark begins -- as
    LaTeX's \\maketitle sets a \\thanks mark: \\rlap), and the render-time
    ``display`` of its mark, set by :func:`number_footnotes`."""

    KIND = KIND
    __slots__ = ("glyphs", "restart_at", "number_style", "lapped", "display")

    def __init__(self, glyphs=None, restart_at=None, number_style=ARABIC,
                 lapped=False):
        self.glyphs = _coerce_note_glyphs(glyphs)
        if restart_at is not None and (
                isinstance(restart_at, bool) or not isinstance(restart_at, int)
                or restart_at < 0):
            raise ValueError("a footnote's restart number is an integer >= 0,"
                             " not %r" % (restart_at,))
        self.restart_at = restart_at
        if number_style not in STYLES:
            raise ValueError("a footnote's number style is one of %r, not %r"
                             % (STYLES, number_style))
        self.number_style = number_style
        if not isinstance(lapped, bool):
            raise ValueError("a footnote's lapped mark is True or False, "
                             "not %r" % (lapped,))
        self.lapped = lapped
        # The mark's visible number: supplied by number_footnotes before
        # layout, as an equation reference's is; empty until then.
        self.display = ""

    def set_display(self, display):
        """Set the mark's visible number (render-time only, never saved);
        True when it changed."""
        new = str(display)
        if new == self.display:
            return False
        self.display = new
        return True

    def to_dict(self):
        """JSON-safe dict carrying ``kind``; the displayed number is not
        saved, a restart is (only when there is one), and so are a number
        style other than arabic and a lapped mark."""
        _Glyph, glyph_to_dict, _from = _model_glyph_types()
        data = {"kind": KIND,
                "glyphs": [glyph_to_dict(glyph) for glyph in self.glyphs]}
        if self.restart_at is not None:
            data["restart_at"] = self.restart_at
        if self.number_style != ARABIC:
            data["number_style"] = self.number_style
        if self.lapped:
            data["lapped"] = True
        return data

    @classmethod
    def from_dict(cls, data):
        """A note from ``to_dict`` output; ``ValueError`` for anything else."""
        if not isinstance(data, dict) or data.get("kind") != KIND:
            raise ValueError("not a footnote: %r" % (
                data.get("kind") if isinstance(data, dict) else data,))
        stored = data.get("glyphs", [])
        if not isinstance(stored, list) or not all(
                isinstance(entry, dict) for entry in stored):
            raise ValueError("a footnote's glyphs are a list of glyph dicts")
        _Glyph, _to, glyph_from_dict = _model_glyph_types()
        return cls([glyph_from_dict(entry) for entry in stored],
                   restart_at=data.get("restart_at"),
                   number_style=data.get("number_style", ARABIC),
                   lapped=data.get("lapped", False))

    def __repr__(self):
        return "FootnoteNote(%d glyph(s), display=%r)" % (
            len(self.glyphs), self.display)


class MarginNote:
    """The note of one margin note, as ``\\marginpar[left]{right}`` gives it:
    ``glyphs`` (the text set in the right margin), ``left_glyphs`` (the text
    set in the left margin, or None when it is the same text -- LaTeX's
    ``\\@ympar`` copies the one argument to both), and ``reverse`` (whether
    ``\\reversemarginpar`` was in force: in a one-sided document the note then
    stands in the left margin). Nothing of it is render-time state."""

    KIND = MARGIN_NOTE_KIND
    __slots__ = ("glyphs", "left_glyphs", "reverse")

    def __init__(self, glyphs=None, left_glyphs=None, reverse=False):
        self.glyphs = _coerce_note_glyphs(glyphs, "a margin note")
        self.left_glyphs = (None if left_glyphs is None else
                            _coerce_note_glyphs(left_glyphs, "a margin note"))
        if not isinstance(reverse, bool):
            raise ValueError("a margin note's reverse flag is a bool, not %r"
                             % (reverse,))
        self.reverse = reverse

    def glyphs_for(self, left):
        """The text set when the note stands in the left margin (``left``)
        or the right: ``\\@addmarginpar`` boxes ``#1`` for the left, ``#2``
        for the right."""
        if left and self.left_glyphs is not None:
            return self.left_glyphs
        return self.glyphs

    def iter_glyphs(self):
        """Every glyph the note holds: its right text, then its left text
        when it has one of its own."""
        yield from self.glyphs
        if self.left_glyphs is not None:
            yield from self.left_glyphs

    def to_dict(self):
        """JSON-safe dict carrying ``kind``; the left text only when the note
        has its own, the reverse flag only when set."""
        _Glyph, glyph_to_dict, _from = _model_glyph_types()
        data = {"kind": MARGIN_NOTE_KIND,
                "glyphs": [glyph_to_dict(glyph) for glyph in self.glyphs]}
        if self.left_glyphs is not None:
            data["left_glyphs"] = [glyph_to_dict(glyph)
                                   for glyph in self.left_glyphs]
        if self.reverse:
            data["reverse"] = True
        return data

    @classmethod
    def from_dict(cls, data):
        """A margin note from ``to_dict`` output; ``ValueError`` for anything
        else."""
        if not isinstance(data, dict) or data.get("kind") != MARGIN_NOTE_KIND:
            raise ValueError("not a margin note: %r" % (
                data.get("kind") if isinstance(data, dict) else data,))
        _Glyph, _to, glyph_from_dict = _model_glyph_types()

        def stored(name, default):
            entries = data.get(name, default)
            if entries is None:
                return None
            if not isinstance(entries, list) or not all(
                    isinstance(entry, dict) for entry in entries):
                raise ValueError("a margin note's %s are a list of glyph "
                                 "dicts" % name)
            return [glyph_from_dict(entry) for entry in entries]
        return cls(stored("glyphs", []), stored("left_glyphs", None),
                   reverse=data.get("reverse", False))

    def __repr__(self):
        return "MarginNote(%d glyph(s)%s%s)" % (
            len(self.glyphs),
            "" if self.left_glyphs is None
            else ", %d left" % len(self.left_glyphs),
            ", reversed" if self.reverse else "")


def _typed_glyph_maker(default_scale_idx):
    """The ``make_glyph`` of a note's in-place edit (``glyph_edit``): a typed
    character takes the size, weight, shape, family and colour of the nearest text
    glyph before the caret -- else after it, in an empty stretch -- as a word
    processor continues the text it is typed into; in an empty note, the
    note's own size (``default_scale_idx``). It never continues a formula, an
    atom or a script: a note's typed text is prose. A newline is a paragraph
    break, at that same size."""
    Glyph, _to, _from = _model_glyph_types()

    def prose(glyph):
        return (type(glyph) is Glyph and not glyph.math
                and not glyph.is_newline())

    def make_glyph(char, glyphs, index):
        source = next((g for g in reversed(glyphs[:index]) if prose(g)),
                      None) or next((g for g in glyphs[index:] if prose(g)),
                                    None)
        if source is None:
            return Glyph(char, scale_idx=default_scale_idx)
        if char == "\n":
            return Glyph(char, scale_idx=source.scale_idx,
                         size_pt_override=source.size_pt_override)
        return Glyph(char, scale_idx=source.scale_idx,
                     size_pt_override=source.size_pt_override,
                     bold=source.bold, shape=source.shape,
                     family=source.family, color=source.color)
    return make_glyph


def with_footnote_edit(note, caret, insert=None, delete=False,
                       forward_delete=False, delete_range=None):
    """ONE in-place edit of a footnote's text (``glyph_edit.edit_glyphs``):
    ``(new_note, new_caret)`` -- a new :class:`FootnoteNote` with the same
    restart, number style and mark, the original left as it was for Undo --
    or ``(note, caret)`` itself for a no-op."""
    new_glyphs, new_caret = edit_glyphs(
        note.glyphs, caret, _typed_glyph_maker(FOOTNOTE_SCALE_IDX),
        insert=insert, delete=delete, forward_delete=forward_delete,
        delete_range=delete_range)
    if new_glyphs is None:
        return note, new_caret
    return FootnoteNote(new_glyphs, restart_at=note.restart_at,
                        number_style=note.number_style,
                        lapped=note.lapped), new_caret


def with_margin_note_edit(note, caret, insert=None, delete=False,
                          forward_delete=False, delete_range=None):
    """ONE in-place edit of the text a margin note shows
    (:meth:`MarginNote.glyphs_for` its side: its left text when it is
    reversed and has one of its own, else its right text), by
    ``glyph_edit.edit_glyphs``: ``(new_note, new_caret)`` -- a new
    :class:`MarginNote` with its other text and side unchanged, the original
    left as it was for Undo -- or ``(note, caret)`` itself for a no-op."""
    from .model_atoms import DEFAULT_SCALE_IDX
    left = note.reverse and note.left_glyphs is not None
    new_glyphs, new_caret = edit_glyphs(
        note.left_glyphs if left else note.glyphs, caret,
        _typed_glyph_maker(DEFAULT_SCALE_IDX), insert=insert, delete=delete,
        forward_delete=forward_delete, delete_range=delete_range)
    if new_glyphs is None:
        return note, new_caret
    if left:
        return MarginNote(note.glyphs, new_glyphs,
                          reverse=note.reverse), new_caret
    return MarginNote(new_glyphs, note.left_glyphs,
                      reverse=note.reverse), new_caret


def is_margin_note(glyph):
    """Whether ``glyph`` is a margin note's atom (duck-typed on its note)."""
    return isinstance(getattr(glyph, "structure", None), MarginNote)


def is_footnote(glyph):
    """Whether ``glyph`` is a footnote's atom (duck-typed on its note)."""
    return isinstance(getattr(glyph, "structure", None), FootnoteNote)


def note_kinds(glyphs):
    """``(has_footnote, has_margin_note)``: whether any of ``glyphs`` is a
    footnote's atom (``is_footnote``), and whether any is a margin note's
    (``is_margin_note``) -- both told in one pass, by the same test."""
    footnote = margin = False
    for glyph in glyphs:
        note = getattr(glyph, "structure", None)
        if note is None:
            continue
        if isinstance(note, FootnoteNote):
            footnote = True
        elif isinstance(note, MarginNote):
            margin = True
        if footnote and margin:
            break
    return footnote, margin


def footnote_number_after(number, note):
    """The number the footnote of ``note`` takes when the footnote counter
    stands at ``number`` (0 before the first footnote), as LaTeX's
    ``footnote`` counter numbers it: one more, except a note whose numbering
    restarts (``restart_at``), which takes that number."""
    restart = note.restart_at
    return restart if restart is not None else number + 1


def footnote_mark_text(number, note):
    """The text of the mark numbered ``number`` of the footnote of ``note``:
    printed in the note's style (number_styles), as its source prints it; a
    value the style cannot show (a letter past z) in digits."""
    shown = format_value(number, note.number_style)
    return shown if shown is not None else str(number)


def number_footnotes(glyphs):
    """Number the footnotes among ``glyphs`` -- every page's glyphs, in
    reading order -- as LaTeX's ``footnote`` counter does
    (footnote_number_after), and set each note's display
    (footnote_mark_text). Returns ``(count, changed)``: how many footnotes
    there are, and whether any display changed."""
    count = 0
    number = 0
    changed = False
    for glyph in glyphs:
        if is_footnote(glyph):
            count += 1
            note = glyph.structure
            number = footnote_number_after(number, note)
            if note.set_display(footnote_mark_text(number, note)):
                changed = True
    return count, changed


__all__ = ("KIND", "MARGIN_NOTE_KIND", "FOOTNOTE_SCALE_IDX", "FootnoteNote",
           "MarginNote", "is_footnote", "is_margin_note", "note_kinds",
           "footnote_number_after", "footnote_mark_text", "number_footnotes",
           "with_footnote_edit", "with_margin_note_edit")
