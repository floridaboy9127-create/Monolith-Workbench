"""monolith_core.media_model — the Qt-free value model for imported media.

This is a leaf module of the Core layer.  It depends only on the standard
library (``hashlib``) and on ``value_guards`` (the one canonical home for the
finite/type/choice coercions every model field routes through).  It imports no
Qt, no ``Glyph`` or document model, and nothing from the drawing subsystem, so
adding it changes no existing behaviour and cannot alter the ``monolith_qt ->
monolith_core`` dependency direction.

It defines four value types plus the small constant sets they validate against:

- ``AssetId``          -- a validated SHA-256 content identifier for stored
                          asset bytes; the single home for the sha256-of-bytes
                          idiom (``hashlib.sha256(data).hexdigest()``).  This is
                          a *different input* from ``doc_store``'s document
                          fingerprint and ``figure_export``'s figure
                          fingerprint (both of which hash a canonical dict), so
                          it reuses the standard-library idiom without
                          duplicating either of those fingerprinters.
- ``ImportProvenance`` -- immutable record of where an asset came from, for the
                          observability/fidelity contract.
- ``MediaAsset``       -- immutable, content-addressed descriptor of the stored
                          source.  The raw bytes (and any raw ICC profile) live
                          in the project package, never in this descriptor.
- ``ImageObject``      -- the placement/edit state a media container wraps
                          (size, crop, rotation, fit, alt text, ...).

Two deliberate, house-consistent disciplines run through every type:

1. Immutability at rest.  Every value object is frozen (mutation raises
   ``AttributeError``); an edit produces a *new* validated object via
   ``ImageObject.with_changes``.  This mirrors the ``FloatingObject``-at-commit
   pattern and cooperates with the whole-document Undo checkpoint: nothing
   mutates in place, so nothing has to be tracked for reversal.
2. Strict constructors, defensive decoders.  Constructing an object in process
   with an invalid *identity/integrity* field raises (``ValueError`` /
   ``TypeError``), exactly as ``DocumentResourcePolicy`` does -- a malformed
   descriptor must never silently exist.  ``from_dict`` decoding of possibly
   hand-edited persisted data raises only on *structural* corruption (not a
   dict, wrong ``kind``, missing/invalid required field) and otherwise falls
   back to documented defaults for cosmetic/optional fields, exactly as
   ``Figure.from_dict`` does.  A structurally unrecoverable persisted asset is
   surfaced to the caller by the exception rather than silently dropped; the
   layer above (the asset manifest / codec) decides how to quarantine and
   report it, per the "preserve and report, never silently discard" contract.
"""

import hashlib
import json
import math
from types import MappingProxyType

from .value_guards import (
    clamp_finite,
    finite_or,
    safe_choice,
    safe_list,
    strict_bool,
    valid_text,
)


# --- Constant vocabularies -------------------------------------------------
#
# Core carries no ``enum.Enum`` types; choice-valued fields are string constants
# validated through ``value_guards.safe_choice`` (the same convention a Glyph's
# ``layout_mode`` follows).  Keeping these as plain tuples matches that house
# style and keeps the on-disk form a simple string.

#: The structural categories a stored asset can take.
# "import_source" is the original file of a document import (import_record):
# preserved, hashed and packaged like any asset, never drawn.  A PDF is
# "pdf_page" however its pages are used -- placed as an image, or as a whole
# page of the document (:class:`SourcePage`): the kind is derived from the
# bytes (``AssetManifest.add`` refuses one file described two ways), so how a
# page is used is recorded where it is used, never on the asset.
MEDIA_KINDS = ("raster", "svg", "pdf_page", "import_source")

#: How a page taken from a source document is used as a page of the document
#: (``Page.source``, a :class:`SourcePage`):
#:
#: * ``"fixed"`` -- the page IS the source page: it prints, and it holds no
#:   text and no free-placed object of its own;
#: * ``"background"`` -- the source page prints beneath the page's own text and
#:   objects, which are placed over it (annotating the original);
#: * ``"reference"`` -- the source page is shown on the canvas beneath the
#:   page's own text and objects and is never printed (reconstructing the
#:   original by writing over it).
SOURCE_PAGE_ROLES = ("fixed", "background", "reference")

#: How an image is fitted into its placement box when the box aspect ratio and
#: the source aspect ratio differ.
FIT_MODES = ("contain", "cover", "original_size")

#: Schema version stamped into a serialised ``MediaAsset``.  Bumped only when
#: the persisted asset-descriptor shape changes in a way a reader must know
#: about; a reader that sees a higher required version refuses rather than
#: guesses (enforced one layer up, at manifest load).
MEDIA_SCHEMA_VERSION = 1

#: Version of the render-policy contract an ``ImageObject`` was authored under,
#: so a future render-policy change can be applied deterministically per object
#: rather than mutating already-placed images.
RENDER_POLICY_VERSION = 1

