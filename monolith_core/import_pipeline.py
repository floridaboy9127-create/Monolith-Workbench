"""monolith_core.import_pipeline -- one document import, stage by stage.

The import specification's pipeline, as one service:

1. stage and hash the source (``media_ingest.stage_source``: one bounded copy
   every later step reads);
2. detect the format and select ONE adapter, in the supervised worker
   (``import_worker`` task ``detect_document``);
3. parse it there -- confined, no network, reading only the staged copy, in a
   process where no document exists (task ``parse_document``); when the
   adapter reads text recognized in pictures of the source's pages
   (``ImportAdapter.needs_recognition``), first ask it which pages
   (``plan_recognition``), have each drawn and recognized
   (:func:`recognize_page`), and parse the source and what was recognized as
   one file (``ocr_bundle``);
4. receive its ``ImportIR``;
5. validate the complete IR against the resource budgets (``ImportIR.from_dict``,
   bounded and iterative) and against the source identity it must carry;
6. resolve its media through the caller's resolver (the canonical ingestion
   service; an unresolvable figure maps to ``unsupported``);
7. map it into an ``ImportDelta`` without touching any document;
8. validate the delta's accounting against the IR (``ImportDelta.reconcile``).

:func:`prepare_import` runs steps 1-8 and returns a :class:`PreparedImport`
(the IR, the delta, the preview :class:`ImportReport`) for the preview; after
the user confirms, :func:`commit_prepared` performs steps 10-11 -- one undoable
transaction that inserts the content and records the import with its original
source preserved (``import_delta.commit_import``).

**Conversion options** (step 6, "present conversion options"): the adapter
parses under the options it declares (``ImportAdapter.OPTIONS``), which the
worker checks and completes and the :class:`PreparedImport` records. When the
user changes one at the preview, :func:`reprepare_import` runs steps 3-8 again
on the SAME staged copy -- nothing is staged or detected twice -- and the new
preview replaces the old.

**Recognition.** The pages a parse needs recognized are drawn by the worker
module the caller names (``render_module``: drawing needs Qt, which the core
never imports) and recognized one at a time, each a supervised run, the
caller's ``progress(done, total, label)`` told before each and
``cancelled()`` polled between and within them. What a page read to is kept
with the :class:`PreparedImport` (by page, size and languages), so a re-read
under other options recognizes only pages it has not read in those
languages; the bundle exists only while the parse reads it.

**Every boundary fails the same way.** A failure raises :class:`ImportFailed`
naming its stage (``import_report.FAILURE_STAGES``) with stable diagnostic
codes. When the source's identity and its adapter are known -- from the parse
stage on -- it also carries a full report whose ``failure_stage`` is set and
whose committed counts are 0. A staging or detection failure has no report to
give: a report must name a real source hash and a real adapter, and none exists
yet. A cancellation raises :class:`ImportCancelled`. Neither leaves anything
behind -- the staged copy is released -- and no document is modified before
commit, where a failure rolls the document back completely.

Qt-free.
"""

import base64
import io
import posixpath
import time
import weakref

from .import_delta import (
    TERMINAL_DISPOSITIONS, commit_import, map_ir, media_key,
)
from .import_ir import ImportIR
from .import_limits import DEFAULT_IMPORT_LIMITS, ImportLimitError
from .import_record import (
    ATTACHED_SOURCE_FORMAT,
    ImportRecord,
    source_asset as _source_asset,
)
from .import_report import (
    ImportDiagnostic,
    ImportReport,
    empty_disposition_counts,
    require_limits,
)
from .import_adapter import (
    DependencyInventory,
    FileReferences,
    ProbeResult,
    RecognitionPlan,
    RepairLedgerEntry,
    option_params,
)
from .import_registry import adapter_named
from .import_worker import (
    decode_media_entries,
    encode_media_items,
    media_item_params,
)
from .media_ingest import (
    INGEST_CANCELLED,
    IngestCancelled,
    ingest_pages,
    stage_source,
)
from .media_model import AssetId
from .ocr_bundle import build_bundle
from .ocr_engine import (
    RecognizedPage,
    engine_version,
    render_size,
    tesseract_binary,
)
from .worker_supervisor import (
    OUTCOME_CANCELLED,
    OUTCOME_LAUNCH_FAILED,
    OUTCOME_OK,
    OUTCOME_REJECTED,
    OUTCOME_TIMEOUT,
    request_payload_bytes,
    run_worker,
)
from .worker_protocol import (
    MAX_REQUEST_BYTES,
    canonical_json,
    param_payload_bytes,
)


# How much of the source's head detection offers the adapters.
DETECT_HEADER_BYTES = 1 << 16


class ImportCancelled(Exception):
    """The import was cancelled before commit; nothing was changed."""


class ImportFailed(Exception):
    """An import failed at ``stage`` (one of ``FAILURE_STAGES``).
    ``diagnostics`` names why, by stable codes; ``report`` is the failure
    report when the source identity and adapter were known, else None."""

    def __init__(self, stage, diagnostics, report=None):
        self.stage = stage
        self.diagnostics = tuple(diagnostics)
        self.report = report
        first = self.diagnostics[0] if self.diagnostics else None
        super().__init__("import failed at %s: %s" % (
            stage, first.code if first is not None else "unknown"))


