"""monolith_core.ocr_engine -- the text of a page image, recognized (Qt-free).

A scanned page holds a picture of its text, not its text. Monolith reads such
a picture with Tesseract, an open-source OCR engine run as its own program
(import specification Phase 8, mode 4 "OCR scanned pages"). This module is
the one place that knows that program: where it is, which languages it has,
the one command recognition runs, and what it answers.

**Locating it.** :func:`tesseract_binary` resolves ``tesseract`` on ``PATH``
once and caches it -- the rule Monolith already applies to ``pdflatex``,
``xelatex`` and ``kpsewhich`` (``tex_locate``) -- so with no Tesseract
installed nothing is ever started and OCR is simply unavailable
(:func:`available`). :func:`engine_version` and :func:`installed_languages`
ask it, each call bounded by :data:`DEFAULT_TIMEOUT_S`, stdin closed, and any
failure the empty answer, never an exception. ``osd`` (orientation and
script detection data) is not a language text is recognized in, and is not
listed.

**Recognizing.** :func:`recognition_command` is the one command line:
the page image on standard input, hOCR (Tesseract's XHTML output) with
character boxes on standard output, the image's resolution stated, the
chosen languages (:func:`language_spec`: names joined by ``+``, as
Tesseract writes them). No file is written or read by name. The
supervised import worker runs it (``import_worker`` task ``recognize_page``,
whose confinement permits starting exactly this command and nothing else);
:func:`recognize` runs it and reads the answer, bounded by the worker's time
and output budgets.

**Reading the answer.** :func:`parse_hocr` reads hOCR through the hardened
XML parser (``safe_xml``), accepting exactly the XHTML 1.0 Transitional
document type Tesseract declares and nothing else a document type could
bring: its lines (``ocr_line``, and the ``ocr_header``, ``ocr_caption`` and
``ocr_textfloat`` lines Tesseract also writes), each with its box, its
baseline (``baseline slope offset``: from the box's bottom-left corner), its
size (``x_size``) and its ascender and descender depths -- or, for a line
whose text is not upright on the page, its ``textangle`` (the direction its
text runs, a quarter, half or three-quarter turn counter-clockwise from
upright: Tesseract then states no baseline, and the line's size and depths
are measured across its own direction); its words with
their confidence (``x_wconf``); each word's characters (``ocrx_cinfo``) with
their boxes (``x_bboxes``) and confidence (``x_conf``) -- a word Tesseract
gives no characters for is one unit, its whole text in the word's box, its
confidence the word's; and each paragraph's language and direction
(``lang``, ``dir``). A word is one unit too -- its characters' text, in
order, in the word's box, its confidence the word's -- when a character
box Tesseract gives for it does not lie within the word's (by
:data:`BOX_SLACK_PX`):
Tesseract states a recognized character's box in the frame of its block as
the block was turned to be read, never turned back to the page as the
word's and the line's are (``PageIterator::BoundingBoxInternal``, which
leaves ``box_word``'s symbol boxes unrotated), clipped to the image -- on a
line Tesseract turned, a position that is not on the page, and often
clipped past recovery. Positions are
converted from the image's pixels into points on the page as displayed --
the frame an import's regions are measured in (``import_report.
SourceRegion``) -- by the page's size over the image's, the image covering
the page exactly. Every number is checked: a box outside the image, a
confidence outside 0-100, a value that is not a number, refuses the answer
(``ValueError``) rather than passing on a guess.

:class:`RecognizedPage` crosses the worker's boundary as a dictionary
(:meth:`RecognizedPage.to_dict` / :meth:`RecognizedPage.from_dict`, strict:
every key required, none unknown, every value checked again).
"""

import math
import os
import re
import shutil
import threading

from .import_limits import ImportLimitError
from .import_report import (
    require_choice,
    require_finite,
    require_keys,
    require_text,
)
from .media_model import FrozenValue as _FrozenValue, require_int as _require_int
from .process_jobs import run_supervised_process
from .safe_xml import XHTML1_TRANSITIONAL, parse_element_tree

__all__ = (
    "DEFAULT_TIMEOUT_S", "DEFAULT_LANGUAGE", "RECOGNITION_DPI",
    "available", "tesseract_binary", "reset_binary_cache", "engine_version",
    "installed_languages", "language_spec", "recognition_command",
    "render_size",
    "recognize", "parse_hocr", "RecognizedGlyph", "RecognizedWord",
    "RecognizedLine", "RecognizedPage", "LINE_ANGLES", "BOX_SLACK_PX",
)

