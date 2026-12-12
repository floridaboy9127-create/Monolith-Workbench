"""monolith_qt.fidelity_latex_canvas_gate -- the LaTeX import fidelity gate:
how faithfully a LaTeX document imported as editable content is shown on the
canvas and printed by Export PDF, measured against what LaTeX itself prints.

THE CORPUS. ``import_corpus/latex_fidelity/`` beside the ``monolith_qt``
package holds one folder per document (``main.tex`` and the files it uses),
each a construct cluster a new user writes, listed in ``corpus.json`` in
order. Each folder's ``reference.json`` holds the measurements of the PDF
LaTeX printed for it, recorded once (``--record-reference``) by the shipped
confined reference build (``latex_build.run_reference_build_with_artifacts``
for the engine the import's dependency inventory records). ``baseline.json``
holds the measurements of the import as the tree last recorded them
(``--record-baseline``); a run FAILs on any regression against it.

ONE DOCUMENT, ONE PROCESS, ONE PROFILE. Each document is imported in a worker
process of its own (``--worker``), in a temporary profile of its own: HOME,
USERPROFILE, APPDATA, LOCALAPPDATA and the XDG folders point inside it, so
nothing of the user's settings, projects, caches or import measurements is
read or written. The worker builds the real window (``app.launch``) and does
what a user does: IMPORT_LATEX of the document's folder with its root file,
as a new project, answering "Import as" with the editable import (the
button's object name, ``commands.LATEX_AS_EDITABLE_NAME``); every page shown
(GO_TO_PAGE and a paint, so every LaTeX block on it is compiled and
measured); then EXPORT_PDF to a file in the profile.

Every wait ends on a completion signal, never on a fixed delay. The window is
at rest when the pagination pump has nothing pending
(``BulkPaginationPump.pending``), the foreground gate is quiet
(``foreground.FOREGROUND``) and the page view's LaTeX block cache is not busy
(``busy()``: no block being resolved, compiled, measured or rasterised -- a
block's measured size changes the layout); an image's decode changes pixels
only, never the layout, and is not waited for. The canvas is settled when a
whole pass over its pages leaves the page partition unchanged. The export
has ended when its command has started and is no longer active
(``ExportPdfCommand._export_active``, ``_tex_build``) and the window is at
rest. A wait that does not end within its bound is a fault.

THE MEASUREMENTS. Every text measurement reads lines and words the one way
the import's own PDF reader does (``pdf_layout``: poppler's thresholds), for
the reference PDF, the exported PDF and the canvas alike:

  export        whether Export PDF wrote a readable PDF;
  pages         the canvas's page count, the export's, the reference's; the
                check is canvas == export;
  coverage      the share of the reference's words (a multiset, NFKC and
                case folded, a hyphen between two letters or digits joining
                them -- so a word is one word wherever a line breaks it)
                the export prints, less the corpus's allowed words for that
                document (``corpus.json``: words LaTeX prints that the
                import differs on by design, each with its reason);
  geometry      on the canvas -- from the page's flow placements
                (``FlowResult.placed``, where the painter paints each glyph)
                read as ``pdf_layout`` reads a page -- against the
                reference: the body size (the most common glyph size by
                characters); the leading (the most common baseline step
                between body lines); the margins of the text as set (the
                column from where the body lines start furthest left to
                where the lines starting in the left half of the text reach
                furthest); the paper; and the alignment profile (each body
                line full, left, right, centred or other against that
                column; compared by total variation distance). A line is
                everything on its baseline (``pdf_layout.lines``). A
                citation stands as the characters the painter paints for it
                (``PageView._draw_citation_marks``: each where the justify
                pass set it, on every line the citation is broken across;
                else ``PageView._draw_citation``: its measured box set to its
                width, ``FlowEngine.citation_box``);
  placement     canvas == PDF within a page: the share of the canvas's
                text glyphs (each letter or digit placed as text -- a
                citation's included, where its box sets it -- and each
                hyphen the canvas sets ending a justified line) the export
                prints on the same page at the same place -- its origin
                within PLACEMENT_TOL_PT of the canvas placement, both ways;
  overflow      on the canvas, how far each item the painter draws for
                one glyph -- a cross-reference's string, a citation's
                characters -- is painted past the width the flow reserved
                for it: the painter's own page routine
                (``PageView._draw_page_content``) is run on every page with a
                recording painter, and each drawn string's advance (a
                citation's: the right edge of the last of its characters,
                the strings its own routine ``_draw_citation`` drew) is
                compared with its placement's width -- a citation the
                justify pass set character by character by how far right of
                the place the pass set each of its characters the painter
                drew it (``_draw_citation_marks``), on each line it stands
                on;
  faults        tracebacks, uncaught exceptions, unexpected dialogs, waits
                that did not end.

Each check is a distance from the reference (or a count) that the baseline
records; a run regresses when any distance grows or any boolean check turns
false. The table printed for each document shows the reference, the canvas
and the verdict.

``--prove-detection`` copies the tree, plants one fault in the copy and runs
the documents the fault touches against the baseline, for each of seven faults
-- a centred body, a dropped table cell, concatenated words, a missing
``\\mathbb`` (amssymb), a citation painted past its box, exported lines
shifted half a point from the canvas, the hyphens ending justified lines left out of the
export -- after a control run of those documents on the
unplanted tree; the gate must report the control clean and each fault as a
regression of the check that measures it.

Usage, from the folder that holds ``monolith_core`` and ``monolith_qt``::

    python -m monolith_qt.fidelity_latex_canvas_gate
    python -m monolith_qt.fidelity_latex_canvas_gate --only b15_bib_file
    python -m monolith_qt.fidelity_latex_canvas_gate --prove-detection
    python -m monolith_qt.fidelity_latex_canvas_gate --record-reference
    python -m monolith_qt.fidelity_latex_canvas_gate --record-baseline

``--offscreen`` runs the windows on Qt's offscreen platform; ``--out`` names
the evidence folder (each document's result, worker log, exported PDF and
canvas pages), by default a new folder in the system's temporary folder.
Exit status 0: no regression; 1: a regression (a new fault is one), a
document the baseline does not hold, or a planted fault missed; 2: the corpus
or its records could not be read.

Every reference names the exact TeX engine/version and PDF SHA-256 that
produced it.  Every reference and baseline is bound to the canonical SHA-256
of the versioned source manifest; changing one corpus byte invalidates both.
The baseline also records the source-tree digest and runtime versions that
produced it.  It remains machine-specific: the canvas's painted advances
follow that machine's fonts and display scale, so a baseline is recorded on
the machine that runs the gate.
"""

import argparse
import collections
import hashlib
import io
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata

# The measurements' definition. A reference or baseline recorded under
# another version is refused, never compared. 3: a word broken at a line end
# by a hyphen is one word (``tokens``); the canvas's text includes the
# hyphens ending its justified lines.
MEASURE_VERSION = 3
CORPUS_VERSION = 1
PROVENANCE_SCHEMA = 1

CORPUS_PARTS = ("import_corpus", "latex_fidelity")
MANIFEST_NAME = "corpus.json"
REFERENCE_NAME = "reference.json"
REFERENCE_PDF_NAME = "reference.pdf"
BASELINE_NAME = "baseline.json"
BASELINE_PDF_NAME = "baseline.pdf"
ROOT_FILE = "main.tex"

# Bounds on the waits (seconds) and the polling step (milliseconds) a wait
# checks its completion signal at.
WORKER_TIMEOUT_S = 1800
SETTLE_TIMEOUT_S = 600
EXPORT_TIMEOUT_S = 900
POLL_MS = 20
# How many passes over the canvas's pages may be needed before a pass leaves
# the page partition as it found it.
MAX_VISIT_PASSES = 4
# The window's size for every run, so every run lays out alike.
WINDOW_SIZE = (1400, 1000)

# Geometry: a glyph size counts as the body size within BODY_SIZE_TOL_PT; a
# line edge is at the column's edge within ALIGN_TOL_PT; a line is centred
# when its two gaps to the column are each wider than ALIGN_TOL_PT and differ
# by at most CENTRED_TOL_PT.
BODY_SIZE_TOL_PT = 0.05
ALIGN_TOL_PT = 0.5
CENTRED_TOL_PT = 1.0
ALIGN_CLASSES = ("full", "left", "right", "centred", "other")
# A canvas text glyph is printed in place when the export prints the same
# text on the same page with its origin within PLACEMENT_TOL_PT of the canvas
# placement, across and down: the PDF writes positions to a few thousandths
# of a point, and TeX's own arithmetic is exact to a scaled point.
PLACEMENT_TOL_PT = 0.05
# A painted string counts as overflowing when it reaches past its reserved
# width by more than OVERFLOW_MIN_PT.
OVERFLOW_MIN_PT = 0.5
# Distances compare within FLOAT_TOL. A share counts glyphs or words and is
# rounded to six places: it compares within half of that, so one glyph or
# one word less is a fall.
FLOAT_TOL = 0.005
SHARE_TOL = 5e-7
# The frame of horizontal text (pdf_layout's frame for orientation 0): text
# along +x, lines following down the page.
_HORIZONTAL_FRAME = (1.0, 0.0, 0.0, 1.0)
# The text an atom (a formula, a block, a chip) stands as in a canvas line:
# content, but no word.
_ATOM_TEXT = "\ufffc"
# How many of a document's missing words its result lists.
MISSING_SHOWN = 24
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

# The checks, in the order the table shows them: (name, kind). A "bool" check
# regresses when it turns false; a "distance" check when it grows by more
# than FLOAT_TOL; a "share" check when it falls by more than SHARE_TOL; a
# "count" check when it grows.
CHECKS = (
    ("export_ok", "bool"),
    ("pages_match", "bool"),
    ("coverage", "share"),
    ("placement", "share"),
    ("align_distance", "distance"),
    ("size_error", "distance"),
    ("leading_error", "distance"),
    ("margin_left_error", "distance"),
    ("margin_right_error", "distance"),
    ("paper_error", "distance"),
    ("overflow_pt", "distance"),
    ("faults", "count"),
)

