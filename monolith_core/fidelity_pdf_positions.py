"""Measure EXACT positions in a compiled PDF via zref-savepos.

Given a LaTeX document that loads ``zref-savepos`` and carries ``\\zsavepos{NAME}``
markers, this compiles it with pdflatex (two passes -- savepos values are read
from the previous run's .aux) and reads back each marker's analytic position in
scaled points.  No rasterisation, so the result is exact to 1 sp (1/65536 pt).

Correctness guarantees (never traded for convenience):
  * Two passes always, because a single pass has no .aux positions yet.
  * Every requested label is verified present in the .aux before its value is
    trusted; a missing/typo'd marker RAISES rather than silently reading the
    zref default of 0 (which would look like a real position at the origin).
  * Positions are returned in the canvas's PostScript-point frame via the exact
    TeX-pt -> PS-pt conversion (fidelity_units), so a caller compares like with like.
"""

import os
import re
import shutil
import subprocess
import tempfile

from monolith_core import fidelity_units as units
from monolith_core.latex_security import (
    PDFLATEX_SECURITY_ARGS, hardened_tex_environment)


# Suppress the child's console window when the app runs without one
# (pythonw / Monolith.pyw). Inert (0) off Windows, matching the compiler /
# kpsewhich subprocesses.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class PdfExtractionError(RuntimeError):
    """Raised when the document cannot be compiled or a marker is missing."""


class PdfPositions:
    """The measured positions for one compiled document.

    raw_sp[label] = (x_sp, y_sp), where x is from the page LEFT and y is from
    the page BOTTOM (pdfTeX's native frame), both in scaled points.
    page_height_sp is the page height in scaled points.
    """

    def __init__(self, raw_sp, page_height_sp):
        self.raw_sp = dict(raw_sp)
        self.page_height_sp = float(page_height_sp)

    def ps_pt(self, label):
        """(x, y) of `label` in canvas PostScript points, with y measured FROM
        THE PAGE TOP (matching the canvas's top-left origin, y increasing
        downward).  Physical position, exact-unit-converted."""
        x_sp, y_sp = self.raw_sp[label]
        x_ps = units.sp_to_ps_pt(x_sp)
        # zref y is from the bottom; flip to from-top using the page height,
        # in the common physical frame.
        y_from_top_ps = units.sp_to_ps_pt(self.page_height_sp - y_sp)
        return (x_ps, y_from_top_ps)


_END_DOC = "\\end{document}"
_AUX_LABEL_RE = re.compile(r"\\zref@newlabel\{([^}]*)\}")


def _dump_block(labels):
    """LaTeX that writes the page height and every label's position to a
    dedicated \\jobname.fidpos stream.  Placed just before \\end{document}; the
    values come from the PREVIOUS run's .aux, so two passes are required."""
    lines = [
        "\\newwrite\\fidposout",
        "\\immediate\\openout\\fidposout=\\jobname.fidpos\\relax",
        "\\immediate\\write\\fidposout{__PAGEHEIGHT__ \\number\\pdfpageheight}",
    ]
    for name in labels:
        lines.append(
            "\\immediate\\write\\fidposout{%s \\zposx{%s} \\zposy{%s}}"
            % (name, name, name))
    lines.append("\\immediate\\closeout\\fidposout")
    return "\n".join(lines) + "\n"


