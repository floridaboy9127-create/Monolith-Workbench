"""Markdown reader: Monolith Markdown 1.

The grammar profile this reader implements, named ``PROFILE`` and spelled
out in ``PROFILE_GRAMMAR``:

* CommonMark 0.31.2 (2024-01-28), the whole specification;
* the GitHub Flavored Markdown extensions of GFM 0.29-gfm: tables,
  strikethrough, task list items and extended autolinks;
* footnotes, as cmark-gfm defines them (``[^label]`` references and
  ``[^label]:`` definitions);
* TeX math between ``$`` and ``$$``, by the rules pandoc documents for its
  ``tex_math_dollars`` extension;
* a YAML front matter block at the very start of the file, delimited by
  ``---`` and ``---`` or ``...``, kept as text (:func:`split_front_matter`).

The parse follows the specification's own two-phase algorithm (its appendix,
"A parsing strategy"), in the form of the reference implementations: block
structure line by line -- containers matched and continued, new blocks
started, lines added to the open leaf -- then each leaf's inline content,
left to right, with the delimiter stack resolving emphasis and brackets.
Nothing is rewritten by regular expression: expressions recognize the
tokens the grammar names (a list marker, a link title), never structure.

The result is a tree of :class:`Node`; :func:`parse_markdown` is the entry
point. Raw HTML is kept as inert ``html_block`` / ``html_inline`` literals,
never interpreted; nothing names or reads a file or address.
"""

import bisect
import re
import unicodedata
from html.entities import html5 as _HTML5_ENTITIES

PROFILE = "Monolith Markdown 1"
PROFILE_GRAMMAR = (
    "CommonMark 0.31.2; GFM 0.29-gfm tables, strikethrough, task list "
    "items and extended autolinks; cmark-gfm footnotes; TeX math between "
    "$ and $$ (pandoc tex_math_dollars); YAML front matter")

# The profile's extensions, each of which :func:`parse_markdown` can leave
# out: without all of them the reader is CommonMark 0.31.2 exactly.
EXTENSIONS = frozenset(("table", "strikethrough", "tasklist", "autolink",
                        "footnotes", "math", "front_matter"))

_CODE_INDENT = 4
_TAB_STOP = 4

# ---------------------------------------------------------------------------
# The syntax tree
# ---------------------------------------------------------------------------


class Node:
    """One node of the syntax tree: a block (``document``, ``block_quote``,
    ``list``, ``item``, ``paragraph``, ``heading``, ``thematic_break``,
    ``code_block``, ``html_block``, ``table``, ``table_row``,
    ``table_cell``, ``footnote_definition``) or an inline (``text``,
    ``softbreak``, ``linebreak``, ``code``, ``emph``, ``strong``,
    ``strikethrough``, ``link``, ``image``, ``html_inline``,
    ``footnote_reference``, ``math``), in a doubly linked tree.

    ``line`` is the 1-based source line a block begins on. The fields each
    kind uses: ``literal`` (text, code, raw HTML, math source, a thematic
    break as written),
    ``destination`` / ``title`` (link, image), ``level`` (heading), ``info``
    and ``fenced`` (code block), ``list_type`` / ``start`` / ``tight`` /
    ``bullet_char`` / ``delimiter`` (list), ``checked`` (a task item: True
    or False; None for any other item), ``aligns`` (table: one of "left",
    "center", "right" or None per column), ``header`` (table row),
    ``label`` and ``number`` (footnote definition and reference),
    ``display`` (math), ``source`` (an image: the construct as written,
    ``![...]`` through its destination or reference label)."""

    def __init__(self, kind, line=0):
        self.kind = kind
        self.line = line
        self.parent = None
        self.first_child = None
        self.last_child = None
        self.prev = None
        self.next = None
        self.literal = None
        self.destination = None
        self.title = None
        self.level = 0
        self.info = None
        self.fenced = False
        self.list_type = None
        self.start = None
        self.tight = True
        self.bullet_char = None
        self.delimiter = None
        self.checked = None
        self.aligns = None
        self.header = False
        self.label = None
        self.number = None
        self.display = False
        self.source = None
        # Parse state, not part of the result.
        self._open = True
        self._pieces = [""]
        self._last_line_blank = False
        self._fence_length = 0
        self._fence_char = None
        self._fence_offset = 0
        self._html_type = 0
        self._marker_offset = 0
        self._padding = 0

    @property
    def _content(self):
        """The block's raw content: its pieces (a line each, as parsing adds
        them) joined once when read -- never grown by repeated
        concatenation, which would copy it once per line."""
        if len(self._pieces) != 1:
            self._pieces = ["".join(self._pieces)]
        return self._pieces[0]

    @_content.setter
    def _content(self, value):
        self._pieces = [value]

    def append_child(self, child):
        child.unlink()
        child.parent = self
        if self.last_child is not None:
            self.last_child.next = child
            child.prev = self.last_child
            self.last_child = child
        else:
            self.first_child = child
            self.last_child = child

    def insert_after(self, sibling):
        sibling.unlink()
        sibling.next = self.next
        if sibling.next is not None:
            sibling.next.prev = sibling
        sibling.prev = self
        self.next = sibling
        sibling.parent = self.parent
        if sibling.next is None and sibling.parent is not None:
            sibling.parent.last_child = sibling

    def insert_before(self, sibling):
        sibling.unlink()
        sibling.prev = self.prev
        if sibling.prev is not None:
            sibling.prev.next = sibling
        sibling.next = self
        self.prev = sibling
        sibling.parent = self.parent
        if sibling.prev is None and sibling.parent is not None:
            sibling.parent.first_child = sibling

    def unlink(self):
        if self.prev is not None:
            self.prev.next = self.next
        elif self.parent is not None:
            self.parent.first_child = self.next
        if self.next is not None:
            self.next.prev = self.prev
        elif self.parent is not None:
            self.parent.last_child = self.prev
        self.parent = None
        self.next = None
        self.prev = None

    def children(self):
        """The node's children, in order, as a list."""
        out = []
        child = self.first_child
        while child is not None:
            out.append(child)
            child = child.next
        return out

    def walk(self):
        """Every node of the subtree, parents before children, in order
        (an explicit stack, never recursion)."""
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(node.children()))


class MarkdownDocument:
    """A parsed Markdown file: ``root`` (the ``document`` node),
    ``front_matter`` (the YAML block's text, or None), ``front_matter_lines``
    (the lines it occupies, delimiters included), ``footnotes`` (the
    referenced ``footnote_definition`` nodes, in the order of their first
    reference, taken out of the tree and numbered from 1), and what the
    footnote rules leave out of the document: ``unused_footnotes`` (the
    definitions nothing references, taken out of the tree) and
    ``undefined_footnotes`` (``(label, line)`` of each reference to a label
    nothing defines, which stays in the text as written)."""

    def __init__(self, root, front_matter, front_matter_lines, footnotes,
                 unused_footnotes, undefined_footnotes):
        self.root = root
        self.front_matter = front_matter
        self.front_matter_lines = front_matter_lines
        self.footnotes = footnotes
        self.unused_footnotes = unused_footnotes
        self.undefined_footnotes = undefined_footnotes


# ---------------------------------------------------------------------------
# Characters, escapes and entities
# ---------------------------------------------------------------------------

_ASCII_PUNCTUATION = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
_ESCAPED_CHAR = r"\\[!-/:-@\[-`{-~]"
_ENTITY = r"&(?:#[xX][0-9a-fA-F]{1,6}|#[0-9]{1,7}|[A-Za-z][A-Za-z0-9]{1,31});"
_ENTITY_HERE = re.compile(_ENTITY)
_ESCAPED_OR_ENTITY = re.compile(_ESCAPED_CHAR + "|" + _ENTITY)


def is_unicode_whitespace(char):
    """The specification's Unicode whitespace: Zs, tab, line feed, form
    feed, carriage return."""
    return char in "\t\n\f\r" or unicodedata.category(char) == "Zs"


def is_unicode_punctuation(char):
    """The specification's (0.31) Unicode punctuation: the P and S general
    categories."""
    return unicodedata.category(char)[0] in "PS"


def decode_entity(entity):
    """The character an entity or numeric character reference stands for:
    a named one from HTML5's table (unknown names stay as written), a
    numeric one by its code point -- zero, a surrogate, or one beyond
    Unicode becoming U+FFFD, as the specification requires."""
    body = entity[1:-1]
    if body.startswith("#"):
        value = int(body[2:], 16) if body[1:2] in ("x", "X") \
            else int(body[1:])
        if value == 0 or value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
            return "\ufffd"
        return chr(value)
    return _HTML5_ENTITIES.get(body + ";", entity)