# The faults --prove-detection plants: (name, file in the tree, the exact text
# replaced -- found exactly once --, its replacement, the documents run, the
# check that must regress).
FAULTS = (
    ("centred body", os.path.join("monolith_core", "import_delta.py"),
     '        ctx.align = node.attr("align") or _start_side(node)\n'
     '        lone = self._lone_kept_latex(node, ctx)\n',
     '        ctx.align = "center"\n'
     '        lone = self._lone_kept_latex(node, ctx)\n',
     ("b25_long_doc",), "align_distance"),
    ("dropped cell", os.path.join("monolith_core", "import_delta.py"),
     "                model = model.set_cell(r, at, text)\n",
     '                model = model.set_cell(r, at, text if at else "")\n',
     ("b10_tables_adv",), "coverage"),
    ("concatenated words", os.path.join("monolith_core", "import_delta.py"),
     "        for ch in text:\n"
     '            if (not formula and ch == " " and len(self.glyphs) >= 2\n',
     '        for ch in text.replace(" ", "", 1):\n'
     '            if (not formula and ch == " " and len(self.glyphs) >= 2\n',
     ("a01_article",), "coverage"),
    ("missing \\mathbb", os.path.join("monolith_qt", "export_pdf_command.py"),
     '             else "\\\\usepackage{amsmath,amssymb}\\n")\n',
     '             else "\\\\usepackage{amsmath}\\n")\n',
     ("b03_math_inline",), "export_ok"),
    ("citation past its box", os.path.join("monolith_qt", "page_view.py"),
     "            p.drawText(QPointF(self.pt_to_px_x(mark.x_pt),\n",
     "            p.drawText(QPointF(self.pt_to_px_x(mark.x_pt + 4.0),\n",
     ("b15_bib_file",), "overflow_pt"),
    ("shifted lines", os.path.join("monolith_qt", "export_pdf_command.py"),
     '                "at (%.6f,%.6f) {%s};\\n" % (_cx, _cy, body))\n',
     '                "at (%.6f,%.6f) {%s};\\n" % (_cx + 0.5, _cy, body))\n',
     ("b25_long_doc",), "placement"),
    # c01: a document whose canvas sets a hyphen ending a justified line,
    # where pdflatex sets it ("bibliog-"); b25's lines, at its class's 11pt
    # in one-inch margins, take none, in pdflatex as on the canvas.
    ("dropped hyphens", os.path.join("monolith_qt", "export_pdf_command.py"),
     "        nodes.extend(self._page_hyphen_nodes(page, _ph, _F))\n",
     "",
     ("c01_user_main4",), "placement"),
)


# ===========================================================================
# Places
# ===========================================================================

