"""monolith_core.streaming_commit -- stable-prefix commit policy for streaming
transcription (Qt-free, dependency-free).

WHAT THIS SOLVES.  faster-whisper is a BATCH model: to stream it, the worker
re-transcribes a growing/rolling audio buffer several times a second, and each
pass returns a slightly different, revisable transcript -- a trailing word can
appear, then get rewritten as more audio arrives.  Inserting those revisable
words straight into the document would make text flicker and fight undo.  This
module decides, from the sequence of transcripts alone, which LEADING words have
become stable enough to LOCK IN, and how much already-settled audio the caller
can drop from the front of its buffer (so the buffer stays short, which is what
keeps GPU re-transcribe fast).

THE POLICY: LocalAgreement-2.  A word becomes permanent only once TWO
consecutive transcripts agree on it (as a leading run, beyond what is already
committed).  This is the standard, provably-stable policy for turning a batch
ASR model into a streaming one (Liu et al., 2020; Machacek et al., 2023).  The
still-unagreed tail stays revisable and is surfaced separately for live display;
the caller's end-of-utterance pass (see :meth:`finalize`) commits whatever
remains with full context, so accuracy is never sacrificed for latency.

PURE AND DECOUPLED.  This layer knows nothing about faster-whisper, audio, Qt,
or the document.  It consumes plain ``(text, start, end)`` word tuples --
exactly what a faster-whisper ``Word`` yields via ``.word`` / ``.start`` /
``.end`` -- and returns plain results.  The worker (monolith_qt side, later
stage) adapts ``Word`` objects into tuples at the boundary and owns the audio
buffer; the document layer owns insertion.  Keeping the decision logic here, as
pure logic, is what lets it be unit-tested in isolation and reused unchanged
against any backend.

COORDINATE CONTRACT.  ``start`` / ``end`` are seconds relative to the START of
the buffer that produced this transcript.  When :meth:`update` returns
``trim_seconds``, the caller drops exactly that many seconds from the front of
its buffer before the next pass; this committer rebases its own retained state
by the same amount, so the next transcript (of the shorter buffer) lines up.
Trimming exactly at the committed word boundary keeps the two coordinates in
lockstep; the caller must trim precisely ``trim_seconds``.
"""

from __future__ import annotations

import dataclasses
import math


@dataclasses.dataclass(frozen=True)
class CommitResult:
    """One :meth:`StreamingCommitter.update` / :meth:`finalize` outcome.

    ``committed``   -- texts newly LOCKED IN this call, in order (never revised
                       again by the committer).
    ``trim_seconds``-- audio the caller should now drop from the FRONT of its
                       buffer (0.0 when nothing was committed).
    ``provisional`` -- the still-revisable tail texts, for live on-screen
                       display; these are NOT yet committed and may change.
    """

    committed: tuple
    trim_seconds: float
    provisional: tuple


def _norm(text):
    """Agreement key for a word: surrounding whitespace removed and case folded.

    Punctuation is KEPT in the key on purpose.  Whisper settles trailing
    punctuation late (``"hello"`` becomes ``"hello,"`` a pass later), so a word
    whose punctuation is still changing is deliberately NOT treated as the same
    token yet -- it stays provisional until it stabilises, which is exactly the
    behaviour that keeps committed text from being rewritten.  Case IS folded
    because Whisper re-capitalises a word purely from context (a mid-phrase
    ``"the"`` becoming sentence-initial ``"The"``) without it being a real
    change; folding lets such a word commit, and the caller still receives the
    newest transcript's real casing (see :meth:`StreamingCommitter.update`).

    P4-N-01 (audit fix): uses simple ``lower()`` rather than full Unicode
    ``casefold()``.  ``casefold()`` is designed for caseless MATCHING and
    deliberately goes further than a casing-only comparison for some
    characters -- it can expand one code point into several (``"ß"`` ->
    ``"ss"``, the ligature ``"ﬀ"`` -> ``"ff"``) or unify distinct letter forms
    (``"Σ"`` and the final-form ``"ς"`` both fold to ``"σ"``) -- so it let the
    committer treat a genuine transcription change as if it were only a
    recapitalization, silently committing the newer (and not necessarily
    correct) spelling.  ``lower()`` performs simple, one-to-one case mapping
    and does not perform either of those transformations, while still
    correctly matching the ordinary case-changes this committer needs."""
    return (text or "").strip().lower()


