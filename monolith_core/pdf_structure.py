"""monolith_core.pdf_structure -- the structure a tagged PDF declares
(Qt-free).

A tagged PDF carries, beside what its pages draw, the logical structure its
author declared (ISO 32000-1, 14.7-14.8): a tree of structure elements --
paragraphs, headings, lists, tables, notes, figures -- in reading order,
each naming the marked content on the pages that is its text. This module
reads that tree (:func:`read_tree`) and builds from it, with the glyphs the
reading layer read (``pdf_content``), the blocks an import converts
(:func:`tagged_blocks`): structure the author declared, read -- the basis
``"tagged"`` -- never inferred.

**Reading the tree.** The structure tree root's kids are walked in order,
each element's type mapped through the root's ``/RoleMap`` to a standard
structure type (14.8.4); its page (``/Pg``, inherited from its parent), its
content -- marked-content identifiers on its page, marked-content
references (``/MCR``: a page and an identifier, numbered in the page's
content or a form XObject's, ``/Stm``) and object references (``/OBJR``: an
annotation, a link's target) -- its ``/Lang``, ``/Alt`` and
``/ActualText``, and its attributes (``/A``, and the classes ``/C`` names in
the root's ``/ClassMap``; 14.7.5): list numbering, table cell spans, and
the layout attributes this reader uses (writing mode, text decoration).
The walk is iterative and bounded: elements counted against
``ImportLimits.max_pdf_objects``, nesting at most :data:`MAX_DEPTH` deep,
role mapping at most :data:`MAX_ROLE_HOPS` long; an element met twice, or
a tree that is not one, is refused as a whole (:class:`StructureRejected`),
and the importer reads the file from its layout instead.

**Building blocks.** Grouping elements (``Document``, ``Part``, ``Art``,
``Sect``, ``Div``, ...) pass their blocks through; ``P``, ``H``-``H6``,
``Caption``, ``TOCI``, ``BibEntry``, ``Formula`` and a ``Lbl`` outside a
list item are paragraphs or headings (``H``'s level is its depth in
``Sect`` elements); ``Code`` is code where it stands among blocks, and part
of the text where it stands within a paragraph (it is inline-level); ``L`` /
``LI`` / ``Lbl`` / ``LBody`` are lists (ordered when its ``ListNumbering``
names numbers or letters, or when its first label is an enumerator), their
items, the item's marker and its blocks; ``Table`` / ``TR`` / ``TH`` /
``TD`` (and ``THead`` / ``TBody`` / ``TFoot``) are tables, rows (a header
row in ``THead`` or of ``TH`` cells alone) and cells with their spans;
``BlockQuote`` is a quotation; ``Figure`` is a figure, its alternate text
kept; ``Note`` is a note, attached where a raised run on its page reads its
label (``pdf_layout.attach_notes``) and otherwise a paragraph. Inline
elements (``Span``, ``Link``, ``Quote``, ``Reference``, ...) style the text
of the block they stand in -- a link's target, decorations, a language --
and a block element met inside a paragraph ends that paragraph's part
before it. Text is assembled from the element's glyphs
(``pdf_layout.assemble``), in the direction its writing mode states, else
the one its characters show; ``/ActualText`` replaces it. Glyphs on a page
that no element names and that are not artifacts are reconstructed from
their layout and placed after that page's tagged blocks -- the basis
``"layout"``, said so.
"""

from .import_limits import ImportLimitError
from .pdf_fonts import text_string
from .pdf_layout import (
    ENUMERATOR as _ENUMERATOR,
    Block,
    Inline,
    Run,
    assemble,
    attach_notes,
    group_lists,
    layout_pages,
    walk as _walk,
)
from .pdf_objects import Name, PdfRejected, Ref, String

# How deeply structure elements may nest, and how long a chain of role
# mappings may be: far above any real document's, bounding a crafted one.
MAX_DEPTH = 64
MAX_ROLE_HOPS = 64

