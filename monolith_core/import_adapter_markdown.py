"""monolith_core.import_adapter_markdown -- Markdown files.

The source is read in the grammar profile ``markdown_reader.PROFILE``
(CommonMark 0.31.2 with the GitHub Flavored Markdown extensions, footnotes,
TeX math and YAML front matter; ``PROFILE_GRAMMAR`` states it), which the
import report names. Its bytes are decoded by ``text_decoding`` -- the one
rule every text format follows, the encoding a reader may choose instead
(the ``encoding`` option) -- and the decision is reported.

Every construct becomes the IR node the format-neutral model has for it:

* blocks: paragraphs; headings (level 1-6); quotations (block quotes);
  code blocks (the info string's first word is the ``language``; more words
  are reported); lists -- an ordered item carries the label its source
  displays (``marker``: "3." or "3)", numbered from the list's start, which
  may be 0), a task item the ballot box it displays (``marker`` U+2610, or
  U+2611 when checked, reported); tables (the header row, then the body;
  each cell one paragraph, aligned as its column);
* inline: text (a soft line break is a space, as the grammar renders it);
  emphasis (``italic``), strong emphasis (``bold``), strikethrough
  (``strike``); hard line breaks; links and autolinks (``hyperlink``; a
  title is reported); code spans (their text; the typewriter face is not
  kept, reported); TeX math (``equation``, syntax "latex", its source
  exactly -- read into Monolith's own math by the mapper, which reports,
  with the whole source, math it cannot read: a Markdown file is no LaTeX
  source package, so there is no document context to compile such math in
  as a kept block);
  footnotes (the first reference carries its definition's blocks; a later
  reference to the same note is its number, superscript, reported);
* front matter: ``title``, ``author`` and ``lang`` / ``language`` given as
  plain scalars are the document's metadata; anything else it holds keeps
  the whole block as its source (``raw_block``, syntax "yaml"), reported;
* kept as their source, reported, never interpreted: raw HTML (syntax
  "html"), thematic breaks (the model has none; syntax "markdown"), images
  (syntax "markdown": a Markdown image names an address, which an import
  never fetches -- the address and alt text are in the diagnostic).

What the grammar itself leaves out is reported too: a footnote definition
nothing references (or a second definition of a label), a reference to a
label nothing defines (it stays as its text).

Nesting is bounded by the IR's nesting budget, measured as the tree is
converted, so no source can exhaust the interpreter's recursion limit.

Qt-free; runs only inside the supervised import worker.
"""

import os
import re

from .import_adapter import ImportAdapter
from .import_ir import IRNode, ImportIR
from .import_limits import ImportLimitError
from .import_report import ImportDiagnostic, SourceSpan
from .markdown_reader import PROFILE, PROFILE_GRAMMAR, parse_markdown
from .text_decoding import (
    ENCODINGS,
    decode_text,
    decoding_findings,
    text_signature,
)

MARKDOWN_FORMAT = "text/markdown"
MARKDOWN_EXTENSIONS = (".md", ".markdown", ".mdown", ".mkd", ".mkdn",
                       ".mdwn", ".mdtxt", ".mdtext")

# What a task list item displays: a ballot box, checked or not.
BALLOT_BOX = "\u2610"
BALLOT_BOX_CHECKED = "\u2611"

# Front matter keys that are the document's metadata, and the IR attribute
# each fills.
_METADATA_KEYS = {"title": "title", "author": "author", "lang": "language",
                  "language": "language"}
_FRONT_MATTER_FIELD = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*):(?:[ \t]+(.*))?$")
# Characters that begin a YAML value other than a plain scalar.
_YAML_INDICATORS = "[{|>&*!%@`-?:,"
_LINE_ENDING = re.compile(r"\r\n|\n|\r")


def _yaml_scalar(text):
    """The value of a YAML plain or quoted scalar ``text``, or None when it
    is anything else (a sequence, a mapping, a block scalar, an alias, a
    tag, a quoted string using escapes)."""
    text = text.strip(" \t")
    if not text:
        return None
    if text[0] == "'":
        inner = text[1:-1]
        if len(text) < 2 or text[-1] != "'" or "'" in inner.replace("''",
                                                                  ""):
            return None
        return inner.replace("''", "'")
    if text[0] == '"':
        inner = text[1:-1]
        if len(text) < 2 or text[-1] != '"' or '"' in inner or "\\" in inner:
            return None
        return inner
    if text[0] in _YAML_INDICATORS:
        return None
    comment = text.find(" #")
    if comment != -1:
        text = text[:comment].rstrip(" \t")
    if ": " in text or text.endswith(":"):
        return None
    return text