class PreparedImport:
    """An import ready to preview and commit: ``ir``, ``delta``, ``report``
    (the preview report, nothing committed), ``detected`` (the adapter's
    ``ProbeResult``), ``options`` (the conversion options it was parsed
    under, every one the adapter declares), ``source_asset`` (the original's
    ``import_source`` descriptor), ``filename``, ``limits`` (the budgets it
    was prepared under, which its commit also uses), ``render_module`` (the
    worker module that draws pages for recognition, or None),
    ``recognized`` (what each page recognized for it read to, by ``(page,
    width_pt, height_pt, languages)``) and ``build_numbers`` (the numbers a
    reference build of this source printed, a ``{label: number}`` mapping, for
    the parse to fill reference numbers the source alone does not give -- import
    specification A8; empty when no build ran, and carried here so a re-read
    under other options reuses them, the build never being re-run) and
    ``build_pages`` (the pages that build's labels stand on, which
    ``\\pageref`` prints; carried likewise). It owns the
    staged copy of the source until :meth:`close` -- or until
    :func:`reprepare_import` hands that copy to the import it prepares; it is
    also a context manager."""

    def __init__(self, *, source, detected, ir, delta, report, source_asset,
                 filename, limits, options, render_module=None,
                 recognized=None, build_numbers=None, build_pages=None,
                 asset_transaction=None):
        self._source = source
        self.limits = limits
        self.detected = detected
        self.ir = ir
        self.delta = delta
        self.report = report
        self.source_asset = source_asset
        self.filename = filename
        self.options = dict(options)
        self.render_module = render_module
        self.recognized = dict(recognized or {})
        self.build_numbers = dict(build_numbers or {})
        self.build_pages = dict(build_pages or {})
        self._asset_transaction = asset_transaction
        self._asset_finalizer = (
            weakref.finalize(self, asset_transaction.close)
            if asset_transaction is not None else None)

    @property
    def source(self):
        return self._source

    def close(self):
        """Release the staged copy of the source. Idempotent."""
        if self._asset_transaction is not None:
            if (self._asset_finalizer is not None
                    and self._asset_finalizer.alive):
                self._asset_finalizer()
            else:
                self._asset_transaction.close()
            self._asset_transaction = None
        if self._source is not None:
            self._source.close()
            self._source = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def _transfer_asset_transaction(self):
        """Detach and return the transaction without closing it."""
        transaction = self._asset_transaction
        if (self._asset_finalizer is not None
                and self._asset_finalizer.alive):
            self._asset_finalizer.detach()
        self._asset_finalizer = None
        self._asset_transaction = None
        return transaction


def _diagnostic(code, **params):
    return ImportDiagnostic(code=code, severity="error", params=params)


def _elapsed_ms(started):
    return max(0, int(round((time.monotonic() - started) * 1000)))


def _failure_report(stage, detected, source, diagnostics, limits, started,
                    counts=None):
    return ImportReport(
        adapter=detected.adapter, adapter_version=detected.adapter_version,
        detected_format=detected.detected_format,
        source_sha256=source.asset_id, source_bytes=source.byte_length,
        disposition_counts=(counts if counts is not None
                            else empty_disposition_counts()),
        diagnostics=diagnostics, elapsed_ms=_elapsed_ms(started),
        failure_stage=stage, limits=limits)


def _worker_result(outcome, stage, key, fail):
    """The ``key`` entry of a successful worker reply; otherwise the right
    exception for the outcome, raised through ``fail(stage, diagnostics)``."""
    status = outcome.status
    if status == OUTCOME_OK:
        result = outcome.response.result
        if not isinstance(result, dict) or key not in result:
            fail(stage, (_diagnostic("import.worker.reply_incomplete",
                                     key=key),))
        return result[key]
    if status == OUTCOME_CANCELLED:
        raise ImportCancelled("cancelled")
    if status == OUTCOME_REJECTED and outcome.response.diagnostics:
        fail(stage, tuple(outcome.response.diagnostics))
    if status == OUTCOME_TIMEOUT:
        fail(stage, (_diagnostic("import.worker.timeout",
                                 elapsed_ms=outcome.elapsed_ms),))
    if status == OUTCOME_LAUNCH_FAILED:
        fail(stage, (_diagnostic("import.worker.launch_failed",
                                 detail=outcome.detail),))
    fail(stage, (_diagnostic("import.worker.failed", outcome=status,
                             detail=_outcome_detail(outcome)),))


def _outcome_detail(outcome):
    """The detail of an unsuccessful worker outcome: its first diagnostic's,
    else the supervisor's."""
    detail = outcome.detail
    if (outcome.response is not None and outcome.response.diagnostics
            and outcome.response.diagnostics[0].param("detail")):
        detail = outcome.response.diagnostics[0].param("detail")
    return detail or ""


# Why a picture the IR references is unavailable, when its ingestion never
# ran (the ingest categories of ``media_ingest`` name the rest): its bytes
# could not be read back from the source, or no asset store was given.
MEDIA_UNEXTRACTED = "unextracted"
MEDIA_NO_STORE = "no_store"


def _extract_media(pending, source, detected, max_bytes, limits, cancelled,
                   extracted, unextracted):
    """Read back the bytes of the assets ``pending`` -- an iterable of
    ``(AssetId, media_ref)``, in order, none yet read, taken only as far as
    one request goes -- from the staged ``source`` by its adapter in the
    worker (``extract_media``): one request names as many of them, from the
    first, as fit in a request (``worker_protocol.MAX_REQUEST_BYTES``), and
    the worker answers them from the first as far as its reply takes, at
    least the first. Each
    answer is checked here -- base64, and the content the IR recorded --
    and settles its asset: ``extracted[hex]`` its bytes, or
    ``unextracted[hex]`` why not. At least the first is settled.

    A run that fails as a whole -- out of time, crashed, an unreadable
    reply -- settles none of its assets: each is then read alone, in a run
    of its own, and a single asset's failed run is its failure, its detail
    the run's (as a picture read alone always was). A cancellation ends the
    import (``ImportCancelled``)."""
    fixed = {"adapter": detected.adapter, "max_bytes": max_bytes}
    size = request_payload_bytes("extract_media", source.path, params=fixed,
                                 limits=limits)
    items = []
    for asset_id, media_ref in pending:
        grows = sum(param_payload_bytes(name, value) for name, value in
                    media_item_params(len(items), media_ref,
                                      asset_id).items())
        # The first always goes: alone, it is the request a picture read
        # alone would make.
        if items and size + grows > MAX_REQUEST_BYTES:
            break
        items.append((asset_id, media_ref))
        size += grows
    outcome = run_worker("extract_media", source.path,
                         params=dict(fixed, **encode_media_items(
                             [(media_ref, asset_id)
                              for asset_id, media_ref in items])),
                         limits=limits, cancelled=cancelled)
    if outcome.status == OUTCOME_CANCELLED:
        raise ImportCancelled("cancelled")
    answers = None
    if outcome.status == OUTCOME_OK:
        try:
            answers = decode_media_entries(outcome.response.result,
                                           len(items))
        except (ValueError, TypeError):
            answers = None
    if answers is None:
        if len(items) == 1:
            unextracted[items[0][0].hex] = _outcome_detail(outcome)
            return
        for asset_id, media_ref in items:
            if cancelled is not None and cancelled():
                raise ImportCancelled("cancelled")
            _extract_media([(asset_id, media_ref)], source, detected,
                           max_bytes, limits, cancelled, extracted,
                           unextracted)
        return
    for (asset_id, _media_ref), (kind, value) in zip(items, answers):
        if kind == "problem":
            unextracted[asset_id.hex] = value
            continue
        try:
            data = base64.b64decode(value, validate=True)
        except ValueError:
            unextracted[asset_id.hex] = "the reply is not base64"
            continue
        if AssetId.from_bytes(data) != asset_id:
            unextracted[asset_id.hex] = "the bytes are not the content " \
                                        "recorded"
            continue
        extracted[asset_id.hex] = data


