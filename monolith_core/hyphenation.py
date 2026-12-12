# -*- coding: utf-8 -*-
r"""monolith_core.hyphenation -- TeX hyphenation (Liang's algorithm) on the
EXACT patterns pdflatex uses for Monolith's exported documents.

A justified line reaches both margins by stretching its interword spaces; a line
reaches them *tightly* -- LaTeX's even spacing rather than loose rivers -- only
because the breaker may split a word at a legal syllable point with a hyphen.
This module supplies those legal points.  A later slice (Knuth-Plass) chooses
which of them to actually break at; this module only answers, for a word, where
TeX would permit a hyphen -- and it must be *TeX's* answer, not an approximation,
or the canvas line breaks drift off the compiled PDF and the F-series parity bar
is lost.

WHY THE PATTERNS ARE LOCATED, NOT EMBEDDED
------------------------------------------
The only way the canvas's hyphen points can equal pdflatex's is to run pdflatex's
own patterns.  The exporter loads no ``babel``, so the compiled document
hyphenates in the default language (\language 0), which ``language.dat`` maps to
Knuth's ``hyphen.tex`` (the plain-TeX US-English patterns + a small exception
list).  This module therefore LOCATES ``hyphen.tex`` in the live TeX tree via
``kpsewhich`` and parses it, exactly the discipline ``tfm_widths`` / ``optical_lm``
already use to stay in lockstep with the installed distribution -- rather than
hardcoding a curated copy that could silently drift from what the machine's
pdflatex actually uses.  It is Knuth's file, whose own header grants unlimited
copying and redistribution.

ALGORITHM (Liang, as TeX runs it)
---------------------------------
For a word, TeX lowercases it (\lccode), frames it with boundary markers
(``.word.``), and slides every pattern across it; at each interletter position it
keeps the MAXIMUM pattern digit seen there.  An ODD value permits a hyphen, an
even value forbids one.  The exception list (\hyphenation{...}) overrides the
patterns for the words it names.  Finally ``\lefthyphenmin`` / ``\righthyphenmin``
(2 / 3 for US English, the values the exporter's default language uses) forbid a
hyphen that would leave fewer than that many letters on either side.

CONSTITUTIONAL ROLE
-------------------
- DECOUPLING: pure ``monolith_core``, Qt-free, and a LEAF -- it imports only the
  standard library.  It knows nothing of the flow engine, the metrics layer, the
  glue model, Qt, or the exporter; it answers a pure question about a word.  The
  parser and the Liang engine are pure (no I/O) and unit-testable with injected
  data; the single environment touch -- ``kpsewhich`` locating ``hyphen.tex`` --
  is isolated in ``load_default_hyphenator`` and FAIL-SAFE: any failure (no TeX
  tree, missing file, parse error) yields ``None``, so a caller degrades to
  today's whole-word wrapping and is never worse off.
- NO DUPLICATE LOGIC: no hyphenation, Liang, or pattern-parsing logic exists
  anywhere else in the tree; ``kpsewhich`` location is the shared,
  timeout-bounded ``monolith_core.tex_locate.kpsewhich`` (the same locator
  ``tfm_widths`` / ``optical_lm`` / ``block_format`` use), injected as the
  default ``locator`` so the loader stays testable without a TeX install.
- NO PROTECTED SURFACE: this module defines none of the nine protected classes
  and imports none of their modules.
"""

import threading

from monolith_core.tex_locate import kpsewhich

# \lefthyphenmin / \righthyphenmin for US English -- the values the exporter's
# default language (\language 0, no babel) uses, confirmed against pdflatex's own
# \showhyphens ("com-puter", not "com-put-er": only two letters after the second
# break would violate \righthyphenmin = 3).
DEFAULT_LEFT_HYPHEN_MIN = 2
DEFAULT_RIGHT_HYPHEN_MIN = 3

