# -*- coding: utf-8 -*-
"""monolith_core.glyph_edit -- one text edit to a list of glyphs.

The single primitive behind every in-place edit of a formatted glyph run that
lives outside the page's own stream -- a text box's rich body
(``text_box_model``) and a note's text (``footnote_model``): insert a string
at a caret, remove the glyph before it (Backspace) or after it (Delete), or
remove a span (a selection). The caret is a glyph index. What a typed
character becomes is the caller's rule, handed in as ``make_glyph``; nothing
else differs between the callers, so it is written once.

Qt-free. Pure: it never mutates the list it is given.
"""


def edit_glyphs(glyphs, caret, make_glyph, insert=None, delete=False,
                forward_delete=False, delete_range=None):
    """Apply ONE edit to ``glyphs``: ``(new_glyphs, new_caret)``, or ``(None,
    caret)`` for a no-op -- an empty insert, a Backspace at 0, a Delete at the
    end, an empty span, or no edit asked for -- with the caret clamped to the
    list. ``delete_range=(lo, hi)`` removes ``[lo, hi)`` and seats the caret
    at ``lo``; it supersedes the single-glyph edits. ``insert`` inserts one
    glyph per character, ``make_glyph(char, glyphs, index)`` making each from
    the list as it stands and the position it is inserted at, and advances
    the caret past them."""
    n = len(glyphs)
    if delete_range is not None:
        lo, hi = delete_range
        lo = max(0, min(int(lo), n))
        hi = max(0, min(int(hi), n))
        if lo >= hi:
            return None, max(0, min(int(caret), n))
        return list(glyphs[:lo]) + list(glyphs[hi:]), lo
    k = max(0, min(int(caret), n))
    if insert:
        text = str(insert)
        if not text:
            return None, k
        inserted = [make_glyph(ch, glyphs, k) for ch in text]
        return list(glyphs[:k]) + inserted + list(glyphs[k:]), k + len(text)
    if forward_delete:
        if k >= n:
            return None, k
        return list(glyphs[:k]) + list(glyphs[k + 1:]), k
    if delete:
        if k <= 0:
            return None, 0
        return list(glyphs[:k - 1]) + list(glyphs[k:]), k - 1
    return None, k


__all__ = ("edit_glyphs",)