def _ingest_media(ir, source, detected, repository, max_bytes, limits,
                  cancelled):
    """Pipeline step 3b: each picture the IR references, its bytes read back
    from the staged source by its adapter in the worker (``extract_media``,
    which checks them against the IR's content id), checked again here, and
    ingested into ``repository`` by the canonical ingestion service
    (``media_ingest.ingest_pages``: staged, then probed in the worker). The
    pages of one asset shown under one name are ingested together -- one
    copy and one probe for all of them, a document's hundreds of pages of
    one PDF included -- and each asset's bytes are extracted once, the
    pictures still to extract read together, from one opening of the source,
    as many as one worker's reply takes (:func:`_extract_media`). A
    picture's fallback is ingested only when its own asset fails. Returns
    ``(ingested, failures)``: asset hex -> ``(ImageObject, MediaAsset)``, and
    asset hex -> ``(reason, detail)``."""
    wanted = []
    seen = set()
    for node, _depth in ir.root.iter_nodes():
        # A picture the adapter left out (omitted by the user's choice, or
        # invalid in its source) is never placed -- the mapper settles it
        # without asking for its media -- so it is not ingested.
        if node.kind != "image" or node.disposition in TERMINAL_DISPOSITIONS:
            continue
        page = node.attr("page", 1)
        key = media_key(node.attr("asset_id"), page)
        if key not in seen:
            seen.add(key)
            wanted.append((node.attr("asset_id"), node.attr("media_ref"),
                           page, node.attr("fallback_asset_id"),
                           node.attr("fallback_media_ref")))
    ingested = {}
    failures = {}
    # Each asset's bytes, extracted once however many of its pages are
    # shown; and each asset whose bytes could not be read back, why.
    extracted = {}
    unextracted = {}

    # The name each ingested page was described under (its media part's).
    named = {}

    def ingest(items):
        """Ingest ``items`` -- ``(asset_id, media_ref, page)`` -- each page
        once: a page already settled is left as it is; the rest, grouped by
        asset and the name it is shown under (its media part's), in one
        ``ingest_pages`` per group."""
        groups = {}
        for asset_id, media_ref, page in items:
            key = media_key(asset_id, page)
            if key in ingested or key in failures:
                continue
            if repository is None:
                failures[key] = (MEDIA_NO_STORE, "")
                continue
            group = groups.setdefault(
                (asset_id.hex, posixpath.basename(media_ref)),
                (asset_id, media_ref, []))
            if page not in group[2]:
                group[2].append(page)
        # The assets these groups show, each once, in the groups' order (and
        # where each stands in it): those not yet read back are extracted
        # together, from the first still unread on.
        order = []
        position = {}
        for asset_id, media_ref, _pages in groups.values():
            if asset_id.hex not in position:
                position[asset_id.hex] = len(order)
                order.append((asset_id, media_ref))
        for (_hex, display_name), (asset_id, media_ref, pages) in \
                groups.items():
            if cancelled is not None and cancelled():
                raise ImportCancelled("cancelled")
            keys = [media_key(asset_id, page) for page in pages]
            if asset_id.hex not in extracted and \
                    asset_id.hex not in unextracted:
                _extract_media(
                    (order[index] for index in
                     range(position[asset_id.hex], len(order))
                     if order[index][0].hex not in extracted
                     and order[index][0].hex not in unextracted),
                    source, detected, max_bytes, limits, cancelled,
                    extracted, unextracted)
            if asset_id.hex in unextracted:
                for key in keys:
                    failures[key] = (MEDIA_UNEXTRACTED,
                                     unextracted[asset_id.hex])
                continue
            data = extracted[asset_id.hex]
            outcomes = ingest_pages(lambda: io.BytesIO(data), repository,
                                    pages=pages, max_bytes=max_bytes,
                                    display_name=display_name,
                                    cancelled=cancelled)
            for key, done in zip(keys, outcomes):
                if done.ok:
                    ingested[key] = (done.image, done.asset)
                    named[key] = display_name
                elif done.category == INGEST_CANCELLED:
                    raise ImportCancelled("cancelled")
                else:
                    failures[key] = (done.category, done.detail)

    # Every picture's own asset first, together.
    ingest([(asset_id, media_ref, page)
            for asset_id, media_ref, page, _fid, _fref in wanted])
    # Then each page's claim as the pictures, taken one by one in the order
    # the IR shows them, settle it -- its own asset's, then, when that
    # failed, its fallback's: the first claim on a page names it. A page
    # first claimed as an earlier picture's fallback, but ingested above
    # under its own picture's name, is ingested again under the claim's.
    claims = {}
    for asset_id, media_ref, page, fallback_id, fallback_ref in wanted:
        claims.setdefault(media_key(asset_id, page),
                          (asset_id, media_ref, page))
        if fallback_id is not None and \
                media_key(asset_id, page) not in ingested:
            claims.setdefault(media_key(fallback_id, 1),
                              (fallback_id, fallback_ref, 1))
    for key, (_asset, media_ref, _page) in claims.items():
        if key in named and named[key] != posixpath.basename(media_ref):
            del ingested[key]
            del named[key]
    ingest(list(claims.values()))
    return ingested, failures


def _require_options(value):
    """The options a worker reply states the parse used: a dict of option
    name to string value, else None."""
    if not isinstance(value, dict) or not all(
            isinstance(name, str) and name and isinstance(choice, str)
            for name, choice in value.items()):
        return None
    return dict(value)


