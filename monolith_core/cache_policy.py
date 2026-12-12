"""
monolith_core.cache_policy -- the one table of every budgeted cache's limit
(Phase 0 of the cache, rendering and compilation build sheet: budgets).
Qt-free; imports nothing from the rest of Monolith.

Every cache whose contents grow with use holds a limit -- a byte budget or an
entry count, in memory or on disk.  Before this module each limit was a
constant private to its cache's module, so there was no single place that
said what Monolith may hold, and no way to set a limit without editing code.
Here each one is a :class:`CacheSpec`: the cache's name, the module that owns
it, its tier (memory or disk), its unit (bytes or entries), its DEFAULT, and
the range a configured value is clamped into -- its FLOOR and CEILING.  A
cache reads its limit from here when it is constructed (``limit``); the
constant its module used to hold is now an alias of the default here
(``default``), so the number lives in one place.

THE DEFAULTS are exactly the values the caches shipped with, so an
unconfigured Monolith holds and evicts exactly what it did before this table
existed.  THE CEILINGS are four times the defaults: a user may give a cache
more room, never an unbounded amount.  THE FLOORS keep a cache able to hold
what it needs at once:

  * the page flows and the recorded page layers never evict what is on
    screen (their own eviction rules protect the active page and the painted
    range), so they may be configured down to nothing;
  * every other cache protects only the entry it stored last, so a limit
    below what one screen needs would make it evict a visible entry for
    another and render the two in turn -- the rail's thumbnails would do so
    without end, since it renders every visible row that has none.  Their
    floor is an eighth of the default, which at every cache's measured entry
    size still holds several screens (the rail's 8 MB holds at least a dozen
    thumbnails at a device pixel ratio of 2, against the five to ten rows a
    screen shows);
  * an entry-count limit is at least one entry, and a disk byte limit at
    least one byte (the disk store refuses a non-positive one).

``configure`` applies a set of overrides (the user's, from the settings file,
or a harness's): an unknown name, or a value that is not an integer, is
ignored; every other value is clamped into its range.  It replaces whatever
was configured before, and a cache constructed afterwards uses the new
limits.  The app configures the table once at launch, before any cache
exists.

Caches whose limits are NOT here, and why:

  * the protected font-metric classes (``fonts.FontMetricsBase``,
    ``qt_metrics.QtFontMetrics``) keep their own bounds -- those classes
    must stay byte-identical;
  * memos whose key space is fixed by construction (the hyphenation
    patterns per language, the TFM files per design, a layout pass's own
    memos, a frame's own) cannot grow with use;
  * the measured sizes of compiled LaTeX blocks
    (``model_document.record_latex_block_size``) are not an optional
    acceleration: a block in the text flow lays out at its measured size, so
    dropping one changes the layout -- that bound is a document-model
    concern, not a cache budget.
"""

MEMORY = "memory"
DISK = "disk"
BYTES = "bytes"
ENTRIES = "entries"

_MIB = 1024 * 1024


class CacheSpec:
    """One budgeted cache's limit (see the module docstring).  Immutable."""

    __slots__ = ("name", "owner", "tier", "unit", "default", "floor",
                 "ceiling", "description", "_frozen")

    def __init__(self, name, owner, tier, unit, default, floor, ceiling,
                 description):
        object.__setattr__(self, "name", str(name))
        object.__setattr__(self, "owner", str(owner))
        object.__setattr__(self, "tier", str(tier))
        object.__setattr__(self, "unit", str(unit))
        object.__setattr__(self, "default", int(default))
        object.__setattr__(self, "floor", int(floor))
        object.__setattr__(self, "ceiling", int(ceiling))
        object.__setattr__(self, "description", str(description))
        if self.tier not in (MEMORY, DISK):
            raise ValueError("unknown cache tier %r" % (self.tier,))
        if self.unit not in (BYTES, ENTRIES):
            raise ValueError("unknown cache unit %r" % (self.unit,))
        if not 0 <= self.floor <= self.default <= self.ceiling:
            raise ValueError("cache %r: need 0 <= floor <= default <= "
                             "ceiling" % (self.name,))
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AttributeError("CacheSpec is immutable")
        object.__setattr__(self, name, value)

    def clamp(self, value):
        """``value`` clamped into ``[floor, ceiling]``."""
        return max(self.floor, min(self.ceiling, int(value)))

    def as_dict(self):
        return {"name": self.name, "owner": self.owner, "tier": self.tier,
                "unit": self.unit, "default": self.default,
                "floor": self.floor, "ceiling": self.ceiling,
                "description": self.description}