def unescape_string(text):
    """``text`` with its backslash escapes and entity references
    resolved."""
    if "\\" not in text and "&" not in text:
        return text

    def resolve(match):
        token = match.group(0)
        if token.startswith("\\"):
            return token[1]
        return decode_entity(token)
    return _ESCAPED_OR_ENTITY.sub(resolve, text)


def normalize_label(label):
    """A link or footnote label as matching compares it: the brackets
    removed, spaces, tabs and line endings collapsed to one space, trimmed,
    and case-folded (Unicode lower then upper case, as the reference
    implementations fold)."""
    inner = label[1:-1].strip(" \t\r\n")
    return re.sub(r"[ \t\r\n]+", " ", inner).lower().upper()


# ---------------------------------------------------------------------------
# Block-level tokens
# ---------------------------------------------------------------------------

_THEMATIC_BREAK = re.compile(
    r"(?:(?:\*[ \t]*){3,}|(?:_[ \t]*){3,}|(?:-[ \t]*){3,})$")
_ATX_HEADING = re.compile(r"#{1,6}(?:[ \t]+|$)")
_CODE_FENCE = re.compile(r"`{3,}(?!.*`)|~{3,}")
_CLOSING_FENCE = re.compile(r"(?:`{3,}|~{3,})(?=[ \t]*$)")
_SETEXT_LINE = re.compile(r"(?:=+|-+)[ \t]*$")
_BULLET_MARKER = re.compile(r"[*+-]")
_ORDERED_MARKER = re.compile(r"(\d{1,9})([.)])")
_NON_SPACE = re.compile(r"[^ \t\f\v\r\n]")
_FOOTNOTE_DEFINITION = re.compile(r"\[\^([^\] \r\n\x00\t]+)\]:[ \t]*")
_TASK_MARKER = re.compile(r"\[([ xX])\](?=[ \t\n])")

_WS = r"[ \t\n\r\f\v]"
_TAG_NAME = r"[A-Za-z][A-Za-z0-9-]*"
_ATTRIBUTE_NAME = r"[a-zA-Z_:][a-zA-Z0-9:._-]*"
_ATTRIBUTE_VALUE = r"(?:[^\"'=<>`\x00-\x20]+|'[^']*'|\"[^\"]*\")"
_ATTRIBUTE = (r"(?:" + _WS + r"+" + _ATTRIBUTE_NAME + r"(?:" + _WS + r"*="
              + _WS + r"*" + _ATTRIBUTE_VALUE + r")?)")
_OPEN_TAG = r"<" + _TAG_NAME + _ATTRIBUTE + r"*" + _WS + r"*/?>"
_CLOSE_TAG = r"</" + _TAG_NAME + _WS + r"*>"
_HTML_ELEMENT_TAG = re.compile(r"(?:" + _OPEN_TAG + r"|" + _CLOSE_TAG + r")")

_BLOCK_TAGS = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|"
    "col|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|"
    "figure|footer|form|frame|frameset|h1|h2|h3|h4|h5|h6|head|header|hr|"
    "html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|"
    "optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|"
    "th|thead|title|tr|track|ul")
# The seven HTML block start conditions (index 1..7) and the end
# conditions of the first five; 6 and 7 end at a blank line.
_HTML_BLOCK_OPEN = (
    None,
    re.compile(r"<(?:script|pre|textarea|style)(?:[ \t]|>|$)", re.I),
    re.compile(r"<!--"),
    re.compile(r"<\?"),
    re.compile(r"<![A-Za-z]"),
    re.compile(r"<!\[CDATA\["),
    re.compile(r"</?(?:" + _BLOCK_TAGS + r")(?:[ \t]|/?>|$)", re.I),
    re.compile(r"(?:" + _OPEN_TAG + r"|" + _CLOSE_TAG + r")[ \t]*$"),
)
_HTML_BLOCK_CLOSE = (
    None,
    re.compile(r"</(?:script|pre|textarea|style)>", re.I),
    re.compile(r"-->"),
    re.compile(r"\?>"),
    re.compile(r">"),
    re.compile(r"\]\]>"),
)


def _is_space_or_tab(char):
    return char in (" ", "\t")


# ---------------------------------------------------------------------------
# Tables (GFM 0.29-gfm, "Tables (extension)")
# ---------------------------------------------------------------------------

_DELIMITER_CELL = re.compile(r":?-+:?$")


def split_table_row(line):
    """The cells of a table row line, each trimmed, with ``\\|`` read as a
    literal pipe: a leading and a trailing pipe are optional; every other
    unescaped pipe separates two cells."""
    text = line.strip(" \t")
    if text.startswith("|"):
        text = text[1:]
    cells = []
    current = []
    index = 0
    ended_by_pipe = False
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] == "|":
            current.append("|")
            index += 2
            ended_by_pipe = False
            continue
        if char == "\\" and index + 1 < len(text):
            current.append(text[index:index + 2])
            index += 2
            ended_by_pipe = False
            continue
        if char == "|":
            cells.append("".join(current).strip(" \t"))
            current = []
            index += 1
            ended_by_pipe = True
            continue
        current.append(char)
        ended_by_pipe = False
        index += 1
    rest = "".join(current).strip(" \t")
    if rest or not ended_by_pipe:
        cells.append(rest)
    return cells


def _delimiter_row(line):
    """The column alignments a delimiter row states, or None when ``line``
    is not one."""
    cells = split_table_row(line)
    if not cells:
        return None
    aligns = []
    for cell in cells:
        if not _DELIMITER_CELL.match(cell):
            return None
        left, right = cell.startswith(":"), cell.endswith(":")
        aligns.append("center" if left and right else
                      "left" if left else "right" if right else None)
    return aligns


# ---------------------------------------------------------------------------
# The block parser
# ---------------------------------------------------------------------------

_ACCEPTS_LINES = frozenset(("paragraph", "code_block", "html_block"))
_LEAVES = frozenset(("paragraph", "heading", "thematic_break", "code_block",
                     "html_block", "table_row"))


def _can_contain(parent_kind, child_kind):
    if parent_kind in ("document", "block_quote", "item",
                       "footnote_definition"):
        return child_kind != "item"
    if parent_kind == "list":
        return child_kind == "item"
    if parent_kind == "table":
        return child_kind == "table_row"
    return False


def _ends_with_blank_line(node):
    """Whether ``node`` ends with a blank line, looking into the last child
    of a list or an item (cmark's rule)."""
    while node is not None:
        if node._last_line_blank:
            return True
        if node.kind in ("list", "item"):
            node = node.last_child
        else:
            return False
    return False