# The standard structure types (ISO 32000-1, 14.8.4).
STANDARD_TYPES = frozenset((
    "Document", "Part", "Art", "Sect", "Div", "BlockQuote", "Caption", "TOC",
    "TOCI", "Index", "NonStruct", "Private", "P", "H", "H1", "H2", "H3",
    "H4", "H5", "H6", "L", "LI", "Lbl", "LBody", "Table", "TR", "TH", "TD",
    "THead", "TBody", "TFoot", "Span", "Quote", "Note", "Reference",
    "BibEntry", "Code", "Link", "Annot", "Ruby", "RB", "RT", "RP", "Warichu",
    "WT", "WP", "Figure", "Formula", "Form"))
_GROUPING = frozenset(("Document", "Part", "Art", "Sect", "Div",
                       "NonStruct", "Private", "TOC", "Index", "THead",
                       "TBody", "TFoot", "LBody"))
_PARAGRAPHS = frozenset(("P", "Caption", "TOCI", "BibEntry", "Formula",
                         "Lbl"))
_HEADINGS = {"H1": 1, "H2": 2, "H3": 3, "H4": 4, "H5": 5, "H6": 6}
_INLINE = frozenset(("Span", "Quote", "Link", "Reference", "Annot", "Ruby",
                     "RB", "RT", "RP", "Warichu", "WT", "WP", "Form"))
# ListNumbering values that number or letter a list (14.8.5.5).
_ORDERED_NUMBERING = frozenset((b"Decimal", b"UpperRoman", b"LowerRoman",
                                b"UpperAlpha", b"LowerAlpha"))


class StructureRejected(PdfRejected):
    """The file's structure tree cannot be read as a tree: the importer
    reads the file from its layout instead, and says why."""


class Content:
    """A marked-content sequence an element names: its ``page``, the
    ``stream`` its identifier is numbered in (a form XObject's object
    number; None for the page's own content) and its ``mcid``."""

    __slots__ = ("page", "stream", "mcid")

    def __init__(self, page, stream, mcid):
        self.page = page
        self.stream = stream
        self.mcid = mcid


class Element:
    """One structure element: its standard ``role`` (None when its type
    maps to none) and its ``declared`` type, its ``page``, ``lang``, ``alt``
    and ``actual_text``, its ``attributes`` (``{owner: {key: value}}``),
    the ``link`` target its object references give (a URI), and its
    ``kids`` (elements and :class:`Content`, in order)."""

    __slots__ = ("role", "declared", "page", "lang", "alt", "actual_text",
                 "attributes", "link", "kids")

    def __init__(self, role, declared, page):
        self.role = role
        self.declared = declared
        self.page = page
        self.lang = None
        self.alt = None
        self.actual_text = None
        self.attributes = {}
        self.link = None
        self.kids = []

    def attribute(self, owner, key):
        return self.attributes.get(owner, {}).get(key)


class Tree:
    """A structure tree read: its top ``elements``, the ``count`` of
    elements, the declared types no standard type was found for
    (``unknown``, by name), and the marked-content references into form
    XObjects it holds (``stream_references``)."""

    __slots__ = ("elements", "count", "unknown", "stream_references")

    def __init__(self):
        self.elements = []
        self.count = 0
        self.unknown = {}
        self.stream_references = 0


def _name(value):
    return bytes(value).decode("latin-1") if isinstance(value, Name) \
        else None


def _text(pdf, value):
    value = pdf.resolve(value)
    if isinstance(value, (String, bytes)) and not isinstance(value, Name):
        return text_string(value)
    return None


