"""monolith_core.import_adapter -- the contract every document import adapter
implements (import specification section 3.5).

The specification's bounded interface is::

    probe(source, limits) -> ProbeResult
    parse(source, options, limits, cancellation) -> ImportIR
    validate(ir, limits) -> ValidationResult
    map(ir, target_capabilities, options) -> DocumentDelta
    report(ir, delta) -> ImportReport

An adapter implements the two format-specific steps --
:meth:`ImportAdapter.probe` and :meth:`ImportAdapter.parse`. The other three
are shared by every format,
so no adapter can implement them differently: validation is ``ImportIR``'s own
construction and bounded ``from_dict``; mapping is ``import_delta.map_ir``
(the IR is format-neutral by design, and there is one target model); the
report is ``ImportDelta.report``.

**Options.** The conversion choices a format offers the user (``parse``'s
``options``) are a closed schema each adapter declares in
:attr:`ImportAdapter.OPTIONS`: an option's name and the string values it may
take, the first its default -- or a :class:`TextOption`, whose values are
text written in one canonical form (a choice of pages: a
:class:`PageSetOption`). :meth:`ImportAdapter.resolve_options` is the one
validation of a request's options -- an unknown name or value is refused,
every declared option is present in its result -- and the options cross the
worker's process boundary as one scalar parameter each
(:func:`option_params` / :func:`options_from_params`), so the worker protocol
carries them without change.

**Recognition.** A format may read some of its content from pictures of its
pages -- text recognized by an OCR engine (``ocr_engine``) -- when its
options ask it to (:meth:`ImportAdapter.needs_recognition`, decided from the
options alone, never the source). The pipeline then asks the adapter, in
the worker, which pages to recognize and in which languages
(:meth:`ImportAdapter.recognition_plan`, a :class:`RecognitionPlan`), has
them drawn and recognized, and hands the adapter the source with what was
recognized as ONE file (``ocr_bundle``) to parse: the worker still reads one
file. No adapter but one that declares recognition is ever asked.

Adapters run ONLY inside the supervised import worker (``import_worker``),
which confines them to reading the one staged source -- no network, no writes,
no subprocesses, no further imports -- in a process where no document exists.
So an adapter must import everything it needs at module level, and never
touches Qt or a ``Document``. Adapters are independently versioned
(:attr:`ImportAdapter.VERSION`); the registry of adapters this build ships is
``import_registry``.

Qt-free.
"""

import abc
import contextlib
import math

from .import_report import (
    SourceSpan, require_finite, require_keys, require_text)
from .media_model import (
    AssetId, FrozenValue as _FrozenValue, require_int as _require_int,
)


# The views of a document's tracked changes an adapter offers as its
# ``revisions`` option, the first the default: ``current`` (every change
# accepted: the document as it now reads) and ``original`` (every change
# rejected: as it read before) -- the fidelity policy that tracked changes
# are never silently accepted or rejected.
REVISION_VIEWS = ("current", "original")


class TextOption(abc.ABC):
    """An option whose value is text in one canonical form: :attr:`DEFAULT`
    is its default, and :meth:`normalize` checks a value and returns that
    form, so two ways of writing the same choice are the same option
    value."""

    DEFAULT = None

    @abc.abstractmethod
    def normalize(self, value):
        """The canonical form of ``value``; ``ValueError`` when it is not a
        value of this option."""


