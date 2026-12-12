"""
monolith_core.artifact_key -- canonical identity for derived artifacts, and
the revision vector every asynchronous job captures (section 4 of the cache,
rendering and compilation build sheet).  Qt-free.

ARTIFACT KEYS.  A derived artifact -- a compiled PDF, a precompiled format,
an exported document, an image derivative -- is named by an
:class:`ArtifactKey`: its kind, the key schema's version, and a dict of every
input that affects its bytes.  The key's ``hex`` is the SHA-256 of the
canonical serialisation (monolith_core.canonical_hash) of those three, so it
never depends on Python object identity, on the order of an unordered
collection, on the wall clock, or on a display-only setting.  The sheet's
rule is that omitting an output-affecting input is a correctness defect, not
merely a stale cache; each builder below states what its kind includes and
why each of the sheet's key fields is, or is not, an input for that kind.

  tex_pdf           A PDF compiled from one complete TeX source: a LaTeX
                    block (canvas and export compile the very same source --
                    passthrough_export.block_tex) or an externalised figure.
                    semantic content -- the SHA-256 of the exact source;
                    dependency closure -- the content id of the source
                    package a context block compiles among (None without
                    one); engine identity and version -- the engine's
                    tex_identity digest (its binary and the format it loads);
                    package lock -- the installed identity of every class
                    and package the source loads (monolith_core.
                    package_lock); platform tag.  The page geometry, width
                    and scale are not inputs: a PDF is resolution-
                    independent, which is why a resize re-rasterises and
                    never recompiles.
  image_derivative  An image transformed for the export or the canvas: the
                    original asset's SHA-256, the transform specification,
                    and the encoder version.  The source filename is not an
                    input.
  export_pdf        A whole exported document (see monolith_core.
                    compile_workspace, which builds this key from the
                    compile state).
  measurement       A measurement of another artifact -- a compiled block's
                    box: the measured artifact's key and the measurer's
                    version.  Nothing else: an artifact's bytes are fixed by
                    its key, so its measurement is too.

A source names the packages it loads, but not which version of each the TeX
tree holds: that is the package lock, an input of every TeX-built kind.  The
font metrics that affect a TeX compile are the TeX installation's own, named
by the engine identity and the package lock.

REVISION VECTORS.  A :class:`RevisionVector` records the revisions a job's
inputs had when it was submitted -- document, structure, layout, content,
dependency and viewport (section 4.1).  A publication gate
(monolith_core.build_scheduler) compares it with the revisions current when
the job finishes, so a result computed from older inputs is never published
as current.
"""

import copy
import hashlib
import sys

from monolith_core.canonical_hash import digest

SCHEMA_VERSION = 2

TEX_PDF = "tex_pdf"
IMAGE_DERIVATIVE = "image_derivative"
EXPORT_PDF = "export_pdf"
MEASUREMENT = "measurement"

KINDS = (TEX_PDF, IMAGE_DERIVATIVE, EXPORT_PDF, MEASUREMENT)

# The platform part of a key: an artifact made on one operating system is
# never served on another (a shared cache folder is not a supported
# configuration, but the key states it rather than assumes it).
PLATFORM_TAG = sys.platform


def _freeze_canonical(value):
    """Store a canonical value as an immutable, type-preserving tree.

    Tags are necessary because lists and tuples (and sets and frozensets) are
    distinct canonical values.  Every container in the retained graph is a
    tuple; callers therefore cannot mutate private state to make a manifest
    disagree with the digest.  ``canonical_hash.digest`` validates the same
    detached value before this helper is called.
    """
    if value is None:
        return ("none",)
    if value is True or value is False:
        return ("bool", bool(value))
    if isinstance(value, int):
        return ("int", int(value))
    if isinstance(value, float):
        return ("float", 0.0 if value == 0.0 else float(value))
    if isinstance(value, str):
        return ("str", str(value))
    if isinstance(value, (bytes, bytearray)):
        return ("bytes", bytes(value))
    if isinstance(value, list):
        return ("list", tuple(_freeze_canonical(item) for item in value))
    if isinstance(value, tuple):
        return ("tuple", tuple(_freeze_canonical(item) for item in value))
    if isinstance(value, set):
        return ("set", tuple(_freeze_canonical(item) for item in value))
    if isinstance(value, frozenset):
        return ("frozenset", tuple(
            _freeze_canonical(item) for item in value))
    if isinstance(value, dict):
        return ("dict", tuple(
            (str(key), _freeze_canonical(item))
            for key, item in value.items()))
    # The digest validation should make this unreachable.  Keep the boundary
    # fail-closed if canonical_hash grows a new type without a matching frozen
    # representation here.
    raise TypeError("unsupported canonical value %s" % type(value).__name__)


def _thaw_canonical(node):
    """Return a fresh plain-value graph from :func:`_freeze_canonical`."""
    tag = node[0]
    if tag == "none":
        return None
    if tag in {"bool", "int", "float", "str", "bytes"}:
        return node[1]
    if tag == "list":
        return [_thaw_canonical(item) for item in node[1]]
    if tag == "tuple":
        return tuple(_thaw_canonical(item) for item in node[1])
    if tag == "set":
        return {_thaw_canonical(item) for item in node[1]}
    if tag == "frozenset":
        return frozenset(_thaw_canonical(item) for item in node[1])
    if tag == "dict":
        return {key: _thaw_canonical(item) for key, item in node[1]}
    raise RuntimeError("invalid frozen canonical tag %r" % (tag,))


