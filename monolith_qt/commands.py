"""
monolith_qt.commands — command registry, dispatch, and all 44 handlers.

Ported faithfully from the original commands.py. The registry, base
Command, and dispatch are toolkit-agnostic. Handlers operate on the
Document through a small CommandContext that also provides repaint,
status, clipboard, an optional compiler proxy, and optional UI hooks
(symbol/stat/help panels) that later phases wire in.

Commands that, in the finished app, gather input via a dialog (math
fields, a color, a file path) take that input as arguments to execute()
here; the dialog is a later phase. Every handler does real work — no
placeholders.
"""

import gc
import io
import hashlib
import importlib
import os
import threading
import json
import time
import shutil
import datetime
import tempfile

from PySide6.QtCore import (
    QBuffer, QByteArray, QEventLoop, QMimeData, Qt, QThread, QTimer, Signal)
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtWidgets import (
    QFileDialog, QInputDialog, QMessageBox, QProgressDialog)

from monolith_core import (
    Document,
    DEFAULT_DOCUMENT_RESOURCE_POLICY,
    Fraction, Sqrt, Vector, Integral, Sum, Product,
    Limit, Matrix, Cases, Differential, LineBreak,
    OverUnderBrace, Aligned, Gathered, Array,
    MathContainer,
)
from monolith_core.doc_store import (
    read_json_bounded, replace_with_retry,
    CoalescingDocWriter, BOUND_WRITE_WAIT_TIMEOUT_S,
    document_revision, DocumentConflictError, write_file_atomic)
# L-14 (2026-09-07 audit): the single shared statistics authority
# (words/chars/chars_nows/pages/lines) StatCommand.stats() below now
# delegates to, instead of maintaining its own independent computation
# that disagreed with it on newline and empty-text semantics.
from monolith_core.doc_stats import compute_doc_stats
from monolith_core.model_document import citation_keys_of
from monolith_core.math_syntax import (
    ellipsis_matrix_cells, nested_radical_level_index,
)
from monolith_core.models import (
    Glyph, CitationGlyph, FigureContainer, TableContainer,
    LatexBlockContainer, TextBoxContainer,
    FloatingObject,
    ImageStructure, MediaContainer,
    EquationRefGlyph,
    FootnoteContainer, MarginNoteContainer,
    UnknownAtomGlyph,
    glyph_to_dict, glyph_from_dict,
    existing_eq_keys, remint_duplicate_equation_keys,
    SCALE_POINTS_PT, DEFAULT_HORIZONTAL_ALIGN,
    DEFAULT_PAGE_SIZE, STANDARD_PAGE_SIZES,
)
# Phase 8 version snapshots: the Qt-free timeline store SaveDocCommand
# records into after every successful write (best-effort by design).
from monolith_core import snapshots as _snapshots
# Workbench media import: package read (OpenDocCommand's loader) plus the
# session-scoped content-addressed byte store its blobs are staged into. All
# Qt-free Core; the Qt layer only orchestrates them.
from monolith_core.project_package import (
    looks_like_package, load_package_with_revision, PackageWriteOperation,
    persisted_manifest)
from monolith_core.import_limits import DEFAULT_IMPORT_LIMITS
from monolith_qt.asset_sessions import AssetSession
from monolith_qt.exception_diagnostics import record_exception


class _LazyModule:
    """Import an action-specific Core subsystem on its first attribute use.

    Import, OCR and reference-build modules account for a substantial eager
    startup chain but are not touched until the user starts one of those
    commands.  This proxy preserves their module-style call sites and exception
    classes while keeping normal editor launch independent of that chain.
    """

    __slots__ = ("_name", "_module", "_lock")

    def __init__(self, name):
        self._name = name
        self._module = None
        self._lock = threading.Lock()

    def _load(self):
        module = self._module
        if module is None:
            with self._lock:
                module = self._module
                if module is None:
                    module = importlib.import_module(self._name)
                    self._module = module
        return module

    def __getattr__(self, name):
        return getattr(self._load(), name)


import_pipeline = _LazyModule("monolith_core.import_pipeline")
import_registry = _LazyModule("monolith_core.import_registry")
media_ingest = _LazyModule("monolith_core.media_ingest")
import_release = _LazyModule("monolith_core.import_release")
import_telemetry = _LazyModule("monolith_core.import_telemetry")
import_fidelity = _LazyModule("monolith_core.import_fidelity")
latex_build = _LazyModule("monolith_core.latex_build")
latex_build_aux = _LazyModule("monolith_core.latex_build_aux")
latex_dependencies = _LazyModule("monolith_core.latex_dependencies")
latex_intake = _LazyModule("monolith_core.latex_intake")
latex_project = _LazyModule("monolith_core.latex_project")
ocr_engine = _LazyModule("monolith_core.ocr_engine")
from monolith_core.import_limits import ImportLimitError
from monolith_core.import_report import DISPOSITIONS
from monolith_core.image_probe import JPEG_MIME, PNG_MIME
# The bulk-paste session (the Bulk Paste Responsiveness build sheet): a paste
# too large for one event is accepted here and done a slice at a time by the
# window's pagination pump (monolith_qt.bulk_pump); its decoding below is
# written once, as step generators (monolith_core.resumable), the synchronous
# route running them straight through.
from monolith_core.bulk_paste import (
    BULK_PASTE_GLYPH_THRESHOLD, BulkPasteSession, PastePayload,
    build_provisional_run_steps, count_costly, glyph_list_source,
    rich_payload_may_be_bulk, takes_bulk_route)
from monolith_core.resumable import ITEM_STRIDE, PARK, drive
from monolith_core.foreground import (
    REBUILD_SWITCH_INTERVAL_S, switch_interval)
from monolith_core.metrics_scope import (
    bind_metrics_context, current_metrics_context,
    run_with_metrics_context)
# WP-10.3 document style guide: the Qt-free value object APPLY_STYLE_GUIDE
# constructs from the dialog's fields and hands to Document.apply_style_guide.
# The command layer builds the value object and never validates its contents --
# the value object validates itself, which is why it is a value object.
from monolith_core.style_guide import StyleGuide
# The window's saves (the Sub-100 ms Latency Hardening build sheet, its 7.3):
# a Save is a SaveSession of the window's SaveCoordinator -- snapshot,
# serialisation a slice at a time, the write on the writer's thread.
from monolith_qt.save_session import SAVE as _SAVE_KIND
# Toolkit-agnostic decoration key sets: shared validation for the pen
# underline/box/bullet commands below (the export-side LaTeX emitters for
# these decorations moved to monolith_qt.export_pdf_command with
# ExportPdfCommand -- these three key sets are the only names from this
# module still needed here).
from monolith_core.text_styles import (
    UNDERLINE_KEYS as _UNDERLINE_KEYS,
    BOX_KEYS as _BOX_KEYS,
    BULLET_KEYS as _BULLET_KEYS,
)


# _SYMBOL_MACRO_DEFS and _INTEGRAL_MACRO_DEFS moved to
# monolith_qt.export_pdf_command (M-02, 2026-09-11 audit fix) -- they
# were used exclusively by ExportPdfCommand, which moved there too.


# ============================================================================
# Clipboard payload helpers (ported verbatim; toolkit-agnostic)
# ============================================================================

CLIP_MAGIC_PREFIX = "MONOLITH-CLIP-V1:"
# Each image a Monolith copy references also travels on the clipboard as its
# original encoded bytes, under this prefix followed by the asset's SHA-256 --
# so a paste into another Monolith process, which does not hold those bytes,
# still receives them exactly. The rich payload names the asset ids; paste
# re-validates every byte it takes from here through the ingestion service.
CLIP_ASSET_MIME_PREFIX = "application/x-monolith-asset-"


def _glyph_deepcopy(g):
    """Fresh Glyph (or subclass) with the same payload, via the dict format."""
    return glyph_from_dict(glyph_to_dict(g))


def _clipboard_glyph_dict(g):
    """``g``'s dict format as the clipboard carries it: a block of the
    reference list (``LatexBlock.role``) copied as a block of its own -- the
    reference list is what the document makes of its citations
    (Document.sync_reference_list), never a block a paste places, so the
    copy of one of its items is the copy's own block."""
    d = glyph_to_dict(g)
    block = d.get("latex_block")
    if isinstance(block, dict) and "role" in block:
        block = dict(block)
        del block["role"]
        d = dict(d)
        d["latex_block"] = block
    return d


def _clipboard_copy(g):
    """A fresh copy of ``g`` as the clipboard holds it
    (:func:`_clipboard_glyph_dict`)."""
    return glyph_from_dict(_clipboard_glyph_dict(g))


# L-13 (2026-09-07 audit): a freshly-constructed, default-styled Glyph,
# used only as a comparison reference by _has_style below -- never
# inserted into any document. Built once, at import time, from the same
# constructor every real glyph goes through, rather than hand-enumerating
# each attribute's default value a second time here: this is Glyph's own
# stated defaults, not a second, independently-maintained copy of them
# that could drift out of sync if Glyph's constructor defaults ever
# change.
_PLAIN_GLYPH_REFERENCE = Glyph(" ")


def _has_style(g):
    """True iff `g` carries a non-default value for any style attribute
    Glyph itself defines -- scale_idx, bold, color, underline, box,
    bullet, bullet_size, family, layout_mode, align, size_pt_override,
    superscript_level, subscript_level, math -- everything except char.

    L-13 (2026-09-07 audit): _clipboard_encode's has_rich check below
    already covers every atom-container kind (P2-H1, 2026-09-02 audit),
    but an ORDINARY Glyph carrying its own per-glyph styling -- bold,
    a color, an underline, a bullet -- was never one of those kinds, so
    has_rich was False for it and _clipboard_encode fell all the way to
    plain g.char text, discarding every one of those attributes. A
    same-session paste never showed this: PasteCommand's from_cache path
    reuses the ORIGINAL cached Glyph objects directly whenever the OS
    clipboard's text still matches what Copy/Cut last wrote, bypassing
    the lossy plain-text payload entirely. Paste into a different app, a
    different Monolith window, or after the cache is invalidated
    (EQ-07, Phase 2 audit -- e.g. New/Open/restore) and only the bare,
    unstyled plain text that was ever actually written to the real OS
    clipboard is left to decode from. Confirmed directly: copying bold
    text and decoding the resulting clipboard payload as a fresh session
    would (bypassing the in-process cache) lost the bold attribute
    entirely; with this check, the same copy already produces the rich
    JSON payload, which glyph_to_dict/glyph_from_dict already round-trip
    losslessly for an ordinary Glyph -- the same mechanism this function
    already trusts for every atom-container kind.

    Iterated from Glyph.__slots__ itself rather than a hand-written
    attribute list, so a style attribute Glyph gains in the future is
    covered automatically instead of silently falling through this
    check unnoticed."""
    ref = _PLAIN_GLYPH_REFERENCE
    for slot in Glyph.__slots__:
        if slot == "char":
            continue
        if getattr(g, slot, None) != getattr(ref, slot, None):
            return True
    return False


def _clipboard_encode(doc, glyphs):
    """Plain text if every glyph is a plain char with default styling;
    else a magic JSON blob.

    ``has_rich`` (finding P2-H1, 2026-09-02 audit) covers all eight atom
    container kinds -- the prior check named only four (MathContainer,
    CitationGlyph, FigureContainer, TableContainer), so a selection
    containing only LatexBlockContainer, TextBoxContainer, or
    EquationRefGlyph atoms took the plain-text branch below and
    serialised as nothing but their shared U+2588 sentinel char; pasted
    into a new context (no in-process cache to fall back on), that
    sentinel decoded back as a bare Glyph, permanently losing the atom's
    source, settings, or reference target.  UnknownAtomGlyph carries the
    identical gap -- confirmed by the same check -- so it is closed here
    too, even though the audit did not name it.

    Any CitationGlyph in the selection also has its bibliography record
    attached under the "bibliography" key (finding P2-H1) -- glyph_to_dict
    already round-trips a CitationGlyph's cite_key perfectly, but the
    record that key names lives in the SOURCE document's bibliography,
    not on the glyph itself, so without this a cross-document paste kept
    a valid-looking key pointing at nothing.

    An inline image (MediaContainer) is rich too, and a selection holding any
    lists each image's asset under the "assets" key (see _asset_entries):
    serialised as plain text an image became its U+2588 sentinel, so a paste
    outside the in-process cache replaced it with a block character. The
    caller puts each image's bytes on the clipboard beside this payload
    (_publish_clipboard).
    L-13 (2026-09-07 audit): has_rich is ALSO True when any glyph --
    including an ordinary, non-atom one -- carries non-default styling
    (see _has_style's own docstring for the full reasoning and the exact
    attributes checked). Previously an ordinary bold/coloured/underlined
    run of plain text was never one of the eight atom kinds above, so it
    still fell through to bare g.char text here, discarding every one of
    those attributes the moment the paste left this process's own
    in-memory clipboard cache."""
    has_rich = any(isinstance(g, (MathContainer, CitationGlyph, FigureContainer,
                                   TableContainer, LatexBlockContainer,
                                   TextBoxContainer, EquationRefGlyph,
                                   UnknownAtomGlyph, MediaContainer))
                   or _has_style(g)
                   for g in glyphs)
    if not has_rich:
        return "".join(g.char for g in glyphs)
    payload = {"glyphs": [_clipboard_glyph_dict(g) for g in glyphs]}
    asset_ids = _media_asset_ids(glyphs)
    if asset_ids:
        payload["assets"] = _asset_entries(doc, asset_ids)
    cite_keys = {key for g in glyphs for key in citation_keys_of(g)}
    if cite_keys:
        records = []
        for k in cite_keys:
            rec = doc.get_citation(k)
            if rec is not None:
                records.append(rec)
        if records:
            payload["bibliography"] = records
    return CLIP_MAGIC_PREFIX + json.dumps(payload, ensure_ascii=False)


def _clipboard_decode(text):
    """Decode clipboard text -> (glyphs, was_rich, bibliography_records).

    M-15 (2026-09-11 audit) fix: side-effect-free. This function used to
    call Document.import_citation_record() directly here, mutating
    doc.bibliography as a side effect of DECODING -- before
    PasteCommand.execute() ever checkpointed via begin_atom_edit(), so
    Undo could restore the glyph list but never the imported record (see
    Document.apply_pasted_glyphs' own docstring for the full mechanism
    and the exact exception path that could also leave an orphaned
    record behind while falling back to inserting the raw payload as
    plain text). This function no longer takes or touches `doc` at all:
    it decodes glyphs and returns the raw, unfiltered bibliography record
    dicts the payload carried, unimported. PasteCommand routes them
    through Document.apply_pasted_glyphs(), which owns filtering to
    records an actually-surviving glyph references, importing, remapping
    collided cite_keys, and committing or rolling back the whole
    transaction atomically.

    M-07 (2026-09-07 audit, still preserved): glyphs are decoded FIRST --
    an empty or entirely-malformed glyph list returns immediately with no
    bibliography records at all, so a payload that decodes to nothing
    usable can never carry an orphan import opportunity forward.

    _clipboard_decode_steps run to its end."""
    return drive(_clipboard_decode_steps(text))


def _clipboard_decode_steps(text):
    """_clipboard_decode (see there) as a step generator
    (monolith_core.resumable) whose value is its ``(glyphs, was_rich,
    bibliography_records)``: the rich payload is parsed element by element
    (_rich_payload_object_steps, exactly what ``json.loads`` gives) and the
    glyphs built ITEM_STRIDE at a time, so a bulk paste decodes a payload of
    any size a slice at a time."""
    if not isinstance(text, str):
        return ([], False, [])
    if text.startswith(CLIP_MAGIC_PREFIX):
        body = text[len(CLIP_MAGIC_PREFIX):]
        try:
            payload = yield from _rich_payload_object_steps(body)
            decoded = yield from _glyphs_of_payload_steps(payload)
            return decoded
        except Exception:
            pass
    glyphs = yield from _plain_glyph_steps(text)
    return (glyphs, False, [])


def _glyphs_of_payload_steps(payload):
    """The ``(glyphs, was_rich, bibliography_records)`` of a parsed rich
    payload (the dict a Monolith copy wrote): every glyph entry that decodes
    (glyph_from_dict; a malformed one is skipped), its bibliography records
    -- none when no glyph decoded (M-07: nothing decoded can carry no import
    forward).  A step generator, pausing every ITEM_STRIDE entries; a payload
    of the wrong shape raises (the caller falls back to plain text)."""
    out = []
    for i, d in enumerate(payload.get("glyphs", [])):
        if not (i + 1) % ITEM_STRIDE:
            yield
        try:
            g = glyph_from_dict(d)
        except Exception:
            continue
        out.append(g)
    if not out:
        return ([], True, [])
    records = payload.get("bibliography", []) or []
    return (out, True, records)


def _plain_glyph_steps(text):
    """One plain Glyph per character of ``text``, in order -- the plain-text
    paste -- built ITEM_STRIDE at a time.  A step generator whose value is
    the list."""
    out = []
    for i, ch in enumerate(text):
        out.append(Glyph(ch))
        if not (i + 1) % ITEM_STRIDE:
            yield
    return out


def _glyph_copies_steps(glyphs):
    """A fresh copy of every glyph of ``glyphs`` (_glyph_deepcopy), in
    order -- the in-session rich cache's paste -- ITEM_STRIDE at a time.  A
    step generator whose value is the list."""
    out = []
    for i, g in enumerate(glyphs):
        out.append(_glyph_deepcopy(g))
        if not (i + 1) % ITEM_STRIDE:
            yield
    return out


# JSON's whitespace (RFC 8259), the only characters the decoder skips
# between tokens.
_JSON_WS = frozenset(" \t\n\r")
_JSON_DECODER = json.JSONDecoder()


def _skip_json_ws(s, i):
    """The index of the first non-whitespace character of ``s`` at or after
    ``i`` (``len(s)`` when none)."""
    n = len(s)
    while i < n and s[i] in _JSON_WS:
        i += 1
    return i


def _rich_payload_object_steps(body):
    """``json.loads(body)`` for a rich clipboard payload -- the JSON object
    a Monolith copy writes -- as a step generator that parses it member by
    member and its ``"glyphs"`` array element by element, each value decoded
    by the standard decoder itself (``json.JSONDecoder.raw_decode``), so the
    object is exactly the one ``json.loads`` builds: the same values, the
    last of a repeated key kept, whitespace only where JSON allows it, and
    trailing data refused.  Raises ValueError where ``json.loads`` raises,
    and for a payload that is valid JSON but no object -- which every caller
    treats exactly as one ``json.loads`` refuses (a payload that is not an
    object is not a Monolith copy)."""
    i = _skip_json_ws(body, 0)
    if not body.startswith("{", i):
        raise ValueError("a rich clipboard payload is a JSON object")
    obj = {}
    i = _skip_json_ws(body, i + 1)
    if body.startswith("}", i):
        i += 1
    else:
        while True:
            if not body.startswith('"', i):
                raise ValueError("Expecting property name enclosed in "
                                 "double quotes")
            key, i = json.decoder.scanstring(body, i + 1, True)
            i = _skip_json_ws(body, i)
            if not body.startswith(":", i):
                raise ValueError("Expecting ':' delimiter")
            i = _skip_json_ws(body, i + 1)
            if key == "glyphs" and body.startswith("[", i):
                value, i = yield from _json_array_steps(body, i)
            else:
                value, i = _JSON_DECODER.raw_decode(body, i)
            obj[key] = value
            i = _skip_json_ws(body, i)
            if body.startswith(",", i):
                i = _skip_json_ws(body, i + 1)
                continue
            if body.startswith("}", i):
                i += 1
                break
            raise ValueError("Expecting ',' delimiter")
    if _skip_json_ws(body, i) != len(body):
        raise ValueError("Extra data")
    return obj


def _json_array_steps(s, i):
    """The JSON array starting at ``s[i]`` (a ``[``), decoded element by
    element with the standard decoder, as ``(list, end)`` -- end the index
    after its ``]``.  A step generator pausing every ITEM_STRIDE elements."""
    out = []
    i = _skip_json_ws(s, i + 1)
    if s.startswith("]", i):
        return out, i + 1
    while True:
        value, i = _JSON_DECODER.raw_decode(s, i)
        out.append(value)
        if not len(out) % ITEM_STRIDE:
            yield
        i = _skip_json_ws(s, i)
        if s.startswith(",", i):
            i = _skip_json_ws(s, i + 1)
            continue
        if s.startswith("]", i):
            return out, i + 1
        raise ValueError("Expecting ',' delimiter")


def _media_asset_ids(items):
    """The ``AssetId`` of every image among ``items`` -- glyphs, or floats'
    contents -- in first-seen order, each once."""
    seen = []
    for item in items:
        if (isinstance(item, MediaContainer)
                and isinstance(item.structure, ImageStructure)):
            asset_id = item.structure.image.asset_id
            if asset_id not in seen:
                seen.append(asset_id)
    return seen


def _asset_entries(doc, asset_ids):
    """The rich-payload record of each image asset a copy references: its id
    and the original filename the source document's manifest recorded (kept as
    provenance by the paste). Only identifiers travel in the payload -- never a
    descriptor to be trusted -- since paste re-derives every descriptor from the
    asset's own bytes."""
    entries = []
    for asset_id in asset_ids:
        asset = doc.asset_manifest.get(asset_id)
        name = asset.original_filename if asset is not None else ""
        entries.append({"asset_id": asset_id.hex, "original_filename": name})
    return entries


def _publish_clipboard(ctx, doc, payload, asset_ids):
    """Put a copy on the system clipboard. Without images this is the plain
    ``clipboard_set(payload)`` every copy has always made. With images the
    payload travels together with each image's original bytes under
    ``CLIP_ASSET_MIME_PREFIX`` + its SHA-256, so a paste into another Monolith
    process -- which does not hold those bytes -- is still lossless; a single
    image is also offered under its own standard MIME type (image/png or
    image/jpeg, the original bytes, no decode) for other applications. An image
    whose bytes this session does not hold is simply not attached; the paste
    then reports it unavailable rather than inventing it."""
    if not asset_ids:
        ctx.clipboard_set(payload)
        return
    repository = ctx.asset_repository
    formats = {}
    for asset_id in asset_ids:
        if not repository.contains(asset_id):
            continue
        with repository.open_blob(asset_id) as stream:
            formats[CLIP_ASSET_MIME_PREFIX + asset_id.hex] = stream.read()
    if len(asset_ids) == 1 and formats:
        asset = doc.asset_manifest.get(asset_ids[0])
        if asset is not None and asset.source_format:
            formats[asset.source_format] = next(iter(formats.values()))
    ctx.clipboard_set_mime(payload, formats)


def _clipboard_media_payload(text):
    """The image-float part of a Monolith rich clipboard payload, as
    ``(floats, names)`` -- the decoded ``FloatingObject`` list and a dict from
    asset hex id to the carried original filename -- or None when ``text`` is
    not a rich payload carrying floats. Side-effect-free, like
    :func:`_clipboard_decode`. Raises ``ValueError`` for a payload that claims
    floats but is malformed, so the paste refuses it rather than inserting a
    partial result."""
    if not (isinstance(text, str) and text.startswith(CLIP_MAGIC_PREFIX)):
        return None
    try:
        payload = json.loads(text[len(CLIP_MAGIC_PREFIX):])
    except ValueError:
        return None
    return _media_payload_of(payload)


def _media_payload_of(payload):
    """_clipboard_media_payload's answer for the parsed rich ``payload``
    (see there): ``(floats, names)``, None when it carries no floats; raises
    ValueError for floats that are malformed."""
    if not isinstance(payload, dict) or "floats" not in payload:
        return None
    float_dicts = payload["floats"]
    if not isinstance(float_dicts, list) or not float_dicts:
        raise ValueError("clipboard floats are malformed")
    floats = [FloatingObject.from_dict(d) for d in float_dicts]
    return floats, _clipboard_asset_names(payload)


def _clipboard_asset_names(payload):
    """The asset hex id -> original filename map a rich payload carries, with
    malformed entries ignored (a name is provenance only)."""
    names = {}
    for entry in payload.get("assets", []) or []:
        if (isinstance(entry, dict)
                and isinstance(entry.get("asset_id"), str)
                and isinstance(entry.get("original_filename", ""), str)):
            names[entry["asset_id"]] = entry.get("original_filename", "")
    return names


def _resolve_pasted_assets(ctx, images, names):
    """Validate the bytes behind every pasted image and return their
    ``MediaAsset`` descriptors keyed by ``AssetId``, or a human-readable reason
    the paste must be refused.

    ``images`` are the pasted ``ImageObject``s; ``names`` maps an asset hex id to
    the original filename the payload carried. A clipboard payload is untrusted
    input, so nothing it claims is believed: for each distinct asset the bytes
    are taken from this session's asset repository when it already holds that
    content, otherwise from the clipboard's ``CLIP_ASSET_MIME_PREFIX`` copy, and
    run through the same validated ``media_ingest.ingest_image`` every other
    route uses -- which probes, bounds, hashes and stages them. The ingested
    SHA-256 must equal the id the image references, and the orientation the
    bytes carry must equal the one the image claims; any failure refuses the
    whole paste, so no image is ever inserted referencing bytes this document
    cannot hold.

    The clipboard is read here, on the GUI thread; the ingestion runs through
    :func:`_run_intake`, in the same order and stopping at the same first
    problem. A cancelled validation returns ``(None, None)`` -- its status line
    is already set, so the caller adds no second message."""
    return _pasted_assets_outcome(
        _run_intake(ctx, "Paste", _pasted_asset_work(ctx, images, names)))


def _pasted_asset_work(ctx, images, names):
    """The validation work of every pasted image (see _resolve_pasted_assets),
    as the ``work(report, cancelled)`` an intake runs: the clipboard is read
    here, on the GUI thread; the returned work ingests, off it.  Its result is
    ``(assets by AssetId, None)`` or ``(None, reason)``."""
    repository = ctx.asset_repository
    jobs = []
    seen = set()
    for image in images:
        asset_id = image.asset_id
        if asset_id in seen:
            continue
        seen.add(asset_id)
        if repository.contains(asset_id):
            def open_stream(asset_id=asset_id):
                return repository.open_blob(asset_id)
        else:
            data = ctx.clipboard_data(CLIP_ASSET_MIME_PREFIX + asset_id.hex)
            if not data:
                open_stream = None
            else:
                def open_stream(data=data):
                    return io.BytesIO(data)
        jobs.append((asset_id, open_stream))

    def work(report, cancelled):
        resolved = {}
        for asset_id, open_stream in jobs:
            if open_stream is None:
                return None, "image data is not available"
            outcome = media_ingest.ingest_image(
                open_stream, repository,
                max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_asset_bytes,
                display_name=names.get(asset_id.hex, ""),
                progress=report, cancelled=cancelled)
            if not outcome.ok:
                return None, _ingest_failure_reason(outcome)
            if outcome.asset.asset_id != asset_id:
                return None, "image data does not match the copied image"
            resolved[asset_id] = outcome
        for image in images:
            truth = resolved[image.asset_id].image.source_orientation
            if image.source_orientation != truth:
                return None, "image orientation does not match its data"
        return {k: v.asset for k, v in resolved.items()}, None
    return work


def _pasted_assets_outcome(result):
    """An intake's result for _pasted_asset_work as _resolve_pasted_assets
    returns it: ``(None, None)`` for a cancelled or refused intake (its
    status line is already set), else the work's own result."""
    if result is _INTAKE_CANCELLED or result is _INTAKE_BUSY:
        return None, None
    return result


class _SessionRef:
    """The bulk-paste session a payload source works for, set once the
    session exists (CommandContext.begin_bulk_paste): the source wakes it
    when the work it waits on has finished."""

    __slots__ = ("session",)

    def __init__(self):
        self.session = None


class _ClipboardPayload:
    """A clipboard paste accepted onto the bulk route (PasteCommand): the
    clipboard text, and the in-session rich cache it is served from when
    ``from_cache``.  Nothing is decoded when it is accepted: the session
    decodes it a slice at a time (``steps``)."""

    __slots__ = ("text", "from_cache", "cached_rich")

    def __init__(self, text, from_cache, cached_rich):
        self.text = text
        self.from_cache = bool(from_cache)
        self.cached_rich = cached_rich

    def steps(self, ctx, ref):
        """The session's payload source (_clipboard_payload_steps)."""
        return _clipboard_payload_steps(ctx, ref, self.text, self.from_cache,
                                        self.cached_rich)


def _refused_payload(message):
    """The payload of a paste refused with status ``message``."""
    return PastePayload([], False, [], None, None, message, False)


def _clipboard_payload_steps(ctx, ref, text, from_cache, cached_rich):
    """A bulk paste's payload source (monolith_core.bulk_paste.
    BulkPasteSession): exactly what PasteCommand's synchronous route
    decodes, validates and hands Document.apply_pasted_glyphs -- in the same
    order, to the same outcomes -- a slice at a time.

    The in-session rich cache is copied glyph by glyph.  A rich payload is
    parsed once (_rich_payload_object_steps): one carrying image floats is
    handed to the float paste (_paste_media_floats, as its own event); a
    malformed float payload is refused as the synchronous route refuses it;
    otherwise its glyphs are decoded (_glyphs_of_payload_steps), or, when it
    does not parse or decode, the text is pasted as plain text, as
    _clipboard_decode does.  Plain text is one glyph per character.  Images
    among the glyphs are validated through the same work the synchronous
    route runs (_pasted_asset_work), on its intake worker: the source parks
    (resumable.PARK) until the intake finishes and wakes the session, so no
    local event loop runs.  Its value is the PastePayload."""
    names = {}
    glyphs = None
    if from_cache:
        glyphs = yield from _glyph_copies_steps(cached_rich)
        was_rich = True
        records = []
    elif text.startswith(CLIP_MAGIC_PREFIX):
        try:
            payload = yield from _rich_payload_object_steps(
                text[len(CLIP_MAGIC_PREFIX):])
        except ValueError:
            payload = None
        if payload is not None:
            try:
                media = _media_payload_of(payload)
            except Exception:
                return _refused_payload("the copied image data is malformed")
            if media is not None:
                floats, float_names = media
                document = ctx.document

                def handoff():
                    _paste_media_floats(ctx, document, floats, float_names)
                    ctx.repaint()
                return PastePayload([], True, [], None, handoff, None, False)
            try:
                glyphs, was_rich, records = yield from \
                    _glyphs_of_payload_steps(payload)
            except Exception:
                glyphs = None
            try:
                names = _clipboard_asset_names(payload)
            except (ValueError, AttributeError):
                names = {}
        if glyphs is None:
            glyphs = yield from _plain_glyph_steps(text)
            was_rich = False
            records = []
    else:
        glyphs = yield from _plain_glyph_steps(text)
        was_rich = False
        records = []
    if not glyphs:
        return _refused_payload("nothing decoded")
    images = []
    for i, g in enumerate(glyphs):
        if (isinstance(g, MediaContainer)
                and isinstance(g.structure, ImageStructure)):
            images.append(g.structure.image)
        if not (i + 1) % ITEM_STRIDE:
            yield
    media_assets = None
    if images:
        pump = ctx.bulk_pump
        run = _start_intake(
            ctx, "Paste", _pasted_asset_work(ctx, images, names),
            lambda _run: pump.wake(ref.session))
        if run is _INTAKE_BUSY:
            return PastePayload([], was_rich, [], None, None, None, True)
        try:
            while not run.finished:
                yield PARK
        finally:
            if not run.finished:
                run.cancel()
        assets, reason = _pasted_assets_outcome(run.result())
        if assets is None:
            if reason is not None:
                return _refused_payload("image not pasted -- %s" % reason)
            return PastePayload([], was_rich, [], None, None, None, True)
        media_assets = list(assets.values())
    return PastePayload(glyphs, was_rich, list(records), media_assets, None,
                        None, False)


def _await_paste_settled(ctx, callback, label):
    """When a bulk paste is pending (CommandContext.paste_pending: a session
    still working, or a page still provisional -- never written to a
    file): run ``callback`` once it is not, say so on the status line, and
    return True -- the caller stops here.  False when no paste is pending.
    An edit's ripple still being laid out is not waited for: the document's
    canonical content is exact, and is saved with the pages from the
    ripple's frontier marked still to be laid out
    (Document.layout_pending_from)."""
    pump = getattr(ctx, "bulk_pump", None)
    if pump is None:
        return False
    work = pump.pending_work()
    if not pump.when_paste_settled(callback):
        return False
    ctx.status("%s: waiting for %s to finish" % (label, work))
    return True


def _page_view_query(ctx, name):
    """Call the optional page view's zero-argument accessor ``name`` and return
    its result, or None when there is no page view (headless), it lacks the
    accessor, or the call fails -- the one defensive seam every clipboard
    command reads the view's selection through, so the command layer stays
    decoupled from the view."""
    pv = getattr(ctx, "page_view", None)
    getter = getattr(pv, name, None) if pv else None
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:
        return None


# RQ-M1 (Phase 2 audit): existing_eq_keys / remint_duplicate_equation_keys
# moved to monolith_core.model_atoms (imported above via the models facade)
# -- this logic is Qt-free, and Document.from_dict needs the identical
# check at load time but cannot import monolith_qt (core never imports Qt).


# ============================================================================
# Registry + base Command + dispatch
# ============================================================================
#
# Command, DispatchOutcome, and CommandRegistry moved to
# monolith_qt.command_protocol (M-02, 2026-09-11 audit fix) -- pure
# dispatch machinery with no document-command logic of its own.
# Re-imported here so every existing caller in this module (every
# Command subclass below) and every external caller of
# monolith_qt.commands.Command / .DispatchOutcome / .CommandRegistry
# is unaffected.
#
# Q12-N-02 (2026-09-12 audit) fix: DispatchOutcome itself is NOT locally
# used anywhere below -- Command is used as every subclass's base and
# CommandRegistry is instantiated in build_registry() further down, but
# DispatchOutcome exists in this import purely to keep the facade promise
# the comment above already makes. Removing it as "unused" would silently
# break that promise again (`monolith_qt.commands.DispatchOutcome` would
# raise ImportError) without any local symptom to catch it.
from .command_protocol import Command, CommandRegistry, DispatchOutcome
# The readiness classes every command below declares (Command.readiness --
# the Continuous Ripple build sheet's 6.1, the Sub-100 ms Latency Hardening
# build sheet's 4.2; see command_protocol).
from .command_protocol import (
    ACTIVE_REGION_EXACT, CANONICAL_ONLY, EDIT_NUCLEUS, GLOBAL_LAYOUT_EXACT,
    VIEWPORT_EXACT)

# ============================================================================
# Command context — what handlers operate on
# ============================================================================

class _DictationState:
    """Per-window streaming-dictation session state, shared across the
    DICTATION_* commands via the CommandContext (which each command already
    holds), so the commands stay stateless plumbing: whether an utterance is
    open, whether its single undo checkpoint has been taken yet (taken lazily on
    the first committed or provisional word, so an utterance that produces
    nothing burns no undo step), and prov_start -- the active-page glyph index
    where the live provisional tail begins (everything before it in this
    utterance is permanent; [prov_start, caret] is the revisable region)."""

    __slots__ = ("in_utterance", "checkpoint_taken", "prov_start")

    def __init__(self):
        self.in_utterance = False
        self.checkpoint_taken = False
        self.prov_start = 0


class _ImeState:
    """Per-window Qt input-method (IME) composition session state, shared
    across the IME_* commands via the CommandContext -- the same role
    _DictationState plays for DICTATION_*, and the same three fields for
    the same reason: whether a composition is open, whether its single
    undo checkpoint has been taken yet (deferred to the first preedit or
    commit, so a composition that produces nothing burns no undo step),
    and prov_start -- the active-page glyph index where the live,
    revisable preedit region begins.

    H-01 (2026-09-07 audit): deliberately a SEPARATE class from
    _DictationState, and CommandContext holds a separate `self.ime`
    instance rather than reusing `self.dictation` -- composing IME text
    and dictating are two independent input sources that can each be
    mid-session at different times; sharing one state object would let
    one input source's begin/end silently reset or corrupt the other's
    in-progress prov_start/checkpoint bookkeeping. Structurally identical
    to _DictationState by design: it is the proven shape for exactly this
    "live uncommitted region, promoted or discarded" problem, already
    audited and shipped for dictation; IME reuses the shape, not the
    instance."""

    __slots__ = ("in_composition", "checkpoint_taken", "prov_start")

    def __init__(self):
        self.in_composition = False
        self.checkpoint_taken = False
        self.prov_start = 0


class CommandContext:
    """
    The surface commands act through. `document` is required; everything
    else is optional and degrades gracefully so the command layer is
    fully usable headlessly (and before the UI phases exist).

    page_view      : the PageView, for repaint / zoom (optional)
    status_setter  : callable(str) for status messages (optional)
    compiler_proxy : the protected compiler's proxy, for EXPORT_PDF (optional)
    artifact_store : the window's monolith_core.artifact_store.ArtifactStore
                     (optional) -- where EXPORT_PDF keeps and finds its
                     externalised figure and block PDFs, the same store the
                     canvas's blocks live in; None keeps them in the figure
                     cache
    build_scheduler: the window's monolith_core.build_scheduler.
                     BuildScheduler (optional) -- what EXPORT_PDF runs its
                     compiles on, sharing the machine's TeX lane with the
                     canvas and Check Document; None compiles through
                     compiler_proxy
    panel_opener   : callable(name) for SYM/STAT/SHOW_HELP windows (optional)
    fonts_dir      : directory of bundled LaTeX fonts, for font commands
    edit_barrier   : the app-wide monolith_qt.edit_barrier.EditBarrier
                     instance (optional) -- the SAME one PageView holds
                     during pagination and the timer-driven document
                     writers (voice dictation, the format painter) already
                     consult before writing. OpenDocCommand holds it for
                     the duration of a load so those same writers defer
                     their edit rather than landing one mid-load (C-02,
                     2026-09-11 audit). None degrades to a safe no-op,
                     exactly as PageView's own optional hold already does.
    doc_writer     : the app-wide monolith_core.doc_store.CoalescingDocWriter
                     instance (optional) -- the SAME one AutosaveController
                     submits bound-path writes through, so SaveDocCommand's
                     manual save and the periodic autosave tick can never
                     race or duplicate a write to the same bound project
                     file (M-07, 2026-09-11 audit). None (e.g. a headless
                     caller) falls back to a private CoalescingDocWriter
                     constructed once here, preserving the same interface
                     either way -- see SaveDocCommand.execute().
    """

    def __init__(self, document, page_view=None, status_setter=None,
                 compiler_proxy=None, panel_opener=None, fonts_dir=None,
                 edit_barrier=None, doc_writer=None, artifact_store=None,
                 build_scheduler=None):
        self.document = document
        self.page_view = page_view
        self._status_setter = status_setter
        self.compiler_proxy = compiler_proxy
        self.artifact_store = artifact_store
        self.build_scheduler = build_scheduler
        self.panel_opener = panel_opener
        self.fonts_dir = fonts_dir
        self.edit_barrier = edit_barrier
        # M-07 (2026-09-11 audit) fix: see this class's own docstring
        # above. Owned by, and torn down by, the window when supplied;
        # this context and SaveDocCommand are only ever CONSUMERS of a
        # shared instance. None falls back to a private one of this
        # context's own.
        self.doc_writer = doc_writer or CoalescingDocWriter()
        # Session-scoped content-addressed asset byte store (Workbench media
        # import), created lazily on first use (see the asset_repository
        # property) in a private working directory and torn down in detach().
        # Owned here, in the app/command layer, so the Qt-free Document model
        # stays descriptor-only: Document.asset_manifest holds the MediaAsset
        # descriptors; this holds their bytes. OpenDocCommand's loader stages a
        # package's verified blobs into it so they outlive the package reader's
        # close and remain available to the session.
        self._asset_repository = None
        self._asset_repo_dir = None
        self._asset_session = None
        # Intra-app rich-clipboard cache (preserves per-glyph attributes).
        self._clip_last_text = None
        self._clip_last_rich = None
        # EQ-07 (Phase 2 audit): the cache above holds live CitationGlyph
        # objects whose cite_key is only guaranteed to resolve in the
        # document that was live at Copy/Cut time. NewDocCommand,
        # OpenDocCommand, and a version-history restore each swap the WHOLE
        # document state in place (replace_state_from / restore_state_from --
        # this Document object survives, so nothing about ctx.document
        # changing identity would ever signal the swap), including the
        # bibliography those citations point into -- so a same-context paste
        # after any of those can reinsert a citation with no matching record
        # in the now-current document. Both adoption paths already emit
        # ("document_loaded", ...) through draft_buffer for exactly this
        # class of problem ("so renderer caches and subscribers invalidate
        # and resync" -- replace_state_from's own docstring); subscribing
        # here once, the same way page_rail/ribbon/stat_panel/
        # status_readouts/autocomplete_controller/spell_controller already
        # each subscribe for their own caches, covers New, Open, and
        # restore-version alike without hand-listing call sites, and covers
        # any future path that emits the same event.
        self.document.draft_buffer.subscribe(self._invalidate_clip_cache)
        self._clip_subscription_active = True
        # Streaming-dictation session state, shared by the DICTATION_* commands.
        self.dictation = _DictationState()
        # Qt input-method (IME) composition session state, shared by the
        # IME_* commands (H-01, 2026-09-07 audit). Kept separate from
        # `dictation` above -- see _ImeState's own docstring for why.
        self.ime = _ImeState()
        # The .mono file the document is currently bound to (inside the
        # Projects folder), so a subsequent SAVE_DOC re-writes it silently.
        # OpenDocCommand sets it on load; SaveDocCommand sets it on first
        # save; _delete_projects clears it if that project is deleted.
        self._last_save_path = None
        # The media import running on its worker thread, as (worker, cancel
        # event), or None -- set and cleared by _run_intake, the one intake
        # runner, and read by cancel_active_intake at shutdown.
        self._active_intake = None
        # Callbacks to run on the GUI thread once the running import has ended
        # (close_after_intake), in the order registered, each at most once.
        self._after_intake = []
        # The window's bulk-paste pagination pump (monolith_qt.bulk_pump),
        # attached by the window: what begin_bulk_paste hands its sessions
        # to.  None (headless): every paste takes the synchronous route.
        self.bulk_pump = None
        # The window's saves (monolith_qt.save_session.SaveCoordinator),
        # attached by the window: SaveDocCommand's and the autosave's saves
        # run as its sessions.  None (headless): a save runs at once
        # (SaveDocCommand.save_now).
        self.save_coordinator = None
        # This process's last-known revision of the content actually on
        # disk at _last_save_path (M-16, 2026-09-11 audit fix) -- None
        # means "no baseline to protect", which is also its value
        # whenever _last_save_path is None: the two are always set and
        # cleared together, by the same four call sites (OpenDocCommand,
        # SaveDocCommand, _delete_projects, NewDocCommand). Read by
        # SaveDocCommand and AutosaveController as the expected_revision
        # passed into doc_writer.submit()/wait_for(), so a bound path
        # another process has since changed is detected instead of
        # silently overwritten -- see doc_store.resolve_revision_conflict.
        self._last_known_revision = None
        self.project_checkpoint_listener = None
        # Document-replacement operation token (C-02, 2026-09-11 audit):
        # True while OpenDocCommand has an asynchronous load in flight,
        # between a successful leave-confirmation and that load's finalize.
        # OpenDocCommand refuses to start a second overlapping load while
        # this is set, and NewDocCommand refuses to replace the document
        # out from under a pending Open -- otherwise whichever finalize
        # runs last would silently win, discarding the other's result.
        # Lives here (not on a command instance, which is constructed fresh
        # per dispatch) because it must persist across the separate
        # OpenDocCommand instances two overlapping dispatches would create.
        # Always cleared in a `finally`, so a failed/exceptional load can
        # never wedge every future Open/New permanently.
        self._open_in_progress = False
        # Outcome breadcrumb for the document-lifecycle commands (NEW_DOC /
        # OPEN_DOC): "new" (a fresh blank project was started), "opened" (an
        # existing project was loaded), or "cancelled" (the user backed out, or
        # the action could not complete). Read by the launcher's welcome gate to
        # decide whether to hand off to the editor; None until a lifecycle
        # command runs. Additive and side-effect-free: it only records what those
        # commands already do, so no existing behaviour changes.
        self.last_lifecycle_result = None
        # Optional Find & Replace bar opener, set by the window after the
        # FindController is built: a callable(replace: bool) that shows the
        # non-modal find bar (find row only, or with the replace row). None when
        # no such UI is wired (headless, or before the controller exists), in
        # which case FindCommand falls back to a modal prompt.
        self.find_shower = None
        # Optional Check-Document runner, set by the window after the
        # DiagnosticsController is built: a callable() that compiles the
        # document and shows the diagnostics panel. None when no such UI is
        # wired (headless, or before the controller exists), in which case
        # CheckDocumentCommand reports that gracefully rather than acting.
        self.diagnostics_runner = None
        # Optional Check-Notation runner, set by the window after the
        # NotationController is built: a callable() that scans the document for
        # mixed Greek variant forms and shows the notation panel. None when no
        # such UI is wired (headless), in which case CheckNotationCommand reports
        # that gracefully rather than acting.
        self.notation_runner = None
        # Optional toast shower, set by the window after the ToastManager is
        # built: a callable(message, action_label=None, on_action=None) that
        # raises a non-modal toast over the document area. None when no such UI
        # is wired (headless, or before the window exists), in which case
        # toast() degrades to a plain status-bar message so feedback is never
        # lost -- the command layer never imports the toast module.
        self.toast_shower = None
        # Optional dialog-parent provider, set by the launcher when modal dialogs
        # must parent to a window other than the editor for a phase of startup.
        # During the welcome the editor window is still hidden, so a modal dialog
        # parented to it (the project browser) would open BEHIND the always-on-top
        # splash -- input-grabbing but invisible. The launcher installs a provider
        # returning the splash so welcome-time dialogs stack in front of it, and
        # clears it back to None the instant the editor is revealed. A generic
        # "what should dialogs parent to right now" hook: the command layer never
        # learns what a splash is. None (the default) preserves the original
        # behaviour exactly -- parent_window() falls back to the page view's own
        # window, so nothing changes once the editor is up.
        self.dialog_parent_provider = None

    @property
    def asset_repository(self):
        """The session's content-addressed asset byte store (Workbench media
        import), created on first access in a private working directory and
        removed in detach().  Owned by this context, in the app/command layer,
        so the Qt-free Document model never holds bytes -- only the MediaAsset
        descriptors in its manifest.  OpenDocCommand's loader stages a package's
        verified blobs here so they survive the package reader's close."""
        if self._asset_repository is None:
            session = AssetSession()
            self._asset_session = session
            self._asset_repo_dir = os.fspath(session.root)
            self._asset_repository = session.repository
        return self._asset_repository

    def notify_project_checkpoint(self, kind, path, lineage, generation):
        listener = self.project_checkpoint_listener
        if listener is not None:
            listener(kind, path, self._last_known_revision, lineage, generation)

    def build_package_write_operation(self, document_json=None,
                                      manifest=None):
        """Return a :class:`PackageWriteOperation` for the current document when
        its serialised content references media assets, else ``None`` -- in
        which case the caller writes its JSON payload exactly as before.

        This is the SINGLE decision point for "project package vs JSON" so every
        bound-write surface (SaveDocCommand, AutosaveController) makes the
        identical choice and a document that uses assets can never be persisted
        as bytes-less JSON. The test is ``project_package.persisted_manifest``:
        what matters is which assets the saved content references, not what the
        in-memory manifest still holds for Undo, so a document whose images
        were all deleted is written as JSON and the package that is written
        embeds only the assets in use (``write_package`` enforces the same
        rule).

        ``document_json`` is the caller's own ``Document.to_dict()`` snapshot,
        passed in so one save serialises the document once: when this returns
        ``None`` the caller writes that same snapshot as JSON. When omitted it
        is taken here. ``manifest`` is the asset manifest that payload's assets
        are found in -- a save completed a slice at a time passes its
        snapshot's (PersistSnapshot.asset_manifest: the document's when the
        snapshot was taken) -- the document's own when omitted. Must be called
        on the GUI thread: ``Document.to_dict()`` is only safe there. The
        Qt-free Document model stays descriptor-only -- the manifest carries
        the MediaAsset descriptors and the bytes are streamed from this
        session's ``asset_repository`` by content id at write time (see
        :class:`PackageWriteOperation`)."""
        doc = self.document
        if manifest is None:
            manifest = doc.asset_manifest
        if len(manifest) == 0:
            return None
        if document_json is None:
            document_json = doc.to_dict()
        if len(persisted_manifest(document_json, manifest)) == 0:
            return None
        return PackageWriteOperation(
            document_json, manifest,
            self.asset_repository.open_blob, created_by="Monolith")

    def detach(self):
        """Unsubscribe from the document's draft buffer -- the N-09
        (2026-09-11 audit) fix for "CompilerProxy.shutdown() and
        CommandContext have no symmetric detach": this context had no
        teardown method at all, so the subscription __init__ registers
        above was never removed under any circumstance. Since
        DraftBuffer holds subscribers as strong references, and this
        callback is a bound method, that subscription alone was what kept
        this ENTIRE context -- page_view, compiler_proxy, doc_writer,
        everything else it references -- reachable from the document for
        as long as the document itself lived. Idempotent -- DraftBuffer.
        unsubscribe is already a safe no-op when the callback is not (or
        no longer) registered -- and guarded so a teardown error here can
        never block the caller's own teardown. Called by the window at
        close, alongside (not instead of) compiler_proxy.detach()."""
        errors = []
        if self._clip_subscription_active:
            try:
                self.document.draft_buffer.unsubscribe(
                    self._invalidate_clip_cache)
            except Exception as exc:
                errors.append(exc)
            else:
                self._clip_subscription_active = False
        session = self._asset_session
        if session is not None:
            try:
                if session.close() is not True:
                    raise RuntimeError("asset session did not close")
            except Exception as exc:
                errors.append(exc)
            else:
                self._asset_session = None
                self._asset_repo_dir = None
                self._asset_repository = None
        if errors:
            raise ExceptionGroup("command context detach failed", errors)

    def shutdown_complete(self):
        session = self._asset_session
        return (not self._clip_subscription_active
                and (session is None or session.shutdown_complete()))

    def _invalidate_clip_cache(self, event):
        """EQ-07 (Phase 2 audit): drop the intra-app rich-clipboard cache on
        ("document_loaded", ...) -- see the subscription in __init__ for why.
        Registered once on this Document's draft_buffer, which DraftBuffer.
        notify() already isolates per-callback (an exception here can never
        take down another subscriber, and vice versa), so this stays a
        plain, defensive check rather than a try/except of its own."""
        if event and event[0] == "document_loaded":
            self._clip_last_text = None
            self._clip_last_rich = None

    def cancel_active_intake(self, timeout_ms):
        """Cancel the media import running on its worker thread, if any, and
        wait up to ``timeout_ms`` for it to stop. Returns True when no import is
        running any more (or none was), False when its worker is still inside a
        read that has not yet returned -- the caller (application shutdown) must
        then not tear down, and :meth:`close_after_intake` re-runs the close once
        the import ends. A cancelled import never commits."""
        active = self._active_intake
        if active is None:
            return True
        worker, cancel = active
        cancel.set()
        return bool(worker.wait(int(timeout_ms)))

    def close_after_intake(self, callback):
        """Call ``callback`` on the GUI thread once the running media import has
        ended (immediately when none is running). Registering the same callback
        again while it is pending has no further effect, so repeated close
        requests close once. :func:`_run_intake` runs the pending callbacks
        itself when its import ends, one event-loop turn later."""
        if self._active_intake is None:
            callback()
            return
        if callback not in self._after_intake:
            self._after_intake.append(callback)

    def parent_window(self):
        """The top-level window to parent modal dialogs on, or None when
        running headless / before the UI exists.

        Consults ``dialog_parent_provider`` first: when the launcher has
        installed one (during the startup welcome, so dialogs parent to the
        splash and stack in front of it) and it yields a live widget, that widget
        is used. With no provider installed -- the steady state once the editor is
        up -- this falls back to the page view's own window exactly as before, so
        nothing changes outside the welcome. Fully guarded: a provider that raises
        or yields nothing simply drops through to the page-view fallback."""
        provider = self.dialog_parent_provider
        if provider is not None:
            try:
                win = provider()
            except Exception:
                win = None
            if win is not None:
                return win
        pv = self.page_view
        if pv is None:
            return None
        try:
            return pv.window()
        except Exception:
            return None

    def active_math_slot(self):
        """The in-stream math window currently being edited, as
        (glyph_idx, slot_id), or None when no math window is focused.
        Reads the PageView's edit state, degrading to None headlessly or
        when the UI exposes no such state -- so the command layer stays
        decoupled from the view internals."""
        pv = self.page_view
        em = getattr(pv, "_editing_math", None) if pv is not None else None
        if isinstance(em, tuple) and len(em) >= 2:
            try:
                return (int(em[0]), str(em[1]))
            except (TypeError, ValueError):
                return None
        return None

    def active_table_cell(self):
        """The table cell currently being edited, as (glyph_idx, row,
        col), or None when no table cell is focused.  Reads the PageView's
        edit state (_editing_table = (glyph_idx, row, col, caret)),
        degrading to None headlessly -- the table analogue of
        active_math_slot, keeping the command layer decoupled from the
        view internals."""
        pv = self.page_view
        et = getattr(pv, "_editing_table", None) if pv is not None else None
        if isinstance(et, tuple) and len(et) >= 3:
            try:
                return (int(et[0]), int(et[1]), int(et[2]))
            except (TypeError, ValueError):
                return None
        return None

    def status(self, msg):
        if self._status_setter:
            try:
                self._status_setter(msg)
            except Exception:
                pass

    def toast(self, message, action_label=None, on_action=None,
              status_fallback=None):
        """Raise a non-modal toast when a toast host is wired; otherwise fall
        back to a status-bar message so feedback is never lost.

        ``action_label`` + ``on_action`` add one button (e.g. Undo) in the GUI.
        ``status_fallback`` is the exact text shown in the status bar when no
        toast host exists (headless, or before the window is up); it defaults to
        ``message`` so the fallback still says something useful.  Fully guarded:
        feedback must never crash a command.
        """
        shower = self.toast_shower
        if shower is not None:
            try:
                shower(message, action_label=action_label, on_action=on_action)
                return
            except Exception:
                pass
        self.status(status_fallback if status_fallback is not None else message)

    def repaint(self):
        """Refresh the canvas and report whether the refresh completed.

        A document mutation has normally happened before this bridge is
        called.  Hiding a reflow exception therefore lets a command report
        success while the canvas can still show the old layout.  Keep the
        mutation (rolling it back here would cross the model/view transaction
        boundary), but make a partial outcome durable and visible.
        """
        if self.page_view is None:
            return True
        try:
            self.page_view.reflow()
        except Exception as exc:
            record_exception("command_context", "reflow", exc)
            self.status(
                "Display refresh failed; the document change was kept and "
                "details were recorded")
            return False
        return True

    # -- bulk paste ---------------------------------------------------------

    def begin_bulk_paste(self, glyphs, *, bibliography_records=(),
                         media_assets=(), was_rich, label="PASTE"):
        """Create one atomic, cancellable bulk-paste session and return
        promptly with its BulkPasteHandle (the sheet's B.3).

        ``glyphs`` is the glyph run to paste -- decoded glyphs, with the
        ``bibliography_records`` and validated ``media_assets`` they carry --
        or a clipboard paste accepted on the bulk route (_ClipboardPayload),
        which the session decodes and validates itself.  The paste goes where
        the caret (or the selection it replaces) is now
        (Document.paste_anchor); nothing in the document changes until the
        session's run is prepared, and then it changes in one step
        (monolith_core.bulk_paste).  The window's pagination pump drives the
        session; without one (headless) there is no bulk route."""
        pump = self.bulk_pump
        if pump is None:
            raise RuntimeError("begin_bulk_paste needs the window's "
                               "bulk-paste pump")
        document = self.document
        ref = _SessionRef()
        if isinstance(glyphs, _ClipboardPayload):
            source = glyphs.steps(self, ref)
        else:
            source = glyph_list_source(glyphs, was_rich,
                                       bibliography_records,
                                       list(media_assets or ()) or None)
        session = BulkPasteSession(document, document.paste_anchor(), source,
                                   _DocumentEquationKeys(self), label=label)
        ref.session = session
        return pump.begin(session)

    def pagination_pending(self):
        """Whether a bulk paste or pagination is pending: a paste still
        working, or pages not yet paginated exactly -- a paste's, or those
        an edit's pass is still moving (bulk_pump.BulkPaginationPump.pending,
        AN EDIT'S PASS)."""
        pump = self.bulk_pump
        return pump is not None and pump.pending()

    def paste_pending(self):
        """Whether a bulk paste is pending: a session still working, or a
        page still provisional (bulk_pump.BulkPaginationPump.paste_pending)
        -- what saving waits for."""
        pump = self.bulk_pump
        return pump is not None and pump.paste_pending()

    def layout_frontier(self):
        """The first page whose break an edit's ripple or a paste may still
        change (bulk_pump.BulkPaginationPump.frontier), or None when
        pagination is settled."""
        pump = self.bulk_pump
        return None if pump is None else pump.frontier()

    def settle_for(self, readiness, caller):
        """Make the region the readiness class ``readiness`` names exact
        now, on ``caller``'s behalf (bulk_pump.BulkPaginationPump.
        settle_for) -- nothing when it already is.  For work that reaches
        the document outside a dispatched command (a finished import's
        commit)."""
        pump = self.bulk_pump
        if pump is not None:
            pump.settle_for(readiness, caller)

    def cancel_bulk_paste(self):
        """Esc on the canvas (PageView.on_escape): cancel the newest bulk
        paste that can still be cancelled -- one preparing, or one whose
        install is still the latest edit, rolled back exactly.  Returns True
        when one was (the canvas then consumes the key)."""
        pump = self.bulk_pump
        if pump is None or not pump.escape():
            return False
        self.repaint()
        return True

    def repaint_caret(self):
        # Single page in this phase: a reflow recomputes the caret cheaply.
        self.repaint()

    def reveal_caret(self):
        # Repaint AND scroll the view so the caret is brought into view, for
        # commands that move the caret programmatically (e.g. Find) and so do
        # not arm the view's keyboard-driven caret-follow. Uses the view's
        # public reveal_caret() when present, falling back to a plain repaint
        # otherwise; a clean no-op headlessly (no page_view).
        pv = self.page_view
        if pv is None:
            return
        reveal = getattr(pv, "reveal_caret", None)
        if callable(reveal):
            try:
                reveal()
                return
            except Exception:
                pass
        self.repaint()

    def open_panel(self, name):
        if self.panel_opener is not None:
            try:
                self.panel_opener(name)
                return True
            except Exception:
                return False
        return False

    def show_find(self, replace=False):
        """Open the non-modal Find & Replace bar (find row only, or with the
        replace row when ``replace`` is True). Returns True if a bar was shown,
        False when no find UI is wired (headless, or before the controller
        exists) so the caller can fall back to a modal prompt."""
        if self.find_shower is None:
            return False
        try:
            self.find_shower(bool(replace))
            return True
        except Exception:
            return False

    def clipboard_set(self, text):
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)

    def clipboard_get(self):
        cb = QGuiApplication.clipboard()
        return cb.text() if cb is not None else ""

    def clipboard_set_mime(self, text, formats):
        """Put ``text`` on the system clipboard together with each
        ``formats`` entry -- a MIME type mapped to its raw bytes -- as ONE
        clipboard item, so a Monolith copy of an image carries its original
        bytes beside the rich payload. With no formats it is exactly
        ``clipboard_set(text)``."""
        cb = QGuiApplication.clipboard()
        if cb is None:
            return
        mime = QMimeData()
        mime.setText(text)
        for mime_type, data in formats.items():
            mime.setData(mime_type, QByteArray(data))
        cb.setMimeData(mime)

    def clipboard_data(self, mime_type):
        """The raw bytes the system clipboard holds under ``mime_type``, or
        None when it holds none."""
        cb = QGuiApplication.clipboard()
        if cb is None:
            return None
        mime = cb.mimeData()
        if mime is None or not mime.hasFormat(mime_type):
            return None
        data = bytes(mime.data(mime_type))
        return data or None

    def clipboard_image(self):
        """The clipboard's image as ``(bytes, display_name)`` in a probe-supported
        format, or ``None`` when the clipboard holds no image. Delegates to the
        shared :func:`_image_from_mime` extractor -- so the clipboard and the
        drag-and-drop route see one image extraction -- with all Qt/clipboard
        access confined here.
        """
        cb = QGuiApplication.clipboard()
        if cb is None:
            return None
        return _image_from_mime(cb.mimeData(), "clipboard image")

    def clipboard_file_urls(self):
        """The clipboard's local file paths as a list, or ``[]`` when it carries
        no file URLs. Delegates to the shared :func:`_file_urls_from_mime`
        extractor (used by the drag-and-drop route too); all Qt/clipboard access
        is confined here.
        """
        cb = QGuiApplication.clipboard()
        if cb is None:
            return []
        return _file_urls_from_mime(cb.mimeData())


def _atom(doc, structure, color=None):
    """Wrap a math structure in a MathContainer carrying current pen state.

    ``color`` (a hex string) overrides the pen color for THIS atom when given --
    used by the line-break picker so a rule can be inserted in a chosen color
    without disturbing the global pen.  ``None`` keeps the historic behaviour
    (inherit ``doc.pen_color``), so every existing caller is byte-for-byte
    unchanged."""
    return MathContainer(
        structure,
        scale_idx=doc.pen_scale_idx,
        bold=doc.pen_bold,
        superscript_level=doc.pen_superscript_level,
        family=doc.pen_font_family,
        layout_mode=doc.pen_layout_mode,
        color=(color if color is not None else doc.pen_color),
        align=doc.pen_align,
    )


def _figure_atom(doc, figure):
    """Wrap a draw_model.Figure in a FigureContainer carrying current pen
    state -- the figure analogue of _atom (same pen-state plumbing, so a
    figure inherits the caret's colour/size context like any other atom)."""
    return FigureContainer(
        figure,
        scale_idx=doc.pen_scale_idx,
        bold=doc.pen_bold,
        superscript_level=doc.pen_superscript_level,
        family=doc.pen_font_family,
        layout_mode=doc.pen_layout_mode,
        color=doc.pen_color,
        align=doc.pen_align,
    )


def _table_atom(doc, table):
    """Wrap a table_model.TableModel in a TableContainer carrying current pen
    state -- the table analogue of _figure_atom (same pen-state plumbing, so a
    table inherits the caret's colour/size context like any other atom)."""
    return TableContainer(
        table,
        scale_idx=doc.pen_scale_idx,
        bold=doc.pen_bold,
        superscript_level=doc.pen_superscript_level,
        family=doc.pen_font_family,
        layout_mode=doc.pen_layout_mode,
        color=doc.pen_color,
        align=doc.pen_align,
    )


def _block_atom(doc, block):
    """Wrap a models.LatexBlock in a LatexBlockContainer carrying current pen
    state -- the block analogue of _figure_atom / _table_atom (same pen-state
    plumbing, so a block inherits the caret's colour/size context like any other
    atom).  The container is the SAME one the canvas paints (WP-PB-4) and the
    export externalises (WP-PB-6)."""
    return LatexBlockContainer(
        block,
        scale_idx=doc.pen_scale_idx,
        bold=doc.pen_bold,
        superscript_level=doc.pen_superscript_level,
        family=doc.pen_font_family,
        layout_mode=doc.pen_layout_mode,
        color=doc.pen_color,
        align=doc.pen_align,
    )


# Distinguishes "no border argument supplied to INSERT_TEXT_BOX" (let the model
# default to a plain frame) from an explicit ``border=None`` (a deliberately
# borderless box), so a bare dispatch and a styling window that chose "No border"
# stay distinct.
_TEXT_BOX_BORDER_UNSET = object()
_PAGE_BORDER_COLOR_UNSET = object()


def _text_box_atom(doc, text_box):
    """Wrap a text_box_model.TextBoxModel in a TextBoxContainer carrying current
    pen state -- the text-block analogue of _table_atom / _block_atom (same
    pen-state plumbing, so a text box inherits the caret's colour / size context
    like any other atom).  The container is the SAME one the canvas paints (the
    baseline-anchored figure/table draw seam) and the export externalises (its
    structure's to_tikz through the float overlay)."""
    return TextBoxContainer(
        text_box,
        scale_idx=doc.pen_scale_idx,
        bold=doc.pen_bold,
        superscript_level=doc.pen_superscript_level,
        family=doc.pen_font_family,
        layout_mode=doc.pen_layout_mode,
        color=doc.pen_color,
    )


def _size_pt(doc):
    return SCALE_POINTS_PT[doc.pen_scale_idx]


def _place_floating_atom(doc, content, page_view=None):
    """Place an already-built atom glyph (a MathContainer / FigureContainer /
    TableContainer / LatexBlockContainer carrying its pen state) on the
    document's FLOAT layer and return the new FloatingObject.

    Content-agnostic: the initial box is the content structure's intrinsic size
    via the atom contract's ``get_size(size_pt, viewport_scale)`` (every
    structure -- math, figure, table, package block -- implements it).  This is
    the SINGLE sink every float-insert path routes through, so float sizing and
    placement live in one place regardless of content type; each caller supplies
    whatever atom it built (the figure editor, a math dialog, the block dialog,
    ...).  ``add_float`` checkpoints undo on its own, so the placement is one
    undo step.

    Placement finds EMPTY SPACE.  Text genuinely reflows around a float
    (``layout._line_band_segments``), so a float dropped into occupied text
    forces the surrounding lines to wrap around it -- exactly the disruption the
    old dead-centre placement caused on a page already carrying text.  When the
    view can report where the active page's text ends
    (``page_view.active_content_bottom_pt``), the new float is dropped into the
    clear band below the text and beside/below any existing float, via the pure
    ``float_free_placement`` geometry, keeping the same clearance the text-wrap
    gutter reserves (``layout.EDGE_BORDER_TEXT_GAP_PT``) and staying centred
    within the free span so it still reads like a centred figure.

    The historic CENTRED placement (centre of the writable area) is retained
    exactly as the fallback: it stands when there is no view to measure with, no
    content and no sibling float to avoid (a fresh empty page), or no empty slot
    large enough (a genuinely full page).  ``add_float`` then clamps to the
    margins, so even an object larger than the printable area lands legally.
    Behaviour therefore never regresses -- only a page that actually has content
    to avoid changes, and only to stop painting the float through that
    content."""
    w_pt, h_pt = content.structure.get_size(_size_pt(doc), 1.0)
    w_pt = float(w_pt)
    h_pt = float(h_pt)
    pw_pt, ph_pt = doc.printable_dims_pt()
    left, _right_margin, top, _bottom_margin = doc.margins_pt()
    right = left + float(pw_pt)
    bottom = top + float(ph_pt)

    # Fallback: centred in the writable area -- byte-for-byte the historic
    # placement.  Used verbatim when nothing is measurable or nothing fits.
    x_pt = left + max(0.0, (float(pw_pt) - w_pt) / 2.0)
    y_pt = top + max(0.0, (float(ph_pt) - h_pt) / 2.0)

    # Where does the active page's text end?  Read the SAME authoritative flow
    # the canvas paints, through the view -- absent view / accessor -> None, so
    # the headless path keeps the centred fallback untouched.
    content_bottom_pt = None
    if page_view is not None:
        getter = getattr(page_view, "active_content_bottom_pt", None)
        if callable(getter):
            try:
                content_bottom_pt = getter()
            except Exception:
                content_bottom_pt = None

    # The floats already on the active page (model-direct); the new float must
    # clear these too, not just the text.
    existing_boxes = []
    try:
        page = doc.page_at(doc.active_idx)
        for fo_prev in (getattr(page, "floats", None) or []):
            existing_boxes.append((float(fo_prev.x_pt), float(fo_prev.y_pt),
                                   float(fo_prev.w_pt), float(fo_prev.h_pt)))
    except Exception:
        existing_boxes = []

    # Only search for empty space when there is something to avoid; on a blank
    # page with no floats the centred default is already optimal and is kept.
    has_content = (content_bottom_pt is not None
                   and float(content_bottom_pt) > top + 1e-6)
    if content_bottom_pt is not None and (has_content or existing_boxes):
        from monolith_core.float_layer import float_free_placement
        from monolith_core.layout import EDGE_BORDER_TEXT_GAP_PT
        spot = float_free_placement(
            w_pt, h_pt, left, top, right, bottom,
            content_bottom_pt, existing_boxes,
            gap_pt=EDGE_BORDER_TEXT_GAP_PT)
        if spot is not None:
            # The finder returns the placement AND the box size: full size when
            # the float fits clear, or the aspect-locked size that fits the
            # reserved band below the text when it is too big -- so an oversized
            # object still lands in the empty lower region instead of dead-centre
            # over the text.
            x_pt, y_pt, w_pt, h_pt = spot

    fo = FloatingObject(content, x_pt, y_pt, w_pt, h_pt)
    doc.add_float(fo)
    return fo


def _place_atom(doc, atom, floating=False, page_view=None):
    """Place a freshly built atom in the text flow or on the float layer, per
    the per-insert ``floating`` choice (the math dialog's "floating object"
    checkbox -- see open_dialog_and_dispatch). ``False`` (the default): insert
    at the caret via the document's ``insert_glyph`` -- byte-for-byte the prior
    behaviour. ``True``: place it on the active page's float layer via
    ``_place_floating_atom`` as a freely draggable object. Either sink
    checkpoints undo exactly once, so the insert is a single undo step.

    The in-stream-vs-float decision lives here, in the command layer, made per
    insert: the core Document's ``insert_glyph`` and ``add_float`` stay neutral
    primitives with no notion of an insertion 'mode'.  ``page_view`` (optional)
    is forwarded ONLY to the float sink, which uses it to measure the page's
    empty space; ``None`` (a headless caller) keeps the historic centred
    placement, so this signature stays back-compatible for every existing
    caller."""
    if floating:
        _place_floating_atom(doc, atom, page_view=page_view)
    else:
        doc.insert_glyph(atom)


def _place_atom_or_cell(ctx, atom, floating=False):
    """Place a freshly built atom, routing it INTO a focused table cell when
    there is one.

    When the view reports an active in-cell edit (and this is not an explicit
    floating-object insert), the atom is set on that cell via the view's
    ``place_atom_in_table_cell`` -- so opening, say, the fraction dialog while a
    cell is focused drops the fraction into the cell instead of the document
    flow.  Otherwise it falls back to the unchanged ``_place_atom`` (in-stream
    or float).  The cell-vs-document decision lives in the view, which owns the
    in-cell edit state; this sink only consults it through the optional
    ``page_view`` on the context, so the command layer stays decoupled and the
    headless path (no page_view) behaves exactly as before.  Defensive: any
    failure in the view path falls through to normal placement.

    A focused TEXT BOX body is the second in-container target (after a table
    cell): its view hook ``place_atom_in_text_box`` inserts the atom into the box
    body glyph stream, so opening a math dialog while editing a box drops the
    math INTO the box, not the document flow.  Cell and box edits are mutually
    exclusive UI states, so the order is unambiguous, and both are consulted only
    through optional view hooks, keeping the command layer decoupled."""
    if not floating:
        pv = getattr(ctx, "page_view", None)
        placer = getattr(pv, "place_atom_in_table_cell", None) if pv else None
        if callable(placer):
            try:
                if placer(atom):
                    return
            except Exception:
                pass
        box_placer = (getattr(pv, "place_atom_in_text_box", None)
                      if pv else None)
        if callable(box_placer):
            try:
                if box_placer(atom):
                    return
            except Exception:
                pass
    if getattr(ctx.document, "live_collaboration_active", False):
        adapter = getattr(ctx, "live_collaboration", None)
        if floating:
            reject = getattr(adapter, "reject_unsupported", None)
            if callable(reject):
                reject("Floating-object insertion")
            else:
                ctx.status(
                    "Floating-object insertion is not available while this canvas is live.")
            return
        insert = getattr(adapter, "insert_atom", None)
        if callable(insert):
            insert(atom)
        else:
            ctx.status("This structured edit is not available while the canvas is live.")
        return
    _place_atom(ctx.document, atom, floating,
                page_view=getattr(ctx, "page_view", None))


def _selection_active(doc):
    sel = getattr(doc, "selection", None)
    return bool(getattr(sel, "active", False)) if sel is not None else False


# ============================================================================
# Text editing
# ============================================================================

class InsertCharCommand(Command):
    name = "INSERT_CHAR"
    readiness = EDIT_NUCLEUS

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, char=""):
        if not char:
            return
        doc = self._x.document
        # QA-M7 (2026-09-06 audit): type-over-selection previously cost two
        # undo steps -- delete_selection()'s own checkpoint, then a second
        # one from insert_char()'s unconditional _push_undo_active_page().
        # push_undo=False folds the insert into the SAME checkpoint
        # delete_selection() already pushed, so one Undo restores the
        # selection exactly as it was, in one step. The no-selection path
        # is byte-identical to before: insert_char's own default
        # (push_undo=True) still pushes its own single checkpoint.
        #
        # DP-C-01 (2026-09-12 audit fix): _selection_active(doc) is only a
        # boolean presence check -- true for a stale selection left over
        # from before a New/Open/Restore too (now fixed at its own source
        # in Document._adopt_state, but this call site assumed the boolean
        # alone meant delete_selection() had just checkpointed something).
        # delete_selection() itself already reports exactly that: it
        # returns the count actually removed, 0 when the range clamped to
        # empty and it pushed nothing. Deciding push_undo from that count,
        # not from the presence check alone, means this insert still folds
        # into a real deletion's checkpoint (unchanged, common case) but
        # checkpoints itself whenever delete_selection() did not -- an
        # edit is never silently uncheckpointed again.
        if _selection_active(doc):
            n_removed = doc.delete_selection()
            doc.insert_char(char, push_undo=(n_removed == 0))
        else:
            doc.insert_char(char)
        self._x.repaint()


class BackspaceCommand(Command):
    name = "BACKSPACE"
    readiness = EDIT_NUCLEUS

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        if _selection_active(doc):
            doc.delete_selection()
        else:
            doc.backspace()
        self._x.repaint()


class DeleteForwardCommand(Command):
    name = "DELETE_FORWARD"
    readiness = EDIT_NUCLEUS

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        # QA-M7 (2026-09-06 audit): Delete previously ignored an active
        # selection entirely (deleting one character forward from the caret
        # instead), leaving the stale selection highlighted over content
        # that no longer matched it. Same check BackspaceCommand and
        # InsertCharCommand already use, immediately above.
        doc = self._x.document
        if _selection_active(doc):
            doc.delete_selection()
        else:
            doc.delete_forward()
        self._x.repaint()


class ReturnCommand(Command):
    name = "RETURN"
    readiness = EDIT_NUCLEUS

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        # Found alongside QA-M7 (2026-09-06 audit) while reading every
        # sibling command for the same _selection_active pattern -- not one
        # of the report's own tested cases, but the identical omission
        # DeleteForwardCommand had: Enter with a selection active inserted
        # a newline without removing the selected text first.
        #
        # DP-C-01 (2026-09-12 audit fix): this command shared InsertChar-
        # Command's exact same push_undo=False assumption -- see that
        # command's own comment for the full reasoning. push_undo now
        # follows delete_selection()'s own reported count instead of the
        # bare presence check, so Enter over a stale post-adoption
        # selection checkpoints itself instead of vanishing from history.
        doc = self._x.document
        if _selection_active(doc):
            n_removed = doc.delete_selection()
            doc.insert_char("\n", push_undo=(n_removed == 0))
        else:
            doc.insert_char("\n")
        self._x.repaint()


class ClearCommand(Command):
    name = "CLEAR"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        had = bool(doc.glyphs)
        doc.clear()
        if had:
            # A destructive-but-reversible action: offer the reversal in the
            # moment via an Undo toast, falling back to the original status
            # message when no toast host is wired.
            self._x.toast(
                "Document cleared", action_label="Undo",
                on_action=self._undo_clear,
                status_fallback="CLEAR: document reset (UNDO to restore)")
        else:
            self._x.status("CLEAR: document was already empty")
        self._x.repaint()

    def _undo_clear(self):
        """Reverse the clear through the document's own undo, then repaint.
        Truthful: the button only ever appears after a clear that pushed an
        undo step, so this restores exactly what was removed."""
        if self._x.document.undo():
            self._x.repaint()
            self._x.status("Clear undone")


class MoveCaretCommand(Command):
    name = "MOVE_CARET"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, delta=0):
        try:
            delta = int(delta)
        except (TypeError, ValueError):
            return
        if delta == 0:
            return
        self._x.document.move_caret(delta)
        self._x.repaint_caret()


class UndoCommand(Command):
    name = "UNDO"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        # A bulk paste still preparing is the latest thing the user did, and
        # nothing of it is in the document yet: Undo cancels it.  One being
        # paginated is an ordinary undo step, and the session it ends is
        # told so.
        pump = getattr(self._x, "bulk_pump", None)
        if pump is not None and pump.before_undo():
            self._x.repaint()
            return
        ok = self._x.document.undo()
        if pump is not None:
            pump.after_undo(ok)
        self._x.status("Undo" if ok else "Nothing to undo")
        self._x.repaint()


class RedoCommand(Command):
    name = "REDO"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        ok = self._x.document.redo()
        self._x.status("Redo" if ok else "Nothing to redo")
        self._x.repaint()


# ============================================================================
# Clipboard
# ============================================================================

class CopyCommand(Command):
    name = "COPY"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        glyphs = doc.selected_glyphs()
        if not glyphs:
            # No text range: fall back to a click-selected in-stream figure so
            # Copy works on a figure the same way it works on selected text.
            # Consulted only through the optional page_view (decoupled,
            # headless-safe); returns None when nothing applies.
            fig = self._figure_clipboard_glyph()
            if fig is not None:
                glyphs = [fig]
        if not glyphs:
            media = _page_view_query(self._x, "media_float_clipboard_selection")
            if media is not None:
                _copy_media_float(self._x, doc, media[2])
                self._x.status("COPY: 1 image")
                return
            self._x.status("COPY: nothing to copy")
            return
        payload = _clipboard_encode(doc, glyphs)
        _publish_clipboard(self._x, doc, payload, _media_asset_ids(glyphs))
        self._x._clip_last_text = payload
        self._x._clip_last_rich = [_clipboard_copy(g) for g in glyphs]
        rich = payload.startswith(CLIP_MAGIC_PREFIX)
        self._x.status(f"COPY: {len(glyphs)} glyph(s){' (rich)' if rich else ''}")

    def _figure_clipboard_glyph(self):
        """The glyph of a click-selected in-stream figure to copy, or None.
        Reads the view's figure selection through the optional page_view on the
        command context, so the command stays decoupled and the headless path
        (no page_view) is a clean no-op.  Defensive against any view error."""
        res = _page_view_query(self._x, "figure_clipboard_selection")
        if res is None:
            return None
        glyph, _idx = res
        return glyph


def _copy_media_float(ctx, doc, floating_object):
    """Copy one image float: the rich payload carries the float itself (its
    geometry, rotation and ImageObject -- size, crop, alt text, orientation)
    and its asset's id and original filename; the image's bytes travel beside
    it (:func:`_publish_clipboard`). The in-process glyph cache is cleared, so
    a paste of this copy always takes the validated image path."""
    asset_ids = _media_asset_ids([floating_object.content])
    payload = CLIP_MAGIC_PREFIX + json.dumps(
        {"floats": [floating_object.to_dict()],
         "assets": _asset_entries(doc, asset_ids)},
        ensure_ascii=False)
    _publish_clipboard(ctx, doc, payload, asset_ids)
    ctx._clip_last_text = payload
    ctx._clip_last_rich = None


def _paste_media_floats(ctx, doc, floats, names):
    """Paste the image floats of a Monolith rich payload onto the active page:
    every image's bytes are validated through :func:`_resolve_pasted_assets`,
    then all the floats and their asset descriptors are committed as ONE
    atomic, undoable transaction (``Document.apply_pasted_media_floats``) and
    the last pasted image is selected. Any refusal leaves the document
    untouched and says why on the status line."""
    images = []
    for fo in floats:
        content = fo.content
        if not (isinstance(content, MediaContainer)
                and isinstance(content.structure, ImageStructure)):
            ctx.status("PASTE: the copied object is not an image")
            return
        images.append(content.structure.image)
    assets, reason = _resolve_pasted_assets(ctx, images, names)
    if assets is None:
        if reason is not None:
            ctx.status("PASTE: image not pasted -- %s" % reason)
        return
    page_idx = doc.active_idx
    pairs = [(fo, assets[fo.content.structure.image.asset_id]) for fo in floats]
    try:
        indices = doc.apply_pasted_media_floats(pairs, page_idx=page_idx)
    except Exception as ex:
        ctx.status("PASTE: image paste failed -- %s" % ex)
        return
    pv = getattr(ctx, "page_view", None)
    select = getattr(pv, "select_media_float", None) if pv else None
    if callable(select) and indices:
        select(page_idx, indices[-1])
    ctx.status("PASTE: %d image(s)" % len(indices))
    ctx.repaint()


class CutCommand(Command):
    name = "CUT"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        glyphs = doc.selected_glyphs()
        if glyphs:
            payload = _clipboard_encode(doc, glyphs)
            _publish_clipboard(self._x, doc, payload, _media_asset_ids(glyphs))
            self._x._clip_last_text = payload
            self._x._clip_last_rich = [_clipboard_copy(g) for g in glyphs]
            n = doc.delete_selection()
            rich = payload.startswith(CLIP_MAGIC_PREFIX)
            self._x.status(
                f"CUT: {n} glyph(s){' (rich)' if rich else ''}")
            self._x.repaint()
            return
        # No text range: fall back to a click-selected in-stream figure so Cut
        # works on a figure the same way it works on selected text -- copy it,
        # then remove that one glyph as a single undo step via the document's
        # own delete_forward (caret parked at the figure), reusing the tested
        # deletion primitive rather than adding a new one.
        fig = self._figure_clipboard_selection()
        if fig is None:
            # No text range and no figure: a selected image float is cut the
            # same way -- copied, then deleted through the view exactly as the
            # Delete key does, so the removal is one undo step and the view's
            # float selection is cleared with it.
            media = _page_view_query(self._x, "media_float_clipboard_selection")
            if media is None:
                self._x.status("CUT: nothing to cut")
                return
            _copy_media_float(self._x, doc, media[2])
            self._x.page_view.delete_selected_float()
            self._x.status("CUT: 1 image")
            self._x.repaint()
            return
        glyph, idx = fig
        payload = _clipboard_encode(doc, [glyph])
        self._x.clipboard_set(payload)
        self._x._clip_last_text = payload
        self._x._clip_last_rich = [_clipboard_copy(glyph)]
        if 0 <= idx < len(doc.glyphs):
            doc.caret = idx
            doc.delete_forward()
        rich = payload.startswith(CLIP_MAGIC_PREFIX)
        self._x.status(f"CUT: 1 glyph{' (rich)' if rich else ''}")
        self._x.repaint()

    def _figure_clipboard_selection(self):
        """The (glyph, index) of a click-selected in-stream figure to cut, or
        None.  Reads the view's figure selection through the optional page_view
        on the command context, so the command stays decoupled and the
        headless path (no page_view) is a clean no-op.  Defensive against any
        view error."""
        return _page_view_query(self._x, "figure_clipboard_selection")


class PasteCommand(Command):
    name = "PASTE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def _bulk_payload(self, text, from_cache, cached_rich):
        """The paste as a _ClipboardPayload when it takes the bulk route
        (monolith_core.bulk_paste.takes_bulk_route), else None -- decided
        before anything is decoded, from what is known at once: the cached
        glyphs' count and cost, a plain text's length and hard newlines, a
        rich payload's size (rich_payload_may_be_bulk), and the selection it
        replaces.  Never without the window's pump (headless)."""
        ctx = self._x
        if getattr(ctx, "bulk_pump", None) is None:
            return None
        replaced = len(ctx.document.selected_glyphs())
        if from_cache:
            n = len(cached_rich)
            bulk = n >= BULK_PASTE_GLYPH_THRESHOLD
            if not bulk:
                newlines, atoms, images = count_costly(cached_rich)
                bulk = takes_bulk_route(n, newlines, atoms, images, replaced)
        elif text.startswith(CLIP_MAGIC_PREFIX):
            bulk = rich_payload_may_be_bulk(len(text))
        else:
            n = len(text)
            bulk = (n >= BULK_PASTE_GLYPH_THRESHOLD
                    or takes_bulk_route(n, text.count("\n"), 0, 0,
                                        replaced))
        return _ClipboardPayload(text, from_cache, cached_rich) if bulk \
            else None

    def execute(self):
        started_ns = time.perf_counter_ns()
        doc = self._x.document
        text = self._x.clipboard_get()
        cached_text = self._x._clip_last_text
        cached_rich = self._x._clip_last_rich
        # A cached copy holding images is never reused: every pasted image
        # takes the validated path below, which gives the target document the
        # images' asset descriptors (the cache carries glyphs only).
        from_cache = (cached_text is not None and cached_rich is not None
                      and text == cached_text
                      and not _media_asset_ids(cached_rich))
        # Clipboard precedence (Phase 3 step 3). #1 Monolith rich payload wins
        # over an image: a Monolith copy that also left a rendered picture on the
        # clipboard is pasted as rich content, never as that picture.
        is_monolith_rich = from_cache or (
            bool(text) and text.startswith(CLIP_MAGIC_PREFIX))
        if not is_monolith_rich:
            # #2 direct image payload -> the one canonical media-import path,
            # committed as a single Undo entry. It beats #3 file URLs and #4
            # plain text, so a copy carrying an image plus either inserts the
            # image.
            clip_image = self._x.clipboard_image()
            if clip_image is not None:
                data, image_name = clip_image
                _commit_media_import(
                    self._x, lambda: io.BytesIO(data), image_name,
                    fail_prefix="Paste image",
                    success_template="Image pasted: %s")
                return
            # #3 local image file URLs (a file-list paste) -> the batch
            # media-import path: every file validated first, then all committed
            # as one compound edit removed by a single Undo (beats #4 text).
            file_paths = self._x.clipboard_file_urls()
            if file_paths:
                sources = [(lambda p=p: media_ingest.open_image_source(p),
                            os.path.basename(p))
                           for p in file_paths]
                _commit_media_imports(
                    self._x, sources,
                    fail_prefix="Paste image",
                    success_single="Image pasted: %s",
                    success_plural="Images pasted: %d")
                return
        if not text:
            self._x.status("PASTE: clipboard empty")
            return
        # The bulk route (the Bulk Paste Responsiveness build sheet): a paste
        # too large for one event is accepted here -- where it goes recorded,
        # nothing decoded -- and done by its session, a slice at a time,
        # after this returns to the event loop; the document changes once,
        # atomically, when its run is ready.  No full repaint here.
        bulk = self._bulk_payload(text, from_cache, cached_rich)
        if bulk is not None:
            handle = self._x.begin_bulk_paste(bulk, was_rich=is_monolith_rich,
                                              label="PASTE")
            handle.note_acknowledged(time.perf_counter_ns() - started_ns)
            if from_cache:
                what = "%d glyph(s)" % len(cached_rich)
            elif text.startswith(CLIP_MAGIC_PREFIX):
                what = "rich content"
            else:
                what = "%d glyph(s)" % len(text)
            self._x.status("PASTE: %s queued" % what)
            return
        # A Monolith copy of image floats: validated and committed as one
        # transaction by _paste_media_floats.
        if not from_cache:
            try:
                media = _clipboard_media_payload(text)
            except Exception:
                self._x.status("PASTE: the copied image data is malformed")
                return
            if media is not None:
                floats, names = media
                _paste_media_floats(self._x, doc, floats, names)
                return
        # M-15 (2026-09-11 audit) fix: a rich payload decoded FRESH here
        # (never the in-session cache below, which reuses CitationGlyphs
        # whose records already live in `doc`) may reference a
        # bibliography record that needs importing. _clipboard_decode()
        # is now fully side-effect-free -- it only decodes and returns the
        # raw candidate records, never touching `doc` -- so the import,
        # any cite_key remap, and the glyph insertion all happen together
        # inside Document.apply_pasted_glyphs(), which owns its own
        # checkpoint AND rolls it back atomically if any step fails,
        # instead of this command checkpointing separately from a decode
        # step that used to import a record on its own first. Every other
        # path (cached rich, or plain text) can never import a citation
        # and keeps going through insert_glyphs(), unaffected by this
        # fix. insert_glyphs() checkpoints the active page alone, and the
        # pagination that follows folds every page it creates, merges or
        # removes into that same checkpoint, so one Undo reverses the
        # whole paste at O(active page) (see Document.insert_glyphs' own
        # docstring); apply_pasted_glyphs() checkpoints the active page
        # together with the document-level collections it also changes (the
        # bibliography, the asset manifest) -- a page-range checkpoint
        # (Document._push_undo_page_range), likewise O(active page).
        needs_atom_edit = (not from_cache) and text.startswith(CLIP_MAGIC_PREFIX)
        if from_cache:
            glyphs = [_glyph_deepcopy(g) for g in cached_rich]
            was_rich = True
            bibliography_records = []
        else:
            glyphs, was_rich, bibliography_records = _clipboard_decode(text)
        if not glyphs:
            self._x.status("PASTE: nothing decoded")
            return
        glyphs = remint_duplicate_equation_keys(glyphs,
                                                _DocumentEquationKeys(self._x))
        # Inline images in a rich payload: validate their bytes and hand their
        # descriptors to apply_pasted_glyphs, which registers them inside its
        # own checkpoint -- or refuse the whole paste, so a pasted image never
        # references an asset this document does not hold.
        images = [g.structure.image for g in glyphs
                  if isinstance(g, MediaContainer)
                  and isinstance(g.structure, ImageStructure)]
        media_assets = None
        if images:
            try:
                names = _clipboard_asset_names(
                    json.loads(text[len(CLIP_MAGIC_PREFIX):]))
            except (ValueError, AttributeError):
                names = {}
            assets, reason = _resolve_pasted_assets(self._x, images, names)
            if assets is None:
                if reason is not None:
                    self._x.status("PASTE: image not pasted -- %s" % reason)
                return
            media_assets = list(assets.values())
        # Finding P2-H1/P3-H1 (2026-09-04 audit): the prior call here was
        # Document.insert_glyphs(), which the Core package never actually
        # defined -- every paste raised AttributeError, and a citation
        # paste had already imported its bibliography record beforehand,
        # leaving a partial state change on the crash.  Document now
        # defines insert_glyphs() (self-checkpointing, for a path that can
        # never import a citation) and apply_pasted_glyphs()
        # (self-checkpointing AND self-rolling-back, for the rich path
        # that can); folding selection replacement and multi-glyph
        # insertion into ONE undo step either way -- previously N pasted
        # characters cost N Undo operations and could permanently outlive
        # the 200-entry history once it filled.  Reports the count
        # actually inserted, not the count decoded, since a malformed item
        # is dropped before insertion, and 0 on a fully rolled-back
        # transaction.
        if needs_atom_edit or media_assets:
            n_inserted = doc.apply_pasted_glyphs(
                glyphs, bibliography_records, media_assets=media_assets)
        else:
            n_inserted = doc.insert_glyphs(glyphs)
        self._x.status(
            f"PASTE: {n_inserted} glyph(s){' (rich)' if was_rich else ''}")
        self._x.repaint()


# ============================================================================
# Find / Replace
# ============================================================================

class _DocumentEquationKeys:
    """The equation keys a document's numbered equations hold, asked one key
    at a time (``key in keys`` -- all remint_duplicate_equation_keys asks):
    through the page view's numbering registry when there is a page view
    (PageView.holds_equation_key -- what changed since it was last brought
    current, never a walk of the document), else from one walk of the
    document (existing_eq_keys), taken the first time a key is asked -- so a
    paste holding no numbered equation asks nothing at all."""

    def __init__(self, ctx):
        self._ctx = ctx
        self._walked = None

    def __contains__(self, key):
        pv = getattr(self._ctx, "page_view", None)
        holds = getattr(pv, "holds_equation_key", None)
        if callable(holds):
            return holds(key)
        if self._walked is None:
            self._walked = existing_eq_keys(self._ctx.document)
        return key in self._walked


def _first_match_at_or_after(matches, page_idx, glyph_idx):
    """The first span in ``matches`` (already in document order) whose position
    is at or after ``(page_idx, glyph_idx)``, or None if every match is before
    it. Used so a Find from the caret jumps forward first, then the caller wraps
    to ``matches[0]``."""
    for span in matches:
        pidx, start, _end = span
        if pidx > page_idx or (pidx == page_idx and start >= glyph_idx):
            return span
    return None


class FindCommand(Command):
    name = "FIND"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, query=None):
        # From the ribbon / sidebar button or Ctrl+F (no query): open the
        # non-modal find bar when one is wired; if not (headless, or a UI
        # without the bar), fall back to a modal prompt and perform a one-shot
        # document-wide jump. A query passed directly (e.g. a headless test)
        # always takes the jump path and skips the prompt.
        if not query:
            if self._x.show_find(replace=False):
                return
            parent = self._x.parent_window()
            try:
                raw, ok = QInputDialog.getText(parent, "Find", "Find text:")
            except Exception:
                self._x.status("FIND: prompt failed")
                return
            if not ok:
                self._x.status("FIND: cancelled")
                return
            if raw is None or raw.strip() == "":
                self._x.status("FIND: nothing to find")
                return
            query = raw
        self._find_and_jump(query)

    def _find_and_jump(self, query):
        """Search the whole document and jump to the first match at or after the
        caret (wrapping to the first overall). Highlights every match and
        reveals the target through the page view; falls back to switching the
        active page + caret directly when no page view is present (headless)."""
        doc = self._x.document
        matches = doc.find_all_matches(query, case_sensitive=False)
        if not matches:
            self._x.status(f"FIND: not found: {query!r}")
            return
        target = _first_match_at_or_after(
            matches, doc.active_idx, doc.caret) or matches[0]
        page_idx, start, _end = target
        pv = self._x.page_view
        if pv is not None:
            by_page = {}
            for (m_idx, m_start, m_end) in matches:
                by_page.setdefault(doc.page_at(m_idx), []).append(
                    (m_start, m_end))
            try:
                pv.set_find_matches(by_page, current=target)
            except Exception:
                pass
            reveal_to = getattr(pv, "reveal_to", None)
            if callable(reveal_to):
                try:
                    reveal_to(page_idx, start)
                    flash = getattr(pv, "flash_current_match", None)
                    if callable(flash):
                        try:
                            flash()
                        except Exception:
                            pass
                    self._x.status(
                        f"FIND: {len(matches)} match(es) for {query!r}")
                    return
                except Exception:
                    pass
        # Headless / no reveal_to: move the model directly and reveal.
        try:
            doc.set_active(page_idx)
            doc.caret = start
        except Exception:
            pass
        self._x.status(f"FIND: {len(matches)} match(es) for {query!r}")
        self._x.reveal_caret()


class ReplaceCommand(Command):
    name = "REPLACE"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, find=None, replace=None):
        # From Ctrl+H or a button (no args): open the find bar with the replace
        # row shown; fall back to a status note when no UI is wired. A direct
        # (find, replace) pair -- e.g. a headless test -- performs a
        # document-wide replace-all as one undo step instead.
        if find is None and replace is None:
            if self._x.show_find(replace=True):
                return
            self._x.status("REPLACE: no find UI available")
            return
        doc = self._x.document
        n = doc.replace_all_matches(find or "", replace or "",
                                    case_sensitive=False)
        self._x.status(f"REPLACE: {n} replaced")
        self._x.repaint()


# ============================================================================
# Pen & spacing state
# ============================================================================

class SetPenScaleCommand(Command):
    name = "SET_PEN_SCALE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, idx=4):
        # Every route below ultimately converts idx with int().  Normalize at
        # the command boundary so malformed programmatic dispatch cannot take
        # a different exception path depending on whether a math window, table
        # cell, selection, or the typing pen is active.
        try:
            idx = int(idx)
        except (TypeError, ValueError, OverflowError):
            self._x.status("Size: invalid selection")
            return
        doc = self._x.document
        # Precedence: editing a math WINDOW -> size just that window; else a
        # selection -> resize the selection (Phase A); else -> set the pen.
        win = self._x.active_math_slot()
        if win is not None:
            glyph_idx, slot_id = win
            ok = doc.set_window_scale(glyph_idx, slot_id, idx)
            # P2-N-11 (2026-09-12 audit fix): set_window_scale now returns
            # three distinct outcomes -- True (changed), False (not
            # applicable here), or the model's _SCALE_UNCHANGED sentinel
            # (a valid target already at the requested size).  The old
            # `"Resized window" if ok else "not available here"` treated
            # the sentinel the same as a genuine failure, showing a
            # misleading "not available" message for a harmless re-pick
            # of the current size.  Explicit is/is-not checks tell the
            # three apart; the sentinel case stays completely silent, no
            # status and no repaint, since nothing changed to show.
            if ok is True:
                self._x.status("Resized window")
                self._x.repaint()
            elif ok is False:
                self._x.status("Window resize: not available here")
                self._x.repaint()
            return
        # Editing a table CELL -> size just that cell (the table analogue
        # of a math window), as one undo step, leaving the pen untouched.
        cell = self._x.active_table_cell()
        if cell is not None:
            glyph_idx, row, col = cell
            ok = doc.set_cell_scale(glyph_idx, row, col, idx)
            # Same three-outcome handling as the window branch above.
            if ok is True:
                self._x.status("Resized cell")
                self._x.repaint()
            elif ok is False:
                self._x.status("Cell resize: not available here")
                self._x.repaint()
            return
        # With an active selection, the size control resizes the SELECTION
        # (text + whole in-stream math atoms) as one undo step and leaves
        # the pen untouched -- so the user's typing size and the size
        # indicator stay where they were, and they can carry on typing at
        # their original size.  With no selection it sets the pen scale for
        # subsequently typed glyphs, exactly as before.
        if _selection_active(doc):
            n = doc.resize_selection(idx)
            self._x.status(
                f"Resized {n} glyph(s)" if n
                else "Resize: nothing to change")
            self._x.repaint()
            return
        doc.record_undo_checkpoint()
        # N-11 (2026-09-11 audit) fix: pen_scale_idx is persisted (Document.
        # to_dict) but this no-selection branch previously touched no glyph,
        # so it never advanced edit_generation() -- is_dirty() stayed false
        # and Undo had no entry for it, even though a reload would show the
        # change. _push_undo() is the same whole-document checkpoint the
        # sibling underline/box/bullet pen commands below already use for
        # this exact reason.
        doc.set_pen_scale(idx)
        # Notify subscribers (e.g. the ribbon's scale strip) that the pen
        # scale just changed, so UI surfaces re-highlight without polling.
        # Faithful to the source SetPenScaleCommand (commands.py:2966): the
        # event tuple shape is (kind, page_idx, payload).
        try:
            doc.publish_change(("pen_scale", doc.active_idx, doc.pen_scale_idx))
        except Exception:
            pass
        self._x.repaint_caret()


def _selection_text_range(doc):
    """The active page's selected range ``(lo, hi)`` when a selection is
    active on that page, else None."""
    if not _selection_active(doc):
        return None
    sel = doc.selection
    if getattr(sel, "page_idx", None) != doc.active_idx:
        return None
    return sel.normalized()


def _range_all(doc, lo, hi, attr, value):
    """Whether every text glyph of the active page's ``[lo, hi)`` (the line
    and page breaks aside) already carries ``attr == value`` -- so a toggle
    over that range turns the attribute off rather than on, as a word
    processor's Bold and Italic do. An empty range is not "all"."""
    seen = False
    for g in doc.glyphs[lo:hi]:
        try:
            if g.is_newline() or g.is_page_break():
                continue
        except AttributeError:
            continue
        seen = True
        if getattr(g, attr, None) != value:
            return False
    return seen


def _set_range_or_pen(ctx, attr, value, pen_attr, set_pen, label,
                      default_label="default"):
    """Apply a non-toggle character format to the exact active selection.

    With no selection, update the carry-forward pen instead.  Selection edits
    deliberately leave that pen untouched, preserve the selection/caret, and
    use Document.set_decoration_range's single atomic checkpoint.  A command
    whose target already has the requested value is a complete no-op.
    """
    doc = ctx.document
    span = _selection_text_range(doc)
    shown = default_label if value is None else str(value)
    if span is not None:
        lo, hi = span
        changed = doc.set_decoration_range(lo, hi, attr, value)
        if changed:
            doc.publish_change(("edit", doc.active_idx, lo))
        ctx.status(f"{label} selection: {shown}")
        ctx.repaint()
        return changed
    if getattr(doc, pen_attr, None) == value:
        ctx.status(f"{label}: {shown}")
        ctx.repaint_caret()
        return 0
    doc.record_undo_checkpoint()
    set_pen(value)
    doc.publish_change(("pen_style", doc.active_idx))
    ctx.status(f"{label}: {shown}")
    ctx.repaint_caret()
    return 1


def _toggle_range_or_pen(ctx, attr, on_value, off_value, pen_value,
                         set_pen, label):
    """Toggle ``attr`` between ``on_value`` and ``off_value``: over the
    selection when one is active on the active page (the pen untouched, as
    SetPenUnderlineCommand leaves it), else on the pen -- the text typed
    next.  One undoable edit either way."""
    doc = ctx.document
    span = _selection_text_range(doc)
    if span is not None:
        lo, hi = span
        value = (off_value if _range_all(doc, lo, hi, attr, on_value)
                 else on_value)
        # set_decoration_range owns the checkpoint and the mutation, and
        # pushes no undo when nothing in the range changes.
        n = doc.set_decoration_range(lo, hi, attr, value)
        if n:
            doc.publish_change(("edit", doc.active_idx, lo))
        ctx.status("%s: %s" % (label, "on" if value == on_value else "off"))
        ctx.repaint()
        return
    # N-11 (2026-09-11 audit) fix: a pen attribute is persisted
    # (Document.to_dict) but a pure pen toggle touches no glyph, so it never
    # advanced edit_generation() -- is_dirty() stayed false and Undo had no
    # entry for it. _push_undo() (the whole-document checkpoint every pen
    # command in this section uses) fixes both.
    doc.record_undo_checkpoint()
    set_pen(off_value if pen_value == on_value else on_value)
    # The format controls showing the pen follow it (the ribbon's
    # _on_doc_event): a keyboard toggle reaches them as a click does.
    doc.publish_change(("pen_style", doc.active_idx))
    ctx.repaint_caret()


class SetPenBoldCommand(Command):
    """Bold (Ctrl+B): toggles bold over the selection, or on the pen."""
    name = "SET_PEN_BOLD"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        _toggle_range_or_pen(self._x, "bold", True, False,
                             bool(doc.pen_bold), doc.set_pen_bold, "Bold")


class SetPenItalicCommand(Command):
    """Italic (Ctrl+I): toggles the italic shape over the selection, or on
    the pen; turning it off sets the text upright (LaTeX's \\upshape)."""
    name = "SET_PEN_ITALIC"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        _toggle_range_or_pen(self._x, "shape", "italic", None,
                             doc.pen_shape, doc.set_pen_shape, "Italic")


class SetPenMathCommand(Command):
    """Toggle the sticky inline-math pen and publish its settled state.

    The ribbon button is only a view of ``Document.pen_math``.  Emitting the
    dedicated event here keeps every command source (shortcut, command palette,
    and ribbon) on the same model -> observer path instead of requiring an
    individual caller to remember to refresh the button.
    """
    name = "SET_PEN_MATH"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        # N-11 (2026-09-11 audit) fix: see SetPenBoldCommand's identical note
        # -- pen_math is persisted but a pure pen toggle previously created
        # no edit identity and had no Undo entry.
        doc.record_undo_checkpoint()
        doc.set_pen_math(not doc.pen_math)
        doc.publish_change(("pen_math", doc.active_idx))
        self._x.status("Math Mode: %s" % ("on" if doc.pen_math else "off"))
        self._x.repaint_caret()


class SetPenColorCommand(Command):
    name = "SET_PEN_COLOR"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, color=None):
        if color is not None and not isinstance(color, str):
            self._x.status("Color: invalid value")
            return
        doc = self._x.document
        _set_range_or_pen(
            self._x, "color", color, "pen_color",
            lambda value: setattr(doc, "pen_color", value), "Color")


class SetPenFamilyCommand(Command):
    name = "SET_PEN_FAMILY"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, family=None):
        if family is not None:
            if not isinstance(family, str):
                self._x.status("Font: invalid family")
                return
            if not family.strip():
                family = None
        doc = self._x.document
        _set_range_or_pen(
            self._x, "family", family, "pen_font_family",
            lambda value: setattr(doc, "pen_font_family", value), "Font",
            default_label="default (follows gate mode)")


class SetSpacingCommand(Command):
    """One of the four Page Setup spacing dropdowns.

    Routes through Document.apply_spacing, NOT set_spacing (WP-10.3.1).
    set_spacing refuses a non-empty document -- a lock-in rule meaning "choose
    your spacing before you type" -- so every one of these dropdowns did nothing
    at all on a document with text on it, and put an error on the status bar
    instead. apply_spacing is the live-document path the Style Guide already
    proved safe: one undo step, floats re-contained, every cached flow dropped.
    The guard on set_spacing is untouched; this simply stops going through it.
    """
    name = "SET_SPACING"
    readiness = CANONICAL_ONLY
    _FIELD_KWARGS = {
        "line_height": "line_height_factor",
        "paragraph_gap": "paragraph_gap_pt",
        "side_margin": "side_margin_pt",
        "vert_margin": "vert_margin_pt",
    }

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, field=None, value=None):
        if not isinstance(field, str):
            self._x.status(f"SPACING: unknown field {field!r}")
            return
        kwarg = self._FIELD_KWARGS.get(field)
        if kwarg is None:
            self._x.status(f"SPACING: unknown field {field!r}")
            return
        try:
            fval = float(value)
        except (TypeError, ValueError):
            self._x.status(f"SPACING: invalid value {value!r}")
            return
        doc = self._x.document
        try:
            changed = doc.apply_spacing(**{kwarg: fval})
        except ValueError as ex:
            self._x.status(f"SPACING: {ex}")
            return
        if changed:
            self._x.status(f"SPACING: {field} = {fval:g}")
        else:
            self._x.status(f"SPACING: {field} already {fval:g}")
        self._x.repaint()


class ResetSpacingCommand(Command):
    """Page Setup's 'Reset to Defaults' button.

    Routes through the same Document.apply_spacing path the dropdowns use
    (WP-10.3.1), fed the document's own default spacing, rather than through
    reset_spacing. Two reasons, and the second is the important one: it keeps
    every spacing change in the application going through one authority, and
    reset_spacing moves the margins WITHOUT re-containing the floats -- harmless
    while nothing else could move margins on a written document, latent once
    something can. reset_spacing itself is left exactly as it is.
    """
    name = "RESET_SPACING"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        try:
            changed = doc.apply_spacing(**Document.default_spacing())
        except Exception as ex:
            self._x.status(f"SPACING: reset failed -- {ex}")
            return
        self._x.status("SPACING: reset to defaults" if changed
                       else "SPACING: already at defaults")
        self._x.repaint()


class ApplyStyleGuideCommand(Command):
    """Apply a document style guide (WP-10.3) as ONE undoable operation.

    Takes the guide's fields as keyword arguments rather than a pre-built
    object so the command is dispatchable from anywhere the registry reaches --
    the Style Guide dialog, the command palette, a future script -- without the
    caller needing to import a core class.  The value object is constructed
    here and validates itself; a malformed field raises ValueError inside
    StyleGuide and is reported, never applied.

    Unlike SET_SPACING, which fires per control as the user picks each value,
    this is dispatched ONCE from the dialog's Apply button.  That is deliberate
    and is the whole contract: applying a guide is a single operation that one
    Ctrl+Z reverses, so it cannot be split across four dispatches that would
    leave four separate undo steps behind.
    """
    name = "APPLY_STYLE_GUIDE"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, line_height_factor=None, paragraph_gap_pt=None,
                side_margin_pt=None, vert_margin_pt=None,
                scale_idx=None, size_pt_override=None, bold=False,
                family=None, color=None, underline=None, box=None,
                shape=None):
        try:
            guide = StyleGuide(
                line_height_factor=line_height_factor,
                paragraph_gap_pt=paragraph_gap_pt,
                side_margin_pt=side_margin_pt,
                vert_margin_pt=vert_margin_pt,
                scale_idx=scale_idx,
                size_pt_override=size_pt_override,
                bold=bold,
                shape=shape,
                family=family,
                color=color,
                underline=underline,
                box=box,
            )
        except ValueError as ex:
            self._x.status(f"STYLE GUIDE: {ex}")
            return
        try:
            fields_changed, restamped = \
                self._x.document.apply_style_guide(guide)
        except Exception as ex:
            self._x.status(f"STYLE GUIDE: apply failed -- {ex}")
            return
        if not fields_changed and restamped == 0:
            self._x.status("Style guide: already applied (no change)")
        else:
            parts = []
            if fields_changed:
                parts.append("page spacing updated")
            if restamped:
                parts.append(f"{restamped} character"
                             f"{'s' if restamped != 1 else ''} restyled")
            if not parts:
                parts.append("guide set")
            self._x.status("Style guide applied: " + ", ".join(parts))
        self._x.repaint()


# ============================================================================
# Toggles
# ============================================================================


def _is_hard_break(glyph):
    try:
        return glyph.is_newline() or glyph.is_page_break()
    except AttributeError:
        return False


def _selection_paragraph_bounds(doc, glyphs):
    """Full hard-paragraph bounds intersected by the active selection.

    Character formats operate on the exact half-open selection. Alignment is
    a paragraph property in the layout engine, so it must expand to paragraph
    boundaries. A selected paragraph break belongs to the paragraph before it,
    matching ordinary word-processor selection semantics.
    """
    span = _selection_text_range(doc)
    if span is None:
        return None
    n = len(glyphs)
    lo, hi = span
    lo = max(0, min(int(lo), n))
    hi = max(lo, min(int(hi), n))
    if lo >= hi or n == 0:
        return None

    first = lo
    if first < n and _is_hard_break(glyphs[first]) and first > 0:
        first -= 1
    start = first
    while start > 0 and not _is_hard_break(glyphs[start - 1]):
        start -= 1

    last = hi - 1
    if _is_hard_break(glyphs[last]) and last > 0:
        last -= 1
    end = last + 1
    while end < n and not _is_hard_break(glyphs[end]):
        end += 1
    if start >= end:
        return None
    return start, end


def _paragraph_alignment_values(glyphs, start, end):
    """Effective alignment of each non-empty paragraph in ``[start, end)``."""
    values = []
    paragraph = []
    for glyph in glyphs[start:end]:
        if _is_hard_break(glyph):
            if paragraph:
                values.append(next(
                    (getattr(g, "align", None) for g in paragraph
                     if getattr(g, "align", None) in
                     ("left", "center", "right", "justify")),
                    DEFAULT_HORIZONTAL_ALIGN))
            paragraph = []
        else:
            paragraph.append(glyph)
    if paragraph:
        values.append(next(
            (getattr(g, "align", None) for g in paragraph
             if getattr(g, "align", None) in
             ("left", "center", "right", "justify")),
            DEFAULT_HORIZONTAL_ALIGN))
    return values


class ToggleLayoutModeCommand(Command):
    name = "TOGGLE_LAYOUT_MODE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        current = getattr(doc, "pen_layout_mode", "margin")
        new_mode = "edge" if current == "margin" else "margin"
        glyphs = doc.glyphs
        caret = doc.caret
        # One page-range checkpoint captures both the active page and every
        # document-level pen field.  The optional paragraph break and the pen
        # toggle are one user action, so they must undo together rather than
        # as two partial history entries.
        doc.record_undo_checkpoint_page_range(doc.active_idx)
        if 0 < caret <= len(glyphs):
            prev = glyphs[caret - 1]
            if not prev.is_newline() and not prev.is_page_break():
                doc.insert_char("\n", push_undo=False)
        doc.set_pen_layout_mode(new_mode)
        doc.mark_all_pages_dirty()
        try:
            doc.publish_change(("pen_layout_mode", doc.active_idx, new_mode))
        except Exception:
            pass
        self._x.status("Layout: full page (free-range, no margins)"
                       if new_mode == "edge"
                       else "Layout: standard (centered column with margins)")
        self._x.repaint()


class ToggleLineAlignCommand(Command):
    name = "TOGGLE_LINE_ALIGN"
    readiness = ACTIVE_REGION_EXACT

    # The four alignments, in the SAME top-to-bottom order as the ribbon's
    # Caret Position menu (Left / Center / Right / Full Justification,
    # ribbon.CARET_POSITIONS), so repeatedly pressing Ctrl+E steps through the
    # identical sequence the menu lists, and the menu's checked entry always
    # advances by exactly one step per press.
    _CYCLE = ("left", "center", "right", "justify")

    def __init__(self, ctx):
        self._x = ctx

    def _line_bounds(self, glyphs, caret):
        n = len(glyphs)
        start = caret
        while start > 0:
            g = glyphs[start - 1]
            if g.is_newline() or g.is_page_break():
                break
            start -= 1
        end = caret
        while end < n:
            g = glyphs[end]
            if g.is_newline() or g.is_page_break():
                break
            end += 1
        return start, end

    def _segment_bounds(self, glyphs, caret):
        # The caret's space-delimited SEGMENT: the maximal run of glyphs
        # bounded by literal spaces as well as hard newlines / page breaks.
        # An empty run (caret sitting just after a space) returns start == end,
        # so nothing is stamped and only the carry-forward pen alignment moves.
        n = len(glyphs)

        def _is_boundary(g):
            return (g.is_newline() or g.is_page_break()
                    or getattr(g, "char", None) == " ")

        start = caret
        while start > 0 and not _is_boundary(glyphs[start - 1]):
            start -= 1
        end = caret
        while end < n and not _is_boundary(glyphs[end]):
            end += 1
        return start, end

    def _current_line_alignment(self, doc, glyphs, start, end):
        # Recognizes all four real alignment values -- including "justify",
        # which the pre-cycle version of this method never matched, so a
        # justified line always misread as the "center" fallback below and
        # the toggle could never detect (or step away from) it correctly.
        for i in range(start, end):
            ov = getattr(glyphs[i], "align", None)
            if ov in self._CYCLE:
                return ov
        pen = getattr(doc, "pen_align", None)
        if pen in self._CYCLE:
            return pen
        # No explicit override anywhere on this line: read the single
        # authoritative default (DEFAULT_HORIZONTAL_ALIGN) rather than
        # hardcoding a second copy of its value here, so this stays correct
        # if that default is ever changed again.
        return DEFAULT_HORIZONTAL_ALIGN

    def execute(self):
        doc = self._x.document
        glyphs = doc.glyphs
        selected = _selection_paragraph_bounds(doc, glyphs)
        if selected is not None:
            start, end = selected
            values = _paragraph_alignment_values(glyphs, start, end)
            current = (values[0] if values and all(
                value == values[0] for value in values) else None)
            if current in self._CYCLE:
                new_align = self._CYCLE[
                    (self._CYCLE.index(current) + 1) % len(self._CYCLE)]
            else:
                # A mixed selection becomes one deterministic left-aligned
                # paragraph set on the first cycle step.
                new_align = self._CYCLE[0]
            changed = doc.set_align_range(start, end, new_align)
            if changed:
                doc.publish_change(("edit", doc.active_idx, start))
            self._x.status(f"Align selection: {new_align}")
            self._x.repaint()
            return
        caret = doc.caret
        seg_start, seg_end = self._segment_bounds(glyphs, caret)
        current = self._current_line_alignment(doc, glyphs, seg_start, seg_end)
        try:
            idx = self._CYCLE.index(current)
        except ValueError:
            idx = -1   # unrecognized value (should not happen) -> lands on "left"
        new_align = self._CYCLE[(idx + 1) % len(self._CYCLE)]
        # "justify" fills the whole column width and cannot share a line with
        # other alignments, so -- exactly like SetLineAlignCommand -- it is a
        # WHOLE-LINE choice; left/center/right scope to the caret's
        # space-delimited segment. Reusing the identical distinction keeps the
        # keyboard cycle and the ribbon buttons from ever disagreeing about
        # what a mixed-alignment line looks like afterward.
        if new_align == "justify":
            start, end = self._line_bounds(glyphs, caret)
        else:
            start, end = seg_start, seg_end
        # M-14 (2026-09-11 audit) fix: set_align_range() owns the checkpoint
        # and the mutation together -- clone-and-replace, not glyphs[i].align
        # in place -- so Undo actually reverses the alignment change instead
        # of restoring a glyph list whose entries were mutated out from under
        # the snapshot that was supposed to capture their prior state. It also
        # marks the active page dirty, so no separate call is needed here.
        changed = doc.set_align_range(start, end, new_align)
        pen_changed = getattr(doc, "pen_align", None) != new_align
        if pen_changed and not changed:
            doc.record_undo_checkpoint_page_range(doc.active_idx)
        doc.pen_align = new_align
        # An empty line has no glyph range for set_align_range() to dirty.
        # Its cached flow nevertheless depends on pen_align to seat the caret,
        # so invalidate that page now instead of waiting for the first typed
        # character to do it.  A non-empty range was already invalidated by
        # set_align_range(), avoiding a second page-revision advance there.
        if pen_changed:
            doc.mark_all_pages_dirty()
        # Notify subscribers (the ribbon's alignment indicator) so a keyboard
        # Ctrl+E re-highlights the active button, exactly as the size strip
        # follows pen_scale. Faithful to SetPenScaleCommand's (kind, page_idx,
        # payload) event shape; best-effort so a missing draft_buffer can't
        # break the toggle.
        try:
            doc.publish_change(("pen_align", doc.active_idx, new_align))
        except Exception:
            pass
        self._x.status(f"Align: {new_align}")
        self._x.repaint()


class SetLineAlignCommand(Command):
    """Set horizontal alignment explicitly to ``left``, ``center``,
    ``right``, or ``justify``.

    ToggleLineAlignCommand (Ctrl+E) cycles through all four in this same order,
    and this command exposes them individually so each entry of the ribbon's
    Caret Position menu can dispatch straight to one. With an active selection,
    it applies atomically to every complete paragraph the selection intersects
    and leaves the future-typing pen untouched. With no selection it retains
    the caret-line/segment behavior and carries the choice forward on
    ``pen_align``. An unknown ``value`` is a no-op that pushes no undo."""

    name = "SET_LINE_ALIGN"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def _line_bounds(self, glyphs, caret):
        n = len(glyphs)
        start = caret
        while start > 0:
            g = glyphs[start - 1]
            if g.is_newline() or g.is_page_break():
                break
            start -= 1
        end = caret
        while end < n:
            g = glyphs[end]
            if g.is_newline() or g.is_page_break():
                break
            end += 1
        return start, end

    def _segment_bounds(self, glyphs, caret):
        # The caret's space-delimited SEGMENT: the maximal run bounded by
        # literal spaces as well as hard newlines / page breaks.  Used for
        # left/center/right so alignment applies to one space-delimited segment
        # and leaves the rest of the line untouched.  An empty run (caret just
        # after a space) returns start == end, stamping nothing and moving only
        # the carry-forward pen alignment.
        n = len(glyphs)

        def _is_boundary(g):
            return (g.is_newline() or g.is_page_break()
                    or getattr(g, "char", None) == " ")

        start = caret
        while start > 0 and not _is_boundary(glyphs[start - 1]):
            start -= 1
        end = caret
        while end < n and not _is_boundary(glyphs[end]):
            end += 1
        return start, end

    def execute(self, value=None):
        if value not in ("left", "center", "right", "justify"):
            return
        doc = self._x.document
        glyphs = doc.glyphs
        selected = _selection_paragraph_bounds(doc, glyphs)
        if selected is not None:
            start, end = selected
            changed = doc.set_align_range(start, end, value)
            if changed:
                doc.publish_change(("edit", doc.active_idx, start))
            self._x.status(f"Align selection: {value}")
            self._x.repaint()
            return
        # "justify" fills the whole column width and cannot share a line with
        # other alignments, so it stays a WHOLE-LINE choice (unchanged from the
        # original behaviour).  left/center/right scope to the caret's
        # space-delimited segment, so a single line can hold several.
        if value == "justify":
            start, end = self._line_bounds(glyphs, doc.caret)
        else:
            start, end = self._segment_bounds(glyphs, doc.caret)
        # M-14 (2026-09-11 audit) fix: set_align_range() owns the checkpoint
        # and the mutation together -- clone-and-replace, not glyphs[i].align
        # in place -- so Undo actually reverses the alignment change instead
        # of restoring a glyph list whose entries were mutated out from under
        # the snapshot that was supposed to capture their prior state. It also
        # marks the active page dirty, so no separate call is needed here.
        changed = doc.set_align_range(start, end, value)
        pen_changed = getattr(doc, "pen_align", None) != value
        if pen_changed and not changed:
            doc.record_undo_checkpoint_page_range(doc.active_idx)
        doc.pen_align = value
        # With no glyphs on the line, set_align_range() is deliberately a
        # no-op and cannot invalidate the cached flow.  The empty-line caret
        # is positioned from pen_align, however, so dirty the page immediately
        # when that setting changes.  Existing text was already dirtied above.
        if pen_changed:
            doc.mark_all_pages_dirty()
        # Same notification as the toggle: re-highlight the active alignment
        # button on every set, mirroring how pen_scale drives the size strip.
        try:
            doc.publish_change(("pen_align", doc.active_idx, value))
        except Exception:
            pass
        self._x.status(f"Align: {value}")
        self._x.repaint()


# ============================================================================
# Text decorations: underline / box-highlight (per-run) and bullet (per-line)
#
# These mirror the alignment commands' structure and undo discipline.  A
# per-glyph attribute change REPLACES each glyph with a clone carrying the new
# value via the canonical glyph_to_dict / glyph_from_dict round-trip -- the
# same lossless path copy/paste and resize_selection use -- rather than mutating
# in place, which is what lets undo restore the originals (the undo snapshot
# shallow-copies the glyph list, so a clone is required for a clean revert).
# ============================================================================

def _caret_line_bounds(glyphs, caret):
    """The [start, end) glyph-index span of the line containing the caret,
    bounded by newlines / page breaks -- identical to the alignment commands'
    own line-bounds walk."""
    n = len(glyphs)
    start = caret
    while start > 0:
        g = glyphs[start - 1]
        if g.is_newline() or g.is_page_break():
            break
        start -= 1
    end = caret
    while end < n:
        g = glyphs[end]
        if g.is_newline() or g.is_page_break():
            break
        end += 1
    return start, end


def caret_line_bullet(doc):
    """The EFFECTIVE bullet style of the caret's line, or ``None``.

    Reads the ``bullet`` attribute of the line's FIRST non-separator glyph --
    the same "first glyph of the line wins" convention the flow engine, the
    painter and the exporter already apply to that attribute, so all four agree
    on which marker a line carries.  An EMPTY line has no such glyph, so the
    document's pending pen bullet is returned instead: exactly the fallback
    ``layout._first_nonbreak_glyph_bullet`` is given for the same case, and the
    marker the empty-line preview is already drawing at the caret.

    This is the ONE definition of "what bullet is the user standing on".  It
    exists because the two pickers used to seed themselves from the pen while
    :class:`SetLineBulletCommand` judged its toggle against the line: two
    sources of truth for one piece of state, which is how a picker could offer
    "None", be told the line already carried that style, and clear a marker the
    user had just asked for.  The mode command and both pickers now read this
    function and nothing else.

    Pure: reads the document, never mutates it.
    """
    glyphs = getattr(doc, "glyphs", None)
    if not glyphs:
        return getattr(doc, "pen_bullet", None)
    try:
        caret = max(0, min(int(getattr(doc, "caret", 0)), len(glyphs)))
    except (TypeError, ValueError):
        return getattr(doc, "pen_bullet", None)
    start, end = _caret_line_bounds(glyphs, caret)
    for i in range(start, end):
        g = glyphs[i]
        try:
            if g.is_newline() or g.is_page_break():
                continue
        except Exception:
            pass
        return getattr(g, "bullet", None)
    return getattr(doc, "pen_bullet", None)


def caret_line_bullet_size(doc):
    """The EFFECTIVE bullet marker SIZE of the caret's line, or ``None`` (follow
    the text size).  The size companion of :func:`caret_line_bullet`: reads the
    ``bullet_size`` of the line's FIRST non-separator glyph -- the same "first
    glyph wins" rule -- and falls back to the document's pen bullet size on an
    EMPTY line, exactly as the flow's empty-line resolver does.  This is the ONE
    reader both size pickers seed from, so the picker and the state the flow /
    painter / exporter act on are the same state.  Pure: never mutates.
    """
    glyphs = getattr(doc, "glyphs", None)
    if not glyphs:
        return getattr(doc, "pen_bullet_size", None)
    try:
        caret = max(0, min(int(getattr(doc, "caret", 0)), len(glyphs)))
    except (TypeError, ValueError):
        return getattr(doc, "pen_bullet_size", None)
    start, end = _caret_line_bounds(glyphs, caret)
    for i in range(start, end):
        g = glyphs[i]
        try:
            if g.is_newline() or g.is_page_break():
                continue
        except Exception:
            pass
        return getattr(g, "bullet_size", None)
    return getattr(doc, "pen_bullet_size", None)


class SetPenUnderlineCommand(Command):
    """Apply an underline style (a key in text_styles.UNDERLINE_KEYS, or None
    to clear) to the active selection if one exists, otherwise to the caret's
    line plus the carry-forward pen so subsequent typing keeps it.  Mirrors the
    selection-vs-pen split of the size control: with a selection the pen is left
    untouched.  An unknown style is a no-op that pushes no undo."""

    name = "SET_PEN_UNDERLINE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, style=None):
        if (style is not None
                and (not isinstance(style, str)
                     or style not in _UNDERLINE_KEYS)):
            return
        doc = self._x.document
        glyphs = doc.glyphs
        if _selection_active(doc):
            sel = doc.selection
            if getattr(sel, "page_idx", None) == doc.active_idx:
                lo, hi = sel.normalized()
                # Q12-M-01 (2026-09-12 audit) fix: set_decoration_range()
                # owns the checkpoint and the mutation together -- and only
                # creates that checkpoint once it has confirmed something in
                # the range will actually change -- so this route can no
                # longer push a no-op undo entry, nor crash writing through
                # the read-only glyphs view the old _restyle_range used.
                n = doc.set_decoration_range(lo, hi, "underline", style)
                if n:
                    doc.publish_change(("edit", doc.active_idx, lo))
                self._x.status("Underline: %s" % (style or "none"))
                self._x.repaint()
                return
        start, end = _caret_line_bounds(glyphs, doc.caret)
        changed = doc.set_decoration_range(start, end, "underline", style)
        pen_changed = getattr(doc, "pen_underline", None) != style
        if pen_changed and not changed:
            doc.record_undo_checkpoint_page_range(doc.active_idx)
        doc.set_pen_underline(style)
        doc.mark_active_page_dirty()
        try:
            doc.publish_change(("edit", doc.active_idx, start))
        except Exception:
            pass
        self._x.status("Underline: %s" % (style or "none"))
        self._x.repaint()


class SetPenBoxCommand(Command):
    """Apply a box / highlight style (a key in text_styles.BOX_KEYS, or None to
    clear) to the active selection if one exists, otherwise to the caret's line
    plus the carry-forward pen.  Same selection-vs-pen split and undo discipline
    as SetPenUnderlineCommand."""

    name = "SET_PEN_BOX"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, style=None):
        if (style is not None
                and (not isinstance(style, str)
                     or style not in _BOX_KEYS)):
            return
        doc = self._x.document
        glyphs = doc.glyphs
        if _selection_active(doc):
            sel = doc.selection
            if getattr(sel, "page_idx", None) == doc.active_idx:
                lo, hi = sel.normalized()
                # Q12-M-01 (2026-09-12 audit) fix: set_decoration_range()
                # owns the checkpoint and the mutation together -- and only
                # creates that checkpoint once it has confirmed something in
                # the range will actually change -- so this route can no
                # longer push a no-op undo entry, nor crash writing through
                # the read-only glyphs view the old _restyle_range used.
                n = doc.set_decoration_range(lo, hi, "box", style)
                if n:
                    doc.publish_change(("edit", doc.active_idx, lo))
                self._x.status("Box: %s" % (style or "none"))
                self._x.repaint()
                return
        start, end = _caret_line_bounds(glyphs, doc.caret)
        changed = doc.set_decoration_range(start, end, "box", style)
        pen_changed = getattr(doc, "pen_box", None) != style
        if pen_changed and not changed:
            doc.record_undo_checkpoint_page_range(doc.active_idx)
        doc.set_pen_box(style)
        doc.mark_active_page_dirty()
        try:
            doc.publish_change(("edit", doc.active_idx, start))
        except Exception:
            pass
        self._x.status("Box: %s" % (style or "none"))
        self._x.repaint()


class SetLineBulletCommand(Command):
    """Set (or toggle off) paragraph bullet markers. A bullet is a paragraph
    attribute read from its first glyph, so an active selection expands to and
    stamps every paragraph it intersects while leaving the typing pen untouched.
    With no selection, the command retains its caret-line/pen behavior.
    Re-selecting the current bullet clears it by default. An unknown style is a
    no-op that pushes no undo.

    ``toggle`` governs that re-selection.  ``True`` (the default) keeps it, for
    a caller that offers one style per gesture and so has no other way to take
    a marker off.  ``False`` makes ``style`` an ABSOLUTE assignment: the two
    pickers pass it because they carry an explicit "None" entry, so re-sending
    the line's current style there is the user confirming a choice, not asking
    to clear it.  Without that distinction a picker seeded from the pen and
    toggled against the line clears the marker it was opened to keep -- which
    is what stopped a mode change from carrying anything forward.

    The toggle now compares against ``caret_line_bullet``, so on an EMPTY line
    it tests the pending pen -- the marker the caret preview is drawing --
    rather than reading "no glyph, therefore no bullet".  It acts on the state
    the user can see.  No shipped caller uses ``toggle=True``; both pickers
    pass ``False``.

    The marker lands on the caret's line and nowhere else by default
    (case-by-case): the pen is primed only when the line is EMPTY -- so the
    first character typed there picks the marker up -- and insert_char clears
    that pen at the next newline, so the next line starts clean.  When the
    document is in carry-forward mode the pen is set unconditionally, so every
    new line repeats the marker until bullets are turned off."""

    name = "SET_LINE_BULLET"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, style=None, toggle=True):
        if (style is not None
                and (not isinstance(style, str)
                     or style not in _BULLET_KEYS)):
            return
        doc = self._x.document
        glyphs = doc.glyphs
        selected = _selection_paragraph_bounds(doc, glyphs)
        if selected is not None:
            start, end = selected
            new_bullet = style
            if (toggle and style is not None
                    and _range_all(doc, start, end, "bullet", style)):
                new_bullet = None
            changed = doc.set_decoration_range(
                start, end, "bullet", new_bullet)
            if changed:
                doc.publish_change(("edit", doc.active_idx, start))
            self._x.status("Bullet selection: %s"
                           % (new_bullet or "none"))
            self._x.repaint()
            return
        start, end = _caret_line_bounds(glyphs, doc.caret)
        # Toggle: if the line already carries the requested bullet, clear it
        # instead.  The line's current marker comes from caret_line_bullet --
        # the one shared reader the pickers seed from -- so the state this
        # command tests and the state the picker displayed are the same state.
        new_bullet = style
        if toggle and style is not None and caret_line_bullet(doc) == style:
            new_bullet = None
        # Q12-M-01 (2026-09-12 audit) fix: set_decoration_range() owns the
        # checkpoint and the mutation together -- and only creates that
        # checkpoint once it has confirmed something in the range will
        # actually change -- so this can no longer push a no-op undo entry,
        # nor crash writing through the read-only glyphs view the old
        # _restyle_range used. changed's existing pen-priming branching
        # below is untouched -- it already keyed off this exact count.
        changed = doc.set_decoration_range(start, end, "bullet", new_bullet)
        if getattr(doc, "bullet_carry_forward", False):
            # Streamlined list mode: the pen carries the marker to every new
            # line until the user turns bullets off.
            new_pen_bullet = new_bullet
        elif changed == 0 and new_bullet is not None:
            # Case-by-case on an EMPTY line: nothing was stamped, so prime the
            # pen for the first character typed here.  insert_char clears it at
            # the newline, so the marker stays on this one line.
            new_pen_bullet = new_bullet
        else:
            # Case-by-case on a line that already has text (or a clear): the
            # glyphs were stamped directly above, so the pen stays clear and the
            # marker can never bleed onto another line.
            new_pen_bullet = None
        if (getattr(doc, "pen_bullet", None) != new_pen_bullet
                and not changed):
            doc.record_undo_checkpoint_page_range(doc.active_idx)
        doc.set_pen_bullet(new_pen_bullet)
        doc.mark_active_page_dirty()
        try:
            doc.publish_change(("edit", doc.active_idx, start))
        except Exception:
            pass
        self._x.status("Bullet: %s" % (new_bullet or "none"))
        self._x.repaint()


class SetLineBulletSizeCommand(Command):
    """Set bullet marker SIZE in points, or ``None`` to follow text size. With
    an active selection, every intersected paragraph is stamped atomically and
    the typing pen is untouched. Otherwise the caret line is stamped and the pen
    is primed only when that line is empty, or in carry-forward mode. The size
    companion of :class:`SetLineBulletCommand`.

    A non-positive or non-numeric size is treated as ``None`` (follow text), so
    a malformed dispatch can never poison the reserve, paint, or export.  Sizing
    only matters where a bullet is present; on an unbulleted line it primes the
    pen harmlessly and applies the moment a marker is chosen."""

    name = "SET_LINE_BULLET_SIZE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, size=None):
        if size is None:
            new_size = None
        else:
            try:
                _s = float(size)
            except (TypeError, ValueError):
                return
            new_size = _s if _s > 0.0 else None
        doc = self._x.document
        glyphs = doc.glyphs
        selected = _selection_paragraph_bounds(doc, glyphs)
        if selected is not None:
            start, end = selected
            changed = doc.set_decoration_range(
                start, end, "bullet_size", new_size)
            if changed:
                doc.publish_change(("edit", doc.active_idx, start))
            self._x.status(
                "Bullet size selection: %s"
                % ("match text" if new_size is None
                   else ("%gpt" % new_size)))
            self._x.repaint()
            return
        start, end = _caret_line_bounds(glyphs, doc.caret)
        # Q12-M-01 (2026-09-12 audit) fix: set_decoration_range() owns the
        # checkpoint and the mutation together -- and only creates that
        # checkpoint once it has confirmed something in the range will
        # actually change -- so this can no longer push a no-op undo entry,
        # nor crash writing through the read-only glyphs view the old
        # _restyle_range used. changed's existing pen-priming branching
        # below is untouched -- it already keyed off this exact count.
        changed = doc.set_decoration_range(start, end, "bullet_size", new_size)
        if getattr(doc, "bullet_carry_forward", False):
            new_pen_size = new_size
        elif changed == 0:
            # EMPTY line: prime the pen so the first character typed here carries
            # the chosen marker size, exactly as the style command primes the
            # bullet pen for the same case.
            new_pen_size = new_size
        else:
            # A line that already has text: the glyphs were stamped directly, so
            # the pen stays clear and the size can never bleed onto another line.
            new_pen_size = None
        if (getattr(doc, "pen_bullet_size", None) != new_pen_size
                and not changed):
            doc.record_undo_checkpoint_page_range(doc.active_idx)
        doc.set_pen_bullet_size(new_pen_size)
        doc.mark_active_page_dirty()
        try:
            doc.publish_change(("edit", doc.active_idx, start))
        except Exception:
            pass
        self._x.status(
            "Bullet size: %s"
            % ("match text" if new_size is None else ("%gpt" % new_size)))
        self._x.repaint()


class SetBulletCarryCommand(Command):
    """Set the bullet carry-forward MODE on the document.  ``on=True`` is the
    streamlined list mode (every new line repeats the marker until bullets are
    turned off); ``on=False`` (the default) is case-by-case (a bullet applies
    only to the caret's line).

    Switching the mode ON also ADOPTS the caret line's marker as the pen, so
    the list continues from the line the user is standing on.  Without that the
    mode was a passive flag: the pen is primed only by SetLineBulletCommand,
    which reads the flag as it stood at that instant, so choosing the style
    before the mode -- the order the Page Setup row invites, since its combo and
    its checkbox are independent controls -- left the flag switched on over a
    pen that command had just cleared.  The first line kept its stamped marker
    and nothing carried forward, which is exactly the reported failure.
    Adoption is the fix because it makes the mode agree with what is on screen
    however the user got there, rather than depending on gesture order.

    The adoption never REMOVES a pending marker: an unbulleted caret line
    leaves the pen exactly as it was, so switching the mode still cannot take a
    bullet off the document.  Switching OFF touches the pen not at all --
    Document.insert_char already enforces case-by-case by clearing the pen at
    the next newline, so the marker cannot bleed past the line it is on.

    N-11 (2026-09-11 audit) fix: this command sets no glyph, but
    bullet_carry_forward and the adopted pen_bullet are both persisted
    (Document.to_dict) -- so this was never actually "nothing to undo", it
    was a persisted change with no edit identity: is_dirty() stayed false
    and Undo had no entry, even though a reload would show the mode (and
    an adopted marker) exactly as left. Pushes one whole-document
    checkpoint before either mutation, covering the mode flag and its
    adoption side-effect as the single user action they are -- the same
    discipline SetLineBulletCommand and SetLineBulletSizeCommand already
    apply to the pen values this command's adoption step writes into."""

    name = "SET_BULLET_CARRY"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, on=False):
        doc = self._x.document
        doc.record_undo_checkpoint()
        doc.set_bullet_carry_forward(bool(on))
        if doc.bullet_carry_forward:
            adopted = caret_line_bullet(doc)
            if adopted is not None:
                doc.set_pen_bullet(adopted)
        self._x.status("Bullets carry forward: %s"
                       % ("on" if doc.bullet_carry_forward else "off"))
        self._x.repaint()


# ============================================================================
# Page & view
# ============================================================================

class SetPageSizeCommand(Command):
    name = "SET_PAGE_SIZE"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, size_name=None):
        if not size_name:
            self._x.status("PAGE SIZE: no size given")
            return
        doc = self._x.document
        try:
            doc.set_page_size(size_name)
        except ValueError as ex:
            self._x.status(f"PAGE SIZE: {ex}")
            return
        self._x.status(f"PAGE SIZE: {size_name}")
        self._x.repaint()


class SetPageBorderCommand(Command):
    name = "SET_PAGE_BORDER"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, style=None, thickness_pt=None,
                color=_PAGE_BORDER_COLOR_UNSET):
        doc = self._x.document
        # Thickness: clamp to [0.1, 6.0]; keep current if only style changes.
        #
        # This clamp is an INPUT constraint and belongs here, not in the
        # model: it mirrors the range of the QDoubleSpinBox in the Edit Page
        # border picker, so a value typed there and a value dispatched from
        # anywhere else are held to the same bounds.  The model deliberately
        # does NOT re-impose it -- the renderer honours any positive
        # thickness, and clamping at the data layer would silently rewrite a
        # thickness read from a .mono file the moment it was undone or
        # reopened.
        if thickness_pt is not None:
            try:
                t = float(thickness_pt)
            except (TypeError, ValueError):
                t = 0.5
            t = max(0.1, min(6.0, t))
        else:
            t = float(getattr(doc, "page_border_thickness_pt", 0.5))
        # Delegate to the model.  set_page_border owns the undo push, the
        # field validation, the per-page flow invalidation and the
        # ("page_border", style) notification that marks the document dirty
        # -- so applying a border is now seen by autosave, by the close-time
        # flush and by the unsaved-changes guard, and one undo removes it.
        # Doing any of that here as well would put the same rule in two
        # places and let them drift; the command's job is the input clamp
        # above and the status line below.
        # Colour: forwarded only when the dispatch carried one, so a
        # style/thickness-only change keeps the document's current border
        # colour (the model's own keep-sentinel), while an explicit pick --
        # including None, meaning "clear back to the default ink" -- is applied.
        if color is _PAGE_BORDER_COLOR_UNSET:
            style, t = doc.set_page_border(style, t)
        else:
            style, t = doc.set_page_border(style, t, color=color)
        self._x.status("PAGE BORDER: off" if style is None
                       else f"PAGE BORDER: {style} @ {t:g} pt")
        self._x.repaint()


class PageCommand(Command):
    name = "PAGE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        new_idx = doc.new_page()
        self._x.status(f"PAGE: spawned page {new_idx + 1} of {doc.page_count()}")
        # A manual New Page (ribbon / sidebar / palette / shortcut) moves the
        # caret onto the freshly spawned page WITHOUT a keystroke, so it never
        # arms the page view's keyboard-driven caret-follow gate. A bare repaint
        # rebuilds the stacked layout but leaves the viewport on the old page --
        # the caret drops to the new page while the screen stays put. reveal_caret
        # is the established primitive for exactly this programmatic caret move
        # (the same one Find and GO_TO_PAGE use): it reflows first so the new
        # page's geometry and the scroll range are current, then centres the
        # caret in the viewport. It degrades to a plain repaint headlessly (no
        # page_view), so this path is unchanged when running without a UI.
        self._x.reveal_caret()


class ZoomCommand(Command):
    name = "ZOOM"
    readiness = VIEWPORT_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        # Toggle 100% (actual size) <-> the real Fit-Page scale, then
        # refit/recentre and anchor the scroll via the page view's
        # apply_zoom. The Fit-Page value is the identical one the
        # ZOOM_FIT_PAGE preset computes (page_view.zoom_fit_scale), so this
        # button speaks the same zoom vocabulary as the Phase-11 presets.
        from monolith_core.zoom_presets import format_scale
        pv = self._x.page_view
        if pv is None:
            self._x.status("ZOOM: no view")
            return
        cur = getattr(pv, "zoom", getattr(pv, "viewport_scale", 1.0))
        if abs(cur - 1.0) > 1e-6:
            # Anywhere other than actual size -> snap back to 100%.
            new_scale = 1.0
        else:
            # Already at actual size -> toggle to the whole-page fit. The
            # view returns None when its scroll area is not ready yet (or
            # the geometry is degenerate); mirror ZoomFitPageCommand and
            # leave the zoom unchanged rather than applying an invalid
            # scale.
            fit = pv.zoom_fit_scale("page") if hasattr(pv, "zoom_fit_scale") else None
            if fit is None:
                self._x.status("Fit Page: view not ready")
                return
            new_scale = fit
        if hasattr(pv, "apply_zoom"):
            pv.apply_zoom(new_scale)
        else:
            pv.zoom = new_scale
            if hasattr(pv, "_recompute_viewport_scale"):
                pv._recompute_viewport_scale()
            else:
                pv.viewport_scale = new_scale
            try:
                pv._apply_min_size()
            except Exception:
                pass
            self._x.repaint()
        self._x.status(f"Zoom: {format_scale(new_scale)}")


class SetZoomPresetCommand(Command):
    """Set the view to a fixed zoom percentage (Phase 11). ``percent`` is an
    integer (100 == natural size); it is clamped to the shared zoom envelope and
    applied through the page view's apply_zoom, which refits and re-anchors the
    scroll exactly like every other zoom change."""
    name = "SET_ZOOM_PRESET"
    readiness = VIEWPORT_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, percent=100):
        from monolith_core.zoom_presets import percent_to_scale, format_scale
        pv = self._x.page_view
        if pv is None:
            self._x.status("ZOOM: no view")
            return
        scale = percent_to_scale(percent)
        if hasattr(pv, "apply_zoom"):
            pv.apply_zoom(scale)
        else:
            pv.zoom = scale
            self._x.repaint()
        self._x.status(f"Zoom: {format_scale(scale)}")


class ZoomInCommand(Command):
    """Step the zoom UP to the next preset level above the current zoom (Phase
    11). A fit scale that does not sit on a preset still steps to the next clean
    level."""
    name = "ZOOM_IN"
    readiness = VIEWPORT_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        from monolith_core.zoom_presets import (
            next_percent, percent_to_scale, format_scale)
        pv = self._x.page_view
        if pv is None:
            self._x.status("ZOOM: no view")
            return
        cur = getattr(pv, "zoom", getattr(pv, "viewport_scale", 1.0))
        scale = percent_to_scale(next_percent(cur))
        if hasattr(pv, "apply_zoom"):
            pv.apply_zoom(scale)
        else:
            pv.zoom = scale
            self._x.repaint()
        self._x.status(f"Zoom: {format_scale(scale)}")


class ZoomOutCommand(Command):
    """Step the zoom DOWN to the next preset level below the current zoom
    (Phase 11)."""
    name = "ZOOM_OUT"
    readiness = VIEWPORT_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        from monolith_core.zoom_presets import (
            prev_percent, percent_to_scale, format_scale)
        pv = self._x.page_view
        if pv is None:
            self._x.status("ZOOM: no view")
            return
        cur = getattr(pv, "zoom", getattr(pv, "viewport_scale", 1.0))
        scale = percent_to_scale(prev_percent(cur))
        if hasattr(pv, "apply_zoom"):
            pv.apply_zoom(scale)
        else:
            pv.zoom = scale
            self._x.repaint()
        self._x.status(f"Zoom: {format_scale(scale)}")


class ZoomFitPageCommand(Command):
    """Fit the whole page (width and height) to the scroll viewport (Phase 11).
    The fit scale is computed by the page view from the live viewport; when it
    cannot be computed (no scroll area yet) the zoom is left unchanged."""
    name = "ZOOM_FIT_PAGE"
    readiness = VIEWPORT_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        from monolith_core.zoom_presets import format_scale
        pv = self._x.page_view
        if pv is None or not hasattr(pv, "zoom_fit_scale"):
            self._x.status("ZOOM: no view")
            return
        scale = pv.zoom_fit_scale("page")
        if scale is None:
            self._x.status("Fit Page: view not ready")
            return
        if hasattr(pv, "apply_zoom"):
            pv.apply_zoom(scale)
        else:
            pv.zoom = scale
            self._x.repaint()
        self._x.status(f"Fit Page ({format_scale(scale)})")


class ZoomFitWidthCommand(Command):
    """Fit the page WIDTH to the scroll viewport (the height then scrolls)
    (Phase 11)."""
    name = "ZOOM_FIT_WIDTH"
    readiness = VIEWPORT_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        from monolith_core.zoom_presets import format_scale
        pv = self._x.page_view
        if pv is None or not hasattr(pv, "zoom_fit_scale"):
            self._x.status("ZOOM: no view")
            return
        scale = pv.zoom_fit_scale("width")
        if scale is None:
            self._x.status("Fit Width: view not ready")
            return
        if hasattr(pv, "apply_zoom"):
            pv.apply_zoom(scale)
        else:
            pv.zoom = scale
            self._x.repaint()
        self._x.status(f"Fit Width ({format_scale(scale)})")


class GoToPageCommand(Command):
    """Jump to a page by its (1-based) number.

    Built for long documents where scrolling is impractical: it switches the
    active page and brings its top into view through the page view's reveal_to
    (the same cross-page jump Find uses), so a hundred-page document is one
    keystroke away from any page.  With no `page` argument (Ctrl+G, the palette,
    or a button) it prompts for a number constrained to the valid range and
    defaulting to the current page; a direct 1-based `page` (e.g. a headless
    test) skips the prompt.  Read-only with respect to content -- it only moves
    the caret / active page, never edits the document, so it takes no undo
    step."""

    name = "GO_TO_PAGE"
    readiness = VIEWPORT_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, page=None):
        doc = self._x.document
        total = doc.page_count()
        if total <= 0:
            self._x.status("GO TO PAGE: no pages")
            return
        if page is None:
            try:
                current = int(getattr(doc, "active_idx", 0)) + 1
            except (TypeError, ValueError):
                current = 1
            current = max(1, min(current, total))
            parent = self._x.parent_window()
            try:
                value, ok = QInputDialog.getInt(
                    parent, "Go to Page",
                    f"Page number (1\u2013{total}):",
                    current, 1, total, 1)
            except Exception:
                self._x.status("GO TO PAGE: prompt failed")
                return
            if not ok:
                self._x.status("GO TO PAGE: cancelled")
                return
            page = value
        # Validate the 1-based page and convert to a 0-based index. The prompt
        # already constrains the range; this guards the direct / headless path.
        try:
            page = int(page)
        except (TypeError, ValueError, OverflowError):
            # QA-L4 (2026-09-06 audit): int(float('inf')) raises OverflowError,
            # not TypeError/ValueError -- the one conversion category this
            # catch was missing. A direct/headless call is the only path that
            # can reach this with a non-integer value at all; the prompt above
            # already constrains its own input to an in-range int.
            self._x.status("GO TO PAGE: invalid page")
            return
        if page < 1 or page > total:
            self._x.status(f"GO TO PAGE: out of range (1\u2013{total})")
            return
        target = page - 1
        # The jump lands on the page as it stands (page-local readiness, the
        # Sub-100 ms Latency Hardening build sheet's 4.2): no pagination is
        # drained for it.  A ripple still being laid out reaches the pages
        # the viewport shows first (the pump's priorities), and the viewport
        # is kept on the page it shows while their breaks are made exact.
        pv = self._x.page_view
        if pv is not None:
            reveal_to = getattr(pv, "reveal_to", None)
            if callable(reveal_to):
                try:
                    reveal_to(target, 0)
                    self._x.status(f"GO TO PAGE: page {page} of {total}")
                    return
                except Exception:
                    pass
        # Headless / no reveal_to: switch the active page and park the caret at
        # its start directly (mirrors FindCommand's headless fallback).
        try:
            doc.set_active(target)
            doc.caret = 0
        except Exception:
            pass
        self._x.status(f"GO TO PAGE: page {page} of {total}")
        self._x.reveal_caret()


# ============================================================================
# Math insert (all 11) — build the real structure from args, insert at caret
# ============================================================================

from monolith_core.math_templates import (
    MATH_TEMPLATES, build_template as _build_template,
    TemplateBuildError as _TemplateBuildError, ellipsis_cells as _template_ellipsis_cells,
)


def _document_math_carrier(doc, structure):
    """The established document-only nested carrier policy, without outer alignment."""
    return MathContainer(structure, scale_idx=doc.pen_scale_idx, bold=doc.pen_bold,
        superscript_level=doc.pen_superscript_level, family=doc.pen_font_family,
        layout_mode=doc.pen_layout_mode, color=doc.pen_color)


def _execute_math_template(ctx, template_id, fields, floating=False):
    entry=MATH_TEMPLATES.get(template_id)
    doc=ctx.document
    width=400.
    if entry.document_only:
        try:
            width=max(20.,float(doc.printable_dims_pt()[0]))
        except Exception:
            width=400.
    try:
        structure=_build_template(template_id,fields,_size_pt(doc),
            nested_carrier=lambda value:_document_math_carrier(doc,value),column_width=width)
    except _TemplateBuildError as error:
        reasons={'no_terms':'no terms','no_cells':'no cells','no_rows':'no rows',
                 'invalid_dimensions':'invalid dimensions',
                 'dimensions_too_small':'needs at least 3 rows and 3 columns'}
        ctx.status(template_id.replace('_',' ').upper()+': '+reasons[error.code])
        return
    if entry.document_only:
        doc.insert_glyph(_atom(doc,structure,color=fields.get('color')))
        ctx.status(f"LINE BREAK: {fields['style']} ({fields['thickness_pt']:g} pt, {fields['space_pt']:g} pt space)")
    else:
        _place_atom_or_cell(ctx,_atom(doc,structure),floating)
        prefix=template_id.replace('_',' ').upper()
        if template_id in ('matrix','array','ellipsis_matrix'):
            detail=f'{structure.n_rows}x{structure.n_cols}'
        elif template_id in ('cases','aligned','gathered'):
            detail=f'{structure.n_rows} rows'
        else:
            detail=structure.to_latex()
        ctx.status(f'{prefix}: inserted {detail}')
    ctx.repaint()


class InsertFractionCommand(Command):
    name = "INSERT_FRACTION"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, numerator="", denominator="", brackets=None,
                bracket_exponent=None, bracket_subscript=None):
        return _execute_math_template(self._x, 'fraction', {'numerator': numerator, 'denominator': denominator, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript}, floating)


class InsertContinuedFractionCommand(Command):
    """Insert a continued fraction.

    A continued fraction is not a new structure kind: it is a stack of
    ordinary Fractions nested through MathContainer (the engine already
    measures, draws, lays out, serialises and exports nested structures
    via the shared row helpers).  This command assembles that stack from
    the user's terms so the nesting is built correctly, inside-out.

    `terms` is an ordered list of levels, each a dict with glyph lists:
        {"num": list[Glyph], "den": list[Glyph]}
    representing  num_0 / (den_0 + num_1 / (den_1 + ... + num_k / den_k)).
    The LAST level's denominator is the tail (no further nesting); every
    earlier level's denominator row is its own `den` glyphs followed by a
    MathContainer wrapping the inner fraction.  At least one level with a
    non-empty numerator and denominator is required.
    """

    name = "INSERT_CONTINUED_FRACTION"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def _nested_container(self, doc, structure):
        return _document_math_carrier(doc, structure)

    def execute(self, floating=False, terms=None, brackets=None,
                bracket_exponent=None, bracket_subscript=None):
        return _execute_math_template(self._x, 'continued_fraction', {'terms': terms, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript}, floating)


class InsertFigureCommand(Command):
    name = "INSERT_FIGURE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, figure=None):
        # `figure` is the draw_model.Figure produced by the figure editor
        # dialog (opened from the ribbon).  When dispatched without one
        # (e.g. a future keyboard path), fall back to a fresh empty figure
        # so the command always inserts a valid atom.  Local import keeps
        # the one-way dependency clean and mirrors glyph_from_dict.
        from monolith_core.draw_model import Figure
        doc = self._x.document
        if figure is None:
            figure = Figure()
        _place_atom_or_cell(self._x, _figure_atom(doc, figure), False)
        self._x.status("FIGURE: inserted")
        self._x.repaint()


def _mime_has_media(md):
    """True when a QMimeData carries an image or at least one local file URL --
    the cheap predicate for whether a drag/drop is a media payload the drop
    handler should accept. Unlike :func:`_image_from_mime` it never serializes a
    rendered image, so it is safe to call on every drag-move event.
    """
    if md is None:
        return False
    if md.hasImage() or md.hasFormat(PNG_MIME) or md.hasFormat(JPEG_MIME):
        return True
    if md.hasUrls():
        for url in md.urls():
            if url.isLocalFile():
                return True
    return False


def _image_from_mime(md, name_stem="image"):
    """The image a QMimeData carries as ``(bytes, display_name)`` in a
    probe-supported format, or ``None``.

    A raw ``image/png`` or ``image/jpeg`` payload is returned verbatim, so its
    content hash is the source bytes' own; a QMimeData that carries only a
    rendered image object -- as many screenshot tools and browsers publish, and
    as a bitmap copied on Windows arrives -- is serialized losslessly to PNG.
    Other file formats (WebP, TIFF, BMP) enter through the file routes, which
    hand the probe the file's own bytes. ``name_stem`` heads the display name
    ("clipboard image" for a
    paste, "dropped image" for a drop). Shared by the clipboard accessor and the
    drop handler so both see one image extraction; the bytes it yields feed the
    Qt-free ingestion service.
    """
    if md is None:
        return None
    if md.hasFormat(PNG_MIME):
        data = bytes(md.data(PNG_MIME))
        if data:
            return (data, name_stem + ".png")
    if md.hasFormat(JPEG_MIME):
        data = bytes(md.data(JPEG_MIME))
        if data:
            return (data, name_stem + ".jpg")
    if md.hasImage():
        image = md.imageData()
        if isinstance(image, QImage) and not image.isNull():
            payload = QByteArray()
            buffer = QBuffer(payload)
            buffer.open(QBuffer.OpenModeFlag.WriteOnly)
            try:
                saved = image.save(buffer, "PNG")
            finally:
                buffer.close()
            if saved:
                data = bytes(payload)
                if data:
                    return (data, name_stem + ".png")
    return None


def _file_urls_from_mime(md):
    """The local file paths a QMimeData carries as file URLs, in order, or ``[]``
    when it has none. Non-local URLs are skipped, since only local files can be
    opened and validated. Shared by the clipboard accessor and the drop handler.
    """
    if md is None or not md.hasUrls():
        return []
    paths = []
    for url in md.urls():
        if url.isLocalFile():
            p = url.toLocalFile()
            if p:
                paths.append(p)
    return paths


# -- the release (import specification Phase 10) -------------------------------

def _import_preview_on():
    """Whether the user has opted in to the import preview -- the
    ``import_preview`` setting, read afresh so a change made in Preferences
    applies to the next import. Looked up at call time, as every reader of
    the user's Monolith folder is (``projects_dir``)."""
    from monolith_core.settings import load_settings
    return bool(load_settings().import_preview)


def _available_import_formats():
    """The formats offered here (``import_release`` ids): those the build
    releases to this user -- by the preview switch -- and, of the picture
    formats, only those this system has the image decoder for
    (``media_decoders``)."""
    from monolith_qt.media_decoders import deployed_media_formats
    deployed = deployed_media_formats()
    return frozenset(
        format_id for format_id in import_release.available_formats(
            preview=_import_preview_on())
        if format_id not in import_release.MEDIA_FORMATS
        or format_id in deployed)


def _format_refusal(format_id):
    """Why the format ``format_id`` (an ``import_release`` id, or None for
    a kind of format none of which is offered) is not offered here."""
    from monolith_qt.media_decoders import deployed_media_formats
    from monolith_qt.preferences import IMPORT_PREVIEW_LABEL
    if format_id is None:
        in_preview = bool(import_release.preview_formats())
    else:
        in_preview = (import_release.stage(format_id)
                      == import_release.STAGE_PREVIEW)
    if in_preview and not _import_preview_on():
        return ("it is in preview -- turn on %s in Preferences"
                % IMPORT_PREVIEW_LABEL)
    if (format_id in import_release.MEDIA_FORMATS
            and import_release.stage(format_id)
            != import_release.STAGE_WITHDRAWN
            and format_id not in deployed_media_formats()):
        return "this computer has no image decoder for this format"
    return "this build does not offer it"


def _measure(build, also=()):
    """Keep the measurement ``build()`` makes (``import_telemetry``) on this
    computer when the import it measures ran in the preview: the user has
    opted in, some format is in preview, and a format the import used is at
    the preview stage -- its own format, the formats in ``also`` (the other
    ``import_release`` formats it used: the LaTeX variants of an archive or
    compiled-pages import) and every format those read through
    (``import_release.used_formats``). A source never recognized counts
    while any format is in preview -- with none in preview, nothing is
    measured, whatever the switch was left at. ``build`` is called only
    then. A measurement is never worth an import: one that cannot be made or
    written is dropped, and nothing making it raises reaches the import it
    measures (the release gate, ``fidelity_import_release_gate.py``,
    requires every import to leave its measurement)."""
    from monolith_core.settings import config_dir
    if not import_release.preview_formats() or not _import_preview_on():
        return
    try:
        measurement = build()
        format_id = measurement["format"]
        if format_id is not None and not any(
                import_release.stage(used) == import_release.STAGE_PREVIEW
                for used in import_release.used_formats(
                    (format_id,) + tuple(also))):
            return
        import_telemetry.record_measurement(
            import_telemetry.measurements_path(config_dir()), measurement)
    except Exception:
        return


def _measure_image(outcome, result):
    """Measure one picture intake: ``outcome`` its ``IngestOutcome`` (None
    when the intake was cancelled before one), ``result`` how it ended --
    ``committed``, ``failed`` (the commit raised), ``refused`` or
    ``cancelled``."""
    def build():
        format_id = None
        source_bytes = None
        category = None
        if outcome is not None and outcome.ok:
            format_id = import_release.media_format(
                outcome.asset.source_format)
            source_bytes = outcome.asset.byte_length
        elif outcome is not None:
            category = outcome.category
            if category == media_ingest.INGEST_NOT_RELEASED and \
                    outcome.detail in import_release.MEDIA_FORMATS:
                format_id = outcome.detail
        return import_telemetry.image_measurement(
            format_id=format_id, outcome=result, source_bytes=source_bytes,
            category=category)
    _measure(build)


def _ingest_failure_reason(outcome):
    """The human-readable reason for a rejected ``media_ingest.ingest_image``
    outcome, WITHOUT any route prefix -- the single source of the category ->
    wording mapping shared by the single- and multi-file media-import funnels, so
    the two can never drift. ``INGEST_LIMIT`` carries the service's own detail
    verbatim (already a complete clause); the other categories prepend a fixed
    phrase.
    """
    cat = outcome.category
    if cat == media_ingest.INGEST_LIMIT:
        return outcome.detail
    if cat == media_ingest.INGEST_TOO_LARGE:
        return "file too large -- %s" % outcome.detail
    if cat == media_ingest.INGEST_INVALID:
        return "unsupported or invalid image -- %s" % outcome.detail
    if cat == media_ingest.INGEST_CANCELLED:
        return "cancelled"
    if cat == media_ingest.INGEST_NOT_RELEASED:
        format_id = (outcome.detail if outcome.detail
                     in import_release.MEDIA_FORMATS else None)
        return "%s is not offered -- %s" % (
            import_release.MEDIA_FORMAT_NAMES.get(format_id,
                                                  "this image format"),
            _format_refusal(format_id))
    return "cannot read file -- %s" % outcome.detail


def _pick_image_file(ctx, title, fail_prefix):
    """Show the native image file picker -- the single supported-format filter
    every route that acquires a file shares -- and return the chosen path, or
    ``None`` when the user cancels or the dialog fails. ``title`` is the dialog
    caption; ``fail_prefix`` heads the cancel/failure status line. Shared by the
    Insert route and the source-replacement route so the format filter lives in
    one place and no route can offer a divergent one. The filter offers
    exactly the picture formats offered here (:func:`_available_import_formats`,
    by their ``import_release`` extensions); when none is, no picker opens and
    the status line says why.
    """
    extensions = import_release.media_extensions(_available_import_formats())
    if not extensions:
        ctx.status("%s: no image format is offered -- %s"
                   % (fail_prefix, _format_refusal(None)))
        return None
    parent = ctx.parent_window()
    try:
        path, _ = QFileDialog.getOpenFileName(
            parent, title, "",
            "Images (%s)" % " ".join("*" + ext for ext in extensions))
    except Exception as ex:
        ctx.status("%s: file dialog failed -- %s" % (fail_prefix, ex))
        return None
    if not path:
        ctx.status("%s: cancelled" % fail_prefix)
        return None
    return path


class _IntakeWorker(QThread):
    """Runs one media intake -- probing, validating and staging bytes through
    ``monolith_core.media_ingest`` -- on a worker thread, so a large file, a slow
    disk, a network share or a cloud file that downloads on open never freezes
    the window. The work is Qt-free core code that touches no widget; it reports
    through the queued ``progress`` signal, as ``(done, total, label)``, and
    hands its result back via ``done`` (or an exception via ``failed``). It is
    given ``cancel`` -- a ``threading.Event`` -- whose ``is_set`` the ingestion
    consults before every read. run() returns when the work does, so the thread
    needs no event loop of its own; a plain wait() joins it. The same shape as
    ``_DocumentLoadWorker``, which runs Open.
    """

    progress = Signal(object, object, object)   # (done, total, label)
    done = Signal(object)
    failed = Signal(object)

    def __init__(self, work, cancel):
        super().__init__()
        self._work = work
        self._cancel = cancel

    def run(self):
        try:
            result = self._work(self._report, self._cancel.is_set)
        except BaseException as ex:
            self.failed.emit(ex)
            return
        self.done.emit(result)

    def _report(self, done, total, label=None):
        self.progress.emit(done, total, label)


# The two non-result returns of _run_intake: the user (or shutdown) cancelled,
# or another import was already running. The status line is already set.
_INTAKE_CANCELLED = object()
_INTAKE_BUSY = object()
# How long an intake runs before its progress dialog is shown: the import
# specification's interaction budget, "progress UI visible by 250 ms for
# ongoing work" (Phase 9). Work that ends sooner never flashes a dialog.
INTAKE_PROGRESS_DELAY_MS = 250


def _run_intake(ctx, title, work):
    """Run ``work(report, cancelled)`` -- the probing/validating/staging part of
    a media import -- on an :class:`_IntakeWorker`, and return its result once
    it has finished, the one intake runner every media route uses.

    A local event loop keeps the window painting while the worker runs, so this
    returns only when the work is done and the calling command keeps its
    synchronous contract -- the construction
    ``OpenDocCommand._load_with_progress`` proved. A progress dialog titled
    ``title`` appears once the import has run for
    :data:`INTAKE_PROGRESS_DELAY_MS`, so work that ends sooner never flashes
    one; unlike Open's it has a working Cancel,
    which stops the work inside its next read. The
    document is mutated only by the caller, on the GUI thread, after this
    returns.

    Returns the work's result; or :data:`_INTAKE_CANCELLED` (status
    ``"<title>: cancelled"``) when the user cancelled, shutdown cancelled, or
    the document was replaced while the import ran -- a result is then never
    committed; or :data:`_INTAKE_BUSY` (status set) when another import is still
    running. An unexpected exception from the work is re-raised here.

    New, Open and a version restore replace the document IN PLACE
    (``Document.replace_state_from`` / ``restore_state_from``: the object
    survives, so its identity never signals the swap); each announces it with
    ``("document_loaded", ...)`` on the document's ``draft_buffer``. The
    runner listens for that event while the work runs, and it cancels the
    work at once: what was read for the document that was left is never
    committed into the one that replaced it.

    The intake itself is :class:`_IntakeRun` (started by :func:`_start_intake`,
    the runner's asynchronous core, which a bulk paste waits on without a
    local loop); this is its synchronous form: the local event loop runs
    until the intake finishes.
    """
    loop = QEventLoop()
    run = _start_intake(ctx, title, work, lambda _run: loop.quit())
    if run is _INTAKE_BUSY:
        return _INTAKE_BUSY
    if not run.finished:
        loop.exec()
    return run.result()


class _IntakeRun:
    """One media intake running on its :class:`_IntakeWorker` (see
    :func:`_run_intake` for everything it does: the delayed progress dialog
    with its Cancel, the document-replacement watch, the cyclic collector off
    while the work runs, the window's close deferred until it ends).
    ``finished`` turns True on the GUI thread when the work has ended and
    everything the run set up is torn down -- the worker joined, the dialog
    gone, the import slot freed -- and ``on_finish(run)`` is then called;
    ``result()`` then gives what :func:`_run_intake` returns."""

    def __init__(self, ctx, title, work):
        self._ctx = ctx
        self._metrics_context = current_metrics_context()
        self.title = title
        self._document = ctx.document
        self._cancel = threading.Event()
        self._replaced = threading.Event()
        self._worker = _IntakeWorker(work, self._cancel)
        self._outcome = {}
        self._on_finish = None
        self._dlg = None
        self._show_timer = None
        self._collector_was_enabled = False
        self.finished = False

    def _on_document_event(self, event):
        if event and event[0] == "document_loaded":
            self._replaced.set()
            self._cancel.set()

    def start(self, on_finish):
        """Start the work; ``on_finish(run)`` is called once it has ended
        (on the GUI thread)."""
        ctx = self._ctx
        self._on_finish = on_finish
        parent = ctx.parent_window()
        dlg = QProgressDialog(parent)
        dlg.setWindowTitle(self.title)
        dlg.setLabelText(self.title)
        dlg.setCancelButtonText("Cancel")
        dlg.setRange(0, 0)
        # Neutralise Qt's own auto-show: this module shows the dialog itself,
        # via ``show_timer``. Qt's constructor arms an internal timer that
        # shows the dialog after the default 4 s minimum duration, and
        # ``setMinimumDuration`` re-arms that timer only while the bar sits at
        # its minimum -- which a fresh bar (value -1, minimum 0) never does --
        # so on its own the call left the 4 s timer running (measured): a
        # dialog still alive after 4 s, such as the page-count probe's while
        # the page chooser is open, popped up after its work had finished.
        # ``reset()`` stops that timer; the long minimum duration remains the
        # threshold ``setValue``'s own show estimate uses.
        dlg.setMinimumDuration(10_000_000)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.reset()
        dlg.hide()
        if parent is not None:
            dlg.setWindowModality(Qt.WindowModal)
        # The Cancel button emits ``canceled``; Esc rejects the dialog. Either
        # cancels the import.
        dlg.canceled.connect(self._cancel.set)
        dlg.rejected.connect(self._cancel.set)
        show_timer = QTimer()
        show_timer.setSingleShot(True)
        # A precise timer: Qt's default, a coarse one, may fire up to 5 % of
        # its interval late (measured: 264 ms for 250), past the budget.
        show_timer.setTimerType(Qt.PreciseTimer)
        show_timer.setInterval(INTAKE_PROGRESS_DELAY_MS)
        show_timer.timeout.connect(dlg.show)
        self._dlg = dlg
        self._show_timer = show_timer

        def on_progress(done, total, label):
            if label:
                dlg.setLabelText(label)
            if total and total > 0:
                if dlg.maximum() != 1000:
                    dlg.setRange(0, 1000)
                dlg.setValue(int(1000 * min(done, total) / total))

        worker = self._worker
        worker.progress.connect(on_progress)
        worker.done.connect(self._on_done)
        worker.failed.connect(self._on_failed)
        ctx._active_intake = (worker, self._cancel)
        self._document.draft_buffer.subscribe(self._on_document_event)
        # The cyclic garbage collector is off while the work runs. The work
        # builds its result -- a read document's IR and mapping, hundreds of
        # thousands of objects that all stay alive -- and that growth fires
        # the collector's full pass, on the worker's thread, which rescans
        # the whole heap for cycles that are not there while it holds the
        # interpreter lock, so the window cannot run: measured 89-277 ms gaps
        # in the event loop, each exactly one full pass, during a
        # 1000-section import. Off, nothing is lost -- reference counting
        # frees everything as it goes; only WHEN any genuinely unreachable
        # cycle is reclaimed changes, and the collector resumes when the work
        # ends, where the window's own thread is busy committing the result
        # anyway (as ``page_view``'s bulk pagination scopes it off). Restored
        # to its prior state, so a caller that had already turned it off is
        # never silently turned back on.
        self._collector_was_enabled = gc.isenabled()
        gc.disable()
        try:
            show_timer.start()
            worker.start()
        except BaseException:
            self._finish()
            raise

    def _on_done(self, result):
        self._outcome["result"] = result
        self._finish()

    def _on_failed(self, ex):
        self._outcome["error"] = ex
        self._finish()

    def _finish(self):
        """The work has ended: join the worker and tear down everything the
        run set up, then tell ``on_finish``."""
        if self.finished:
            return
        self.finished = True
        ctx = self._ctx
        try:
            self._worker.wait()
        finally:
            if self._collector_was_enabled:
                gc.enable()
            self._document.draft_buffer.unsubscribe(self._on_document_event)
            if self._show_timer is not None:
                self._show_timer.stop()
            if self._dlg is not None:
                self._dlg.hide()
                self._dlg.deleteLater()
            ctx._active_intake = None
            pending, ctx._after_intake = ctx._after_intake, []
            for callback in pending:
                QTimer.singleShot(
                    0, bind_metrics_context(
                        callback, context=self._metrics_context))
        if self._on_finish is not None:
            # The finished work is about to be committed at the caret,
            # outside any command or user input: the caret's region is made
            # exact first (nothing when it already is), as the readiness
            # gate makes it for a command that edits there -- the rest of an
            # edit's ripple is left to the pump.
            def settle_and_finish():
                ctx.settle_for(ACTIVE_REGION_EXACT, "import commit")
                self._on_finish(self)

            run_with_metrics_context(
                self._metrics_context, settle_and_finish)

    def cancel(self):
        """Ask the work to stop inside its next read."""
        self._cancel.set()

    def result(self):
        """What :func:`_run_intake` returns for the finished run: the work's
        result; :data:`_INTAKE_CANCELLED` (status set) when it was
        cancelled or its document replaced; the work's exception
        re-raised."""
        ctx = self._ctx
        error = self._outcome.get("error")
        if (self._cancel.is_set()
                or isinstance(error, (media_ingest.IngestCancelled,
                                      latex_project.IntakeCancelled))
                or self._replaced.is_set()
                or ctx.document is not self._document):
            ctx.status("%s: cancelled" % self.title)
            return _INTAKE_CANCELLED
        if error is not None:
            raise error
        return self._outcome["result"]


def _start_intake(ctx, title, work, on_finish):
    """Start ``work(report, cancelled)`` on its worker (:class:`_IntakeRun`)
    and return the run at once -- :func:`_run_intake`'s asynchronous core:
    ``on_finish(run)`` is called on the GUI thread once the work has ended,
    and ``run.result()`` then gives what :func:`_run_intake` returns.  Returns
    :data:`_INTAKE_BUSY` (status set) when another import is still running."""
    if ctx._active_intake is not None:
        ctx.status("%s: another import is still in progress" % title)
        return _INTAKE_BUSY
    run = _IntakeRun(ctx, title, work)
    run.start(on_finish)
    return run


def _ingest_one(ctx, open_stream, display_name, *, fail_prefix,
                source_page=1):
    """Validate and stage one image through the Qt-free ingestion service, or
    report the rejection. Returns the successful ``IngestOutcome`` (carrying the
    staged ``ImageObject`` and ``MediaAsset``), or ``None`` when the image is
    rejected -- in which case the reason is already on the status line and the
    document is untouched. The printable width used to proportionally fit an
    oversized image is a read-only page measurement taken here, guarded so an
    unavailable metric simply skips the fit; it is computed before intake and is
    independent of it. Shared by every single-image route (insert, paste, drop,
    source replacement) so the validated intake lives in exactly one place and no
    route can reach an alternate, less-validated path. Only the picture formats
    offered here are accepted (:func:`_available_import_formats`); a refused or
    cancelled intake is measured here (:func:`_measure_image`), a committed one
    by the caller once its commit has run.
    """
    doc = ctx.document
    try:
        printable_w_pt, _printable_h_pt = doc.printable_dims_pt()
    except Exception:
        printable_w_pt = None
    repository = ctx.asset_repository
    formats = _available_import_formats()

    def work(report, cancelled):
        return media_ingest.ingest_image(
            open_stream,
            repository,
            max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_asset_bytes,
            printable_width_pt=printable_w_pt,
            display_name=display_name,
            page=source_page,
            progress=report,
            cancelled=cancelled,
            formats=formats)
    outcome = _run_intake(ctx, fail_prefix, work)
    if outcome is _INTAKE_CANCELLED:
        _measure_image(None, "cancelled")
        return None
    if outcome is _INTAKE_BUSY:
        return None
    if not outcome.ok:
        _measure_image(outcome, "cancelled"
                       if outcome.category == media_ingest.INGEST_CANCELLED
                       else "refused")
        ctx.status("%s: %s" % (fail_prefix, _ingest_failure_reason(outcome)))
        return None
    return outcome


def _commit_media_import(ctx, open_stream, display_name, *,
                         fail_prefix, success_template, position=None,
                         page_idx=None, source_page=1):
    """The one canonical Qt media-import path for a SINGLE image route.

    Given a stream factory over the source bytes, a display name, and the route's
    status wording, this validates and stages the image through the Qt-free
    :func:`monolith_core.media_ingest.ingest_image` service, then commits the
    result as one atomic, undoable float insert through
    ``Document.apply_media_float_insert``. Byte acquisition (a file dialog, the
    clipboard, a drop) and this shared commit are the only Qt-side concerns; the
    validated intake itself lives in core, so no route reaches an alternate,
    less-validated path -- the Phase 3 contract. ``open_stream`` is a zero-argument
    callable returning a fresh readable binary stream at position zero (a file
    handle for the Insert route, a ``BytesIO`` for a clipboard payload).
    ``fail_prefix`` heads every rejection line ("Insert image", "Paste image");
    ``success_template`` is a ``%s`` format applied to ``display_name`` on success.

    On any rejection the document is left untouched and the reason is shown on the
    status line; on a commit failure the transaction rolls itself back and the
    failure is reported. This produces side effects only -- one status message and,
    on success, one document transaction and one repaint -- which is the caller's
    observable contract (one notification, one dirty transition, one Undo record).
    A multi-file route uses :func:`_commit_media_imports` instead.
    """
    outcome = _ingest_one(ctx, open_stream, display_name,
                          fail_prefix=fail_prefix, source_page=source_page)
    if outcome is None:
        return
    # Commit atomically: the manifest registration and the float insert are one
    # undoable transaction that rolls itself back on any failure.
    try:
        ctx.document.apply_media_float_insert(
            outcome.image, outcome.asset,
            page_idx=page_idx, position=position)
    except Exception as ex:
        _measure_image(outcome, "failed")
        ctx.status("%s: insert failed -- %s" % (fail_prefix, ex))
        return
    _measure_image(outcome, "committed")
    ctx.status(success_template % display_name
               + _page_note(outcome.asset, source_page))
    ctx.repaint()


def _page_note(asset, page=1):
    """`` -- page P of N`` for an image imported from a multi-page file (a TIFF
    or a PDF), else the empty string -- so the status line says plainly which
    single page arrived."""
    pages = getattr(asset, "page_count", None)
    if pages is not None and pages > 1:
        return " -- page %d of %d" % (page, pages)
    return ""


def _stage_and_choose_page(ctx, open_stream, title):
    """Stage the file ``open_stream`` opens ONCE and settle which page to
    import. Returns ``(page, source)`` -- ``source`` the
    ``media_ingest.StagedSource`` every later step reads, so the source is read
    a single time, or None when staging could not complete and the import
    should read the file itself (its intake then reports the failure exactly
    as before) -- or None when the user cancels, which cancels the operation.
    A single-page file imports page 1; a multi-page file (a TIFF, a PDF) shows
    the page preview dialog (``media_page_dialog``). The caller closes a
    returned ``source`` once its import has run."""
    holder = []

    def work(report, cancelled):
        source = media_ingest.stage_source(
            open_stream,
            max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_asset_bytes,
            cancelled=cancelled)
        holder.append(source)
        return source.page_count(cancelled)

    try:
        pages = _run_intake(ctx, title, work)
    except (ValueError, OSError):
        for source in holder:
            source.close()
        return (1, None)
    if pages is _INTAKE_CANCELLED or pages is _INTAKE_BUSY:
        for source in holder:
            source.close()
        return None
    source = holder[0]
    if not pages or pages <= 1:
        return (1, source)
    from monolith_qt.media_page_dialog import choose_source_page
    page = choose_source_page(ctx.parent_window(), title, source, pages)
    if page is None:
        source.close()
        ctx.status("%s: cancelled" % title)
        return None
    return (int(page), source)


def _commit_media_imports(ctx, sources, *,
                          fail_prefix, success_single, success_plural,
                          position=None, page_idx=None):
    """The canonical Qt media-import path for a MULTI-file route (file-list paste,
    multi-file drop): the batch sibling of :func:`_commit_media_import`.

    ``sources`` is an ordered iterable of ``(open_stream, display_name)`` pairs,
    one per file, where ``open_stream`` is a zero-argument callable returning a
    fresh readable binary stream at position zero. Every source is validated and
    staged through the same Qt-free ``media_ingest.ingest_image`` service the
    single-file path uses -- so no route reaches a less-validated intake -- and the
    whole set is committed as ONE atomic, undoable transaction through
    ``Document.apply_media_floats_insert``.

    All-or-nothing (the section 2.1 transaction contract): every file is validated
    BEFORE any document mutation, so if any file is rejected the document is left
    untouched and the first rejection is reported, naming the offending file. Only
    when every file validates are they all committed together, as one compound
    edit removed by a single Undo. Side effects only: one status message and, on
    success, one document transaction and one repaint -- one notification, one
    dirty transition, one Undo record for the whole paste. ``fail_prefix`` heads
    every rejection line; ``success_single`` is a ``%s`` template used when exactly
    one file is committed, ``success_plural`` a ``%d`` template for the count when
    more than one.
    """
    doc = ctx.document
    try:
        printable_w_pt, _printable_h_pt = doc.printable_dims_pt()
    except Exception:
        printable_w_pt = None
    repository = ctx.asset_repository
    sources = list(sources)
    formats = _available_import_formats()

    def work(report, cancelled):
        # In order, stopping at the first rejection -- which is reported.
        outcomes = []
        for index, (open_stream, display_name) in enumerate(sources):
            label = "%s %d of %d: %s" % (fail_prefix, index + 1, len(sources),
                                         display_name)
            report(0, 0, label)
            outcome = media_ingest.ingest_image(
                open_stream,
                repository,
                max_bytes=DEFAULT_DOCUMENT_RESOURCE_POLICY.max_asset_bytes,
                printable_width_pt=printable_w_pt,
                display_name=display_name,
                progress=lambda done, total, label=label: report(
                    done, total, label),
                cancelled=cancelled,
                formats=formats)
            outcomes.append(outcome)
            if not outcome.ok:
                break
        return outcomes
    outcomes = _run_intake(ctx, fail_prefix, work)
    if outcomes is _INTAKE_CANCELLED:
        _measure_image(None, "cancelled")
        return
    if outcomes is _INTAKE_BUSY:
        return
    pairs = []
    names = []
    for (_open_stream, display_name), outcome in zip(sources, outcomes):
        if not outcome.ok:
            _measure_image(outcome, "cancelled"
                           if outcome.category == media_ingest.INGEST_CANCELLED
                           else "refused")
            ctx.status("%s: %s: %s"
                       % (fail_prefix, display_name,
                          _ingest_failure_reason(outcome)))
            return
        pairs.append((outcome.image, outcome.asset))
        names.append(display_name)
    if not pairs:
        return
    try:
        indices = doc.apply_media_floats_insert(pairs, page_idx=page_idx,
                                                position=position)
    except Exception as ex:
        for outcome in outcomes:
            _measure_image(outcome, "failed")
        ctx.status("%s: insert failed -- %s" % (fail_prefix, ex))
        return
    for outcome in outcomes:
        _measure_image(outcome, "committed")
    if len(indices) == 1:
        ctx.status(success_single % names[0])
    else:
        ctx.status(success_plural % len(indices))
    ctx.repaint()


def _commit_media_source_replace(ctx, open_stream, display_name, page_idx, pos, *,
                                 fail_prefix, success_template, source_page=1,
                                 glyph_idx=None):
    """The one canonical Qt path for the source-replacement route: validate and
    stage the replacement image through the shared :func:`_ingest_one`, then commit
    it as one atomic, undoable swap of the placed image -- the media float at
    ``(page_idx, pos)``, or with ``pos`` None the inline image at glyph
    ``glyph_idx`` of page ``page_idx`` -- through
    ``Document.apply_media_source_replace`` -- the same validated intake
    every other route uses, so replacement creates no alternate path. ``open_stream``
    is a zero-argument callable returning a fresh readable binary stream at position
    zero. On rejection the document is left untouched and the reason is shown; on a
    commit failure (including a non-media or out-of-range target) the transaction
    rolls itself back and the failure is reported. Produces side effects only -- one
    status message and, on success, one document transaction and one repaint.
    """
    outcome = _ingest_one(ctx, open_stream, display_name,
                          fail_prefix=fail_prefix, source_page=source_page)
    if outcome is None:
        return
    try:
        ctx.document.apply_media_source_replace(
            page_idx, pos, outcome.image, outcome.asset, glyph_idx=glyph_idx)
    except Exception as ex:
        _measure_image(outcome, "failed")
        ctx.status("%s: replace failed -- %s" % (fail_prefix, ex))
        return
    _measure_image(outcome, "committed")
    ctx.status(success_template % display_name
               + _page_note(outcome.asset, source_page))
    ctx.repaint()


class InsertMediaCommand(Command):
    """Insert an image from a file as a floating MediaContainer.

    The Insert action is one caller of the canonical media-import path
    (:func:`_commit_media_import`): it picks a file and hands that path a stream
    factory over the file plus the Insert wording. The shared path validates and
    stages through the Qt-free ingestion service and, on success, commits the
    staged ``MediaAsset`` + ``ImageObject`` as one atomic, undoable float insert
    that registers the asset in the document's manifest. The service stages the
    file once and probes exactly those staged bytes in the supervised import
    worker, so a probe can never describe different bytes than the ones stored;
    every rejection is reported on the status line and leaves the document
    untouched. Only byte acquisition (the file dialog) is
    route-specific; the validated intake and commit are the shared path every
    route uses, so no route can create an alternate, less-validated one.
    """
    name = "INSERT_MEDIA"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, path=None, page=None):
        if path is None:
            path = _pick_image_file(self._x, "Insert Image", "Insert image")
            if path is None:
                return
        def open_stream():
            return media_ingest.open_image_source(path)
        name = os.path.basename(path)
        source = None
        if page is None:
            chosen = _stage_and_choose_page(self._x, open_stream,
                                            "Insert image")
            if chosen is None:
                return
            page, source = chosen
        try:
            _commit_media_import(
                self._x, source.open if source is not None else open_stream,
                name, fail_prefix="Insert image",
                success_template="Image inserted: %s", source_page=page)
        finally:
            if source is not None:
                source.close()


def _pick_document_file(ctx, formats):
    """Show the native file picker filtered to exactly the files the import
    adapters among ``formats`` (the document formats offered here) read
    (``import_registry.supported_extensions``) and return the chosen path, or
    None when the user cancels or the dialog fails. The filter is a
    convenience: the import recognizes the format by content."""
    patterns = " ".join("*" + ext
                        for ext in import_registry.supported_extensions(
                            formats))
    parent = ctx.parent_window()
    try:
        path, _ = QFileDialog.getOpenFileName(
            parent, "Import Document", "",
            "Importable documents (%s)" % patterns)
    except Exception as ex:
        ctx.status("Import document: file dialog failed -- %s" % ex)
        return None
    if not path:
        ctx.status("Import document: cancelled")
        return None
    return path


def _import_summary(report):
    """The status line after a committed import: the element count and each
    disposition that occurred."""
    from monolith_qt.import_preview_dialog import DISPOSITION_TEXT
    parts = ["%d %s" % (report.disposition_counts[d],
                        DISPOSITION_TEXT[d][0].lower())
             for d in DISPOSITIONS if report.disposition_counts[d]]
    return "%d element(s)%s" % (report.element_count,
                               (" (%s)" % ", ".join(parts)) if parts else "")


# The worker module that draws a PDF page for text recognition: drawing
# needs Qt, so the Qt layer names it to the core's pipeline, which never
# imports it (``import_pipeline.recognize_page``).
_PAGE_RENDER_MODULE = "monolith_qt.page_render_worker"


def _installed_ocr_languages():
    """The languages the OCR engine has installed (``ocr_engine``), or None
    when there is no engine: asked of the engine, so called off the GUI
    thread."""
    if not ocr_engine.available():
        return None
    return ocr_engine.installed_languages() or None


def _prepare_document_import(path, *, name, max_bytes, repository, cancelled,
                             report, formats, build_numbers=None,
                             build_pages=None, stage=None):
    """Pipeline steps 1-8 for a document import, off the GUI thread: the
    staged, parsed and mapped
    :class:`~monolith_core.import_pipeline.PreparedImport` for the source at
    ``path``. The single call site both Import Document and the editable half
    of Import LaTeX prepare through, so a source is staged and parsed
    identically whichever command reads it. ``build_numbers`` (optional, the
    editable half of Import LaTeX) is the reference build's printed numbers
    (A8), and ``build_pages`` the pages its labels stand on, passed into the
    parse; ``stage`` (optional, the editable half of
    Import LaTeX) is told each pipeline step as it begins, to name it on the
    progress dialog (A11). Import Document passes neither."""
    return import_pipeline.prepare_import(
        lambda: media_ingest.open_image_source(path), filename=name,
        max_bytes=max_bytes, repository=repository, cancelled=cancelled,
        render_module=_PAGE_RENDER_MODULE, progress=report, formats=formats,
        build_numbers=build_numbers, build_pages=build_pages, stage=stage)


class ImportDocumentCommand(Command):
    """Import a document through the import pipeline (import specification
    steps 1-11): pick the file, prepare the import off the GUI thread (staged
    once, recognized and parsed in the supervised worker, validated and mapped
    -- ``import_pipeline.prepare_import``; a PDF read by OCR has its pages
    drawn and their text recognized first, page by page on the progress
    dialog) with the shared progress dialog and its Cancel, show the preview
    and report (``import_preview_dialog``), and commit in the chosen mode as
    one transaction (``import_pipeline.commit_prepared``):

    * a NEW PROJECT (the default): committed into a fresh document, which then
      replaces the current one through the same in-place swap New and Open use
      -- unsaved work is guarded with Save / Discard / Cancel first -- and is
      marked unsaved, since its content exists nowhere on disk yet; its undo
      history starts clean, as an opened project's does;
    * INSERT: one undoable insertion at the text cursor of the current
      document.

    When the preview's choice of view of the tracked changes differs from
    the one it shows, the document is read again under it
    (``import_pipeline.reprepare_import``, the same staged copy, the same
    progress dialog and Cancel) and previewed anew, the mode kept; a
    cancelled re-read returns to the preview it came from. For a file that
    can be read by OCR, the preview offers the languages the OCR engine has
    installed, asked once, off the GUI thread.

    A failure at any stage shows why (``show_import_failure``) and changes
    nothing. The staged copy of the source is released on every path.
    ``path`` and ``mode`` (``"new_project"`` / ``"insert"``) skip the picker
    and the preview, for callers that already know them.

    Only the document formats offered here are read
    (:func:`_available_import_formats`): the picker offers no other, and a
    source of any other format is refused once recognized
    (``import.probe.not_released``). Every import is measured
    (:func:`_measure`) -- committed, declined at the preview, cancelled,
    refused or failed."""

    name = "IMPORT_DOCUMENT"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, path=None, mode=None, display_name=None, dependency=(),
                build=None, also_attach_path=None, also_attach_name=None,
                prepared=None, fidelity=None, release_formats=()):
        from monolith_qt.import_preview_dialog import show_import_failure
        ctx = self._x
        max_bytes = DEFAULT_DOCUMENT_RESOURCE_POLICY.max_asset_bytes

        # ``release_formats`` (``import_release`` ids): the formats the import
        # used when its caller knows them (Import LaTeX, whose archive and
        # compiled-pages imports are variants, ``import_release.VARIANTS``),
        # the one it is measured as first -- in place of its adapter's own --
        # then every other; empty for an import measured as its adapter's
        # format alone.
        release_formats = tuple(release_formats)

        def measure(outcome, prepared=None, report=None, failure=None):
            def build_measurement():
                format_id = None
                stage = None
                diagnostics = ()
                measured = report
                refused = False
                if failure is not None:
                    measured = failure.report
                    stage = failure.stage
                    diagnostics = failure.diagnostics
                    refusal = [d for d in failure.diagnostics
                               if d.code == "import.probe.not_released"]
                    if refusal:
                        format_id = refusal[0].param("adapter")
                        refused = True
                if measured is not None:
                    format_id = measured.adapter
                elif prepared is not None:
                    format_id = prepared.detected.adapter
                if release_formats and not refused and format_id is not None:
                    format_id = release_formats[0]
                return import_telemetry.document_measurement(
                    format_id=format_id, outcome=outcome, report=measured,
                    stage=stage, diagnostics=diagnostics)
            _measure(build_measurement, also=release_formats)

        # An import the caller already prepared (the editable half of Import
        # LaTeX, which prepared it to measure its fidelity): reuse it rather
        # than parsing the source a second time, and go straight to preview and
        # commit. It carries no second attachment.
        if prepared is not None:
            if display_name is None:
                raise ValueError("a reused import requires a display name")
            languages = (_installed_ocr_languages()
                         if "ocr_languages" in prepared.options else None)
            self._preview_and_commit(
                ctx, prepared, name=display_name, mode=mode,
                dependency=dependency, build=build, fidelity=fidelity,
                attached_source=None, attachment=None, languages=languages,
                max_bytes=max_bytes, measure=measure)
            return

        formats = frozenset(_available_import_formats()) & frozenset(
            import_release.DOCUMENT_FORMATS)
        if path is None:
            if not formats:
                ctx.status("Import document: no document format is offered "
                           "-- %s" % _format_refusal(None))
                return
            path = _pick_document_file(ctx, formats)
            if path is None:
                return
        name = display_name or os.path.basename(path)
        attach_name = also_attach_name or (
            os.path.basename(also_attach_path)
            if also_attach_path is not None else None)
        prepared_holder = []
        languages_holder = []
        attachment_holder = []

        repository = ctx.asset_repository

        def work(report, cancelled):
            prepared = _prepare_document_import(
                path, name=name, max_bytes=max_bytes, repository=repository,
                cancelled=cancelled, report=report, formats=formats)
            prepared_holder.append(prepared)
            if "ocr_languages" in prepared.options:
                languages_holder.append(_installed_ocr_languages())
            # A second source to preserve alongside this import (A7 "Pages as
            # compiled": the LaTeX project kept beside its compiled PDF). It is
            # staged -- never parsed -- in the same off-GUI-thread step, so its
            # bytes are ready to commit in the import's one atom.
            if also_attach_path is not None:
                attachment = import_pipeline.prepare_attachment(
                    lambda: media_ingest.open_image_source(also_attach_path),
                    filename=attach_name, max_bytes=max_bytes,
                    cancelled=cancelled)
                attachment_holder.append(attachment)
            return prepared

        try:
            result = _run_intake(ctx, "Import document", work)
        except import_pipeline.ImportCancelled:
            measure("cancelled")
            ctx.status("Import document: cancelled")
            return
        except import_pipeline.ImportFailed as failure:
            refused = any(d.code == "import.probe.not_released"
                          for d in failure.diagnostics)
            measure("refused" if refused else "failed", failure=failure)
            ctx.status("Import document: %s could not be imported" % name)
            show_import_failure(ctx.parent_window(), filename=name,
                                stage=failure.stage,
                                diagnostics=failure.diagnostics)
            return
        if result is _INTAKE_CANCELLED or result is _INTAKE_BUSY:
            if result is _INTAKE_CANCELLED:
                measure("cancelled", prepared=prepared_holder[-1]
                        if prepared_holder else None)
            for prepared in prepared_holder:
                prepared.close()
            for attachment in attachment_holder:
                attachment.close()
            return
        prepared = result
        attachment = attachment_holder[0] if attachment_holder else None
        self._preview_and_commit(
            ctx, prepared, name=name, mode=mode, dependency=dependency,
            build=build, fidelity=fidelity, attached_source=attach_name,
            attachment=attachment,
            languages=languages_holder[0] if languages_holder else None,
            max_bytes=max_bytes, measure=measure)

    def _preview_and_commit(self, ctx, prepared, *, name, mode, dependency,
                            build, fidelity, attached_source, attachment,
                            languages, max_bytes, measure):
        """Preview an already-prepared import (unless ``mode`` fixes the
        choice) and commit it as one undoable transaction: telemetry through
        ``measure``, failures shown, ``prepared`` and any ``attachment`` always
        closed. The one preview-and-commit path, shared by Import Document's
        own flow and the editable half of Import LaTeX (which reuses the import
        it prepared to measure fidelity), so both preview and commit
        identically. ``fidelity`` (a ``monolith_core.import_fidelity``
        FidelityResult, or None) is shown in the preview as how complete the
        editable conversion is; it never changes what is imported."""
        from monolith_qt.import_preview_dialog import (
            MODE_INSERT, MODE_NEW_PROJECT, preview_import, show_import_failure)
        # Whether a bulk session took the import over (_begin_bulk_insert):
        # it then owns ``prepared`` and ``attachment`` and closes them.
        handed_off = False
        try:
            if mode is None:
                chosen_mode = None
                while True:
                    choice = preview_import(
                        ctx.parent_window(), filename=name,
                        report=prepared.report, options=prepared.options,
                        mode=chosen_mode,
                        source_pages=prepared.delta.source_pages,
                        page_sizes=self._source_page_sizes(prepared),
                        ocr_languages=languages,
                        dependency=dependency, build=build,
                        attached_source=attached_source, fidelity=fidelity)
                    if choice is None:
                        measure("declined", report=prepared.report)
                        ctx.status("Import document: cancelled")
                        return
                    chosen_mode, options = choice
                    if options == prepared.options:
                        break
                    reread = self._reread(prepared, options, max_bytes)
                    if reread is _INTAKE_CANCELLED:
                        measure("cancelled", prepared=prepared)
                        return
                    if reread is not None:
                        prepared = reread
                mode = chosen_mode
            if mode == MODE_INSERT:
                if self._begin_bulk_insert(ctx, prepared, name=name,
                                           max_bytes=max_bytes,
                                           attachment=attachment,
                                           measure=measure):
                    handed_off = True
                    return
                record = import_pipeline.commit_prepared(
                    ctx.document, prepared, repository=ctx.asset_repository,
                    max_bytes=max_bytes, mode=MODE_INSERT,
                    attachment=attachment)
                measure("committed", report=record.report)
                ctx.status("Imported %s into this document: %s"
                           % (name, _import_summary(record.report)))
            elif mode == MODE_NEW_PROJECT:
                record = self._commit_new_project(prepared, name, max_bytes,
                                                  attachment=attachment)
                if record is not None:
                    measure("committed", report=record.report)
                else:
                    measure("declined", report=prepared.report)
            else:
                raise ValueError("unknown import mode %r" % (mode,))
            ctx.repaint()
        except import_pipeline.ImportFailed as failure:
            measure("failed", prepared=prepared, failure=failure)
            ctx.status("Import document: %s could not be imported" % name)
            show_import_failure(ctx.parent_window(), filename=name,
                                stage=failure.stage,
                                diagnostics=failure.diagnostics)
        finally:
            if not handed_off:
                prepared.close()
                if attachment is not None:
                    attachment.close()


    def _begin_bulk_insert(self, ctx, prepared, *, name, max_bytes,
                           attachment, measure):
        """Insert a large glyph-run import the way a bulk paste goes in
        (monolith_core.bulk_paste): its run cut into provisional pages a
        slice at a time by a session the window's pump drives, then committed
        -- its record, its preserved source and the run -- as the one
        undoable transaction ``import_pipeline.commit_prepared`` commits,
        with the run installed as provisional pages at the caret
        (``provisional_run``), which the pump then paginates.  The import
        keeps its own keys (no equation key is reminted, as the synchronous
        insert remints none).  Returns True when the session took the import
        over -- it then owns ``prepared`` and ``attachment`` and closes them
        when it ends, measures and reports the outcome -- or False for an
        import the synchronous route commits: no pump (headless), source
        pages, or a run below BULK_PASTE_GLYPH_THRESHOLD."""
        from monolith_qt.import_preview_dialog import (
            MODE_INSERT, show_import_failure)
        pump = getattr(ctx, "bulk_pump", None)
        delta = prepared.delta
        if (pump is None or delta.source_pages
                or len(delta.glyphs) < BULK_PASTE_GLYPH_THRESHOLD):
            return False
        document = ctx.document
        closed = []

        def commit(run, payload):
            record = import_pipeline.commit_prepared(
                document, prepared, repository=ctx.asset_repository,
                max_bytes=max_bytes, mode=MODE_INSERT, attachment=attachment,
                provisional_run=run)
            measure("committed", report=record.report)
            ctx.status("Imported %s into this document: %s"
                       % (name, _import_summary(record.report)))
            return document.last_provisional_install

        def on_state(session):
            if not session.terminal or closed:
                return
            closed.append(True)
            failure = session.failure
            if isinstance(failure, import_pipeline.ImportFailed):
                measure("failed", prepared=prepared, failure=failure)
                ctx.status("Import document: %s could not be imported"
                           % name)
                QTimer.singleShot(0, lambda: show_import_failure(
                    ctx.parent_window(), filename=name, stage=failure.stage,
                    diagnostics=failure.diagnostics))
            prepared.close()
            if attachment is not None:
                attachment.close()

        session = BulkPasteSession(
            document, document.paste_anchor(),
            glyph_list_source(delta.glyphs), None, label="IMPORT",
            on_state=on_state, commit=commit)
        pump.begin(session)
        ctx.status("Import document: %s -- %d glyph(s) queued"
                   % (name, len(delta.glyphs)))
        return True
    def _source_page_sizes(self, prepared):
        """The page size each mode places ``prepared``'s whole pages on, for
        the preview's placement summary: inserting, this document's; a new
        project, the standard size the pages share (the delta's page size),
        else the size a new document starts with -- the size
        ``_commit_new_project``'s fresh document then has."""
        from monolith_qt.import_preview_dialog import (
            MODE_INSERT, MODE_NEW_PROJECT)
        if not prepared.delta.source_pages:
            return {}
        new_size = prepared.delta.page_size or DEFAULT_PAGE_SIZE
        return {MODE_INSERT: tuple(self._x.document.page_size_pt()),
                MODE_NEW_PROJECT: STANDARD_PAGE_SIZES[new_size]}

    def _reread(self, prepared, options, max_bytes):
        """Read ``prepared``'s document again under ``options`` off the GUI
        thread, with the shared progress dialog: the new PreparedImport,
        which now owns the staged copy; None when the re-read was cancelled
        or could not start, ``prepared`` unchanged, to preview again; or
        :data:`_INTAKE_CANCELLED` when it was cancelled after it had taken
        the staged copy over -- which is then released, and the import ends.
        A failure propagates as ``ImportFailed``, ``prepared`` unchanged."""
        ctx = self._x
        reread_holder = []

        def work(report, cancelled):
            reread = import_pipeline.reprepare_import(
                prepared, options=options, max_bytes=max_bytes,
                repository=ctx.asset_repository, cancelled=cancelled,
                progress=report)
            reread_holder.append(reread)
            return reread

        try:
            result = _run_intake(ctx, "Import document", work)
        except import_pipeline.ImportCancelled:
            ctx.status("Import document: re-read cancelled")
            return None
        if result is _INTAKE_CANCELLED or result is _INTAKE_BUSY:
            if reread_holder:
                for reread in reread_holder:
                    reread.close()
                ctx.status("Import document: cancelled")
                return _INTAKE_CANCELLED
            return None
        return result

    def _commit_new_project(self, prepared, name, max_bytes, attachment=None):
        """Commit ``prepared`` as a new project, replacing the current
        document once its unsaved work is settled; returns the import's
        record, or None when the current document is kept (an Open still
        loading, or the user cancelling at Save / Discard / Cancel).
        ``attachment`` (optional) is a second source preserved alongside the
        import in the same undoable transaction (the fresh project's single
        import atom), forwarded to ``import_pipeline.commit_prepared``."""
        ctx = self._x
        if ctx._open_in_progress:
            ctx.status("Import document: an Open is already loading a project")
            return None
        if not _confirm_leave_current(ctx, ctx.parent_window(),
                                      "Import Document"):
            ctx.status("Import document: cancelled (current document kept)")
            return None
        from monolith_qt.import_preview_dialog import MODE_NEW_PROJECT
        fresh = Document()
        # A large glyph run goes into the new project as provisional pages
        # (monolith_core.bulk_paste), which the window's pump paginates once
        # the project is in place, instead of as one page the first reflow
        # would paginate at once.  The new document replaces the current one
        # whole, as an Open does, so its run is cut here.
        run = None
        delta = prepared.delta
        if (getattr(ctx, "bulk_pump", None) is not None
                and not delta.source_pages
                and len(delta.glyphs) >= BULK_PASTE_GLYPH_THRESHOLD):
            run = drive(build_provisional_run_steps(
                [g for g in delta.glyphs if isinstance(g, Glyph)]))
        record = import_pipeline.commit_prepared(
            fresh, prepared, repository=ctx.asset_repository,
            max_bytes=max_bytes, mode=MODE_NEW_PROJECT, attachment=attachment,
            provisional_run=run)
        ctx.document.replace_state_from(fresh)
        ctx.document.mark_dirty()
        try:
            ctx._last_save_path = None
            ctx._last_known_revision = None
        except Exception:
            pass
        _set_lifecycle(ctx, "new")
        ctx.status("Imported %s as a new project: %s"
                   % (name, _import_summary(record.report)))
        return record


def _pick_any_file(ctx, title, fail_prefix):
    """The native file picker offering any file (Attach Source File attaches
    a file of any format: it is never read as a document). Returns the path,
    or None when the user cancels or the dialog fails."""
    parent = ctx.parent_window()
    try:
        path, _ = QFileDialog.getOpenFileName(parent, title, "",
                                              "All files (*)")
    except Exception as ex:
        ctx.status("%s: file dialog failed -- %s" % (fail_prefix, ex))
        return None
    if not path:
        ctx.status("%s: cancelled" % fail_prefix)
        return None
    return path



def _pick_latex_source(ctx, pick, archives):
    """The LaTeX file (``pick == "file"``) or project folder the user
    chooses, or None when they cancel or the dialog fails. The file picker
    offers project archives too when ``archives`` (their variant,
    ``import_release.LATEX_ARCHIVE``, is offered here)."""
    parent = ctx.parent_window()
    try:
        if pick == "file":
            extensions = sorted(latex_project.ROOT_EXTENSIONS)
            name = "LaTeX files"
            if archives:
                extensions += sorted(latex_project.ARCHIVE_EXTENSIONS)
                name = "LaTeX files and project archives"
            path, _ = QFileDialog.getOpenFileName(
                parent, "Import LaTeX File", "",
                "%s (%s)" % (name, " ".join("*" + extension
                                            for extension in extensions)))
        else:
            path = QFileDialog.getExistingDirectory(
                parent, "Import LaTeX Project Folder", "")
    except Exception as ex:
        ctx.status("Import LaTeX: file dialog failed -- %s" % ex)
        return None
    return path or None


# The LaTeX import's progress labels (A11), in plain words: each is shown on
# the progress dialog while the work it names runs, and only then.
LATEX_READING = "Reading project"
LATEX_STRUCTURE = "Checking document structure"
LATEX_COMPONENTS = "Checking components"
LATEX_BUILDING = "Building reference document"
LATEX_CONVERTING = "Converting editable content"
LATEX_PREPARING = "Preparing the document"
LATEX_MEASURING = "Measuring the result"
# The import pipeline's own steps (``import_pipeline.prepare_import``'s
# ``stage``) as the LaTeX import names them: reading the source is converting
# it; checking what was read, storing its pictures and mapping it into
# document content is preparing the document.
_LATEX_PIPELINE_LABELS = {"parse": LATEX_CONVERTING,
                          "validate": LATEX_PREPARING,
                          "map": LATEX_PREPARING}

# The two ways of importing a LaTeX project whose reference copy compiled
# (A7), as the question offers them: each button's text, and the object name
# that identifies it whatever its wording.
LATEX_AS_EDITABLE = "Editable document"
LATEX_AS_COMPILED = "Compiled pages"
LATEX_AS_EDITABLE_NAME = "import_as_editable"
LATEX_AS_COMPILED_NAME = "import_as_compiled"


def _labelled(label, work):
    """``work(report, cancelled)`` -- an intake's work -- with the progress
    dialog's label set to ``label`` as it begins."""
    def run(report, cancelled):
        report(0, 0, label)
        return work(report, cancelled)
    return run


class ImportLatexCommand(Command):
    """Import a LaTeX document: a single ``.tex`` file, or a project folder
    and the root file inside it. The chosen root is the import's restricted
    capability: ``latex_project`` gathers the files LaTeX reads from inside it
    into one bounded source package -- in a temporary folder this command
    owns and always removes -- and that package goes through the same import,
    preview and commit as any document (:class:`ImportDocumentCommand`).
    Offered only while LaTeX is offered (:func:`_available_import_formats`);
    a project archive only while its variant is
    (``import_release.LATEX_ARCHIVE``), and the choice of compiled pages only
    while that variant is (``import_release.LATEX_COMPILED``). An import that
    ends before the package is read -- cancelled, a folder with no root file,
    a project that cannot be gathered -- is measured here (:func:`_measure`),
    and one that is read is measured by Import Document, each under the
    formats it used: an archive's import as ``latex_archive``, one imported as
    compiled pages as ``latex_compiled``, and one offered the choice of
    compiled pages as having used ``latex_compiled`` too."""

    name = "IMPORT_LATEX"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, pick="folder", path=None, root_file=None, mode=None):
        ctx = self._x
        # What this import may offer, read once, so every step of it offers
        # the same.
        offered = _available_import_formats()
        if "latex" not in offered:
            ctx.status("Import LaTeX: LaTeX is not offered -- %s"
                       % _format_refusal("latex"))
            return
        archives = import_release.LATEX_ARCHIVE in offered

        if path is None:
            path = _pick_latex_source(ctx, pick, archives=archives)
            if path is None:
                return
        folder = os.path.isdir(path)
        # A project archive (an Overleaf-style .zip) is chosen through the same
        # LaTeX File picker; it is gathered into the same bounded package as a
        # folder, so it imports identically. A single .tex/.ltx file keeps its
        # single-file path.
        is_archive = (not folder) and path.lower().endswith(
            tuple(sorted(latex_project.ARCHIVE_EXTENSIONS)))
        if is_archive and not archives:
            ctx.status("Import LaTeX: LaTeX project archives are not offered "
                       "-- %s" % _format_refusal(import_release.LATEX_ARCHIVE))
            return
        source_format = import_release.LATEX_ARCHIVE if is_archive \
            else "latex"

        def measure(outcome, stage=None, limits=(), also=()):
            # An import that ends before Import Document reads the package
            # (which measures every import it reads); ``also`` the other
            # variants it used.
            _measure(lambda: import_telemetry.document_measurement(
                format_id=source_format, outcome=outcome, stage=stage,
                limits=limits), also=also)

        archive_root = None

        def _choose_root(found, where):
            """The root member to use from the candidates ``found``, or None
            when the user cancelled or none were found (status/measurement set,
            ``where`` names the source in the message)."""
            if not found:
                measure("refused", stage="probe")
                ctx.status("Import LaTeX: no root file in %s" % where)
                QMessageBox.information(
                    ctx.parent_window(), "Import LaTeX Project",
                    "No LaTeX root file -- a .tex file with a "
                    "\\documentclass line -- was found in this %s."
                    % ("archive" if is_archive else "folder"))
                return None
            if len(found) == 1:
                return found[0]
            chosen_name, chose = QInputDialog.getItem(
                ctx.parent_window(), "Import LaTeX Project",
                "Root file:", found, 0, False)
            if not chose:
                measure("cancelled")
                ctx.status("Import LaTeX: cancelled")
                return None
            return chosen_name

        if folder and root_file is None:
            selection = _run_intake(ctx, "Import LaTeX", _labelled(
                LATEX_READING, lambda report, cancelled:
                latex_project.root_selection(path, cancelled=cancelled)))
            if selection is _INTAKE_CANCELLED:
                measure("cancelled")
                return
            if selection is _INTAKE_BUSY:
                return
            auto, candidates = selection
            # A % !TEX root directive naming one root, or a single root, is
            # used without asking; otherwise the user chooses from the list,
            # directive-named and top-level files first.
            root_name = auto if auto is not None \
                else _choose_root(candidates, path)
            if root_name is None:
                return
            root_file = os.path.join(path, *root_name.split("/"))
        elif not is_archive and root_file is None:
            # A single chosen file that is a subfile -- it names its real root
            # with a % !TEX root directive -- is read as that root with its
            # folder, the directive standing in for the folder question.
            redirect = _run_intake(ctx, "Import LaTeX", _labelled(
                LATEX_READING, lambda report, cancelled:
                latex_project.redirect_root(path)))
            if redirect is _INTAKE_CANCELLED:
                measure("cancelled")
                return
            if redirect is _INTAKE_BUSY:
                return
            if redirect is not None:
                ctx.status("Import LaTeX: reading the folder of %s; its "
                           "%% !TEX root names %s"
                           % (os.path.basename(path),
                              os.path.basename(redirect)))
                folder = True
                root_file = redirect
                path = os.path.dirname(os.path.abspath(redirect))
        elif is_archive:
            try:
                found = _run_intake(ctx, "Import LaTeX", _labelled(
                    LATEX_READING, lambda report, cancelled:
                    latex_project.archive_roots(path, cancelled=cancelled)))
            except (ValueError, ImportLimitError, OSError) as ex:
                measure("failed", stage="probe",
                        limits=((ex.resource, ex.observed, ex.allowed),)
                        if isinstance(ex, ImportLimitError) else ())
                ctx.status("Import LaTeX: %s" % ex)
                QMessageBox.warning(
                    ctx.parent_window(), "Import LaTeX",
                    "The LaTeX project archive could not be read: %s" % ex)
                return
            if found is _INTAKE_CANCELLED:
                measure("cancelled")
                return
            if found is _INTAKE_BUSY:
                return
            archive_root = _choose_root(found, os.path.basename(path))
            if archive_root is None:
                return

        if is_archive:
            display_name = os.path.basename(archive_root)
        elif folder:
            display_name = os.path.basename(root_file)
        else:
            display_name = os.path.basename(path)
        workdir = tempfile.mkdtemp(prefix="monolith-latex-")
        try:
            package = os.path.join(workdir, "project.zip")
            if is_archive:
                if self._run_build(
                        ctx, measure,
                        lambda report, cancelled:
                        latex_intake.build_with_dependencies(
                            lambda admit:
                            latex_project.build_package_from_archive(
                                path, package, root_name=archive_root,
                                cancelled=cancelled, admit=admit),
                            package, cancelled=cancelled)) is None:
                    return
            else:
                if self._run_build(
                        ctx, measure,
                        lambda report, cancelled:
                        latex_intake.build_with_dependencies(
                            lambda admit: latex_project.build_package(
                                path, package,
                                root_file=root_file if folder else None,
                                cancelled=cancelled, admit=admit),
                            package, cancelled=cancelled)) is None:
                    return
                # A single picked file: if it references files beside it, ask
                # whether to read the whole folder with it rather than lose
                # them silently. Answering with the folder is exactly a folder
                # import with this file as the root.
                if not folder:
                    decision = self._offer_folder(ctx, measure, package, path)
                    if decision is None:
                        return
                    if decision:
                        folder_dir = os.path.dirname(os.path.abspath(path))
                        if self._run_build(
                                ctx, measure,
                                lambda report, cancelled:
                                latex_intake.build_with_dependencies(
                                    lambda admit: latex_project.build_package(
                                        folder_dir, package, root_file=path,
                                        cancelled=cancelled, admit=admit),
                                    package, cancelled=cancelled)) is None:
                            return
            prepared_notice = self._dependency_and_build(ctx, measure, package)
            if prepared_notice is _INTAKE_CANCELLED \
                    or prepared_notice is _INTAKE_BUSY:
                return
            dependency, build, pdf_bytes, build_numbers, build_pages = \
                prepared_notice
            # Prepare the editable import once, off the GUI thread, so how
            # complete it is (A9 fidelity) can inform the choice below, and so
            # the same prepared import is reused for the editable commit --
            # the source is never parsed twice. The reference build's printed
            # numbers (A8) are passed into that one parse, to fill the reference
            # numbers the source alone does not give.
            prepared_editable = self._prepare_editable(
                ctx, measure, package, display_name, build_numbers,
                build_pages)
            if prepared_editable is _INTAKE_CANCELLED \
                    or prepared_editable is _INTAKE_BUSY:
                return
            if prepared_editable is None:
                return  # the editable read failed or was refused (reported)
            editable, fidelity = prepared_editable
            # "Pages as compiled" (import specification A7) is offered only
            # when the reference build actually produced a PDF -- otherwise the
            # only faithful import is the editable one, so no choice is shown
            # -- and only while its variant is offered
            # (``import_release.LATEX_COMPILED``). When it is offered, A9's
            # completeness and, below the threshold, a recommendation are shown
            # on the choice; the user still chooses. An import offered the
            # choice used that variant, whichever it is answered with.
            choice = pdf_bytes is not None \
                and import_release.LATEX_COMPILED in offered
            chosen_variants = (import_release.LATEX_COMPILED,) if choice \
                else ()
            import_as = "editable"
            if choice:
                import_as = self._choose_import_as(ctx, display_name, build,
                                                   fidelity)
                if import_as is None:
                    editable.close()
                    measure("cancelled", also=chosen_variants)
                    ctx.status("Import LaTeX: cancelled")
                    return
            if import_as == "compiled":
                editable.close()
                compiled = os.path.join(workdir, "compiled.pdf")
                with open(compiled, "wb") as fh:
                    fh.write(pdf_bytes)
                compiled_name = os.path.splitext(display_name)[0] + ".pdf"
                # The compiled PDF is imported through the SAME generic command
                # (its default is fixed pages), with the LaTeX project carried
                # along as a format-neutral attached source committed in the
                # same undoable step. It is measured as compiled pages, having
                # used its source's format too.
                ImportDocumentCommand(ctx).execute(
                    path=compiled, mode=mode, display_name=compiled_name,
                    dependency=dependency, build=build,
                    also_attach_path=package, also_attach_name=display_name,
                    release_formats=chosen_variants + (source_format,))
            else:
                # The editable import already prepared above is reused (not
                # parsed again); its fidelity is shown in the preview. It is
                # measured as its source's format -- an archive's as the
                # archive variant -- having used compiled pages too when they
                # were offered.
                ImportDocumentCommand(ctx).execute(
                    prepared=editable, mode=mode, display_name=display_name,
                    dependency=dependency, build=build, fidelity=fidelity,
                    release_formats=(source_format,) + chosen_variants)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _run_build(self, ctx, measure, build):
        """Run a package build (``build(report, cancelled)``) on the intake
        thread and return its ``PackageSummary``, or None when the import
        should stop -- a failure, a file that changed while read, a
        cancellation, or a busy intake -- each already reported and measured
        here. The one place the build's outcomes are handled, so the folder,
        file, archive and read-with-folder builds share it."""
        try:
            built = _run_intake(ctx, "Import LaTeX",
                                _labelled(LATEX_READING, build))
        except latex_project.SourceChanged as ex:
            measure("failed", stage="stage")
            ctx.status("Import LaTeX: %s" % ex)
            QMessageBox.warning(
                ctx.parent_window(), "Import LaTeX",
                "The LaTeX project could not be read because a file changed "
                "while it was being read. Nothing was imported; please try "
                "the import again.")
            return None
        except (ValueError, ImportLimitError, OSError) as ex:
            measure("failed", stage="stage",
                    limits=((ex.resource, ex.observed, ex.allowed),)
                    if isinstance(ex, ImportLimitError) else ())
            ctx.status("Import LaTeX: %s" % ex)
            QMessageBox.warning(ctx.parent_window(), "Import LaTeX",
                                "The LaTeX project could not be read: %s" % ex)
            return None
        if built is _INTAKE_CANCELLED:
            measure("cancelled")
            return None
        if built is _INTAKE_BUSY:
            return None
        return built

    def _offer_folder(self, ctx, measure, package, file_path):
        """When the single chosen file ``file_path`` (already staged as the
        ``package``) references files that exist beside it, ask whether to
        read its whole folder with it. Returns True (read the folder), False
        (this file only), or None (cancelled -- nothing is imported). The
        reference scan runs in the confined worker; only names are compared
        here."""
        folder_dir = os.path.dirname(os.path.abspath(file_path))
        probe = _run_intake(
            ctx, "Import LaTeX", _labelled(
                LATEX_READING, lambda report, cancelled:
                _latex_folder_overlap(package, folder_dir, cancelled)))
        if probe is _INTAKE_CANCELLED:
            measure("cancelled")
            return None
        if probe is _INTAKE_BUSY:
            return None
        if not probe:
            return False
        box = QMessageBox(ctx.parent_window())
        box.setWindowTitle("Import LaTeX")
        box.setIcon(QMessageBox.Question)
        box.setText("This file uses %d other file%s in its folder. Read the "
                    "folder with it?" % (probe, "" if probe == 1 else "s"))
        with_folder = box.addButton("Read with its folder",
                                    QMessageBox.YesRole)
        box.addButton("This file only", QMessageBox.NoRole)
        cancel = box.addButton("Cancel", QMessageBox.RejectRole)
        box.setDefaultButton(with_folder)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is None or clicked is cancel:
            measure("cancelled")
            ctx.status("Import LaTeX: cancelled")
            return None
        return clicked is with_folder

    def _dependency_and_build(self, ctx, measure, package):
        """The TeX dependency notice and the reference build for this project,
        both computed off the GUI thread in one intake: the confined worker
        reads the components the source declares
        (``import_pipeline.source_dependency_inventory``); ``kpsewhich`` under
        the hardened environment finds which are not installed
        (``latex_dependencies``); and, when every component is present and an
        engine is available, a confined reference copy is compiled
        (``latex_build``) -- a corrected copy when the original fails and the
        whitelist proves a correction (A10), the ledger then carried in the
        evidence. Both are advisory and shown in the preview -- they
        never block the import or change what is read. Returns ``(diagnostics,
        build_evidence, pdf_bytes, build_numbers, build_pages)``
        (``build_evidence`` and
        ``pdf_bytes`` None when no build was run; ``pdf_bytes`` the validated
        reference PDF only on a succeeded build, for a "Pages as compiled"
        import; ``build_numbers`` the ``{label: number}`` the converged build's
        ``.aux`` printed, for the editable import to fill the reference numbers
        it could not know (A8), ``{}`` unless a build succeeded;
        ``build_pages`` the pages its labels stand on, for ``\\pageref``), or
        :data:`_INTAKE_CANCELLED` / :data:`_INTAKE_BUSY` when the intake
        returned no result (the build is cancellable within the budget, its
        whole process tree killed)."""
        result = _run_intake(
            ctx, "Import LaTeX",
            lambda report, cancelled: _latex_dependency_and_build(
                package, cancelled, report))
        if result is _INTAKE_CANCELLED:
            measure("cancelled")
            return result
        if result is _INTAKE_BUSY:
            return result
        return result

    def _prepare_editable(self, ctx, measure, package, display_name,
                          build_numbers, build_pages):
        """Prepare the LaTeX ``package`` as an editable document import, off
        the GUI thread, and measure how complete it is (A9) in the same
        intake, so the measure can inform the import-as choice and the same
        prepared import is reused for the editable commit. The progress dialog
        names each step as it runs (A11): converting the editable content (the
        worker's read), preparing the document (checking it, storing its
        pictures, mapping it) and measuring the result.
        ``build_numbers`` (the reference build's printed numbers, A8) is passed
        into the parse to fill the reference numbers the source alone does not
        give, and ``build_pages`` (the pages its labels stand on) for the
        pages ``\\pageref`` prints. Returns ``(PreparedImport, FidelityResult)``; None when the read
        failed or was refused (reported here); or :data:`_INTAKE_CANCELLED` /
        :data:`_INTAKE_BUSY` when the intake returned no result."""
        from monolith_qt.import_preview_dialog import show_import_failure
        formats = frozenset(_available_import_formats()) & frozenset(
            import_release.DOCUMENT_FORMATS)
        max_bytes = DEFAULT_DOCUMENT_RESOURCE_POLICY.max_asset_bytes
        holder = []

        def work(report, cancelled):
            report(0, 0, LATEX_CONVERTING)
            prepared = _prepare_document_import(
                package, name=display_name, max_bytes=max_bytes,
                repository=ctx.asset_repository, cancelled=cancelled,
                report=report, formats=formats, build_numbers=build_numbers,
                build_pages=build_pages,
                stage=lambda name: report(0, 0, _LATEX_PIPELINE_LABELS[name]))
            holder.append(prepared)
            report(0, 0, LATEX_MEASURING)
            try:
                fidelity = import_fidelity.measure(prepared.ir,
                                                   prepared.delta)
            except BaseException:
                # The staged copy is released whatever stops the measure;
                # releasing is idempotent, so the cancelled path's own close
                # of what it holds is harmless.
                prepared.close()
                raise
            return prepared, fidelity

        try:
            result = _run_intake(ctx, "Import LaTeX", work)
        except import_pipeline.ImportCancelled:
            measure("cancelled")
            ctx.status("Import LaTeX: cancelled")
            return None
        except import_pipeline.ImportFailed as failure:
            measure("failed", stage=failure.stage)
            ctx.status("Import LaTeX: %s could not be imported" % display_name)
            show_import_failure(ctx.parent_window(), filename=display_name,
                                stage=failure.stage,
                                diagnostics=failure.diagnostics)
            return None
        if result is _INTAKE_CANCELLED or result is _INTAKE_BUSY:
            for prepared in holder:
                prepared.close()
            if result is _INTAKE_CANCELLED:
                measure("cancelled")
            return result
        return result

    def _choose_import_as(self, ctx, display_name, build, fidelity):
        """Ask how to import a LaTeX project for which a reference copy
        compiled: as an editable document (the LaTeX is converted to editable
        text and math) or as compiled pages (the exact compiled PDF is placed
        as fixed pages and the LaTeX project is kept as an attached source).
        ``fidelity`` (a ``monolith_core.import_fidelity`` FidelityResult) states
        how much of the compiled document's body content the editable import
        holds; when it is assessable, it is shown, and -- below the recommend
        threshold -- compiled pages is preselected and said to be recommended.
        The user still chooses. Returns ``"editable"``, ``"compiled"`` or None
        (cancelled -- nothing is imported)."""
        pages = getattr(build, "pdf_pages", None)
        compiled_detail = ("the exact compiled PDF (%d page%s) is placed as "
                           "fixed pages, and the LaTeX project is kept as an "
                           "attached source"
                           % (pages, "" if pages == 1 else "s")) \
            if isinstance(pages, int) and pages > 0 else \
            ("the exact compiled PDF is placed as fixed pages, and the LaTeX "
             "project is kept as an attached source")
        recommend_compiled = (fidelity is not None
                              and fidelity.recommends_pages())
        completeness_line = ""
        if fidelity is not None and fidelity.assessable:
            completeness_line = (
                "\n\nThe editable conversion holds %d%% of this document's "
                "content." % fidelity.percent)
            if recommend_compiled:
                completeness_line += (" Some content could not be converted; "
                                      "importing as compiled pages is "
                                      "recommended for an exact copy.")
        box = QMessageBox(ctx.parent_window())
        box.setWindowTitle("Import LaTeX")
        box.setIcon(QMessageBox.Question)
        box.setText("How should “%s” be imported?" % display_name)
        box.setInformativeText(
            "%s: the LaTeX is converted to editable text and math.\n\n"
            "%s: %s.%s" % (LATEX_AS_EDITABLE, LATEX_AS_COMPILED,
                           compiled_detail, completeness_line))
        editable = box.addButton(LATEX_AS_EDITABLE, QMessageBox.AcceptRole)
        editable.setObjectName(LATEX_AS_EDITABLE_NAME)
        compiled = box.addButton(LATEX_AS_COMPILED, QMessageBox.AcceptRole)
        compiled.setObjectName(LATEX_AS_COMPILED_NAME)
        cancel = box.addButton("Cancel", QMessageBox.RejectRole)
        box.setDefaultButton(compiled if recommend_compiled else editable)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is compiled:
            return "compiled"
        if clicked is editable:
            return "editable"
        return None


def _latex_dependency_and_build(package_path, cancelled, report):
    """``(diagnostics, build_evidence, pdf_bytes, build_numbers,
    build_pages)`` for a staged
    LaTeX package, each step named on the progress dialog through ``report``
    as it begins (A11) -- checking components, building the reference
    document, and, after a build of the original fails, checking the
    document's structure and building the corrected copy: the confined
    worker's dependency inventory
    (``import_pipeline.source_dependency_inventory``), the missing-component
    diagnostics derived from one availability check
    (``latex_dependencies``), and -- only when every component is present and
    so a build has what it needs -- the confined reference build
    (``latex_build.run_reference_build_with_artifacts``) for the engine the
    inventory records. ``((), None, None, {})`` when the inventory could not be
    read; a build that fails, times out or finds no engine returns structured
    :class:`~monolith_core.latex_build.BuildEvidence`, no PDF and no numbers,
    never blocking the import. When the build of the original fails in a way a
    correction could address, the confined worker is asked for the corrections
    the whitelist proves from the source's structure
    (``import_pipeline.source_build_corrections``, A10), and a corrected copy
    is built; it is used only when it builds where the original did not, its
    evidence then carrying the correction ledger
    (``latex_build.run_reference_build_with_corrections``). The staged package
    is never modified: a correction is made to the build's own copy only.
    ``pdf_bytes`` is the validated reference PDF only on a succeeded build
    (else None) -- the bytes the "Pages as compiled" import places.
    ``build_numbers`` is the ``{label: number}`` mapping read from the
    converged build's ``.aux`` (``latex_build_aux.read_aux``) -- the numbers
    LaTeX actually printed, which the editable import uses to fill the reference
    numbers it could not know (A8); ``{}`` unless the build succeeded and wrote
    an ``.aux``. ``build_pages`` is the same entries' pages
    (``latex_build_aux.read_aux_pages``), which ``\\pageref`` prints. The build folder is gone by the time this returns, so the PDF
    bytes and the ``.aux`` numbers are both carried in memory (each bounded --
    the PDF by the build policy's output ceiling, the numbers by
    ``latex_build_aux.MAX_LABELS``). Runs on the intake thread; a cancellation
    propagates as ``IntakeCancelled`` and the build's process tree is killed
    first."""
    report(0, 0, LATEX_COMPONENTS)
    inventory = import_pipeline.source_dependency_inventory(
        package_path, adapter="latex", options={},
        limits=DEFAULT_IMPORT_LIMITS, cancelled=cancelled)
    if inventory is None:
        return (), None, None, {}, {}
    missing = latex_dependencies.missing_components(inventory)
    diagnostics = latex_dependencies.diagnostics_for(missing)
    build_evidence = None
    pdf_bytes = None
    build_numbers = {}
    build_pages = {}
    # A reference build is run only when every declared component is present
    # (missing is the empty tuple -- not None, meaning no distribution, nor a
    # non-empty tuple of missing names); the build itself reports an
    # unavailable engine without starting anything.
    if missing == ():
        def propose(whole_deadline):
            # Asked only after a build of the original failed: the document's
            # structure is checked, and a corrected copy built when the
            # whitelist proves an edit.
            report(0, 0, LATEX_STRUCTURE)
            corrections = import_pipeline.source_build_corrections(
                package_path, adapter="latex", options={},
                limits=DEFAULT_IMPORT_LIMITS, cancelled=cancelled,
                deadline=whole_deadline)
            if corrections:
                report(0, 0, LATEX_BUILDING)
            return corrections
        report(0, 0, LATEX_BUILDING)
        build_evidence, pdf_bytes, aux_bytes = \
            latex_build.run_reference_build_with_corrections(
                package_path, engine=inventory.engine, propose=propose,
                cancelled=cancelled)
        build_numbers = latex_build_aux.read_aux(aux_bytes)
        build_pages = latex_build_aux.read_aux_pages(aux_bytes)
    return diagnostics, build_evidence, pdf_bytes, build_numbers, build_pages


def _latex_folder_overlap(package_path, folder_dir, cancelled):
    """How many files a staged single-file LaTeX package refers to that also
    sit in ``folder_dir``, of any type (``latex_intake.folder_overlap``): the
    confined worker's reference probe matched against the files a folder
    import of that folder would take. 0 when the file references no existing
    sibling, or when the probe could not run -- the import then proceeds on
    the file alone. Runs on the intake thread; reads no file content in this
    process."""
    return latex_intake.folder_overlap(package_path, folder_dir,
                                       cancelled=cancelled)


class AttachSourceCommand(Command):
    """Attach a file to the project WITHOUT converting it -- the import
    specification's "attach original source" mode. The file, of any format,
    is staged once off the GUI thread (bounded and hashed, with the shared
    progress dialog and its Cancel; its content is never parsed) and committed
    as one undoable step: an ``attach`` record in the import ledger and the
    preserved bytes, which every save keeps with the project. Nothing is
    inserted into the document. Imported Sources lists it and saves a copy
    back. ``path`` skips the picker."""

    name = "ATTACH_SOURCE"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, path=None):
        from monolith_qt.import_preview_dialog import show_import_failure
        from monolith_qt.import_sources_dialog import format_bytes
        ctx = self._x
        if import_release.ATTACHMENT not in _available_import_formats():
            ctx.status("Attach source: attaching files is not offered -- %s"
                       % _format_refusal(import_release.ATTACHMENT))
            return
        if path is None:
            path = _pick_any_file(ctx, "Attach Source File", "Attach source")
            if path is None:
                return
        name = os.path.basename(path)
        max_bytes = DEFAULT_DOCUMENT_RESOURCE_POLICY.max_asset_bytes
        prepared_holder = []

        def work(report, cancelled):
            prepared = import_pipeline.prepare_attachment(
                lambda: media_ingest.open_image_source(path), filename=name,
                max_bytes=max_bytes, cancelled=cancelled)
            prepared_holder.append(prepared)
            return prepared

        def measure(outcome, prepared=None, failure=None):
            _measure(lambda: import_telemetry.attachment_measurement(
                outcome=outcome,
                source_bytes=prepared.source_asset.byte_length
                if prepared is not None else None,
                stage=failure.stage if failure is not None else None,
                diagnostics=failure.diagnostics
                if failure is not None else ()))

        try:
            result = _run_intake(ctx, "Attach source", work)
        except import_pipeline.ImportCancelled:
            measure("cancelled")
            ctx.status("Attach source: cancelled")
            return
        except import_pipeline.ImportFailed as failure:
            measure("failed", failure=failure)
            ctx.status("Attach source: %s could not be attached" % name)
            show_import_failure(ctx.parent_window(), filename=name,
                                stage=failure.stage,
                                diagnostics=failure.diagnostics)
            return
        if result is _INTAKE_CANCELLED or result is _INTAKE_BUSY:
            if result is _INTAKE_CANCELLED:
                measure("cancelled")
            for prepared in prepared_holder:
                prepared.close()
            return
        prepared = result
        try:
            import_pipeline.commit_attachment(
                ctx.document, prepared, repository=ctx.asset_repository,
                max_bytes=max_bytes)
            measure("committed", prepared=prepared)
            ctx.status("Attached %s (%s) to the project, unconverted; it is "
                       "kept with the project when it is saved"
                       % (name, format_bytes(
                           prepared.source_asset.byte_length)))
        except import_pipeline.ImportFailed as failure:
            measure("failed", prepared=prepared, failure=failure)
            ctx.status("Attach source: %s could not be attached" % name)
            show_import_failure(ctx.parent_window(), filename=name,
                                stage=failure.stage,
                                diagnostics=failure.diagnostics)
        finally:
            prepared.close()


class ImportedSourcesCommand(Command):
    """List the project's import ledger (``Document.imports``) -- every
    imported and attached source the project keeps -- with Save a Copy (the
    preserved original written back to disk, byte for byte), for a converted
    import View Report (its saved report,
    ``import_preview_dialog.show_import_report``), and for one that keeps a
    source map Compare with Source (what it read, outlined on the pages it
    read it from, ``source_compare_dialog.compare_with_source``). The
    preserved bytes are read verified against the recorded source either
    way (:meth:`_verified_chunks`)."""

    name = "IMPORTED_SOURCES"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        from monolith_qt.import_preview_dialog import show_import_report
        from monolith_qt.import_sources_dialog import (
            show_imported_sources, source_name)
        from monolith_qt.source_compare_dialog import compare_with_source
        ctx = self._x
        records = ctx.document.imports
        if not records:
            ctx.status("Imported sources: this project keeps none")
            return
        manifest = ctx.document.asset_manifest
        parent = ctx.parent_window()

        def save_copy(record):
            self._save_copy(record, source_name(record, manifest))

        def view_report(record):
            show_import_report(parent, filename=source_name(record, manifest),
                               report=record.report)

        def compare(record):
            compare_with_source(
                parent, filename=source_name(record, manifest),
                entries=record.source_map,
                read_source=lambda: b"".join(self._verified_chunks(record)))

        show_imported_sources(parent, records=records, manifest=manifest,
                              on_save_copy=save_copy,
                              on_view_report=view_report,
                              on_compare=compare)

    def _verified_chunks(self, record):
        """The preserved bytes of ``record``'s source, in chunks, hashed as
        they are read: after the last, ``ValueError`` when they do not hash
        to the recorded source. A consumer acts on them only once the
        iteration has ended without that error."""
        expected = record.source.hex
        digest = hashlib.sha256()
        with self._x.asset_repository.open_blob(record.source) as blob:
            while True:
                chunk = blob.read(1 << 20)
                if not chunk:
                    break
                digest.update(chunk)
                yield chunk
        if digest.hexdigest() != expected:
            raise ValueError("the stored bytes do not match the recorded "
                             "source")

    def _save_copy(self, record, filename, path=None):
        """Write the preserved bytes of ``record``'s source to ``path`` (asked
        for when None) atomically, verifying while writing that they hash to
        the recorded source -- a mismatch writes nothing."""
        ctx = self._x
        if path is None:
            try:
                path, _ = QFileDialog.getSaveFileName(
                    ctx.parent_window(), "Save a Copy of the Source", filename,
                    "All files (*)")
            except Exception as ex:
                ctx.status("Save a copy: file dialog failed -- %s" % ex)
                return None
            if not path:
                ctx.status("Save a copy: cancelled")
                return None

        def write(out):
            for chunk in self._verified_chunks(record):
                out.write(chunk)

        try:
            write_file_atomic(path, write)
        except (OSError, ValueError) as ex:
            ctx.status("Save a copy: %s could not be saved -- %s"
                       % (filename, ex))
            return None
        ctx.status("Saved a copy of %s to %s" % (filename, path))
        return path


class DropMediaCommand(Command):
    """Import an image dropped onto the page as a floating MediaContainer -- the
    drag-and-drop route (Phase 3 step 5).

    The page view extracts the drop payload while the drop event is live and
    dispatches this command with it plus the target ``page_idx`` and the drop
    ``position`` already converted to page-relative document points through the
    established viewport/page transform; this command only routes that payload
    through the SAME canonical media-import funnels every other route uses, so a
    drop reaches no alternate, less-validated intake. ``image`` is a
    ``(bytes, display_name)`` pair (a direct image payload, precedence #2);
    ``paths`` is a list of local image file paths (a file drop, precedence #3);
    the page view passes exactly one of them, image first. A single dropped image
    commits as one Undo; a multi-file drop commits all as one compound Undo, each
    float seated at the drop point and clamped inside the page. With neither an
    image nor paths there is nothing to import and the document is untouched.
    """
    name = "DROP_MEDIA"
    readiness = VIEWPORT_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, image=None, paths=None, page_idx=None, position=None):
        if image is not None:
            data, display_name = image
            _commit_media_import(
                self._x, lambda: io.BytesIO(data), display_name,
                fail_prefix="Drop image",
                success_template="Image inserted: %s",
                position=position, page_idx=page_idx)
            return
        if paths:
            sources = [(lambda p=p: media_ingest.open_image_source(p),
                            os.path.basename(p))
                       for p in paths]
            _commit_media_imports(
                self._x, sources,
                fail_prefix="Drop image",
                success_single="Image inserted: %s",
                success_plural="Images inserted: %d",
                position=position, page_idx=page_idx)


class ReplaceMediaSourceCommand(Command):
    """Replace the source image of a placed image from a file -- the
    source-replacement route (Phase 3 step 1).

    The page view's image right-click menus dispatch this with the target's
    ``page_idx`` and either a media float's ``pos`` or an inline image's
    ``glyph_idx`` (exactly one); the command acquires the replacement bytes
    through the SAME native picker and supported-format filter the Insert route
    uses (:func:`_pick_image_file`), then routes them through the shared validated
    ingestion and the atomic swap (:func:`_commit_media_source_replace`), so a
    replacement reaches no alternate, less-validated intake and the whole
    operation is one Undo that restores the previous image. ``path`` may be passed
    to bypass the dialog (headless callers and tests); without a target it does
    nothing.
    """
    name = "REPLACE_MEDIA_SOURCE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, page_idx=None, pos=None, path=None, page=None,
                glyph_idx=None):
        if page_idx is None or (pos is None) == (glyph_idx is None):
            return
        if path is None:
            path = _pick_image_file(self._x, "Replace Image", "Replace image")
            if path is None:
                return
        def open_stream():
            return media_ingest.open_image_source(path)
        name = os.path.basename(path)
        source = None
        if page is None:
            chosen = _stage_and_choose_page(self._x, open_stream,
                                            "Replace image")
            if chosen is None:
                return
            page, source = chosen
        try:
            _commit_media_source_replace(
                self._x, source.open if source is not None else open_stream,
                name, page_idx, pos, fail_prefix="Replace image",
                success_template="Image source replaced: %s",
                source_page=page, glyph_idx=glyph_idx)
        finally:
            if source is not None:
                source.close()


class EditMediaPropertiesCommand(Command):
    """Edit a placed image's properties -- its alt text and decorative state
    (Phase 3 step 6 "properties available immediately afterward"), its size and
    its crop (the keyboard-operable crop and sizing of step 8).

    The page view's image right-click menus dispatch this with the target's
    ``page_idx`` and either a media float's ``pos`` or an inline image's
    ``glyph_idx`` (exactly one); the command reads the image's current alt text,
    decorative state, size -- a float's box, or an inline image's own size, the
    box it occupies in the line -- and crop, opens the shared modal editor
    seeded with them, and on OK commits every change as ONE Undoable edit
    through ``Document.apply_media_properties`` (which re-enforces the
    decorative/alt coherence invariant and validates the crop and size).
    Cancelling, a target that is missing or not an image, or OK with nothing
    changed (the core's no-op, reported as unchanged) leaves the document
    untouched.
    """
    name = "EDIT_MEDIA_PROPERTIES"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, page_idx=None, pos=None, glyph_idx=None):
        if page_idx is None or (pos is None) == (glyph_idx is None):
            return
        doc = self._x.document
        try:
            if pos is not None:
                floating = doc.page_at(page_idx).floats[pos]
                image = floating.content.structure.image
                width_pt, height_pt = floating.w_pt, floating.h_pt
            else:
                image = doc.page_at(page_idx).glyphs[glyph_idx].structure.image
                width_pt, height_pt = image.width_pt, image.height_pt
        except (IndexError, AttributeError):
            self._x.status("Image properties: no image at that position")
            return
        from monolith_qt.media_properties_dialog import edit_media_properties
        result = edit_media_properties(
            self._x.parent_window(), alt_text=image.alt_text,
            decorative=image.decorative, width_pt=width_pt,
            height_pt=height_pt, crop_rect=image.crop_rect)
        if result is None:
            return
        try:
            applied = doc.apply_media_properties(
                page_idx, pos, glyph_idx=glyph_idx, **result)
        except Exception as ex:
            self._x.status("Image properties: update failed -- %s" % ex)
            return
        if applied is None:
            # The core found nothing to change (OK on untouched fields): no
            # undo entry, no unsaved-changes mark -- say so, and do not repaint.
            self._x.status("Image properties unchanged")
            return
        self._x.status("Image properties updated")
        self._x.repaint()


class MakeMediaFloatingCommand(Command):
    """Turn an inline image into a floating image where it stands -- the
    spec's explicit inline-to-floating placement conversion, one Undoable edit.

    The page view dispatches this from an inline image's right-click menu with
    the image's ``page_idx`` and ``glyph_idx`` and the page-relative top-left
    ``(x_pt, y_pt)`` it is shown at, so the float appears exactly where the
    inline image was. The document mutation, its validation and its single
    Undo checkpoint live in ``Document.apply_media_inline_to_float``; a refused
    or failed conversion leaves the document untouched and says why.
    """

    name = "MAKE_MEDIA_FLOATING"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, page_idx=None, glyph_idx=None, x_pt=None, y_pt=None):
        if None in (page_idx, glyph_idx, x_pt, y_pt):
            return
        try:
            self._x.document.apply_media_inline_to_float(
                page_idx, glyph_idx, x_pt, y_pt)
        except Exception as ex:
            self._x.status("Make floating image: %s" % ex)
            return
        self._x.status("Image made floating")
        self._x.repaint()


class PlaceMediaInlineCommand(Command):
    """Place a floating image into the text flow as an inline image -- the
    floating-to-inline placement conversion, one Undoable edit.

    The page view dispatches this from an image float's right-click menu with
    the float's ``page_idx`` and ``pos`` and the text cursor's position -- its
    page ``text_page_idx`` and index ``glyph_idx`` -- where the image is
    placed: the explicit place the user chose, since a float has no anchor in
    the text. The mutation lives in ``Document.apply_media_float_to_inline``,
    which keeps the image's size, crop and properties and refuses a rotated
    float rather than straightening it; a refusal leaves the document
    untouched and says why.
    """

    name = "PLACE_MEDIA_INLINE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, page_idx=None, pos=None, glyph_idx=None,
                text_page_idx=None):
        if None in (page_idx, pos, glyph_idx):
            return
        try:
            self._x.document.apply_media_float_to_inline(
                page_idx, pos, glyph_idx, text_page_idx=text_page_idx)
        except Exception as ex:
            self._x.status("Place inline at text cursor: %s" % ex)
            return
        self._x.status("Image placed in the text")
        self._x.repaint()


class RemovePageSourceCommand(Command):
    """Take a page's source page away -- the one edit a page imported from a
    fixed-layout source offers, as one Undoable step
    (``Document.remove_page_source``): a fixed page, which is nothing but its
    source page, is removed; a background or reference page keeps what was
    written on it and no longer shows the source page. The page view
    dispatches this from such a page's right-click menu with its
    ``page_idx``; a page with no source page is left untouched."""

    name = "REMOVE_PAGE_SOURCE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, page_idx=None):
        if page_idx is None:
            return
        doc = self._x.document
        try:
            source = doc.page_at(int(page_idx)).source
        except (IndexError, TypeError, ValueError):
            return
        if source is None or not doc.remove_page_source(page_idx):
            return
        if source.holds_content:
            self._x.status("Page %d no longer shows its source page"
                           % (int(page_idx) + 1))
        else:
            self._x.status("Page %d removed" % (int(page_idx) + 1))
        self._x.repaint()


class SelectNextMediaCommand(Command):
    """Select the next placed image via the keyboard -- the keyboard counterpart
    of clicking an image (Phase 3 step 8, keyboard-only access).

    Cycles among every placed image in document order -- on each page its media
    floats, then its inline images in text order (the order Check Accessibility
    lists them) -- wrapping, and scrolls the chosen one into view. A float
    becomes the float selection; an inline image is reached by placing the text
    cursor just before it. Either way its Replace source / Image properties
    actions then open with the Menu key or Shift+F10 -- without a mouse. Mirrors
    the view-command pattern (reaches the page view through the context,
    degrading gracefully with no view). Reports when the document has no images.
    """
    name = "SELECT_NEXT_MEDIA"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        pv = self._x.page_view
        if pv is None or not hasattr(pv, "select_next_media"):
            self._x.status("Select Next Image: no view")
            return
        kind = pv.select_next_media()
        if kind is None:
            self._x.status("Select Next Image: no images in the document")
            return
        if kind == "inline":
            self._x.status("Text cursor at inline image \u2014 press Menu or "
                           "Shift+F10 for actions")
            return
        self._x.status("Image selected \u2014 press Menu or Shift+F10 for actions")


class InsertTableCommand(Command):
    name = "INSERT_TABLE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, table=None, rows=None, cols=None, floating=False):
        # `table` is a ready-made table_model.TableModel (e.g. from the cell
        # editor); `rows`/`cols` are the dimensions chosen in the Insert Table
        # dialog.  Precedence: an explicit table wins; otherwise build one from
        # the chosen dimensions; otherwise fall back to a default 2x2 grid so a
        # bare dispatch still inserts a valid atom.  Each dimension is guarded
        # against a partial dispatch (only one supplied) and the model clamps
        # to >= 1 internally.  Local import keeps the one-way dependency clean
        # and mirrors InsertFigureCommand / glyph_from_dict.
        from monolith_core.table_model import TableModel
        doc = self._x.document
        if table is None:
            if rows is not None or cols is not None:
                table = TableModel(
                    rows=rows if rows is not None else 1,
                    cols=cols if cols is not None else 1)
            else:
                table = TableModel(rows=2, cols=2)
        # Tables are ALWAYS placed as a free-floating, movable object -- the
        # inline-in-flow option was removed (the Insert Table dialog no longer
        # offers a "floating object" checkbox), because a block table cannot be
        # positioned sensibly in the character flow. The float layer renders it
        # with its true geometry (to_tikz), text wraps around it, and it is freely
        # draggable/resizable. `floating` is retained in the signature for dispatch
        # compatibility but no longer varies placement: every table floats.
        _place_atom(doc, _table_atom(doc, table), True,
                    page_view=getattr(self._x, "page_view", None))
        self._x.status("TABLE: inserted")
        self._x.repaint()


class InsertFloatingObjectCommand(Command):
    name = "INSERT_FLOAT"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, figure=None):
        # The figure-first floatable object. The figure editor (opened from
        # the ribbon) produces a draw_model.Figure; we wrap it in a
        # FigureContainer -- the SAME atom an in-stream figure uses, via the
        # shared _figure_atom pen-state plumbing -- and hand it to the
        # content-agnostic _place_floating_atom sink, which sizes it from the
        # figure's intrinsic box and drops it at the printable top-left of the
        # page's FLOAT layer (not the glyph stream), so it can be dragged and
        # resized freely without touching text flow. Dispatched without a
        # figure (a future keyboard path) -> a fresh empty figure, so the
        # command always places a valid float. The local import keeps the
        # one-way dependency clean and mirrors InsertFigureCommand.
        from monolith_core.draw_model import Figure
        doc = self._x.document
        if figure is None:
            figure = Figure()
        _place_floating_atom(doc, _figure_atom(doc, figure),
                             page_view=getattr(self._x, "page_view", None))
        self._x.status("FLOAT: inserted")
        self._x.repaint()


class InsertLatexBlockCommand(Command):
    name = "INSERT_LATEX_BLOCK"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, block=None):
        # A Package / LaTeX Block, authored in the block dialog (opened from the
        # ribbon).  We wrap the models.LatexBlock in a LatexBlockContainer -- the
        # SAME atom the canvas paints (WP-PB-4) and the export externalises
        # (WP-PB-6), via the shared _block_atom pen-state plumbing -- and hand it
        # to the content-agnostic _place_floating_atom sink, which sizes it from
        # the block's intrinsic box (its first-compile MediaBox, read back by the
        # dialog) and drops it on the page's FLOAT layer so it can be dragged and
        # resized freely.  Dispatched WITHOUT a block (a cancelled dialog) -> a
        # no-op, so a bare dispatch never inserts an empty block.  Mirrors
        # InsertFloatingObjectCommand.
        if block is None:
            return
        doc = self._x.document
        _place_floating_atom(doc, _block_atom(doc, block),
                             page_view=getattr(self._x, "page_view", None))
        self._x.status("LATEX BLOCK: inserted")
        self._x.repaint()


class InsertTextBoxCommand(Command):
    name = "INSERT_TEXT_BOX"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, text_box=None, label="", border=_TEXT_BOX_BORDER_UNSET,
                fill=False, fill_color=None, fill_opacity=1.0,
                accent_color=None, label_fill_color=None,
                label_text_color=None, label_align=None):
        # A Text Block: a titled callout holding a label (header bar) and a
        # wrapping body.  The style (label, coordinating accent + optional header
        # / label-text overrides, border spec, fill / colour / opacity) is
        # collected by the ribbon's Text Box styling window and injected here; we
        # build a TextBoxModel carrying it, wrap it in a TextBoxContainer -- the
        # SAME atom the canvas paints (baseline-anchored figure/table draw seam)
        # and the export externalises (its structure's to_tikz through the float
        # overlay), via the shared _text_box_atom pen-state plumbing -- and hand it
        # to the content-agnostic _place_floating_atom sink, which sizes it from
        # the box's intrinsic get_size() and drops it on the page's FLOAT layer so
        # it can be dragged, resized, and (later) edited in place.
        #
        # ``border`` unset (a bare dispatch, e.g. a future keyboard path) ->
        # TextBoxModel's own default plain frame; an explicit spec / None ->
        # exactly that.  A bare dispatch also leaves label / accent empty, so a
        # keyboard insert is a plain untitled box (unchanged).  Dispatched WITHOUT
        # a pre-built ``text_box`` builds a styled empty box (body typed in place);
        # an explicit ``text_box`` (a re-insert) wins.  The local import keeps the
        # one-way dependency clean and mirrors InsertTableCommand / glyph_from_dict.
        from monolith_core.text_box_model import TextBoxModel
        doc = self._x.document
        if text_box is None:
            kwargs = {
                "label": label,
                "fill": bool(fill),
                "fill_color": fill_color,
                "fill_opacity": fill_opacity,
                "accent_color": accent_color,
                "label_fill_color": label_fill_color,
                "label_text_color": label_text_color,
                "label_align": label_align,
            }
            if border is not _TEXT_BOX_BORDER_UNSET:
                kwargs["border"] = border
            text_box = TextBoxModel(**kwargs)
        _place_floating_atom(doc, _text_box_atom(doc, text_box),
                             page_view=getattr(self._x, "page_view", None))
        self._x.status("TEXT BOX: inserted")
        self._x.repaint()


class InsertSqrtCommand(Command):
    name = "INSERT_SQRT"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, radicand="", index=None, brackets=None,
                bracket_exponent=None, bracket_subscript=None):
        return _execute_math_template(self._x, 'sqrt', {'radicand': radicand, 'index': index, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript}, floating)


class InsertNestedRadicalCommand(Command):
    """Insert a nested (continued) radical.

    Like the continued fraction, this is NOT a new structure kind: it is a
    stack of ordinary Sqrt structures nested through MathContainer (the
    engine already measures, draws, lays out, serialises and exports
    nested structures via the shared row helpers -- Sqrt's radicand uses
    the same Fraction row helpers as every other slot).  This command
    assembles the stack from the user's terms, inside-out.

    `terms` is an ordered list of levels, each a dict with glyph lists:
        {"term": list[Glyph], "index": list[Glyph]}   (index optional)
    representing  sqrt[i0]{t0 + sqrt[i1]{t1 + ... + sqrt[ik]{tk}}}.
    The LAST level is the innermost radical (its term is the final
    radicand, no further nesting); every earlier level's radicand row is
    its own `term` glyphs followed by a MathContainer wrapping the inner
    radical.  Each level may carry its own nth-root index.  At least one
    level is required.
    """

    name = "INSERT_NESTED_RADICAL"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def _nested_container(self, doc, structure):
        return _document_math_carrier(doc, structure)

    def execute(self, floating=False, terms=None, brackets=None,
                bracket_exponent=None, bracket_subscript=None):
        return _execute_math_template(self._x, 'nested_radical', {'terms': terms, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript}, floating)


class InsertVectorCommand(Command):
    name = "INSERT_VECTOR"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, content="", accent=None, extra=None, brackets=None,
                bracket_exponent=None, bracket_subscript=None):
        return _execute_math_template(self._x, 'vector', {'content': content, 'accent': accent, 'extra': extra, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript}, floating)


class InsertBraceCommand(Command):
    name = "INSERT_BRACE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, content="", orientation=None, label=None,
                brackets=None, bracket_exponent=None, bracket_subscript=None):
        return _execute_math_template(self._x, 'brace', {'content': content, 'orientation': orientation, 'label': label, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript}, floating)


class InsertIntegralCommand(Command):
    name = "INSERT_INTEGRAL"
    readiness = ACTIVE_REGION_EXACT
    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, integrand="", lower=None, upper=None, variant=None,
                brackets=None, bracket_exponent=None, bracket_subscript=None,
                inline=False):
        return _execute_math_template(self._x, 'integral', {'integrand': integrand, 'lower': lower, 'upper': upper, 'variant': variant, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript, 'inline': inline}, floating)


class InsertSumCommand(Command):
    name = "INSERT_SUM"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, summand="", lower=None, upper=None, brackets=None,
                bracket_exponent=None, bracket_subscript=None, op="sum",
                inline=False):
        return _execute_math_template(self._x, 'sum', {'summand': summand, 'lower': lower, 'upper': upper, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript, 'op': op, 'inline': inline}, floating)


class InsertProductCommand(Command):
    name = "INSERT_PRODUCT"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, multiplicand="", lower=None, upper=None, brackets=None,
                bracket_exponent=None, bracket_subscript=None, op="prod",
                inline=False):
        return _execute_math_template(self._x, 'product', {'multiplicand': multiplicand, 'lower': lower, 'upper': upper, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript, 'op': op, 'inline': inline}, floating)


class InsertLimitCommand(Command):
    name = "INSERT_LIMIT"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, function="", approach=None, brackets=None,
                bracket_exponent=None, bracket_subscript=None, op="lim",
                inline=False):
        return _execute_math_template(self._x, 'limit', {'function': function, 'approach': approach, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript, 'op': op, 'inline': inline}, floating)


class InsertMatrixCommand(Command):
    name = "INSERT_MATRIX"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, cells=None, bracket="square",
                align=None):
        return _execute_math_template(self._x, 'matrix', {'cells': cells, 'bracket': bracket, 'align': align}, floating)


class InsertArrayCommand(Command):
    name = "INSERT_ARRAY"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, cells=None, bracket="none",
                align=None, col_rules=None, row_rules=None):
        return _execute_math_template(self._x, 'array', {'cells': cells, 'bracket': bracket, 'align': align, 'col_rules': col_rules, 'row_rules': row_rules}, floating)


class InsertEllipsisMatrixCommand(Command):
    """Insert a large matrix with row/column ellipses -- the standard
    "general n x n matrix" notation.

    This is NOT a new structure: it builds an ordinary Matrix whose cells
    carry the ellipsis characters (horizontal U+22EF, vertical U+22EE,
    diagonal U+22F1), which already export as \\cdots / \\vdots / \\ddots.
    The command auto-places them in the conventional pattern: the
    second-to-last column is the horizontal-ellipsis column, the
    second-to-last row is the vertical-ellipsis row, and their
    intersection is the diagonal ellipsis; every other cell shows the
    indexed symbol (e.g. a11, a1n, an1, ann).

    The pattern is only meaningful for at least 3 rows and 3 columns (you
    need a leading edge, the ellipsis line, and a trailing edge), so
    smaller sizes are rejected -- the dialog enforces the same minimum.
    """

    name = "INSERT_ELLIPSIS_MATRIX"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    @staticmethod
    def _build_cells(rows, cols, symbol):
        return _template_ellipsis_cells(rows, cols, symbol)

    def execute(self, floating=False, rows=3, cols=3, symbol="a",
                bracket="square"):
        return _execute_math_template(self._x, 'ellipsis_matrix', {'rows': rows, 'cols': cols, 'symbol': symbol, 'bracket': bracket}, floating)


class InsertCasesCommand(Command):
    name = "INSERT_CASES"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, rows=None, align=None, brace_side=None):
        return _execute_math_template(self._x, 'cases', {'rows': rows, 'align': align, 'brace_side': brace_side}, floating)


class InsertAlignedCommand(Command):
    name = "INSERT_ALIGNED"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, rows=None):
        return _execute_math_template(self._x, 'aligned', {'rows': rows}, floating)


class InsertGatheredCommand(Command):
    name = "INSERT_GATHERED"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, rows=None):
        return _execute_math_template(self._x, 'gathered', {'rows': rows}, floating)


class InsertDifferentialCommand(Command):
    name = "INSERT_DIFFERENTIAL"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, floating=False, operand="", op=None, brackets=None,
                bracket_exponent=None, bracket_subscript=None):
        return _execute_math_template(self._x, 'differential', {'operand': operand, 'op': op, 'brackets': brackets, 'bracket_exponent': bracket_exponent, 'bracket_subscript': bracket_subscript}, floating)


class InsertLineBreakCommand(Command):
    name = "INSERT_LINE_BREAK"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, style="solid-rule", thickness_pt=0.5, space_pt=12.0,
                color=None):
        return _execute_math_template(self._x, 'line_break', {'style': style, 'thickness_pt': thickness_pt, 'space_pt': space_pt, 'color': color}, False)


# ============================================================================
# Citation insert (bibliographic reference atom -- see CitationGlyph)
# ============================================================================

class InsertCitationCommand(Command):
    name = "INSERT_CITATION"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, paper=None):
        doc = self._x.document
        if paper is None:
            self._x.status("CITATION: no paper to insert")
            return
        # Mint/dedup the cite key in the document's library (C1), then
        # insert ONE citation atom at the caret carrying current pen state.
        # This mirrors _atom() for math, but builds a CitationGlyph instead
        # of a MathContainer.  splice_glyph keeps the glyph's own pen state
        # (it does NOT re-apply the document's), so the pen state is stamped
        # here at construction, exactly as _atom does.
        #
        # begin_atom_edit() + splice_glyph() (finding #15, 2026-09-02
        # audit): add_citation can create a NEW bibliography record as a
        # side effect, and previously nothing checkpointed the document
        # before that mutation -- an Undo reversed the glyph insertion
        # (insert_glyph's own delta) but left the newly created record
        # behind as a permanent orphan, still emitted on export.
        # begin_atom_edit() pushes ONE full snapshot (which already
        # captures bibliography) BEFORE add_citation runs, and
        # splice_glyph inserts the glyph without pushing a second entry,
        # so the whole mint-then-insert transaction collapses into one
        # undo step: restoring the snapshot removes a newly minted record
        # exactly when nothing else could yet reference it, and leaves an
        # existing (deduplicated) record untouched.
        # A fixed page holds no text: refused here, BEFORE the checkpoint, so
        # nothing is minted and no undo step is burned.
        if not doc.page_holds_content(doc.active_idx):
            self._x.status("CITATION: the cursor is on a fixed page, which "
                           "holds no text")
            return
        # The citation changes the active page (the chip) and the
        # bibliography (the record): a checkpoint of that page and the
        # document-level fields.
        doc.begin_atom_edit(doc.active_idx)
        key = doc.add_citation(paper)
        chip = CitationGlyph(
            key,
            scale_idx=doc.pen_scale_idx,
            bold=doc.pen_bold,
            superscript_level=doc.pen_superscript_level,
            family=doc.pen_font_family,
            layout_mode=doc.pen_layout_mode,
            color=doc.pen_color,
            align=doc.pen_align,
        )
        doc.splice_glyph(chip)
        self._x.status(f"CITATION: inserted [{key}]")
        self._x.repaint()


# ============================================================================
# Equation numbering (Phase 3.2 -- numbered display equations)
# ============================================================================

class ToggleEquationNumberCommand(Command):
    """Turn the equation at the caret (or at an explicit index, from a right-
    click) into a numbered display equation, or clear that numbering.

    Numbering ON makes the atom a true display equation: it is marked numbered
    with a stable key and centred.  It is placed on its OWN line not by
    inserting newlines around it but structurally -- the flow engine
    (monolith_core.layout.FlowEngine) breaks the line before and after any
    numbered display atom, mirroring LaTeX `equation` semantics, so text can
    never share the equation's line, mis-seat on its baseline, or run into its
    right-margin number.  Numbering OFF simply clears the flag, so the atom
    flows back inline.  Either direction is a single in-place undo step that
    replaces just the one atom and never moves the caret.

    The number itself is never stored: it is derived from document order, so
    adding or removing equations renumbers everything automatically.
    """

    name = "TOGGLE_EQUATION_NUMBER"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def _target_index(self, doc, idx):
        """The glyph index to act on: an explicit index when supplied (a right-
        click on a specific atom), else the MathContainer adjacent to the caret
        -- the one just BEFORE it first (the equation just inserted or stepped
        over), then the one AT it.  None when neither is a math atom."""
        glyphs = doc.glyphs
        n = len(glyphs)
        if (idx is not None and 0 <= idx < n
                and isinstance(glyphs[idx], MathContainer)):
            return idx
        c = doc.caret
        for j in (c - 1, c):
            if 0 <= j < n and isinstance(glyphs[j], MathContainer):
                return j
        return None

    def _clone(self, atom, on):
        """A fresh MathContainer wrapping the SAME structure and pen state with
        the numbered flag toggled.  Turning on sets the atom's line alignment to
        centre (the display-equation convention) and mints a stable key; an
        already-numbered atom toggled on again keeps its key so existing
        references stay valid."""
        return MathContainer(
            atom.structure,
            scale_idx=atom.scale_idx,
            bold=atom.bold,
            superscript_level=atom.superscript_level,
            subscript_level=atom.subscript_level,
            family=atom.family,
            layout_mode=atom.layout_mode,
            color=atom.color,
            align=("center" if on else atom.align),
            size_pt_override=atom.size_pt_override,
            underline=atom.underline,
            box=atom.box,
            bullet=atom.bullet,
            bullet_size=atom.bullet_size,
            indent=atom.indent,
            list_depth=atom.list_depth,
            list_label=atom.list_label,
            list_right=atom.list_right,
            list_hang=atom.list_hang,
            eq_numbered=on,
            eq_key=(atom.eq_key
                    if (on and getattr(atom, "eq_numbered", False))
                    else None),
        )

    def execute(self, idx=None):
        doc = self._x.document
        i = self._target_index(doc, idx)
        if i is None:
            self._x.status("Place the caret on an equation to number it.")
            return
        atom = doc.glyphs[i]
        turn_on = not bool(getattr(atom, "eq_numbered", False))
        new_atom = self._clone(atom, turn_on)
        # A numbered equation owns its line structurally in the flow engine
        # (monolith_core.layout.FlowEngine: a numbered display atom breaks the
        # line before and after itself), so numbering is a pure in-place flag
        # flip on the single atom -- no surrounding newlines are inserted and
        # the caret is not moved.  Turning ON marks it numbered + centred;
        # turning OFF clears the flag so it flows back inline.  Either way it is
        # one atom replaced as a single undo step.
        doc.begin_atom_edit(doc.active_idx)
        doc.replace_glyph(i, new_atom)
        if turn_on:
            self._x.status("Equation numbered.")
        else:
            self._x.status("Equation numbering removed.")
        self._x.repaint()


class InsertEquationRefCommand(Command):
    """Insert a cross-reference to a numbered display equation at the caret.

    The reference is ONE ``EquationRefGlyph`` atom carrying the target
    equation's STABLE key -- the equation twin of a citation chip.  Its visible
    number ("(N)") is resolved from document order at render/export time
    (``monolith_core.equation_numbering``), never stored, so it renumbers with
    the equations automatically; on export it becomes ``\\eqref{eq:<key>}``.

    The target is chosen from a list of the document's numbered equations.  An
    explicit ``eq_key`` may be supplied (e.g. a future right-click "reference
    this equation") to bypass the picker -- mirroring the explicit-index path of
    ``ToggleEquationNumberCommand`` -- which also makes the insert unit-testable
    without the dialog.
    """

    name = "INSERT_EQUATION_REF"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def _numbered_equations(self, doc):
        """``[(number, eq_key, preview), ...]`` for every numbered display
        equation in document order -- the choices offered for a reference.
        ``preview`` is a short LaTeX snapshot of the equation body for the
        picker row; it never affects the stored reference (which is key-only)."""
        from monolith_core import equation_numbering as eqn
        ordered, _map = eqn.assign_numbers(doc.pages)
        preview = {}
        for g in eqn.iter_document_glyphs(doc.pages):
            if (isinstance(g, MathContainer)
                    and bool(getattr(g, "eq_numbered", False))):
                key = str(getattr(g, "eq_key", ""))
                if key and key not in preview:
                    try:
                        preview[key] = g.structure.to_latex()
                    except Exception:
                        preview[key] = ""
        return [(num, key, preview.get(key, "")) for (key, num) in ordered]

    def _insert_ref(self, doc, eq_key):
        """Build one EquationRefGlyph carrying the current pen state (mirrors
        InsertCitationCommand) and insert it at the caret."""
        ref = EquationRefGlyph(
            str(eq_key),
            scale_idx=doc.pen_scale_idx,
            bold=doc.pen_bold,
            superscript_level=doc.pen_superscript_level,
            family=doc.pen_font_family,
            layout_mode=doc.pen_layout_mode,
            color=doc.pen_color,
        )
        doc.insert_glyph(ref)

    def execute(self, eq_key=None):
        doc = self._x.document
        # Explicit key: insert directly, skipping the picker.
        if eq_key is not None:
            self._insert_ref(doc, str(eq_key))
            self._x.repaint()
            self._x.status("Cross-reference inserted.")
            return
        choices = self._numbered_equations(doc)
        if not choices:
            self._x.status(
                "No numbered equations to reference -- number an equation first.")
            return
        # Studio-themed single-select picker (build-sheet 3.2, Stage 2c),
        # imported locally like the other dialogs so the command module carries
        # no Qt-dialog import cost until a reference is actually inserted.  It
        # returns the chosen equation's stable key, or None on cancel.
        parent = self._x.parent_window()
        try:
            from monolith_qt.equation_ref_picker import EquationRefPicker
            key = EquationRefPicker.pick(parent, choices)
        except Exception:
            self._x.status("Cross-reference: could not open the picker.")
            return
        if not key:
            return
        self._insert_ref(doc, key)
        self._x.repaint()
        num = next((n for (n, k, _p) in choices if k == key), None)
        if num is not None:
            self._x.status("Cross-reference to (%d) inserted." % num)
        else:
            self._x.status("Cross-reference inserted.")


class _InsertNoteCommand(Command):
    """Insert an empty note at the caret -- its atom carrying the current pen
    state, as every inline atom does (``InsertEquationRefCommand``), one undo
    step through ``insert_glyph`` -- and open it for in-place editing on the
    canvas (``PageView.begin_note_edit``), where its text is typed."""

    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        note_type, container_type = self._types()
        atom = container_type(
            note_type([]), scale_idx=doc.pen_scale_idx, bold=doc.pen_bold,
            family=doc.pen_font_family, layout_mode=doc.pen_layout_mode,
            color=doc.pen_color)
        doc.insert_glyph(atom)
        page_idx = doc.active_idx
        glyphs = doc.page_at(page_idx).glyphs
        index = next((k for k in range(len(glyphs) - 1, -1, -1)
                      if glyphs[k] is atom), None)
        page_view = getattr(self._x, "page_view", None)
        self._x.repaint()
        if page_view is not None and index is not None:
            page_view.begin_note_edit(page_idx, index, 0)
        self._x.status("%s inserted: type its text, Esc when done."
                       % self.label)


class InsertFootnoteCommand(_InsertNoteCommand):
    name = "INSERT_FOOTNOTE"
    label = "Footnote"

    @staticmethod
    def _types():
        from monolith_core.footnote_model import FootnoteNote
        return FootnoteNote, FootnoteContainer


class InsertMarginNoteCommand(_InsertNoteCommand):
    name = "INSERT_MARGIN_NOTE"
    label = "Margin note"

    @staticmethod
    def _types():
        from monolith_core.footnote_model import MarginNote
        return MarginNote, MarginNoteContainer


class EditNoteCommand(Command):
    """Open for in-place editing the note whose atom stands just before the
    caret -- else just after it -- on the active page: the keyboard way into
    a footnote or margin note already in the text."""

    name = "EDIT_NOTE"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        from monolith_core.footnote_model import is_footnote, is_margin_note
        doc = self._x.document
        page_idx = doc.active_idx
        page = doc.page_at(page_idx)
        glyphs = page.glyphs
        caret = page.caret
        index = next((k for k in (caret - 1, caret)
                      if 0 <= k < len(glyphs)
                      and (is_footnote(glyphs[k])
                           or is_margin_note(glyphs[k]))), None)
        if index is None:
            self._x.status("No footnote or margin note at the caret.")
            return
        page_view = getattr(self._x, "page_view", None)
        if page_view is not None:
            page_view.begin_note_edit(page_idx, index)
            self._x.status("Editing the note: Esc when done.")


# ============================================================================
# Panels & help (data/logic now; windows are later phases)
# ============================================================================

class StatCommand(Command):
    name = "STAT"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def stats(self):
        """L-14 (2026-09-07 audit): previously computed characters/words/
        lines independently here (excluding only the newline from the
        character count, and reporting 0 lines for empty text) --
        disagreeing with monolith_core.doc_stats, the single shared
        authority the Stats panel and the status-bar readouts already
        both use, on exactly those two points: `a\\nb` gave chars=2 here
        vs 3 there; empty text gave lines=0 here vs 1 there. Delegating
        here closes that gap by construction rather than by matching
        the numbers by hand -- there is now exactly one place in the
        application that defines what "characters" and "lines" mean.
        `characters` maps to DocStats.chars (raw length), matching the
        Stats panel's own "Characters" row label for the same field, not
        a third, independently-chosen definition."""
        s = compute_doc_stats(self._x.document)
        return {"characters": s.chars, "words": s.words, "lines": s.lines}

    def execute(self):
        s = self.stats()
        self._x.open_panel("stat")
        self._x.status(
            f"STAT: {s['characters']} chars, {s['words']} words, "
            f"{s['lines']} lines")


class SymCommand(Command):
    name = "SYM"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        if self._x.open_panel("sym"):
            self._x.status("SYM: panel opened")
        else:
            self._x.status("SYM: symbol panel arrives in a later phase")


class ShowHelpCommand(Command):
    name = "SHOW_HELP"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        if self._x.open_panel("help"):
            self._x.status("HELP: opened")
        else:
            self._x.status("HELP: help view arrives in a later phase")


# ============================================================================
# Files, export & fonts
# ============================================================================
#
# Save and Open work against a per-user "Projects" folder.  It used to live
# INSIDE the Monolith app directory (the folder holding these modules), ported
# verbatim from the original flat-layout commands.py; once commands.py moved
# into the monolith_qt package that resolved to monolith_qt/Projects -- inside
# the installed application, which is often read-only and is replaced wholesale
# by an update, so documents (and the autosave recovery / snapshots that live
# under Projects) could fail to save or disappear during an update.
#
# Projects now resolve under the per-user config directory
# (monolith_core.settings.config_dir -- the SAME writable, update-safe base the
# settings file already uses), and the legacy in-package tree is migrated there
# once, on first use (see _migrate_legacy_projects).  Only Export PDF writes to
# a user-chosen location elsewhere on the computer.

def _app_dir():
    """Absolute path of the directory containing the Monolith modules.

    Retained ONLY to locate the LEGACY in-package ``Projects`` folder for the
    one-time migration below -- user documents are no longer written here.
    """
    try:
        return os.path.dirname(os.path.abspath(__file__))
    except Exception:
        return os.path.abspath(".")


def _legacy_projects_dir():
    """The OLD Projects location, ``<package>/Projects`` (monolith_qt/Projects).

    Documents used to be written here; on a read-only or update-replaced install
    that fails or loses them.  It is now only the migration SOURCE.
    """
    return os.path.join(_app_dir(), "Projects")


# Process-scoped guard so the one-time legacy migration is attempted at most
# once per run; the on-disk ``.migrated`` marker makes it once per install.
_legacy_projects_migrated = False


def _migrate_one(src, dst):
    """Copy ``src`` to ``dst`` as one atomic step: copy into a temporary
    sibling inside ``dst``'s own parent directory (guaranteeing the same
    filesystem, so the final replace is atomic), then replace it into place
    -- via the SAME ``replace_with_retry`` every other atomic writer in this
    codebase already uses (``doc_store.write_json_atomic``,
    ``settings.save_settings``) -- only once the entire copy has succeeded.

    P2-M-02 (2026-09-07 audit, Part 2): before this helper existed,
    ``_migrate_legacy_projects`` wrote a directory copy
    (``shutil.copytree``) directly under its REAL destination name. An
    interruption partway through left a PARTIAL directory at that real
    name; the caller's own ``os.path.exists(dst): continue`` guard then
    read that partial directory as "already migrated" and skipped it
    forever, while the surrounding function still reached its completion
    marker -- silently losing every file that had not yet been copied when
    the interruption happened.

    With this helper, ``dst`` can only ever come into existence, under its
    real name, via the replace on the last line of each branch below -- so
    its mere presence is now proof of a COMPLETE copy, not merely an
    attempted one, and the caller's existing ``os.path.exists(dst)`` guard
    is correct with no change to its own logic. An interruption anywhere
    before that replace leaves only the randomly-suffixed temporary entry
    (removed on a best-effort basis in the except branch below) -- never
    the real name -- so a retry correctly restarts this entry's copy from
    scratch rather than silently accepting a partial one.
    """
    parent = os.path.dirname(dst) or "."
    if os.path.isdir(src):
        tmp_path = tempfile.mkdtemp(prefix=".migrating-", dir=parent)
        try:
            shutil.copytree(src, tmp_path, dirs_exist_ok=True)
            replace_with_retry(tmp_path, dst)
        except Exception:
            shutil.rmtree(tmp_path, ignore_errors=True)
            raise
    else:
        fd, tmp_path = tempfile.mkstemp(prefix=".migrating-", dir=parent)
        os.close(fd)
        try:
            shutil.copy2(src, tmp_path)
            replace_with_retry(tmp_path, dst)
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise


def _migrate_legacy_projects(new_dir):
    """One-time, idempotent migration of the legacy in-package Projects tree
    (``_legacy_projects_dir``) into the per-user ``new_dir``.

    COPY, never move: the legacy files stay in place as an untouched backup, so
    an interrupted or partial migration can NEVER lose a document.  Idempotent
    and resumable -- an entry already present in ``new_dir`` is skipped, and the
    ``.migrated`` marker is written only after a fully successful pass, so a
    failure simply retries on the next call or launch (resuming past the entries
    already copied).  Best-effort throughout: any error is swallowed so the
    migration can never block a save or an open.

    P2-M-02 (2026-09-07 audit, Part 2): each entry is copied via
    ``_migrate_one``, which makes "present at ``dst``" and "fully copied"
    the SAME fact by construction (see that function's own docstring) --
    closing the gap where a directory interrupted mid-``copytree`` could be
    mistaken for already migrated.
    """
    global _legacy_projects_migrated
    if _legacy_projects_migrated:
        return
    marker = os.path.join(new_dir, ".migrated")
    if os.path.exists(marker):
        _legacy_projects_migrated = True
        return
    legacy = _legacy_projects_dir()
    try:
        if (os.path.isdir(legacy)
                and os.path.abspath(legacy) != os.path.abspath(new_dir)):
            for name in os.listdir(legacy):
                src = os.path.join(legacy, name)
                dst = os.path.join(new_dir, name)
                if os.path.exists(dst):
                    continue  # never clobber a document already in the new dir
                _migrate_one(src, dst)
        # Reached only when every entry copied cleanly (or there was nothing to
        # migrate): record the marker so later launches never re-scan, and set
        # the process guard.  A partial copy raises before here, leaving no
        # marker, so the next call resumes.
        with open(marker, "w", encoding="utf-8") as _fh:
            _fh.write("1")
        _legacy_projects_migrated = True
    except Exception as exc:
        # Best-effort: leave the marker unwritten so a later call resumes; never
        # propagate -- a migration failure must not break saving or opening.
        # It is still material state loss (the migration did not complete), so
        # retain privacy-preserving structural evidence instead of hiding it.
        record_exception("project_migration", "copy_legacy_projects", exc)



def projects_dir(create=True):
    """Absolute path of the per-user Projects folder; created on demand.

    Documents, autosave recovery (``Projects/.recovery``) and version snapshots
    (``Projects/.snapshots``) live under the per-user config directory
    (``monolith_core.settings.config_dir`` -- ``%APPDATA%/Monolith`` on Windows,
    ``~/Library/Application Support/Monolith`` on macOS, ``$XDG_CONFIG_HOME/
    Monolith`` on Linux), NOT inside the application package, so they survive an
    update that replaces the code and work on a read-only install.  On the first
    creating call the legacy in-package tree is migrated here once
    (``_migrate_legacy_projects``).
    """
    try:
        from monolith_core.settings import config_dir
        base = config_dir()
    except Exception:
        # config_dir resolves from environment with its own fallbacks and should
        # never fail; if it somehow does, fall back to a per-user home location
        # -- never back into the (possibly read-only) application package.
        base = os.path.join(os.path.expanduser("~"), ".monolith")
    d = os.path.join(base, "Projects")
    if create:
        try:
            os.makedirs(d, exist_ok=True)
            _migrate_legacy_projects(d)
        except Exception:
            pass
    return d


def _is_in_projects_dir(path):
    """True if `path` is an absolute file inside the Projects folder."""
    if not path:
        return False
    try:
        pdir = os.path.normcase(os.path.abspath(os.path.dirname(path)))
        root = os.path.normcase(os.path.abspath(projects_dir(create=False)))
        return pdir == root
    except Exception:
        return False


# Characters Windows (and the others) forbid in filenames, plus the path
# separators.  Stripped out; the rest of the name is kept.
_BAD_NAME_CHARS = set('\\/:*?"<>|')


def sanitize_project_name(raw):
    """Turn a user-typed project name into a safe base filename (no
    extension).  Returns "" if nothing usable remains."""
    if not raw:
        return ""
    name = str(raw).strip()
    # Drop a trailing .mono the user may have typed.
    if name.lower().endswith(".mono"):
        name = name[:-5]
    # Strip forbidden + control characters.
    name = "".join(
        c for c in name
        if c not in _BAD_NAME_CHARS and ord(c) >= 32)
    # Windows dislikes trailing dots / spaces.
    name = name.strip().rstrip(". ")
    return name[:120]


class SaveDocCommand(Command):
    """
    Save the current document to a .mono JSON file inside Monolith's
    local Projects folder.  No OS file dialog: a document already bound
    to a project re-saves silently; a new one is named once (a plain
    name, not a path) and stored as Projects/<name>.mono.

    Atomic write: dumps to a temp file in the destination directory,
    then os.replace() to the final name.  If the dump or replace fails,
    the existing target file is untouched.  Faithful port of the source
    SaveDocCommand; Tk askstring/askyesno become QInputDialog/QMessageBox.

    In the window a Save never holds the GUI thread (the Sub-100 ms Latency
    Hardening build sheet, its 7.3): ``execute`` takes the document's
    snapshot (Document.persistence_snapshot), acknowledges at once
    ("saving revision N"), and leaves the rest to a session of the window's
    SaveCoordinator (monolith_qt.save_session) -- the snapshot serialised a
    slice at a time, the write on the shared writer's thread, the version
    snapshot on the coordinator's worker -- and reports when it ends
    (``_saved``): the state the snapshot holds is marked saved
    (Document.mark_saved), however far the document moved on meanwhile.
    ``save_now`` is the same save at once, for a caller that must know the
    outcome before it goes on (_confirm_leave_current); a context with no
    coordinator (headless) always saves at once.

    Ownership contract with AutosaveController (P2-C-01, 2026-09-07 audit,
    Part 2; superseded by M-07, 2026-09-11 audit): both this command and
    AutosaveController's periodic tick write to the same bound path, and
    ordering between them is guaranteed by the shared CoalescingDocWriter
    (ctx.doc_writer) they both submit through, keyed on (persist_generation,
    path) -- Q12-N-01 (2026-09-12 audit) fix, was edit_generation() -- and,
    for the saves of the window's coordinator, by its one write per path at
    a time (save_session: ONE WRITE PER PATH AT A TIME).  The snapshot is
    taken on the GUI thread -- the only thread the document may be read on;
    see the guard below.
    """
    name = "SAVE_DOC"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def _current_project_path(self):
        """The .mono file this document is already bound to, if it lives
        inside the Projects folder -- or, while a Save of this document to
        a new project is still under way, that project's file; otherwise
        None (a new project)."""
        p = getattr(self._x, "_last_save_path", None)
        if _is_in_projects_dir(p):
            return p
        coordinator = getattr(self._x, "save_coordinator", None)
        if coordinator is None:
            return None
        try:
            lineage = self._x.document.persist_lineage()
        except Exception:
            return None
        for session in reversed(coordinator.sessions()):
            if (session.kind == _SAVE_KIND
                    and session.snapshot.lineage == lineage
                    and _is_in_projects_dir(session.path)):
                return session.path
        return None

    def execute(self):
        # A bulk paste still pending saves no provisional page: the save
        # runs once it has finished.  An edit's ripple still being laid out
        # is saved as it stands, its pages from the frontier marked still to
        # be laid out (to_dict: Document.layout_pending_from).
        if _await_paste_settled(self._x, self.execute, "SAVE"):
            return
        self._require_gui_thread()
        target = self._choose_target()
        if target is None:
            return
        coordinator = getattr(self._x, "save_coordinator", None)
        if coordinator is None:
            self._save_at_once(target)
            return
        # Acknowledged at once (the build sheet's 7.3, step 2): the revision
        # named is the persist generation the snapshot below is taken at.
        try:
            generation = self._x.document.persist_generation()
        except Exception as ex:
            self._on_failure("serialise failed", ex)
            return
        self._x.status("Save: saving revision %d of %s..."
                       % (generation, os.path.basename(target)))
        projects_root = projects_dir(create=False)
        writer = self._x.doc_writer
        try:
            coordinator.start(
                target, kind=_SAVE_KIND, prepare=self._prepare,
                on_done=self._saved,
                expected_revision=self._expected_revision,
                after_write=lambda session: self._record_version(
                    projects_root, session.path, session.write_payload,
                    writer))
        except Exception as ex:
            self._on_failure("serialise failed", ex)

    def save_now(self):
        """The Save at once (save_session: FINISHING NOW): every save
        already under way finished first, then this document's snapshot
        serialised, written with a plain wait and its version snapshot
        recorded, all before this returns -- for a caller that reads the
        outcome next (_confirm_leave_current: the document must be clean
        before it is replaced).  The target is chosen as ``execute``
        chooses it."""
        self._require_gui_thread()
        coordinator = getattr(self._x, "save_coordinator", None)
        if coordinator is not None:
            if not coordinator.finish_all():
                return False
        target = self._choose_target()
        if target is None:
            return
        self._save_at_once(target)

    def _require_gui_thread(self):
        # M-07 (2026-09-11 audit) fix: a snapshot of the document --
        # Document.persistence_snapshot() and to_dict() alike -- is only
        # safe to take on the GUI thread (Document is not safe to read from
        # another thread while it might still be mutated). A real
        # RuntimeError, not a bare assert (assert compiles out entirely
        # under -O), so a violation is loud rather than silent.
        if QThread.currentThread() is not QGuiApplication.instance().thread():
            raise RuntimeError(
                "SaveDocCommand must run on the GUI thread -- a snapshot of "
                "the document is only safe to take there")

    def _choose_target(self):
        """The file this Save writes: the project the document is bound to
        (re-saved silently), else a new one named once here (a plain name,
        NOT an OS file path) in the Projects folder; None when the user
        cancels or names nothing usable (reported on the status line)."""
        parent = self._x.parent_window()
        target = self._current_project_path()
        if target is not None:
            return target
        try:
            raw, ok = QInputDialog.getText(
                parent, "Save Project", "Project name:")
        except Exception as ex:
            self._on_failure("name prompt failed", ex)
            return None
        if not ok:
            self._x.status("Save: cancelled")
            return None
        safe = sanitize_project_name(raw)
        if not safe:
            self._x.status("Save: please enter a valid project name")
            return None
        target = os.path.join(projects_dir(), safe + ".mono")
        if os.path.exists(target):
            from monolith_core.protected_project import is_protected_project

            try:
                if is_protected_project(target):
                    self._x.status("Save: this name belongs to a protected copy. Choose a different name.")
                    return None
            except OSError as ex:
                self._on_failure("could not check the existing project", ex)
                return None
            try:
                resp = QMessageBox.question(
                    parent, "Save Project",
                    f"A project named \"{safe}\" already exists.\n\n"
                    "Overwrite it?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                ow = (resp == QMessageBox.Yes)
            except Exception:
                ow = False
            if not ow:
                self._x.status("Save: cancelled")
                return None
        return target

    def _write_payload(self, payload, manifest):
        """What the writer writes for ``payload`` (a completed snapshot:
        to_dict's result) -- the one package-versus-JSON decision
        (CommandContext.build_package_write_operation, with ``manifest``,
        the snapshot's asset manifest): a document whose content references
        media assets is written as a project PACKAGE (document + manifest +
        asset bytes), any other as the JSON payload, wrapped in metadata for
        debuggability (from_dict reads only the document fields)."""
        write_op = self._x.build_package_write_operation(
            payload, manifest=manifest)
        if write_op is not None:
            return write_op
        payload["app"] = "Monolith"
        payload["saved_at"] = self._iso_now()
        return payload

    def _prepare(self, session, payload):
        """The session's preparation (save_session: THE SAVE, 3)."""
        return self._write_payload(payload, session.snapshot.asset_manifest)

    def _expected_revision(self):
        """M-16 (2026-09-11 audit) fix: this process's own record of what it
        last knew was on disk at the bound path -- None whenever the target
        is a brand-new path (nothing to compare against yet;
        _last_known_revision is always None in lockstep with _last_save_path
        being None -- see CommandContext's own docstring for that
        invariant).  Read when the write is submitted, after every earlier
        write to the same path was confirmed and adopted (save_session: ONE
        WRITE PER PATH AT A TIME).  A DocumentConflictError means another
        process changed this exact bound path since this one last saw it;
        this edit was preserved separately rather than discarded (see that
        exception's own message)."""
        return getattr(self._x, "_last_known_revision", None)

    @staticmethod
    def _record_version(projects_root, target, write_payload, writer):
        """Phase 8: record a dated version snapshot of the EXACT payload a
        save just wrote to ``target``, into the project's timeline folder
        under ``projects_root``.  Runs on the save coordinator's worker
        thread (or at once, for save_now) and reads nothing live.  A JSON
        save records its payload exactly as before; a package save records a
        verified byte-for-byte copy of the package it just wrote
        (snapshots.record_saved_package): the writer already compressed and
        hashed it off the GUI thread, so the entry costs one atomic copy,
        and its revision must equal the writer's record of this write, so
        the timeline can only ever hold what this Save put on disk.
        record() de-duplicates an unchanged re-save (one version, not two)
        and prunes the timeline to its retention cap.  Raises on failure;
        the caller reports it without failing the save."""
        if isinstance(write_payload, dict):
            _snapshots.record(projects_root, target, write_payload,
                              reason="save")
        else:
            _snapshots.record_saved_package(
                projects_root, target, target,
                writer.written_revision(target))

    def _saved(self, session):
        """A session of this Save ended (save_session: THE SAVE, 6):
        reported, and on success the state its snapshot holds marked saved,
        the project bound and its baseline adopted."""
        target = session.path
        if session.error is not None:
            self._on_failure("serialise failed", session.error)
            return
        ok, err = session.result
        if not ok:
            if isinstance(err, DocumentConflictError):
                self._x.status(str(err))
                return
            self._on_failure("write failed", err if err is not None
                             else RuntimeError("write failed"))
            return
        if session.replaced:
            # The document was replaced (Open, New) after the snapshot was
            # taken: the file holds what was asked for, and nothing of the
            # document now open is marked or bound.
            self._x.status(
                "Save: wrote %s (before the document was replaced)"
                % os.path.basename(target))
            return
        self._conclude(session.snapshot, target, session.after_error)

    def _save_at_once(self, target):
        """The Save at once (save_now; a context without a coordinator):
        the snapshot taken and completed here, written through the shared
        writer with a plain wait, its version snapshot recorded here."""
        doc = self._x.document
        # A document that holds media assets is written as a project PACKAGE
        # (_write_payload): the one completed snapshot serves both the
        # decision and, for a JSON save, the payload written.
        try:
            snapshot = doc.persistence_snapshot()
            write_payload = self._write_payload(snapshot.payload(),
                                                snapshot.asset_manifest)
        except Exception as ex:
            self._on_failure("serialise failed", ex)
            return
        # Through the shared CoalescingDocWriter (ctx.doc_writer), not a
        # direct write_json_atomic call (M-07, 2026-09-11 audit fix). wait_for
        # BLOCKS this call (a plain wait, never a Qt event-loop pump --
        # pumping here would let another Save or a timer-driven writer
        # re-enter while this one is still logically in progress, exactly the
        # re-entrancy hazard M-05, 2026-09-07 audit, exists to prevent) until
        # a write covering AT LEAST this generation for this path is
        # confirmed. The writer itself dumps to a hidden temp in the
        # destination dir, fsyncs, and os.replace()s with a bounded retry,
        # creates the Projects folder on demand, rejects non-finite JSON, and
        # removes the temp on any failure, leaving the existing target
        # untouched.
        try:
            ok, err = self._x.doc_writer.wait_for(
                snapshot.generation, target, write_payload,
                timeout=BOUND_WRITE_WAIT_TIMEOUT_S,
                expected_revision=self._expected_revision())
            if not ok:
                raise err if err is not None else RuntimeError(
                    "write failed")
        except DocumentConflictError as ex:
            self._x.status(str(ex))
            return
        except Exception as ex:
            self._on_failure("write failed", ex)
            return
        version_error = None
        try:
            self._record_version(projects_dir(create=False), target,
                                 write_payload, self._x.doc_writer)
        except Exception as ex:
            version_error = ex
        self._conclude(snapshot, target, version_error)

    def _conclude(self, snapshot, target, version_error):
        """A write of ``snapshot`` to ``target`` is confirmed: the state it
        holds marked saved, the project bound -- with the revision this
        write put there as the next save's conflict baseline (M-16,
        2026-09-11 audit fix) -- and the outcome reported.

        The baseline is the revision the shared writer reports it actually
        wrote to this path -- not one derived from this command's own
        payload, which may not be what reached the disk: a submission whose
        generation an autosave tick already covered is a no-op, and a JSON
        payload's revision includes its own saved_at stamp. The writer's
        record is the package's logical revision for a package write and the
        payload's document_revision for a JSON write.  The version snapshot
        is best-effort by design: its failure (``version_error``) is
        reported without failing or masking the save."""
        doc = self._x.document
        try:
            revision = self._x.doc_writer.written_revision(target)
            if not isinstance(revision, str) or not revision:
                raise RuntimeError(
                    "writer did not retain the revision it committed")
            # Establish the conflict-protected binding before marking the
            # snapshot clean. If any post-write adoption step fails, the
            # document stays dirty and a later leave guard cannot mistake an
            # incomplete in-memory transition for a fully adopted save.
            self._x._last_known_revision = revision
            self._x._last_save_path = target
        except Exception as ex:
            self._on_failure(
                "file was written but its conflict baseline was not adopted",
                ex)
            return False
        try:
            marked = doc.mark_saved(snapshot)
        except Exception as ex:
            self._on_failure(
                "file was written but its saved state was not adopted", ex)
            return False
        self._x.notify_project_checkpoint("saved", target, snapshot.lineage, snapshot.generation)
        name = os.path.basename(target)
        if marked is False:
            # Document.mark_saved deliberately rejects a snapshot older than
            # an already-adopted savepoint. That is not an exception or a
            # reason to roll the savepoint backward, but it must be visible
            # rather than silently looking like this snapshot became clean.
            self._x.status(
                f"Save: wrote {name} (snapshot already superseded)")
            return True
        if version_error is not None:
            self._x.status(f"Save: wrote {name} (version snapshot failed)")
            return True
        try:
            moved_on = doc.persist_generation() != snapshot.generation
        except Exception:
            moved_on = False
        if moved_on:
            self._x.status(
                f"Save: wrote {name} (revision {snapshot.generation}; "
                "later edits not saved yet)")
            return True
        self._x.status(f"Save: wrote {name}")
        return True

    def _on_failure(self, what, ex):
        import sys
        import traceback
        traceback.print_exception(type(ex), ex, ex.__traceback__,
                                  file=sys.stderr)
        self._x.status(f"Save: {what} -- {type(ex).__name__}: {ex}")

    @staticmethod
    def _iso_now():
        try:
            # Timezone-aware UTC now (output-identical to the source's
            # utcnow().strftime, without the deprecation warning).
            return datetime.datetime.now(datetime.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return ""


def _set_lifecycle(ctx, value):
    """Record a document-lifecycle outcome ("new" / "opened" / "cancelled") on
    the command context for the launcher's welcome gate to read. Guarded so a
    context without the attribute (headless, or a partial test double) is a
    clean no-op -- this only annotates what NEW_DOC / OPEN_DOC already do and
    never changes their behaviour."""
    try:
        ctx.last_lifecycle_result = value
    except Exception:
        pass


def _confirm_leave_current(ctx, parent, title):
    """Guard run before leaving the current document -- opening a project or
    starting a new one.  Returns True to PROCEED (the current document may be
    replaced) or False to ABORT (keep it exactly as it is).

    A clean document proceeds with no prompt.  A dirty document is offered the
    standard Save / Discard / Cancel choice, so unsaved work is never silently
    lost:

      * Save    -- run SaveDocCommand, then re-check is_dirty(); a cancelled
                   Save-As or a write failure leaves the document dirty, which
                   ABORTS the whole action, so 'Save' can never quietly discard.
      * Discard -- proceed; the caller replaces the document.
      * Cancel  -- abort; the current document is untouched.

    Every failure path (cannot read dirtiness, cannot prompt, save raised) errs
    on the SAFE side -- abort -- so a broken dialog can never discard work.  The
    single guard shared by OpenDocCommand and NewDocCommand, so both flows treat
    unsaved work identically and the logic exists exactly once.

    Every save already under way is finished first (save_session: FINISHING
    NOW -- the explicit policy for leaving a document): a Save asked for is
    never dropped by the replacement, and the dirtiness read next is the
    document's after it.  The Save chosen here runs at once
    (SaveDocCommand.save_now), so its outcome is known before this returns."""
    coordinator = getattr(ctx, "save_coordinator", None)
    if coordinator is not None:
        try:
            if not coordinator.finish_all():
                return False
        except Exception:
            return False
    try:
        dirty = ctx.document.is_dirty()
    except Exception:
        # Cannot read dirtiness -> abort rather than assume clean (finding
        # #13, 2026-09-02 audit).  This function's own docstring already
        # promises every failure path errs on the safe side; the other
        # three guards below already return False on exception, so this
        # now matches them instead of being the one path that silently
        # authorised replacing a document whose dirty state could not even
        # be determined.
        return False
    if not dirty:
        return True
    try:
        resp = QMessageBox.question(
            parent, title,
            "The current document has unsaved changes.\n\n"
            "Save them before continuing?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save)
    except Exception:
        return False
    if resp == QMessageBox.Discard:
        return True
    if resp == QMessageBox.Save:
        if ctx.paste_pending():
            # A bulk paste is still being paginated: the save waits for it
            # (SaveDocCommand), so the document is not saved yet and is not
            # left behind.
            try:
                SaveDocCommand(ctx).execute()
            except Exception:
                pass
            ctx.status("%s: the paste is still being paginated -- the "
                       "document is saved when it finishes; try again then"
                       % title)
            return False
        try:
            SaveDocCommand(ctx).save_now()
        except Exception:
            return False
        # The save is complete only if the document is now clean; a cancelled
        # Save-As or a write failure leaves it dirty -> abort rather than lose it.
        try:
            return not ctx.document.is_dirty()
        except Exception:
            return False
    # Cancel, or the dialog closed some other way -> abort.
    return False


class _DocumentLoadWorker(QThread):
    """Runs the blocking parts of opening a project -- reading/parsing the file
    and rebuilding the Document -- on a worker thread so the UI thread stays
    free to paint the "Loading Document" progress bar.

    The Document engine is Qt-free, so building a document off the UI thread
    carries no widget-affinity hazard; this worker touches no Qt widget.  It
    reports reconstruction progress through Document.from_dict's ``progress``
    hook (delivered to the UI thread by the queued ``progress`` signal) and
    hands the finished document back via ``done``.  A failure is reported via
    ``failed`` tagged with the phase it happened in ("read" or "parse") so the
    caller reproduces the exact per-phase status messages of the original
    synchronous open.  run() returns as soon as the work finishes, so the
    thread needs no event loop of its own -- a plain wait() joins it.

    PROGRESS, COALESCED.  ``progress`` is emitted for the first page, then at
    most once every PROGRESS_INTERVAL_S, and always for the last page -- not
    for every page.  Each emission is a queued call into Python on the GUI
    thread, which must take the interpreter from this thread (rebuilding the
    document in Python) to run it, and Qt delivers every queued call pending
    in one turn of the event loop: one per page of a 277-page document left
    the GUI thread's event loop held 135-211 ms at a time on the test
    machine, waiting for the interpreter call after call.  The bar shows the
    same first and last values; between them it moves at most every
    PROGRESS_INTERVAL_S, finer than the eye follows.
    """

    PROGRESS_INTERVAL_S = 0.05

    progress = Signal(int, int)     # (pages_done, total_pages)
    done = Signal(object, object)   # (reconstructed Document, exact revision)
    failed = Signal(object, str)    # (exception, phase)

    def __init__(self, path, max_bytes, *, repository=None,
                 resource_policy=DEFAULT_DOCUMENT_RESOURCE_POLICY,
                 import_limits=DEFAULT_IMPORT_LIMITS):
        super().__init__()
        self._path = path
        self._max_bytes = max_bytes
        # Workbench media import: when a repository is supplied AND the file is
        # a package, run() reads it via load_package, stages its verified asset
        # blobs into this repository, and populates the rebuilt document's
        # manifest. None (a headless/legacy caller) keeps the JSON-only path.
        self._repository = repository
        self._resource_policy = resource_policy
        self._import_limits = import_limits
        # When progress was last emitted (time.monotonic), None before the
        # first emission (see PROGRESS, COALESCED).
        self._progress_emitted_at = None
    def _report_progress(self, done, total):
        """Document.from_dict's progress hook, on this thread: emit
        ``progress`` for the first page, the last page, and otherwise only
        once PROGRESS_INTERVAL_S has passed since the last emission (see
        PROGRESS, COALESCED)."""
        now = time.monotonic()
        last = self._progress_emitted_at
        if (last is None or done >= total
                or now - last >= self.PROGRESS_INTERVAL_S):
            self._progress_emitted_at = now
            self.progress.emit(done, total)

    def run(self):
        manifest_assets = ()
        try:
            if self._repository is not None and looks_like_package(self._path):
                # Package .mono: read + validate the whole package and stage
                # every verified asset blob into the session repository through
                # project_package.load_package_with_revision -- the one routine
                # Open uses when it also needs an exact conflict baseline;
                # compatibility package readers delegate to the same loader,
                # reader (open, crash recovery, version restore) shares, which
                # stages while its reader is open and always closes it. It
                # returns the document dict and the immutable descriptors.
                data, manifest_assets, loaded_revision = \
                    load_package_with_revision(
                    self._path, self._repository,
                    resource_policy=self._resource_policy,
                    import_limits=self._import_limits)
            else:
                # Legacy JSON .mono (unchanged): bounded JSON payload read.
                data = read_json_bounded(self._path, max_bytes=self._max_bytes)
                loaded_revision = document_revision(data)
        except Exception as ex:
            self.failed.emit(ex, "read")
            return
        try:
            new_doc = Document.from_dict(data, progress=self._report_progress)
            # Populate the rebuilt document's manifest from the package's
            # descriptors: from_dict builds it empty because the manifest lives
            # in the package's manifest.json, not document.json. Empty tuple for
            # a legacy JSON load, so this is a no-op there.
            for asset in manifest_assets:
                new_doc.asset_manifest.add(asset)
        except Exception as ex:
            self.failed.emit(ex, "parse")
            return
        self.done.emit(new_doc, loaded_revision)


class OpenDocCommand(Command):
    """
    Open a saved project from Monolith's local Projects folder.  Lists
    the .mono files there in an in-app browser (newest first) -- no OS
    file dialog.  Replaces the current document state in place via
    Document.replace_state_from() so existing subscribers (renderer,
    CompilerProxy) keep their draft_buffer reference valid.

    The picker also offers Delete Project and, via a NEW_PROJECT sentinel,
    New Project -- the latter delegated to NewDocCommand.  Before the current
    document is replaced (on open or new), a Save / Discard / Cancel guard runs
    at the moment of the action (_confirm_leave_current), so unsaved work is
    never lost.
    """
    name = "OPEN_DOC"
    readiness = CANONICAL_ONLY

    # Progress units reserved at the end of the "Loading Document" range for the
    # main-thread finalize phase (adopt the document, then first paint).  The
    # worker's per-page reconstruction fills 0..N; the finalize advances N..100%,
    # so the bar reaches 100% when the page is on screen -- not when the worker
    # ends, which previously closed the bar into a visible gap before the page.
    _FINALIZE_TICKS = 2

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        # C-02 (2026-09-11 audit) fix: refuse to start a second load while
        # one is already in flight, rather than let two overlapping loads
        # race to decide which finalize wins. Checked before anything else
        # so a refused call touches no state at all -- not even lifecycle.
        if self._x._open_in_progress:
            self._x.status("Open: another load is already in progress")
            return
        # Default outcome until a project is actually opened or created: every
        # cancel/error branch below returns with this in place, so the welcome
        # gate keeps the welcome up unless a real open/new occurs. The
        # NEW_PROJECT branch delegates to NewDocCommand, which sets "new".
        _set_lifecycle(self._x, "cancelled")
        parent = self._x.parent_window()

        # List saved projects from the local Projects folder (newest
        # first) and let the user pick one from an in-app browser --
        # no OS file dialog.
        pdir = projects_dir()
        try:
            names = [f for f in os.listdir(pdir)
                     if f.lower().endswith(".mono")]
        except Exception:
            names = []
        # Note: an empty list is NOT an early exit any more. The picker still
        # opens (showing "No saved projects yet") so the user can start a fresh
        # project with the New Project button even before any project exists.

        entries = []
        for fn in names:
            full = os.path.join(pdir, fn)
            try:
                mtime = os.path.getmtime(full)
            except Exception:
                mtime = 0.0
            entries.append((fn, full, mtime))
        entries.sort(key=lambda e: e[2], reverse=True)

        # Build (label, path) rows for the picker; the label shows the
        # project name and when it was last saved.
        rows = []
        for fn, full, mtime in entries:
            base = os.path.splitext(fn)[0]
            try:
                when = time.strftime("%Y-%m-%d %H:%M",
                                     time.localtime(mtime))
            except Exception:
                when = ""
            label = f"{base}    \u00b7    {when}" if when else base
            rows.append((label, full))

        from .protected_copy_store import list_recoveries

        for recovery in list_recoveries():
            try:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(recovery.stat().st_mtime))
            except OSError:
                continue
            rows.append((f"Protected autosave · {when}", os.fspath(recovery)))

        try:
            from monolith_qt.project_picker import ProjectPicker
            result = ProjectPicker.pick(
                parent, rows, delete_fn=self._delete_projects)
        except Exception as ex:
            self._on_failure("project browser failed", ex)
            return

        # New Project: delegate to the first-class NewDocCommand (NEW_DOC),
        # which owns the fresh-document logic and its own Save/Discard/Cancel
        # guard. Routing through it -- rather than duplicating replace_state_from
        # here -- keeps 'start a new project' in ONE place, reachable identically
        # from this button and from any future menu / shortcut.
        if result is ProjectPicker.NEW_PROJECT:
            NewDocCommand(self._x).execute()
            return

        if not result:
            self._x.status("Open: cancelled")
            return
        path = result

        from monolith_core.protected_project import is_protected_project

        try:
            if is_protected_project(path):
                from .protected_editor import open_protected_editor

                open_protected_editor(parent, path)
                return
        except (OSError, ValueError) as ex:
            self._on_failure("could not open project", ex)
            return

        # Guard at the destructive moment -- opening a project replaces the
        # current document, so offer Save / Discard / Cancel first. A cancelled
        # save (or Cancel) keeps the current document untouched.
        if not _confirm_leave_current(self._x, parent, "Open Project"):
            self._x.status("Open: cancelled (current document kept)")
            return

        # C-02 (2026-09-11 audit) fix: the load below runs a nested Qt event
        # loop (_load_with_progress), so the live document the guard above
        # just confirmed safe to replace can still be edited -- by real
        # keyboard input before the progress dialog appears (it is
        # deliberately hidden for the first second), or by a timer-driven
        # writer for as long as the load takes. Capture the document's
        # current edit generation now, immediately after the only point so
        # far where replacing it was confirmed safe, so finalize can detect
        # whether that confirmation is still valid once the load completes.
        confirmed_generation = self._x.document.edit_generation()
        # Operation token: refuse a second overlapping load rather than let
        # two finalizes race to decide which loaded document wins (the
        # picker/menu action can re-dispatch OPEN_DOC while this call is
        # still inside the event loop below). Always cleared in the finally,
        # so a failure here can never wedge every future Open/New.
        self._x._open_in_progress = True
        # Hold the shared edit barrier (already consulted by voice dictation
        # and the format painter) for the whole load+commit window, so those
        # specific writers defer their edit rather than attempting one mid-
        # load. None-safe: an unwired ctx (headless/tests) is a no-op, same
        # as PageView's own optional hold.
        _barrier = self._x.edit_barrier
        if _barrier is not None:
            _barrier.acquire()
        try:
            # Read + rebuild off the UI thread so a large project shows a live
            # "Loading Document" progress bar instead of a frozen window.  The
            # helper spins a local event loop, so this call still returns only once
            # the load is complete: the command stays synchronous to its callers
            # (the startup welcome gate and the menu dispatch both read the outcome
            # immediately after execute() returns).  The per-phase error handling
            # below is byte-for-byte the original read-vs-parse classification.
            # Adopt + first-paint the loaded document INSIDE the finalize step below,
            # which runs while the "Loading Document" bar is still up (see
            # _load_with_progress), so the bar reaches 100% at the moment the page is
            # laid out and on screen rather than when reconstruction ended.  The dict
            # flag carries success out of the closure without widening its signature;
            # the returned doc is consumed inside finalize, so it is not rebound here.
            finalized = {"ok": False, "refresh_ok": True}

            def _finalize(new_doc, tick):
                # Mutate the existing document in place so subscribers keep their
                # references; then redraw.  ``tick`` advances the reserved tail one
                # step per phase so the last step lands on 100%.  Error handling is
                # unchanged for adoption: a failed replacement reports "replace
                # failed" and leaves the lifecycle "cancelled".  A repaint
                # failure cannot roll the adopted model back safely; retain and
                # bind that model, but carry the partial outcome to the final
                # status instead of reporting an unqualified success.
                #
                # C-02 (2026-09-11 audit) fix: if the document's edit generation
                # moved since confirmed_generation was captured, something edited
                # the live document during the load -- re-run the SAME leave guard
                # against its actual current (necessarily dirty) state before
                # deciding whether this load may still replace it. Declining (or a
                # failed Save) abandons the loaded document untouched, leaving the
                # live edit exactly as the user left it. Nothing yields to the
                # event loop between a successful re-confirmation and the adoption
                # call below, so no further check is needed once it passes.
                if self._x.document.edit_generation() != confirmed_generation:
                    if not _confirm_leave_current(
                            self._x, parent, "Open Project"):
                        self._x.status(
                            "Open: cancelled (document changed while loading)")
                        return
                try:
                    self._x.document.replace_state_from(new_doc)
                except Exception as ex:
                    self._on_failure("replace failed", ex)
                    return
                tick()
                refreshed = self._x.repaint()
                tick()
                finalized["ok"] = True
                finalized["refresh_ok"] = refreshed is not False

            self._x.notify_project_checkpoint("opening", path, None, None)
            _, loaded_revision, error, phase = self._load_with_progress(
                parent, path, _finalize)
        finally:
            self._x._open_in_progress = False
            if _barrier is not None:
                _barrier.release()
        if error is not None:
            if phase == "read":
                if isinstance(error, json.JSONDecodeError):
                    self._on_failure("not a valid Monolith document", error)
                else:
                    self._on_failure("read failed", error)
            elif isinstance(error, ValueError):
                # Schema / version errors carry a clean message already.
                self._x.status(f"Open: {error}")
            else:
                self._on_failure("parse failed", error)
            return
        if not finalized["ok"]:
            # replace_state_from failed inside finalize; _on_failure already
            # reported it and the lifecycle stays "cancelled".
            return

        # Bind the project to the revision calculated from the exact payload
        # that produced ``new_doc``. The pathname may have been atomically
        # replaced while parsing or repainting; rereading it here would pair
        # the displayed older document with the replacement's newer revision
        # and silently authorize overwriting that replacement on the next
        # save. A completed load is required to carry a real baseline.
        if not isinstance(loaded_revision, str) or not loaded_revision:
            self._on_failure(
                "loaded document has no concurrency revision",
                RuntimeError("document loader omitted its logical revision"))
            return
        self._x._last_known_revision = loaded_revision
        self._x._last_save_path = path
        _set_lifecycle(self._x, "opened")
        doc = self._x.document
        self._x.notify_project_checkpoint("opened", path, doc.persist_lineage(),
                                          doc.persist_generation())
        if finalized["refresh_ok"]:
            self._x.status(f"Open: loaded {os.path.basename(path)}")
        else:
            self._x.status(
                "Open: document loaded, but its display refresh failed; "
                "details were recorded")

    def _load_with_progress(self, parent, path, finalize):
        """Read and rebuild the project at ``path`` on a worker thread, showing a
        "Loading Document" progress bar only if the open takes longer than one
        second. Returns ``(new_doc, loaded_revision, error, phase)``. The
        revision belongs to the exact payload that produced ``new_doc``;
        failure returns ``(None, None, exception, "read"|"parse")``.

        A local event loop keeps the UI painting while the worker runs, so the
        bar animates truthfully and this method returns only once the load has
        finished -- preserving the synchronous open contract the callers rely
        on.  Projects that load within a second never show the bar.  The bar's
        appearance is driven by an explicit one-second timer (Qt's own auto-show
        heuristic, unreliable for an initially-indeterminate range, is disabled
        via a very large minimum duration).
        """
        worker = _DocumentLoadWorker(
            path, DEFAULT_DOCUMENT_RESOURCE_POLICY.max_file_bytes,
            repository=self._x.asset_repository)
        outcome = {"doc": None, "revision": None,
                   "error": None, "phase": None}
        loop = QEventLoop()

        dlg = QProgressDialog(parent)
        dlg.setLabelText("Loading Document")
        dlg.setWindowTitle("Loading Document")
        dlg.setCancelButton(None)
        dlg.setRange(0, 0)
        dlg.setMinimumDuration(10_000_000)  # neutralise Qt's own auto-show
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.hide()
        if parent is not None:
            dlg.setWindowModality(Qt.WindowModal)

        show_timer = QTimer()
        show_timer.setSingleShot(True)
        show_timer.setInterval(1000)
        show_timer.timeout.connect(dlg.show)

        base = {"total": 0}

        def on_progress(done, total):
            # Reserve the last _FINALIZE_TICKS units for the main-thread finalize
            # phase so the worker's reconstruction fills the bar only to just
            # short of full; the finalize below advances it the rest of the way.
            if total > 0:
                want = total + self._FINALIZE_TICKS
                if dlg.maximum() != want:
                    dlg.setMaximum(want)
                    base["total"] = total
            dlg.setValue(done)

        def on_done(doc, loaded_revision):
            outcome["doc"] = doc
            outcome["revision"] = loaded_revision
            loop.quit()

        def on_failed(ex, phase):
            outcome["error"] = ex
            outcome["phase"] = phase
            loop.quit()

        worker.progress.connect(on_progress)
        worker.done.connect(on_done)
        worker.failed.connect(on_failed)

        show_timer.start()
        # The rebuild hands the interpreter to the GUI thread promptly while
        # this loop runs the window's events (foreground: A REBUILD).
        with switch_interval(REBUILD_SWITCH_INTERVAL_S):
            worker.start()
            loop.exec()

        show_timer.stop()

        if (outcome["doc"] is not None and outcome["error"] is None
                and (not isinstance(outcome["revision"], str)
                     or not outcome["revision"])):
            outcome["doc"] = None
            outcome["error"] = RuntimeError(
                "document loader omitted its logical revision")
            outcome["phase"] = "read"

        # Finalize on the main thread with the bar STILL VISIBLE, advancing it
        # through the reserved tail so 100% coincides with the document
        # appearing.  Only on a clean load; a read/parse failure returns the
        # error untouched for the caller's per-phase handling.  A hidden bar (a
        # sub-second open that never showed) makes setValue/repaint no-ops, so
        # fast opens are unaffected.
        if outcome["doc"] is not None and outcome["error"] is None:
            step = {"i": 0}

            def tick():
                step["i"] += 1
                m = dlg.maximum()
                if m > 0:
                    dlg.setValue(min(base["total"] + step["i"], m))
                    dlg.repaint()

            finalize(outcome["doc"], tick)
            # Guarantee the bar lands on 100% before it closes, independent of
            # how many finalize ticks ran.
            if dlg.maximum() > 0:
                dlg.setValue(dlg.maximum())
                dlg.repaint()

        dlg.close()
        dlg.deleteLater()
        worker.wait()
        return (outcome["doc"], outcome["revision"], outcome["error"],
                outcome["phase"])

    def _delete_projects(self, paths):
        """Remove the given project files from disk.  Returns the list of
        paths actually deleted.  If a deleted project was the one the
        current document is bound to (for silent re-save), that binding is
        cleared so the next Save asks for a fresh name.  Called by
        ProjectPicker; kept here so file/controller logic stays in the
        command layer (Constitution §1)."""
        import sys
        import traceback
        deleted = []
        for p in paths:
            try:
                os.remove(p)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                continue
            deleted.append(p)
            try:
                if getattr(self._x, "_last_save_path", None) == p:
                    self._x._last_save_path = None
                    self._x._last_known_revision = None
            except Exception:
                pass
            # A deleted project must leave NO history behind: purge its dated
            # snapshot timeline (<Projects>/.snapshots/<stem>/) so a new project
            # later reusing the same name starts from an empty history instead of
            # inheriting the deleted one's versions.  Uses the SAME projects root
            # the save path records under and the version browser reads from.
            # Best-effort and isolated -- the file is already gone and timeline
            # cleanup is auxiliary to the delete exactly as recording is
            # auxiliary to the save -- so a purge failure is logged, never
            # allowed to abort the deletion.
            try:
                _snapshots.purge(projects_dir(create=False), p)
            except Exception:
                traceback.print_exc(file=sys.stderr)
        if deleted:
            n = len(deleted)
            self._x.status(
                "Deleted 1 project" if n == 1 else f"Deleted {n} projects")
        return deleted

    def _on_failure(self, what, ex):
        import sys
        import traceback
        # P2-L-02 (2026-09-07 audit, Part 2): three of this method's five
        # callers (the read/parse/schema branches below) report a failure
        # captured on the _DocumentLoadWorker thread and handed back through
        # a Qt queued signal -- by the time it reaches here the CURRENT
        # thread's own exception context (what bare print_exc() reads via
        # sys.exc_info()) has long since ended, so it printed "NoneType:
        # None" regardless of what `ex` actually was, exactly as the audit
        # reproduced. print_exception(ex, ...) logs the exception object
        # this method was actually passed -- its own __traceback__, which
        # DOES survive the thread hand-off intact -- so it is correct
        # whether the caller is synchronous or deferred, with no dependency
        # on which thread's ambient state happens to still be live.
        traceback.print_exception(ex, file=sys.stderr)
        self._x.status(f"Open: {what} -- {type(ex).__name__}: {ex}")


class NewDocCommand(Command):
    """
    Start a fresh, blank project in place -- the document-lifecycle peer of
    OpenDocCommand / SaveDocCommand, and the first first-class 'new document'
    command (before it, the only way to a blank page was relaunching Monolith).

    A fresh Document() is exactly the blank state the app builds at startup, and
    Document.replace_state_from() adopts it through the SAME in-place swap Open
    uses -- so renderer / CompilerProxy subscribers keep their draft_buffer
    references, the undo/redo history is cleared to a clean baseline, and the
    document is marked clean.  The bound save path is cleared so the next Save
    asks for a new name rather than overwriting the project just left.

    Unsaved work is guarded with Save / Discard / Cancel through the shared
    _confirm_leave_current helper, so New can never silently lose changes.
    Registered as NEW_DOC and dispatchable from anywhere the registry reaches:
    the Open dialog's New Project button routes here today, and a future menu or
    shortcut reuses it unchanged.
    """
    name = "NEW_DOC"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        # C-02 (2026-09-11 audit) fix: refuse to replace the document while
        # an OpenDocCommand load is in flight -- otherwise that load's
        # finalize would later overwrite this fresh blank document out from
        # under the user with no warning, exactly the "overlapping
        # operations finalize out of order" failure mode the C-02 fix
        # closes for overlapping Opens. NewDocCommand itself has no
        # asynchronous gap of its own (this call replaces the document
        # synchronously below), so it only needs to check the token, never
        # set it.
        if self._x._open_in_progress:
            self._x.status("New: an Open is already loading a project")
            return
        _set_lifecycle(self._x, "cancelled")
        parent = self._x.parent_window()
        if not _confirm_leave_current(self._x, parent, "New Project"):
            self._x.status("New project: cancelled (current document kept)")
            return
        try:
            self._x.document.replace_state_from(Document())
        except Exception as ex:
            self._on_failure("new project failed", ex)
            return
        try:
            self._x._last_save_path = None
            self._x._last_known_revision = None
        except Exception:
            pass
        refreshed = self._x.repaint()
        _set_lifecycle(self._x, "new")
        if refreshed is False:
            self._x.status(
                "New project: blank document created, but its display "
                "refresh failed; details were recorded")
        else:
            self._x.status("New project: blank document")

    def _on_failure(self, what, ex):
        import sys
        import traceback
        traceback.print_exc(file=sys.stderr)
        self._x.status(f"New: {what} -- {type(ex).__name__}: {ex}")


# ExportPdfCommand moved to monolith_qt.export_pdf_command (M-02,
# 2026-09-11 audit fix) -- 5,449 of this module's 10,957 lines and 86 methods.
# Export and import conversion are action-specific, so loading that module while
# constructing an ordinary blank window needlessly imports the complete import /
# OCR / export graph.  The registry entry below loads its real command on first
# execution.  Module __getattr__ preserves the established public facade:
# ``from monolith_qt.commands import ExportPdfCommand`` still receives the real
# class itself, with all class/static methods and identity unchanged.
_export_pdf_facade_lock = threading.Lock()


def __getattr__(name):
    if name != "ExportPdfCommand":
        raise AttributeError("module %r has no attribute %r" % (__name__, name))
    with _export_pdf_facade_lock:
        command_class = globals().get("ExportPdfCommand")
        if command_class is None:
            command_class = importlib.import_module(
                "monolith_qt.export_pdf_command").ExportPdfCommand
            globals()["ExportPdfCommand"] = command_class
    return command_class


class _LazyExportPdfCommand(Command):
    """Registry placeholder that constructs the export command on first use."""

    name = "EXPORT_PDF"
    readiness = GLOBAL_LAYOUT_EXACT
    wait_label = "Export PDF"

    def __init__(self, ctx):
        self._ctx = ctx
        self._delegate = None

    def execute(self):
        if self._delegate is None:
            command_class = importlib.import_module(
                "monolith_qt.export_pdf_command").ExportPdfCommand
            self._delegate = command_class(self._ctx)
        return self._delegate.execute()


class CheckDocumentCommand(Command):
    """Run the in-canvas compiler-diagnostics check (F7 / palette / button).

    Read-only with respect to the document: it asks the window-owned
    DiagnosticsController -- wired onto the context as ``diagnostics_runner`` --
    to compile the document, resolve the diagnostics back to source glyphs, and
    show the diagnostics panel. The controller owns the compile/poll/overlay; the
    command is just the registry entry point so the shortcut, the palette and any
    future button share one path. Degrades gracefully when no controller is wired
    (headless, or before the UI exists)."""

    name = "CHECK_DOCUMENT"
    readiness = GLOBAL_LAYOUT_EXACT
    wait_label = "Check Document"

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        runner = getattr(self._x, "diagnostics_runner", None)
        if callable(runner):
            try:
                runner()
                return
            except Exception as ex:
                self._x.status(f"Check Document: failed ({ex})")
                return
        self._x.status("Check Document: unavailable")


class CheckNotationCommand(Command):
    """Run the notation-consistency lint (F8 / palette / button).

    Read-only and compile-free: it asks the window-owned NotationController --
    wired onto the context as ``notation_runner`` -- to scan the document for
    mixed Greek variant forms (e.g. both 'epsilon' and its variant glyph) and
    show the notation panel. The controller owns the scan/overlay; the command is
    just the registry entry point so the shortcut, the palette and any future
    button share one path. Degrades gracefully when no controller is wired."""

    name = "CHECK_NOTATION"
    readiness = GLOBAL_LAYOUT_EXACT
    wait_label = "Check Notation"

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        runner = getattr(self._x, "notation_runner", None)
        if callable(runner):
            try:
                runner()
                return
            except Exception as ex:
                self._x.status(f"Check Notation: failed ({ex})")
                return
        self._x.status("Check Notation: unavailable")


class CheckAccessibilityCommand(Command):
    """Run the accessibility lint (palette / command).

    Read-only and compile-free: it asks the window-owned AccessibilityController
    -- wired onto the context as ``accessibility_runner`` -- to scan the document
    for placed images missing non-decorative alt text and show the findings panel.
    The controller owns the scan/panel; the command is just the registry entry
    point so the palette and any future button or shortcut share one path.
    Degrades gracefully when no controller is wired (headless, or before the UI
    exists).
    """

    name = "CHECK_ACCESSIBILITY"
    readiness = GLOBAL_LAYOUT_EXACT
    wait_label = "Check Accessibility"

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        runner = getattr(self._x, "accessibility_runner", None)
        if callable(runner):
            try:
                runner()
                return
            except Exception as ex:
                self._x.status("Check Accessibility: failed (%s)" % ex)
                return
        self._x.status("Check Accessibility: unavailable")


class CheckLatexFontsCommand(Command):
    name = "CHECK_LATEX_FONTS"
    readiness = CANONICAL_ONLY
    # Canonical LaTeX family names to probe -- verbatim from the
    # constitution CheckLatexFontsCommand.LATEX_FAMILY_NAMES (kept in sync
    # with the LATEX_FONTS picker in format_bar.py).
    LATEX_FAMILY_NAMES = (
        "Latin Modern Roman",
        "Latin Modern Sans",
        "Latin Modern Mono",
        "CMU Serif",
        "TeX Gyre Termes",
        "TeX Gyre Pagella",
        "TeX Gyre Bonum",
        "TeX Gyre Schola",
        "TeX Gyre Heros",
        "TeX Gyre Cursor",
        "STIX Two Text",
        "STIX",
    )

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        from PySide6.QtGui import QFontDatabase
        try:
            installed = set(QFontDatabase.families())
        except Exception:
            installed = set()
        any_installed = any(
            name in installed for name in self.LATEX_FAMILY_NAMES)
        bundled_count = 0
        fdir = self._x.fonts_dir
        if fdir and os.path.isdir(fdir):
            for f in os.listdir(fdir):
                if f.lower().endswith((".ttf", ".otf", ".ttc")):
                    bundled_count += 1
        info = {
            "any_installed": any_installed,
            "any_bundled": bundled_count > 0,
            "bundled_count": bundled_count,
        }
        self._x.status(
            f"CHECK_LATEX_FONTS: installed={any_installed}, "
            f"bundled={bundled_count}")
        return info


class InstallLatexFontsCommand(Command):
    name = "INSTALL_LATEX_FONTS"
    readiness = CANONICAL_ONLY

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        fdir = self._x.fonts_dir
        if not fdir or not os.path.isdir(fdir):
            self._x.status("INSTALL_LATEX_FONTS: no bundled fonts to install")
            return {"installed": 0}
        files = [f for f in os.listdir(fdir)
                 if f.lower().endswith((".ttf", ".otf"))]
        # Register the bundled fonts with Qt so they're usable this session.
        from PySide6.QtGui import QFontDatabase
        installed = 0
        for f in files:
            try:
                if QFontDatabase.addApplicationFont(
                        os.path.join(fdir, f)) != -1:
                    installed += 1
            except Exception:
                continue
        self._x.status(f"INSTALL_LATEX_FONTS: registered {installed} font(s)")
        return {"installed": installed}


class ToggleVoiceCommand(Command):
    """Start/stop voice listening.  Holds the VoiceController (created after
    the registry, in the window) and flips it.  Status feedback comes from the
    controller itself; this is just a registry entry so voice toggles through
    the same path as the ribbon and keyboard (Constitution §6 / input
    agnosticism).

    NOTE: this command is NOT built by build_registry (which assembles the 44
    base commands with cls(ctx)). It needs the live VoiceController, so the
    controller registers it under "TOGGLE_VOICE" at startup -- making it the
    45th command in the running registry, exactly as the constitution does."""
    name = "TOGGLE_VOICE"
    readiness = CANONICAL_ONLY

    def __init__(self, voice_controller, status_setter=None):
        self._voice = voice_controller
        self._status = status_setter

    def execute(self):
        try:
            self._voice.toggle()
        except Exception:
            if self._status:
                self._status("Voice toggle failed")


class AssistantSearchCommand(Command):
    """Run the research assistant's current query.  Holds the
    AssistantController (created after the registry, in the window) and triggers
    a search through it.  Like TOGGLE_VOICE, this is a registry entry so the
    panel button, the keyboard, and (in future) voice all drive the same path
    (Constitution §6 / input agnosticism); the AssistantController registers it
    under "ASSISTANT_SEARCH" at startup, NOT build_registry.  Status feedback
    comes from the controller itself (it reads the panel inputs and reports on
    the status line); the guard here only protects against an unexpected
    fault so a dispatch can never take the window down."""
    name = "ASSISTANT_SEARCH"
    readiness = CANONICAL_ONLY

    def __init__(self, controller, status_setter=None):
        self._assistant = controller
        self._status = status_setter

    def execute(self):
        try:
            self._assistant.search()
        except Exception:
            if self._status:
                self._status("Research search failed")


class AssistantFocusCommand(Command):
    """Put the keyboard focus in the research panel's search box.  This is the
    target of the window's Ctrl+Shift+F shortcut (Ctrl+F is taken by FIND), and
    is registered by the AssistantController at startup like the other
    ASSISTANT_* commands."""
    name = "ASSISTANT_FOCUS"
    readiness = CANONICAL_ONLY

    def __init__(self, controller, status_setter=None):
        self._assistant = controller
        self._status = status_setter

    def execute(self):
        try:
            self._assistant.focus_search()
        except Exception:
            if self._status:
                self._status("Could not focus the research panel")


class AssistantClearCommand(Command):
    """Clear the research panel's results and abandon any in-flight search.
    Registered by the AssistantController at startup; available to the panel,
    the keyboard, and (in future) voice through the one registry path."""
    name = "ASSISTANT_CLEAR"
    readiness = CANONICAL_ONLY

    def __init__(self, controller, status_setter=None):
        self._assistant = controller
        self._status = status_setter

    def execute(self):
        try:
            self._assistant.clear()
        except Exception:
            if self._status:
                self._status("Could not clear the research panel")


class ShowShortcutSheetCommand(Command):
    """Open (or toggle) the keyboard-shortcut cheat sheet. The window supplies
    the opener and registers this at startup -- like the ASSISTANT_* commands --
    so the Ctrl+/ shortcut, the command palette and any future button share one
    path while the command layer stays decoupled from the sheet widget."""
    name = "SHOW_SHORTCUTS"
    readiness = CANONICAL_ONLY

    def __init__(self, opener, status_setter=None):
        self._opener = opener
        self._status = status_setter

    def execute(self):
        try:
            self._opener()
        except Exception:
            if self._status:
                self._status("Could not open the shortcut sheet")


class ShowPreferencesCommand(Command):
    """Open the Preferences window. The window supplies the opener and
    registers this at startup -- like the ASSISTANT_* commands -- so the Ctrl+,
    shortcut, the command palette and any future button share one path while
    the command layer stays decoupled from the dialog."""
    name = "SHOW_PREFERENCES"
    readiness = CANONICAL_ONLY

    def __init__(self, opener, status_setter=None):
        self._opener = opener
        self._status = status_setter

    def execute(self):
        try:
            self._opener()
        except Exception:
            if self._status:
                self._status("Could not open Preferences")


class ShowShortcutEditorCommand(Command):
    """Open the custom keyboard-shortcut editor (WP-10.1). The window supplies
    the opener and registers this at startup -- like SHOW_PREFERENCES -- so the
    command palette and any future button share one path while the command
    layer stays decoupled from the dialog."""
    name = "SHOW_SHORTCUT_EDITOR"
    readiness = CANONICAL_ONLY

    def __init__(self, opener, status_setter=None):
        self._opener = opener
        self._status = status_setter

    def execute(self):
        try:
            self._opener()
        except Exception:
            if self._status:
                self._status("Could not open the shortcut editor")


class ShowLiveCollabCommand(Command):
    """Open the window-owned collaboration panel through the command registry."""
    name = "SHOW_LIVE_COLLAB"
    readiness = CANONICAL_ONLY

    def __init__(self, opener):
        self._opener = opener

    def execute(self):
        self._opener()


class _ShortcutMutationCommand(Command):
    """Shared machinery for the three commands that change the override map.

    Each one reads the CURRENT settings from disk, applies its change, writes
    the file back, and only then hands the saved Settings to the window's
    applier -- the same read-modify-write shape the page-rail toggle and the
    theme chooser already use. Persisting before applying is deliberate: if the
    live rebind fails, the user's choice still survives the next launch.

    Validation is NOT duplicated here. monolith_qt.keybindings owns the single
    definition of what makes a rebind legal, and this delegates to it, so the
    dialog and the command layer can never drift into disagreeing about which
    chords are allowed."""
    name = "SHORTCUT_MUTATION"
    readiness = CANONICAL_ONLY

    def __init__(self, applier, status_setter=None):
        self._applier = applier
        self._status = status_setter

    def _report(self, message):
        if self._status:
            self._status(message)

    def _persist(self, mutate):
        """Load, let `mutate` transform the override dict, save, apply.

        `mutate` returns the new mapping, or None to abandon the change (an
        invalid chord, or nothing to do). Returns True only when the file was
        written, the mapping changed, and the running window applied it; a
        persisted change that needs a restart returns False truthfully."""
        try:
            from dataclasses import replace
            from monolith_core.settings import (
                load_settings, save_settings, overrides_mapping,
                overrides_tuple,
            )
        except Exception as exc:
            record_exception("shortcut_settings", "load_dependencies", exc)
            self._report("Could not reach the settings store")
            return False
        try:
            current = load_settings()
            before = overrides_mapping(current)
            after = mutate(dict(before))
            if after is None:
                return False
            if overrides_tuple(after) == overrides_tuple(before):
                return False
            updated = replace(current,
                              shortcut_overrides=overrides_tuple(after))
            if not save_settings(updated, current):
                self._report("Could not save the shortcut change")
                return False
        except Exception as exc:
            record_exception("shortcut_settings", "persist", exc)
            self._report("Could not save the shortcut change")
            return False
        try:
            applied = self._applier(updated)
        except Exception as exc:
            record_exception("shortcut_settings", "apply_live", exc)
            self._report(
                "Shortcut saved, but could not apply until restart")
            return False
        if applied is False:
            self._report(
                "Shortcut saved, but could not apply until restart")
            return False
        return True


class SetShortcutCommand(_ShortcutMutationCommand):
    """Bind `command` to `chord`, refusing anything monolith_qt.keybindings
    rejects. A refusal is reported to the user at the moment of assignment --
    never accepted now and silently dropped at the next launch."""
    name = "SET_SHORTCUT"

    def execute(self, command=None, chord=None):
        if not command or not chord:
            self._report("No shortcut given")
            return False

        def mutate(overrides):
            try:
                from monolith_qt.keybindings import validate_override
            except Exception:
                self._report("Could not reach the bindings registry")
                return None
            canonical, reason = validate_override(command, chord, overrides)
            if reason:
                self._report(reason)
                return None
            overrides[command] = canonical
            return overrides

        return self._persist(mutate)


class ResetShortcutCommand(_ShortcutMutationCommand):
    """Drop one command's override so it returns to its shipped default."""
    name = "RESET_SHORTCUT"

    def execute(self, command=None):
        if not command:
            self._report("No shortcut given")
            return False

        def mutate(overrides):
            if command not in overrides:
                return None
            del overrides[command]
            return overrides

        return self._persist(mutate)


class ResetAllShortcutsCommand(_ShortcutMutationCommand):
    """Drop every override, returning the whole table to the shipped defaults.

    Emptying the map -- rather than writing the defaults back into it -- is the
    correct reset: the resolved table then IS the shipped table, byte for byte,
    instead of a copy that happens to agree with it today."""
    name = "RESET_ALL_SHORTCUTS"

    def execute(self):
        def mutate(overrides):
            if not overrides:
                return None
            return {}

        return self._persist(mutate)


class _ReadAloudCommand(Command):
    """Shared shape for the read-aloud transport commands.

    Each takes a bound callable from the controller and reports failure through
    the status bar rather than raising, matching every other window-owned
    command in this module."""
    name = "READ_ALOUD"
    readiness = CANONICAL_ONLY

    def __init__(self, action, status_setter=None, failure="Read-aloud failed"):
        self._action = action
        self._status = status_setter
        self._failure = failure

    def execute(self):
        try:
            return self._action()
        except Exception:
            if self._status:
                self._status(self._failure)
            return False


class ToggleReadAloudCommand(_ReadAloudCommand):
    """Start reading, or pause/resume an active read."""
    name = "TOGGLE_READ_ALOUD"

    def __init__(self, action, status_setter=None):
        _ReadAloudCommand.__init__(self, action, status_setter,
                                   "Could not start read-aloud")


class StopReadAloudCommand(_ReadAloudCommand):
    """Stop reading and clear the spoken-word highlight."""
    name = "STOP_READ_ALOUD"

    def __init__(self, action, status_setter=None):
        _ReadAloudCommand.__init__(self, action, status_setter,
                                   "Could not stop read-aloud")


class ReadFasterCommand(_ReadAloudCommand):
    """Step the reading speed up one preset, live."""
    name = "READ_FASTER"

    def __init__(self, action, status_setter=None):
        _ReadAloudCommand.__init__(self, action, status_setter,
                                   "Could not change the reading speed")


class ReadSlowerCommand(_ReadAloudCommand):
    """Step the reading speed down one preset, live."""
    name = "READ_SLOWER"

    def __init__(self, action, status_setter=None):
        _ReadAloudCommand.__init__(self, action, status_setter,
                                   "Could not change the reading speed")


class ShowReadAloudSettingsCommand(Command):
    """Open the read-aloud voice picker. Window-owned like SHOW_PREFERENCES."""
    name = "SHOW_READ_ALOUD_SETTINGS"
    readiness = CANONICAL_ONLY

    def __init__(self, opener, status_setter=None):
        self._opener = opener
        self._status = status_setter

    def execute(self):
        try:
            self._opener()
        except Exception:
            if self._status:
                self._status("Could not open the read-aloud settings")


class SetReadAloudSpeedCommand(Command):
    """Set the reading speed to one preset, by its index (slowest first), and
    keep it.  Window-owned like SHOW_READ_ALOUD_SETTINGS: the window supplies
    the setter, which saves the speed to the settings file and applies it to
    the running reader, so the choice survives a relaunch and the voice picker
    opens on it.  A dispatch without an index is a no-op."""
    name = "SET_READ_ALOUD_SPEED"
    readiness = CANONICAL_ONLY

    def __init__(self, setter, status_setter=None):
        self._setter = setter
        self._status = status_setter

    def execute(self, index=None):
        if index is None:
            return False
        try:
            return self._setter(int(index))
        except Exception:
            if self._status:
                self._status("Could not change the reading speed")
            return False


class ShowVersionBrowserCommand(Command):
    """Open (or toggle) the version-history timeline browser (Phase 8). The
    window supplies the opener and registers this at startup -- like the
    ASSISTANT_* commands -- so the Ctrl+Shift+H shortcut, the command palette
    and any future button share one path while the command layer stays
    decoupled from the browser widget."""
    name = "SHOW_VERSIONS"
    readiness = CANONICAL_ONLY

    def __init__(self, opener, status_setter=None):
        self._opener = opener
        self._status = status_setter

    def execute(self):
        try:
            self._opener()
        except Exception:
            if self._status:
                self._status("Could not open Version History")


class TogglePageRailCommand(Command):
    """Show or hide the page-rail thumbnail navigation strip (Phase 9). The
    window supplies the toggler and registers this at startup -- like the
    version-browser and ASSISTANT_* commands -- so the Ctrl+Shift+P shortcut,
    the command palette and any future button share one path while the command
    layer stays decoupled from the rail widget."""
    name = "TOGGLE_PAGE_RAIL"
    readiness = CANONICAL_ONLY

    def __init__(self, toggler, status_setter=None):
        self._toggler = toggler
        self._status = status_setter

    def execute(self):
        try:
            self._toggler()
        except Exception:
            if self._status:
                self._status("Could not toggle the page rail")


class ToggleFocusModeCommand(Command):
    """Enter or leave Focus mode -- the distraction-free view that hides the
    surrounding chrome so only the page and caret remain (Phase 12). The window
    supplies the toggler and registers this at startup -- like the page-rail,
    version-browser and ASSISTANT_* commands -- so the Ctrl+Shift+D chord, the
    command palette and any future button share one path while the command layer
    stays decoupled from the focus-mode controller."""
    name = "TOGGLE_FOCUS_MODE"
    readiness = CANONICAL_ONLY

    def __init__(self, toggler, status_setter=None):
        self._toggler = toggler
        self._status = status_setter

    def execute(self):
        try:
            self._toggler()
        except Exception:
            if self._status:
                self._status("Could not toggle Focus mode")


class ToggleNonPrintingMarksCommand(Command):
    """Show or hide the on-canvas non-printing marks -- the space dots, pilcrows
    and page-break marks (Phase 13). The window supplies the toggler and
    registers this at startup -- like the page-rail and focus-mode commands -- so
    the Ctrl+Shift+8 chord, the command palette and any future button share one
    path while the command layer stays decoupled from the page view. The marks
    are render-only and never affect the exported PDF."""
    name = "TOGGLE_NONPRINTING_MARKS"
    readiness = CANONICAL_ONLY

    def __init__(self, toggler, status_setter=None):
        self._toggler = toggler
        self._status = status_setter

    def execute(self):
        try:
            self._toggler()
        except Exception:
            if self._status:
                self._status("Could not toggle non-printing marks")


class CopyFormatCommand(Command):
    """Capture the character-appearance formatting from the current selection /
    caret (Phase 10, Format Painter -- Ctrl+Shift+C). The window supplies the
    copier and registers this at startup, so the shortcut, the palette and the
    ribbon share one path while the command layer stays decoupled from the
    controller."""
    name = "COPY_FORMAT"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, copier, status_setter=None):
        self._copier = copier
        self._status = status_setter

    def execute(self):
        try:
            self._copier()
        except Exception:
            if self._status:
                self._status("Could not copy formatting")


class ApplyFormatCommand(Command):
    """Apply the captured formatting to the current selection (Phase 10, Format
    Painter -- Ctrl+Shift+V). The window supplies the applier and registers this
    at startup."""
    name = "APPLY_FORMAT"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, applier, status_setter=None):
        self._applier = applier
        self._status = status_setter

    def execute(self):
        try:
            self._applier()
        except Exception:
            if self._status:
                self._status("Could not apply formatting")


class ToggleFormatPainterCommand(Command):
    """Arm or disarm the format-painter brush (Phase 10 -- the Edit Page button
    and the command palette). ``locked`` arms the brush for repeated selections
    (a double-click of the button); the default single activation arms a one-shot
    paint or disarms when already armed. The window supplies the toggler and
    registers this at startup."""
    name = "TOGGLE_FORMAT_PAINTER"
    readiness = CANONICAL_ONLY

    def __init__(self, toggler, status_setter=None):
        self._toggler = toggler
        self._status = status_setter

    def execute(self, locked=False):
        try:
            self._toggler(bool(locked))
        except Exception:
            if self._status:
                self._status("Could not toggle the format painter")


# ============================================================================
# Registry assembly — all commands
# ============================================================================

class DictationBeginCommand(Command):
    """Open a streaming-dictation utterance. Marks the session in-progress,
    clears the checkpoint flag, and records the current caret as prov_start (the
    boundary where this utterance's text begins). The undo checkpoint is deferred
    to the first committed OR provisional word, so an utterance that produces
    nothing leaves the undo stack untouched."""
    name = "DICTATION_BEGIN"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        d = self._x.dictation
        d.in_utterance = True
        d.checkpoint_taken = False
        try:
            d.prov_start = int(self._x.document.caret)
        except Exception:
            d.prov_start = 0


def _dictation_checkpoint(ctx):
    """Take the utterance's ONE undo checkpoint, lazily and exactly once. Every
    subsequent commit/provisional edit is uncommitted, so the whole utterance --
    committed text, every provisional revision, and any automatic page split --
    folds into this single page-range entry.  At the first actual text event the
    active page is known, so snapshot that page rather than the whole growing
    document.  Pagination folds its topology deltas into this same undo entry;
    therefore a multi-page dictated document remains exactly undoable without
    copying every existing page once per utterance."""
    d = ctx.dictation
    if not d.checkpoint_taken:
        try:
            page_idx = int(ctx.document.active_idx)
        except (AttributeError, TypeError, ValueError):
            page_idx = None
        ctx.document.begin_atom_edit(page_idx)
        d.checkpoint_taken = True


class DictationCommitCommand(Command):
    """Promote newly-committed dictated words to PERMANENT text. Replaces the
    current provisional region [prov_start, caret] with the committed glyphs and
    advances prov_start past them, so they are now before the (next) provisional
    tail. Uncommitted (replace_active_range pushes no checkpoint); the utterance
    checkpoint is taken lazily on the first commit/provisional. Glyphs are built
    with the live pen state via the SAME mapping the keyboard uses
    (build_pen_glyphs), so dictated text is identical to typed text; the text
    keeps the worker's own inter-word spacing, so no separators are added.

    P4-M-01 (audit fix): a no-op when no utterance is active (mirrors the same
    `d.in_utterance` gate DictationEndCommand already applies). Without this, a
    commit whose matching DICTATION_BEGIN was evicted by the queue's overflow
    policy under saturation would replace [prov_start, caret] using a stale
    (or default-zero) prov_start left over from an earlier session, silently
    overwriting real, unrelated document text instead of doing nothing."""
    name = "DICTATION_COMMIT"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, text=""):
        d = self._x.dictation
        if not d.in_utterance:
            return
        if not text:
            return
        doc = self._x.document
        glyphs = doc.build_pen_glyphs(text, d.prov_start, doc.caret)
        if not glyphs:
            return
        _dictation_checkpoint(self._x)
        doc.replace_active_range(d.prov_start, doc.caret, glyphs)
        d.prov_start = doc.caret          # committed words are now permanent
        self._x.repaint()


class DictationPartialCommand(Command):
    """Show the current revisable tail. Replaces the provisional region
    [prov_start, caret] with the new tail glyphs, leaving prov_start unchanged so
    the tail stays revisable and can be replaced again next interim (or promoted
    by DICTATION_COMMIT, or cleared by DICTATION_END). Uncommitted, under the
    utterance's single checkpoint, so the live churn never adds undo steps and
    never persists on its own -- only committed or finalized text survives.

    P4-M-01 (audit fix): a no-op when no utterance is active, for the same
    reason and against the same failure mode as DictationCommitCommand."""
    name = "DICTATION_PARTIAL"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, text=""):
        d = self._x.dictation
        if not d.in_utterance:
            return
        doc = self._x.document
        glyphs = (doc.build_pen_glyphs(text, d.prov_start, doc.caret)
                  if text else [])
        # A provisional update is a real edit (it changes the visible tail), so
        # it takes the utterance checkpoint too -- otherwise a first-word
        # provisional shown before any commit would not be covered by the one
        # undo step. Even an empty tail (clearing the preview) is a checkpointed
        # edit once the utterance has begun editing.
        if glyphs or doc.caret > d.prov_start:
            _dictation_checkpoint(self._x)
            doc.replace_active_range(d.prov_start, doc.caret, glyphs)
            self._x.repaint()


class DictationEndCommand(Command):
    """Close a streaming-dictation utterance. Deletes any lingering provisional
    tail [prov_start, caret] so unconfirmed text can NEVER persist as real
    document text (the worker's final pass has already promoted the confirmed
    text via DICTATION_COMMIT). Ends the session so the next utterance takes a
    fresh checkpoint and prov_start."""
    name = "DICTATION_END"
    readiness = ACTIVE_REGION_EXACT

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        d = self._x.dictation
        if d.in_utterance and doc.caret > d.prov_start:
            # unconfirmed tail remains -> drop it (checkpoint already taken if
            # any edit happened; if not, nothing to drop)
            if d.checkpoint_taken:
                doc.replace_active_range(d.prov_start, doc.caret, [])
        d.in_utterance = False
        d.checkpoint_taken = False
        self._x.repaint()


# ============================================================================
# IME (Qt input-method) commands -- H-01, 2026-09-07 audit
# ============================================================================
# Structurally identical to the DICTATION_* commands immediately above, for
# the same reason: a Qt IME composition is exactly the same shape as a
# dictation utterance -- live, revisable, uncommitted text that is either
# promoted to permanent text or discarded -- so this reuses the SAME proven
# Core primitives (build_pen_glyphs, replace_active_range, begin_atom_edit)
# under the SAME one-checkpoint-per-session discipline. Kept as separate
# commands operating on the separate `ctx.ime` state (see _ImeState's own
# docstring) rather than folded into the DICTATION_* commands themselves.

def _ime_begin(ctx):
    """Open a new IME composition. If a selection is active, it is
    replaced FIRST -- deleted under its own one undo checkpoint, the same
    push InsertCharCommand's type-over-selection path already relies on
    (see _selection_active below) -- so composition begins exactly where
    ordinary typing would land after replacing a selection, and that
    deletion folds into the same single undo step the whole composition
    takes. When no selection is active, the checkpoint is deferred,
    lazily, to the first actual preedit/commit edit -- identical to
    _dictation_checkpoint's discipline above -- so a composition that
    produces nothing burns no undo step."""
    doc = ctx.document
    st = ctx.ime
    st.in_composition = True
    if _selection_active(doc):
        doc.delete_selection()
        st.checkpoint_taken = True
    else:
        st.checkpoint_taken = False
    st.prov_start = int(doc.caret)


def _ime_checkpoint(ctx):
    """Take the composition's ONE undo checkpoint, lazily and exactly
    once -- identical discipline to _dictation_checkpoint. A no-op when
    _ime_begin already took it via delete_selection()."""
    st = ctx.ime
    if not st.checkpoint_taken:
        ctx.document.begin_atom_edit()
        st.checkpoint_taken = True


class ImePreeditCommand(Command):
    """Show the current in-progress IME composition as live, uncommitted
    text (Qt QInputMethodEvent.preeditString()). Replaces the provisional
    region [prov_start, caret] with the new preedit glyphs, leaving
    prov_start unchanged so the composition stays revisable as the IME
    refines it (candidate reselection, added/removed marks) -- the exact
    twin of DictationPartialCommand, same contract, same reason: the live
    churn of an in-progress composition must never cost more than the one
    checkpoint the whole composition eventually takes."""
    name = "IME_PREEDIT"
    readiness = EDIT_NUCLEUS

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, text=""):
        # Qt supplies a string.  Treat any other direct-dispatch value as an
        # invalid preedit update rather than passing it into glyph construction
        # after composition state has already been opened.
        if not isinstance(text, str):
            return
        doc = self._x.document
        st = self._x.ime
        if not st.in_composition:
            _ime_begin(self._x)
        glyphs = (doc.build_pen_glyphs(text, st.prov_start, doc.caret)
                  if text else [])
        if glyphs or doc.caret > st.prov_start:
            _ime_checkpoint(self._x)
            doc.replace_active_range(st.prov_start, doc.caret, glyphs)
            self._x.repaint()


class ImeCommitCommand(Command):
    """Promote newly-committed IME text (Qt QInputMethodEvent.
    commitString()) to PERMANENT text -- the twin of
    DictationCommitCommand. Replaces the current provisional region
    [prov_start, caret] (the just-confirmed preedit, if any was shown)
    with the committed glyphs and advances prov_start past them. If no
    composition was already open -- a bare commit with no preceding
    preedit, which a dead-key or compose-key sequence delivers as a
    single event with only commitString() set -- one is opened first
    (folding in any active-selection replacement) so the commit still
    gets correct checkpoint and provisional bookkeeping."""
    name = "IME_COMMIT"
    readiness = EDIT_NUCLEUS

    def __init__(self, ctx):
        self._x = ctx

    def execute(self, text=""):
        if not text:
            return
        doc = self._x.document
        st = self._x.ime
        if not st.in_composition:
            _ime_begin(self._x)
        glyphs = doc.build_pen_glyphs(text, st.prov_start, doc.caret)
        if not glyphs:
            return
        _ime_checkpoint(self._x)
        doc.replace_active_range(st.prov_start, doc.caret, glyphs)
        st.prov_start = doc.caret
        self._x.repaint()


class ImeEndCommand(Command):
    """Close an IME composition. Deletes any lingering provisional text
    [prov_start, caret] so an abandoned or cancelled composition -- focus
    lost mid-composition, or the IME clearing its preedit with no commit
    -- can NEVER persist as real document text: the exact twin of
    DictationEndCommand, same guarantee. A no-op when nothing is
    provisional (the ordinary case: composition already ended cleanly
    with a commit, which already advanced prov_start to caret)."""
    name = "IME_END"
    readiness = EDIT_NUCLEUS

    def __init__(self, ctx):
        self._x = ctx

    def execute(self):
        doc = self._x.document
        st = self._x.ime
        if st.in_composition and doc.caret > st.prov_start:
            if st.checkpoint_taken:
                doc.replace_active_range(st.prov_start, doc.caret, [])
        st.in_composition = False
        st.checkpoint_taken = False
        self._x.repaint()


def build_registry(ctx):
    """Construct a CommandRegistry with all commands bound to `ctx`."""
    r = CommandRegistry()
    handlers = [
        # text editing
        InsertCharCommand, BackspaceCommand, DeleteForwardCommand,
        ReturnCommand, ClearCommand, MoveCaretCommand, UndoCommand, RedoCommand,
        # streaming dictation (words appear as you speak)
        DictationBeginCommand, DictationCommitCommand, DictationPartialCommand,
        DictationEndCommand,
        # Qt input-method (IME) composition -- H-01, 2026-09-07 audit
        ImePreeditCommand, ImeCommitCommand, ImeEndCommand,
        # clipboard
        CopyCommand, CutCommand, PasteCommand,
        # find
        FindCommand,
        ReplaceCommand,
        # pen + spacing
        SetPenScaleCommand, SetPenBoldCommand, SetPenItalicCommand,
        SetPenMathCommand, SetPenColorCommand,
        SetPenFamilyCommand, SetSpacingCommand, ResetSpacingCommand,
        # document style guide (WP-10.3)
        ApplyStyleGuideCommand,
        # toggles
        ToggleLayoutModeCommand, ToggleLineAlignCommand,
        SetLineAlignCommand,
        # text decorations (underline / box-highlight / bullet)
        SetPenUnderlineCommand, SetPenBoxCommand, SetLineBulletCommand,
        SetLineBulletSizeCommand,
        SetBulletCarryCommand,
        # page + view
        SetPageSizeCommand, SetPageBorderCommand, PageCommand, ZoomCommand,
        SetZoomPresetCommand, ZoomInCommand, ZoomOutCommand,
        ZoomFitPageCommand, ZoomFitWidthCommand,
        GoToPageCommand,
        # math insert (13)
        InsertFractionCommand, InsertContinuedFractionCommand,
        InsertSqrtCommand, InsertNestedRadicalCommand, InsertVectorCommand,
        InsertIntegralCommand, InsertSumCommand, InsertProductCommand,
        InsertLimitCommand, InsertMatrixCommand, InsertEllipsisMatrixCommand,
        InsertArrayCommand,
        InsertCasesCommand,
        InsertAlignedCommand,
        InsertGatheredCommand,
        InsertDifferentialCommand, InsertLineBreakCommand,
        InsertBraceCommand,
        # citation insert
        InsertCitationCommand,
        # equation numbering (Phase 3.2)
        ToggleEquationNumberCommand,
        InsertEquationRefCommand,
        # notes: insert and edit in place
        InsertFootnoteCommand,
        InsertMarginNoteCommand,
        EditNoteCommand,
        # figure / diagram insert
        InsertFigureCommand,
        # table insert
        InsertTableCommand,
        InsertMediaCommand,
        ImportDocumentCommand,
        ImportLatexCommand,
        AttachSourceCommand,
        ImportedSourcesCommand,
        DropMediaCommand,
        ReplaceMediaSourceCommand,
        EditMediaPropertiesCommand,
        MakeMediaFloatingCommand,
        PlaceMediaInlineCommand,
        RemovePageSourceCommand,
        SelectNextMediaCommand,
        # floating-object (free-placement) insert
        InsertFloatingObjectCommand,
        InsertLatexBlockCommand,
        InsertTextBoxCommand,
        # panels & help
        StatCommand, SymCommand, ShowHelpCommand,
        # files, export, fonts
        SaveDocCommand, OpenDocCommand, NewDocCommand, _LazyExportPdfCommand,
        CheckDocumentCommand,
        CheckNotationCommand,
        CheckAccessibilityCommand,
        CheckLatexFontsCommand, InstallLatexFontsCommand,
    ]
    for cls in handlers:
        cmd = cls(ctx)
        r.register(cmd.name, cmd)
    return r
