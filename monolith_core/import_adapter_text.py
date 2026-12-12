"""monolith_core.import_adapter_text -- plain text files.

A plain text file is lines of text and nothing else, so what it means as a
document is a choice, offered as options and reported:

* ``encoding`` -- the bytes decoded by ``text_decoding``'s rule (a byte
  order mark, else UTF-8, else Windows-1252, reported), or the encoding the
  reader chooses;
* ``paragraphs`` -- ``"blank_lines"`` (the default: a paragraph is a run of
  lines, and a line holding only spaces or tabs separates two) or
  ``"lines"`` (every line is a paragraph, an empty line an empty one);
* ``line_breaks`` -- within a paragraph of several lines, ``"joined"`` (the
  default: a wrapped line's break, with the spaces and tabs around it, is
  one space -- reported) or ``"kept"`` (a line break).

Every line ending (CR LF, LF, a lone CR) ends a line; more than one kind in
a file is reported. The text of each line is kept exactly, but for a form
feed, which in a text file begins a new page: it becomes a page break.

Recognition: a text file has no signature of its own, so its extension
names it -- ``.txt`` or ``.text`` with text content; a file with no
extension at all (a README) only when its content is UTF-8 or begins with a
byte order mark. A file whose extension names some other format is not
claimed.

Qt-free; runs only inside the supervised import worker.
"""

import os
import re

from .import_adapter import ImportAdapter
from .import_ir import IRNode, ImportIR
from .import_limits import ImportLimitError
from .import_report import ImportDiagnostic, SourceSpan
from .text_decoding import (
    ENCODINGS,
    decode_text,
    decoding_findings,
    text_signature,
)

TEXT_FORMAT = "text/plain"
TEXT_EXTENSIONS = (".txt", ".text")
PARAGRAPH_CHOICES = ("blank_lines", "lines")
LINE_BREAK_CHOICES = ("joined", "kept")

_LINE_ENDING = re.compile(r"\r\n|\n|\r")
_BLANK = re.compile(r"[ \t]*\Z")


def _extension(filename):
    return os.path.splitext(filename or "")[1].lower()


class _Converter:
    """One text file's lines converted to IR paragraphs."""

    def __init__(self, decoded, part, options, limits):
        self.decoded = decoded
        self.part = part
        self.paragraphs = options["paragraphs"]
        self.line_breaks = options["line_breaks"]
        self.limits = limits
        self.diagnostics = []
        self._ids = 0
        text = decoded.text
        self.lines = []
        start = 0
        for match in _LINE_ENDING.finditer(text):
            self.lines.append((start, match.start()))
            start = match.end()
        if start < len(text) or not self.lines:
            self.lines.append((start, len(text)))
        self.text = text

    def new_id(self, prefix):
        self._ids += 1
        return "%s%d" % (prefix, self._ids)

    def location(self, first, last=None):
        """The span of lines ``first`` through ``last`` (0-based)."""
        last = first if last is None else last
        return SourceSpan(part=self.part, start=self.lines[first][0],
                          end=self.lines[last][1], unit="char",
                          line=first + 1)

    def diag(self, code, severity="warning", **params):
        """Record a diagnostic. Past the diagnostics budget the import is
        refused (``ImportLimitError``), as the mapper refuses: a report is
        never silently cut short."""
        self.diagnostics.append(ImportDiagnostic(
            code=code, severity=severity, params=params or None))
        if len(self.diagnostics) > self.limits.max_diagnostics:
            raise ImportLimitError("diagnostics", len(self.diagnostics),
                                   self.limits.max_diagnostics)

    def runs(self, text, location):
        """The inline nodes of ``text``: its spans, a page break wherever it
        holds a form feed."""
        nodes = []
        for index, piece in enumerate(text.split("\x0c")):
            if index:
                nodes.append(IRNode(node_id=self.new_id("br"), kind="break",
                                    location=location,
                                    attrs={"kind": "page"}))
            if piece:
                nodes.append(IRNode(node_id=self.new_id("r"), kind="span",
                                    location=location, attrs={"text": piece}))
        return nodes

    def line_text(self, index):
        start, end = self.lines[index]
        return self.text[start:end]

    def run(self):
        for code, severity, params in decoding_findings(self.decoded):
            self.diag(code, severity=severity, **params)
        if self.paragraphs == "lines":
            blocks = [self.paragraph(index, index)
                      for index in range(len(self.lines))]
        else:
            blocks = []
            first = None
            for index in range(len(self.lines)):
                if _BLANK.match(self.line_text(index)):
                    if first is not None:
                        blocks.append(self.paragraph(first, index - 1))
                        first = None
                elif first is None:
                    first = index
            if first is not None:
                blocks.append(self.paragraph(first, len(self.lines) - 1))
        joined = sum(1 for block in blocks
                     if block.disposition == "normalized")
        if joined:
            self.diag("text.lines_joined", severity="info", paragraphs=joined)
        section = IRNode(node_id=self.new_id("s"), kind="section",
                         children=tuple(blocks))
        return IRNode(node_id="doc", kind="document", children=(section,))

    def paragraph(self, first, last):
        """The paragraph of lines ``first`` through ``last``."""
        location = self.location(first, last)
        if first == last:
            return IRNode(node_id=self.new_id("p"), kind="paragraph",
                          location=location, children=tuple(self.runs(
                              self.line_text(first), location)))
        if self.line_breaks == "kept":
            children = []
            for index in range(first, last + 1):
                if index > first:
                    children.append(IRNode(
                        node_id=self.new_id("br"), kind="break",
                        location=self.location(index),
                        attrs={"kind": "line"}))
                children.extend(self.runs(self.line_text(index),
                                          self.location(index)))
            return IRNode(node_id=self.new_id("p"), kind="paragraph",
                          location=location, children=tuple(children))
        parts = [self.line_text(first).rstrip(" \t")]
        for index in range(first + 1, last):
            parts.append(self.line_text(index).strip(" \t"))
        parts.append(self.line_text(last).lstrip(" \t"))
        text = " ".join(parts)
        return IRNode(node_id=self.new_id("p"), kind="paragraph",
                      disposition="normalized", location=location,
                      children=tuple(self.runs(text, location)))


class TextAdapter(ImportAdapter):
    """Plain text files (see the module documentation for what their lines
    become, and how they are recognized)."""

    NAME = "text"
    VERSION = 1
    FORMATS = (TEXT_FORMAT,)
    EXTENSIONS = TEXT_EXTENSIONS
    OPTIONS = {"encoding": ENCODINGS, "paragraphs": PARAGRAPH_CHOICES,
               "line_breaks": LINE_BREAK_CHOICES}

    def probe(self, header, filename, path, limits):
        signature = text_signature(header)
        if signature is None:
            return None
        extension = _extension(filename)
        if extension in self.EXTENSIONS:
            return self.probe_result(TEXT_FORMAT, 0.9)
        if extension == "" and signature in ("utf-8", "bom"):
            return self.probe_result(TEXT_FORMAT, 0.1)
        return None

    def parse(self, stream, *, source_sha256, source_bytes, filename, options,
              limits, cancelled):
        resolved = self.resolve_options(options)
        decoded = decode_text(stream.read(), resolved["encoding"])
        part = os.path.basename(filename or "") or "document.txt"
        converter = _Converter(decoded, part, resolved, limits)
        root = converter.run()
        return ImportIR(adapter=self.NAME, adapter_version=self.VERSION,
                        source_sha256=source_sha256,
                        source_format=TEXT_FORMAT,
                        source_bytes=source_bytes, root=root,
                        diagnostics=tuple(converter.diagnostics),
                        limits=limits)
