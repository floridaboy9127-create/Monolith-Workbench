"""monolith_core.odf_changes -- an OpenDocument text's tracked changes,
resolved into a view.

The tracked-changes layer of an OpenDocument import (OpenDocument 1.3,
Part 3, section 5.5). A text's changes are recorded apart from its flow: each
``text:changed-region`` of a ``text:tracked-changes`` element (in the body,
or in a header or footer) holds one change -- an insertion, a deletion or a
format change -- with who made it and when; the flow marks where each lies,
an insertion or format change by a range (``text:change-start`` ...
``text:change-end``), a deletion by a point (``text:change``) where the
deleted content, kept in its region, stood.

:func:`apply_view` rewrites a parsed part (a ``safe_xml`` tree) into one of
the two views an import offers (``import_adapter.REVISION_VIEWS``):

* ``current`` -- every change accepted, the text as it now reads: inserted
  content stays, deleted content is absent;
* ``original`` -- every change rejected, the text as it read before:
  inserted content is removed -- a removed range that crossed paragraphs
  joins them, the joined paragraph keeping the element (and so the style)
  of the one the range began in, as a reconstructed deletion keeps its
  host's -- and deleted content is restored at its mark exactly as section
  5.5.5 states: at a mark inside a paragraph or heading, the host is split
  there, its first part continuing with the content of the first deleted
  paragraph and the content of the last deleted paragraph continuing with
  its second part, which takes the last deleted element's kind; at a mark
  between blocks, the deleted blocks are inserted there.

Content a view leaves out is not dropped: it is kept where it stood, inside
an element of :data:`NS_VIEW` named :data:`OMITTED` (``change``, ``kind``
and ``level`` attributes; ``level`` ``"block"`` for blocks removed between
blocks, ``"inline"`` for text removed inside a paragraph, which holds the
text-level content of what was removed), for the importer to keep as
content the view omits. A format change records no previous formatting
(section 5.5.6), so both views show the current formatting; it is counted.

A change of a kind the standard does not define (LibreOffice's
``text:UnknownChange``) keeps its content in both views and is counted. A
mark naming no change, a range with one end, a change id defined twice,
and a change whose removal would join different structures (a paragraph to
a table, or across list items of different lists) are recorded as
:attr:`ViewResult.problems` ``(code, detail)``; each is resolved as far as
it can be and never guessed: an unknown mark or a lone range end is
removed, the content around it kept, and structures that cannot join stay
apart. Qt-free.
"""

from .safe_xml import XmlElement


NS_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
NS_OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_XML = "http://www.w3.org/XML/1998/namespace"
NS_TABLE = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
NS_DRAW = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
NS_STYLE = "urn:oasis:names:tc:opendocument:xmlns:style:1.0"

# The element holding content a view leaves out.
NS_VIEW = "urn:monolith:import:odf-change-view"
OMITTED = "omitted"

CURRENT = "current"
ORIGINAL = "original"
INSERTION = "insertion"
DELETION = "deletion"
FORMAT_CHANGE = "format-change"
_KINDS = (INSERTION, DELETION, FORMAT_CHANGE)

PROBLEM_UNKNOWN = "odt.revision.unknown_change"
PROBLEM_UNDEFINED_KIND = "odt.revision.undefined_kind"
PROBLEM_UNENDED = "odt.revision.unended"
PROBLEM_DUPLICATE = "odt.revision.duplicate_id"
PROBLEM_CROSSES = "odt.revision.crosses_structure"

