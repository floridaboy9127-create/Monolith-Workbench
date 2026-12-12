"""monolith_core.odf_styles -- an OpenDocument text's styles, resolved.

The style layer every OpenDocument import reads through (OpenDocument 1.3,
Part 3, chapter 16; the element and attribute grammar is the OASIS RelaxNG
schema's). :meth:`OdfStyles.from_package` reads the styles of ``styles.xml``
(when the package has one) and ``content.xml``:

* **Font faces** (``office:font-face-decls``, in both parts): each face's
  family (``svg:font-family``, its CSS quotes removed), generic family and
  pitch (:class:`OdfFontFace`). A name declared differently in the two parts
  is reported and the ``styles.xml`` declaration kept.
* **Styles** by family: the default style of each family
  (``style:default-style``), the common styles (``office:styles``) and the
  automatic styles -- those of ``content.xml``, which only the document's
  content uses, and those of ``styles.xml``, which only its master pages,
  headers and footers use. A name is looked up in the automatic styles of
  the part it is used in, then among the common styles. Of two styles with
  one name and family in one place, the first is kept and the second
  reported.
* **Inheritance** (:meth:`OdfStyles.resolve`): a style's formatting is the
  default style of its family, then its parent chain from the root, then
  its own properties -- each attribute of each properties element
  (``style:text-properties``, ``style:paragraph-properties`` ...) taking the
  last value in that order, and each child element of a properties element
  (tab stops, a background image ...) the last element of that name. A
  parent that names no style of the family ends the chain and is reported;
  a cycle is cut where it is found and reported. A font size stated as a
  percentage (``fo:font-size="120%"``) or as an amount added
  (``style:font-size-rel``) is taken against the size it inherits
  (:meth:`ResolvedStyle.font_size_pt`); every other value is returned as
  written.
* **List styles** (``text:list-style``) and the **outline style**
  (``text:outline-style``, the numbering of headings): each level's kind
  (number, bullet, image), number format, prefix and suffix, the levels it
  displays, its start value, its bullet character, its text style, and its
  list-level properties and label alignment (:class:`OdfListLevel`).
* **Page layouts** (``style:page-layout``, over the document's
  ``style:default-page-layout``) and **master pages**
  (``style:master-page``): a page layout's properties and its header and
  footer properties (:class:`OdfPageLayout`); a master page's page layout,
  next master page, and its header and footer regions -- default, left and
  first -- as elements, in document order (:class:`OdfMasterPage`).

Lengths are read by :func:`length_pt`, in PostScript points (72 to the
inch): the units the schema's ``length`` allows are ``cm``, ``mm``, ``in``,
``pt``, ``pc`` and ``px``; a ``px`` length, which depends on the viewing
device, is not an absolute length and reads as None.

Nothing here raises for a document's own inconsistencies: each is recorded
in :attr:`OdfStyles.problems` as ``(code, detail)``, for the adapter to
report. Qt-free.
"""

import re


NS_OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
NS_STYLE = "urn:oasis:names:tc:opendocument:xmlns:style:1.0"
NS_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
NS_FO = "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
NS_SVG = "urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"

# Where a style is used: the document's content, or its master pages,
# headers and footers.
CONTENT = "content"
STYLES = "styles"

# The problems recorded.
PROBLEM_CYCLE = "odt.style.cycle"
PROBLEM_MISSING_PARENT = "odt.style.missing_parent"
PROBLEM_DUPLICATE = "odt.style.duplicate"
PROBLEM_FONT_CONFLICT = "odt.style.font_face_conflict"
PROBLEM_UNRESOLVED_SIZE = "odt.style.relative_size_without_base"

# The schema's length: a number and one of its six units (px excluded from
# absolute lengths), and its percent.
_LENGTH = re.compile(r"\A\s*(-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))"
                     r"(cm|mm|in|pt|pc|px)\s*\Z")
_PERCENT = re.compile(r"\A\s*(-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))%\s*\Z")
_POINTS_PER_UNIT = {"in": 72.0, "cm": 72.0 / 2.54, "mm": 72.0 / 25.4,
                    "pt": 1.0, "pc": 12.0}
# The font-size attributes of each script: (size, amount added).
_FONT_SIZE = {"": ("font-size", "font-size-rel"),
              "asian": ("font-size-asian", "font-size-rel-asian"),
              "complex": ("font-size-complex", "font-size-rel-complex")}