#: The Exif Orientation codes and, for each, the transform that turns the stored
#: raster into its upright display: rotate clockwise by the given degrees, THEN
#: mirror horizontally when the flag is set.  Code 1 is the identity.  This is the
#: single authority for what an orientation means: the canvas render path and
#: the LaTeX export both apply it (``orientation_transform``), so the two can never
#: disagree.  Verified for every code against Pillow's ``ImageOps.exif_transpose``
#: and Qt's own Exif auto-transform, in both TIFF byte orders.
EXIF_ORIENTATION_TRANSFORMS = {
    1: (0, False),
    2: (0, True),
    3: (180, False),
    4: (180, True),
    5: (90, True),
    6: (90, False),
    7: (270, True),
    8: (270, False),
}

#: Minimum on-canvas dimension, in typographic points.  Held locally (rather
#: than imported from the drawing subsystem) so this module stays a leaf that
#: knows nothing of ``draw_primitives``; the value intentionally matches that
#: subsystem's ``_MIN_FIGURE_PT`` so figures and images share one sane canvas
#: floor and a degenerate zero/negative size can never be constructed.
_MIN_IMAGE_PT = 4.0

#: Canonical SHA-256 hex length and the lowercase hex alphabet an ``AssetId``
#: must consist of.  ``hashlib.sha256(...).hexdigest()`` always produces exactly
#: this form, so any well-formed id validates and a hand-edited malformed id is
#: rejected at construction.
_SHA256_HEX_LEN = 64
_HEX_DIGITS = frozenset("0123456789abcdef")

#: The maximum length of a display filename retained on an asset.  Filenames are
#: display-only (never a package path), so an over-long or path-bearing name is
#: reduced to a bounded basename rather than trusted verbatim.
_MAX_FILENAME_LEN = 255
_MAX_COLOR_PROFILE_ENTRIES = 64
_MAX_COLOR_PROFILE_KEY_CHARS = 128
_MAX_COLOR_PROFILE_STRING_CHARS = 4096
_MAX_COLOR_PROFILE_JSON_BYTES = 64 * 1024


# --- Small local coercions the shared value_guards do not cover ------------
#
# ``value_guards`` covers finite floats, strict bools, membership choices, safe
# text and safe lists.  Integer identity fields (byte counts, pixel dimensions,
# versions) need an integer discipline it does not provide, so the two helpers
# below add exactly that -- a strict form for constructors and a defensive form
# for decoders -- without duplicating any existing guard.