def compile_and_extract(tex_source, labels, workdir=None,
                        pdflatex=None, passes=2, timeout=60):
    """Compile `tex_source` and return a PdfPositions for `labels`.

    `tex_source` must already \\usepackage{zref-savepos} and contain a
    \\zsavepos{NAME} for every NAME in `labels`.  Raises PdfExtractionError on a
    compile failure (including a nonzero pdflatex exit from the final pass --
    P5-M-01 audit fix; a caller-supplied, reused `workdir` can otherwise still
    hold a prior invocation's output files, and this call must never return
    them as if they were its own), a missing pdflatex, or a label whose marker
    never reached the .aux (so a silent origin-0 reading can never masquerade
    as a real position)."""
    if _END_DOC not in tex_source:
        raise PdfExtractionError("tex_source has no \\end{document}")
    exe = pdflatex or shutil.which("pdflatex")
    if not exe:
        raise PdfExtractionError("pdflatex not found on PATH")
    labels = list(labels)

    own_tmp = workdir is None
    workdir = workdir or tempfile.mkdtemp(prefix="fidelity_")
    try:
        # Inject the position dump immediately before the final \end{document}.
        head, _sep, tail = tex_source.rpartition(_END_DOC)
        instrumented = head + _dump_block(labels) + _END_DOC + tail
        tex_path = os.path.join(workdir, "document.tex")
        with open(tex_path, "w", encoding="utf-8") as fh:
            fh.write(instrumented)

        pdf_path = os.path.join(workdir, "document.pdf")
        aux_path = os.path.join(workdir, "document.aux")
        pos_path = os.path.join(workdir, "document.fidpos")
        # P5-M-01 (audit fix): a caller-supplied workdir may be REUSED across
        # invocations (a fresh tempfile.mkdtemp() above never has this
        # problem, and own_tmp is only False when the caller supplied one).
        # Clear every file this function trusts as evidence of THIS
        # invocation's result before compiling, so a failed pass can never
        # leave a prior invocation's outputs in place to be read back as if
        # they were fresh -- the same "never let a stale value masquerade as
        # a real one" guarantee this module already enforces for a missing
        # zref marker. Best-effort: the return-code check below is the actual
        # enforcement point regardless of whether removal succeeds.
        for stale_path in (pdf_path, aux_path, pos_path):
            try:
                os.remove(stale_path)
            except OSError:
                pass

        log_tail = ""
        returncode = None
        for _ in range(max(2, int(passes))):
            proc = subprocess.run(
                [exe, *PDFLATEX_SECURITY_ARGS,
                 "-interaction=nonstopmode", "-halt-on-error",
                 "document.tex"],
                cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=timeout, creationflags=_NO_WINDOW,
                env=hardened_tex_environment())
            log_tail = proc.stdout.decode("utf-8", "replace")[-2000:]
            returncode = proc.returncode

        # P5-M-01 (audit fix): a nonzero return from the FINAL pass means this
        # invocation did not produce a trustworthy result, regardless of what
        # exists on disk afterward -- a reused workdir could otherwise still
        # satisfy every existence check below with a prior invocation's
        # output. Raising here, before any of those checks run, is the actual
        # guarantee; the removal above is defense in depth, not the
        # enforcement point.
        if returncode != 0:
            raise PdfExtractionError(
                "pdflatex exited " + str(returncode)
                + ".\n--- log tail ---\n" + log_tail)

        if not os.path.exists(pdf_path):
            raise PdfExtractionError(
                "pdflatex produced no PDF.\n--- log tail ---\n" + log_tail)

        # Validate every requested label actually reached the .aux, so a
        # missing marker is an error rather than a silent zero.
        aux_labels = set()
        if os.path.exists(aux_path):
            with open(aux_path, encoding="utf-8", errors="replace") as fh:
                aux_labels = set(_AUX_LABEL_RE.findall(fh.read()))
        missing = [n for n in labels if n not in aux_labels]
        if missing:
            raise PdfExtractionError(
                "marker(s) never reached the .aux (missing \\zsavepos?): "
                + ", ".join(missing))

        # Read the dumped positions.
        if not os.path.exists(pos_path):
            raise PdfExtractionError("position file not written: " + pos_path)
        raw_sp = {}
        page_h = None
        with open(pos_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) == 2 and parts[0] == "__PAGEHEIGHT__":
                    try:
                        page_h = float(parts[1])
                    except ValueError:
                        pass
                    continue
                if len(parts) != 3:
                    continue
                name, xs, ys = parts
                if name == "__PAGEHEIGHT__":
                    continue
                try:
                    raw_sp[name] = (float(xs), float(ys))
                except ValueError:
                    continue
        if page_h is None:
            raise PdfExtractionError("page height not captured")
        absent = [n for n in labels if n not in raw_sp]
        if absent:
            raise PdfExtractionError(
                "position(s) not captured: " + ", ".join(absent))
        return PdfPositions(raw_sp, page_h)
    finally:
        if own_tmp:
            shutil.rmtree(workdir, ignore_errors=True)