class PageSetOption(TextOption):
    """An option whose value is a set of pages of the source: ``"all"`` (the
    default), or page numbers and ranges separated by commas -- ``"3"``,
    ``"1-4, 7, 9-12"`` -- 1-based, each range's first page not after its
    last. :meth:`normalize` checks a value and returns its one canonical
    form (``"all"``, or the pages as ascending, merged ranges without spaces:
    ``"1-4,7,9-12"``), so two ways of writing the same pages are the same
    option value; :meth:`pages` gives the pages of a canonical value in a
    source of a known page count. Bounded: at most :data:`MAX_TEXT` characters
    and :data:`MAX_ITEMS` numbers or ranges."""

    DEFAULT = "all"
    MAX_TEXT = 4096
    MAX_ITEMS = 1024

    def normalize(self, value):
        """The canonical form of ``value``; ``ValueError`` when it is not a
        page set."""
        if not isinstance(value, str):
            raise ValueError("a page set must be a string, got %s"
                             % type(value).__name__)
        if len(value) > self.MAX_TEXT:
            raise ValueError("a page set is at most %d characters"
                             % self.MAX_TEXT)
        text = "".join(value.split())
        if text.lower() == self.DEFAULT:
            return self.DEFAULT
        if not text:
            raise ValueError("no pages are named")
        items = text.split(",")
        if len(items) > self.MAX_ITEMS:
            raise ValueError("a page set names at most %d pages or ranges"
                             % self.MAX_ITEMS)
        ranges = []
        for item in items:
            first, dash, last = item.partition("-")
            if not dash:
                last = first
            if not (first.isascii() and first.isdigit()
                    and last.isascii() and last.isdigit()):
                raise ValueError("%r is not a page number or a range of "
                                 "pages" % item)
            start, end = int(first), int(last)
            if start < 1:
                raise ValueError("pages are numbered from 1")
            if start > end:
                raise ValueError("the range %s starts after it ends" % item)
            ranges.append((start, end))
        ranges.sort()
        merged = [list(ranges[0])]
        for start, end in ranges[1:]:
            if start <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        return ",".join(str(a) if a == b else "%d-%d" % (a, b)
                        for a, b in merged)

    def pages(self, value, count):
        """The pages ``value`` (a page set, normalized here) names in a source
        of ``count`` pages, ascending; ``ValueError`` when one is past its
        last page."""
        canonical = self.normalize(value)
        if canonical == self.DEFAULT:
            return tuple(range(1, count + 1))
        pages = []
        for item in canonical.split(","):
            first, _dash, last = item.partition("-")
            start, end = int(first), int(last or first)
            if end > count:
                raise ValueError("the source has %d page(s); page %d is not "
                                 "one of them" % (count, end))
            pages.extend(range(start, end + 1))
        return tuple(pages)


class ProbeResult(_FrozenValue):
    """An adapter's recognition of a source: the adapter and its version, the
    format it detected (a MIME type), and its confidence in ``(0, 1]``."""

    __slots__ = ("adapter", "adapter_version", "detected_format", "confidence")

    def __init__(self, *, adapter, adapter_version, detected_format,
                 confidence):
        self._set("adapter", require_text(adapter, "ProbeResult.adapter",
                                          allow_empty=False))
        self._set("adapter_version", _require_int(
            adapter_version, "ProbeResult.adapter_version", minimum=1))
        self._set("detected_format", require_text(
            detected_format, "ProbeResult.detected_format", allow_empty=False))
        if (type(confidence) not in (int, float) or isinstance(confidence, bool)
                or not math.isfinite(confidence)
                or not 0.0 < confidence <= 1.0):
            raise ValueError("ProbeResult.confidence must be a number in "
                             "(0, 1], got %r" % (confidence,))
        self._set("confidence", float(confidence))

    def to_dict(self):
        return {"adapter": self.adapter,
                "adapter_version": self.adapter_version,
                "detected_format": self.detected_format,
                "confidence": self.confidence}

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or set(data) != {
                "adapter", "adapter_version", "detected_format", "confidence"}:
            raise ValueError("a ProbeResult needs exactly adapter, "
                             "adapter_version, detected_format and confidence")
        return cls(adapter=data["adapter"],
                   adapter_version=data["adapter_version"],
                   detected_format=data["detected_format"],
                   confidence=data["confidence"])


class RecognitionPlan(_FrozenValue):
    """What an adapter asks to have recognized before it parses: the
    ``languages`` to recognize text in (``ocr_engine.language_spec``'s
    form, checked where it is used) and its ``pages`` -- ``(page, width_pt,
    height_pt)``, each a 1-based page number, ascending and once, and the
    page's displayed size in points, which the picture of it is drawn at.
    No pages: nothing needs recognizing."""

    __slots__ = ("languages", "pages")

    def __init__(self, *, languages, pages):
        self._set("languages", require_text(
            languages, "RecognitionPlan.languages", allow_empty=False))
        checked = []
        for item in pages:
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                raise ValueError("a RecognitionPlan page is (page, width_pt, "
                                 "height_pt), got %r" % (item,))
            page = _require_int(item[0], "RecognitionPlan page", minimum=1)
            if checked and page <= checked[-1][0]:
                raise ValueError("RecognitionPlan pages must ascend, each "
                                 "once: %d after %d" % (page, checked[-1][0]))
            checked.append((page, require_finite(
                item[1], "RecognitionPlan width_pt", minimum=0.0,
                strict_minimum=True), require_finite(
                item[2], "RecognitionPlan height_pt", minimum=0.0,
                strict_minimum=True)))
        self._set("pages", tuple(checked))

    def to_dict(self):
        return {"languages": self.languages,
                "pages": [list(page) for page in self.pages]}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "RecognitionPlan", ("languages", "pages"))
        if not isinstance(data["pages"], list):
            raise ValueError("RecognitionPlan.pages must be a list")
        return cls(languages=data["languages"], pages=data["pages"])