class _BlockParser:

    def __init__(self, line_offset, extensions):
        self.extensions = extensions
        self.doc = Node("document", 1 + line_offset)
        self.tip = self.doc
        self.oldtip = self.doc
        self.line_offset = line_offset
        self.line_number = line_offset
        self.current_line = ""
        self.offset = 0
        self.column = 0
        self.next_nonspace = 0
        self.next_nonspace_column = 0
        self.indent = 0
        self.indented = False
        self.blank = False
        self.partially_consumed_tab = False
        self.all_closed = True
        self.last_matched_container = self.doc
        self.refmap = {}
        self.inlines = _InlineParser(self.refmap, extensions)
        self.block_starts = (
            self._start_block_quote, self._start_atx_heading,
            self._start_fenced_code, self._start_html_block,
            self._start_setext_heading, self._start_thematic_break,
            self._start_footnote_definition, self._start_list_item,
            self._start_indented_code, self._start_table,
            self._start_table_row)

    # -- position helpers ---------------------------------------------------

    def peek(self, position):
        line = self.current_line
        return line[position] if position < len(line) else ""

    def find_next_nonspace(self):
        """The first character from the offset that is not a space or tab,
        its column, and the indent and blankness they give. The scan is
        reused while the offset has not passed it (cmark's rule): columns
        are absolute, so a scan from an earlier offset finds the same
        character -- and each container of a deeply nested line does not
        rescan its indentation."""
        if self.next_nonspace <= self.offset:
            line = self.current_line
            index = self.offset
            columns = self.column
            while index < len(line):
                char = line[index]
                if char == " ":
                    index += 1
                    columns += 1
                elif char == "\t":
                    index += 1
                    columns += _TAB_STOP - (columns % _TAB_STOP)
                else:
                    break
            self.next_nonspace = index
            self.next_nonspace_column = columns
        char = self.peek(self.next_nonspace)
        self.blank = char in ("", "\n", "\r")
        self.indent = self.next_nonspace_column - self.column
        self.indented = self.indent >= _CODE_INDENT

    def advance_next_nonspace(self):
        self.offset = self.next_nonspace
        self.column = self.next_nonspace_column
        self.partially_consumed_tab = False

    def advance_offset(self, count, columns):
        line = self.current_line
        while count > 0 and self.offset < len(line):
            char = line[self.offset]
            if char == "\t":
                to_tab = _TAB_STOP - (self.column % _TAB_STOP)
                if columns:
                    self.partially_consumed_tab = to_tab > count
                    advance = count if to_tab > count else to_tab
                    self.column += advance
                    self.offset += 0 if self.partially_consumed_tab else 1
                    count -= advance
                else:
                    self.partially_consumed_tab = False
                    self.column += to_tab
                    self.offset += 1
                    count -= 1
            else:
                self.partially_consumed_tab = False
                self.offset += 1
                self.column += 1
                count -= 1

    # -- tree helpers -------------------------------------------------------

    def add_line(self):
        if self.partially_consumed_tab:
            self.offset += 1
            to_tab = _TAB_STOP - (self.column % _TAB_STOP)
            self.tip._pieces.append(" " * to_tab)
        self.tip._pieces.append(self.current_line[self.offset:] + "\n")

    def add_child(self, kind, offset):
        while not _can_contain(self.tip.kind, kind):
            self.finalize(self.tip, self.line_number - 1)
        node = Node(kind, self.line_number)
        self.tip.append_child(node)
        self.tip = node
        return node

    def close_unmatched_blocks(self):
        if not self.all_closed:
            while self.oldtip is not self.last_matched_container:
                parent = self.oldtip.parent
                self.finalize(self.oldtip, self.line_number - 1)
                self.oldtip = parent
            self.all_closed = True

    def finalize(self, block, line_number):
        above = block.parent
        block._open = False
        kind = block.kind
        if kind == "paragraph":
            self._finalize_paragraph(block)
        elif kind == "code_block":
            self._finalize_code_block(block)
        elif kind == "html_block":
            block.literal = re.sub(r"(\n *)+$", "", block._content)
            block._content = ""
        elif kind == "list":
            self._finalize_list(block)
        elif kind == "table":
            self._finalize_table(block)
        self.tip = above

    def _finalize_paragraph(self, block):
        content = block._content
        position = self._references(content)
        block._content = content[position:]
        if position and not block._content.strip(" \t\r\n"):
            block.unlink()

    def _references(self, content):
        """Parse the link reference definitions ``content`` begins with into
        the reference map; the characters they span."""
        position = 0
        while content.startswith("[", position):
            consumed = self.inlines.parse_reference(content, position)
            if not consumed:
                break
            position += consumed
        return position

    def _finalize_code_block(self, block):
        if block.fenced:
            content = block._content
            newline = content.find("\n")
            block.info = unescape_string(content[:newline].strip(" \t"))
            block.literal = content[newline + 1:]
        else:
            lines = block._content.split("\n")
            while lines and re.fullmatch(r"[ \t]*", lines[-1]):
                lines.pop()
            block.literal = "\n".join(lines) + "\n"
        block._content = ""

    @staticmethod
    def _finalize_list(block):
        block.tight = True
        item = block.first_child
        while item is not None:
            if item._last_line_blank and item.next is not None:
                block.tight = False
                break
            sub = item.first_child
            while sub is not None:
                if (item.next is not None or sub.next is not None) and \
                        _ends_with_blank_line(sub):
                    block.tight = False
                    break
                sub = sub.next
            if not block.tight:
                break
            item = item.next

    @staticmethod
    def _finalize_table(block):
        width = len(block.aligns)
        for row in block.children():
            cells = row.children()
            for cell in cells[width:]:
                cell.unlink()
            for _missing in range(width - len(cells)):
                cell = Node("table_cell", row.line)
                cell._content = ""
                row.append_child(cell)

    # -- continuation of open blocks ----------------------------------------

    def _continue(self, container):
        """0: the line continues ``container``; 1: it does not; 2: the line
        closed a fenced code block and is consumed."""
        kind = container.kind
        if kind in ("document", "list", "table_row"):
            return 0 if kind != "table_row" else 1
        if kind == "block_quote":
            if not self.indented and self.peek(self.next_nonspace) == ">":
                self.advance_next_nonspace()
                self.advance_offset(1, False)
                if _is_space_or_tab(self.peek(self.offset)):
                    self.advance_offset(1, True)
                return 0
            return 1
        if kind == "item":
            if self.blank:
                if container.first_child is None:
                    return 1
                self.advance_next_nonspace()
                return 0
            needed = container._marker_offset + container._padding
            if self.indent >= needed:
                self.advance_offset(needed, True)
                return 0
            return 1
        if kind == "footnote_definition":
            if self.indent >= _CODE_INDENT:
                self.advance_offset(_CODE_INDENT, True)
                return 0
            if self.blank:
                return 0
            return 1
        if kind in ("heading", "thematic_break"):
            return 1
        if kind == "code_block":
            return self._continue_code_block(container)
        if kind == "html_block":
            return 1 if self.blank and container._html_type in (6, 7) else 0
        if kind == "paragraph":
            return 1 if self.blank else 0
        if kind == "table":
            return 1 if self.blank else 0
        return 1

    def _continue_code_block(self, container):
        line = self.current_line
        if container.fenced:
            match = None
            if self.indent <= 3 and \
                    self.peek(self.next_nonspace) == container._fence_char:
                match = _CLOSING_FENCE.match(line, self.next_nonspace)
            if match and len(match.group(0)) >= container._fence_length:
                self.finalize(container, self.line_number)
                return 2
            remaining = container._fence_offset
            while remaining > 0 and _is_space_or_tab(self.peek(self.offset)):
                self.advance_offset(1, True)
                remaining -= 1
            return 0
        if self.indent >= _CODE_INDENT:
            self.advance_offset(_CODE_INDENT, True)
            return 0
        if self.blank:
            self.advance_next_nonspace()
            return 0
        return 1

    # -- block starts -------------------------------------------------------
    # Each returns 0 (no start), 1 (a container started: keep looking) or
    # 2 (a leaf started: the rest of the line is its content).

    def _maybe_lazy(self):
        return (not self.all_closed and not self.blank
                and self.tip.kind == "paragraph")

    def _start_block_quote(self, container):
        if self.indented or self.peek(self.next_nonspace) != ">":
            return 0
        self.advance_next_nonspace()
        self.advance_offset(1, False)
        if _is_space_or_tab(self.peek(self.offset)):
            self.advance_offset(1, True)
        self.close_unmatched_blocks()
        self.add_child("block_quote", self.next_nonspace)
        return 1

    def _start_atx_heading(self, container):
        if self.indented:
            return 0
        match = _ATX_HEADING.match(self.current_line, self.next_nonspace)
        if not match:
            return 0
        self.advance_next_nonspace()
        self.advance_offset(len(match.group(0)), False)
        self.close_unmatched_blocks()
        heading = self.add_child("heading", self.next_nonspace)
        heading.level = len(match.group(0).strip(" \t"))
        rest = self.current_line[self.offset:]
        rest = re.sub(r"^[ \t]*#+[ \t]*$", "", rest)
        rest = re.sub(r"[ \t]+#+[ \t]*$", "", rest)
        heading._content = rest
        self.advance_offset(len(self.current_line) - self.offset, False)
        return 2

    def _start_fenced_code(self, container):
        if self.indented:
            return 0
        match = _CODE_FENCE.match(self.current_line, self.next_nonspace)
        if not match:
            return 0
        length = len(match.group(0))
        self.close_unmatched_blocks()
        block = self.add_child("code_block", self.next_nonspace)
        block.fenced = True
        block._fence_length = length
        block._fence_char = match.group(0)[0]
        block._fence_offset = self.indent
        self.advance_next_nonspace()
        self.advance_offset(length, False)
        return 2

    def _start_html_block(self, container):
        if self.indented or self.peek(self.next_nonspace) != "<":
            return 0
        rest = self.current_line[self.next_nonspace:]
        for block_type in range(1, 8):
            if _HTML_BLOCK_OPEN[block_type].match(rest) and (
                    block_type < 7 or (container.kind != "paragraph"
                                       and not self._maybe_lazy())):
                self.close_unmatched_blocks()
                block = self.add_child("html_block", self.offset)
                block._html_type = block_type
                return 2
        return 0

    def _start_setext_heading(self, container):
        if self.indented or container.kind != "paragraph":
            return 0
        match = _SETEXT_LINE.match(self.current_line, self.next_nonspace)
        if not match:
            return 0
        self.close_unmatched_blocks()
        content = container._content
        container._content = content[self._references(content):]
        if not container._content:
            return 0
        heading = Node("heading", container.line)
        heading.level = 1 if match.group(0)[0] == "=" else 2
        heading._content = container._content
        container.insert_after(heading)
        container.unlink()
        self.tip = heading
        self.advance_offset(len(self.current_line) - self.offset, False)
        return 2

    def _start_thematic_break(self, container):
        if self.indented or not _THEMATIC_BREAK.match(self.current_line,
                                                      self.next_nonspace):
            return 0
        self.close_unmatched_blocks()
        rule = self.add_child("thematic_break", self.next_nonspace)
        rule.literal = self.current_line[self.next_nonspace:].rstrip(" \t")
        self.advance_offset(len(self.current_line) - self.offset, False)
        return 2

    def _start_footnote_definition(self, container):
        if self.indented or "footnotes" not in self.extensions:
            return 0
        match = _FOOTNOTE_DEFINITION.match(self.current_line,
                                           self.next_nonspace)
        if not match:
            return 0
        self.advance_next_nonspace()
        self.advance_offset(len(match.group(0)), False)
        self.close_unmatched_blocks()
        block = self.add_child("footnote_definition", self.next_nonspace)
        block.label = match.group(1)
        return 1

    def _start_list_item(self, container):
        if self.indented and container.kind != "list":
            return 0
        data = self._parse_list_marker(container)
        if data is None:
            return 0
        self.close_unmatched_blocks()
        if self.tip.kind != "list" or not self._lists_match(self.tip, data):
            listing = self.add_child("list", self.next_nonspace)
            listing.list_type = data["type"]
            listing.bullet_char = data["bullet_char"]
            listing.start = data["start"]
            listing.delimiter = data["delimiter"]
        item = self.add_child("item", self.next_nonspace)
        item.list_type = data["type"]
        item.bullet_char = data["bullet_char"]
        item.start = data["start"]
        item.delimiter = data["delimiter"]
        item._marker_offset = data["marker_offset"]
        item._padding = data["padding"]
        return 1

    @staticmethod
    def _lists_match(listing, data):
        return (listing.list_type == data["type"]
                and listing.delimiter == data["delimiter"]
                and listing.bullet_char == data["bullet_char"])

    def _parse_list_marker(self, container):
        if self.indent >= _CODE_INDENT:
            return None
        line = self.current_line
        data = {"type": None, "bullet_char": None, "start": None,
                "delimiter": None, "padding": None,
                "marker_offset": self.indent}
        match = _BULLET_MARKER.match(line, self.next_nonspace)
        if match:
            data["type"] = "bullet"
            data["bullet_char"] = match.group(0)
        else:
            match = _ORDERED_MARKER.match(line, self.next_nonspace)
            if not match or (container.kind == "paragraph"
                             and int(match.group(1)) != 1):
                return None
            data["type"] = "ordered"
            data["start"] = int(match.group(1))
            data["delimiter"] = match.group(2)
        marker_length = len(match.group(0))
        after = self.peek(self.next_nonspace + marker_length)
        if after not in ("", "\t", " "):
            return None
        if container.kind == "paragraph" and not _NON_SPACE.search(
                line, self.next_nonspace + marker_length):
            return None
        self.advance_next_nonspace()
        self.advance_offset(marker_length, True)
        spaces_start_column = self.column
        spaces_start_offset = self.offset
        while True:
            self.advance_offset(1, True)
            after = self.peek(self.offset)
            if not (self.column - spaces_start_column < 5
                    and _is_space_or_tab(after)):
                break
        blank_item = self.peek(self.offset) == ""
        spaces_after_marker = self.column - spaces_start_column
        if spaces_after_marker >= 5 or spaces_after_marker < 1 or blank_item:
            data["padding"] = marker_length + 1
            self.column = spaces_start_column
            self.offset = spaces_start_offset
            if _is_space_or_tab(self.peek(self.offset)):
                self.advance_offset(1, True)
        else:
            data["padding"] = marker_length + spaces_after_marker
        return data

    def _start_indented_code(self, container):
        if not self.indented or self.tip.kind == "paragraph" or self.blank:
            return 0
        self.advance_offset(_CODE_INDENT, True)
        self.close_unmatched_blocks()
        self.add_child("code_block", self.offset)
        return 2

    def _start_table(self, container):
        """GFM: a paragraph's last line is a table's header row when the
        line after it is a delimiter row with as many cells."""
        if self.indented or container.kind != "paragraph" or \
                "table" not in self.extensions:
            return 0
        aligns = _delimiter_row(self.current_line[self.next_nonspace:])
        if aligns is None:
            return 0
        lines = container._content.rstrip("\n").split("\n")
        header = split_table_row(lines[-1])
        if len(header) != len(aligns):
            return 0
        self.close_unmatched_blocks()
        parent = container.parent
        header_line = container.line + len(lines) - 1
        if len(lines) > 1:
            container._content = "\n".join(lines[:-1]) + "\n"
            self.finalize(container, self.line_number - 2)
        else:
            container.unlink()
        self.tip = parent
        table = self.add_child("table", self.next_nonspace)
        table.line = header_line
        table.aligns = aligns
        row = Node("table_row", header_line)
        row.header = True
        row._open = False
        for text in header:
            cell = Node("table_cell", header_line)
            cell._content = text
            row.append_child(cell)
        table.append_child(row)
        self.advance_offset(len(self.current_line) - self.offset, False)
        return 2

    def _start_table_row(self, container):
        if container.kind != "table":
            return 0
        self.close_unmatched_blocks()
        row = Node("table_row", self.line_number)
        row._open = False
        for text in split_table_row(self.current_line[self.next_nonspace:]):
            cell = Node("table_cell", self.line_number)
            cell._content = text
            row.append_child(cell)
        container.append_child(row)
        self.tip = container
        self.advance_offset(len(self.current_line) - self.offset, False)
        return 2

    # -- one line -----------------------------------------------------------

    def incorporate_line(self, line):
        container = self.doc
        self.oldtip = self.tip
        self.offset = 0
        self.column = 0
        self.next_nonspace = 0
        self.next_nonspace_column = 0
        self.blank = False
        self.partially_consumed_tab = False
        self.line_number += 1
        if "\x00" in line:
            line = line.replace("\x00", "\ufffd")
        self.current_line = line
        while container.last_child is not None and container.last_child._open:
            container = container.last_child
            self.find_next_nonspace()
            result = self._continue(container)
            if result == 2:
                return
            if result == 1:
                container = container.parent
                break
        self.all_closed = container is self.oldtip
        self.last_matched_container = container
        matched_leaf = (container.kind != "paragraph"
                        and container.kind in _ACCEPTS_LINES)
        while not matched_leaf:
            self.find_next_nonspace()
            started = 0
            for start in self.block_starts:
                started = start(container)
                if started:
                    break
            if started == 1:
                container = self.tip
                continue
            if started == 2:
                container = self.tip
                matched_leaf = True
                break
            self.advance_next_nonspace()
            break
        # Blank-line bookkeeping for tight and loose lists (cmark's rule).
        if self.blank and container.last_child is not None:
            container.last_child._last_line_blank = True
        kind = container.kind
        container._last_line_blank = self.blank and not (
            kind in ("block_quote", "heading", "thematic_break")
            or (kind == "code_block" and container.fenced)
            or (kind == "item" and container.first_child is None
                and container.line == self.line_number))
        ancestor = container.parent
        while ancestor is not None:
            ancestor._last_line_blank = False
            ancestor = ancestor.parent
        if self._maybe_lazy():
            self.add_line()
            return
        self.close_unmatched_blocks()
        if kind in _ACCEPTS_LINES:
            self.add_line()
            if kind == "html_block" and 1 <= container._html_type <= 5 and \
                    _HTML_BLOCK_CLOSE[container._html_type].search(
                        self.current_line, self.offset):
                self.finalize(container, self.line_number)
        elif self.offset < len(line) and not self.blank:
            self.add_child("paragraph", self.offset)
            self.advance_next_nonspace()
            self.add_line()

    def finish(self, line_count):
        while self.tip is not None:
            self.finalize(self.tip, line_count)