# Upper bound on how long asking Tesseract its version or its languages may
# take: it answers in milliseconds.
# A freshly extracted Windows beta can spend more than 15 seconds in the
# operating system's first-run inspection of Tesseract and its DLL set.  The
# previous bound therefore made a healthy bundled engine look unavailable on
# the first Import Document attempt, even though an immediate retry worked.
# Keep discovery bounded, but allow the clean-machine cold start to finish.
DEFAULT_TIMEOUT_S = 45.0
# The language recognized in when none is chosen: Tesseract's own default.
DEFAULT_LANGUAGE = "eng"
# The resolution pages are recognized at: Tesseract's documentation asks
# for at least 300 dpi.
RECOGNITION_DPI = 300
# At most this many languages in one recognition.
MAX_LANGUAGES = 16

_MAX_DIAGNOSTIC_BYTES = 64 * 1024
_LANGUAGE_NAME = re.compile(r"[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)?\Z")
_XHTML = "http://www.w3.org/1999/xhtml"
# The classes of the hOCR elements that are lines of text.
_LINE_CLASSES = frozenset(("ocr_line", "ocr_header", "ocr_caption",
                           "ocr_textfloat"))
DIRECTIONS = ("ltr", "rtl", "")
# The directions a recognized line's text runs, degrees counter-clockwise
# from upright: upright, or the ``textangle`` Tesseract states for a line
# turned with its block (hocrrenderer.cpp: 360 less a quarter turn per step
# of the block's orientation).
LINE_ANGLES = (0, 90, 180, 270)
# How far (pixels) a character box Tesseract gives may stand outside its
# word's box and still be a position on the page: Tesseract's own rounding
# of one box against the other, a pixel. A box in a turned block's frame
# (see the module documentation) stands outside by the page's own scale.
BOX_SLACK_PX = 1

_UNRESOLVED = object()
_binary_lock = threading.Lock()
_binary = _UNRESOLVED


# -- the program --------------------------------------------------------------

def tesseract_binary():
    """The resolved ``tesseract`` executable, or None when it is not on
    ``PATH``. Resolved once per process and cached (thread-safe)."""
    global _binary
    if _binary is _UNRESOLVED:
        with _binary_lock:
            if _binary is _UNRESOLVED:
                _binary = shutil.which("tesseract")
    return _binary


def reset_binary_cache():
    """Forget the resolved executable, so the next call resolves it again
    (after Tesseract is installed or removed while Monolith runs)."""
    global _binary
    with _binary_lock:
        _binary = _UNRESOLVED


def available():
    """Whether Tesseract is installed (on ``PATH``)."""
    return tesseract_binary() is not None


def _ask(arguments, timeout_s):
    """The text ``tesseract`` writes for ``arguments`` (stdout and stderr:
    it writes its version to either, by build), or None on any failure."""
    binary = tesseract_binary()
    if binary is None:
        return None
    try:
        completed = run_supervised_process(
            [binary, *arguments], timeout_s=timeout_s,
            max_stdout_bytes=_MAX_DIAGNOSTIC_BYTES,
            max_stderr_bytes=_MAX_DIAGNOSTIC_BYTES)
    except (TypeError, ValueError):
        return None
    if completed.reason or completed.exit_code != 0:
        return None
    return (completed.stdout + b"\n" + completed.stderr).decode(
        "utf-8", "replace")


def engine_version(timeout_s=DEFAULT_TIMEOUT_S):
    """Tesseract's version line (``"tesseract 5.3.4"``), or None."""
    text = _ask(["--version"], timeout_s)
    if text is None:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith("tesseract"):
            return line
    return None


def installed_languages(timeout_s=DEFAULT_TIMEOUT_S):
    """The languages Tesseract can recognize text in, sorted (``osd`` --
    orientation and script detection, not a language -- left out); empty
    when there is no Tesseract or it cannot be asked."""
    text = _ask(["--list-langs"], timeout_s)
    if text is None:
        return ()
    names = set()
    for line in text.splitlines():
        name = line.strip()
        if _LANGUAGE_NAME.match(name) and name != "osd":
            names.add(name)
    return tuple(sorted(names))


