"""Spell-check engine (Qt-free).

Wraps ``pyspellchecker`` behind a small, policy-bearing facade. Tokenises the
glyph stream via :mod:`text_tokens` (F1), filters out spans that should not be
checked (too short, all-caps acronyms, user-accepted or session-ignored
words), and returns the misspelled spans plus ranked suggestions.

A user dictionary and a session-ignore set are held in memory; *where* the
user dictionary lives on disk is the caller's concern, so this module stays
free of filesystem and UI policy. It imports only ``pyspellchecker`` (pure
Python, offline) and ``text_tokens``, so it belongs in ``monolith_core``.

The backend is constructed lazily on first use (loading a dictionary costs a
few hundred ms), or up front by ``warm`` -- which a window calls while it is
being built, so the load never lands mid-interaction -- and every public
query fails soft -- if the dependency is absent or a backend call raises, the
methods return empty results rather than propagating, so spell check can
never break editing.
"""

from monolith_core import text_tokens
from monolith_core.resumable import ITEM_STRIDE, drive

import threading
from types import ModuleType
from typing import Optional

# C19-L-05 (2026-09-19 audit) fix: importing the CLASS directly
# (``from spellchecker import SpellChecker``) binds a name mypy treats as a
# type alias, so the except branch's fallback assignment to ``None`` was
# flagged as both "Cannot assign to a type" and an incompatible-types
# assignment (reproduced verbatim with mypy 2.1.0 against the prior code:
# both errors at this line, gone after this fix). Importing the MODULE
# instead, under a private name declared ``Optional[ModuleType]`` up front,
# separates the imported type name (referenced explicitly below as
# ``_spellchecker_backend.SpellChecker``) from the optional runtime
# binding (``_spellchecker_backend`` itself, always either the resolved
# module or None) -- the same distinction every other optional-dependency
# probe in this codebase already makes, just not yet made here.
_spellchecker_backend: Optional[ModuleType]
try:
    import spellchecker as _spellchecker_backend  # type: ignore[import-not-found]
except Exception:  # dependency not installed
    _spellchecker_backend = None


DEFAULT_MIN_LENGTH = 2
DEFAULT_MAX_SUGGESTIONS = 7
DEFAULT_LANGUAGE = "en"