# The header and footer regions of a master page, in the schema's order.
REGIONS = ("header", "header-left", "header-first", "footer",
           "footer-left", "footer-first")
# The list-level elements, and the kind each is.
_LEVEL_KINDS = {"list-level-style-number": "number",
                "list-level-style-bullet": "bullet",
                "list-level-style-image": "image",
                "outline-level-style": "number"}


def length_pt(value):
    """The ODF length ``value`` (``"2.5cm"``, ``"12pt"`` ...) in PostScript
    points, or None when it is not an absolute length (a ``px`` length, a
    percentage, anything else)."""
    if value is None:
        return None
    match = _LENGTH.match(value)
    if match is None or match.group(2) == "px":
        return None
    return float(match.group(1)) * _POINTS_PER_UNIT[match.group(2)]


def percent(value):
    """The ODF percentage ``value`` (``"120%"``) as a number (120.0), or
    None when it is not one."""
    if value is None:
        return None
    match = _PERCENT.match(value)
    return float(match.group(1)) if match is not None else None


def _key(element):
    """An element's name as ``safe_xml`` keys attributes:
    ``"namespace local"``."""
    return "%s %s" % (element.namespace, element.local)


def _style_attr(element, local):
    return element.attr(NS_STYLE, local)


class OdfFontFace:
    """One ``style:font-face``: its ``name``, the ``family`` it selects
    (``svg:font-family``, unquoted; None when it states none), its
    ``generic`` family (``roman``, ``swiss`` ...) and ``pitch``
    (``fixed``, ``variable``)."""

    __slots__ = ("name", "family", "generic", "pitch")

    def __init__(self, element):
        self.name = _style_attr(element, "name")
        family = element.attr(NS_SVG, "font-family")
        if family is not None:
            family = family.strip()
            if len(family) >= 2 and family[0] == family[-1] \
                    and family[0] in "'\"":
                family = family[1:-1]
        self.family = family
        self.generic = _style_attr(element, "font-family-generic")
        self.pitch = _style_attr(element, "font-pitch")

    def _signature(self):
        return (self.family, self.generic, self.pitch)


class _Properties:
    """The properties elements of a style (or of a list level): for each
    element's local name (``text-properties`` ...), its attributes and its
    child elements by name."""

    __slots__ = ("attributes", "children")

    def __init__(self, element):
        self.attributes = {}
        self.children = {}
        if element is None:
            return
        for child in element.elements():
            if child.namespace != NS_STYLE or \
                    not child.local.endswith("-properties"):
                continue
            attributes = self.attributes.setdefault(child.local, {})
            attributes.update(child.attributes)
            elements = self.children.setdefault(child.local, {})
            for grandchild in child.elements():
                elements[_key(grandchild)] = grandchild


class OdfStyle:
    """One ``style:style`` or ``style:default-style``: its ``name`` (None
    for a default style), ``family``, ``display_name``, ``parent_name``,
    ``next_style_name``, ``list_style_name``, ``master_page_name``,
    ``default_outline_level`` (an int, or None), ``class_name``, where it is
    defined (``place``: ``"default"``, ``"common"``, or the part --
    :data:`CONTENT`, :data:`STYLES` -- of an automatic style), and the
    ``element`` itself."""

    __slots__ = ("name", "family", "display_name", "parent_name",
                 "next_style_name", "list_style_name", "master_page_name",
                 "default_outline_level", "class_name", "place", "element",
                 "_properties")

    def __init__(self, element, place):
        self.element = element
        self.place = place
        self.name = _style_attr(element, "name")
        self.family = _style_attr(element, "family")
        self.display_name = _style_attr(element, "display-name")
        self.parent_name = _style_attr(element, "parent-style-name")
        self.next_style_name = _style_attr(element, "next-style-name")
        self.list_style_name = _style_attr(element, "list-style-name")
        self.master_page_name = _style_attr(element, "master-page-name")
        level = _style_attr(element, "default-outline-level")
        self.default_outline_level = int(level) if level is not None \
            and level.strip().isdigit() else None
        self.class_name = _style_attr(element, "class")
        self._properties = _Properties(element)

    @property
    def automatic(self):
        return self.place in (CONTENT, STYLES)