def _add_build_numbers_param(params, build_numbers, input_path, limits,
                             name="build_numbers"):
    """Add the reference build's printed numbers (A8) to a ``parse_document``
    request's ``params`` as the ``build_numbers`` parameter -- one
    canonical-JSON object of label to number -- but only when the whole request
    stays within the worker's size ceiling (``worker_protocol.
    MAX_REQUEST_BYTES``). When the numbers would push the request past it they
    are left out and the parse fills none from the build: the references it
    could not number stay unknown, exactly as when no build ran, never wrong.
    The numbers are inert data the worker passes through to the adapter; they
    are never executed. A no-op when there are no numbers.  ``name``
    ``"build_pages"`` adds the pages the build's labels stand on the same
    way, as that parameter."""
    if not build_numbers:
        return
    encoded = canonical_json(build_numbers).decode("utf-8")
    base = request_payload_bytes("parse_document", input_path, params=params,
                                 limits=limits)
    if base + param_payload_bytes(name, encoded) <= MAX_REQUEST_BYTES:
        params[name] = encoded


def prepare_import(open_stream, *, filename, max_bytes, media_resolver=None,
                   repository=None, limits=DEFAULT_IMPORT_LIMITS,
                   cancelled=None, options=None, render_module=None,
                   progress=None, formats=None, build_numbers=None,
                   stage=None, build_pages=None):
    """Run pipeline steps 1-8 on the source ``open_stream`` opens and return
    its :class:`PreparedImport`; raise :class:`ImportFailed` or
    :class:`ImportCancelled` otherwise (see the module docstring).

    ``filename`` is the source's display name; ``max_bytes`` the per-asset
    byte ceiling, for the source and for each picture in it;
    ``repository`` the target document's asset store, into which the
    pictures the IR references are ingested (none are, without one);
    ``media_resolver(asset_id)`` (optional) replaces that ingestion,
    returning the ``(ImageObject, MediaAsset)`` for an image the IR
    references, or None; ``cancelled`` is polled throughout; ``options``
    (optional) the conversion options to parse under, a dict of option name
    to value, the adapter's defaults for any not given; ``render_module``
    the worker module that draws a page for recognition (a parse that needs
    none never uses it); ``progress(done, total, label)`` (optional) told
    of recognition, page by page; ``formats`` (optional) the document
    formats released to this import (``import_release.available_formats``):
    a source its adapter reads that is not among them is refused at the
    ``probe`` stage, ``import.probe.not_released`` -- None releases every
    format; ``build_numbers`` (optional) the numbers a reference build of this
    source printed (a ``{label: number}`` mapping, ``latex_build_aux``), passed
    into the parse to fill reference numbers the source alone does not give
    (import specification A8) -- only a format whose numbers a build resolves
    uses them; None when no build ran; ``build_pages`` (optional) the pages
    that build's labels stand on (``latex_build_aux.read_aux_pages``), for
    the pages ``\\pageref`` prints, passed the same way; ``stage(name)``
    (optional) told as each
    later step begins, by its name in ``import_report.FAILURE_STAGES`` --
    ``"parse"`` as the worker starts reading the source, ``"validate"`` as
    what it read is checked, ``"map"`` as its pictures are stored and it is
    converted into document content -- so a caller can say which is running.
    The names are the pipeline's own; their wording is the caller's."""
    limits = require_limits(limits)
    started = time.monotonic()
    try:
        source = stage_source(open_stream, max_bytes=max_bytes,
                              cancelled=cancelled)
    except IngestCancelled:
        raise ImportCancelled("cancelled")
    except ImportLimitError as ex:
        raise ImportFailed("stage", (_diagnostic(
            "import.stage.limit", resource=ex.resource, observed=ex.observed,
            allowed=ex.allowed),))
    except (OSError, ValueError) as ex:
        raise ImportFailed("stage", (_diagnostic(
            "import.stage.unreadable", detail=str(ex)),))
    asset_transaction = None
    working_repository = repository
    try:
        if (repository is not None and media_resolver is None
                and callable(getattr(repository, "begin_transaction", None))):
            asset_transaction = repository.begin_transaction()
            working_repository = asset_transaction
        detected = _detect(source, filename, limits, cancelled)
        if formats is not None and detected.adapter not in formats:
            raise ImportFailed("probe", (_diagnostic(
                "import.probe.not_released", adapter=detected.adapter,
                filename=filename),))
        return _prepare_staged(
            source, detected, filename=filename, max_bytes=max_bytes,
            media_resolver=media_resolver, repository=working_repository,
            limits=limits, cancelled=cancelled, options=options or {},
            started=started, render_module=render_module,
            progress=progress, recognized={}, build_numbers=build_numbers,
            build_pages=build_pages, stage=stage,
            asset_transaction=asset_transaction)
    except BaseException:
        if asset_transaction is not None:
            asset_transaction.close()
        source.close()
        raise


def reprepare_import(prepared, *, options, max_bytes, media_resolver=None,
                     repository=None, cancelled=None, progress=None):
    """Run pipeline steps 3-8 again on ``prepared``'s staged copy of the
    source, parsing under ``options`` (a dict of option name to value, the
    adapter's defaults for any not given), and return the new
    :class:`PreparedImport` -- which then owns the staged copy, ``prepared``
    no longer doing so. On :class:`ImportFailed` or :class:`ImportCancelled`
    ``prepared`` is unchanged and still owns it. The other arguments are
    :func:`prepare_import`'s; the budgets and the render module are
    ``prepared``'s, and a page it recognized is not recognized again."""
    source = prepared.source
    if source is None:
        raise ValueError("the prepared import is closed")
    old_transaction = prepared._asset_transaction
    asset_transaction = old_transaction if repository is None else None
    working_repository = repository
    created_transaction = False
    if asset_transaction is not None:
        working_repository = asset_transaction
    elif (repository is not None and media_resolver is None
            and callable(getattr(repository, "begin_transaction", None))):
        asset_transaction = repository.begin_transaction()
        working_repository = asset_transaction
        created_transaction = True
    try:
        result = _prepare_staged(
            source, prepared.detected, filename=prepared.filename,
            max_bytes=max_bytes, media_resolver=media_resolver,
            repository=working_repository, limits=prepared.limits,
            cancelled=cancelled, options=options, started=time.monotonic(),
            render_module=prepared.render_module, progress=progress,
            recognized=prepared.recognized,
            build_numbers=prepared.build_numbers,
            build_pages=prepared.build_pages,
            asset_transaction=asset_transaction)
    except BaseException:
        if created_transaction:
            asset_transaction.close()
        raise
    detached = prepared._transfer_asset_transaction()
    if detached is not None and detached is not asset_transaction:
        detached.close()
    prepared._source = None
    return result