def read_tree(pdf, limits):
    """The :class:`Tree` the file's structure tree root declares, or None
    when it declares none (an untagged file). Raises
    :class:`StructureRejected` for a tree this reader cannot read as one,
    and ``ImportLimitError`` past the objects budget."""
    catalog = pdf.catalog()
    root = pdf.resolve(catalog.get(b"StructTreeRoot"))
    if not isinstance(root, dict):
        return None
    role_map = pdf.resolve(root.get(b"RoleMap"))
    role_map = role_map if isinstance(role_map, dict) else {}
    class_map = pdf.resolve(root.get(b"ClassMap"))
    class_map = class_map if isinstance(class_map, dict) else {}
    pages = pdf.page_numbers()
    tree = Tree()
    seen = set()
    # (item, parent element or None, inherited page, depth)
    stack = [(item, None, None, 1)
             for item in reversed(_kids(pdf, root.get(b"K")))]
    while stack:
        item, parent, page, depth = stack.pop()
        reference = item if isinstance(item, Ref) else None
        value = pdf.resolve(item)
        if isinstance(value, int) and not isinstance(value, bool):
            if parent is not None and page is not None:
                parent.kids.append(Content(page, None, value))
            continue
        if not isinstance(value, dict):
            continue
        kind = pdf.resolve(value.get(b"Type"))
        if kind == b"MCR":
            mcr_page = _page_of(pdf, value, pages, page)
            mcid = pdf.resolve(value.get(b"MCID"))
            stream = value.get(b"Stm")
            if isinstance(stream, Ref):
                tree.stream_references += 1
            if parent is not None and mcr_page is not None and isinstance(
                    mcid, int) and not isinstance(mcid, bool):
                parent.kids.append(Content(
                    mcr_page, stream[0] if isinstance(stream, Ref) else None,
                    mcid))
            continue
        if kind == b"OBJR":
            if parent is not None:
                target = _link_target(pdf, value.get(b"Obj"))
                if target is not None and parent.link is None:
                    parent.link = target
            continue
        if b"S" not in value:
            continue
        if reference is not None:
            if reference[0] in seen:
                raise StructureRejected("PDF structure tree names an "
                                        "element twice")
            seen.add(reference[0])
        if depth > MAX_DEPTH:
            raise StructureRejected("PDF structure tree is too deep")
        tree.count += 1
        if tree.count > limits.max_pdf_objects:
            raise ImportLimitError("PDF objects", tree.count,
                                   limits.max_pdf_objects)
        declared = _name(pdf.resolve(value.get(b"S"))) or ""
        role = _standard_role(pdf, declared, role_map)
        if role is None:
            tree.unknown[declared] = tree.unknown.get(declared, 0) + 1
        element = Element(role, declared, _page_of(pdf, value, pages, page))
        element.lang = _text(pdf, value.get(b"Lang"))
        element.alt = _text(pdf, value.get(b"Alt"))
        element.actual_text = _text(pdf, value.get(b"ActualText"))
        element.attributes = _attributes(pdf, value, class_map)
        if parent is None:
            tree.elements.append(element)
        else:
            parent.kids.append(element)
        for kid in reversed(_kids(pdf, value.get(b"K"))):
            stack.append((kid, element, element.page, depth + 1))
    return tree


def _kids(pdf, value):
    value_resolved = pdf.resolve(value)
    if isinstance(value_resolved, list):
        return list(value_resolved)
    if value is None:
        return []
    return [value]


def _page_of(pdf, value, pages, inherited):
    page = value.get(b"Pg")
    if isinstance(page, Ref) and page[0] in pages:
        return pages[page[0]]
    return inherited


def _standard_role(pdf, declared, role_map):
    """The standard structure type ``declared`` maps to through the role
    map, or None."""
    role = declared
    for _hop in range(MAX_ROLE_HOPS):
        if role in STANDARD_TYPES:
            return role
        mapped = _name(pdf.resolve(role_map.get(role.encode("latin-1"))))
        if mapped is None or mapped == role:
            return None
        role = mapped
    return None