def language_spec(value):
    """The canonical language choice of ``value``: language names joined by
    ``+`` (``"eng"``, ``"eng+deu"``), each a Tesseract data name, none
    twice, at most :data:`MAX_LANGUAGES`. Raises ``ValueError``."""
    if not isinstance(value, str):
        raise ValueError("the OCR language must be text")
    names = [name.strip() for name in value.split("+")]
    if not names or any(not _LANGUAGE_NAME.match(n) for n in names):
        raise ValueError("%r is not a language choice (language names "
                         "joined by +, such as eng+deu)" % (value,))
    if len(set(names)) != len(names):
        raise ValueError("%r names a language twice" % (value,))
    if len(names) > MAX_LANGUAGES:
        raise ValueError("at most %d languages can be recognized at once"
                         % MAX_LANGUAGES)
    return "+".join(names)


def recognition_command(binary, *, dpi, languages):
    """The one command recognition runs: the image on standard input, hOCR
    with character boxes on standard output."""
    return [binary, "stdin", "stdout", "--dpi", str(_require_int(
        dpi, "dpi", minimum=1)), "-l", language_spec(languages),
        "-c", "hocr_char_boxes=1", "hocr"]


def render_size(width_pt, height_pt, limits):
    """``(dpi, width_px, height_px)``: the resolution and pixel size a page
    of ``width_pt`` x ``height_pt`` is rendered at for recognition --
    :data:`RECOGNITION_DPI`, or, for a page that would then exceed
    ``limits.max_render_pixels`` (or the per-axis image limits), the
    highest whole resolution within them. The image covers the page
    exactly: its sides are the page's at that resolution, rounded."""
    width_pt = require_finite(width_pt, "width_pt", minimum=0.0,
                              strict_minimum=True)
    height_pt = require_finite(height_pt, "height_pt", minimum=0.0,
                               strict_minimum=True)

    def pixels(dpi):
        return (max(1, int(round(width_pt * dpi / 72.0))),
                max(1, int(round(height_pt * dpi / 72.0))))

    def fits(dpi):
        w, h = pixels(dpi)
        return w * h <= limits.max_render_pixels and \
            w <= limits.max_image_width_px and \
            h <= limits.max_image_height_px

    dpi = RECOGNITION_DPI
    if not fits(dpi):
        scale = min(math.sqrt(limits.max_render_pixels /
                              (width_pt * height_pt)) * 72.0,
                    limits.max_image_width_px * 72.0 / width_pt,
                    limits.max_image_height_px * 72.0 / height_pt)
        dpi = max(1, int(math.floor(scale)))
        while dpi > 1 and not fits(dpi):
            dpi -= 1
        if not fits(dpi):
            w, h = pixels(dpi)
            raise ImportLimitError("render pixels", w * h,
                                   limits.max_render_pixels)
    width_px, height_px = pixels(dpi)
    return dpi, width_px, height_px


def _engine_environment():
    """The environment Tesseract runs in: the application's, with OpenMP
    held to one thread (Tesseract's own advice when it runs beside other
    work; its results do not depend on it)."""
    environment = dict(os.environ)
    environment["OMP_THREAD_LIMIT"] = "1"
    return environment


def recognize(image, *, binary, width_pt, height_pt, dpi, languages,
              limits):
    """The :class:`RecognizedPage` of ``image`` (PNG bytes of the whole
    page, as displayed, at ``dpi``) of a page ``width_pt`` x ``height_pt``,
    recognized in ``languages``. Bounded by ``limits``: the worker's time
    budget (``ImportLimitError`` "OCR time ms") and output budget ("OCR
    output bytes"); an engine failure raises ``ValueError`` with its
    message."""
    command = recognition_command(binary, dpi=dpi, languages=languages)
    allowed_ms = limits.worker_time_budget_ms
    completed = run_supervised_process(
        command, input_bytes=bytes(image), timeout_s=allowed_ms / 1000.0,
        max_stdout_bytes=limits.max_worker_output_bytes,
        max_stderr_bytes=_MAX_DIAGNOSTIC_BYTES,
        memory_limit_bytes=limits.worker_peak_memory_bytes,
        env=_engine_environment())
    if completed.reason == "timed_out":
        raise ImportLimitError("OCR time ms", allowed_ms + 1,
                               allowed_ms) from None
    if completed.reason == "stdout_too_large":
        raise ImportLimitError("OCR output bytes",
                               limits.max_worker_output_bytes + 1,
                               limits.max_worker_output_bytes)
    if completed.reason == "stderr_too_large":
        raise ImportLimitError("OCR stderr bytes",
                               _MAX_DIAGNOSTIC_BYTES + 1,
                               _MAX_DIAGNOSTIC_BYTES)
    if completed.reason == "launch_failed":
        raise ValueError("the OCR engine could not be started: %s"
                         % completed.detail) from None
    if completed.reason:
        raise ValueError("the OCR engine did not complete: %s"
                         % completed.detail) from None
    if completed.exit_code != 0:
        message = [line.strip() for line in completed.stderr.decode(
            "utf-8", "replace").splitlines() if line.strip()]
        raise ValueError("the OCR engine failed (exit status %d)%s"
                         % (completed.exit_code,
                            (": " + "; ".join(message[:3])[:500])
                            if message else ""))
    return parse_hocr(completed.stdout, width_pt=width_pt,
                      height_pt=height_pt, dpi=dpi, limits=limits)