class ResolvedStyle:
    """A style's effective formatting: ``chain`` (the styles applied, the
    family's default style first and the style itself last), and for each
    properties element's local name its attributes (keyed as ``safe_xml``
    keys them, ``"namespace local"``) and child elements by name."""

    __slots__ = ("family", "name", "chain", "attributes", "children",
                 "_owner")

    def __init__(self, owner, family, name, chain):
        self._owner = owner
        self.family = family
        self.name = name
        self.chain = tuple(chain)
        self.attributes = {}
        self.children = {}
        for style in self.chain:
            for kind, attributes in style._properties.attributes.items():
                self.attributes.setdefault(kind, {}).update(attributes)
            for kind, elements in style._properties.children.items():
                self.children.setdefault(kind, {}).update(elements)

    def get(self, kind, namespace, local):
        """The effective value of attribute ``local`` (in ``namespace``) of
        properties element ``kind`` (``"text-properties"`` ...), or
        None."""
        return self.attributes.get(kind, {}).get(
            "%s %s" % (namespace, local))

    def child(self, kind, namespace, local):
        """The effective child element ``local`` of properties element
        ``kind``, or None."""
        return self.children.get(kind, {}).get(
            "%s %s" % (namespace, local))

    def font_size_pt(self, script=""):
        """The effective font size in points (``script``: ``""`` for Latin
        text, ``"asian"``, ``"complex"``): each style in the chain sets an
        absolute size, scales the inherited one by a percentage, or adds to
        it (``style:font-size-rel``). None when no style sets one; a
        relative size with nothing to be relative to is recorded as a
        problem and leaves the size unset."""
        size_name, rel_name = _FONT_SIZE[script]
        size = None
        for style in self.chain:
            own = style._properties.attributes.get("text-properties", {})
            value = own.get("%s %s" % (NS_FO, size_name)) \
                if script == "" else own.get("%s %s" % (NS_STYLE, size_name))
            if value is not None:
                absolute = length_pt(value)
                scale = percent(value)
                if absolute is not None:
                    size = absolute
                elif scale is not None:
                    if size is None:
                        self._owner._problem(PROBLEM_UNRESOLVED_SIZE,
                                             self._describe(style))
                    else:
                        size = size * scale / 100.0
            added = length_pt(own.get("%s %s" % (NS_STYLE, rel_name)))
            if added is not None:
                if size is None:
                    self._owner._problem(PROBLEM_UNRESOLVED_SIZE,
                                         self._describe(style))
                else:
                    size += added
        return size

    @staticmethod
    def _describe(style):
        return "%s style %s" % (style.family,
                                style.name if style.name is not None
                                else "(default)")


class OdfListLevel:
    """One level of a list style (or of the outline style): ``level``
    (1-based), ``kind`` (``"number"``, ``"bullet"``, ``"image"``),
    ``num_format`` (``"1"``, ``"a"``, ``"A"``, ``"i"``, ``"I"``, ``""`` for
    none, or a producer's own; None when it states none), ``num_prefix``,
    ``num_suffix``, ``display_levels`` (how many levels its label shows, 1
    when it does not say), ``start_value`` (1 when it does not say),
    ``bullet_char``, ``text_style_name``, ``properties`` (the attributes of
    ``style:list-level-properties``), ``label_alignment`` (those of its
    ``style:list-level-label-alignment``), ``text_properties`` (those of
    its ``style:text-properties``), and the ``element``."""

    __slots__ = ("level", "kind", "num_format", "num_prefix", "num_suffix",
                 "display_levels", "start_value", "bullet_char",
                 "text_style_name", "properties", "label_alignment",
                 "text_properties", "element")

    def __init__(self, element, level):
        self.element = element
        self.level = level
        self.kind = _LEVEL_KINDS[element.local]
        self.num_format = _style_attr(element, "num-format")
        self.num_prefix = _style_attr(element, "num-prefix")
        self.num_suffix = _style_attr(element, "num-suffix")
        self.display_levels = _positive(
            element.attr(NS_TEXT, "display-levels"), 1)
        self.start_value = _positive(element.attr(NS_TEXT, "start-value"), 1)
        self.bullet_char = element.attr(NS_TEXT, "bullet-char")
        self.text_style_name = element.attr(NS_TEXT, "style-name")
        self.properties = {}
        self.label_alignment = {}
        self.text_properties = {}
        properties = element.child(NS_STYLE, "list-level-properties")
        if properties is not None:
            self.properties = dict(properties.attributes)
            alignment = properties.child(NS_STYLE,
                                         "list-level-label-alignment")
            if alignment is not None:
                self.label_alignment = dict(alignment.attributes)
        text = element.child(NS_STYLE, "text-properties")
        if text is not None:
            self.text_properties = dict(text.attributes)


