"""monolith_core.unicode_bidi -- the Unicode Bidirectional Algorithm (Qt-free).

UAX #9, as of Unicode 16.0.0, through rule L2: the paragraph level (P2, P3);
explicit levels and directions (X1-X8), with the directional status stack
of depth 125 and its overflow counters; the removal of embedding, override
and boundary-neutral characters (X9); isolating run sequences (X10); the
resolution of weak types (W1-W7), of paired brackets (N0, with BD16's stack
of 63 and canonical equivalence), of neutral and isolate formatting
characters (N1, N2) and of implicit levels (I1, I2); the reset of
separators and trailing whitespace (L1); and the reordering of a line
(L2). Mirroring (L4) and the shaping of glyphs (L3) are a renderer's, not
this module's.

Every character's class comes from ``unicode_bidi_data``, generated from
the Unicode Character Database 16.0.0, so the algorithm reads every
character alike whatever Unicode version the running Python's
``unicodedata`` carries. Conformance is proven against Unicode's own
``BidiTest.txt`` and ``BidiCharacterTest.txt`` (the reconstruction gate's
``--prove-bidi``).

:func:`embedding_levels` resolves one paragraph -- one line of text, as
this module is used: a paragraph separator may only end it -- and
:func:`visual_order` reorders it. :func:`logical_order` (and
:func:`logical_from_visual`, its text) serves text
read back from a page, where it stands in visual order: it gives the order
reading that line in a paragraph of the given direction yields, the
reordering a renderer would apply being undone by applying it again -- exact
for runs of one direction and their numbers, an approximation where the
weak and neutral types around a run resolve differently once reversed.
"""

import bisect

from .unicode_bidi_data import BIDI_CLASS_RANGES, BRACKET_CANONICAL, BRACKETS

_STARTS = tuple(r[0] for r in BIDI_CLASS_RANGES)
# The deepest explicit level (BD2) and the deepest bracket nesting BD16
# tracks.
MAX_DEPTH = 125
_MAX_BRACKET_DEPTH = 63

_STRONG = frozenset(("L", "R", "AL"))
_ISOLATE_INITIATORS = frozenset(("LRI", "RLI", "FSI"))
_ISOLATE_CONTROLS = _ISOLATE_INITIATORS | {"PDI"}
_EMBEDDINGS = frozenset(("LRE", "RLE", "LRO", "RLO"))
# The characters X9 removes.
_REMOVED = _EMBEDDINGS | {"PDF", "BN"}
# Neutral and isolate formatting characters (N1, N2).
_NEUTRAL = frozenset(("B", "S", "WS", "ON")) | _ISOLATE_CONTROLS

DIRECTIONS = ("auto", "ltr", "rtl")


def bidi_class(char):
    """The Bidi_Class of the one-character string ``char``."""
    cp = ord(char)
    return BIDI_CLASS_RANGES[bisect.bisect_right(_STARTS, cp) - 1][2]


def _first_strong(classes, start, end, stop_at_pdi):
    """The level (0 or 1) the first strong character of ``classes[start:
    end]`` gives -- skipping isolates, and stopping at an unmatched PDI when
    ``stop_at_pdi`` (P2, and X5c for a first-strong isolate) -- or None."""
    depth = 0
    for i in range(start, end):
        c = classes[i]
        if c in _ISOLATE_INITIATORS:
            depth += 1
        elif c == "PDI":
            if depth:
                depth -= 1
            elif stop_at_pdi:
                return None
        elif depth == 0 and c in _STRONG:
            return 0 if c == "L" else 1
    return None


def paragraph_level(text):
    """P2, P3: the level of a paragraph of ``text`` whose direction is
    automatic -- that of its first strong character outside isolates, else
    0 (left to right)."""
    classes = [bidi_class(ch) for ch in text]
    level = _first_strong(classes, 0, len(classes), False)
    return 0 if level is None else level


