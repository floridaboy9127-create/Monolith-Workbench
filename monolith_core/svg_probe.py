"""monolith_core.svg_probe -- validation and intrinsic size of SVG images.

Qt-free.

An SVG is a program for drawing, and Qt's renderer will act on more of it than a
document should allow: measured, it loads a local image file named by a relative
``href`` into the rendered picture, so an imported (or a package-carried) SVG
could pull arbitrary files from the user's disk into a page and an exported PDF.
:func:`validate_svg` is therefore the one gate every SVG passes before any
renderer sees it -- at intake, and again before every canvas decode and every
export -- and it admits only a self-contained, static drawing:

* no document type declaration or entity declaration (no entity expansion, no
  external entities), and no processing instruction (no external stylesheet);
* no ``script``, ``foreignObject``, ``handler`` or ``listener`` element and no
  ``on*`` event attribute;
* every ``href`` is a same-document ``#fragment`` or an embedded PNG or JPEG
  ``data:`` URI, and every CSS ``url(...)`` (in an attribute or a ``style``
  element) is a ``#fragment``; ``@import`` is refused;
* the element count and nesting depth are bounded by
  ``ImportLimits.max_svg_nodes`` and ``max_svg_nesting_depth``;
* the document element is ``svg``.

It also reports the drawing's intrinsic size in points: the root ``width`` and
``height`` (with CSS units -- px at 96 per inch, pt, pc, mm, cm, in; a bare
number is px), completed from the ``viewBox`` aspect when only one is given, or
the ``viewBox`` size itself (in px) when neither is, else the SVG default of 300
by 150 px. Parsing uses the standard library's expat, so this module imports no
Qt and no document model.
"""

import re

from . import safe_xml
from .import_limits import DEFAULT_IMPORT_LIMITS

SVG_MIME = "image/svg+xml"
SVG_NAMESPACE = "http://www.w3.org/2000/svg"

# How many leading bytes signature detection examines for the ``<svg`` root.
_SNIFF_BYTES = 4096

_FORBIDDEN_ELEMENTS = frozenset(("script", "foreignObject", "handler",
                                 "listener"))
_DATA_URI_ALLOWED = ("data:image/png;base64,", "data:image/jpeg;base64,",
                     "data:image/jpg;base64,")
_CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
_LENGTH = re.compile(
    r"^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*"
    r"(px|pt|pc|mm|cm|in|%|em|ex)?\s*$")
_POINTS_PER_UNIT = {None: 0.75, "px": 0.75, "pt": 1.0, "pc": 12.0,
                    "mm": 72.0 / 25.4, "cm": 72.0 / 2.54, "in": 72.0}
_PX_TO_PT = 0.75
_DEFAULT_SIZE_PX = (300.0, 150.0)


class SvgRejected(ValueError):
    """The bytes are not a well-formed, self-contained, static SVG drawing."""


def looks_like_svg(data):
    """True when ``data`` starts (after an optional BOM, whitespace, an XML
    declaration and comments) like an XML document whose leading bytes contain
    an ``<svg`` start tag -- the signature check that routes a file to
    :func:`validate_svg`, which decides everything else."""
    if not isinstance(data, (bytes, bytearray)):
        return False
    head = bytes(data[:_SNIFF_BYTES])
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    head = head.lstrip()
    return head.startswith(b"<") and b"<svg" in head


