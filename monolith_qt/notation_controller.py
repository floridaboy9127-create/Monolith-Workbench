"""
Notation controller (monolith_qt) -- drives the notation-consistency check.

Unlike the compiler-diagnostics flow, this needs no compile: the lint is a pure
scan of the document's plain-glyph characters, so a check is instant and works
with no pdflatex installed.  On Check Notation (F8 / palette / command) it
extracts each page's plain-glyph characters, asks the Qt-free
``monolith_core.notation.scan`` to find mixed Greek variant forms, lists the
findings in a findings panel, and underlines the offending glyphs on the canvas.
Choosing a row reveals and flashes the glyph.

It owns none of the scan logic (that is in core) and reaches the canvas only
through the page view's public overlay hooks, on a channel separate from the
compiler-diagnostics overlay so the two checks never clear each other's marks.
The lint reads the document but never mutates it and emits nothing into the
export, so the PDF is untouched.
"""

from PySide6.QtCore import QObject

from monolith_core import notation as notation_core
from monolith_core.models import Glyph, MathContainer, TableContainer, TextBoxContainer
from monolith_qt.diagnostics_panel import DiagnosticsPanel


def _extract_math_chars(structure):
    """Collect every Unicode character inside a math structure, at any nesting
    depth, by walking its ``to_dict()`` serialization and gathering every value
    under a ``"char"`` key.  Uniform across all structure kinds (fraction, root,
    vector, matrix, ...), so no per-subclass knowledge is needed.  The math
    sentinel of any nested container is non-Greek and is harmlessly ignored
    downstream by the scanner."""
    chars = []
    try:
        root = structure.to_dict()
    except Exception:
        return chars
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "char" and isinstance(v, str) and len(v) == 1:
                    chars.append(v)
                else:
                    stack.append(v)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return chars


def _extract_table_chars(structure):
    """Collect every Unicode character inside a table's cells (P2-N-14,
    2026-09-12 audit fix): a text cell's own characters directly; a
    math/figure cell's characters via the SAME ``_extract_math_chars`` walk
    a top-level math atom uses, since a cell's nested structure exposes the
    identical ``to_dict()`` contract -- no separate traversal rule needed
    for it."""
    chars = []
    try:
        rows = int(structure.rows)
        cols = int(structure.cols)
    except Exception:
        return chars
    for r in range(rows):
        for c in range(cols):
            try:
                cell = structure.cell(r, c)
            except Exception:
                continue
            if getattr(cell, "kind", None) == "text":
                text = getattr(cell, "text", None)
                if isinstance(text, str):
                    chars.extend(text)
            else:
                cell_structure = getattr(cell, "structure", None)
                if cell_structure is not None and hasattr(cell_structure, "to_dict"):
                    chars.extend(_extract_math_chars(cell_structure))
    return chars


def _extract_text_box_chars(structure):
    """Collect every Unicode character in a text box's label and body
    (P2-N-14, 2026-09-12 audit fix) -- both plain strings, so each
    character is taken directly, the same way a genuine plain Glyph's own
    single character already is."""
    chars = []
    label = getattr(structure, "label", None)
    if isinstance(label, str):
        chars.extend(label)
    body = getattr(structure, "body", None)
    if isinstance(body, str):
        chars.extend(body)
    return chars


def _atom_notation_chars(g):
    """The ``(chars, is_math)`` contribution of one atom -- an in-stream
    glyph or a floating object's content -- to the notation scan, or
    ``None`` if it contributes nothing.

    P2-N-14 (2026-09-12 audit fix): factored out of ``_collect_glyphs`` so
    the SAME per-container extraction rule applies identically whether the
    atom sits in ``page.glyphs`` or inside ``page.floats`` -- the two
    places a container glyph can legally appear -- rather than writing (or
    drifting between) two separate copies of this dispatch.

    - A genuine plain Glyph (``type(g) is Glyph``) contributes its own
      character, ``is_math=False``.
    - A MathContainer contributes every character in its structure, at any
      nesting depth, ``is_math=True`` (anchored to the whole atom).
    - A TableContainer contributes every character in every cell (text
      cells directly, math/figure cells via the same structure walk),
      ``is_math=True`` -- the canvas underline targets the whole atom,
      exactly like a math container.
    - A TextBoxContainer contributes every character in its label and
      body, ``is_math=False`` -- its own text is ordinary prose, not
      itself a math expression.
    - Anything else (citation, figure, unknown atom) contributes nothing.
    """
    if isinstance(g, MathContainer):
        struct = getattr(g, "structure", None)
        if struct is not None and hasattr(struct, "to_dict"):
            chars = _extract_math_chars(struct)
            if chars:
                return (tuple(chars), True)
        return None
    if isinstance(g, TableContainer):
        struct = getattr(g, "structure", None)
        if struct is not None:
            chars = _extract_table_chars(struct)
            if chars:
                return (tuple(chars), True)
        return None
    if isinstance(g, TextBoxContainer):
        struct = getattr(g, "structure", None)
        if struct is not None:
            chars = _extract_text_box_chars(struct)
            if chars:
                return (tuple(chars), False)
        return None
    if type(g) is Glyph:
        ch = getattr(g, "char", None)
        if isinstance(ch, str) and len(ch) == 1:
            return ((ch,), False)
        return None
    return None


