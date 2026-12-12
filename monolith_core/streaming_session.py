"""monolith_core.streaming_session -- rolling re-transcription orchestration for
live dictation (Qt-free; numpy for frame math; the transcriber is INJECTED).

This is the orchestration layer between raw audio frames and the stable-prefix
committer (:mod:`monolith_core.streaming_commit`).  It owns a rolling audio
buffer, decides when enough new audio has accrued to re-transcribe, drives the
committer with each fresh transcript, trims the committed audio off the FRONT of
the buffer (so it stays short -- which is what keeps GPU re-transcribe fast),
and returns the newly-committed and still-provisional words for the caller to
emit.

DECOUPLING.  The actual model call is passed in as ``transcribe_fn`` (and an
optional ``final_transcribe_fn`` for the authoritative end-of-utterance pass),
so this layer knows nothing about faster-whisper, CUDA, sounddevice, Qt, or the
document.  That is exactly what lets the whole orchestration be unit-tested with
a fake transcriber and synthetic frames, with no GPU or microphone -- the same
discipline that made the committer verifiable in isolation.  The audio-capture
worker (monolith_qt-adjacent, in ``voice_engine``) supplies the real
transcriber and owns the microphone; the document layer owns insertion.

COORDINATE CONTRACT (inherited from the committer).  A transcript's word
timestamps are seconds relative to the START of the buffer that produced it.
When the committer reports a trim, this session drops exactly that many seconds
of audio from the front of its buffer, so the next transcript of the shorter
buffer lines up with the committer's rebased state.
"""

from __future__ import annotations

import dataclasses
import math

import numpy as np

from .streaming_commit import StreamingCommitter


@dataclasses.dataclass(frozen=True)
class Emissions:
    """One orchestration step's output.

    ``committed``   -- word texts newly LOCKED IN (append to the document, in
                       order; never revised again).
    ``provisional`` -- the current still-revisable tail (REPLACES the previous
                       provisional display; may be empty to clear it).
    """

    committed: tuple
    provisional: tuple


class StreamingSession:
    """Owns the rolling buffer + committer for one dictation session.

    Feed captured audio frames with :meth:`add_audio`; call :meth:`maybe_interim`
    each loop turn (it self-throttles to the re-transcribe cadence and returns
    ``None`` when it is not yet time); call :meth:`finalize` at the utterance
    endpoint; call :meth:`reset` before the next utterance."""

    def __init__(self, transcribe_fn, final_transcribe_fn=None,
                 sample_rate=16000, interim_interval_s=0.5, committer=None):
        if not callable(transcribe_fn):
            raise TypeError("transcribe_fn must be callable")
        self._transcribe = transcribe_fn
        self._final_transcribe = final_transcribe_fn or transcribe_fn
        sr = int(sample_rate)
        # L-22 (2026-09-07 audit): previously accepted any int(sample_rate),
        # including zero or negative, and constructed successfully -- with
        # no immediate error, but _trim's drop computation (seconds * sr)
        # then always evaluates to zero-or-negative, so it silently never
        # trims again and the audio buffer grows unbounded for the rest of
        # the session. Raising here matches this same constructor's own
        # existing precedent immediately above (transcribe_fn's TypeError):
        # a construction-time contract violation is surfaced immediately,
        # not left to fail silently and slowly later.
        if sr <= 0:
            raise ValueError(
                "sample_rate must be positive, got %r" % (sample_rate,))
        self._sr = sr
        self._interval_samples = max(1, int(round(interim_interval_s * self._sr)))
        self._committer = committer or StreamingCommitter()
        self._frames = []       # list of 1-D float32 arrays -- the live buffer
        self._samples = 0       # total samples currently buffered
        self._since_interim = 0  # samples added since the last interim transcribe

    def add_audio(self, frame):
        """Append one captured block (a 1-D float32 array at ``sample_rate``)."""
        f = np.asarray(frame, dtype=np.float32).reshape(-1)
        if f.size == 0:
            return
        self._frames.append(f)
        self._samples += f.size
        self._since_interim += f.size

    def _buffer(self):
        if not self._frames:
            return np.zeros(0, dtype=np.float32)
        if len(self._frames) == 1:
            return self._frames[0]
        return np.concatenate(self._frames)

    def _trim(self, seconds):
        """Drop ``seconds`` of audio from the FRONT of the buffer (the committed
        prefix). Sample-exact so the buffer coordinate stays in lockstep with
        the committer's rebased state.

        L-22 (2026-09-07 audit): a non-finite ``seconds`` previously reached
        ``round()`` directly -- ``round(float("nan"))`` raises ValueError,
        ``round(float("inf"))`` raises OverflowError (both confirmed
        directly). Guarded the same way the existing ``drop <= 0`` line
        already guards a non-positive value -- a silent no-op, not a raise:
        this function has no raise-on-bad-input precedent anywhere in its
        own body (unlike StreamingCommitter._prepare's explicit contract),
        so a defensive no-op matches its own existing style rather than
        introducing a new convention here."""
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            return
        if not math.isfinite(seconds):
            return
        drop = int(round(seconds * self._sr))
        if drop <= 0:
            return
        drop = min(drop, self._samples)
        remaining = drop
        new_frames = []
        for f in self._frames:
            if remaining <= 0:
                new_frames.append(f)
            elif f.size <= remaining:
                remaining -= f.size            # drop this whole frame
            else:
                new_frames.append(f[remaining:])  # partial drop
                remaining = 0
        self._frames = new_frames
        self._samples -= drop

    def maybe_interim(self):
        """If the cadence threshold is reached, re-transcribe the buffer, commit
        the newly-stable prefix, trim that audio away, and return
        :class:`Emissions`. Otherwise return ``None`` (not yet time / empty)."""
        if self._since_interim < self._interval_samples:
            return None
        self._since_interim = 0
        audio = self._buffer()
        if audio.size == 0:
            return None
        words = self._transcribe(audio) or []
        res = self._committer.update(words)
        if res.trim_seconds > 0.0:
            self._trim(res.trim_seconds)
        return Emissions(committed=res.committed, provisional=res.provisional)

    def finalize(self):
        """End-of-utterance: run the authoritative final transcribe over the
        remaining buffer, commit everything, and return :class:`Emissions` (with
        an empty provisional). Does NOT reset -- call :meth:`reset` after
        emitting, so a caller can inspect state in between if needed."""
        audio = self._buffer()
        words = self._final_transcribe(audio) if audio.size else []
        res = self._committer.finalize(words)
        return Emissions(committed=res.committed, provisional=res.provisional)

    def reset(self):
        """Clear the buffer and committer for a fresh utterance."""
        self._committer.reset()
        self._frames = []
        self._samples = 0
        self._since_interim = 0
