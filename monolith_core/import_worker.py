"""monolith_core.import_worker -- the supervised import worker process.

Run by ``worker_supervisor`` as ``python -E -s -m monolith_core.import_worker``:
it reads ONE :class:`~monolith_core.worker_protocol.WorkerRequest` frame from
stdin, runs the named task from a closed registry (:data:`TASKS`) on the ONE
input file the request names, writes ONE
:class:`~monolith_core.worker_protocol.WorkerResponse` frame to stdout, and
exits. Untrusted input is parsed here, never in the application process, so a
hang, a crash or a memory blow-up in a parser ends this process, not Monolith.

Before the task sees any input, the worker confines itself
(``worker_runtime``, the life every worker shares): every module the task
needs is already imported (this module's imports), and an audit hook then
refuses any other file, any further module, any network access, any
file-system change, and starting any program -- with one exception, granted
by this module alone (:func:`_program_for`): the ``recognize_page`` task may
start exactly the recognition command its request names
(``ocr_engine.recognition_command``: the OCR engine reading the page image
from standard input and writing what it recognized to standard output),
and nothing else. The memory limit applies to that command too.

The ``recognize_page`` task recognizes the text of one rendered page image
(``ocr_engine.recognize``) and returns its ``ocr_engine.RecognizedPage``.

The ``plan_recognition`` task asks the selected adapter which pages of the
staged document it needs recognized before it parses, and in which
languages (``ImportAdapter.recognition_plan``: an ``import_adapter.
RecognitionPlan``).

The ``extract_media`` task returns the bytes of media parts a parsed IR
references -- a numbered list of them, every part read from the one opening
of the source its adapter makes (``ImportAdapter.media_reader``) -- each
checked against the content id the IR recorded and encoded in base64 for the
frame (bounded by the caller's per-asset ceiling and the frame's own). Each
part is answered on its own: its bytes, or the reason it could not be read,
worded as a whole task's failure is (``worker_runtime.task_failure_detail``).
The reply answers the list from its start: the first part always, then each
next while the reply stays within what one part's largest reply would take
(:func:`_task_extract_media`); the caller asks again for the rest
(:func:`encode_media_items` / :func:`decode_media_entries`).

The first registered task is ``probe_media``: the metadata probe
(``image_probe.probe_image_pages``) of pages of one staged media file -- every
page asked, in one task, so a document's many pages of one file cost one
worker, and a PDF's one walk of its page tree. The pages cross as text
(:func:`encode_page_list` / :func:`decode_page_list`); each page's result
crosses as its probe, through :func:`encode_image_probe` /
:func:`decode_image_probe` -- a strict codec that preserves every value
exactly (an integer DPI stays an integer), so a probe read back in the
application is equal to the probe the worker made -- or as the reason that
page was refused, worded as the worker words any rejection
(:func:`encode_page_probes` / :func:`decode_page_probes`).

Qt-free.
"""

import base64
import json
import re
import sys

from . import worker_runtime
from .image_probe import ImageProbe, ImageProbeError, probe_image_pages
from .import_adapter import options_from_params
from .import_limits import ImportLimitError
# The document import adapters, imported HERE -- at start-up, before the
# process confines itself -- because confinement refuses any later import.
from .import_registry import adapter_named, select_adapter
from .import_report import (
    require_bool,
    require_finite,
    require_keys,
    require_optional_int,
    require_text,
)
from .media_model import AssetId, require_int as _require_int
from .ocr_engine import recognition_command, recognize
from .worker_protocol import canonical_json

# A decimal number as ``repr`` writes a float: digits, a point, an exponent.
_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?\Z")
# Page numbers as a request carries them: integers, comma-separated.
_PAGE_LIST = re.compile(r"-?[0-9]+(?:,-?[0-9]+)*\Z")


# -- the ImageProbe wire codec ------------------------------------------------

_PROBE_FIELDS = ("media_kind", "source_format", "pixel_width", "pixel_height",
                 "has_alpha", "physical_dpi_x", "physical_dpi_y",
                 "orientation", "page_count", "width_pt", "height_pt")


def _optional_positive_number(value, name):
    """``None``, or a finite number > 0 returned UNCHANGED (its int / float
    type preserved, so the probe round-trips exactly)."""
    if value is None:
        return None
    require_finite(value, name, minimum=0.0, strict_minimum=True)
    return value