# Paragraph-like elements, whose content is text-level.
_PARAGRAPHS = frozenset(((NS_TEXT, "p"), (NS_TEXT, "h")))
# The containers whose content is blocks (section 5.5.8.2 lists where the
# marks may stand; these are its block containers).
_BLOCK_CONTAINERS = frozenset((
    (NS_OFFICE, "text"), (NS_TEXT, "section"), (NS_TEXT, "note-body"),
    (NS_TEXT, "list-item"), (NS_TEXT, "list-header"), (NS_TEXT, "deletion"),
    (NS_TEXT, "index-body"), (NS_TEXT, "index-title"),
    (NS_TABLE, "table-cell"), (NS_TABLE, "covered-table-cell"),
    (NS_DRAW, "text-box"), (NS_OFFICE, "annotation"),
    (NS_STYLE, "header"), (NS_STYLE, "header-first"),
    (NS_STYLE, "header-left"), (NS_STYLE, "footer"),
    (NS_STYLE, "footer-first"), (NS_STYLE, "footer-left")))
# Containers two parts of which a removed range may join: a list with a list
# (its items), an item with an item (its paragraphs).
_JOINABLE = frozenset(((NS_TEXT, "list"), (NS_TEXT, "list-item")))
_MARKS = ("change", "change-start", "change-end")


def _name(element):
    return (element.namespace, element.local)


def _is_mark(element):
    return element.namespace == NS_TEXT and element.local in _MARKS


def _twin(element):
    """A new element with ``element``'s name, attributes and source position,
    and no children."""
    twin = XmlElement(element.namespace, element.local, element.qname,
                      dict(element.attributes), element.offset,
                      element.line, element.column, element.namespaces)
    twin.end_offset = element.end_offset
    return twin


def _copy(element):
    """A deep copy of ``element``."""
    copy = _twin(element)
    copy.children = [_copy(c) if isinstance(c, XmlElement) else c
                     for c in element.children]
    return copy


def _text_level(elements):
    """The text-level content of ``elements``: a paragraph's children, the
    text-level content of a container's elements, and a text-level element
    as it is."""
    out = []
    for element in elements:
        if not isinstance(element, XmlElement):
            continue
        if _name(element) in _PARAGRAPHS:
            out.extend(element.children)
        elif _name(element) in _BLOCK_CONTAINERS or _name(element) in (
                (NS_TEXT, "list"), (NS_TABLE, "table"),
                (NS_TABLE, "table-row"), (NS_TABLE, "table-rows"),
                (NS_TABLE, "table-header-rows"),
                (NS_TABLE, "table-row-group")):
            out.extend(_text_level(element.elements()))
        else:
            out.append(element)
    return out


class ChangeRegion:
    """One ``text:changed-region``: its ``id``, ``kind`` (insertion,
    deletion or format change; None for a region holding none of them --
    such as the ``text:UnknownChange`` LibreOffice writes for a change the
    standard has no element for -- whose element is ``other``), the
    ``creator`` and ``date`` of its change-info, the ``element`` itself and,
    for a deletion, its deleted ``content`` (the elements after its
    change-info)."""

    __slots__ = ("id", "kind", "creator", "date", "element", "content",
                 "other")

    def __init__(self, element, region_id):
        self.element = element
        self.id = region_id
        self.kind = None
        self.other = next((c.qname for c in element.elements()), None)
        self.creator = self.date = None
        self.content = ()
        for child in element.elements():
            if child.namespace == NS_TEXT and child.local in _KINDS:
                self.kind = child.local
                info = child.child(NS_OFFICE, "change-info")
                if info is not None:
                    creator = info.child(NS_DC, "creator")
                    date = info.child(NS_DC, "date")
                    self.creator = creator.text().strip() or None \
                        if creator is not None else None
                    self.date = date.text().strip() or None \
                        if date is not None else None
                self.content = tuple(
                    c for c in child.elements()
                    if not c.is_(NS_OFFICE, "change-info"))
                break