def source_file_references(path, *, adapter, options, limits, cancelled):
    """The files the staged source at ``path`` refers to beside it -- a tuple
    of candidate member names (``import_adapter.FileReferences``) -- read by
    the ``adapter`` named, in the confined worker (task ``file_references``).

    The pre-read probe behind the import's offer to read a single chosen
    file's folder with it: it parses only the one staged file, in the worker,
    never in the application. Returns None when the probe could not run -- a
    worker that failed, timed out, could not start, or sent an unreadable
    reply -- so the import simply proceeds without the offer and is never
    blocked by it. Raises :class:`ImportCancelled` when ``cancelled`` fires."""
    params = {"adapter": adapter}
    params.update(option_params(options))
    outcome = run_worker("file_references", path, params=params,
                         limits=limits, cancelled=cancelled)
    if outcome.status == OUTCOME_CANCELLED:
        raise ImportCancelled("cancelled")
    if outcome.status != OUTCOME_OK:
        return None
    result = outcome.response.result
    if not isinstance(result, dict) or "references" not in result:
        return None
    try:
        return FileReferences.from_dict(result["references"]).names
    except (ValueError, TypeError):
        return None


def source_dependency_inventory(path, *, adapter, options, limits, cancelled):
    """The external components the staged source at ``path`` declares it needs
    -- a :class:`~monolith_core.import_adapter.DependencyInventory` -- read by
    the ``adapter`` named, in the confined worker (task
    ``dependency_inventory``).

    The source of the import's dependency notice: it parses only the one
    staged source, in the worker, never in the application, and whether a
    component is actually installed is a separate, machine-dependent question
    answered outside this (``latex_dependencies``), never here. Returns None
    when the probe could not run -- a worker that failed, timed out, could not
    start, or sent an unreadable reply -- so the import simply proceeds without
    the notice and is never blocked by it. Raises :class:`ImportCancelled`
    when ``cancelled`` fires."""
    params = {"adapter": adapter}
    params.update(option_params(options))
    outcome = run_worker("dependency_inventory", path, params=params,
                         limits=limits, cancelled=cancelled)
    if outcome.status == OUTCOME_CANCELLED:
        raise ImportCancelled("cancelled")
    if outcome.status != OUTCOME_OK:
        return None
    result = outcome.response.result
    if not isinstance(result, dict) or "inventory" not in result:
        return None
    try:
        return DependencyInventory.from_dict(result["inventory"])
    except (ValueError, TypeError):
        return None


def source_build_corrections(path, *, adapter, options, limits, cancelled,
                             deadline=None):
    """The corrections a reference build may apply to its own copy of the
    staged source at ``path`` -- a tuple of
    :class:`~monolith_core.import_adapter.RepairLedgerEntry` -- proven by the
    ``adapter`` named, in the confined worker (task ``build_corrections``).

    Asked only after a reference build of the original failed: it parses only
    the one staged source, in the worker, never in the application, and never
    changes the source -- the build applies an entry to its own extracted copy
    alone. Returns the empty tuple when nothing is proven, and also when the
    probe could not run -- a worker that failed, timed out, could not start,
    or sent an unreadable reply -- so the build is simply not corrected and the
    import never blocked. ``deadline`` is the reference build's absolute
    monotonic deadline and bounds the worker process as part of that same
    budget. Raises :class:`ImportCancelled` when ``cancelled`` fires."""
    params = {"adapter": adapter}
    params.update(option_params(options))
    outcome = run_worker("build_corrections", path, params=params,
                         limits=limits, cancelled=cancelled,
                         deadline=deadline)
    if outcome.status == OUTCOME_CANCELLED:
        raise ImportCancelled("cancelled")
    if outcome.status != OUTCOME_OK:
        return ()
    result = outcome.response.result
    if not isinstance(result, dict) or not isinstance(
            result.get("corrections"), list):
        return ()
    try:
        return tuple(RepairLedgerEntry.from_dict(item)
                     for item in result["corrections"])
    except (ValueError, TypeError):
        return ()


def _needs_recognition(detected, options):
    """Whether the adapter ``detected`` names reads text recognized in page
    images under ``options`` -- its own static answer, from the options
    alone. Options it refuses are refused by its parse, in the worker, as
    any are."""
    try:
        return adapter_named(detected.adapter).needs_recognition(options)
    except ValueError:
        return False


def _recognized_bundle(source, params, *, limits, cancelled, render_module,
                       progress, recognized, fail):
    """The bundle of the staged ``source`` and the pages its adapter asks
    to have recognized (pipeline step 3, by recognition): the plan, from the
    adapter in the worker; each page recognized (:func:`recognize_page`) --
    or taken from ``recognized``, which gains each page read -- and the two
    packed as one file (``ocr_bundle.build_bundle``). The caller closes it."""
    plan_data = _worker_result(
        run_worker("plan_recognition", source.path, params=params,
                   limits=limits, cancelled=cancelled),
        "parse", "plan", fail)
    try:
        plan = RecognitionPlan.from_dict(plan_data)
    except (ValueError, TypeError) as ex:
        fail("parse", (_diagnostic("import.ocr.plan_invalid",
                                   detail=str(ex)[:500]),))
    pages = []
    if plan.pages and render_module is None:
        fail("parse", (_diagnostic("import.ocr.no_renderer"),))
    total = len(plan.pages)
    for done, (page, width_pt, height_pt) in enumerate(plan.pages):
        if cancelled is not None and cancelled():
            raise ImportCancelled("cancelled")
        key = (page, width_pt, height_pt, plan.languages)
        if key not in recognized:
            if progress is not None:
                progress(done, total, "Recognizing the text of page %d "
                         "(%d of %d)" % (page, done + 1, total))
            try:
                recognized[key] = recognize_page(
                    source.path, page, width_pt=width_pt,
                    height_pt=height_pt, languages=plan.languages,
                    render_module=render_module, limits=limits,
                    cancelled=cancelled)
            except ImportFailed as failure:
                # The same failure, with the report the source's identity
                # now allows.
                fail(failure.stage, failure.diagnostics)
        pages.append((page, recognized[key]))
    if progress is not None and total:
        progress(total, total, "Reading the recognized text")
    engine = ""
    if pages:
        engine = engine_version()
        if engine is None:
            fail("parse", (_diagnostic("import.ocr.unavailable"),))
    try:
        return build_bundle(source_path=source.path,
                            source_sha256=source.asset_id,
                            source_bytes=source.byte_length, engine=engine,
                            languages=plan.languages, pages=pages)
    except (OSError, ValueError) as ex:
        fail("parse", (_diagnostic("import.ocr.bundle_failed",
                                   detail=str(ex)[:500]),))