# -- what it recognized -------------------------------------------------------

def _require_box(box, name):
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise ValueError("%s must be four numbers" % name)
    x0, y0, x1, y1 = (require_finite(v, "%s[%d]" % (name, i))
                      for i, v in enumerate(box))
    if x1 < x0 or y1 < y0:
        raise ValueError("%s %r is not ordered" % (name, (x0, y0, x1, y1)))
    return (x0, y0, x1, y1)


def _require_confidence(value, name):
    value = require_finite(value, name, minimum=0.0)
    if value > 100.0:
        raise ValueError("%s must be at most 100, got %r" % (name, value))
    return value


class RecognizedGlyph(_FrozenValue):
    """One recognized character -- or, where Tesseract gives a word no
    characters, the whole word: its ``text``, its ``box`` in page points and
    its ``confidence`` (0-100)."""

    __slots__ = ("text", "box", "confidence")

    def __init__(self, *, text, box, confidence):
        self._set("text", require_text(text, "RecognizedGlyph.text",
                                       allow_empty=False))
        self._set("box", _require_box(box, "RecognizedGlyph.box"))
        self._set("confidence", _require_confidence(
            confidence, "RecognizedGlyph.confidence"))

    def to_dict(self):
        return {"text": self.text, "box": list(self.box),
                "confidence": self.confidence}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "RecognizedGlyph", ("text", "box", "confidence"))
        return cls(text=data["text"], box=data["box"],
                   confidence=data["confidence"])


class RecognizedWord(_FrozenValue):
    """One recognized word: its ``glyphs`` in Tesseract's order, its
    ``box`` in page points and its ``confidence`` (0-100)."""

    __slots__ = ("glyphs", "box", "confidence")

    def __init__(self, *, glyphs, box, confidence):
        glyphs = tuple(glyphs)
        if not glyphs or not all(isinstance(g, RecognizedGlyph)
                                 for g in glyphs):
            raise ValueError("RecognizedWord.glyphs must be one or more "
                             "RecognizedGlyph")
        self._set("glyphs", glyphs)
        self._set("box", _require_box(box, "RecognizedWord.box"))
        self._set("confidence", _require_confidence(
            confidence, "RecognizedWord.confidence"))

    @property
    def text(self):
        return "".join(g.text for g in self.glyphs)

    def to_dict(self):
        return {"glyphs": [g.to_dict() for g in self.glyphs],
                "box": list(self.box), "confidence": self.confidence}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "RecognizedWord", ("glyphs", "box", "confidence"))
        if not isinstance(data["glyphs"], list):
            raise ValueError("RecognizedWord.glyphs must be a list")
        return cls(glyphs=[RecognizedGlyph.from_dict(g)
                           for g in data["glyphs"]],
                   box=data["box"], confidence=data["confidence"])


