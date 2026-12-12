"""
monolith_core.derived_state -- the derived-state hint (Phase 7 of the cache,
rendering and compilation build sheet).  Qt-free.

A compact file of what this machine already derived, kept between sessions
ONLY as a rebuild hint: today the last known box of every compiled LaTeX
block, by the block's fingerprint (model_document's measured sizes).  At
launch it seeds the PREDICTED block sizes, so a reopened document's blocks
hold their places from the first frame; each prediction is then verified by
the block's real measurement (its stored measurement or its PDF), and a box
that differs is corrected -- the hint never decides an output.

It is safe to discard at any time: a missing, damaged, unreadable or
foreign file is simply no hint, and nothing else reads it.  It lives in the
per-user cache folder (never beside a project, never on the document's
save path), is written atomically, and is bounded (BLOCK_BOX_LIMIT entries,
the most recently measured first).
"""

import json
import math
import os

from monolith_core.doc_store import write_json_atomic

HINT_VERSION = 1
BLOCK_BOX_LIMIT = 16384
BLOCK_BOXES_FILE = "block_boxes.json"
# A valid record is roughly 100 bytes.  This ceiling leaves generous room for
# numeric spellings and whitespace while ensuring decode cost is bounded before
# the JSON parser allocates an object graph.
MAX_HINT_BYTES = 8 * 1024 * 1024
# The persisted schema itself is only four containers deep.  These generous
# structural ceilings are checked lexically before json.loads allocates the
# object graph: a byte ceiling alone still permits millions of empty arrays or
# extreme nesting inside an otherwise small file.
MAX_HINT_DEPTH = 16
MAX_HINT_TOKENS = BLOCK_BOX_LIMIT * 16 + 64


def _bounded_json_shape(payload):
    """Whether UTF-8 JSON bytes stay within the hint's token/depth budgets.

    This is deliberately a lexical resource gate, not a second JSON parser.
    ``json.loads`` remains the syntax authority after the gate.  Quoted strings
    and escapes are skipped so structural-looking text cannot affect the
    counts; mismatched containers simply fail early as malformed input would.
    """
    stack = []
    tokens = 0
    in_string = False
    escaped = False
    in_scalar = False
    for byte in payload:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:       # backslash
                escaped = True
            elif byte == 0x22:       # quote
                in_string = False
            continue
        if byte == 0x22:
            in_scalar = False
            in_string = True
            tokens += 1
        elif byte in (0x7B, 0x5B):   # { [
            in_scalar = False
            stack.append(byte)
            tokens += 1
            if len(stack) > MAX_HINT_DEPTH:
                return False
        elif byte in (0x7D, 0x5D):   # } ]
            in_scalar = False
            expected = 0x7B if byte == 0x7D else 0x5B
            if not stack or stack.pop() != expected:
                return False
            tokens += 1
        elif byte in (0x2C, 0x3A):   # , :
            in_scalar = False
            tokens += 1
        elif byte in (0x20, 0x09, 0x0A, 0x0D):
            in_scalar = False
        elif not in_scalar:
            # A number or one of true/false/null.  Invalid bare text is still
            # counted once and left for json.loads to reject.
            in_scalar = True
            tokens += 1
        if tokens > MAX_HINT_TOKENS:
            return False
    return not in_string and not stack


def default_hint_dir():
    """The per-user folder the hints live in (beside the artifact store,
    under the OS user-cache location -- LOCALAPPDATA on Windows,
    XDG_CACHE_HOME or ~/.cache elsewhere)."""
    base = (os.environ.get("LOCALAPPDATA")
            or os.environ.get("XDG_CACHE_HOME")
            or os.path.join(os.path.expanduser("~"), ".cache"))
    return os.path.join(base, "MONOLITH", "derived_state")


def _box(value):
    try:
        w, h, d = (float(v) for v in value)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) and v >= 0.0 for v in (w, h, d)) or d > h:
        return None
    return (w, h, d)


def load_block_boxes(path):
    """The block boxes the hint at ``path`` holds, as ``[(fingerprint, (w,
    h, depth)), ...]`` -- empty when there is no usable hint.  Never
    raises."""
    try:
        with open(path, "rb") as fh:
            payload = fh.read(MAX_HINT_BYTES + 1)
        if len(payload) > MAX_HINT_BYTES:
            return []
        if not _bounded_json_shape(payload):
            return []
        data = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return []
    if (not isinstance(data, dict) or data.get("version") != HINT_VERSION
            or not isinstance(data.get("blocks"), list)):
        return []
    out = []
    for item in data["blocks"][:BLOCK_BOX_LIMIT]:
        if not isinstance(item, list) or len(item) != 2:
            continue
        fingerprint, box = item
        box = _box(box)
        if isinstance(fingerprint, str) and len(fingerprint) == 64 \
                and box is not None:
            out.append((fingerprint, box))
    return out


def save_block_boxes(path, entries):
    """Write ``entries`` (``[(fingerprint, (w, h, depth)), ...]``, at most
    BLOCK_BOX_LIMIT of them) as the hint at ``path``, atomically.  True on
    success; a failure leaves the previous hint (or none) and is not an
    error anyone acts on."""
    blocks = []
    for fingerprint, box in entries:
        box = _box(box)
        if box is not None and isinstance(fingerprint, str):
            blocks.append([fingerprint, list(box)])
        if len(blocks) >= BLOCK_BOX_LIMIT:
            break
    try:
        write_json_atomic(path, {"version": HINT_VERSION, "blocks": blocks})
    except (OSError, ValueError, TypeError):
        return False
    return True


__all__ = ("HINT_VERSION", "BLOCK_BOX_LIMIT", "BLOCK_BOXES_FILE",
           "MAX_HINT_BYTES", "MAX_HINT_DEPTH", "MAX_HINT_TOKENS",
           "default_hint_dir", "load_block_boxes", "save_block_boxes")