def _optional_flag(value, name):
    if value is None:
        return None
    return require_bool(value, name)


def encode_image_probe(probe):
    """The JSON object for ``probe`` (every field, ``None`` included)."""
    if not isinstance(probe, ImageProbe):
        raise TypeError("encode_image_probe requires an ImageProbe, got %s"
                        % type(probe).__name__)
    return {name: getattr(probe, name) for name in _PROBE_FIELDS}


def decode_image_probe(data):
    """The :class:`~monolith_core.image_probe.ImageProbe` a worker reported,
    validated field by field; any missing, unknown or ill-typed field is
    refused."""
    require_keys(data, "ImageProbe", _PROBE_FIELDS)
    orientation = _require_int(data["orientation"], "ImageProbe.orientation",
                               minimum=1)
    if orientation > 8:
        raise ValueError("ImageProbe.orientation must be 1..8, got %d"
                         % orientation)
    return ImageProbe(
        media_kind=require_text(data["media_kind"], "ImageProbe.media_kind",
                                allow_empty=False),
        source_format=require_text(data["source_format"],
                                   "ImageProbe.source_format",
                                   allow_empty=False),
        pixel_width=require_optional_int(data["pixel_width"],
                                         "ImageProbe.pixel_width", minimum=1),
        pixel_height=require_optional_int(data["pixel_height"],
                                          "ImageProbe.pixel_height",
                                          minimum=1),
        has_alpha=_optional_flag(data["has_alpha"], "ImageProbe.has_alpha"),
        physical_dpi_x=_optional_positive_number(
            data["physical_dpi_x"], "ImageProbe.physical_dpi_x"),
        physical_dpi_y=_optional_positive_number(
            data["physical_dpi_y"], "ImageProbe.physical_dpi_y"),
        orientation=orientation,
        page_count=require_optional_int(data["page_count"],
                                        "ImageProbe.page_count", minimum=1),
        width_pt=_optional_positive_number(data["width_pt"],
                                           "ImageProbe.width_pt"),
        height_pt=_optional_positive_number(data["height_pt"],
                                            "ImageProbe.height_pt"))


# -- the page probes' wire codec ----------------------------------------------

def encode_page_list(pages):
    """The text a request carries ``pages`` as: page numbers (integers, each
    once, at least one), comma-separated, in the order given."""
    pages = list(pages)
    if not pages:
        raise ValueError("a page list names at least one page")
    for page in pages:
        if isinstance(page, bool) or not isinstance(page, int):
            raise TypeError("a page number must be an int, got %s"
                            % type(page).__name__)
    if len(set(pages)) != len(pages):
        raise ValueError("a page list names a page twice")
    return ",".join(str(page) for page in pages)


def decode_page_list(text, limits):
    """The page numbers ``text`` (:func:`encode_page_list`) names, in order:
    each once, and no more of them than ``limits.max_image_frames`` -- the
    most pages a file may hold (``ImportLimitError`` "image frames")."""
    text = require_text(text, "probe_media pages", allow_empty=False)
    if not _PAGE_LIST.match(text):
        raise ValueError("probe_media pages is not a page list: %r"
                         % text[:80])
    pages = [int(part) for part in text.split(",")]
    if len(pages) > limits.max_image_frames:
        raise ImportLimitError("image frames", len(pages),
                               limits.max_image_frames)
    if len(set(pages)) != len(pages):
        raise ValueError("probe_media pages names a page twice")
    return pages


def encode_page_probes(results):
    """The JSON list for page probe ``results`` (``image_probe.
    probe_image_pages``): per page ``{"probe": ...}``, or the refusal --
    ``{"refused": "invalid", "detail": ...}`` worded as the worker words a
    rejected input (``worker_runtime.exception_detail``), or ``{"refused":
    "limit", "resource", "observed", "allowed"}``."""
    out = []
    for result in results:
        if isinstance(result, ImageProbe):
            out.append({"probe": encode_image_probe(result)})
        elif isinstance(result, ImportLimitError):
            out.append({"refused": "limit", "resource": result.resource,
                        "observed": result.observed,
                        "allowed": result.allowed})
        elif isinstance(result, ImageProbeError):
            out.append({"refused": "invalid",
                        "detail": worker_runtime.exception_detail(result)})
        else:
            raise TypeError("a page probe result is an ImageProbe, an "
                            "ImageProbeError or an ImportLimitError, got %s"
                            % type(result).__name__)
    return out