class RecognizedLine(_FrozenValue):
    """One recognized line: its ``box`` in page points; its ``angle`` -- the
    direction its text runs, degrees counter-clockwise from upright
    (:data:`LINE_ANGLES`: 0, or Tesseract's ``textangle``); for an upright
    line its baseline -- ``baseline_slope`` and ``baseline_offset``
    (points), the baseline at ``x`` standing at ``box[3] + offset + slope *
    (x - box[0])`` -- which a line at another angle does not have (both
    0.0); its ``size``, ``ascenders`` and ``descenders`` (points, Tesseract's
    ``x_size``, ``x_ascenders`` and ``x_descenders``, measured across the
    line's direction); the ``block`` and ``paragraph`` it stands in
    (Tesseract's numbering, from 0, in its reading order); its paragraph's
    ``language`` and ``direction`` (``"ltr"``, ``"rtl"``, or ``""`` when not
    stated); and its ``words``."""

    __slots__ = ("box", "angle", "baseline_slope", "baseline_offset",
                 "size", "ascenders", "descenders", "block", "paragraph",
                 "language", "direction", "words")

    def __init__(self, *, box, angle, baseline_slope, baseline_offset, size,
                 ascenders, descenders, block, paragraph, language,
                 direction, words):
        self._set("box", _require_box(box, "RecognizedLine.box"))
        if isinstance(angle, bool) or angle not in LINE_ANGLES:
            raise ValueError("RecognizedLine.angle must be one of %s, got %r"
                             % (", ".join(map(str, LINE_ANGLES)), angle))
        self._set("angle", int(angle))
        self._set("baseline_slope", require_finite(
            baseline_slope, "RecognizedLine.baseline_slope"))
        self._set("baseline_offset", require_finite(
            baseline_offset, "RecognizedLine.baseline_offset"))
        if self.angle and (self.baseline_slope or self.baseline_offset):
            raise ValueError("a line at %d degrees has no baseline"
                             % self.angle)
        self._set("size", require_finite(size, "RecognizedLine.size",
                                         minimum=0.0))
        self._set("ascenders", require_finite(
            ascenders, "RecognizedLine.ascenders", minimum=0.0))
        self._set("descenders", require_finite(
            descenders, "RecognizedLine.descenders", minimum=0.0))
        self._set("block", _require_int(block, "RecognizedLine.block",
                                        minimum=0))
        self._set("paragraph", _require_int(
            paragraph, "RecognizedLine.paragraph", minimum=0))
        self._set("language", require_text(language,
                                           "RecognizedLine.language"))
        self._set("direction", require_choice(
            direction, "RecognizedLine.direction", DIRECTIONS))
        words = tuple(words)
        if not words or not all(isinstance(w, RecognizedWord)
                                for w in words):
            raise ValueError("RecognizedLine.words must be one or more "
                             "RecognizedWord")
        self._set("words", words)

    def baseline_at(self, x):
        """An upright line's baseline height (points from the page's top) at
        ``x``."""
        if self.angle:
            raise ValueError("a line at %d degrees has no baseline"
                             % self.angle)
        return self.box[3] + self.baseline_offset + \
            self.baseline_slope * (x - self.box[0])

    @property
    def text(self):
        return " ".join(word.text for word in self.words)

    def to_dict(self):
        return {"box": list(self.box), "angle": self.angle,
                "baseline_slope": self.baseline_slope,
                "baseline_offset": self.baseline_offset, "size": self.size,
                "ascenders": self.ascenders, "descenders": self.descenders,
                "block": self.block, "paragraph": self.paragraph,
                "language": self.language, "direction": self.direction,
                "words": [w.to_dict() for w in self.words]}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "RecognizedLine", (
            "box", "angle", "baseline_slope", "baseline_offset", "size",
            "ascenders", "descenders", "block", "paragraph", "language",
            "direction", "words"))
        if not isinstance(data["words"], list):
            raise ValueError("RecognizedLine.words must be a list")
        return cls(words=[RecognizedWord.from_dict(w) for w in data["words"]],
                   **{key: data[key] for key in (
                       "box", "angle", "baseline_slope", "baseline_offset",
                       "size", "ascenders", "descenders", "block",
                       "paragraph", "language", "direction")})