class ArtifactKey:
    """One artifact's identity (see the module docstring).  Immutable,
    hashable, equal by ``hex``."""

    __slots__ = ("kind", "schema_version", "_inputs", "hex", "_frozen")

    def __init__(self, kind, inputs, schema_version=SCHEMA_VERSION):
        if kind not in KINDS:
            raise ValueError("unknown artifact kind %r" % (kind,))
        if not isinstance(inputs, dict):
            raise TypeError("artifact inputs must be a dict")
        if type(schema_version) is not int or schema_version <= 0:
            raise ValueError("artifact schema_version must be a positive int")
        # Detach once, validate/hash that exact graph, then retain only an
        # immutable, type-preserving representation of it.  A deep copy alone
        # is insufficient: private nested dict/list state would remain mutable
        # and could make describe() disagree with ``hex``.
        detached = copy.deepcopy(inputs)
        key_hex = digest(
            {"kind": kind, "schema": schema_version, "inputs": detached})
        frozen_inputs = _freeze_canonical(detached)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "_inputs", frozen_inputs)
        object.__setattr__(self, "hex", key_hex)
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AttributeError("ArtifactKey is immutable")
        object.__setattr__(self, name, value)

    def __delattr__(self, name):
        if getattr(self, "_frozen", False):
            raise AttributeError("ArtifactKey is immutable")
        object.__delattr__(self, name)

    @property
    def inputs(self):
        """A detached copy of the canonical input graph."""
        return _thaw_canonical(self._inputs)

    def __eq__(self, other):
        return isinstance(other, ArtifactKey) and other.hex == self.hex

    def __hash__(self):
        return hash(self.hex)

    def short(self):
        """The first 16 hex digits, for logs and the ledger."""
        return self.hex[:16]

    def describe(self):
        """The key as plain data, for a manifest."""
        return {"kind": self.kind, "schema": self.schema_version,
                "inputs": _thaw_canonical(self._inputs)}

    def __repr__(self):
        return "ArtifactKey(%s, %s)" % (self.kind, self.short())


def source_digest(text):
    """The SHA-256 hex of ``text``'s UTF-8 bytes."""
    return hashlib.sha256(
        str(text).encode("utf-8", "surrogatepass")).hexdigest()


def tex_pdf_key(tex_source, engine_identity, package_lock,
                context_asset=None):
    """The key of the PDF the engine named by ``engine_identity``
    (a tex_identity.EngineIdentity) compiles from ``tex_source`` with the
    classes and packages ``package_lock`` names installed (a
    package_lock.lock digest of the source's requested files), among the
    files of the source package whose content id is ``context_asset`` (its
    hex string, or None for a self-contained source)."""
    return ArtifactKey(TEX_PDF, {
        "semantic_content_hash": source_digest(tex_source),
        "dependency_closure_hash": (None if context_asset is None
                                    else str(context_asset)),
        "engine": engine_identity.engine,
        "engine_identity": engine_identity.digest,
        "package_lock_hash": str(package_lock),
        "platform": PLATFORM_TAG,
    })


def image_derivative_key(asset_sha256, transform, encoder_version):
    """The key of the derivative of the asset whose bytes hash to
    ``asset_sha256`` under ``transform`` (a canonical dict naming every
    parameter of the transformation) by encoder version
    ``encoder_version``."""
    return ArtifactKey(IMAGE_DERIVATIVE, {
        "asset": str(asset_sha256),
        "transform": dict(transform),
        "encoder_version": encoder_version,
        "platform": PLATFORM_TAG,
    })


def measurement_key(source_key, measurer_version):
    """The key of the measurement ``measurer_version`` takes of the artifact
    named by ``source_key`` (an ArtifactKey)."""
    return ArtifactKey(MEASUREMENT, {
        "source": source_key.hex,
        "measurer_version": str(measurer_version),
        "platform": PLATFORM_TAG,
    })


class RevisionVector:
    """The revisions a job's inputs had when it was submitted (section 4.1
    of the sheet).  Each component is a non-negative integer:

      document    every edit of the document
      structure   page, section, list, footnote or float topology
      layout      geometry, metrics, flow or page style
      content     the document's semantic content
      dependency  a package, engine, font or asset binding
      viewport    view state only -- never invalidates exported layout

    Immutable and comparable; ``components`` gives them by name."""

    FIELDS = ("document", "structure", "layout", "content", "dependency",
              "viewport")
    __slots__ = FIELDS + ("_frozen",)

    def __init__(self, document=0, structure=0, layout=0, content=0,
                 dependency=0, viewport=0):
        for name, value in zip(self.FIELDS, (document, structure, layout,
                                             content, dependency, viewport)):
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value < 0:
                raise ValueError("revision %s must be a non-negative int"
                                 % name)
            object.__setattr__(self, name, value)
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AttributeError("RevisionVector is immutable")
        object.__setattr__(self, name, value)

    def as_tuple(self):
        return tuple(getattr(self, f) for f in self.FIELDS)

    def components(self):
        return dict(zip(self.FIELDS, self.as_tuple()))

    def __eq__(self, other):
        return (isinstance(other, RevisionVector)
                and other.as_tuple() == self.as_tuple())

    def __hash__(self):
        return hash(self.as_tuple())

    def __repr__(self):
        return "RevisionVector(%s)" % ", ".join(
            "%s=%d" % kv for kv in self.components().items())


__all__ = ("SCHEMA_VERSION", "TEX_PDF", "IMAGE_DERIVATIVE", "EXPORT_PDF",
           "MEASUREMENT", "KINDS", "PLATFORM_TAG", "ArtifactKey",
           "source_digest", "tex_pdf_key", "image_derivative_key",
           "measurement_key", "RevisionVector")