def decode_page_probes(data, count):
    """The ``count`` page results a worker reported (:func:`
    encode_page_probes`), validated entry by entry: per page an
    :class:`~monolith_core.image_probe.ImageProbe`, or the refusal as an
    ``image_probe.ImageProbeError`` or an ``ImportLimitError`` (a value, not
    raised)."""
    if not isinstance(data, list) or len(data) != count:
        raise ValueError("the page probes are not a list of %d" % count)
    out = []
    for entry in data:
        if not isinstance(entry, dict):
            raise ValueError("a page probe is not an object")
        if "probe" in entry:
            require_keys(entry, "page probe", ("probe",))
            out.append(decode_image_probe(entry["probe"]))
        elif entry.get("refused") == "invalid":
            require_keys(entry, "page refusal", ("refused", "detail"))
            out.append(ImageProbeError(require_text(
                entry["detail"], "page refusal detail")))
        elif entry.get("refused") == "limit":
            require_keys(entry, "page refusal",
                         ("refused", "resource", "observed", "allowed"))
            out.append(ImportLimitError(
                require_text(entry["resource"], "page refusal resource",
                             allow_empty=False),
                _require_int(entry["observed"], "page refusal observed",
                             minimum=0),
                _require_int(entry["allowed"], "page refusal allowed",
                             minimum=0)))
        else:
            raise ValueError("a page probe is neither a probe nor a "
                             "refusal")
    return tuple(out)


# -- tasks --------------------------------------------------------------------

def _task_probe_media(request):
    """Probe pages of the one staged media file -- ``params["pages"]``
    (:func:`decode_page_list`) -- from its head (``params["header_bytes"]``,
    the size ``media_ingest.PROBE_HEADER_BYTES`` defines) and bounded random
    access to the rest: each page's probe or refusal
    (:func:`encode_page_probes`)."""
    pages = decode_page_list(request.param("pages"), request.limits)
    header_bytes = _require_int(request.param("header_bytes"),
                                "probe_media header_bytes", minimum=1)
    with open(request.input_path, "rb") as fh:
        header = fh.read(header_bytes)
        total = fh.seek(0, 2)

        def read_at(offset, size):
            fh.seek(offset)
            return fh.read(size)

        results = probe_image_pages(header, pages=pages,
                                    import_limits=request.limits,
                                    read_at=read_at, total_size=total)
    return {"probes": encode_page_probes(results)}


def _task_detect_document(request):
    """Recognize the staged document (pipeline step 2): the head of the file
    (``params["header_bytes"]``) offered to every registered adapter, and the
    one that claims it (``import_registry.select_adapter``) -- or None."""
    header_bytes = _require_int(request.param("header_bytes"),
                                "detect_document header_bytes", minimum=1)
    filename = request.param("filename", "") or ""
    with open(request.input_path, "rb") as fh:
        header = fh.read(header_bytes)
    result = select_adapter(header, filename, request.input_path,
                            request.limits)
    return {"detected": result.to_dict() if result is not None else None}


def _build_numbers_param(request, name="build_numbers"):
    """The ``{label: number}`` mapping a ``parse_document`` request carries as
    its ``build_numbers`` parameter -- the numbers a reference build printed,
    read from its ``.aux`` as data by the parent (``latex_build_aux``, import
    specification A8) and sent as one canonical-JSON object of string to string
    -- or None when the request carries none. Read defensively, as all request
    input is: a parameter that is not a JSON object of non-empty string to
    non-empty string yields None, and only well-formed entries are kept. The
    frame's own size ceiling (``worker_protocol.MAX_REQUEST_BYTES``) already
    bounds how large the parameter can be.  ``name`` ``"build_pages"`` reads
    the pages the build's labels stand on (for ``\\pageref``) the same
    way."""
    raw = request.param(name)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    numbers = {}
    for key, value in data.items():
        if (isinstance(key, str) and key and isinstance(value, str) and value):
            numbers[key] = value
    return numbers or None


