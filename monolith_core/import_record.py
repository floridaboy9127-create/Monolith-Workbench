"""monolith_core.import_record -- the persisted account of one import.

Pipeline step 11 of the import specification: "persist the full report and
source fingerprint in the project package." Every committed import leaves one
:class:`ImportRecord` in the document's import ledger (``Document.imports``):
its id, its mode, its preserved original source, and -- for an import that
converted the source -- the mapper version that produced its content, its
full :class:`~monolith_core.import_report.ImportReport` and, for content read
from the pages of a fixed-layout source, its **source map**
(:class:`SourceMapEntry`): where on which page each element was read, in what
reading order, how its structure was arrived at and what became of it -- what
the specification asks be kept "so the user can compare reconstruction with
the source" (Phase 8).

The three modes this build commits (:data:`IMPORT_MODES`):

* ``insert`` -- converted and inserted into an existing document;
* ``new_project`` -- converted into a new project;
* ``attach`` -- the specification's "attach original source": the file and
  its provenance are stored WITHOUT any conversion (no adapter, no report).

**The original source is kept by reference, not by a second storage path.** A
record's ``source`` is the content-addressed id of the imported file,
registered in the document's asset manifest as an ``import_source`` asset
(:func:`source_asset`), whose descriptor carries the file's provenance (name,
format, size, hash, adapter). A project package persists exactly the assets its
``document.json`` mentions (``project_package.persisted_manifest``), and a
record mentions its source -- so every writer (Save, autosave,
snapshots, recovery, conflict copies) keeps the original bytes, the package
reader hash-verifies them, identical sources are stored once, and the asset
budgets bound them, all through the machinery that already does this for
images. When Undo removes an import's record, nothing mentions its source any
more, and the next save no longer carries it. An ``unsupported`` disposition --
"retained in the source package" -- is therefore true.

Qt-free.
"""

import re
import uuid

from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError
from .import_report import (
    DISPOSITIONS,
    ImportReport,
    Reconstruction,
    SourceRegion,
    require_choice,
    require_keys,
    require_limits,
    require_text,
)
from .media_model import (
    AssetId, ImportProvenance, MediaAsset, FrozenValue as _FrozenValue,
)


# 2: a record names its ``source`` (attachments exist).
# 3: a converted record may carry its ``source_map``.
# 4: a source map entry may be on the ``ocr`` basis, with its confidence
# (``import_report.Reconstruction``).
IMPORT_RECORD_SCHEMA_VERSION = 4

# The modes this build commits. "Import as fixed pages" belongs to fixed-layout
# intake (import specification Phase 8) and joins this tuple with it.
IMPORT_MODES = ("insert", "new_project", "attach")
IMPORT_MODE_ATTACH = "attach"

# The format recorded for an attached source: attaching never reads the file's
# content, so its format is not determined.
ATTACHED_SOURCE_FORMAT = "application/octet-stream"

# The media kind of an imported original (``media_model.MEDIA_KINDS``).
IMPORT_SOURCE_KIND = "import_source"

_IMPORT_ID = re.compile(r"\A[0-9a-f]{32}\Z")


class SourceMapEntry(_FrozenValue):
    """One element of a record's source map: the IR ``kind`` it was read
    as, its :class:`SourceRegion` (page, box, reading order), its
    :class:`Reconstruction` (basis and the evidence for its text), and the
    ``disposition`` the import gave it in the end."""

    __slots__ = ("kind", "region", "reconstruction", "disposition")

    KIND = "source_map_entry"

    def __init__(self, *, kind, region, reconstruction, disposition):
        self._set("kind", require_text(kind, "SourceMapEntry.kind",
                                       allow_empty=False))
        if not isinstance(region, SourceRegion):
            raise TypeError("SourceMapEntry.region must be a SourceRegion, "
                            "got %s" % type(region).__name__)
        if not isinstance(reconstruction, Reconstruction):
            raise TypeError("SourceMapEntry.reconstruction must be a "
                            "Reconstruction, got %s"
                            % type(reconstruction).__name__)
        disposition = require_choice(disposition,
                                     "SourceMapEntry.disposition",
                                     DISPOSITIONS)
        if not reconstruction.allows(disposition):
            raise ValueError("a %s reconstruction cannot be %s"
                             % (reconstruction.basis, disposition))
        self._set("region", region)
        self._set("reconstruction", reconstruction)
        self._set("disposition", disposition)

    def to_dict(self):
        return {"kind": self.KIND, "element": self.kind,
                "region": self.region.to_dict(),
                "reconstruction": self.reconstruction.to_dict(),
                "disposition": self.disposition}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "SourceMapEntry", ("kind", "element", "region",
                                              "reconstruction",
                                              "disposition"))
        if data["kind"] != cls.KIND:
            raise ValueError("SourceMapEntry.kind must be %r, got %r"
                             % (cls.KIND, data["kind"]))
        return cls(kind=data["element"],
                   region=SourceRegion.from_dict(data["region"]),
                   reconstruction=Reconstruction.from_dict(
                       data["reconstruction"]),
                   disposition=data["disposition"])

    def __eq__(self, other):
        return (isinstance(other, SourceMapEntry)
                and other.to_dict() == self.to_dict())

    def __hash__(self):
        return hash((self.kind, self.region, self.reconstruction,
                     self.disposition))