def _front_matter_fields(text):
    """``(fields, simple)``: each top-level ``key: scalar`` line of the
    front matter ``text``, and whether that is ALL it holds (blank lines
    and comments aside)."""
    fields = {}
    simple = True
    for line in _LINE_ENDING.split(text):
        stripped = line.strip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        match = _FRONT_MATTER_FIELD.match(line)
        if match is None or match.group(2) is None:
            simple = False
            continue
        value = _yaml_scalar(match.group(2))
        if value is None or match.group(1) in fields:
            simple = False
            continue
        fields[match.group(1)] = value
    return fields, simple


def _extension(filename):
    return os.path.splitext(filename or "")[1].lower()


class _Style:
    """The emphasis an inline is in."""

    __slots__ = ("bold", "italic", "strike")

    def __init__(self, bold=False, italic=False, strike=False):
        self.bold = bold
        self.italic = italic
        self.strike = strike

    def key(self):
        return (self.bold, self.italic, self.strike)

    def with_(self, name):
        style = _Style(self.bold, self.italic, self.strike)
        setattr(style, name, True)
        return style

    def attrs(self):
        return {name: True for name in self.__slots__
                if getattr(self, name)}


class _PendingText:
    """Text gathered into one span while its style stays the same."""

    __slots__ = ("style", "parts", "line")

    def __init__(self, style, line):
        self.style = style
        self.parts = []
        self.line = line