class FileReferences(_FrozenValue):
    """The files a source refers to that may sit beside it: candidate member
    names (relative, ``/``-separated), each a name a reference in the source
    would read, resolved by the adapter's own rules. Format-neutral -- the
    importer intersects them with the names a folder import would take to
    decide whether to offer reading the whole folder with a single chosen
    file. Bounded by :data:`MAX_FILE_REFERENCES`, so a pathological source
    cannot return an unbounded list across the worker boundary."""

    __slots__ = ("names",)

    MAX_FILE_REFERENCES = 100_000

    def __init__(self, *, names):
        checked = []
        for name in names:
            checked.append(require_text(name, "FileReferences name",
                                        allow_empty=False))
        if len(checked) > self.MAX_FILE_REFERENCES:
            raise ValueError("a FileReferences lists at most %d names, got %d"
                             % (self.MAX_FILE_REFERENCES, len(checked)))
        self._set("names", tuple(checked))

    def to_dict(self):
        return {"names": list(self.names)}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "FileReferences", ("names",))
        if not isinstance(data["names"], list):
            raise ValueError("FileReferences.names must be a list")
        return cls(names=data["names"])


class DependencyInventory(_FrozenValue):
    """The external components a source declares it needs -- for LaTeX, the
    files the installed TeX distribution must provide (the document class, the
    packages, the bibliography style). Each component is ``(name, kind,
    local)``: ``name`` the file the distribution is searched for (``"article.
    cls"``, ``"siunitx.sty"``, ``"plain.bst"``), ``kind`` a short label of
    what it is (one of :data:`COMPONENT_KINDS`), and ``local`` whether the
    source itself supplies it (a class or style file shipped inside the
    project), in which case the distribution need not. ``engine`` is the
    engine the source targets, for context.

    Format-neutral and purely descriptive: it is read from the source alone,
    in the confined worker, and names no path on this machine -- so it is
    deterministic, the same for the same source on every machine. Whether a
    non-local component is actually installed is a separate, machine-dependent
    question answered outside the worker (``latex_dependencies``), never here.
    Bounded by :data:`MAX_COMPONENTS`, so a pathological source cannot return
    an unbounded list across the worker boundary."""

    __slots__ = ("components", "engine")

    MAX_COMPONENTS = 100_000
    COMPONENT_KINDS = ("class", "package", "bibstyle")

    def __init__(self, *, components, engine):
        checked = []
        for item in components:
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                raise ValueError("a DependencyInventory component is (name, "
                                 "kind, local), got %r" % (item,))
            name = require_text(item[0], "DependencyInventory component name",
                                allow_empty=False)
            kind = require_text(item[1], "DependencyInventory component kind",
                                allow_empty=False)
            if kind not in self.COMPONENT_KINDS:
                raise ValueError("a DependencyInventory component kind is one "
                                 "of %s, got %r"
                                 % (", ".join(self.COMPONENT_KINDS), kind))
            if not isinstance(item[2], bool):
                raise ValueError("a DependencyInventory component's local flag "
                                 "must be a bool, got %r" % (item[2],))
            checked.append((name, kind, item[2]))
        if len(checked) > self.MAX_COMPONENTS:
            raise ValueError("a DependencyInventory lists at most %d "
                             "component(s), got %d"
                             % (self.MAX_COMPONENTS, len(checked)))
        self._set("components", tuple(checked))
        self._set("engine", require_text(engine, "DependencyInventory.engine"))

    def to_dict(self):
        return {"components": [list(component)
                               for component in self.components],
                "engine": self.engine}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "DependencyInventory", ("components", "engine"))
        if not isinstance(data["components"], list):
            raise ValueError("DependencyInventory.components must be a list")
        return cls(components=data["components"], engine=data["engine"])