def validate_svg(data, *, import_limits=DEFAULT_IMPORT_LIMITS):
    """Validate ``data`` as a self-contained static SVG (see the module
    docstring) and return its intrinsic ``(width_pt, height_pt)``. Raises
    :class:`SvgRejected` for anything outside the admitted subset or malformed
    XML, and :class:`import_limits.ImportLimitError` past the node or depth
    budget."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("validate_svg requires bytes, got %s"
                        % type(data).__name__)
    state = _Walk()
    parser = safe_xml.HardenedXmlParser(
        state, max_nodes=import_limits.max_svg_nodes,
        max_depth=import_limits.max_svg_nesting_depth,
        nodes_label="svg nodes", depth_label="svg nesting depth",
        refuse=_refuse, processing_instructions=safe_xml.REFUSE)
    try:
        parser.parse(data)
    except safe_xml.XmlNotWellFormed as ex:
        raise SvgRejected("SVG is not well-formed XML: %s" % ex) from None
    if state.root is None:
        raise SvgRejected("SVG has no document element")
    return state.intrinsic_size()


_REFUSALS = {
    safe_xml.DOCTYPE: "SVG document type declarations are not accepted",
    safe_xml.ENTITY: "SVG entity declarations are not accepted",
    safe_xml.EXTERNAL_ENTITY: "SVG external entities are not accepted",
    safe_xml.INSTRUCTION: "SVG processing instructions are not accepted",
}


def _refuse(kind, detail):
    """The hardened parser's refusal of an XML construct, in SVG's terms."""
    message = _REFUSALS[kind]
    raise SvgRejected(message if detail is None
                      else "%s (%s)" % (message, detail))


class _Walk:
    """The SVG checks of one validation, run on the hardened parser's events
    (which has already applied the node and depth budgets), and what they
    record."""

    def __init__(self):
        self._style_depth = 0
        self.root = None

    # -- structure ----------------------------------------------------------
    def start(self, name, attributes, depth):
        namespace, _sep, local = name.rpartition(" ")
        if self.root is None:
            if local != "svg" or namespace not in ("", SVG_NAMESPACE):
                raise SvgRejected("the document element is not svg")
            self.root = attributes
        if local in _FORBIDDEN_ELEMENTS:
            raise SvgRejected("SVG element <%s> is not accepted" % local)
        for attribute, value in attributes.items():
            attr_local = attribute.rpartition(" ")[2]
            if attr_local.lower().startswith("on"):
                raise SvgRejected(
                    "SVG event attribute %s is not accepted" % attr_local)
            if attr_local == "href":
                _check_href(value)
            _check_css(value)
        if local == "style":
            self._style_depth = depth

    def end(self, _name, depth):
        if self._style_depth == depth:
            self._style_depth = 0

    def text(self, data):
        if self._style_depth:
            _check_css(data)

    # -- size -------------------------------------------------------------
    def intrinsic_size(self):
        width = _length_pt(self.root.get("width"))
        height = _length_pt(self.root.get("height"))
        box = _view_box(self.root.get("viewBox"))
        if width is not None and height is not None:
            return width, height
        if box is not None:
            box_w, box_h = box
            if width is not None:
                return width, width * box_h / box_w
            if height is not None:
                return height * box_w / box_h, height
            return box_w * _PX_TO_PT, box_h * _PX_TO_PT
        default_w = width if width is not None else (
            _DEFAULT_SIZE_PX[0] * _PX_TO_PT)
        default_h = height if height is not None else (
            _DEFAULT_SIZE_PX[1] * _PX_TO_PT)
        return default_w, default_h


def _check_href(value):
    target = value.strip()
    if target.startswith("#"):
        return
    lowered = target.lower()
    if any(lowered.startswith(prefix) for prefix in _DATA_URI_ALLOWED):
        return
    raise SvgRejected(
        "SVG references a resource outside the document (%.60s)" % target)


def _check_css(text):
    if "@import" in text.lower():
        raise SvgRejected("SVG style @import is not accepted")
    for match in _CSS_URL.finditer(text):
        if not match.group(2).strip().startswith("#"):
            raise SvgRejected(
                "SVG style references a resource outside the document "
                "(%.60s)" % match.group(2))


def _length_pt(value):
    """A root ``width``/``height`` in points, or None when absent, relative (a
    percentage or font-relative unit), malformed, or not positive."""
    if value is None:
        return None
    match = _LENGTH.match(value)
    if match is None:
        return None
    unit = match.group(2)
    if unit in ("%", "em", "ex"):
        return None
    points = float(match.group(1)) * _POINTS_PER_UNIT[unit]
    return points if points > 0 else None


def _view_box(value):
    """The ``viewBox`` width and height, or None when absent or unusable."""
    if value is None:
        return None
    parts = value.replace(",", " ").split()
    if len(parts) != 4:
        return None
    try:
        width = float(parts[2])
        height = float(parts[3])
    except ValueError:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height