def _spec(name, owner, tier, unit, default, floor, description):
    return CacheSpec(name, owner, tier, unit, default, floor, 4 * default,
                     description)


def _eighth(default):
    """An eighth of ``default``, at least 1 (the newest-entry caches'
    floor, see the module docstring)."""
    return max(1, default // 8)


_SPECS = (
    _spec("page_flows", "monolith_qt.page_view", MEMORY, BYTES,
          256 * _MIB, 0,
          "Cached page flows at their estimated resident size "
          "(flow_residency.flow_bytes)."),
    _spec("paint_recordings", "monolith_qt.page_view", MEMORY, BYTES,
          48 * _MIB, 0,
          "Recorded page layers (paint_recorder.RecordingCache)."),
    _spec("page_rasters", "monolith_qt.page_view", MEMORY, BYTES,
          256 * _MIB, 32 * _MIB,
          "Page rasters at their device pixel size "
          "(page_raster.PageRasterCache); the pages on screen are never "
          "evicted."),
    _spec("thumbnails", "monolith_qt.page_rail", MEMORY, BYTES,
          64 * _MIB, _eighth(64 * _MIB),
          "Page-rail thumbnails at their physical pixel size."),
    _spec("block_pixmaps", "monolith_qt.block_render_cache", MEMORY, BYTES,
          128 * _MIB, _eighth(128 * _MIB),
          "Rasterised LaTeX blocks at their physical pixel size."),
    _spec("block_pixmap_entries", "monolith_qt.block_render_cache", MEMORY,
          ENTRIES, 128, _eighth(128),
          "How many rasterised LaTeX blocks are kept."),
    _spec("block_pdfs", "monolith_qt.block_render_cache", MEMORY, ENTRIES,
          64, _eighth(64),
          "Compiled LaTeX block PDFs held in their compile folders; the "
          "same count bounds the remembered compile failures and the "
          "remembered unavailable blocks."),
    _spec("media_pixmaps", "monolith_qt.media_render_cache", MEMORY, BYTES,
          64 * _MIB, _eighth(64 * _MIB),
          "Decoded images at their physical pixel size."),
    _spec("media_failed", "monolith_qt.media_render_cache", MEMORY, ENTRIES,
          256, _eighth(256),
          "Image renderings remembered as undecodable, so they are not "
          "retried on every repaint."),
    _spec("figure_label_metrics", "monolith_qt.math_render", MEMORY, BYTES,
          2 * _MIB, _eighth(2 * _MIB),
          "Measured figure labels."),
    _spec("table_cell_metrics", "monolith_qt.math_render", MEMORY, BYTES,
          8 * _MIB, _eighth(8 * _MIB),
          "Measured table-cell text runs."),
    _spec("math_label_metrics", "monolith_qt.math_render", MEMORY, BYTES,
          1 * _MIB, _eighth(1 * _MIB),
          "Measured math-script character boxes."),
    _spec("delimiter_assemblies", "monolith_qt.math_delimiter_faces", MEMORY,
          ENTRIES, 256, _eighth(256),
          "Assembled extensible math delimiters."),
    _spec("format_routing_history", "monolith_core.block_format", MEMORY,
          ENTRIES, 1000, _eighth(1000),
          "Per package set, how often it compiled and how long its last "
          "plain compile took (the precompiled-format routing)."),
    _spec("figure_pdfs_disk", "monolith_core.figure_export", DISK, BYTES,
          512 * _MIB, _eighth(512 * _MIB),
          "Compiled figure and LaTeX block PDFs shared by the canvas and "
          "the export, on disk (a target: the entry just stored is kept "
          "even when it alone exceeds it)."),
    _spec("figure_pdf_entries_disk", "monolith_core.figure_export", DISK,
          ENTRIES, 4096, _eighth(4096),
          "How many compiled figure and LaTeX block PDFs are kept on disk."),
    _spec("formats_disk", "monolith_core.block_format", DISK, ENTRIES,
          6, _eighth(6),
          "Precompiled TeX formats kept on disk (about 20 MB each)."),
    _spec("artifact_index_entries", "monolith_core.artifact_store", MEMORY,
          ENTRIES, 4096, _eighth(4096),
          "Artifacts the artifact store remembers in memory: the manifests "
          "and paths of ready artifacts and the failures it may reuse."),
    _spec("artifacts_disk", "monolith_core.artifact_store", DISK, BYTES,
          1024 * _MIB, _eighth(1024 * _MIB),
          "The artifact store's byte quota on disk: compiled PDFs, exported "
          "documents and image derivatives (collected to 90% once passed)."),
    _spec("artifact_entries_disk", "monolith_core.artifact_store", DISK,
          ENTRIES, 16384, _eighth(16384),
          "How many artifacts the artifact store keeps on disk."),
    _spec("compile_workspace", "monolith_qt.export_pdf_command", DISK, BYTES,
          512 * _MIB, _eighth(512 * _MIB),
          "The warm export workspace's staged figures and images, kept "
          "between exports so a re-export stages only what changed "
          "(dropped past this, after a failed compile, or when idle)."),
)

_BY_NAME = {spec.name: spec for spec in _SPECS}
if len(_BY_NAME) != len(_SPECS):
    raise RuntimeError("cache_policy: duplicate cache name")

# name -> the configured (clamped) value; a name absent uses its default.
_configured = {}


def spec(name):
    """The :class:`CacheSpec` of the cache ``name`` (KeyError when there is
    none: a cache asking for a limit it has no entry for is a programming
    error, not a configuration one)."""
    return _BY_NAME[name]


def specs():
    """Every :class:`CacheSpec`, in the table's order."""
    return _SPECS


def default(name):
    """The default limit of the cache ``name``."""
    return _BY_NAME[name].default


def limit(name):
    """The limit the cache ``name`` is to be constructed with now: its
    configured value, else its default."""
    found = _configured.get(name)
    if found is not None:
        return found
    return _BY_NAME[name].default


def configure(overrides):
    """Replace every configured limit with ``overrides`` -- a mapping (or an
    iterable of pairs) of cache name to limit.  An unknown name, or a value
    that is not an integer (a boolean is not one), is ignored; every other
    value is clamped into its cache's range.  Returns the applied values,
    by name.  Never raises on a malformed override."""
    if isinstance(overrides, dict):
        items = list(overrides.items())
    else:
        try:
            items = list(overrides or ())
        except TypeError:
            items = []
    applied = {}
    for item in items:
        try:
            name, value = item
        except (TypeError, ValueError):
            continue
        found = _BY_NAME.get(name) if isinstance(name, str) else None
        if found is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        applied[name] = found.clamp(value)
    _configured.clear()
    _configured.update(applied)
    return dict(applied)


def configured():
    """The configured limits, by name (an empty dict: every cache at its
    default)."""
    return dict(_configured)


def inventory():
    """Every cache's spec as plain data, with the limit it would be
    constructed with now (``limit``) -- the diagnostics view of what
    Monolith may hold."""
    rows = []
    for one in _SPECS:
        row = one.as_dict()
        row["limit"] = limit(one.name)
        rows.append(row)
    return rows


__all__ = ("MEMORY", "DISK", "BYTES", "ENTRIES", "CacheSpec", "spec",
           "specs", "default", "limit", "configure", "configured",
           "inventory")