def _task_parse_document(request):
    """Parse the staged document with the adapter the parent selected
    (pipeline step 3) and return its IR as a dictionary, with the options it
    was parsed under -- the request's (``import_adapter.option_params``),
    checked and completed by the adapter (``resolve_options``). The source
    identity the IR must carry -- the staged copy's SHA-256 and size -- comes
    from the parent, which hashed the bytes while staging them. The numbers a
    reference build printed, when the request carries them, are passed as the
    adapter's ``build_numbers`` (A8), and the pages its labels stand on as
    its ``build_pages``; they are sent only for a format whose numbers a build
    can resolve, so an adapter that does not take them is never called with
    them."""
    adapter = adapter_named(request.param("adapter"))
    source_bytes = _require_int(request.param("source_bytes"),
                                "parse_document source_bytes", minimum=0)
    options = adapter.resolve_options(options_from_params(request.params))
    build_numbers = _build_numbers_param(request)
    extra = {"build_numbers": build_numbers} if build_numbers is not None else {}
    build_pages = _build_numbers_param(request, "build_pages")
    if build_pages is not None:
        extra["build_pages"] = build_pages
    with open(request.input_path, "rb") as fh:
        ir = adapter.parse(
            fh, source_sha256=request.param("source_sha256"),
            source_bytes=source_bytes,
            filename=request.param("filename", "") or "", options=options,
            limits=request.limits, cancelled=None, **extra)
    return {"ir": ir.to_dict(), "options": options}


def _task_plan_recognition(request):
    """The recognition the adapter the parent selected needs before it
    parses the staged document under the request's options: its
    ``RecognitionPlan`` as a dictionary, with the options it was planned
    under (checked and completed by the adapter)."""
    adapter = adapter_named(request.param("adapter"))
    options = adapter.resolve_options(options_from_params(request.params))
    with open(request.input_path, "rb") as fh:
        plan = adapter.recognition_plan(fh, options=options,
                                        limits=request.limits)
    return {"plan": plan.to_dict(), "options": options}


def _task_file_references(request):
    """The files the staged source refers to beside it, as the adapter the
    parent names reads them (``ImportAdapter.file_references``): its
    ``FileReferences`` as a dictionary. The import's pre-read probe, before a
    single chosen file is read, so reading its folder with it can be offered;
    it reads only the one staged source, like every task."""
    adapter = adapter_named(request.param("adapter"))
    options = adapter.resolve_options(options_from_params(request.params))
    with open(request.input_path, "rb") as fh:
        references = adapter.file_references(fh, options=options,
                                             limits=request.limits)
    return {"references": references.to_dict()}


def _task_dependency_inventory(request):
    """The external components the staged source declares it needs, as the
    adapter the parent names reads them
    (``ImportAdapter.dependency_inventory``): its ``DependencyInventory`` as a
    dictionary. Read from the one staged source alone, like every task -- no
    network, no further file, no program; whether a component is actually
    installed is answered in the application, never here."""
    adapter = adapter_named(request.param("adapter"))
    options = adapter.resolve_options(options_from_params(request.params))
    with open(request.input_path, "rb") as fh:
        inventory = adapter.dependency_inventory(fh, options=options,
                                                 limits=request.limits)
    return {"inventory": inventory.to_dict()}


def _task_build_corrections(request):
    """The corrections a reference build may apply to its own copy of the
    staged source, as the adapter the parent names proves them
    (``ImportAdapter.build_corrections``): each ``RepairLedgerEntry`` as a
    dictionary. Proven from the one staged source alone, like every task -- no
    network, no further file, no program; the build that applies them to its
    copy runs in the application, never here."""
    adapter = adapter_named(request.param("adapter"))
    options = adapter.resolve_options(options_from_params(request.params))
    with open(request.input_path, "rb") as fh:
        corrections = adapter.build_corrections(fh, options=options,
                                                limits=request.limits)
    return {"corrections": [entry.to_dict() for entry in corrections]}


def _decimal_param(request, name):
    """A strictly positive number a request carries as decimal text (the
    protocol's parameters are strings, integers and flags): the shortest
    text that reads back as the float, as ``repr`` writes it."""
    text = require_text(request.param(name), "parameter %s" % name,
                        allow_empty=False)
    if not _DECIMAL.match(text):
        raise ValueError("parameter %s is not a decimal number: %r"
                         % (name, text))
    return require_finite(float(text), "parameter %s" % name, minimum=0.0,
                          strict_minimum=True)