def _prepare_staged(source, detected, *, filename, max_bytes, media_resolver,
                    repository, limits, cancelled, options, started,
                    render_module=None, progress=None, recognized=None,
                    build_numbers=None, stage=None, build_pages=None,
                    asset_transaction=None):
    """Pipeline steps 3-8 on the staged ``source`` its adapter ``detected``
    recognized: the one body :func:`prepare_import` and
    :func:`reprepare_import` share. It never closes ``source``; what it
    recognizes is added to a copy of ``recognized``, kept by the
    :class:`PreparedImport` it returns. ``build_numbers`` (the reference
    build's printed numbers, A8) is passed into the parse when it fits the
    request size ceiling, and kept whole on the returned import so a re-read
    reuses it; so is ``build_pages`` (the pages its labels stand on). ``stage`` (optional) is told ``"parse"``, ``"validate"`` and
    ``"map"`` as each begins (see :func:`prepare_import`)."""
    state = {"detected": detected}
    recognized = dict(recognized or {})
    build_numbers = dict(build_numbers or {})
    build_pages = dict(build_pages or {})

    def fail(stage, diagnostics, counts=None):
        raise ImportFailed(stage, diagnostics, _failure_report(
            stage, state["detected"], source, diagnostics, limits,
            started, counts))

    params = {"adapter": detected.adapter,
              "source_sha256": source.asset_id.hex,
              "source_bytes": source.byte_length, "filename": filename}
    params.update(option_params(options))
    bundle = None
    try:
        parse_input = source.path
        if _needs_recognition(detected, options):
            bundle = _recognized_bundle(
                source, params, limits=limits, cancelled=cancelled,
                render_module=render_module, progress=progress,
                recognized=recognized, fail=fail)
            parse_input = bundle.path
        _add_build_numbers_param(params, build_numbers, parse_input, limits)
        _add_build_numbers_param(params, build_pages, parse_input, limits,
                                 name="build_pages")
        if stage is not None:
            stage("parse")
        outcome = run_worker("parse_document", parse_input, params=params,
                             limits=limits, cancelled=cancelled)
    finally:
        if bundle is not None:
            bundle.close()
    ir_data = _worker_result(outcome, "parse", "ir", fail)
    parsed_options = _require_options(
        _worker_result(outcome, "parse", "options", fail))
    if parsed_options is None:
        fail("parse", (_diagnostic("import.worker.reply_incomplete",
                                   key="options"),))
    if stage is not None:
        stage("validate")
    try:
        ir = ImportIR.from_dict(ir_data, limits)
    except ImportLimitError as ex:
        fail("validate", (_diagnostic(
            "import.validate.limit", resource=ex.resource,
            observed=ex.observed, allowed=ex.allowed),))
    except (ValueError, TypeError) as ex:
        fail("validate", (_diagnostic("import.validate.invalid_ir",
                                      detail=str(ex)),))
    mismatch = [name for name, have, want in (
        ("adapter", ir.adapter, detected.adapter),
        ("adapter_version", ir.adapter_version, detected.adapter_version),
        ("source_sha256", ir.source_sha256, source.asset_id),
        ("source_bytes", ir.source_bytes, source.byte_length),
        ("source_format", ir.source_format, detected.detected_format),
    ) if have != want]
    if mismatch:
        fail("validate", (_diagnostic("import.validate.identity_mismatch",
                                      fields=",".join(mismatch)),))
    if cancelled is not None and cancelled():
        raise ImportCancelled("cancelled")
    if stage is not None:
        stage("map")
    if media_resolver is not None:
        resolver, failures = media_resolver, {}
    else:
        ingested, failures = _ingest_media(
            ir, source, detected, repository, max_bytes, limits,
            cancelled)

        def resolver(asset_id, page):
            return ingested.get(media_key(asset_id, page))
    try:
        delta = map_ir(ir, media_resolver=resolver, limits=limits,
                       media_failures=failures)
    except ImportLimitError as ex:
        fail("map", (_diagnostic(
            "import.map.limit", resource=ex.resource,
            observed=ex.observed, allowed=ex.allowed),))
    except (ValueError, TypeError) as ex:
        fail("map", (_diagnostic("import.map.failed", detail=str(ex)),))
    unreconciled = delta.reconcile(ir)
    if unreconciled:
        fail("map", (_diagnostic("import.map.unreconciled",
                                 count=len(unreconciled),
                                 first=unreconciled[0]),))
    report = delta.report(ir, elapsed_ms=_elapsed_ms(started),
                          limits=limits)
    descriptor = _source_asset(
        asset_id=source.asset_id, byte_length=source.byte_length,
        source_format=detected.detected_format,
        original_filename=filename, adapter=detected.adapter,
        adapter_version=detected.adapter_version)
    return PreparedImport(source=source, detected=detected, ir=ir,
                          delta=delta, report=report,
                          source_asset=descriptor, filename=filename,
                          limits=limits, options=parsed_options,
                          render_module=render_module, recognized=recognized,
                          build_numbers=build_numbers,
                          build_pages=build_pages,
                          asset_transaction=asset_transaction)


# The worker task that draws one page of a PDF (``render_page``), run in the
# worker module the caller names: the core states the contract, the Qt layer
# implements it (``monolith_qt.page_render_worker``). Parameters: ``page``
# (1-based), ``width_px``, ``height_px``; input: the PDF; reply ``{"png":
# base64}`` -- PNG, 8-bit grayscale, exactly that size, the page as
# displayed filling it, no annotations, composited on white.
RENDER_TASK = "render_page"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_size(data):
    """``(width, height)`` from a PNG's header, or None when ``data`` is
    not a PNG (its signature, then its first chunk an IHDR)."""
    if len(data) < 24 or data[:8] != _PNG_SIGNATURE or \
            data[12:16] != b"IHDR":
        return None
    return (int.from_bytes(data[16:20], "big"),
            int.from_bytes(data[20:24], "big"))