def tree_root():
    """The folder holding the ``monolith_core`` and ``monolith_qt`` packages
    this module was loaded from."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def corpus_dir(root):
    """The corpus folder of the tree at ``root``."""
    return os.path.join(root, *CORPUS_PARTS)


def _read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _write_json(path, data):
    """Write ``data`` to ``path`` as indented UTF-8 JSON, atomically."""
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".gate-", suffix=".json", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=1, ensure_ascii=False, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _write_bytes(path, data):
    """Write immutable evidence bytes to ``path`` atomically."""
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".gate-", suffix=".bin", dir=folder)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class CorpusError(Exception):
    """The corpus, a reference or the baseline cannot be read as recorded."""


def _source_files(folder):
    """The regular corpus inputs beneath ``folder``, as POSIX relative names."""
    base = os.path.realpath(folder)
    found = set()
    for current, directories, files in os.walk(folder):
        for directory in directories:
            path = os.path.join(current, directory)
            if os.path.islink(path):
                raise CorpusError("a corpus source directory is a link: %s"
                                  % path)
        for filename in files:
            path = os.path.join(current, filename)
            relative = os.path.relpath(path, folder).replace(os.sep, "/")
            if relative in (REFERENCE_NAME, REFERENCE_PDF_NAME,
                            BASELINE_PDF_NAME):
                continue
            if (os.path.islink(path) or not os.path.isfile(path)
                    or os.path.commonpath((os.path.realpath(path), base))
                    != base):
                raise CorpusError("a corpus source is not a confined regular "
                                  "file: %s" % path)
            found.add(relative)
    return found


def _manifest_record(root):
    """Validated manifest data and its canonical SHA-256."""
    path = os.path.join(corpus_dir(root), MANIFEST_NAME)
    try:
        data = _read_json(path)
    except (OSError, ValueError) as exc:
        raise CorpusError("the corpus manifest %s cannot be read: %s"
                          % (path, exc))
    if (not isinstance(data, dict)
            or set(data) != {"corpus_version", "documents", "provenance"}
            or data.get("corpus_version") != CORPUS_VERSION):
        raise CorpusError("the corpus manifest is not schema/version %d"
                          % CORPUS_VERSION)
    provenance = data.get("provenance")
    if (not isinstance(provenance, dict)
            or provenance.get("schema") != PROVENANCE_SCHEMA
            or provenance.get("authority")
            != "monolith_qt.fidelity_latex_canvas_gate.FAULTS"
            or not isinstance(provenance.get("description"), str)
            or not provenance["description"]):
        raise CorpusError("the corpus manifest has no valid provenance")
    documents = data.get("documents")
    if not isinstance(documents, list) or not documents:
        raise CorpusError("the corpus manifest lists no documents")
    expected_faults = {}
    for label, _relative, _old, _new, names, _check in FAULTS:
        for target in names:
            expected_faults.setdefault(target, []).append(label)
    seen = set()
    for entry in documents:
        name = entry.get("name") if isinstance(entry, dict) else None
        if (not isinstance(name, str) or not name or name in seen
                or name in (".", "..") or "/" in name or "\\" in name
                or os.path.basename(name) != name):
            raise CorpusError("a corpus entry has no name, or a repeated one: "
                              "%r" % (entry,))
        seen.add(name)
        allowed = entry.get("allowed", {})
        if not isinstance(allowed, dict) or any(
                not isinstance(v, list) or len(v) != 2
                or not isinstance(v[0], int) or v[0] < 1
                or not isinstance(v[1], str) or not v[1]
                or not isinstance(k, str) or not k
                for k, v in allowed.items()):
            raise CorpusError("%s: allowed words are {word: [count, reason]}"
                              % name)
        purpose = entry.get("purpose")
        if not isinstance(purpose, str) or not purpose:
            raise CorpusError("%s has no corpus purpose" % name)
        faults = entry.get("faults")
        if faults != expected_faults.get(name, []):
            raise CorpusError("%s: fault contracts are %r, expected %r"
                              % (name, faults, expected_faults.get(name, [])))
        sources = entry.get("sources")
        if (not isinstance(sources, dict) or ROOT_FILE not in sources
                or any(not isinstance(relative, str) or not relative
                       or "\\" in relative or relative.startswith("/")
                       or any(part in ("", ".", "..")
                              for part in relative.split("/"))
                       or not isinstance(digest, str)
                       or not _SHA256.fullmatch(digest)
                       for relative, digest in sources.items())):
            raise CorpusError("%s: sources must map safe relative paths to "
                              "lowercase SHA-256 values" % name)
        folder = os.path.join(corpus_dir(root), name)
        actual = _source_files(folder) if os.path.isdir(folder) else set()
        if actual != set(sources):
            raise CorpusError("%s: source inventory differs (manifest %r; "
                              "folder %r)" %
                              (name, sorted(sources), sorted(actual)))
        for relative, expected in sources.items():
            target = os.path.join(folder, *relative.split("/"))
            with open(target, "rb") as fh:
                observed = hashlib.sha256(fh.read()).hexdigest()
            if observed != expected:
                raise CorpusError("%s: %s has SHA-256 %s, expected %s"
                                  % (name, relative, observed, expected))
    unknown_targets = sorted(set(expected_faults) - seen)
    if unknown_targets:
        raise CorpusError("the corpus omits fault target(s): %s"
                          % ", ".join(unknown_targets))
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")).encode("utf-8")
    return data, hashlib.sha256(canonical).hexdigest()


def load_manifest(root):
    """The checksum-verified, versioned corpus document records in order."""
    return _manifest_record(root)[0]["documents"]


def corpus_sha256(root):
    """Canonical identity of the manifest and every checksummed input."""
    return _manifest_record(root)[1]


def load_reference(root, name):
    path = os.path.join(corpus_dir(root), name, REFERENCE_NAME)
    try:
        data = _read_json(path)
    except (OSError, ValueError) as exc:
        raise CorpusError("%s: its reference cannot be read (%s); record it "
                          "with --record-reference" % (name, exc))
    if data.get("measure_version") != MEASURE_VERSION:
        raise CorpusError("%s: its reference was recorded under measure "
                          "version %r, not %d; record it again"
                          % (name, data.get("measure_version"),
                             MEASURE_VERSION))
    digest = corpus_sha256(root)
    if data.get("document") != name:
        raise CorpusError("%s: its reference identifies document %r"
                          % (name, data.get("document")))
    if data.get("corpus_sha256") != digest:
        raise CorpusError("%s: its reference is not for corpus %s; record it "
                          "again" % (name, digest))
    if (not isinstance(data.get("engine"), str) or not data["engine"]
            or not isinstance(data.get("engine_version"), str)
            or not data["engine_version"]
            or not isinstance(data.get("pdf_sha256"), str)
            or not _SHA256.fullmatch(data["pdf_sha256"])):
        raise CorpusError("%s: its reference has no valid engine/PDF "
                          "provenance" % name)
    pdf_path = os.path.join(corpus_dir(root), name, REFERENCE_PDF_NAME)
    try:
        with open(pdf_path, "rb") as fh:
            pdf_sha256 = hashlib.sha256(fh.read()).hexdigest()
    except OSError as exc:
        raise CorpusError("%s: its reference PDF cannot be read (%s); record "
                          "it again" % (name, exc))
    if pdf_sha256 != data["pdf_sha256"]:
        raise CorpusError("%s: its reference PDF has SHA-256 %s, expected %s"
                          % (name, pdf_sha256, data["pdf_sha256"]))
    entry = next(item for item in load_manifest(root)
                 if item["name"] == name)
    if data.get("sources") != entry["sources"]:
        raise CorpusError("%s: its reference source inventory differs from "
                          "the manifest; record it again" % name)
    return data


def load_baseline(root):
    path = os.path.join(corpus_dir(root), BASELINE_NAME)
    try:
        data = _read_json(path)
    except (OSError, ValueError) as exc:
        raise CorpusError("the baseline cannot be read (%s); record it with "
                          "--record-baseline" % (exc,))
    if data.get("measure_version") != MEASURE_VERSION:
        raise CorpusError("the baseline was recorded under measure version "
                          "%r, not %d; record it again"
                          % (data.get("measure_version"), MEASURE_VERSION))
    digest = corpus_sha256(root)
    if data.get("corpus_sha256") != digest:
        raise CorpusError("the baseline is not for corpus %s; record it again"
                          % digest)
    if (not isinstance(data.get("recorded_tree_sha256"), str)
            or not _SHA256.fullmatch(data["recorded_tree_sha256"])
            or not isinstance(data.get("environment"), dict)):
        raise CorpusError("the baseline has no valid recorder provenance")
    documents = data.get("documents")
    names = {entry["name"] for entry in load_manifest(root)}
    if not isinstance(documents, dict) or set(documents) != names:
        raise CorpusError("the baseline's document inventory differs from "
                          "the corpus")
    for name, record in documents.items():
        if (not isinstance(record, dict)
                or not isinstance(record.get("checks"), dict)
                or not isinstance(record.get("export_pdf_sha256"), str)
                or not _SHA256.fullmatch(record["export_pdf_sha256"])):
            raise CorpusError("%s: its baseline record is incomplete" % name)
        pdf_path = os.path.join(corpus_dir(root), name, BASELINE_PDF_NAME)
        try:
            with open(pdf_path, "rb") as fh:
                pdf_sha256 = hashlib.sha256(fh.read()).hexdigest()
        except OSError as exc:
            raise CorpusError("%s: its baseline PDF cannot be read (%s); "
                              "record it again" % (name, exc))
        if pdf_sha256 != record["export_pdf_sha256"]:
            raise CorpusError("%s: its baseline PDF has SHA-256 %s, expected "
                              "%s" % (name, pdf_sha256,
                                      record["export_pdf_sha256"]))
    return documents


# ===========================================================================
# Measurements (pure: glyphs in, numbers out)
# ===========================================================================

# A hyphen between two letters or digits.
_INTRAWORD_HYPHEN = re.compile(r"(?<=[^\W_])[-\u2010](?=[^\W_])")


def tokens(text):
    """The words of ``text``: NFKC-normalised, case-folded runs of letters
    and digits, a hyphen between two of them joining them -- a word is one
    word wherever a line breaks it (TeX hyphenates a word where its line
    breaks, and ``pdf_layout.assemble`` keeps the hyphen ending a line the
    word continues on), and a hyphenated compound one word on either
    side."""
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.findall(r"[^\W_]+", _INTRAWORD_HYPHEN.sub("", text))


def _horizontal(glyph):
    """Whether a PDF glyph runs horizontally (orientation 0)."""
    return int(round(glyph.angle)) % 360 == 0


def _content(text):
    """Whether glyph text is content (not empty, not only white space)."""
    return bool(text) and not text.isspace()


def page_words(glyphs):
    """The word multiset one page's glyphs read as (``pdf_layout.assemble``:
    lines in reading order, words where poppler finds them, a word broken at
    a line end joined)."""
    from monolith_core import pdf_layout
    if not glyphs:
        return collections.Counter()
    return collections.Counter(tokens(pdf_layout.assemble(glyphs).plain))


def geometry(pages):
    """The geometry of ``pages`` -- ``[(width, height, glyphs)]``, each glyph a
    ``pdf_content.PageGlyph`` -- read into lines the way ``pdf_layout`` reads a
    page (``pdf_layout.lines``: the text within one baseline's reach): the
    body size, the leading, the text column, the margins, the paper and the
    alignment profile of the body lines (see the module docstring). A line is
    everything on its baseline, so the two columns of a two-column page, or a
    note set in the margin beside a line, read as one line."""
    from monolith_core import pdf_layout
    sizes = collections.Counter()
    for _w, _h, glyphs in pages:
        for g in glyphs:
            if _horizontal(g) and _content(g.text):
                sizes[round(g.size, 2)] += len(g.text)
    paper = [round(pages[0][0], 2), round(pages[0][1], 2)] if pages else None
    empty = {"body_size": None, "leading": None, "column": None,
             "margins": None, "paper": paper, "body_lines": 0,
             "profile": {k: 0.0 for k in ALIGN_CLASSES}}
    if not sizes:
        return empty
    body = max(sizes.items(), key=lambda kv: (kv[1], -kv[0]))[0]
    empty["body_size"] = body

    def is_body(line):
        return (abs(line.size - body) <= BODY_SIZE_TOL_PT
                and any(_content(g.text) for g in line.glyphs))

    pieces = []         # per page: [(x0, x1)] of its body lines
    steps = collections.Counter()
    for _w, _h, glyphs in pages:
        horizontal = [g for g in glyphs if _horizontal(g)]
        found = (pdf_layout.lines(pdf_layout.fragments(horizontal,
                                                       _HORIZONTAL_FRAME))
                 if horizontal else [])
        page_pieces = []
        for line in found:
            if is_body(line):
                ink = [g for g in line.glyphs if _content(g.text)]
                page_pieces.append((min(g.x0 for g in ink),
                                    max(g.x1 for g in ink)))
        pieces.append(page_pieces)
        bases = sorted({round(line.base, 2) for line in found
                        if is_body(line)})
        for a, b in zip(bases, bases[1:]):
            step = round(b - a, 2)
            if 0.0 < step <= 3.0 * body:
                steps[step] += 1
    leading = (max(steps.items(), key=lambda kv: (kv[1], -kv[0]))[0]
               if steps else None)
    empty["leading"] = leading
    every = [piece for page_pieces in pieces for piece in page_pieces]
    if not every:
        return empty
    # The column: its left edge where the body lines start furthest left, its
    # right edge where the lines starting in the left half of the text reach
    # furthest -- so a body-size note standing alone in the right margin does
    # not widen it.
    left = min(x0 for x0, _x1 in every)
    middle = (left + max(x1 for _x0, x1 in every)) / 2.0
    right = max(x1 for x0, x1 in every if x0 < middle)
    counts = collections.Counter(_align_class(x0, x1, left, right)
                                 for x0, x1 in every)
    total = len(every)
    return {"body_size": body, "leading": leading,
            "column": [round(left, 2), round(right, 2)],
            "margins": [round(left, 2), round(pages[0][0] - right, 2)],
            "paper": paper, "body_lines": total,
            "profile": {k: round(counts[k] / total, 4) for k in ALIGN_CLASSES}}


def _align_class(x0, x1, left, right):
    """The alignment class of a body line from ``x0`` to ``x1`` in the column
    ``left`` .. ``right``."""
    at_left = abs(x0 - left) <= ALIGN_TOL_PT
    at_right = abs(x1 - right) <= ALIGN_TOL_PT
    if at_left and at_right:
        return "full"
    if at_left:
        return "left"
    if at_right:
        return "right"
    gap_left = x0 - left
    gap_right = right - x1
    if (gap_left > ALIGN_TOL_PT and gap_right > ALIGN_TOL_PT
            and abs(gap_left - gap_right) <= CENTRED_TOL_PT):
        return "centred"
    return "other"


def read_pdf(data):
    """The pages of the PDF ``data`` as ``[(width, height, glyphs)]``, every
    shown glyph (``pdf_content``: the import's own PDF reader) that is
    visible and on its page. Raises ValueError for a page that cannot be
    read."""
    from monolith_core import pdf_content
    from monolith_core.import_adapter_pdf import PdfWindow
    from monolith_core.import_limits import DEFAULT_IMPORT_LIMITS
    window = PdfWindow(io.BytesIO(data), len(data))
    pages = []
    for number, page, refusal in pdf_content.read_document(
            window, len(data), DEFAULT_IMPORT_LIMITS):
        if page is None:
            raise ValueError("page %d cannot be read: %s" % (number, refusal))
        pages.append((page.width, page.height,
                      [g for g in page.glyphs
                       if not g.invisible and not g.outside]))
    return pages


def measure_pdf(data):
    """``{"pages", "paper", "words", "geometry"}`` of the PDF ``data``."""
    return measure_pages(read_pdf(data))


def measure_pages(pages):
    """``{"pages", "paper", "words", "geometry"}`` of a PDF's ``pages``
    (:func:`read_pdf`)."""
    words = collections.Counter()
    for _w, _h, glyphs in pages:
        words.update(page_words(glyphs))
    shape = geometry(pages)
    return {"pages": len(pages), "paper": shape["paper"],
            "words": dict(sorted(words.items())), "geometry": shape}


def _painted(char, paint):
    """What a canvas character paints, as a PDF glyph's text reads (its
    compatibility decomposition): its own character, or ``paint`` -- a
    ligature's text on its first character -- or None for a character a
    ligature before it took (``""``)."""
    if paint is None:
        return char
    if not paint:
        return None
    return unicodedata.normalize("NFKC", paint)


def _extend(glyph, x1):
    """Widen the canvas ``glyph`` (a ``pdf_content.PageGlyph`` the gate
    built for a ligature) to end at ``x1``: the end of a character its
    ligature took."""
    x0, y0, old_x1, y1 = glyph.box
    if x1 > old_x1:
        glyph.box = (x0, y0, x1, y1)
        glyph.end = (x1, glyph.end[1])


def _add_painted(out, text, x, baseline, advance, size, bold):
    """Append to ``out`` (``[(char, x_pt, baseline_pt, advance_pt, size_pt,
    bold)]``) a character the canvas paints as ``text`` (:func:`_painted`)
    at ``x``, ``advance`` wide; for one a ligature before it took (``text``
    None), widen that ligature's character to end where it ends."""
    if text is not None:
        out.append((text, x, baseline, advance, size, bold))
        return
    if out and out[-1][2] == baseline:
        head = out[-1]
        out[-1] = (head[0], head[1], head[2],
                   max(head[3], x + advance - head[1]), head[4], head[5])


def placement(canvas_pages, pdf_pages):
    """How many of the canvas's text glyphs the PDF prints in place.
    ``canvas_pages`` holds, per canvas page, ``(text, x_pt, baseline_pt)`` for
    each text glyph; ``pdf_pages`` is :func:`read_pdf`'s. A glyph is in place
    when the PDF's same page holds a glyph of the same text whose origin lies
    within PLACEMENT_TOL_PT of it, across and down. Returns ``{"glyphs",
    "in_place", "share", "offsets"}`` -- ``offsets`` the most common
    ``[dx, dy, count]`` from each glyph to the PDF glyph of its text nearest
    it, rounded to 0.01 pt, for the report."""
    total = 0
    in_place = 0
    offsets = collections.Counter()
    for index, glyphs in enumerate(canvas_pages):
        total += len(glyphs)
        if index >= len(pdf_pages):
            continue
        origins = collections.defaultdict(list)
        for g in pdf_pages[index][2]:
            if g.text:
                origins[unicodedata.normalize("NFKC", g.text)].append(
                    g.baseline)
        for text, x, y in glyphs:
            candidates = origins.get(text)
            if not candidates:
                continue
            bx, by = min(candidates,
                         key=lambda o: abs(o[0] - x) + abs(o[1] - y))
            dx = bx - x
            dy = by - y
            offsets[(round(dx, 2), round(dy, 2))] += 1
            if abs(dx) <= PLACEMENT_TOL_PT and abs(dy) <= PLACEMENT_TOL_PT:
                in_place += 1
    common = [[dx, dy, count]
              for (dx, dy), count in offsets.most_common(4)]
    return {"glyphs": total, "in_place": in_place,
            "share": round(in_place / total, 6) if total else 1.0,
            "offsets": common}


def coverage(reference_words, words, allowed):
    """``(share, missing)``: the share of ``reference_words`` (a word ->
    count mapping) that ``words`` holds, as multisets, the ``allowed``
    exemptions (word -> [count, reason]) taken out of the reference first;
    and the reference words missing, most first."""
    expected = collections.Counter(reference_words)
    for word, (count, _reason) in allowed.items():
        expected[word] = max(0, expected[word] - count)
    expected = +expected
    have = collections.Counter(words)
    total = sum(expected.values())
    if not total:
        return 1.0, []
    found = sum(min(count, have[word]) for word, count in expected.items())
    missing = +(expected - have)
    shown = sorted(missing.items(), key=lambda kv: (-kv[1], kv[0]))
    return round(found / total, 6), [[w, c] for w, c in shown[:MISSING_SHOWN]]


def align_distance(profile, reference_profile):
    """The total variation distance between two alignment profiles."""
    return round(0.5 * sum(abs(profile.get(k, 0.0)
                               - reference_profile.get(k, 0.0))
                           for k in ALIGN_CLASSES), 4)


def _abs_error(value, expected):
    """``|value - expected|``, or None when either is unknown."""
    if value is None or expected is None:
        return None
    return round(abs(value - expected), 4)


def checks_of(result, reference, allowed):
    """The checks (``CHECKS``) of one document's worker ``result`` against its
    ``reference``, and the missing words: ``(checks, missing)``."""
    export = result.get("export") or {}
    canvas = result.get("canvas") or {}
    ok = bool(export.get("ok"))
    share, missing = (coverage(reference["words"], export.get("words", {}),
                               allowed) if ok else (0.0, []))
    shape = canvas.get("geometry") or {}
    ref_shape = reference["geometry"]
    profile = shape.get("profile")
    margins = shape.get("margins") or [None, None]
    ref_margins = ref_shape.get("margins") or [None, None]
    paper = canvas.get("paper")
    ref_paper = reference.get("paper")
    paper_error = None
    if paper and ref_paper:
        paper_error = round(abs(paper[0] - ref_paper[0])
                            + abs(paper[1] - ref_paper[1]), 4)
    checks = {
        "export_ok": ok,
        "pages_match": ok and canvas.get("pages") == export.get("pages"),
        "coverage": share,
        "placement": ((export.get("placement") or {}).get("share", 0.0)
                      if ok else 0.0),
        "align_distance": (align_distance(profile, ref_shape["profile"])
                           if profile is not None else None),
        "size_error": _abs_error(shape.get("body_size"),
                                 ref_shape.get("body_size")),
        "leading_error": _abs_error(shape.get("leading"),
                                    ref_shape.get("leading")),
        "margin_left_error": _abs_error(margins[0], ref_margins[0]),
        "margin_right_error": _abs_error(margins[1], ref_margins[1]),
        "paper_error": paper_error,
        "overflow_pt": (canvas.get("overflow") or {}).get("total_pt"),
        "faults": len(result.get("faults", [])),
    }
    return checks, missing


def compare(checks, baseline_checks):
    """``(regressions, improvements)`` -- the names of the checks that got
    worse, and better, than ``baseline_checks``."""
    regressions = []
    improvements = []
    for name, kind in CHECKS:
        now = checks.get(name)
        then = baseline_checks.get(name)
        if kind == "bool":
            if then and not now:
                regressions.append(name)
            elif now and not then:
                improvements.append(name)
            continue
        if now is None and then is None:
            continue
        if now is None or then is None:
            # Known on one side only: unknown now is worse; known now is
            # better.
            (regressions if now is None else improvements).append(name)
            continue
        if kind == "share":
            if now < then - SHARE_TOL:
                regressions.append(name)
            elif now > then + SHARE_TOL:
                improvements.append(name)
        elif kind == "distance":
            if now > then + FLOAT_TOL:
                regressions.append(name)
            elif now < then - FLOAT_TOL:
                improvements.append(name)
        else:
            if now > then:
                regressions.append(name)
            elif now < then:
                improvements.append(name)
    return regressions, improvements


# ===========================================================================
# The worker: one document in a real window
# ===========================================================================

class _StderrTee:
    """Stderr passed through, every line that reports a fault kept: a
    traceback, a command that raised (the registry's report)."""

    def __init__(self, stream, faults):
        self._stream = stream
        self._faults = faults
        self._line = ""

    def write(self, text):
        self._stream.write(text)
        self._line += text
        while "\n" in self._line:
            line, self._line = self._line.split("\n", 1)
            if line.startswith("Traceback") or (
                    "[CommandRegistry]" in line and "raised" in line):
                self._faults.append(line.strip())
        return len(text)

    def flush(self):
        self._stream.flush()


class _Face:
    """The weight and slant of a canvas glyph, read where ``pdf_layout``
    reads a PDF font's (``bold``, ``italic``)."""

    __slots__ = ("bold", "italic")

    def __init__(self, bold):
        self.bold = bool(bold)
        self.italic = False


class Worker:
    """One document's run in a real window (see the module docstring)."""

    def __init__(self, args):
        self.args = args
        self.faults = []
        self.result = {"document": args.worker,
                       "measure_version": MEASURE_VERSION,
                       "tree": os.path.abspath(args.tree),
                       "faults": self.faults, "status": []}
        sys.stderr = _StderrTee(sys.stderr, self.faults)
        self._install_excepthooks()
        argv = [sys.argv[0]]
        if args.offscreen:
            argv += ["-platform", "offscreen"]
        from PySide6.QtWidgets import QApplication
        self.app = QApplication(argv)
        self.export_path = os.path.join(args.profile, "export.pdf")
        self.canvas_text = []
        self._answer_dialogs()
        import monolith_qt
        here = os.path.dirname(os.path.abspath(monolith_qt.__file__))
        if os.path.normcase(os.path.dirname(here)) != os.path.normcase(
                os.path.abspath(args.tree)):
            raise RuntimeError("monolith_qt was loaded from %s, not from the "
                               "tree %s" % (here, args.tree))
        from monolith_qt import app as monolith_app
        self.window = monolith_app.launch(self.app)
        self.window.showNormal()
        self.window.resize(*WINDOW_SIZE)
        self.pv = self.window.page_view
        self.pump = self.window.bulk_pump
        self.window.statusBar().messageChanged.connect(self._status)
        self.settle("the window to start")

    # -- the process ----------------------------------------------------

    def _install_excepthooks(self):
        faults = self.faults

        def hook(exc_type, exc, tb):
            faults.append("uncaught %s: %s" % (exc_type.__name__, exc))
            traceback.print_exception(exc_type, exc, tb)

        def thread_hook(info):
            faults.append("thread %s uncaught %s: %s" % (
                getattr(info.thread, "name", "?"), info.exc_type.__name__,
                info.exc_value))

        sys.excepthook = hook
        threading.excepthook = thread_hook

    def _status(self, message):
        if message and len(self.result["status"]) < 400:
            self.result["status"].append(message)

    def _answer_dialogs(self):
        """Answer the dialogs the import and the export ask: the export's
        file (its static picker), and -- watching every message box shown --
        "Import as", with the editable import; any other message box is a
        fault, recorded with its text and rejected so the run goes on."""
        from PySide6.QtCore import QEvent, QObject, QTimer
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        export_path = self.export_path
        QFileDialog.getSaveFileName = staticmethod(
            lambda *a, **k: (export_path, "PDF document (*.pdf)"))
        faults = self.faults
        answered = self.result.setdefault("dialogs", [])

        def answer(box):
            from monolith_qt.commands import LATEX_AS_EDITABLE_NAME
            for button in box.buttons():
                if button.objectName() == LATEX_AS_EDITABLE_NAME:
                    answered.append("import as: editable")
                    button.click()
                    return
            faults.append("unexpected dialog %r: %s %s"
                          % (box.windowTitle(), box.text(),
                             box.informativeText()))
            box.reject()

        class _Answerer(QObject):
            def eventFilter(self_, obj, event):
                if event.type() == QEvent.Show and isinstance(obj,
                                                              QMessageBox):
                    QTimer.singleShot(0, lambda box=obj: answer(box))
                return False

        self._answerer = _Answerer()
        self.app.installEventFilter(self._answerer)

    def spin(self, ms):
        from PySide6.QtCore import QEventLoop, QTimer
        loop = QEventLoop()
        QTimer.singleShot(int(ms), loop.quit)
        loop.exec()

    def until(self, condition, timeout_s):
        """Run the event loop until ``condition()`` holds (True) or
        ``timeout_s`` seconds pass (False), checking it every POLL_MS."""
        deadline = time.monotonic() + timeout_s
        while not condition():
            if time.monotonic() > deadline:
                return False
            self.spin(POLL_MS)
        return True

    def at_rest(self):
        """Nothing that can change the window's layout is pending: no
        pagination, no runnable foreground work, no LaTeX block being
        resolved, compiled, measured or rasterised."""
        from monolith_core.foreground import FOREGROUND
        if self.pump.pending() or not FOREGROUND.is_quiet():
            return False
        cache = getattr(self.pv, "_block_render_cache", None)
        if cache is None:
            return True
        busy = getattr(cache, "busy", None)
        if not callable(busy):
            message = ("%s has no busy(): the blocks it renders cannot be "
                       "waited for" % type(cache).__name__)
            if message not in self.faults:
                self.faults.append(message)
            return True
        return not busy()

    def settle(self, what):
        """Wait until the window is at rest, and still at rest one event-loop
        pass later (work a finished render hands on is queued by then)."""
        rested = self.until(self.at_rest, SETTLE_TIMEOUT_S)
        if rested:
            self.spin(POLL_MS)
            rested = self.until(self.at_rest, SETTLE_TIMEOUT_S)
        if not rested:
            self.faults.append("the window did not come to rest waiting for "
                               "%s" % what)
        return rested

    # -- the run --------------------------------------------------------

    def run(self):
        args = self.args
        source = os.path.join(args.profile, "source")
        shutil.copytree(args.source, source)
        registry = self.window.registry
        outcome = registry.dispatch(
            "IMPORT_LATEX", pick="folder", path=source,
            root_file=os.path.join(source, ROOT_FILE), mode="new_project")
        doc = self.window.document
        committed = bool(getattr(doc, "imports", ()))
        diagnostics = collections.Counter()
        if committed:
            for diagnostic in doc.imports[-1].report.diagnostics:
                diagnostics[diagnostic.code] += 1
        self.result["import"] = {
            "dispatch": [bool(outcome.ok), getattr(outcome, "reason", None)],
            "committed": committed,
            "diagnostics": dict(sorted(diagnostics.items()))}
        if not committed:
            self.faults.append("the import did not commit")
            return
        self.settle("the import")
        self.visit_pages()
        self.result["canvas"] = self.measure_canvas()
        self.result["export"] = self.export()

    def visit_pages(self):
        """Show every page (GO_TO_PAGE and a paint of the view) and wait for
        the window to come to rest after each, pass after pass until a whole
        pass leaves the page partition as it found it; save each page's view
        of the last pass."""
        doc = self.window.document
        registry = self.window.registry
        for _attempt in range(MAX_VISIT_PASSES):
            before = tuple(len(page.glyphs) for page in doc.pages)
            grabs = []
            for index in range(doc.page_count()):
                registry.dispatch("GO_TO_PAGE", page=index + 1)
                # The paint asks for the page's blocks and media; once they
                # have rendered, the page is painted again as it now stands.
                self.pv.grab()
                self.settle("page %d" % (index + 1))
                grabs.append(self.pv.grab())
            after = tuple(len(page.glyphs) for page in doc.pages)
            if after == before:
                for index, grab in enumerate(grabs):
                    grab.save(os.path.join(self.args.out,
                                           "canvas_p%d.png" % (index + 1)))
                return
        self.faults.append("the page partition was still changing after %d "
                           "passes over the pages" % MAX_VISIT_PASSES)

    def _page_flow(self, index):
        """Page ``index``'s laid-out flow, or None (a fault) when the page
        holds only the layout's placeholder."""
        record = self.pv._page_record_for(index)
        flow = record[4] if record is not None else None
        if flow is None or flow is getattr(self.pv, "_layout_placeholder",
                                           None):
            self.faults.append("page %d is not laid out" % (index + 1))
            return None
        return flow

    def measure_canvas(self):
        """The canvas's pages, paper, geometry (its flow placements read into
        lines) and painted overflow (its page routine run with a recording
        painter)."""
        from monolith_core import pdf_content
        doc = self.window.document
        width, height = doc.page_size_pt()
        pages = []
        overflow = {"assessed": 0, "items": [], "total_pt": 0.0}
        # Per canvas page, (text, x, baseline) of each glyph placed as text --
        # a letter or a digit, not part of a formula or an atom, each hyphen
        # ending a justified line, and the folio's -- for the placement check
        # (:func:`placement`).
        self.canvas_text = []
        for index, page in enumerate(doc.pages):
            flow = self._page_flow(index)
            text_glyphs = []
            self.canvas_text.append(text_glyphs)
            if flow is None:
                continue
            glyphs = []
            # The citations the justify pass set character by character:
            # their characters where it set them (below), on every line
            # each stands on.
            marks = self.pv._citations_of(flow) or ()
            marked = {id(mark.glyph) for mark in marks}
            # The glyph of the last ligature the canvas paints: the box of
            # its text spans the characters it took.
            head = None
            for order, (glyph, placed) in enumerate(zip(page.glyphs,
                                                        flow.placed)):
                if placed is None:
                    continue
                if id(glyph) in marked:
                    continue
                char = getattr(glyph, "char", None)
                if char in ("\n", "\f"):
                    continue
                ligature = False
                if not (isinstance(char, str) and len(char) == 1
                        and unicodedata.category(char)[0] != "C"):
                    char = _ATOM_TEXT
                elif isinstance(placed.char, str) and placed.char != char:
                    # What the canvas paints for it (layout._shape_chain):
                    # a ligature's text on its first character, as the
                    # PDF's glyph reads (its compatibility decomposition),
                    # nothing on the others.
                    if not placed.char:
                        if head is not None:
                            _extend(head, placed.x_pt + placed.width_pt)
                        continue
                    char = unicodedata.normalize("NFKC", placed.char)
                    ligature = True
                head = None
                x = placed.x_pt
                base = placed.y_baseline_pt
                chars = self._citation_chars(glyph, placed)
                if chars is not None:
                    # A citation: the characters it prints, where the
                    # painter paints them.
                    for ch, cx, cbase, advance, size, bold in chars:
                        if ch.isalnum():
                            text_glyphs.append((ch, cx, cbase))
                        glyphs.append(pdf_content.PageGlyph(
                            text=ch, box=(cx, cbase - size, cx + advance,
                                          cbase),
                            baseline=(cx, cbase), end=(cx + advance, cbase),
                            angle=0.0, font=_Face(bold), size=size,
                            source=None, mcid=None, stream=None, lang=None,
                            invisible=False, artifact=False, outside=False,
                            order=order, vertical=False))
                    continue
                if (char.isalnum()
                        and getattr(glyph, "structure", None) is None
                        and not getattr(glyph, "math", False)):
                    text_glyphs.append((char, x, base))
                glyphs.append(pdf_content.PageGlyph(
                    text=char,
                    box=(x, base - placed.ascent_pt, x + placed.width_pt,
                         base + placed.descent_pt),
                    baseline=(x, base), end=(x + placed.width_pt, base),
                    angle=0.0, font=_Face(placed.bold), size=placed.size_pt,
                    source=None, mcid=None, stream=None, lang=None,
                    invisible=False, artifact=False, outside=False,
                    order=order, vertical=False))
                if ligature:
                    head = glyphs[-1]
            for ch, cx, cbase, advance, size, bold in self._mark_chars(
                    marks):
                if ch.isalnum():
                    text_glyphs.append((ch, cx, cbase))
                glyphs.append(pdf_content.PageGlyph(
                    text=ch, box=(cx, cbase - size, cx + advance, cbase),
                    baseline=(cx, cbase), end=(cx + advance, cbase),
                    angle=0.0, font=_Face(bold), size=size, source=None,
                    mcid=None, stream=None, lang=None, invisible=False,
                    artifact=False, outside=False, order=len(glyphs),
                    vertical=False))
            # The hyphens ending its justified lines, as the page's content
            # routine paints them: each on a line the flow carries (its
            # glyphs' baselines, and its citation characters'), in the face
            # of the word it ends (its family, weight and shape) at its size
            # -- text the canvas sets, so placed like a letter, and part of
            # its line.
            carried = self.pv._line_baselines(flow, page.glyphs) | frozenset(
                round(mark.baseline_pt, 1) for mark in marks)
            for (x, base, size, bold, family,
                    shape) in self.pv._hyphens_of(flow) or ():
                if round(base, 1) not in carried:
                    continue
                advance = self.pv.router.for_text(family, shape).measure_pt(
                    "-", size, bold, 1.0)
                text_glyphs.append(("-", x, base))
                glyphs.append(pdf_content.PageGlyph(
                    text="-", box=(x, base - size, x + advance, base),
                    baseline=(x, base), end=(x + advance, base),
                    angle=0.0, font=_Face(bold), size=size, source=None,
                    mcid=None, stream=None, lang=None, invisible=False,
                    artifact=False, outside=False, order=len(glyphs),
                    vertical=False))
            # The page's folio, as the page routine paints it
            # (PageView._draw_folio): each character at its advance from the
            # folio's left edge, on its baseline, in the body serif -- text
            # the canvas sets, as the export prints it.
            folio = self.pv._page_folio(page)
            if folio is not None:
                serif = self.pv.router.serif
                fx = folio.x_pt
                for k, ch in enumerate(folio.text):
                    advance = serif.measure_pt(ch, folio.size_pt, False, 1.0)
                    if ch.isalnum():
                        text_glyphs.append((ch, fx, folio.baseline_pt))
                    glyphs.append(pdf_content.PageGlyph(
                        text=ch, box=(fx, folio.baseline_pt - folio.size_pt,
                                      fx + advance, folio.baseline_pt),
                        baseline=(fx, folio.baseline_pt),
                        end=(fx + advance, folio.baseline_pt), angle=0.0,
                        font=_Face(False), size=folio.size_pt, source=None,
                        mcid=None, stream=None, lang=None, invisible=False,
                        artifact=False, outside=False, order=len(glyphs),
                        vertical=False))
                    fx += advance
                    if k + 1 < len(folio.text):
                        fx += serif.kern_pt(ch, folio.text[k + 1],
                                            folio.size_pt, False, 1.0)
            pages.append((width, height, glyphs))
            self._page_overflow(index, page, flow, overflow)
        overflow["total_pt"] = round(overflow["total_pt"], 4)
        return {"pages": doc.page_count(),
                "paper": [round(width, 2), round(height, 2)],
                "geometry": geometry(pages), "overflow": overflow}

    def _citation_chars(self, glyph, placed):
        """The characters the citation ``glyph`` placed at ``placed`` prints
        on the canvas: ``[(char, x_pt, baseline_pt, advance_pt, size_pt,
        bold)]`` -- its measured box (``FlowEngine.citation_box``, the box
        the painter reads) set to its placed width, each character in its
        own face and size, lifted as it is lifted; None for a glyph that is
        no resolved citation."""
        from monolith_core.model_atoms import CitationGlyph
        if not isinstance(glyph, CitationGlyph):
            return None
        pv = self.pv
        box = pv.flow.citation_box(glyph, placed.size_pt,
                                   float(pv.viewport_scale))
        if box is None:
            return None
        out = []
        offsets = box.offsets(int(round(placed.width_pt * 65536.0)))
        for char, offset_sp in zip(box.chars, offsets):
            family, bold, shape = char.face
            advance = pv.router.for_text(family, shape).measure_pt(
                char.char, char.size_pt, bold, 1.0)
            _add_painted(out, _painted(char.char, char.paint),
                         placed.x_pt + offset_sp / 65536.0,
                         placed.y_baseline_pt - char.lift_pt, advance,
                         char.size_pt, bold)
        return out

    def _mark_chars(self, marks):
        """The characters of the citation marks ``marks``
        (layout.CitationMark) as the painter paints them
        (``PageView._draw_citation_marks``): ``[(char, x_pt, baseline_pt,
        advance_pt, size_pt, bold)]`` -- each where the justify pass set it,
        on its line's baseline, in its own face and size, lifted as it is
        lifted."""
        pv = self.pv
        out = []
        for mark, char in self._marked(marks):
            family, bold, shape = char.face
            advance = pv.router.for_text(family, shape).measure_pt(
                char.char, char.size_pt, bold, 1.0)
            _add_painted(out, _painted(char.char,
                                       mark.paint if mark.paint is not None
                                       else char.paint),
                         mark.x_pt, mark.baseline_pt - char.lift_pt, advance,
                         char.size_pt, bold)
        return out

    def _marked(self, marks):
        """``[(mark, char)]``: each of ``marks`` the painter draws -- its
        citation's box (``FlowEngine.citation_box``) holding its character
        -- with that character, in order."""
        pv = self.pv
        boxes = {}
        out = []
        for mark in marks:
            key = (id(mark.glyph), mark.size_pt)
            if key not in boxes:
                boxes[key] = pv.flow.citation_box(
                    mark.glyph, mark.size_pt, float(pv.viewport_scale))
            box = boxes[key]
            if box is None or not 0 <= mark.index < len(box.chars):
                continue
            out.append((mark, box.chars[mark.index]))
        return out

    def _page_overflow(self, index, page, flow, overflow):
        """Run the page's content routine with a painter that records every
        string drawn, and add to ``overflow`` each string of several
        characters drawn for one placed glyph whose painted advance passes
        the width placed for it by more than OVERFLOW_MIN_PT -- and each
        citation whose characters (the strings the page view's own
        ``_draw_citation`` drew for it) reach past the width placed for it
        by more than that."""
        from PySide6.QtGui import QFontMetricsF, QImage, QPainter
        pv = self.pv
        vs = float(pv.viewport_scale)
        offset = float(pv.page_offset_x_px)
        drawn = []

        class _Recording(QPainter):
            def drawText(self_, *args):
                if len(args) == 2 and isinstance(args[1], str):
                    point = args[0]
                    drawn.append((point.x(), point.y(), args[1],
                                  QFontMetricsF(self_.font())
                                  .horizontalAdvance(args[1])))
                return super(_Recording, self_).drawText(*args)

        width_pt, height_pt = self.window.document.page_size_pt()
        image = QImage(int(math.ceil(width_pt * vs + offset)) + 8,
                       int(math.ceil(height_pt * vs)) + 8,
                       QImage.Format_ARGB32)
        image.fill(0)
        painter = _Recording(image)
        citations = []
        mark_draws = []
        own_routine = pv._draw_citation
        own_marks = pv._draw_citation_marks

        def draw_citation(p, glyph, x_pt, baseline_pt, width_pt, size_pt,
                          y0_px):
            start = len(drawn)
            own_routine(p, glyph, x_pt, baseline_pt, width_pt, size_pt,
                        y0_px)
            citations.append((x_pt, width_pt, start, len(drawn)))

        def draw_citation_marks(p, marks, y0_px):
            start = len(drawn)
            own_marks(p, marks, y0_px)
            mark_draws.append((marks, start, len(drawn)))

        pv._draw_citation = draw_citation
        pv._draw_citation_marks = draw_citation_marks
        try:
            pv._draw_page_content(painter, flow, page.glyphs, 0.0, page)
        finally:
            del pv._draw_citation
            del pv._draw_citation_marks
            painter.end()
        cited = set()
        # A citation the justify pass set character by character: on each
        # line it stands on, how far right of the place the pass set each
        # character the painter drew it (one string per character, in the
        # marks' order).
        for marks, start, end in mark_draws:
            cited.update(range(start, end))
            worst = {}
            for (mark, _char), (x_px, _y, text, _a) in zip(
                    self._marked(marks), drawn[start:end]):
                key = (id(mark.glyph), mark.line)
                over = (x_px - offset) / vs - mark.x_pt
                held = worst.get(key)
                if held is None or over > held[0]:
                    worst[key] = (over, held[1] + text if held else text)
                else:
                    worst[key] = (held[0], held[1] + text)
            for over, text in worst.values():
                overflow["assessed"] += 1
                if over > OVERFLOW_MIN_PT:
                    overflow["items"].append([index + 1, text,
                                              round(over, 3)])
                    overflow["total_pt"] += over
        for x_pt, width_pt, start, end in citations:
            if start == end:
                continue
            cited.update(range(start, end))
            right_px = max(x + advance for x, _y, _text, advance
                           in drawn[start:end])
            overflow["assessed"] += 1
            over = (right_px - offset) / vs - (x_pt + width_pt)
            if over > OVERFLOW_MIN_PT:
                overflow["items"].append([
                    index + 1,
                    "".join(text for _x, _y, text, _a in drawn[start:end]),
                    round(over, 3)])
                overflow["total_pt"] += over
        by_x = {}
        for placed in flow.placed:
            if placed is not None:
                by_x.setdefault(round(placed.x_pt * vs + offset, 2),
                                []).append(placed)
        for k, (x_px, y_px, text, advance_px) in enumerate(drawn):
            if len(text) < 2 or k in cited:
                continue
            candidates = by_x.get(round(x_px, 2))
            if not candidates:
                continue
            placed = min(candidates,
                         key=lambda p: abs(p.y_baseline_pt * vs - y_px))
            overflow["assessed"] += 1
            over = advance_px / vs - placed.width_pt
            if over > OVERFLOW_MIN_PT:
                overflow["items"].append([index + 1, text, round(over, 3)])
                overflow["total_pt"] += over

    def export(self):
        """EXPORT_PDF to the profile's file; its outcome and measurements."""
        if os.path.exists(self.export_path):
            os.remove(self.export_path)
        self.settle("the canvas before the export")
        command = self.window.registry.get("EXPORT_PDF")
        state = {"started": False}

        def running():
            # The production registry deliberately keeps EXPORT_PDF lazy.  Its
            # placeholder constructs ``_delegate`` on dispatch; the lifecycle
            # state belongs to that delegate, not to the placeholder.  Read it
            # only after unwrapping, and tolerate the instant before dispatch
            # when no delegate exists yet.
            return _export_command_running(command)

        def ended():
            if running():
                state["started"] = True
                return False
            return ((state["started"] or os.path.exists(self.export_path))
                    and self.at_rest())

        outcome = self.window.registry.dispatch("EXPORT_PDF")
        dispatched = [bool(outcome.ok), getattr(outcome, "reason", None)]
        if not self.until(ended, EXPORT_TIMEOUT_S):
            self.faults.append("the export did not end")
            return {"ok": False, "dispatch": dispatched, "pages": None,
                    "words": {}}
        result = {"ok": False, "dispatch": dispatched, "pages": None,
                  "words": {}}
        if not os.path.exists(self.export_path):
            return result
        with open(self.export_path, "rb") as fh:
            data = fh.read()
        shutil.copyfile(self.export_path, os.path.join(self.args.out,
                                                        "export.pdf"))
        try:
            pages = read_pdf(data)
            measured = measure_pages(pages)
        except Exception as exc:
            self.faults.append("the exported PDF cannot be read: %s" % exc)
            return result
        result.update(ok=True, pages=measured["pages"],
                      paper=measured["paper"], words=measured["words"],
                      placement=placement(self.canvas_text, pages),
                      pdf_sha256=hashlib.sha256(data).hexdigest())
        return result


def _export_command_running(command):
    """Whether a direct or lazy registry export command still owns work."""
    active = getattr(command, "_delegate", command)
    if active is None:
        return False
    return bool(getattr(active, "_export_active", False)
                or getattr(active, "_tex_build", None) is not None)


def worker_main(args):
    """Run one document (``--worker``) and write its result; never raises --
    a failure is a fault in the result."""
    worker = None
    result = {"document": args.worker, "measure_version": MEASURE_VERSION,
              "faults": []}
    try:
        worker = Worker(args)
        result = worker.result
        worker.run()
    except BaseException as exc:
        result["faults"].append("the worker failed: %s: %s"
                                % (type(exc).__name__, exc))
        traceback.print_exc()
    try:
        _write_json(args.result, result)
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)