def _require_int(value, name, *, minimum=None):
    """Return ``value`` as an ``int`` or raise ``ValueError``.

    Rejects ``bool`` (``True``/``False`` are ``int`` subclasses but are never a
    valid count) and any non-integer type, so a required integrity field cannot
    be quietly coerced from a float or a string.  Enforces an optional inclusive
    lower bound.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "%s must be an integer, got %s" % (name, type(value).__name__))
    if minimum is not None and value < minimum:
        raise ValueError("%s must be >= %d, got %d" % (name, minimum, value))
    return value


def _optional_int(value, *, minimum=None):
    """Return ``value`` as an ``int`` when it is a valid one, else ``None``.

    The defensive counterpart to :func:`_require_int` for optional metadata:
    ``None``, a ``bool``, a non-integer, or a value below ``minimum`` all become
    ``None`` rather than raising, so a corrupt optional hint degrades to
    "unknown" instead of destroying the whole descriptor.
    """
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    if minimum is not None and value < minimum:
        return None
    return value


def _optional_positive_dpi(value):
    """Return a finite, strictly-positive DPI as ``float``, else ``None``.

    Routes the finiteness check through ``value_guards.finite_or`` (no inline
    ``isfinite``); a strict floor of 0 rejects zero and negative DPI, and any
    non-finite or unconvertible value falls back to ``None`` (DPI absent).
    """
    return finite_or(value, None, floor=0.0, strict_floor=True)


def _clamp_unit(value):
    """Clamp an already-finite float into the closed interval [0.0, 1.0].

    ``value`` is first coerced to a finite float via ``value_guards.finite_or``
    (default 0.0), so this performs only a bounds clamp on a known-finite
    number -- not a finiteness guard, which the shared helper already owns.
    """
    v = finite_or(value, 0.0)
    if v < 0.0:
        return 0.0
    if v > 1.0:
        return 1.0
    return v


def _normalize_crop_rect(rect):
    """Return a normalised ``(x, y, w, h)`` crop of the UPRIGHT image.

    The crop is expressed in 0..1 coordinates of the image as it is displayed --
    after its source orientation is applied (:func:`orientation_transform`) --
    because that is the picture a user crops; :func:`stored_crop_rect` maps it
    into the stored raster's own coordinates where an exporter needs them. The
    placement shows exactly the cropped region, so a media float's box has the
    cropped region's aspect.

    Every component is coerced to a finite float in [0, 1].  A crop that is not
    a 4-length sequence, has a non-positive width or height, or extends past the
    source bounds (``x + w > 1`` or ``y + h > 1``) is treated as unusable and
    falls back to the full-image crop ``(0.0, 0.0, 1.0, 1.0)`` -- a resolution-
    independent identity crop -- rather than a partially-valid rectangle.
    """
    seq = safe_list(rect, ())
    if len(seq) != 4:
        return (0.0, 0.0, 1.0, 1.0)
    x = _clamp_unit(seq[0])
    y = _clamp_unit(seq[1])
    w = _clamp_unit(seq[2])
    h = _clamp_unit(seq[3])
    if w <= 0.0 or h <= 0.0 or (x + w) > 1.0 or (y + h) > 1.0:
        return (0.0, 0.0, 1.0, 1.0)
    return (x, y, w, h)


def _normalize_rotation(value):
    """Return ``value`` as a finite rotation folded into [0.0, 360.0) degrees.

    Non-finite or unconvertible input becomes 0.0 via ``value_guards.finite_or``;
    the modulo fold makes 360, -90 and 630 all resolve to their canonical
    equivalent so equal rotations serialise identically.
    """
    return finite_or(value, 0.0) % 360.0


def _normalize_orientation(value):
    """Return ``value`` as an Exif Orientation code 1-8, or 1 (the identity).

    Routed through :func:`_optional_int` first so a ``bool`` or a float that
    merely compares equal to a code (``True``, ``6.0``) is rejected rather than
    stored, keeping the serialised form canonical; any value that is not a known
    code -- absent, malformed, or out of range -- degrades to the identity, the
    Exif default, rather than raising.
    """
    code = _optional_int(value, minimum=1)
    return code if code in EXIF_ORIENTATION_TRANSFORMS else 1


def orientation_transform(code):
    """``(rotate_cw_degrees, mirror_horizontal)`` for an Exif Orientation code.

    The upright display of a raster stored under ``code`` is obtained by rotating
    it clockwise by ``rotate_cw_degrees`` (0, 90, 180 or 270) and then, when
    ``mirror_horizontal`` is True, mirroring it left-to-right.  An unknown code is
    treated as the identity, exactly as ``ImageObject`` stores it.
    """
    return EXIF_ORIENTATION_TRANSFORMS[_normalize_orientation(code)]


def stored_crop_rect(crop_rect, orientation):
    """The normalized ``(x, y, w, h)`` region of the STORED raster that an
    upright-image crop ``crop_rect`` selects, for Exif ``orientation``.

    The upright display is the stored raster rotated clockwise by
    ``rotate_cw_degrees`` and then mirrored left-to-right when
    ``mirror_horizontal`` is set (:func:`orientation_transform`), so this undoes
    those steps in reverse order: first the mirror (a horizontal flip of the
    rectangle), then the rotation. An identity orientation returns the crop
    unchanged."""
    x, y, w, h = _normalize_crop_rect(crop_rect)
    rotate_cw, mirror = orientation_transform(orientation)
    if mirror:
        x = 1.0 - x - w
    if rotate_cw == 90:
        return (y, 1.0 - x - w, h, w)
    if rotate_cw == 180:
        return (1.0 - x - w, 1.0 - y - h, w, h)
    if rotate_cw == 270:
        return (1.0 - y - h, x, h, w)
    return (x, y, w, h)


def recropped_box(width_pt, height_pt, old_crop, new_crop):
    """The box size that keeps an image at the same scale on the page when its
    crop changes from ``old_crop`` to ``new_crop``: the box of the uncropped
    image is ``width_pt / old_w`` by ``height_pt / old_h``, and the new box is
    that times the new crop's fraction. Both crops are normalized first."""
    _ox, _oy, old_w, old_h = _normalize_crop_rect(old_crop)
    _nx, _ny, new_w, new_h = _normalize_crop_rect(new_crop)
    return (float(width_pt) / old_w * new_w, float(height_pt) / old_h * new_h)


def orientation_swaps_axes(code):
    """True when ``code`` includes a quarter turn, so the upright display's width
    is the stored raster's height and vice versa (codes 5-8)."""
    return orientation_transform(code)[0] in (90, 270)


def _sanitize_filename(name):
    """Reduce an arbitrary source name to a bounded, display-only basename.

    Strips any directory portion (either separator), removes control
    characters, rejects lone UTF-16 surrogates via ``value_guards.valid_text``,
    and truncates to ``_MAX_FILENAME_LEN``.  Returns ``""`` for a non-string or
    an emptied result.  The output is never used as a filesystem or package
    path -- only shown to the user -- so reduction, not trust, is the goal.
    """
    if not isinstance(name, str):
        return ""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ord(ch) >= 0x20)
    base = valid_text(base, "")
    if len(base) > _MAX_FILENAME_LEN:
        base = base[:_MAX_FILENAME_LEN]
    return base