class RepairLedgerEntry(_FrozenValue):
    """One correction made to a reference build's COPY of a source -- never to
    the source itself, and never seen by the editable import, which reads the
    original (import specification A10: the correction ledger). ``rule`` and
    ``rule_version`` name the whitelisted rule whose precondition proved it;
    ``span`` (a byte :class:`~monolith_core.import_report.SourceSpan`) is the
    file of the source it edits and where -- an insertion, so the span is empty
    (``start == end``); ``inserted`` is the text inserted there, printable
    ASCII and line ends only, so it is the same bytes in every encoding a
    source can be read in; ``before_sha256`` and ``after_sha256`` are the
    file's SHA-256 before and after the edit, so the edit applies only to the
    exact bytes it was proven on and is checked once applied.

    Format-neutral and purely descriptive: it is proven from the source alone,
    in the confined worker, and names no path on this machine -- so it is the
    same for the same source on every machine. Whether it is applied depends on
    the reference build, which applies it to its own copy only. Bounded by
    :data:`MAX_INSERTED_CHARS`, so a pathological source cannot send an
    unbounded edit across the worker boundary."""

    __slots__ = ("rule", "rule_version", "span", "inserted", "before_sha256",
                 "after_sha256")

    MAX_INSERTED_CHARS = 1024

    def __init__(self, *, rule, rule_version, span, inserted, before_sha256,
                 after_sha256):
        self._set("rule", require_text(rule, "RepairLedgerEntry.rule",
                                       allow_empty=False))
        self._set("rule_version", _require_int(
            rule_version, "RepairLedgerEntry.rule_version", minimum=1))
        if not isinstance(span, SourceSpan):
            raise TypeError("RepairLedgerEntry.span must be a SourceSpan, got "
                            "%s" % type(span).__name__)
        if span.unit != "byte" or span.start != span.end:
            raise ValueError("RepairLedgerEntry.span must be an empty byte "
                             "span (an insertion), got %r" % (span,))
        self._set("span", span)
        inserted = require_text(inserted, "RepairLedgerEntry.inserted",
                                allow_empty=False)
        if len(inserted) > self.MAX_INSERTED_CHARS:
            raise ValueError("RepairLedgerEntry.inserted is at most %d "
                             "characters, got %d"
                             % (self.MAX_INSERTED_CHARS, len(inserted)))
        if not all(char in "\n\r" or " " <= char <= "~" for char in inserted):
            raise ValueError("RepairLedgerEntry.inserted must be printable "
                             "ASCII and line ends only, got %r" % (inserted,))
        self._set("inserted", inserted)
        before = AssetId(before_sha256).hex
        after = AssetId(after_sha256).hex
        if before == after:
            raise ValueError("RepairLedgerEntry.after_sha256 equals "
                             "before_sha256: an insertion changes the file")
        self._set("before_sha256", before)
        self._set("after_sha256", after)

    def to_dict(self):
        return {"rule": self.rule, "rule_version": self.rule_version,
                "span": self.span.to_dict(), "inserted": self.inserted,
                "before_sha256": self.before_sha256,
                "after_sha256": self.after_sha256}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "RepairLedgerEntry",
                     ("rule", "rule_version", "span", "inserted",
                      "before_sha256", "after_sha256"))
        return cls(rule=data["rule"], rule_version=data["rule_version"],
                   span=SourceSpan.from_dict(data["span"]),
                   inserted=data["inserted"],
                   before_sha256=data["before_sha256"],
                   after_sha256=data["after_sha256"])

    def __eq__(self, other):
        return (isinstance(other, RepairLedgerEntry)
                and other.to_dict() == self.to_dict())

    def __hash__(self):
        return hash((self.rule, self.rule_version, self.span, self.inserted,
                     self.before_sha256, self.after_sha256))

    def __repr__(self):
        return "RepairLedgerEntry(%r v%d, %r)" % (self.rule, self.rule_version,
                                                  self.span)


# The worker-request parameter that carries option ``name`` is this prefix
# followed by the name.
OPTION_PARAM_PREFIX = "option."