# ===========================================================================
# The driver
# ===========================================================================

_PROFILE_VARIABLES = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                      "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
                      "XDG_DATA_HOME")


def _profile_env(profile, offscreen):
    """The environment of a worker: the user's own, with every location the
    application reads or writes user data in pointed into ``profile``, and
    no feature overrides."""
    env = dict(os.environ)
    for name in _PROFILE_VARIABLES:
        env[name] = os.path.join(profile, name.lower())
        os.makedirs(env[name], exist_ok=True)
    env.pop("MONOLITH_FEATURES", None)
    env.pop("PYTHONPATH", None)
    if offscreen:
        env["QT_QPA_PLATFORM"] = "offscreen"
    return env


def run_document(tree, root, name, out, offscreen):
    """Run document ``name`` of the corpus at ``root`` on the tree ``tree``
    in a worker process; its result (a fault in it when the worker wrote
    none)."""
    # Workers run with ``cwd=tree``.  A planted-fault tree is a temporary copy,
    # so a caller-supplied relative evidence path would otherwise resolve in
    # that throwaway tree: the worker could neither return ``result.json`` to
    # the driver nor copy its export into the driver's evidence directory.
    # Resolve it once in the driver before crossing the process boundary.
    out = os.path.abspath(out)
    folder = os.path.join(out, name)
    os.makedirs(folder, exist_ok=True)
    profile = tempfile.mkdtemp(prefix="monolith-latex-gate-")
    result_path = os.path.join(folder, "result.json")
    cmd = [sys.executable, "-m", "monolith_qt.fidelity_latex_canvas_gate",
           "--worker", name, "--source", os.path.join(corpus_dir(root), name),
           "--tree", tree, "--result", result_path, "--profile", profile,
           "--out", folder]
    if offscreen:
        cmd.append("--offscreen")
    try:
        try:
            proc = subprocess.run(
                cmd, cwd=tree, env=_profile_env(profile, offscreen),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=WORKER_TIMEOUT_S)
            log = proc.stdout.decode("utf-8", "replace")
            code = proc.returncode
        except subprocess.TimeoutExpired as exc:
            log = (exc.stdout or b"").decode("utf-8", "replace")
            code = "timeout after %ds" % WORKER_TIMEOUT_S
        with open(os.path.join(folder, "worker.log"), "w",
                  encoding="utf-8") as fh:
            fh.write(log)
        try:
            return _read_json(result_path)
        except (OSError, ValueError):
            return {"document": name, "measure_version": MEASURE_VERSION,
                    "faults": ["the worker wrote no result (exit %s); see %s"
                               % (code, os.path.join(folder, "worker.log"))]}
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def _fmt(value, digits=2):
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "NO"
    if isinstance(value, float):
        return "%.*f" % (digits, value)
    return str(value)