# ---------------------------------------------------------------------------
# The inline parser
# ---------------------------------------------------------------------------

_LINK_TITLE = re.compile(
    r'"(?:' + _ESCAPED_CHAR + r'|\\[^\\]|[^\\"\x00])*"'
    r"|'(?:" + _ESCAPED_CHAR + r"|\\[^\\]|[^\\'\x00])*'"
    r"|\((?:" + _ESCAPED_CHAR + r"|\\[^\\]|[^\\()\x00])*\)")
_LINK_DESTINATION_BRACES = re.compile(r"<(?:[^<>\n\\\x00]|\\.)*>")
_LINK_LABEL = re.compile(r"\[(?:[^\\\[\]]|\\.){0,1000}\]", re.S)
# The deepest nesting of parentheses a link destination may hold: the
# specification allows a limit (at least three levels), which keeps an
# unclosed destination from being rescanned to the end of the input by every
# closing bracket; cmark's limit.
_MAX_LINK_PAREN_DEPTH = 32
_SPNL = re.compile(r"[ \t]*(?:\n[ \t]*)?")
_TICKS = re.compile(r"`+")
_EMAIL_AUTOLINK = re.compile(
    r"<([a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9]"
    r"(?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*)>")
_AUTOLINK = re.compile(r"<[A-Za-z][A-Za-z0-9.+-]{1,31}:[^<>\x00-\x20]*>")
_MAIN_TEXT = re.compile(r"[^\n`\[\]\\!<&*_~$]+")
# With extended autolinks, ``w`` and ``:`` also end a run of text: each may
# begin a ``www.`` link or end a link's scheme.
_MAIN_TEXT_AUTOLINK = re.compile(r"[^\n`\[\]\\!<&*_~$w:]+")
_INITIAL_SPACE = re.compile(r"[ \t]*")
_SPACE_AT_END_OF_LINE = re.compile(r"[ \t]*(?:\n|$)")


