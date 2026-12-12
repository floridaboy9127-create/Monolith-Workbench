#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monolith_core.passthrough_export -- pure assembly for Package Block export
(WP-PB-2, build sheet 5.2).

Two pure functions, no Qt, no I/O, no compilation:

    standalone_tex_for_block(block, package_block) -> str
        The minimal one-page LaTeX document that renders a LatexBlock's raw
        ``source`` at its natural size, for compilation into a standalone PDF.

    union_package_block(doc_package_block, blocks) -> str
        The document's conditional package set merged with the union of every
        block's declared packages, deduplicated, so a block that compiles
        standalone also compiles if it ever shares the main preamble.

    inline_tex_for_block(block, package_block) -> str
    inline_box_from_keywords(keywords) -> (w_pt, h_pt, depth_pt) | None
        Inline LaTeX kept as a block (``LatexBlock.inline``): the page
        is its box exactly, and the exact box -- which a page's rounded
        ``/MediaBox`` cannot carry -- is written into the PDF's Keywords and
        read back from them, so it is seated on the baseline by the depth TeX
        gave it.

    block_compile_inputs(block) -> (tex, engine, package_id)
        What a block's compile reads besides the TeX installation, from which
        the canvas and the export name its compiled PDF alike.

RELATION TO figure_export.standalone_tex
----------------------------------------
This carries ``figure_export.standalone_tex``'s disciplines verbatim -- the
inputenc/fontenc/lmodern base, the caller-supplied package block, the pdfTeX
``\\pdfdecimaldigits=6`` raised AFTER that block so nothing the caller loads can
lower it (a precise ``/MediaBox``, and therefore a precise intrinsic size read
back by the rasteriser), the zeroed skips and empty page style -- with ONE
grounded adaptation.  A figure knows its box and so sizes an ``article`` page in
scaled points; a Package Block's box is UNKNOWN until its first compile
(build sheet 5.1 / 7), so this crops the page to the content with the
``standalone`` document class instead.  That class was proven to compile on the
Windows/MiKTeX target in WP-PB-0, and its cropped page yields the content-sized
``/MediaBox`` the rasteriser reads back as the block's intrinsic size.

PACKAGE POLICY LIVES ELSEWHERE (build sheet 8, strict boundary)
---------------------------------------------------------------
The caller supplies ``package_block``; this module makes NO package-policy
decision.  Under the confirmed strict boundary a block declares only body-local
packages (the dialog refuses preamble-mutating constructs, WP-PB-7), so
``union_package_block`` only ever unions body-local declarations.  A genuine
option clash between two declarations is a real error surfaced by the existing
compile-failure path; this module adds no failsafe for it, consistent with the
project's settled "no gold-plating for cases the compile path already handles"
philosophy.