def _positive(value, default):
    """A positive integer attribute, or ``default`` when it is absent or
    not one."""
    if value is None or not value.strip().isdigit():
        return default
    number = int(value.strip())
    return number if number >= 1 else default


class OdfListStyle:
    """One ``text:list-style`` (or the ``text:outline-style``): its
    ``name``, ``display_name``, where it is defined (``place``, as for
    :class:`OdfStyle`), and ``levels`` -- level number to
    :class:`OdfListLevel` (the first of a level stated twice)."""

    __slots__ = ("name", "display_name", "place", "levels", "element")

    def __init__(self, element, place):
        self.element = element
        self.place = place
        self.name = _style_attr(element, "name")
        self.display_name = _style_attr(element, "display-name")
        self.levels = {}
        for child in element.elements():
            if child.namespace != NS_TEXT or child.local not in _LEVEL_KINDS:
                continue
            level = _positive(child.attr(NS_TEXT, "level"), None)
            if level is not None and level not in self.levels:
                self.levels[level] = OdfListLevel(child, level)

    def level(self, number):
        """Level ``number`` (1-based), or None when the style defines
        none."""
        return self.levels.get(number)


class OdfPageLayout:
    """One ``style:page-layout`` (or the ``style:default-page-layout``): its
    ``name`` (None for the default), ``page_usage``, and the attributes of
    its ``style:page-layout-properties`` (``properties``) and of its header
    and footer styles' ``style:header-footer-properties``
    (``header_properties``, ``footer_properties``; None when it has no such
    style)."""

    __slots__ = ("name", "page_usage", "properties", "header_properties",
                 "footer_properties", "element")

    def __init__(self, element):
        self.element = element
        self.name = _style_attr(element, "name")
        self.page_usage = _style_attr(element, "page-usage")
        self.properties = {}
        properties = element.child(NS_STYLE, "page-layout-properties")
        if properties is not None:
            self.properties = dict(properties.attributes)
        self.header_properties = self._region(element, "header-style")
        self.footer_properties = self._region(element, "footer-style")

    @staticmethod
    def _region(element, local):
        region = element.child(NS_STYLE, local)
        if region is None:
            return None
        properties = region.child(NS_STYLE, "header-footer-properties")
        return dict(properties.attributes) if properties is not None else {}

    def get(self, namespace, local):
        """A page-layout property as written, or None."""
        return self.properties.get("%s %s" % (namespace, local))


class ResolvedPageLayout:
    """A page layout's effective properties: the document's default page
    layout, then the layout's own (``properties``, ``header_properties``,
    ``footer_properties``; the header and footer ones None when neither
    states a header or footer style). :meth:`length_pt` reads one as a
    length."""

    __slots__ = ("name", "page_usage", "properties", "header_properties",
                 "footer_properties")

    def __init__(self, default, own):
        layouts = [layout for layout in (default, own) if layout is not None]
        self.name = own.name if own is not None else None
        self.page_usage = next((layout.page_usage for layout in
                                reversed(layouts) if layout.page_usage),
                               None)
        self.properties = {}
        for layout in layouts:
            self.properties.update(layout.properties)
        self.header_properties = self._merged(layouts, "header_properties")
        self.footer_properties = self._merged(layouts, "footer_properties")

    @staticmethod
    def _merged(layouts, attribute):
        stated = [getattr(layout, attribute) for layout in layouts
                  if getattr(layout, attribute) is not None]
        if not stated:
            return None
        merged = {}
        for properties in stated:
            merged.update(properties)
        return merged

    def get(self, namespace, local):
        return self.properties.get("%s %s" % (namespace, local))

    def length_pt(self, namespace, local):
        """A page-layout property as a length in points, or None."""
        return length_pt(self.get(namespace, local))


