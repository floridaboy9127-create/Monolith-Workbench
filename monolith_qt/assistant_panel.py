#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_qt.assistant_panel -- the fixed right-side research panel (the VIEW)
================================================================================

A plain, EMBEDDED ``QWidget`` -- not a floating tool window.  It is mounted to
the right of the document scroll area inside a horizontal ``QSplitter`` (the
``app.py`` wiring is Batch B Step 4), so unlike ``stat_panel``/``symbol_panel``
it uses no ``Qt.Tool`` flag, no fixed size, and no anchor positioning -- only a
sensible ``minimumWidth``.  The splitter gives it its initial width and lets the
divider be nudged, but it cannot be detached or floated (Batch B Decision 3).

WHAT IT CONTAINS
----------------
- a search box (Enter or the Search button starts a search);
- one source-toggle checkbox per *enabled* source (label from the controller's
  source-label map), all checked by default;
- a Clear button;
- a results list -- each row shows the title, authors, year, venue, citation
  count, and an open-access badge;
- a status line and a per-source error line.

NO citation insertion in Batch B (Decision 1): the citation library, the
``\\cite`` token, and ``.mono`` persistence are Batch C.  Rows are display-only.

THE CONTROLLER IS THE ONLY THING IT TALKS TO
--------------------------------------------
The panel never touches the proxy or the engine.  It calls ``controller.search``
/ ``controller.clear`` for its actions and exposes the small duck-typed surface
the controller drives:

    query_inputs() -> {"text": str, "sources": tuple|None}
    set_searching(flag: bool)
    display_results(response)        # SearchResponse
    display_errors(pairs)            # [(source, message), ...]
    display_status(text: str)
    focus_search_box()
    clear_results()

``sources`` is ``None`` when every enabled box is ticked (meaning "all enabled",
matching ``SearchQuery``'s own semantics) and the explicit ticked subset
otherwise.  The Search action refuses to run with zero sources ticked, so an
empty fan-out is never submitted from the panel.

THEME
-----
Dark "Studio" palette, matching the canvas and the other panels: tokens that are
part of ``monolith_core.models``' confirmed export surface are imported; the
sidebar / near-black / selection tokens are kept as local literals with the
exact same values, the way ``stat_panel`` and ``symbol_panel`` do.
================================================================================
"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit,
    QPushButton, QCheckBox, QScrollArea, QFrame,
)

from monolith_core.models import (
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_RIBBON_FG,
    STUDIO_RIBBON_HOVER, STUDIO_TYPE_WHITE, STUDIO_ACCENT,
)
from monolith_qt.ui_highlight import hover_bg

# Studio palette tokens, imported from the core single source of truth
# (monolith_core.models, now theme-driven) so this panel follows the active
# theme. The Charcoal values are identical so nothing changes on screen.
from monolith_core.models import (
    STUDIO_SIDEBAR_BG,
    STUDIO_SIDEBAR_ARROW,
    STUDIO_SIDEBAR_BUTTON_BG,
    STUDIO_SIDEBAR_BUTTON_HOT,
    STUDIO_SELECTION_BG,
    STUDIO_CANVAS_SHADOW,
)

# A sensible minimum so the splitter cannot collapse the panel into nothing;
# app.py sets the initial width when it mounts the panel (Step 4).
PANEL_MIN_W_PX = 300

# How many author names to show before eliding with "et al."
_MAX_AUTHORS_SHOWN = 3

_PLACEHOLDER_TEXT = "Enter a query above and press Search."