def option_params(options):
    """The worker-request parameters carrying ``options`` (a dict of option
    name to string value): one parameter each, named by
    :data:`OPTION_PARAM_PREFIX` and the option's name."""
    if not isinstance(options, dict):
        raise ValueError("import options must be a dict, got %s"
                         % type(options).__name__)
    return {OPTION_PARAM_PREFIX + require_text(name, "import option name",
                                               allow_empty=False): value
            for name, value in options.items()}


def options_from_params(params):
    """The options a worker request's ``params`` (``(name, value)`` pairs)
    carry: every parameter named by :data:`OPTION_PARAM_PREFIX` and a name,
    by that name. Their validity is the adapter's to judge
    (:meth:`ImportAdapter.resolve_options`)."""
    return {name[len(OPTION_PARAM_PREFIX):]: value for name, value in params
            if name.startswith(OPTION_PARAM_PREFIX)}


class ImportAdapter(abc.ABC):
    """One document format's reader. Subclasses set :attr:`NAME` (a stable
    identifier), :attr:`VERSION` (a positive int, raised whenever the parse
    changes), :attr:`FORMATS` (the MIME types it reads) and :attr:`EXTENSIONS`
    (the file extensions its files carry, lower-case with the dot -- a hint
    for the file picker's filter only: recognition is always by content),
    optionally :attr:`OPTIONS` (the conversion choices it offers: option name
    -> the tuple of string values it may take, the first its default, or a
    :class:`TextOption`), and
    implement :meth:`probe` and :meth:`parse` -- and, for a format that
    reads text recognized in pictures of its pages, :meth:`needs_recognition`
    and :meth:`recognition_plan`."""

    NAME = None
    VERSION = None
    FORMATS = ()
    EXTENSIONS = ()
    OPTIONS = {}

    def resolve_options(self, options):
        """``options`` checked against :attr:`OPTIONS` and completed: every
        declared option, the value given or else its default. ``ValueError``
        for anything but a dict, an option this adapter does not declare, or
        a value the option does not allow."""
        if not isinstance(options, dict):
            raise ValueError("import options must be a dict, got %s"
                             % type(options).__name__)
        unknown = sorted(str(name) for name in options
                         if name not in self.OPTIONS)
        if unknown:
            raise ValueError("the %s importer has no option(s) %s"
                             % (self.NAME, ", ".join(unknown)))
        resolved = {}
        for name in sorted(self.OPTIONS):
            choices = self.OPTIONS[name]
            if isinstance(choices, TextOption):
                try:
                    resolved[name] = choices.normalize(
                        options.get(name, choices.DEFAULT))
                except ValueError as ex:
                    raise ValueError("the %s importer's option %r: %s"
                                     % (self.NAME, name, ex)) from None
                continue
            value = options.get(name, choices[0])
            if not isinstance(value, str) or value not in choices:
                raise ValueError("the %s importer's option %r must be one of "
                                 "%s, got %r" % (self.NAME, name,
                                                 ", ".join(choices), value))
            resolved[name] = value
        return resolved

    @abc.abstractmethod
    def probe(self, header, filename, path, limits):
        """A :class:`ProbeResult` when the source is this adapter's format,
        else None. ``header`` is its first bytes; ``path`` names the staged
        source, for a format whose recognition needs more than its head (an
        Office Open XML package is identified by its ZIP directory and its
        main part's content type), read only inside the confined worker and
        within ``limits``; ``filename`` is the source's display name, a hint
        only: recognition is by content."""

    @abc.abstractmethod
    def parse(self, stream, *, source_sha256, source_bytes, filename, options,
              limits, cancelled, build_numbers=None, build_pages=None):
        """Read the whole source from the binary ``stream`` and return its
        ``ImportIR`` -- carrying ``source_sha256`` / ``source_bytes`` as its
        source identity and this adapter's NAME and VERSION -- under
        ``limits``. Raise ``ImportLimitError`` for a budget breach and
        ``ValueError`` for a source that is not valid in its format.
        ``options`` are the conversion choices :attr:`OPTIONS` declares,
        passed through :meth:`resolve_options` by the adapter itself.
        ``cancelled`` is a zero-argument callable (or None) the adapter may
        poll; the supervisor also ends a cancelled worker outright.

        ``build_numbers`` (optional) is the numbers a reference build of the
        same source printed -- a ``{label: printed_number}`` mapping read from
        the build's ``.aux`` as data (``latex_build_aux``) -- for a format whose
        numbers the reference build can resolve where the source alone cannot
        (the LaTeX adapter, import specification A8). It is adapter-specific and
        opaque: a format that has no reference build never receives it, and an
        adapter that cannot use it ignores it. None when no build ran.
        ``build_pages`` (optional) is that build's pages for the same labels
        (``{label: page}``, what LaTeX's ``\\pageref`` prints), passed and
        used likewise."""

    def needs_recognition(self, options):
        """Whether parsing under ``options`` (checked by
        :meth:`resolve_options`, which raises ``ValueError``) reads text
        recognized in pictures of the source's pages -- decided from the
        options alone. A format that never does (this default): False."""
        self.resolve_options(options)
        return False

    def recognition_plan(self, stream, *, options, limits):
        """The :class:`RecognitionPlan` for parsing the source in the binary
        ``stream`` under ``options`` -- which pages to recognize, at what
        size, in which languages -- read in the confined worker within
        ``limits``. Asked only when :meth:`needs_recognition` is true, so a
        format that never recognizes (this default) refuses
        (``ValueError``)."""
        raise ValueError("a %s source is not read by recognition" % self.NAME)

    def file_references(self, stream, *, options, limits):
        """The files the source in the binary ``stream`` refers to that may
        sit beside it, as a :class:`FileReferences` -- read in the confined
        worker within ``limits``, under ``options`` (checked by
        :meth:`resolve_options`). It is the import's pre-read probe: when a
        single file is chosen, the importer learns from it whether the file
        pulls in others from its folder, so it can offer to read the folder
        rather than silently drop them. A format whose sources never reference
        sibling files (this default) refers to none."""
        self.resolve_options(options)
        return FileReferences(names=())

    def needs_dependency_check(self, options):
        """Whether a source of this format declares external components an
        installed tool must provide (:meth:`dependency_inventory`) -- decided
        from ``options`` alone (checked by :meth:`resolve_options`, which
        raises ``ValueError``). A format that depends on nothing outside its
        own file (this default): False."""
        self.resolve_options(options)
        return False

    def dependency_inventory(self, stream, *, options, limits):
        """The external components the source in the binary ``stream``
        declares it needs, as a :class:`DependencyInventory` -- read in the
        confined worker within ``limits``, under ``options`` (checked by
        :meth:`resolve_options`). Read from the source alone, so it is
        deterministic and names no path on this machine; whether a component
        is installed is answered elsewhere, never here. A format that depends
        on nothing (this default) declares none."""
        self.resolve_options(options)
        return DependencyInventory(components=(), engine="")

    def build_corrections(self, stream, *, options, limits):
        """The corrections, each a :class:`RepairLedgerEntry`, that a reference
        build of the source in the binary ``stream`` may apply to its own copy
        -- each proven from the source's structure by a whitelisted rule, read
        in the confined worker within ``limits``, under ``options`` (checked by
        :meth:`resolve_options`). They never touch the source or the editable
        import, which reads the original; a build applies them only when its
        copy of the original did not build and the corrected copy does. A
        format that has no reference build (this default) proves none."""
        self.resolve_options(options)
        return ()

    def media_reader(self, stream, *, limits):
        """A context manager over the source in the binary ``stream``,
        opened once under ``limits`` in the confined worker, that yields
        ``read(media_ref)``: the bytes of the media ``media_ref`` names -- a
        locator this adapter wrote into an IR ``image`` node -- however many
        a document holds, each read from that one opening. ``read`` raises
        ``ValueError`` when the source holds no such media; a format that
        embeds none (this default) holds none."""
        return contextlib.nullcontext(self._no_media)

    def _no_media(self, media_ref):
        """:meth:`media_reader`'s ``read`` for a format that embeds no
        media."""
        raise ValueError("a %s source holds no embedded media" % self.NAME)

    def probe_result(self, detected_format, confidence):
        """This adapter's :class:`ProbeResult` for ``detected_format``."""
        return ProbeResult(adapter=self.NAME, adapter_version=self.VERSION,
                           detected_format=detected_format,
                           confidence=confidence)