class _Delimiter:
    __slots__ = ("char", "count", "original", "node", "previous", "next",
                 "can_open", "can_close")

    def __init__(self, char, count, node, previous, can_open, can_close):
        self.char = char
        self.count = count
        self.original = count
        self.node = node
        self.previous = previous
        self.next = None
        self.can_open = can_open
        self.can_close = can_close


class _Bracket:
    __slots__ = ("node", "previous", "previous_delimiter", "index", "image",
                 "active", "bracket_after")

    def __init__(self, node, previous, previous_delimiter, index, image):
        self.node = node
        self.previous = previous
        self.previous_delimiter = previous_delimiter
        self.index = index
        self.image = image
        self.active = True
        self.bracket_after = False


def _text(literal):
    node = Node("text")
    node.literal = literal
    return node


class _InlineParser:

    def __init__(self, refmap, extensions):
        self.refmap = refmap
        self.extensions = extensions
        self._backtick_runs = None
        self._terminators = {}
        self.subject = ""
        self.pos = 0
        self.delimiters = None
        self.brackets = None

    # -- helpers ------------------------------------------------------------

    def peek(self):
        return self.subject[self.pos] if self.pos < len(self.subject) else ""

    def match(self, pattern):
        found = pattern.match(self.subject, self.pos)
        if found is None:
            return None
        self.pos = found.end()
        return found.group(0)

    def spnl(self):
        self.match(_SPNL)
        return True

    # -- link pieces --------------------------------------------------------

    def parse_link_title(self):
        title = self.match(_LINK_TITLE)
        if title is None:
            return None
        return unescape_string(title[1:-1])

    def parse_link_destination(self):
        braced = self.match(_LINK_DESTINATION_BRACES)
        if braced is not None:
            return unescape_string(braced[1:-1])
        if self.peek() == "<":
            return None
        start = self.pos
        open_parens = 0
        subject = self.subject
        length = len(subject)
        char = ""
        while self.pos < length:
            char = subject[self.pos]
            if char == "\\" and self.pos + 1 < length and \
                    subject[self.pos + 1] in _ASCII_PUNCTUATION:
                self.pos += 2
            elif char == "(":
                self.pos += 1
                open_parens += 1
                if open_parens > _MAX_LINK_PAREN_DEPTH:
                    return None
            elif char == ")":
                if open_parens < 1:
                    break
                self.pos += 1
                open_parens -= 1
            elif char <= " " or char == "\x7f":
                # A space, or an ASCII control character (tab and line
                # endings among them): the destination ends.
                break
            else:
                self.pos += 1
        else:
            char = ""
        if self.pos == start and char != ")":
            return None
        if open_parens != 0:
            return None
        return unescape_string(subject[start:self.pos])

    def parse_link_label(self):
        found = _LINK_LABEL.match(self.subject, self.pos)
        if found is None or len(found.group(0)) > 1001:
            return 0
        self.pos = found.end()
        return len(found.group(0))

    def parse_reference(self, text, start=0):
        """Parse a link reference definition at ``text[start:]`` into the
        reference map; the characters it spans, or 0 for none."""
        self.subject = text
        self.pos = start
        label_length = self.parse_link_label()
        if label_length == 0:
            return 0
        raw_label = self.subject[start:start + label_length]
        if self.peek() != ":":
            self.pos = start
            return 0
        self.pos += 1
        self.spnl()
        destination = self.parse_link_destination()
        if destination is None:
            self.pos = start
            return 0
        before_title = self.pos
        self.spnl()
        title = None
        attempted = False
        if self.pos != before_title:
            attempted = True
            title = self.parse_link_title()
        if attempted and title is None:
            self.pos = before_title
        at_line_end = True
        if self.match(_SPACE_AT_END_OF_LINE) is None:
            if title is None:
                at_line_end = False
            else:
                title = None
                self.pos = before_title
                at_line_end = self.match(_SPACE_AT_END_OF_LINE) is not None
        if not at_line_end:
            self.pos = start
            return 0
        normalized = normalize_label(raw_label)
        if normalized == "":
            self.pos = start
            return 0
        if normalized not in self.refmap:
            self.refmap[normalized] = (destination,
                                       "" if title is None else title)
        return self.pos - start

    # -- the inline loop ----------------------------------------------------

    def parse(self, block, content):
        self.subject = content.strip(" \t\r\n")
        self.pos = 0
        self.delimiters = None
        self.brackets = None
        self._backtick_runs = None
        self._terminators = {}
        while self.pos < len(self.subject):
            self.parse_inline(block)
        self.process_emphasis(None)

    def parse_inline(self, block):
        char = self.subject[self.pos]
        if char == "\n":
            handled = self.parse_newline(block)
        elif char == "\\":
            handled = self.parse_backslash(block)
        elif char == "`":
            handled = self.parse_backticks(block)
        elif char in "*_" or (char == "~" and
                                "strikethrough" in self.extensions):
            handled = self.handle_delimiter(char, block)
        elif char == "[":
            handled = self.parse_open_bracket(block)
        elif char == "!":
            handled = self.parse_bang(block)
        elif char == "]":
            handled = self.parse_close_bracket(block)
        elif char == "<":
            handled = self.parse_autolink(block) or self.parse_html_tag(block)
        elif char == "&":
            handled = self.parse_entity(block)
        elif char == "$" and "math" in self.extensions:
            handled = self.parse_math(block)
        elif char == "w" and "autolink" in self.extensions:
            handled = self.parse_www_autolink(block) or \
                self.parse_string(block)
        elif char == ":" and "autolink" in self.extensions:
            handled = self.parse_scheme_autolink(block) or \
                self.parse_string(block)
        else:
            handled = self.parse_string(block)
        if not handled:
            self.pos += 1
            block.append_child(_text(char))

    def parse_newline(self, block):
        self.pos += 1
        last = block.last_child
        if last is not None and last.kind == "text" and \
                last.literal.endswith(" "):
            hard = last.literal.endswith("  ")
            last.literal = last.literal.rstrip(" ")
            block.append_child(Node("linebreak" if hard else "softbreak"))
        else:
            block.append_child(Node("softbreak"))
        self.match(_INITIAL_SPACE)
        return True

    def parse_backslash(self, block):
        subject = self.subject
        self.pos += 1
        if self.peek() == "\n":
            self.pos += 1
            block.append_child(Node("linebreak"))
        elif self.pos < len(subject) and subject[self.pos] in \
                _ASCII_PUNCTUATION:
            block.append_child(_text(subject[self.pos]))
            self.pos += 1
        else:
            block.append_child(_text("\\"))
        return True

    def _closing_backticks(self, length, after):
        """The start of the first run of exactly ``length`` backticks at or
        after ``after``, or None: looked up in an index of the subject's
        runs by length, built once -- never a rescan per opening run."""
        if self._backtick_runs is None:
            runs = {}
            for found in _TICKS.finditer(self.subject):
                runs.setdefault(len(found.group(0)), []).append(
                    found.start())
            self._backtick_runs = runs
        starts = self._backtick_runs.get(length)
        if not starts:
            return None
        index = bisect.bisect_left(starts, after)
        return starts[index] if index < len(starts) else None

    def parse_backticks(self, block):
        ticks = self.match(_TICKS)
        if ticks is None:
            return False
        after_open = self.pos
        close = self._closing_backticks(len(ticks), after_open)
        if close is None:
            block.append_child(_text(ticks))
            return True
        self.pos = close + len(ticks)
        contents = self.subject[after_open:close].replace("\n", " ")
        # One space off each end when the content both begins and ends with
        # one and is not only spaces.
        if len(contents) >= 2 and contents[0] == " " and \
                contents[-1] == " " and contents.strip(" "):
            contents = contents[1:-1]
        node = Node("code")
        node.literal = contents
        block.append_child(node)
        return True

    def parse_math(self, block):
        """TeX math by the rules pandoc documents for ``tex_math_dollars``
        (its Markdown reader): display math is ``$$`` -- not ``$$$$`` --
        then at least one character, raw, up to the next ``$$``; inline math
        is ``$`` followed by a character that is neither a space nor ``$``,
        up to the first ``$`` that is not escaped -- a backslash takes the
        character after it, and ``\\text{...}`` its balanced braces, which
        may hold ``$`` -- where a space before that ``$``, or a digit after
        it, means no math at all. The source between the delimiters is kept
        exactly."""
        subject = self.subject
        start = self.pos
        if subject.startswith("$$", start) and \
                not subject.startswith("$$", start + 2):
            close = subject.find("$$", start + 3)
            if close != -1:
                node = Node("math")
                node.literal = subject[start + 2:close]
                node.display = True
                block.append_child(node)
                self.pos = close + 2
                return True
        after = subject[start + 1:start + 2]
        if after == "" or after in " \t\n$":
            return False
        index = start + 1
        while index < len(subject):
            char = subject[index]
            if char == "$":
                following = subject[index + 1:index + 2]
                if following.isascii() and following.isdigit():
                    return False
                node = Node("math")
                node.literal = subject[start + 1:index]
                node.display = False
                block.append_child(node)
                self.pos = index + 1
                return True
            if char == "\\":
                end = self._text_command_end(index)
                index = end if end is not None else index + 2
                continue
            if char in " \t\n":
                while index < len(subject) and subject[index] in " \t\n":
                    index += 1
                if subject[index:index + 1] == "$":
                    return False
                continue
            index += 1
        return False

    def _text_command_end(self, index):
        """The index after ``\\text{...}`` beginning at ``index`` -- its
        braces balanced, a backslash taking the character after it -- or
        None when there is no such command there."""
        subject = self.subject
        if not subject.startswith("\\text{", index):
            return None
        depth = 0
        position = index + len("\\text")
        while position < len(subject):
            char = subject[position]
            if char == "\\":
                position += 2
                continue
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return position + 1
            position += 1
        return None

    def scan_delimiters(self, char):
        subject = self.subject
        start = self.pos
        count = 0
        while self.pos < len(subject) and subject[self.pos] == char:
            count += 1
            self.pos += 1
        before = subject[start - 1] if start > 0 else "\n"
        after = subject[self.pos] if self.pos < len(subject) else "\n"
        self.pos = start
        after_ws = is_unicode_whitespace(after)
        after_punct = is_unicode_punctuation(after)
        before_ws = is_unicode_whitespace(before)
        before_punct = is_unicode_punctuation(before)
        left = not after_ws and (not after_punct or before_ws
                                 or before_punct)
        right = not before_ws and (not before_punct or after_ws
                                   or after_punct)
        if char == "_":
            can_open = left and (not right or before_punct)
            can_close = right and (not left or after_punct)
        else:
            can_open = left
            can_close = right
        return count, can_open, can_close

    def handle_delimiter(self, char, block):
        count, can_open, can_close = self.scan_delimiters(char)
        if count == 0:
            return False
        start = self.pos
        self.pos += count
        node = _text(self.subject[start:self.pos])
        block.append_child(node)
        if char == "~" and count > 2:
            return True
        if can_open or can_close:
            self.delimiters = _Delimiter(char, count, node, self.delimiters,
                                         can_open, can_close)
            if self.delimiters.previous is not None:
                self.delimiters.previous.next = self.delimiters
        return True

    def remove_delimiter(self, delimiter):
        if delimiter.previous is not None:
            delimiter.previous.next = delimiter.next
        if delimiter.next is None:
            self.delimiters = delimiter.previous
        else:
            delimiter.next.previous = delimiter.previous

    @staticmethod
    def remove_delimiters_between(bottom, top):
        if bottom.next is not top:
            bottom.next = top
            top.previous = bottom

    def process_emphasis(self, stack_bottom):
        openers_bottom = {}
        closer = self.delimiters
        while closer is not None and closer.previous is not stack_bottom:
            closer = closer.previous
        while closer is not None:
            if not closer.can_close:
                closer = closer.next
                continue
            char = closer.char
            if char == "~":
                key = ("~", closer.original)
            else:
                key = (char, closer.can_open, closer.original % 3)
            bottom = openers_bottom.get(key, stack_bottom)
            opener = closer.previous
            found = False
            while opener is not None and opener is not stack_bottom and \
                    opener is not bottom:
                if char == "~":
                    if opener.char == "~" and opener.can_open and \
                            opener.original == closer.original:
                        found = True
                        break
                else:
                    odd_match = ((closer.can_open or opener.can_close)
                                 and closer.original % 3 != 0
                                 and (opener.original
                                      + closer.original) % 3 == 0)
                    if opener.char == char and opener.can_open and \
                            not odd_match:
                        found = True
                        break
                opener = opener.previous
            old_closer = closer
            if not found:
                closer = closer.next
                openers_bottom[key] = old_closer.previous
                if not old_closer.can_open:
                    self.remove_delimiter(old_closer)
                continue
            if char == "~":
                used = closer.count
                kind = "strikethrough"
            else:
                used = 2 if closer.count >= 2 and opener.count >= 2 else 1
                kind = "emph" if used == 1 else "strong"
            opener_node = opener.node
            closer_node = closer.node
            opener.count -= used
            closer.count -= used
            opener_node.literal = opener_node.literal[:len(
                opener_node.literal) - used]
            closer_node.literal = closer_node.literal[:len(
                closer_node.literal) - used]
            wrapper = Node(kind)
            node = opener_node.next
            while node is not None and node is not closer_node:
                following = node.next
                wrapper.append_child(node)
                node = following
            opener_node.insert_after(wrapper)
            self.remove_delimiters_between(opener, closer)
            if opener.count == 0:
                opener_node.unlink()
                self.remove_delimiter(opener)
            if closer.count == 0:
                closer_node.unlink()
                following = closer.next
                self.remove_delimiter(closer)
                closer = following
        while self.delimiters is not None and \
                self.delimiters is not stack_bottom:
            self.remove_delimiter(self.delimiters)

    # -- brackets -----------------------------------------------------------

    def add_bracket(self, node, index, image):
        if self.brackets is not None:
            self.brackets.bracket_after = True
        self.brackets = _Bracket(node, self.brackets, self.delimiters, index,
                                 image)

    def parse_open_bracket(self, block):
        start = self.pos
        self.pos += 1
        node = _text("[")
        block.append_child(node)
        self.add_bracket(node, start, False)
        return True

    def parse_bang(self, block):
        start = self.pos
        self.pos += 1
        if self.peek() == "[":
            self.pos += 1
            node = _text("![")
            block.append_child(node)
            self.add_bracket(node, start + 1, True)
        else:
            block.append_child(_text("!"))
        return True

    def parse_close_bracket(self, block):
        self.pos += 1
        start = self.pos
        opener = self.brackets
        if opener is None:
            block.append_child(_text("]"))
            return True
        if not opener.active:
            block.append_child(_text("]"))
            self.brackets = opener.previous
            return True
        is_image = opener.image
        save = self.pos
        matched = False
        destination = None
        title = None
        if self.peek() == "(":
            self.pos += 1
            self.spnl()
            destination = self.parse_link_destination()
            if destination is not None:
                self.spnl()
                if self.subject[self.pos - 1] in " \t\n\x0b\x0c\r":
                    title = self.parse_link_title()
                self.spnl()
                if self.peek() == ")":
                    self.pos += 1
                    matched = True
            if not matched:
                self.pos = save
                destination = None
                title = None
        if not matched:
            before_label = self.pos
            label_length = self.parse_link_label()
            reference = None
            if label_length > 2:
                reference = self.subject[before_label:
                                         before_label + label_length]
            elif not opener.bracket_after:
                reference = self.subject[opener.index:start]
            if label_length == 0:
                self.pos = save
            if reference:
                link = self.refmap.get(normalize_label(reference))
                if link is not None:
                    destination, title = link
                    matched = True
        if matched:
            node = Node("image" if is_image else "link")
            node.destination = destination
            node.title = title or ""
            if is_image:
                node.source = self.subject[opener.index - 1:self.pos]
            child = opener.node.next
            while child is not None:
                following = child.next
                node.append_child(child)
                child = following
            block.append_child(node)
            self.process_emphasis(opener.previous_delimiter)
            self.brackets = opener.previous
            opener.node.unlink()
            if not is_image:
                earlier = self.brackets
                while earlier is not None:
                    if not earlier.image:
                        earlier.active = False
                    earlier = earlier.previous
            return True
        if "footnotes" in self.extensions and \
                self.footnote_reference(opener, start):
            return True
        self.brackets = opener.previous
        self.pos = start
        block.append_child(_text("]"))
        return True

    def footnote_reference(self, opener, start):
        """cmark-gfm's footnote reference: an unmatched ``[`` (or ``![``,
        whose ``!`` stays text) whose text begins with ``^`` and holds more
        than the ``^``, read as a reference to the label between ``[^`` and
        ``]`` (resolved once the whole document is read)."""
        first = opener.node.next
        if first is None or first.kind != "text" or \
                not first.literal.startswith("^") or \
                (len(first.literal) < 2 and first.next is None):
            return False
        node = Node("footnote_reference")
        node.label = self.subject[opener.index + 2:start - 1]
        self.process_emphasis(opener.previous_delimiter)
        child = opener.node.next
        while child is not None:
            following = child.next
            child.unlink()
            child = following
        opener.node.insert_after(node)
        if opener.image:
            # ``![^label]``: the ``!`` stays as text before the reference.
            node.insert_before(_text("!"))
        opener.node.unlink()
        self.brackets = opener.previous
        self.pos = start
        return True

    # -- autolinks, HTML, entities, text ------------------------------------

    def parse_autolink(self, block):
        email = self.match(_EMAIL_AUTOLINK)
        if email is not None:
            node = Node("link")
            node.destination = "mailto:" + email[1:-1]
            node.title = ""
            node.append_child(_text(email[1:-1]))
            block.append_child(node)
            return True
        uri = self.match(_AUTOLINK)
        if uri is not None:
            node = Node("link")
            node.destination = uri[1:-1]
            node.title = ""
            node.append_child(_text(uri[1:-1]))
            block.append_child(node)
            return True
        return False

    def _next_index(self, terminator, start):
        """Where ``terminator`` next occurs in the subject at or after
        ``start``, or -1: each search is remembered, so a construct that is
        never closed is not searched for to the end once per ``<``."""
        known = self._terminators.get(terminator)
        if known is not None:
            searched_from, found = known
            if searched_from <= start and (found == -1 or found >= start):
                return found
        found = self.subject.find(terminator, start)
        self._terminators[terminator] = (start, found)
        return found

    def _html_tag_length(self):
        """The length of the inline HTML at the position -- an open or
        closing tag, a comment, a processing instruction, a declaration or
        a CDATA section -- or 0."""
        subject = self.subject
        pos = self.pos
        if subject.startswith("<!--", pos):
            if subject.startswith("<!-->", pos):
                return 5
            if subject.startswith("<!--->", pos):
                return 6
            end = self._next_index("-->", pos + 4)
            return end + 3 - pos if end != -1 else 0
        if subject.startswith("<?", pos):
            end = self._next_index("?>", pos + 2)
            return end + 2 - pos if end != -1 else 0
        if subject.startswith("<![CDATA[", pos):
            end = self._next_index("]]>", pos + 9)
            return end + 3 - pos if end != -1 else 0
        if subject.startswith("<!", pos):
            letter = subject[pos + 2:pos + 3]
            if not (letter.isascii() and letter.isalpha()):
                return 0
            end = self._next_index(">", pos + 2)
            return end + 1 - pos if end != -1 else 0
        found = _HTML_ELEMENT_TAG.match(subject, pos)
        return found.end() - pos if found is not None else 0

    def parse_html_tag(self, block):
        length = self._html_tag_length()
        if length == 0:
            return False
        tag = self.subject[self.pos:self.pos + length]
        self.pos += length
        node = Node("html_inline")
        node.literal = tag
        block.append_child(node)
        return True

    def parse_entity(self, block):
        entity = self.match(_ENTITY_HERE)
        if entity is None:
            return False
        block.append_child(_text(decode_entity(entity)))
        return True

    def parse_www_autolink(self, block):
        """GFM's extended www autolink, at a ``w``: ``www.`` and a valid
        domain, at the start of the text or after whitespace, ``*``, ``_``,
        ``~`` or ``(``, never inside an open bracket."""
        subject = self.subject
        pos = self.pos
        if self.brackets is not None or not subject.startswith("www.", pos):
            return False
        if pos > 0 and subject[pos - 1] not in "*_~(" and \
                subject[pos - 1] not in _ASCII_SPACE:
            return False
        link_end = _check_domain(subject, pos, False)
        if link_end == 0:
            return False
        while pos + link_end < len(subject) and \
                subject[pos + link_end] not in _ASCII_SPACE and \
                subject[pos + link_end] != "<":
            link_end += 1
        link_end = _autolink_delimited(subject, pos, link_end)
        if link_end == 0:
            return False
        text = subject[pos:pos + link_end]
        node = Node("link")
        node.destination = "http://" + text
        node.title = ""
        node.append_child(_text(text))
        block.append_child(node)
        self.pos = pos + link_end
        return True

    def parse_scheme_autolink(self, block):
        """GFM's extended URL autolink, at the ``:`` of ``http://``,
        ``https://`` or ``ftp://``: the scheme's letters, already read as
        text, taken back from the text before it; never inside an open
        bracket."""
        subject = self.subject
        pos = self.pos
        if self.brackets is not None or len(subject) - pos < 4 or \
                subject[pos + 1:pos + 3] != "//":
            return False
        rewind = 0
        while rewind < pos and subject[pos - rewind - 1].isascii() and \
                subject[pos - rewind - 1].isalpha():
            rewind += 1
        begin = pos - rewind
        candidate = subject[begin:]
        if not any(len(candidate) > len(scheme)
                   and candidate[:len(scheme)].lower() == scheme
                   and _is_host_char(candidate[len(scheme)])
                   for scheme in _AUTOLINK_SCHEMES):
            return False
        domain = _check_domain(subject, pos + 3, True)
        if domain == 0:
            return False
        link_end = 3 + domain
        while pos + link_end < len(subject) and \
                subject[pos + link_end] not in _ASCII_SPACE and \
                subject[pos + link_end] != "<":
            link_end += 1
        link_end = _autolink_delimited(subject, pos, link_end)
        if link_end == 0:
            return False
        scheme_text = subject[begin:pos]
        last = block.last_child
        if last is None or last.kind != "text" or \
                not last.literal.endswith(scheme_text):
            return False
        last.literal = last.literal[:len(last.literal) - len(scheme_text)]
        if last.literal == "":
            last.unlink()
        text = subject[begin:pos + link_end]
        node = Node("link")
        node.destination = text
        node.title = ""
        node.append_child(_text(text))
        block.append_child(node)
        self.pos = pos + link_end
        return True

    def parse_string(self, block):
        text = self.match(_MAIN_TEXT_AUTOLINK if "autolink" in
                          self.extensions else _MAIN_TEXT)
        if text is None:
            return False
        block.append_child(_text(text))
        return True