def _panel_qss():
    """Research-panel stylesheet from current colour globals. These are CHROME
    colours (theme ink/selection), not canvas colours, so a same-name rebind on a
    live switch keeps the panel chrome correct in any canvas mode. Rebuilt per
    call; identical string at construction."""
    return (
    f"QWidget#AssistantRoot {{ background: {STUDIO_BG_CHARCOAL_DEEP}; }}"
    f"QLabel {{ background: transparent; }}"
    f"QLabel#PanelTitle {{ color: {STUDIO_SIDEBAR_ARROW}; }}"
    f"QFrame#Divider {{ background: {STUDIO_RIBBON_HOVER}; border: 0; }}"
    f"QLabel#SectionHead {{ color: {STUDIO_RIBBON_FG}; }}"
    f"QLabel#SourceNote {{ color: {STUDIO_RIBBON_FG}; }}"
    f"QLineEdit#SearchBox {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
    f" color: {STUDIO_TYPE_WHITE}; border: 1px solid {STUDIO_RIBBON_HOVER};"
    f" padding: 4px 6px; }}"
    f"QLineEdit#SearchBox:focus {{ border: 1px solid {STUDIO_ACCENT}; }}"
    f"QCheckBox#SourceCheck {{ color: {STUDIO_RIBBON_FG}; }}"
    f"QPushButton#PrimaryBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
    f" color: {STUDIO_ACCENT}; border: 0; padding: 4px 12px; }}"
    # Hover is the shared elegant highlight (monolith_qt.ui_highlight): the
    # soft accent fade the ribbon uses, from the CURRENT accent so it honours
    # the active theme; the crisp-white text flip is kept on top of the glow.
    f"QPushButton#PrimaryBtn:hover {{ background: {hover_bg(STUDIO_ACCENT)};"
    f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
    f"QPushButton#PrimaryBtn:disabled {{ color: {STUDIO_RIBBON_HOVER}; }}"
    f"QPushButton#PlainBtn {{ background: {STUDIO_SIDEBAR_BUTTON_BG};"
    f" color: {STUDIO_ACCENT}; border: 0; padding: 4px 12px; }}"
    f"QPushButton#PlainBtn:hover {{ background: {hover_bg(STUDIO_ACCENT)};"
    f" color: {STUDIO_SIDEBAR_BUTTON_HOT}; }}"
    f"QScrollArea#ResultsScroll {{ background: {STUDIO_SIDEBAR_BG};"
    f" border: 1px solid {STUDIO_CANVAS_SHADOW}; }}"
    f"QWidget#ResultsInner {{ background: {STUDIO_SIDEBAR_BG}; }}"
    f"QFrame#ResultRow {{ background: {STUDIO_SIDEBAR_BG}; border: 0;"
    f" border-bottom: 1px solid {STUDIO_RIBBON_HOVER}; }}"
    f"QLabel#ResultTitle {{ color: {STUDIO_TYPE_WHITE}; }}"
    f"QLabel#ResultAuthors {{ color: {STUDIO_RIBBON_FG}; }}"
    f"QLabel#ResultMeta {{ color: {STUDIO_RIBBON_FG}; }}"
    f"QLabel#ResultPlaceholder {{ color: {STUDIO_RIBBON_FG}; }}"
    f"QLabel#OABadge {{ background: {STUDIO_SELECTION_BG};"
    f" color: {STUDIO_TYPE_WHITE}; padding: 1px 6px; border-radius: 3px; }}"
    f"QLabel#StatusLine {{ color: {STUDIO_RIBBON_FG}; }}"
    f"QLabel#ErrorLine {{ color: {STUDIO_RIBBON_FG}; }}"
)


# ===========================================================================
# Pure formatting helpers (no Qt) -- unit-tested headlessly against the model
# ===========================================================================

def format_authors(authors, max_shown=_MAX_AUTHORS_SHOWN):
    """A compact author line: up to ``max_shown`` display names, then 'et al.'.
    None/empty-safe; returns '' when there are no usable names."""
    if not authors:
        return ""
    names = []
    for a in authors:
        try:
            nm = a.display()
        except Exception:
            nm = getattr(a, "name", "") or ""
        nm = (nm or "").strip()
        if nm:
            names.append(nm)
    if not names:
        return ""
    if len(names) > max_shown:
        return ", ".join(names[:max_shown]) + " et al."
    return ", ".join(names)


