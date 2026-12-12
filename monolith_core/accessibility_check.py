"""Accessibility lint (Qt-free): find placed images that need alt text,
notes with no text, and printed pages whose text a reader cannot reach.

A compile-free document rule -- the core half of the Check Accessibility lint,
the model-level peer of ``monolith_core.notation``. It walks each page for
placed images -- media floats (a ``FloatingObject`` whose ``content`` is a
``MediaContainer`` wrapping an ``ImageStructure``) and inline images (a
``MediaContainer`` glyph in the page's text flow) -- and flags every one that is
NOT marked decorative yet carries no alt text, mirroring the model's coherence
invariant: a decorative image needs no alt text, a non-decorative one should
describe itself. It also flags every footnote and margin note whose text is
empty: its mark or place stands in the text with nothing for a reader to reach.
And it flags every printed page that is a page of a source document placed as
it is (a fixed or background ``Page.source``): its content is a picture of the
original page, so its text cannot be read aloud or searched, and nothing of
Monolith's can carry a text alternative for it; a reference page is never
printed, and so is not part of what a reader receives.

The finding's attribute surface matches what the shared diagnostics panel
consumes, so it is listed with no special-casing. A media float has no source
glyph, so its finding is non-anchored -- the same display path the notation
check already uses for a floating object; an inline image IS a glyph, so its
finding is anchored to that glyph, as a notation finding is.

Qt-free and side-effect-free: it reads the document model and returns findings,
mutating nothing, so the same headless gate that pins the other core rules can
pin this one.
"""

from monolith_core.model_atoms import MediaContainer, ImageStructure
from monolith_core.footnote_model import is_footnote, is_margin_note

_SEVERITY_RANK = {"error": 0, "warning": 1, "info": 2}


class AccessibilityFinding:
    """One accessibility finding: ``kind`` ``"alt_text"`` -- a placed image
    that is not decorative and has no alt text -- ``"empty_note"`` -- a
    footnote or margin note with no text -- or ``"page_text"`` -- a printed
    page that is a page of a source document placed as it is.

    The attribute surface (``severity`` / ``message`` / ``page_idx`` /
    ``glyph_idxs`` / ``anchored`` / ``severity_rank``) intentionally matches what
    the findings panel consumes, so the existing display machinery shows it with
    no special-casing. A media float has no source glyph, so ``glyph_idxs`` is the
    empty tuple and ``anchored`` is False -- the same non-anchored path the
    notation check already uses for a floating object. An inline image passes
    its glyph's index within the page, as a notation finding does, so its
    finding is anchored and the panel can take the user to it; so does a
    note, its atom being a glyph of the page.
    """

    __slots__ = ("kind", "severity", "message", "page_idx", "glyph_idxs")

    def __init__(self, kind, message, page_idx, glyph_idxs=()):
        self.kind = kind
        self.severity = "warning"
        self.message = message
        self.page_idx = page_idx
        self.glyph_idxs = tuple(glyph_idxs)

    @property
    def anchored(self):
        """True only when there is a canvas position to jump to: an inline
        image's glyph. A media float has no source glyph, so its finding is
        never anchored."""
        return self.page_idx is not None and bool(self.glyph_idxs)

    def severity_rank(self):
        return _SEVERITY_RANK.get(self.severity, 3)

    def __repr__(self):
        return "AccessibilityFinding(%r, page_idx=%r)" % (self.kind,
                                                           self.page_idx)


def scan(pages):
    """Return a list of :class:`AccessibilityFinding`, one per placed image that
    is not marked decorative and carries no alt text, in document order: page by
    page, that page's media floats in their order on the page, then its inline
    images in text order; then that page's footnotes and margin notes with no
    text (every text of a margin note empty), in text order. A page that is a
    printed page of a source document (``page.source`` in the ``fixed`` or
    ``background`` role) is reported first among its page's findings.

    ``pages`` is the document's page list (``document.pages``). A media float is a
    ``FloatingObject`` whose ``content`` is a ``MediaContainer`` wrapping an
    ``ImageStructure``; its image's ``decorative`` and ``alt_text`` drive the
    rule; an inline image is a ``MediaContainer`` glyph in the page's
    ``glyphs``, reported with its index there. Non-media floats (text boxes,
    figures, tables, LaTeX blocks) and images that are decorative or already
    carry alt text contribute nothing.
    """
    findings = []
    for page_idx, page in enumerate(pages):
        source = getattr(page, "source", None)
        if source is not None and source.prints:
            findings.append(AccessibilityFinding(
                "page_text",
                "Page %d is page %d of a PDF, placed as it is: a screen "
                "reader cannot read its text" % (page_idx + 1, source.page),
                page_idx))
        floats = getattr(page, "floats", None) or []
        for fo in floats:
            content = getattr(fo, "content", None)
            if not isinstance(content, MediaContainer):
                continue
            structure = getattr(content, "structure", None)
            if not isinstance(structure, ImageStructure):
                continue
            image = structure.image
            if image.decorative:
                continue
            if (image.alt_text or "").strip():
                continue
            findings.append(AccessibilityFinding(
                "alt_text",
                "Image on page %d is missing alt text" % (page_idx + 1),
                page_idx))
        glyphs = getattr(page, "glyphs", None) or []
        for glyph_idx, glyph in enumerate(glyphs):
            if not isinstance(glyph, MediaContainer):
                continue
            structure = getattr(glyph, "structure", None)
            if not isinstance(structure, ImageStructure):
                continue
            image = structure.image
            if image.decorative or (image.alt_text or "").strip():
                continue
            findings.append(AccessibilityFinding(
                "alt_text",
                "Inline image on page %d is missing alt text" % (page_idx + 1),
                page_idx, (glyph_idx,)))
        for glyph_idx, glyph in enumerate(glyphs):
            if is_footnote(glyph):
                texts, what = (glyph.structure.glyphs,), "Footnote"
            elif is_margin_note(glyph):
                texts = (glyph.structure.glyphs,
                         glyph.structure.left_glyphs or ())
                what = "Margin note"
            else:
                continue
            if any(g.char.strip() for text in texts for g in text):
                continue
            findings.append(AccessibilityFinding(
                "empty_note",
                "%s on page %d has no text" % (what, page_idx + 1),
                page_idx, (glyph_idx,)))
    return findings


def counts(findings):
    """Tally findings by severity into ``(errors, warnings, infos)`` -- the same
    shape ``notation.counts`` returns, for a uniform caller. Every finding is a
    warning today, but the shape matches the diagnostics counter."""
    e = w = i = 0
    for f in (findings or []):
        if f.severity == "error":
            e += 1
        elif f.severity == "warning":
            w += 1
        elif f.severity == "info":
            i += 1
    return (e, w, i)