def recognize_page(source_path, page, *, width_pt, height_pt, languages,
                   render_module, limits=DEFAULT_IMPORT_LIMITS,
                   cancelled=None):
    """The text recognized on page ``page`` (1-based) of the PDF at
    ``source_path`` -- a staged copy -- whose displayed size is ``width_pt``
    x ``height_pt``, in ``languages`` (``ocr_engine.language_spec``): an
    ``ocr_engine.RecognizedPage``, its positions in points on that page.

    The page is drawn by the worker ``render_module`` (:data:`RENDER_TASK`)
    at the recognition resolution within ``limits.max_render_pixels``
    (``ocr_engine.render_size``); the image it returns is checked to be the
    PNG of that size, staged, and recognized by the import worker
    (``recognize_page``), which may start the located OCR engine and nothing
    else. Each step is a supervised worker run: bounded in time, memory and
    output, cancelled by ``cancelled()``. Raises :class:`ImportFailed`
    (stage ``parse``) naming why -- ``import.ocr.unavailable`` when no OCR
    engine is installed -- or :class:`ImportCancelled`."""
    limits = require_limits(limits)

    def fail(stage, diagnostics, counts=None):
        raise ImportFailed(stage, diagnostics)

    engine = tesseract_binary()
    if engine is None:
        fail("parse", (_diagnostic("import.ocr.unavailable"),))
    try:
        dpi, width_px, height_px = render_size(width_pt, height_pt, limits)
    except ImportLimitError as ex:
        fail("parse", (_diagnostic(
            "import.ocr.limit", resource=ex.resource, observed=ex.observed,
            allowed=ex.allowed),))
    rendered = _worker_result(
        run_worker(RENDER_TASK, source_path,
                   params={"page": page, "width_px": width_px,
                           "height_px": height_px},
                   limits=limits, cancelled=cancelled,
                   module=render_module),
        "parse", "png", fail)
    try:
        image = base64.b64decode(rendered, validate=True)
    except (TypeError, ValueError):
        image = b""
    if _png_size(image) != (width_px, height_px):
        fail("parse", (_diagnostic("import.ocr.render_invalid", page=page),))
    try:
        staged = stage_source(lambda: io.BytesIO(image),
                              max_bytes=max(1, len(image)),
                              cancelled=cancelled)
    except IngestCancelled:
        raise ImportCancelled("cancelled")
    try:
        result = _worker_result(
            run_worker("recognize_page", staged.path,
                       params={"engine": engine, "dpi": dpi,
                               "languages": languages,
                               "width_pt": repr(float(width_pt)),
                               "height_pt": repr(float(height_pt))},
                       limits=limits, cancelled=cancelled),
            "parse", "page", fail)
    finally:
        staged.close()
    try:
        return RecognizedPage.from_dict(result)
    except (ValueError, TypeError) as ex:
        fail("parse", (_diagnostic("import.ocr.reply_invalid",
                                   detail=str(ex)[:500]),))


def _detect(source, filename, limits, cancelled):
    """Pipeline step 2, in the worker: the chosen adapter's ProbeResult."""
    def fail(stage, diagnostics, counts=None):
        raise ImportFailed(stage, diagnostics)

    detected = _worker_result(
        run_worker("detect_document", source.path,
                   params={"header_bytes": DETECT_HEADER_BYTES,
                           "filename": filename},
                   limits=limits, cancelled=cancelled),
        "probe", "detected", fail)
    if detected is None:
        raise ImportFailed("probe", (_diagnostic(
            "import.probe.unrecognized", filename=filename),))
    try:
        return ProbeResult.from_dict(detected)
    except (ValueError, TypeError) as ex:
        raise ImportFailed("probe", (_diagnostic(
            "import.probe.invalid_reply", detail=str(ex)),))


def commit_prepared(document, prepared, *, repository, max_bytes, mode,
                    attachment=None, provisional_run=None):
    """Pipeline steps 10-11: copy the staged original into the document's
    asset ``repository`` (verified: its hash must be the reported one) and
    commit the prepared content, the import's record (under ``mode``:
    ``"insert"`` or ``"new_project"``) and its preserved source as ONE
    undoable transaction. Returns the ``ImportRecord``. A failure raises
    :class:`ImportFailed` at the ``commit`` stage, after the document has been
    rolled back completely.

    ``attachment`` (optional) is a :class:`PreparedAttachment` -- a second
    source file, staged but never parsed -- preserved alongside this import in
    the SAME undoable transaction. Its bytes are copied into ``repository``
    (verified by hash, exactly as the converted source's are) and an
    ``attach`` record for it is appended within this import's one checkpoint
    (``import_delta.commit_import``'s ``also_attach``), so a single Undo removes
    both imports and both preserved sources. It carries no content of its own.
    This is how an import whose placed content was derived from one file keeps
    a second file as a first-class preserved source -- the "Pages as compiled"
    import keeps the compiled PDF it placed and the source project it compiled.
    Format-neutral: the attachment names no format and is never read.

    ``provisional_run`` (optional): the prepared import's glyph run, already
    cut into a ``model_document.ProvisionalRun`` (``monolith_core.
    bulk_paste``) -- committed as provisional pages, which the pagination
    pump paginates, instead of as one run on the caret's page
    (``import_delta.commit_import``)."""
    source = prepared.source
    if source is None:
        raise ValueError("the prepared import has been released")
    started = time.monotonic()

    def fail(diagnostics):
        raise ImportFailed("commit", diagnostics, _failure_report(
            "commit", prepared.detected, source, diagnostics,
            prepared.limits, started, prepared.delta.disposition_counts()))

    transaction = prepared._asset_transaction
    if transaction is not None and not transaction.belongs_to(repository):
        fail((_diagnostic("import.commit.source_unstorable",
                          detail="the prepared assets belong to another repository"),))
    if (transaction is None
            and callable(getattr(repository, "begin_transaction", None))):
        try:
            transaction = repository.begin_transaction()
        except (OSError, ValueError, TypeError) as ex:
            fail((_diagnostic("import.commit.source_unstorable",
                              detail=str(ex)),))
    target_repository = transaction if transaction is not None else repository

    def release_transaction():
        if transaction is None:
            return
        transaction.close()
        if prepared._asset_transaction is transaction:
            prepared._transfer_asset_transaction()

    try:
        with source.open() as fh:
            staged = target_repository.stage(fh, max_bytes=max_bytes)
    except (ImportLimitError, OSError, ValueError) as ex:
        release_transaction()
        fail((_diagnostic("import.commit.source_unstorable",
                          detail=str(ex)),))
    if staged.asset_id != source.asset_id:
        release_transaction()
        fail((_diagnostic("import.commit.source_changed"),))
    also_attach = None
    if attachment is not None:
        attach_source = attachment.source
        if attach_source is None:
            release_transaction()
            fail((_diagnostic("import.commit.source_unstorable",
                              detail="the attachment has been released"),))
        try:
            with attach_source.open() as fh:
                attach_staged = target_repository.stage(
                    fh, max_bytes=max_bytes)
        except (ImportLimitError, OSError, ValueError) as ex:
            release_transaction()
            fail((_diagnostic("import.commit.source_unstorable",
                              detail=str(ex)),))
        if attach_staged.asset_id != attach_source.asset_id:
            release_transaction()
            fail((_diagnostic("import.commit.source_changed"),))
        attach_record = ImportRecord.attachment(source=attach_source.asset_id)
        also_attach = (attach_record, attachment.source_asset)
    def apply_document_commit():
        return commit_import(
            document, prepared.ir, prepared.delta,
            source_asset=prepared.source_asset, mode=mode,
            limits=prepared.limits, also_attach=also_attach,
            provisional_run=provisional_run)

    required_assets = {source.asset_id.hex}
    required_assets.update(
        asset.asset_id.hex for asset in prepared.delta.media_assets)
    required_assets.update(
        page.asset_id.hex for page in prepared.delta.source_pages)
    if attachment is not None:
        required_assets.add(attachment.source.asset_id.hex)

    try:
        if transaction is None:
            result = apply_document_commit()
        else:
            with transaction.publish(required_assets):
                result = apply_document_commit()
    except (ImportLimitError, OSError, ValueError, TypeError) as ex:
        release_transaction()
        fail((_diagnostic("import.commit.failed", detail=str(ex)),))
    except BaseException:
        release_transaction()
        raise
    if prepared._asset_transaction is transaction:
        prepared._transfer_asset_transaction()
    return result