def _task_recognize_page(request):
    """Recognize the text of the staged page image (PNG: the whole page as
    displayed, ``params["width_pt"]`` x ``params["height_pt"]`` points, at
    ``params["dpi"]``) in ``params["languages"]`` with the OCR engine
    ``params["engine"]`` -- the one command this task may start
    (:func:`_program_for`) -- and return its ``ocr_engine.RecognizedPage``
    as a dictionary."""
    engine = require_text(request.param("engine"), "recognize_page engine",
                          allow_empty=False)
    with open(request.input_path, "rb") as fh:
        image = fh.read()
    page = recognize(image, binary=engine,
                     width_pt=_decimal_param(request, "width_pt"),
                     height_pt=_decimal_param(request, "height_pt"),
                     dpi=_require_int(request.param("dpi"),
                                      "recognize_page dpi", minimum=1),
                     languages=request.param("languages"),
                     limits=request.limits)
    return {"page": page.to_dict()}


# -- the media extraction's wire codec -----------------------------------------

# The parameters of an ``extract_media`` request besides its numbered media.
_EXTRACT_PARAMS = ("adapter", "max_bytes")
# The parameter names of media item ``i``: its locator and its content id.
_MEDIA_REF = "media_ref.%d"
_MEDIA_ASSET = "asset_id.%d"
# The answer kinds of a media item: its bytes in base64, or why it could not
# be read.
_MEDIA_DATA = "data"
_MEDIA_PROBLEM = "problem"


def media_item_params(index, media_ref, asset_id):
    """The two parameters an ``extract_media`` request carries media item
    ``index`` as: its locator ``media_ref`` (written into an IR ``image``
    node by its adapter) and the hex of its content id ``asset_id``."""
    if isinstance(index, bool) or not isinstance(index, int):
        raise TypeError("a media item index must be an int, got %s"
                        % type(index).__name__)
    if index < 0:
        raise ValueError("a media item index is never negative, got %d"
                         % index)
    media_ref = require_text(media_ref, "extract_media media_ref",
                             allow_empty=False)
    if not isinstance(asset_id, AssetId):
        raise TypeError("a media item's content id must be an AssetId, got "
                        "%s" % type(asset_id).__name__)
    return {_MEDIA_REF % index: media_ref, _MEDIA_ASSET % index: asset_id.hex}


def encode_media_items(items):
    """The parameters an ``extract_media`` request carries ``items`` --
    ``(media_ref, AssetId)``, at least one -- as, numbered in order
    (:func:`media_item_params`)."""
    items = list(items)
    if not items:
        raise ValueError("an extract_media request names at least one media")
    params = {}
    for index, (media_ref, asset_id) in enumerate(items):
        params.update(media_item_params(index, media_ref, asset_id))
    return params


def decode_media_items(request):
    """The ``(media_ref, AssetId)`` items an ``extract_media`` request names
    (:func:`encode_media_items`), in order: numbered from 0 without a gap,
    each with both parameters, and no other parameter beyond
    :data:`_EXTRACT_PARAMS`."""
    params = dict(request.params)
    names = set(params) - set(_EXTRACT_PARAMS)
    count = 0
    while _MEDIA_REF % count in names:
        count += 1
    if count == 0:
        raise ValueError("extract_media names no media")
    expected = ({_MEDIA_REF % index for index in range(count)}
                | {_MEDIA_ASSET % index for index in range(count)})
    if names != expected:
        raise ValueError("extract_media parameters are not a numbered list "
                         "of media: %s" % ", ".join(
                             sorted(names ^ expected)[:5]))
    return [(require_text(params[_MEDIA_REF % index],
                          "extract_media media_ref", allow_empty=False),
             AssetId(params[_MEDIA_ASSET % index]))
            for index in range(count)]


