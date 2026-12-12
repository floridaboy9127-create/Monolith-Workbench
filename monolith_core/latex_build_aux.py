"""monolith_core.latex_build_aux -- the numbers a reference build printed, read
from its ``.aux`` as data (import specification A8).

The controlled reference build (``latex_build``) compiles an extracted copy of a
LaTeX project and, besides its PDF, hands back the converged ``.aux`` bytes. This
module reads from them, as **data** (a bounded scan, never executing or expanding
anything): the ``.aux`` ``\\newlabel{key}{{number}{page}...}`` entries -> the
printed number of each label, so the importer can fill the reference numbers it
could not know from the source alone (``latex.reference.number_unknown``, and a
non-standard class whose numbering ``latex_numbering`` cannot model at all).

A number that is not plain text -- one holding a command (``\\``) or math
(``$``) -- is skipped, exactly as the importer already rejects such a value
(``import_adapter_latex`` rejects a reference number holding ``\\`` or ``$``).
The scan is bounded: at most :data:`MAX_LABELS` labels are read and each number
is bounded in length; a malformed or truncated file yields whatever it parsed
cleanly, never an error. The result is a plain ``{label: number}`` dict of
strings, so it crosses the import worker's request boundary unchanged.  The
same entries' second group is the page each label stands on, which
``\\pageref`` prints (:func:`read_aux_pages`, the same bounds and rule).

Qt-free; depends on nothing but the standard library.
"""

# The most labels read from one ``.aux``. A document with more labels than this
# has its ``.aux`` truncated at the cap rather than read unbounded -- the house
# bound for a list that crosses the worker boundary (``FileReferences`` and
# ``DependencyInventory`` use the same ceiling).
MAX_LABELS = 100_000
# A single label number longer than this is not a number a document shows; it is
# skipped rather than carried.
_MAX_VALUE_CHARS = 256


def _decode(data):
    """``data`` (bytes) as text: UTF-8, else Latin-1 (every byte decodes),
    matching the reader's own two-step decode. ``.aux`` is ASCII in practice;
    this never raises."""
    if isinstance(data, str):
        return data
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _balanced_group(text, start):
    """``(content, end)`` for the brace group that begins at ``text[start]``
    (which must be ``{``): ``content`` is the text between the matching braces
    and ``end`` the index just past the closing ``}``; ``(None, start)`` when
    ``text[start]`` is not ``{`` or the braces do not close within ``text``.
    Backslash-escaped braces (``\\{`` ``\\}``) do not open or close a group."""
    if start >= len(text) or text[start] != "{":
        return None, start
    depth = 0
    index = start
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1:index], index + 1
        index += 1
    return None, start


def _groups(text, start, count):
    """The next ``count`` consecutive brace groups beginning at ``text[start]``
    (skipping only spaces between them): a list of their contents, or None when
    fewer than ``count`` groups are there."""
    groups = []
    index = start
    for _ in range(count):
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
        content, index = _balanced_group(text, index)
        if content is None:
            return None
        groups.append(content)
    return groups


def _plain(value):
    """``value`` if it is a plain number a document shows -- non-empty, not too
    long, and free of a command or math (``\\`` or ``$``), the same rule the
    importer applies to a reference number -- else None."""
    value = value.strip()
    if not value or len(value) > _MAX_VALUE_CHARS:
        return None
    if "\\" in value or "$" in value:
        return None
    return value


def _scan_macro(text, name):
    """Yield the start index just past each ``\\<name>`` control word in
    ``text`` (the name delimited so ``\\newlabel`` is not found inside
    ``\\newlabelx``)."""
    needle = "\\" + name
    index = text.find(needle)
    nlen = len(needle)
    while index != -1:
        after = index + nlen
        following = text[after] if after < len(text) else ""
        if not (following.isalpha() or following == "@"):
            yield after
        index = text.find(needle, index + nlen)


def _read_newlabels(aux_bytes, index):
    """``{label: value}`` of the ``.aux`` bytes' ``\\newlabel`` entries: group
    ``index`` of each payload (0: the printed number, 1: the page), a plain
    value (:func:`_plain`), the last definition of a key winning. Bounded to
    :data:`MAX_LABELS` labels; ``{}`` when ``aux_bytes`` is None."""
    if aux_bytes is None:
        return {}
    text = _decode(aux_bytes)
    labels = {}
    for start in _scan_macro(text, "newlabel"):
        if len(labels) >= MAX_LABELS:
            break
        groups = _groups(text, start, 2)
        if groups is None:
            continue
        key, payload = groups
        key = key.strip()
        if not key:
            continue
        inner = _groups(payload, 0, index + 1)
        if inner is None:
            continue
        value = _plain(inner[index])
        if value is not None:
            labels[key] = value
    return labels


def read_aux_pages(aux_bytes):
    """``{label: page}`` read from the ``.aux`` bytes: each
    ``\\newlabel{key}{{number}{page}...}`` entry's page (the second group of
    its payload) -- what ``\\pageref`` prints -- by :func:`read_aux`'s rule
    and bounds."""
    return _read_newlabels(aux_bytes, 1)


def read_aux(aux_bytes):
    """``{label: number}`` read from the ``.aux`` bytes: each
    ``\\newlabel{key}{{number}{page}...}`` entry's printed number (the first
    group of its payload), a plain value (:func:`_plain`), the last definition
    of a key winning as it does in LaTeX. Bounded to :data:`MAX_LABELS` labels.
    Empty when there are none; ``{}`` when ``aux_bytes`` is None."""
    return _read_newlabels(aux_bytes, 0)