def read_regions(roots):
    """``(regions, problems)``: every change region of the parsed parts
    ``roots``, by id (``text:id``, else ``xml:id``); of an id defined twice
    the first is kept and the second reported."""
    regions = {}
    problems = []
    for root in roots:
        if root is None:
            continue
        stack = [root]
        while stack:
            element = stack.pop()
            if element.is_(NS_TEXT, "tracked-changes"):
                for region in element.children_named(NS_TEXT,
                                                     "changed-region"):
                    region_id = region.attr(NS_TEXT, "id") or \
                        region.attr(NS_XML, "id")
                    if region_id is None:
                        continue
                    if region_id in regions:
                        problems.append((PROBLEM_DUPLICATE, region_id))
                        continue
                    regions[region_id] = ChangeRegion(region, region_id)
                continue
            stack.extend(reversed(element.elements()))
    return regions, problems


class ViewResult:
    """What :func:`apply_view` resolved: ``counts`` of the changes by kind
    (``inserted``, ``deleted``, ``formatting``, and ``undefined`` -- changes
    of no kind the standard defines, whose content both views keep) and
    ``problems``."""

    __slots__ = ("counts", "problems")

    def __init__(self):
        self.counts = {"inserted": 0, "deleted": 0, "formatting": 0,
                       "undefined": 0}
        self.problems = []


class _Tree:
    """A tree with each element's parent kept, for editing it in place."""

    def __init__(self, root):
        self.root = root
        self._parents = {}
        self._index(root)

    def _index(self, element):
        stack = [element]
        while stack:
            current = stack.pop()
            for child in current.children:
                if isinstance(child, XmlElement):
                    self._parents[id(child)] = (child, current)
                    stack.append(child)

    def parent(self, element):
        entry = self._parents.get(id(element))
        return entry[1] if entry is not None and entry[0] is element \
            else None

    def adopt(self, parent, children):
        """Record ``parent`` as the parent of ``children`` (and index their
        subtrees)."""
        for child in children:
            if isinstance(child, XmlElement):
                self._parents[id(child)] = (child, parent)
                self._index(child)

    def ancestors(self, element):
        """``element``'s ancestors, nearest first, up to the root."""
        out = []
        current = self.parent(element)
        while current is not None:
            out.append(current)
            current = self.parent(current)
        return out

    def split_at(self, mark, top, produced):
        """Remove ``mark`` and split each of its ancestors below ``top`` at
        it: the ancestor keeps what precedes the mark and a twin placed
        right after it holds what follows. Returns the index in ``top`` at
        which the part after the mark begins; the elements made or split
        are added to ``produced``."""
        parent = self.parent(mark)
        index = parent.children.index(mark)
        del parent.children[index]
        while parent is not top:
            twin = _twin(parent)
            twin.children = parent.children[index:]
            del parent.children[index:]
            self.adopt(twin, twin.children)
            grand = self.parent(parent)
            position = grand.children.index(parent)
            grand.children.insert(position + 1, twin)
            self.adopt(grand, [twin])
            self._parents[id(twin)] = (twin, grand)
            produced.add(id(parent))
            produced.add(id(twin))
            index = position + 1
            parent = grand
        return index


def _join(tree, container, index, result, change_id):
    """Join ``container.children[index - 1]`` and ``[index]`` -- the parts
    of paragraphs (or of lists of them) a removal left side by side: two
    paragraph-like parts become the first, holding both contents; two parts
    of one joinable container join their last and first children in turn.
    Parts of different structures stay apart, reported. Returns the index
    in the first part's children at which the second's content begins (for
    a paragraph), or None when nothing was joined."""
    if index <= 0 or index >= len(container.children):
        return None
    left, right = container.children[index - 1], container.children[index]
    if not (isinstance(left, XmlElement) and isinstance(right, XmlElement)):
        return None
    if _name(left) in _PARAGRAPHS and _name(right) in _PARAGRAPHS:
        at = len(left.children)
        left.children.extend(right.children)
        tree.adopt(left, right.children)
        del container.children[index]
        return at
    if _name(left) == _name(right) and _name(left) in _JOINABLE:
        at_children = len(left.children)
        left.children.extend(right.children)
        tree.adopt(left, right.children)
        del container.children[index]
        return _join(tree, left, at_children, result, change_id)
    result.problems.append((PROBLEM_CROSSES, change_id))
    return None