# ---------------------------------------------------------------------------
# After the inlines: text merged, extended autolinks, footnotes
# ---------------------------------------------------------------------------

# Extended autolinks, as cmark-gfm's autolink extension defines them: a
# ``www.`` link or a ``http://`` / ``https://`` / ``ftp://`` link read in the
# inline pass (never inside an open bracket), an email address -- optionally
# written as ``mailto:`` or ``xmpp:`` -- read from the text afterwards.
_AUTOLINK_SCHEMES = ("http://", "https://", "ftp://")
_ASCII_SPACE = " \t\n\x0b\x0c\r"


def _is_host_char(char):
    """A character a domain may hold: not whitespace, not punctuation
    (ASCII punctuation, or Unicode's P categories)."""
    if is_unicode_whitespace(char):
        return False
    if ord(char) < 128:
        return char not in _ASCII_PUNCTUATION
    return not unicodedata.category(char).startswith("P")


def _is_ascii_alnum(char):
    return char.isascii() and char.isalnum()


def _check_domain(text, start, allow_short):
    """The length of the domain beginning at ``text[start]``, or 0 when it
    is not one: an underscore in either of its last two segments rejects it;
    a ``www.`` domain (``allow_short`` false) needs a period."""
    size = len(text) - start
    dots = 0
    before = 0
    current = 0
    index = 1
    while index < size - 1:
        char = text[start + index]
        if char == "\\" and index < size - 2:
            index += 1
            char = text[start + index]
        if char == "_":
            current += 1
        elif char == ".":
            before = current
            current = 0
            dots += 1
        elif not _is_host_char(char) and char != "-":
            break
        index += 1
    if before > 0 or current > 0:
        return 0
    if allow_short:
        return index
    return index if dots else 0