class _Converter:
    """One Markdown document's parse tree converted to IR nodes."""

    def __init__(self, document, decoded, part, limits):
        self.document = document
        self.decoded = decoded
        self.part = part
        self.limits = limits
        self.diagnostics = []
        self._ids = 0
        text = decoded.text
        self.text = text
        self.line_starts = [0]
        self.line_ends = []
        for match in _LINE_ENDING.finditer(text):
            self.line_ends.append(match.start())
            self.line_starts.append(match.end())
        self.line_ends.append(len(text))
        self.definitions = {definition.number: definition
                            for definition in document.footnotes}
        self.notes_placed = set()

    # -- ids, locations, diagnostics ------------------------------------------

    def new_id(self, prefix):
        self._ids += 1
        return "%s%d" % (prefix, self._ids)

    def location(self, line):
        if not 1 <= line <= len(self.line_starts):
            return None
        return SourceSpan(part=self.part, start=self.line_starts[line - 1],
                          end=self.line_ends[line - 1], unit="char",
                          line=line)

    def diag(self, code, line=0, severity="warning", node_id=None,
             **params):
        """Record a diagnostic. Past the diagnostics budget the import is
        refused (``ImportLimitError``), as the mapper refuses: a report is
        never silently cut short."""
        self.diagnostics.append(ImportDiagnostic(
            code=code, severity=severity, params=params or None,
            location=self.location(line), node_id=node_id))
        if len(self.diagnostics) > self.limits.max_diagnostics:
            raise ImportLimitError("diagnostics", len(self.diagnostics),
                                   self.limits.max_diagnostics)

    def deeper(self, depth):
        """``depth`` checked against the IR nesting budget (the document and
        its section stand above every block)."""
        limit = self.limits.max_ir_nesting_depth
        if depth + 2 > limit:
            raise ImportLimitError("markdown nesting depth", depth + 2, limit)
        return depth

    # -- the whole document ---------------------------------------------------

    def run(self):
        self.diag("markdown.profile", severity="info", profile=PROFILE,
                  grammar=PROFILE_GRAMMAR)
        for code, severity, params in decoding_findings(self.decoded):
            self.diag(code, severity=severity, **params)
        document = self.document
        attrs = {}
        blocks = []
        if document.front_matter is not None:
            blocks.extend(self.front_matter(attrs))
        blocks.extend(self.blocks(document.root, 1))
        for definition in document.unused_footnotes:
            self.diag("markdown.footnote.unused", definition.line,
                      severity="info", label=definition.label)
        for label, line in document.undefined_footnotes:
            self.diag("markdown.footnote.undefined", line, severity="info",
                      label=label)
        section = IRNode(node_id=self.new_id("s"), kind="section",
                         children=tuple(blocks))
        return IRNode(node_id="doc", kind="document", attrs=attrs,
                      children=(section,))

    def front_matter(self, attrs):
        """The front matter's metadata into ``attrs``; the whole block kept
        as its source when it holds anything else."""
        fields, simple = _front_matter_fields(self.document.front_matter)
        for key, value in fields.items():
            name = _METADATA_KEYS.get(key)
            if name is not None and value and name not in attrs:
                attrs[name] = value
        others = sorted(key for key in fields if key not in _METADATA_KEYS)
        if simple and not others:
            self.diag("markdown.front_matter.read", 1, severity="info",
                      fields=",".join(sorted(fields)))
            return []
        lines = self.document.front_matter_lines
        source = self.text[:self.line_ends[lines - 1]]
        raw = IRNode(node_id=self.new_id("raw"), kind="raw_block",
                     disposition="preserved_raw", location=self.location(1),
                     attrs={"syntax": "yaml", "source": source})
        self.diag("markdown.front_matter.kept", 1, node_id=raw.node_id,
                  fields=",".join(sorted(attrs)), others=",".join(others))
        return [raw]

    # -- blocks ---------------------------------------------------------------

    def blocks(self, container, depth):
        out = []
        child = container.first_child
        while child is not None:
            out.extend(self.block(child, depth))
            child = child.next
        return out

    def block(self, node, depth):
        self.deeper(depth)
        kind = node.kind
        line = node.line
        location = self.location(line)
        if kind == "paragraph":
            return [IRNode(node_id=self.new_id("p"), kind="paragraph",
                           location=location,
                           children=self.inlines(node, _Style(), line,
                                                 depth + 1))]
        if kind == "heading":
            return [IRNode(node_id=self.new_id("h"), kind="heading",
                           location=location, attrs={"level": node.level},
                           children=self.inlines(node, _Style(), line,
                                                 depth + 1))]
        if kind == "block_quote":
            return [IRNode(node_id=self.new_id("q"), kind="quotation",
                           location=location,
                           children=tuple(self.blocks(node, depth + 1)))]
        if kind == "list":
            return [self.list(node, depth)]
        if kind == "code_block":
            return [self.code_block(node)]
        if kind == "html_block":
            raw = IRNode(node_id=self.new_id("raw"), kind="raw_block",
                         disposition="preserved_raw", location=location,
                         attrs={"syntax": "html", "source": node.literal})
            self.diag("markdown.html.kept", line, node_id=raw.node_id,
                      block=True)
            return [raw]
        if kind == "thematic_break":
            raw = IRNode(node_id=self.new_id("raw"), kind="raw_block",
                         disposition="preserved_raw", location=location,
                         attrs={"syntax": "markdown",
                                "source": node.literal})
            self.diag("markdown.thematic_break.kept", line,
                      node_id=raw.node_id)
            return [raw]
        if kind == "table":
            return [self.table(node, depth)]
        raise ValueError("the Markdown reader produced an unknown block %r"
                         % kind)

    def code_block(self, node):
        text = node.literal
        if text.endswith("\n"):
            text = text[:-1]
        attrs = {"text": text}
        words = (node.info or "").split()
        disposition = "exact"
        node_id = self.new_id("code")
        if words:
            attrs["language"] = words[0]
            if len(words) > 1:
                disposition = "normalized"
                self.diag("markdown.code.info_dropped", node.line,
                          severity="info", node_id=node_id, info=node.info)
        return IRNode(node_id=node_id, kind="code_block",
                      disposition=disposition,
                      location=self.location(node.line), attrs=attrs)

    def list(self, node, depth):
        ordered = node.list_type == "ordered"
        attrs = {"ordered": ordered}
        if ordered and node.start >= 1:
            attrs["start"] = node.start
        items = []
        number = node.start if ordered else 0
        item = node.first_child
        while item is not None:
            self.deeper(depth + 1)
            item_id = self.new_id("li")
            item_attrs = {}
            disposition = "exact"
            if ordered:
                item_attrs["marker"] = "%d%s" % (number, node.delimiter)
                number += 1
            elif item.checked is not None:
                item_attrs["marker"] = BALLOT_BOX_CHECKED if item.checked \
                    else BALLOT_BOX
                disposition = "normalized"
                self.diag("markdown.list.task", item.line, severity="info",
                          node_id=item_id, checked=item.checked)
            children = self.blocks(item, depth + 2)
            if not children:
                # An empty item still shows its marker, on an empty line.
                children = [IRNode(node_id=self.new_id("p"),
                                   kind="paragraph",
                                   location=self.location(item.line))]
            items.append(IRNode(node_id=item_id, kind="list_item",
                                disposition=disposition,
                                location=self.location(item.line),
                                attrs=item_attrs, children=tuple(children)))
            item = item.next
        return IRNode(node_id=self.new_id("l"), kind="list",
                      location=self.location(node.line), attrs=attrs,
                      children=tuple(items))

    def table(self, node, depth):
        aligns = node.aligns
        rows = []
        row = node.first_child
        while row is not None:
            cells = []
            column = 0
            cell = row.first_child
            while cell is not None:
                paragraph_attrs = {}
                if aligns[column] is not None:
                    paragraph_attrs["align"] = aligns[column]
                paragraph = IRNode(
                    node_id=self.new_id("p"), kind="paragraph",
                    location=self.location(cell.line),
                    attrs=paragraph_attrs,
                    children=self.inlines(cell, _Style(), cell.line,
                                          depth + 4))
                cells.append(IRNode(node_id=self.new_id("tc"),
                                    kind="table_cell",
                                    location=self.location(cell.line),
                                    children=(paragraph,)))
                column += 1
                cell = cell.next
            row_attrs = {"header": True} if row.header else {}
            rows.append(IRNode(node_id=self.new_id("tr"), kind="table_row",
                               location=self.location(row.line),
                               attrs=row_attrs, children=tuple(cells)))
            row = row.next
        return IRNode(node_id=self.new_id("t"), kind="table",
                      location=self.location(node.line),
                      attrs={"columns": len(aligns), "header_rows": 1},
                      children=tuple(rows))

    # -- inlines --------------------------------------------------------------

    def inlines(self, parent, style, line, depth):
        """The IR inline nodes of ``parent``'s children, adjacent text of one
        style gathered into one span."""
        out = []
        child = parent.first_child
        while child is not None:
            self.inline(child, style, line, depth, out)
            child = child.next
        return tuple(self.settled(out))

    def settled(self, out):
        nodes = []
        for item in out:
            if isinstance(item, _PendingText):
                attrs = item.style.attrs()
                attrs["text"] = "".join(item.parts)
                nodes.append(IRNode(node_id=self.new_id("r"), kind="span",
                                    location=self.location(item.line),
                                    attrs=attrs))
            else:
                nodes.append(item)
        return nodes

    def add_text(self, out, text, style, line):
        """Add ``text`` in ``style`` to the pending span when its style is
        the same, else begin a span."""
        if out and isinstance(out[-1], _PendingText) and \
                out[-1].style.key() == style.key():
            out[-1].parts.append(text)
            return
        pending = _PendingText(style, line)
        pending.parts.append(text)
        out.append(pending)

    def inline(self, node, style, line, depth, out):
        self.deeper(depth)
        kind = node.kind
        if kind == "text":
            self.add_text(out, node.literal, style, line)
        elif kind == "softbreak":
            self.add_text(out, " ", style, line)
        elif kind == "linebreak":
            out.append(IRNode(node_id=self.new_id("br"), kind="break",
                              location=self.location(line),
                              attrs={"kind": "line"}))
        elif kind in ("emph", "strong", "strikethrough"):
            inner = style.with_({"emph": "italic", "strong": "bold",
                                 "strikethrough": "strike"}[kind])
            child = node.first_child
            while child is not None:
                self.inline(child, inner, line, depth + 1, out)
                child = child.next
        elif kind == "code":
            node_id = self.new_id("r")
            attrs = style.attrs()
            attrs["text"] = node.literal
            out.append(IRNode(node_id=node_id, kind="span",
                              disposition="approximated",
                              location=self.location(line), attrs=attrs))
            self.diag("markdown.code_span.style_dropped", line,
                      severity="info", node_id=node_id)
        elif kind == "link":
            self.link(node, style, line, depth, out)
        elif kind == "image":
            raw = IRNode(node_id=self.new_id("raw"), kind="raw_inline",
                         disposition="preserved_raw",
                         location=self.location(line),
                         attrs={"syntax": "markdown", "source": node.source})
            out.append(raw)
            self.diag("markdown.image.not_fetched", line,
                      node_id=raw.node_id, target=node.destination,
                      alt=_plain_text(node))
        elif kind == "html_inline":
            raw = IRNode(node_id=self.new_id("raw"), kind="raw_inline",
                         disposition="preserved_raw",
                         location=self.location(line),
                         attrs={"syntax": "html", "source": node.literal})
            out.append(raw)
            self.diag("markdown.html.kept", line, node_id=raw.node_id,
                      block=False)
        elif kind == "math":
            equation = self.equation(node, line)
            if equation is not None:
                out.append(equation)
        elif kind == "footnote_reference":
            self.footnote(node, style, line, depth, out)
        else:
            raise ValueError("the Markdown reader produced an unknown "
                             "inline %r" % kind)

    def link(self, node, style, line, depth, out):
        children = self.inlines(node, style, line, depth + 1)
        if not node.destination:
            self.diag("markdown.link.no_target", line, severity="info")
            out.extend(children)
            return
        node_id = self.new_id("a")
        disposition = "exact"
        if node.title:
            disposition = "normalized"
            self.diag("markdown.link.title_dropped", line, severity="info",
                      node_id=node_id, title=node.title)
        out.append(IRNode(node_id=node_id, kind="hyperlink",
                          disposition=disposition,
                          location=self.location(line),
                          attrs={"target": node.destination},
                          children=children))

    def equation(self, node, line):
        """TeX math as an equation. It carries no ``context``: a kept LaTeX
        block compiles among its source package's files, and a Markdown
        file is none, so math the mapper cannot read is reported with its
        whole source rather than kept as a block that could not render.
        Math of nothing but spaces (``$$ $$``, which the grammar allows)
        typesets as nothing: it is left out, reported -- None."""
        if not node.literal.strip(" \t\n"):
            self.diag("markdown.math.empty", line, severity="info",
                      display=node.display)
            return None
        return IRNode(node_id=self.new_id("eq"), kind="equation",
                      location=self.location(line),
                      attrs={"display": node.display, "syntax": "latex",
                             "source": node.literal})

    def footnote(self, node, style, line, depth, out):
        number = node.number
        if number in self.notes_placed:
            node_id = self.new_id("r")
            attrs = style.attrs()
            attrs["text"] = str(number)
            attrs["script"] = "super"
            out.append(IRNode(node_id=node_id, kind="span",
                              disposition="normalized",
                              location=self.location(line), attrs=attrs))
            self.diag("markdown.footnote.repeated", line, severity="info",
                      node_id=node_id, number=number)
            return
        self.notes_placed.add(number)
        definition = self.definitions[number]
        blocks = self.blocks(definition, depth + 1)
        out.append(IRNode(node_id=self.new_id("fn"), kind="footnote",
                          location=self.location(definition.line),
                          attrs={"note": "footnote", "number": number},
                          children=tuple(blocks)))


