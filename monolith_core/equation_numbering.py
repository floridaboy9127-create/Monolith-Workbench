# -*- coding: utf-8 -*-
"""
monolith_core.equation_numbering -- pure, Qt-free numbering and cross-reference
resolution for numbered display equations.

A numbered display equation is a ``MathContainer`` whose ``eq_numbered`` flag is
True (see ``monolith_core.models``); it carries a STABLE ``eq_key`` that survives
edits.  An ``EquationRefGlyph`` points at one such equation by that key.  Neither
stores a NUMBER -- the number is purely a function of document order, so this
module derives it on demand:

  * ``assign_numbers(pages)`` walks every page's glyph stream in reading order,
    numbers the numbered equations 1, 2, 3, ... and returns BOTH the ordered list
    of ``(eq_key, number)`` and the ``{eq_key: number}`` map.
  * ``resolve(eq_key, mapping)`` returns the number for a key, or ``None`` when
    the reference is dangling (its target was deleted).
  * ``ref_display(number)`` formats a resolved number as the visible token
    ``"(N)"``, or ``REF_UNRESOLVED`` (``"(??)"``) for a dangling reference --
    exactly what LaTeX's ``\\ref`` shows before the ``.aux`` is written.

This module imports nothing from Qt and nothing from ``models`` (it duck-types
the glyph stream by attribute), so it is a pure leaf of the core: it unit-tests
with hand-built objects and can never introduce a Qt dependency into the core.
"""

# The dangling-reference token, mirroring LaTeX's own "(??)" placeholder that a
# \\ref shows before the cross-reference is resolved.
REF_UNRESOLVED = "(??)"


from .footnote_model import is_footnote as _is_footnote
from .footnote_model import is_margin_note as _is_margin_note
from .resumable import ITEM_STRIDE, drive


def margin_note_glyphs(note):
    """A margin note's glyphs in the order LaTeX typesets them: its left
    text, then its right -- \\marginpar boxes both, the left first
    (\\@savemarbox\\@marbox before \\@currbox) -- the one text once when
    the note has no left text of its own."""
    if note.left_glyphs is not None:
        return list(note.left_glyphs) + list(note.glyphs)
    return list(note.glyphs)


def is_numbered_equation(glyph):
    """True iff ``glyph`` is a numbered display equation: it carries a truthy
    ``eq_numbered`` flag AND a non-empty ``eq_key``.  Duck-typed (no import of
    ``MathContainer``) so the numbering stays a pure leaf and a plain glyph,
    citation, figure or table -- none of which carry these attributes -- is
    simply skipped."""
    return (bool(getattr(glyph, "eq_numbered", False))
            and bool(getattr(glyph, "eq_key", None)))


def iter_document_glyphs(pages):
    """Yield every glyph across ``pages`` in reading order: page by page, then
    each page's glyph list in index order.

    Accepts any per-page object exposing a ``glyphs`` sequence, so it works on
    real ``Document`` pages and on hand-built test stand-ins alike.  A ``None``
    page list, a page without ``glyphs``, or a ``None`` glyph list each yield
    nothing rather than raising, so a partially-built document never crashes the
    numbering pass."""
    for page in pages or ():
        for glyph in getattr(page, "glyphs", ()) or ():
            yield glyph


def assign_numbers(pages):
    """Number every numbered display equation across ``pages`` in reading order.

    Returns ``(ordered, mapping)`` where ``ordered`` is a list of
    ``(eq_key, number)`` in document order (1-based and contiguous) and
    ``mapping`` is the ``{eq_key: number}`` dict.  Should a key ever repeat
    (it should not -- keys are unique uuids), the FIRST occurrence wins, so the
    mapping is always single-valued and the numbering stays contiguous."""
    ordered = []
    mapping = {}
    n = 0
    for glyph in iter_document_glyphs(pages):
        if not is_numbered_equation(glyph):
            continue
        key = str(glyph.eq_key)
        if key in mapping:
            continue
        n += 1
        mapping[key] = n
        ordered.append((key, n))
    return ordered, mapping


def resolve(eq_key, mapping):
    """The number for ``eq_key`` in ``mapping``, or ``None`` when the reference
    is dangling (its target equation is not present in the document)."""
    if eq_key is None:
        return None
    return mapping.get(str(eq_key))


def ref_display(number):
    """Format a resolved equation number as the visible cross-reference token
    ``"(N)"``, or the unresolved sentinel ``"(??)"`` when ``number`` is None."""
    if number is None:
        return REF_UNRESOLVED
    return "(%d)" % int(number)