class OdfMasterPage:
    """One ``style:master-page``: its ``name``, ``display_name``,
    ``page_layout_name``, ``next_style_name``, and ``regions`` -- each of
    :data:`REGIONS` it has, to its element, in document order."""

    __slots__ = ("name", "display_name", "page_layout_name",
                 "next_style_name", "regions", "element")

    def __init__(self, element):
        self.element = element
        self.name = _style_attr(element, "name")
        self.display_name = _style_attr(element, "display-name")
        self.page_layout_name = _style_attr(element, "page-layout-name")
        self.next_style_name = _style_attr(element, "next-style-name")
        self.regions = {}
        for child in element.elements():
            if child.namespace == NS_STYLE and child.local in REGIONS \
                    and child.local not in self.regions:
                self.regions[child.local] = child


class OdfStyles:
    """The styles of one OpenDocument text (see the module docstring)."""

    def __init__(self, styles_root, content_root):
        self.problems = []
        self._problems_seen = set()
        self.font_faces = {}
        self._defaults = {}
        self._common = {}
        self._automatic = {CONTENT: {}, STYLES: {}}
        self._lists = {"common": {}, CONTENT: {}, STYLES: {}}
        self.outline_style = None
        self.default_page_layout = None
        self.page_layouts = {}
        self.master_pages = {}
        self.master_page_order = ()
        order = []
        for root, part in ((styles_root, STYLES), (content_root, CONTENT)):
            if root is None:
                continue
            self._read_fonts(root.child(NS_OFFICE, "font-face-decls"))
            self._read_common(root.child(NS_OFFICE, "styles"))
            self._read_automatic(root.child(NS_OFFICE, "automatic-styles"),
                                 part)
            masters = root.child(NS_OFFICE, "master-styles")
            if masters is not None:
                for element in masters.children_named(NS_STYLE,
                                                      "master-page"):
                    master = OdfMasterPage(element)
                    if master.name is None:
                        continue
                    if master.name in self.master_pages:
                        self._problem(PROBLEM_DUPLICATE,
                                      "master page %s" % master.name)
                        continue
                    self.master_pages[master.name] = master
                    order.append(master.name)
        self.master_page_order = tuple(order)
        self._chains = {}

    @classmethod
    def from_package(cls, package):
        """The styles of the ``odf_package.OdfPackage`` ``package``: its
        ``styles.xml`` (when present) and ``content.xml``, parsed by the
        package."""
        styles_root = package.xml("styles.xml") \
            if package.has_part("styles.xml") else None
        return cls(styles_root, package.xml("content.xml"))

    def _problem(self, code, detail):
        if (code, detail) not in self._problems_seen:
            self._problems_seen.add((code, detail))
            self.problems.append((code, detail))

    # -- reading --------------------------------------------------------------

    def _read_fonts(self, declarations):
        if declarations is None:
            return
        for element in declarations.children_named(NS_STYLE, "font-face"):
            face = OdfFontFace(element)
            if face.name is None:
                continue
            known = self.font_faces.get(face.name)
            if known is None:
                self.font_faces[face.name] = face
            elif known._signature() != face._signature():
                self._problem(PROBLEM_FONT_CONFLICT, face.name)

    def _add_style(self, table, style, where):
        if style.family is None or style.name is None:
            return
        family = table.setdefault(style.family, {})
        if style.name in family:
            self._problem(PROBLEM_DUPLICATE, "%s %s style %s"
                          % (where, style.family, style.name))
            return
        family[style.name] = style

    def _add_list(self, table, element, place, where):
        style = OdfListStyle(element, place)
        if style.name is None:
            return
        if style.name in table:
            self._problem(PROBLEM_DUPLICATE, "%s list style %s"
                          % (where, style.name))
            return
        table[style.name] = style

    def _read_common(self, styles):
        if styles is None:
            return
        for element in styles.elements():
            if element.is_(NS_STYLE, "style"):
                self._add_style(self._common, OdfStyle(element, "common"),
                                "common")
            elif element.is_(NS_STYLE, "default-style"):
                style = OdfStyle(element, "default")
                if style.family is None:
                    continue
                if style.family in self._defaults:
                    self._problem(PROBLEM_DUPLICATE, "default %s style"
                                  % style.family)
                    continue
                self._defaults[style.family] = style
            elif element.is_(NS_TEXT, "list-style"):
                self._add_list(self._lists["common"], element, "common",
                               "common")
            elif element.is_(NS_TEXT, "outline-style"):
                if self.outline_style is None:
                    self.outline_style = OdfListStyle(element, "common")
                else:
                    self._problem(PROBLEM_DUPLICATE, "outline style")
            elif element.is_(NS_STYLE, "default-page-layout"):
                if self.default_page_layout is None:
                    self.default_page_layout = OdfPageLayout(element)
                else:
                    self._problem(PROBLEM_DUPLICATE, "default page layout")

    def _read_automatic(self, styles, part):
        if styles is None:
            return
        where = "%s automatic" % part
        for element in styles.elements():
            if element.is_(NS_STYLE, "style"):
                self._add_style(self._automatic[part],
                                OdfStyle(element, part), where)
            elif element.is_(NS_TEXT, "list-style"):
                self._add_list(self._lists[part], element, part, where)
            elif element.is_(NS_STYLE, "page-layout"):
                layout = OdfPageLayout(element)
                if layout.name is None:
                    continue
                if layout.name in self.page_layouts:
                    self._problem(PROBLEM_DUPLICATE, "page layout %s"
                                  % layout.name)
                    continue
                self.page_layouts[layout.name] = layout

    # -- styles ---------------------------------------------------------------

    def default_style(self, family):
        """The default style of ``family``, or None."""
        return self._defaults.get(family)

    def style(self, family, name, part=CONTENT):
        """The style ``name`` of ``family`` as it is seen from ``part``
        (:data:`CONTENT` or :data:`STYLES`): that part's automatic style of
        the name, else the common style; None when neither exists."""
        found = self._automatic[part].get(family, {}).get(name)
        if found is None:
            found = self._common.get(family, {}).get(name)
        return found

    def styles(self, family):
        """Every common style of ``family``, in document order."""
        return tuple(self._common.get(family, {}).values())

    def chain(self, family, name, part=CONTENT):
        """The styles ``name`` inherits, root first and the style itself
        last (empty when ``name`` is None or names no style of ``family``).
        A parent naming no style of the family ends the chain, reported; a
        cycle is cut where it is found, reported."""
        key = (family, name, part)
        if key in self._chains:
            return self._chains[key]
        chain = []
        seen = set()
        current = self.style(family, name, part) if name is not None \
            else None
        while current is not None:
            identity = (current.place, current.name)
            if identity in seen:
                self._problem(PROBLEM_CYCLE, "%s style %s"
                              % (family, current.name))
                break
            seen.add(identity)
            chain.append(current)
            parent = current.parent_name
            if parent is None:
                break
            found = self.style(family, parent, part)
            if found is None:
                self._problem(PROBLEM_MISSING_PARENT, "%s style %s: %s"
                              % (family, current.name, parent))
                break
            current = found
        chain.reverse()
        self._chains[key] = tuple(chain)
        return self._chains[key]

    def resolve(self, family, name, part=CONTENT):
        """The effective formatting (:class:`ResolvedStyle`) of the style
        ``name`` of ``family`` used in ``part``: the family's default style,
        then :meth:`chain`. ``name`` None -- content naming no style -- is
        the default style alone."""
        chain = list(self.chain(family, name, part))
        default = self._defaults.get(family)
        if default is not None:
            chain.insert(0, default)
        return ResolvedStyle(self, family, name, chain)

    # -- lists ----------------------------------------------------------------

    def list_style(self, name, part=CONTENT):
        """The list style ``name`` as seen from ``part`` (that part's
        automatic list style, else the common one), or None."""
        found = self._lists[part].get(name)
        if found is None:
            found = self._lists["common"].get(name)
        return found

    # -- pages ----------------------------------------------------------------

    def page_layout(self, name):
        """The effective properties (:class:`ResolvedPageLayout`) of the
        page layout ``name`` over the default page layout; the default
        alone when ``name`` names none."""
        return ResolvedPageLayout(self.default_page_layout,
                                  self.page_layouts.get(name))

    def master_page(self, name):
        """The master page ``name``, or None."""
        return self.master_pages.get(name)

    def font_face(self, name):
        """The font face ``name`` declares, or None."""
        return self.font_faces.get(name)