# M-08 (2026-09-11 audit) fix: a defensive ceiling on the length of a single
# "word" (a maximal run of alphabetic characters) this module will attempt
# to hyphenate at all. Purely defensive, not a performance necessity on its
# own -- _build_pattern_trie / the trie-walking _hyphenate below already
# make hyphenation linear in word length, so even a multi-thousand-character
# word is fast -- but a genuinely pathological, many-megabyte unbroken token
# (a corrupted paste, a base64 blob with no whitespace at all) could still
# cost something at that scale, and a "word" that long was never going to be
# real text regardless. 256 is chosen generously: the longest word in a
# major English dictionary is 45 letters (pneumonoultramicroscopicsilico-
# volcanoconiosis); even an unusually long scientific or chemical compound
# name a LaTeX academic author might plausibly type does not approach this.
# This module only feeds the CANVAS's line-breaking preview (see the module
# docstring) -- the actual exported PDF runs real pdflatex independently --
# and a single unbroken run past 256 characters overflows any realistic
# column width regardless of how many internal hyphen points it has, so
# this ceiling cannot practically diverge from what pdflatex would show for
# any document that is actually prose.
MAX_HYPHENATABLE_LENGTH = 256


def _strip_tex_comments(text):
    """Drop TeX end-of-line comments (an unescaped ``%`` to end of line) so the
    ``% just type <return>...`` on the ``\\patterns{`` line and the ``% Do NOT
    make any alterations...`` in the exception list are never tokenised as data.
    ``hyphen.tex`` contains no escaped ``\\%`` inside its blocks, so a plain
    first-``%`` cut per line is exact for this file."""
    out = []
    for line in text.split("\n"):
        i = line.find("%")
        out.append(line if i < 0 else line[:i])
    return "\n".join(out)


def _brace_block(text, macro):
    """The contents between the braces of ``macro{...}`` in ``text`` (no nesting,
    as in ``hyphen.tex``), or ``None`` if the macro or its braces are absent."""
    at = text.find(macro)
    if at < 0:
        return None
    ob = text.find("{", at)
    if ob < 0:
        return None
    cb = text.find("}", ob)
    if cb < 0:
        return None
    return text[ob + 1:cb]


def _parse_pattern(token):
    """Split one ``\\patterns`` token into ``(letters, levels)``.

    A pattern interleaves letters/dots with single-digit levels; a digit is the
    level at the position it sits in, and the letters (dots included) are the key.
    e.g. ``.ach4`` -> key ``.ach``, levels ``(0, 0, 0, 0, 4)`` (level 4 after
    ``h``); ``a1b`` -> key ``ab``, levels ``(0, 1, 0)``.  ``levels`` is always one
    longer than ``key`` -- a slot before each letter and one after the last."""
    key = []
    levels = [0]
    for ch in token:
        if ch.isdigit():
            levels[-1] = int(ch)
        else:
            key.append(ch)
            levels.append(0)
    return "".join(key), tuple(levels)


def parse_hyphen_tex(text):
    """Parse a ``hyphen.tex`` into ``(patterns, exceptions)``.  Pure; no I/O.

    ``patterns``   : dict of letters-key -> tuple of level ints (len key + 1).
    ``exceptions`` : dict of lowercased word -> tuple of legal 0-based break
                     indices (a break index ``p`` permits a hyphen AFTER the
                     character at position ``p``).  A named word with no hyphens
                     (e.g. ``project``) maps to ``()`` -- an explicit "never
                     hyphenate", which the engine honours over the patterns.
    """
    text = _strip_tex_comments(text)
    patterns = {}
    exceptions = {}

    block = _brace_block(text, "\\patterns")
    if block is not None:
        for token in block.split():
            key, levels = _parse_pattern(token)
            if key:
                patterns[key] = levels

    block = _brace_block(text, "\\hyphenation")
    if block is not None:
        for token in block.split():
            word = token.replace("-", "").lower()
            if not word:
                continue
            breaks = []
            pos = -1
            for ch in token.lower():
                if ch == "-":
                    breaks.append(pos)
                else:
                    pos += 1
            exceptions[word] = tuple(breaks)

    return patterns, exceptions


_TRIE_LEVELS = None  # sentinel node key: never a real pattern character
                    # (pattern keys are letters and dots only), so it can
                    # share the same child-dict as real trie edges with no
                    # collision risk.


def _build_pattern_trie(patterns):
    """Build a trie (nested dict) from the pattern-key -> levels mapping, so
    _hyphenate can walk each starting position ONCE, stopping the instant no
    longer pattern could possibly match, instead of generating and looking up
    every O(word-length^2) substring -- the M-08 (2026-09-11 audit) fix.

    Each node is a plain dict mapping the next character to a child node.
    The sentinel key ``_TRIE_LEVELS`` (``None``) in a node holds the levels
    tuple for the pattern whose key is the path from the root to that node,
    when that path is itself a complete pattern key -- not merely a prefix
    of a longer one, exactly mirroring what ``patterns.get(key)`` would have
    returned versus a KeyError. Built once per pattern set (patterns are
    fixed for a Hyphenator's whole life -- see its own docstring) and reused
    for every word; the one-time O(total pattern characters) construction
    cost is trivial and paid once at load time, never per word."""
    root = {}
    for key, levels in patterns.items():
        node = root
        for ch in key:
            node = node.setdefault(ch, {})
        node[_TRIE_LEVELS] = levels
    return root