def number_anchor_pt(col_right_pt, line_baseline_pt, eq_ascent_pt, eq_descent_pt):
    """Where the right-margin equation number is anchored, in document points.

    Returns ``(right_x_pt, center_y_pt)``:

      * ``right_x_pt`` is the column's right edge -- the number is RIGHT-aligned
        to it, so the caller subtracts the number's own measured width to get its
        left edge.  This is the LaTeX convention: the number hugs the right
        margin regardless of the equation's width or centering.
      * ``center_y_pt`` is the equation's optical vertical centre, so the number
        sits at the middle of a TALL atom (a stacked fraction or nested radical)
        rather than pinned to the text baseline.  The equation occupies
        ``[baseline - ascent, baseline + descent]`` (``+y`` downward), whose
        centre is ``baseline + (descent - ascent) / 2``.  The caller turns this
        centre into the number's own baseline using the number font's metrics.

    Pure arithmetic over four scalars -- no Qt, no font lookups -- so the
    placement is unit-testable without a live widget, exactly as ``float_layer``
    factors float geometry out of the view.  A degenerate (zero-height) atom
    falls back to the baseline, so a one-line equation's number sits on the line
    like ordinary text."""
    asc = float(eq_ascent_pt)
    desc = float(eq_descent_pt)
    if asc <= 0.0 and desc <= 0.0:
        center_y_pt = float(line_baseline_pt)
    else:
        center_y_pt = float(line_baseline_pt) + (desc - asc) / 2.0
    return (float(col_right_pt), center_y_pt)


def is_equation_ref(glyph):
    """True iff ``glyph`` is an equation CROSS-REFERENCE (an
    ``EquationRefGlyph``): it carries a non-empty ``eq_key``, is NOT itself a
    numbered equation (``eq_numbered`` is falsy), and its width/baseline
    provider exposes a resolved ``display`` token.

    Duck-typed on exactly those three attributes (no import of ``models``), so
    this stays a pure Qt-free leaf, mirroring ``is_numbered_equation`` above.
    The three-way test is unambiguous within the glyph model: a numbered
    display equation carries ``eq_key`` but ``eq_numbered`` True (excluded); a
    citation carries ``cite_key`` not ``eq_key`` (excluded); a plain glyph
    carries neither.  Only an ``EquationRefGlyph`` matches."""
    if not getattr(glyph, "eq_key", None):
        return False
    if getattr(glyph, "eq_numbered", False):
        return False
    struct = getattr(glyph, "structure", None)
    return hasattr(struct, "display")


def is_citation(glyph):
    """True iff ``glyph`` is a citation (a ``CitationGlyph``): it carries its
    keys, ``cite_keys`` -- duck-typed, as the predicates above are."""
    return bool(getattr(glyph, "cite_keys", None))


def page_numbering_signature(glyphs):
    """A hashable snapshot of one page's contribution to document numbering: the
    ``eq_key`` of each numbered display equation and of each cross-reference in
    reading order, tagged by kind (``"n"`` for a numbered equation, ``"r"`` for a
    reference), ``("f", <its note's identity>)`` for each footnote, and
    ``("c", <its keys>)`` for each citation (a footnote's and a margin
    note's references and citations after its item, a margin note's in the
    order LaTeX typesets them, margin_note_glyphs) -- the order LaTeX writes
    them to the ``.aux``, which the reference list and the labels its
    citations print are a function of.

    Why this exists.  The numbers are a function of the ORDERED numbered-
    equation keys and footnotes of the whole document, and every reference's
    resolved display of those numbers plus the reference's own key.  So while
    a page's signature is unchanged, nothing it contributes to the numbering
    has changed, and the incremental numbering (``numbering_index``) records
    a page again only when its signature differs from the one it recorded.
    The signature is cached per page (on ``page._num_sig``, by
    ``numbering_index.page_signature``) and reset by the model at every glyph
    mutation, so an unchanged page costs nothing to check.

    It captures the numbering STRUCTURE (which keys, in which order) and the
    keys the page's references point at, NOT the resolved display strings:
    those are written onto the atoms when a page is resolved
    (``numbering_index.NumberingIndex.resolve_page``).

    Pure and Qt-free: it reads only ``eq_key`` and ``eq_numbered`` THROUGH the
    same ``is_numbered_equation`` / ``is_equation_ref`` predicates the numbering
    itself uses -- so no membership logic is duplicated -- and unit-tests with
    hand-built objects.  O(page glyphs): one page, not the document.

    page_numbering_signature_steps run to its end."""
    return drive(page_numbering_signature_steps(glyphs))


def page_numbering_signature_steps(glyphs):
    """page_numbering_signature (see there) as a step generator
    (monolith_core.resumable) pausing every ITEM_STRIDE glyphs, whose value
    is the signature: how the bulk-paste pagination pump takes the signature
    of a page it is about to publish a slice at a time."""
    sig = []
    for i, g in enumerate(glyphs or ()):
        if not (i + 1) % ITEM_STRIDE:
            yield
        if is_numbered_equation(g):
            sig.append(("n", str(g.eq_key)))
        elif is_equation_ref(g):
            sig.append(("r", str(g.eq_key)))
        elif is_citation(g):
            sig.append(("c", tuple(g.cite_keys)))
        elif _is_footnote(g):
            # A footnote's number is its place among the document's
            # footnotes: each page contributes its footnotes, in order, by
            # the identity of their notes (unique among the live objects the
            # pages hold), so moving one before another renumbers both.
            sig.append(("f", id(g.structure)))
            for inner in g.structure.glyphs:
                if is_equation_ref(inner):
                    sig.append(("r", str(inner.eq_key)))
                elif is_citation(inner):
                    sig.append(("c", tuple(inner.cite_keys)))
        elif _is_margin_note(g):
            for inner in margin_note_glyphs(g.structure):
                if is_equation_ref(inner):
                    sig.append(("r", str(inner.eq_key)))
                elif is_citation(inner):
                    sig.append(("c", tuple(inner.cite_keys)))
    return tuple(sig)