class PreparedAttachment:
    """A source file staged for the "attach original source" mode:
    ``source_asset`` (its ``import_source`` descriptor) and ``filename``. It
    owns the staged copy until :meth:`close`; it is also a context manager."""

    def __init__(self, *, source, source_asset, filename):
        self._source = source
        self.source_asset = source_asset
        self.filename = filename

    @property
    def source(self):
        return self._source

    def close(self):
        """Release the staged copy. Idempotent."""
        if self._source is not None:
            self._source.close()
            self._source = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def prepare_attachment(open_stream, *, filename, max_bytes, cancelled=None):
    """Stage the source ``open_stream`` opens for attachment -- pipeline step
    1 only: one bounded, hashed copy. The file's content is never parsed, not
    even probed (the specification: "stores the file and provenance without
    attempting conversion"), so its format is recorded as undetermined
    (:data:`~monolith_core.import_record.ATTACHED_SOURCE_FORMAT`) and no
    adapter is named. Raises :class:`ImportFailed` at the ``stage`` stage, or
    :class:`ImportCancelled`."""
    try:
        source = stage_source(open_stream, max_bytes=max_bytes,
                              cancelled=cancelled)
    except IngestCancelled:
        raise ImportCancelled("cancelled")
    except ImportLimitError as ex:
        raise ImportFailed("stage", (_diagnostic(
            "import.stage.limit", resource=ex.resource, observed=ex.observed,
            allowed=ex.allowed),))
    except (OSError, ValueError) as ex:
        raise ImportFailed("stage", (_diagnostic(
            "import.stage.unreadable", detail=str(ex)),))
    try:
        descriptor = _source_asset(
            asset_id=source.asset_id, byte_length=source.byte_length,
            source_format=ATTACHED_SOURCE_FORMAT, original_filename=filename,
            adapter=None, adapter_version=None)
    except BaseException:
        source.close()
        raise
    return PreparedAttachment(source=source, source_asset=descriptor,
                              filename=filename)


def commit_attachment(document, prepared, *, repository, max_bytes):
    """Copy the staged original into the document's asset ``repository``
    (verified: its hash must be the staged one) and commit its ``attach``
    record and the preserved source as ONE undoable transaction -- no content
    is inserted. Returns the ``ImportRecord``. A failure raises
    :class:`ImportFailed` at the ``commit`` stage (no report: nothing was
    converted), after the document has been rolled back completely."""
    source = prepared.source
    if source is None:
        raise ValueError("the prepared attachment has been released")
    try:
        transaction = (
            repository.begin_transaction()
            if callable(getattr(repository, "begin_transaction", None))
            else None)
    except (OSError, ValueError, TypeError) as ex:
        raise ImportFailed("commit", (_diagnostic(
            "import.commit.source_unstorable", detail=str(ex)),))
    target_repository = transaction if transaction is not None else repository
    try:
        with source.open() as fh:
            staged = target_repository.stage(fh, max_bytes=max_bytes)
    except (ImportLimitError, OSError, ValueError) as ex:
        if transaction is not None:
            transaction.close()
        raise ImportFailed("commit", (_diagnostic(
            "import.commit.source_unstorable", detail=str(ex)),))
    if staged.asset_id != source.asset_id:
        if transaction is not None:
            transaction.close()
        raise ImportFailed("commit", (_diagnostic(
            "import.commit.source_changed"),))
    record = ImportRecord.attachment(source=source.asset_id)
    try:
        if transaction is None:
            document.apply_import([], [], [], record, prepared.source_asset)
        else:
            with transaction.publish((source.asset_id.hex,)):
                document.apply_import(
                    [], [], [], record, prepared.source_asset)
    except (ImportLimitError, OSError, ValueError, TypeError) as ex:
        if transaction is not None:
            transaction.close()
        raise ImportFailed("commit", (_diagnostic(
            "import.commit.failed", detail=str(ex)),))
    except BaseException:
        if transaction is not None:
            transaction.close()
        raise
    return record