def _hyphenate(word, trie, exceptions, left_min, right_min):
    """The Liang core: legal 0-based break indices for ``word`` (already known to
    be a non-empty run of alphabetic characters).  Pure.

    M-08 (2026-09-11 audit) fix: walks ``trie`` (see _build_pattern_trie)
    once per starting position, extending only as far as an actual trie edge
    exists -- bounded by the longest pattern key sharing that prefix (8, for
    the real hyph-US patterns; never by len(word)) -- instead of generating
    and looking up every substring. This produces IDENTICAL results to the
    substring-dict version it replaces: a trie walk from i visits a node
    carrying levels at exactly the same (i, j) positions
    ``patterns.get(word[i:j])`` would have found a match for, in the same
    order, so every points[] update happens exactly as before. This is an
    algorithmic speed-up -- O(word-length x longest-pattern) instead of
    O(word-length^2) -- not an approximation: no hyphenation result changes
    for any word within MAX_HYPHENATABLE_LENGTH."""
    lower = word.lower()

    exc = exceptions.get(lower)
    if exc is not None:
        # An exception replaces the pattern result outright, and its own break
        # positions are already within TeX's mins, so no further min filtering.
        return exc

    work = "." + lower + "."
    n = len(work)
    points = [0] * (n + 1)
    for i in range(n):
        node = trie
        j = i
        while j < n:
            node = node.get(work[j])
            if node is None:
                break
            j += 1
            levels = node.get(_TRIE_LEVELS)
            if levels is not None:
                for k, level in enumerate(levels):
                    if level > points[i + k]:
                        points[i + k] = level

    length = len(lower)
    breaks = []
    for p in range(length - 1):
        # A hyphen AFTER the character at index p leaves p+1 letters before it and
        # length-(p+1) after it; both must meet TeX's mins.
        if p + 1 < left_min or length - (p + 1) < right_min:
            continue
        # ``lower[p]`` is ``work[p+1]``; the interletter position between
        # ``lower[p]`` and ``lower[p+1]`` is ``points[p+2]``.  Odd permits a break.
        if points[p + 2] % 2 == 1:
            breaks.append(p)
    return tuple(breaks)