class RecognizedPage(_FrozenValue):
    """The text recognized on one page: the page's displayed size
    (``width_pt`` x ``height_pt``), the image recognized
    (``image_width`` x ``image_height`` pixels at ``dpi``) and its
    ``lines``, in Tesseract's reading order."""

    __slots__ = ("width_pt", "height_pt", "dpi", "image_width",
                 "image_height", "lines")

    def __init__(self, *, width_pt, height_pt, dpi, image_width,
                 image_height, lines):
        self._set("width_pt", require_finite(
            width_pt, "RecognizedPage.width_pt", minimum=0.0,
            strict_minimum=True))
        self._set("height_pt", require_finite(
            height_pt, "RecognizedPage.height_pt", minimum=0.0,
            strict_minimum=True))
        self._set("dpi", _require_int(dpi, "RecognizedPage.dpi", minimum=1))
        self._set("image_width", _require_int(
            image_width, "RecognizedPage.image_width", minimum=1))
        self._set("image_height", _require_int(
            image_height, "RecognizedPage.image_height", minimum=1))
        lines = tuple(lines)
        if not all(isinstance(line, RecognizedLine) for line in lines):
            raise ValueError("RecognizedPage.lines must be RecognizedLine")
        self._set("lines", lines)

    @property
    def text(self):
        return "\n".join(line.text for line in self.lines)

    def glyph_count(self):
        return sum(len(w.glyphs) for line in self.lines for w in line.words)

    def to_dict(self):
        return {"width_pt": self.width_pt, "height_pt": self.height_pt,
                "dpi": self.dpi, "image_width": self.image_width,
                "image_height": self.image_height,
                "lines": [line.to_dict() for line in self.lines]}

    @classmethod
    def from_dict(cls, data):
        require_keys(data, "RecognizedPage", (
            "width_pt", "height_pt", "dpi", "image_width", "image_height",
            "lines"))
        if not isinstance(data["lines"], list):
            raise ValueError("RecognizedPage.lines must be a list")
        return cls(lines=[RecognizedLine.from_dict(line)
                          for line in data["lines"]],
                   **{key: data[key] for key in (
                       "width_pt", "height_pt", "dpi", "image_width",
                       "image_height")})


# -- reading hOCR -------------------------------------------------------------

def _properties(title):
    """An hOCR ``title`` as ``{property: [values]}``: properties separated
    by ``;``, each a name and its space-separated values."""
    out = {}
    for part in (title or "").split(";"):
        words = part.split()
        if words:
            out[words[0]] = words[1:]
    return out


def _numbers(properties, name, count, element):
    values = properties.get(name)
    if values is None or len(values) != count:
        raise ValueError("OCR output: %s without %d value(s) for %s"
                         % (element, count, name))
    out = []
    for value in values:
        try:
            number = float(value)
        except ValueError:
            raise ValueError("OCR output: %s %s value %r is not a number"
                             % (element, name, value)) from None
        if not math.isfinite(number):
            raise ValueError("OCR output: %s %s value %r is not finite"
                             % (element, name, value))
        out.append(number)
    return out


def _class(element):
    return element.attr(None, "class", "")


def _walk(element):
    """``element`` and the elements beneath it, in document order."""
    stack = [element]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.elements()))


def parse_hocr(data, *, width_pt, height_pt, dpi, limits):
    """The :class:`RecognizedPage` Tesseract's hOCR ``data`` describes, for
    an image of a page ``width_pt`` x ``height_pt`` recognized at ``dpi``
    (see the module documentation). Raises ``ValueError`` for an answer
    that is not usable, ``ImportLimitError`` past the XML budgets."""
    root = parse_element_tree(
        data, max_nodes=limits.max_xml_nodes,
        max_depth=limits.max_xml_nesting_depth, doctypes=(
            XHTML1_TRANSITIONAL,))
    pages = [e for e in _walk(root) if _class(e) == "ocr_page"]
    if len(pages) != 1:
        raise ValueError("OCR output: %d pages, one expected" % len(pages))
    page = pages[0]
    x0, y0, image_width, image_height = _numbers(
        _properties(page.attr(None, "title")), "bbox", 4, "the page")
    if (x0, y0) != (0.0, 0.0) or image_width < 1 or image_height < 1 or \
            image_width != int(image_width) or \
            image_height != int(image_height):
        raise ValueError("OCR output: the page box %r is not an image's"
                         % ([x0, y0, image_width, image_height],))
    sx = width_pt / image_width
    sy = height_pt / image_height

    def to_points(box, element):
        bx0, by0, bx1, by1 = box
        if not (0 <= bx0 <= bx1 <= image_width
                and 0 <= by0 <= by1 <= image_height):
            raise ValueError("OCR output: %s box %r lies outside the image"
                             % (element, box))
        return (bx0 * sx, by0 * sy, bx1 * sx, by1 * sy)

    lines = []
    block = -1
    paragraph = -1
    language = ""
    direction = ""
    for element in _walk(page):
        kind = _class(element)
        if kind == "ocr_carea":
            block += 1
        elif kind == "ocr_par":
            paragraph += 1
            language = element.attr(None, "lang", "") or ""
            direction = element.attr(None, "dir", "") or ""
            if direction not in DIRECTIONS:
                raise ValueError("OCR output: paragraph direction %r"
                                 % (direction,))
        elif kind in _LINE_CLASSES:
            line = _line(element, to_points, max(block, 0),
                         max(paragraph, 0), language, direction, sx, sy)
            if line is not None:
                lines.append(line)
    return RecognizedPage(width_pt=width_pt, height_pt=height_pt, dpi=dpi,
                          image_width=int(image_width),
                          image_height=int(image_height), lines=lines)