def _attributes(pdf, value, class_map):
    """``{owner: {key: value}}`` of an element's attribute objects and
    those of its classes -- the element's own taking precedence."""
    objects = []
    classes = pdf.resolve(value.get(b"C"))
    for name in (classes if isinstance(classes, list) else [classes]):
        name = pdf.resolve(name)
        if isinstance(name, Name):
            entry = pdf.resolve(class_map.get(bytes(name)))
            objects.extend(entry if isinstance(entry, list) else [entry])
    own = pdf.resolve(value.get(b"A"))
    objects.extend(own if isinstance(own, list) else [own])
    out = {}
    for obj in objects:
        obj = pdf.resolve(obj)
        if not isinstance(obj, dict):
            continue
        owner = _name(pdf.resolve(obj.get(b"O")))
        if owner is None:
            continue
        table = out.setdefault(owner, {})
        for key, entry in obj.items():
            if key != b"O":
                table[bytes(key).decode("latin-1")] = pdf.resolve(entry)
    return out


def _link_target(pdf, annotation):
    """The URI a link annotation's action opens, or None."""
    annotation = pdf.resolve(annotation)
    if not isinstance(annotation, dict) or \
            pdf.resolve(annotation.get(b"Subtype")) != b"Link":
        return None
    action = pdf.resolve(annotation.get(b"A"))
    if isinstance(action, dict) and pdf.resolve(action.get(b"S")) == b"URI":
        uri = pdf.resolve(action.get(b"URI"))
        if isinstance(uri, (String, bytes)) and not isinstance(uri, Name):
            text = bytes(uri).decode("latin-1").strip()
            return text or None
    return None


# -- blocks -----------------------------------------------------------------

class Structure:
    """What :func:`tagged_blocks` built: its ``blocks`` in reading order,
    and per page the glyphs no element names that were read from layout
    (``untagged``), those left out as ``artifacts``, and those ``outside``
    the displayed page."""

    __slots__ = ("blocks", "untagged", "artifacts", "outside")

    def __init__(self):
        self.blocks = []
        self.untagged = {}
        self.artifacts = {}
        self.outside = {}


class _Remainder:
    """A page's glyphs and images that no element names, read as a page
    for layout."""

    __slots__ = ("glyphs", "images", "width", "height")

    def __init__(self, page, glyphs, images):
        self.glyphs = glyphs
        self.images = images
        self.width = page.width
        self.height = page.height


def tagged_blocks(tree, pages):
    """The :class:`Structure` of the read ``tree`` over ``pages``
    (``(number, pdf_content.PageText)`` pairs, the pages imported)."""
    builder = _Builder(pages)
    result = Structure()
    for element in tree.elements:
        result.blocks.extend(builder.blocks(element, _PLAIN_CONTEXT, 0))
    attached = attach_notes(builder.notes, result.blocks)
    result.blocks = _without(result.blocks, attached)
    remainder = []
    for number, page in pages:
        glyphs = []
        for g in page.glyphs:
            if id(g) in builder.used:
                continue
            if g.outside:
                result.outside[number] = result.outside.get(number, 0) + 1
            elif g.artifact:
                result.artifacts[number] = \
                    result.artifacts.get(number, 0) + 1
            else:
                glyphs.append(g)
        images = [i for i in page.images if id(i) not in builder.used
                  and not i.artifact and not i.outside]
        if glyphs or images:
            result.untagged[number] = len(glyphs)
            remainder.append((number, _Remainder(page, glyphs, images)))
    if remainder:
        for block in group_lists(layout_pages(remainder).blocks):
            # After the last tagged block of its page or an earlier one.
            position = 0
            for index, placed in enumerate(result.blocks):
                if placed.page is not None and placed.page <= block.page:
                    position = index + 1
            result.blocks.insert(position, block)
    return result


def _without(blocks, removed):
    """``blocks`` with the ``removed`` ones taken out, containers searched
    through."""
    out = []
    for block in blocks:
        if any(block is r for r in removed):
            continue
        block.children = _without(block.children, removed)
        out.append(block)
    return out