def _plain_text(node):
    """The text of an inline node's content, as an image's alt text is."""
    parts = []
    for inner in node.walk():
        if inner is node:
            continue
        if inner.kind in ("text", "code", "math", "html_inline"):
            parts.append(inner.literal)
        elif inner.kind in ("softbreak", "linebreak"):
            parts.append(" ")
    return "".join(parts)


class MarkdownAdapter(ImportAdapter):
    """Markdown files, in the grammar profile ``markdown_reader.PROFILE``.
    Recognized by a Markdown file extension together with text content: a
    Markdown file has no signature of its own -- any text is Markdown -- so
    its extension is what names it."""

    NAME = "markdown"
    VERSION = 1
    FORMATS = (MARKDOWN_FORMAT,)
    EXTENSIONS = MARKDOWN_EXTENSIONS
    OPTIONS = {"encoding": ENCODINGS}

    def probe(self, header, filename, path, limits):
        if _extension(filename) not in self.EXTENSIONS:
            return None
        if text_signature(header) is None:
            return None
        return self.probe_result(MARKDOWN_FORMAT, 0.9)

    def parse(self, stream, *, source_sha256, source_bytes, filename, options,
              limits, cancelled):
        choice = self.resolve_options(options)["encoding"]
        decoded = decode_text(stream.read(), choice)
        document = parse_markdown(decoded.text)
        part = os.path.basename(filename or "") or "document.md"
        converter = _Converter(document, decoded, part, limits)
        root = converter.run()
        return ImportIR(adapter=self.NAME, adapter_version=self.VERSION,
                        source_sha256=source_sha256,
                        source_format=MARKDOWN_FORMAT,
                        source_bytes=source_bytes, root=root,
                        diagnostics=tuple(converter.diagnostics),
                        limits=limits)
