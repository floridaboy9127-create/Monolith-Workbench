"""
monolith_qt.format_bar — the FORMAT controls (Phase 5).

A top bar of controls that change how new text looks, each routed
through the existing Phase 3 commands. Mirrors the original FORMAT-tab
controls; the full tabbed ribbon (HOME/INSERT/STRUCTURE/Edit Page) is
Phase 11, and page size / border / zoom / Full-Page live in the Edit
Page tab (Phase 9), so they are not here.

Controls: Bold, the 10-step size scale (A- / A+ and a direct picker),
pen color, a system font-family dropdown, a LaTeX-fonts picker with
installed/locked rows plus install/check, spacing presets + reset, and
the line-align toggle. After any control acts, keyboard focus returns to
the page so typing continues immediately.
"""

from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QHBoxLayout, QVBoxLayout, QGridLayout, QLabel, QPushButton,
    QDialog,
)

from monolith_core.models import (
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, STUDIO_FAINT,
    STUDIO_ACCENT,
)
from monolith_qt.ui_highlight import (
    hover_bg, select_bg, checked_bg, scrollbar_qss,
)
from monolith_qt.dialog_keys import exec_nonmodal_dismissable
from monolith_qt.chrome_kit import wear_themed_titlebar


# LaTeX font families with install hints (from the original).
LATEX_FONTS = (
    # (display_name, family_name, install_hint) -- verbatim from the
    # constitution ui_ribbon.LATEX_FONTS.
    ("Latin Modern Roman", "Latin Modern Roman",
     "Default LaTeX font.  Install via MiKTeX, TeX Live, or the GUST e-foundry site."),
    ("Latin Modern Sans", "Latin Modern Sans",
     "Sans companion to Latin Modern Roman."),
    ("Latin Modern Mono", "Latin Modern Mono",
     "Monospace companion to Latin Modern Roman."),
    ("Computer Modern", "CMU Serif",
     "Knuth's original LaTeX font, distinct from Latin Modern.  Exporting a "
     "document that uses it compiles under xelatex instead of pdflatex, so "
     "the CMU Serif font must be installed as a system font (not a LaTeX "
     "package) for the export to find it."),
    ("TeX Gyre Termes", "TeX Gyre Termes",
     "LaTeX's Times clone.  Ships with TeX distributions."),
    ("TeX Gyre Pagella", "TeX Gyre Pagella",
     "LaTeX's Palatino clone."),
    ("TeX Gyre Bonum", "TeX Gyre Bonum",
     "LaTeX's Bookman clone."),
    ("TeX Gyre Schola", "TeX Gyre Schola",
     "LaTeX's Century Schoolbook clone."),
    ("TeX Gyre Heros", "TeX Gyre Heros",
     "LaTeX's Helvetica clone (sans-serif)."),
    ("TeX Gyre Cursor", "TeX Gyre Cursor",
     "LaTeX's Courier clone (monospace)."),
    ("STIX Two Text", "STIX Two Text",
     "Wide math coverage.  Common in academic papers.  Genuinely distinct "
     "from Latin Modern: exporting a document that uses it compiles under "
     "xelatex instead of pdflatex, so it must be installed as a system "
     "font (not a LaTeX package) for the export to find it."),
    ("STIX", "STIX",
     "Earlier STIX release; superseded by STIX Two, whose standalone "
     "package is now obsolete, so this renders via the STIX Two Text font "
     "file and the same xelatex export path (see STIX Two Text) rather "
     "than a separate STIX-One font."),
)

# Spacing presets (label, value) for each field (from the original).
LINE_HEIGHT_OPTIONS = (
    ("Single (1.0x)", 1.0), ("1.15x (Word)", 1.15), ("1.5x", 1.5),
    ("Manuscript (1.667x)", 1.6666666666666667), ("Double (2.0x)", 2.0),
)
PARAGRAPH_GAP_OPTIONS = (
    ("None (0 pt)", 0.0), ("Tight (6 pt)", 6.0), ("Standard (12 pt)", 12.0),
    ("Loose (18 pt)", 18.0), ("Wide (30 pt)", 30.0),
)
SIDE_MARGIN_OPTIONS = (
    ("Narrow (0.5 in)", 36.0), ("Normal (1.0 in)", 72.0),
    ("Wide (1.5 in)", 108.0), ("Extra Wide (2.0 in)", 144.0),
    ("Manuscript (2.5 in)", 180.0),
)
VERT_MARGIN_OPTIONS = (
    ("Narrow (0.5 in)", 36.0), ("Normal (1.0 in)", 72.0),
    ("Wide (1.5 in)", 108.0), ("Extra Wide (2.0 in)", 144.0),
)