# An inline context: (link target, underline, strike-through, language).
_PLAIN_CONTEXT = (None, False, False, None)


def _contents(element):
    """Every :class:`Content` an element names, its kids' included, in
    order."""
    stack = [element]
    while stack:
        current = stack.pop()
        if isinstance(current, Content):
            yield current
            continue
        stack.extend(reversed(current.kids))


class _Builder:
    """Blocks built from elements (see the module documentation)."""

    def __init__(self, pages):
        self.glyphs = {}
        self.images = {}
        self.page_of = {}
        for number, page in pages:
            for g in page.glyphs:
                self.page_of[id(g)] = number
                if g.mcid is not None:
                    self.glyphs.setdefault((number, g.stream, g.mcid),
                                           []).append(g)
            for image in page.images:
                self.page_of[id(image)] = number
                if image.mcid is not None:
                    self.images.setdefault(
                        (number, image.stream, image.mcid), []).append(image)
        self.used = set()
        self.notes = []

    @staticmethod
    def context(element, outer):
        """The inline context inside ``element``: its link, its
        decoration, its language, over the ``outer`` one."""
        link, underline, strike, lang = outer
        if element.link is not None:
            link = element.link
        decoration = element.attribute("Layout", "TextDecorationType")
        if decoration == b"Underline":
            underline = True
        elif decoration == b"LineThrough":
            strike = True
        if element.lang:
            lang = element.lang
        return (link, underline, strike, lang)

    def content(self, item):
        """The glyphs and images of a marked-content sequence, marked
        used."""
        key = (item.page, item.stream, item.mcid)
        glyphs = self.glyphs.get(key, [])
        images = self.images.get(key, [])
        for thing in glyphs + images:
            self.used.add(id(thing))
        return glyphs, images

    def blocks(self, element, context, sections):
        """The blocks of ``element`` (see the module documentation);
        ``sections`` counts the ``Sect`` elements around it."""
        role = element.role
        context = self.context(element, context)
        if role in _HEADINGS or role == "H":
            level = _HEADINGS.get(role, min(6, max(1, sections)))
            return self.text_blocks(element, context, "heading", level,
                                    sections)
        if role in _PARAGRAPHS or role in _INLINE or role == "Code":
            kind = "code" if role == "Code" else "paragraph"
            return self.text_blocks(element, context, kind, None, sections)
        if role == "L":
            return [self.list_block(element, context, sections)]
        if role == "LI":
            # An item outside a list: a list of that one item.
            holder = self.container("list", element)
            holder.children = [self.item_block(element, context, sections)]
            holder.box = holder.children[0].box
            holder.ordered = bool(holder.children[0].marker) and bool(
                _ENUMERATOR.match(holder.children[0].marker))
            return [holder]
        if role == "Table":
            return [self.table_block(element, context, sections)]
        if role == "BlockQuote":
            quote = self.container("quotation", element)
            quote.children = self.children(element, context, sections)
            quote.box = _union([c.box for c in _walk(quote.children)])
            return [quote] if quote.children else []
        if role == "Figure":
            return [self.figure_block(element)]
        if role == "Note":
            return self.note_blocks(element)
        return self.children(element, context,
                             sections + (1 if role == "Sect" else 0))

    def children(self, element, context, sections):
        """An element's blocks from its kids: its own content and inline
        kids as paragraphs, between its block kids."""
        out = []
        pending = []
        for kid in element.kids:
            if isinstance(kid, Content) or kid.role in _INLINE:
                pending.append(kid)
                continue
            if pending:
                out.extend(self.paragraph_from(pending, element, context,
                                               sections))
                pending = []
            out.extend(self.blocks(kid, context, sections))
        if pending:
            out.extend(self.paragraph_from(pending, element, context,
                                           sections))
        return out

    def paragraph_from(self, items, element, context, sections):
        """A paragraph of ``items`` -- content and inline kids of
        ``element`` -- with its attributes."""
        holder = Element("P", "P", element.page)
        holder.kids = list(items)
        holder.attributes = element.attributes
        return self.text_blocks(holder, context, "paragraph", None,
                                sections)

    def gather(self, element, context, glyphs, inline, nested, sections):
        """Collect an element's glyphs in order, with what its inline
        structure says of each; the figures and block elements met inside
        are built into ``nested``, in order."""
        for kid in element.kids:
            if isinstance(kid, Content):
                kid_glyphs, kid_images = self.content(kid)
                facts = Inline(*context)
                for g in kid_glyphs:
                    glyphs.append(g)
                    inline[id(g)] = facts
                for image in kid_images:
                    nested.append(Block("figure", self.page_of[id(image)],
                                        image.box, image=image,
                                        basis="tagged"))
                continue
            if kid.role in _INLINE or kid.role == "Code":
                # Code is inline-level (14.8.4.4): within a paragraph it is
                # part of the paragraph's text.
                self.gather(kid, self.context(kid, context), glyphs, inline,
                            nested, sections)
                continue
            nested.extend(self.blocks(kid, context, sections))

    def text_blocks(self, element, context, kind, level, sections):
        """A text block of ``element``'s glyphs, then the blocks nested in
        it."""
        glyphs = []
        inline = {}
        nested = []
        self.gather(element, context, glyphs, inline, nested, sections)
        out = []
        if glyphs:
            text = assemble(glyphs, _writing_direction(element), inline)
            if element.actual_text is not None:
                text = _replaced(text, element.actual_text)
            if text.runs:
                block = Block(kind, self.page_of[id(glyphs[0])], text.box,
                              text=text, basis="tagged",
                              size=_median_size(glyphs))
                block.level = level
                out.append(block)
        out.extend(nested)
        return out

    def container(self, kind, element):
        return Block(kind, element.page, None, basis="tagged")

    def list_block(self, element, context, sections):
        container = self.container("list", element)
        numbering = element.attribute("List", "ListNumbering")
        for kid in element.kids:
            if isinstance(kid, Element) and kid.role == "LI":
                container.children.append(
                    self.item_block(kid, context, sections))
                continue
            if isinstance(kid, Element) and kid.role == "L":
                blocks = [self.list_block(kid, context, sections)]
            elif isinstance(kid, Element):
                blocks = self.blocks(kid, context, sections)
            else:
                blocks = self.paragraph_from([kid], element, context,
                                             sections)
            if blocks:
                # Content directly in a list: an item of its own.
                item = self.container("list_item", element)
                item.children = blocks
                item.box = _union([c.box for c in _walk(blocks)])
                container.children.append(item)
        markers = [item.marker for item in container.children
                   if item.marker]
        # Ordered when its numbering names numbers or letters, or when its
        # labels are enumerators (a producer may state no numbering for a
        # lettered list).
        container.ordered = numbering in _ORDERED_NUMBERING or (
            bool(markers) and bool(_ENUMERATOR.match(markers[0])))
        container.box = _union([c.box for c in _walk(container.children)])
        return container

    def item_block(self, element, context, sections):
        item = self.container("list_item", element)
        for kid in element.kids:
            if isinstance(kid, Element) and kid.role == "Lbl":
                for block in self.text_blocks(kid, context, "paragraph",
                                              None, sections):
                    if block.kind == "paragraph" and item.marker is None \
                            and block.text is not None:
                        item.marker = block.text.plain.strip()
                    else:
                        item.children.append(block)
            elif isinstance(kid, Element):
                item.children.extend(self.blocks(kid, context, sections))
            else:
                item.children.extend(self.paragraph_from(
                    [kid], element, context, sections))
        item.box = _union([c.box for c in _walk(item.children)])
        return item

    def table_block(self, element, context, sections):
        table = self.container("table", element)
        for kid, header in _rows(element):
            row = self.container("table_row", kid)
            cells = [c for c in kid.kids
                     if isinstance(c, Element) and c.role in ("TH", "TD")]
            row.header = header or (bool(cells) and all(
                c.role == "TH" for c in cells))
            for cell_element in cells:
                cell = self.container("table_cell", cell_element)
                cell.children = self.children(cell_element, context,
                                              sections)
                cell.row_span = _span(
                    cell_element.attribute("Table", "RowSpan"))
                cell.col_span = _span(
                    cell_element.attribute("Table", "ColSpan"))
                cell.box = _union([c.box for c in _walk(cell.children)])
                row.children.append(cell)
            if row.children:
                table.children.append(row)
        table.box = _union([c.box for c in _walk(table.children)])
        return table

    def figure_block(self, element):
        images = []
        glyphs = []
        for item in _contents(element):
            kid_glyphs, kid_images = self.content(item)
            glyphs.extend(kid_glyphs)
            images.extend(kid_images)
        first = images[0] if images else (glyphs[0] if glyphs else None)
        page = self.page_of[id(first)] if first is not None \
            else element.page
        figure = Block("figure", page,
                       _union([t.box for t in images + glyphs]),
                       basis="tagged")
        figure.images = images
        figure.image = images[0] if images else None
        figure.glyphs = len(glyphs)
        figure.alt = element.alt
        return figure

    def note_blocks(self, element):
        """A note: one paragraph of its whole text, its label first, and a
        candidate to attach where its label is referenced on its page."""
        label_glyphs = []
        for kid in element.kids:
            if isinstance(kid, Element) and kid.role == "Lbl":
                for item in _contents(kid):
                    key = (item.page, item.stream, item.mcid)
                    label_glyphs.extend(self.glyphs.get(key, []))
                break
        glyphs = []
        for item in _contents(element):
            glyphs.extend(self.content(item)[0])
        if not glyphs:
            return []
        text = assemble(glyphs, _writing_direction(element))
        if element.actual_text is not None:
            text = _replaced(text, element.actual_text)
        if not text.runs:
            return []
        note = Block("paragraph", self.page_of[id(glyphs[0])], text.box,
                     text=text, basis="tagged", size=_median_size(glyphs))
        label = assemble(label_glyphs).plain.strip() if label_glyphs \
            else ""
        if label and text.plain.lstrip().startswith(label):
            self.notes.append((note, label))
        return [note]


