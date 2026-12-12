"""monolith_core.import_adapter_ir_json -- the synthetic IR adapter.

Phase 4's exit gate: "a synthetic adapter can exercise every IR node and every
report disposition." This adapter reads a Monolith import-IR JSON file -- a
serialized IR node tree, with the adapter-reported dispositions and diagnostics
it carries -- so ANY IR, every node kind and every disposition included, can be
driven through the real pipeline: supervised worker, bounded validation,
mapping, report, commit and source preservation. It is also the reference
against which the format adapters (DOCX, LaTeX, Markdown) are checked.

File format (``application/vnd.monolith.import-ir+json``), UTF-8 JSON whose
FIRST key is the signature, so recognition needs only the first bytes::

    {"monolith_import_ir": 1,
     "root": <IRNode.to_dict() of a "document" node>,
     "diagnostics": [<ImportDiagnostic.to_dict()>, ...]}   (optional)

The file carries no source identity: a file cannot contain its own hash. The
adapter supplies it -- the staged source's SHA-256 and size -- and loads the
whole IR through ``ImportIR.from_dict``, the bounded, iterative loader every
IR crosses a process boundary with. Before decoding, the JSON's bracket
nesting is measured iteratively and held to the IR nesting budget, because
Python's JSON decoder recurses.

Qt-free; runs only inside the supervised import worker.
"""

import json

from .import_adapter import ImportAdapter
from .import_ir import IMPORT_IR_SCHEMA_VERSION, ImportIR
from .import_limits import ImportLimitError
from .import_report import require_keys


IR_JSON_FORMAT = "application/vnd.monolith.import-ir+json"
IR_JSON_SIGNATURE = b'{"monolith_import_ir"'
IR_JSON_FILE_VERSION = 1

# A node is at most three JSON containers deep (the node object, its
# "children" list, its "attrs" object's values); the rest is the file wrapper
# and a diagnostic's params.
_CONTAINERS_PER_NODE = 3
_WRAPPER_DEPTH = 4


def _json_depth(text, limit):
    """The deepest bracket nesting in the JSON ``text`` (brackets inside
    strings ignored), stopping with ``ImportLimitError`` once it passes
    ``limit``. Iterative, linear in ``len(text)``."""
    depth = deepest = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > deepest:
                deepest = depth
                if deepest > limit:
                    raise ImportLimitError("ir json nesting depth", deepest,
                                           limit)
        elif ch in "]}":
            depth -= 1
    return deepest


def _refuse_constant(name):
    raise ValueError("the IR JSON file contains the non-finite number %s"
                     % name)


class IrJsonAdapter(ImportAdapter):
    """Reads a Monolith import-IR JSON file."""

    NAME = "monolith_ir"
    VERSION = 1
    FORMATS = (IR_JSON_FORMAT,)
    EXTENSIONS = (".monoir",)

    def probe(self, header, filename, path, limits):
        body = bytes(header)
        if body.startswith(b"\xef\xbb\xbf"):
            body = body[3:]
        if body.lstrip(b" \t\r\n").startswith(IR_JSON_SIGNATURE):
            return self.probe_result(IR_JSON_FORMAT, 1.0)
        return None

    def parse(self, stream, *, source_sha256, source_bytes, filename, options,
              limits, cancelled):
        raw = stream.read()
        # The BOM is removed explicitly rather than by the "utf-8-sig" codec:
        # that codec's module loads on first use, and the confined worker
        # refuses every import after start-up; "utf-8" is always loaded.
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as ex:
            raise ValueError("the IR JSON file is not valid UTF-8 (%s)" % ex)
        _json_depth(text, _CONTAINERS_PER_NODE * limits.max_ir_nesting_depth
                    + _WRAPPER_DEPTH)
        try:
            data = json.loads(text, parse_constant=_refuse_constant)
        except json.JSONDecodeError as ex:
            raise ValueError("the IR JSON file is not valid JSON (%s)" % ex)
        require_keys(data, "IR JSON file", ("monolith_import_ir", "root"),
                     ("diagnostics",))
        version = data["monolith_import_ir"]
        if type(version) is not int or version != IR_JSON_FILE_VERSION:
            raise ValueError("unsupported IR JSON file version %r (this build "
                             "reads %d)" % (version, IR_JSON_FILE_VERSION))
        return ImportIR.from_dict({
            "kind": ImportIR.KIND,
            "schema_version": IMPORT_IR_SCHEMA_VERSION,
            "adapter": self.NAME,
            "adapter_version": self.VERSION,
            "source": {"sha256": source_sha256, "format": IR_JSON_FORMAT,
                       "bytes": source_bytes},
            "root": data["root"],
            "diagnostics": data.get("diagnostics", []),
        }, limits)