def source_map(ir, final_dispositions):
    """The source map of ``ir`` (an ``import_ir.ImportIR``): one
    :class:`SourceMapEntry` per node read from a page and reconstructed, in
    reading order, each with the disposition ``final_dispositions`` (node id
    -> disposition, the mapper's) gives it, else its own."""
    entries = []
    for node, _depth in ir.iter_nodes():
        if node.region is None or node.reconstruction is None:
            continue
        entries.append(SourceMapEntry(
            kind=node.kind, region=node.region,
            reconstruction=node.reconstruction,
            disposition=final_dispositions.get(node.node_id,
                                               node.disposition)))
    entries.sort(key=lambda entry: entry.region.order)
    return tuple(entries)


class ImportRecord(_FrozenValue):
    """One committed import: ``import_id`` (32 lowercase hex characters,
    unique within a document), ``mode`` (one of :data:`IMPORT_MODES`),
    ``source`` (the ``AssetId`` of the preserved original), and -- exactly
    when the mode converts the source (not ``attach``) -- ``mapper_version``
    (the ``import_delta`` mapper that produced the content), ``report``
    (the end-to-end :class:`ImportReport`, whose ``source_sha256`` must be
    ``source``) and its ``source_map`` (a tuple of :class:`SourceMapEntry`,
    empty when nothing was read from a page). An attachment has none of
    them: nothing was converted."""

    __slots__ = ("import_id", "mode", "source", "mapper_version", "report",
                 "source_map")

    KIND = "import_record"

    def __init__(self, *, import_id, mode, source, mapper_version, report,
                 source_map=()):
        import_id = require_text(import_id, "ImportRecord.import_id")
        if not _IMPORT_ID.match(import_id):
            raise ValueError("ImportRecord.import_id must be 32 lowercase hex "
                             "characters, got %r" % (import_id,))
        self._set("import_id", import_id)
        mode = require_choice(mode, "ImportRecord.mode", IMPORT_MODES)
        self._set("mode", mode)
        source = AssetId.coerce(source)
        self._set("source", source)
        source_map = tuple(source_map)
        for entry in source_map:
            if not isinstance(entry, SourceMapEntry):
                raise TypeError("ImportRecord.source_map holds "
                                "SourceMapEntry items, got %s"
                                % type(entry).__name__)
        if mode == IMPORT_MODE_ATTACH:
            if mapper_version is not None or report is not None \
                    or source_map:
                raise ValueError("an attached source records no mapper "
                                 "version, no report and no source map: "
                                 "nothing was converted")
        else:
            if (type(mapper_version) is not int or mapper_version < 1):
                raise ValueError("ImportRecord.mapper_version must be a "
                                 "positive int, got %r" % (mapper_version,))
            if not isinstance(report, ImportReport):
                raise TypeError("ImportRecord.report must be an ImportReport, "
                                "got %s" % type(report).__name__)
            if report.source_sha256 != source:
                raise ValueError("the import's report describes a different "
                                 "source than the record's")
        self._set("mapper_version", mapper_version)
        self._set("report", report)
        self._set("source_map", source_map)

    @classmethod
    def new(cls, *, report, mapper_version, mode, source_map=()):
        """A record, with a freshly minted id, of a converted import (``mode``
        ``insert`` or ``new_project``) whose source is the report's, with its
        ``source_map`` (:func:`source_map`)."""
        if mode == IMPORT_MODE_ATTACH:
            raise ValueError("an attachment is recorded by "
                             "ImportRecord.attachment")
        return cls(import_id=uuid.uuid4().hex, mode=mode,
                   source=report.source_sha256,
                   mapper_version=mapper_version, report=report,
                   source_map=source_map)

    @classmethod
    def attachment(cls, *, source):
        """A record, with a freshly minted id, of ``source`` attached without
        conversion."""
        return cls(import_id=uuid.uuid4().hex, mode=IMPORT_MODE_ATTACH,
                   source=source, mapper_version=None, report=None)

    def __eq__(self, other):
        if not isinstance(other, ImportRecord):
            return NotImplemented
        return (self.import_id == other.import_id and self.mode == other.mode
                and self.source == other.source
                and self.mapper_version == other.mapper_version
                and self.report == other.report
                and self.source_map == other.source_map)

    def __hash__(self):
        return hash((self.import_id, self.mode, self.source.hex))

    @property
    def source_asset_id(self):
        """The ``AssetId`` of the preserved original source."""
        return self.source

    def to_dict(self):
        return {
            "kind": self.KIND,
            "schema_version": IMPORT_RECORD_SCHEMA_VERSION,
            "import_id": self.import_id,
            "mode": self.mode,
            "source": self.source.hex,
            "mapper_version": self.mapper_version,
            "report": (self.report.to_dict() if self.report is not None
                       else None),
            "source_map": [entry.to_dict() for entry in self.source_map],
        }

    @classmethod
    def from_dict(cls, data, limits=DEFAULT_IMPORT_LIMITS):
        """Strictly rebuild a record: exactly the documented keys of its schema
        version, and any report validated (and bounded by ``limits``) by
        ``ImportReport.from_dict``. A version-1 record -- written before
        attachments existed, always an insertion, its source named by its
        report -- is read as that, and a version-2 record as one with no
        source map; a version-3 record, whose source map holds no element
        recognized by OCR (that basis is version 4's), as written; any other
        version is refused. A source map longer than
        ``limits.max_ir_nodes`` -- more elements than any import may read --
        is refused before an entry is built."""
        limits = require_limits(limits)
        if not isinstance(data, dict):
            raise ValueError("an ImportRecord must be a dict")
        version = data.get("schema_version")
        if type(version) is not int or version not in (1, 2, 3, 4):
            raise ValueError("unsupported ImportRecord schema_version %r (this "
                             "build reads 1 to %d)"
                             % (version, IMPORT_RECORD_SCHEMA_VERSION))
        if version == 1:
            require_keys(data, "ImportRecord",
                         ("kind", "schema_version", "import_id", "mode",
                          "mapper_version", "report"))
        elif version == 2:
            require_keys(data, "ImportRecord",
                         ("kind", "schema_version", "import_id", "mode",
                          "source", "mapper_version", "report"))
        else:
            require_keys(data, "ImportRecord",
                         ("kind", "schema_version", "import_id", "mode",
                          "source", "mapper_version", "report",
                          "source_map"))
        if data["kind"] != cls.KIND:
            raise ValueError("ImportRecord.kind must be %r, got %r"
                             % (cls.KIND, data["kind"]))
        report = (ImportReport.from_dict(data["report"], limits)
                  if data["report"] is not None else None)
        if version == 1:
            if data["mode"] != "insert" or report is None:
                raise ValueError("a version-1 ImportRecord is an insertion "
                                 "with a report")
            source = report.source_sha256
        else:
            source = require_text(data["source"], "ImportRecord.source",
                                  allow_empty=False)
        entries = data.get("source_map", [])
        if not isinstance(entries, list):
            raise ValueError("ImportRecord.source_map must be a list")
        if len(entries) > limits.max_ir_nodes:
            raise ImportLimitError("ir nodes", len(entries),
                                   limits.max_ir_nodes)
        source_map = [SourceMapEntry.from_dict(entry) for entry in entries]
        if version < 4 and any(entry.reconstruction.basis == "ocr"
                               for entry in source_map):
            raise ValueError("a version-%d ImportRecord holds an element "
                             "recognized by OCR, which version 4 introduced"
                             % version)
        return cls(import_id=data["import_id"], mode=data["mode"],
                   source=source, mapper_version=data["mapper_version"],
                   report=report, source_map=source_map)


def source_asset(*, asset_id, byte_length, source_format, original_filename,
                 adapter, adapter_version):
    """The asset-manifest descriptor of an imported original: an
    ``import_source`` :class:`MediaAsset` whose provenance names the file, its
    format, its size and hash, and the adapter (and version) that read it."""
    asset_id = AssetId.coerce(asset_id)
    return MediaAsset(
        asset_id=asset_id, media_kind=IMPORT_SOURCE_KIND,
        source_format=source_format, original_filename=original_filename,
        byte_length=byte_length,
        source_provenance=ImportProvenance(
            original_filename=original_filename, source_format=source_format,
            byte_length=byte_length, source_sha256=asset_id.hex,
            adapter=adapter, adapter_version=adapter_version))