def _autolink_delimited(text, start, length):
    """The length of the autolink ``text[start:start + length]`` once its
    trailing delimiters are left out: ``<`` ends it; trailing ``?``, ``!``,
    ``.``, ``,``, ``:``, ``*``, quotes, ``_`` and ``~`` are dropped; a
    closing parenthesis only while there are more closing than opening
    ones; a trailing ``;`` with the entity-like name before it."""
    opening = closing = 0
    for index in range(length):
        char = text[start + index]
        if char == "<":
            length = index
            break
        if char == "(":
            opening += 1
        elif char == ")":
            closing += 1
    while length > 0:
        char = text[start + length - 1]
        if char == ")":
            if closing <= opening:
                return length
            closing -= 1
            length -= 1
        elif char in "?!.,:*\"'_~":
            length -= 1
        elif char == ";":
            new_end = length - 2
            while new_end > 0 and text[start + new_end].isascii() and \
                    text[start + new_end].isalpha():
                new_end -= 1
            if 0 <= new_end < length - 2 and text[start + new_end] == "&":
                length = new_end
            else:
                length -= 1
        else:
            return length
    return length


def _protocol_before(data, colon, window_start, protocol):
    """Whether ``protocol`` (``mailto:`` / ``xmpp:``) ends at the colon at
    ``colon``, lying within the scan window, and begins the window or
    follows a character that is not alphanumeric."""
    begin = colon + 1 - len(protocol)
    if begin < window_start or data[begin:colon + 1] != protocol:
        return False
    if begin == window_start:
        return True
    return not _is_ascii_alnum(data[begin - 1])


