"""
Accessibility controller (monolith_qt) -- drives the Check Accessibility lint.

A compile-free peer of the notation controller: the lint is a pure scan of the
document's placed images, so a check is instant and works with no pdflatex
installed. On Check Accessibility (palette / command) it asks the Qt-free
``monolith_core.accessibility_check.scan`` to find images that are not marked
decorative yet carry no alt text, and lists the findings in a findings panel.

It owns none of the scan logic (that is in core). A media float has no source
glyph, so its findings are non-anchored and the shared panel lists them with a
page-named message and no jump target -- the same non-anchored display path the
notation check already uses for a floating object. An inline image IS a glyph,
so its finding is anchored: opening it reaches that image on the canvas through
the page view's ``select_inline_media`` (the text cursor placed just before it),
where the Menu key or Shift+F10 opens its Image properties. The lint reads the
document but never mutates it and emits nothing into the export, so the PDF is
untouched.
"""

from PySide6.QtCore import QObject

from monolith_core import accessibility_check as accessibility_core
from monolith_qt.diagnostics_panel import DiagnosticsPanel


class AccessibilityController(QObject):
    """Runs the accessibility lint and routes findings to the shared panel."""

    def __init__(self, document, page_view, scroll_area,
                 status_setter=None, parent=None):
        super().__init__(parent)
        self._document = document
        self._pv = page_view
        self._status_setter = status_setter

        self.panel = DiagnosticsPanel(
            scroll_area, page_view=page_view,
            status_setter=status_setter, parent=parent, title="Accessibility")
        self.panel.set_jump_callback(self._jump_to)
        self.panel.set_close_callback(self._clear_canvas)

    # -- entry point -----------------------------------------------------

    def run_check(self):
        """Scan the document and show the findings. Wired onto the command
        context as ``accessibility_runner`` so CHECK_ACCESSIBILITY (and the
        palette) reach it through the one registry path."""
        findings = accessibility_core.scan(self._document.pages)
        self.panel.set_results(findings)
        if not findings:
            self._status("Check Accessibility: every image has alt text and "
                         "every note has text")
            return
        images = sum(1 for f in findings if f.kind == "alt_text")
        notes = sum(1 for f in findings if f.kind == "empty_note")
        pages = sum(1 for f in findings if f.kind == "page_text")
        parts = []
        if images:
            parts.append("%d image%s missing alt text"
                         % (images, "" if images == 1 else "s"))
        if notes:
            parts.append("%d empty note%s"
                         % (notes, "" if notes == 1 else "s"))
        if pages:
            parts.append("%d PDF page%s without readable text"
                         % (pages, "" if pages == 1 else "s"))
        self._status("Check Accessibility: " + ", ".join(parts))

    # -- panel callbacks -------------------------------------------------

    def _jump_to(self, f):
        """Take the user to an anchored finding -- an inline image or a note,
        whose finding carries its page and glyph index -- through the page
        view's ``select_inline_media``: the float / figure selection is cleared
        and the text cursor placed just before it, scrolled into view, so the
        Menu key or Shift+F10 then opens an image's actions; an empty note is
        then opened for typing its text (``begin_note_edit``). The panel calls
        this only for anchored rows (a media float's finding has no source glyph
        and is reported as having no location); the guards keep it a no-op for
        anything else or with no page view."""
        pv = self._pv
        if pv is None or not getattr(f, "anchored", False):
            return
        select = getattr(pv, "select_inline_media", None)
        if callable(select):
            select(f.page_idx, f.glyph_idxs[0])
        begin = getattr(pv, "begin_note_edit", None)
        if getattr(f, "kind", None) == "empty_note" and callable(begin):
            begin(f.page_idx, f.glyph_idxs[0])

    def _clear_canvas(self):
        """No-op: no canvas overlay is drawn for these findings, so dismissing
        the panel has nothing to clear."""
        return

    def _status(self, msg):
        if self._status_setter is not None:
            try:
                self._status_setter(msg)
            except Exception:
                pass