The content-addressed compiled-PDF store (``figure_export.FigureCache`` /
``stage_filename`` / ``stage_pdf``) is already general and is reused UNCHANGED by
the orchestration layer (WP-PB-5), keyed on ``LatexBlock.fingerprint()``; it is
deliberately NOT reimplemented here.
"""

import re

from . import latex_security
from .latex_geometry import to_bp


_TRAILING_BACKSLASHES_RE = re.compile(r"\\+$")


def _guarded_source(source):
    r"""``source``, or ``source`` plus one protective trailing space when it
    ends in an unpaired (odd-count) run of backslashes.

    LQ-04 (Phase 2 audit): ``standalone_tex_for_block`` immediately follows
    the embedded ``source`` with a guard ``%`` (see below) whose job is to
    swallow the source's own trailing newline before ``\end{document}``.
    Trailing backslashes pair off two at a time during tokenizing (``\\`` is
    one complete control symbol); an EVEN count leaves nothing dangling, but
    an ODD count leaves exactly one unpaired backslash immediately before
    that guard ``%`` -- and a backslash followed by a non-letter character
    is read as a two-character control symbol, so ``\`` + ``%`` becomes the
    single, well-defined ``\%`` (a literal, PRINTED percent-sign glyph) --
    confirmed directly through this exact function: a block source ending
    in a lone ``\`` reports a structural ``trailing-backslash`` issue when
    validated on its own, but zero issues once assembled here, because the
    dangling escape was silently absorbed into a defined one. The practical
    consequence is a percent-sign character appearing in the rendered
    output that the author never wrote -- content fabrication, not merely a
    validation-message mismatch (which can never be fully eliminated by
    construction, since some character necessarily follows the source once
    it is embedded in a larger document).

    A single trailing space turns that same unpaired backslash into ``\ ``,
    TeX's control-space primitive -- an invisible, well-defined single
    interword space, never a fabricated visible glyph. Only fires for the
    specific odd-count case; every other source (including one ending in an
    already-complete ``\\``, or with no trailing backslash at all) is
    returned completely unchanged, so this cannot alter the assembled
    output for the overwhelmingly common case."""
    m = _TRAILING_BACKSLASHES_RE.search(source)
    if m and (len(m.group(0)) % 2) == 1:
        return source + " "
    return source


def _usepackage_line(spec):
    r"""Render one ``PackageSpec`` to a ``\usepackage`` line, or ``None``.

    ``\usepackage[opt1,opt2]{name}`` when options are present, else
    ``\usepackage{name}``.  A spec whose name is empty renders to ``None`` --
    an empty package name is not a real package, and emitting ``\usepackage{}``
    would be a fabricated, compile-breaking line; dropping it is the
    "blank declaration produces no bad outcome by construction" rule
    (build sheet package-policy notes).
    """
    name = str(getattr(spec, "name", "") or "").strip()
    if not name:
        return None
    options = getattr(spec, "options", ()) or ()
    opts = [str(o) for o in options if str(o) != ""]
    if opts:
        return "\\usepackage[%s]{%s}" % (",".join(opts), name)
    return "\\usepackage{%s}" % name


def standalone_tex_for_block(block, package_block):
    r"""The minimal one-page standalone document that renders ``block.source``.

    ``block`` is a ``LatexBlock`` (duck-typed on ``.source``: any object exposing
    a string ``source`` works, which keeps this Qt-free and unit-testable
    without the model).  ``package_block`` is the caller-supplied set of
    ``\usepackage`` lines (see ``union_package_block``); the empty string is
    valid and yields a document with only the base packages.

    The page is cropped to the content by the ``standalone`` document class, so
    the produced PDF's ``/MediaBox`` IS the block's natural size, plus a small
    uniform ``2pt`` safety border.  That border is LOAD-BEARING: ``border=0pt``
    crops to TeX's content box, which for a display can sit INSIDE the glyphs'
    actual ink -- a large ``\frac``'s numerator ascenders and denominator depth
    overshoot the nominal box -- so a zero border silently SHAVES the tops and
    bottoms off tall math (e.g. ``\frac{123}{456}`` renders clipped).  The 2pt
    margin captures that overshoot.  It is shared by BOTH consumers -- the
    canvas rasterises this exact PDF and the export embeds this exact PDF via
    ``\includegraphics`` -- so canvas and export still agree to the pixel, and
    the block's internal glyph geometry is unchanged (the border only enlarges
    the crop box, never the typesetting).
    ``\pdfdecimaldigits=6`` is raised after the package block (guarded for a
    non-pdfTeX engine, exactly as ``figure_export.standalone_tex``) so that box
    is written at full precision.

    The ``varwidth=50cm`` class option is LOAD-BEARING, not decorative.  Bare
    ``standalone`` typesets in restricted horizontal mode, in which a display
    (``\[ ... \]``, ``equation``, ...) cannot start at all: it fails with
    ``Missing $ inserted``, or -- when a package that uses ``\mathrm`` inside a
    display command is loaded (e.g. ``physics``'s ``\dv``) -- with ``\mathrm
    allowed only in math mode``.  ``varwidth`` gives the crop box the vertical
    mode a display needs while STILL cropping the ``/MediaBox`` to the content's
    natural size.  The explicit ``50cm`` (rather than the option's narrow
    default width) is wide enough that no page-placeable block is wrapped or
    clipped, so inline, text, and fixed/natural-size graphics content keep
    byte-identical geometry.  Do NOT reduce this to bare ``standalone`` -- that
    silently breaks every block that contains a display.
    """
    source = str(getattr(block, "source", "") or "")
    # Refuse a block that would read a file, write a file, or run code BEFORE it
    # is assembled into a compile job -- the single chokepoint both the render
    # cache and the exporter funnel raw block source through.  Defense-in-depth
    # above the hardened compile environment; the ExternalIOError raised here is
    # handled fail-closed by both callers (the block is skipped, never compiled).
    latex_security.reject_external_io(source, where="LaTeX block")
    pkg = package_block or ""
    if pkg and not pkg.endswith("\n"):
        pkg = pkg + "\n"
    return (
        "\\documentclass[border=2pt,varwidth=50cm]{standalone}\n"
        "\\usepackage[utf8]{inputenc}\n"
        "\\usepackage[T1]{fontenc}\n"
        "\\usepackage{lmodern}\n"
        + pkg
        + "\\ifdefined\\pdfdecimaldigits\\pdfdecimaldigits=6\\relax\\fi\n"
        + "\\setlength{\\parindent}{0pt}\n"
        "\\setlength{\\parskip}{0pt}\n"
        "\\setlength{\\topskip}{0pt}\n"
        "\\pagestyle{empty}\n"
        "\\begin{document}%\n"
        "\\noindent%\n"
        + _guarded_source(source)
        + "%\n\\end{document}\n"
    )


# A source that is one of the kernel's floats, whole.
_FLOAT_SOURCE_RE = re.compile(
    r"\s*\\begin\{(figure|table)(\*?)\}.*\\end\{\1\2\}\s*\Z", re.S)


def context_tex_for_block(block, package_block):
    r"""The one-page document that renders ``block.source`` in its own
    document's context (``block.context``, a ``LatexContext``): that
    document's preamble verbatim, the block's own packages after it, then the
    ``preview`` package cropping the page to the content -- the mechanism the
    ``standalone`` class itself uses, here under the document's own class so
    a construct the class defines renders as it did there, at that
    document's text width. The disciplines of :func:`standalone_tex_for_block`
    carry over: both the preamble and the source pass the external-I/O
    check; a 2pt border (``\PreviewBorder``, the standalone ``border=2pt``)
    above and below, and none at the sides (``\PreviewBbAdjust``), the box
    held at ``\linewidth`` -- the document's column, which the imported
    page's printable width is -- so the block stands in the column at its
    own size, never scaled down by a border's width, and a rule or a line in
    it lies where it lies in the column; ``\pdfdecimaldigits=6`` raised
    after every package; the guarded source ending in ``%``. The context's
    ``state`` -- the document's counters, and the font in force, where the
    source began -- is set just before it, inside the preview, so what it
    numbers is numbered as it was in place and it is set in that font."""
    context = block.context
    preamble = str(context.preamble or "")
    source = str(getattr(block, "source", "") or "")
    state = str(getattr(context, "state", "") or "")
    latex_security.reject_external_io(preamble, where="LaTeX block context")
    latex_security.reject_external_io(state, where="LaTeX block context")
    latex_security.reject_external_io(source, where="LaTeX block")
    if preamble and not preamble.endswith("\n"):
        preamble += "\n"
    pkg = package_block or ""
    if pkg and not pkg.endswith("\n"):
        pkg = pkg + "\n"
    head = (
        preamble
        + pkg
        + "\\usepackage[active,tightpage,floats]{preview}\n"
        "\\setlength{\\PreviewBorder}{2pt}\n"
        "\\def\\PreviewBbAdjust{0pt -\\PreviewBorder 0pt \\PreviewBorder}\n"
        "\\ifdefined\\pdfdecimaldigits\\pdfdecimaldigits=6\\relax\\fi\n"
        "\\begin{document}%\n"
    )
    if _FLOAT_SOURCE_RE.match(source):
        # A float cannot stand inside a preview (a box): LaTeX refuses it
        # outside outer paragraph mode. preview's ``floats`` option makes
        # the float its own preview instead.
        return (head + (state + "%\n" if state else "")
                + _guarded_source(source) + "%\n\\end{document}\n")
    return (
        head
        + "\\begin{preview}%\n"
        + (state + "%\n" if state else "")
        # The box is the column's width whatever the source sets in it (an
        # empty box \linewidth to the right, of no height): a rule runs
        # across the column as it runs across the page, and a line is set
        # where it stands in the column, as a paragraph's lines are.
        + "\\moveright\\linewidth\\hbox{}\\nointerlineskip%\n"
        + _guarded_source(source)
        + "%\n\\end{preview}%\n"
        "\\end{document}\n"
    )


# The Keywords an inline block's PDF carries: this word, then the formula's
# height, depth and width in scaled points -- TeX's own box, exact.
INLINE_BOX_KEYWORD = "monolith-inline-box"
_INLINE_BOX_RE = re.compile(
    r"\A%s (\d+) (\d+) (\d+)\Z" % re.escape(INLINE_BOX_KEYWORD))


def inline_tex_for_block(block, package_block):
    r"""The one-page document that renders inline LaTeX (``block.inline``;
    ``block.source`` a formula with its own delimiters, or a construct of the
    text) in its own document's context (``block.context``): that
    document's preamble verbatim, the block's own packages after it, the
    context's ``state``, and the source set in an ``lrbox`` -- horizontal
    mode, as TeX set it in its line, and read in place as the author's text
    was, never as a macro's argument (which would fix its catcodes: ``\verb``
    and every catcode change read wrongly) -- closed by a zero kern, so
    ``\endlrbox``'s ``\unskip`` removes none of its glue; previewed with no
    border, so the page is the source's box. Its exact height, depth and
    width, in scaled points, are written into the PDF's Keywords
    (:func:`inline_box_from_keywords`):
    by ``\pdfinfo`` under pdfTeX, by the ``pdf:docinfo`` special under XeTeX,
    written inside the preview, where the special survives ``preview``'s
    discarding of all else. The disciplines of
    :func:`context_tex_for_block` carry over: the preamble, the state and
    the source pass the external-I/O check, ``\pdfdecimaldigits=6`` is raised
    after every package, and the guarded source ends in ``%``."""
    context = block.context
    preamble = str(context.preamble or "")
    source = str(getattr(block, "source", "") or "")
    state = str(getattr(context, "state", "") or "")
    latex_security.reject_external_io(preamble, where="LaTeX block context")
    latex_security.reject_external_io(state, where="LaTeX block context")
    latex_security.reject_external_io(source, where="LaTeX block")
    if preamble and not preamble.endswith("\n"):
        preamble += "\n"
    pkg = package_block or ""
    if pkg and not pkg.endswith("\n"):
        pkg = pkg + "\n"
    keywords = (INLINE_BOX_KEYWORD
                + " \\number\\ht\\MonolithInlineBox"
                  "\\space\\number\\dp\\MonolithInlineBox"
                  "\\space\\number\\wd\\MonolithInlineBox")
    return (
        preamble
        + pkg
        + "\\usepackage[active,tightpage]{preview}\n"
        "\\setlength{\\PreviewBorder}{0pt}\n"
        "\\ifdefined\\pdfdecimaldigits\\pdfdecimaldigits=6\\relax\\fi\n"
        "\\newsavebox\\MonolithInlineBox\n"
        "\\begin{document}%\n"
        + (state + "%\n" if state else "")
        + "\\begin{lrbox}{\\MonolithInlineBox}"
        + _guarded_source(source)
        + "%\n\\kern0pt\\end{lrbox}%\n"
        "\\begin{preview}%\n"
        "\\edef\\MonolithInlineKeywords{" + keywords + "}%\n"
        "\\ifdefined\\pdfinfo"
        "\\pdfinfo{/Keywords (\\MonolithInlineKeywords)}%\n"
        "\\else\\special{pdf:docinfo << /Keywords (\\MonolithInlineKeywords)"
        " >>}\\fi%\n"
        "\\usebox\\MonolithInlineBox%\n"
        "\\end{preview}%\n"
        "\\end{document}\n"
    )


def inline_box_from_keywords(keywords):
    """``(w_pt, h_pt, depth_pt)`` in Monolith's points -- the box an inline
    block occupies, height and depth together, and its depth below the
    baseline -- from the Keywords of the PDF :func:`inline_tex_for_block`
    compiled; None for any other Keywords (every other block's PDF)."""
    match = _INLINE_BOX_RE.match(str(keywords or "").strip())
    if match is None:
        return None
    ht, dp, wd = (int(v) for v in match.groups())
    return (to_bp(wd), to_bp(ht + dp), to_bp(dp))


def block_tex(block, package_block):
    """The document that renders ``block``: an inline formula as text math in
    its own document's context (:func:`inline_tex_for_block`); any other
    block in its own document's context when it has one
    (:func:`context_tex_for_block`), else standalone
    (:func:`standalone_tex_for_block`, unchanged). The one assembly both the
    canvas render cache and the export compile a block with."""
    if getattr(block, "context", None) is not None:
        if getattr(block, "inline", False):
            return inline_tex_for_block(block, package_block)
        return context_tex_for_block(block, package_block)
    return standalone_tex_for_block(block, package_block)


def block_engine(block):
    """The engine ``block`` compiles under: its context's, else pdflatex."""
    context = getattr(block, "context", None)
    return context.engine if context is not None else "pdflatex"


def block_compile_inputs(block):
    """Everything a compile of ``block`` reads besides the TeX installation:
    ``(tex, engine, package_id)`` -- the document it compiles
    (:func:`block_tex` against its own packages, the one assembly the canvas
    and the export share), the engine it compiles under
    (:func:`block_engine`), and the content id (hex) of the source package
    it compiles among, or None for a self-contained block.  The canvas and
    the export name a block's compiled PDF from exactly these, so the two
    always name the same PDF alike."""
    tex = block_tex(block, union_package_block("", [block]))
    context = getattr(block, "context", None)
    package_id = None
    if context is not None:
        source = getattr(context, "source_asset", None)
        if source is not None:
            package_id = getattr(source, "hex", source)
    return tex, block_engine(block), package_id


def union_package_block(doc_package_block, blocks):
    r"""Merge the document's package block with the union of every block's
    declared packages, deduplicated by identical declaration line.

    ``doc_package_block`` is the document's existing conditional ``\usepackage``
    set (the string ``commands._preamble_extras`` builds); each non-empty line
    is treated as an opaque preamble line, so no fragile package-name parsing is
    done.  ``blocks`` is an iterable of ``LatexBlock`` (duck-typed on
    ``.packages``).

    Declaration order is preserved -- the document's own lines first, then each
    block's declared packages in order -- and the FIRST occurrence of an
    identical line wins, so a package the document already loads is not loaded
    again.  Returns a newline-terminated block of ``\usepackage`` lines, or the
    empty string when there is nothing to load.
    """
    lines = []
    seen = set()

    def _add(line):
        if line and line not in seen:
            seen.add(line)
            lines.append(line)

    for raw in str(doc_package_block or "").splitlines():
        _add(raw.strip())

    for block in (blocks or ()):
        for spec in (getattr(block, "packages", ()) or ()):
            _add(_usepackage_line(spec))

    return ("\n".join(lines) + "\n") if lines else ""