def report_document(name, result, reference, checks, missing, verdict):
    """Print one document's measurements against its reference."""
    canvas = result.get("canvas") or {}
    export = result.get("export") or {}
    shape = canvas.get("geometry") or {}
    ref = reference["geometry"]
    print("%s  %s" % (name, verdict))
    place = export.get("placement") or {}
    print("  export %s | pages ref %s canvas %s export %s | coverage %s%% | "
          "in place %s%% of %s (offsets %s)"
          % (_fmt(checks["export_ok"]), reference["pages"],
             _fmt(canvas.get("pages")), _fmt(export.get("pages")),
             _fmt(checks["coverage"] * 100.0, 1),
             _fmt(checks["placement"] * 100.0, 1), place.get("glyphs", 0),
             ", ".join("%+.2f/%+.2f x%d" % (dx, dy, n)
                       for dx, dy, n in place.get("offsets", [])) or "-"))
    print("  size ref %s canvas %s | leading ref %s canvas %s | margins ref "
          "%s canvas %s | paper ref %s canvas %s"
          % (_fmt(ref.get("body_size")), _fmt(shape.get("body_size")),
             _fmt(ref.get("leading")), _fmt(shape.get("leading")),
             ref.get("margins"), shape.get("margins"),
             reference.get("paper"), canvas.get("paper")))
    print("  alignment distance %s (ref %s | canvas %s)"
          % (_fmt(checks["align_distance"], 3),
             _profile_text(ref.get("profile")),
             _profile_text(shape.get("profile"))))
    over = (canvas.get("overflow") or {}).get("items") or []
    print("  overflow %s pt%s | faults %d"
          % (_fmt(checks["overflow_pt"]),
             (" (" + ", ".join("%s %.2f" % (t, v) for _p, t, v in over[:6])
              + ")") if over else "", checks["faults"]))
    if missing:
        print("  missing: " + ", ".join("%s%s" % (w, "" if c == 1 else
                                                  " x%d" % c)
                                        for w, c in missing))
    for fault in result.get("faults", [])[:8]:
        print("  fault: %s" % fault)