def _matching_pdis(classes):
    """BD9: each isolate initiator's matching PDI, by index (absent when
    it has none), and the set of PDIs that match one."""
    match = {}
    open_isolates = []
    for i, c in enumerate(classes):
        if c in _ISOLATE_INITIATORS:
            open_isolates.append(i)
        elif c == "PDI" and open_isolates:
            match[open_isolates.pop()] = i
    return match, frozenset(match.values())


def _explicit(classes, para):
    """X1-X8: each character's explicit level and its type after
    overrides; removed characters (X9) keep a level too, unused."""
    n = len(classes)
    levels = [para] * n
    types = list(classes)
    match, _matched = _matching_pdis(classes)
    # The directional status stack: (level, override, isolate).
    stack = [(para, None, False)]
    overflow_isolates = 0
    overflow_embeddings = 0
    valid_isolates = 0
    for i, c in enumerate(classes):
        level, override, _isolate = stack[-1]
        if c in _EMBEDDINGS:
            # X2-X5.
            rtl = c in ("RLE", "RLO")
            new = (level + 1) | 1 if rtl else (level + 2) & ~1
            levels[i] = level
            if new <= MAX_DEPTH and not overflow_isolates \
                    and not overflow_embeddings:
                stack.append((new, {"RLO": "R", "LRO": "L"}.get(c), False))
            elif not overflow_isolates:
                overflow_embeddings += 1
        elif c in _ISOLATE_INITIATORS:
            # X5a-X5c.
            levels[i] = level
            if override is not None:
                types[i] = override
            if c == "FSI":
                end = match.get(i, n)
                first = _first_strong(classes, i + 1, end, True)
                rtl = first == 1
            else:
                rtl = c == "RLI"
            new = (level + 1) | 1 if rtl else (level + 2) & ~1
            if new <= MAX_DEPTH and not overflow_isolates \
                    and not overflow_embeddings:
                valid_isolates += 1
                stack.append((new, None, True))
            else:
                overflow_isolates += 1
        elif c == "PDI":
            # X6a.
            if overflow_isolates:
                overflow_isolates -= 1
            elif valid_isolates:
                overflow_embeddings = 0
                while not stack[-1][2]:
                    stack.pop()
                stack.pop()
                valid_isolates -= 1
            level, override, _isolate = stack[-1]
            levels[i] = level
            if override is not None:
                types[i] = override
        elif c == "PDF":
            # X7.
            levels[i] = level
            if overflow_isolates:
                pass
            elif overflow_embeddings:
                overflow_embeddings -= 1
            elif not stack[-1][2] and len(stack) >= 2:
                stack.pop()
        elif c == "B":
            # X8: a paragraph separator ends the paragraph.
            levels[i] = para
        elif c == "BN":
            levels[i] = level
        else:
            # X6.
            levels[i] = level
            if override is not None:
                types[i] = override
    return levels, types, match


def _run_sequences(classes, levels, match):
    """X10, BD13: the isolating run sequences, as lists of indices of the
    characters X9 keeps."""
    kept = [i for i, c in enumerate(classes) if c not in _REMOVED]
    runs = []
    for i in kept:
        if runs and levels[runs[-1][-1]] == levels[i]:
            runs[-1].append(i)
        else:
            runs.append([i])
    run_of_start = {run[0]: run for run in runs}
    matched = frozenset(match.values())
    sequences = []
    for run in runs:
        if classes[run[0]] == "PDI" and run[0] in matched:
            continue
        sequence = list(run)
        while classes[sequence[-1]] in _ISOLATE_INITIATORS \
                and sequence[-1] in match:
            following = run_of_start.get(match[sequence[-1]])
            if following is None:
                break
            sequence.extend(following)
        sequences.append(sequence)
    return sequences, kept


def _direction(level):
    return "R" if level & 1 else "L"