def nearest_option_label(options, current):
    """Return the label of the option whose value is closest to `current`.

    Lives HERE, beside the four option tables it reads, because more than one
    surface now opens a combo on "the preset nearest what the document actually
    holds": the Edit Page tab's Page Setup popup and the WP-10.3 Style Guide
    picker.  Any document value is legal -- the spacing fields are floats, not
    an enum -- so a surface that could only show exact matches would silently
    read a 1.4x line height as the first entry in the list.  One implementation
    beside one set of tables means those surfaces cannot disagree about which
    preset a given value is nearest.

    Public (no leading underscore) precisely because it crosses module
    boundaries; the private helpers in this module are the ones that do not.
    """
    best_label = options[0][0]
    best_diff = None
    try:
        cur = float(current)
    except (TypeError, ValueError):
        return best_label
    for label, value in options:
        try:
            diff = abs(float(value) - cur)
        except (TypeError, ValueError):
            continue
        if best_diff is None or diff < best_diff:
            best_diff = diff
            best_label = label
    return best_label


def _bar_qss():
    """The format-bar / LaTeX-dialog stylesheet, built from the CURRENT module
    colour globals so a live theme switch (which rebinds them) yields fresh QSS
    on the next call.

    Every highlight here is the shared studio accent fade (monolith_qt.ui_highlight):
    button hover / checked, and -- the reason this drives the font dropdown and
    the page-setup dropdowns too -- the QComboBox POPUP rows.  So the format bar,
    its font picker, and every popup that adopts this sheet (colour, page setup,
    page border, line break, LaTeX fonts) highlight identically to the ribbon and
    the diagram editor.  A slim scrollbar is appended so a long popup (the font
    list) scrolls with the same light bar as the ribbon menus."""
    hov = hover_bg(STUDIO_ACCENT)
    sel = select_bg(STUDIO_ACCENT)
    chk = checked_bg(STUDIO_ACCENT)
    return (
    f"QWidget {{ background: {STUDIO_RIBBON_BG}; color: {STUDIO_RIBBON_FG}; }}"
    f"QPushButton {{ background: {STUDIO_RIBBON_BG}; color: {STUDIO_ACCENT};"
    f" border: 1px solid {STUDIO_FAINT}; border-radius: 3px; padding: 3px 8px; }}"
    f"QPushButton:hover {{ background: {hov}; }}"
    f"QPushButton:checked {{ background: {chk};"
    f" border: 1px solid {STUDIO_RIBBON_FG}; }}"
    f"QComboBox {{ background: {STUDIO_RIBBON_BG}; color: {STUDIO_RIBBON_FG};"
    f" border: 1px solid {STUDIO_FAINT}; border-radius: 3px; padding: 2px 6px; }}"
    f"QComboBox QAbstractItemView {{ background: {STUDIO_RIBBON_BG};"
    f" color: {STUDIO_RIBBON_FG}; outline: 0; }}"
    f"QComboBox QAbstractItemView::item:selected {{ background: {sel};"
    f" color: {STUDIO_RIBBON_FG}; }}"
    f"QComboBox QAbstractItemView::item:hover {{ background: {hov};"
    f" color: {STUDIO_RIBBON_FG}; }}"
    f"QMenu::item:selected {{ background: {sel}; }}"
    f"QLabel {{ color: {STUDIO_RIBBON_FG}; }}"
    + scrollbar_qss(STUDIO_ACCENT)
)

def _installed_family(name):
    try:
        return name in set(QFontDatabase.families())
    except Exception:
        return False


def open_latex_fonts_dialog(registry, parent=None, focus_cb=None):
    """Open the LaTeX-fonts picker: each family is listed with a single status
    -- "Installed" (the family is present and the row is selectable) or "Locked"
    (absent, the row is disabled) -- and nothing else; Check / Install rebuild
    the rows in place. Opened from the ribbon's LaTeX Font button; kept as a
    single shared implementation."""
    dlg = QDialog(parent)
    dlg.setWindowTitle("LaTeX Fonts")
    dlg.setStyleSheet(_bar_qss())
    v = QVBoxLayout(dlg)
    wear_themed_titlebar(dlg, v)
    grid = QGridLayout()
    v.addLayout(grid)

    def rebuild():
        while grid.count():
            item = grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        for r, (display, family, _hint) in enumerate(LATEX_FONTS):
            installed = _installed_family(family)
            btn = QPushButton(display)
            btn.setEnabled(installed)
            if installed:
                btn.clicked.connect(
                    lambda _c=False, f=family: (
                        registry.dispatch("SET_PEN_FAMILY", family=f)
                        if registry is not None else None,
                        dlg.accept()))
            grid.addWidget(btn, r, 0)
            status = QLabel("Installed" if installed else "Locked")
            grid.addWidget(status, r, 1)

    rebuild()

    row = QHBoxLayout()
    b_check = QPushButton("Check fonts")
    b_check.clicked.connect(lambda: (
        registry.dispatch("CHECK_LATEX_FONTS")
        if registry is not None else None,
        rebuild()))
    b_install = QPushButton("Install fonts")
    b_install.clicked.connect(lambda: (
        registry.dispatch("INSTALL_LATEX_FONTS")
        if registry is not None else None,
        rebuild()))
    b_close = QPushButton("Close")
    b_close.clicked.connect(dlg.reject)
    row.addWidget(b_check)
    row.addWidget(b_install)
    row.addStretch(1)
    row.addWidget(b_close)
    v.addLayout(row)
    exec_nonmodal_dismissable(dlg)
    if focus_cb is not None:
        focus_cb()