class Hyphenator:
    """Hyphenate words against a fixed pattern set.  Constructed from parsed
    ``patterns`` / ``exceptions`` (see ``parse_hyphen_tex``); pure and reusable.
    ``hyphenate`` returns the 0-based indices after which a hyphen is legal."""

    __slots__ = ("_patterns", "_trie", "_exceptions", "left_min", "right_min",
                "_cache")

    def __init__(self, patterns, exceptions,
                 left_min=DEFAULT_LEFT_HYPHEN_MIN,
                 right_min=DEFAULT_RIGHT_HYPHEN_MIN):
        self._patterns = dict(patterns)
        # M-08 (2026-09-11 audit) fix: built once here, since patterns are
        # fixed for this object's whole life (see _build_pattern_trie's own
        # docstring) -- every hyphenate() call reuses the same trie rather
        # than rebuilding it, so this one-time cost is paid at most once per
        # Hyphenator, never per word. self._patterns itself is kept
        # unchanged alongside it (nothing else in the codebase reaches into
        # it, but removing it was never necessary to fix this).
        self._trie = _build_pattern_trie(self._patterns)
        self._exceptions = dict(exceptions)
        self.left_min = int(left_min)
        self.right_min = int(right_min)
        # Per-word memo of hyphenate() results.  hyphenate() is a PURE function
        # of the word (the pattern set, exceptions and mins are fixed for this
        # object's life), so caching its result per word is transparent -- the
        # cached tuple is identical to a fresh computation.  It exists because
        # the justify line-breaker re-hyphenates every word of a paragraph on
        # every re-flow (i.e. every keystroke); after the first flow the words
        # are cached, so a keystroke re-hyphenates only a newly changed word
        # instead of the whole paragraph.  Bounded below by a clear-on-exceed
        # cap so a pathological stream of unique words cannot grow it without
        # limit; a real document's vocabulary never approaches the cap.
        self._cache = {}

    def hyphenate(self, word, left_min=None, right_min=None):
        """Legal 0-based hyphen positions in ``word`` (a break index ``p`` permits
        a hyphen after ``word[p]``).  TeX hyphenates only a maximal run of letters,
        so a word that is empty or contains a non-alphabetic character yields no
        break points here; the caller is expected to segment text into
        letter-words first.

        ``left_min`` / ``right_min`` default to this object's own policy
        (``self.left_min`` / ``self.right_min``) when omitted or ``None``, so
        every existing call site is unaffected.  An explicit value overrides
        the object's policy for this call only.

        M-08 (2026-09-11 audit) fix: a word longer than
        MAX_HYPHENATABLE_LENGTH also yields no break points -- see that
        constant's own docstring for why this is a purely defensive ceiling,
        not a performance necessity (_hyphenate is linear in word length via
        the trie below), and why it cannot practically diverge from what
        pdflatex would show for any document that is actually prose.

        P2-N-04 (2026-09-12 audit fix): left_min/right_min were previously
        accepted by callers all the way down to _hyphenatable_word in
        justify.py but never reached this method at all -- it only ever
        consulted self.left_min/self.right_min, so an explicit override had
        no effect (reproduced: a controlled hyphenator returning all nine
        pattern-legal boundaries under its own policy still returned all
        nine under an explicit 5/4 override that should have retained only
        two).  The per-word memo below is keyed on (word, left_min,
        right_min) rather than word alone -- hyphenate() is a pure function
        of the word GIVEN a fixed pair of minima, but is no longer a pure
        function of the word alone now that minima can vary per call, so
        the cache key has to vary with them too, or a call using one set of
        minima could return a stale result computed for another.  For the
        ordinary no-override path this key reduces to (word, self.left_min,
        self.right_min) on every call from this object, which varies with
        word alone exactly as before -- byte-identical caching and results
        to the pre-fix method."""
        if not word or not word.isalpha():
            return ()
        if len(word) > MAX_HYPHENATABLE_LENGTH:
            return ()
        lm = self.left_min if left_min is None else int(left_min)
        rm = self.right_min if right_min is None else int(right_min)
        key = (word, lm, rm)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        result = _hyphenate(word, self._trie, self._exceptions, lm, rm)
        # Cap the memo so a pathological run of distinct words (e.g. a pasted
        # dictionary) cannot grow it without bound; clearing simply re-hyphenates
        # on demand.  65536 far exceeds any real document's vocabulary, so this
        # never fires in normal use.
        if len(self._cache) >= 65536:
            self._cache.clear()
        self._cache[key] = result
        return result


_DEFAULT_CACHE: list[Hyphenator] = []
_DEFAULT_LOCK = threading.Lock()


def load_default_hyphenator(locator=kpsewhich, reader=None):
    """The default (US-English) ``Hyphenator`` built from the machine's own
    ``hyphen.tex`` -- the exact patterns pdflatex hyphenates the exported document
    with -- or ``None`` if it cannot be located/parsed (caller then degrades to
    whole-word wrapping, never worse than today).

    Only a SUCCESSFUL build is cached (finding P2-L7, 2026-09-02 audit): a
    transient failure -- ``hyphen.tex`` momentarily unreadable, a locator
    hiccup -- returns ``None`` for this call without poisoning every later
    one, so a later call can retry the lookup instead of being stuck on the
    first failure for the rest of the process.  ``locator`` and ``reader``
    are injectable so the loader can be exercised without a TeX install;
    ``reader`` defaults to reading the located path as Latin-1 (a superset
    that never raises on ``hyphen.tex``'s bytes)."""
    # The process default is shared by the page's seven FlowEngines, text-box
    # layout, and any direct compatibility caller.  Keep the locate/read/parse
    # attempt single-flight so two first users cannot build competing pattern
    # tries or observe one another's half-published result.  A failed attempt is
    # deliberately NOT cached: after this lock is released a later call retains
    # the established retry-on-transient-failure contract.
    with _DEFAULT_LOCK:
        if _DEFAULT_CACHE:
            return _DEFAULT_CACHE[0]

        def _read(path):
            with open(path, encoding="latin-1") as fh:
                return fh.read()

        read = reader or _read
        hyph = None
        try:
            path = locator("hyphen.tex")
            if path:
                patterns, exceptions = parse_hyphen_tex(read(path))
                if patterns:
                    hyph = Hyphenator(patterns, exceptions)
        except Exception:
            hyph = None

        if hyph is not None:
            _DEFAULT_CACHE.append(hyph)
        return hyph


