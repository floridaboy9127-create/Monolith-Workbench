"""Shared document-statistics computation (Qt-free).

Single source of truth for the word / character / page / line counts shown by
both the Stats panel and the bottom status-bar readouts, so the two surfaces can
never disagree. The formula mirrors exactly what the Stats panel shipped with,
including its guards: a document whose ``text()`` or ``page_count()`` raises
degrades to empty text / one page rather than propagating the error, so a
consumer can never crash the window.

This module imports nothing from Qt (it belongs in ``monolith_core``): it takes a
document and returns plain integers.
"""

from __future__ import annotations

import dataclasses

# The single form-feed character used as the page separator (finding
# preserved verbatim from the original inline computation -- see
# compute_text_stats).
FORM_FEED = chr(0x0C)


@dataclasses.dataclass(frozen=True)
class DocStats:
    """The five counts the Stats panel and the status readouts share."""

    words: int
    chars: int
    chars_nows: int
    pages: int
    lines: int


def text_from_glyphs(glyphs):
    """Join a glyph sequence's ``.char`` into a plain string -- the same rule
    ``Document.text()`` applies to the active page, factored out here so it
    can also run against a plain SNAPSHOT list of glyph references (e.g. one
    taken off the UI thread by :mod:`monolith_core.async_stats`) rather than
    only the live page.

    Safe to run on a snapshot from any thread once the snapshot itself has
    been taken: ``Glyph`` is immutable after construction -- the same
    invariant ``Document._snapshot`` / ``_ActivePageUndo`` already rely on to
    shallow-copy a glyph list safely -- so a list of glyph REFERENCES can be
    read here without racing a concurrent edit to the LIVE page. The live
    page's own list can grow, shrink, or be replaced after the snapshot is
    taken; no glyph object already referenced by the snapshot is ever
    mutated in place.

    A malformed entry (missing or non-string ``.char``) is skipped rather
    than raising, mirroring ``compute_text_stats``'s degrade-rather-than-
    crash contract."""
    out = []
    for g in glyphs:
        c = getattr(g, "char", None)
        if isinstance(c, str):
            out.append(c)
    return "".join(out)


def compute_text_stats(text):
    """Word / character / non-whitespace-character / line counts for a plain
    string, returned as a dict with keys ``words``, ``chars``, ``chars_nows``,
    ``lines`` -- the O(len(text)) part of :func:`compute_doc_stats`, pulled
    out so it can run standalone against a snapshot string (e.g. off the UI
    thread) as well as inline. Byte-for-byte the same rules
    ``compute_doc_stats`` has always used:

    * ``chars`` is the raw length of ``text``.
    * A form-feed (the page separator) is treated as a space before word /
      line counting so it neither joins two words nor is counted as a line
      break.
    * ``words`` is the number of whitespace-delimited tokens.
    * ``chars_nows`` excludes every whitespace character.
    * ``lines`` is one more than the number of newlines, never below one.

    A non-string ``text`` degrades to the empty-string result rather than
    raising, the same tolerance ``compute_doc_stats`` already applied to a
    non-string return from ``document.text()`` (finding P3-L5, 2026-09-02
    audit)."""
    if not isinstance(text, str):
        text = ""
    clean = text.replace(FORM_FEED, " ")
    words = sum(1 for w in clean.replace("\n", " ").split() if w)
    chars = len(text)
    chars_nows = sum(1 for ch in text if not ch.isspace())
    lines = max(1, clean.count("\n") + 1)
    return {
        "words": words,
        "chars": chars,
        "chars_nows": chars_nows,
        "lines": lines,
    }


def compute_doc_stats(document):
    """Count words, characters, characters-excluding-whitespace, pages, and
    lines for ``document`` and return them as a :class:`DocStats`.

    Delegates the O(page-size) counting to :func:`compute_text_stats` and the
    O(1) page count to ``document.page_count()`` -- byte-for-byte the same
    two steps this function always performed, now SHARED with the async path
    (:mod:`monolith_core.async_stats`) instead of duplicated. ``text()``
    failing degrades to an empty document; ``page_count()`` failing degrades
    to a single page -- unchanged from before.
    """
    try:
        text = document.text()
    except Exception:
        text = ""
    if not isinstance(text, str):
        # text() returning None (or any non-string) instead of raising must
        # degrade the same way a raise does, per this function's own
        # documented contract (finding P3-L5, 2026-09-02 audit).
        text = ""
    stats = compute_text_stats(text)
    try:
        pages = document.page_count()
    except Exception:
        pages = 1
    return DocStats(
        words=stats["words"],
        chars=stats["chars"],
        chars_nows=stats["chars_nows"],
        pages=pages,
        lines=stats["lines"],
    )