def _prune(tree, container, produced):
    """Remove the elements a split made that were left empty (an original
    empty paragraph is kept)."""
    kept = []
    for child in container.children:
        if isinstance(child, XmlElement) and id(child) in produced:
            _prune(tree, child, produced)
            if not child.children:
                continue
        kept.append(child)
    container.children[:] = kept


def _omitted(mark, region, level, children):
    wrapper = XmlElement(NS_VIEW, OMITTED, "monolith:" + OMITTED,
                         {"change": region.id, "kind": region.kind,
                          "level": level},
                         mark.offset, mark.line, mark.column, mark.namespaces)
    wrapper.end_offset = mark.end_offset
    wrapper.children = list(children)
    return wrapper


def _marks(root):
    """The change marks of ``root``'s flow, in document order (none inside a
    ``text:tracked-changes`` element, which holds the changes, or inside
    content a view already omits)."""
    out = []
    stack = [root]
    while stack:
        element = stack.pop()
        if element.is_(NS_TEXT, "tracked-changes") or \
                element.is_(NS_VIEW, OMITTED):
            continue
        if _is_mark(element):
            out.append(element)
            continue
        stack.extend(reversed(element.elements()))
    return out


def _is_block_level(tree, mark):
    parent = tree.parent(mark)
    return parent is not None and _name(parent) in _BLOCK_CONTAINERS


def _lowest_common(tree, first, second):
    chain = tree.ancestors(first)
    others = set(id(a) for a in tree.ancestors(second))
    for ancestor in chain:
        if id(ancestor) in others:
            return ancestor
    return None


def _remove(tree, mark):
    parent = tree.parent(mark)
    if parent is not None:
        parent.children.remove(mark)


def _deletion(tree, mark, region, view, result):
    result.counts["deleted"] += 1
    parent = tree.parent(mark)
    index = parent.children.index(mark)
    block = _name(parent) in _BLOCK_CONTAINERS
    content = [_copy(c) for c in region.content]
    if view == CURRENT:
        wrapper = _omitted(mark, region, "block" if block else "inline",
                           content if block else _text_level(content))
        parent.children[index] = wrapper
        tree.adopt(parent, [wrapper])
        return
    if block or not content:
        parent.children[index:index + 1] = content
        tree.adopt(parent, content)
        return
    host = next((a for a in tree.ancestors(mark)
                 if _name(a) in _PARAGRAPHS), None)
    top = tree.parent(host) if host is not None else None
    if host is None or top is None:
        result.problems.append((PROBLEM_CROSSES, region.id))
        parent.children[index:index + 1] = _text_level(content)
        tree.adopt(parent, parent.children)
        return
    produced = set()
    at = tree.split_at(mark, top, produced)
    top.children[at:at] = content
    tree.adopt(top, content)
    # The last deleted part continues with the host's second part, then the
    # host's first part continues with the first deleted part.
    _join(tree, top, at + len(content), result, region.id)
    _join(tree, top, at, result, region.id)
    _prune(tree, top, produced)