class LazyDefaultHyphenator:
    """Stable readiness object for the process default hyphenator.

    Constructing this object performs no filesystem or subprocess work.  The
    first valid word (or an explicit :meth:`warm`) resolves the existing
    :func:`load_default_hyphenator` boundary.  Concurrent callers join that one
    attempt; only a successful :class:`Hyphenator` is published.  If resolution
    fails, every caller of that attempt receives the established no-hyphenation
    answer, while a *later* call may retry instead of freezing a transient miss
    into the session.

    Keeping the readiness object stable is the important layout invariant: all
    FlowEngines and text-box metrics retain this same object for their lifetime.
    No engine is ever constructed with ``None`` and later swapped to a real
    provider, so a paragraph cannot be memoized once without hyphenation and
    then silently reflow under a different provider.

    ``loader`` is an injection seam for deterministic tests.  Production leaves
    it ``None`` so each attempt resolves the live module-level loader (and thus
    preserves normal patching/compatibility behavior).
    """

    __slots__ = (
        "_loader", "_condition", "_resolving", "_attempt", "_resolved",
        "_published_attempt",
    )

    def __init__(self, loader=None):
        if loader is not None and not callable(loader):
            raise TypeError("loader must be callable or None")
        self._loader = loader
        self._condition = threading.Condition(threading.Lock())
        self._resolving = False
        self._attempt = 0
        self._resolved = None
        self._published_attempt = None

    @property
    def is_ready(self):
        """Whether a successful immutable provider has been published."""
        with self._condition:
            return self._resolved is not None

    def warm(self):
        """Resolve one attempt and return its provider, or ``None`` on failure.

        A caller arriving while another attempt is running waits for precisely
        that attempt and returns its result.  It does not turn a shared failure
        into an immediate second retry; only a later, independently arriving
        call starts the next attempt.
        """
        with self._condition:
            if self._resolved is not None:
                return self._resolved
            observed_attempt = self._attempt
            if self._resolving:
                while (self._resolving
                       and self._attempt == observed_attempt):
                    self._condition.wait()
                # A new caller may begin (and even finish) a retry before this
                # waiter reacquires the condition after a failed attempt.  The
                # published provider belongs to this waiter only when it was
                # produced by the exact attempt the waiter joined; otherwise
                # this attempt failed and its answer remains None.
                if self._published_attempt == observed_attempt + 1:
                    return self._resolved
                return None
            self._resolving = True

        candidate = None
        try:
            loader = self._loader or load_default_hyphenator
            candidate = loader()
            if candidate is not None and not callable(
                    getattr(candidate, "hyphenate", None)):
                candidate = None
        except Exception:
            candidate = None

        with self._condition:
            completed_attempt = self._attempt + 1
            if candidate is not None:
                self._resolved = candidate
                self._published_attempt = completed_attempt
            self._attempt = completed_attempt
            self._resolving = False
            self._condition.notify_all()
            return self._resolved

    def hyphenate(self, word, left_min=None, right_min=None):
        """Delegate exactly to the resolved default, or return no break points.

        Inputs the real :class:`Hyphenator` would reject are answered without
        resolving, which keeps blank pages, punctuation-only fragments, and
        pathological overlong tokens completely I/O-free.
        """
        if not word or not word.isalpha():
            return ()
        if len(word) > MAX_HYPHENATABLE_LENGTH:
            return ()
        provider = self.warm()
        if provider is None:
            return ()
        try:
            return provider.hyphenate(
                word, left_min=left_min, right_min=right_min)
        except Exception:
            return ()


_LAZY_DEFAULT = LazyDefaultHyphenator()


def get_lazy_default_hyphenator():
    """Return the one stable, I/O-free default readiness object."""
    return _LAZY_DEFAULT


__all__ = (
    "DEFAULT_LEFT_HYPHEN_MIN",
    "DEFAULT_RIGHT_HYPHEN_MIN",
    "parse_hyphen_tex",
    "Hyphenator",
    "load_default_hyphenator",
    "LazyDefaultHyphenator",
    "get_lazy_default_hyphenator",
)