class SpellEngine:
    """Policy-bearing facade over a lazily-constructed spell backend."""

    def __init__(self, language=DEFAULT_LANGUAGE, user_words=None,
                 min_length=DEFAULT_MIN_LENGTH, skip_all_caps=True):
        self._language = language
        self._min_length = max(1, int(min_length))
        self._skip_all_caps = bool(skip_all_caps)
        self._session_ignore = set()
        self._user_words = set()
        self._spell = None  # lazy
        self._completion_words = None  # lazy sorted prefix index
        # Finding O-03 (2026-09-05 audit): SpellController and
        # AutocompleteController share ONE SpellEngine instance (app.py
        # constructs autocomplete with engine=self.spell.engine), and this
        # finding moves misspelled_spans() -- the expensive call -- onto a
        # background worker thread so it stops blocking the UI on a large
        # page. Without this lock, that worker thread's read of the shared
        # pyspellchecker backend (self._spell.word_frequency, an internal
        # dict) could run concurrently with a UI-thread add_word() call
        # mutating that same dict (the right-click "Add to Dictionary"
        # action) -- concurrent mutation-during-iteration of a shared dict
        # is a real hazard (a stress test of exactly this scenario against
        # the real backend produced a hang, not a clean pass). RLock, not
        # Lock: several methods below call another locked method on the
        # same object (completions() -> _completion_index() -> _backend()),
        # which would self-deadlock on a plain Lock.
        self._lock = threading.RLock()
        if user_words:
            for w in user_words:
                norm = self._norm(w)
                if norm:
                    self._user_words.add(norm)

    # -- lazy backend --------------------------------------------------
    @property
    def available(self):
        """True iff the spell backend can be used (dependency present)."""
        return _spellchecker_backend is not None

    def warm(self):
        """Load the backend and build the prefix-completion index now, on
        the calling thread, instead of at the first query.  Loading the
        dictionary holds the interpreter for tens of milliseconds (measured:
        a 56-76 ms stall of a window's GUI thread when the background
        worker's first page loaded it during a paste), and building the
        completion index sorts the whole vocabulary under this engine's
        lock; done here, while a window is being built, neither lands on an
        interaction.  Returns whether the backend is ready; fail-soft like
        every query (False when the dependency is absent or loading
        raised)."""
        if not self.available:
            return False
        try:
            with self._lock:
                self._backend()
                self._completion_index()
        except Exception:
            return False
        return True

    def _backend(self):
        with self._lock:
            if self._spell is None:
                if _spellchecker_backend is None:
                    raise RuntimeError("pyspellchecker is not installed")
                spell = _spellchecker_backend.SpellChecker(language=self._language)
                if self._user_words:
                    try:
                        spell.word_frequency.load_words(self._user_words)
                    except Exception:
                        pass
                self._spell = spell
            return self._spell

    # -- prefix completion (dictionary-backed) ------------------------
    def _completion_index(self):
        """A sorted list of the backend's vocabulary, built once, for
        bisect-based prefix lookup. None when the dependency is unavailable."""
        with self._lock:
            if self._completion_words is not None:
                return self._completion_words
            if not self.available:
                return None
            try:
                keys = list(self._backend().word_frequency.keys())
                keys.sort()
                self._completion_words = keys
            except Exception:
                self._completion_words = None
            return self._completion_words

    def completions(self, prefix, limit=DEFAULT_MAX_SUGGESTIONS):
        """Dictionary words beginning with `prefix` (case-insensitive), ranked
        by corpus frequency then length then alphabetically, excluding an exact
        match of the prefix itself. Empty when the dependency is unavailable or
        nothing matches. A short prefix can span a large range, so the scan is
        capped before ranking -- bounded work per keystroke."""
        if not prefix:
            return []
        with self._lock:
            words = self._completion_index()
            if not words:
                return []
            import bisect
            pl = prefix.lower()
            i = bisect.bisect_left(words, pl)
            bucket = []
            cap = 4000
            j = i
            n = len(words)
            while j < n and words[j].startswith(pl):
                w = words[j]
                if w != pl:
                    bucket.append(w)
                j += 1
                if len(bucket) >= cap:
                    break
            try:
                wf = self._backend().word_frequency
                bucket.sort(key=lambda w: (-wf[w], len(w), w))
            except Exception:
                bucket.sort(key=lambda w: (len(w), w))
            return bucket[:self._normalize_limit(limit)]

    @staticmethod
    def _norm(word):
        return (word or "").strip().lower()

    @staticmethod
    def _normalize_limit(limit):
        """A limit value clamped to a non-negative int: a caller-supplied
        limit that isn't a real number degrades to 0 (an empty bounded
        result) rather than raising, and a negative value clamps to 0
        rather than producing a confusing negative-index slice /
        always-true comparison downstream. P5-N-02 (audit fix): the
        single normalization both suggestions() and completions() now
        share, so neither can drift from the other's contract."""
        try:
            return max(0, int(limit))
        except (TypeError, ValueError):
            return 0

    # -- policy --------------------------------------------------------
    def _checkable(self, word):
        if len(word) < self._min_length:
            return False
        if self._skip_all_caps and word.isupper():
            # Acronyms (API, NASA, JSON, ...) are not typos.
            return False
        norm = self._norm(word)
        if norm in self._user_words or norm in self._session_ignore:
            return False
        return True

    # -- queries -------------------------------------------------------
    def misspelled_spans(self, glyphs):
        """Return ``[(word, start, end), ...]`` for misspelled words in the
        glyph sequence (glyph indices). Empty if the backend is unavailable.
        :meth:`misspelled_spans_steps` run to its end."""
        return drive(self.misspelled_spans_steps(glyphs))

    def misspelled_spans_steps(self, glyphs):
        """:meth:`misspelled_spans` as a step generator
        (monolith_core.resumable) whose value is the spans, pausing every
        ITEM_STRIDE words -- what a background worker runs, so a page in
        flight when the window's work resumes gives the interpreter back
        within a step (async_page_worker: A PAGE IN STEPS).  The engine's
        lock is held only within a step, never across a pause.

        The same spans as checking the page's words at once: the backend's
        ``unknown`` decides each word by itself (lower-cased, kept or
        dropped by the word's own length and form), so the words it finds
        unknown in batches are, together, the ones it finds in one call."""
        if not self.available:
            return []
        check = []
        for count, (w, s, e) in enumerate(
                text_tokens.iter_word_spans(glyphs), 1):
            with self._lock:
                if self._checkable(w):
                    check.append((w, s, e))
            if count % ITEM_STRIDE == 0:
                yield
        if not check:
            return []
        unknown = set()
        for start in range(0, len(check), ITEM_STRIDE):
            yield
            batch = [w for (w, _s, _e) in check[start:start + ITEM_STRIDE]]
            with self._lock:
                try:
                    unknown |= self._backend().unknown(batch)
                except Exception:
                    return []
        bad = []
        for count, (w, s, e) in enumerate(check, 1):
            if self._norm(w) in unknown:
                bad.append((w, s, e))
            if count % ITEM_STRIDE == 0:
                yield
        return bad

    def suggestions(self, word, limit=DEFAULT_MAX_SUGGESTIONS):
        """Ranked correction candidates for ``word`` (best first), capped at
        ``limit``. Empty list if none or the backend is unavailable."""
        if not self.available:
            return []
        limit = self._normalize_limit(limit)
        with self._lock:
            try:
                spell = self._backend()
            except Exception:
                return []
            out = []
            try:
                best = spell.correction(word)
            except Exception:
                best = None
            if best:
                out.append(best)
            try:
                cands = spell.candidates(word) or set()
            except Exception:
                cands = set()
            norm = self._norm(word)
            rest = [c for c in cands if c != best and c != norm]
            try:
                rest.sort(key=lambda c: spell.word_frequency[c], reverse=True)
            except Exception:
                rest.sort()
            for c in rest:
                if c not in out:
                    out.append(c)
                if len(out) >= limit:
                    break
            return out[:limit]

    # -- user dictionary / ignore -------------------------------------
    def add_word(self, word):
        """Accept ``word`` permanently: added to the in-memory user dictionary
        and to the live backend so it stops being flagged. Persistence to disk
        is the caller's responsibility (see :meth:`user_words`)."""
        norm = self._norm(word)
        if not norm:
            return
        with self._lock:
            self._user_words.add(norm)
            if self._spell is not None:
                try:
                    self._spell.word_frequency.load_words([norm])
                except Exception:
                    pass
            # Invalidate the cached completion index (finding P2-L6,
            # 2026-09-02 audit): _completion_index() caches a sorted
            # snapshot of the backend's vocabulary once built, so without
            # this a newly accepted word was recognized for spell-checking
            # immediately but stayed absent from completion suggestions
            # until restart. Safe even when nothing has been cached yet --
            # it is already None in that case.
            self._completion_words = None

    def ignore_word(self, word):
        """Ignore ``word`` for this session only (not persisted)."""
        norm = self._norm(word)
        if norm:
            with self._lock:
                self._session_ignore.add(norm)

    def user_words(self):
        """Snapshot of accepted user words, for the caller to persist."""
        with self._lock:
            return set(self._user_words)
