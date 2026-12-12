"""
monolith_core.fuzzy -- a small, dependency-free fuzzy subsequence matcher.

Pure stdlib: no PySide6, no other monolith_core modules, no side effects. It
scores how well a short query matches a candidate string, for type-to-filter
UIs -- the command palette first, and later the math "\\"-palette and the
outline navigator, all of which want the same "type a few letters, see the
best-matching actions first" behaviour. Keeping it here (the Qt-free side of the
stack) means it is unit-testable without a display and reusable by any UI.

The model is the familiar fuzzy one: every character of the query must appear in
the candidate IN ORDER (a subsequence); a query that is not a subsequence does
not match at all. Among the candidates that do match, the score is shaped so the
most intuitive hit ranks first:

  - a run of query characters that lands contiguously in the candidate scores
    higher than the same characters scattered across it;
  - a character that matches at the START of a word (the candidate's first
    character, or one just after a space / '_' / '-' / '/' / '.', or the upper
    case letter starting a camelCase word) scores higher than one buried mid
    word;
  - matches near the front of the candidate score higher than matches deep in
    it; and
  - gaps between matched characters cost a little.

Because more than one alignment of the query onto the candidate is usually
possible (the letters may recur), the score is the BEST alignment, found with a
small dynamic program rather than a single greedy left-to-right pass -- greedy
picks the first occurrence of each character, which is not always the highest
scoring placement. The strings involved (UI labels, short queries) are short, so
the O(len(query) * len(candidate)^2) cost is negligible and buys correctness.

Public surface:
  score(query, text)            -> float score, or None if not a subsequence
  is_subsequence(query, text)   -> bool
  rank(query, items, key=...)   -> the matching items, best first, ties stable

Determinism: scoring is pure and reproducible; rank() is a stable sort, so items
that tie keep their original relative order, and an empty query returns the items
unchanged in their given order (a curated list keeps its hand-chosen order until
the user types).
"""

# Score weights. Tuned so a word-start, contiguous match clearly beats a
# scattered mid-word one, while still ranking any subsequence match above no
# match. They are plain magnitudes; only their relative sizes matter.
_SCORE_MATCH = 16        # base award for each matched character
_BONUS_BOUNDARY = 14     # matched char begins a word (strong intent signal)
_BONUS_CONSECUTIVE = 10  # matched char is adjacent to the previous match
_PENALTY_GAP = 1         # per candidate char skipped between two matches
_PENALTY_LEADING = 1     # per candidate char skipped before the FIRST match
_LEADING_CAP = 8         # leading penalty never exceeds this (don't over-punish)

_WORD_SEPARATORS = set(" \t\u2002._-/\\()[]{}:")


def _boundary_flags(text):
    """For each index in ``text``, whether a character there begins a word.

    True at index 0, at any index whose previous character is a separator, and
    at the upper-case letter that starts a camelCase word (previous char lower,
    this char upper). Computed once per candidate and shared across the DP."""
    flags = [False] * len(text)
    for i, ch in enumerate(text):
        if i == 0:
            flags[i] = True
            continue
        prev = text[i - 1]
        if prev in _WORD_SEPARATORS:
            flags[i] = True
        elif prev.islower() and ch.isupper():
            flags[i] = True
    return flags


def is_subsequence(query, text):
    """True iff every character of ``query`` appears in ``text`` in order
    (case-insensitively). An empty query is a subsequence of anything."""
    if not query:
        return True
    if not text:
        return False
    q = query.lower()
    it = iter(text.lower())
    return all(ch in it for ch in q)