def _profile_text(profile):
    if not profile:
        return "-"
    return " ".join("%s %.2f" % (k, profile.get(k, 0.0)) for k in
                    ALIGN_CLASSES if profile.get(k))


def run_gate(tree, root, names, out, offscreen, baseline, quiet=False):
    """Run ``names`` on ``tree`` against their references and ``baseline``
    (None: measure only); ``(rows, failed)`` -- each row ``{"checks",
    "missing", "regressions", "improvements"}`` -- and whether any document
    regressed, faulted or has no baseline."""
    manifest = {entry["name"]: entry for entry in load_manifest(root)}
    rows = {}
    failed = False
    for name in names:
        reference = load_reference(root, name)
        result = run_document(tree, root, name, out, offscreen)
        checks, missing = checks_of(result, reference,
                                    manifest[name].get("allowed", {}))
        row = {"checks": checks, "missing": missing, "regressions": [],
               "improvements": [],
               "evidence": {
                   "export_pdf_sha256":
                       (result.get("export") or {}).get("pdf_sha256"),
                   "export_pdf_path": os.path.join(
                       os.path.abspath(out), name, "export.pdf")}}
        if baseline is not None:
            if name not in baseline:
                verdict = "NO BASELINE"
                failed = True
            else:
                row["regressions"], row["improvements"] = compare(
                    checks, baseline[name]["checks"])
                if row["regressions"]:
                    failed = True
                    verdict = "REGRESSION: " + ", ".join(row["regressions"])
                else:
                    verdict = "PASS"
                if row["improvements"]:
                    verdict += " (improved: %s)" % ", ".join(
                        row["improvements"])
        else:
            verdict = "MEASURED"
        if not quiet:
            report_document(name, result, reference, checks, missing, verdict)
        rows[name] = row
    return rows, failed