class NotationController(QObject):
    """Runs the notation-consistency lint and routes findings to the panel and
    the canvas."""

    def __init__(self, document, page_view, scroll_area,
                 status_setter=None, parent=None):
        super().__init__(parent)
        self._document = document
        self._pv = page_view
        self._status_setter = status_setter

        self.panel = DiagnosticsPanel(
            scroll_area, page_view=page_view,
            status_setter=status_setter, parent=parent, title="Notation")
        self.panel.set_jump_callback(self._jump_to)
        self.panel.set_close_callback(self._clear_canvas)

    # -- entry point -----------------------------------------------------

    def run_check(self):
        """Scan the document and show the findings.  Wired onto the command
        context as ``notation_runner`` so CHECK_NOTATION (and F8 / the palette)
        reach it through the one registry path."""
        pages_glyphs = self._collect_glyphs()
        findings = notation_core.scan(pages_glyphs)
        self.panel.set_results(findings)
        self._push_canvas_spans(findings)
        _, w, _ = notation_core.counts(findings)
        if not findings:
            self._status("Check Notation: consistent \u2014 no issues found")
        else:
            self._status("Check Notation: %d possible inconsistenc%s"
                         % (w, "y" if w == 1 else "ies"))

    # -- document extraction ---------------------------------------------

    def _collect_glyphs(self):
        """Build the per-page ``[(glyph_idx, chars, is_math), ...]`` the core
        scanner consumes.

        A plain text glyph (``type is Glyph``) contributes its single
        character.  A math atom (``MathContainer``) contributes EVERY
        character inside its structure, so Greek buried in a fraction or root
        is covered, anchored to the whole atom.  A table (``TableContainer``)
        contributes every cell's characters, and a text box
        (``TextBoxContainer``) its label and body, each anchored to that
        container's own top-level glyph index -- P2-N-14 (2026-09-12 audit
        fix): both used to contribute nothing at all, so a variant hidden in
        a table cell or a text box was invisible to the whole check.
        Citations and figures still contribute nothing (no free-form
        Greek-bearing text).  Floating objects (``page.floats`` -- a list
        PARALLEL to ``page.glyphs``, not reachable via the loop over it) are
        walked the same way as a second pass, but have no position in the
        glyph stream to anchor to, so their entries carry ``glyph_idx=None``:
        the core scanner still tallies and can still flag their characters,
        but the resulting finding is unanchored (see ``notation.scan``'s own
        docstring) rather than pointing at a misleading glyph index.  The
        MathContainer / TableContainer / TextBoxContainer checks come before
        the exact ``type is Glyph`` test because each is a Glyph subclass;
        that exact-type test then admits only genuine plain text."""
        pages_glyphs = []
        doc = self._document
        pages = getattr(doc, "pages", None) or []
        for page in pages:
            glyphs = getattr(page, "glyphs", None) or []
            row = []
            for idx, g in enumerate(glyphs):
                result = _atom_notation_chars(g)
                if result is not None:
                    chars, is_math = result
                    row.append((idx, chars, is_math))
            floats = getattr(page, "floats", None) or []
            for flt in floats:
                content = getattr(flt, "content", None)
                if content is None:
                    continue
                result = _atom_notation_chars(content)
                if result is not None:
                    chars, is_math = result
                    row.append((None, chars, is_math))
            pages_glyphs.append(row)
        return pages_glyphs

    # -- canvas plumbing -------------------------------------------------

    def _push_canvas_spans(self, findings):
        """Group findings by page into ``page_idx -> [(glyph_idxs, severity)]``
        and hand them to the page view's notation channel for underlining."""
        pv = self._pv
        if pv is None:
            return
        setter = getattr(pv, "set_notation_spans", None)
        if not callable(setter):
            return
        mapping = {}
        for f in findings:
            if not f.anchored:
                continue
            mapping.setdefault(f.page_idx, []).append(
                (tuple(f.glyph_idxs), f.severity))
        try:
            setter(mapping)
        except Exception:
            pass

    def _jump_to(self, f):
        """Reveal and flash the glyph a chosen row points at."""
        pv = self._pv
        if pv is None or not f.anchored:
            return
        reveal = getattr(pv, "reveal_to", None)
        if callable(reveal):
            try:
                reveal(f.page_idx, f.glyph_idxs[0])
            except Exception:
                pass
        flash = getattr(pv, "flash_notation", None)
        if callable(flash):
            try:
                flash(f.page_idx, tuple(f.glyph_idxs))
            except Exception:
                pass

    def _clear_canvas(self):
        """Drop the notation underlines (called when the panel is dismissed)."""
        pv = self._pv
        if pv is None:
            return
        clear = getattr(pv, "clear_notation_spans", None)
        if callable(clear):
            try:
                clear()
            except Exception:
                pass

    # -- misc ------------------------------------------------------------

    def _status(self, msg):
        if self._status_setter is not None:
            try:
                self._status_setter(msg)
            except Exception:
                pass
