#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monolith_qt.latex_block_dialog -- the Package / LaTeX Block editor (WP-PB-7).

A studio-themed modal dialog for authoring a raw-LaTeX Package Block: a source
editor, a package-list field (name + options), and a LIVE PREVIEW pane that
compiles-on-edit (debounced) through the SAME block-render cache the canvas uses
and shows the real rendered result or the real compiler diagnostics.  On accept
it returns a ``LatexBlock`` whose intrinsic size has been read back from the
compiled PDF (build sheet 7), so the inserted float defaults to true size.

Mirrors the established themed-dialog pattern (``equation_ref_picker`` /
``figure_editor``): a ``QDialog`` subclass styled with the ``STUDIO_*`` tokens,
``set_confirm_default`` for Enter/Esc, and an ``open_latex_block_dialog``
module function that runs it modally and returns the edited block (or ``None``).

Decoupling: the dialog is handed the cache (never builds one), knows the
document model only through ``LatexBlock`` / ``PackageSpec``, and drives its
preview by polling ``request`` / ``intrinsic_size_pt`` -- so it depends on the
cache's small public contract, nothing more.

The package field carries an optional convenience picker (build sheet 9): an
"Add package" dropdown, grouped from the Qt-free ``latex_package_catalog``, that
appends a common package to the free-text field by name.  The free-text field
stays the authoritative declaration -- the menu is a shortcut, never a gate.
"""

from PySide6.QtCore import Qt, QTimer, QSize
from PySide6.QtGui import QPixmap, QAction, QGuiApplication
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QMenu,
)

from monolith_core.models import (
    LatexBlock, PackageSpec,
    STUDIO_BG_CHARCOAL_DEEP, STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE,
    STUDIO_SIDEBAR_BUTTON_BG, STUDIO_ACCENT,
    STUDIO_RIBBON_BG, STUDIO_RIBBON_FG,
)
# The curated package picker's vocabulary lives in core as the single source of
# truth (build sheet 9), Qt-free so a headless gate can assert its policy; the
# free-text field stays authoritative -- this is a convenience layered over it.
from monolith_core.latex_package_catalog import (
    PACKAGE_CATALOG, with_package_added,
)
from monolith_qt.dialog_keys import set_confirm_default, exec_nonmodal_dismissable
from monolith_qt.chrome_kit import ThemedTitleBar, FramelessResizer
from monolith_qt.ui_highlight import select_bg


# Preview pane size, in logical px, and the compile-on-edit debounce / re-poll
# cadences.  The debounce is the block's edit-quiesce (build sheet 5.4): one
# compile per settled edit, not per keystroke.  The re-poll drains a pending
# compile's result into the preview without depending on the cache's repaint
# callback (which targets the canvas, not this dialog).
_PREVIEW_W = 620
_PREVIEW_H = 210
_DEBOUNCE_MS = 350
_REPOLL_MS = 150


def _parse_packages(text):
    """Parse the package field into a tuple of ``PackageSpec``.  One package per
    line: ``name`` for a bare package, or ``name: opt1, opt2`` for options.
    Blank lines are ignored; a line with no name is dropped."""
    specs = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if ":" in line:
            name, _, opt_str = line.partition(":")
            name = name.strip()
            opts = [o.strip() for o in opt_str.split(",") if o.strip()]
        else:
            name = line
            opts = []
        if name:
            specs.append(PackageSpec(name, opts))
    return tuple(specs)


def _format_packages(packages):
    """Render a tuple of ``PackageSpec`` back into the package field's text, for
    editing an existing block (the inverse of ``_parse_packages``)."""
    lines = []
    for spec in (packages or ()):
        name = getattr(spec, "name", "") or ""
        opts = getattr(spec, "options", ()) or ()
        if opts:
            lines.append("%s: %s" % (name, ", ".join(opts)))
        else:
            lines.append(name)
    return "\n".join(lines)


def _fit_box(w_pt, h_pt, max_w, max_h):
    """A QSize with the block's aspect (``w_pt`` : ``h_pt``) fit inside the
    ``max_w`` x ``max_h`` preview area, so the preview is never distorted."""
    if w_pt <= 0.0 or h_pt <= 0.0:
        return QSize(int(max_w), int(max_h))
    k = min(float(max_w) / w_pt, float(max_h) / h_pt)
    return QSize(max(1, int(round(w_pt * k))), max(1, int(round(h_pt * k))))


class LatexBlockDialog(QDialog):
    """Modal editor for a Package / LaTeX Block.

    Construct with the main window as ``parent`` and the shared
    ``BlockRenderCache`` as ``cache`` (may be ``None`` -- the preview then reads
    'unavailable' but the source/package fields still work).  Pass ``block`` to
    edit an existing block; omit it to author a new one.  Prefer the
    ``open_latex_block_dialog`` module function."""

    def __init__(self, parent=None, cache=None, block=None):
        super().__init__(parent)
        self._cache = cache
        self._result_block = None
        # PBV-M-01 (2026-09-12 audit fix): the block being edited, retained
        # for _on_ok to fall back on when confirming leaves its fingerprint
        # (source + packages) unchanged and no newer cache result exists --
        # previously this constructor argument was used once, below, to seed
        # the text fields, then discarded, so _on_ok had no way to recover
        # an already-measured intrinsic size and always started from 0.0.
        self._original_block = block
        # Set once the dialog is finished, by either reject() or _on_ok()
        # (finding P3-M9, 2026-09-02 audit): a no-op guard checked at the
        # top of _refresh_preview so an invocation already in flight when
        # the dialog closes does no further work and, critically, does not
        # reschedule itself again.
        self._closed = False

        self.setWindowTitle("Package / LaTeX Block")
        # Frameless with our themed title bar (accent close) plus the shared
        # FramelessResizer so this editor keeps native edge/corner resizing,
        # matching the Find & Replace and Theme windows.
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setModal(True)
        # The compile/preview pane needs width; the height is capped to the
        # visible screen so the bottom compile pane is never pushed off on tall
        # windows.
        self.setMinimumWidth(700)
        self.resize(720, 700)
        self._cap_height_to_screen()
        self.setStyleSheet(self._qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        self._title_bar = ThemedTitleBar(self, self.windowTitle())
        self._title_bar.closeRequested.connect(self.reject)
        root.insertWidget(0, self._title_bar)
        self._resizer = FramelessResizer(self)

        # ---- top: LaTeX source + package field ----
        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)

        body.addWidget(self._heading("LaTeX source"))
        self._source = QPlainTextEdit()
        self._source.setObjectName("BlockSource")
        self._source.setPlaceholderText(
            "\\begin{tikzpicture} ... \\end{tikzpicture}")
        self._source.setMinimumHeight(150)
        body.addWidget(self._source, 1)

        pkg_header = QHBoxLayout()
        pkg_header.setContentsMargins(0, 0, 0, 0)
        pkg_header.addWidget(self._heading(
            "Packages  (one per line: name  or  name: opt1, opt2)"))
        pkg_header.addStretch(1)
        self._add_pkg_btn = QPushButton("Add package  \u25be")
        self._add_pkg_btn.setObjectName("BlockBtn")
        self._add_pkg_btn.setCursor(Qt.PointingHandCursor)
        self._add_pkg_btn.setAutoDefault(False)
        self._add_pkg_btn.setDefault(False)
        self._add_pkg_btn.clicked.connect(self._open_package_menu)
        pkg_header.addWidget(self._add_pkg_btn)
        body.addLayout(pkg_header)

        self._packages = QPlainTextEdit()
        self._packages.setObjectName("BlockPackages")
        self._packages.setPlaceholderText("tikz\namsmath")
        self._packages.setFixedHeight(72)
        body.addWidget(self._packages)

        root.addLayout(body)

        # ---- bottom: full-width compile / preview ----
        root.addWidget(self._heading("Compile / preview"))
        self._preview = QLabel()
        self._preview.setObjectName("BlockPreview")
        self._preview.setAlignment(Qt.AlignCenter)
        self._preview.setFixedSize(_PREVIEW_W, _PREVIEW_H)
        self._preview.setText("Type LaTeX above to preview.")

        prow = QHBoxLayout()
        prow.addStretch(1)
        prow.addWidget(self._preview)
        prow.addStretch(1)
        root.addLayout(prow)

        self._error = QLabel("")
        self._error.setObjectName("BlockError")
        self._error.setWordWrap(True)
        self._error.setVisible(False)
        root.addWidget(self._error)

        # ---- footer: Cancel / Insert (accept the whole block) ----
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setObjectName("BlockBtn")
        cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(cancel_btn)
        self._ok_btn = QPushButton("Insert")
        self._ok_btn.setObjectName("BlockBtn")
        self._ok_btn.clicked.connect(self._on_ok)
        buttons.addWidget(self._ok_btn)
        root.addLayout(buttons)
        set_confirm_default(self._ok_btn, cancel_btn)

        # Debounced compile-on-edit: SOURCE / PACKAGES edits refresh the preview.
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.timeout.connect(self._refresh_preview)
        # Owned, stoppable re-poll timer for a still-compiling result
        # (finding P3-M9, 2026-09-02 audit): replaces an anonymous
        # QTimer.singleShot that had no handle to cancel, which is exactly
        # what let a cancelled dialog keep re-polling indefinitely.
        self._repoll = QTimer(self)
        self._repoll.setSingleShot(True)
        self._repoll.timeout.connect(self._refresh_preview)
        self._source.textChanged.connect(self._schedule_preview)
        self._packages.textChanged.connect(self._schedule_preview)

        if block is not None:
            self._source.setPlainText(getattr(block, "source", "") or "")
            self._packages.setPlainText(
                _format_packages(getattr(block, "packages", ())))
            self._schedule_preview()


    # -- preview -------------------------------------------------------- #

    def _schedule_preview(self):
        self._debounce.start(_DEBOUNCE_MS)

    def _current_block(self):
        """The block being edited. A block imported with its document's
        context keeps it: its source only renders there; and an inline
        formula stays inline, set in its line."""
        original = getattr(self, "_original_block", None)
        return LatexBlock(self._source.toPlainText(),
                          _parse_packages(self._packages.toPlainText()),
                          context=getattr(original, "context", None),
                          inline=getattr(original, "inline", False) is True)

    def _refresh_preview(self):
        """Compile-on-edit: request the current block from the cache and show
        the rendered pixmap, an unavailable notice (no engine / no renderer),
        the diagnostics, or a compiling note.  On a pending result, re-poll
        shortly (so the finished raster appears without relying on the cache's
        canvas-targeted repaint); on the unavailable notice do NOT re-poll,
        because that state is permanent for the process lifetime and a re-poll
        would spin forever."""
        if self._closed:
            # The dialog has already been reject()-ed or accepted (finding
            # P3-M9, 2026-09-02 audit): this call is either a debounce/repoll
            # tick that was already queued when that happened, or -- absent
            # this guard -- would otherwise be free to reschedule itself yet
            # again below.  Either way there is nothing left to do.
            return
        block = self._current_block()
        if not block.source.strip():
            self._preview.setText("Type LaTeX above to preview.")
            self._preview.setPixmap(QPixmap())
            self._set_error("")
            return
        if self._cache is None:
            self._preview.setText("Preview unavailable.")
            return

        dpr = self._dpr()
        # Once the block has compiled, render at its true aspect; before then,
        # request at the preview area (which triggers the compile).
        isize = None
        try:
            isize = self._cache.intrinsic_size_pt(block)
        except Exception:
            isize = None
        if isize:
            box = _fit_box(isize[0], isize[1], _PREVIEW_W, _PREVIEW_H)
        else:
            box = QSize(_PREVIEW_W, _PREVIEW_H)

        try:
            # The exact raster only: a cache that would paint the canvas a
            # stand-in of another size meanwhile answers None here instead,
            # so the preview keeps polling until its own size is ready.
            result = self._cache.request(block, box, dpr, preview=False)
        except Exception:
            result = None

        if isinstance(result, QPixmap) and not result.isNull():
            self._preview.setText("")
            self._preview.setPixmap(result)
            self._set_error("")
        elif result is not None and hasattr(result, "unavailable_reason"):
            # This machine can NEVER render a block: the LaTeX engine or the PDF
            # renderer is absent (BlockRenderCache._unavailability).  Show the
            # cache's own honest message and STOP -- unlike a pending compile,
            # this state is permanent for the process lifetime, so re-polling
            # would spin the compiling notice forever.  Mirrors the canvas paint
            # dispatch (page_view._draw_latex_block_float, which duck-types the
            # same ``unavailable_reason`` before ``diagnostics``), so the preview
            # and the canvas answer this signal identically rather than one
            # showing the notice while the other spins.
            self._preview.setPixmap(QPixmap())
            self._preview.setText(
                getattr(result, "message", None) or "LaTeX engine unavailable")
            self._set_error("")
        elif result is not None and hasattr(result, "diagnostics"):
            self._preview.setPixmap(QPixmap())
            self._preview.setText("Compile failed.")
            self._show_diagnostics(result.diagnostics)
        else:
            # Compiling / not ready: show a quiet note and re-poll.
            self._preview.setText("Compiling\u2026")
            self._set_error("")
            self._repoll.start(_REPOLL_MS)

    def _show_diagnostics(self, diagnostics):
        msgs = []
        for d in (diagnostics or []):
            msg = getattr(d, "message", None)
            if msg is None and isinstance(d, str):
                msg = d
            if msg:
                msgs.append(str(msg))
        if msgs:
            self._set_error("  ".join(msgs[:4]))
        else:
            self._set_error("The block did not compile. Check the LaTeX and "
                            "that its packages are declared above.")

    def _set_error(self, text):
        if text:
            self._error.setText(text)
            self._error.setVisible(True)
        else:
            self._error.setText("")
            self._error.setVisible(False)

    def _dpr(self):
        try:
            d = float(self.devicePixelRatioF())
        except Exception:
            d = 1.0
        return d if d > 0.0 else 1.0

    # -- package picker ------------------------------------------------- #

    def _open_package_menu(self):
        """Pop the curated package menu (build sheet 9) at the Add-package
        button: one submenu per group, each with a leaf per package.  Choosing a
        leaf adds that package to the free-text field above (dedup by name),
        which is and remains the authoritative declaration -- the menu is a
        shortcut, not a gate.  Built fresh per open from the core catalog, so a
        theme switch or a catalog change is reflected on the next open with no
        further wiring.  Tooltips (e.g. physics' \\div note) are shown because
        each submenu has tool tips enabled."""
        menu = QMenu(self)
        menu.setStyleSheet(self._package_menu_qss())
        for group_label, entries in PACKAGE_CATALOG:
            sub = menu.addMenu(group_label)
            sub.setToolTipsVisible(True)
            for name, tooltip in entries:
                act = QAction(name, sub)
                if tooltip:
                    act.setToolTip(tooltip)
                act.triggered.connect(
                    lambda _checked=False, n=name: self._add_package(n))
                sub.addAction(act)
        menu.exec(self._add_pkg_btn.mapToGlobal(
            self._add_pkg_btn.rect().bottomLeft()))

    def _package_menu_qss(self):
        """Theme the package menu from the active colour roles (rebuilt per open,
        so a live theme switch is reflected), matching the canonical dropdown
        (ribbon._ribbon_menu_qss): the hovered / selected row is the shared
        elegant accent fade (monolith_qt.ui_highlight.select_bg) -- a soft,
        centre-weighted, theme-honouring wash built from the CURRENT accent --
        never a flat opaque accent bar."""
        return (
            "QMenu { background: %s; color: %s; border: 1px solid #000000; }"
            "QMenu::item:selected { background: %s; }"
            % (STUDIO_RIBBON_BG, STUDIO_RIBBON_FG, select_bg(STUDIO_ACCENT))
        )

    def _add_package(self, name):
        """Add ``name`` to the free-text package field unless a package of that
        name is already declared there (dedup by name, preserving any options the
        user typed).  Setting the field text fires its ``textChanged`` -> the
        existing debounced preview refresh, so no preview wiring is duplicated;
        an already-present package is a no-op (and triggers no recompile)."""
        current = _parse_packages(self._packages.toPlainText())
        updated = with_package_added(current, name)
        if updated == current:
            return
        self._packages.setPlainText(_format_packages(updated))

    def _cap_height_to_screen(self):
        """Cap the dialog height to the visible screen so the bottom compile pane
        is always on screen.  Reads the screen this dialog will appear on, else
        the primary screen; fully guarded so an odd/headless environment never
        breaks construction."""
        screen = None
        try:
            screen = self.screen()
        except Exception:
            screen = None
        if screen is None:
            try:
                screen = QGuiApplication.primaryScreen()
            except Exception:
                screen = None
        if screen is None:
            return
        try:
            avail = int(screen.availableGeometry().height())
        except Exception:
            return
        if avail > 0:
            self.setMaximumHeight(min(720, int(avail * 0.92)))

    # -- accept --------------------------------------------------------- #

    def _on_ok(self):
        """Build the result block, stamping the intrinsic size read back from
        its compiled PDF (if it compiled) so the inserted float defaults to true
        size.  An empty source inserts nothing (reject).

        PBV-M-01 (2026-09-12 audit fix): confirming an UNCHANGED block (same
        source and packages -- i.e. the same fingerprint) previously always
        started this method's own local `block` from 0.0/0.0 and only ever
        overwrote that from a cache hit; a cache MISS (pending compile,
        this-machine-unavailable, or a hit that only exists in the shared
        on-disk tier -- see block_render_cache.intrinsic_size_pt) then left
        the result at 0.0/0.0, discarding a dimension the ORIGINAL block
        already had measured. Falling back to `self._original_block`'s own
        intrinsic size when the fingerprint agrees and no cache hit
        occurred restores that already-known-good measurement instead of
        losing it. A CHANGED fingerprint is deliberately excluded: the old
        size describes different content and is not reused, so the result
        stays at 0.0/0.0 -- an explicit "not yet measured for this content"
        state, the same sentinel this class already uses for a block that
        has never compiled."""
        block = self._current_block()
        if not block.source.strip():
            self._set_error("Enter some LaTeX before inserting.")
            return
        w_pt = h_pt = 0.0
        if self._cache is not None:
            try:
                isize = self._cache.intrinsic_size_pt(block)
            except Exception:
                isize = None
            if isize:
                w_pt, h_pt = isize
        if w_pt <= 0.0 and h_pt <= 0.0 and self._original_block is not None:
            try:
                unchanged = (block.fingerprint()
                            == self._original_block.fingerprint())
            except Exception:
                unchanged = False
            if unchanged:
                w_pt = self._original_block.intrinsic_w_pt
                h_pt = self._original_block.intrinsic_h_pt
        self._result_block = LatexBlock(
            block.source, block.packages,
            intrinsic_w_pt=w_pt, intrinsic_h_pt=h_pt, context=block.context,
            inline=block.inline)
        self._closed = True
        self._repoll.stop()
        self._debounce.stop()
        self.accept()

    def reject(self):
        # Stop an indefinitely re-arming preview poll (finding P3-M9,
        # 2026-09-02 audit): covers the Cancel button, Escape, and the
        # window's own close button alike, since none of those is
        # separately overridden and all route through reject() by default.
        # The debounce timer is stopped too, for the same reason, even
        # though it was never itself the reported symptom -- the same
        # "timer outlives the dialog" pattern applies to it.
        self._closed = True
        self._repoll.stop()
        self._debounce.stop()
        super().reject()

    def collect(self):
        """The edited ``LatexBlock`` after an accepted dialog, else ``None``."""
        return self._result_block

    # -- theming -------------------------------------------------------- #

    def _heading(self, text):
        lbl = QLabel(text)
        lbl.setObjectName("BlockHeading")
        return lbl

    def _qss(self):
        return (
            "QDialog { background: %s; }"
            "QLabel { color: %s; }"
            "QLabel#BlockHeading { color: %s; font-weight: 600; }"
            "QLabel#BlockError { color: #E5484D; }"
            "QLabel#BlockPreview { background: %s; border: 1px solid %s; }"
            "QPlainTextEdit { background: %s; color: %s; border: 1px solid %s; }"
            "QPushButton#BlockBtn { background: %s; color: %s;"
            " padding: 5px 16px; }"
            % (
                STUDIO_BG_CHARCOAL_DEEP,
                STUDIO_TYPE_WHITE,
                STUDIO_ACCENT,
                STUDIO_SIDEBAR_BG, STUDIO_SIDEBAR_BUTTON_BG,
                STUDIO_SIDEBAR_BG, STUDIO_TYPE_WHITE, STUDIO_SIDEBAR_BUTTON_BG,
                STUDIO_SIDEBAR_BUTTON_BG, STUDIO_ACCENT,
            )
        )


def open_latex_block_dialog(parent=None, cache=None, block=None):
    """Open the modal block editor.  Returns the edited ``LatexBlock`` on Insert,
    or ``None`` on Cancel / empty.  Mirrors ``open_figure_editor``'s open/return
    shape."""
    dlg = LatexBlockDialog(parent=parent, cache=cache, block=block)
    try:
        if exec_nonmodal_dismissable(dlg) == QDialog.Accepted:
            return dlg.collect()
        return None
    finally:
        # Delete the dialog once its local event loop has completed and any
        # result has been read (finding P3-M9, 2026-09-02 audit) -- it would
        # otherwise persist as a hidden child of `parent` indefinitely.
        # deleteLater() is the safe, Qt-standard deferred deletion, run in a
        # finally so it happens on every exit path, accepted or rejected.
        dlg.deleteLater()