# ===========================================================================
# Recording
# ===========================================================================

def record_reference(root, names):
    """Build each document with the shipped confined reference build, for the
    engine the import's dependency inventory records, and write its
    measurements to its ``reference.json``. Returns whether every one
    recorded."""
    from monolith_core import import_pipeline, latex_build, latex_project
    from monolith_core.import_limits import DEFAULT_IMPORT_LIMITS
    manifest = {entry["name"]: entry for entry in load_manifest(root)}
    corpus_digest = corpus_sha256(root)
    ok = True
    for name in names:
        folder = os.path.join(corpus_dir(root), name)
        work = tempfile.mkdtemp(prefix="monolith-latex-reference-")
        try:
            package = os.path.join(work, "project.zip")
            latex_project.build_package(folder, package,
                                        root_file=os.path.join(folder,
                                                               ROOT_FILE))
            inventory = import_pipeline.source_dependency_inventory(
                package, adapter="latex", options={},
                limits=DEFAULT_IMPORT_LIMITS, cancelled=lambda: False)
            if inventory is None:
                print("%s: the dependency inventory could not be read" % name)
                ok = False
                continue
            evidence, pdf, _aux = \
                latex_build.run_reference_build_with_artifacts(
                    package, engine=inventory.engine)
            if pdf is None:
                print("%s: the reference build did not succeed: %s %s"
                      % (name, evidence.status, evidence.detail))
                ok = False
                continue
            measured = measure_pdf(pdf)
            _write_bytes(os.path.join(folder, REFERENCE_PDF_NAME), pdf)
            _write_json(os.path.join(folder, REFERENCE_NAME), {
                "measure_version": MEASURE_VERSION, "document": name,
                "corpus_sha256": corpus_digest,
                "sources": manifest[name]["sources"],
                "engine": evidence.engine,
                "engine_version": evidence.engine_version,
                "pdf_sha256": evidence.pdf_sha256,
                "pages": measured["pages"], "paper": measured["paper"],
                "words": measured["words"],
                "geometry": measured["geometry"]})
            print("%s: %s, %d page(s), %d words"
                  % (name, evidence.engine, measured["pages"],
                     sum(measured["words"].values())))
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return ok