def _normalize_color_profile(value):
    """Return a bounded, opaque colour-profile metadata descriptor or ``None``.

    The raw ICC bytes live in the project package, not here; this field carries
    only normalised *metadata about* the profile.  Its internal shape is owned
    by the colour-management policy, so this module treats it as opaque but
    strict: every key/value must be a bounded JSON scalar, floats must be
    finite, and entry/encoded-byte ceilings apply.  Any invalid or oversized
    descriptor becomes ``None`` as an optional hint; accepted data is frozen.
    """
    if not isinstance(value, dict):
        return None
    if len(value) > _MAX_COLOR_PROFILE_ENTRIES:
        return None
    cleaned = {}
    for key, val in value.items():
        if (not isinstance(key, str)
                or valid_text(key, None) is None
                or len(key) > _MAX_COLOR_PROFILE_KEY_CHARS):
            return None
        if isinstance(val, str):
            if (valid_text(val, None) is None
                    or len(val) > _MAX_COLOR_PROFILE_STRING_CHARS):
                return None
        elif isinstance(val, float):
            if not math.isfinite(val):
                return None
        elif val is not None and not isinstance(val, (int, bool)):
            return None
        cleaned[key] = val
    if not cleaned:
        return None
    try:
        encoded = json.dumps(
            cleaned, ensure_ascii=False, allow_nan=False,
            sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        return None
    if len(encoded) > _MAX_COLOR_PROFILE_JSON_BYTES:
        return None
    return MappingProxyType(cleaned)


# --- Frozen value base -----------------------------------------------------


class _FrozenValue:
    """Immutable value-object base: attribute assignment and deletion raise.

    Subclasses set their fields exactly once, in ``__init__``, via
    ``object.__setattr__`` (through :meth:`_set`), after which the object is
    read-only.  This is the same immutability guarantee ``DocumentResourcePolicy``
    provides, factored into one place so each value type does not re-inline the
    guard.  ``__slots__`` is empty here so subclasses control their own layout.
    """

    __slots__ = ()

    def __setattr__(self, name, value):
        raise AttributeError("%s is immutable" % type(self).__name__)

    def __delattr__(self, name):
        raise AttributeError("%s is immutable" % type(self).__name__)

    def _set(self, name, value):
        """Assign a slot during construction, bypassing the frozen guard."""
        object.__setattr__(self, name, value)


# --- AssetId ---------------------------------------------------------------


class AssetId(_FrozenValue):
    """A validated SHA-256 content identifier for a stored asset's bytes.

    Wraps a canonical 64-character lowercase-hex digest.  Equal ids compare and
    hash equal, so ids deduplicate cleanly in the reference sets the asset
    repository maintains.  Serialises as the plain hex string.
    """

    __slots__ = ("hex",)

    def __init__(self, hex_value):
        if not isinstance(hex_value, str):
            raise TypeError(
                "AssetId requires a hex string, got %s"
                % type(hex_value).__name__)
        if len(hex_value) != _SHA256_HEX_LEN:
            raise ValueError(
                "AssetId must be %d hex chars, got %d"
                % (_SHA256_HEX_LEN, len(hex_value)))
        for ch in hex_value:
            if ch not in _HEX_DIGITS:
                raise ValueError(
                    "AssetId must be lowercase hex; invalid char %r" % (ch,))
        self._set("hex", hex_value)

    @classmethod
    def from_bytes(cls, data):
        """Compute the ``AssetId`` for a run of asset bytes.

        The one place the sha256-of-bytes idiom lives, so no caller re-derives
        it.  Accepts ``bytes``/``bytearray``/``memoryview``.
        """
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError(
                "AssetId.from_bytes requires bytes, got %s"
                % type(data).__name__)
        return cls(hashlib.sha256(bytes(data)).hexdigest())

    @classmethod
    def coerce(cls, value):
        """Return ``value`` if it is already an ``AssetId``, else build one.

        Lets a constructor accept either an ``AssetId`` or its hex string and
        normalise to an ``AssetId``, raising on anything invalid.
        """
        if isinstance(value, cls):
            return value
        return cls(value)

    def to_json(self):
        """Serialise as the plain hex string (ids embed as strings)."""
        return self.hex

    def __eq__(self, other):
        return isinstance(other, AssetId) and other.hex == self.hex

    def __hash__(self):
        return hash(self.hex)

    def __repr__(self):
        return "AssetId(%r)" % (self.hex,)


# --- ImportProvenance ------------------------------------------------------


class ImportProvenance(_FrozenValue):
    """Immutable record of where an asset came from.

    Carries the display filename, the declared source format, the source byte
    length, and the source content hash (equal to the asset id, so the stored
    bytes remain hash-verifiable).  For assets produced by a document import it
    also names the adapter and its version.  ``source_uri`` is refresh-only
    provenance -- never a runtime dependency for opening the document.
    """

    __slots__ = (
        "original_filename", "source_format", "byte_length", "source_sha256",
        "adapter", "adapter_version", "source_uri",
    )

    KIND = "import_provenance"

    def __init__(self, *, original_filename, source_format, byte_length,
                 source_sha256, adapter=None, adapter_version=None,
                 source_uri=None):
        fmt = valid_text(source_format, "")
        if not fmt:
            raise ValueError("ImportProvenance.source_format must be a non-empty string")
        self._set("original_filename", _sanitize_filename(original_filename))
        self._set("source_format", fmt)
        self._set("byte_length", _require_int(byte_length, "byte_length", minimum=0))
        # Validate the digest by constructing an AssetId, then store the
        # canonical hex; a malformed source hash is a hard error.
        self._set("source_sha256", AssetId.coerce(source_sha256).hex)
        self._set("adapter", None if adapter is None else (valid_text(adapter, "") or None))
        self._set("adapter_version",
                  None if adapter_version is None else (valid_text(adapter_version, "") or None))
        self._set("source_uri",
                  None if source_uri is None else (valid_text(source_uri, "") or None))

    def to_dict(self):
        """JSON-safe dict carrying ``kind``; optional fields written only when set."""
        d = {
            "kind": self.KIND,
            "original_filename": self.original_filename,
            "source_format": self.source_format,
            "byte_length": self.byte_length,
            "source_sha256": self.source_sha256,
        }
        if self.adapter is not None:
            d["adapter"] = self.adapter
        if self.adapter_version is not None:
            d["adapter_version"] = self.adapter_version
        if self.source_uri is not None:
            d["source_uri"] = self.source_uri
        return d

    @classmethod
    def from_dict(cls, data):
        """Reconstruct from :meth:`to_dict`.  Structural errors raise."""
        if not isinstance(data, dict):
            raise ValueError(
                "ImportProvenance data is not a dict: %s" % type(data).__name__)
        if data.get("kind") != cls.KIND:
            raise ValueError(
                "ImportProvenance dict has wrong kind: %r" % (data.get("kind"),))
        return cls(
            original_filename=data.get("original_filename", ""),
            source_format=data.get("source_format"),
            byte_length=data.get("byte_length"),
            source_sha256=data.get("source_sha256"),
            adapter=data.get("adapter"),
            adapter_version=data.get("adapter_version"),
            source_uri=data.get("source_uri"),
        )

    def __eq__(self, other):
        return isinstance(other, ImportProvenance) and other.to_dict() == self.to_dict()


# --- MediaAsset ------------------------------------------------------------


class MediaAsset(_FrozenValue):
    """Immutable, content-addressed descriptor of a stored source asset.

    Required fields (id, kind, format, byte length, provenance, schema version)
    are validated strictly.  Measurement hints (pixel size, DPI, page count,
    alpha, colour profile, applied orientation) are optional and degrade to
    ``None``/``False`` when absent or malformed.  The raw bytes and any raw ICC
    profile live in the project package, not in this descriptor.

    Two kinds of field are carried.  *Content-derived* fields describe the bytes
    themselves and are a function of them, so two descriptors of the same bytes
    must agree on every one.  *Per-import provenance* -- the display filename and
    the ``ImportProvenance`` record -- describes one particular import of those
    bytes and legitimately differs when the same content arrives twice under
    different names.  :meth:`same_content` compares only the content-derived
    fields; it is the identity test the asset manifest deduplicates on.
    """

    #: The ``to_dict`` keys that record one particular import rather than the
    #: bytes.  Every other serialised field is content-derived and therefore
    #: identity-bearing, so a field added to ``to_dict`` later is compared by
    #: :meth:`same_content` unless it is deliberately declared here.
    PROVENANCE_FIELDS = frozenset(("original_filename", "source_provenance"))

    __slots__ = (
        "asset_id", "media_kind", "source_format", "original_filename",
        "byte_length", "pixel_width", "pixel_height", "physical_dpi_x",
        "physical_dpi_y", "page_count", "has_alpha", "color_profile",
        "orientation_applied", "source_provenance", "schema_version",
    )

    KIND = "media_asset"

    def __init__(self, *, asset_id, media_kind, source_format,
                 original_filename, byte_length, source_provenance,
                 pixel_width=None, pixel_height=None, physical_dpi_x=None,
                 physical_dpi_y=None, page_count=None, has_alpha=None,
                 color_profile=None, orientation_applied=False,
                 schema_version=MEDIA_SCHEMA_VERSION):
        kind = safe_choice(media_kind, MEDIA_KINDS, None)
        if kind is None:
            raise ValueError("MediaAsset.media_kind must be one of %r, got %r"
                             % (MEDIA_KINDS, media_kind))
        fmt = valid_text(source_format, "")
        if not fmt:
            raise ValueError("MediaAsset.source_format must be a non-empty string")
        if not isinstance(source_provenance, ImportProvenance):
            raise TypeError(
                "MediaAsset.source_provenance must be an ImportProvenance, got %s"
                % type(source_provenance).__name__)
        self._set("asset_id", AssetId.coerce(asset_id))
        self._set("media_kind", kind)
        self._set("source_format", fmt)
        self._set("original_filename", _sanitize_filename(original_filename))
        self._set("byte_length", _require_int(byte_length, "byte_length", minimum=0))
        self._set("source_provenance", source_provenance)
        self._set("schema_version", _require_int(schema_version, "schema_version", minimum=1))
        self._set("pixel_width", _optional_int(pixel_width, minimum=1))
        self._set("pixel_height", _optional_int(pixel_height, minimum=1))
        self._set("physical_dpi_x", _optional_positive_dpi(physical_dpi_x))
        self._set("physical_dpi_y", _optional_positive_dpi(physical_dpi_y))
        self._set("page_count", _optional_int(page_count, minimum=1))
        self._set("has_alpha", strict_bool(has_alpha, None))
        self._set("color_profile", _normalize_color_profile(color_profile))
        self._set("orientation_applied", strict_bool(orientation_applied, False))

    def to_dict(self):
        """JSON-safe dict carrying ``kind``; optional/default fields omitted."""
        d = {
            "kind": self.KIND,
            "asset_id": self.asset_id.hex,
            "media_kind": self.media_kind,
            "source_format": self.source_format,
            "original_filename": self.original_filename,
            "byte_length": self.byte_length,
            "schema_version": self.schema_version,
            "source_provenance": self.source_provenance.to_dict(),
        }
        if self.pixel_width is not None:
            d["pixel_width"] = self.pixel_width
        if self.pixel_height is not None:
            d["pixel_height"] = self.pixel_height
        if self.physical_dpi_x is not None:
            d["physical_dpi_x"] = self.physical_dpi_x
        if self.physical_dpi_y is not None:
            d["physical_dpi_y"] = self.physical_dpi_y
        if self.page_count is not None:
            d["page_count"] = self.page_count
        if self.has_alpha is not None:
            d["has_alpha"] = self.has_alpha
        if self.color_profile is not None:
            d["color_profile"] = dict(self.color_profile)
        if self.orientation_applied:
            d["orientation_applied"] = True
        return d

    @classmethod
    def from_dict(cls, data):
        """Reconstruct from :meth:`to_dict`.

        Structural corruption (not a dict, wrong ``kind``, missing/invalid
        required field, missing provenance) raises ``ValueError``/``TypeError``
        so the caller can quarantine and report the asset; optional hints are
        decoded defensively by the constructor's own guards.
        """
        if not isinstance(data, dict):
            raise ValueError(
                "MediaAsset data is not a dict: %s" % type(data).__name__)
        if data.get("kind") != cls.KIND:
            raise ValueError(
                "MediaAsset dict has wrong kind: %r" % (data.get("kind"),))
        prov_data = data.get("source_provenance")
        if not isinstance(prov_data, dict):
            raise ValueError("MediaAsset.source_provenance is missing or not a dict")
        provenance = ImportProvenance.from_dict(prov_data)
        return cls(
            asset_id=data.get("asset_id"),
            media_kind=data.get("media_kind"),
            source_format=data.get("source_format"),
            original_filename=data.get("original_filename", ""),
            byte_length=data.get("byte_length"),
            source_provenance=provenance,
            pixel_width=data.get("pixel_width"),
            pixel_height=data.get("pixel_height"),
            physical_dpi_x=data.get("physical_dpi_x"),
            physical_dpi_y=data.get("physical_dpi_y"),
            page_count=data.get("page_count"),
            has_alpha=data.get("has_alpha"),
            color_profile=data.get("color_profile"),
            orientation_applied=data.get("orientation_applied", False),
            schema_version=data.get("schema_version", MEDIA_SCHEMA_VERSION),
        )

    def same_content(self, other):
        """Return True when ``other`` describes the same content as this asset.

        Compares every serialised field except :attr:`PROVENANCE_FIELDS`, so two
        imports of identical bytes under different display names are the same
        content, while a descriptor that claims the same id but different
        content-derived metadata (kind, format, byte length, pixel size, DPI,
        alpha, colour profile, orientation, schema version) is not.  ``__eq__``
        remains full-descriptor equality; this is the narrower identity test.
        Returns False for any value that is not a ``MediaAsset``.
        """
        if not isinstance(other, MediaAsset):
            return False
        mine = self.to_dict()
        theirs = other.to_dict()
        for field in self.PROVENANCE_FIELDS:
            mine.pop(field, None)
            theirs.pop(field, None)
        return mine == theirs

    def __eq__(self, other):
        return isinstance(other, MediaAsset) and other.to_dict() == self.to_dict()


# --- ImageObject -----------------------------------------------------------


class ImageObject(_FrozenValue):
    """Immutable placement/edit state referencing a ``MediaAsset`` by id.

    Dimensions are typographic points (not device pixels); rotation is
    non-destructive.  ``source_orientation`` is the Exif Orientation code (1-8)
    of the source raster, read once at import: the placement's upright display is
    the stored raster transformed by :func:`orientation_transform`, and its point
    dimensions describe that upright display.  Crop is normalised coordinates of
    the upright (orientation-applied) image, so it is resolution-independent and
    means what the user sees.  Editing is non-mutating: :meth:`with_changes`
    returns a new validated ``ImageObject``.  The accessibility coherence rule is
    enforced as an invariant -- a decorative image always has empty alt text.
    """

    __slots__ = (
        "asset_id", "width_pt", "height_pt", "crop_rect", "rotation_degrees",
        "preserve_aspect_ratio", "fit_mode", "alt_text", "decorative", "title",
        "source_page", "render_policy_version", "source_orientation",
    )

    KIND = "image_object"

    def __init__(self, *, asset_id, width_pt, height_pt,
                 crop_rect=(0.0, 0.0, 1.0, 1.0), rotation_degrees=0.0,
                 preserve_aspect_ratio=True, fit_mode="contain", alt_text="",
                 decorative=False, title=None, source_page=None,
                 render_policy_version=RENDER_POLICY_VERSION,
                 source_orientation=1):
        # asset_id is the object's identity link to its bytes; a missing or
        # malformed one is unrecoverable and raises.
        self._set("asset_id", AssetId.coerce(asset_id))
        # Dimensions clamp to a sane finite floor rather than raising, matching
        # the drawing subsystem's Figure size discipline.
        self._set("width_pt", clamp_finite(width_pt, _MIN_IMAGE_PT, _MIN_IMAGE_PT))
        self._set("height_pt", clamp_finite(height_pt, _MIN_IMAGE_PT, _MIN_IMAGE_PT))
        self._set("crop_rect", _normalize_crop_rect(crop_rect))
        self._set("rotation_degrees", _normalize_rotation(rotation_degrees))
        self._set("preserve_aspect_ratio", strict_bool(preserve_aspect_ratio, True))
        self._set("fit_mode", safe_choice(fit_mode, FIT_MODES, "contain"))
        decorative_flag = strict_bool(decorative, False)
        self._set("decorative", decorative_flag)
        # Coherence invariant: a decorative image carries no alt text.
        text = valid_text(alt_text, "")
        self._set("alt_text", "" if decorative_flag else text)
        self._set("title", None if title is None else (valid_text(title, "") or None))
        self._set("source_page", _optional_int(source_page, minimum=1))
        self._set("render_policy_version",
                  _require_int(render_policy_version, "render_policy_version", minimum=1))
        self._set("source_orientation", _normalize_orientation(source_orientation))

    def with_changes(self, **changes):
        """Return a new ``ImageObject`` with ``changes`` applied and revalidated.

        Any field accepted by ``__init__`` may be overridden; the result is a
        fully re-validated object, so the coherence and clamping rules apply to
        the edit exactly as they did to the original.  The receiver is
        unchanged (immutable-at-rest, replaced-on-commit).
        """
        fields = {
            "asset_id": self.asset_id,
            "width_pt": self.width_pt,
            "height_pt": self.height_pt,
            "crop_rect": self.crop_rect,
            "rotation_degrees": self.rotation_degrees,
            "preserve_aspect_ratio": self.preserve_aspect_ratio,
            "fit_mode": self.fit_mode,
            "alt_text": self.alt_text,
            "decorative": self.decorative,
            "title": self.title,
            "source_page": self.source_page,
            "render_policy_version": self.render_policy_version,
            "source_orientation": self.source_orientation,
        }
        unknown = set(changes) - set(fields)
        if unknown:
            raise TypeError("with_changes got unknown field(s): %s"
                            % ", ".join(sorted(unknown)))
        fields.update(changes)
        return ImageObject(**fields)

    def to_dict(self):
        """JSON-safe dict carrying ``kind``; default-valued fields omitted."""
        d = {
            "kind": self.KIND,
            "asset_id": self.asset_id.hex,
            "width_pt": self.width_pt,
            "height_pt": self.height_pt,
            "render_policy_version": self.render_policy_version,
        }
        if self.crop_rect != (0.0, 0.0, 1.0, 1.0):
            d["crop_rect"] = list(self.crop_rect)
        if self.rotation_degrees != 0.0:
            d["rotation_degrees"] = self.rotation_degrees
        if self.preserve_aspect_ratio is not True:
            d["preserve_aspect_ratio"] = self.preserve_aspect_ratio
        if self.fit_mode != "contain":
            d["fit_mode"] = self.fit_mode
        if self.alt_text:
            d["alt_text"] = self.alt_text
        if self.decorative:
            d["decorative"] = True
        if self.title is not None:
            d["title"] = self.title
        if self.source_page is not None:
            d["source_page"] = self.source_page
        if self.source_orientation != 1:
            d["source_orientation"] = self.source_orientation
        return d

    @classmethod
    def from_dict(cls, data):
        """Reconstruct from :meth:`to_dict`.

        Structural corruption (not a dict, wrong ``kind``, missing/invalid
        ``asset_id``) raises; a missing dimension falls back to the sane floor,
        and cosmetic fields are decoded defensively by the constructor.
        """
        if not isinstance(data, dict):
            raise ValueError(
                "ImageObject data is not a dict: %s" % type(data).__name__)
        if data.get("kind") != cls.KIND:
            raise ValueError(
                "ImageObject dict has wrong kind: %r" % (data.get("kind"),))
        return cls(
            asset_id=data.get("asset_id"),
            width_pt=data.get("width_pt", _MIN_IMAGE_PT),
            height_pt=data.get("height_pt", _MIN_IMAGE_PT),
            crop_rect=data.get("crop_rect", (0.0, 0.0, 1.0, 1.0)),
            rotation_degrees=data.get("rotation_degrees", 0.0),
            preserve_aspect_ratio=data.get("preserve_aspect_ratio", True),
            fit_mode=data.get("fit_mode", "contain"),
            alt_text=data.get("alt_text", ""),
            decorative=data.get("decorative", False),
            title=data.get("title"),
            source_page=data.get("source_page"),
            render_policy_version=data.get("render_policy_version", RENDER_POLICY_VERSION),
            source_orientation=data.get("source_orientation", 1),
        )

    def __eq__(self, other):
        return isinstance(other, ImageObject) and other.to_dict() == self.to_dict()


# --- SourcePage ------------------------------------------------------------


def source_page_box(page_width_pt, page_height_pt, source_width_pt,
                    source_height_pt):
    """Where a source page of ``source_width_pt`` x ``source_height_pt`` sits
    on a document page of ``page_width_pt`` x ``page_height_pt`` (points):
    ``(x_pt, y_pt, width_pt, height_pt, scale)``, the box relative to the
    page's top-left corner.

    The page keeps its true size, centred, when it fits; a page larger than
    the document's page in either direction is scaled down uniformly until it
    fits, keeping its proportions, and centred.  It is never enlarged.  The one
    placement rule the canvas and the export both apply, so the two agree by
    construction; every argument must be a positive finite number."""
    values = (page_width_pt, page_height_pt, source_width_pt,
              source_height_pt)
    for value in values:
        if (type(value) not in (int, float) or isinstance(value, bool)
                or not math.isfinite(value) or value <= 0):
            raise ValueError("source_page_box needs positive finite sizes, "
                             "got %r" % (values,))
    page_w, page_h, src_w, src_h = (float(v) for v in values)
    scale = min(1.0, page_w / src_w, page_h / src_h)
    width = src_w * scale
    height = src_h * scale
    return ((page_w - width) / 2.0, (page_h - height) / 2.0, width, height,
            scale)


class SourcePage(_FrozenValue):
    """One page of a source document used as a whole page of the document:
    page ``page`` (1-based) of the asset ``asset_id`` -- a ``pdf_page`` asset,
    whose bytes are the original file -- in the ``role`` it plays
    (:data:`SOURCE_PAGE_ROLES`), with the size it is displayed at
    (``width_pt`` x ``height_pt``: its crop box clipped to its media box, its
    rotation applied, as ``pdf_probe`` reads it and both TeX engines and QtPdf
    place it).

    The recorded size is what places the page (:meth:`box_on`) without reading
    the file again.  Every field is structural -- a wrong one would put the
    wrong page, or the right page in the wrong place -- so each is validated
    strictly and a malformed value raises rather than being corrected.
    Immutable.
    """

    __slots__ = ("asset_id", "page", "role", "width_pt", "height_pt")

    KIND = "source_page"

    def __init__(self, *, asset_id, page, role, width_pt, height_pt):
        self._set("asset_id", AssetId.coerce(asset_id))
        self._set("page", _require_int(page, "SourcePage.page", minimum=1))
        if not isinstance(role, str) or role not in SOURCE_PAGE_ROLES:
            raise ValueError("SourcePage.role must be one of %r, got %r"
                             % (SOURCE_PAGE_ROLES, role))
        self._set("role", role)
        for name, value in (("width_pt", width_pt), ("height_pt", height_pt)):
            if (type(value) not in (int, float) or isinstance(value, bool)
                    or not math.isfinite(value) or value <= 0):
                raise ValueError("SourcePage.%s must be a positive finite "
                                 "number, got %r" % (name, value))
            self._set(name, float(value))

    @property
    def prints(self):
        """True when the page is part of the printed document (``fixed`` and
        ``background``); a ``reference`` page is shown only on the canvas."""
        return self.role != "reference"

    @property
    def holds_content(self):
        """True when the page may hold text and free-placed objects of its own
        over the source page; a ``fixed`` page holds none."""
        return self.role != "fixed"

    def box_on(self, page_width_pt, page_height_pt):
        """This page's placement on a document page of the given size
        (:func:`source_page_box`)."""
        return source_page_box(page_width_pt, page_height_pt, self.width_pt,
                               self.height_pt)

    def to_dict(self):
        return {"kind": self.KIND, "asset_id": self.asset_id.hex,
                "page": self.page, "role": self.role,
                "width_pt": self.width_pt, "height_pt": self.height_pt}

    @classmethod
    def from_dict(cls, data):
        """Reconstruct from :meth:`to_dict`; anything else raises
        ``ValueError`` (every field is structural)."""
        if not isinstance(data, dict):
            raise ValueError(
                "SourcePage data is not a dict: %s" % type(data).__name__)
        if set(data) != {"kind", "asset_id", "page", "role", "width_pt",
                         "height_pt"}:
            raise ValueError("SourcePage data needs exactly kind, asset_id, "
                             "page, role, width_pt and height_pt, got %s"
                             % ", ".join(sorted(map(str, data))))
        if data["kind"] != cls.KIND:
            raise ValueError(
                "SourcePage dict has wrong kind: %r" % (data["kind"],))
        return cls(asset_id=data["asset_id"], page=data["page"],
                   role=data["role"], width_pt=data["width_pt"],
                   height_pt=data["height_pt"])

    def __eq__(self, other):
        return isinstance(other, SourcePage) and \
            other.to_dict() == self.to_dict()

    def __repr__(self):
        return ("SourcePage(asset_id=%r, page=%d, role=%r, width_pt=%r, "
                "height_pt=%r)" % (self.asset_id.hex, self.page, self.role,
                                   self.width_pt, self.height_pt))


# Shared validation/value protocol used by import, worker, OCR, and build value
# objects.  The original private spellings remain internal implementation
# aliases; cross-module callers import these explicit public names.
FrozenValue = _FrozenValue
require_int = _require_int