def _resolve_sequence(seq, classes, explicit, levels, types, text,
                      kept_position, kept, para):
    """W1-W7, N0-N2 and I1-I2 over one isolating run sequence: ``explicit``
    holds the levels X1-X8 gave (what sos and eos compare), ``levels``
    receives the implicit ones."""
    level = explicit[seq[0]]
    first = kept_position[seq[0]]
    before = explicit[kept[first - 1]] if first > 0 else para
    sos = _direction(max(level, before))
    last = kept_position[seq[-1]]
    if classes[seq[-1]] in _ISOLATE_INITIATORS or last + 1 >= len(kept):
        after = para
    else:
        after = explicit[kept[last + 1]]
    eos = _direction(max(explicit[seq[-1]], after))
    t = [types[i] for i in seq]
    n = len(t)
    original = [classes[i] for i in seq]
    # W1.
    previous = sos
    for k in range(n):
        if t[k] == "NSM":
            t[k] = "ON" if previous in _ISOLATE_CONTROLS else previous
        previous = t[k]
    # W2, W3.
    last_strong = sos
    for k in range(n):
        if t[k] in _STRONG:
            last_strong = t[k]
        elif t[k] == "EN" and last_strong == "AL":
            t[k] = "AN"
    for k in range(n):
        if t[k] == "AL":
            t[k] = "R"
    # W4.
    for k in range(1, n - 1):
        if t[k] == "ES" and t[k - 1] == "EN" and t[k + 1] == "EN":
            t[k] = "EN"
        elif t[k] == "CS" and t[k - 1] == t[k + 1] and t[k - 1] in ("EN",
                                                                    "AN"):
            t[k] = t[k - 1]
    # W5.
    k = 0
    while k < n:
        if t[k] == "ET":
            end = k
            while end < n and t[end] == "ET":
                end += 1
            if (k > 0 and t[k - 1] == "EN") or (end < n and t[end] == "EN"):
                for m in range(k, end):
                    t[m] = "EN"
            k = end
        else:
            k += 1
    # W6.
    for k in range(n):
        if t[k] in ("ES", "ET", "CS"):
            t[k] = "ON"
    # W7.
    last_strong = sos
    for k in range(n):
        if t[k] in ("L", "R"):
            last_strong = t[k]
        elif t[k] == "EN" and last_strong == "L":
            t[k] = "L"
    # N0.
    embedding = _direction(level)
    for open_k, close_k in _bracket_pairs(seq, t, text):
        def strong(x):
            return "R" if x in ("R", "EN", "AN") else x
        inside = {strong(t[m]) for m in range(open_k + 1, close_k)} \
            & {"L", "R"}
        if not inside:
            continue
        if embedding in inside:
            chosen = embedding
        else:
            context = sos
            for m in range(open_k - 1, -1, -1):
                if strong(t[m]) in ("L", "R"):
                    context = strong(t[m])
                    break
            opposite = "L" if embedding == "R" else "R"
            chosen = opposite if context == opposite else embedding
        for bracket in (open_k, close_k):
            t[bracket] = chosen
            m = bracket + 1
            while m < n and original[m] == "NSM":
                t[m] = chosen
                m += 1
    # N1, N2.
    k = 0
    while k < n:
        if t[k] in _NEUTRAL:
            end = k
            while end < n and t[end] in _NEUTRAL:
                end += 1
            left = sos if k == 0 else t[k - 1]
            right = eos if end >= n else t[end]
            left = "R" if left in ("R", "EN", "AN") else left
            right = "R" if right in ("R", "EN", "AN") else right
            chosen = left if left == right else embedding
            for m in range(k, end):
                t[m] = chosen
            k = end
        else:
            k += 1
    # I1, I2.
    for k, i in enumerate(seq):
        lvl = explicit[i]
        if lvl & 1:
            if t[k] in ("L", "EN", "AN"):
                levels[i] = lvl + 1
        elif t[k] == "R":
            levels[i] = lvl + 1
        elif t[k] in ("AN", "EN"):
            levels[i] = lvl + 2


def _canonical_bracket(cp):
    return BRACKET_CANONICAL.get(cp, cp)


