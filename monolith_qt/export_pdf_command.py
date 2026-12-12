"""
monolith_qt.export_pdf_command -- ExportPdfCommand (M-02, 2026-09-11 audit
fix).

Extracted verbatim from monolith_qt.commands, which re-imports it so every
existing caller (the command registry's own build step, and any external
caller reaching for monolith_qt.commands.ExportPdfCommand, e.g.
fidelity_tex_export_parity.py) is unaffected. This was, on its own, 5,449
of commands.py's 10,957 lines and 86 methods -- the single largest
integration boundary the audit identified in that module.

Every import below was determined by tracing ExportPdfCommand's actual
name references (an AST walk over its body, cross-checked against
commands.py's own top-level import block), not copied wholesale -- so
this file's own import list is the true, minimal set the class needs,
not a superset carried over for convenience.
"""

import collections
import contextvars
import functools
import io
import os
import re
import shutil
import tempfile
import time
import traceback
import types
import unicodedata

from PySide6.QtCore import (
    QBuffer, QByteArray, QMarginsF, QRect, QRectF, QSize, QSizeF, Qt, QTimer,
    Signal, qVersion)
from PySide6.QtGui import QImageReader, QPageSize, QPainter, QPdfWriter
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QLabel, QMessageBox,
    QProgressBar, QProgressDialog, QVBoxLayout)

from monolith_core import MathContainer
from monolith_core import cache_policy as _policy
from monolith_core import feature_flags as _feature_flags
from monolith_core import latency_telemetry as _lt
from monolith_core import media_export
from monolith_core import package_lock
from monolith_core import perf_counters as _perf
from monolith_core import perf_ledger as _ledger
from monolith_core import tex_identity
from monolith_core import tex_keys
from monolith_core.artifact_key import image_derivative_key
from monolith_core.compile_workspace import (
    COMPILED, FAILED, REUSED, CompileReport, CompileWorkspace,
    compile_state_key)
from monolith_core.doc_store import write_file_atomic
from monolith_core.export_source_bundle import source_with_blocks, write_source_bundle
from monolith_core.artifact_store import (
    DETERMINISTIC_INPUT, STATE_FAILED, STATE_READY, ExistingState,
    FailedArtifact, ReadyArtifact)
from monolith_core.build_scheduler import (
    REJECT_FAILED, SLICE_P2_PREFETCH, SliceJob, SliceKey, failure_class_of)
from monolith_core.resumable import (
    END_SLICE, ITEM_STRIDE, PARK, STEP_DONE, STEP_MORE, STEP_PARKED, drive)
from monolith_core.image_probe import ImageProbeError, probe_pdf_pages
from monolith_core.import_limits import ImportLimitError
from monolith_core.latex_project import LatexPackage
from monolith_core.math_alphabets import alphabet_family
from monolith_core.math_syntax import is_formula_space as _is_formula_space
from monolith_core.model_document import record_latex_block_size
from monolith_qt.pdf_raster import block_pdf_box
from monolith_core.media_model import ImageObject, stored_crop_rect
from monolith_core.svg_probe import SVG_MIME, SvgRejected, validate_svg
from monolith_core.model_atoms import (
    FootnoteContainer, Glyph, LINE_BREAK_CHARS, MarginNoteContainer)
from monolith_core.italic_correction import corrected_indices
# The list url.sty sets a URL's characters in, which the canvas sets them as.
from monolith_core.url_breaks import is_url, muskip_glue_sp, url_atom
# \scriptspace, and where the canvas sets it: after a run of prose script.
from monolith_core.footnote_layout import script_spaces
from monolith_core.math_spacing import SCRIPT_SPACE_SP
from monolith_core.math_spacing import export_leading_pt as _export_leading_pt
# A citation's list (FlowEngine.citation_box's items), which a note's
# citation is written as (_citation_list_latex).
from monolith_core.citation_layout import (
    ItemChar, ItemGlue, ItemKern, ItemPenalty)
from monolith_core.layout import (
    BASELINE_TOL_PT, formula_script_lifts, inline_formulas)
from monolith_core.lm_text_faces import glyph_face
from monolith_core.tfm_widths import get_tfm_lm
from monolith_core import lig_kern as _lig_kern
from monolith_qt.media_color import needs_srgb_rendition, to_srgb
from monolith_core.models import (
    CitationGlyph, EquationRefGlyph, FigureContainer,
    LatexBlockContainer, TableContainer, TextBoxContainer, MediaContainer,
    BODY_SIZE_PT, LINE_HEIGHT_FACTOR, PARAGRAPH_GAP_PT, line_advance_pt,
)
from monolith_core.latex_escape import (
    encoder_sets, encoding_scripts, escape_latex, pdflatex_can_set)
from monolith_qt.script_fonts import FONT_LINE, ScriptSetter
from monolith_core.zip_guard import PackageError
from monolith_core.passthrough_export import block_compile_inputs
from monolith_core.block_format import (
    FormatManager, pdflatex_format_identity)
from monolith_core.text_styles import (
    underline_latex as _underline_latex,
    box_latex as _box_latex,
    bullet_prefix_latex as _bullet_prefix_latex,
    BULLET_GLYPH as _BULLET_GLYPH,
    bullet_indent_latex as _bullet_indent_latex,
    bullet_reserve_pt as _bullet_reserve_pt,
    style_uses_xcolor as _style_uses_xcolor,
    style_uses_fancybox as _style_uses_fancybox,
    definecolor_block as _definecolor_block,
)

from .command_protocol import Command, GLOBAL_LAYOUT_EXACT
from .export_compile import ProxyCompileBackend, SchedulerCompileBackend
from .gui_post import GuiPoster
from .exception_diagnostics import record_exception


# Order-sensitive math-package lines have one spelling shared by the package
# scan and the final preamble composition.  Under XeLaTeX, mathtools must load
# before unicode-math: loading it afterward redefines extensible accents such
# as \overbrace through the legacy large-symbol path and produces invalid ink.
_MATHTOOLS_PACKAGE_LINE = "\\usepackage{mathtools}\n"
_UNICODE_MATH_PACKAGE_LINE = "\\usepackage{unicode-math}\n"


# Preamble definitions for the two currency glyphs (Korean won, Bitcoin) that
# have no standard LaTeX command.  Built only from kernel primitives (\mbox,
# \kern, \raisebox, \textsf, \textbar) so they compile on any TeX install, and
# declared with \providecommand so a future real definition is never clobbered.
# Emitted into every preamble; harmless when the document uses neither glyph.
_SYMBOL_MACRO_DEFS = (
    "\\providecommand{\\MonolithWon}{\\mbox{W\\kern-0.62em"
    "\\raisebox{0.10ex}{=}}}\n"
    "\\providecommand{\\MonolithBtc}{\\mbox{\\textsf{B}\\kern-0.52em"
    "\\textbar}}\n"
)

# Preamble definitions for the surface (\oiint) and volume (\oiiint) integral
# operators.  amsmath/amssymb provide \int, \iint, \iiint and \oint but NOT the
# surface/volume commands, so the exporter's \oiint / \oiiint would otherwise be
# undefined control sequences and fail the compile.  Defined self-contained from
# kernel + amssymb primitives only (\sbox, \rlap, \smash, \vcenter, \bigcirc,
# \mathchoice, \mathpalette) -- a contour ring overlaid on the available
# multi-integral sign, mirroring the canvas glyph (n integral strokes plus a
# contour loop) exactly, and following the \providecommand-from-primitives pattern
# of the currency glyphs above rather than pulling in a font package: loading
# esint would silently widen the existing \int/\oint (23.11 pt -> 24.06 pt) and
# shift the tuned fidelity baseline.  \mathpalette carries the ambient math style
# onto the nested sign so it keeps its display size; the ring uses \mathchoice to
# sit one style-step below the sign in every context.  The overlay is
# metric-preserving: the base integral is captured in \Monolith@oibox and laid
# down with \rlap so the composite inherits its EXACT height, depth and width,
# while the ring is \smash-ed (zero height/depth) and centred over the sign.  This
# is essential -- a naive \ooalign builds a \vtop that collapses the operator's
# depth (8.37 pt -> 2.13 pt), which makes \limits drop the lower bound onto the
# sign; with the true depth preserved, \limits places the stacked bounds exactly
# as it does for a plain \iint (bounding box byte-identical), so they never
# collide.  \mathop{..}\nolimits mirrors \int's side-set default; an explicit
# \limits from the exporter overrides it for definite bounds.  Declared with
# \providecommand so a font package that later supplies real glyphs is never
# clobbered.  Emitted into every preamble; harmless when the document uses neither.
_INTEGRAL_MACRO_DEFS = (
    "\\makeatletter\n"
    "\\@ifundefined{Monolith@oibox}{\\newsavebox\\Monolith@oibox}{}\n"
    "\\providecommand{\\Monolith@oiring}[2]{%\n"
    "  \\sbox\\Monolith@oibox{$\\m@th#1#2$}%\n"
    "  \\rlap{\\copy\\Monolith@oibox}%\n"
    "  \\hbox to\\wd\\Monolith@oibox{\\hss\n"
    "    \\smash{$\\m@th#1\\vcenter{\\hbox{$\\m@th\n"
    "      \\mathchoice{\\textstyle}{\\textstyle}{\\scriptstyle}{\\scriptscriptstyle}%\n"
    "      \\bigcirc$}}$}%\n"
    "    \\hss}}\n"
    "\\providecommand{\\oiint}{\\mathop{\\mathpalette\\Monolith@oiring\\iint}\\nolimits}\n"
    "\\providecommand{\\oiiint}{\\mathop{\\mathpalette\\Monolith@oiring\\iiint}\\nolimits}\n"
    "\\makeatother\n"
)


def _missing_characters(log_text):
    """The characters XeTeX logged having no glyph for (``Missing
    character: There is no ... in font ...``), in order, each once."""
    found = []
    for match in re.finditer(r"Missing character: There is no (.+?) "
                             r"(?:\(U\+[0-9A-F]+\) )?in font", log_text):
        if match.group(1) not in found:
            found.append(match.group(1))
    return found


def _main_math_package_order(engine, font_lines, package_block):
    """Split the main preamble's one order-sensitive math package.

    ``package_block`` remains the authority for whether mathtools is needed.
    Only a XeLaTeX font block that actually loads unicode-math moves that exact
    line to ``early`` so it is emitted before the font block.  Every other
    engine/package combination returns its two input strings unchanged.

    The standalone-figure path does not call this helper and continues to use
    the original pdflatex package block byte-for-byte.
    """
    if (engine != "xelatex"
            or _UNICODE_MATH_PACKAGE_LINE not in font_lines
            or _MATHTOOLS_PACKAGE_LINE not in package_block):
        return "", package_block
    return (_MATHTOOLS_PACKAGE_LINE,
            package_block.replace(_MATHTOOLS_PACKAGE_LINE, "", 1))


# What produced a PDF the export commits to the artifact store (a heavy
# figure's or a LaTeX block's standalone compile, or the document itself).
# Recorded in its manifest, and -- as the exporter's version -- part of the
# document's compile-state key.
_EXPORT_PRODUCER = "monolith_qt.export_pdf_command/1"

# The encoder of the image derivatives the export stages (a transcoded PNG,
# an SVG drawn to PDF): this module's transforms, through this Qt.
_MEDIA_ENCODER = "monolith_qt.export_pdf_command.media/1 qt=%s" % qVersion()

# How long the warm export workspace may sit unused before it is dropped.
_WORKSPACE_IDLE_MS = 30 * 60 * 1000
_LEDGER_EXPORT = "export_compile"


class _FigureJob:
    """One externalised heavy figure or LaTeX block of an export.

    fp        its fingerprint (the name it is staged and placed under)
    tex       the source compiled -- accelerated by a precompiled format
              when one applies
    plain     the unaccelerated source (what its artifact key names, and
              what a failed accelerated compile retries)
    engine    the engine it compiles under (None: pdflatex)
    block     the LaTeX block, for one with a context (its folder is staged
              with its source package's files); else None
    key       its artifact key when the export uses the artifact store
    is_block  whether it is a LaTeX block (its measured size is recorded)
    workdir   its compile folder while it has one
    lease     the store reservation it holds while it builds
    wait      the token of a wait for another build of the same key"""

    __slots__ = ("fp", "tex", "plain", "engine", "block", "key", "is_block",
                 "workdir", "lease", "wait")

    def __init__(self, fp, tex, plain, engine, block, key, is_block):
        self.fp = fp
        self.tex = tex
        self.plain = plain
        self.engine = engine
        self.block = block
        self.key = key
        self.is_block = is_block
        self.workdir = None
        self.lease = None
        self.wait = None


# The page the LaTeX source build is about to emit (index from 0, of
# ``total``): what ExportPdfCommand._compose_tex_pieces_steps yields before
# every page -- a pause point that names its progress, so a driver reports
# it there and a driver that cancels closes the build there.
TexBuildPage = collections.namedtuple("TexBuildPage", ("index", "total"))

# \MonolithPDF{name}{width}{height}: a staged PDF (``name``.pdf: a block's or
# a heavy figure's compile) set at exactly that box by the engine's own
# primitive -- XeTeX's \XeTeXpdffile, pdfTeX's \pdfximage, each taking the
# width and height and computing the transformation itself -- where
# \includegraphics would scale it by graphicx's \Gscale@div, a quotient
# good to a few parts in 10^5 (a block of the column's width set 0.03pt
# wide).  pdfTeX embeds one image per name and box, reused; xdvipdfmx shares
# one per file.
_STAGED_PDF_MACRO = (
    "\\providecommand{\\MonolithPDF}[3]{%\n"
    "  \\ifdefined\\XeTeXpdffile\n"
    "    \\XeTeXpdffile \"#1.pdf\" width #2 height #3\\relax\n"
    "  \\else\n"
    "    \\expandafter\\ifx\\csname Monolith@pdf@#1@#2@#3\\endcsname\\relax\n"
    "      \\pdfximage width #2 height #3 {#1.pdf}%\n"
    "      \\expandafter\\xdef\\csname Monolith@pdf@#1@#2@#3\\endcsname"
    "{\\the\\pdflastximage}%\n"
    "    \\fi\n"
    "    \\pdfrefximage\\csname Monolith@pdf@#1@#2@#3\\endcsname\\relax\n"
    "  \\fi}\n")

# A line of a page's flowed emission that only the characters of a citation
# broken across lines stand on (it holds no glyph): ``marks`` those
# characters (layout.CitationMark), in order.
_CitationLine = collections.namedtuple("_CitationLine", ("marks",))

# Yielded once by ExportPdfCommand._build_tex_source_steps when the
# document's numbering is settled and the source's composition begins: from
# here on every page is flowed as the document stands, so a driver building
# a slice at a time takes the document's flow stamp here
# (PageView.document_flow_stamp) and starts the build again whenever it
# moves on before the build ends.
TEX_COMPOSING = object()

# THE SOURCE'S ASSEMBLY.  A build's pieces -- one per emitted line, tens of
# thousands for a long document -- become the source string a run at a
# time (_join_pieces_steps): the pieces joined into runs of at least
# JOIN_CHUNK_CHARS characters, a pause after each, and the runs joined in a
# slice of their own -- one copy of the source's characters, the one step
# no pause point can split.  The script fonts' declaration replaces its
# marker line in the pieces (_replace_first_steps) before they are joined,
# so the source is never copied a second time to declare them: measured,
# one join of a 500,000-glyph document's pieces and the declaration's copy
# of the 8.6 million characters it made took 7.4 to 8.7 ms together, in
# one slice.
JOIN_CHUNK_CHARS = 1 << 18


def _join_pieces_steps(pieces):
    """``"".join(pieces)`` as a step generator (monolith_core.resumable)
    whose value is that string (THE SOURCE'S ASSEMBLY): the pieces joined
    into runs of at least JOIN_CHUNK_CHARS characters (a run holds at least
    one piece, whatever its length), a pause after each, and the runs
    joined after END_SLICE, in a slice of their own.  Consumes ``pieces``:
    each entry is let go (set to None) as it is taken into its run, and a
    run's pieces are freed once the run is joined -- a run at a time, never
    all at once."""
    runs = []
    run = []
    run_chars = 0
    for i in range(len(pieces)):
        piece = pieces[i]
        pieces[i] = None
        run.append(piece)
        run_chars += len(piece)
        if run_chars >= JOIN_CHUNK_CHARS:
            runs.append("".join(run))
            run = []
            run_chars = 0
            yield
    if run:
        runs.append("".join(run))
        run = []
    yield END_SLICE
    return "".join(runs)


def _replace_first_steps(pieces, old, new):
    """Replace, in ``pieces`` (a list of strings), the first occurrence of
    ``old`` in their concatenation by ``new``: joined afterwards, the
    pieces give exactly ``"".join(pieces).replace(old, new, 1)`` (THE
    SOURCE'S ASSEMBLY).  A step generator (monolith_core.resumable) pausing
    every ITEM_STRIDE pieces, whose value is whether ``old`` was found.

    An occurrence inside one piece is replaced there.  One lying across
    pieces (it begins in a piece before the one it ends in) is replaced in
    the pieces it spans joined into the first of them, the others emptied
    -- so every piece keeps its index.  ``old`` must not be empty."""
    if not old:
        raise ValueError("_replace_first_steps: nothing to replace")
    keep = len(old) - 1
    # The last ``keep`` characters of the pieces before the one scanned,
    # and the pieces they lie in as ``[index, start]`` (``start``: where the
    # piece begins in the concatenation), in order.
    tail = ""
    recent = []
    start = 0
    for i in range(len(pieces)):
        if i and i % ITEM_STRIDE == 0:
            yield
        piece = pieces[i]
        window = tail + piece
        at = window.find(old)
        if at >= 0:
            if at >= len(tail):
                pieces[i] = piece.replace(old, new, 1)
                return True
            begin = start - len(tail) + at
            first = None
            for index, piece_start in recent:
                if piece_start <= begin < piece_start + len(pieces[index]):
                    first = index
            merged = "".join(pieces[first:i + 1])
            pieces[first] = merged.replace(old, new, 1)
            for index in range(first + 1, i + 1):
                pieces[index] = ""
            return True
        recent.append([i, start])
        start += len(piece)
        tail = window[-keep:] if keep else ""
        lower = start - len(tail)
        while len(recent) > 1 and recent[1][1] <= lower:
            del recent[0]
    return False


def _drive_tex_steps(steps, progress_cb, stride):
    """Run the LaTeX source step generator ``steps`` to its end and return
    its value -- the synchronous build.  Before every ``stride``-th page it
    names (TexBuildPage) ``progress_cb(index, total)`` is called when given,
    and a False answer closes the build there and returns None (the
    cooperative cancel of the export's progress dialog)."""
    try:
        while True:
            item = next(steps)
            if (progress_cb is not None and type(item) is TexBuildPage
                    and item.index % stride == 0
                    and progress_cb(item.index, item.total) is False):
                steps.close()
                return None
    except StopIteration as stop:
        return stop.value


class _TexBuild:
    """One LaTeX source build of an ExportPdfCommand run a slice at a time
    in the window (ExportPdfCommand._begin_tex_build).

    seq              its number among the command's builds: what its
                     wake and its dialog's Cancel name it by (a callback
                     that held the build itself would make a reference
                     cycle of the build, its dialog and its waits)
    title, activity  what the progress dialog says it is doing
    on_done          ``on_done(source, error)``, called once, as an event of
                     its own, when the build ends
    factory          what makes its step generator, given its wake:
                     _build_tex_source_steps, or the export's document
                     check (_export_scan_steps) -- called again when it
                     starts again
    checking         True for the document check: its dialog says it is
                     checking the revision, not laying it out
    steps            its step generator (made by ``factory``)
    context          the contextvars.Context every one of its slices runs
                     in: the script encoder its composition installs
                     (latex_escape.encoding_scripts) is a context variable,
                     set for the build's slices and for nothing that runs
                     between them
    wake             what wakes its job once the pagination it waits for
                     has settled
    job              its slice job (build_scheduler.SliceJob)
    dialog           its progress dialog (_TexBuildDialog)
    barrier          the edit barrier it holds, None when there is none
    stamp            the document's flow stamp its composition began
                     under (PageView.document_flow_stamp), None while it
                     settles the numbering
    revision         the document revision its composition began at
    page             the page it last named (TexBuildPage), None before
    restarts         how many times it started again
    source           the step generator's value once it has ended: the
                     source, or the document check's _ExportScan"""

    __slots__ = ("seq", "title", "activity", "on_done", "factory",
                 "checking", "steps", "context", "wake", "job", "dialog",
                 "barrier", "stamp", "revision", "page", "restarts",
                 "source")

    def __init__(self, seq, title, activity, on_done):
        self.seq = seq
        self.title = title
        self.activity = activity
        self.on_done = on_done
        self.factory = None
        self.checking = False
        self.steps = None
        self.context = contextvars.copy_context()
        self.wake = None
        self.job = None
        self.dialog = None
        self.barrier = None
        self.stamp = None
        self.revision = None
        self.page = None
        self.restarts = 0
        self.source = None


class _ExportScan:
    """The export's document check (ExportPdfCommand._export_scan_steps):
    what its scans of the whole document found, at the revision it checked.

    revision   the document revision checked; a result is the document's
               while its revision is still this one
               (Document.revision: a result computed against the document
               at one revision is stale exactly when the revision differs)
    engine     the TeX engine the export builds for
               (_select_export_engine_steps)
    blocks     the Package Blocks it holds (_doc_latex_blocks_steps), or
               the exception that scan raised
    images     the images it places, in order (_placed_images_steps), or
               the exception that enumeration raised"""

    __slots__ = ("revision", "engine", "blocks", "images")

    def __init__(self, revision, engine, blocks, images):
        self.revision = revision
        self.engine = engine
        self.blocks = blocks
        self.images = images


class _TexBuildDialog(QDialog):
    """The progress dialog of a LaTeX source build run a slice at a time:
    a line saying what the build is doing, its progress bar, and Cancel.

    Window-modal over the window: no input reaches the document while the
    build runs, so the source is built from one document.  Unlike
    QProgressDialog, setting its progress never runs the event loop (a
    modal QProgressDialog's setValue processes events), so it is set from
    inside the build's own slices.  Cancel, Esc and closing the dialog all
    ask for the build to end (``canceled``); the build closes the dialog
    when it has ended (``finish``)."""

    canceled = Signal()
    # A fast preflight must lead directly to the native Save dialog, not flash a
    # progress window for a fraction of a second.  Long scans/builds still gain
    # a cancellable progress surface once they cross this perceptual threshold.
    MINIMUM_DURATION_MS = 300

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        if parent is not None:
            self.setWindowModality(Qt.WindowModal)
        layout = QVBoxLayout(self)
        self._label = QLabel(self)
        self._label.setMinimumWidth(360)
        self._bar = QProgressBar(self)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel, parent=self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(self._label)
        layout.addWidget(self._bar)
        layout.addWidget(buttons)
        self._finished = False

    def set_progress(self, text, done, total):
        """Say ``text`` and show ``done`` of ``total`` (a busy bar when
        ``total`` is 0) -- painted with the window's next paint, never here:
        QProgressBar.setValue paints the bar at once (QWidget.repaint)
        whenever the value it shows moves, a paint inside the build's slice
        (measured, 2.4 to 4.7 ms of it, most of that waiting on the paint's
        flush); with the bar's updates disabled while its range and value
        are set, that paint does not happen (QWidget.repaint paints nothing
        while updates are disabled), and enabling them again asks for the
        bar's paint (QWidget.setUpdatesEnabled: re-enabling updates calls
        update()), which the event loop delivers after the slice."""
        self._label.setText(text)
        bar = self._bar
        bar.setUpdatesEnabled(False)
        try:
            bar.setRange(0, max(0, int(total)))
            if total:
                bar.setValue(max(0, min(int(done), int(total))))
        finally:
            bar.setUpdatesEnabled(True)

    def reject(self):
        if not self._finished:
            self.canceled.emit()

    def finish(self):
        """The build ended: close the dialog for good."""
        self._finished = True
        self.hide()
        self.deleteLater()



def _ligature_glyphs(paint, chars, bold, family, shape, color, size_pt):
    """The glyphs the export sets for a ligature TeX's main loop made of
    ``chars`` that reads as ``paint``: the characters themselves, when the
    ligature only joins glyphs (its text's compatibility decomposition is
    theirs: pdflatex's main loop joins them into that same ligature), else
    its own text (the character the ligature is: ``--`` set as an en dash
    is an en dash) -- in the face, colour and size given."""
    if (unicodedata.normalize("NFKC", paint)
            == unicodedata.normalize("NFKC", "".join(chars))):
        texts = list(chars)
    else:
        texts = [paint]
    return [Glyph(text, bold=bold, family=family, shape=shape, color=color,
                  size_pt_override=size_pt) for text in texts]


class ExportPdfCommand(Command):
    """
    Compile the current document via the LaTeX engine and save the
    resulting PDF to a user-chosen location.

    Engine isolation: the compiler is reached ONLY through a compile
    backend (monolith_qt.export_compile): the window's build scheduler when
    it has one (self._x.build_scheduler), else the window's compiler proxy
    (self._x.compiler_proxy).  Every compile is non-blocking and its result
    is delivered on the GUI thread, so the GUI event loop is NEVER blocked;
    a result is matched to the compile that asked for it, so a late result
    of an abandoned compile is never taken for another.  When the window
    has an artifact store (self._x.artifact_store), the externalised
    figures and LaTeX blocks are artifacts in it -- named exactly as the
    canvas names them, so a block the canvas compiled is staged from the
    store without compiling again -- else they are cached in the figure
    cache.  With incremental compilation on (the ``incremental_compile``
    flag), the main compile runs in a warm workspace
    (monolith_core.compile_workspace) that keeps the staged figures and
    images between exports and is emptied of every compile output before
    each compile, so a re-export stages only what changed and compiles
    exactly as a clean build would; and when the window has an artifact
    store, an export whose exact input state (compile_state_key) the store
    already holds is that stored PDF, not a compile.  The images it
    transcodes for TeX are image derivatives in the store.  If pdflatex is
    unavailable, the command degrades to offering a raw .tex save.

    Faithful port of the source ExportPdfCommand: the LaTeX assembly
    reproduces every per-glyph visual attribute the canvas renders
    (per-run size/weight/family/colour, multi-level super/subscripts) and
    the document-level decorative page border (all ten styles) as an
    eso-pic/TikZ shipout overlay.
    """
    name = "EXPORT_PDF"
    # The export emits the document page by page (one \clearpage each):
    # the whole page partition must be final (command_protocol: Readiness),
    # so while pagination is pending the export waits for it, by name.
    readiness = GLOBAL_LAYOUT_EXACT
    wait_label = "Export PDF"

    TIMEOUT_MS = 330_000  # 330s ceiling; must exceed the pdflatex timeout

    # Export build progress.  A document with at least PROGRESS_MIN_PAGES pages
    # is built under a modal progress dialog: its synchronous, Qt-metrics-bound
    # build (the FlowEngine runs once per page and cannot move off the UI
    # thread) would otherwise freeze the window into 'Not Responding'.  A
    # smaller document builds synchronously -- fast enough not to freeze, and a
    # dialog would only flash.  PROGRESS_STRIDE throttles the per-page callback
    # so the dialog updates about once every that many pages, not every page.
    PROGRESS_MIN_PAGES = 100
    PROGRESS_STRIDE = 10

    STATIC_PREAMBLE_FALLBACK = (
        "\\documentclass[11pt]{article}\n"
        "\\usepackage[utf8]{inputenc}\n"
        "\\usepackage[T1]{fontenc}\n"
        "\\usepackage{lmodern}\n"
        "\\usepackage[margin=1in]{geometry}\n"
        "\\usepackage{amsmath,amssymb}\n"
        "\\usepackage{textcomp}\n"
        + _SYMBOL_MACRO_DEFS + _INTEGRAL_MACRO_DEFS +
        "\\setlength{\\parindent}{0pt}\n"
        "\\setlength{\\parskip}{6pt}\n"
        "\\begin{document}\n"
    )
    POSTAMBLE = "\n\\end{document}\n"

    # Curated font family -> NFSS family code.  Mirrors the LaTeX-fonts
    # table; these codes ship with every standard TeX install (Latin
    # Modern + TeX Gyre), so \fontfamily{..}\selectfont substitutes
    # silently if a face is missing.  Unknown families fall back to a
    # serif/sans/mono guess by name, else the document default serif.
    #
    # This map drives the pdflatex export path.  Under pdflatex, STIX Two
    # Text / STIX have no genuine distinct representation (their only NFSS
    # code here is lmr, Latin Modern Roman -- the P3-H4 alias) because real
    # STIX support needs xelatex + fontspec, which the _FAMILY_FONTSPEC map
    # below drives on the xelatex path.
    _FAMILY_NFSS = {
        "Latin Modern Roman": "lmr",
        "Latin Modern Sans":  "lmss",
        "Latin Modern Mono":  "lmtt",
        "CMU Serif":          "lmr",
        "TeX Gyre Termes":    "qtm",
        "TeX Gyre Pagella":   "qpl",
        "TeX Gyre Bonum":     "qbk",
        "TeX Gyre Schola":    "qcs",
        "TeX Gyre Heros":     "qhv",
        "TeX Gyre Cursor":    "qcr",
        "STIX Two Text":      "lmr",
        "STIX":               "lmr",
    }

    # Stage C (2026-09-04): curated font family -> the real fontspec/OS font
    # name used on the xelatex export path.  Under xelatex+fontspec a family
    # is selected by its actual installed name (what fc-list reports), not by
    # an NFSS code -- so this is where STIX Two Text finally maps to a
    # genuinely distinct font instead of collapsing to Latin Modern Roman.
    # Math is NOT in this map: every xelatex export sets \setmathfont{Latin
    # Modern Math} document-wide (see _build_font_lines), so math fidelity is
    # anchored to Latin Modern regardless of the text family, exactly as the
    # pdflatex path keeps math on lmodern.  A family absent here on the
    # xelatex path falls back to the document default main font (no
    # \newfontfamily is emitted, and the run emits no switch), so an
    # unmapped family degrades to the main font rather than failing the
    # compile.
    #
    # CMU Serif correction (2026-09-04, same day as Stage C, caught before
    # this session moved on): CMU Serif was originally left OUT of this map
    # on the reasoning that it is a pdflatex alias of Latin Modern Roman --
    # true, but that reasoning is specific to the pdflatex path, where the
    # unconditionally-loaded lmodern package intercepts the classical cmr
    # NFSS code.  fontspec does not go through NFSS at all; it selects a
    # font by its actual installed name.  CMU Serif (the CM-Unicode project)
    # is a real, separately-maintained OpenType font, distinct from Latin
    # Modern, commonly bundled with TeX distributions (confirmed via GUST/
    # CTAN sources) -- so it belongs here, exactly like STIX Two Text, and
    # the earlier omission was incomplete reasoning, not a deliberate
    # exclusion.
    _FAMILY_FONTSPEC = {
        "Latin Modern Roman": "Latin Modern Roman",
        "Latin Modern Sans":  "Latin Modern Sans",
        "Latin Modern Mono":  "Latin Modern Mono",
        "CMU Serif":          "CMU Serif",
        "TeX Gyre Termes":    "TeX Gyre Termes",
        "TeX Gyre Pagella":   "TeX Gyre Pagella",
        "TeX Gyre Bonum":     "TeX Gyre Bonum",
        "TeX Gyre Schola":    "TeX Gyre Schola",
        "TeX Gyre Heros":     "TeX Gyre Heros",
        "TeX Gyre Cursor":    "TeX Gyre Cursor",
        "STIX Two Text":      "STIX Two Text",
        "STIX":               "STIX Two Text",
    }

    # Stage C: the default main font under xelatex, matching the pdflatex
    # path's implicit lmodern serif default so a document that selects no
    # family renders in the same face under either engine.
    _FONTSPEC_MAIN_DEFAULT = "Latin Modern Roman"
    _FONTSPEC_MATH_FONT = "Latin Modern Math"

    SUPPORTED_EXPORT_ENGINES = ("pdflatex", "xelatex")

    def __init__(self, ctx):
        self._x = ctx
        # The script setter of the source build under way (None outside one):
        # sets the characters pdflatex cannot set as the canvas draws them.
        self._scripts = None
        # The LaTeX source build running a slice at a time in the window
        # (_TexBuild, see _begin_tex_build), None while none is; how many
        # have begun (each one's slice job key is distinct).
        self._tex_build = None
        self._tex_build_seq = 0
        # Facts of the source the last build made, kept with it (as
        # _export_used_anchors is): whether it holds an equation
        # cross-reference (its \eqref resolves only on a second pass) and
        # its preamble.  The main compile takes the preamble of the source
        # it submits (_main_tex_built) for the failure-retry repair
        # (_repair_preamble).
        self._export_has_equation_ref = False
        self._export_preamble = None
        self._main_preamble = None
        self._target_path = None
        # Two-pass export state (C3.2): (re)set per export in execute().
        self._tex_source = None
        self._workdir = None
        self._pass = 1
        self._needs_two_passes = False
        # Stage C (2026-09-04): which TeX engine this export builds source for
        # -- "pdflatex" (the default and, until Stage B wires a document-driven
        # decision, the ONLY value ever set) or "xelatex".  A single per-export
        # choice flows through self rather than a new argument on every
        # _build_preamble/_build_tex_source call site, mirroring how
        # _tex_source/_pass/_workdir already thread per-export state.  Every
        # submit for one export uses this one value, so a two-pass or repaired
        # document can never compile pass 1 under one engine and pass 2 under
        # another.
        self._export_engine = "pdflatex"
        # Figure externalisation state (Increment B): (re)set per export in
        # execute().  A document with no heavy figure leaves all of these
        # inert, so its export follows exactly the original path.
        self._externalize_active = False
        self._staged_figures = {}
        self._page_footnote_areas = {}
        self._page_margin_notes = {}
        self._page_hyphens = {}
        self._citation_sets = {}
        self._citation_marks = {}
        self._page_citations = {}
        self._citation_engine = None
        self._staged_media = {}
        self._media_placeholders = 0
        self._main_workdir = None
        self._fig_cache = None
        self._fig_store = None
        self._fig_jobs = []
        self._fig_job_idx = 0
        self._fx = None
        # The compile backend of the export under way (None outside one) --
        # see the class docstring -- and the failed main result the
        # failure-retry repair is deciding about.
        self._backend = None
        self._failed_result = None
        # The session's compile backend, kept across exports so a warm
        # workspace (Phase 4) stays valid for the compiler that made it.
        self._session_backend = None
        # Warm compile workspaces (monolith_core.compile_workspace), behind
        # the incremental_compile flag read here, at construction: the one
        # workspace kept between exports, the workspace the export under way
        # is using, the generation its idle expiry is checked against, and
        # the export's compile-state key, the source that key names, its
        # report, and whether it produced its PDF.
        self._incremental = _feature_flags.enabled(
            _feature_flags.INCREMENTAL_COMPILE)
        self._workspace = None
        self._ws = None
        self._workspace_generation = 0
        self._state_key = None
        self._keyed_tex = None
        self._report = None
        self._export_succeeded = False
        self._ws_untrusted = False
        self._compile_started = None
        # Store subscribers report on the store's threads; the poster brings
        # them back to the GUI thread.
        self._poster = GuiPoster()
        # WP-PB-13.3 export acceleration state: (re)set per export in execute().
        # self._fmt is a read-only FormatManager built in _plan_externalization;
        # an accelerated job keeps its plain tex (_FigureJob.plain), so a
        # failed accelerated compile can self-heal to a plain retry.
        self._fmt = None
        # The fingerprints of the Package Blocks being compiled: each one's
        # measured size is recorded as it stages, so the main layout sizes a
        # block in the text flow exactly as the canvas does.
        self._block_fps = set()
        # The export's document check (_ExportScan, see _begin_export_scan):
        # (re)set per export in execute(), dropped when the export ends.
        self._export_scan = None
        # Re-entrancy guard (Codex audit Blocker #2, export-side): this
        # Command instance is registered once and reused for every "Export
        # PDF" invocation, but its submit/poll state (self._target_path,
        # self._workdir, self._tex_source, self._pass, self._fig_jobs, ...)
        # is shared mutable instance state with no per-attempt isolation. A
        # second execute() while the first's compiles are still
        # outstanding would silently overwrite that state out from under the
        # first attempt's still-pending result callbacks -- exactly the
        # "results delivered to the wrong operation" failure mode the audit
        # reproduced between export and diagnostics, self-inflicted. Set the
        # instant execute() is committed to running (never before its own
        # early guard checks it), cleared via _end_export() at every point
        # the whole async attempt (figure phase + main compile) is truly
        # done -- never at an intermediate advance/resubmit step.
        self._export_active = False
        self._bundle_blocks = {}

    def _end_export(self):
        """Release the re-entrancy guard, and everything the attempt still
        holds: whatever its backend has outstanding is abandoned, every
        artifact reservation it holds is abandoned, and every compile folder
        it made is removed (a folder a result already took with it is
        simply gone).  Called at every terminal exit of one execute()
        attempt (see self._export_active), and nowhere else."""
        self._export_active = False
        self._export_scan = None
        self._bundle_blocks = {}
        backend = self._backend
        self._backend = None
        failed = self._failed_result
        self._failed_result = None
        for job in self._fig_jobs:
            job.wait = None
            self._abandon_figure_lease(job)
        self._log_report()
        if backend is None:
            return True
        cleanup_ok = True
        try:
            backend.cancel()
        except Exception as exc:
            cleanup_ok = False
            record_exception("export_pdf", "cancel_backend", exc)
        if failed is not None:
            try:
                backend.release(failed)
            except Exception as exc:
                cleanup_ok = False
                record_exception("export_pdf", "release_failed_result", exc)
        kept = self._settle_workspace()
        folders = [job.workdir for job in self._fig_jobs]
        folders += [self._workdir, self._main_workdir]
        for job in self._fig_jobs:
            job.workdir = None
        released = set()
        if kept is not None:
            released.add(kept)
        for folder in folders:
            if folder and folder not in released:
                released.add(folder)
                try:
                    backend.release_workdir(folder)
                except Exception as exc:
                    cleanup_ok = False
                    record_exception("export_pdf", "release_workdir", exc)
        self._workdir = None
        self._main_workdir = None
        if not cleanup_ok:
            try:
                self._x.status(
                    "Export PDF: cleanup incomplete; details were recorded")
            except Exception as exc:
                record_exception("export_pdf", "report_cleanup_failure", exc)
        return cleanup_ok

    # -- the warm workspace (Phase 4) ----------------------------------

    def _acquire_main_workdir(self):
        """The folder the main compile runs in, and the export stages its
        figures and images into: the warm workspace -- emptied of its last
        compile's outputs (CompileWorkspace.clean) -- when one is kept for
        this backend's compiler, else a new folder (kept as the workspace
        when incremental compilation is on).  Raises what create_workdir
        raises."""
        backend = self._backend
        ws = self._workspace
        if ws is not None:
            usable = (self._incremental and ws.owner is backend.owner
                      and os.path.isdir(ws.folder))
            if usable:
                try:
                    ws.clean()
                except OSError as ex:
                    self._export_debug("workspace.clean_failed",
                                       error=str(ex))
                    usable = False
            if usable:
                self._ws = ws
                self._ws_untrusted = False
                self._export_debug("workspace.warm", compiles=ws.compiles,
                                   bytes=ws.size_bytes())
                return ws.folder
            self._drop_workspace()
        folder = backend.create_workdir()
        if self._incremental:
            self._workspace = CompileWorkspace(folder, backend.owner)
            self._ws = self._workspace
            self._ws_untrusted = False
        return folder

    def _drop_workspace(self):
        """Forget the warm workspace and remove its folder."""
        ws = self._workspace
        self._workspace = None
        if self._ws is ws:
            self._ws = None
        if ws is None:
            return
        backend = self._session_backend
        if backend is not None and backend.owner is ws.owner:
            try:
                backend.release_workdir(ws.folder)
            except Exception:
                pass

    def _settle_workspace(self):
        """At the end of an export: keep the workspace it used when its
        document compiled and the workspace is within its byte budget
        (cache_policy ``compile_workspace``), for at most _WORKSPACE_IDLE_MS
        unused; else drop it.  Returns the kept folder (not to be released),
        or None."""
        ws = self._ws
        self._ws = None
        if ws is None or ws is not self._workspace:
            return None
        if (not self._export_succeeded or self._ws_untrusted
                or ws.size_bytes() > _policy.limit("compile_workspace")):
            self._export_debug("workspace.dropped",
                               succeeded=self._export_succeeded,
                               bytes=ws.size_bytes())
            self._drop_workspace()
            return None
        ws.compiles += 1
        self._workspace_generation += 1
        generation = self._workspace_generation
        QTimer.singleShot(
            _WORKSPACE_IDLE_MS, self._x.page_view,
            lambda: self._expire_workspace(generation))
        return ws.folder

    def _expire_workspace(self, generation):
        """Drop the warm workspace when it has sat unused since the export
        that scheduled this check."""
        if (generation == self._workspace_generation
                and not self._export_active):
            self._export_debug("workspace.expired")
            self._drop_workspace()

    def _record_staged(self, name):
        """Record ``name``, just staged into the main folder, as an input of
        the warm workspace (when one is in use)."""
        if self._ws is not None:
            self._ws.record(name)

    def _stage_figure_file(self, pdf_path, fp):
        """Stage the figure PDF at ``pdf_path`` into the main folder under
        ``fp``'s name, recorded as a workspace input; returns the name."""
        name = self._fx.stage_pdf(pdf_path, self._main_workdir, fp)
        self._record_staged(name + ".pdf")
        return name

    def _derived_media(self, asset_hex, transform, dest, produce):
        """Write the derivative of the asset ``asset_hex`` under
        ``transform`` to ``dest`` -- from the artifact store when it holds
        it (image_derivative, keyed by the asset's content, the transform
        and _MEDIA_ENCODER), else by ``produce()`` (True when it wrote
        ``dest``), storing what it made.  True when ``dest`` holds the
        derivative."""
        store = self._fig_store
        if store is None:
            return produce()
        key = image_derivative_key(asset_hex, transform, _MEDIA_ENCODER)
        found = store.lookup_sync(key)
        if isinstance(found, ReadyArtifact):
            shutil.copyfile(found.path, dest)
            return True
        if isinstance(found, FailedArtifact):
            return False
        answer = store.reserve(key, request="export_media")
        if isinstance(answer, ExistingState):
            if answer.state == STATE_READY:
                shutil.copyfile(answer.artifact.path, dest)
                return True
            if answer.state == STATE_FAILED:
                return False
            return produce()
        try:
            made = produce()
        except BaseException:
            store.abandon(answer)
            raise
        if made:
            store.commit(answer, dest, producer_version=_MEDIA_ENCODER)
        else:
            store.fail(answer, DETERMINISTIC_INPUT,
                       "the image could not be transformed")
        return made

    def _prepare_compile_state(self, tex_source):
        """Before the main compile: prune the warm workspace to the inputs
        this compile uses and, when the export keeps its documents in the
        artifact store, name the compile's input state
        (compile_workspace.compile_state_key).  True when the store already
        holds the PDF of exactly that state -- it is saved instead, and the
        export is over."""
        passes = 2 if self._needs_two_passes else 1
        warm = self._ws is not None and self._ws.compiles > 0
        self._report = CompileReport(passes=passes, warm=warm)
        manifest = {}
        if self._ws is not None and self._workdir == self._ws.folder:
            needed = {name + ".pdf" for name in self._staged_figures.values()}
            needed.update(entry[0] for entry in self._staged_media.values())
            try:
                manifest = self._ws.prune(needed)
            except LookupError as ex:
                # The folder's state is not known exactly: compile in it,
                # but neither reuse nor store the result, and drop it.
                self._export_debug("workspace.unknown_state", error=str(ex))
                self._ws_untrusted = True
                self._state_key = None
                self._keyed_tex = None
                self._report.staged_inputs = len(needed)
                return False
        elif self._workdir is not None and self._workdir == self._main_workdir:
            # A folder this export staged into without a workspace: its
            # state is not recorded, so its compile is neither reused nor
            # stored.  (A fresh two-pass folder holds nothing: its manifest
            # is empty.)
            return False
        self._report.staged_inputs = len(manifest)
        self._report.staged_bytes = (self._ws.size_bytes()
                                     if self._ws is not None else 0)
        store = getattr(self._x, "artifact_store", None)
        if not self._incremental or store is None:
            return False
        try:
            identity = tex_identity.engine_identity(self._export_engine)
            lock = package_lock.lock(package_lock.requested_files(tex_source))
            key = compile_state_key(tex_source, identity, lock, manifest,
                                    passes, _EXPORT_PRODUCER)
        except Exception as ex:
            self._export_debug("state_key.failed", error=str(ex))
            return False
        self._report.engine_identity = identity.digest
        self._report.output_key = key.hex
        found = store.lookup_sync(key)
        if not isinstance(found, ReadyArtifact):
            self._state_key = key
            self._keyed_tex = tex_source
            return False
        self._export_debug("export.reused", key=key.short())
        saved = self._on_compile_success(found.path)
        self._export_succeeded = bool(saved)
        self._report.disposition = REUSED if saved else FAILED
        self._target_path = None
        self._end_export()
        return True

    def _store_export(self, pdf_path):
        """Commit the document PDF just compiled as the artifact of the
        export's compile state -- only when the compiled source is the one
        that state names (a source the failure-retry repair changed is not:
        what it injected is not in the key)."""
        key = self._state_key
        store = getattr(self._x, "artifact_store", None)
        self._state_key = None
        if (key is None or store is None
                or self._tex_source != self._keyed_tex):
            return
        answer = store.reserve(key, request="export")
        if isinstance(answer, ExistingState):
            return
        store.commit(answer, pdf_path, producer_version=_EXPORT_PRODUCER)

    def _log_report(self):
        """Record the export's compile report (debug trace and ledger)."""
        report = self._report
        self._report = None
        if report is None:
            return
        if report.disposition is None:
            report.disposition = COMPILED if self._export_succeeded else FAILED
        self._export_debug("compile.report", **report.as_dict())
        if _perf.ENABLED:
            _ledger.work(_LEDGER_EXPORT, int(report.elapsed_s * 1e9),
                         report.disposition, key=report.output_key)

    # -- export diagnostics (additive; in-app export path only) --------
    # On every in-app export attempt, dump the exact built .tex and a
    # stage-by-stage pipeline trace to a sanctioned per-user location, so a
    # failing export on the real document can be reproduced from the
    # captured artefacts.  Every write is best-effort (wrapped so a debug
    # I/O error can never affect the export).  The regression gate drives
    # _build_tex_source() directly -- never execute() with a real proxy and
    # file dialog -- so this does not fire there.
    #
    # Opt-in via MONOLITH_EXPORT_DEBUG, read once at class-definition time
    # (an env var is a launch-time choice, not a live one, so this mirrors
    # how the variable is actually used: set it before starting Monolith
    # for a debugging session, never toggled mid-run).  Default OFF: this
    # is a developer/support diagnostic aid, not a product feature, and
    # every private document a user exports must not silently gain a
    # second, unbounded, un-consented copy on disk by default.
    _EXPORT_DEBUG = bool(os.environ.get("MONOLITH_EXPORT_DEBUG"))
    _EXPORT_DEBUG_LOG = "export_debug.log"
    _EXPORT_DEBUG_TEX = "export_debug.tex"

    def _export_debug_dir(self):
        """The on-disk directory export-debug artifacts are written to when
        MONOLITH_EXPORT_DEBUG is set, resolved to the same OS user-cache
        location _figure_cache_dir() uses (LOCALAPPDATA on Windows,
        XDG_CACHE_HOME or ~/.cache elsewhere) and created.  Never the
        process's working directory, which is unpredictable for a launched
        desktop app and not a place private document content belongs.
        Falls back to a temp-dir location if the user-cache cannot be
        created, so a debug write can never itself raise for lack of a
        writable directory.  Each artifact is opened in "w" (log: "w" once
        per export, then "a" for that same attempt) or overwritten whole,
        so retention is inherently bounded to the latest attempt -- no
        separate rotation/deletion policy is needed."""
        base = (os.environ.get("LOCALAPPDATA")
                or os.environ.get("XDG_CACHE_HOME")
                or os.path.join(os.path.expanduser("~"), ".cache"))
        try:
            d = os.path.join(base, "MONOLITH", "export_debug")
            os.makedirs(d, exist_ok=True)
            return d
        except Exception:
            d = os.path.join(tempfile.gettempdir(), "monolith_export_debug")
            os.makedirs(d, exist_ok=True)
            return d

    def _export_debug_path(self, filename):
        """Full sanctioned path for one export-debug artifact.  Guarded so a
        directory-resolution failure degrades to the bare filename in the
        current working directory rather than raising past a caller that is
        itself already wrapped in a best-effort try/except -- keeping the
        historical (pre-fix) location only as a last-resort fallback, never
        the default."""
        try:
            return os.path.join(self._export_debug_dir(), filename)
        except Exception:
            return filename

    def _export_debug_reset(self):
        """Truncate the trace log at the start of an export and stamp a
        header, so the file reflects exactly the latest attempt."""
        if not self._EXPORT_DEBUG:
            return
        try:
            import datetime
            with open(self._export_debug_path(self._EXPORT_DEBUG_LOG),
                      "w", encoding="utf-8") as f:
                f.write("# MONOLITH export pipeline trace\n")
                f.write("# started %s\n" % datetime.datetime.now()
                        .isoformat(timespec="seconds"))
        except Exception:
            pass

    def _export_debug(self, stage, **fields):
        """Append one pipeline-stage line to the trace log.  Best-effort."""
        if not self._EXPORT_DEBUG:
            return
        try:
            import datetime
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            parts = " ".join("%s=%r" % (k, v) for k, v in fields.items())
            with open(self._export_debug_path(self._EXPORT_DEBUG_LOG),
                      "a", encoding="utf-8") as f:
                f.write("[%s] %-22s %s\n" % (ts, stage, parts))
        except Exception:
            pass

    def _export_debug_block(self, title, text):
        """Append a delimited multi-line block (e.g. the full compiler log)
        to the trace log.  Best-effort."""
        if not self._EXPORT_DEBUG:
            return
        try:
            payload = text if isinstance(text, str) else str(text)
            with open(self._export_debug_path(self._EXPORT_DEBUG_LOG),
                      "a", encoding="utf-8") as f:
                f.write("----- %s -----\n" % title)
                f.write(payload + "\n")
                f.write("----- end %s -----\n" % title)
        except Exception:
            pass

    def _export_debug_tex(self, tex_source):
        """Write the exact built .tex for the current export attempt.
        Best-effort: a debug I/O failure must not abort the export."""
        if not self._EXPORT_DEBUG:
            return
        try:
            payload = tex_source if isinstance(tex_source, str) else str(tex_source)
            with open(self._export_debug_path(self._EXPORT_DEBUG_TEX),
                      "w", encoding="utf-8") as f:
                f.write(payload)
        except Exception:
            pass

    # -- entry point ---------------------------------------------------

    def execute(self):
        if self._export_active:
            self._x.status("Export PDF: an export is already in progress")
            return
        if self._tex_build is not None:
            self._x.status("Export PDF: %s is building the LaTeX source"
                           % self._tex_build.title)
            return
        self._export_active = True
        self._bundle_blocks = {}
        self._export_debug_reset()
        self._export_debug("execute.enter")
        # One-shot guard for the WP-12.2/12.3 repair-on-failure retry: a failed
        # main compile may be emitter/preamble drift the definedness repairer
        # can fix, but it is attempted at most ONCE per export so a genuinely
        # broken document can never loop.  Reset here, at the single entry
        # point, so every export starts fresh regardless of which branch below
        # builds the source.
        self._repair_retried = False
        self._failed_result = None
        self._main_preamble = None
        self._ws = None
        self._ws_untrusted = False
        self._state_key = None
        self._keyed_tex = None
        self._report = None
        self._export_succeeded = False
        self._compile_started = None
        backend = self._compile_backend()
        if backend is None:
            self._export_debug("proxy.none")
            self._x.status("Export PDF: compiler unavailable")
            self._end_export()
            return
        self._backend = backend
        # The document check (THE DOCUMENT CHECK, at _begin_export_scan): the
        # export's scans of the whole document -- the engine it needs, its
        # Package Blocks, the images it places -- made before anything they
        # decide, a slice at a time in the window; the export goes on from
        # them (_export_scanned).
        self._export_scan = None
        self._begin_export_scan(self._export_scanned)

    def _export_scanned(self, scan, error):
        """The document check of the export under way ended
        (_begin_export_scan): go on with ``scan`` (_ExportScan) -- or end the
        export, when the check was cancelled (``scan`` None) or raised
        (``error``)."""
        if error is not None:
            self._export_debug("scan.failed", error=str(error))
            self._x.status("Export PDF: checking the document failed (%s)"
                           % (error,))
            self._end_export()
            return
        if scan is None:
            self._export_debug("scan.cancelled")
            self._x.status("Export PDF: cancelled")
            self._end_export()
            return
        if not self._export_active or self._backend is None:
            return
        self._export_scan = scan
        backend = self._backend

        # Stage C (2026-09-04): choose this export's engine up front, before
        # the availability check, so that check verifies the engine this
        # export will actually use.  _select_export_engine returns "pdflatex"
        # for every document at this stage, so is_available below is called
        # with "pdflatex" -- identical to the pre-Stage-C zero-argument call
        # -- and the whole path is byte-identical.  Set here, then re-set
        # (to the same value) alongside the other per-attempt state further
        # below; setting it here as well keeps the availability check honest
        # without depending on that later reset having run yet.  The engine
        # is the document check's (_select_export_engine_steps, which
        # answers "pdflatex" when its scans raise).
        self._export_engine = scan.engine

        # Engine missing -> offer the .tex fallback (graceful degrade,
        # not an architectural shortcut: the proxy still gates access).
        try:
            engine_ok = backend.available(self._export_engine)
        except Exception:
            engine_ok = False
        self._export_debug("is_available", engine_ok=engine_ok,
                           engine=self._export_engine)
        if not engine_ok:
            self._export_debug("engine.unavailable")
            # The fallback ends the export itself, once its save is done.
            self._fallback_save_tex(
                reason="%s not installed or not on PATH"
                       % self._export_engine)
            return

        # Ask the user where to save BEFORE compiling, so a cancelled
        # dialog doesn't waste a compile.
        try:
            target = self._choose_pdf_target()
        except Exception as ex:
            self._export_debug("dialog.failed", error=str(ex))
            self._x.status(f"Export PDF: dialog failed ({ex})")
            self._end_export()
            return
        if not target:
            self._export_debug("dialog.cancelled")
            self._x.status("Export PDF: cancelled")
            self._end_export()
            return
        if not target.lower().endswith(".pdf"):
            target += ".pdf"
        self._target_path = target
        self._export_debug("dialog.target", target=self._target_path)

        # Reset per-export externalisation state, then plan it.  Heavy figure
        # floats are compiled to their own PDFs FIRST, so the main compile
        # places each with \MonolithPDF and never re-typesets its dense
        # paths (which inline could exhaust pdflatex's memory and yield no PDF).
        # A document with no heavy figure leaves every field below untouched
        # and follows exactly the original single-/two-pass path.
        self._externalize_active = False
        self._staged_figures = {}
        self._page_footnote_areas = {}
        self._page_margin_notes = {}
        self._page_hyphens = {}
        self._citation_sets = {}
        self._citation_marks = {}
        self._page_citations = {}
        self._citation_engine = None
        self._staged_media = {}
        self._media_placeholders = 0
        self._main_workdir = None
        self._fig_cache = None
        # The artifact store, when the window has one, is where every
        # externalised compile and image derivative lives.
        self._fig_store = getattr(self._x, "artifact_store", None)
        self._fig_jobs = []
        self._fig_job_idx = 0
        self._fx = None
        self._fmt = None
        # The fingerprints of the Package Blocks being compiled: each one's
        # measured size is recorded as it stages, so the main layout sizes a
        # block in the text flow exactly as the canvas does.
        self._block_fps = set()
        try:
            self._plan_externalization()
        except Exception as ex:
            self._export_debug("externalize.plan_failed", error=str(ex))
            record_exception(
                "export_pdf", "plan_externalized_content", ex)
            self._x.status(
                "Export PDF: content preparation failed; no PDF was written")
            self._target_path = None
            self._end_export()
            return

        # Stage every inserted image's original bytes into the (possibly
        # figure-shared) compile working directory before the source is built,
        # so each media float's \includegraphics resolves and the main compile
        # runs in that directory.  A document with no media leaves
        # _main_workdir / _staged_media as figure planning set them, so its path
        # is byte-for-byte unchanged.
        self._stage_media_assets()

        # Cache-miss heavy figures must compile before the main source is built
        # (the build routes them to \MonolithPDF only once staged): run the
        # figure phase, which compiles each standalone through the SAME backend
        # and, when finished, builds and submits the main document.  With no
        # pending figure compiles (no heavy figures, or all already cached and
        # staged) the main document is built and submitted immediately.
        if self._externalize_active and self._fig_jobs:
            self._export_debug("externalize.figure_phase",
                               jobs=len(self._fig_jobs))
            self._start_figure_phase()
        else:
            self._submit_main_compile()

    def _choose_pdf_target(self):
        target, _ = QFileDialog.getSaveFileName(
            self._x.parent_window(), "Export PDF", "document.pdf",
            "PDF document (*.pdf);;All files (*.*)")
        return target

    def _compile_backend(self):
        """The compile backend for an export (monolith_qt.export_compile):
        over the window's build scheduler when it has one, else its compiler
        proxy, else None (no compiler) -- one per session for the same
        compiler, so a warm workspace it made stays valid."""
        scheduler = getattr(self._x, "build_scheduler", None)
        owner = scheduler if scheduler is not None else getattr(
            self._x, "compiler_proxy", None)
        if owner is None:
            return None
        backend = self._session_backend
        if backend is None or backend.owner is not owner:
            backend = (SchedulerCompileBackend(scheduler)
                       if scheduler is not None
                       else ProxyCompileBackend(owner))
            self._session_backend = backend
        return backend

    # -- main compile submit (shared by the no-figure path and the end of the
    #    figure phase) -------------------------------------------------------

    def _repaired_tex(self, tex, kind=None):
        """Route an emission through the WP-12.3 repairer on its way to the
        compiler.

        This is the ONLY registration point for the repairer on the export
        path, and it is deliberately placed where the source is PRODUCED
        rather than at each ``proxy.submit`` call: the main document is
        submitted from three places (first pass with and without a working
        directory, and the second pass via ``self._tex_source``), and
        repairing at the point of production makes all three consistent by
        construction instead of by remembering to patch each one.

        ``monolith_qt/diagnostics_controller.py`` submits on a DIFFERENT path
        and is deliberately NOT routed through here.  That path exists to show
        the user what is wrong with their source; repairing it first would
        hide the very errors it is there to find.

        The repairer is inert on every string the current emitter produces --
        measured across 73 corpus emissions and 1514 generated structure trees
        -- so this call returns the identical object on today's documents.  On
        a refusal it also returns the original, and the compiler produces its
        own diagnostic.  Nothing here can raise: a repairer that throws on the
        export path is a repairer that can lose a document.

        DOCUMENT KIND IS INERT BY CONSTRUCTION.  The main export string is
        entirely machine-generated: every glyph is emitted through
        ``escape_latex`` or a structure's ``to_latex()``, and a Package Block
        -- the only user-authored raw LaTeX in the model -- has no
        ``to_latex()`` at all (WP-PB-6): it is embedded as the
        ``\\MonolithPDF`` of its own separately-compiled PDF, so its raw
        source never reaches this string.  The repairer is therefore inert on
        a document emission (its measured contract: the identical object across
        the emitter corpus), yet running it still pays the structural pass --
        ``latex_validate`` tokenizes the WHOLE document, which on a large
        multi-page export is tens of seconds and a transient token graph large
        enough to exhaust memory, for a guaranteed no-op.  So a document
        emission is returned unchanged without invoking the repairer.  This is
        not a skipped repair -- there is provably nothing to repair here;
        user-authored raw LaTeX is still repaired where it truly lives, in each
        Package Block's own standalone compile.  The ``kind='figure'`` caller
        and the failure-retry ``_repair_with_probe`` path are unaffected.
        """
        if kind == "document":
            return tex
        try:
            from monolith_core import latex_repair as _repair_mod
            from monolith_core import repair_log as _repair_log
        except Exception:
            return tex
        try:
            log = _repair_log.session_log()
        except Exception:
            log = None
        try:
            result = _repair_mod.repair(tex, log=log, kind=kind)
        except Exception:
            return tex
        try:
            if result.repaired:
                self._export_debug("repair.applied",
                                   transforms=[t for t, _d in result.applied])
            elif result.refused:
                self._export_debug("repair.refused", reason=result.reason)
        except Exception:
            pass
        return result.text

    def _repair_preamble(self):
        """The real document preamble the failure-retry repair checks a
        FAILED export's source against -- the preamble the build of that
        source made (_main_preamble: built from the document as that
        source's own, never rebuilt here, where a long document's scans
        would hold the GUI thread) -- or None when there is none."""
        return self._main_preamble or None

    @staticmethod
    def _repair_with_probe(cancel_token, tex, preamble):
        """Attempt a definedness-driven repair of a FAILED export's source.

        Reached ONLY after a compile failure -- never on the happy path --
        so the definedness probe it runs (which compiles a small
        ``\\ifcsname`` batch) costs a successful export nothing.  It hands
        the repairer BOTH the built source and the real document preamble,
        which turns on the definedness / inject-package transform that
        ``_repaired_tex`` (structural-only, pre-submit) deliberately leaves
        off to keep every export fast.

        Runs OFF the GUI thread (the compile backend's ``call``): the probe
        runs pdflatex, which on the GUI thread froze the window for as long
        as it took.  It reads only its two strings, never the document.
        Returns the repairer's RepairResult, or None (a missing module, or
        any error).  Never raises: a repairer that throws on the export path
        can lose a document."""
        if cancel_token.cancelled:
            return None
        try:
            from monolith_core import latex_repair as _repair_mod
            from monolith_core import repair_log as _repair_log
            from monolith_core import latex_validate as _lv
        except Exception:
            return None
        try:
            log = _repair_log.session_log()
        except Exception:
            log = None
        try:
            def _compile(source, workdir):
                return _lv.default_pdflatex_compile(
                    source, workdir,
                    cancelled=lambda: cancel_token.cancelled)

            return _repair_mod.repair(
                tex, preamble=preamble,
                compile_fn=_compile,
                log=log, kind="document")
        except Exception:
            return None

    def _repaired_source(self, outcome):
        """The repaired source a failure-retry repair produced (back on the
        GUI thread), when a proof-carrying transform changed it -- an emitted
        macro the preamble did not define, now made defined by an injected
        ``\\usepackage`` -- else None (inert, a refusal, an error, or a
        refused job)."""
        if outcome is None or outcome.error is not None:
            return None
        result = outcome.value
        if result is None:
            return None
        try:
            if result.repaired:
                self._export_debug(
                    "repair.failure_retry.applied",
                    transforms=[t for t, _d in result.applied])
                return result.text
            if result.refused:
                self._export_debug("repair.failure_retry.refused",
                                   reason=result.reason)
        except Exception:
            pass
        return None

    def _mark_media_placeholder(self, operation):
        """Record and count one visible media-degradation outcome."""
        self._media_placeholders = getattr(
            self, "_media_placeholders", 0) + 1
        record_exception(
            "export_pdf", operation,
            RuntimeError("media content exported as a visible placeholder"))

    def _media_placeholder_suffix(self):
        count = getattr(self, "_media_placeholders", 0)
        if not count:
            return ""
        noun = "item" if count == 1 else "items"
        return (". %d media %s exported as visible placeholders; details "
                "were recorded" % (count, noun))

    def _stage_media_assets(self):
        """Copy every inserted image's ORIGINAL bytes into the compile working
        directory, so the main pass can ``\\includegraphics`` each media float
        from source-quality bytes.  The copy is written by
        ``media_export.stage_media_bytes``, which resets any Exif Orientation in
        the staged file to 1 (the compressed image data is untouched), so the
        orientation each placement records is applied by its LaTeX body alone
        and never a second time by the engine or a PDF viewer.  A format
        pdflatex cannot place (WebP, TIFF, BMP -- ``media_export.
        needs_transcode``) is staged instead as a lossless PNG of its decoded
        stored raster (:meth:`_stage_media_transcode`), so the same orientation
        transform applies, and a multi-page TIFF stages each placed page as
        its own PNG; an SVG is drawn into a VECTOR PDF
        (:meth:`_stage_media_svg`) after ``svg_probe.validate_svg`` accepts
        it; a PDF is copied whole once its placed page is confirmed by the core
        probe, and each placement names its page with graphicx ``page=``. A
        PNG or JPEG whose embedded profile is not sRGB, or a CMYK JPEG, is staged
        as a lossless PNG of its sRGB rendition instead of its bytes -- the
        colour policy of ``media_color``, which the canvas shares -- because the
        engines would drop its profile or place it as viewer-dependent
        DeviceCMYK; every transcode above converts the same way. An asset that
        cannot be decoded, validated or reached is left unstaged and placed as
        the reserved frame.

        Media floats have no inline LaTeX and, unlike heavy figures, need no
        sub-compile -- only their content-addressed bytes copied into the
        directory the main compile runs in.  This mirrors the heavy-figure
        staging discipline: the presence of stageable media forces a controlled
        working directory -- reusing the one figure externalisation already
        allocated, or allocating the compiler's own workdir when there are no
        heavy figures -- which ``_submit_main_compile`` then runs the main pass
        in via ``self._main_workdir``.  Each asset is staged once under a
        content-addressed name, so repeated placements of one image share a
        single file.

        Fully guarded: any failure leaves that asset unstaged, and the overlay
        places a visible reserved frame for it rather than a broken
        ``\\includegraphics`` -- the same skip-bad-float fail-safe the figure
        path uses, made non-silent by an export diagnostic.  A document with no
        media returns immediately, so its export is byte-for-byte unchanged.
        """
        try:
            doc = self._x.document
        except Exception as ex:
            record_exception("export_pdf", "collect_media_document", ex)
            return
        # Collect the unique assets referenced by media floats, each with the
        # source format the manifest recorded (the extension the staged file
        # must carry).  Deduplicated by the asset's content id.
        try:
            manifest = doc.asset_manifest
        except Exception:
            manifest = None
        needed = {}
        try:
            for image in self._scanned_placed_images(doc):
                aid = getattr(image, "asset_id", None)
                if aid is None:
                    continue
                try:
                    aid.hex
                except Exception:
                    continue
                key = self._media_stage_key(image)
                if key in needed:
                    continue
                src_fmt = None
                if manifest is not None:
                    try:
                        asset = manifest.get(aid)
                    except Exception:
                        asset = None
                    if asset is not None:
                        src_fmt = getattr(asset, "source_format", None)
                needed[key] = (aid, src_fmt,
                               getattr(image, "source_orientation", 1))
        except Exception as ex:
            self._export_debug("media.collect_failed", error=str(ex))
            record_exception("export_pdf", "collect_media_assets", ex)
            return
        if not needed:
            return
        # Ensure a controlled working directory: reuse the one figure
        # externalisation already allocated, else allocate the compiler's own
        # (a bare tempdir is rejected by submit() -- only create_workdir()'s
        # shape is accepted, the same rule the figure phase follows).
        backend = self._backend
        if self._main_workdir is None:
            if backend is None:
                self._export_debug("media.no_proxy")
                record_exception(
                    "export_pdf", "stage_media_assets",
                    RuntimeError("media compile backend unavailable"))
                return
            try:
                self._main_workdir = self._acquire_main_workdir()
            except Exception as ex:
                self._export_debug("media.workdir_failed", error=str(ex))
                record_exception(
                    "export_pdf", "acquire_media_workdir", ex)
                self._main_workdir = None
                return
        repo = getattr(self._x, "asset_repository", None)
        if repo is None:
            self._export_debug("media.no_repository")
            record_exception(
                "export_pdf", "stage_media_assets",
                RuntimeError("media asset repository unavailable"))
            return
        staged_names = set()
        # Each PDF's page sizes, by asset: measured once, from the one read
        # of its bytes, however many of its pages the document places.
        pdf_pages = {}
        ws = self._ws
        for key, (aid, src_fmt, orientation) in needed.items():
            hexid, page, crop = key
            # A warm workspace that already staged this placement keeps it:
            # its staged file is still intact, and what it was staged from
            # (the asset's content, its format, page, crop and orientation)
            # is this key -- nothing is read, decoded or written again.
            entry_key = ("media", key, src_fmt, orientation)
            try:
                reused = ws.entry(entry_key) if ws is not None else None
            except Exception as ex:
                # The stage itself can still be rebuilt, but the workspace's
                # manifest is no longer trustworthy for reuse or storage.
                self._ws_untrusted = True
                reused = None
                self._export_debug(
                    "media.workspace_entry_failed", asset=hexid[:12],
                    error=str(ex))
                record_exception(
                    "export_pdf", "read_media_workspace_entry", ex)
            if reused is not None:
                staged_names.add(reused[0])
                self._staged_media[key] = reused
                continue
            try:
                name = media_export.staged_media_name(
                    hexid, src_fmt, page, crop)
                pdf_page = media_export.latex_page(src_fmt, page)
            except Exception as ex:
                self._export_debug(
                    "media.stage_plan_failed", asset=hexid[:12],
                    error=str(ex))
                record_exception("export_pdf", "plan_media_stage", ex)
                continue
            if name is None:
                self._export_debug("media.unsupported_format",
                                   asset=hexid[:12], fmt=src_fmt)
                continue
            dest = os.path.join(self._main_workdir, name)
            viewport = None
            blob = []

            def data(aid=aid, blob=blob):
                """The asset's bytes, read once, when first needed."""
                if not blob:
                    with repo.open_blob(aid) as src:
                        blob.append(src.read())
                return blob[0]

            try:
                extension = media_export.transcode_extension(src_fmt)
                if crop is not None and media_export.crop_is_staged(src_fmt):
                    if src_fmt == SVG_MIME:
                        staged = self._derived_media(
                            hexid, {"op": "svg_pdf", "crop": list(crop)},
                            dest,
                            lambda d=dest, c=crop: self._stage_media_svg(
                                data(), d, c))
                    else:
                        region = stored_crop_rect(crop, orientation)
                        staged = self._derived_media(
                            hexid, {"op": "png", "page": page,
                                    "region": list(region)},
                            dest,
                            lambda d=dest, r=region: self._stage_media_transcode(
                                data(), d, page, r))
                elif extension == "png":
                    staged = self._derived_media(
                        hexid, {"op": "png", "page": page, "region": None},
                        dest,
                        lambda d=dest: self._stage_media_transcode(
                            data(), d, page))
                elif extension == "pdf":
                    staged = self._derived_media(
                        hexid, {"op": "svg_pdf", "crop": None}, dest,
                        lambda d=dest: self._stage_media_svg(data(), d))
                elif (media_export.is_raster_copy(src_fmt)
                        and self._needs_srgb_rendition(data())):
                    # Shown on the canvas as its sRGB rendition, so staged as
                    # the same rendition rather than bytes whose profile the
                    # engines would drop.
                    name = media_export.staged_media_name(
                        hexid, src_fmt, page, crop, srgb_rendition=True)
                    dest = os.path.join(self._main_workdir, name)
                    staged = self._derived_media(
                        hexid, {"op": "png", "page": page, "region": None},
                        dest,
                        lambda d=dest: self._stage_media_transcode(
                            data(), d, page))
                else:
                    staged = True
                    if pdf_page is not None:
                        if hexid not in pdf_pages:
                            pdf_pages[hexid] = self._pdf_page_sizes(data())
                        size = self._pdf_page_size(pdf_pages[hexid],
                                                   pdf_page)
                        staged = size is not None
                        if staged and crop is not None:
                            viewport = media_export.pdf_viewport(crop, *size)
                    if staged and name not in staged_names:
                        with open(dest, "wb") as out:
                            media_export.stage_media_bytes(
                                io.BytesIO(data()), out)
                if not staged:
                    self._export_debug("media.transcode_failed",
                                       asset=hexid[:12], fmt=src_fmt)
                    continue
            except KeyError:
                self._export_debug("media.bytes_missing", asset=hexid[:12])
                continue
            except OSError as ex:
                self._export_debug("media.stage_failed",
                                   asset=hexid[:12], error=str(ex))
                continue
            except Exception as ex:
                # Decoder, conversion, cache and format helpers are extension
                # boundaries.  A fault in one asset must not escape this GUI
                # callback and strand the export in its active state.  Leaving
                # the entry unstaged deliberately routes that placement to the
                # durable, user-visible placeholder during source emission.
                self._export_debug(
                    "media.stage_failed", asset=hexid[:12], error=str(ex))
                record_exception("export_pdf", "stage_media_asset", ex)
                continue
            staged_entry = (name, pdf_page, viewport)
            try:
                if name not in staged_names:
                    self._record_staged(name)
                if ws is not None:
                    ws.remember(entry_key, staged_entry, (name,))
            except Exception as ex:
                # The file is usable by this compile, but it cannot safely
                # participate in warm-workspace reuse after bookkeeping fails.
                self._ws_untrusted = True
                self._export_debug(
                    "media.workspace_record_failed", asset=hexid[:12],
                    error=str(ex))
                record_exception(
                    "export_pdf", "record_media_workspace_entry", ex)
            staged_names.add(name)
            self._staged_media[(hexid, page, crop)] = staged_entry


    @classmethod
    def _doc_places_images(cls, doc):
        """_doc_places_images_steps run to its end: its answer, at once."""
        return drive(cls._doc_places_images_steps(doc))

    @classmethod
    def _doc_places_images_steps(cls, doc):
        """True iff the document places at least one image, floating or inline
        (:meth:`_placed_images`) -- the images whose ``\\includegraphics``
        needs graphicx.  A step generator (monolith_core.resumable) whose
        value is that answer, pausing before every page (its images
        enumerated by _page_placed_images, in _placed_images' order)."""
        for page in getattr(doc, "pages", []) or []:
            yield
            if next(iter(cls._page_placed_images(page)),
                    None) is not None:
                return True
        return False

    @classmethod
    def _doc_flows_block_pictures_steps(cls, doc):
        """True iff a LaTeX block standing in the text flow of some page
        places a picture -- its staged PDF through ``\\MonolithPDF``, which
        the preamble defines with graphicx -- as its emission
        (:meth:`_inline_block_latex`) decides: every in-flow block but an
        inline one that sets nothing (:meth:`_inline_block_sets_nothing`),
        read from the same box (:meth:`_inline_block_box`).  A block whose
        box cannot be read counts as placing one: graphicx loaded for a block
        that then places none costs nothing, graphicx missing for one that
        does stops the compile at its ``\\MonolithPDF``.  Blocks on the
        float layer are not asked: every float already loads graphicx.  A
        step generator (monolith_core.resumable) whose value is that answer,
        pausing before every page.  An unreadable block box conservatively
        forces graphicx; failures enumerating the document propagate."""
        for page in getattr(doc, "pages", []) or []:
            yield
            for g in getattr(page, "glyphs", []) or []:
                if not isinstance(g, LatexBlockContainer):
                    continue
                try:
                    _size_pt, w_pt, h_pt, _depth_pt = (
                        cls._inline_block_box(g, doc))
                except Exception:
                    return True
                if not cls._inline_block_sets_nothing(g.structure,
                                                      w_pt, h_pt):
                    return True
        return False

    @staticmethod
    def _placed_images(doc):
        """Every ``ImageObject`` the document places, in document order: for
        each page, the page of a source document it prints (a fixed or
        background ``Page.source``, as the image that places it -- see
        :meth:`_source_page_image`; a reference page is never printed), its
        media floats, then the inline images in its text flow -- the one
        definition of "the images this export must stage", whichever way each
        image is placed.  Page by page, in order (_page_placed_images)."""
        for page in getattr(doc, "pages", []) or []:
            yield from ExportPdfCommand._page_placed_images(page)

    @staticmethod
    def _placed_images_steps(doc):
        """:meth:`_placed_images` as a step generator (monolith_core.
        resumable) whose value is the list of them, in the same order,
        pausing before every page."""
        images = []
        for page in getattr(doc, "pages", []) or []:
            yield
            images.extend(ExportPdfCommand._page_placed_images(page))
        return images

    def _scanned_placed_images(self, doc):
        """The images ``doc`` places (:meth:`_placed_images`): the document
        check's list while ``doc`` is the revision it checked, else
        enumerated now.  What the check's enumeration raised is raised again
        here, where an enumeration now would raise it."""
        scan = self._export_scan
        if scan is None or scan.revision != doc.revision:
            return self._placed_images(doc)
        if isinstance(scan.images, Exception):
            raise scan.images
        return iter(scan.images)

    @staticmethod
    def _page_placed_images(page):
        """Every ``ImageObject`` ``page`` places, in order: the page of a
        source document it prints, its media floats', then its inline
        images (see _placed_images)."""
        source = getattr(page, "source", None)
        if source is not None and source.prints:
            yield ExportPdfCommand._source_page_image(source)
        for fo in getattr(page, "floats", []) or []:
            content = getattr(fo, "content", None)
            if isinstance(content, MediaContainer):
                image = getattr(
                    getattr(content, "structure", None), "image", None)
                if image is not None:
                    yield image
        for glyph in getattr(page, "glyphs", []) or []:
            if isinstance(glyph, MediaContainer):
                image = getattr(
                    getattr(glyph, "structure", None), "image", None)
                if image is not None:
                    yield image

    @staticmethod
    def _source_page_image(source):
        """The ``ImageObject`` a printed source page is staged and placed as:
        page ``source.page`` of its asset at its displayed size, upright and
        uncropped -- so it is staged exactly as any placed PDF page is (copied
        once, its page confirmed by the core probe, else the reserved
        frame)."""
        return ImageObject(asset_id=source.asset_id, width_pt=source.width_pt,
                           height_pt=source.height_pt, source_page=source.page)

    def _page_source_overlay_latex(self, page, page_w_pt, page_h_pt):
        """The shipout BACKGROUND overlay that prints ``page``'s source page
        (``Page.source``) beneath everything on it, or ``""`` when it prints
        none (no source, or a reference page, which is never exported).

        The page is placed at the box ``SourcePage.box_on`` gives on the
        document's page size -- the rule the canvas paints by -- as the
        staged file's ``\\includegraphics`` (``media_export.
        media_float_latex``) centred in that box by the float overlay's own
        node (``float_layer.float_export_node``), in the same lower-left, y-up
        TeX-point frame; an unstaged page places the reserved frame instead,
        never nothing. A fixed page also takes an empty page style: it holds
        nothing of the document's own, its page number included (it is still
        counted), as pdfpages includes a page. The starred
        ``\\AddToShipoutPictureBG*`` binds to the
        page under construction when registered, so it is registered before
        any of the page's body, like the foreground overlay; eso-pic runs the
        every-page hooks (the document border) before it, and the page's own
        text and floats are set above it -- the canvas's order."""
        source = getattr(page, "source", None)
        if source is None or not source.prints:
            return ""
        from monolith_core.float_layer import float_export_node
        x_pt, y_pt, w_pt, h_pt, _scale = source.box_on(page_w_pt, page_h_pt)
        _F = self._PS_PT_TO_TEX_PT
        entry = self._staged_media.get(
            self._media_stage_key(self._source_page_image(source)))
        if entry is not None:
            name, latex_page, viewport = entry
            body = media_export.media_float_latex(
                name, w_pt * _F, h_pt * _F, 1, page=latex_page,
                viewport=viewport)
        else:
            self._export_debug("media.placeholder")
            self._mark_media_placeholder("source_page_placeholder")
            body = media_export.media_placeholder_latex(w_pt * _F, h_pt * _F)
        node = float_export_node(body, x_pt * _F, y_pt * _F, w_pt * _F,
                                 h_pt * _F, 0.0, page_h_pt * _F)
        # A fixed page is its source page and holds nothing of the document's
        # own -- no page number either (its page style is empty, as pdfpages
        # includes a page); the page is still counted. A background or
        # reference page is a page of the document and keeps its page style.
        style = "" if source.holds_content else "\\thispagestyle{empty}\n"
        return (
            "\n\\AddToShipoutPictureBG*{%\n"
            "  \\AtPageLowerLeft{%\n"
            "    \\begin{tikzpicture}[x=1pt,y=1pt,overlay]\n"
            + node
            + "    \\end{tikzpicture}}}\n"
            + style
        )

    @staticmethod
    def _media_stage_key(image):
        """The staging key of a placed image: its asset, its page (1 when the
        format has none) and its crop -- ``None`` for the whole image -- since
        each distinct (asset, page, crop) may stage its own file."""
        crop = getattr(image, "crop_rect", None)
        if media_export.is_identity_crop(crop):
            crop = None
        else:
            crop = tuple(float(c) for c in crop)
        return (image.asset_id.hex, getattr(image, "source_page", None) or 1,
                crop)

    @staticmethod
    def _pdf_page_sizes(data):
        """Every page's displayed size of the PDF ``data`` (``image_probe.
        probe_pdf_pages``: per page ``(width_pt, height_pt)`` or why it is
        not accepted), or None when the core PDF probe refuses the file."""
        try:
            return probe_pdf_pages(data)
        except (ImageProbeError, ImportLimitError, ValueError):
            return None

    @staticmethod
    def _pdf_page_size(sizes, page):
        """The displayed size ``(width_pt, height_pt)`` of page ``page`` --
        the frame a graphicx ``viewport`` is measured in -- from a PDF's
        :meth:`_pdf_page_sizes`, or None when the probe refused the file or
        the page, or the file has no such page. Checked before a PDF is
        placed, since an asset from a project package never passed intake,
        and an absent page would fail the compile instead of placing the
        reserved frame."""
        if sizes is None or not 1 <= page <= len(sizes):
            return None
        entry = sizes[page - 1]
        return None if isinstance(entry, str) else entry

    @staticmethod
    def _stage_media_svg(data, dest, crop=None):
        """Draw the SVG ``data`` into a VECTOR PDF at ``dest`` whose single
        page is the drawing's intrinsic size in points -- or, with a ``crop``
        (normalized ``(x, y, w, h)``), only that region of the drawing at that
        fraction of the size, through the renderer's view box -- returning
        True on success. ``svg_probe.validate_svg`` must accept the bytes
        first -- Qt's renderer would otherwise load local files an SVG names --
        and a document Qt cannot parse is refused too; either way nothing
        usable is written and the placement falls back to the reserved
        frame."""
        try:
            width_pt, height_pt = validate_svg(bytes(data))
        except (SvgRejected, ImportLimitError):
            return False
        renderer = QSvgRenderer(QByteArray(bytes(data)))
        if not renderer.isValid():
            return False
        if crop is not None:
            cx, cy, cw, ch = (float(c) for c in crop)
            box = renderer.viewBoxF()
            renderer.setViewBox(QRectF(
                box.x() + cx * box.width(), box.y() + cy * box.height(),
                cw * box.width(), ch * box.height()))
            width_pt *= cw
            height_pt *= ch
        writer = QPdfWriter(dest)
        writer.setResolution(72)
        writer.setPageSize(QPageSize(QSizeF(width_pt, height_pt),
                                     QPageSize.Unit.Point))
        writer.setPageMargins(QMarginsF(0, 0, 0, 0))
        painter = QPainter(writer)
        try:
            renderer.render(painter, QRectF(0, 0, width_pt, height_pt))
        finally:
            painter.end()
        del painter
        del writer
        return os.path.getsize(dest) > 0

    @staticmethod
    def _needs_srgb_rendition(data):
        """True iff the raster ``data`` must be staged as its sRGB rendition
        (``media_color.needs_srgb_rendition``) rather than as a byte copy. The
        question concerns only the embedded colour space and pixel format,
        which a decode at a tiny scaled size already carries, so the full image
        is not decoded here. Bytes that cannot be decoded answer False and keep
        today's byte copy."""
        buffer = QBuffer()
        buffer.setData(QByteArray(bytes(data)))
        if not buffer.open(QBuffer.OpenModeFlag.ReadOnly):
            return False
        reader = QImageReader(buffer)
        try:
            reader.setAutoTransform(False)
            reader.setScaledSize(QSize(8, 8))
            image = reader.read()
        finally:
            # Released before the buffer closes, as in _stage_media_transcode.
            del reader
            buffer.close()
        return (not image.isNull()) and needs_srgb_rendition(image)

    @staticmethod
    def _stage_media_transcode(data, dest, page=1, region=None):
        """Write a lossless PNG of the stored raster ``data`` decodes to at
        ``dest``, returning True on success. The decoder's own orientation
        handling is off -- exactly as the canvas decodes (``media_render_cache``)
        -- so the placement's recorded orientation is applied by its LaTeX body
        alone; ``page`` (1-based) selects the page of a multi-page TIFF, the page
        it was placed as, and ``region`` -- a normalized ``(x, y, w, h)`` of the
        STORED raster (``media_model.stored_crop_rect`` of the upright crop) --
        keeps only that part, at full source resolution. The pixels are first
        converted to sRGB by ``media_color.to_srgb`` -- the canvas's colour
        policy -- so the staged PNG shows what the canvas shows. Returns False,
        writing nothing usable, when the bytes cannot be decoded or converted
        or the page cannot be reached."""
        buffer = QBuffer()
        buffer.setData(QByteArray(bytes(data)))
        if not buffer.open(QBuffer.OpenModeFlag.ReadOnly):
            return False
        reader = QImageReader(buffer)
        try:
            reader.setAutoTransform(False)
            if page > 1 and not reader.jumpToImage(page - 1):
                image = None
            else:
                image = reader.read()
        finally:
            # The reader is released BEFORE the buffer closes: Qt's TIFF handler
            # closes through its device when the reader is destroyed, so a
            # buffer closed or freed first crashes the process.
            del reader
            buffer.close()
        if image is None or image.isNull():
            return False
        image = to_srgb(image)
        if image is None:
            return False
        if region is not None:
            width, height = image.width(), image.height()
            rx, ry, rw, rh = region
            left = max(0, min(width - 1, int(round(rx * width))))
            top = max(0, min(height - 1, int(round(ry * height))))
            image = image.copy(QRect(
                left, top,
                max(1, min(width - left, int(round(rw * width)))),
                max(1, min(height - top, int(round(rh * height))))))
            if image.isNull():
                return False
        return bool(image.save(dest, "PNG"))

    def _submit_main_compile(self):
        """Build the main document's LaTeX -- now that any externalised figures
        are staged and the emission hooks (self._staged_figures /
        self._externalize_active) are set -- and submit it through the
        compile backend, whose result reaches _on_main_result.

        This is the original single-/two-pass submit path, factored out so it
        is shared by a no-figure export and the tail of the figure phase.  For
        a document with no heavy figure (self._main_workdir is None) its
        behaviour is identical to the pre-externalisation code: a
        citation-free document compiles once with no working_dir; a cited
        document opens one shared workdir for its two passes.

        The source is built by _begin_tex_build -- in the window a slice at
        a time under its progress dialog, whose modality keeps the document
        one snapshot while it is built and whose Cancel ends the build
        before any compile is submitted -- and submitted by _main_tex_built
        once it is.
        """
        backend = self._backend
        if backend is None:
            self._export_debug("main.proxy_vanished")
            self._x.status("Export PDF: compiler unavailable")
            self._end_export()
            return
        self._begin_tex_build("Export PDF", "Exporting PDF",
                              self._main_tex_built, progress_dialog=True)

    def _main_tex_built(self, tex_source, error):
        """The main document's LaTeX source was built (_submit_main_compile):
        submit it through the compile backend -- or end the export, when the
        build was cancelled (``tex_source`` None) or raised (``error``)."""
        if error is not None:
            self._export_debug("build.failed", error=str(error))
            self._x.status("Export PDF: building the LaTeX source failed "
                           "(%s)" % (error,))
            self._end_export()
            return
        if tex_source is None:
            self._export_debug("build.cancelled")
            self._x.status("Export PDF: cancelled")
            self._end_export()
            return
        backend = self._backend
        if backend is None:
            self._export_debug("main.proxy_vanished")
            self._x.status("Export PDF: compiler unavailable")
            self._end_export()
            return
        self._export_debug_tex(tex_source)
        self._export_debug("tex.built",
                           chars=(len(tex_source) if tex_source else 0))

        # Two-pass setup (C3.2): an export that emitted any vertically-
        # anchored float (self._export_used_anchors, set while building the
        # source) runs two pdflatex runs in ONE shared workdir, because the
        # float's pic cs: lookup is unresolved on the first run and settles
        # from the .aux on the second.  A citation needs no second run: it is
        # written as the characters the canvas sets for it
        # (_citation_latex), and the reference list is the document's own
        # blocks.  A document with neither keeps the single-pass path.
        needs_two = bool(getattr(self, "_export_used_anchors", False))
        # A cross-reference (\eqref) resolves against its equation's \label only
        # on the SECOND pass, so a document containing any EquationRefGlyph must
        # compile twice -- otherwise the reference prints as "??".  A document
        # with no reference keeps the single-pass path untouched.  Whether the
        # source holds one is a fact the build recorded of the source it made
        # (_export_has_equation_ref), so it is the submitted source's answer.
        if not needs_two and self._export_has_equation_ref:
            needs_two = True
        # The preamble of the source submitted: what the failure-retry
        # repair checks a failed compile of it against (_repair_preamble).
        self._main_preamble = self._export_preamble
        tex_source = self._repaired_tex(tex_source, kind="document")
        self._tex_source = tex_source
        self._needs_two_passes = needs_two
        self._pass = 1
        # When externalising, the main compile MUST run in the working
        # directory that holds the staged figure PDFs, so \MonolithPDF
        # resolves them; that same directory also serves the citation two-pass.
        # Otherwise the workdir is created only for a citation two-pass, exactly
        # as before.
        if self._main_workdir is not None:
            self._workdir = self._main_workdir
        else:
            self._workdir = None
        self._export_debug("citations", needs_two=self._needs_two_passes)
        if needs_two and self._workdir is None:
            try:
                # Finding EXT-01 (2026-09-04 audit): a bare tempfile.mkdtemp()
                # here produces a directory outside the compiler's own
                # _work_root, which submit() below unconditionally rejects
                # with ValueError.  create_workdir() is the compiler's own
                # allocator -- the only directory shape submit() accepts.
                self._workdir = backend.create_workdir()
            except Exception as ex:
                # A required second pass is semantic, not an optimisation:
                # anchored floats and equation references are unresolved after
                # pass one.  Never turn a workdir allocation fault into a
                # superficially successful PDF containing ``??`` or stale
                # positions.
                self._export_debug(
                    "two_pass.workdir_failed", error=str(ex))
                record_exception(
                    "export_pdf", "acquire_two_pass_workdir", ex)
                self._workdir = None
                self._x.status(
                    "Export PDF: content preparation failed; no PDF was written")
                self._target_path = None
                self._end_export()
                return

        if self._prepare_compile_state(tex_source):
            return      # the store held this exact state's PDF: saved

        try:
            self._compile_main(tex_source)
        except Exception as ex:
            self._export_debug("submit.failed", error=str(ex))
            self._x.status(f"Export PDF: submit failed ({ex})")
            self._end_export()
            return

        self._export_debug("submitted",
                           two_pass=self._needs_two_passes,
                           workdir=self._workdir)
        self._x.status("Export PDF: compiling...")

    def _compile_main(self, tex_source):
        """Compile the main document ``tex_source`` -- in self._workdir
        when the export has one, else in a fresh folder -- under the
        export's engine; its result reaches _on_main_result.  Raises what
        the backend's compile raises."""
        if self._compile_started is None:
            self._compile_started = time.monotonic()
        self._backend.compile(tex_source, self._workdir, self._export_engine,
                              self.TIMEOUT_MS / 1000.0, self._on_main_result)

    # -- figure externalisation (Increment B) --------------------------------

    def _figure_cache_dir(self):
        """The on-disk directory where compiled figure PDFs are cached.

        Delegates to monolith_core.figure_export.default_figure_cache_dir --
        the single source of truth for this path policy, shared with the
        canvas block cache so the two provably use ONE store.  Injected into
        FigureCache so that class makes no path-policy decision.
        """
        from monolith_core.figure_export import default_figure_cache_dir
        return default_figure_cache_dir()

    def _plan_externalization(self):
        """Scan the document's figure floats; for every HEAVY one (its resized
        LaTeX is dense enough to risk the inline compile's memory) arrange to
        compile it to its own PDF.  Already-cached figures are staged into the
        main working directory immediately; cache misses become standalone
        compile jobs for the figure phase.

        Sets self._externalize_active and self._staged_figures so the emission
        routes a heavy figure to \\MonolithPDF (staged) or skips it
        (compile pending or failed).  A document with no heavy figure returns
        with externalisation inactive and every field untouched, so its export
        is byte-for-byte the original path.  Deduplicates by fingerprint, so an
        identical figure repeated on several pages is compiled once.

        Each figure's box is clamped through Document.contain_float and
        analysed exactly as the emission does, so the fingerprints computed
        here match the ones the emission looks up (the clamp is deterministic
        and idempotent), and a staged figure is reliably found at emit time.
        """
        from monolith_core import figure_export as _fx
        self._fx = _fx
        doc = self._x.document
        if doc is None:
            raise RuntimeError("export document is unavailable")
        pages = list(doc.pages)

        plans = {}
        for page in pages:
            floats = getattr(page, "floats", None) or []
            for fo in floats:
                content = getattr(fo, "content", None)
                if not isinstance(content, FigureContainer):
                    continue
                struct = getattr(content, "structure", None)
                if struct is None or not hasattr(struct, "resized"):
                    continue
                cfo = fo
                if hasattr(doc, "contain_float"):
                    cfo = doc.contain_float(fo)
                try:
                    # UNIT FIX (F3 geometry): analyse/resize the figure to the
                    # box scaled by _PS_PT_TO_TEX_PT.  standalone_tex sizes the
                    # staged figure's page with geometry in TeX pt
                    # (paperwidth=...pt), so a box scaled by 72.27/72 makes the
                    # staged PDF's natural size the figure's true PostScript-pt
                    # physical size (w*72.27/72 read at 1/72.27 in == w at
                    # 1/72 in).  It also keeps this fingerprint equal to the one
                    # the overlay emit computes from the SAME scaled box, so the
                    # staged-PDF lookup there still matches (no heavy float is
                    # dropped).
                    #
                    # P6-N-07 (audit fix): font_metrics is passed so any
                    # embedded equation is remeasured before to_latex() runs,
                    # rather than depending on whether the figure happened to
                    # be drawn on-screen first.
                    _F = self._PS_PT_TO_TEX_PT
                    from monolith_qt.qt_metrics import QtFontMetrics
                    plan = _fx.analyze_figure(
                        struct, float(cfo.w_pt) * _F, float(cfo.h_pt) * _F,
                        font_metrics=QtFontMetrics())
                except Exception as exc:
                    raise RuntimeError(
                        "figure externalization analysis failed") from exc
                if plan.heavy and plan.fingerprint:
                    plans.setdefault(plan.fingerprint, plan)

        # WP-PB-6: every Package Block is ALWAYS externalised (opaque by
        # contract), so their presence activates externalisation even when no
        # heavy figure does.  Deduplicated by fingerprint like the figures.
        blocks = self._scanned_latex_blocks(doc)

        if not plans and not blocks:
            return  # no heavy figures and no blocks -> existing inline path

        self._externalize_active = True
        # The artifact store, when the window has one, is where every
        # externalised compile lives (named as the canvas names it); without
        # one, the shared figure cache.
        store = self._fig_store
        if store is None:
            self._fig_cache = _fx.FigureCache(self._figure_cache_dir())
        # WP-PB-13.3: a READ-ONLY format manager over the shared on-disk format
        # cache (default_format_cache_dir -- the same directory the canvas
        # render cache builds into). start_worker=False and no note_compile, so
        # it NEVER builds a format here; it only selects one the canvas already
        # built -- keyed as the canvas keys it (under pdflatex's identity when
        # the canvas's blocks are artifacts, monolith_qt.block_artifacts).
        # Guarded: a construction failure leaves self._fmt None, so the block
        # loop below simply compiles plain (no acceleration, no crash).
        try:
            self._fmt = FormatManager(
                start_worker=False,
                identity=(pdflatex_format_identity if store is not None
                          else None))
        except Exception:
            self._fmt = None
        # Finding EXT-01 (2026-09-04 audit): every workdir a compile runs in
        # (this shared staging directory, and each per-figure/per-block job
        # directory the figure phase makes) must come from the compiler's own
        # create_workdir() -- submit() rejects anything else with ValueError.
        self._main_workdir = self._acquire_main_workdir()

        # The standalone figure document loads the SAME package set the main
        # preamble does, so a figure that would compile inline compiles here.
        # Stage C (2026-09-04): deliberately no engine argument -- figure
        # sub-compiles always run under pdflatex (see _submit_figure_job),
        # so this always gets the pdflatex-flavored (amsmath,amssymb) block,
        # regardless of what engine the main document uses.
        package_block, _border = self._preamble_extras(doc)

        for fp, plan in plans.items():
            if store is None:
                try:
                    with self._fig_cache.use(fp) as cached_path:
                        if cached_path is not None:
                            name = self._stage_figure_file(cached_path, fp)
                            self._staged_figures[fp] = name
                            continue
                except Exception:
                    pass  # cached copy unusable -> fall through and recompile
            try:
                tex = self._repaired_tex(_fx.standalone_tex(plan, package_block),
                                         kind="figure")
                key = None
                if store is not None:
                    key = tex_keys.key_now(tex)
            except Exception as exc:
                raise RuntimeError(
                    "figure externalization job construction failed") from exc
            self._fig_jobs.append(
                _FigureJob(fp, tex, tex, None, None, key, False))

        # WP-PB-6 / WP-PB-8: every Package Block joins the same phase / cache /
        # staging as the heavy figures -- staged from the content-addressed cache
        # on a hit, or queued as a standalone compile on a miss.  The block tex is
        # compiled WITHOUT _repaired_tex and against the block's OWN packages
        # (passthrough_export.block_compile_inputs) -- byte-for-byte the document
        # the canvas render cache compiles, so the canvas raster and the
        # exported PDF are the SAME compile of the SAME source with the SAME
        # package set (never the document's or another block's packages), and
        # the artifact key both name it by is the same.  A block whose compile
        # fails stays unstaged and is skipped by the emission (never inlined; a
        # block has no inline form).
        self._block_fps = set(blocks)
        for fp, block in blocks.items():
            if store is None:
                try:
                    with self._fig_cache.use(fp) as cached_path:
                        if cached_path is not None:
                            name = self._stage_figure_file(cached_path, fp)
                            self._staged_figures[fp] = name
                            self._record_block_size(fp, cached_path)
                            continue
                except Exception:
                    pass  # cached copy unusable -> fall through and recompile
            try:
                plain_tex, engine, package_id = block_compile_inputs(block)
                key = None
                if store is not None:
                    key = tex_keys.key_now(plain_tex, engine, package_id)
            except Exception as exc:
                raise RuntimeError(
                    "package-block export job construction failed") from exc
            if block.context is not None:
                # Compiled among its source package's files, under its own
                # document's engine -- the canvas render cache's compile
                # exactly; never format-accelerated (a format is keyed on the
                # standalone preamble).  Its folder is staged when it is
                # compiled (_figure_workdir), never when the store holds it.
                self._fig_jobs.append(_FigureJob(
                    fp, plain_tex, plain_tex, engine, block, key, True))
                continue
            # WP-PB-13.3: select a cached precompiled format for this block's
            # package set when one exists (%&<abspath> body, proven raster-
            # identical to the plain compile). A miss returns the plain tex
            # verbatim -- byte-for-byte the pre-WP-PB-13 export. The plain tex is
            # kept with the job, so a failed accelerated compile can self-heal
            # to a plain retry (_on_figure_result).
            tex = plain_tex
            if self._fmt is not None:
                try:
                    tex = self._fmt.accelerate(plain_tex)
                except Exception:
                    tex = plain_tex
            self._fig_jobs.append(
                _FigureJob(fp, tex, plain_tex, None, None, key, True))

    @staticmethod
    def _record_block_size(fp, pdf_path):
        """Record a compiled Package Block's measured box (``block_pdf_box``:
        its size and its depth below the baseline), the box a block in the
        text flow is laid out at."""
        try:
            size = block_pdf_box(pdf_path)
            if size is None:
                raise ValueError("compiled block PDF has no measurable box")
            record_latex_block_size(fp, *size)
        except Exception as exc:
            record_exception(
                "export_pdf", "measure_externalized_block", exc)
            raise RuntimeError(
                "externalized block dimensions could not be measured"
            ) from exc

    def _stage_block_context(self, block):
        """A compiler-owned folder holding ``block``'s source package's
        files (its context's ``source_asset``, from the document's asset
        repository), or None when that package cannot be read.  A context
        of the document's own (no source package: the reference list
        Monolith sets, Document.reference_list_context) compiles in an empty
        folder."""
        if block.context.source_asset is None:
            return self._backend.create_workdir()
        repository = getattr(self._x, "asset_repository", None)
        if repository is None:
            self._export_debug("figphase.block_context_unreachable")
            return None
        backend = self._backend
        try:
            with repository.open_blob(block.context.source_asset) as stream:
                with LatexPackage.open_stream(stream) as package:
                    workdir = backend.create_workdir()
                    try:
                        package.extract_to(workdir)
                    except BaseException:
                        backend.release_workdir(workdir)
                        raise
                    return workdir
        except (KeyError, OSError, PackageError, ImportLimitError) as ex:
            self._export_debug("figphase.block_context_unreadable",
                               error=str(ex))
            return None

    # -- the figure phase ---------------------------------------------------
    #
    # The jobs run in order, one at a time.  A job either finishes at once --
    # staged from the store, or skipped -- or starts something that finishes
    # later (a compile, or a wait for the canvas's compile of the same PDF)
    # and continues the phase from its completion.  The phase is a loop, not
    # a chain of calls, so a document of many already-built blocks never
    # deepens the stack.

    def _abort_figure_phase(self, operation, exc):
        """Fail the whole export when required externalized content fails.

        Heavy figures and package blocks have no safe inline fallback.  Any
        plan/compile/stage failure must therefore be terminal; proceeding would
        create an apparently successful PDF with user content missing.
        """
        if not isinstance(exc, BaseException):
            exc = RuntimeError(str(exc))
        record_exception("export_pdf", operation, exc)
        self._export_debug(operation, error=str(exc))
        try:
            self._x.status(
                "Export PDF: content preparation failed; no PDF was written")
        except Exception as status_exc:
            record_exception("export_pdf", "report_content_failure", status_exc)
        self._target_path = None
        self._end_export()

    def _start_figure_phase(self):
        """Begin compiling the cache-miss heavy figures and blocks, one at a
        time, each into its own working directory."""
        self._fig_job_idx = 0
        self._run_figure_phase()

    def _run_figure_phase(self):
        try:
            while self._fig_job_idx < len(self._fig_jobs):
                job = self._fig_jobs[self._fig_job_idx]
                if self._begin_figure_job(job):
                    return  # under way: its completion continues the phase
                self._end_figure_job(job)
                self._fig_job_idx += 1
            self._finish_figure_phase()
        except Exception as exc:
            self._abort_figure_phase("externalized_content_phase", exc)

    def _figure_job_current(self, job):
        """Whether ``job`` is the job the export under way is running."""
        return (self._export_active and self._backend is not None
                and self._fig_job_idx < len(self._fig_jobs)
                and self._fig_jobs[self._fig_job_idx] is job)

    def _continue_figure_phase(self, job):
        """``job`` finished later than it began: on to the next."""
        if not self._figure_job_current(job):
            return
        self._end_figure_job(job)
        self._fig_job_idx += 1
        self._run_figure_phase()

    def _end_figure_job(self, job):
        """Leave nothing of ``job`` behind: its reservation (if it still
        holds one) is abandoned and its compile folder removed."""
        job.wait = None
        self._abandon_figure_lease(job)
        if job.workdir is not None:
            try:
                self._backend.release_workdir(job.workdir)
            except Exception as exc:
                record_exception(
                    "export_pdf", "release_externalized_workdir", exc)
                raise
            job.workdir = None

    def _begin_figure_job(self, job, asked_again=False):
        """Start ``job``: True when it is under way (its completion
        continues the phase), False when it is already done.  With the
        artifact store, the PDF is looked for there first, and reserved
        before it is compiled: the canvas compiling the same block at the
        same time is waited for, never duplicated."""
        store = self._fig_store
        if store is not None and job.key is not None and job.lease is None:
            found = store.lookup_sync(job.key)
            if isinstance(found, ReadyArtifact):
                self._stage_figure(job, found.path)
                return False
            if isinstance(found, FailedArtifact):
                raise RuntimeError(
                    "required externalized content has a cached failure")
            answer = store.reserve(job.key, request="export")
            if isinstance(answer, ExistingState):
                if answer.state == STATE_READY:
                    self._stage_figure(job, answer.artifact.path)
                    return False
                if answer.state == STATE_FAILED:
                    raise RuntimeError(
                        "required externalized content reservation failed")
                if answer.builder == "self":
                    if self._await_figure_build(job):
                        return True
                    if not asked_again:
                        # Its build ended in between: ask again, once.
                        return self._begin_figure_job(job, asked_again=True)
                # Another process is building it: compile it here too (its
                # PDF is staged, not stored -- the other holds the key).
            else:
                job.lease = answer
        return self._submit_figure_job(job)

    def _await_figure_build(self, job):
        """Wait for this process's other build of ``job``'s key (the
        canvas's), at most TIMEOUT_MS: True when the wait began."""
        token = object()
        job.wait = token

        def settled(artifact):
            # On the thread that ended the build; finished on the GUI one.
            self._poster.post(
                lambda: self._on_figure_settled(job, token, artifact))

        if not self._fig_store.subscribe(job.key, settled):
            job.wait = None
            return False
        self._export_debug("figphase.waiting", idx=self._fig_job_idx)
        QTimer.singleShot(
            self.TIMEOUT_MS, self._x.page_view,
            lambda: self._on_figure_wait_timeout(job, token))
        return True

    def _on_figure_settled(self, job, token, artifact):
        if job.wait is not token or not self._figure_job_current(job):
            return
        job.wait = None
        try:
            if isinstance(artifact, ReadyArtifact):
                self._stage_figure(job, artifact.path)
            elif artifact is None:
                # Abandoned (the canvas stopped wanting it): build it here.
                if self._begin_figure_job(job, asked_again=True):
                    return
            else:
                raise RuntimeError(
                    "required externalized content build failed")
        except Exception as exc:
            self._abort_figure_phase(
                "externalized_content_dependency", exc)
            return
        if self._figure_job_current(job):
            self._continue_figure_phase(job)

    def _on_figure_wait_timeout(self, job, token):
        if job.wait is not token or not self._figure_job_current(job):
            return
        job.wait = None
        self._abort_figure_phase(
            "externalized_content_timeout",
            TimeoutError("required externalized content build timed out"))

    def _figure_workdir(self, job):
        """A compile folder for ``job``: a block with a context's staged
        with its source package's files; else an empty one.  None when it
        cannot be made."""
        if job.block is not None:
            return self._stage_block_context(job.block)
        return self._backend.create_workdir()

    def _submit_figure_job(self, job):
        """Compile ``job``: True when the compile was submitted."""
        if job.workdir is None:
            job.workdir = self._figure_workdir(job)
            if job.workdir is None:
                raise RuntimeError(
                    "required externalized content workdir is unavailable")
        # Stage C (2026-09-04): figure sub-compiles ALWAYS use pdflatex
            # (the submit default), never the main document's engine.  A
            # figure job is a standalone TikZ drawing -- pure geometry in
            # Latin Modern, built from a pdflatex standalone preamble -- with
            # no text in the document's selected font, so it has no reason to
            # run under xelatex even when the main document does.  The
            # deliberate absence of an engine for a figure is the fix, not an
            # oversight. A Package Block with a context is the one job with
            # an engine of its own: its document's (_FigureJob.engine).
        self._backend.compile(
            job.tex, job.workdir, job.engine, self.TIMEOUT_MS / 1000.0,
            lambda result, j=job: self._on_figure_result(j, result))
        self._export_debug("figphase.submitted", idx=self._fig_job_idx)
        return True

    def _on_figure_result(self, job, result):
        """A figure job's compile finished (``result``) or did not (None:
        timed out, cancelled or refused). Required externalized content is an
        all-or-nothing part of the document snapshot; failure aborts the export
        instead of submitting a main PDF with that content missing."""
        if not self._figure_job_current(job):
            if result is not None and self._backend is not None:
                try:
                    self._backend.release(result)
                except Exception as exc:
                    record_exception(
                        "export_pdf", "release_stale_externalized_result", exc)
            return
        compiled = bool(result is not None
                        and getattr(result, "success", False)
                        and getattr(result, "pdf_path", None)
                        and os.path.exists(result.pdf_path))
        if result is None:
            self._abort_figure_phase(
                "externalized_content_timeout",
                TimeoutError("required externalized content compile timed out"))
            return
        elif not compiled and job.tex != job.plain and self._fmt is not None:
            # WP-PB-13.3 self-heal: an ACCELERATED block job whose COMPILE
            # failed -- the format may be stale/bad: invalidate it and RETRY
            # this same job PLAIN, in the same folder, under the same
            # reservation, so a format can never drop a block from the export
            # that would otherwise stage.
            try:
                self._fmt.invalidate(job.plain)
            except Exception:
                pass
            job.tex = job.plain
            self._export_debug("figphase.selfheal_plain",
                               idx=self._fig_job_idx)
            failure = RuntimeError(
                "required externalized content retry was not submitted")
            try:
                submitted = self._submit_figure_job(job)
            except Exception as exc:
                submitted = False
                failure = exc
            if submitted:
                # The retry uses the failed result's same workdir.  Releasing
                # that result here would delete the directory underneath the
                # new compile; the retry's eventual result owns its cleanup.
                return
            try:
                self._backend.release(result)
            except Exception as release_exc:
                record_exception(
                    "export_pdf", "release_externalized_result", release_exc)
            self._abort_figure_phase(
                "submit_externalized_content", failure)
            return
        if compiled:
            try:
                self._stage_figure(job, self._keep_figure_pdf(job,
                                                              result.pdf_path))
            except Exception as ex:
                try:
                    self._backend.release(result)
                except Exception as release_exc:
                    record_exception(
                        "export_pdf", "release_externalized_result",
                        release_exc)
                self._abort_figure_phase(
                    "stage_externalized_content", ex)
                return
        else:
            try:
                self._fail_figure_lease(job, result)
            except Exception as exc:
                record_exception(
                    "export_pdf", "record_externalized_failure", exc)
            try:
                self._backend.release(result)
            except Exception as release_exc:
                record_exception(
                    "export_pdf", "release_externalized_result", release_exc)
            self._abort_figure_phase(
                "compile_externalized_content",
                RuntimeError("required externalized content compile failed"))
            return
        try:
            self._backend.release(result)
        except Exception as exc:
            self._abort_figure_phase("release_externalized_result", exc)
            return
        job.workdir = None          # the result's folder went with it
        self._continue_figure_phase(job)

    def _keep_figure_pdf(self, job, pdf_path):
        """Keep a freshly compiled figure PDF where later exports and the
        canvas find it -- committed to the store under the job's
        reservation, or copied into the figure cache -- and return the path
        to stage it from (the compiled file itself when the store could not
        take it, or another process holds its key)."""
        store = self._fig_store
        if store is None:
            return self._fig_cache.store(job.fp, pdf_path)
        lease = job.lease
        if lease is None:
            return pdf_path
        job.lease = None
        answer = store.commit(lease, pdf_path,
                              producer_version=_EXPORT_PRODUCER)
        if isinstance(answer, ReadyArtifact):
            return answer.path
        return pdf_path

    def _stage_figure(self, job, pdf_path):
        """Place ``pdf_path`` in the main working directory for the main
        compile's \\MonolithPDF, under ``job``'s staged name; a block's
        measured size is recorded from it.  A copy failure propagates and
        aborts the export; it must never turn required content into omission."""
        name = self._stage_figure_file(pdf_path, job.fp)
        if job.is_block:
            self._record_block_size(job.fp, pdf_path)
        self._staged_figures[job.fp] = name
        self._export_debug("figphase.staged", idx=self._fig_job_idx,
                           name=name)

    def _fail_figure_lease(self, job, result):
        """End ``job``'s reservation with the failure ``result`` reports, as
        build_scheduler.failure_class_of classifies it."""
        lease = job.lease
        if lease is None:
            return
        job.lease = None
        try:
            engine_ok = self._backend.available(job.engine)
        except Exception:
            engine_ok = False
        verdict = failure_class_of(result, engine_ok)
        if verdict is None:
            self._fig_store.abandon(lease)
            return
        failure_class, retry_after_s = verdict
        self._fig_store.fail(
            lease, failure_class,
            list(getattr(result, "diagnostics", None) or ()),
            retry_after_s=retry_after_s)

    def _abandon_figure_lease(self, job):
        lease = job.lease
        if lease is not None:
            job.lease = None
            try:
                self._fig_store.abandon(lease)
            except Exception:
                pass

    def _finish_figure_phase(self):
        """Every figure compile is done (staged, skipped, or timed out): build
        and submit the main document, whose emission now places the staged
        figures with \\MonolithPDF and skips any that did not stage."""
        missing = [job.fp for job in self._fig_jobs
                   if job.fp not in self._staged_figures]
        if missing:
            raise RuntimeError(
                "required externalized content was not staged")
        self._export_debug("figphase.done",
                           staged=len(self._staged_figures),
                           jobs=len(self._fig_jobs))
        self._submit_main_compile()

    # -- the main compile's result ------------------------------------------

    def _main_failed(self, message, result=None):
        """End the export with ``message``, releasing ``result``."""
        self._x.status(message)
        if result is not None and self._backend is not None:
            try:
                self._backend.release(result)
            except Exception as exc:
                record_exception("export_pdf", "release_failed_main_result", exc)
        self._target_path = None
        self._end_export()

    def _on_main_result(self, result):
        """The main compile finished (``result``) or did not (None)."""
        if not self._export_active or self._backend is None:
            return
        if result is None:
            self._export_debug("poll.timeout")
            self._main_failed("Export PDF: compile timed out")
            return

        # Two-pass (C3.2): a successful FIRST pass for a document that needs
        # two is not the end -- re-run pdflatex in the SAME workdir so the
        # .aux written by pass 1 settles its references on pass 2.
        # We must NOT finalize here: the target path has to survive into
        # the second pass, so this returns before the finalize below.
        if (self._needs_two_passes and self._pass < 2
                and getattr(result, "success", False) and result.pdf_path):
            self._pass = 2
            self._export_debug("poll.second_pass")
            try:
                self._compile_main(self._tex_source)
            except Exception as ex:
                self._main_failed(f"Export PDF: second pass failed ({ex})",
                                  result)
            return

        # Repair-on-failure (WP-12.2 detection / WP-12.3 repair).  A FAILED main
        # compile may be emitter/preamble drift -- the emitter emitted a macro
        # the conditional preamble did not define -- which the definedness
        # repairer can fix by injecting the one \usepackage that defines it.
        # This is attempted ONLY on failure and at most ONCE per export, so a
        # successful export pays nothing (the definedness probe, which compiles,
        # never runs on the happy path) and a genuinely broken document cannot
        # loop.  The probe runs off the GUI thread (_repair_with_probe); when
        # the repairer changes the source, the repaired text is re-submitted
        # (_on_repair_checked).  When it changes nothing, the failure is
        # reported unchanged.
        if (not getattr(result, "success", False)
                and not self._repair_retried
                and getattr(self, "_tex_source", None)):
            self._repair_retried = True
            preamble = self._repair_preamble()
            if preamble is not None:
                tex = self._tex_source
                self._failed_result = result
                self._export_debug("poll.repair_probe")
                self._x.status("Export PDF: compile failed; checking the "
                               "preamble...")
                self._backend.call(
                    lambda cancel_token: self._repair_with_probe(
                        cancel_token, tex, preamble),
                    self._on_repair_checked, cooperative=True)
                return
        self._finish_main(result)

    def _on_repair_checked(self, outcome):
        """The failure-retry repair answered (``outcome``: a CallOutcome, or
        None when the job was refused)."""
        result = self._failed_result
        self._failed_result = None
        if result is None or not self._export_active \
                or self._backend is None:
            return
        repaired = self._repaired_source(outcome)
        if repaired is None or repaired == self._tex_source:
            self._finish_main(result)
            return
        self._tex_source = repaired
        self._pass = 1
        self._export_debug("poll.repair_retry")
        if self._workdir is None:
            # The failed compile's own folder is not reused.
            self._backend.release(result)
            result = None
        try:
            self._compile_main(repaired)
        except Exception as ex:
            self._export_debug("repair_retry.submit_failed", error=str(ex))
            self._main_failed(f"Export PDF: repair retry failed ({ex})",
                              result)
            return
        self._x.status("Export PDF: repaired preamble, recompiling...")

    def _finish_main(self, result):
        """Save the export's PDF, or report why there is none, and end the
        export."""
        try:
            missing = _missing_characters(getattr(result, "log_text", "")
                                          or "")
            if getattr(result, "success", False) and result.pdf_path \
                    and missing:
                self._export_debug("poll.missing_characters",
                                   characters=" ".join(missing))
                self._x.status("Export PDF: no font has %s; the PDF was not "
                               "saved" % " ".join(missing))
            elif getattr(result, "success", False) and result.pdf_path:
                self._export_debug("poll.success", pdf_path=result.pdf_path)
                try:
                    self._store_export(result.pdf_path)
                except Exception as ex:
                    self._export_debug("export.store_failed", error=str(ex))
                    record_exception("export_pdf", "store_compiled_export", ex)
                self._export_succeeded = bool(
                    self._on_compile_success(result.pdf_path))
            else:
                self._export_debug("poll.failure",
                                   success=getattr(result, "success", None),
                                   pdf_path=getattr(result, "pdf_path", None))
                self._on_compile_failure(result)
        finally:
            if self._report is not None and self._compile_started is not None:
                self._report.elapsed_s = (time.monotonic()
                                          - self._compile_started)
            # The warm workspace the document compiled in keeps its folder
            # (_settle_workspace decides); every other result's goes.
            ws = self._ws
            keep = (self._export_succeeded and ws is not None
                    and not self._ws_untrusted
                    and getattr(result, "working_dir", None) == ws.folder)
            if not keep:
                try:
                    self._backend.release(result)
                except Exception as exc:
                    record_exception(
                        "export_pdf", "release_main_compile_result", exc)
            self._target_path = None
            self._end_export()

    def _on_compile_success(self, pdf_path):
        """Save the PDF and publish its editable source and compile inputs.

        Return ``True`` only after the requested target PDF exists.  Publishing
        the supplementary editable-source bundle is best-effort once that
        primary shipment is durable; its failure is reported but does not turn
        a successfully saved PDF into a failed export.
        """
        target = self._target_path
        if not target:
            record_exception(
                "export_pdf", "save_pdf",
                RuntimeError("export target path was lost"))
            self._x.status("Export PDF: target path lost")
            return False
        try:
            if not os.path.exists(pdf_path):
                self._export_debug("save.pdf_missing", pdf_path=pdf_path)
                record_exception(
                    "export_pdf", "save_pdf",
                    RuntimeError("compiler success result has no PDF"))
                self._x.status("Export PDF: compiler reported success "
                               "but PDF not found")
                return False
            self._copy_export_file(pdf_path, target)
        except Exception as ex:
            self._export_debug("save.failed", error=str(ex))
            record_exception("export_pdf", "save_pdf", ex)
            self._x.status(f"Export PDF: save failed ({ex})")
            return False
        self._export_debug("save.ok", target=target)
        bundle_dir = os.path.join(os.path.dirname(os.path.abspath(target)),
                                  "Monolith compile")
        stem = os.path.splitext(os.path.basename(target))[0] or "document"
        try:
            if not self._tex_source:
                raise ValueError("compiled source unavailable")
            if isinstance(self._bundle_blocks, Exception):
                raise self._bundle_blocks
            source = source_with_blocks(self._tex_source, self._bundle_blocks)
            write_file_atomic(os.path.join(bundle_dir, stem + ".tex"),
                              lambda f: f.write(source.encode("utf-8")))
            self._copy_export_file(pdf_path, os.path.join(bundle_dir, stem + ".pdf"))
            archive = os.path.join(bundle_dir, stem + "-source.zip")
            needs_repository = any(
                block.context is not None and block.context.source_asset is not None
                for block in self._bundle_blocks.values())
            repository = self._x.asset_repository if needs_repository else None
            issues = write_source_bundle(
                archive, source=source, engine=self._export_engine,
                passes=2 if self._needs_two_passes else 1, pdf_path=pdf_path,
                blocks=self._bundle_blocks, workdir=self._workdir,
                staged_figures=self._staged_figures, staged_media=self._staged_media,
                open_asset=repository.open_blob if repository is not None else None)
        except Exception as ex:
            self._export_debug("bundle.failed", error=str(ex))
            record_exception("export_pdf", "publish_source_bundle", ex)
            self._x.status(
                           f"Export PDF: saved {os.path.basename(target)}"
                           f"{self._media_placeholder_suffix()}. "
                           f"Source ZIP failed ({ex})")
            return True
        self._export_debug("bundle.ok", dir=bundle_dir)
        message = (f"Export PDF: saved {os.path.basename(target)} and "
                   f"{os.path.basename(archive)} in Monolith compile")
        if issues:
            message += f". {len(issues)} LaTeX block(s) need attention. See ZIP README."
        message += self._media_placeholder_suffix()
        self._x.status(message)
        return True

    @staticmethod
    def _copy_export_file(source, target):
        def copy(handle):
            with open(source, "rb") as reader:
                shutil.copyfileobj(reader, handle)

        write_file_atomic(target, copy)

    # The most of the engine's own error output (stderr) the status line
    # shows: one line of the window's status bar holds no more; the export
    # debug log keeps it whole.
    _FAILURE_STDERR_CHARS = 300

    def _compile_failure_reason(self, result):
        """Why the compile behind ``result`` failed, as one line for the
        status bar, or "" when it says nothing: TeX's own first error and the
        source line it stopped at (the compiler's error diagnostics, parsed
        from its log); else the engine's error output (stderr) -- where an
        engine that stops before TeX writes a log (MiKTeX unable to load a
        format, say) reports why -- its lines joined and kept to
        _FAILURE_STDERR_CHARS; else the log's last non-empty line, as
        before."""
        for diagnostic in getattr(result, "diagnostics", None) or ():
            if getattr(diagnostic, "severity", None) != "error":
                continue
            message = " ".join(
                (getattr(diagnostic, "message", "") or "").split())
            if not message:
                continue
            line_no = getattr(diagnostic, "line_no", None)
            if line_no is not None:
                return "%s (LaTeX source line %d)" % (message, line_no)
            return message
        stderr = " ".join(
            line.strip()
            for line in (getattr(result, "stderr", "") or "").splitlines()
            if line.strip())
        if stderr:
            limit = self._FAILURE_STDERR_CHARS
            if len(stderr) > limit:
                stderr = stderr[:limit - 3] + "..."
            return stderr
        log_text = getattr(result, "log_text", "") or ""
        for line in reversed(log_text.splitlines()):
            line = line.strip()
            if line:
                return line[:80]
        return ""

    def _on_compile_failure(self, result):
        """Say on the status bar why the compile failed
        (_compile_failure_reason); with export debugging on, the compiler's
        whole log, error output and diagnostics go to the debug log too."""
        try:
            reason = self._compile_failure_reason(result)
        except Exception:
            reason = ""
        log_tail = f": {reason}" if reason else ""
        self._export_debug("compile.failure", tail=log_tail)
        self._export_debug_block("compiler log_text",
                                 getattr(result, "log_text", "") or "")
        self._export_debug_block("compiler stderr",
                                 getattr(result, "stderr", "") or "")
        self._export_debug_block(
            "compiler diagnostics",
            "\n".join("%s %s:%s %s" % (
                getattr(d, "severity", ""), getattr(d, "filename", ""),
                getattr(d, "line_no", ""), getattr(d, "message", ""))
                for d in (getattr(result, "diagnostics", None) or ())))
        self._x.status(f"Export PDF: compile failed{log_tail}")

    # -- LaTeX preamble ------------------------------------------------

    def _doc_has_equation_ref(self, doc):
        """_doc_has_equation_ref_steps run to its end: its answer, at once."""
        return drive(self._doc_has_equation_ref_steps(doc))

    def _doc_has_equation_ref_steps(self, doc):
        """True when the document contains at least one equation cross-reference
        (an ``EquationRefGlyph``).  Single source of truth for the two decisions
        a reference drives: loading ``hyperref`` so ``\\eqref`` is a clickable
        link, and forcing the two-pass compile so ``\\eqref`` resolves against
        its equation's ``\\label`` on the second pass.  A scan failure
        propagates: reporting False would permit a one-pass PDF containing an
        unresolved ``??`` reference.  A step generator (monolith_core.resumable)
        whose value is that answer, pausing before every page."""
        for pg in doc.pages:
            yield
            glyphs = list(pg.glyphs)
            glyphs += [getattr(fo, "content", None)
                       for fo in (getattr(pg, "floats", None) or ())]
            for g in glyphs:
                if isinstance(g, EquationRefGlyph):
                    return True
                if isinstance(g, FootnoteContainer):
                    nested = getattr(g.structure, "glyphs", ()) or ()
                elif isinstance(g, MarginNoteContainer):
                    nested = g.structure.iter_glyphs()
                else:
                    nested = ()
                if any(isinstance(inner, EquationRefGlyph)
                       for inner in nested):
                    return True
        return False

    def _build_preamble(self, doc):
        """_build_preamble_steps run to its end: the preamble, at once."""
        return drive(self._build_preamble_steps(doc))

    def _build_preamble_steps(self, doc):
        """Build a LaTeX preamble whose geometry mirrors the canvas's
        current page configuration (page_size_pt + per-document margins),
        routes parskip through paragraph_gap_pt, and conditionally pulls
        in xcolor / eso-pic+tikz only when a colour / border is present.
        A step generator (monolith_core.resumable) whose value is the
        preamble: each of its scans of the document pauses before every
        page."""
        if doc is None or not hasattr(doc, "page_size_pt"):
            return self.STATIC_PREAMBLE_FALLBACK

        try:
            page_w_pt, page_h_pt = doc.page_size_pt()
        except Exception as exc:
            raise RuntimeError(
                "document page size could not be read for PDF export") from exc

        from monolith_core.models import (
            PAGE_MARGIN_L_PT, PAGE_MARGIN_R_PT,
            PAGE_MARGIN_T_PT, PAGE_MARGIN_B_PT,
        )

        if hasattr(doc, "margins_pt"):
            try:
                (margin_l_pt, margin_r_pt,
                 margin_t_pt, margin_b_pt) = doc.margins_pt()
            except Exception as exc:
                raise RuntimeError(
                    "document margins could not be read for PDF export") from exc
        else:
            margin_l_pt = PAGE_MARGIN_L_PT
            margin_r_pt = PAGE_MARGIN_R_PT
            margin_t_pt = PAGE_MARGIN_T_PT
            margin_b_pt = PAGE_MARGIN_B_PT

        # F8: the canvas adds the paragraph gap ONLY when closing a blank line
        # (layout.FlowEngine: a blank line advances by line_height + paragraph_gap),
        # never on a wrapped or ordinary hard-newline line.  A document-wide
        # \parskip would instead add space at EVERY paragraph break, so it is held
        # at 0 here; the per-blank-line gap is emitted as an explicit \vspace* on
        # each blank line (see the blank-line branch in the flow loop).
        parskip_pt = 0.0

        # The page box and margins are emitted in TeX's BIG POINT (bp), which
        # is DEFINED as 1/72 in -- the PostScript point the canvas model uses
        # throughout.  The model's number is therefore emitted as-is: no
        # conversion, no _PS_PT_TO_TEX_PT factor, nothing to get wrong.
        #
        # This replaces a conversion to inches at %.4f, and the claim that
        # accompanied it -- that the path carried a "~0.4% PS-pt vs TeX-pt
        # delta ... within LaTeX's tolerance" -- which measurement does not
        # support.  Dividing PS pt by 72 yields true inches, and an inch is
        # absolute, so that path never carried a unit delta at all.  What it
        # carried was QUANTIZATION: four decimals of an inch is 0.0001in, and
        # a page whose width is not a whole number of inches lost the
        # remainder.  Measured against the intended physical size, in native
        # scaled points, under this preamble's own class and font:
        #
        #     paper        %.4f inches      %.6f bp
        #     Letter          0.1 sp         0.1 sp     (8.5in exactly)
        #     Legal           0.1 sp         0.1 sp     (whole inches)
        #     A4             78.7 sp         0.7 sp
        #     A5            119.1 sp         0.1 sp
        #     Executive     174.7 sp         0.3 sp
        #     B5            194.2 sp         0.2 sp
        #
        # Whole-inch papers were always exact, which is why the loss went
        # unseen; every metric paper sat far outside the <=1 sp bar.  The
        # residual under bp is the scaled point itself -- 1 sp is the quantum,
        # so it cannot go lower.  Verified the same way for the derived
        # \textwidth and for the reconstructed left / top margins on A4 with
        # asymmetric margins: worst 0.9 sp across all six keys.
        footskip_option, page_style_block = self._page_style_latex(doc)
        vertical_block = self._page_vertical_latex(doc)
        geometry_line = (
            "\\usepackage["
            f"paperwidth={page_w_pt:.6f}bp,"
            f"paperheight={page_h_pt:.6f}bp,"
            f"left={margin_l_pt:.6f}bp,"
            f"right={margin_r_pt:.6f}bp,"
            f"top={margin_t_pt:.6f}bp,"
            f"bottom={margin_b_pt:.6f}bp"
            + footskip_option +
            "]{geometry}\n"
        )

        # Stage C (2026-09-04): resolve the export engine once, before
        # anything in this method that depends on it -- both the package
        # block (amssymb is engine-conditional, see _preamble_extras) and
        # the font lines need it.
        engine = getattr(self, "_export_engine", "pdflatex")

        # The conditional package set (xcolor / eso-pic+tikz / graphicx /
        # mathtools / zref) and the page-border overlay both derive from ONE
        # shared scan of the document, computed by _preamble_extras and reused
        # so the standalone figure preamble (figure_export.standalone_tex)
        # loads the SAME packages this main preamble does -- guaranteeing any
        # figure that compiles inline also compiles when externalised, with no
        # re-scan and no divergence.  Figures always compile under pdflatex
        # (their own call site below never passes engine), so this main-
        # document call is the only one that ever passes "xelatex".
        package_block, border_overlay = yield from self._preamble_extras_steps(
            doc, engine)

        # Clickable cross-references (build-sheet 3.2): when the document holds
        # at least one \eqref, load hyperref so each reference is a live link to
        # its equation.  hyperref is order-sensitive and must load LAST -- after
        # geometry, xcolor, eso-pic/tikz and the border overlay -- so it goes
        # here, immediately before \begin{document}.  \hypersetup{hidelinks}
        # suppresses the link border/colour so a reference looks EXACTLY like the
        # canvas's plain "(N)" while still being clickable, preserving canvas/PDF
        # visual fidelity.  Emitted ONLY when a reference exists, so a document
        # without cross-references keeps a byte-identical preamble.
        hyperref_block = ""
        if (yield from self._doc_has_equation_ref_steps(doc)):
            hyperref_block = (
                "\\usepackage{hyperref}\n"
                "\\hypersetup{hidelinks}\n"
            )

        # Stage C (2026-09-04): the FONT lines are the only preamble content
        # that differs by engine (the ``engine`` variable was already
        # resolved above, before _preamble_extras).  For pdflatex (the
        # default, and every export until Stage B wires a document-driven
        # engine choice) _build_font_lines returns the exact inputenc/
        # fontenc/lmodern block emitted here before Stage C, so this
        # preamble is byte-identical.  For xelatex it returns the fontspec/
        # unicode-math/setmainfont/setmathfont/newfontfamily block instead.
        # documentclass and every line below the font block are shared,
        # unchanged, across both engines.
        font_lines = yield from self._build_font_lines_steps(doc, engine)
        early_math_packages, package_block = _main_math_package_order(
            engine, font_lines, package_block)

        return (
            "\\documentclass[11pt]{article}\n"
            + early_math_packages
            + font_lines
            + geometry_line
            + package_block
            + page_style_block
            + vertical_block
            + "\\setlength{\\parindent}{0pt}\n"
            + f"\\setlength{{\\parskip}}{{{parskip_pt:.2f}pt}}\n"
            + border_overlay
            + hyperref_block
            + "\\begin{document}\n"
        )

    def _page_style_latex(self, doc):
        """``(footskip_option, page_style_block)``: what the preamble adds so
        the PDF prints each page's folio where the canvas paints it
        (monolith_core.page_folio) -- the document's page style, at its
        folio size, ``\\footskip`` below the text area.

        The class (``\\documentclass[11pt]{article}``) already sets the
        default's: the plain style, its folio in \\normalsize (10.95pt), 30pt
        of \\footskip -- so a document whose typesetting says so adds nothing
        and its preamble is byte-identical.  Otherwise: the empty style as
        ``\\pagestyle{empty}``; another \\footskip as geometry's
        ``footskip`` (geometry sets the page's lengths as the document
        begins); another folio size as the plain style with the folio set at
        that size -- latex.ltx's own ``\\ps@plain`` with ``\\fontsize`` after
        its ``\\reset@font``."""
        from monolith_core.typesetting import DEFAULT_TYPESETTING
        typesetting = getattr(doc, "typesetting", None)
        if typesetting is None:
            return "", ""
        footskip_option = ""
        if typesetting.footskip_pt != DEFAULT_TYPESETTING.footskip_pt:
            footskip_option = ",footskip=%.6fbp" % typesetting.footskip_pt
        if typesetting.page_numbers == "empty":
            return footskip_option, "\\pagestyle{empty}\n"
        if typesetting.folio_size_pt == DEFAULT_TYPESETTING.folio_size_pt:
            return footskip_option, ""
        size = self._texpt(typesetting.folio_size_pt)
        return footskip_option, (
            "\\makeatletter\n"
            "\\def\\ps@plain{\\let\\@mkboth\\@gobbletwo"
            "\\let\\@oddhead\\@empty"
            "\\def\\@oddfoot{\\reset@font\\fontsize{%.6f}{%.6f}\\selectfont"
            "\\hfil\\thepage\\hfil}"
            "\\let\\@evenhead\\@empty\\let\\@evenfoot\\@oddfoot}\n"
            "\\makeatother\n"
            "\\pagestyle{plain}\n" % (size, size))

    def _page_vertical_latex(self, doc):
        """What the preamble adds so a page's first and last lines stand where
        the canvas sets them (layout: the page's vertical list, and the page
        fill TeX's page builder makes): the document's ``\\topskip`` -- a
        page's first baseline that far below the text top -- and
        ``\\maxdepth``, half of it as the standard classes set it (how deep
        a page's last line may hang below the text block).  The class
        (``\\documentclass[11pt]{article}``) already sets the default's, so
        a document whose typesetting keeps it adds nothing and its preamble
        is byte-identical."""
        from monolith_core.typesetting import DEFAULT_TYPESETTING
        typesetting = getattr(doc, "typesetting", None)
        if (typesetting is None
                or typesetting.topskip_pt == DEFAULT_TYPESETTING.topskip_pt):
            return ""
        return ("\\setlength{\\topskip}{%.6fpt}\n"
                "\\setlength{\\maxdepth}{.5\\topskip}\n"
                % self._texpt(typesetting.topskip_pt))

    def _preamble_extras(self, doc, engine="pdflatex"):
        """_preamble_extras_steps run to its end: ``(package_block,
        border_overlay)``, at once."""
        return drive(self._preamble_extras_steps(doc, engine))

    def _preamble_extras_steps(self, doc, engine="pdflatex"):
        """Compute, from one shared scan of ``doc``, the conditional package
        block (every ``\\usepackage`` line beyond the always-present
        documentclass / inputenc / fontenc / lmodern / geometry) AND the
        page-border overlay.

        They are returned together because both derive from the same need_*
        detection -- a border forces eso-pic+tikz, which also belong in the
        package block -- so computing them once keeps the main preamble and the
        standalone figure preamble sharing a single source of truth for the
        package set (no re-scan, no chance of the two drifting apart).  The
        package block is identical to what ``_build_preamble`` assembled inline
        before this was extracted, so the main preamble's output is unchanged.
        Returns ``(package_block, border_overlay)``.

        ``engine`` (Stage C, 2026-09-04): "pdflatex" (the default, and the
        ONLY value the figure/standalone-preamble call site ever passes,
        since figure sub-compiles always run under pdflatex regardless of
        the main document's engine) keeps ``amsmath,amssymb`` exactly as
        before.  ``amssymb`` is dropped alone, and only when the font block
        loads ``unicode-math`` (:meth:`_font_block_is_fontspec`: xelatex for
        a document using a family only xelatex renders): unicode-math
        redefines several symbols amssymb also defines -- confirmed by a real
        xelatex compile, which failed with "Command \\eth already defined"
        (also \\smallsetminus, \\digamma, \\backepsilon) until amssymb was
        dropped.  Every symbol amssymb would have supplied is then provided
        by unicode-math instead, INCLUDING \\bigcirc, which this module's own
        _INTEGRAL_MACRO_DEFS depends on -- verified with a real, separate
        compile: \\bigcirc compiles cleanly under unicode-math with no
        amssymb loaded at all.  xelatex for scripts only keeps pdflatex's own
        fonts and loads no unicode-math, so it keeps ``amssymb`` -- without
        it, ``\\mathbb`` and every other amssymb command the document's math
        exports to is undefined.  amsmath is kept in every case: it is not
        the clashing package, and unicode-math is designed to load alongside
        it.

        A step generator (monolith_core.resumable) whose value is that pair:
        each of its scans of the document pauses before every page.
        """
        border_overlay = self._page_border_overlay_latex(doc)
        need_border = bool(border_overlay)
        need_color = yield from self._doc_uses_color_steps(doc)
        need_tikz = yield from self._doc_needs_tikz_steps(doc)
        need_floats = self._doc_has_floats(doc)
        # A line break is placed as a body node in the SAME eso-pic + tikz
        # foreground overlay the floats use (_page_body_nodes ->
        # _page_floats_overlay_latex emits \AddToShipoutPictureFG{...
        # \begin{tikzpicture}...}), so its presence forces BOTH packages exactly
        # as a float does.  Without this, a border/float-free document with a
        # line break emits \AddToShipoutPictureFG (and, for a decorative break,
        # the scope's \draw) with neither package loaded, and the compile dies on
        # the undefined control sequence -- which then trips the repair path.
        need_line_break = yield from self._doc_has_line_break_steps(doc)
        # graphicx supplies \scalebox (per-window math sizes), \resizebox (used
        # to scale a table float to its box) AND \includegraphics (and with it
        # the preamble's \MonolithPDF, _STAGED_PDF_MACRO: used to place an
        # externalised heavy figure's pre-compiled PDF, and every
        # placed image, and every LaTeX block standing in the text flow), so a
        # document with ANY float -- or any image, an inline one included, or
        # any in-flow block that places a picture -- needs it even without a
        # window override.
        need_graphicx = ((yield from self._doc_emits_scalebox_steps(doc))
                         or need_floats
                         or (yield from self._doc_places_images_steps(doc))
                         or (yield from
                             self._doc_flows_block_pictures_steps(doc)))
        need_mathtools = yield from self._doc_needs_mathtools_steps(doc)
        extra_packages = ""
        if need_color and not need_border:
            extra_packages += "\\usepackage{xcolor}\n"
        tikz_loaded = False
        esopic_loaded = False
        if need_border:
            extra_packages += "\\usepackage{eso-pic}\n\\usepackage{tikz}\n"
            tikz_loaded = True
            esopic_loaded = True
        # Free-placed floats AND line breaks export as an eso-pic FOREGROUND
        # TikZ overlay, so their presence forces both packages -- independently
        # of a border or an in-stream figure. Never double-load what a path
        # above already pulled in.
        if (need_floats or need_line_break) and not esopic_loaded:
            extra_packages += "\\usepackage{eso-pic}\n"
            esopic_loaded = True
        # Any atom that exports a tikzpicture forces the tikz package -- a
        # top-level figure, a figure nested inside a table cell, a float's
        # content, OR a line break (whose body-node overlay is a tikzpicture and
        # whose decorative form draws a \draw scope inside it).  Same conditional
        # philosophy as the border/colour packages (a plain document stays
        # minimal).  Never double-load.
        if (need_tikz or need_floats or need_line_break) and not tikz_loaded:
            extra_packages += "\\usepackage{tikz}\n"
            tikz_loaded = True
        # Fix 1: a free-placed float anchors its overlay node's vertical
        # position to a \tikzmark dropped in the body text (so the float tracks
        # the line's real typeset baseline).  That needs the tikzmark library,
        # and the explicit "let ... in" placement needs calc.  Loaded only when
        # the document has floats, on top of the tikz package forced above, so a
        # float-free document's preamble is unchanged.
        if need_floats:
            extra_packages += "\\usetikzlibrary{calc,tikzmark}\n"
        # Per-window math font sizes export each resized window with
        # \scalebox (graphicx).  Load it only when the document actually
        # contains an override, so a plain document's preamble is unchanged.
        if need_graphicx:
            extra_packages += "\\usepackage{graphicx}\n" + _STAGED_PDF_MACRO
        # The right-brace cases (rcases) environment is provided by
        # mathtools.  Load it only when the document actually contains an
        # rcases, so a plain document's preamble is unchanged.  mathtools
        # is designed to be loaded after amsmath (already loaded below), so
        # placing it in extra_packages -- emitted after the amsmath line --
        # is the correct order.
        if need_mathtools:
            extra_packages += _MATHTOOLS_PACKAGE_LINE

        # A matrix wider than amsmath's MaxMatrixCols (default 10) columns emits
        # a matrix-family environment that overflows into a forced row break
        # unless the counter is raised, so the export fails with an 'Extra
        # alignment tab has been changed to' error and yields no valid PDF
        # (reachable from the large-ellipsis-matrix dialog, which allows up to
        # 12 columns).  Raise the counter to the document's widest such matrix
        # -- only when it exceeds 10, so a document whose matrices all fit the
        # default emits a byte-identical preamble.  A per-column (mixed) matrix
        # emits a base-LaTeX array instead, which is uncapped and correctly
        # contributes nothing (see Matrix.matrix_env_cols).  Placed after the
        # amsmath line (always loaded below) that defines the counter.
        max_matrix_cols = yield from self._doc_max_matrix_cols_steps(doc)
        if max_matrix_cols > 10:
            extra_packages += "\\setcounter{MaxMatrixCols}{%d}\n" % max_matrix_cols

        # Text-decoration packages (underline / box-highlight families), loaded
        # only when the document actually uses a style, on the same conditional
        # philosophy as the colour / border / tikz packages above.  ulem is
        # loaded with [normalem] so it does not redefine \emph.  fancybox
        # supplies the rounded / double / shadow frames.  The highlight /
        # accent PALETTE colours are named (\definecolor) so the canvas fill
        # and the PDF fill are the same RGB; they need xcolor, which the colour
        # / border / float / tikz paths above may already have pulled in (tikz
        # loads xcolor) -- so xcolor is added here ONLY when none of those did,
        # keeping it loaded exactly once.  A decoration-free document adds
        # nothing.
        used_u, used_b = yield from self._doc_used_decorations_steps(doc)
        if used_u:
            extra_packages += "\\usepackage[normalem]{ulem}\n"
        if _style_uses_fancybox(used_b):
            extra_packages += "\\usepackage{fancybox}\n"
        if _style_uses_xcolor(used_u, used_b):
            xcolor_already = (need_color or need_border or need_floats
                              or need_tikz)
            if not xcolor_already:
                extra_packages += "\\usepackage{xcolor}\n"
            extra_packages += _definecolor_block()

        # Fidelity instrumentation (opt-in): zref-savepos provides
        # zsavepos, recording each word-start marker's absolute page
        # position so the harness can measure the exported layout.
        # Loaded only while instrumentation is on; the normal export
        # preamble is unchanged.
        if getattr(self, "_fid_instrument", False):
            extra_packages += "\\usepackage{zref-savepos}\n"
            # Fidelity wrap honoring places each word-start marker as an
            # absolute-positioned node inside the SAME eso-pic FOREGROUND
            # TikZ overlay the floats / line breaks use
            # (\AddToShipoutPictureFG*{ ... \begin{tikzpicture} ... }).  A
            # plain WRAPPING document has no border/float/line-break/tikz
            # atom, so none of the paths above load those packages, and the
            # instrumented compile dies on the undefined
            # \AddToShipoutPictureFG*.  Force BOTH here -- guarded by the
            # same esopic_loaded / tikz_loaded flags so a path above never
            # double-loads -- exactly as a float or line break would.
            # Instrumentation is opt-in (build_fidelity_tex_source only), so
            # the normal export preamble is unchanged.
            if not esopic_loaded:
                extra_packages += "\\usepackage{eso-pic}\n"
                esopic_loaded = True
            if not tikz_loaded:
                extra_packages += "\\usepackage{tikz}\n"
                tikz_loaded = True

        # Absolute body placement (_page_body_nodes) emits the SAME eso-pic + tikz
        # foreground overlay (\AddToShipoutPictureFG*{... \begin{tikzpicture} ...})
        # for EVERY normal geometry-having page -- the default body emission, not
        # only a border/float/line-break page.  When _build_tex_source's body loop
        # actually emitted that overlay it sets self._export_overlay_used, and this
        # forces both packages exactly as a float or line break does.  Without it a
        # plain document that takes the absolute-body path (no border, float, line
        # break or fidelity instrumentation to force the packages any other way)
        # emits the overlay's macros undefined and the compile dies -- the fatal
        # \AddToShipoutPictureFG error.  Guarded by the same esopic_loaded /
        # tikz_loaded flags so a path above never double-loads, and read via
        # getattr so a preamble built outside _build_tex_source (which never sets
        # the flag, and never emits the overlay) stays byte-for-byte unchanged.
        if getattr(self, "_export_overlay_used", False):
            if not esopic_loaded:
                extra_packages += "\\usepackage{eso-pic}\n"
                esopic_loaded = True
            if not tikz_loaded:
                extra_packages += "\\usepackage{tikz}\n"
                tikz_loaded = True

        unicode_math = yield from self._font_block_is_fontspec_steps(
            doc, engine)
        package_block = (
            ("\\usepackage{amsmath}\n" if unicode_math
             else "\\usepackage{amsmath,amssymb}\n")
            + "\\usepackage{textcomp}\n"
            + _SYMBOL_MACRO_DEFS
            + _INTEGRAL_MACRO_DEFS
            + extra_packages
        )
        # WP-PB-8 (strict body-local boundary): a Package Block's declared
        # packages are NOT unioned into the main preamble.  The main body never
        # re-typesets a block -- it embeds the block's opaque pre-compiled PDF
        # (\MonolithPDF) -- so the main preamble never needs a block's
        # packages, and folding them in was the sole vector by which a block
        # could declare a preamble-mutating package (geometry, fancyhdr,
        # hyperref, ...) and silently rewrite the whole exported document.  Each
        # block's own packages instead go ONLY into that block's standalone
        # compile (see _plan_externalization), exactly as the canvas render cache
        # compiles it (union_package_block("", [block])) -- so a block's package
        # effect is contained to the block, the canvas and the export agree, and
        # a block-free document is byte-for-byte unchanged.
        return package_block, border_overlay

    def _doc_latex_blocks(self, doc):
        """Every Package Block in the document, deduplicated by fingerprint, as
        an ordered ``fingerprint -> LatexBlock`` map.  Shared by
        ``_preamble_extras`` (to union each block's packages once) and
        ``_plan_externalization`` (to stage each distinct block once).  A
        malformed/unreadable block raises: treating it as absent would allow a
        successful PDF with user content silently omitted."""
        return drive(self._doc_latex_blocks_steps(doc))

    def _scanned_latex_blocks(self, doc):
        """:meth:`_doc_latex_blocks` of ``doc``: the document check's map
        while ``doc`` is the revision it checked, else scanned now.  What the
        check's scan raised is raised again here, where a scan now would
        raise it."""
        scan = self._export_scan
        if scan is None or scan.revision != doc.revision:
            return self._doc_latex_blocks(doc)
        if isinstance(scan.blocks, Exception):
            raise scan.blocks
        return scan.blocks

    def _doc_latex_blocks_steps(self, doc):
        """:meth:`_doc_latex_blocks` as a step generator (monolith_core.
        resumable) whose value is that map, pausing before every page."""
        out = {}
        try:
            pages = list(getattr(doc, "pages", []) or [])
        except Exception as exc:
            raise RuntimeError(
                "document pages could not be scanned for package blocks"
            ) from exc
        for page in pages:
            yield
            # Blocks in the text flow (a LaTeX construct imported where it
            # stood) and blocks on the float layer alike.
            contents = list(getattr(page, "glyphs", None) or [])
            contents += [getattr(fo, "content", None)
                         for fo in (getattr(page, "floats", None) or [])]
            for content in contents:
                if not isinstance(content, LatexBlockContainer):
                    continue
                block = getattr(content, "structure", None)
                if block is None:
                    raise RuntimeError(
                        "package-block content has no structure")
                try:
                    fp = block.fingerprint()
                except Exception as exc:
                    raise RuntimeError(
                        "package-block fingerprint could not be computed"
                    ) from exc
                if not fp:
                    raise RuntimeError(
                        "package-block fingerprint is empty")
                if fp not in out:
                    out[fp] = block
        return out

    def _doc_uses_color(self, doc):
        """_doc_uses_color_steps run to its end: its answer, at once."""
        return drive(self._doc_uses_color_steps(doc))

    def _doc_uses_color_steps(self, doc):
        """True iff any plain glyph carries a colour that maps to a LaTeX
        spec -- decides whether xcolor is loaded.  A step generator
        (monolith_core.resumable) whose value is that answer, pausing before
        every page."""
        for page in getattr(doc, "pages", []) or []:
            yield
            for g in getattr(page, "glyphs", []) or []:
                structure = getattr(g, 'structure', None)
                emit = getattr(structure, 'to_latex', None)
                if callable(emit):
                    # Ask the emitter, as the scalebox package scan does.
                    # Inner math colors need xcolor even when the outer
                    # MathContainer carries no color of its own.  A failure is
                    # terminal: treating it as colour-free can omit xcolor from
                    # source whose later emission still uses it.
                    latex = emit()
                    if isinstance(latex, str) and any(command in latex for command in (
                            '\\color[', '\\color{', '\\textcolor')):
                        return True
                if isinstance(g, (MathContainer, FigureContainer,
                                  TableContainer)):
                    continue
                if self._latex_color_spec(getattr(g, "color", None)):
                    return True
        return False

    def _doc_used_decorations(self, doc):
        """_doc_used_decorations_steps run to its end: its answer, at once."""
        return drive(self._doc_used_decorations_steps(doc))

    def _doc_used_decorations_steps(self, doc):
        """Return ``(underline_keys, box_keys)`` -- the sets of underline and
        box style keys actually used anywhere in the document.  Drives the
        conditional ulem / fancybox / xcolor-palette loads, so a document that
        uses no decoration adds nothing to its preamble.  Defensive: any
        scan error propagates: returning empty sets would silently strip the
        document's underline/highlight presentation.  A step generator
        (monolith_core.resumable) whose value is that pair,
        pausing before every page."""
        used_u, used_b = set(), set()
        for page in getattr(doc, "pages", []) or []:
            yield
            for g in getattr(page, "glyphs", []) or []:
                u = getattr(g, "underline", None)
                if u is not None:
                    used_u.add(u)
                b = getattr(g, "box", None)
                if b is not None:
                    used_b.add(b)
        return used_u, used_b

    def _doc_needs_tikz(self, doc):
        """_doc_needs_tikz_steps run to its end: its answer, at once."""
        return drive(self._doc_needs_tikz_steps(doc))

    def _doc_needs_tikz_steps(self, doc):
        """True iff any atom anywhere in the document exports a tikzpicture and
        therefore needs the tikz package.  Each atom declares this through its
        structure's requires_tikz() (a figure always does; a table always does,
        since both its float and its inline emission are the geometry-faithful
        TikZ grid; math never does), so a figure NESTED in a table cell is
        detected -- not only a top-level figure.  Duck-typed with a
        safe default of False: an atom (or plain glyph) without the method, or
        with no structure, never forces tikz.  A present predicate that raises
        is not absence and propagates.  Same page/glyph scan as
        _doc_uses_color, and a step generator as it is."""
        for page in getattr(doc, "pages", []) or []:
            yield
            for g in getattr(page, "glyphs", []) or []:
                struct = getattr(g, "structure", None)
                if struct is None:
                    continue
                req = getattr(struct, "requires_tikz", None)
                if callable(req) and req():
                    return True
        return False

    def _doc_emits_scalebox(self, doc):
        """_doc_emits_scalebox_steps run to its end: its answer, at once."""
        return drive(self._doc_emits_scalebox_steps(doc))

    def _doc_emits_scalebox_steps(self, doc):
        """True iff any math structure anywhere in the document EMITS a
        \\scalebox and so needs graphicx.  Walks nested structures too,
        defaulting to False on any malformed atom -- same defensive scan as
        _doc_uses_color.

        WP-23.0 RENAMED THIS AND MOVED IT ONTO THE EMITTER.  It was
        _doc_uses_window_sizes, and it answered a PROXY question: does any
        structure carry a per-window size override?  That proxy was exact for
        as long as an override was the only thing that produced a \\scalebox.
        WP-23.0 gives a second, independent reason to produce one -- a nested
        structure in a big-operator bound or a Limit approach window, where the
        box is what makes the canvas's display geometry survive TeX's script
        style -- and a document can hold one of those with no override anywhere
        in it.  On the old proxy such a document loaded no graphicx and the
        export died on an undefined \\scalebox.

        So the question is now put to the emitter itself rather than to a
        second, independently written test of the emitter's rule.  That is the
        WP-15.6 lesson applied to a predicate instead of to a helper: two
        hand-written statements of one condition drift, and the drift is silent
        until an export fails.  A structure that emits the command needs the
        package -- there is no restatement left to go stale.

        A step generator (monolith_core.resumable) whose value is that
        answer, pausing before every page.
        """
        for page in getattr(doc, "pages", []) or []:
            yield
            for g in getattr(page, "glyphs", []) or []:
                st = getattr(g, "structure", None)
                if st is not None and self._struct_emits_scalebox(st):
                    return True
        return False

    def _struct_emits_scalebox(self, st):
        """True iff `st` emits a \\scalebox, asked of the emitter.

        A structure's own to_latex() already carries every nested structure's
        emission, so one call answers for the whole subtree; the recursive
        override walk below is kept only as the fallback for an atom whose
        to_latex() raises or is absent.  The fallback can only UNDER-report
        (it sees overrides but not the WP-23.0 script-host boxes), which is
        why it is a fallback and not the primary test.
        """
        emit = getattr(st, "to_latex", None)
        latex = emit() if callable(emit) else None
        if isinstance(latex, str):
            return "\\scalebox" in latex
        return self._struct_has_window_override(st)

    def _struct_has_window_override(self, st):
        """Recursive: True iff `st` or any structure nested in its editable
        slots carries a per-window size override.  A table is handled
        specially: it carries per-cell font overrides (instead of
        slot_sizes) and may also hold nested atoms with their own
        overrides."""
        if getattr(st, "slot_sizes", None):
            return True
        cell_ov = getattr(st, "has_cell_override", None)
        if callable(cell_ov):
            if cell_ov():
                return True
            for row in getattr(st, "cells", []) or []:
                for cell in row:
                    child = getattr(cell, "structure", None)
                    if child is not None and \
                            self._struct_has_window_override(child):
                        return True
            return False
        slots_getter = getattr(st, "editable_slots", None)
        if not callable(slots_getter):
            return False
        slots = slots_getter()
        for slot in slots:
            for gg in (slot.get() or []):
                child = getattr(gg, "structure", None)
                if child is None:
                    continue
                if self._struct_has_window_override(child):
                    return True
        return False

    def _doc_has_floats(self, doc):
        """True iff any page carries at least one free-placed float.  Floats
        export as an eso-pic foreground TikZ overlay, so their presence forces
        both packages, independently of borders or in-stream figures.  Same
        defensive page scan as the other detectors."""
        for page in getattr(doc, "pages", []) or []:
            if getattr(page, "floats", None):
                return True
        return False

    def _doc_has_line_break(self, doc):
        """_doc_has_line_break_steps run to its end: its answer, at once."""
        return drive(self._doc_has_line_break_steps(doc))

    def _doc_has_line_break_steps(self, doc):
        """True iff any page carries a line break atom.  A line break is placed
        absolutely as a body node in the eso-pic + tikz foreground overlay
        (_page_body_nodes), the SAME overlay floats use, so -- exactly like a
        float -- its presence forces both packages.  Duck-typed KIND check with
        the same defensive page/glyph scan as _doc_needs_tikz; a glyph without a
        structure, or a structure of another kind, never forces the packages.
        A step generator (monolith_core.resumable) whose value is that
        answer, pausing before every page."""
        for page in getattr(doc, "pages", []) or []:
            yield
            for g in getattr(page, "glyphs", []) or []:
                struct = getattr(g, "structure", None)
                if struct is not None and \
                        getattr(struct, "KIND", None) == "line_break":
                    return True
        return False

    def _iter_doc_structures(self, doc):
        """Yield every top-level container structure anywhere in the
        document -- both the in-stream glyph atoms on each page
        (MathContainer, FigureContainer, TableContainer, TextBoxContainer,
        LatexBlockContainer) AND every page-level FLOAT's own content
        structure (finding P3-H2, 2026-09-04 audit).

        _scan_math_tree already knows how to descend into a table's cells,
        a figure's primitives, and a text box's body_glyphs once handed a
        structure to start from -- that recursive descent was never the
        bug.  The gap was here, at the entry point: _doc_needs_mathtools
        and _doc_max_matrix_cols each independently walked only
        page.glyphs, so a TextBoxContainer, FigureContainer, or
        LatexBlockContainer placed as a page FLOAT was never handed to the
        walker at all, no matter how deep its own recursion could follow.
        A float's atom sits at ``floating_object.content`` rather than
        being the page-glyph itself, so this adds exactly one more source
        of the same ``getattr(atom, "structure", None)`` read the
        page.glyphs loop already uses -- no new type dispatch, since every
        container type documented above already exposes that same slot.

        Single shared top-level enumeration behind both preamble signal
        scans, so they can never independently drift on what counts as
        'every structure in the document' the way two hand-maintained
        copies of this exact loop already had to be kept in sync by hand.
        Same defensive posture as before: a glyph or float content with no
        structure (a bare Glyph, an UnknownAtomGlyph, a malformed float)
        is silently skipped, never raised -- and because this is a
        generator, an exception raised while advancing it still propagates
        to the caller at the point of iteration, so a caller's own
        try/except around its ``for`` loop catches it exactly as it caught
        an exception from the former inline loop body.  Page by page, in
        order (_iter_page_structures), so a scan that pauses between pages
        (the _steps forms of the scans) meets the same structures in the
        same order."""
        for page in getattr(doc, "pages", []) or []:
            yield from self._iter_page_structures(page)

    @staticmethod
    def _iter_page_structures(page):
        """Yield every top-level container structure of ``page``: its
        in-stream glyph atoms', then its floats' contents' (see
        _iter_doc_structures)."""
        for g in getattr(page, "glyphs", []) or []:
            st = getattr(g, "structure", None)
            if st is not None:
                yield st
        for fo in getattr(page, "floats", None) or []:
            st = getattr(getattr(fo, "content", None), "structure", None)
            if st is not None:
                yield st

    def _doc_needs_mathtools(self, doc):
        """_doc_needs_mathtools_steps run to its end: its answer, at once."""
        return drive(self._doc_needs_mathtools_steps(doc))

    def _doc_needs_mathtools_steps(self, doc):
        """True iff any math structure anywhere in the document needs the
        mathtools package -- currently only a right-brace (rcases) cases.
        Walks nested structures too (a right-brace cases nested inside
        another structure, a table cell, a figure, a rich text-box body,
        or any of those placed as a page FLOAT -- at any combination of
        depth and nesting, finding P3-H2, 2026-09-02 + 2026-09-04 audits --
        still forces the package), defaulting to False on any malformed
        atom -- the same defensive, recursive scan as _doc_emits_scalebox.
        Delegates document-wide enumeration to _iter_doc_structures, so
        this and _doc_max_matrix_cols can never drift on what counts as a
        top-level structure.  A step generator (monolith_core.resumable)
        whose value is that answer, pausing before every page (its pages'
        structures enumerated by _iter_page_structures, in
        _iter_doc_structures' order)."""
        for page in getattr(doc, "pages", []) or []:
            yield
            for st in self._iter_page_structures(page):
                if self._struct_needs_mathtools(st):
                    return True
        return False

    def _scan_math_tree(self, st, node, combine, done):
        """Single authoritative recursive walk of a math-structure tree, shared
        by both preamble signal scans -- _struct_needs_mathtools and
        _struct_max_matrix_cols -- so their traversal can never drift out of
        sync.  ``node(st)`` yields this node's own signal contribution;
        ``combine(acc, child)`` folds a child's result into the accumulator;
        ``done(acc)`` is the early-out test -- needs_mathtools short-circuits
        the instant it is satisfied (as the hand-written scan did with its
        ``return True``), while the max-cols scan passes a never-true test and
        folds the whole tree.  Four node shapes are recognized, checked in
        this order: a table (discriminated by has_cell_override, walked
        through its cells); a Figure (finding P3-H2, 2026-09-02 audit --
        discriminated by its own `.primitives` list, walked through each
        primitive's `.structure` when present -- the seam a MathFigurePrimitive
        uses to wrap a real math structure inside a figure); a TextBoxModel
        (finding P3-H2 -- discriminated by its own `.body_glyphs` list, walked
        through each glyph's `.structure` when present -- the seam a
        MathContainer uses to sit inside a rich text-box body); and, as the
        final fallback, an ordinary math structure walked through its editable
        slots.  Table/Figure/TextBoxModel are mutually exclusive attribute
        shapes (confirmed by reading all three classes: neither Figure nor
        TextBoxModel defines has_cell_override, cells, or editable_slots;
        TextBoxModel has no .primitives; Figure has no .body_glyphs), so
        checking them in this fixed order never misclassifies a node.
        Because every node recognized here is reached by recursing back into
        this same method, a figure nested inside a table cell, or math nested
        inside a figure nested inside a table cell, resolves through the
        identical dispatch at whatever depth it sits -- no separate handling
        is needed for combinations of these shapes.  Each guarded/unguarded
        try boundary, the short-circuit, and the accumulate-so-far fallback
        reproduce the original two hand-written walks branch-for-branch on
        every path this method already covered, including on a malformed atom
        that trips a fail-safe branch -- the two new shapes are additive, nothing
        already covered changed."""
        acc = node(st)
        if done(acc):
            return acc
        cell_marker = getattr(st, "has_cell_override", None)
        if callable(cell_marker):
            for row in getattr(st, "cells", []) or []:
                for cell in row:
                    child = getattr(cell, "structure", None)
                    if child is not None:
                        acc = combine(
                            acc,
                            self._scan_math_tree(child, node, combine, done))
                        if done(acc):
                            return acc
            return acc
        primitives = getattr(st, "primitives", None)
        if primitives is not None:
            for prim in primitives or []:
                child = getattr(prim, "structure", None)
                if child is None:
                    continue
                acc = combine(
                    acc, self._scan_math_tree(child, node, combine, done))
                if done(acc):
                    return acc
            return acc
        body_glyphs = getattr(st, "body_glyphs", None)
        if body_glyphs is not None:
            for gg in body_glyphs or []:
                child = getattr(gg, "structure", None)
                if child is None:
                    continue
                acc = combine(
                    acc, self._scan_math_tree(child, node, combine, done))
                if done(acc):
                    return acc
            return acc
        slots_getter = getattr(st, "editable_slots", None)
        if not callable(slots_getter):
            return acc
        slots = slots_getter()
        for slot in slots:
            for gg in (slot.get() or []):
                child = getattr(gg, "structure", None)
                if child is None:
                    continue
                acc = combine(
                    acc, self._scan_math_tree(child, node, combine, done))
                if done(acc):
                    return acc
        return acc

    def _struct_needs_mathtools(self, st):
        """True iff `st` or any structure nested in its editable slots, table
        cells, figure primitives, or text-box body (finding P3-H2, 2026-09-02
        audit) needs the mathtools package.  A structure declares its own need
        through a requires_mathtools() method (a right-brace cases, a uniform
        non-center matrix, an over/underbrace); tables, figures, and text
        boxes are each walked through their own child seam.  Delegates the
        traversal to _scan_math_tree -- the single skeleton it shares with
        _struct_max_matrix_cols -- folding with OR and short-circuiting the
        instant a need is found, exactly as the former stand-alone recursion
        did."""
        def node(s):
            req = getattr(s, "requires_mathtools", None)
            return bool(req()) if callable(req) else False
        return self._scan_math_tree(
            st, node, lambda acc, child: acc or child, lambda acc: acc)

    def _doc_max_matrix_cols(self, doc):
        """_doc_max_matrix_cols_steps run to its end: its answer, at once."""
        return drive(self._doc_max_matrix_cols_steps(doc))

    def _doc_max_matrix_cols_steps(self, doc):
        """The largest MaxMatrixCols-limited matrix width anywhere in the
        document (0 if none).  Walks nested structures, table cells, figure
        primitives, text-box bodies, and any of those placed as a page
        FLOAT (finding P3-H2, 2026-09-02 + 2026-09-04 audits) via the same
        _iter_doc_structures enumeration _doc_needs_mathtools uses, so a
        wide matrix nested inside another structure, a table cell, a
        figure, a rich text-box body, or a float is still found.  The
        export preamble raises MaxMatrixCols to this value when it exceeds
        amsmath's default of 10, so a wide matrix compiles instead of
        failing with an 'Extra alignment tab' error.  A step generator
        (monolith_core.resumable) whose value is that width, pausing before
        every page."""
        best = 0
        for page in getattr(doc, "pages", []) or []:
            yield
            for st in self._iter_page_structures(page):
                c = self._struct_max_matrix_cols(st)
                if c > best:
                    best = c
        return best

    def _struct_max_matrix_cols(self, st):
        """The largest MaxMatrixCols-limited matrix width in st or any
        structure nested in its editable slots, table cells, figure
        primitives, or text-box body (0 if none; finding P3-H2, 2026-09-02
        audit).  A matrix declares its limited width through a
        matrix_env_cols() method (0 when it emits an uncapped array); every
        other structure contributes only through its nested children.
        Delegates the traversal to _scan_math_tree -- the single skeleton it
        shares with _struct_needs_mathtools -- folding with max and never
        short-circuiting, so the whole tree's widest matrix is found, exactly
        as the former stand-alone recursion did."""
        def node(s):
            cols = getattr(s, "matrix_env_cols", None)
            if callable(cols):
                n = cols()
                if isinstance(n, int) and n > 0:
                    return n
            return 0
        return self._scan_math_tree(
            st, node, lambda acc, child: max(acc, child), lambda acc: False)

    def _float_content_latex(self, content):
        """The LaTeX a float's content contributes as a TikZ node body, wrapped
        exactly as the in-stream builder wraps the same glyph: math in ``$...$``
        (a node's text is typeset in text mode, so math must be re-entered),
        a figure's ``tikzpicture`` / a table's ``tabular`` verbatim (block
        content, not inline math).  A future container that follows the core
        float contract (a structure with ``to_latex``) takes the generic body
        path; serialization failure is terminal rather than silently removing
        user content.  A plain glyph is emitted through the line serializer.
        Only an atom whose established serializer intentionally emits no ink
        (for example ``\\nocite``) returns ``None``.  ``float_export_node``
        remains purely geometric: it wraps a ready string and never inspects the
        glyph."""
        structure = getattr(content, "structure", None)
        if isinstance(content, MathContainer):
            # F9 (Principle I -- float size honored): a math float renders at
            # the atom's OWN size, not the shipout overlay's ambient body
            # size.  Reuse the in-stream true-size wrapper, which emits
            # {\fontsize{...}{...}\selectfont $...$} -- the \fontsize restores
            # the size the canvas drew the float at (including a uniform
            # resize, carried on the atom's size_pt), and the inner $...$ still
            # re-enters math mode inside the node's text-mode body.
            return self._required_atom_latex(
                "math_float", lambda: self._inline_math_latex(content))
        if isinstance(content, CitationGlyph):
            return self._citation_latex(content) or None
        if isinstance(content, EquationRefGlyph):
            label = self._eq_label(getattr(content, "eq_key", None))
            if not label:
                raise RuntimeError(
                    "equation-reference float has no exportable key")
            return "\\eqref{%s}" % label
        if structure is None:
            body, _size = self._emit_line_content([content])
            return body or None
        body = self._required_atom_latex(
            type(content).__name__.removesuffix("Container").lower()
            + "_float", getattr(structure, "to_latex", None))
        if isinstance(content, TableContainer):
            # Geometry-faithful grid (mirrors the canvas draw()): the table is
            # emitted at its OWN per-column / per-row geometry, NOT a
            # content-sized tabular that \resizebox then stretches to the float
            # box (which distorts every cell and glyph).  size_pt is the table's
            # body point size, carried on the container exactly like a math
            # float's size.  Legacy third-party structures without the optional
            # to_tikz protocol retain their generic body; once that protocol is
            # present, a fault or empty result is terminal rather than a silent
            # fidelity downgrade.
            #
            # F-3: the grid is asked for in the PostScript-point forms the
            # canvas model already works in -- an [x=1bp,y=1bp] frame, bp stroke
            # widths, and a \fontsize converted by _texpt (that argument is
            # unitless and read as TeX pt, where bp is not available).  The
            # picture is then at true physical size by construction, and the
            # \scalebox{72.27/72} the overlay used to wrap it in is gone.
            #
            # That wrapper was not wrong -- a \scalebox is a pure ratio and
            # corrected the picture's default TeX-point frame after the fact --
            # but it corrected a whole rendered box rather than the numbers, so
            # the grid's own coordinates were quantized in TeX points first.
            # Measured on a 2x2 grid at 11.0 pt, read out of the compiled
            # content stream with the scalebox matrix applied: grid width was
            # 34 sp off the canvas box and the internal rule 17 sp off; asking
            # for the bp forms brings those to 3 sp and 1 sp.
            #
            # This is the INNER picture, whose coordinates are TikZ paths -- the
            # code path where a bp frame is measurably better.  It says nothing
            # about the enclosing float overlay, which places NODES and stays on
            # its pre-multiplied [x=1pt,y=1pt] frame for the opposite measured
            # reason (see _border_tikz_body for both figures side by side).
            to_tikz = getattr(structure, "to_tikz", None)
            if not callable(to_tikz):
                return body

            def table_geometry():
                size = float(getattr(content, "size_pt", BODY_SIZE_PT))
                return to_tikz(
                    size,
                    frame_options="x=1bp,y=1bp",
                    length_unit="bp",
                    font_size_pt=self._texpt(size))

            return self._required_atom_latex(
                "table_float_geometry", table_geometry)
        if isinstance(content, TextBoxContainer):
            # Geometry-faithful text block (mirrors the canvas draw()): the box
            # is emitted at its OWN size in the PostScript-point forms the canvas
            # model works in -- an [x=1bp,y=1bp] frame, bp stroke widths, and a
            # \fontsize converted by _texpt (that argument is unitless and read
            # as TeX pt, where bp is not available) -- so its border, header bar,
            # fill, dividers, and every wrapped body line land at true physical
            # size and at the exact positions the canvas drew (TextBoxModel
            # .to_tikz places each body run by the SAME _body_visual the canvas
            # consumes, so it never re-wraps).  The picture is at true physical
            # size by construction, so the overlay wraps it in no \resizebox --
            # a text box, like a table, falls through _page_floats_overlay_latex
            # unmodified and is placed by float_export_node at its canvas box.
            #
            # size_pt is the box's body point size, carried on the container
            # exactly like a math / table float's size.  This is the branch whose
            # absence dropped every text box from the PDF: unmatched content fell
            # to the `return None` below and was skipped.  A legacy third-party
            # structure without the optional to_tikz protocol retains `body`;
            # faults from an implemented protocol are terminal and observable.
            to_tikz = getattr(structure, "to_tikz", None)
            if not callable(to_tikz):
                return body

            def text_box_geometry():
                size = float(getattr(content, "size_pt", BODY_SIZE_PT))
                return to_tikz(
                    size,
                    frame_options="x=1bp,y=1bp",
                    length_unit="bp",
                    font_size_pt=self._texpt(size))

            return self._required_atom_latex(
                "text_box_float_geometry", text_box_geometry)
        if isinstance(content, FigureContainer):
            return body
        # Core's FloatingObject deliberately accepts future glyph/container
        # types.  Their public structure serializer is sufficient for a node
        # body even when this Qt exporter has no type-specific geometry tuning.
        return body

    def _plan_float_anchors(self, page, doc, placed, lines, page_idx):
        """Plan the ``\\tikzmark`` anchors that pin each float's vertical
        position to its nearest body line (Fix 1).

        Returns ``(line_marks, float_anchors)``: ``line_marks`` maps a line's
        index in ``lines`` -> the ``\\tikzmark{<id>}`` string to inject at that
        line's start; ``float_anchors`` maps ``id(float)`` -> ``(mark_id,
        dy_pt)`` for the overlay.  ``dy_pt`` is the signed vertical offset (TeX
        pt, y-up) from the line baseline to the float centre, namely
        ``(baseline_canvas - centre_canvas) * _PS_PT_TO_TEX_PT``, computed from
        the CLAMPED float box (the same ``contain_float`` the overlay draws at)
        so the planned offset matches the drawn node.  Each float is matched to
        the line whose canvas baseline is nearest its centre; floats sharing a
        nearest line share that line's single mark.

        Returns ``({}, {})`` -- no mark emitted, overlay stays absolute -- when
        the page has no float, when ``placed`` is unavailable (a headless /
        page-view-less export), or when no body line carries a usable baseline.
        Fully guarded so anchor planning never breaks an export.
        """
        try:
            floats = getattr(page, "floats", None) or []
        except Exception:
            return {}, {}
        if not floats or placed is None:
            return {}, {}
        # Each non-empty body line's canvas baseline (PS pt, y measured down
        # from the page top), keyed by the line's index in ``lines``.
        baselines = []  # list of (line_pos, baseline_pt)
        for line_pos, item in enumerate(lines):
            if item == "__CLEARPAGE__":
                continue
            try:
                _line_glyphs, idxs = item
            except Exception:
                continue
            if not idxs:
                continue
            fi = idxs[0]
            if not (0 <= fi < len(placed)):
                continue
            by = getattr(placed[fi], "y_baseline_pt", None)
            if by is None:
                continue
            try:
                baselines.append((line_pos, float(by)))
            except (TypeError, ValueError):
                continue
        if not baselines:
            return {}, {}
        _F = self._PS_PT_TO_TEX_PT
        clamp = (getattr(doc, "contain_float", None)
                 if doc is not None else None)
        line_marks = {}
        float_anchors = {}
        for fo in floats:
            cfo = fo
            if clamp is not None:
                try:
                    cfo = clamp(fo)
                except Exception:
                    cfo = fo
            try:
                centre = float(cfo.y_pt) + float(cfo.h_pt) / 2.0
            except (TypeError, ValueError, AttributeError):
                continue
            best_pos, best_by = min(
                baselines, key=lambda pb: abs(pb[1] - centre))
            mark_id = "qfaP%dL%d" % (page_idx, best_pos)
            dy_pt = (best_by - centre) * _F
            line_marks[best_pos] = "\\tikzmark{%s}" % mark_id
            float_anchors[id(fo)] = (mark_id, dy_pt)
        return line_marks, float_anchors

    def _page_body_nodes(self, page, doc, lines, placed, col_w_pt, page_h_pt,
                         caret_positions=None, soft_starts=None):
        """_page_body_nodes_steps run to its end: the page's body nodes, at
        once."""
        return drive(self._page_body_nodes_steps(
            page, doc, lines, placed, col_w_pt, page_h_pt, caret_positions,
            soft_starts))

    def _page_body_nodes_steps(self, page, doc, lines, placed, col_w_pt,
                               page_h_pt, caret_positions=None,
                               soft_starts=None):
        """Absolute-position TikZ node strings for a page's body lines, each
        placed at its EXACT canvas baseline (``placed[i].y_baseline_pt``) and
        left edge (``placed[i].x_pt``) in the overlay's lower-left / y-up / pt
        frame -- the SAME frame ``_page_floats_overlay_latex`` places floats in.

        ``caret_positions`` is the canvas flow's per-insertion-point band list
        (``_page_align_geometry``'s third return); it lets a line that WRAPS a
        free-placed float be split on the same vertical band the canvas wrapped
        on, so the node path reproduces the float wrap exactly as the flowed
        ``\\par`` loop already does (see ``_line_node_segments``).  ``None`` (an
        older / headless flow result) simply drops to the placed-ink-extent band
        the float split falls back to, so nothing regresses.

        WHY: the flowed ``\\par`` emission positions each line RELATIVE to the
        previous one via ``\\baselineskip``.  Wherever a line's real typeset
        footprint exceeds that skip -- a rule/separator line whose core
        ``to_latex()`` is a multi-``\\par`` ``\\hrulefill`` construct, or a
        reset boundary -- TeX's ``\\lineskip`` adds the excess and every line
        below shifts down off its canvas baseline; the accumulated error is what
        drops later text onto the page-absolute floats.  Reading each line's
        canvas baseline directly and placing the line THERE removes the
        accumulation entirely: text and floats then share one coordinate system
        and cannot drift apart, independent of packages, glyph counts, float
        placement, margins, line-height or gap -- the same geometric-identity
        principle the float overlay already applies, extended to text.

        Returns a list of node strings, or ``None`` to tell the caller to keep
        the historic flowed emission byte-for-byte.  ``None`` (fall back) when:
        the placed geometry is unavailable (headless / page-view-less export);
        diagnostic instrumentation is active (its per-line source map keys on
        the flowed pieces); the page carries a numbered-equation line (its own
        environment is not node-placeable here); a line carries an inline
        block atom (a figure/table ``to_latex`` is not node-safe); or any
        line's first glyph lacks a usable placed baseline.  So any page this
        cannot place absolutely is unchanged -- the guarantee that this can
        never render worse than the current export.  A manual page break is
        no reason to fall back: it stands only at the start or the end of a
        page (``layout._page_break_cut``), places nothing, and the page
        transition ends the page.

        A blank line emits no node: its vertical space is already carried in the
        NEXT real line's absolute baseline (the canvas advanced past it when it
        computed that baseline), so folding it in is exact.  A rule/separator
        line carries ``\\par`` (core's ``line_break`` ``to_latex()``), which
        cannot sit in a bare node, so its content -- taken VERBATIM, this module
        never parses or edits core's rule LaTeX -- is wrapped in a fixed-width
        ``minipage`` at the same baseline.  Units match the float overlay:
        every PS-pt value is pre-multiplied by ``_PS_PT_TO_TEX_PT`` so it renders
        at its exact PS-pt position in the ``[x=1pt,y=1pt]`` frame.

        A step generator (monolith_core.resumable) whose value is that list
        (or None): it pauses before every line it places, each line's
        emission being the unit of its work."""
        if placed is None or page_h_pt is None or col_w_pt is None:
            return None
        if getattr(self, "_diag_instrument", False):
            return None
        try:
            _col_w_tex = float(col_w_pt) * self._PS_PT_TO_TEX_PT
        except (TypeError, ValueError):
            return None
        _F = self._PS_PT_TO_TEX_PT
        _ph = float(page_h_pt)
        # The page's float exclusion boxes (same clamped source the flow used),
        # resolved once so a line that wraps a float is split on its on-canvas
        # runs.  None for a float-free page -> the split below is skipped and
        # every line keeps its historic emission byte-for-byte.
        _fbs = self._page_float_boxes(page, doc)
        # The characters of citations broken across lines, in reading
        # order (_citation_lines): before the text of a line they open, or
        # a line of their own.
        lines, cite_prefixes = self._citation_lines(page, lines)
        nodes = []
        for line in lines:
            yield
            if isinstance(line, _CitationLine):
                nodes.append(self._citation_line_node(line.marks, _ph, _F))
                continue
            if line == "__CLEARPAGE__":
                # A manual page break stands only at a page's start or end --
                # the flow ends the page after the first break that has content
                # before it (layout._page_break_cut) -- so it places nothing
                # here: the canvas set the lines around it at their baselines,
                # and the page transition is what ends the page.
                continue
            try:
                line_glyphs, line_idxs = line
            except (TypeError, ValueError):
                return None
            if (len(line_glyphs) == 1
                    and self._is_numbered_display_eq(line_glyphs[0])):
                return None
            if not line_glyphs:
                continue  # blank line: space folded into next line's baseline
            if any(isinstance(g, FigureContainer) for g in line_glyphs):
                return None  # inline block atom is not node-safe -> flow it
            if not line_idxs:
                return None
            _fi = line_idxs[0]
            if not (0 <= _fi < len(placed)) or placed[_fi] is None:
                return None
            _by = getattr(placed[_fi], "y_baseline_pt", None)
            _bx = getattr(placed[_fi], "x_pt", None)
            if _by is None or _bx is None:
                return None
            try:
                baseline_pt = float(_by)
                x_pt = float(_bx)
            except (TypeError, ValueError):
                return None
            line_text, line_base_pt = self._emit_line_content(
                line_glyphs, footnote_marks=True)
            _is_block = (
                len(line_glyphs) == 1
                and isinstance(line_glyphs[0], MathContainer)
                and getattr(getattr(line_glyphs[0], "structure", None),
                            "KIND", None) == "line_break")
            _cx = x_pt * _F
            _cy = (_ph - baseline_pt) * _F
            _sz = self._texpt(line_base_pt)
            if _is_block:
                _struct = getattr(line_glyphs[0], "structure", None)
                # Decorative separators (sine / sawtooth / tick / dashed) draw as
                # bare TikZ \draw ops in THIS overlay's OWN picture, via a scope
                # shifted to the atom's placed baseline -- NOT a tikzpicture set
                # inside the node's minipage, which would nest a picture inside
                # the overlay's picture (the fragile construct that stalled the
                # compile).  Core owns the shape (decoration_ops, from the shared
                # point spec); this layer owns the placement (the shift) and the
                # colour -- the SAME colour wrap the minipage path below uses.  A
                # rule / symbol style returns None here and takes the unchanged
                # minipage path, byte-for-byte as before.
                _dec_ops = None
                if _struct is not None:
                    _dops = getattr(_struct, "decoration_ops", None)
                    if callable(_dops):
                        try:
                            _dec_ops = _dops()
                        except Exception as exc:
                            record_exception(
                                "export_pdf", "emit_line_decoration", exc)
                            raise RuntimeError(
                                "line decoration could not be serialized"
                            ) from exc
                if _dec_ops is not None:
                    _lb_spec = self._latex_color_spec(
                        getattr(line_glyphs[0], "color", None))
                    _scope_body = ("{\\color%s %s}" % (_lb_spec, _dec_ops)
                                   if _lb_spec else _dec_ops)
                    nodes.append(
                        "  \\begin{scope}[shift={(%.6f,%.6f)}]%s"
                        "\\end{scope}\n" % (_cx, _cy, _scope_body))
                    continue
                # A rule/separator's flowed to_latex() bakes in a leading \par
                # and a trailing \par\vspace -- flow spacing that shoves the
                # visible rule ~1-2 lines up when the whole string is dropped in
                # a fixed-position node.  Absolute placement supplies the
                # position, so take the BARE visible rule (core owns the form via
                # to_latex_bare(); this layer never parses core's rule LaTeX) and
                # set it in a fixed-width minipage so \hrulefill still stretches.
                # Fall back to the flowed content only if the bare form is
                # unavailable -- never worse than before.
                _bare = None
                if _struct is not None:
                    try:
                        _bare = _struct.to_latex_bare()
                    except Exception as exc:
                        record_exception(
                            "export_pdf", "emit_line_break", exc)
                        raise RuntimeError(
                            "line break could not be serialized"
                        ) from exc
                _rule_body = _bare if _bare is not None else line_text
                # Color it with its glyph color -- the SAME wrap the flowed
                # path (_emit_line_content) and text runs use, so a colored rule
                # exports in color on the node path too.  None -> unwrapped,
                # byte-identical to the pre-color output.
                _lb_spec = self._latex_color_spec(
                    getattr(line_glyphs[0], "color", None))
                if _lb_spec:
                    _rule_body = "{\\color%s %s}" % (_lb_spec, _rule_body)
                body = (
                    "\\begin{minipage}[b]{%.6fpt}"
                    "\\fontsize{%.6f}{%.6f}\\selectfont %s\\end{minipage}"
                    % (_col_w_tex, _sz, _sz * 1.2, _rule_body))
            else:
                # HONOR the canvas's horizontal placement WITHIN the line, not
                # only at its left edge.  The whole-line emission leaves every
                # inter-word gap to TeX, and TeX (a) DISCARDS the space(s) that
                # begin a run right after that run's \selectfont control word --
                # so a plain space carried across a colour / size / family change
                # vanishes (the exported "GOLD STANDARD" -> "GOLDSTANDARD") --
                # and (b) COLLAPSES any run of spaces to a single interword glue
                # -- so a deliberate multi-space gap shrinks to one.  A line that
                # WRAPS a free-placed float carries a THIRD gap the whole-line
                # emission also erases: the empty band between the run left of the
                # float and the run right of it (the canvas's _line_band_segments
                # carve).  With no plain space at that break -- a long unbroken
                # run -- the whole line was emitted continuously from its left
                # edge and printed straight through the float.  Split the line at
                # BOTH the float carve AND its plain-space gaps and pin each run
                # at its EXACT canvas x with the same \makebox[0pt][l]{\hspace*{..}}
                # idiom the float / expression node paths already use
                # (_line_float_segments / _line_expression_segments), so every
                # kind of gap -- float band, dropped plain space, collapsed space
                # run -- becomes the MEASURED gap between pinned segments, immune
                # to gobbling, collapse AND the float overlay.  Each segment's
                # text is the SAME _emit_line_content used for the whole line, so
                # no run styling (colour / size / family / decoration) is
                # duplicated.  _line_node_segments returns None for a line with no
                # float wrap and no interior plain-space gap (<= 1 segment) or
                # unusable geometry, so such a line -- and any segment that fails
                # to emit -- falls back to the byte-for-byte whole-line body,
                # never rendering worse than before.
                # Carry the line's per-line bullet marker into the node, through
                # the SAME _line_bullet_prefix builder the flowed path and the
                # canvas painter use -- so canvas, flowed export and this overlay
                # share one bullet source and cannot diverge (the flowed path
                # emits it at commands.py's line_text assembly; the node path
                # omitted it, which dropped every marker on the overlay export).
                # absolute_x=True because the node is seated at the line's EXACT
                # canvas x (already past the reserved bullet box), so the marker
                # takes the hanging zero-advance form and lands in the gutter with
                # its right edge at that x; a soft-wrapped continuation emits ""
                # (its node already sits at the indented x), exactly as the flowed
                # path suppresses the repeated marker.  Empty string for every
                # unbulleted line, so those nodes stay byte-for-byte unchanged.
                _bullet = self._line_bullet_prefix(
                    line_glyphs,
                    is_continuation=bool(
                        line_idxs and line_idxs[0] in (soft_starts or ())),
                    absolute_x=True)
                # A line opening with the continuation of a citation broken
                # across lines: its characters first, each a box of no
                # width at its x from the line's first glyph.
                _cprefix = cite_prefixes.get(line_idxs[0])
                if _cprefix is not None:
                    _bullet += self._citation_marks_latex(_cprefix, x_pt)
                _wsegs = self._line_node_segments(
                    line_glyphs, line_idxs, placed, caret_positions, _fbs)
                if _wsegs is None:
                    body = ("\\fontsize{%.6f}{%.6f}\\selectfont %s%s"
                            % (_sz, _sz, _bullet, line_text))
                else:
                    _seg_parts = []
                    for _seg_glyphs, _seg_first in _wsegs:
                        yield
                        try:
                            _seg_tex, _ = self._emit_line_content(
                                _seg_glyphs, footnote_marks=True)
                        except Exception as exc:
                            record_exception(
                                "export_pdf", "emit_segmented_line", exc)
                            raise RuntimeError(
                                "segmented line could not be serialized"
                            ) from exc
                        _off = self._texpt(
                            float(placed[_seg_first].x_pt) - x_pt)
                        _seg_parts.append(
                            "\\makebox[0pt][l]{\\hspace*{%.6fpt}%s}"
                            % (_off, _seg_tex))
                    body = ("\\fontsize{%.6f}{%.6f}\\selectfont %s%s"
                            % (_sz, _sz, _bullet, "".join(_seg_parts)))
            # The node's box is its text's box, so its base west anchor is the
            # text's origin: no inner or outer sep, and no minimum width -- a
            # line set as segments holds only zero-width boxes, and TikZ's
            # default 1pt minimum width would widen such a node and centre
            # the text in it, every glyph 0.5pt right of its canvas x.
            nodes.append(
                "  \\node[anchor=base west, inner sep=0pt, outer sep=0pt, "
                "minimum width=0pt] "
                "at (%.6f,%.6f) {%s};\n" % (_cx, _cy, body))
        nodes.extend(self._page_hyphen_nodes(page, _ph, _F))
        nodes.extend(self._page_footnote_nodes(page, _ph, _F))
        nodes.extend(self._page_margin_note_nodes(page, _ph, _F))
        return nodes

    def _set_glyphs_node(self, glyphs, x_tex, y_tex, all_ligatures=False):
        """The node string setting ``glyphs`` (``_emit_line_content``; a
        citation's text with ``all_ligatures``) with its base west at
        ``(x_tex, y_tex)`` in the overlay's frame, at the size they are set
        in -- the one node a placed piece of text is."""
        text, base_pt = self._emit_line_content(glyphs,
                                                all_ligatures=all_ligatures)
        size = self._texpt(base_pt)
        return ("  \\node[anchor=base west, inner sep=0pt, outer sep=0pt, "
                "minimum width=0pt] "
                "at (%.6f,%.6f) {\\fontsize{%.6f}{%.6f}\\selectfont %s};\n"
                % (x_tex, y_tex, size, size, text))

    def _page_hyphen_nodes(self, page, page_h_pt, factor):
        """Node strings setting the page's justified-line hyphens exactly
        where the canvas paints them (from the page view's own flow:
        ``_page_align_geometry``): each ``(x_pt, y_baseline_pt, size_pt,
        bold, family, shape)`` a hyphen in the face of the word it ends --
        that family, weight and shape at that size -- on that baseline.
        Empty for a page with none."""
        entry = getattr(self, "_page_hyphens", {}).get(id(page))
        if entry is None or entry[0] is not page:
            return []
        return [self._set_glyphs_node(
                    [Glyph("-", bold=bold, size_pt_override=size_pt,
                           family=family, shape=shape)],
                    x_pt * factor, (page_h_pt - baseline_pt) * factor)
                for x_pt, baseline_pt, size_pt, bold, family, shape
                in entry[1]]

    def _page_footnote_nodes(self, page, page_h_pt, factor):
        """Node strings placing the page's footnotes exactly where the canvas
        set them (``_page_align_geometry``'s area, from the page view's own
        flow): article's rule as a filled rectangle, then every note piece as
        a node on its canvas baseline, its text emitted by
        ``_emit_line_content`` -- a script glyph or mark at the size it is set
        in, not raised again (the canvas baseline already carries the raise).
        Empty for a page with no footnotes."""
        entry = getattr(self, "_page_footnote_areas", {}).get(id(page))
        if entry is None or entry[0] is not page or entry[1] is None \
                or entry[1][0] is None:
            return []
        area, top_pt, col_x_pt, _carry = entry[1]
        rule_x, rule_top, rule_w, rule_h = area.rule
        nodes = ["  \\fill (%.6f,%.6f) rectangle (%.6f,%.6f);\n" % (
            (col_x_pt + rule_x) * factor,
            (page_h_pt - (top_pt + rule_top + rule_h)) * factor,
            (col_x_pt + rule_x + rule_w) * factor,
            (page_h_pt - (top_pt + rule_top)) * factor)]
        nodes.extend(self._note_piece_nodes(area.pieces, col_x_pt, top_pt,
                                            page_h_pt, factor))
        return nodes

    def _note_piece_nodes(self, pieces, x0_pt, top_pt, page_h_pt, factor):
        """Node strings placing a note's pieces (``footnote_layout.NotePiece``)
        at ``x_pt`` from ``x0_pt`` and ``baseline_pt`` from ``top_pt``, each
        on its canvas baseline, its text emitted by ``_emit_line_content`` --
        a script glyph or mark at the size it is set in, not raised again (the
        canvas baseline already carries the raise): the one piece emitter of
        footnotes and margin notes."""
        nodes = []
        pieces = list(pieces)
        # What each citation character a piece sets paints, by citation:
        # (id of the citation, its character's index) -> the piece's paint.
        cite_paints = {(id(p.glyph), p.cite_char): p.paint for p in pieces
                       if p.cite_char is not None and p.paint is not None}
        index = 0
        while index < len(pieces):
            piece = pieces[index]
            source = piece.glyph
            baseline_pt = piece.baseline_pt
            index += 1
            whole_ligatures = False
            if piece.mark is not None:
                glyphs = [Glyph(ch, size_pt_override=piece.size_pt)
                          for ch in piece.mark]
            elif (isinstance(source, CitationGlyph) and not piece.hyphen
                  and piece.cite_char is not None):
                # A citation's character, where its note's line set it (the
                # piece's baseline carries its lift): in its own face and
                # size.
                engine = self._citation_engine
                try:
                    box = (engine[0].citation_box(source, piece.size_pt,
                                                  engine[1])
                           if engine is not None else None)
                except Exception:
                    box = None
                if box is None or not 0 <= piece.cite_char < len(box.chars):
                    continue

                def paint_of(i, source=source, box=box):
                    hit = cite_paints.get((id(source), i))
                    return hit if hit is not None else box.chars[i].paint
                glyphs = self._citation_piece_glyphs(source, box,
                                                     piece.cite_char,
                                                     paint_of)
                if glyphs is None:
                    continue
                whole_ligatures = True
            elif piece.hyphen and piece.face is not None:
                # A hyphen ending a line inside a citation's word: in that
                # word's face, at its size.
                family, bold, shape = piece.face
                glyphs = [Glyph("-", bold=bold, family=family, shape=shape,
                                color=getattr(source, "color", None),
                                size_pt_override=piece.size_pt)]
            elif (source is not None and not piece.hyphen
                  and not hasattr(getattr(source, "structure", None),
                                  "get_size")
                  and not isinstance(source, MathContainer)
                  and getattr(source, "math", False)):
                # A formula's atom on one line -- an operator name's letters,
                # a glyph, a script: an element of inline_formulas, the one
                # reading of a formula's atoms the flow's spacing and the
                # export's placement share -- one node on the line's
                # baseline where the canvas set it, as the page's line pins
                # each (_line_space_segments): the canvas sets the glue between
                # them, stretched or shrunk with its line, each script where
                # TeX's make_scripts puts it (a stacked pair's second box set
                # back over the first) and each italic correction.
                line_pt = piece.baseline_pt + piece.lift_pt
                end = index
                while (end < len(pieces)
                       and pieces[end].glyph is not None
                       and not pieces[end].hyphen
                       and pieces[end].mark is None
                       and getattr(pieces[end].glyph, "math", False)
                       and not isinstance(pieces[end].glyph, MathContainer)
                       and abs(pieces[end].baseline_pt
                               + pieces[end].lift_pt - line_pt) < 1e-9):
                    end += 1
                run = [source] + [pieces[k].glyph for k in range(index, end)]
                last = 0
                for _lo, _hi, elements in inline_formulas(run, 0,
                                                          MathContainer):
                    if elements and elements[0][0] == 0:
                        last = elements[0][1]
                    break
                glyphs = run[:last + 1]
                index += last
                baseline_pt = line_pt
            elif source is not None and not piece.hyphen and (
                    isinstance(source, MathContainer)
                    or hasattr(getattr(source, "structure", None),
                               "get_size")):
                # A formula's structure, a citation, a reference: emitted as
                # the page's line emits it, on its baseline.
                glyphs = [source]
            elif not piece.hyphen and piece.paint == "":
                # A character a ligature before it took: the ligature's
                # piece sets it.
                continue
            elif not piece.hyphen and piece.paint is not None:
                # The first character of a ligature TeX's main loop made:
                # the characters it joins (it and the pieces after it that
                # paint nothing), which pdflatex joins into that same
                # ligature.
                members = [source.char]
                ahead = index
                while (ahead < len(pieces) and pieces[ahead].paint == ""
                       and not pieces[ahead].hyphen
                       and pieces[ahead].glyph is not None):
                    members.append(pieces[ahead].glyph.char)
                    ahead += 1
                glyphs = _ligature_glyphs(
                    piece.paint, members, bold=source.bold,
                    family=source.family, shape=source.shape,
                    color=source.color, size_pt=piece.size_pt)
            else:
                glyphs = [Glyph("-" if piece.hyphen else source.char,
                                bold=source.bold, family=source.family,
                                shape=source.shape, color=source.color,
                                size_pt_override=piece.size_pt)]
            nodes.append(self._set_glyphs_node(
                glyphs, (x0_pt + piece.x_pt) * factor,
                (page_h_pt - (top_pt + baseline_pt)) * factor,
                all_ligatures=whole_ligatures))
        return nodes

    def _page_margin_note_nodes(self, page, page_h_pt, factor):
        """Node strings placing the page's margin notes exactly where the
        canvas placed them (``FlowEngine.margin_notes``, from the page view's
        own flow): each note's pieces from its box's left edge and first
        baseline. Empty for a page with none."""
        entry = getattr(self, "_page_margin_notes", {}).get(id(page))
        if entry is None or entry[0] is not page or entry[1] is None:
            return []
        nodes = []
        for placement in entry[1]:
            nodes.extend(self._note_piece_nodes(
                placement.box.pieces, placement.x_pt, placement.baseline_pt,
                page_h_pt, factor))
        return nodes

    def _page_top_latex(self, baseline_pt):
        """What opens a flowed page so its first line's baseline stands
        ``baseline_pt`` below the text block's top: a rule of no height (the
        page's first box, which TeX's \\topskip glue stands above), the
        distance less \\topskip below it, and no depth above the line --
        which, set at a \\baselineskip of zero with the canvas's advance
        honoured (_CANVAS_ADVANCE_LATEX), then has its baseline there,
        whatever its height."""
        return ("\n\\hrule height0pt\\nobreak"
                "\\vskip\\dimexpr %.6fpt-\\topskip\\relax"
                "\\prevdepth=0pt\n" % self._texpt(baseline_pt))

    def _page_notes_placed(self, page):
        """Whether the page view's own flow set ``page``'s footnotes and its
        margin notes (_page_align_geometry: FlowEngine.footnote_area and
        margin_notes, without a fault), so they can be placed where the
        canvas set them (_page_footnote_nodes, _page_margin_note_nodes)."""
        notes = getattr(self, "_page_footnote_areas", {}).get(id(page))
        margins = getattr(self, "_page_margin_notes", {}).get(id(page))
        return (notes is not None and notes[0] is page
                and notes[1] is not None
                and margins is not None and margins[0] is page
                and margins[1] is not None)

    def _line_hyphen(self, page, placed, line_idxs):
        """The hyphen ending the body line whose glyphs are ``line_idxs``
        (``placed`` their placements) -- ``(x_pt, y_baseline_pt, size_pt,
        bold, family, shape)``, as _page_hyphen_nodes sets it -- or None:
        the page's justified-line hyphen standing on the line's baseline
        (its first glyph's, a script's raise taken off)."""
        entry = getattr(self, "_page_hyphens", {}).get(id(page))
        if entry is None or entry[0] is not page or not line_idxs:
            return None
        first = placed[line_idxs[0]]
        base = float(first.y_baseline_pt) + float(first.sup_lift_pt)
        for hyphen in entry[1]:
            # On the line's baseline (layout.BASELINE_TOL_PT): the flow set
            # both from it.
            if abs(float(hyphen[1]) - base) <= BASELINE_TOL_PT:
                return hyphen
        return None

    def _pinnable_line(self, line_glyphs, line_idxs, placed):
        """Whether the flowed emission can pin the body line ``line_glyphs``
        (``line_idxs`` their indices into ``placed``) where the canvas set
        it: its geometry at hand (each glyph's index, its first glyph's
        placement), and no block in it -- a figure, or a rule (a
        ``line_break`` structure), each of which LaTeX sets as a paragraph
        of its own."""
        if (placed is None or not line_glyphs or not line_idxs
                or len(line_glyphs) != len(line_idxs)):
            return False
        first = line_idxs[0]
        if not (0 <= first < len(placed)) or placed[first] is None:
            return False
        for g in line_glyphs:
            if isinstance(g, FigureContainer):
                return False
            if (isinstance(g, MathContainer)
                    and getattr(getattr(g, "structure", None), "KIND",
                                None) == "line_break"):
                return False
        return True

    def _line_space_segments(self, line_glyphs, line_idxs, placed):
        """Split a body line into maximal segments for the node path, each
        returned as ``(segment_glyphs, segment_first_placed_idx)`` so
        ``_page_body_nodes`` can pin every segment at its EXACT canvas x with
        the same ``\\makebox[0pt][l]{\\hspace*{..}}`` idiom the float /
        expression node paths already apply (``_line_float_segments`` /
        ``_line_expression_segments``).

        A "plain" space is ``char == ' '`` -- or a no-break space -- carrying
        no underline and no box: an inter-word glue whose only role is
        horizontal advance, which the canvas may have stretched or shrunk to
        justify the line.  It is a SPLIT POINT -- dropped from emission and
        reproduced as the measured gap between the pinned segments on either
        side -- so it can neither be discarded after a ``\\selectfont``
        control word, nor collapsed with its neighbours, nor set at its
        natural width by TeX.  A space carrying an underline or box is NOT a
        split point: its decoration must render across the gap, so it stays
        inside its segment and emits exactly as before.  A run of consecutive
        plain spaces collapses to a single split (the whole run's advance is
        carried by the next segment's canvas x), which is precisely how a
        deliberate wide gap is reproduced instead of collapsing to one
        interword glue.  A line break and a soft hyphen set nothing and are
        dropped the same way.

        A formula is pinned element by element (``layout.inline_formulas``:
        each glyph, each script, an operator name, a structure its own
        segment, and the text after the formula a segment of its own): the
        canvas sets the glue between a formula's atoms -- stretched or shrunk
        on a justified line -- and each script and italic correction where
        TeX's rules put them, so each element is placed where the canvas set
        it.  So is a URL's character xurl's \\Urlmuskip glue stands before
        (url_breaks: ``glue``), which the canvas stretches on a justified
        line (its page's _url_marks, read in the formula it stands in).

        Returns ``None`` -- telling the caller to keep the whole-line emission
        byte-for-byte -- when the placed geometry is unusable, when the two index
        lists do not correspond, or when the line yields at most one segment
        that starts the line (no gap to honor).  A single segment
        after a LEADING plain space is returned: the canvas sets that space's
        advance before the text, while TeX discards a space that opens the
        whole-line emission, which would seat the text that advance to the
        left.  Only each segment's FIRST glyph is pinned, so only its placed x
        is required; a segment whose first glyph lacks a usable placed x makes
        the whole line fall back."""
        if (placed is None or not line_glyphs or not line_idxs
                or len(line_glyphs) != len(line_idxs)):
            return None
        # Where a formula's element (a glyph, a script, an operator name, a
        # structure), or the text after a formula, begins.
        starts = set()
        for _lo, hi, elements in inline_formulas(line_glyphs, 0,
                                                 MathContainer):
            for first, _last, _kind, _level in elements:
                starts.add(first)
            if hi < len(line_glyphs):
                starts.add(hi)
        for pos, g in enumerate(line_glyphs):
            mark = self._url_marks.get(id(g)) if is_url(g) else None
            if mark is not None and mark[3]:
                starts.add(pos)
        segs = []
        cur_glyphs = []
        cur_first = None
        for pos, (g, gi) in enumerate(zip(line_glyphs, line_idxs)):
            ch = getattr(g, "char", None)
            is_split = (
                (ch == " " or ch == "\u00a0")
                and getattr(g, "underline", None) is None
                and getattr(g, "box", None) is None) or (
                ch in LINE_BREAK_CHARS or ch == "\u00ad")
            if is_split:
                if cur_glyphs:
                    segs.append((cur_glyphs, cur_first))
                    cur_glyphs = []
                    cur_first = None
                continue
            # A list item's label and its text are apart by \labelsep: the
            # text begins a segment of its own, pinned where the canvas set
            # it.
            if cur_glyphs and (getattr(g, "list_label", None)
                               != getattr(cur_glyphs[-1], "list_label",
                                          None)):
                segs.append((cur_glyphs, cur_first))
                cur_glyphs = []
                cur_first = None
            if pos in starts and cur_glyphs:
                segs.append((cur_glyphs, cur_first))
                cur_glyphs = []
                cur_first = None
            if cur_first is None:
                # First glyph of a new segment -- it is the one pinned, so its
                # placed x must exist; otherwise the line cannot be pinned safely.
                if (not (0 <= gi < len(placed)) or placed[gi] is None
                        or getattr(placed[gi], "x_pt", None) is None):
                    return None
                cur_first = gi
            cur_glyphs.append(g)
        if cur_glyphs:
            segs.append((cur_glyphs, cur_first))
        if len(segs) >= 2 or (segs and segs[0][1] != line_idxs[0]):
            return segs
        return None

    def _line_node_segments(self, line_glyphs, line_idxs, placed,
                            caret_positions, float_boxes):
        """The node path's per-line segmentation, split at BOTH the float carve
        AND plain-space gaps, each run returned as ``(segment_glyphs,
        segment_first_placed_idx)`` for ``_page_body_nodes`` to pin at its exact
        canvas x.

        This is the node-path counterpart of the flowed loop, which already
        pins ``_line_float_segments`` runs.  It COMPOSES the two existing,
        tested splitters and derives no split predicate of its own:
        ``_line_float_segments`` (float gaps, via ``_is_float_gap`` on the
        canvas band) gives the coarse left/right runs around every float, and
        ``_line_space_segments`` (plain spaces) then refines each float run so an
        interior space is still honored.  A line clear of floats takes the plain
        ``_line_space_segments`` path unchanged; a line with neither a float wrap
        nor an interior plain space yields ``None``, so ``_page_body_nodes``
        keeps its whole-line emission byte-for-byte and every float-free /
        space-free line and every non-float document is unaffected.

        ``_line_float_segments`` partitions the line with NO glyph dropped, so
        its runs tile ``line_idxs`` in order and each run's index slice is
        recovered by position; a run whose slice fails that check is emitted
        whole (no space refinement) rather than mis-sliced, so this can never
        render worse than the float split alone."""
        _fsegs = self._line_float_segments(
            line_glyphs, line_idxs, placed, caret_positions, float_boxes)
        if _fsegs is None:
            # No float wrap on this line: the historic plain-space split, exactly
            # as before (byte-for-byte for every float-free line).
            return self._line_space_segments(line_glyphs, line_idxs, placed)
        out = []
        pos = 0
        for _seg_glyphs, _seg_first in _fsegs:
            _n = len(_seg_glyphs)
            _seg_idxs = line_idxs[pos:pos + _n]
            pos += _n
            if len(_seg_idxs) != _n or (_seg_idxs and _seg_idxs[0] != _seg_first):
                # Alignment guard (never expected: the float split tiles the line
                # with no drops).  Keep the float run whole rather than risk a
                # mis-sliced space refinement.
                out.append((_seg_glyphs, _seg_first))
                continue
            _ssegs = self._line_space_segments(_seg_glyphs, _seg_idxs, placed)
            if _ssegs is None:
                out.append((_seg_glyphs, _seg_first))
            else:
                out.extend(_ssegs)
        return out if len(out) >= 2 else None

    def _page_floats_overlay_latex(self, page, page_h_pt, anchors=None,
                                   body_nodes=None):
        """One eso-pic FOREGROUND shipout overlay (current page only) holding
        a positioned, rotated TikZ node per float on ``page``, drawn ON TOP of
        the flowed text.  Returns "" when the page has no exportable float, so
        a float-free page's source is byte-for-byte unchanged.  Floats are
        emitted back-to-front by z-order (the same order the canvas paints
        them); each float's content is serialised by ``_float_content_latex``
        (math in ``$...$``, figure/table verbatim, anything non-visual skipped)
        and positioned by the pure ``float_export_node``.  A float whose
        content cannot export is skipped rather than breaking the page (the
        same fail-safe stance as the line emitter).

        ``anchors`` (Fix 1), when given, maps ``id(float)`` -> ``(mark_id,
        dy_pt)`` for floats whose vertical position should track a body line's
        ``\\tikzmark`` instead of being page-absolute.  An anchored float keeps
        its page-absolute horizontal placement but takes its y from
        ``pic cs:<mark_id>`` + ``dy_pt`` (see ``float_export_node_anchored``);
        any float absent from ``anchors`` (or all of them when ``anchors`` is
        None/empty -- e.g. a headless export) uses the original absolute node,
        so that path is unchanged.  When any node is anchored the overlay's
        ``tikzpicture`` gains ``remember picture`` (required for ``pic cs:``)."""
        floats = getattr(page, "floats", None) or []
        _body_nodes = list(body_nodes) if body_nodes else []
        if not floats and not _body_nodes:
            return ""
        anchors = anchors or {}
        from monolith_core.float_layer import (
            floats_in_paint_order, float_export_node,
            float_export_node_anchored)
        # Re-apply the canvas's OWN margin containment on the export path.
        # contain_float is the single chokepoint that enforces "a free float
        # can never leave the margins" on the canvas (insert / drag / resize /
        # paste / load all pass through it).  It is NOT re-run at export, so a
        # float whose stored box is not wholly inside the current printable
        # rectangle -- e.g. a tall figure near the page bottom, or a float
        # loaded under different margins -- renders past the margin and off the
        # page in the PDF even though the canvas clamps it.  Running each float
        # back through the same containment here pins it wholly inside the
        # margins, exactly as the canvas does.  It is idempotent: a float
        # already legal is returned unchanged, so a correctly-placed float's
        # emitted node is byte-for-byte identical (no regression).  Fully
        # A missing document or containment failure is terminal: silently using
        # a different box would make planning and emitted fingerprints diverge.
        _doc = self._x.document
        if _doc is None:
            raise RuntimeError("export document is unavailable")
        nodes = []
        used_anchor = False
        for fo in floats_in_paint_order(floats):
            # WP-PB-6: a Package Block has no inline LaTeX (a LatexBlock has no
            # to_latex()); its body is the \MonolithPDF of its staged PDF,
            # computed in the block branch below after the box is clamped.  Every
            # other float takes the unchanged inline path.
            is_block = isinstance(fo.content, LatexBlockContainer)
            # A media float, like a Package Block, has no inline LaTeX: its body
            # is the \includegraphics of its staged bytes, computed in the media
            # branch below after the box is clamped.  Both skip the inline path.
            is_media = isinstance(fo.content, MediaContainer)
            if not is_block and not is_media:
                body = self._float_content_latex(fo.content)
                if not body:
                    continue
            else:
                body = None
            cfo = fo
            if _doc is not None and hasattr(_doc, "contain_float"):
                cfo = _doc.contain_float(fo)
            # UNIT FIX (F3 geometry, the same gap the font path closes via
            # _texpt): the overlay tikzpicture below is declared [x=1pt,y=1pt],
            # i.e. TeX points (1/72.27 in), but a float's box is in PostScript
            # points (1/72 in).  A raw PS-pt value read in that frame lands at
            # 72/72.27 ~= 99.6% of its intended distance AND size.  Pre-multiply
            # every PS-pt dimension that enters the overlay -- placement (x, y,
            # page height for the y-flip) AND content size (w, h) -- by
            # _PS_PT_TO_TEX_PT, so each value, read as TeX pt, renders at the
            # exact PS-pt position and size the canvas drew
            # (value*72.27/72 at 1/72.27 in == value at 1/72 in).
            _F = self._PS_PT_TO_TEX_PT
            x_tex = float(cfo.x_pt) * _F
            y_tex = float(cfo.y_pt) * _F
            w_tex = float(cfo.w_pt) * _F
            h_tex = float(cfo.h_pt) * _F
            page_h_tex = float(page_h_pt) * _F
            # A figure/table float draws at its CONTENT's resized size: the
            # canvas scales the drawing into the (clamped) box, so the export
            # must too, or a shrunk figure would print at full size and run past
            # its margins.
            #
            # FIGURE: emit the figure RESIZED to the box -- figure.resized()
            # scales primitive coordinates AND stroke widths exactly as the
            # canvas paints (the inline path), so the PDF reproduces the canvas
            # including stroke weight, and the emitted paths use far less TeX
            # memory than wrapping the intrinsic picture in \resizebox (which
            # reads the whole picture as one macro argument and can exhaust
            # main memory on a dense figure).  A HEAVY figure already compiled
            # to its own PDF -- its fingerprint is in self._staged_figures --
            # is placed with \MonolithPDF instead, so the main compile
            # never re-typesets its thousands of paths.  A heavy figure that
            # externalisation TRIED and failed to compile (externalisation
            # active, no staged PDF) is SKIPPED rather than inlined, since
            # inlining a figure dense enough to need externalising would
            # exhaust memory and abort the whole export -- the same
            # skip-bad-float fail-safe used elsewhere here.  If the figure
            # cannot be analysed (an unexpected structure), the prior
            # \resizebox wrap is the fallback, so this path never regresses.
            #
            # TABLE: unchanged -- a tabular has no drawing model to resize, so
            # it is scaled to its box with \resizebox exactly as before.  Math
            # floats are left alone: they carry their size through the atom's
            # font size, so their box already matches.
            if is_block:
                # WP-PB-6: place the block's staged standalone PDF with
                # \MonolithPDF at the (clamped) box, exactly as a staged
                # heavy figure -- an explicit width/height keeps it exact
                # regardless of the embedded PDF's MediaBox rounding.  If the
                # block did not stage (compile pending or failed), skip it: a
                # block has no inline form and is never inlined.  The node then
                # goes through the SAME float_export_node placement below.
                block = getattr(cfo.content, "structure", None)
                staged = getattr(self, "_staged_figures", {})
                try:
                    _bfp = block.fingerprint() if block is not None else None
                except Exception as exc:
                    raise RuntimeError(
                        "package-block fingerprint could not be computed"
                    ) from exc
                if _bfp is not None and _bfp in staged:
                    body = ("\\MonolithPDF{%s}{%.6fpt}{%.6fpt}"
                            % (staged[_bfp], w_tex, h_tex))
                else:
                    raise RuntimeError(
                        "required package-block PDF was not staged")
            elif is_media:
                # A media float has no inline LaTeX: its body is the
                # \includegraphics of its original bytes, staged into the working
                # directory by _stage_media_assets, placed at the (clamped) box
                # in the SAME TeX-pt units as every other float so it reproduces
                # the canvas float box.  The placement's Exif orientation is
                # emitted in the body by media_float_latex -- the same transform
                # the canvas applies; the float's own rotation is applied by the
                # node below (getattr(cfo, "rot", ...)) exactly as the canvas
                # spins the image about the float centre.
                # When the asset could not be staged (bytes unavailable or an
                # unsupported format) or carries a crop that cannot be
                # represented, a visible reserved frame the size of the box is
                # emitted instead -- never a silent drop, and matching the
                # canvas's outline placeholder for the same conditions.
                image = getattr(
                    getattr(cfo.content, "structure", None), "image", None)
                name = None
                latex_page = None
                viewport = None
                if image is not None:
                    try:
                        entry = self._staged_media.get(
                            self._media_stage_key(image))
                    except Exception:
                        entry = None
                    if entry is not None:
                        name, latex_page, viewport = entry
                if name is not None:
                    body = media_export.media_float_latex(
                        name, w_tex, h_tex,
                        getattr(image, "source_orientation", 1),
                        page=latex_page, viewport=viewport)
                else:
                    self._export_debug("media.placeholder")
                    self._mark_media_placeholder("media_float_placeholder")
                    body = media_export.media_placeholder_latex(w_tex, h_tex)
            elif isinstance(cfo.content, FigureContainer):
                struct = getattr(cfo.content, "structure", None)
                figbody = None
                if struct is not None and hasattr(struct, "resized"):
                    try:
                        from monolith_core import figure_export as _fx
                        from monolith_qt.qt_metrics import QtFontMetrics
                        plan = _fx.analyze_figure(
                            struct, w_tex, h_tex,
                            font_metrics=QtFontMetrics())
                    except Exception as exc:
                        raise RuntimeError(
                            "figure export analysis failed") from exc
                    if plan is not None:
                        staged = getattr(self, "_staged_figures", {})
                        if plan.heavy and plan.fingerprint in staged:
                            # Force the staged PDF to its true PS-pt physical
                            # size.  The staged page is already this size (its
                            # paperwidth was set from the same scaled box), and
                            # an explicit width/height keeps it exact regardless
                            # of the embedded PDF's MediaBox rounding.
                            figbody = (
                                "\\MonolithPDF{%s}{%.6fpt}{%.6fpt}"
                                % (staged[plan.fingerprint], w_tex, h_tex))
                        elif (plan.heavy
                              and getattr(self, "_externalize_active", False)):
                            raise RuntimeError(
                                "required heavy-figure PDF was not staged")
                        else:
                            figbody = plan.latex
                if figbody is not None:
                    body = figbody
                else:
                    try:
                        body = ("\\resizebox{%.6fpt}{%.6fpt}{%s}"
                                % (w_tex, h_tex, body))
                    except Exception:
                        pass
            elif isinstance(cfo.content, TableContainer):
                # `body` here is the table's geometry-faithful TikZ grid
                # (to_tikz, via _float_content_latex), already requested in the
                # PostScript-point forms and therefore already at true physical
                # size.  Nothing is applied to it here.
                #
                # This replaces a \scalebox{72.27/72} wrapper, which corrected
                # the grid's default TeX-point frame after the fact; correcting
                # the numbers at their source instead measured 34 sp -> 3 sp on
                # the grid's width (see _float_content_latex).  The earlier
                # \resizebox{w}{h} that the scalebox itself superseded stretched
                # a content-sized tabular to the float box and distorted every
                # cell and glyph; none of the three is needed now.
                pass
            try:
                _anchor = anchors.get(id(fo))
                if _anchor is not None:
                    # Anchored: horizontal stays page-absolute (cx, the same
                    # centre the absolute node uses), vertical tracks the body
                    # line's \tikzmark.  _anchor = (mark_id, dy_pt) was planned
                    # from the CLAMPED cfo and the line baseline, scaled by F.
                    mark_id, dy_pt = _anchor
                    cx = x_tex + w_tex / 2.0
                    nodes.append(float_export_node_anchored(
                        body, cx, dy_pt, mark_id, getattr(cfo, "rot", 0.0)))
                    used_anchor = True
                else:
                    # Absolute placement.  Position fed in the SAME
                    # TeX-pt-equivalent units as the size above, so the node
                    # centre (x + w/2, page_h - (y + h/2)) lands at the canvas's
                    # exact PS-pt position in the [x=1pt,y=1pt] frame.  Rotation
                    # is in degrees (unit-independent), passed through unchanged.
                    nodes.append(float_export_node(
                        body, x_tex, y_tex, w_tex, h_tex,
                        getattr(cfo, "rot", 0.0), page_h_tex))
            except Exception as exc:
                raise RuntimeError(
                    "float content could not be placed for PDF export"
                ) from exc
        if not nodes and not _body_nodes:
            return ""
        # remember picture is required for the anchored nodes' pic cs: lookups
        # and is added ONLY when at least one node is anchored, so an
        # absolute-only overlay (the historic path) is byte-for-byte unchanged.
        opts = ("x=1pt,y=1pt,overlay,remember picture"
                if used_anchor else "x=1pt,y=1pt,overlay")
        # Body text nodes are emitted FIRST so the floats paint ON TOP of them,
        # exactly as the canvas paints floats over the flowed text.  With text
        # placed at its true canvas baselines the two do not overlap, so the
        # order is faithful either way.
        return (
            "\n\\AddToShipoutPictureFG*{%\n"
            "  \\AtPageLowerLeft{%\n"
            "    \\begin{tikzpicture}[" + opts + "]\n"
            + "".join(_body_nodes)
            + "".join(nodes)
            + "    \\end{tikzpicture}}}\n"
        )

    # -- canvas->PDF fidelity helpers ----------------------------------

    def _font_family_latex(self, family, engine=None):
        """LaTeX font-switch command for a glyph family, or "" for the
        default serif.

        With engine=="xelatex" (Stage C, 2026-09-04): a family mapped in
        _FAMILY_FONTSPEC returns the declared \\newfontfamily command
        (e.g. "\\monofontB") whose definition the preamble emits, so the
        run is set in that genuinely distinct font; the command NAME is
        derived by the SAME _fontspec_command_name helper the preamble uses,
        so the two can never disagree.  A family that is the fontspec main
        default, or is unmapped, returns "" (the run stays in the document
        main font) -- never a raw \\fontfamily NFSS code, which xelatex does
        not honor for these OpenType families.

        With engine None or "pdflatex" (every caller before Stage C, and
        every caller after it that still passes nothing): byte-for-byte the
        original behavior -- the NFSS \\fontfamily code, then the serif/sans/
        mono name-guess fallback."""
        if not family:
            return ""
        if engine == "xelatex":
            fontspec_name = self._FAMILY_FONTSPEC.get(family)
            if (fontspec_name is not None
                    and fontspec_name != self._FONTSPEC_MAIN_DEFAULT):
                return "\\" + self._fontspec_command_name(fontspec_name)
            return ""
        code = self._FAMILY_NFSS.get(family)
        if code is not None:
            return "\\fontfamily{" + code + "}\\selectfont"
        low = str(family).lower()
        if ("sans" in low or "heros" in low or "helvet" in low
                or "arial" in low):
            return "\\sffamily"
        if ("mono" in low or "cursor" in low or "courier" in low
                or "typewriter" in low or "consol" in low):
            return "\\ttfamily"
        return ""

    def _family_requires_xelatex(self, family):
        """True iff `family` has no genuine pdflatex representation and can
        only render distinctly via the xelatex/fontspec path (Stage B,
        2026-09-04).

        Derived from the two curated maps rather than a third, independently
        maintained list: a family qualifies iff it has a real fontspec name
        (_FAMILY_FONTSPEC) that differs from the xelatex main-font default
        (a family THAT IS the default needs no engine switch to render
        correctly), AND its pdflatex NFSS code (_FAMILY_NFSS) is the
        Latin-Modern-Roman alias -- meaning pdflatex has no distinct
        representation for it at all, only a fallback.  Today this computes
        to exactly "CMU Serif", "STIX Two Text", and "STIX".  All three map
        to lmr under pdflatex (P3-H4, 2026-09-02 audit) but, unlike a true
        alias, each has a real, separately-maintained OpenType font
        fontspec can select directly -- CMU Serif (CM-Unicode) is a genuine
        Computer Modern implementation distinct from Latin Modern; the
        earlier Stage C reasoning that treated CMU Serif as excluded here
        confused "pdflatex has no distinct code for it" (true) with
        "no distinct font exists for it" (false) -- corrected the same day,
        before this session moved on to other work."""
        if not family:
            return False
        fontspec_name = self._FAMILY_FONTSPEC.get(family)
        if fontspec_name is None or fontspec_name == self._FONTSPEC_MAIN_DEFAULT:
            return False
        return self._FAMILY_NFSS.get(family) == "lmr"

    def _select_export_engine(self, doc):
        """Stage B (2026-09-04): choose the TeX engine this export builds
        source for, based on whether the document actually uses a family
        that needs xelatex.

        Scans top-level page glyphs only.  A rich text box's body
        (TextBoxModel.body_glyphs) also carries a .family per glyph, and an
        earlier version of this method scanned it too, on the (wrong)
        assumption that nested font usage should be detected the same way
        P3-H2 correctly detects nested math.  Checked before shipping,
        against real source, not assumed: text_box_model.py's own text
        emission (_emit_text_node) sets only \\fontsize{}{}\\selectfont for
        every body run -- it has never emitted a font-FAMILY switch, under
        either engine, independent of anything built this session.  So a
        text box's body ignores .family entirely today; detecting STIX
        there and switching the whole document to xelatex would take on a
        real engine dependency for a font that still would not render in
        that text box either way.  That is a separate, genuine gap in
        text-box export (rich-body font-family switching was never built),
        worth its own work, not something this method should paper over by
        switching engines for no rendering benefit.  Figures are excluded
        for the reason already documented below; tables have no per-
        character font at all (table_model.py: a "text" cell is a bare
        string)."""
        return drive(self._select_export_engine_steps(doc))

    def _select_export_engine_steps(self, doc):
        """:meth:`_select_export_engine` as a step generator (monolith_core.
        resumable) whose value is the engine, its scans pausing before every
        page: "xelatex" when the document uses a family only xelatex renders
        or holds a character pdflatex cannot set (the second scan made only
        when the first finds nothing), else "pdflatex".  Scan failures
        propagate; choosing pdflatex without evidence can replace user text or
        font selection while still producing a nominally successful PDF."""
        if ((yield from self._document_uses_xelatex_family_steps(doc))
                or (yield from
                    self._document_needs_unicode_engine_steps(doc))):
            return "xelatex"
        return "pdflatex"

    def _document_uses_xelatex_family(self, doc):
        """_document_uses_xelatex_family_steps run to its end: its answer, at once."""
        return drive(self._document_uses_xelatex_family_steps(doc))

    def _document_uses_xelatex_family_steps(self, doc):
        """Whether a top-level page glyph uses a family only xelatex renders
        (:meth:`_family_requires_xelatex`) -- the case the fontspec font
        block serves; a document needing xelatex only for its scripts keeps
        pdflatex's own fonts instead (:meth:`_build_font_lines`).  A step
        generator (monolith_core.resumable) whose value is that answer,
        pausing before every page."""
        for page in getattr(doc, "pages", []) or []:
            yield
            for g in getattr(page, "glyphs", []) or []:
                # A footnote's note, and a margin note's texts, are text of
                # the document too.
                if isinstance(g, FootnoteContainer):
                    texts = g.structure.glyphs
                elif isinstance(g, MarginNoteContainer):
                    texts = list(g.structure.iter_glyphs())
                else:
                    texts = (g,)
                for text_glyph in texts:
                    if self._family_requires_xelatex(
                            getattr(text_glyph, "family", None)):
                        return True
        return False

    @staticmethod
    def _document_needs_unicode_engine(doc):
        """Whether the document's exported text holds a character pdflatex
        cannot set (``latex_escape.pdflatex_can_set``) -- in its body text,
        a table's text cells, or a text box, inline or floating -- which only
        the xelatex path, setting it as the canvas draws it
        (``script_fonts``), can export. Math glyphs export through the math
        vocabulary, not text, and are not text here."""
        return drive(
            ExportPdfCommand._document_needs_unicode_engine_steps(doc))

    @staticmethod
    def _document_needs_unicode_engine_steps(doc):
        """:meth:`_document_needs_unicode_engine` as a step generator
        (monolith_core.resumable) whose value is that answer, pausing before
        every page."""
        def text_of(content):
            structure = getattr(content, "structure", None)
            if isinstance(content, TableContainer) and structure is not None:
                for row in getattr(structure, "cells", ()) or ():
                    for cell in row:
                        if getattr(cell, "kind", None) == "text":
                            yield getattr(cell, "text", "") or ""
            elif isinstance(content, TextBoxContainer) \
                    and structure is not None:
                yield getattr(structure, "label", "") or ""
                for glyph in getattr(structure, "body_glyphs", ()) or ():
                    if not getattr(glyph, "structure", None):
                        yield getattr(glyph, "char", "") or ""

        for page in getattr(doc, "pages", []) or []:
            yield
            contents = list(getattr(page, "glyphs", []) or [])
            contents += [getattr(fo, "content", None)
                         for fo in getattr(page, "floats", []) or []]
            for g in contents:
                if isinstance(g, (TableContainer, TextBoxContainer)):
                    texts = text_of(g)
                elif isinstance(g, FootnoteContainer):
                    # A footnote's note is exported text of the document.
                    texts = (getattr(note_glyph, "char", "") or ""
                             for note_glyph in g.structure.glyphs)
                elif isinstance(g, MarginNoteContainer):
                    # So are a margin note's texts.
                    texts = (getattr(note_glyph, "char", "") or ""
                             for note_glyph in g.structure.iter_glyphs())
                elif (g is None or getattr(g, "math", False)
                        or getattr(g, "structure", None) is not None):
                    continue
                elif isinstance(g, Glyph) and (g.is_page_break()
                                               or g.char in LINE_BREAK_CHARS):
                    # A manual page break is no character of the text: the
                    # source closes its line and emits \clearpage for it
                    # (_compose_tex_pieces_steps), on either engine. Nor is an
                    # in-paragraph line break: it ends the canvas line the
                    # source sets, and the source writes nothing for it.
                    continue
                else:
                    texts = (getattr(g, "char", "") or "",)
                for text in texts:
                    if any(not pdflatex_can_set(ch) for ch in text):
                        return True
        return False

    @staticmethod
    def _fontspec_command_name(fontspec_name):
        """A deterministic, TeX-safe control-sequence name for a fontspec
        family (Stage C, 2026-09-04).  Used by BOTH the preamble
        (\\newfontfamily\\<name>{Family}) and the per-run switch
        (_font_family_latex), so they resolve to the identical command for
        the same family and can never drift.  Letters only (control-sequence
        names cannot contain digits or spaces), prefixed so it can never
        collide with a LaTeX primitive or a package command: "monofontfam"
        plus the family's alphabetic characters lower-cased.  Distinct
        families yield distinct names because the source name is appended
        verbatim (minus non-letters); two families differing only in
        non-letter characters are not present in _FAMILY_FONTSPEC, so this
        is exact for the curated set."""
        letters = "".join(c for c in fontspec_name.lower() if c.isalpha())
        return "monofontfam" + letters

    def _distinct_fontspec_families(self, doc):
        """_distinct_fontspec_families_steps run to its end: its answer, at once."""
        return drive(self._distinct_fontspec_families_steps(doc))

    def _distinct_fontspec_families_steps(self, doc):
        """The distinct, ordered list of (fontspec_name, command_name) pairs
        for every non-default font family actually used by a glyph anywhere
        in ``doc`` on the xelatex path (Stage C, 2026-09-04).  Drives the
        preamble's \\newfontfamily declarations: one per genuinely distinct
        family present, the main-default family excluded (it is the
        \\setmainfont, needing no separate command).  Order is first-
        appearance in reading order so the emitted preamble is deterministic
        for a given document.  A scan error propagates; returning an empty list
        would silently substitute the main font for explicitly selected user
        families.  A step generator (monolith_core.resumable) whose value is
        that list, pausing before every page."""
        seen = set()
        ordered = []
        for page in getattr(doc, "pages", []) or []:
            yield
            for g in getattr(page, "glyphs", []) or []:
                fam = getattr(g, "family", None)
                if not fam:
                    continue
                fontspec_name = self._FAMILY_FONTSPEC.get(fam)
                if fontspec_name is None:
                    continue
                if fontspec_name == self._FONTSPEC_MAIN_DEFAULT:
                    continue
                if fontspec_name in seen:
                    continue
                seen.add(fontspec_name)
                ordered.append(
                    (fontspec_name,
                     self._fontspec_command_name(fontspec_name)))
        return ordered

    def _font_block_is_fontspec_steps(self, doc, engine):
        """Whether the preamble's font block for ``engine`` is the fontspec
        and ``unicode-math`` block (:meth:`_build_font_lines`): xelatex for a
        document using a family only xelatex renders
        (:meth:`_document_uses_xelatex_family`). xelatex for scripts only
        keeps pdflatex's own fonts and loads neither; pdflatex never does.
        The one answer the font block, the package block
        (:meth:`_preamble_extras`: amssymb clashes with unicode-math alone)
        and the text encoding (pdflatex's characters written as its own
        commands) are each decided by. A step generator (monolith_core.
        resumable) whose value is that answer, the family scan pausing before
        every page; pdflatex scans nothing."""
        if engine != "xelatex":
            return False
        return (yield from self._document_uses_xelatex_family_steps(doc))

    def _build_font_lines(self, doc, engine):
        """_build_font_lines_steps run to its end: the font block, at
        once."""
        return drive(self._build_font_lines_steps(doc, engine))

    def _build_font_lines_steps(self, doc, engine):
        """The engine-dependent FONT block of the preamble (Stage C,
        2026-09-04) -- the ONLY part of the preamble that differs between
        pdflatex and xelatex; geometry, every conditional package, the
        border overlay and hyperref are identical across both engines and
        stay in _build_preamble, shared.

        pdflatex (default): the exact three lines the preamble always
        emitted -- inputenc(utf8) + fontenc(T1) + lmodern -- byte-for-byte
        unchanged, so a pdflatex export's preamble is identical to before
        Stage C.

        xelatex: fontspec + unicode-math, \\setmainfont to the document
        default face, \\setmathfont{Latin Modern Math} to anchor math
        fidelity to Latin Modern regardless of the text family, and one
        \\newfontfamily per distinct non-default family the document uses
        (from _distinct_fontspec_families), each named by
        _fontspec_command_name so the per-run switches resolve to it.

        A step generator (monolith_core.resumable) whose value is that
        block: the xelatex path's scans of the document pause before every
        page."""
        fontspec = yield from self._font_block_is_fontspec_steps(doc, engine)
        if engine == "xelatex" and not fontspec:
            # xelatex for scripts only: pdflatex's own fonts, kept -- T1 and
            # lmodern, with Latin Modern's TS1 definitions, which XeTeX does
            # not find for lmodern on its own -- so every Latin, accented and
            # companion character sets exactly as under pdflatex (written as
            # pdflatex's own commands: latex_escape._PDFLATEX_TEXT_COMMANDS),
            # and the script characters in the fonts script_fonts loads.
            return ("\\usepackage[T1]{fontenc}\n"
                    "\\usepackage{lmodern}\n"
                    "\\input{ts1lmr.fd}\n"
                    + FONT_LINE)
        if fontspec:
            lines = [
                "\\usepackage{fontspec}\n",
                _UNICODE_MATH_PACKAGE_LINE,
                "\\setmainfont{%s}\n" % self._FONTSPEC_MAIN_DEFAULT,
                "\\setmathfont{%s}\n" % self._FONTSPEC_MATH_FONT,
                FONT_LINE,
            ]
            families = yield from self._distinct_fontspec_families_steps(doc)
            for fontspec_name, cmd in families:
                lines.append(
                    "\\newfontfamily\\%s{%s}\n" % (cmd, fontspec_name))
            return "".join(lines)
        return (
            "\\usepackage[utf8]{inputenc}\n"
            "\\usepackage[T1]{fontenc}\n"
            "\\usepackage{lmodern}\n"
        )

    def _latex_color_spec(self, color):
        """xcolor model+spec (e.g. "[HTML]{FF0000}" or "{red}") for a
        colour, or None when it can't be mapped safely (-> LaTeX default
        black, exactly how baseline body text already exports)."""
        if not color:
            return None
        c = str(color).strip()
        if c.startswith("#") and len(c) == 7:
            try:
                int(c[1:], 16)
            except ValueError:
                return None
            return "[HTML]{" + c[1:].upper() + "}"
        cl = c.lower()
        if cl == "grey":
            cl = "gray"
        _named = {"red", "green", "blue", "cyan", "magenta", "yellow",
                  "black", "white", "gray", "orange", "purple", "brown",
                  "violet", "pink", "teal", "lime", "olive"}
        if cl in _named:
            return "{" + cl + "}"
        return None

    def _color_wrap(self, color, inner):
        """Wrap inner LaTeX in \\textcolor when the colour maps; else
        return it unchanged."""
        spec = self._latex_color_spec(color)
        if spec is None:
            return inner
        return "\\textcolor" + spec + "{" + inner + "}"

    # Canvas sizes are PostScript points (1/72 in); LaTeX reads a
    # fontsize argument as TeX points (1/72.27 in).  Multiply a canvas
    # point size by this to emit the TeX-point value that renders at the
    # SAME physical size, so a 12 PS-pt canvas glyph is a 12 PS-pt glyph in
    # the PDF.  Geometry already converts via /72 (to inches); this closes
    # the same unit gap on the font side (F3 true-size mapping).  The
    # second fontsize arg (leading) is converted the same way (F6:
    # math_spacing.export_leading_pt), so the two arguments are one unit.
    _PS_PT_TO_TEX_PT = 72.27 / 72.0


    # What a flowed line set at the canvas's own baseline advance ends its
    # paragraph with: TeX then sets the line that advance below the one
    # before it whatever its box's height and the depth above it -- the
    # interline glue \baselineskip less them, never \lineskip (whose
    # \lineskiplimit no glue then falls below) -- as the canvas set it.
    # Set just before the line's \par, so it governs that line's interline
    # glue alone, and nothing set inside the line.
    _CANVAS_ADVANCE_LATEX = "\\lineskiplimit=-\\maxdimen"

    # Emitted-precision authority (WP-19.1).  Every float this class formats
    # into a TeX dimension or a \fontsize argument is emitted with THIS many
    # decimals.  It is a named constant, not a literal repeated at each site,
    # because two harnesses previously transcribed the format string and a
    # transcribed constant drifts (WP-15.6).  They now read this value.
    #
    # WHY SIX.  72.27/72 == 1.00375 exactly, so _texpt's fractional part is
    # ps * 3/800, which terminates at FIVE decimals for any integer size; six
    # costs one character and holds +-0.033 sp for a fractional one.  Below six
    # the loss is real and was measured: at %.3f a 30 pt display atom set
    # 80 sp narrow and 28 sp tall, and the emitted superscript raisebox landed
    # 1378 sp (12 pt) to 2463 sp (30 pt) below native pdflatex.  At six
    # decimals, measured by zref-savepos against native \textsuperscript, the
    # same raisebox lands within 1 sp -- the scaled point itself, which is the
    # floor.
    #
    # This is not a new choice.  This file already reached %.6f twice by
    # measurement -- the page-border overlay (was %.2f: "655 sp of
    # granularity") and the geometry paper/margin keys (were %.4f of an inch:
    # A4 78.7 sp, A5 119.1 sp) -- and both records are in the comments at those
    # sites.  WP-19.1 finished the sweep those two started.
    #
    # The second \fontsize (leading) argument of a math atom and of a text
    # run is written at this precision too, converted to TeX points as the
    # size is (F6, closed: math_spacing.export_leading_pt and
    # EXPORT_LEADING_DECIMALS, the precision the canvas scans it at).
    _TEX_DECIMALS = 6


    def _texpt(self, ps_pt):
        """Canvas PostScript-point size -> the TeX-point number that
        renders at the same physical size (F3 true-size mapping)."""
        return float(ps_pt) * self._PS_PT_TO_TEX_PT

    @staticmethod
    def _inline_block_box(glyph, doc):
        """``(size_pt, w_pt, h_pt, depth_pt)`` of a LaTeX block standing in
        the text flow of ``doc``: the point size of its glyph and the box the
        layout reserved for it at that size -- its in-flow box
        (:meth:`LatexBlock.flow_box_pt`), its measured box fitted to ``doc``'s
        printable rectangle -- and how far that box lies below the baseline.
        The one reading of that box, shared by the block's emission
        (:meth:`_inline_block_latex`) and the preamble's question whether such
        a block places a picture (:meth:`_doc_flows_block_pictures_steps`)."""
        block = glyph.structure
        size_pt = float(getattr(glyph, "size_pt", 12.0) or 12.0)
        printable_w, printable_h = doc.printable_dims_pt()
        w_pt, h_pt, depth_pt = block.flow_box_pt(
            size_pt, printable_w, printable_h)
        return size_pt, w_pt, h_pt, depth_pt

    @staticmethod
    def _inline_block_sets_nothing(block, w_pt, h_pt):
        """Whether an in-flow LaTeX block of box ``w_pt`` x ``h_pt`` is an
        inline construct whose box has no width or no height -- one that sets
        nothing to see, emitted as an invisible box of exactly its dimensions
        and never as a picture (:meth:`_inline_block_latex`).  Every other
        in-flow block places a picture: its staged PDF through
        ``\\MonolithPDF``, or the reserved frame while it has none."""
        return bool(getattr(block, "inline", False)) and (
            w_pt <= 0.0 or h_pt <= 0.0)

    def _inline_block_latex(self, glyph):
        """A LaTeX block standing in the text flow: its staged compiled PDF
        with ``\\MonolithPDF`` at the box the layout reserved (its in-flow
        box, :meth:`_inline_block_box`: the block's measured size fitted to
        the document's margins), with explicit width and height exactly as a
        block float is placed, seated on the baseline as an inline image is
        -- an inline formula lowered by its depth (the box's), as the canvas
        seats it and as TeX set it; a placeholder of that box when the block
        did not compile, so the text keeps the canvas's geometry."""
        block = glyph.structure
        _size_pt, w_pt, h_pt, depth_pt = self._inline_block_box(
            glyph, self._x.document)
        w_tex = self._texpt(w_pt)
        h_tex = self._texpt(h_pt)
        if self._inline_block_sets_nothing(block, w_pt, h_pt):
            # TeX's box has no width or no height -- a construct that sets
            # nothing to see: a picture cannot be placed at it, and an
            # invisible box of exactly its dimensions is what it is.
            return ("\\raisebox{-%.6fpt}{\\hbox to %.6fpt{\\vrule width 0pt "
                    "height %.6fpt depth 0pt\\hss}}"
                    % (self._texpt(depth_pt), w_tex, h_tex))
        try:
            fp = block.fingerprint()
        except Exception as exc:
            raise RuntimeError(
                "package-block fingerprint could not be computed") from exc
        staged = getattr(self, "_staged_figures", {})
        if fp is not None and fp in staged:
            body = ("\\MonolithPDF{%s}{%.6fpt}{%.6fpt}"
                    % (staged[fp], w_tex, h_tex))
        else:
            raise RuntimeError(
                "required package-block PDF was not staged")
        if getattr(block, "inline", False):
            return "\\raisebox{-%.6fpt}{%s}" % (self._texpt(depth_pt), body)
        return "\\raisebox{\\depth}{%s}" % body

    def _inline_media_latex(self, glyph):
        """The IN-PARAGRAPH emission of an inline image atom: its staged file
        (``_stage_media_assets`` stages inline images exactly as it stages media
        floats, under the same (asset, page, crop) key) placed at the canvas's
        reserved box -- ``ImageStructure.get_size``, in the model's PostScript
        points, converted by ``_texpt`` exactly as the float path converts its
        box -- through the same ``media_export.media_float_latex`` body, so the
        orientation, page and crop are expressed identically. The canvas seats
        the image's bottom edge on the baseline with no depth
        (``page_view._draw_media_atom``); ``\\raisebox{\\depth}`` does the same
        for the body, whose rotated forms can otherwise sit below the baseline.
        An image whose file could not be staged is placed as the same visible
        reserved frame a float gets -- never dropped, never the atom's
        placeholder character."""
        image = glyph.structure.image
        w_pt, h_pt = glyph.structure.get_size(
            float(getattr(glyph, "size_pt", 12.0) or 12.0), 1.0)
        w_tex = self._texpt(w_pt)
        h_tex = self._texpt(h_pt)
        entry = None
        try:
            entry = self._staged_media.get(self._media_stage_key(image))
        except Exception:
            entry = None
        if entry is None:
            self._export_debug("media.placeholder")
            self._mark_media_placeholder("inline_media_placeholder")
            body = media_export.media_placeholder_latex(w_tex, h_tex)
        else:
            name, latex_page, viewport = entry
            body = media_export.media_float_latex(
                name, w_tex, h_tex, getattr(image, "source_orientation", 1),
                page=latex_page, viewport=viewport)
        return "\\raisebox{\\depth}{%s}" % body

    def _inline_table_latex(self, container):
        """The IN-PARAGRAPH emission of a table atom (F-1): the same
        geometry-faithful TikZ grid the float path emits, placed in a box whose
        advance is exactly the canvas's reserved box.  Returns ``None`` when the
        table cannot be emitted this way, so the caller can fall back to the
        plain ``tabular`` and the export can never break.

        WHY NOT ``to_latex``.  The inline path used to emit a plain ``tabular``,
        whose cell widths come from LaTeX's own content sizing plus
        ``\\tabcolsep`` and whose row heights come from ``\\baselineskip`` --
        none of which is the canvas geometry.  Measured on a 2x2 grid of single
        letters at ``size_pt = 11.0`` (``article 11pt`` + ``lmodern``), against a
        canvas reserve of 41.8 x 41.8 PostScript pt: the ``tabular`` set
        ``\\wd`` = 2659269 sp and ``\\ht``+``\\dp`` = 1861220 sp, i.e. it was
        90409 sp narrow and 888458 sp short -- the height off by more than a
        third of the table.  The two paths were computing different objects.

        WHY NOT ``to_tikz`` VERBATIM.  ``to_tikz`` is written for the FLOAT
        path, which wraps it in ``\\resizebox{w_tex}{h_tex}`` in
        ``_page_floats_overlay_latex`` after pre-multiplying both dimensions by
        ``_PS_PT_TO_TEX_PT``.  That wrapper absorbs three conversions the method
        does not perform itself: its frame is declared in TeX points while its
        coordinates are the model's PostScript points, its ``\\fontsize``
        argument is the raw canvas size, and its stroke widths carry a ``pt``
        suffix.  The inline stream has no such wrapper, so emitting the picture
        verbatim leaves all three uncorrected -- measured ``\\wd`` = 2765619 sp
        on the same table, 15941 sp wide of the 2749678 sp target (a 72/72.27
        shortfall on the 41.8 pt grid, plus one full rule width of overhang).

        WHAT THIS EMITS.  The picture is asked for in the PostScript-point
        forms -- ``x=1bp,y=1bp`` (``bp`` is DEFINED as 1/72 in, so the model's
        numbers go through unconverted) and ``bp`` stroke widths -- with
        ``baseline=<baseline_descent_pt>bp,trim left=0bp`` lifting the picture's
        reference point to the axis-centred baseline (baseline_descent_pt above
        the grid origin), and with the ``\\fontsize`` number converted by
        ``_texpt`` (that argument is unitless and read as TeX pt, where ``bp`` is
        not available).  The picture's natural box is then one rule width larger
        than the grid on each axis, because TikZ centres a stroke on its path;
        the canvas overhangs its reserved box in exactly the same way
        (``TableModel.draw`` strokes each rule centred on the box boundary), and
        the canvas flow still advances by ``get_size`` alone.  So the enclosing
        box's ``\\wd`` / ``\\ht`` / ``\\dp`` are set explicitly to that reserve
        -- ``\\dp`` = baseline_ascent_pt and the depth = baseline_descent_pt (the axis-centred
        seat) -- and the rule ink is
        left to bleed outside it, which is precisely what the canvas paints.

        Measured with this emission over 320 cases -- every grid from 1x1 to
        4x4, bordered and borderless, at 8.0 / 10.0 / 11.0 / 12.0 / 17.28 pt,
        with both single-letter and mixed/empty/long cell text: worst ``\\wd``
        delta 1 sp, worst ``\\ht`` delta 1 sp, ``\\dp`` (as-emitted) exactly 0 throughout UNDER THE PRIOR BOTTOM-ANCHORED
        seat; the emission is now axis-centred (depth = baseline_descent_pt),
        re-verified against a real tabular,
        and no case over 1 sp.  The 1 sp is TeX's own ``bp`` -> ``sp``
        rounding and cannot be removed from this side.

        The box registers are assigned inside a group, so register 0 is restored
        at the closing brace and cannot collide with LaTeX's own scratch use of
        it; ``\\leavevmode`` guarantees the box joins a paragraph rather than
        being contributed to a vertical list when the table opens a line."""
        return self._inline_tikz_box_latex(container)

    def _inline_tikz_box_latex(self, container):
        """An atom set in the text flow as its structure's geometry-faithful
        ``tikzpicture`` (``to_tikz``) in a box of exactly the canvas's reserved
        size and seat -- a table (_inline_table_latex, whose docstring holds
        the measurements this emission rests on) or a text box: the picture in
        the PostScript-point forms, its baseline lifted by the structure's
        ``baseline_descent_pt``, the box's ``\\wd`` / ``\\ht`` / ``\\dp`` set to
        ``get_size``'s width and the structure's ``baseline_ascent_pt`` /
        ``baseline_descent_pt`` -- the seat the canvas draws it at, read from
        the structure, never recomputed here.  ``None`` means only that a legacy
        third-party structure does not implement the optional geometry protocol;
        a fault or empty result from an implemented protocol is terminal."""
        structure = getattr(container, "structure", None)
        if structure is None:
            return None
        to_tikz = getattr(structure, "to_tikz", None)
        ascent = getattr(structure, "baseline_ascent_pt", None)
        descent = getattr(structure, "baseline_descent_pt", None)
        if not all(callable(method) for method in
                   (to_tikz, ascent, descent)):
            return None
        kind = ("table" if isinstance(container, TableContainer)
                else "text_box" if isinstance(container, TextBoxContainer)
                else type(container).__name__.lower())

        def geometry_box():
            size_pt = float(getattr(container, "size_pt", BODY_SIZE_PT))
            w_pt, h_pt = structure.get_size(size_pt, 1.0)
            w_pt = float(w_pt)
            h_pt = float(h_pt)
            # The seat, read FROM the structure so the export shares one source
            # of truth with the canvas (its draw / baseline_ascent_pt /
            # baseline_descent_pt) and cannot drift: \ht = the structure's
            # ascent, \dp = its descent, and the picture's own baseline is lifted
            # that descent above its origin -- a table centred on the axis, a
            # text box wholly above the baseline (descent 0).  This method does
            # not recompute the seat itself -- it lives only in the model.
            asc_pt = float(ascent(size_pt))
            desc_pt = float(descent(size_pt))
            picture = to_tikz(
                size_pt,
                frame_options=("x=1bp,y=1bp,baseline=%.6fbp,trim left=0bp"
                               % desc_pt),
                length_unit="bp",
                font_size_pt=self._texpt(size_pt))
            if not picture:
                raise ValueError("geometry serializer returned no picture")
            return ("\\leavevmode{\\setbox0\\hbox{%s}"
                    "\\wd0=%.6fbp \\ht0=%.6fbp \\dp0=%.6fbp \\box0}"
                    % (picture, w_pt, asc_pt, desc_pt))

        return self._required_atom_latex(kind + "_geometry", geometry_box)

    def _script_metrics(self, base_size_pt, sup_level, sub_level, run_glyphs):
        """Return (effective_size_pt, baseline_offset_pt) for a body-text run at
        the given super/subscript level, reproducing FlowEngine.flow's canvas
        geometry from REAL Latin Modern metrics -- never fitted factors.

        Render size: LaTeX's \\DeclareMathSizes script / scriptscript ladder
        (math_declared_script_size_pt) -- the size pdflatex sets
        \\textsuperscript's \\sf@size content in (7 pt at a 10 pt base, capped at
        scriptscriptstyle for nested levels).

        Baseline shift: TeX Appendix-G rule 18 (glyph_script_lift_pt) --
        the sigma14 (sup2) / sigma16 (sub1) floor read from the SIZE-CORRECT OMS
        cut via the shared math-metrics provider (get_math_tfms, the SAME
        provider QtFontMetrics attaches to the canvas), maxed with each glyph's
        x-height clearance term.  pdflatex raises the whole \\mbox{run} by ONE
        shift taken from the run's box, so the run's \\raisebox is the extreme
        shift over its glyphs (highest for a superscript, deepest for a
        subscript) -- equal to every glyph's canvas lift wherever the floor
        governs (all superscripts; subscripts to within the floor), and equal to
        pdflatex's box shift for a mixed-height run.  Positive offset = raised.
        Matches the canvas and thus native pdflatex \\textsuperscript /
        \\textsubscript to <= 1 sp.

        A formula's script is shifted with its box, as the canvas shifts it
        (layout.formula_script_lifts: each script box by its own box, a
        stacked pair as TeX stacks it, display style's rule in a display):
        a run of it takes the shift of its glyphs -- the page's
        (``_script_lifts``), or, outside a page's emission, its own
        formulas' read from the run."""
        from monolith_core.math_engine import (
            glyph_script_lift_pt, math_declared_script_size_pt,
        )
        sup = int(sup_level) if sup_level else 0
        sub = int(sub_level) if sub_level else 0
        level = sup if sup > 0 else (sub if sub > 0 else 0)
        if level <= 0:
            return base_size_pt, 0.0
        eff = math_declared_script_size_pt(base_size_pt, level)
        try:
            from monolith_core.tfm_widths import get_math_tfms
            mm = get_math_tfms()
        except Exception:
            mm = None
        is_sub = not (sup > 0)
        formula = [gph for gph in run_glyphs
                   if getattr(gph, "math", False)]
        if formula:
            lifts = self._script_lifts
            if any(id(gph) not in lifts for gph in formula):
                lifts = self._script_lifts_of(run_glyphs)
            return eff, max((lifts.get(id(gph), 0.0) for gph in formula),
                            key=abs)
        shift = None
        for gph in run_glyphs:
            s_pt = glyph_script_lift_pt(gph, base_size_pt, mm)
            if shift is None:
                shift = s_pt
            elif is_sub:
                if s_pt < shift:        # deepest drop bounds the run's raisebox
                    shift = s_pt
            else:
                if s_pt > shift:        # highest lift bounds the run's raisebox
                    shift = s_pt
        if shift is None:
            return eff, 0.0
        return eff, shift

    def _inline_math_latex(self, g):
        """Inline math for a MathContainer, pinned to the atom's OWN font size.

        F9 (Principle I -- font size honored): a bare ``$...$`` renders at the
        ambient (line-base) size, so a math atom smaller than the largest
        element on its line came out too big, and its per-window ``\\scalebox``
        overrides -- which are RELATIVE to the math base -- scaled off that
        wrong base.  Wrapping the math in the atom's own size (the same
        true-size ``\\fontsize`` mapping the text runs use, via ``_texpt``)
        makes the equation render at the size the canvas drew it, and keeps the
        relative sub-window scaleboxes correct (atom_size * ratio), exactly as
        on the canvas.  Inline math ignores the second ``\\fontsize`` (leading)
        argument; it is supplied only to keep the command well-formed and
        identical in shape to the text-run emission.  When the atom already is
        the line's largest element the wrapper size equals the former ambient
        size, so the rendered result is unchanged."""
        size_pt = float(getattr(g, "size_pt", 12.0))
        # Issue B: wrap the atom in \displaystyle so nested \frac/\sqrt stay at
        # full size instead of cascading to script/scriptscript style (textstyle
        # shrinks them level by level) -- matching how the canvas paints every
        # MathContainer as full-size display math.  The atom's own \fontsize
        # still pins the absolute size; \displaystyle fixes only the math style.
        #
        # Exception: an atom that declares inline (textstyle) positioning must
        # keep textstyle in the PDF too -- forcing \displaystyle would render a
        # display-size sign where the canvas drew the textstyle one, so canvas
        # and PDF would diverge.  The atom's own to_latex() already omits
        # \displaystyle in that case; the accessor keeps the knowledge in the
        # engine rather than testing a private attribute here.
        _is_inl = getattr(g.structure, "is_inline", None)
        style = "" if (callable(_is_inl) and _is_inl()) else "\\displaystyle "
        # The leading is the formula's \baselineskip -- the structure tree's
        # (MathStructure.baselineskip_ratio), the one an array's \@arstrut, an
        # AMS alignment's rows and a \cfrac's \strut are cut from on the
        # canvas -- in TeX points like the size itself, at the same precision
        # (math_spacing.export_leading_pt: the expression the canvas scans).
        _ratio = getattr(g.structure, "baselineskip_ratio", None)
        _ratio = _ratio() if callable(_ratio) else 1.2
        return ("{\\fontsize{%.6f}{%.6f}\\selectfont $%s%s$}"
                % (self._texpt(size_pt), _export_leading_pt(size_pt, _ratio),
                   style, g.structure.to_latex()))

    def _is_numbered_display_eq(self, g):
        """True for a numbered display equation atom -- a ``MathContainer``
        flagged ``eq_numbered``.  Such an atom is exported as LaTeX's own
        numbered ``equation`` environment (see ``_emit_numbered_equation``),
        never as inline ``$...$`` math."""
        return (isinstance(g, MathContainer)
                and bool(getattr(g, "eq_numbered", False)))

    def _eq_label(self, eq_key):
        """A LaTeX label for a numbered equation's stable key, or ``None`` when
        the atom carries no key.

        Finding P2-M5 (2026-09-04 audit): ``eq_key`` is EXPECTED to be a uuid
        hex string (``monolith_core.equation_numbering`` documents that
        "keys are unique uuids"), but nothing enforces that -- a hand-edited
        ``.mono`` file, a future direct API caller, or a test harness can set
        it to anything. The former sanitizer stripped every non-alphanumeric
        character, which is LOSSY: ``"a-b"`` and ``"ab"`` both reduced to
        ``"ab"``, so two DISTINCT, already-unique stored keys could still
        collide into the SAME emitted ``\\label`` -- silently breaking
        ``\\eqref`` resolution for one of them. A key of pure punctuation
        reduced to ``""``, which this method then treated as "no key",
        silently dropping a legitimate label or reference from the export
        entirely.

        This is NOT the same situation citation keys are in. ``_tex_safe_key``
        (used for citation keys) is ALSO a lossy filter, by its own
        documented design -- but that is safe there only because
        ``Document._insert_citation_record`` re-disambiguates the sanitized
        stem against the document's own key space (the a/b/c... suffix loop,
        finding P2-M6) before anything is stored. No equivalent
        disambiguation exists for ``eq_key``: nothing re-checks an emitted
        equation label against the document's other labels. Reusing
        ``_tex_safe_key`` here would only relocate the same collision, not
        close it, so this sanitizer must not lose information at all.

        Every ASCII letter and digit passes through unchanged; every other
        character -- including a literal underscore, and any non-ASCII
        character -- becomes ``_`` followed by 6 uppercase hex digits of its
        ordinal. A bare ``_`` can therefore never occur as a literal
        pass-through character (underscore itself is not alphanumeric, so it
        is always escaped too), which means every ``_`` in the output
        unambiguously opens a fixed 7-character escape block. Reading the
        output left to right is therefore a deterministic, total parse back
        to the exact original character sequence -- an invertible encoding
        cannot be many-to-one, so two different inputs can never produce the
        same output. A non-empty key always yields a non-empty label (every
        character contributes at least one output character), closing the
        "disappears from output" half of the same finding. Output stays
        entirely within ``[A-Za-z0-9_]``, so no new LaTeX-syntactic risk is
        introduced. Shared by all three export call sites (this equation's
        own label, its cross-reference, and the text-box/figure fail-safe
        emitter), so target and reference always agree."""
        if not eq_key:
            return None
        encoded = []
        for ch in str(eq_key):
            if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9"):
                encoded.append(ch)
            else:
                encoded.append("_%06X" % ord(ch))
        return "eq:" + "".join(encoded)

    def _emit_numbered_equation(self, g):
        """LaTeX for one numbered display equation: the atom's structure inside
        a real ``equation`` environment, with a ``\\label`` on its stable key.

        LaTeX numbers ``equation`` environments 1..N in source order, which is
        document order -- the SAME order ``monolith_core.equation_numbering``
        assigns on the canvas -- so the PDF's numbers match the canvas's numbers
        with no number ever written into the source; renumbering stays automatic
        on both sides.  The ``\\label`` makes the equation a target for
        ``\\eqref`` cross-references.  The equation body is required content:
        a serialization failure aborts source construction rather than shipping
        a successfully numbered but empty equation."""
        body = self._required_atom_latex(
            "numbered_equation", g.structure.to_latex)
        label = self._eq_label(getattr(g, "eq_key", None))
        lbl = ("\\label{%s}" % label) if label else ""
        return ("\n\\begin{equation}%s\n%s\n\\end{equation}\n" % (lbl, body))

    def _display_math_strut(self, line_glyphs, line_idxs, placed):
        """A zero-width ``\\rule`` reserving this line's CANVAS-measured math
        extent -- the tallest ``MathContainer`` atom's ascent ABOVE the
        baseline and descent BELOW it -- or "" when the line carries no display
        math atom (or the geometry is unavailable).

        The canvas reserves every ``MathContainer``'s full height: a tall
        fraction or nested radical ascends far above the text baseline and
        descends below it, and the canvas opens the line advance to clear it
        (measured: a 3-level radical reserves ~52pt above / ~18pt below).  Once
        the export emits that atom at display size, it must reserve the SAME
        band or the atom overprints the neighbouring lines.  The reservation is
        taken from the placed glyphs the canvas resolved (``ascent_pt`` /
        ``descent_pt``), NOT the base caret line-height -- that is only the text
        cursor's height (~one line) and is far shorter than a stacked atom,
        which is exactly why tall math overlapped before.  The strut must give
        the line box height ``asc`` and depth ``desc``: since ``\\rule[l]{w}{h}``
        RAISES the rule by ``l`` (so its box has height ``h+l`` and depth
        ``-l``), the correct strut is ``\\rule[-desc]{0pt}{asc+desc}`` -- a rule
        spanning from ``-desc`` below the baseline to ``asc`` above it, height
        ``asc`` and depth ``desc``.  (The earlier ``\\rule[desc]{0pt}{asc}``
        RAISED the rule by ``desc``, giving height ``asc+desc`` and depth 0 --
        it double-counted the descent into the height and inflated every
        display-math line by ``desc``.)

        Empty for every non-math line, and whenever the canvas geometry is
        unavailable (headless / page-view-less export), so those lines emit
        byte-for-byte as before."""
        if placed is None or not line_idxs:
            return ""
        asc = 0.0
        desc = 0.0
        found = False
        for g, gi in zip(line_glyphs, line_idxs):
            if not isinstance(g, MathContainer):
                continue
            if not (0 <= gi < len(placed)):
                continue
            pg = placed[gi]
            if pg is None:
                continue
            try:
                a = float(getattr(pg, "ascent_pt", 0.0) or 0.0)
                d = float(getattr(pg, "descent_pt", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            found = True
            if a > asc:
                asc = a
            if d > desc:
                desc = d
        if not found or not (asc > 0.0 or desc > 0.0):
            return ""
        return "\\rule[-%.6fpt]{0pt}{%.6fpt}" % (
            self._texpt(desc), self._texpt(asc + desc))

    def _lig_kern_font(self, family, size_pt, bold, shape=None):
        """The face a run of ``family`` / ``bold`` / ``shape`` at
        ``size_pt`` is typeset in by the export -- lmodern's for a Latin
        Modern family (lm_text_faces.glyph_face) -- as TeX's main loop
        reads it (lig_kern.LigKernFont), or None for any other family or a
        cut that cannot be read."""
        try:
            face = glyph_face(family, bool(bold), shape, float(size_pt))
            if face is None:
                return None
            tfm = get_tfm_lm().for_face(face)
            if tfm is None:
                return None
            return tfm.lig_kern_font(float(size_pt))
        except Exception:
            return None

    def _run_breaks(self, line, start, end, key, all_ligatures):
        """The positions of ``line[start:end]`` -- one text run of the run
        emitter (one key, ``key``) -- before which the run writes an empty
        group, so pdflatex's main loop translates the run as the canvas set
        it (layout.FlowEngine._shape_chain): in each stretch of characters
        its face sets, unbroken by an italic correction, a soft hyphen, a
        line break or a character the script setter writes, before every
        character a ligature that changes the text would take
        (lig_kern.run_breaks) -- none when ``all_ligatures`` (a citation's
        text, which pdflatex sets as its style wrote it).  A frozenset."""
        if all_ligatures:
            return frozenset()
        font = self._lig_kern_font(key[2], key[0], key[1], key[3])
        if font is None:
            return frozenset()
        breaks = set()
        stretch = []

        def flush():
            if len(stretch) > 1:
                chars = [line[x].char for x in stretch]
                for cut in _lig_kern.run_breaks(font, chars):
                    breaks.add(stretch[cut])
            del stretch[:]

        for x in range(start, end):
            g = line[x]
            ch = g.char
            if (ch in LINE_BREAK_CHARS or ch == "\u00ad"
                    or (self._scripts is not None and encoder_sets(ch))
                    or font.code_of(ch) is None):
                flush()
                continue
            stretch.append(x)
            if id(g) in self._line_italic_ids:
                flush()
        flush()
        return frozenset(breaks)

    # The identities of the glyphs of the page being emitted after which the
    # canvas set an italic correction (_italic_corrected_ids); none outside a
    # page's emission.
    _line_italic_ids = frozenset()

    # What the canvas set after each URL character of the page being
    # emitted -- its text's and its notes' -- by identity (_url_marks_of);
    # none outside a page's emission.
    _url_marks = types.MappingProxyType({})

    # The identities of the glyphs of the page being emitted -- its text's
    # and its notes' -- that close script boxes (a formula's script, or a
    # run of prose script), each with how many: the canvas set that many
    # \scriptspace after it (_script_ends_of); none outside a page's
    # emission.
    _script_ends = types.MappingProxyType({})

    # The baseline shift of each formula script glyph of the page being
    # emitted -- its text's and its notes' -- by identity, as the canvas
    # sets it (_script_lifts_of); none outside a page's emission.
    _script_lifts = types.MappingProxyType({})

    # The flow engine and viewport scale that measured the export's
    # citations (_page_align_geometry_steps), None before a page's flow has
    # run (a headless export: the citations show what they display).
    _citation_engine = None

    def _citation_piece_glyphs(self, glyph, box, index, paint_of):
        """The glyphs the export sets for what the citation ``glyph``'s
        character ``index`` (of its box ``box``) paints, ``paint_of(i)``
        being what character ``i`` paints (None: itself; ``""``: nothing;
        else the text of the ligature it begins: citation_layout, or a
        break's set-anew pieces): its character; for a ligature, the
        characters it joins (it and those after it that paint nothing),
        which pdflatex's main loop joins into that same ligature, when it
        only joins glyphs (_ligature_glyphs), else its own text -- each in
        its face and size, in the citation's colour; None for a character
        that paints nothing."""
        paint = paint_of(index)
        if paint == "":
            return None
        char = box.chars[index]
        family, bold, shape = char.face
        if paint is None:
            return [Glyph(char.char, bold=bold, family=family, shape=shape,
                          color=glyph.color, size_pt_override=char.size_pt)]
        end = index + 1
        while end < len(box.chars) and paint_of(end) == "":
            end += 1
        return _ligature_glyphs(
            paint, [c.char for c in box.chars[index:end]], bold=bold,
            family=family, shape=shape, color=glyph.color,
            size_pt=char.size_pt)

    def _citation_piece_latex(self, glyph, box, index, paint_of):
        """The LaTeX of what the citation ``glyph``'s character ``index``
        paints (_citation_piece_glyphs), not raised -- every ligature in
        it pdflatex forms kept -- or None for a character that paints
        nothing."""
        members = self._citation_piece_glyphs(glyph, box, index, paint_of)
        if members is None:
            return None
        return self._emit_line_content(members, all_ligatures=True)[0]

    def _citation_latex(self, glyph):
        """The LaTeX of the citation ``glyph``: what it prints, as the canvas
        sets it (page_view._draw_citation) -- its measured box
        (``FlowEngine.citation_box``) at the size and width its line set it
        to (recorded from the page view's own flow, ``_citation_sets``; its
        natural width when no flow set it), each character in its own face
        and size (_citation_piece_latex), lifted as it is lifted, at its
        place, in a box that wide -- so pdflatex prints the characters where
        the canvas paints them, and the line's text after the citation
        stands where the canvas sets it.  A citation the justify pass set
        character by character (``_citation_marks``) writes the characters
        on its first line where the pass set them, in a box as wide as that
        line set it; its characters on later lines are written there
        (_citation_lines: a line's own node, or its prefix, in the placed
        emission and the flowed one alike).  A citation a note sets (its
        size recorded, no width nor place: the flowed emission's
        \\footnote and \\marginpar let TeX set the note) writes its list
        itself (_citation_list_latex), which TeX breaks across the note's
        lines as the note's layout breaks it.
        Unresolved, it shows its structure's display (``[?]``) in its own
        face; a ``\\nocite`` writes nothing."""
        size_pt = float(getattr(glyph, "size_pt", 12.0) or 12.0)
        width_pt = None
        x_pt = None
        in_note = False
        recorded = self._citation_sets.get(id(glyph))
        if recorded is not None:
            size_pt, width_pt, x_pt = recorded
            in_note = width_pt is None and x_pt is None
        box = None
        engine = self._citation_engine
        if engine is not None:
            try:
                box = engine[0].citation_box(glyph, size_pt, engine[1])
            except Exception:
                box = None
        if box is None:
            display = glyph.structure.display
            if not display:
                return ""
            return self._emit_line_content(
                [Glyph(ch, bold=glyph.bold, family=glyph.family,
                       shape=glyph.shape, color=glyph.color,
                       size_pt_override=size_pt) for ch in display])[0]
        if in_note:
            return self._citation_list_latex(glyph, box)
        if width_pt is None:
            width_pt = box.width_pt
        marks = self._citation_marks.get(id(glyph))
        if marks and x_pt is not None:
            first = marks[0].line
            placed_chars = [(mark.index, mark.x_pt - x_pt)
                            for mark in marks if mark.line == first
                            and 0 <= mark.index < len(box.chars)]
            override = {mark.index: mark.paint for mark in marks
                        if mark.paint is not None}
        else:
            placed_chars = [
                (index, offset_sp / 65536.0) for index, offset_sp in
                enumerate(box.offsets(int(round(width_pt * 65536.0))))]
            override = {}

        def paint_of(index):
            if index in override:
                return override[index]
            return box.chars[index].paint
        parts = []
        for index, offset_pt in placed_chars:
            char = box.chars[index]
            text = self._citation_piece_latex(glyph, box, index, paint_of)
            if text is None:
                continue
            if char.lift_pt:
                text = "\\raisebox{%.6fpt}{%s}" % (
                    self._texpt(char.lift_pt), text)
            parts.append("\\makebox[0pt][l]{\\hspace*{%.6fpt}%s}" % (
                self._texpt(offset_pt), text))
        return "\\makebox[%.6fpt][l]{%s}" % (self._texpt(width_pt),
                                              "".join(parts))

    def _citation_list_latex(self, glyph, box):
        """The LaTeX of the citation ``glyph``'s list (``box``, its
        citation_layout.CitationBox): what TeX's paragraph holds for it, in
        order -- each run of its characters outside a box as text in their
        own faces and sizes (_emit_line_content: TeX kerns and hyphenates
        it as the note's layout does), lifted as it is lifted; each glue,
        kern and penalty itself, at its widths; each box rigid, its
        characters at their places in it -- so TeX breaks it where the
        note's layout does."""
        parts = []
        run = []

        def flush():
            # The characters gathered, each run of one lift a group.
            k = 0
            while k < len(run):
                lift = run[k].lift_pt
                j = k
                while j < len(run) and run[j].lift_pt == lift:
                    j += 1
                text = self._emit_line_content(
                    [Glyph(char.char, bold=char.face[1],
                           family=char.face[0], shape=char.face[2],
                           color=glyph.color, size_pt_override=char.size_pt)
                     for char in run[k:j]], all_ligatures=True)[0]
                if lift:
                    text = "\\raisebox{%.6fpt}{%s}" % (self._texpt(lift),
                                                       text)
                parts.append(text)
                k = j
            del run[:]

        for item in box.items:
            if isinstance(item, ItemChar):
                run.append(box.chars[item.index])
                continue
            flush()
            if isinstance(item, ItemGlue):
                parts.append("\\hskip%.6fpt plus%.6fpt minus%.6fpt "
                             % (self._texpt(item.natural_sp / 65536.0),
                                self._texpt(item.stretch_sp / 65536.0),
                                self._texpt(item.shrink_sp / 65536.0)))
            elif isinstance(item, ItemPenalty):
                parts.append("\\penalty%d " % int(item.value))
            elif isinstance(item, ItemKern):
                parts.append("\\kern%.6fpt "
                             % self._texpt(item.width_sp / 65536.0))
            else:
                start_sp = (box.chars[item.first].x_sp
                            if item.first < item.end else 0)
                inner = []
                for c_index in range(item.first, item.end):
                    char = box.chars[c_index]
                    text = self._citation_piece_latex(
                        glyph, box, c_index,
                        lambda i, box=box: box.chars[i].paint)
                    if text is None:
                        continue
                    if char.lift_pt:
                        text = "\\raisebox{%.6fpt}{%s}" % (
                            self._texpt(char.lift_pt), text)
                    inner.append("\\makebox[0pt][l]{\\hspace*{%.6fpt}%s}"
                                 % (self._texpt((char.x_sp - start_sp)
                                                / 65536.0), text))
                parts.append("\\makebox[%.6fpt][l]{%s}"
                             % (self._texpt(item.width_sp / 65536.0),
                                "".join(inner)))
        flush()
        return "".join(parts)

    def _citation_lines(self, page, lines):
        """``(lines, prefixes)``: ``page``'s visual ``lines`` as the body's
        emission (placed or flowed) sets them with the characters of its
        citations broken across lines (_citation_continuations), in reading
        order -- the characters on a line that holds a glyph set before the
        text of the line it opens (``prefixes``: the line's first glyph
        index -> those marks), those on a line that holds none a line of
        their own (a _CitationLine) after the line holding the glyph before
        it.  ``lines`` itself when the page has none."""
        continuations = self._citation_continuations(page)
        if not continuations:
            return lines, {}
        flow_lines = self._page_citations[id(page)][2]
        starts = {}
        holder = {}
        for pos, line in enumerate(lines):
            if line == "__CLEARPAGE__" or not line[1]:
                continue
            starts.setdefault(line[1][0], pos)
            for gi in line[1]:
                holder[gi] = pos
        prefixes = {}
        after = {}
        for number, marks in continuations:
            glyphs_on = (flow_lines[number] if 0 <= number < len(flow_lines)
                         else ())
            if glyphs_on and glyphs_on[0] in starts:
                prefixes[glyphs_on[0]] = tuple(marks)
                continue
            # The export line holding the last glyph before the line: the
            # line's characters are set after it.
            before = None
            for prior in range(min(number, len(flow_lines)) - 1, -1, -1):
                if flow_lines[prior]:
                    before = holder.get(flow_lines[prior][-1])
                    break
            if before is None and glyphs_on:
                before = holder.get(glyphs_on[0])
                if before is not None:
                    before -= 1
            after.setdefault(-1 if before is None else before, []).append(
                _CitationLine(tuple(marks)))
        out = list(after.get(-1, ()))
        for pos, line in enumerate(lines):
            out.append(line)
            out.extend(after.get(pos, ()))
        return out, prefixes

    def _citation_continuations(self, page):
        """The characters of ``page``'s citations the justify pass set on a
        line after the citation's first (``_page_citations``) -- every one
        of a citation begun on the page before -- as ``[(line, marks)]``:
        the flow's line, and the marks (layout.CitationMark) on it, in
        order -- in line order.  Empty for a page with none."""
        entry = getattr(self, "_page_citations", {}).get(id(page))
        if entry is None or entry[0] is not page:
            return []
        own = {id(g) for g in page.glyphs if isinstance(g, CitationGlyph)}
        first_line = {}
        for mark in entry[1]:
            if id(mark.glyph) in own:
                first_line.setdefault(id(mark.glyph), mark.line)
        by_line = {}
        for mark in entry[1]:
            if mark.line != first_line.get(id(mark.glyph)):
                by_line.setdefault(mark.line, []).append(mark)
        return sorted(by_line.items())

    def _citation_marks_latex(self, marks, origin_x_pt):
        """The LaTeX setting the citation characters ``marks``
        (layout.CitationMark) from ``origin_x_pt`` (page points): each in a
        box of no width at its x from there (negative: before it), lifted
        as it is lifted."""
        engine = self._citation_engine
        boxes = {}
        parts = []
        for mark in marks:
            key = (id(mark.glyph), mark.size_pt)
            if key not in boxes:
                try:
                    boxes[key] = (engine[0].citation_box(
                        mark.glyph, mark.size_pt, engine[1])
                        if engine is not None else None)
                except Exception:
                    boxes[key] = None
            box = boxes[key]
            if box is None or not 0 <= mark.index < len(box.chars):
                continue
            char = box.chars[mark.index]
            override = {other.index: other.paint for other in marks
                        if other.glyph is mark.glyph
                        and other.paint is not None}

            def paint_of(index, override=override, box=box):
                if index in override:
                    return override[index]
                return box.chars[index].paint
            text = self._citation_piece_latex(mark.glyph, box, mark.index,
                                              paint_of)
            if text is None:
                continue
            if char.lift_pt:
                text = "\\raisebox{%.6fpt}{%s}" % (
                    self._texpt(char.lift_pt), text)
            parts.append("\\makebox[0pt][l]{\\hspace*{%.6fpt}%s}" % (
                self._texpt(mark.x_pt - origin_x_pt), text))
        return "".join(parts)

    def _citation_line_node(self, marks, page_h_pt, factor):
        """The node string setting a line only the citation characters
        ``marks`` (layout.CitationMark) stand on exactly where the canvas
        paints them: from its first character's x, on its baseline."""
        size = self._texpt(marks[0].size_pt)
        return ("  \\node[anchor=base west, inner sep=0pt, outer sep=0pt, "
                "minimum width=0pt] "
                "at (%.6f,%.6f) {\\fontsize{%.6f}{%.6f}\\selectfont %s};\n"
                % (marks[0].x_pt * factor,
                   (page_h_pt - marks[0].baseline_pt) * factor, size, size,
                   self._citation_marks_latex(marks, marks[0].x_pt)))

    # The NFSS shape command each glyph shape is exported with, after the
    # family and the weight (lm_text_faces.glyph_face's order): small
    # capitals' slanted cut by its NFSS code.
    _SHAPE_COMMANDS = {
        "italic": "\\itshape",
        "slanted": "\\slshape",
        "smallcaps": "\\scshape",
        "smallcaps_slanted": "\\fontshape{scsl}\\selectfont",
    }

    @staticmethod
    def _script_ends_of(glyphs):
        """``{identity: count}`` of the glyphs of ``glyphs`` (a page's) and
        of its notes' texts (each footnote's, each margin note's) that close
        script boxes (footnote_layout.script_spaces: a formula's script, or
        \\textsuperscript's or \\textsubscript's text): the canvas set
        that many \\scriptspace after each -- so the export sets them
        there too."""
        out = {}

        def add(seq):
            seq = list(seq or ())
            for k in range(len(seq)):
                count = script_spaces(seq, k)
                if count:
                    out[id(seq[k])] = count

        add(glyphs)
        for g in glyphs:
            if isinstance(g, FootnoteContainer):
                add(g.structure.glyphs)
            elif isinstance(g, MarginNoteContainer):
                add(g.structure.glyphs)
                add(g.structure.left_glyphs)
        return out

    @staticmethod
    def _script_lifts_of(glyphs):
        """``{identity: lift_pt}`` of the glyphs of the formulas of
        ``glyphs`` (a page's, or a line's) and of its notes' texts (each
        footnote's, each margin note's): the baseline shift the canvas
        sets each by (layout.formula_script_lifts, read with the shared
        math-metrics provider the canvas's metrics carry), +up."""
        from monolith_core.tfm_widths import get_math_tfms
        try:
            mm = get_math_tfms()
        except Exception:
            mm = None
        out = {}

        def add(seq):
            seq = list(seq or ())
            for lo, hi, _elements in inline_formulas(seq, 0, MathContainer):
                run = seq[lo:hi]
                for g, lift in zip(run, formula_script_lifts(
                        run, float(seq[lo].size_pt), mm)):
                    out[id(g)] = lift

        add(glyphs)
        for g in glyphs:
            if isinstance(g, FootnoteContainer):
                add(g.structure.glyphs)
            elif isinstance(g, MarginNoteContainer):
                add(g.structure.glyphs)
                add(g.structure.left_glyphs)
        return out

    def _url_marks_of(self, glyphs, carry):
        """``{identity: (joins, script_space, italic, stretch)}`` of the URL
        characters (url_breaks) of ``glyphs`` (a page's: ``carry`` the
        paragraph carry the canvas lays it out with, whose ``lead`` and
        ``tail`` its formulas run on into) and of its notes' texts (each
        footnote's, each margin note's): whether make_ord goes on from each
        to the next -- where it does not, the export breaks pdflatex's main
        loop -- whether \\scriptspace follows it, and whether its italic
        correction does, one its face's TFM carries and not zero (TeX's
        sec.755 adds none of zero) -- a ligature's, make_ord's, ending at
        it (_url_ligatures) -- and the stretch, in scaled points, of xurl's
        \\Urlmuskip glue before it (url_breaks.muskip_glue_sp at the size
        TeX sets it at; 0 for none): what the canvas set."""
        out = {}
        cache = get_tfm_lm()

        def italic(g, char):
            try:
                face = glyph_face(getattr(g, "family", None),
                                  bool(getattr(g, "bold", False)),
                                  getattr(g, "shape", None),
                                  float(g.size_pt))
                tfm = cache.for_face(face) if face is not None else None
                value = (tfm.italic_pt(char, float(g.size_pt))
                         if tfm is not None else None)
            except Exception:
                return False
            return bool(value)

        def add(seq, before=(), after=()):
            seq = list(seq or ())
            atoms = {k: url_atom(seq, k, before, after)
                     for k, g in enumerate(seq)
                     if is_url(g) and g.char != " "}
            ligatures = self._url_ligatures(seq, atoms)
            for k, atom in atoms.items():
                g = seq[k]
                stretch = (muskip_glue_sp(self._texpt(float(g.size_pt)))[1]
                           if atom.glue else 0)
                out[id(g)] = (atom.joins, atom.script_space,
                              atom.italic and italic(
                                  g, ligatures.get(k, g.char)), stretch)

        add(glyphs, tuple(carry.lead), tuple(carry.tail))
        for g in glyphs:
            if isinstance(g, FootnoteContainer):
                add(g.structure.glyphs)
            elif isinstance(g, MarginNoteContainer):
                add(g.structure.glyphs)
                add(g.structure.left_glyphs)
        return out

    def _url_ligatures(self, seq, atoms):
        """``{position: text}`` of the URL characters of ``seq`` that end a
        ligature make_ord forms -- the ligature's text (lig_kern.unit_text)
        -- as the canvas translates each run of them make_ord goes on
        through (``atoms``: position -> UrlAtom; one face's, each stretch
        of it the face sets translated whole by lig_kern.shape_run --
        make_ord forms every ligature -- as FlowEngine._shape_chain
        translates it)."""
        def face(g):
            return (getattr(g, "family", None), float(g.size_pt),
                    bool(getattr(g, "bold", False)),
                    getattr(g, "shape", None))

        taken = {}
        k = 0
        count = len(seq)
        while k < count:
            if k not in atoms:
                k += 1
                continue
            # The run make_ord goes on through, in one face.
            end = k + 1
            while (atoms[end - 1].joins and end < count and end in atoms
                   and face(seq[end]) == face(seq[k])):
                end += 1
            font = self._lig_kern_font(*face(seq[k])) if end - k > 1 \
                else None
            if font is not None:
                # Each stretch of it the face sets, translated in one.
                shaped = _lig_kern.shape_run(
                    font, [seq[x].char for x in range(k, end)], breaks=False)
                for offset, unit in enumerate(shaped):
                    if unit is not None and unit.ligature is not None:
                        taken[k + offset] = unit.ligature
            k = end
        return taken

    def _url_run_breaks(self, line, start, end):
        """The positions of ``line[start:end]`` -- one run of URL
        characters of the run emitter -- before which the run writes an
        empty group: after every character make_ord does not go on from
        (_url_marks), so pdflatex's main loop translates the run as the
        canvas set it.  A frozenset."""
        breaks = set()
        for x in range(start + 1, end):
            mark = self._url_marks.get(id(line[x - 1]))
            if mark is None or not mark[0]:
                breaks.add(x)
        return frozenset(breaks)

    def _italic_corrected_ids(self, glyphs):
        """The identities of the glyphs of ``glyphs`` (a page's) after which
        the canvas set LaTeX's italic correction
        (monolith_core.italic_correction: the FlowEngine folds it into the
        glyph's advance where its face's TFM carries the character), so the
        export emits ``\\/`` after exactly those."""
        out = set()
        cache = get_tfm_lm()
        for i in corrected_indices(glyphs):
            g = glyphs[i]
            try:
                face = glyph_face(getattr(g, "family", None),
                                  bool(getattr(g, "bold", False)),
                                  getattr(g, "shape", None),
                                  float(g.size_pt))
                tfm = cache.for_face(face) if face is not None else None
                if tfm is not None and tfm.italic_pt(
                        g.char, float(g.size_pt)) is not None:
                    out.add(id(g))
            except Exception:
                continue
        return frozenset(out)

    def _required_atom_latex(self, kind, emitter):
        """Return one atom's non-empty LaTeX or fail the export truthfully.

        An atom is user content.  Continuing after its emitter faults (or
        returns no source) creates an apparently successful PDF with that
        content silently missing.  Record the original fault durably and raise
        a content-neutral error that the existing source-build boundary reports
        to the user and treats as a failed export.
        """
        operation = "emit_%s" % kind
        try:
            body = emitter()
            if not isinstance(body, str) or not body:
                raise ValueError("atom emitter returned no LaTeX source")
        except Exception as exc:
            record_exception("export_pdf", operation, exc)
            raise RuntimeError(
                "%s content could not be serialized for PDF export" % kind
            ) from exc
        return body

    def _emit_line_content(self, line, footnote_marks=False,
                           all_ligatures=False):
        """Build the LaTeX for one line's glyphs, grouping consecutive
        glyphs that share (size, bold, family, colour, sup, sub) into a
        single formatted run.  Math atoms emit their own to_latex() in
        $...$, pinned to the atom's own size via _inline_math_latex.
        A text run is broken where the canvas breaks TeX's main loop
        (_run_breaks; ``all_ligatures``: a citation's text, every ligature
        pdflatex forms in it kept).  Returns (latex_str,
        line_base_size_pt)."""
        def base_size_of(g):
            return float(getattr(g, "size_pt", 12.0))

        def key_of(g):
            # A math glyph's family is its math alphabet (math_alphabets),
            # which math_run_to_latex writes inside the formula
            # (\mathrm{...}); it never ends the formula -- a run split
            # there would make two formulas, and TeX would drop the spacing
            # of a binary or relation at the boundary.  So does an alphabet
            # letter's bold, which is its alphabet's own (\mathbf).
            math = bool(getattr(g, "math", False))
            alphabet = math and alphabet_family(g) is not None
            return (
                base_size_of(g),
                bool(getattr(g, "bold", False)) and not alphabet,
                None if math else getattr(g, "family", None),
                None if math else getattr(g, "shape", None),
                getattr(g, "color", None),
                int(getattr(g, "superscript_level", 0) or 0),
                int(getattr(g, "subscript_level", 0) or 0),
                getattr(g, "underline", None),
                getattr(g, "box", None),
                bool(getattr(g, "math", False)),
                # A URL's characters are url.sty's formula's: a run of their
                # own, set as the canvas set them (_url_marks).
                is_url(g),
            )

        out = []
        base_sizes = []
        # The side the flowed line's margin notes take: LaTeX's
        # \\@addmarginpar reads \\if@reversemargin when the line's paragraph
        # ends (the \\par inside the line's group), so every note of the line
        # takes the side of the switch standing there -- the last note's.
        reverse_at_end = False
        _ATOM_TYPES = (MathContainer, FigureContainer, TableContainer,
                       MediaContainer)
        i = 0
        n = len(line)
        while i < n:
            g = line[i]
            # Treat consecutive equation / figure / table atoms like words: when
            # two atoms sit directly side by side in the stream (the user typed
            # no space between them), emit a breakable inter-word space so a row
            # wider than the column WRAPS to the next line at full, user-chosen
            # size instead of running off the page.  A space the user actually
            # typed already provides the break, so only directly-adjacent atoms
            # get the inserted one.  LaTeX can break a line only at real glue,
            # so this is what makes equation rows reflow exactly like text.
            if (isinstance(g, _ATOM_TYPES) and i > 0
                    and isinstance(line[i - 1], _ATOM_TYPES)):
                out.append(" ")
            if isinstance(g, MathContainer):
                try:
                    _struct = getattr(g, "structure", None)
                    if getattr(_struct, "KIND", None) == "line_break":
                        # A line-break rule is a BLOCK-level separator whose
                        # to_latex() "stands alone in the source stream":
                        # \par-delimited \rule / \hrulefill / \centerline, and
                        # some styles carry their OWN $...$ (the qed blacksquare,
                        # the asterism diamonds).  It must NOT be wrapped in an
                        # outer inline $...$ -- doing so puts \par inside math
                        # mode, which is the fatal "Missing $ inserted" that
                        # produces NO PDF.  Emit it verbatim, exactly like a
                        # figure / table atom (which are likewise not inline
                        # math).  Ordinary math atoms keep the $...$ wrapper.
                        # Color the rule with its OWN glyph color -- the same
                        # color the canvas paints it with (page_view.
                        # _draw_math_atom passes fill = glyph.color).  The flowed
                        # rule carries \par, so it cannot sit inside a
                        # \textcolor{...} argument the way a text run does; use
                        # the group form {\color... ...}, which colors the rule
                        # (and any $...$ symbol) across its \par's.  No color
                        # (or an unmappable one) -> emit verbatim, byte-for-byte
                        # as before -- closing the gap where a colored rule
                        # printed default while text runs already exported theirs.
                        _lb_spec = self._latex_color_spec(
                            getattr(g, "color", None))
                        _lb_tex = _struct.to_latex()
                        out.append("{\\color%s %s}" % (_lb_spec, _lb_tex)
                                   if _lb_spec else _lb_tex)
                    else:
                        out.append(self._inline_math_latex(g))
                except Exception as exc:
                    record_exception("export_pdf", "emit_math", exc)
                    raise RuntimeError(
                        "math content could not be serialized for PDF export"
                    ) from exc
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            if isinstance(g, CitationGlyph):
                # A citation: the characters the canvas sets for it, where it
                # sets them (_citation_latex).
                out.append(self._citation_latex(g))
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            if isinstance(g, MarginNoteContainer):
                # A margin note. Placed absolutely (``footnote_marks``, the
                # node path): nothing in its line -- \\marginpar sets none --
                # its note placed by _page_margin_note_nodes. Flowed: LaTeX's
                # own \\marginpar[left]{right}, its texts' paragraphs emitted
                # by this same method; its side is switched at the line's end
                # (below).
                if not footnote_marks:
                    reverse_at_end = g.structure.reverse
                    out.append(self._flowed_margin_note_latex(g))
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            if isinstance(g, FootnoteContainer):
                # A footnote. Placed absolutely (``footnote_marks``, the node
                # path, whose notes _page_footnote_nodes places): its mark as
                # LaTeX's own \\@makefnmark sets it, \\textsuperscript{
                # \\normalfont n} -- a lapped mark (\\maketitle's \\thanks)
                # in a box of no width, \\rlap. Flowed: LaTeX's own
                # \\footnote, its note's paragraphs emitted by this same
                # method, its mark the canvas's (\\thefootnote set to it, the
                # counter left as it was: \\footnote[0] in a group), lapped as
                # \\maketitle laps it.
                mark = escape_latex(g.structure.display)
                lapped = bool(getattr(g.structure, "lapped", False))
                if footnote_marks:
                    if lapped:
                        out.append("\\rlap{\\textsuperscript{\\normalfont %s}}"
                                   % mark)
                    else:
                        out.append("\\textsuperscript{\\normalfont %s}"
                                   % mark)
                else:
                    out.append(self._flowed_footnote_latex(g, "\\footnote"))
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            if isinstance(g, EquationRefGlyph):
                # A cross-reference exports as LaTeX's own \eqref, resolved
                # against the equation's \label at compile time -- so the PDF's
                # reference number is produced by LaTeX (matching the canvas's
                # document-order number) and follows the equation if it is
                # renumbered.  The key is the same stable eq_key the target
                # equation labels itself with (see _emit_numbered_equation), run
                # through the identical _eq_label sanitiser so ref and label
                # always agree.  A ref with no usable key emits nothing rather
                # than a stray token (fail-safe, like the math path).
                label = self._eq_label(getattr(g, "eq_key", None))
                if label:
                    out.append("\\eqref{%s}" % label)
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            if isinstance(g, FigureContainer):
                # A figure exports its structure's block-level tikzpicture,
                # NOT wrapped in $...$ (a figure is not inline math).  Same
                # single-atom contract as a math container, different
                # emission. A serialization fault must fail the source build;
                # otherwise the PDF can report success with the figure absent.
                out.append(self._required_atom_latex(
                    "figure", g.structure.to_latex))
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            if isinstance(g, TableContainer):
                # A table exports its structure's block-level grid, NOT wrapped
                # in $...$ (a table is not inline math).  Same single-atom
                # contract, fail-safe emission like the figure.
                #
                # F-1: this is the geometry-faithful TikZ grid in a box whose
                # advance is the canvas's own reserved box, mirroring the float
                # branch's use of to_tikz (see _inline_table_latex for the
                # measurements and for why the picture cannot be emitted
                # verbatim here).  A plain `tabular` is content-sized by LaTeX
                # and is not the canvas geometry -- measured 90409 sp narrow and
                # 888458 sp short on a 2x2 grid at 11.0 pt.  It remains the
                # compatibility fallback only for a legacy structure that does
                # not expose the optional TikZ geometry protocol.  An implemented
                # protocol that faults or returns empty must fail the export.
                body = self._inline_table_latex(g)
                if not body:
                    body = self._required_atom_latex(
                        "table", g.structure.to_latex)
                out.append(body)
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            if isinstance(g, TextBoxContainer):
                # A text box in the text flow: the geometry-faithful picture
                # the float overlay emits (TextBoxModel.to_tikz), boxed at the
                # canvas's reserved box and seated as the canvas draws it --
                # wholly above the baseline (_inline_tikz_box_latex).  With no
                # branch here the atom fell through to the text runs and was
                # set as its U+2588 sentinel character: under pdflatex a
                # script font command no preamble declares, and the export
                # failed.  A legacy structure without the optional geometry
                # protocol retains its default picture; an implemented protocol
                # may not fail open into materially different geometry.
                body = self._inline_tikz_box_latex(g)
                if not body:
                    body = self._required_atom_latex(
                        "text_box", g.structure.to_latex)
                out.append(body)
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            if isinstance(g, MediaContainer):
                # An inline image: its staged file at the canvas's reserved
                # box, seated on the baseline (see _inline_media_latex).
                out.append(self._inline_media_latex(g))
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            if isinstance(g, LatexBlockContainer):
                # A LaTeX block in the text flow: its compiled PDF at the
                # canvas's reserved box, seated on the baseline
                # (see _inline_block_latex).
                out.append(self._inline_block_latex(g))
                base_sizes.append(base_size_of(g))
                i += 1
                continue
            k = key_of(g)
            # Ligatures and kerns as the canvas sets them: pdflatex's main
            # loop translates each run of characters as the canvas did
            # (FlowEngine._shape_chain) -- its ligatures that only join
            # glyphs (ff, fi, fl, ffi, ffl) formed on both -- and an empty
            # group stands where the canvas breaks the loop: before a
            # character a ligature that changes the text would take ("--",
            # quotes), so the PDF sets the characters the canvas paints.
            _run_end = i
            while (_run_end < n
                   and not isinstance(line[_run_end], (
                       MathContainer, CitationGlyph, EquationRefGlyph,
                       FigureContainer, TableContainer, MediaContainer,
                       TextBoxContainer, LatexBlockContainer,
                       FootnoteContainer, MarginNoteContainer))
                   and key_of(line[_run_end]) == k):
                _run_end += 1
            if k[10]:
                run_breaks_at = self._url_run_breaks(line, i, _run_end)
            elif k[9]:
                run_breaks_at = frozenset()
            else:
                run_breaks_at = self._run_breaks(line, i, _run_end, k,
                                                 all_ligatures)
            chars = []
            run_glyphs = []
            # Characters the script setter writes (latex_escape.encoder_sets:
            # those pdflatex cannot set, and the fixed-width spaces) wait
            # here, as numbered markers, until the run's effective size -- the
            # size the canvas measured them at -- is known.
            scripted = []
            # A text run stops at every atom and reference glyph -- an inline
            # image and a text box included, so each is emitted by its own
            # branch above and never absorbed into the run as its placeholder
            # character.
            while (i < n
                   and not isinstance(line[i], (
                       MathContainer, CitationGlyph, EquationRefGlyph,
                       FigureContainer, TableContainer, MediaContainer,
                       TextBoxContainer, LatexBlockContainer,
                       FootnoteContainer, MarginNoteContainer))
                   and key_of(line[i]) == k):
                cur_ch = line[i].char
                if cur_ch in LINE_BREAK_CHARS or cur_ch == "\u00ad":
                    # A line break ends the canvas line the node sets, and a
                    # soft hyphen sets nothing (its hyphen, at a break, is a
                    # hyphen node of its own): neither is text here.  A soft
                    # hyphen is a discretionary in TeX's list, which ends
                    # its main loop -- no ligature nor kern across it, as
                    # the canvas sets none -- so an empty group stands in
                    # its place.
                    if cur_ch == "\u00ad" and not k[9]:
                        chars.append("{}")
                    run_glyphs.append(line[i])
                    i += 1
                    continue
                if i in run_breaks_at:
                    chars.append("{}")
                url_glue = (self._url_marks.get(id(line[i])) if k[10]
                            else None)
                if url_glue is not None and url_glue[3]:
                    # xurl's \Urlmuskip before a URL's character, as the
                    # canvas set it (url_breaks).
                    chars.append("\\hskip0pt plus%dsp\\relax " % url_glue[3])
                if k[10] and cur_ch == " ":
                    # A URL's space (url.sty's \\Url@space): its font's
                    # interword glue, the space factor no part of it.
                    chars.append(self._fid_mark(line[i]) + "\\ ")
                elif self._scripts is not None and encoder_sets(cur_ch):
                    chars.append(self._fid_mark(line[i])
                                 + "\x00%d\x00" % len(scripted))
                    scripted.append(line[i])
                else:
                    chars.append(self._fid_mark(line[i])
                                 + escape_latex(cur_ch))
                if id(line[i]) in self._line_italic_ids:
                    # LaTeX's italic correction, where the canvas set it.
                    chars.append("\\/")
                url_mark = self._url_marks.get(id(line[i])) if k[10] \
                    else None
                if url_mark is not None:
                    # A URL's character: the \\scriptspace of its empty
                    # subscript and its italic correction, where its formula
                    # sets them (url_breaks), as the canvas set them.
                    if url_mark[1]:
                        chars.append("\\kern%dsp" % SCRIPT_SPACE_SP)
                    if url_mark[2]:
                        chars.append("\\/")
                run_glyphs.append(line[i])
                i += 1
            bs, bd, fam, shp, col, sup, sub, ul, bx, mth, _url = k
            # Hoist a run's LEADING plain spaces out of the coloured / sized
            # group.  A space that is the first token inside
            # {\fontsize..\selectfont ...} -- or inside the \color / \textcolor
            # wrap _color_wrap adds -- is swallowed by TeX after that control
            # word, so an inter-word space that lands at the START of a run (the
            # space before a word whose colour, size, or family differs from the
            # one before it, or a lone space that forms its own run between two
            # differently-styled runs) is dropped and the two words fuse -- the
            # colored-space export regression.  Emitting those leading plain
            # spaces as ordinary inter-word text BEFORE the group makes them
            # immune to the gobble, exactly as a space that already sits between
            # two groups survives.  A "plain" space is char == ' ' carrying no
            # underline and no box -- an inter-word advance only -- the SAME
            # definition the node path's _line_space_segments uses.  Hoisted only
            # when a run has already been emitted on this line: a line-leading
            # space is discarded by TeX regardless, so hoisting it would change
            # the source without changing the output.  A run that does not begin
            # with a plain space is untouched and emits byte-for-byte as before.
            _lead = 0
            while (not _url and _lead < len(run_glyphs)
                   and getattr(run_glyphs[_lead], "char", None) == " "
                   and getattr(run_glyphs[_lead], "underline", None) is None
                   and getattr(run_glyphs[_lead], "box", None) is None):
                _lead += 1
            _hoist = ""
            if _lead and out:
                _hoist = " " * _lead
                chars = chars[_lead:]
                run_glyphs = run_glyphs[_lead:]
            text = "".join(chars)
            eff, lift = self._script_metrics(bs, sup, sub, run_glyphs)
            if scripted:
                text = re.sub(
                    "\x00([0-9]+)\x00",
                    lambda m: self._scripts.set_char(
                        scripted[int(m.group(1))].char, eff,
                        glyph=scripted[int(m.group(1))]),
                    text)
            inner = "\\fontsize{%.6f}{%.6f}\\selectfont" % (
                self._texpt(eff), _export_leading_pt(eff, 1.2))
            if mth:
                # WP-MM-2: a math-flagged run is inline math.  Emit it as $...$
                # so the PDF applies TeX's own inter-atom spacing -- the exact
                # spacing the canvas reproduced through math_spacing.atom_gaps --
                # and sets each glyph in its real math family (math-italic
                # letters, upright digits), matching the canvas paint.  Each
                # glyph's character is converted to its math token by the
                # engine's own _char_to_latex (the SAME converter the structures'
                # slot export uses), so a symbol like U+00D7 exports as \times,
                # never a raw byte pdflatex would drop.  WP-MM-3: within each
                # segment, a recognized multi-letter operator name (sin, cos,
                # log, ...) instead emits its \-command (\sin) via
                # math_run_to_latex -- one \mathop, so TeX gives it operator
                # spacing -- while single letters and unknown tokens stay math-
                # italic; a segment with no operator name is byte-identical.  An
                # interior PLAIN space that is no space of the formula's (char
                # == ' ', no underline / box, not math: an inter-word advance
                # the canvas draws with the text-space width) is a SPLIT POINT:
                # the run becomes maximal $...$ segments joined by that literal
                # space, so the space renders as an ordinary inter-word gap
                # (matching the canvas advance) instead of being swallowed
                # inside math mode.  A space of the formula's -- \sin x's
                # separator (math_syntax.is_formula_space), which the canvas
                # sets nothing for -- stays in its segment, where TeX's math
                # mode sets nothing for it either.
                # The \fontsize wrapper pins the math size, exactly as
                # _inline_math_latex pins a MathContainer's; the text family and
                # \bfseries are intentionally omitted -- the math face is
                # intrinsic to $...$.
                from monolith_core.math_engine import (
                    math_run_to_latex as _mrl)
                _seg_bodies = []
                _seg = []
                for _g in run_glyphs:
                    if (getattr(_g, "char", None) == " "
                            and not _is_formula_space(_g)
                            and getattr(_g, "underline", None) is None
                            and getattr(_g, "box", None) is None):
                        _seg_bodies.append(_mrl(_seg) if _seg else "")
                        _seg = []
                    else:
                        _seg.append(_g)
                _seg_bodies.append(_mrl(_seg) if _seg else "")
                _math_body = " ".join(
                    ("$%s$" % b if b else "") for b in _seg_bodies)
                inner += " " + _math_body
            else:
                fam_cmd = self._font_family_latex(
                    fam, "xelatex" if getattr(self, "_fontspec_runs", False)
                    else "pdflatex")
                if fam_cmd:
                    inner += fam_cmd
                if bd:
                    inner += "\\bfseries"
                shape_cmd = self._SHAPE_COMMANDS.get(shp)
                if shape_cmd:
                    inner += shape_cmd
                inner += " " + text
            grp = "{" + inner + "}"
            if sup > 0 or sub > 0:
                # A formula's script, or \textsuperscript's
                # (\textsubscript's) formula script: the \scriptspace of each
                # box the run's last glyph closes, inside its box, as the
                # canvas sets them (_script_ends_of).
                ends = [_g for _g in run_glyphs
                        if getattr(_g, "char", None) not in LINE_BREAK_CHARS]
                closes = self._script_ends.get(id(ends[-1]), 0) if ends \
                    else 0
                if closes:
                    grp += "\\kern%dsp" % (closes * SCRIPT_SPACE_SP)
                grp = "\\raisebox{%.6fpt}{%s}" % (self._texpt(lift), grp)
            grp = self._color_wrap(col, grp)
            # Text decorations wrap the already-coloured run, innermost first:
            #   underline (ulem) hugs the coloured text, then the box/highlight
            # (xcolor \colorbox / core \fbox / fancybox) sits OUTSIDE it so the
            # fill or frame backs the whole underlined run.  Both emitters are
            # total -- a None / unknown style returns the run unchanged -- so an
            # undecorated run is byte-for-byte identical to before.  Safe to
            # nest because the run never re-wraps in the PDF (a styled run is a
            # sub-span of one canvas line already wrapped to the column on the
            # same TFM widths the PDF uses).
            grp = _underline_latex(ul, grp)
            grp = _box_latex(bx, grp)
            out.append(_hoist + grp)
            if sup == 0 and sub == 0:
                base_sizes.append(bs)
        # The source's else-branch here referenced undefined h_size/header
        # (an unreachable latent NameError, since base_sizes is effectively
        # always populated).  Ported as a robust 12.0 fallback.
        line_base = max(base_sizes) if base_sizes else 12.0
        if reverse_at_end:
            # LaTeX's own switch, \\@reversemargintrue -- local to the line's
            # group, and without \\reversemarginpar's global \\@mparbottom
            # reset, so notes keep clearing the ones above as on the canvas.
            out.append("\\csname @reversemargintrue\\endcsname")
        return "".join(out), line_base

    def _note_paragraphs_latex(self, note_glyphs):
        """A note's text (its glyphs, its paragraphs between newline glyphs)
        as the flowed emission writes it: each paragraph a line's content
        (_emit_line_content), ``\\par`` between them."""
        paragraphs = [[]]
        for note_glyph in note_glyphs:
            if note_glyph.is_newline():
                paragraphs.append([])
            else:
                paragraphs[-1].append(note_glyph)
        return "\\par ".join(self._emit_line_content(part)[0]
                              for part in paragraphs)

    def _flowed_footnote_latex(self, g, command):
        """The flowed emission's footnote ``g`` (a FootnoteContainer):
        LaTeX's own ``command`` -- ``\\footnote``, its mark set where it
        stands, or ``\\footnotetext``, the note alone, its mark set apart
        (in a line pinned at its canvas places, whose boxes a note cannot
        leave) -- its note's paragraphs (_note_paragraphs_latex), its mark
        the canvas's (\\thefootnote set to it, the counter left as it was:
        ``[0]`` in a group), lapped as \\maketitle laps it."""
        mark = escape_latex(g.structure.display)
        lap = ("\\expandafter\\def\\csname @makefnmark\\endcsname"
               "{\\rlap{\\csname @textsuperscript\\endcsname"
               "{\\normalfont\\csname @thefnmark\\endcsname}}}"
               if getattr(g.structure, "lapped", False) else "")
        return "{\\renewcommand\\thefootnote{%s}%s%s[0]{%s}}" % (
            mark, lap, command,
            self._note_paragraphs_latex(g.structure.glyphs))

    def _flowed_margin_note_latex(self, g):
        """The flowed emission's margin note ``g`` (a MarginNoteContainer):
        LaTeX's own ``\\marginpar[left]{right}``, its texts' paragraphs
        (_note_paragraphs_latex)."""
        note = g.structure
        left = ("" if note.left_glyphs is None
                else "[%s]" % self._note_paragraphs_latex(note.left_glyphs))
        return "\\marginpar%s{%s}" % (
            left, self._note_paragraphs_latex(note.glyphs))

    def _line_notes_latex(self, line_glyphs):
        """The notes of a flowed line pinned at its canvas places (its
        segments set in boxes, which no \\footnote's insertion and no
        \\marginpar may stand in): each footnote's text (\\footnotetext --
        its mark is set in the line, as the placed emission sets it) and each
        margin note (\\marginpar), after the line's boxes, in order, the
        margin's side switched at the line's end as _emit_line_content
        switches it."""
        out = []
        reverse_at_end = False
        for g in line_glyphs:
            if isinstance(g, FootnoteContainer):
                out.append(self._flowed_footnote_latex(g, "\\footnotetext"))
            elif isinstance(g, MarginNoteContainer):
                reverse_at_end = g.structure.reverse
                out.append(self._flowed_margin_note_latex(g))
        if reverse_at_end:
            out.append("\\csname @reversemargintrue\\endcsname")
        return "".join(out)

    def _line_bullet_prefix(self, line_glyphs, is_continuation=False,
                            absolute_x=False):
        """The LaTeX prefix that opens a bulleted line, read from its FIRST
        glyph's ``bullet`` attribute (the same "first glyph of the line wins"
        convention alignment uses).  Returns ``""`` for an unbulleted line, so
        every non-bulleted line emits byte-for-byte as before.

        The prefix is a REAL-WIDTH label box -- ``\\makebox[W][l]{token}`` --
        that both sets the marker and advances the text by ``W``, so the
        marker sits on the text column and the body begins ``BULLET_GAP_PT``
        after it.  It replaces a zero-width left-overflow box that put the
        marker fifteen points OUTSIDE the column, where nothing in the box
        model reserved space for it.  ``W`` is ``bullet_reserve_pt`` of the
        marker's real TFM advance -- the identical number the FlowEngine
        reserves and the canvas painter draws into, so all three agree.

        ``is_continuation`` marks a line the canvas reached by SOFT-WRAPPING.
        Such a line carries the indent but no second marker: LaTeX sets a
        wrapped ``itemize`` body and every continuation at one indent with a
        single marker, whereas this exporter previously emitted one marker per
        visual line, so a paragraph wrapping to four lines put four bullets in
        the PDF.

        A marker whose advance cannot be measured yields ``""`` -- no box, no
        indent -- which is exactly what the FlowEngine reserves in that case,
        so the two stay consistent instead of one indenting without the other.
        """
        if not line_glyphs:
            return ""
        try:
            g = line_glyphs[0]
            style = getattr(g, "bullet", None)
            if style is None:
                return ""
            # The marker's effective size: the per-line bullet_size override
            # when set, else the glyph's own size (coupled).  The reserve, the
            # advance and the emitted \fontsize all read this one size, so the
            # decoupled marker's box and glyph match the canvas exactly.  The
            # override (None when unset) is passed to the emitter, so a line
            # with no override emits byte-for-byte as before.
            marker_size = float(g.bullet_marker_size_pt())
            size_override = getattr(g, "bullet_size", None)
            advance_pt = self._bullet_marker_advance_pt(
                style, marker_size, bool(g.bold))
            if advance_pt is None:
                # Mirror the FlowEngine's own fallback exactly: the marker
                # character's advance off the same face, measured at scale 1.0.
                # Returning "" here instead would emit an un-indented line
                # against a canvas that DID indent -- the two must fall back
                # together or the PDF stops reproducing the page.
                from monolith_qt.qt_metrics import QtFontMetrics
                marker = _BULLET_GLYPH.get(style)
                if not marker:
                    raise ValueError("unsupported bullet style %r" % style)
                advance_pt = QtFontMetrics().measure_pt(
                    marker, marker_size, bool(g.bold), 1.0)
            reserve_pt = _bullet_reserve_pt(advance_pt)
            if is_continuation:
                # A continuation already at its absolute canvas x needs no
                # indent emitted: the shift that placed it carries the flow's
                # label box with it.
                if absolute_x:
                    return ""
                return _bullet_indent_latex(reserve_pt)
            return _bullet_prefix_latex(
                style, reserve_pt, hanging=absolute_x,
                marker_size_pt=size_override, bold=bool(g.bold))
        except Exception as exc:
            record_exception("export_pdf", "emit_bullet", exc)
            raise RuntimeError(
                "bullet content could not be serialized for PDF export"
            ) from exc

    def _bullet_marker_advance_pt(self, style, size_pt, bold):
        """Real TFM CHARWD of a bullet marker in POINTS, or None when the
        metric is unavailable.

        The same resolution the canvas painter uses
        (``PageView._bullet_marker_advance_pt``) and the same number the
        FlowEngine is injected with, so the reserved box, the drawn marker and
        the emitted box are one measurement rather than three."""
        try:
            from monolith_core.tfm_widths import get_math_tfms
            w_pt = get_math_tfms().bullet_marker_width_pt(style, size_pt, bold)
        except Exception:
            return None
        if w_pt is None:
            return None
        try:
            return float(w_pt)
        except (TypeError, ValueError):
            return None

    def _page_border_overlay_latex(self, doc):
        """Document-level page border as an eso-pic shipout overlay drawn
        on EVERY page, reproducing the canvas's ten styles at the same
        inset / thickness.  Returns "" when no border is set."""
        if doc is None:
            return ""
        style = getattr(doc, "page_border_style", None)
        if style is None:
            return ""
        try:
            thickness_pt = float(
                getattr(doc, "page_border_thickness_pt", 0.5))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                "page-border thickness is invalid") from exc
        if thickness_pt <= 0.0:
            return ""
        try:
            page_w_pt, page_h_pt = doc.page_size_pt()
        except Exception as exc:
            raise RuntimeError(
                "page-border geometry could not be read") from exc
        try:
            from monolith_qt.page_borders import (
                EDGE_BORDER_INSET_PT, border_layout_pt)
        except Exception as exc:
            raise RuntimeError(
                "page-border layout implementation is unavailable") from exc
        pen_lm = getattr(doc, "pen_layout_mode", "margin")
        _orn_pt = thickness_pt
        if pen_lm == "edge":
            inset_l = inset_r = inset_t = inset_b = (
                EDGE_BORDER_INSET_PT + thickness_pt)
        else:
            margin_l, margin_r, margin_t, margin_b = doc.margins_pt()
            # The SAME derived offset the canvas uses (page_border_rect), read
            # from the same function so the exported frame and the painted one
            # cannot disagree about how far a style's ornaments push it out.
            # The import now hard-fails to "no border" rather than falling back
            # to a local constant pair: emitting the frame at a fabricated
            # offset would put the PDF and the canvas in different places,
            # which is worse than emitting nothing -- the same fail-safe this
            # method already applies to an unknown style.
            _offset_pt, _orn_pt = border_layout_pt(
                style, thickness_pt,
                min(margin_l, margin_r, margin_t, margin_b))
            inset_l = margin_l - _offset_pt
            inset_r = margin_r - _offset_pt
            inset_t = margin_t - _offset_pt
            inset_b = margin_b - _offset_pt
        body = self._border_tikz_body(
            style, thickness_pt, page_w_pt, page_h_pt,
            (inset_l, inset_r, inset_t, inset_b),
            _orn_pt, getattr(doc, "page_border_color", None))
        if not body:
            raise RuntimeError(
                "page-border content could not be serialized for PDF export")
        return (
            "\\AddToShipoutPictureBG{%\n"
            "  \\AtPageLowerLeft{%\n"
            "    \\begin{tikzpicture}[x=1bp,y=1bp,overlay]\n"
            + body
            + "    \\end{tikzpicture}}}\n"
        )

    def _border_tikz_body(self, style, thickness_pt, page_w_pt, page_h_pt,
                          insets, ornament_thickness_pt=None, color=None):
        """TikZ draw commands (origin = page lower-left, y up, units bp)
        replicating one page-border style, its frame ``insets`` -- (left,
        right, top, bottom) bp -- inside the page's edges.

        Every ornamental dimension -- inner-rule insets, corner arms, tick and
        grid pitches, dash runs, the heavy rules -- is read from
        ``page_borders.border_ornament_geometry``, the SAME point-space table the
        canvas draw functions read, so the two cannot disagree.  This replaces a
        local re-derivation from ``max(1, int(round(thickness_pt)))``, a
        quantization with no source that inflated every ornament of a
        non-integer border (a 1.5pt border rounded to 2pt, a third too large).
        Nothing here may re-derive an ornament locally; the table is the only
        authority.  When the table cannot be imported the border is omitted
        rather than emitted at fabricated dimensions -- the same fail-safe this
        method already applies to an unknown style and a degenerate rectangle.
        """
        try:
            from monolith_qt.page_borders import border_ornament_geometry
        except Exception as exc:
            raise RuntimeError(
                "page-border ornament geometry is unavailable") from exc
        inset_l, inset_r, inset_t, inset_b = (float(v) for v in insets)
        L = inset_l
        B = inset_b
        R = float(page_w_pt) - inset_r
        T = float(page_h_pt) - inset_t
        if R <= L or T <= B:
            return ""
        t = float(thickness_pt)
        # Engine (ornamental) styles render through the shared ornament engine:
        # the SAME primitives the canvas paints (page_borders.
        # _draw_engine_page_border), emitted as \draw / \fill in a scope shifted
        # to the border box's lower-left (L, B) so the PDF and the canvas frame
        # the identical geometry by construction.  Geometry and stroke both use
        # the full thickness, matching the canvas.  A basic style falls through
        # to the dual-path dispatch below, byte-for-byte unchanged.  Import
        # failure omits the border rather than raising -- the same fail-safe the
        # basic path applies for a missing geometry table.
        try:
            from monolith_core.text_box_borders import (
                is_fancy as _engine_is_fancy,
                border_primitives as _engine_border_primitives,
                render_primitives_tikz as _engine_render_tikz,
            )
        except Exception as exc:
            raise RuntimeError(
                "page-border rendering implementation is unavailable") from exc
        if _engine_is_fancy({"style": style}):
            _model = None
            if color:
                try:
                    from monolith_core.draw_model import tikz_color_model
                    _model = tikz_color_model(color)
                except Exception as exc:
                    raise RuntimeError(
                        "page-border color could not be serialized") from exc
            copt = ("color={%s}," % _model) if _model else ""
            fopt = ("color={%s}" % _model) if _model else ""
            lwopt = "line width=%.6fbp" % t
            prims = _engine_border_primitives(
                R - L, T - B, {"style": style, "width_pt": t, "color": color})
            lines = _engine_render_tikz(
                prims, copt, fopt, lwopt, lambda v: "%.6f" % float(v))
            if not lines:
                return ""
            out = ["      \\begin{scope}[shift={(%.6f,%.6f)}]\n" % (L, B)]
            for _ln in lines:
                out.append("      " + _ln + "\n")
            out.append("      \\end{scope}\n")
            return "".join(out)
        # Ornaments are sized from ornament_thickness_pt, which equals the
        # stroke except where border_layout_pt had to shrink the decoration to
        # keep the frame between the text and the paper edge.  Resolved on the
        # canvas side and passed in, so the exported frame and the painted one
        # are the same frame.
        if ornament_thickness_pt is None:
            orn_t = t
        else:
            try:
                orn_t = max(0.0, min(t, float(ornament_thickness_pt)))
            except (TypeError, ValueError):
                orn_t = t
        orn = border_ornament_geometry(orn_t)
        out = []
        # Optional stroke colour: the document's page_border_color threaded in,
        # converted to a TikZ model by the SAME tikz_color_model the figure
        # border uses -- one colour->TikZ rule, never re-derived here.  None (a
        # document with no chosen colour) yields no colour option, so the frame
        # emits byte-for-byte as before (pdflatex's default black), matching the
        # canvas painter's own None-default ink.
        color_opt = ""
        if color:
            try:
                from monolith_core.draw_model import tikz_color_model
                _model = tikz_color_model(color)
                if _model:
                    color_opt = "color={%s}," % _model
            except Exception as exc:
                raise RuntimeError(
                    "page-border color could not be serialized") from exc
        # UNIT FIX (F-3).  This body is drawn into an [x=1bp,y=1bp] overlay.
        # TeX's bp is DEFINED as 1/72 in -- it IS the PostScript point the
        # geometry below is already computed in -- so the readable PS-pt math
        # reaches the page unconverted and the PS->TeX factor that used to be
        # applied at this chokepoint is gone.  That factor was right in
        # principle but forced a floating-point multiply on every number and
        # then relied on PGF's fixed-point arithmetic to divide it back out,
        # which it does not do exactly.  Measured across all ten styles, read
        # out of the compiled content stream: worst corner residual 623 sp
        # before, 64 sp after.  What is left is PGF's own arithmetic and cannot
        # be removed from this side.
        #
        # This frame choice is specific to THIS overlay and must not be copied
        # to the float overlay, which is a different PGF code path with the
        # opposite outcome.  Measured at the same magnitudes:
        #
        #                       \draw path coords     \node placement
        #   x=1pt x 72.27/72         608 sp                 0 sp
        #   x=1bp, bare               63 sp               524 sp
        #   x=1pt + bp suffixes      608 sp                 0 sp
        #
        # A path coordinate is resolved against the frame's unit vectors, where
        # x=1bp is exact by definition; a node placement is routed through PGF's
        # own multiply, where a non-unit vector loses precision in proportion to
        # the coordinate.  This body emits only paths, so bp is correct here.
        # The float overlay emits only nodes and stays on the pre-multiplied
        # [x=1pt,y=1pt] frame, which is already at the measured optimum.
        #
        # Two number classes appear below and they are NOT interchangeable.  A
        # coordinate is a BARE number and is resolved against the frame -- it is
        # a bp, which is what is wanted.  A line width and a dash run carry an
        # EXPLICIT unit and are absolute, ignoring the frame entirely, so those
        # suffixes must be bp as well; leaving either at pt would put a stroke
        # and the path it strokes in different frames.
        #
        # Emission precision: %.6f, not %.2f.  Two decimals quantize every
        # coordinate and every line width to 0.01pt -- 655 sp of granularity, up
        # to +-328 sp of error -- which put the emitted border outside the <=1 sp
        # bar on its own, however exact the geometry feeding it.  Six decimals is
        # 0.0655 sp, and matches the precision the table grid already emits at.
        def rect(x0, y0, x1, y1, lw):
            out.append(
                "      \\draw[%sline width=%.6fbp] (%.6f,%.6f) rectangle "
                "(%.6f,%.6f);\n" % (color_opt, lw, x0, y0, x1, y1))

        def seg(x0, y0, x1, y1, lw):
            out.append(
                "      \\draw[%sline width=%.6fbp] (%.6f,%.6f) -- "
                "(%.6f,%.6f);\n" % (color_opt, lw, x0, y0, x1, y1))

        if style == "single":
            rect(L, B, R, T, t)
        elif style == "double":
            ins = orn.double_inset
            rect(L, B, R, T, t)
            rect(L + ins, B + ins, R - ins, T - ins, t)
        elif style == "title-block":
            seg(L, T, R, T, t)
            seg(L, B, L, T, t)
            seg(R, B, R, T, t)
            seg(L, B, R, B, orn.title_bottom_rule)
        elif style == "engineering-frame":
            ins = orn.eng_inset
            rect(L, B, R, T, t)
            rect(L + ins, B + ins, R - ins, T - ins, t)
            tk = orn.eng_tick
            for cx, cy in ((L, B), (R, B), (L, T), (R, T)):
                seg(cx - tk, cy, cx + tk, cy, t)
                seg(cx, cy - tk, cx, cy + tk, t)
        elif style == "drafting-corners":
            ln = orn.corner_arm
            seg(L, T, L + ln, T, t)
            seg(L, T, L, T - ln, t)
            seg(R - ln, T, R, T, t)
            seg(R, T, R, T - ln, t)
            seg(L, B, L + ln, B, t)
            seg(L, B, L, B + ln, t)
            seg(R - ln, B, R, B, t)
            seg(R, B, R, B + ln, t)
        elif style == "tick-rule":
            rect(L, B, R, T, t)
            spc = orn.tick_spacing
            tk = orn.tick_len
            x = L + spc
            while x < R - spc / 2:
                seg(x, T, x, T - tk, t)
                seg(x, B, x, B + tk, t)
                x += spc
            y = T - spc
            while y > B + spc / 2:
                seg(L, y, L + tk, y, t)
                seg(R, y, R - tk, y, t)
                y -= spc
        elif style == "grid-frame":
            rect(L, B, R, T, t)
            spc = orn.grid_spacing
            gw = orn.grid_rule
            x = L + spc
            while x < R:
                seg(x, B, x, T, gw)
                x += spc
            # Anchor the horizontals at the TOP edge, stepping DOWN, because
            # that is where the canvas anchors them and the export reproduces
            # the canvas.  Stepping UP from B instead placed every horizontal
            # line elsewhere whenever the frame height was not a whole multiple
            # of the pitch: at the default page and margins the frame is 648pt
            # against a 48pt pitch (13.5 steps), so all thirteen lines sat 24pt
            # -- 1572864 sp -- off the drawn grid.  The verticals already anchor
            # at L on both sides; this puts the horizontals on the same corner.
            y = T - spc
            while y > B:
                seg(L, y, R, y, gw)
                y -= spc
        elif style == "dashed":
            d = orn.dash_on
            gp = orn.dash_off
            out.append(
                "      \\draw[line width=%.6fbp,dash pattern=on %.6fbp "
                "off %.6fbp] (%.6f,%.6f) rectangle (%.6f,%.6f);\n"
                % (t, d, gp, L, B, R, T))
        elif style == "registration":
            rect(L, B, R, T, t)
            arm = orn.reg_arm
            ins = orn.reg_inset
            for cx, cy in ((L, B), (R, B), (L, T), (R, T)):
                ox = cx + (ins if abs(cx - L) < 1e-6 else -ins)
                oy = cy + (ins if abs(cy - B) < 1e-6 else -ins)
                seg(ox - arm, oy, ox + arm, oy, t)
                seg(ox, oy - arm, ox, oy + arm, t)
        elif style == "heavy-light":
            hv = orn.heavy_rule
            rect(L, B, R, T, hv)
            ins = orn.heavy_inset
            rect(L + ins, B + ins, R - ins, T - ins, t)
        else:
            raise ValueError("unsupported page-border style %r" % style)
        return "".join(out)

    # -- TeX source assembly -------------------------------------------

    def build_diagnostic_tex_source(self):
        """Public entry for the in-canvas diagnostics check: produce the SAME
        LaTeX the normal export builds, plus a side-channel line index that maps
        each generated-source line back to its document page and source glyph
        indices.  Returns ``(source, line_index)`` where ``line_index`` is the
        list of ``(tex_start_line, page_idx, glyph_idxs)`` records consumed by
        ``monolith_core.diagnostics.resolve``.  The instrumentation flag is set
        only for this call and always reset, so the ordinary export path emits
        no records and is byte-for-byte unaffected."""
        self._diag_instrument = True
        self._diag_line_index = []
        try:
            source = self._build_tex_source()
            return source, list(getattr(self, "_diag_line_index", []))
        finally:
            self._diag_instrument = False

    def begin_diagnostic_tex_build(self, on_done):
        """build_diagnostic_tex_source as Check Document runs it: built as
        every interactive build of the source is (_begin_tex_build -- in the
        window a slice at a time under its progress dialog), then handed to
        ``on_done(source, line_index, error)``, called exactly once:
        ``source`` and its ``line_index``, or None and None with ``error``
        the exception the build raised, or None, None, None when it was
        cancelled.  The instrumentation flag is set for this build only and
        reset as it ends, so no other build emits its records.  A build
        already under way is not interrupted: ``on_done`` is told so, as an
        error, at once."""
        if self._tex_build is not None:
            on_done(None, None, RuntimeError(
                "a LaTeX source is already being built"))
            return
        self._diag_instrument = True
        self._diag_line_index = []

        def built(source, error):
            line_index = list(getattr(self, "_diag_line_index", []))
            self._diag_instrument = False
            if source is None:
                on_done(None, None, error)
            else:
                on_done(source, line_index, None)

        self._begin_tex_build("Check Document", "Checking document", built)

    def _fid_mark(self, g):
        """Instrumentation hook.  When fidelity instrumentation is on,
        return a zero-width zsavepos marker for a word-start glyph (matched
        by identity), else "".  The leavevmode prefix forces a zero-width
        horizontal box so the marker cannot migrate onto the vertical list
        and mis-record the line's origin; mid-line it is a harmless no-op.
        Off by default, so the normal export emits "" and stays
        byte-identical."""
        if not getattr(self, "_fid_instrument", False):
            return ""
        widx = self._fid_wordstart_ids.get(id(g))
        if widx is None:
            return ""
        return "\\leavevmode\\zsavepos{w%d}" % widx

    def build_fidelity_tex_source(self):
        """Public entry for the fidelity harness: produce the SAME LaTeX the
        normal export builds, plus a zref-savepos marker at every word
        start.  Returns (source, labels) with labels 'w0'..'w{N-1}' in
        document order.  The instrumentation flag is set only for this call
        and always reset, so the ordinary export path is never affected."""
        self._fid_instrument = True
        try:
            source = self._build_tex_source()
            labels = ["w%d" % k
                      for k in range(getattr(self, "_fid_word_count", 0))]
            return source, labels
        finally:
            self._fid_instrument = False

    def _page_float_boxes(self, page, doc):
        """The page's floats as ``(x, y, w, h)`` pt exclusion boxes for the flow
        engine, each taken from ``contain_float(fo)`` -- the SAME contained box
        the overlay draws the object at (see ``_page_floats_overlay_latex``) --
        rather than the raw stored box.  For a float the export re-clamps (its
        stored box not wholly inside the current printable rectangle) the text
        then wraps around exactly the rectangle the object occupies, instead of
        the unclamped box it used to.  ``contain_float`` is idempotent on an
        already-legal float (returns it unchanged), so for the normal case the
        boxes are byte-for-byte what they were before -- no regression.

        Returns ``None`` when the page has no float (leaving the float-free flow
        path untouched).  Geometry failures propagate: flowing against a raw or
        absent exclusion box while drawing the contained float elsewhere can
        produce a nominally successful PDF with text underneath user content.
        """
        floats = getattr(page, "floats", None) or []
        if not floats:
            return None
        clamp = getattr(doc, "contain_float", None) if doc is not None else None
        boxes = []
        for fo in floats:
            # WP-1: a Package Block (LatexBlockContainer) is a first-class flow
            # float on export too, matching the canvas (page_view._flow_glyphs)
            # and superseding WP-PB-12. Its contained box enters the exclusion
            # set so the exported text wraps beside it and _is_float_gap /
            # _line_float_segments split the line around it on exactly the lines
            # the canvas split -- keeping canvas/PDF parity by construction. The
            # block is still emitted as its \MonolithPDF overlay node by
            # _page_floats_overlay_latex (independent of this set): exclusion box
            # AND overlay node, the same duality every other float has.
            bfo = fo
            if clamp is not None:
                bfo = clamp(fo)
            # SAME ink-aware exclusion the canvas uses
            # (FloatingObject.flow_exclusion_box on the CONTAINED float):
            # text wraps around the drawing, not the padded frame, and the
            # exported wrap matches the canvas by construction. A
            # box-filling atom returns its full box, so a normal figure /
            # table / block / math float is byte-for-byte as before.
            boxes.append(bfo.flow_exclusion_box())
        return boxes if boxes else None

    @staticmethod
    def _is_float_gap(y_top_pt, line_h_pt, pen_end_pt, next_start_pt,
                      float_boxes):
        """True when the horizontal gap ``[pen_end_pt, next_start_pt)`` between
        two consecutive glyphs on a line whose vertical BAND is
        ``[y_top_pt, y_top_pt + line_h_pt)`` is the empty band a free-placed
        float carves out -- i.e. some float box overlaps that line band AND its
        x-span lies inside the gap.

        The vertical test is the SAME half-open band overlap the canvas
        FlowEngine uses to wrap a line around a float
        (``layout._float_bands_overlapping``: ``fy < y_top + line_h and
        fy + fh > y_top``), so the export splits a line on exactly the lines the
        canvas split it on -- INCLUDING the line at a float's lower edge, whose
        baseline sits just below the float but whose band (the line slab the
        canvas resolved) still overlaps it.  Testing the baseline POINT alone
        (``fy <= y_baseline <= fy + fh``) missed that line, so its surviving
        glyphs were re-packed continuously and printed through the float's
        bottom.

        Using the float boxes (rather than a bare distance threshold) means an
        ordinary wide inter-word space is never mistaken for a float gap.  Pure;
        ``float_boxes`` are ``(x, y, w, h)`` pt, top-left origin, y down."""
        if next_start_pt - pen_end_pt <= 1.0:
            return False
        band_bottom = y_top_pt + line_h_pt
        for fb in float_boxes or ():
            try:
                fx = float(fb[0]); fy = float(fb[1])
                fw = float(fb[2]); fh = float(fb[3])
            except (TypeError, ValueError, IndexError):
                continue
            if fw <= 0.0 or fh <= 0.0:
                continue
            if (fy < band_bottom and (fy + fh) > y_top_pt
                    and fx < next_start_pt and (fx + fw) > pen_end_pt):
                return True
        return False

    def _line_float_segments(self, line_glyphs, line_idxs, placed,
                             caret_positions, float_boxes):
        """Split one visual line into the horizontal SEGMENTS the canvas flowed
        it into around free-placed floats.

        On the canvas a line that meets a float is laid out as a left run and a
        right run at the SAME baseline, with the float's width as an empty gap
        between them (FlowEngine ``_line_band_segments``).  The placed glyphs
        already carry those run x-positions, so a segment boundary is exactly a
        consecutive-glyph gap that ``_is_float_gap`` attributes to a float.

        The float / line overlap is judged on the line's vertical BAND, taken
        from the canvas's own ``caret_positions[gi] = (x, y_top, line_h)`` (the
        very slab the FlowEngine resolved that line against the floats), so the
        export splits exactly the lines the canvas split -- the line at a
        float's bottom edge included.  When caret geometry is absent (an older
        flow result), the band falls back to the placed glyph's ink extent
        (``y_baseline -/+ ascent/descent``), which still overlaps a float at a
        line's bottom edge -- unlike the baseline point used before.

        Returns a list of ``(segment_glyphs, segment_first_placed_idx)``,
        left-to-right, **only when the line genuinely wraps** (>= 2 segments);
        otherwise ``None`` so the caller keeps its existing single-run emission
        byte-for-byte.  ``None`` as well when geometry is unusable (no placed,
        no float boxes, index mismatch), so a headless or float-free export is
        unaffected."""
        if (placed is None or not float_boxes or not line_idxs
                or not line_glyphs
                or len(line_glyphs) != len(line_idxs)):
            return None
        n_cp = len(caret_positions) if caret_positions is not None else 0
        segs = []
        cur_glyphs = []
        cur_first = None
        prev_idx = None
        for g, gi in zip(line_glyphs, line_idxs):
            if not (0 <= gi < len(placed)):
                return None
            pg = placed[gi]
            if cur_glyphs and prev_idx is not None:
                ppg = placed[prev_idx]
                try:
                    pen_end = float(ppg.x_pt) + float(ppg.width_pt)
                    nxt = float(pg.x_pt)
                except (TypeError, ValueError, AttributeError):
                    return None
                # The line's vertical band: prefer the canvas's own
                # caret_positions[gi] (the gap is between two same-line glyphs,
                # so the insertion point before gi is mid-line and carries this
                # line's slab); fall back to the glyph ink extent when caret
                # geometry is unavailable.
                y_top = line_h = None
                if 0 <= gi < n_cp:
                    cp = caret_positions[gi]
                    try:
                        y_top = float(cp[1]); line_h = float(cp[2])
                    except (TypeError, ValueError, IndexError):
                        y_top = line_h = None
                if y_top is None or line_h is None or line_h <= 0.0:
                    try:
                        ybase = float(pg.y_baseline_pt)
                        asc = float(getattr(pg, "ascent_pt", 0.0) or 0.0)
                        desc = float(getattr(pg, "descent_pt", 0.0) or 0.0)
                    except (TypeError, ValueError, AttributeError):
                        return None
                    y_top = ybase - asc
                    line_h = asc + desc
                if self._is_float_gap(y_top, line_h, pen_end, nxt,
                                      float_boxes):
                    segs.append((cur_glyphs, cur_first))
                    cur_glyphs = []
                    cur_first = None
            if cur_first is None:
                cur_first = gi
            cur_glyphs.append(g)
            prev_idx = gi
        if cur_glyphs:
            segs.append((cur_glyphs, cur_first))
        return segs if len(segs) >= 2 else None

    def _line_alignment_segments(self, line_glyphs, line_idxs, placed):
        """Split one visual line into exact-x SEGMENTS when it carries more than
        one horizontal alignment (the per-segment alignment feature).

        Returns ``None`` for a UNIFORMLY aligned line -- every non-space glyph
        sharing one ``align`` value, which is every line in any pre-feature
        document -- so the caller keeps the historic alignment path byte-for-byte
        unchanged.  For a MIXED line it returns per-segment
        ``(seg_glyphs, seg_first)`` tuples: each space-delimited segment becomes
        its own segment, pinned to its exact canvas x through the same proven
        ``\\makebox[0pt][l]{\\hspace*{x}..}`` idiom the float / expression paths
        use.  Because every segment is emitted at the canvas x the FlowEngine
        already resolved for it, per-segment alignment reproduces in the PDF by
        construction -- the exporter copies the canvas geometry rather than
        re-deriving it, so canvas and PDF cannot diverge.  The inter-segment
        spaces carry no ink and are dropped; their width is already folded into
        the following segment's canvas offset.
        """
        if (placed is None or not line_idxs or not line_glyphs
                or len(line_glyphs) != len(line_idxs)):
            return None
        if any(not (0 <= gi < len(placed)) for gi in line_idxs):
            return None
        aligns = set()
        for g in line_glyphs:
            if getattr(g, "char", None) == " ":
                continue
            if g.is_newline() or g.is_page_break():
                continue
            aligns.add(getattr(g, "align", None))
        if len(aligns) <= 1:
            return None
        segs = []
        cur_glyphs = []
        cur_first = None
        for g, gi in zip(line_glyphs, line_idxs):
            if getattr(g, "char", None) == " ":
                if cur_glyphs:
                    segs.append((cur_glyphs, cur_first))
                    cur_glyphs = []
                    cur_first = None
                continue
            if not cur_glyphs:
                cur_first = gi
            cur_glyphs.append(g)
        if cur_glyphs:
            segs.append((cur_glyphs, cur_first))
        if not segs:
            return None
        return segs

    def _line_expression_segments(self, line_glyphs, line_idxs, placed):
        """Split one visual line into exact-x SEGMENTS at expression
        boundaries: each math atom (a ``MathContainer``) and each surrounding
        run of non-math glyphs becomes its own segment, pinned to its canvas x.
        This widens the proven float-segment exact-x path
        (``\\makebox[0pt][l]{\\hspace*{x}..}``) to ORDINARY lines, so the
        canvas's measured inter-expression spacing (e.g. two spacebars between
        two expressions) is reproduced exactly instead of collapsing to a single
        interword glue when TeX re-flows the run.  Because each atom's left edge
        is pinned to its own ``placed[i].x_pt``, the gap between expressions
        equals the canvas gap regardless of TeX kerning or glue.

        Returns ``(segment_glyphs, segment_first_placed_idx)`` left-to-right
        ONLY when the line carries a math atom AND yields >= 2 segments (so a
        boundary actually exists to honor); otherwise ``None`` so a pure-text
        line, or a lone atom with nothing to space against, keeps its existing
        single-run emission byte-for-byte.  ``None`` as well when the placed
        geometry is unusable, so a headless / page-view-less export is
        unaffected."""
        if (placed is None or not line_idxs or not line_glyphs
                or len(line_glyphs) != len(line_idxs)):
            return None
        if not any(isinstance(g, MathContainer) for g in line_glyphs):
            return None
        segs = []
        cur_glyphs = []
        cur_first = None
        prev_is_math = False
        for g, gi in zip(line_glyphs, line_idxs):
            if not (0 <= gi < len(placed)):
                return None
            is_math = isinstance(g, MathContainer)
            # Start a fresh segment at every text<->math transition AND between
            # two adjacent math atoms, so each atom's left edge is pinned to its
            # OWN canvas x; a run of plain text stays one segment.
            if cur_glyphs and (is_math or prev_is_math):
                segs.append((cur_glyphs, cur_first))
                cur_glyphs = []
                cur_first = None
            if cur_first is None:
                cur_first = gi
            cur_glyphs.append(g)
            prev_is_math = is_math
        if cur_glyphs:
            segs.append((cur_glyphs, cur_first))
        return segs if len(segs) >= 2 else None

    def _page_soft_wrap_starts(self, page, doc):
        """_page_soft_wrap_starts_steps run to its end: the soft-wrap starts,
        at once."""
        return drive(self._page_soft_wrap_starts_steps(page, doc))

    def _page_soft_wrap_starts_steps(self, page, doc):
        """Glyph indices in ``page.glyphs`` at which the canvas SOFT-WRAPPED a
        visual line (a column-overflow break, including the giant-word
        mid-character fallback), so the export can break the emitted paragraph
        at exactly those points and let TeX REPRODUCE the canvas wrapping rather
        than re-decide it (Principle I -- the canvas is the single layout
        authority; export only honors it).

        The breaks come from a FlowEngine configured exactly as the one the
        canvas paints with -- the page view's export engine
        (PageView.export_flow: built alike, with the live metrics router), at
        its current viewport scale -- run with the page's float boxes built
        exactly as page_view._layout_pages builds them, so the soft-wrap
        points are identical to what is on screen.  Structural absence (no page
        view, no flow engine, or no glyphs) returns an empty frozenset, in which
        case _build_tex_source splits on hard breaks only -- byte-for-byte as
        before -- so a headless or page-view-less export never regresses.  A
        present live flow that faults propagates; silently changing wrapping
        would make a degraded PDF look successful.

        A step generator (monolith_core.resumable) whose value is that set:
        it pauses inside the flow (FlowEngine.flow_steps), and the export
        engine is the export's own, so a flow suspended between two slices
        of a build holds no engine anything else runs on.
        """
        pv = getattr(self._x, "page_view", None)
        if pv is None:
            return frozenset()
        flow = getattr(pv, "export_flow", None)
        if flow is None:
            return frozenset()
        glyphs = list(getattr(page, "glyphs", None) or [])
        if not glyphs:
            return frozenset()
        try:
            vs = float(getattr(pv, "viewport_scale", 1.0)) or 1.0
        except (TypeError, ValueError):
            vs = 1.0
        # Page floats -> (x, y, w, h) pt boxes from each float's CONTAINED box
        # (the same box the overlay draws the object at), so a line that wraps
        # around a float breaks identically to where the object renders.  No
        # floats -> None, leaving the float-free flow path untouched.
        fbs = self._page_float_boxes(page, doc)
        # The rest of the paragraphs the page's glyphs are cut from, as the
        # canvas lays the page out with them (PageView.paragraph_carry_for):
        # a page that opens inside a paragraph begun on the page before sets
        # its first line as that paragraph's next line.
        paragraph = self._page_paragraph_carry(pv, page)
        result = yield from flow.flow_steps(
            glyphs, vs, doc=doc, float_boxes=fbs,
            footnote_carry=getattr(page, "footnote_carry_in", ()),
            paragraph_carry=paragraph,
            page_end=self._page_end(pv, page))
        from monolith_core.layout import soft_wrap_start_indices
        # The page's first line continues a paragraph begun on the page before
        # when the carry holds its lead: it is a continuation, as a soft-wrapped
        # line is (no second list label).
        return frozenset(soft_wrap_start_indices(
            result, bool(paragraph.lead)))

    @staticmethod
    def _page_end(pv, page):
        """How the page view ends ``page``'s text, which LaTeX's output
        sets the page's glue by (PageView.page_end_for), None for a view
        without it."""
        resolve = getattr(pv, "page_end_for", None)
        if resolve is None:
            return None
        return resolve(page)

    @staticmethod
    def _page_paragraph_carry(pv, page):
        """The paragraph carry the page view lays ``page`` out with
        (PageView.paragraph_carry_for), or none for a view without it."""
        from monolith_core.paragraph_carry import NO_PARAGRAPH_CARRY
        resolve = getattr(pv, "paragraph_carry_for", None)
        if resolve is None:
            return NO_PARAGRAPH_CARRY
        return resolve(page)

    def _page_align_geometry(self, page, doc, float_free=False):
        """_page_align_geometry_steps run to its end: the alignment
        geometry, at once."""
        return drive(self._page_align_geometry_steps(page, doc, float_free))

    def _page_align_geometry_steps(self, page, doc, float_free=False):
        """Companion to _page_soft_wrap_starts: re-run the page view's
        FlowEngine and return (placed, col_w, caret_positions) -- the
        placed-glyph list (each carrying x_pt and width_pt AFTER the canvas's
        own alignment shift), the canvas printable column width, and the flow's
        per-insertion-point band list.  The first two let _build_tex_source
        HONOR the canvas's horizontal placement of a centred or right-aligned
        line -- shifting it by the canvas's own offset -- instead of emitting
        \\centering/\\raggedleft and letting TeX re-derive the offset from its
        own (slightly different) line width (Principle I: the canvas is the
        single layout authority).

        ``caret_positions[i]`` is the canvas's ``(x_pt, y_top_pt,
        line_height_pt)`` for the insertion point at glyph index ``i`` (same
        document indexing as ``placed``), i.e. the exact vertical BAND
        [y_top, y_top + line_h) the FlowEngine resolved that line against the
        page's floats (layout._line_band_segments).  _line_float_segments uses
        it so the export splits a float-wrapped line on the SAME band the canvas
        wrapped on -- not on the glyph baseline alone, which misses the line at a
        float's bottom edge whose baseline sits just below the float but whose
        glyphs still rise into it.

        Returns (None, None, None) when the live geometry source is absent -- no
        page view, no flow engine, no glyphs, or no page size -- in which case
        the historic \\centering/\\raggedleft path is kept and the wrap-split is
        skipped, byte-for-byte as before.  A present live flow that faults
        propagates rather than producing a falsely successful layout downgrade.

        A step generator (monolith_core.resumable) whose value is that
        triple, its flow run on the page view's export engine
        (PageView.export_flow) a pause at a time, as
        _page_soft_wrap_starts_steps runs its own.
        """
        pv = getattr(self._x, "page_view", None)
        if pv is None:
            return None, None, None
        flow = getattr(pv, "export_flow", None)
        if flow is None:
            return None, None, None
        glyphs = list(getattr(page, "glyphs", None) or [])
        if not glyphs:
            return None, None, None
        try:
            vs = float(getattr(pv, "viewport_scale", 1.0)) or 1.0
        except (TypeError, ValueError):
            vs = 1.0
        # Exclusion boxes from each float's CONTAINED box (see
        # _page_float_boxes), matching the overlay's drawn object.  With
        # float_free set, the page is re-flowed with NO float boxes, giving the
        # baseline the body text would take absent every float -- the reference
        # the vertical float-drop correction (see _build_tex_source) measures
        # each line's real drop against.
        fbs = None if float_free else self._page_float_boxes(page, doc)
        carry = getattr(page, "footnote_carry_in", ())
        paragraph = self._page_paragraph_carry(pv, page)
        result = yield from flow.flow_steps(
            glyphs, vs, doc=doc, float_boxes=fbs, footnote_carry=carry,
            paragraph_carry=paragraph,
            page_end=self._page_end(pv, page))
        placed = getattr(result, "placed", None)
        if not placed:
            return None, None, None
        if not float_free:
            # The citations of this flow: the engine and viewport that
            # measured them, and the size, width and x each was set at --
            # what _citation_latex writes them from.
            self._citation_engine = (flow, vs)
            for glyph, set_glyph in zip(glyphs, placed):
                if isinstance(glyph, CitationGlyph) and set_glyph is not None:
                    self._citation_sets[id(glyph)] = (
                        float(set_glyph.size_pt), float(set_glyph.width_pt),
                        float(set_glyph.x_pt))
            # The characters of the citations this flow's justify pass set
            # (layout.CitationMark) -- the FlowEngine leaves them on itself
            # beside its hyphens, as the page view takes them
            # (PageView._engine_marks) -- the moment it ends: each citation's
            # characters on every line it is broken across, with the flow's
            # lines (a line its characters stand on alone holds no glyph):
            # what _citation_latex and _citation_lines (the placed and the
            # flowed emission's citation lines) write them from.
            cite_marks = tuple(getattr(flow, "_justify_citations", ()))
            by_glyph = {}
            for mark in cite_marks:
                by_glyph.setdefault(id(mark.glyph), []).append(mark)
            self._citation_marks.update(
                (key, tuple(found)) for key, found in by_glyph.items())
            self._page_citations[id(page)] = (
                page, cite_marks,
                tuple(tuple(line) for line in (result.lines or ())))
            # The hyphens ending this flow's justified lines -- the FlowEngine
            # leaves them on itself, outside the FlowResult, as the page view
            # takes them (PageView._engine_marks) -- the moment it ends,
            # before the engine lays anything else out; kept for the lines the
            # flow carries -- its glyphs' and its citation characters' (a
            # line they alone stand on holds no glyph) -- as the canvas
            # paints them.
            baselines = frozenset(
                [round(p.y_baseline_pt, 1) for p in placed if p is not None]
                + [round(mark.baseline_pt, 1) for mark in cite_marks])
            self._page_hyphens[id(page)] = (page, tuple(
                hyphen for hyphen in getattr(flow, "_justify_hyphens", ())
                if round(hyphen[1], 1) in baselines))
            # The page's footnotes, from this SAME flow of the page view's own
            # engine (FlowEngine.footnote_area: the routine that reserved
            # their space on the canvas, walking its lines with its citation
            # characters), for _page_body_nodes to place.
            found = yield from flow.footnote_area_steps(
                glyphs, result, vs, doc=doc, carry=carry,
                citations=cite_marks, foot=doc.page_ends_forced(page),
                paragraph_carry=self._page_paragraph_carry(pv, page))
            self._page_footnote_areas[id(page)] = (page, found)
            # Its margin notes, from the same flow (FlowEngine.margin_notes:
            # the routine the canvas paints them by).
            notes = flow.margin_notes(glyphs, result, vs, doc=doc)
            self._page_margin_notes[id(page)] = (page, notes)
            # The citations its notes set, as their lines set them.
            note_pieces = list(found[0].pieces) if (
                found is not None and found[0] is not None) else []
            for placement in notes or ():
                note_pieces.extend(placement.box.pieces)
            # A note's citation is set character by character (each a
            # piece: _note_piece_nodes); the flowed emission's \footnote
            # lets TeX set the note, the citation at the size its note set
            # it, at its natural width.
            for piece in note_pieces:
                if (isinstance(piece.glyph, CitationGlyph)
                        and not piece.hyphen):
                    self._citation_sets[id(piece.glyph)] = (
                        float(piece.size_pt), None, None)
        col_w = float(doc.printable_dims_pt()[0])
        if not (col_w > 0.0):
            return None, None, None
        caret_positions = getattr(result, "caret_positions", None)
        return placed, col_w, caret_positions

    # -- building the LaTeX source ---------------------------------------------
    #
    # Every interactive build of the source -- the export's main document,
    # the raw .tex an export without its engine saves, Check Document's
    # instrumented source -- begins at _begin_tex_build.  In the window (its
    # pagination pump drives the layout) the build is one slice job of the
    # pump's (_TexBuild): a slice at a time, a fraction of a page each,
    # under a window-modal progress dialog that names the operation and the
    # document revision; it settles the numbering first, parking while the
    # pump paginates what that asks for, and starts again whenever the
    # document's flow stamp moves on before it ends.  Without the pump the
    # source is built at once, as it always was.  Either way the source is
    # the same, byte for byte: one step generator (_build_tex_source_steps)
    # serves both.

    def _begin_tex_build(self, title, activity, on_done,
                         progress_dialog=False):
        """Build the export's LaTeX source and hand it to ``on_done(source,
        error)``, called exactly once: ``source`` the source, or None with
        ``error`` the exception the build raised, or None with ``error`` None
        when the build was cancelled.  ``title`` names the operation (the
        dialog's title), ``activity`` what it is doing ("Exporting PDF").

        In the window: a slice at a time (see the section comment above),
        ``on_done`` called as an event of its own once the build has ended.
        Without the pump: at once, ``on_done`` called before this returns --
        under the historic QProgressDialog when ``progress_dialog`` is set
        and the document has PROGRESS_MIN_PAGES pages or more."""
        pump = getattr(self._x, "bulk_pump", None)
        if pump is None or not pump.drives_layout():
            self._build_tex_source_now(title, activity, on_done,
                                       progress_dialog)
            return
        if self._tex_build is not None:
            on_done(None, RuntimeError(
                "a LaTeX source is already being built"))
            return
        with _lt.TELEMETRY.scope("tex_build_begin", operation_title=title,
                                 revision=self._x.document.revision):
            self._start_tex_build(pump, title, activity, on_done)

    # THE DOCUMENT CHECK.  Before an export asks where to save, it decides
    # from the whole document the engine it builds for (a family only
    # xelatex renders, a character pdflatex cannot set), and before it
    # stages anything it reads the document's Package Blocks and the images
    # it places: three scans of every glyph of every page, about 570 ms of
    # the test machine's GUI thread for a 500,000-character document when
    # the command made them at once.  They are made first, as one step
    # generator (_export_scan_steps) run like the source build -- a slice
    # at a time under the export's window-modal progress dialog, its edit
    # barrier held, so the document is one revision throughout -- and the
    # export goes on from what they found (_export_scanned).  What they found
    # is the document's while its revision is the one checked; planning and
    # staging read it then (_scanned_latex_blocks, _scanned_placed_images)
    # and scan the document again at once otherwise.  Without the pump the
    # check is made at once, as the scans were.

    def _begin_export_scan(self, on_done):
        """Make the export's document check (_export_scan_steps) and hand
        it to ``on_done(scan, error)``, called exactly once: ``scan`` the
        _ExportScan, or None with ``error`` the exception the check raised,
        or None with ``error`` None when it was cancelled.  In the window a
        slice at a time (THE DOCUMENT CHECK), ``on_done`` called as an event
        of its own once the check has ended; without the pump at once,
        ``on_done`` called before this returns."""
        doc = self._x.document
        pump = getattr(self._x, "bulk_pump", None)
        if pump is None or not pump.drives_layout():
            try:
                scan = drive(self._export_scan_steps(doc))
            except Exception as exc:
                traceback.print_exc()
                on_done(None, exc)
                return
            on_done(scan, None)
            return
        if self._tex_build is not None:
            on_done(None, RuntimeError(
                "a LaTeX source is already being built"))
            return
        with _lt.TELEMETRY.scope("export_scan_begin",
                                 revision=doc.revision):
            self._start_tex_build(
                pump, "Export PDF", "Exporting PDF", on_done,
                steps_factory=lambda _wake: self._export_scan_steps(doc),
                checking=True)

    def _export_scan_steps(self, doc):
        """The export's document check (THE DOCUMENT CHECK) as a step
        generator (monolith_core.resumable) whose value is its _ExportScan:
        the engine (_select_export_engine_steps), the Package Blocks
        (_doc_latex_blocks_steps) and the placed images
        (_placed_images_steps) of ``doc`` at its revision now, each scan
        pausing before every page.  TEX_COMPOSING is yielded first: a driver
        building a slice at a time takes the document's flow stamp there and
        checks again from the beginning should it move on before the check
        ends.  A Package Block scan or an image enumeration that raises is
        kept as its result, to be raised where the export reads it."""
        yield TEX_COMPOSING
        revision = doc.revision
        engine = yield from self._select_export_engine_steps(doc)
        try:
            blocks = yield from self._doc_latex_blocks_steps(doc)
        except Exception as exc:
            blocks = exc
        try:
            images = yield from self._placed_images_steps(doc)
        except Exception as exc:
            images = exc
        return _ExportScan(revision, engine, blocks, images)

    def _start_tex_build(self, pump, title, activity, on_done,
                         steps_factory=None, checking=False):
        """_begin_tex_build in the window: the build made (_TexBuild), its
        dialog shown, its edit barrier held and its job submitted.
        ``steps_factory`` makes its step generator given its wake (default
        _build_tex_source_steps); ``checking`` marks the export's document
        check (_begin_export_scan)."""
        try:
            parent = self._x.parent_window()
        except Exception:
            parent = None
        doc = self._x.document
        self._tex_build_seq += 1
        seq = self._tex_build_seq
        build = _TexBuild(seq, title, activity, on_done)
        build.wake = functools.partial(self._wake_tex_build, seq)
        build.factory = (steps_factory if steps_factory is not None
                         else self._build_tex_source_steps)
        build.checking = bool(checking)
        build.steps = build.factory(build.wake)
        build.job = SliceJob(
            SliceKey(id(doc), ("tex_build", id(self)), doc.revision, None,
                     seq),
            self._tex_build_step, priority=SLICE_P2_PREFETCH,
            kind="tex_build", on_end=self._tex_build_ended)
        build.dialog = _TexBuildDialog(title, parent)
        build.dialog.canceled.connect(
            functools.partial(self._cancel_tex_build, seq))
        barrier = getattr(self._x, "edit_barrier", None)
        if barrier is not None:
            barrier.acquire()
            build.barrier = barrier
        self._tex_build = build
        self._show_tex_build(build)
        QTimer.singleShot(
            _TexBuildDialog.MINIMUM_DURATION_MS,
            build.dialog,
            functools.partial(self._reveal_tex_build_dialog, seq))
        pump.submit_slice_job(build.job)

    def _build_tex_source_now(self, title, activity, on_done,
                              progress_dialog):
        """_begin_tex_build without the pagination pump: the source built
        at once (_build_tex_source) and handed to ``on_done`` before this
        returns.  With ``progress_dialog``, a document of PROGRESS_MIN_PAGES
        pages or more is built under a modal QProgressDialog that reports
        'building page X of N' (its setValue lets the event loop run, so the
        window stays painted) and whose Cancel abandons the build; a smaller
        one finishes too fast to need it.  A build that raises is reported
        (its traceback printed) and handed over as ``error``."""
        try:
            n_pages = len(self._x.document.pages)
        except Exception:
            n_pages = 0
        try:
            if not progress_dialog or n_pages < self.PROGRESS_MIN_PAGES:
                source = self._build_tex_source()
            else:
                try:
                    parent = self._x.parent_window()
                except Exception:
                    parent = None
                dlg = QProgressDialog("%s..." % activity, "Cancel", 0,
                                      n_pages, parent)
                dlg.setWindowTitle(title)
                dlg.setAutoClose(False)
                dlg.setAutoReset(False)
                dlg.setMinimumDuration(0)
                if parent is not None:
                    dlg.setWindowModality(Qt.WindowModal)

                def progress(done, total):
                    if total > 0 and dlg.maximum() != total:
                        dlg.setMaximum(total)
                    dlg.setLabelText(
                        "%s -- building page %d of %d"
                        % (activity, min(done + 1, total), total))
                    dlg.setValue(done)
                    return not dlg.wasCanceled()

                dlg.setValue(0)
                dlg.show()
                try:
                    source = self._build_tex_source(progress_cb=progress)
                finally:
                    dlg.close()
        except Exception as exc:
            traceback.print_exc()
            record_exception("export_pdf", "compose_source", exc)
            on_done(None, exc)
            return
        on_done(source, None)

    def _tex_build_step(self, budget):
        """One slice of the build under way (the slice job's step): run in
        the build's own context (see _TexBuild.context)."""
        build = self._tex_build
        if build is None or build.steps is None:
            return STEP_DONE
        return build.context.run(self._advance_tex_build, build, budget)

    def _advance_tex_build(self, build, budget):
        """Advance ``build`` until ``budget`` is spent, it yields END_SLICE,
        it parks for the pagination its numbering asked for (PARK: woken by
        ``build.wake``), or it ends.  A build whose composition began under
        a flow stamp the document has since left (PageView.
        document_flow_stamp: an edit, a page the paginator cut, a zoom, a
        LaTeX block measured) starts again from the beginning -- its partial
        source is never finished from a changed document."""
        pv = getattr(self._x, "page_view", None)
        if (build.stamp is not None and pv is not None
                and pv.document_flow_stamp() != build.stamp):
            build.steps.close()
            build.steps = build.factory(build.wake)
            build.stamp = None
            build.revision = None
            build.page = None
            build.restarts += 1
            _lt.TELEMETRY.count("tex_build.restarts")
        steps = build.steps
        try:
            while True:
                item = next(steps)
                if item is PARK:
                    self._show_tex_build(build)
                    return STEP_PARKED
                if item is TEX_COMPOSING:
                    if pv is not None:
                        build.stamp = pv.document_flow_stamp()
                    build.revision = self._x.document.revision
                elif type(item) is TexBuildPage:
                    build.page = item
                if item is END_SLICE or budget.spent():
                    self._show_tex_build(build)
                    return STEP_MORE
        except StopIteration as stop:
            build.source = stop.value
            return STEP_DONE

    def _show_tex_build(self, build):
        """Say on ``build``'s dialog what it is doing: settling the layout of
        the document's revision, or building one of its pages -- the
        operation and the revision named (the latency sheet's 11.3)."""
        dialog = build.dialog
        if dialog is None:
            return
        page = build.page
        if build.checking and build.revision is not None:
            dialog.set_progress(
                "%s -- checking revision %d"
                % (build.activity, build.revision), 0, 0)
            return
        if build.revision is None or page is None:
            dialog.set_progress(
                "%s -- laying out revision %d"
                % (build.activity, self._x.document.revision), 0, 0)
            return
        dialog.set_progress(
            "%s -- revision %d -- building page %d of %d"
            % (build.activity, build.revision,
               min(page.index + 1, page.total), page.total),
            page.index, page.total)

    def _reveal_tex_build_dialog(self, seq):
        """Show a still-running build's dialog after its minimum duration.

        The timer names only the build sequence, never the dialog itself.  If a
        fast preflight has already ended, ``_tex_build`` is gone and this is a
        no-op; no stale widget is retained or briefly mapped.  A long-running
        check is refreshed immediately before it becomes visible so its first
        painted frame already reports current progress.
        """
        build = self._tex_build
        if build is None or build.seq != seq or build.dialog is None:
            return
        self._show_tex_build(build)
        if not build.dialog.isVisible():
            build.dialog.show()

    def _wake_tex_build(self, seq):
        """The pagination the build numbered ``seq`` parked for has settled:
        its job may go on (nothing, once that build has ended)."""
        build = self._tex_build
        if build is None or build.seq != seq or build.job is None:
            return
        pump = getattr(self._x, "bulk_pump", None)
        if pump is not None:
            pump.wake_slice_job(build.job)

    def _cancel_tex_build(self, seq):
        """The user cancelled the build numbered ``seq`` (its dialog): end
        its job; the job's end (_tex_build_ended) closes everything it
        holds."""
        build = self._tex_build
        if build is None or build.seq != seq or build.job is None:
            return
        pump = getattr(self._x, "bulk_pump", None)
        if pump is not None:
            pump.cancel_slice_job(build.job)

    def _tex_build_ended(self, job, cause, error):
        """The build's job ended -- finished (``cause`` None), cancelled,
        superseded with the document, or raised (REJECT_FAILED, ``error``):
        its generator closed in its own context, its edit barrier released,
        and then, each as an event of its own after this slice, its dialog
        closed (closing a window-modal dialog unblocks every widget of the
        window, a few milliseconds no slice should carry) and ``on_done``
        called with the source, or None and the error, or None and None."""
        build = self._tex_build
        if build is None or build.job is not job:
            return
        self._tex_build = None
        steps, build.steps = build.steps, None
        if steps is not None:
            build.context.run(steps.close)
        if build.barrier is not None:
            build.barrier.release()
            build.barrier = None
        dialog, build.dialog = build.dialog, None
        if dialog is not None:
            QTimer.singleShot(0, dialog, dialog.finish)
        source = build.source if cause is None else None
        failure = error if cause == REJECT_FAILED else None
        if failure is not None:
            record_exception("export_pdf", "compose_source", failure)
        QTimer.singleShot(
            0, self._x.page_view,
            functools.partial(
                self._tex_build_done, build.title, build.on_done, source,
                failure))

    @staticmethod
    def _tex_build_done(title, on_done, source, failure):
        """Hand a build's outcome to its ``on_done``, as an event of its own
        (_tex_build_ended), timed as a ``tex_build_done`` scope."""
        with _lt.TELEMETRY.scope("tex_build_done", operation_title=title):
            on_done(source, failure)

    def _build_tex_source(self, progress_cb=None):
        """The export's LaTeX source, built at once: _build_tex_source_steps
        run to its end.  ``progress_cb`` (optional) is called as
        ``progress_cb(page_idx, page_count)`` before every
        ``PROGRESS_STRIDE``-th page, so a caller can drive a progress dialog;
        if it returns ``False`` the build is abandoned there and None is
        returned (cooperative cancel).  With no callback the assembled
        source is always returned."""
        return _drive_tex_steps(self._build_tex_source_steps(), progress_cb,
                                self.PROGRESS_STRIDE)

    def _build_tex_source_steps(self, wake=None):
        """The export's LaTeX source (:meth:`_compose_tex_pieces_steps`, its
        pieces joined: THE SOURCE'S ASSEMBLY) as a step generator
        (monolith_core.resumable) whose value is the source, built with a
        script setter installed (``script_fonts.ScriptSetter``
        over the canvas's own metrics resolution) so every character
        pdflatex cannot set -- in body text, tables, text boxes and every
        other text the shared encoder writes -- is set as the canvas draws
        it; the fonts it used are then declared on the preamble's reserved
        line.

        Every page's displayed numbers (its references' and footnotes'),
        which the canvas resolves page by page as it shows them, are brought
        up to date first (PageView.settle_numbering): the build flows and
        emits every page.  With ``wake`` -- a build run a slice at a time
        (_begin_tex_build) -- the numbering is settled a pause at a time too
        (PageView.settle_numbering_steps: it yields resumable.PARK while the
        pagination it asks for is the pump's, and ``wake`` is called once
        that has settled); without, at once.  TEX_COMPOSING is yielded once
        it is settled, before anything is composed."""
        from monolith_qt.qt_metrics import MetricsRouter
        pv = getattr(self._x, "page_view", None)
        if pv is not None:
            if wake is None:
                pv.settle_numbering()
            else:
                yield from pv.settle_numbering_steps(wake)
        yield TEX_COMPOSING
        self._scripts = ScriptSetter(MetricsRouter())
        doc = self._x.document
        engine = getattr(self, "_export_engine", "pdflatex")
        text_commands = (engine == "xelatex"
                         and not (yield from
                                  self._font_block_is_fontspec_steps(
                                      doc, engine)))
        try:
            with encoding_scripts(self._scripts.encode,
                                  text_commands=text_commands):
                pieces = yield from self._compose_tex_pieces_steps()
            if self._EXPORT_DEBUG:
                # The composed source, before its fonts are declared -- what
                # _compose_tex_source_steps gives -- joined from a copy of
                # the pieces (_join_pieces_steps consumes its list).
                self._write_export_debug_source(
                    (yield from _join_pieces_steps(list(pieces))))
            # The fonts used declared on FONT_LINE (ScriptSetter.declare),
            # in the pieces (THE SOURCE'S ASSEMBLY).
            yield from _replace_first_steps(pieces, FONT_LINE,
                                            self._scripts.declaration())
            if self._export_active:
                # Capture the block source while the same build still owns
                # the document. Edits during compilation cannot change it.
                scan = self._export_scan
                try:
                    self._bundle_blocks = (
                        scan.blocks if scan is not None and scan.revision == doc.revision
                        else (yield from self._doc_latex_blocks_steps(doc)))
                except Exception as exc:
                    self._bundle_blocks = exc
        finally:
            self._scripts = None
        return (yield from _join_pieces_steps(pieces))

    def _compose_tex_source(self, progress_cb=None):
        """The LaTeX source composed at once: _compose_tex_source_steps run
        to its end, ``progress_cb`` (optional) called as
        ``progress_cb(page_idx, page_count)`` before every
        ``PROGRESS_STRIDE``-th page -- a False answer abandons the build
        there and returns None (cooperative cancel).  With no callback the
        assembled string is always returned."""
        return _drive_tex_steps(self._compose_tex_source_steps(), progress_cb,
                                self.PROGRESS_STRIDE)

    def _compose_tex_source_steps(self):
        """The LaTeX source (:meth:`_compose_tex_pieces_steps`), as a step
        generator (monolith_core.resumable) whose value is the source: its
        pieces joined a run at a time (_join_pieces_steps, THE SOURCE'S
        ASSEMBLY)."""
        pieces = yield from self._compose_tex_pieces_steps()
        source = yield from _join_pieces_steps(pieces)
        if self._EXPORT_DEBUG:
            self._write_export_debug_source(source)
        return source

    def _write_export_debug_source(self, source):
        """Export-debug artifact (opt-in via MONOLITH_EXPORT_DEBUG -- see
        _EXPORT_DEBUG above): the exact LaTeX the build composed, whichever
        entry point made it (export, Check Document, the fidelity harness),
        written to the same sanctioned per-user location every other
        export-debug artifact uses -- never the process's working directory,
        and never unconditionally.  Fully guarded: a dump failure must never
        affect the export itself."""
        try:
            with open(self._export_debug_path("last_export.tex"),
                      "w", encoding="utf-8") as _f:
                _f.write(source)
        except Exception:
            pass

    def _compose_tex_pieces_steps(self):
        """Build the LaTeX source from the document's glyph stream, as a step
        generator (monolith_core.resumable) whose value is the source's
        pieces, in order (joined, they are the source).  Each
        line's visible appearance is reproduced as raw LaTeX (\\fontsize,
        \\bfseries, \\centering) wrapped in a paragraph-scoped group.  Page
        breaks emit \\clearpage; math atoms emit their own to_latex() in
        $...$.

        It pauses before every page, yielding the TexBuildPage it is about to
        emit (a driver reports progress there, and one that cancels closes
        the generator there), inside the page's flows (FlowEngine.flow_steps,
        on the page view's export engine), every ITEM_STRIDE glyphs of the
        page's line split, and before every line it emits -- so a slice of
        the build is a fraction of a page.  A pause changes nothing it
        builds: run at once (_compose_tex_source) or a slice at a time, the
        source is the same, byte for byte.
        """
        try:
            doc = self._x.document
        except Exception as exc:
            raise RuntimeError(
                "export document could not be read") from exc
        if doc is None:
            raise RuntimeError("export document is unavailable")
        # Fix 1 (vertical float anchoring): set True iff at least one float is
        # emitted anchored to a body \tikzmark, which the submit path reads to
        # force the two-pass compile that settles those marks.  Default False so
        # a float-free (or anchor-less) export keeps the single-pass path.
        self._export_used_anchors = False
        # eso-pic + tikz gate: set True below the instant ANY page emits the
        # foreground overlay -- a float overlay OR the absolute body-node overlay
        # (_page_body_nodes), which is the default emission for every normal
        # geometry-having page.  The preamble is built AFTER the body loop (see
        # the pieces[1] slot below) so it can read this and load eso-pic + tikz
        # exactly when the body actually emitted their macros; without it a plain
        # document that takes the absolute-body path emits \AddToShipoutPictureFG
        # and \begin{tikzpicture} with neither package loaded and the compile dies
        # on the undefined control sequence.  Same body-informs-a-later-stage
        # precedent as _export_used_anchors above.
        self._export_overlay_used = False
        # Diagnostic instrumentation side-channel (in-canvas compiler
        # diagnostics): reset each build.  Populated ONLY when
        # `_diag_instrument` is set (build_diagnostic_tex_source), so the
        # ordinary export leaves it empty and emits no extra bytes -- this is a
        # bare list reset that never touches `pieces`.  Mirrors the
        # `_fid_instrument` side-channel precedent.
        self._diag_lines = []
        # The text runs' family switches follow the preamble's font block
        # (_build_font_lines_steps, the same predicate): the \newfontfamily
        # commands exist only in the fontspec block; every other block --
        # pdflatex, and xelatex for scripts only, which keeps pdflatex's own
        # fonts -- selects a family by its NFSS code.
        engine = getattr(self, "_export_engine", "pdflatex")
        self._fontspec_runs = (doc is not None and (
            yield from self._font_block_is_fontspec_steps(doc, engine)))
        # pieces[0] is the historic empty leading slot; pieces[1] is RESERVED for
        # the preamble and filled after the body loop (once _export_overlay_used
        # is known), not here.  Keeping it as a real slot -- rather than
        # prepending the preamble to the joined string -- preserves every body
        # piece's index, on which the diagnostic line map (self._diag_lines) and
        # the newline-count pass at the end of this method both depend.
        pieces = ["", ""]

        try:
            pages = doc.pages
        except Exception as exc:
            raise RuntimeError(
                "export document pages could not be read") from exc

        # Page height (pt) for the float overlay's y-flip (canvas measures y
        # downward from the top; the overlay measures it upward from the
        # bottom).  This is required document geometry: silently disabling the
        # overlay would remove every float and source-page underlay.
        try:
            _pw_pt, page_h_pt = doc.page_size_pt()
        except Exception as exc:
            raise RuntimeError(
                "export page geometry could not be read") from exc

        # Fidelity instrumentation (opt-in): map each word-start glyph's
        # identity to its document-global word index, so _fid_mark places
        # a zref marker at exactly the words the canvas capture anchors.
        # The normal export builds no such map and is unaffected.
        if getattr(self, "_fid_instrument", False):
            from monolith_core.fidelity_canvas import (
                word_spans as _fid_word_spans)
            self._fid_wordstart_ids = {}
            _wbase = 0
            for _pg in pages:
                yield
                _spans = _fid_word_spans(_pg.glyphs)
                for _widx, _start_i in _spans:
                    self._fid_wordstart_ids[id(_pg.glyphs[_start_i])] = (
                        _wbase + _widx)
                _wbase += len(_spans)
            self._fid_word_count = _wbase

        for page_idx, page in enumerate(pages):
            # The pause before every page, naming it: a driver reports its
            # progress here, and a driver that cancels (the user pressed
            # Cancel in the export's progress dialog) closes the build here,
            # before anything of the page is built.
            yield TexBuildPage(page_idx, len(pages))
            glyphs = page.glyphs
            # The page's glyphs after which the canvas set an italic
            # correction: _emit_line_content emits \/ after each.
            self._line_italic_ids = self._italic_corrected_ids(glyphs)
            # Its URL characters, as the canvas set them -- the paragraphs
            # its formulas run on into its carry's (_emit_line_content).
            self._url_marks = self._url_marks_of(
                glyphs, self._page_paragraph_carry(
                    getattr(self._x, "page_view", None), page))
            # Its glyphs ending a run of prose script: \scriptspace after
            # each (_emit_line_content).
            self._script_ends = self._script_ends_of(glyphs)
            # Its formulas' script glyphs, each at the height the canvas
            # sets it (_script_metrics).
            self._script_lifts = self._script_lifts_of(glyphs)
            # F9 (Principle I -- canvas line breaks are honored, never
            # re-decided): the canvas FlowEngine wraps each visual line at the
            # column boundary (word-aware, with a giant-word mid-character
            # fallback).  Those soft-wrap break points are NOT '\n' glyphs in
            # the stream, so emitting a hard-newline-delimited paragraph as a
            # single \par lets TeX re-line-break it -- and an unbreakable run (a
            # long word with no spaces) then overflows the column instead of
            # wrapping.  Ask the canvas where it broke each visual line and
            # split the emitted lines at exactly those points so TeX reproduces
            # the canvas wrapping.  An empty set (no page view / metrics, or a
            # page that does not wrap) leaves the split on hard breaks only --
            # byte-identical to before.
            soft_starts = yield from self._page_soft_wrap_starts_steps(
                page, doc)
            # Canvas placed geometry for HONORING centred/right alignment: the
            # placed-glyph list (post alignment shift) and the printable column
            # width.  (None, None) when unavailable -> the historic
            # \centering/\raggedleft path is kept (see the emit loop below).
            placed, col_w, caret_positions = (
                yield from self._page_align_geometry_steps(page, doc))
            # Page-relative column ORIGIN (the left margin, PS pt) the placed
            # glyphs are measured from -- the FlowEngine starts each line's
            # cursor at col_x = doc.margins_pt()[0] (layout._line_layout,
            # margin mode), so a placed glyph's x_pt is page-relative.  The
            # per-line \hspace* the emitter writes is COLUMN-relative (it sits
            # under \noindent at the left margin), so a float-affected line's
            # placed x must have this origin subtracted before it is used as a
            # shift.  Read identically to the flow so the frames match exactly;
            # None (no doc / no margins) disables the float-aware honor below,
            # leaving the historic centred/right offset untouched.
            _col_x_pt = float(doc.margins_pt()[0])
            # The text block's top, as the flow reads it (its column top:
            # the document's top margin): what a page's first line is
            # pinned below (_page_top_latex).
            _page_top_pt = float(doc.margins_pt()[2])
            # Whether the page has set nothing yet: its first line is set at
            # its canvas baseline below the text block's top.
            page_top_pending = True
            # Tracks whether this page put any material on the main vertical
            # list (flowed text or a strut line).  A page that contributes
            # only a float overlay never triggers a shipout on its own, so
            # this flag drives the fail-safe \null emitted with the overlay.
            page_has_flow = False
            if page_idx > 0:
                pieces.append("\n\\clearpage\n")
                if getattr(self, "_diag_instrument", False):
                    # Barrier: the clearpage owns no source glyphs, so a
                    # diagnostic on it is not mis-attributed to the previous
                    # page's last line.
                    self._diag_lines.append((len(pieces), page_idx, None))
            # Split into VISUAL lines: each line is a list of glyphs with no
            # '\n'.  A line ends at a hard newline, a page break, OR a canvas
            # soft-wrap start (so a paragraph that wraps on the canvas emits one
            # \par per visual line instead of one re-flowable \par).  Each real
            # line is stored as (glyphs, idxs) where idxs are the glyphs' global
            # indices into `glyphs` -- the key into `placed` for the alignment
            # offset.  Page breaks stay the bare "__CLEARPAGE__" marker.
            lines = []
            cur = []
            cur_idxs = []
            # Set after a numbered equation is isolated onto its own line, so a
            # single newline immediately following it (e.g. one baked into a
            # previously-numbered document) is absorbed instead of emitting a
            # spurious blank line -- the equation's own paragraph break already
            # separates it, mirroring the canvas flow's own-line rule (a numbered
            # equation followed by text is one break, not a break plus a blank).
            absorb_one_newline = False
            for i, g in enumerate(glyphs):
                if i and not i % ITEM_STRIDE:
                    yield
                if absorb_one_newline and g.char == "\n":
                    absorb_one_newline = False
                    continue
                absorb_one_newline = False
                if g.char == "\n":
                    lines.append((cur, cur_idxs))
                    cur = []
                    cur_idxs = []
                elif g.char == "\f":
                    # Page-break form-feed -- close line, emit clearpage.
                    if cur:
                        lines.append((cur, cur_idxs))
                        cur = []
                        cur_idxs = []
                    lines.append("__CLEARPAGE__")
                elif self._is_numbered_display_eq(g):
                    # A numbered display equation OWNS its own export line -- it
                    # becomes a standalone `equation` environment (emitted below),
                    # the export twin of the canvas flow forcing the atom onto its
                    # own line.  Close any in-progress line first, drop the atom on
                    # its own line, and absorb one immediately-following newline so
                    # a legacy baked-in newline does not add a blank line after it.
                    if cur:
                        lines.append((cur, cur_idxs))
                        cur = []
                        cur_idxs = []
                    lines.append(([g], [i]))
                    absorb_one_newline = True
                else:
                    # Canvas soft-wrap: close the current visual line and open a
                    # new one here.  Guarded by `cur` being non-empty so a soft
                    # start never emits a stray blank line; index 0 is excluded
                    # by soft_wrap_start_indices, and a soft start never lands
                    # on an empty line, so the blank-line branch below is
                    # reached on exactly the same (hard-newline) cases as before.
                    if cur and i in soft_starts:
                        lines.append((cur, cur_idxs))
                        cur = []
                        cur_idxs = []
                    cur.append(g)
                    cur_idxs.append(i)
            if cur:
                lines.append((cur, cur_idxs))

            # Blank-page fix: drop blank lines that TRAIL the page's last real
            # content.  Each empty line emits a strut plus the paragraph-gap
            # \vspace* -- real vertical material -- so a run of them at the foot
            # of a page (the few newlines a user leaves after the last
            # paragraph) can push the page past its height and spill an
            # otherwise-empty page into the PDF: the spurious blank page.  On the
            # canvas those lines are merely unused space at the page foot, and
            # the page is closed by \clearpage either way, so a TRAILING blank
            # contributes nothing visible and only risks that overflow.  Trim
            # them only when the page carries at least one real (non-empty,
            # non-break) line -- a deliberately blank page still ships -- and
            # only from the END, so interior blank lines (paragraph spacing
            # between content) are untouched and a page with trailing content is
            # byte-for-byte unchanged.
            _has_real_line = any(
                ln != "__CLEARPAGE__" and ln[0] for ln in lines)
            if _has_real_line:
                while lines:
                    _last = lines[-1]
                    if _last == "__CLEARPAGE__" or _last[0]:
                        break
                    lines.pop()

            # Fix 1 (float-tracks-body-line anchoring) is DISABLED.  A
            # FloatingObject is positioned by absolute, page-relative
            # coordinates the FlowEngine never sees, so it belongs to no text
            # line.  Anchoring its vertical position to the nearest body line
            # (via _plan_float_anchors) is faithful only when the exported line
            # lands at its canvas baseline; on a float-dense page the exported
            # body text does not (measured on a real document: first line at
            # export y=49 vs canvas y=134), so every anchored float inherits
            # that error and the page piles up.  Free floats therefore export at
            # their absolute canvas position through the overlay's original
            # float_export_node path (cy = page_h - (y + h/2)), independent of
            # body-text layout -- the canvas's own float model.  Empty
            # marks/anchors keep a float-free page and the overlay's absolute
            # path byte-for-byte identical and hold the single-pass export
            # (there is no pic cs: coordinate to resolve).  _plan_float_anchors
            # and float_export_node_anchored are now unreferenced; their removal
            # is deferred to the end-of-project Codex audit per build-sheet 6.
            line_marks, float_anchors = {}, {}

            # BEFORE the page's flowed text, register its free-placed floats as
            # a single foreground overlay drawn ON TOP of that text (no-op when
            # the page has none, or when the page height is unavailable).  The
            # starred \AddToShipoutPictureFG* is a one-shot bound to the page
            # under construction AT REGISTRATION TIME, so it is registered here
            # -- before any body line is emitted -- to bind it to this canvas
            # page's FIRST physical page.  Emitted AFTER the body instead, it
            # bound to whatever page was current once the body had been set: a
            # body whose vertical extent exceeds one physical page ships that
            # first page before the overlay is reached, so the one-shot then
            # painted onto the NEXT physical page and every float landed one
            # page below the text it was laid out beside.  Registering before
            # the body removes that dependence on body height entirely; a page
            # whose body does not overflow ships at the same \clearpage either
            # way, so its PDF is byte-for-byte unchanged.
            # Absolute body placement: build a node per body line at its exact
            # canvas baseline (the vertical counterpart of the float overlay).
            # None -> this page cannot be placed absolutely (no geometry, a
            # numbered equation, an inline block atom, a missing baseline, or
            # diagnostic instrumentation), so the historic flowed
            # loop below runs unchanged.  When non-None the flowed loop is
            # skipped and these nodes ride the same overlay as the floats, so
            # text and floats share one coordinate frame and cannot drift apart.
            body_nodes = yield from self._page_body_nodes_steps(
                page, doc, lines, placed, col_w, page_h_pt,
                caret_positions, soft_starts)
            # Whether the flowed emission places the page's notes as the
            # placed one does (_page_notes_placed), its lines setting their
            # marks alone; else LaTeX sets them (\\footnote, \\marginpar).
            notes_as_nodes = (body_nodes is None and page_h_pt is not None
                              and self._page_notes_placed(page))
            if page_h_pt is not None:
                # The page's source page, printed beneath everything on it:
                # registered, like the foreground overlay below, before any of
                # the page's body, so it binds to this page's first physical
                # page. A fixed page has no body, so the \null flow-guard
                # below is what ships it.
                underlay = self._page_source_overlay_latex(
                    page, float(doc.page_size_pt()[0]), page_h_pt)
                if underlay:
                    self._export_overlay_used = True
                    pieces.append(underlay)
                # A page the flowed loop below sets, whose notes the page
                # view's own flow set (_page_align_geometry): its footnotes
                # and margin notes are placed where the canvas set them, on
                # the overlay, as the placed emission places them -- its
                # lines then carry their marks alone.
                overlay_nodes = body_nodes
                if notes_as_nodes:
                    overlay_nodes = (
                        self._page_footnote_nodes(
                            page, page_h_pt, self._PS_PT_TO_TEX_PT)
                        + self._page_margin_note_nodes(
                            page, page_h_pt, self._PS_PT_TO_TEX_PT))
                overlay = self._page_floats_overlay_latex(
                    page, page_h_pt, float_anchors,
                    body_nodes=overlay_nodes)
                if overlay:
                    # This page emitted the eso-pic + tikz foreground overlay
                    # (absolute body nodes and/or floats), so the preamble MUST
                    # load both packages.  Record it at the one site the overlay
                    # is added; the preamble, built after this loop, reads it.
                    self._export_overlay_used = True
                    # A page whose body is placed as overlay nodes (or a
                    # float-only page) puts nothing on the main vertical list, so
                    # the \null the flow-guard emits below is what makes it ship;
                    # this starred foreground overlay -- registered here, before
                    # that \null -- then paints onto it.  The one-shot fires on
                    # that page's shipout whether the \null precedes or follows.
                    pieces.append(overlay)
            # Intra-line float wrapping: the CLAMPED float boxes the flow used
            # (same source as _page_align_geometry), so a line that wraps around
            # a float can be split into its on-canvas runs (see
            # _line_float_segments below).  None for a float-free page.
            page_float_boxes = self._page_float_boxes(page, doc)

            # Vertical float-drop reference: the SAME flow re-run with no float
            # boxes, giving each glyph the baseline the body text would take
            # absent every float.  A full-width float drops the line below it on
            # the canvas (layout._line_band_segments); the per-line baselineskip
            # below reproduces that drop between CONSECUTIVE real lines, but at a
            # reset boundary (a page's first line, or the line after a blank /
            # numbered-equation line) it falls back to line_advance_pt and loses
            # the ABSOLUTE offset -- so the run, and every float anchored to it,
            # shifts up on export.  The drop of a line is its float-aware
            # baseline minus this float-free one; the correction in the emit loop
            # reserves exactly that.  Computed only when the page carries floats,
            # so a float-free page never runs the extra flow and stays byte
            # identical.
            natural_placed = None
            if page_float_boxes:
                natural_placed = (
                    yield from self._page_align_geometry_steps(
                        page, doc, float_free=True))[0]

            # Honor the canvas's EXACT vertical layout: the per-line baselineskip
            # emitted below is the real canvas baseline-to-baseline advance
            # (this line's canvas baseline minus the previous emitted line's),
            # read from the placed glyphs -- the vertical counterpart of the
            # horizontal honor_offset.  This reproduces the FlowEngine's own
            # lineskip clearance for tall math instead of letting TeX re-resolve
            # the spacing from \baselineskip / \lineskip (which diverges).  Reset
            # per page; reset to None across a page break, a numbered-equation
            # line, or a blank line so the next line falls back to
            # line_advance_pt rather than absorbing a page/paragraph gap.
            prev_baseline_pt = None
            # Cumulative float drop already reserved for the previous real line.
            # Persists across blank / numbered-equation resets (the drop is
            # cumulative down the page) and resets to 0 only at a page boundary,
            # where the next page's floats start afresh.
            prev_real_drop_pt = 0.0

            # When the body was placed absolutely as overlay nodes above, its
            # flowed emission is skipped entirely (iterate nothing); the page
            # then carries no main-list material and ships via the \null guard
            # below.  Otherwise the historic flowed loop runs byte-for-byte.
            # The characters of citations broken across lines the flowed
            # emission sets on their lines (_citation_lines): a line opening
            # with a citation's continuation takes them before its text, a
            # line they stand on alone is a line of its own.
            if body_nodes is not None:
                _flow_lines, cite_prefixes = [], {}
            else:
                _flow_lines, cite_prefixes = self._citation_lines(page, lines)
            for line_pos, line in enumerate(_flow_lines):
                yield
                if getattr(self, "_diag_instrument", False):
                    # Record where THIS line's emitted pieces begin and which
                    # source glyphs produced it.  A clearpage marker, a blank
                    # line and a citation's line own no glyphs (None); a real
                    # line carries its global glyph indices.  Appended before
                    # any of the line's pieces, so len(pieces) is the index of
                    # its first piece.
                    _diag_idxs = (None if isinstance(line, _CitationLine)
                                  or line == "__CLEARPAGE__"
                                  or not line[0] else line[1])
                    self._diag_lines.append(
                        (len(pieces), page_idx, _diag_idxs))
                if isinstance(line, _CitationLine):
                    # A line a citation's characters stand on alone: on its
                    # canvas baseline (the advance from the line before, as
                    # a real line's), each character at its canvas x.
                    _cmarks = line.marks
                    _csize = _cmarks[0].size_pt
                    _cbase = _cmarks[0].baseline_pt
                    _clhf = float(
                        getattr(doc, "line_height_factor", LINE_HEIGHT_FACTOR)
                        if doc is not None else LINE_HEIGHT_FACTOR)
                    _cexact = ""
                    if page_top_pending and _page_top_pt is not None:
                        # The page's first line, at its canvas baseline.
                        pieces.append(self._page_top_latex(
                            _cbase - _page_top_pt))
                        _clead = 0.0
                        _cexact = self._CANVAS_ADVANCE_LATEX
                    elif (prev_baseline_pt is not None
                            and _cbase - prev_baseline_pt > 0.0):
                        _clead = self._texpt(_cbase - prev_baseline_pt)
                        _cexact = self._CANVAS_ADVANCE_LATEX
                    else:
                        _clead = self._texpt(line_advance_pt(_csize, _clhf))
                    page_top_pending = False
                    prev_baseline_pt = _cbase
                    _cshift = ""
                    if _col_x_pt is not None:
                        _coff = _cmarks[0].x_pt - _col_x_pt
                        if abs(_coff) > 1e-4:
                            _cshift = "\\hspace*{%.6fpt}" % self._texpt(_coff)
                    pieces.append(
                        "\n{\\fontsize{%.6f}{%.6f}\\selectfont"
                        "\\noindent %s%s%s\\par}\n"
                        % (self._texpt(_csize), _clead, _cshift,
                           self._citation_marks_latex(_cmarks,
                                                      _cmarks[0].x_pt),
                           _cexact))
                    page_has_flow = True
                    continue
                if line == "__CLEARPAGE__":
                    pieces.append("\n\\clearpage\n")
                    prev_baseline_pt = None
                    prev_real_drop_pt = 0.0
                    page_top_pending = True
                    continue
                line_glyphs, line_idxs = line
                # A numbered display equation owns its own line (isolated at the
                # split stage above): emit LaTeX's native numbered `equation`
                # environment so the PDF carries the same auto-number and a
                # \label the canvas shows, bypassing the inline-math / centring /
                # strut path a text line uses (the environment centres and
                # numbers itself).
                if (len(line_glyphs) == 1
                        and self._is_numbered_display_eq(line_glyphs[0])):
                    pieces.append(self._emit_numbered_equation(line_glyphs[0]))
                    page_has_flow = True
                    prev_baseline_pt = None
                    page_top_pending = False
                    continue
                if not line_glyphs:
                    if page_top_pending and _page_top_pt is not None:
                        # A blank line opening the page: its space is in the
                        # canvas baseline the page's first line is pinned
                        # at.
                        continue
                    # Empty line -> one blank line of vertical space.  The canvas
                    # advances a blank line by line_height + paragraph_gap, so the
                    # strut paragraph carries the body line height (a bare
                    # {\strut\par} would fall back to the document-class
                    # baselineskip instead) and the paragraph gap is added as
                    # explicit \vspace* after it.  The \fontsize gives the strut
                    # the body baselineskip; PS pt are converted to TeX pt.
                    _blank_lhf = float(
                        getattr(doc, "line_height_factor", LINE_HEIGHT_FACTOR)
                        if doc is not None else LINE_HEIGHT_FACTOR)
                    _blank_gap_pt = float(
                        getattr(doc, "paragraph_gap_pt", PARAGRAPH_GAP_PT)
                        if doc is not None else PARAGRAPH_GAP_PT)
                    blank_tex = (
                        "\n{\\fontsize{%.6f}{%.6f}\\selectfont\\strut\\par}"
                        % (self._texpt(BODY_SIZE_PT),
                           self._texpt(line_advance_pt(BODY_SIZE_PT, _blank_lhf))))
                    if _blank_gap_pt > 0.0:
                        blank_tex += ("\\vspace*{%.6fpt}"
                                      % self._texpt(_blank_gap_pt))
                    blank_tex += "\n"
                    pieces.append(blank_tex)
                    page_has_flow = True
                    prev_baseline_pt = None
                    continue
                # Alignment mirrors the FlowEngine's first-glyph rule: an
                # explicit override on the first glyph wins; else the
                # document-level default.
                align_override = getattr(line_glyphs[0], "align", None)
                if align_override in ("left", "center", "right", "justify"):
                    line_align = align_override
                else:
                    from monolith_core.models import DEFAULT_HORIZONTAL_ALIGN
                    line_align = DEFAULT_HORIZONTAL_ALIGN

                # Per-run content: each glyph emits its OWN size, weight,
                # family, colour and super/subscript so the PDF reproduces
                # the canvas exactly.
                # Atom emitters are the serialization boundary for user
                # content.  Their failure must propagate to the source-build
                # owner, which reports a failed export; a plain-text retry can
                # silently erase math, figures, media, and references.
                line_text, line_base_pt = self._emit_line_content(
                    line_glyphs, footnote_marks=notes_as_nodes)

                # Issue B: when this line carries a display math atom, reserve
                # its CANVAS-measured band height so the now-display-size
                # fraction/radical cannot overprint the line above.  "" for
                # every non-math line, so those emit unchanged.
                math_strut = self._display_math_strut(
                    line_glyphs, line_idxs, placed)

                # F8 / vertical-honor: emit the per-line baselineskip so the
                # PDF's inter-line advance equals the canvas's.  When the canvas
                # geometry is available, use the EXACT canvas baseline-to-baseline
                # advance -- this line's canvas baseline minus the previous
                # emitted line's -- read from the placed glyphs.  For an ordinary
                # run of text lines this advance equals line_advance_pt(size,
                # factor), so the emitted value is unchanged; for a line carrying
                # a tall math atom it is the FlowEngine's real (lineskip-cleared)
                # advance, which line_advance_pt(size) alone cannot express (it
                # keys on the text size, not the atom box), so the PDF reproduces
                # the canvas spacing instead of letting TeX re-resolve it via
                # \baselineskip / \lineskip.  Because the emitted advance always
                # exceeds this line's box (the FlowEngine floors it to the box
                # plus a positive clearance) TeX's own \lineskip never fires, so
                # the baselineskip is honored exactly with no \lineskiplimit
                # change.  The FALLBACK -- first line of a page, a line whose
                # placed baseline is unavailable (headless / page-view-less
                # export), or any non-positive advance -- keeps the historic
                # line_advance_pt emission byte-for-byte.
                _line_height_factor = float(
                    getattr(doc, "line_height_factor", LINE_HEIGHT_FACTOR)
                    if doc is not None else LINE_HEIGHT_FACTOR)
                this_baseline_pt = None
                if placed is not None and line_idxs:
                    _fi = line_idxs[0]
                    if 0 <= _fi < len(placed) and placed[_fi] is not None:
                        _by = getattr(placed[_fi], "y_baseline_pt", None)
                        if _by is not None:
                            try:
                                this_baseline_pt = float(_by)
                            except (TypeError, ValueError):
                                this_baseline_pt = None
                _leading_was_absolute = (
                    prev_baseline_pt is not None
                    and this_baseline_pt is not None
                    and this_baseline_pt - prev_baseline_pt > 0.0)
                if _leading_was_absolute:
                    leading_pt = self._texpt(this_baseline_pt - prev_baseline_pt)
                else:
                    leading_pt = self._texpt(
                        line_advance_pt(line_base_pt, _line_height_factor))
                if (page_top_pending and _page_top_pt is not None
                        and this_baseline_pt is not None):
                    # The page's first line, at its canvas baseline below
                    # the text block's top -- whatever opens the page
                    # (a heading's space, a float's drop) is in it.
                    pieces.append(self._page_top_latex(
                        this_baseline_pt - _page_top_pt))
                    leading_pt = 0.0
                    _leading_was_absolute = True
                page_top_pending = False
                prev_baseline_pt = this_baseline_pt

                # Vertical float-drop correction.  When the leading above came
                # from the ABSOLUTE inter-line advance (this baseline minus the
                # previous real line's), any drop a float imposed between the two
                # is already in it -- nothing to add.  But when it fell back to
                # line_advance_pt (a reset boundary: this page's first line, or
                # the line after a blank / numbered-equation line), that advance
                # is the FLOAT-FREE spacing and the absolute drop the float
                # imposed on this line is lost, so the whole run -- and every
                # float \tikzmark-anchored to a body line -- shifts up.  Reserve
                # exactly the unaccounted drop here: this line's drop (its
                # float-aware baseline minus its float-free baseline) minus the
                # drop already reserved for the previous real line, emitted as a
                # \vspace* BEFORE the line's paragraph so it lands at its canvas
                # y.  The drop is cumulative down the page (prev_real_drop_pt
                # persists across blank/equation resets, zeroed only at a page
                # break), so the subtraction never double-counts.  natural_placed
                # is None on a float-free page, so this is a no-op there and the
                # export stays byte-for-byte identical; the correction is also a
                # no-op wherever a line's drop equals the previous line's (a run
                # sitting fully below the same float), emitting nothing.
                if (natural_placed is not None
                        and this_baseline_pt is not None
                        and line_idxs):
                    _nfi = line_idxs[0]
                    _nat_by = None
                    if (0 <= _nfi < len(natural_placed)
                            and natural_placed[_nfi] is not None):
                        _nat_by = getattr(
                            natural_placed[_nfi], "y_baseline_pt", None)
                    if _nat_by is not None:
                        try:
                            _drop_this_pt = this_baseline_pt - float(_nat_by)
                        except (TypeError, ValueError):
                            _drop_this_pt = prev_real_drop_pt
                        if _drop_this_pt < 0.0:
                            _drop_this_pt = 0.0
                        if not _leading_was_absolute:
                            _incr_pt = _drop_this_pt - prev_real_drop_pt
                            if _incr_pt > 1e-6:
                                pieces.append(
                                    "\\vspace*{%.6fpt}"
                                    % self._texpt(_incr_pt))
                        prev_real_drop_pt = _drop_this_pt

                # HONOR the canvas's horizontal placement for a centred or
                # right-aligned line: shift the line by the canvas's OWN offset
                # -- (col_w - line_w)/2 for center, (col_w - line_w) for right,
                # exactly the shift the FlowEngine applied (layout.py
                # _apply_line_shift, dx = (line_col_w - line_w)/2) -- instead of
                # emitting \centering/\raggedleft and letting TeX re-derive that
                # offset from its OWN (per-glyph-floor-different) line width,
                # which shifts the whole line by (pdf_line_w - canvas_line_w)/2.
                # line_w is read back from the canvas placed glyphs (x_pt +
                # width_pt of the last, minus x_pt of the first; invariant under
                # the shift), so the first word lands precisely where the canvas
                # put it and the line is set ragged-left so TeX never re-aligns.
                # honor_offset stays None -- keeping the historic align path
                # byte-for-byte -- for left lines, for any line lacking canvas
                # geometry (headless / page-view-less export), or if the placed
                # lookup is unusable.
                # Fix 1: if this line is the nearest anchor for one or more
                # floats, drop its \tikzmark at the very start of the line so the
                # overlay can pin those floats' vertical position to the line's
                # real typeset baseline.  \tikzmark is zero-width (it only
                # records a position), so it neither shifts the text nor
                # disturbs centring.  Empty for every line on a float-free page
                # (line_marks is {}), keeping those pages byte-for-byte unchanged.
                _mark = line_marks.get(line_pos)
                # Per-line bullet prefix: a real-width label box on the line
                # that owns the marker, a bare indent on a soft-wrapped
                # continuation.  The canvas's own soft-wrap set decides which
                # is which, so the PDF repeats the marker exactly where the
                # canvas draws it -- once per logical line, not once per
                # visual line -- and every continuation lands at the same
                # indent as the line it continues.  "" for an unbulleted line,
                # which keeps those lines byte-for-byte unchanged.
                # Intra-line float wrapping: if the canvas split this line into
                # runs on either side of a float, reproduce each run at its
                # on-canvas x with a zero-width left box, so the text no longer
                # prints through the float.  Fires ONLY for a genuinely wrapped
                # line (>= 2 segments); otherwise the existing single-run
                # emission below is used byte-for-byte.  Each segment is placed
                # by its first glyph's x relative to the line's first glyph (the
                # left margin under \noindent), independent of TeX's run widths,
                # so a segment never shifts under width differences.
                # The canvas's whole-line shift for a centred/right line (the
                # slack split), computed ONCE so BOTH the exact-x expression path
                # and the plain centred/right path below honor it.  None for a
                # left line, for missing canvas geometry, or an unusable placed
                # lookup -- keeping those byte-for-byte as before.
                honor_offset = None
                if (placed is not None and col_w is not None
                        and line_align in ("center", "right") and line_idxs):
                    fi, li = line_idxs[0], line_idxs[-1]
                    if 0 <= fi < len(placed) and 0 <= li < len(placed):
                        try:
                            pf, pl = placed[fi], placed[li]
                            line_w = ((float(pl.x_pt) + float(pl.width_pt))
                                      - float(pf.x_pt))
                            slack = float(col_w) - line_w
                            if slack <= 0.0:
                                honor_offset = 0.0
                            elif line_align == "center":
                                honor_offset = slack / 2.0
                            else:
                                honor_offset = slack
                            # Float-aware correction (the canvas is the layout
                            # authority): the FlowEngine LEFT-ALIGNS a line whose
                            # vertical band overlaps a free-placed float -- the
                            # line hugs the free segment beside the object instead
                            # of recentring over it (layout._line_band_segments'
                            # float_affected contract). The slack offset above
                            # assumes full-column centring, so on such a line it
                            # recentres the run on top of the float (the observed
                            # "text printed under the floating object"). The canvas
                            # already resolved the line's true first-glyph x, so
                            # honor THAT exact position. The placed x is PAGE-
                            # relative (origin at the column's left margin), while
                            # the emitted \hspace* is COLUMN-relative (under
                            # \noindent), so subtract the column origin first.
                            # For an ordinary centred / right line with no float in
                            # its band, placed_x - col_x EQUALS the slack offset,
                            # so this is a strict no-op there -- the emitted shift
                            # is byte-for-byte unchanged and only a genuinely
                            # float-affected line is moved.
                            if _col_x_pt is not None:
                                canvas_off = float(pf.x_pt) - _col_x_pt
                                if abs(canvas_off - honor_offset) > 1e-3:
                                    honor_offset = (canvas_off
                                                    if canvas_off > 0.0 else 0.0)
                        except Exception as exc:
                            raise RuntimeError(
                                "canvas line alignment could not be serialized"
                            ) from exc

                _is_continuation = bool(
                    line_idxs and line_idxs[0] in soft_starts)
                # A text line whose canvas geometry is at hand is pinned
                # where the canvas set it, as the placed emission sets it
                # (_page_body_nodes_steps): every run, word and formula
                # element at its canvas x (_line_node_segments: split at
                # its float carve and its plain spaces; the whole line one
                # run when it has neither), the run shifted to its first
                # glyph's x, and the hyphen ending it where the canvas set
                # it (_line_hyphen) -- so a justified line keeps the spacing
                # its glue was set to and its paragraph's indent, a ragged,
                # centred or right one its place.  A line holding a block
                # (_pinnable_line: a figure, a rule) and a line without
                # geometry take the flowed emission below.
                _pin_line = (_col_x_pt is not None and self._pinnable_line(
                    line_glyphs, line_idxs, placed))
                bullet_prefix = self._line_bullet_prefix(
                    line_glyphs, is_continuation=_is_continuation,
                    absolute_x=(_pin_line or honor_offset is not None))
                _expr_exact_x = False
                _align_exact_x = False
                _line_hyphen = None
                # A line opening with the continuation of a citation broken
                # across lines: its characters before the line's text, every
                # segment pinned at its canvas x and the run shifted to its
                # first glyph's (the characters are set from there).
                _cite_prefix = (cite_prefixes.get(line_idxs[0])
                                if line_idxs else None)
                if _pin_line:
                    _segs = (self._line_node_segments(
                        line_glyphs, line_idxs, placed, caret_positions,
                        page_float_boxes)
                             or [(list(line_glyphs), line_idxs[0])])
                    _align_exact_x = True
                    _line_hyphen = self._line_hyphen(page, placed, line_idxs)
                else:
                    _segs = self._line_float_segments(
                        line_glyphs, line_idxs, placed, caret_positions,
                        page_float_boxes)
                if _cite_prefix is not None:
                    if _segs is None:
                        _segs = (self._line_space_segments(
                            line_glyphs, line_idxs, placed)
                                 or [(list(line_glyphs), line_idxs[0])])
                    _align_exact_x = True
                if _segs is None:
                    # A line carrying more than one alignment pins each
                    # space-delimited segment at its exact canvas x, so
                    # per-segment alignment reproduces in the PDF.  Uniform
                    # lines return None here and fall through to the unchanged
                    # paths below.  Float-affected lines never reach this branch
                    # (_segs is already set by the float path), so mixed-on-float
                    # keeps the float geometry, exactly as the FlowEngine does.
                    _as = self._line_alignment_segments(
                        line_glyphs, line_idxs, placed)
                    if _as is not None:
                        _segs = _as
                        _align_exact_x = True
                if _segs is None and line_idxs and getattr(
                        line_glyphs[0], "list_depth", None) is not None:
                    # A LaTeX-set list's line stands in from the column by
                    # its depth, its label hanging before its text: every
                    # segment pinned at its canvas x, the run shifted to its
                    # first glyph's.
                    _segs = (self._line_space_segments(
                        line_glyphs, line_idxs, placed)
                             or [(list(line_glyphs), line_idxs[0])])
                    _align_exact_x = True
                if _segs is None:
                    # Issue A: a line carrying math atoms honors the canvas's
                    # exact x at every expression boundary through the SAME
                    # exact-x makebox path, so deliberate inter-expression
                    # spacing (e.g. two spacebars) is reproduced instead of
                    # collapsing to one interword glue when TeX re-flows the run.
                    # This fires for ANY alignment: the interior offsets are
                    # measured from the line's first glyph and the whole run is
                    # then shifted by the canvas's centre/right honor_offset
                    # below, so a centred or right line -- the document default
                    # is centre -- lands at its canvas position AND keeps its
                    # interior spacing.  The earlier left-only gate missed the
                    # default-centre case entirely, which is why centred math
                    # rows still collapsed.
                    _es = self._line_expression_segments(
                        line_glyphs, line_idxs, placed)
                    if _es is not None:
                        _segs = _es
                        _expr_exact_x = True
                # Exact-x emission is valid only with a complete placed-geometry
                # lookup.  Every segment planner is defensive, and this final
                # gate protects the documented headless fallback if a future
                # planner returns incomplete geometry.
                _exact_geometry_ok = (
                    _segs is not None and placed is not None and line_idxs
                    and 0 <= line_idxs[0] < len(placed)
                    and all(0 <= seg_first < len(placed)
                            for _seg_glyphs, seg_first in _segs))
                if _exact_geometry_ok:
                    base_x = float(placed[line_idxs[0]].x_pt)
                    seg_parts = []
                    if _cite_prefix is not None:
                        seg_parts.append(self._citation_marks_latex(
                            _cite_prefix, base_x))
                    for _si, (seg_glyphs, seg_first) in enumerate(_segs):
                        yield
                        # The segment in its box: a note's mark alone (its
                        # text, which no box may hold, after the line's boxes:
                        # _line_notes_latex).  Serialization failure is
                        # terminal: flattening structured atoms to their
                        # display characters would silently change content.
                        seg_text, _seg_base = self._emit_line_content(
                            seg_glyphs, footnote_marks=True)
                        if _si == 0:
                            seg_text = math_strut + (_mark or "") + bullet_prefix + seg_text
                        off = self._texpt(
                            float(placed[seg_first].x_pt) - base_x)
                        if off < 0.0:
                            off = 0.0
                        seg_parts.append(
                            "\\makebox[0pt][l]{\\hspace*{%.6fpt}%s}"
                            % (off, seg_text))
                    # Position the whole run: \noindent is the left margin; an
                    # exact-x EXPRESSION line on a centred/right paragraph adds
                    # the canvas honor_offset so the run sits at its canvas
                    # position, while the interior makebox offsets preserve the
                    # inter-expression spacing.  Float-wrap runs are left-aligned
                    # (honor_offset stays None for them) so they emit exactly as
                    # before.
                    _line_shift = ""
                    if _expr_exact_x and honor_offset and honor_offset > 1e-4:
                        _line_shift = ("\\hspace*{%.6fpt}"
                                       % self._texpt(honor_offset))
                    elif _align_exact_x and _col_x_pt is not None and line_idxs:
                        # The interior makebox offsets are measured from the
                        # line's first glyph (base_x); this shift lands base_x
                        # itself at its canvas column position, so the whole run
                        # -- every segment -- sits exactly where the canvas put
                        # it.  Column-relative (under \noindent): subtract the
                        # column origin.  A first segment already at the left
                        # margin emits no shift.
                        _first_off = (float(placed[line_idxs[0]].x_pt)
                                      - _col_x_pt)
                        # A list item's label may hang left of the column
                        # (a description's \\labelsep before its term): the
                        # shift then is negative.
                        if abs(_first_off) > 1e-4:
                            _line_shift = ("\\hspace*{%.6fpt}"
                                           % self._texpt(_first_off))
                    if _line_hyphen is not None:
                        # The hyphen ending the line, in the face of the
                        # word it ends, where the canvas set it.
                        _hx, _hbase, _hsize, _hbold, _hfam, _hshape = \
                            _line_hyphen
                        _htext, _hb = self._emit_line_content(
                            [Glyph("-", bold=_hbold, size_pt_override=_hsize,
                                   family=_hfam, shape=_hshape)],
                            footnote_marks=True)
                        seg_parts.append(
                            "\\makebox[0pt][l]{\\hspace*{%.6fpt}%s}"
                            % (self._texpt(float(_hx) - base_x), _htext))
                    pieces.append(
                        "\n{\\fontsize{%.6f}{%.6f}\\selectfont"
                        "\\noindent %s%s%s%s\\par}\n"
                        % (self._texpt(line_base_pt), leading_pt,
                           _line_shift, "".join(seg_parts),
                           "" if notes_as_nodes
                           else self._line_notes_latex(line_glyphs),
                           self._CANVAS_ADVANCE_LATEX
                           if _leading_was_absolute else ""))
                    page_has_flow = True
                    continue

                line_text = math_strut + (_mark or "") + bullet_prefix + line_text

                if honor_offset is not None:
                    # Ragged-left line shifted by the exact canvas offset.
                    # \noindent suppresses \parindent (the canvas applies none);
                    # \hspace*{} is non-discardable at line start so the shift
                    # survives.  A ~zero offset (a line that fills the column)
                    # emits no shift, matching a left line.
                    if honor_offset > 1e-4:
                        shift = ("\\noindent\\hspace*{%.6fpt}"
                                 % self._texpt(honor_offset))
                    else:
                        shift = ""
                    pieces.append(
                        "\n{\\fontsize{%.6f}{%.6f}\\selectfont %s%s\\par}\n"
                        % (self._texpt(line_base_pt), leading_pt,
                           shift, line_text))
                else:
                    # Historic path -- left lines, or any line without canvas
                    # geometry: TeX (re)aligns.  Byte-for-byte identical to the
                    # pre-honoring export.
                    align_cmd = ""
                    if line_align == "center":
                        align_cmd = "\\centering"
                    elif line_align == "right":
                        align_cmd = "\\raggedleft"
                    pieces.append(
                        "\n{\\fontsize{%.6f}{%.6f}\\selectfont%s %s\\par}\n"
                        % (self._texpt(line_base_pt), leading_pt,
                           align_cmd, line_text))
                page_has_flow = True

            # Every canvas page must produce a PDF page.  A page that put
            # NOTHING on the main vertical list never triggers a shipout, so
            # LaTeX drops it: with no other page in the document the run ends
            # in "No pages of output" and writes a zero-byte, unopenable PDF
            # (a document carrying only a page border and no typed text did
            # exactly that), and in a multi-page document a deliberately blank
            # page silently vanished from the export while the canvas still
            # showed it.  One \null -- an empty \hbox, no ink, no height --
            # puts the page on the vertical list so it ships.
            #
            # This is the guard the float overlay above already relied on,
            # lifted out from under it: the overlay could only rescue a page
            # that happened to carry a float, and the page-border overlay
            # cannot rescue any page at all, being a BACKGROUND picture that
            # paints onto pages that ship rather than causing one to ship.
            #
            # No page gains a blank sibling from this.  An auto-spawned
            # overflow page is reclaimed by the paginator the moment it
            # empties (models.Page.auto), so a surviving empty page is one the
            # document genuinely has -- the sole page of an empty document, or
            # a page the user created deliberately -- and both belong in the
            # PDF.  A page that flowed any material is untouched, so its
            # output stays byte-for-byte identical.
            if not page_has_flow:
                pieces.append("\n\\null\n")

        # The body loop is complete, so _export_overlay_used is now final.  Build
        # the preamble into its reserved slot (pieces[1]) NOW, so it loads eso-pic
        # + tikz exactly when the body emitted the overlay.  Filling the existing
        # slot -- rather than prepending -- keeps every body piece at the index
        # the diagnostic map recorded and lets the newline-count pass below see
        # the preamble's lines.
        pieces[1] = yield from self._build_preamble_steps(doc)
        self._export_preamble = pieces[1]
        # Whether this source holds an equation cross-reference: a fact of
        # the source, kept with it for the compile it is submitted to
        # (_main_tex_built: an \eqref resolves only on a second pass).
        self._export_has_equation_ref = (
            yield from self._doc_has_equation_ref_steps(doc))

        if getattr(self, "_diag_instrument", False):
            # Barrier: the postamble owns no body glyphs, so a diagnostic
            # falling there lists without a (wrong) canvas anchor.
            self._diag_lines.append((len(pieces), None, None))
        yield
        pieces.append(self.POSTAMBLE)
        if getattr(self, "_diag_instrument", False):
            # Convert each recorded piece index to its 1-based line in the
            # assembled source: line = 1 + (newlines in all preceding pieces).
            # One linear pass over `pieces`, pausing every ITEM_STRIDE
            # pieces; the pieces themselves are untouched.
            _cum = [0] * (len(pieces) + 1)
            for _k, _pc in enumerate(pieces):
                if _k and _k % ITEM_STRIDE == 0:
                    yield
                _cum[_k + 1] = _cum[_k] + _pc.count("\n")
            self._diag_line_index = [
                (_cum[_pidx] + 1, _pg, _ix)
                for (_pidx, _pg, _ix) in self._diag_lines]
        return pieces

    # -- graceful degrade ----------------------------------------------

    def _fallback_save_tex(self, reason):
        """Offer to save the raw .tex source when pdflatex is missing, so
        the user is no worse off than a Save-TeX button.  The source is
        built as every interactive build is (_begin_tex_build) and written
        once it is (_fallback_tex_built); the export ends at every way out
        of here -- a declined offer, a dialog that failed or was cancelled,
        the save done or failed."""
        parent = self._x.parent_window()
        try:
            resp = QMessageBox.question(
                parent, "Export PDF",
                f"Cannot export PDF: {reason}.\n\n"
                "Save the raw LaTeX source (.tex) instead?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            ok = (resp == QMessageBox.Yes)
        except Exception:
            ok = False
        if not ok:
            self._x.status(f"Export PDF: cancelled ({reason})")
            self._end_export()
            return
        try:
            target, _filter = QFileDialog.getSaveFileName(
                parent, "Save TeX source", "document.tex",
                "LaTeX source (*.tex);;All files (*.*)")
        except Exception as ex:
            self._x.status(f"Export PDF: dialog failed ({ex})")
            self._end_export()
            return
        if not target:
            self._x.status("Export PDF: cancelled")
            self._end_export()
            return
        if not target.lower().endswith(".tex"):
            target += ".tex"
        self._staged_figures = {}
        self._staged_media = {}
        self._externalize_active = False
        self._begin_tex_build(
            "Export PDF", "Saving the LaTeX source",
            functools.partial(self._fallback_tex_built, target))

    def _fallback_tex_built(self, target, source, error):
        """The raw .tex source _fallback_save_tex asked for was built:
        write it to ``target`` -- or say why not -- and end the export."""
        if error is not None:
            self._x.status(f"Export PDF: save failed ({error})")
            self._end_export()
            return
        if source is None:
            self._x.status("Export PDF: cancelled")
            self._end_export()
            return
        try:
            if isinstance(self._bundle_blocks, Exception):
                raise self._bundle_blocks
            source = source_with_blocks(source, self._bundle_blocks)
            write_file_atomic(target, lambda f: f.write(source.encode("utf-8")))
        except Exception as ex:
            self._x.status(f"Export PDF: save failed ({ex})")
            self._end_export()
            return
        message = f"Export PDF: saved {os.path.basename(target)}"
        if self._bundle_blocks:
            message += ". LaTeX block source is in the appendix."
        self._x.status(message)
        self._end_export()