def _insertion_cut(tree, start, end, region, result):
    """Remove the inserted range ``start`` ... ``end`` (the original view),
    keeping it where it stood as omitted content."""
    top = _lowest_common(tree, start, end)
    if top is None:
        result.problems.append((PROBLEM_UNENDED, region.id))
        _remove(tree, start)
        _remove(tree, end)
        return
    block = tree.parent(start) is top and tree.parent(end) is top \
        and _name(top) in _BLOCK_CONTAINERS
    produced = set()
    first = tree.split_at(start, top, produced)
    last = tree.split_at(end, top, produced)
    removed = top.children[first:last]
    del top.children[first:last]
    if block:
        wrapper = _omitted(start, region, "block", removed)
        top.children.insert(first, wrapper)
        tree.adopt(top, [wrapper])
        _prune(tree, top, produced)
        return
    wrapper = _omitted(start, region, "inline", _text_level(removed)
                       if _name(top) in _BLOCK_CONTAINERS else removed)
    if _name(top) in _BLOCK_CONTAINERS:
        left = top.children[first - 1] if first > 0 else None
        at = _join(tree, top, first, result, region.id)
        if at is not None and left is not None:
            holder = left
            while _name(holder) in _JOINABLE and holder.elements():
                holder = holder.elements()[-1]
            if _name(holder) in _PARAGRAPHS:
                position = min(at, len(holder.children)) \
                    if holder is left else len(holder.children)
                holder.children.insert(position, wrapper)
                tree.adopt(holder, [wrapper])
                _prune(tree, top, produced)
                return
        top.children.insert(first, _omitted(start, region, "block",
                                            removed))
        tree.adopt(top, top.children)
    else:
        top.children.insert(first, wrapper)
        tree.adopt(top, [wrapper])
    _prune(tree, top, produced)


def apply_view(root, regions, view):
    """Rewrite the parsed part ``root`` in place into ``view``
    (:data:`CURRENT` or :data:`ORIGINAL`) of the changes ``regions`` (from
    :func:`read_regions`); a :class:`ViewResult`. Content restored from a
    deletion may itself hold marks of other changes; they are resolved in
    turn."""
    if view not in (CURRENT, ORIGINAL):
        raise ValueError("no view of tracked changes named %r" % (view,))
    result = ViewResult()
    tree = _Tree(root)
    for _pass in range(len(regions) + 2):
        marks = _marks(root)
        if not marks:
            break
        ends = {}
        for mark in marks:
            if mark.local == "change-end":
                ends.setdefault(mark.attr(NS_TEXT, "change-id"), mark)
        paired = set()
        for mark in reversed(marks):
            change_id = mark.attr(NS_TEXT, "change-id")
            region = regions.get(change_id)
            if mark.local == "change-end":
                if id(mark) not in paired and region is not None \
                        and not any(m.local == "change-start" and
                                    m.attr(NS_TEXT, "change-id") == change_id
                                    for m in marks):
                    result.problems.append((PROBLEM_UNENDED, change_id))
                    _remove(tree, mark)
                continue
            if region is not None and region.kind is None:
                # A change of no kind the standard defines: its content is
                # what both views show; its marks are not content.
                result.counts["undefined"] += 1
                result.problems.append((PROBLEM_UNDEFINED_KIND,
                                        "%s %s" % (change_id, region.other)))
                _remove(tree, mark)
                end = ends.get(change_id)
                if mark.local == "change-start" and end is not None:
                    paired.add(id(end))
                    _remove(tree, end)
                continue
            if region is None:
                result.problems.append((PROBLEM_UNKNOWN, change_id or ""))
                _remove(tree, mark)
                end = ends.get(change_id)
                if mark.local == "change-start" and end is not None:
                    paired.add(id(end))
                    _remove(tree, end)
                continue
            if mark.local == "change":
                if region.kind == DELETION:
                    _deletion(tree, mark, region, view, result)
                else:
                    result.counts["formatting" if region.kind ==
                                  FORMAT_CHANGE else "inserted"] += 1
                    _remove(tree, mark)
                continue
            end = ends.get(change_id)
            if end is None:
                result.problems.append((PROBLEM_UNENDED, change_id))
                _remove(tree, mark)
                continue
            paired.add(id(end))
            if region.kind == FORMAT_CHANGE:
                result.counts["formatting"] += 1
                _remove(tree, mark)
                _remove(tree, end)
            elif region.kind == INSERTION:
                result.counts["inserted"] += 1
                if view == CURRENT:
                    _remove(tree, mark)
                    _remove(tree, end)
                else:
                    _insertion_cut(tree, mark, end, region, result)
            else:
                result.problems.append((PROBLEM_UNKNOWN, change_id))
                _remove(tree, mark)
                _remove(tree, end)
    return result