def _line(element, to_points, block, paragraph, language, direction, sx,
          sy):
    """The :class:`RecognizedLine` of an hOCR line element, or None when it
    holds no word with text. A line at an angle states no baseline (one it
    states is refused), and its sizes are measured across its direction:
    horizontally on the page for a quarter or three-quarter turn."""
    properties = _properties(element.attr(None, "title"))
    box = to_points(_numbers(properties, "bbox", 4, "a line"), "a line")
    angle = 0
    if "textangle" in properties:
        value = _numbers(properties, "textangle", 1, "a line")[0]
        if value not in LINE_ANGLES[1:]:
            raise ValueError("OCR output: a line's textangle %r is not a "
                             "quarter, half or three-quarter turn"
                             % (value,))
        angle = int(value)
        if "baseline" in properties:
            raise ValueError("OCR output: a line at %d degrees states a "
                             "baseline" % angle)
    slope, offset = (_numbers(properties, "baseline", 2, "a line")
                     if "baseline" in properties else (0.0, 0.0))
    across = sx if angle in (90, 270) else sy
    size = _numbers(properties, "x_size", 1, "a line")[0] \
        if "x_size" in properties else 0.0
    ascenders = _numbers(properties, "x_ascenders", 1, "a line")[0] \
        if "x_ascenders" in properties else 0.0
    descenders = _numbers(properties, "x_descenders", 1, "a line")[0] \
        if "x_descenders" in properties else 0.0
    words = []
    for word in element.elements():
        if _class(word) != "ocrx_word":
            continue
        recognized = _word(word, to_points)
        if recognized is not None:
            words.append(recognized)
    if not words:
        return None
    return RecognizedLine(
        box=box, angle=angle, baseline_slope=slope * sy / sx,
        baseline_offset=offset * sy, size=size * across,
        ascenders=abs(ascenders) * across,
        descenders=abs(descenders) * across, block=block,
        paragraph=paragraph, language=language, direction=direction,
        words=words)


def _within(inner, outer):
    """Whether the pixel box ``inner`` lies within ``outer``, by
    :data:`BOX_SLACK_PX`."""
    slack = BOX_SLACK_PX
    return (inner[0] >= outer[0] - slack and inner[1] >= outer[1] - slack
            and inner[2] <= outer[2] + slack
            and inner[3] <= outer[3] + slack)


def _word(element, to_points):
    """The :class:`RecognizedWord` of an hOCR word element, or None when it
    holds no text. Its characters are placed only when every character box
    lies within the word's; else the word is one unit (see the module
    documentation)."""
    properties = _properties(element.attr(None, "title"))
    pixels = _numbers(properties, "bbox", 4, "a word")
    box = to_points(pixels, "a word")
    confidence = _numbers(properties, "x_wconf", 1, "a word")[0]
    glyphs = []
    placed = True
    for child in element.elements():
        if _class(child) != "ocrx_cinfo":
            continue
        text = child.text()
        if not text.strip():
            continue
        char = _properties(child.attr(None, "title"))
        char_pixels = _numbers(char, "x_bboxes", 4, "a character")
        glyphs.append(RecognizedGlyph(
            text=text, box=to_points(char_pixels, "a character"),
            confidence=_numbers(char, "x_conf", 1, "a character")[0]))
        placed = placed and _within(char_pixels, pixels)
    if not placed:
        # One unit: its characters' text, in their order, in the word's box.
        return RecognizedWord(
            glyphs=[RecognizedGlyph(text="".join(g.text for g in glyphs),
                                    box=box, confidence=confidence)],
            box=box, confidence=confidence)
    if not glyphs:
        text = "".join(_all_text(element)).strip()
        if not text:
            return None
        glyphs.append(RecognizedGlyph(text=text, box=box,
                                      confidence=confidence))
    return RecognizedWord(glyphs=glyphs, box=box, confidence=confidence)


def _all_text(element):
    """Every character of text within ``element``, in order."""
    out = []
    stack = [element]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            out.append(node)
            continue
        stack.extend(reversed(node.children))
    return out