def _tree_source_sha256(root):
    """Canonical digest of the two Python package trees being measured."""
    digest = hashlib.sha256()
    for package in ("monolith_core", "monolith_qt"):
        base = os.path.join(root, package)
        for current, directories, files in os.walk(base):
            directories[:] = sorted(directory for directory in directories
                                    if directory != "__pycache__")
            for filename in sorted(files):
                if not filename.endswith(".py"):
                    continue
                path = os.path.join(current, filename)
                relative = os.path.relpath(path, root).replace(os.sep, "/")
                with open(path, "rb") as fh:
                    data = fh.read()
                digest.update(relative.encode("utf-8"))
                digest.update(b"\0")
                digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def _recording_environment():
    """Non-secret runtime identity sufficient to reproduce a local baseline."""
    import PySide6
    return {
        "machine": platform.machine(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "pyside": PySide6.__version__,
    }


def record_baseline(root, rows, previous, recorded_tree_sha256=None):
    """Write ``rows`` (every corpus document's) as the baseline, and print how
    each document's checks moved from ``previous`` (None when none was
    recorded)."""
    pdfs = {}
    for name, row in sorted(rows.items()):
        path = row["evidence"]["export_pdf_path"]
        try:
            with open(path, "rb") as fh:
                pdfs[name] = fh.read()
        except OSError as exc:
            raise CorpusError("%s: its exported baseline PDF cannot be read "
                              "(%s)" % (name, exc))
        observed = hashlib.sha256(pdfs[name]).hexdigest()
        if observed != row["evidence"]["export_pdf_sha256"]:
            raise CorpusError("%s: its exported baseline PDF changed before "
                              "recording" % name)
    documents = {name: {
                     "checks": row["checks"],
                     "export_pdf_sha256":
                         row["evidence"]["export_pdf_sha256"]}
                 for name, row in sorted(rows.items())}
    for name, pdf in pdfs.items():
        _write_bytes(os.path.join(corpus_dir(root), name, BASELINE_PDF_NAME),
                     pdf)
    _write_json(os.path.join(corpus_dir(root), BASELINE_NAME),
                {"measure_version": MEASURE_VERSION,
                 "corpus_sha256": corpus_sha256(root),
                 "recorded_tree_sha256": (recorded_tree_sha256
                                            or _tree_source_sha256(root)),
                 "environment": _recording_environment(),
                 "documents": documents})
    if previous is None:
        print("baseline recorded: %d documents" % len(documents))
        return
    print("baseline recorded; against the previous baseline:")
    for name, row in sorted(rows.items()):
        if name not in previous:
            print("  %s: new" % name)
            continue
        worse, better = compare(row["checks"], previous[name]["checks"])
        if worse or better:
            print("  %s: better %s; worse %s"
                  % (name, ", ".join(better) or "-", ", ".join(worse) or "-"))


# ===========================================================================
# Proving detection
# ===========================================================================

def _copy_tree(tree, target):
    """Copy ``tree``'s two packages into ``target``, bytecode left out."""
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    for package in ("monolith_core", "monolith_qt"):
        shutil.copytree(os.path.join(tree, package),
                        os.path.join(target, package), ignore=ignore)


def _copy_stable_tree(tree, target, attempts=3):
    """Copy one byte-stable package snapshot, or refuse a moving tree."""
    for _attempt in range(attempts):
        before = _tree_source_sha256(tree)
        for package in ("monolith_core", "monolith_qt"):
            copied = os.path.join(target, package)
            if os.path.isdir(copied):
                shutil.rmtree(copied)
        _copy_tree(tree, target)
        after = _tree_source_sha256(tree)
        snapshot = _tree_source_sha256(target)
        if before == after == snapshot:
            return snapshot
    raise CorpusError("the source tree changed while the mutation-proof "
                      "snapshot was being copied")


def _source_text(path):
    """``(LF-normalised text, original newline)`` for a Python source file."""
    with open(path, encoding="utf-8", newline="") as fh:
        raw = fh.read()
    newline = "\r\n" if "\r\n" in raw else ("\r" if "\r" in raw else "\n")
    return raw.replace("\r\n", "\n").replace("\r", "\n"), newline


def _preflight_faults(tree):
    """Refuse stale or ambiguous planted-fault anchors before any GUI run."""
    problems = []
    for label, relative, old, _new, _names, _check in FAULTS:
        path = os.path.join(tree, relative)
        try:
            source, _newline = _source_text(path)
        except OSError as exc:
            problems.append("%s: %s cannot be read (%s)" %
                            (label, relative, exc))
            continue
        count = source.count(old)
        if count != 1:
            problems.append("%s: %s anchor occurs %d times (expected 1)" %
                            (label, relative, count))
    if problems:
        raise CorpusError("planted-fault preflight failed:\n  "
                          + "\n  ".join(problems))


def _plant(target, relative, old, new):
    """Replace ``old`` by ``new`` in the file ``relative`` of the tree at
    ``target``, where ``old`` occurs exactly once; the file must still
    compile."""
    path = os.path.join(target, relative)
    text, newline = _source_text(path)
    found = text.count(old)
    if found != 1:
        raise RuntimeError("%s: the planted text occurs %d times, not once"
                           % (relative, found))
    text = text.replace(old, new)
    compile(text, path, "exec")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text.replace("\n", newline))


def _mutation_caught(rows, names, check):
    """Whether ``check`` regressed in a fault-free, measured mutant result."""
    return any(
        check in rows[name]["regressions"]
        and rows[name]["checks"].get(check) is not None
        and rows[name]["checks"].get("faults") == 0
        for name in names)


def prove_detection(tree, root, out, offscreen, baseline):
    """Prove all mutations against one immutable snapshot of both packages."""
    frozen = tempfile.mkdtemp(prefix="monolith-latex-proof-tree-")
    try:
        _copy_stable_tree(tree, frozen)
        return _prove_detection_snapshot(frozen, root, out, offscreen,
                                         baseline)
    finally:
        shutil.rmtree(frozen, ignore_errors=True)


def _prove_detection_snapshot(tree, root, out, offscreen, baseline):
    """Run a clean control and every planted fault on ``tree``."""
    _preflight_faults(tree)
    out = os.path.abspath(out)
    os.makedirs(out, exist_ok=True)
    proof = {
        "corpus_sha256": corpus_sha256(root),
        "faults": [],
        "measure_version": MEASURE_VERSION,
        "tree_sha256": _tree_source_sha256(tree),
    }
    targets = sorted({name for fault in FAULTS for name in fault[4]})
    absent = [name for name in targets if name not in baseline]
    if absent:
        raise CorpusError("the baseline does not hold %s" % ", ".join(absent))
    print("control: %s on the frozen tree" % ", ".join(targets))
    control, failed = run_gate(tree, root, targets,
                               os.path.join(out, "control"), offscreen,
                               baseline, quiet=True)
    clean = not failed
    proof["control"] = {
        name: {"checks": row["checks"],
               "regressions": row["regressions"]}
        for name, row in sorted(control.items())}
    proof["control_clean"] = clean
    for name in targets:
        row = control[name]
        print("  %s: %s" % (name, "PASS" if not row["regressions"] else
                            "REGRESSION " + ", ".join(row["regressions"])))
    caught_all = True
    for index, (label, relative, old, new, names, check) in enumerate(FAULTS):
        planted = tempfile.mkdtemp(prefix="monolith-latex-fault-")
        try:
            _copy_tree(tree, planted)
            _plant(planted, relative, old, new)
            rows, _failed = run_gate(
                planted, root, names,
                os.path.join(out, "fault%d" % (index + 1)), offscreen,
                baseline, quiet=True)
        finally:
            shutil.rmtree(planted, ignore_errors=True)
        # A worker crash, timeout or harness/path failure makes many metrics
        # unknown and ``compare`` correctly calls that a regression.  It does
        # not, however, prove this specific planted defect was measured.  A
        # mutation is killed only by a fault-free result whose named metric is
        # present and actually regressed.
        caught = _mutation_caught(rows, names, check)
        caught_all = caught_all and caught
        proof["faults"].append({
            "caught": caught,
            "label": label,
            "metric": check,
            "observed": {
                name: {"faults": rows[name]["checks"].get("faults"),
                       "regressions": rows[name]["regressions"],
                       "value": rows[name]["checks"].get(check)}
                for name in names},
            "targets": list(names),
        })
        for name in names:
            row = rows[name]
            print("fault %-20s %s: %s -- %s %s -> %s"
                  % (label, name, "CAUGHT" if caught else "MISSED",
                     check, _fmt(baseline[name]["checks"].get(check), 3),
                     _fmt(row["checks"].get(check), 3)))
            others = [r for r in row["regressions"] if r != check]
            if others:
                print("  also regressed: %s" % ", ".join(others))
    print("prove-detection: control %s; %s"
          % ("clean" if clean else "NOT CLEAN",
             "every fault caught" if caught_all else "A FAULT WAS MISSED"))
    proof["passed"] = clean and caught_all
    _write_json(os.path.join(out, "proof.json"), proof)
    return clean and caught_all


# ===========================================================================
# Entry
# ===========================================================================

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m monolith_qt.fidelity_latex_canvas_gate",
        description="The LaTeX import fidelity gate (see the module "
                    "docstring).")
    parser.add_argument("--only", nargs="+", metavar="NAME",
                        help="run only these corpus documents")
    parser.add_argument("--out", help="the evidence folder")
    parser.add_argument("--offscreen", action="store_true",
                        help="run the windows on Qt's offscreen platform")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record-reference", action="store_true",
                      help="record the documents' reference measurements")
    mode.add_argument("--record-baseline", action="store_true",
                      help="run every document and record the baseline")
    mode.add_argument("--prove-detection", action="store_true",
                      help="prove each planted fault is caught")
    parser.add_argument("--worker", help=argparse.SUPPRESS)
    parser.add_argument("--source", help=argparse.SUPPRESS)
    parser.add_argument("--tree", help=argparse.SUPPRESS)
    parser.add_argument("--result", help=argparse.SUPPRESS)
    parser.add_argument("--profile", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        worker_main(args)
        return 0
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    root = tree_root()
    try:
        names = [entry["name"] for entry in load_manifest(root)]
        if args.only:
            unknown = [n for n in args.only if n not in names]
            if unknown:
                raise CorpusError("not in the corpus: %s"
                                  % ", ".join(unknown))
            names = [n for n in names if n in args.only]
        if args.record_reference:
            return 0 if record_reference(root, names) else 1
        out = os.path.abspath(
            args.out or tempfile.mkdtemp(prefix="monolith-latex-gate-out-"))
        os.makedirs(out, exist_ok=True)
        print("evidence: %s" % out)
        if args.record_baseline:
            if args.only:
                raise CorpusError("the baseline is recorded for the whole "
                                  "corpus; --only does not apply")
            try:
                previous = load_baseline(root)
            except CorpusError:
                previous = None
            tree_before = _tree_source_sha256(root)
            rows, _failed = run_gate(root, root, names, out, args.offscreen,
                                     previous)
            tree_after = _tree_source_sha256(root)
            if tree_after != tree_before:
                print("baseline NOT recorded; source tree changed while the "
                      "measurement was running")
                return 1
            faulted = [n for n, row in rows.items() if row["checks"]["faults"]]
            if faulted:
                print("baseline NOT recorded; faults in: %s"
                      % ", ".join(faulted))
                return 1
            unusable = [n for n, row in rows.items()
                        if not row["checks"].get("export_ok")]
            if unusable:
                print("baseline NOT recorded; unreadable export in: %s"
                      % ", ".join(unusable))
                return 1
            record_baseline(root, rows, previous, tree_before)
            return 0
        baseline = load_baseline(root)
        if args.prove_detection:
            return 0 if prove_detection(root, root, out, args.offscreen,
                                        baseline) else 1
        rows, failed = run_gate(root, root, names, out, args.offscreen,
                                baseline)
        regressed = [n for n, row in rows.items() if row["regressions"]]
        print("%d document(s): %s" % (
            len(rows), "no regression" if not failed else
            "REGRESSION in %s" % (", ".join(regressed) or
                                  "the baseline's coverage")))
        return 1 if failed else 0
    except CorpusError as exc:
        print("fidelity_latex_canvas_gate: %s" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