class StreamingCommitter:
    """LocalAgreement-2 stable-prefix committer for one utterance at a time.

    Feed each successive transcript of the rolling buffer to :meth:`update`;
    call :meth:`finalize` once at the end-of-utterance endpoint; call
    :meth:`reset` before a new utterance.  A committer instance holds no audio
    and no model -- only the previous transcript's uncommitted tail, so a word
    can be checked for agreement across two consecutive passes.

    This implements the 2-agreement policy specifically (commit what the last
    TWO transcripts agree on).  It deliberately does not expose an ``n`` knob:
    2 is the established policy and the one the streaming worker needs, and a
    configurable-but-only-2-works parameter would be a placeholder.  A future
    general-``n`` policy, if ever needed, is a clean separate extension."""

    def __init__(self):
        # Uncommitted tail of the PREVIOUS transcript, in the CURRENT buffer's
        # coordinate: a list of (norm, text, start, end). Empty until the first
        # update and after every reset/finalize.
        self._prev = []

    def reset(self):
        """Discard all state, ready for a fresh utterance."""
        self._prev = []

    def update(self, words):
        """Feed the current transcript (an iterable of ``(text, start, end)``,
        buffer-relative seconds) and return a :class:`CommitResult`.

        Commits the longest leading run of words whose agreement key matches
        between the previous transcript's tail and this one; emits those words
        using THIS transcript's real text (newest casing/spelling).  The
        remaining tail is returned as ``provisional`` and retained (rebased into
        the post-trim coordinate) for the next comparison."""
        curr = self._prepare(words)

        # Longest common prefix, by agreement key, of the previous tail and the
        # current transcript. Both are in the same (current-buffer) coordinate.
        k = 0
        limit = min(len(self._prev), len(curr))
        while k < limit and self._prev[k][0] == curr[k][0]:
            k += 1

        if k > 0:
            committed = tuple(curr[i][1] for i in range(k))
            trim = float(curr[k - 1][3])          # end of the last committed word
        else:
            committed = ()
            trim = 0.0

        tail = curr[k:]
        # Rebase the retained tail into the coordinate the caller's NEXT buffer
        # will use (it drops exactly `trim` seconds from the front). Every tail
        # word starts at or after the committed boundary, so no time goes
        # negative.
        self._prev = [(n, t, s - trim, e - trim) for (n, t, s, e) in tail]
        provisional = tuple(t for (_n, t, _s, _e) in tail)

        return CommitResult(committed=committed, trim_seconds=trim,
                            provisional=provisional)

    def finalize(self, words):
        """End-of-utterance: commit the WHOLE given transcript (the caller's
        full-context final pass over the remaining buffer is authoritative) and
        reset. ``trim_seconds`` is 0.0 -- the buffer is being cleared for the
        next utterance regardless. Returns a :class:`CommitResult` whose
        ``committed`` is every word, in order, and whose ``provisional`` is
        empty."""
        curr = self._prepare(words)
        committed = tuple(t for (_n, t, _s, _e) in curr)
        self.reset()
        return CommitResult(committed=committed, trim_seconds=0.0,
                            provisional=())

    @staticmethod
    def _prepare(words):
        """Normalise an iterable of ``(text, start, end)`` into the internal
        ``(norm, text, start, end)`` form. A word with empty text after
        normalisation is dropped (Whisper occasionally emits a blank token), so
        it can never be committed or block agreement. Malformed items raise --
        the contract is explicit tuples, and silently swallowing a bad shape
        would hide a real integration bug at the (later) worker boundary.

        L-22 (2026-09-07 audit): a non-finite (NaN/infinite) or reversed
        (end < start) timestamp is exactly this same class of malformed
        item, per this method's own already-stated philosophy above --
        previously neither was checked, and a non-finite value silently
        corrupted EVERY remaining tail word's rebased coordinate in
        update() (self._prev = [(n, t, s - trim, e - trim) for ...]),
        not just the one bad word. Raising here, consistent with the
        existing raise-on-malformed-shape contract, surfaces the
        integration bug immediately instead of letting it corrupt
        downstream state silently."""
        out = []
        for w in (words or []):
            text, start, end = w
            norm = _norm(text)
            if not norm:
                # A blank token is dropped unconditionally, before timestamp
                # validation: it never reaches update()'s rebasing math
                # below regardless (it is never appended to out), so a
                # non-finite timestamp riding along with an already-benign,
                # already-expected blank token is not the "real integration
                # bug" the raise below exists to catch.
                continue
            start = float(start)
            end = float(end)
            if not (math.isfinite(start) and math.isfinite(end)):
                raise ValueError(
                    "word timestamp must be finite: start=%r end=%r"
                    % (start, end))
            if end < start:
                raise ValueError(
                    "word end must not precede start: start=%r end=%r"
                    % (start, end))
            out.append((norm, text, start, end))
        return out