def _rows(table):
    """A table's rows, in order, each with whether it stands in the
    table's head: rows directly in it, and in its ``THead``, ``TBody`` and
    ``TFoot``."""
    out = []
    for kid in table.kids:
        if not isinstance(kid, Element):
            continue
        if kid.role == "TR":
            out.append((kid, False))
        elif kid.role in ("THead", "TBody", "TFoot"):
            for row in kid.kids:
                if isinstance(row, Element) and row.role == "TR":
                    out.append((row, kid.role == "THead"))
    return out


def _span(value):
    return value if isinstance(value, int) and not isinstance(
        value, bool) and value > 1 else None


def _writing_direction(element):
    """The paragraph direction an element's writing mode states (14.8.5.4,
    ``WritingMode``), or None."""
    mode = element.attribute("Layout", "WritingMode")
    if mode == b"RlTb":
        return "rtl"
    if mode == b"LrTb":
        return "ltr"
    return None


def _replaced(text, actual):
    """``text`` with its runs replaced by the element's ``/ActualText`` --
    the exact replacement for its content (14.9.4) -- styled as its first
    run."""
    first = text.runs[0] if text.runs else None
    text.runs = [Run(actual, first.bold if first else False,
                     first.italic if first else False, None,
                     first.lang if first else None,
                     first.link if first else None)] if actual else []
    return text


def _median_size(glyphs):
    sizes = sorted(g.size for g in glyphs)
    return sizes[len(sizes) // 2] if sizes else 0.0


def _union(boxes):
    boxes = [b for b in boxes if b is not None]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))