def _email_autolinks(node):
    """Split the text node ``node`` at each email address it holds, each
    becoming a link (``mailto:`` unless written with ``mailto:`` or
    ``xmpp:``)."""
    data = node.literal
    start = 0
    offset = 0
    remaining = len(data)
    current = node
    while offset < remaining:
        at = data.find("@", start + offset, start + remaining)
        if at < 0:
            break
        max_rewind = at - (start + offset)
        auto_mailto = True
        is_xmpp = False
        dots = 0
        while True:
            rewind = 0
            while rewind < max_rewind:
                char = data[start + offset + max_rewind - rewind - 1]
                if _is_ascii_alnum(char) or char in ".+-_":
                    rewind += 1
                    continue
                if char == ":":
                    colon = start + offset + max_rewind - rewind - 1
                    if _protocol_before(data, colon, start + offset,
                                        "mailto:"):
                        auto_mailto = False
                        rewind += 1
                        continue
                    if _protocol_before(data, colon, start + offset,
                                        "xmpp:"):
                        auto_mailto = False
                        is_xmpp = True
                        rewind += 1
                        continue
                break
            if rewind == 0:
                break
            link_end = 1
            retry = False
            limit = remaining - offset - max_rewind
            while link_end < limit:
                char = data[start + offset + max_rewind + link_end]
                if _is_ascii_alnum(char):
                    link_end += 1
                    continue
                if char == "@":
                    offset += max_rewind + 1
                    max_rewind = link_end - 1
                    retry = True
                    break
                if char == "." and link_end < limit - 1 and _is_ascii_alnum(
                        data[start + offset + max_rewind + link_end + 1]):
                    dots += 1
                elif char == "/" and is_xmpp:
                    link_end += 1
                    continue
                elif char not in "-_":
                    break
                link_end += 1
            if retry:
                continue
            break
        if rewind == 0:
            offset += max_rewind + 1
            continue
        last = data[start + offset + max_rewind + link_end - 1]
        if link_end < 2 or dots == 0 or \
                (not (last.isascii() and last.isalpha()) and last != "."):
            offset += max_rewind + link_end
            continue
        link_end = _autolink_delimited(data, start + offset + max_rewind,
                                       link_end)
        if link_end == 0:
            offset += max_rewind + 1
            continue
        begin = start + offset + max_rewind - rewind
        end = start + offset + max_rewind + link_end
        link = Node("link")
        link.destination = ("mailto:" if auto_mailto else "") + data[
            begin:end]
        link.title = ""
        link.append_child(_text(data[begin:end]))
        post = _text(data[end:start + remaining])
        current.literal = data[start:begin]
        current.insert_after(link)
        link.insert_after(post)
        current = post
        consumed = offset + max_rewind + link_end
        start += consumed
        remaining -= consumed
        offset = 0


def _text_outside_links(root):
    """The text nodes of ``root`` not inside a link or an image, found in
    one walk that carries whether it is inside one -- never a climb to the
    root from each node, which deep nesting would make quadratic."""
    found = []
    stack = [(root, False)]
    while stack:
        node, inside = stack.pop()
        if node.kind == "text":
            if not inside:
                found.append(node)
            continue
        inside = inside or node.kind in ("link", "image")
        stack.extend((child, inside) for child in reversed(node.children()))
    return found


def _extended_email_autolinks(root):
    for node in _text_outside_links(root):
        _email_autolinks(node)
    for node in list(root.walk()):
        if node.kind == "text" and node.literal == "" and \
                node.parent is not None:
            node.unlink()


def _merge_text(parent):
    """Adjacent text children of ``parent`` merged into one: each run's
    literals joined once, never grown by repeated concatenation."""
    child = parent.first_child
    while child is not None:
        following = child.next
        if child.kind == "text" and following is not None and \
                following.kind == "text":
            parts = [child.literal]
            while following is not None and following.kind == "text":
                parts.append(following.literal)
                after = following.next
                following.unlink()
                following = after
            child.literal = "".join(parts)
        child = child.next


def _resolve_footnotes(root):
    """Number the referenced footnote definitions by first reference and
    take every definition out of the tree; a reference to a label nothing
    defines becomes its text. Returns ``(numbered, unused, undefined)``."""
    definitions = {}
    for node in list(root.walk()):
        if node.kind == "footnote_definition":
            key = normalize_label("[" + node.label + "]")
            if key not in definitions:
                definitions[key] = node
    numbered = []
    numbers = {}
    undefined = []
    for node in list(root.walk()):
        if node.kind != "footnote_reference":
            continue
        key = normalize_label("[" + node.label + "]")
        definition = definitions.get(key)
        if definition is None:
            block = node.parent
            while block is not None and block.line == 0:
                block = block.parent
            undefined.append((node.label,
                              block.line if block is not None else 0))
            node.insert_before(_text("[^" + node.label + "]"))
            node.unlink()
            continue
        if key not in numbers:
            numbered.append(definition)
            numbers[key] = len(numbered)
            definition.number = numbers[key]
        node.number = numbers[key]
    # Every definition not numbered -- one nothing references, or a second
    # definition of a label -- is left out of the document.
    unused = []
    for node in list(root.walk()):
        if node.kind == "footnote_definition":
            if node.number is None:
                unused.append(node)
            node.unlink()
    for node in list(root.walk()):
        if node.first_child is not None:
            _merge_text(node)
    return numbered, unused, undefined


def _task_items(root):
    """GFM task list items: an item whose first block is a paragraph that
    begins with ``[ ]``, ``[x]`` or ``[X]`` followed by whitespace."""
    for node in root.walk():
        if node.kind != "item":
            continue
        first = node.first_child
        if first is None or first.kind != "paragraph":
            continue
        match = _TASK_MARKER.match(first._content)
        if match is None:
            continue
        node.checked = match.group(1) != " "
        first._content = first._content[match.end():]


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

_LINE_ENDING = re.compile(r"\r\n|\n|\r")


def split_front_matter(text):
    """``(front matter text or None, the rest, lines the front matter
    occupies)``: a YAML block is the file's first line ``---`` (trailing
    spaces allowed) through the next line that is ``---`` or ``...``."""
    lines = _LINE_ENDING.split(text)
    if not lines or lines[0].rstrip(" \t") != "---":
        return None, text, 0
    for index in range(1, len(lines)):
        if lines[index].rstrip(" \t") in ("---", "..."):
            front = "\n".join(lines[1:index])
            rest_start = 0
            consumed = 0
            for _ in range(index + 1):
                match = _LINE_ENDING.search(text, rest_start)
                if match is None:
                    rest_start = len(text)
                    break
                rest_start = match.end()
                consumed += 1
            return front, text[rest_start:], index + 1
    return None, text, 0


def parse_markdown(text, extensions=EXTENSIONS):
    """Parse Markdown ``text`` (already decoded) by the profile with
    ``extensions`` (a subset of :data:`EXTENSIONS`; empty for CommonMark
    alone): its front matter split off first, then the document's blocks
    and inlines. Returns a :class:`MarkdownDocument`."""
    extensions = frozenset(extensions)
    unknown = extensions - EXTENSIONS
    if unknown:
        raise ValueError("unknown Markdown extension(s): %s"
                         % ", ".join(sorted(unknown)))
    front, body, front_lines = (split_front_matter(text)
                                if "front_matter" in extensions
                                else (None, text, 0))
    parser = _BlockParser(front_lines, extensions)
    lines = _LINE_ENDING.split(body)
    count = len(lines)
    if body.endswith(("\n", "\r")):
        count -= 1
    for index in range(count):
        parser.incorporate_line(lines[index])
    parser.finish(front_lines + count)
    root = parser.doc
    if "tasklist" in extensions:
        _task_items(root)
    for node in list(root.walk()):
        if node.kind in ("paragraph", "heading", "table_cell"):
            parser.inlines.parse(node, node._content)
            node._content = ""
    for node in list(root.walk()):
        if node.first_child is not None:
            _merge_text(node)
    if "autolink" in extensions:
        _extended_email_autolinks(root)
    footnotes, unused, undefined = _resolve_footnotes(root)
    return MarkdownDocument(root, front, front_lines, footnotes, unused,
                            undefined)