def score(query, text):
    """Best-alignment fuzzy score of ``query`` against ``text``.

    Returns a float (higher is better) when ``query`` is a subsequence of
    ``text`` (case-insensitive), or None when it is not a match. An empty query
    scores 0.0 against any text (it "matches" but adds nothing), so callers can
    treat None as the only non-match sentinel."""
    if not query:
        return 0.0
    if not text:
        return None

    q = query.lower()
    t = text.lower()
    m = len(q)
    n = len(t)
    if m > n:
        return None

    boundary = _boundary_flags(text)

    # positions[k] = candidate indices where query[k] occurs. If any query
    # character never occurs, there is no alignment at all.
    positions = []
    for ch in q:
        idxs = [j for j in range(n) if t[j] == ch]
        if not idxs:
            return None
        positions.append(idxs)

    NEG = float("-inf")
    # best[j] = best score for aligning query[:k+1] with the last matched
    # character sitting at candidate index j. Built row by row over k.
    # Row k = 0 (first query character):
    best = {}
    for j in positions[0]:
        s = _SCORE_MATCH
        if boundary[j]:
            s += _BONUS_BOUNDARY
        s -= min(j, _LEADING_CAP) * _PENALTY_LEADING
        best[j] = s

    # Rows k = 1 .. m-1: each match at j must follow some earlier match at j' < j.
    for k in range(1, m):
        prev = best
        best = {}
        prev_items = sorted(prev.items())  # by candidate index, ascending
        for j in positions[k]:
            best_here = NEG
            for (jp, sp) in prev_items:
                if jp >= j:
                    break  # later previous positions cannot precede j
                trans = _SCORE_MATCH
                if boundary[j]:
                    trans += _BONUS_BOUNDARY
                if j == jp + 1:
                    trans += _BONUS_CONSECUTIVE
                else:
                    trans -= (j - jp - 1) * _PENALTY_GAP
                cand = sp + trans
                if cand > best_here:
                    best_here = cand
            if best_here != NEG:
                best[j] = best_here
        if not best:
            return None

    return max(best.values())


def rank(query, items, key=None):
    """Return the items that match ``query``, ordered best score first.

    ``key`` maps an item to the string scored against (defaults to the item
    itself). Non-matching items are dropped. The sort is stable, so items with
    equal scores keep their original relative order, and an empty query returns
    every item unchanged in the given order. The input is not mutated."""
    if key is None:
        key = lambda x: x
    if not query:
        return list(items)
    scored = []
    for idx, item in enumerate(items):
        s = score(query, key(item))
        if s is not None:
            scored.append((s, idx, item))
    # Highest score first; ties broken by original index (stable).
    scored.sort(key=lambda tpl: (-tpl[0], tpl[1]))
    return [item for (_s, _i, item) in scored]


def _selftest():
    """Headless correctness checks: run with `python -m monolith_core.fuzzy`."""
    failures = []

    def check(cond, msg):
        if not cond:
            failures.append(msg)

    # Non-subsequence never matches.
    check(score("xyz", "Save Document") is None, "non-subsequence should be None")
    check(score("svc", "Save Document") is not None, "scattered subseq should match")
    check(is_subsequence("svdc", "Save Document"), "is_subsequence true case")
    check(not is_subsequence("zzz", "Save Document"), "is_subsequence false case")

    # Empty query: matches with score 0, rank() returns input order unchanged.
    check(score("", "anything") == 0.0, "empty query scores 0")
    seq = ["b", "a", "c"]
    check(rank("", seq) == seq, "empty query preserves order")

    # Contiguous, word-start prefix beats a scattered match of the same letters.
    s_prefix = score("save", "Save Document")
    s_scatter = score("save", "Sticky Adhesive Velcro Edge")  # s,a,v,e scattered
    check(s_prefix is not None and s_scatter is not None, "both should match")
    check(s_prefix > s_scatter, "contiguous prefix should outscore scattered")

    # Word-boundary match beats mid-word for the same query.
    s_boundary = score("doc", "Save Document")   # 'doc' starts the word Document
    s_midword = score("ave", "Save Document")     # 'ave' is mid-word in Save
    check(s_boundary is not None and s_midword is not None, "both match")
    check(s_boundary > s_midword, "word-start should outscore mid-word")

    # rank() orders the obvious best first.
    labels = ["Insert Fraction", "Export to PDF", "Find", "Replace",
              "Save Document", "Open Document"]
    out = rank("exp", labels)
    check(out and out[0] == "Export to PDF", "'exp' should rank Export to PDF first")
    out2 = rank("save", labels)
    check(out2 and out2[0] == "Save Document", "'save' should rank Save Document first")
    out3 = rank("fra", labels)
    check(out3 and out3[0] == "Insert Fraction", "'fra' should rank Insert Fraction first")

    # rank() with a key over (label, payload) tuples.
    pairs = [("Save Document", "SAVE_DOC"), ("Open Document", "OPEN_DOC")]
    rp = rank("open", pairs, key=lambda p: p[0])
    check(rp and rp[0][1] == "OPEN_DOC", "key-based rank should find OPEN_DOC")

    if failures:
        print("FUZZY SELFTEST FAILED:")
        for f in failures:
            print("  x", f)
        return 1
    print("fuzzy selftest: all checks passed")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_selftest())