def decode_media_entries(result, count):
    """The answers an ``extract_media`` reply gives to a request of
    ``count`` media (:func:`_task_extract_media`), validated: at least one
    and at most ``count``, in the request's order, each ``("data",
    base64 text)`` or ``("problem", detail)``."""
    require_keys(result, "extract_media result", ("media",))
    entries = result["media"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= count:
        raise ValueError("the extract_media answers are not a list of 1 to "
                         "%d" % count)
    out = []
    for entry in entries:
        if not isinstance(entry, dict) or len(entry) != 1:
            raise ValueError("an extract_media answer is not an object of "
                             "one field")
        (kind, value), = entry.items()
        if kind not in (_MEDIA_DATA, _MEDIA_PROBLEM):
            raise ValueError("an extract_media answer is %r" % (kind,))
        out.append((kind, require_text(value, "extract_media " + kind)))
    return out


def _base64_length(size):
    """The length of the base64 text of ``size`` bytes."""
    return 4 * ((size + 2) // 3)


# The bytes a ``data`` answer takes beyond its base64 text: base64's
# alphabet holds no character JSON escapes, so the text is written as it is.
_DATA_ANSWER_BYTES = len(canonical_json({_MEDIA_DATA: ""}))


def _extracted(read, media_ref, expected, max_bytes):
    """The base64 text of the media part ``media_ref`` names, read by
    ``read`` (an adapter's :meth:`~monolith_core.import_adapter.
    ImportAdapter.media_reader`): refused when its bytes exceed
    ``max_bytes`` or are not the content ``expected`` names (the IR recorded
    that id)."""
    data = read(media_ref)
    if len(data) > max_bytes:
        raise ImportLimitError("media_bytes", len(data), max_bytes)
    if AssetId.from_bytes(data) != expected:
        raise ValueError("media part %r is not the content the document "
                         "recorded" % (media_ref,))
    return base64.b64encode(data).decode("ascii")


def _task_extract_media(request):
    """The media parts the request names (:func:`decode_media_items`), read
    by the adapter ``params["adapter"]`` from one opening of the staged
    document, each answered on its own (:func:`decode_media_entries`): its
    bytes in base64, or the detail of the exception that refused it as a
    whole task's failure would carry it (``worker_runtime.
    task_failure_detail``) -- above ``params["max_bytes"]``, not the content
    its id names, not in the source.

    The answers start at the first part and stop before a part whose answer
    would take the reply past the base64 length of ``params["max_bytes"]``
    -- the largest reply one part could need -- so a reply never needs more
    output, nor more memory, than one part's could. The first part is always
    answered. A part refused for memory, after others, is left unanswered:
    the memory the earlier answers hold may be what it lacked, so it is
    asked again first in a fresh worker, where its refusal is its own."""
    adapter = adapter_named(request.param("adapter"))
    max_bytes = _require_int(request.param("max_bytes"),
                             "extract_media max_bytes", minimum=1)
    items = decode_media_items(request)
    budget = _base64_length(max_bytes)
    answers = []
    used = 0
    with open(request.input_path, "rb") as fh, \
            adapter.media_reader(fh, limits=request.limits) as read:
        for media_ref, expected in items:
            try:
                encoded = _extracted(read, media_ref, expected, max_bytes)
            except Exception as ex:
                if isinstance(ex, MemoryError) and answers:
                    break
                answer = {_MEDIA_PROBLEM: worker_runtime.task_failure_detail(
                    ex, request.limits)}
                size = len(canonical_json(answer))
            else:
                answer = {_MEDIA_DATA: encoded}
                size = _DATA_ANSWER_BYTES + len(encoded)
            if answers:
                size += 1           # the comma before it
                if used + size > budget:
                    break
            answers.append(answer)
            used += size
    return {"media": answers}


# The closed task registry: a request naming anything else is refused.
TASKS = {
    "probe_media": _task_probe_media,
    "detect_document": _task_detect_document,
    "parse_document": _task_parse_document,
    "extract_media": _task_extract_media,
    "recognize_page": _task_recognize_page,
    "plan_recognition": _task_plan_recognition,
    "file_references": _task_file_references,
    "dependency_inventory": _task_dependency_inventory,
    "build_corrections": _task_build_corrections,
}


def _program_for(request):
    """The one command a request's task may start: for ``recognize_page``,
    the recognition command its parameters name (``ocr_engine.
    recognition_command``); for any other task, or parameters that name
    none, nothing."""
    if request.task != "recognize_page":
        return None
    try:
        return recognition_command(
            require_text(request.param("engine"), "recognize_page engine",
                         allow_empty=False),
            dpi=request.param("dpi"), languages=request.param("languages"))
    except (ValueError, TypeError):
        return None


def run_request(request, started):
    """Run ``request``'s task from :data:`TASKS` and return its
    ``WorkerResponse`` (``worker_runtime.run_request``)."""
    return worker_runtime.run_request(request, started, TASKS)


def main():
    """Read one request, confine, run, reply (``worker_runtime.serve``)."""
    return worker_runtime.serve(TASKS, name="import worker",
                                program_for=_program_for)


if __name__ == "__main__":
    sys.exit(main())