def _bracket_pairs(seq, t, text):
    """BD16: the paired brackets of a sequence, as (opening, closing)
    positions in it, sorted by opening -- only characters whose current
    type is ON pair."""
    pairs = []
    openers = []
    for k, i in enumerate(seq):
        if t[k] != "ON":
            continue
        cp = ord(text[i])
        entry = BRACKETS.get(cp)
        if entry is None:
            continue
        pair, kind = entry
        if kind == "o":
            if len(openers) == _MAX_BRACKET_DEPTH:
                break
            openers.append((_canonical_bracket(pair), k))
        else:
            mine = _canonical_bracket(cp)
            for depth in range(len(openers) - 1, -1, -1):
                if openers[depth][0] == mine:
                    pairs.append((openers[depth][1], k))
                    del openers[depth:]
                    break
    return sorted(pairs)


def _resolve_direction(direction, classes):
    if direction not in DIRECTIONS:
        raise ValueError("direction must be one of %s, got %r"
                         % (", ".join(DIRECTIONS), direction))
    if direction == "ltr":
        return 0
    if direction == "rtl":
        return 1
    level = _first_strong(classes, 0, len(classes), False)
    return 0 if level is None else level


def embedding_levels(text, direction="auto"):
    """Resolve the paragraph ``text`` -- one line; a paragraph separator may
    only end it -- in the given paragraph ``direction`` (``"auto"``, P2/P3;
    ``"ltr"``; ``"rtl"``): return ``(paragraph_level, levels)``, each
    character's resolved level after L1, None for a character X9 removes."""
    classes = [bidi_class(ch) for ch in text]
    if "B" in classes[:-1]:
        raise ValueError("a paragraph separator may only end the paragraph")
    para = _resolve_direction(direction, classes)
    levels, types, match = _explicit(classes, para)
    sequences, kept = _run_sequences(classes, levels, match)
    kept_position = {i: k for k, i in enumerate(kept)}
    explicit = list(levels)
    for seq in sequences:
        _resolve_sequence(seq, classes, explicit, levels, types, text,
                          kept_position, kept, para)
    # L1: separators, and whitespace and isolate controls before them or
    # at the line's end, to the paragraph level -- with the characters X9
    # removed that stand among them.
    trailing = True
    for i in range(len(classes) - 1, -1, -1):
        c = classes[i]
        if c in ("S", "B"):
            levels[i] = para
            trailing = True
        elif c in ("WS",) or c in _ISOLATE_CONTROLS or c in _REMOVED:
            if trailing:
                levels[i] = para
        else:
            trailing = False
    return para, [None if c in _REMOVED else lvl
                  for c, lvl in zip(classes, levels)]


def visual_order(levels):
    """L2: the indices of the characters of resolved ``levels`` (None for a
    removed character, which is skipped) in visual order, left to right."""
    order = [i for i, lvl in enumerate(levels) if lvl is not None]
    if not order:
        return order
    values = [levels[i] for i in order]
    highest = max(values)
    lowest_odd = min(v for v in values if v & 1) if any(
        v & 1 for v in values) else highest + 1
    for level in range(highest, lowest_odd - 1, -1):
        k = 0
        while k < len(order):
            if values[k] >= level:
                end = k
                while end < len(order) and values[end] >= level:
                    end += 1
                order[k:end] = order[k:end][::-1]
                values[k:end] = values[k:end][::-1]
                k = end
            else:
                k += 1
    return order


def logical_order(text, direction):
    """The indices of the line ``text`` -- read in visual order, left to
    right, as a page shows it -- in the order a paragraph of ``direction``
    (``"ltr"`` or ``"rtl"``) reads them: L2 applied over the line's own
    resolved levels, a character X9 removes taking the level of the one
    before it (or the paragraph's) so that none is lost."""
    if direction not in ("ltr", "rtl"):
        raise ValueError("a visual line is read in an ltr or rtl paragraph,"
                         " got %r" % (direction,))
    para, levels = embedding_levels(text, direction)
    filled = []
    previous = para
    for lvl in levels:
        previous = previous if lvl is None else lvl
        filled.append(previous)
    return visual_order(filled)


def logical_from_visual(text, direction):
    """The line ``text``, read in visual order, as a paragraph of
    ``direction`` reads it (:func:`logical_order`)."""
    return "".join(text[i] for i in logical_order(text, direction))