def format_meta(paper):
    """The metadata line: year, venue, and citation count, each included only
    when present, joined with ' \u00b7 '."""
    parts = []
    year = getattr(paper, "year", None)
    if year:
        parts.append(str(year))
    venue = getattr(paper, "venue", None)
    if venue:
        parts.append(str(venue))
    cited = getattr(paper, "cited_by_count", None)
    if cited is not None:
        try:
            parts.append("Cited by " + format(int(cited), ","))
        except (TypeError, ValueError):
            pass
    return " \u00b7 ".join(parts)


def oa_badge_text(paper):
    """The open-access badge label, or '' when the work is not open access."""
    return "Open access" if getattr(paper, "is_oa", False) else ""


# ===========================================================================
# The panel
# ===========================================================================

class AssistantPanel(QWidget):
    """Fixed, embedded research panel.  Construct with the AssistantController;
    the window then calls ``controller.attach_panel(self)`` (Step 4) so results
    flow back here."""

    def apply_theme(self):
        """Live-theme hook (Phase 8). Rebind this module's colour globals from the
        refreshed models values and re-apply the panel stylesheet; its object-name
        selectors recolour every styled child (title, divider, search box, result
        rows, badges) in one pass. Matches a relaunch."""
        from monolith_qt import theme_runtime as _tr
        _tr.rebind_color_globals(globals())
        _tr.restyle(self, _panel_qss())
        self.update()

    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self._controller = controller
        self._source_checks = {}     # source id -> QCheckBox
        self._searching = False

        self.setObjectName("AssistantRoot")
        self.setStyleSheet(_panel_qss())
        self.setMinimumWidth(PANEL_MIN_W_PX)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        root.addWidget(self._build_header())
        root.addWidget(self._build_search_row())
        root.addWidget(self._build_sources())
        root.addWidget(self._build_actions_row())
        root.addWidget(self._build_results(), 1)
        root.addWidget(self._build_status())

        # Start with the empty-state placeholder.
        self._populate([])

    # -- construction --------------------------------------------------------

    def _build_header(self):
        box = QWidget()
        col = QVBoxLayout(box)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(4)

        title = QLabel("Research Assistant")
        title.setObjectName("PanelTitle")
        title.setFont(QFont("Helvetica", 11, QFont.Bold))
        col.addWidget(title)

        divider = QFrame()
        divider.setObjectName("Divider")
        divider.setFrameShape(QFrame.HLine)
        divider.setFixedHeight(1)
        col.addWidget(divider)
        return box

    def _build_search_row(self):
        row = QWidget()
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self._search_box = QLineEdit()
        self._search_box.setObjectName("SearchBox")
        self._search_box.setPlaceholderText("Search papers\u2026")
        self._search_box.setFont(QFont("Helvetica", 10))
        self._search_box.returnPressed.connect(self._on_search)
        lay.addWidget(self._search_box, 1)

        self._search_btn = QPushButton("Search")
        self._search_btn.setObjectName("PrimaryBtn")
        self._search_btn.setCursor(Qt.PointingHandCursor)
        self._search_btn.setFont(QFont("Helvetica", 9, QFont.Bold))
        self._search_btn.clicked.connect(self._on_search)
        lay.addWidget(self._search_btn)
        return row

    def _build_sources(self):
        box = QWidget()
        col = QVBoxLayout(box)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(3)

        head = QLabel("Sources")
        head.setObjectName("SectionHead")
        head.setFont(QFont("Helvetica", 9, QFont.Bold))
        col.addWidget(head)

        try:
            enabled = list(self._controller.enabled_sources())
        except Exception:
            enabled = []
        try:
            labels = dict(self._controller.source_labels())
        except Exception:
            labels = {}

        self._source_checks = {}
        if not enabled:
            note = QLabel("No sources enabled")
            note.setObjectName("SourceNote")
            note.setWordWrap(True)
            note.setFont(QFont("Helvetica", 9))
            col.addWidget(note)
            return box

        grid_holder = QWidget()
        grid = QGridLayout(grid_holder)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(2)
        grid.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        for i, sid in enumerate(enabled):
            cb = QCheckBox(labels.get(sid, sid))
            cb.setObjectName("SourceCheck")
            cb.setFont(QFont("Helvetica", 9))
            cb.setChecked(True)
            cb.setCursor(Qt.PointingHandCursor)
            r, c = divmod(i, 2)
            grid.addWidget(cb, r, c)
            self._source_checks[sid] = cb
        col.addWidget(grid_holder)
        return box

    def _build_actions_row(self):
        row = QWidget()
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addStretch(1)

        self._clear_btn = QPushButton("Clear")
        self._clear_btn.setObjectName("PlainBtn")
        self._clear_btn.setCursor(Qt.PointingHandCursor)
        self._clear_btn.setFont(QFont("Helvetica", 9, QFont.Bold))
        self._clear_btn.clicked.connect(self._on_clear)
        lay.addWidget(self._clear_btn)
        return row

    def _build_results(self):
        scroll = QScrollArea()
        scroll.setObjectName("ResultsScroll")
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        inner = QWidget()
        inner.setObjectName("ResultsInner")
        self._results_col = QVBoxLayout(inner)
        self._results_col.setContentsMargins(0, 0, 0, 0)
        self._results_col.setSpacing(0)

        scroll.setWidget(inner)
        return scroll

    def _build_status(self):
        box = QWidget()
        col = QVBoxLayout(box)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)

        self._status_lbl = QLabel("")
        self._status_lbl.setObjectName("StatusLine")
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setFont(QFont("Helvetica", 9))
        col.addWidget(self._status_lbl)

        self._errors_lbl = QLabel("")
        self._errors_lbl.setObjectName("ErrorLine")
        self._errors_lbl.setWordWrap(True)
        err_font = QFont("Helvetica", 9)
        err_font.setItalic(True)
        self._errors_lbl.setFont(err_font)
        self._errors_lbl.setVisible(False)
        col.addWidget(self._errors_lbl)
        return box

    def _build_row(self, paper):
        row = QFrame()
        row.setObjectName("ResultRow")
        col = QVBoxLayout(row)
        col.setContentsMargins(8, 6, 8, 6)
        col.setSpacing(2)

        title = QLabel(getattr(paper, "title", None) or "(untitled)")
        title.setObjectName("ResultTitle")
        title.setWordWrap(True)
        title.setFont(QFont("Helvetica", 10, QFont.Bold))
        col.addWidget(title)

        authors = format_authors(getattr(paper, "authors", None))
        if authors:
            a_lbl = QLabel(authors)
            a_lbl.setObjectName("ResultAuthors")
            a_lbl.setWordWrap(True)
            a_lbl.setFont(QFont("Helvetica", 9))
            col.addWidget(a_lbl)

        meta = format_meta(paper)
        if meta:
            m_lbl = QLabel(meta)
            m_lbl.setObjectName("ResultMeta")
            m_lbl.setWordWrap(True)
            m_lbl.setFont(QFont("Helvetica", 9))
            col.addWidget(m_lbl)

        badge_text = oa_badge_text(paper)
        if badge_text:
            badge_row = QHBoxLayout()
            badge_row.setContentsMargins(0, 1, 0, 0)
            badge_row.setSpacing(0)
            badge = QLabel(badge_text)
            badge.setObjectName("OABadge")
            badge.setFont(QFont("Helvetica", 8, QFont.Bold))
            badge_row.addWidget(badge)
            badge_row.addStretch(1)
            col.addLayout(badge_row)

        # Per-result action: insert a citation chip for THIS paper at the
        # caret.  Routes through the controller (-> INSERT_CITATION command).
        # The paper is bound now (default arg) so each row inserts its own.
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 4, 0, 0)
        actions.setSpacing(6)
        actions.addStretch(1)
        insert_btn = QPushButton("Insert")
        insert_btn.setObjectName("PlainBtn")
        insert_btn.setCursor(Qt.PointingHandCursor)
        insert_btn.setFont(QFont("Helvetica", 9, QFont.Bold))
        insert_btn.clicked.connect(
            lambda checked=False, p=paper: self._on_insert(p))
        actions.addWidget(insert_btn)
        col.addLayout(actions)

        return row

    # -- the controller-facing surface (the duck-typed view contract) --------

    def query_inputs(self):
        """The current query inputs the controller reads to build a
        SearchQuery."""
        return {"text": self._search_box.text(),
                "sources": self._selected_sources()}

    def set_searching(self, flag):
        """Reflect search-in-progress: disable the Search button and relabel it
        while a search is outstanding."""
        self._searching = bool(flag)
        try:
            self._search_btn.setEnabled(not self._searching)
            self._search_btn.setText("Searching\u2026" if self._searching
                                     else "Search")
        except Exception:
            pass

    def display_results(self, response):
        """Render the papers from a SearchResponse."""
        try:
            papers = list(getattr(response, "papers", []) or [])
        except Exception:
            papers = []
        self._populate(papers)

    def display_errors(self, pairs):
        """Show per-source failures (or hide the line when there are none)."""
        pairs = list(pairs or [])
        if not pairs:
            self._errors_lbl.setText("")
            self._errors_lbl.setVisible(False)
            return
        try:
            labels = dict(self._controller.source_labels())
        except Exception:
            labels = {}
        lines = []
        for src, msg in pairs:
            lines.append("%s: %s" % (labels.get(src, src), msg))
        self._errors_lbl.setText("\n".join(lines))
        self._errors_lbl.setVisible(True)

    def display_status(self, text):
        """Set the status line."""
        self._status_lbl.setText(text or "")

    def focus_search_box(self):
        """Put the keyboard cursor in the search box and select its text."""
        try:
            self._search_box.setFocus()
            self._search_box.selectAll()
        except Exception:
            pass

    def clear_results(self):
        """Empty the results list (back to the placeholder)."""
        self._populate([])

    # -- actions -------------------------------------------------------------

    def _on_search(self):
        # Refuse to fan out with nothing selected -- clearer than a silent
        # "all sources" surprise when the user unticked everything.
        if self._source_checks and not any(
                cb.isChecked() for cb in self._source_checks.values()):
            self.display_status("Select at least one source")
            return
        try:
            self._controller.search()
        except Exception:
            # The controller swallows its own errors; this is belt-and-
            # suspenders so a controller fault never reaches the UI.
            self.display_status("Search could not start")

    def _on_clear(self):
        try:
            self._controller.clear()
        except Exception:
            self.clear_results()

    def _on_insert(self, paper):
        # Belt-and-suspenders like _on_search / _on_clear: the controller
        # swallows its own errors, but a fault here must never reach the UI.
        try:
            self._controller.insert_citation(paper)
        except Exception:
            self.display_status("Could not insert citation")

    # -- internals -----------------------------------------------------------

    def _selected_sources(self):
        """``None`` when every enabled box is ticked (== all enabled); the
        explicit ticked subset (possibly empty) otherwise."""
        if not self._source_checks:
            return None
        checked = tuple(sid for sid, cb in self._source_checks.items()
                        if cb.isChecked())
        if len(checked) == len(self._source_checks):
            return None
        return checked

    def _populate(self, papers):
        """Replace the results list with rows for ``papers`` (or the empty-state
        placeholder when there are none)."""
        self._clear_layout(self._results_col)
        if not papers:
            placeholder = QLabel(_PLACEHOLDER_TEXT)
            placeholder.setObjectName("ResultPlaceholder")
            placeholder.setWordWrap(True)
            placeholder.setFont(QFont("Helvetica", 9))
            self._results_col.addWidget(placeholder)
            self._results_col.addStretch(1)
            return
        for paper in papers:
            self._results_col.addWidget(self._build_row(paper))
        self._results_col.addStretch(1)

    @staticmethod
    def _clear_layout(layout):
        """Remove and dispose of every item currently in ``layout``."""
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()


__all__ = (
    "AssistantPanel", "format_authors", "format_meta", "oa_badge_text",
    "PANEL_MIN_W_PX",
)
