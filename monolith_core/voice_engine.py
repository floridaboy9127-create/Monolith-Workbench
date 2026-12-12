#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
voice_engine.py -- LOCAL SPEECH-TO-TEXT ENGINE (the LISTEN stage)
================================================================================

On-device dictation via faster-whisper (CTranslate2).  The recogniser runs in a
SEPARATE CHILD PROCESS and writes the transcribed TEXT of each spoken utterance
to its stdout, one line per utterance; a reader thread forwards those lines onto
a thread-safe queue for the controller to type into the document.

    WHY A PROCESS, NOT A THREAD
    ---------------------------
    faster-whisper sits on CTranslate2 + PyAV + (optionally) CUDA/cuDNN -- all
    native code.  A native crash (bad audio device, CUDA/cuDNN mismatch, model
    edge case) CANNOT be caught by Python try/except: it kills the whole
    process.  Running inference in a child process isolates that: if the child
    dies, the editor keeps running, the reader sees the pipe close, the engine
    reports "not listening", and the Voice button reverts.

    ONE WORKER PER SESSION
    ----------------------
    Monolith launches the worker as it starts, while the welcome screen is up
    (``prepare``): it loads its model once, with the microphone closed, and
    resolves a cached model from the local cache with no network access. It
    then stays alive until Monolith closes, and each Start / Stop is a command
    on its stdin that opens or closes the microphone -- so Start waits only
    for whatever is left of that first load, and Stop never waits at all. In
    the worker, the microphone and transcription run on separate threads, so
    a transcription in progress never delays opening or closing the
    microphone. The worker reports its state (model ready, microphone open /
    closed, stage timings, what failed) on the same stdout channel; the Voice
    button and status line show it, and Monolith's voice log records it.

    SpeechEngine    -- the interface every backend implements.
    _ProcessEngine  -- engine-neutral base: spawns/monitors the child worker and
                       runs a stdout reader thread that forwards each recognised
                       line onto the queue.
    WhisperEngine   -- faster-whisper backend: probes availability and launches
                       THIS file as the worker (`--asr-worker`).
    NullEngine      -- always-unavailable no-op fallback.

    NOT STREAMING: Whisper transcribes a COMPLETE utterance, not a live stream.
    The worker therefore segments the microphone with a lightweight energy VAD:
    it buffers speech and, when you pause, transcribes the buffered utterance
    and emits its text.  Words appear a moment after you stop talking, not
    syllable-by-syllable.

CONFIGURATION (env vars; all optional)
--------------------------------------
    MONOLITH_WHISPER_MODEL    default "small.en"   (medium.en = more accurate,
                                                   slower; large-v3 = best, GPU)
    MONOLITH_WHISPER_DEVICE   default "cpu"        ("cuda" needs an NVIDIA GPU
                                                   with CUDA 12 + cuDNN 9)
    MONOLITH_WHISPER_COMPUTE  default "int8"       ("float16" for GPU)
    MONOLITH_WHISPER_BEAM     default "5"
    MONOLITH_WHISPER_LANG     default "en"         ("" to auto-detect)
    MONOLITH_VAD_START        default "0.004"      RMS to treat a frame as
                                                   speech (lower = more sensitive)
    MONOLITH_VAD_SILENCE      default "1.4"        seconds of pause that ends an
                                                   utterance (higher keeps a whole
                                                   sentence together = more
                                                   accurate; lower = snappier)
    MONOLITH_VAD_PREROLL      default "0.3"        seconds of audio kept before
                                                   speech onset (avoids clipping
                                                   the first word)
    MONOLITH_VOICE_DEBUG      "1" to trace on stderr

CONSTITUTIONAL ROLE
-------------------
- THREADING / ISOLATION: the GUI never blocks on inference and can never be
  crashed by it.  Cross-process channel = child stdout; cross-thread = a Queue.
- DECOUPLING: imports nothing from rendering / commands / compiler.

NO-ERROR / GRACEFUL-FALLBACK CONTRACT
-------------------------------------
If faster-whisper or the audio stack are absent the engine reports
available == False with a reason, start() is a no-op returning False, and no
process is spawned.  If CUDA init fails at load time the worker downshifts to
CPU/int8 rather than dying.  A child that dies degrades to "not listening".
================================================================================
"""

import math
import os
import sys
import queue
import threading
import time


# Mic-level channel (voice-reactive wave).  The worker computes the microphone
# RMS every audio block for its VAD; it also emits that value, throttled, as a
# CONTROL line on the SAME child->parent stdout channel it uses for transcribed
# phrases.  The marker begins with U+001E (RECORD SEPARATOR), a control byte the
# recogniser's natural-language output can never produce, so the reader can
# separate a level line from a phrase with zero risk of a level ever being typed
# and zero effect on transcription.  ONE definition, shared by the worker
# (_asr_worker) and the reader (_ProcessEngine._read_loop) -- the child runs this
# same module, so both see the same constant and can never drift.
_LEVEL_MARKER = "\x1eLVL "
# Streaming channels (gated behind --stream). Committed = words locked in as you
# speak (append); Partial = the current revisable tail (replaces prior). Same
# \x1e-prefixed convention as the level marker so the parent reader routes them
# by prefix; today's whole-utterance path emits neither.
_COMMIT_MARKER = "\x1eCMT "
_PARTIAL_MARKER = "\x1ePRT "
# Utterance boundary markers (streaming): BEG when speech starts, END after the
# endpoint's final pass. They carry no payload; the parent uses them to open and
# close the single per-utterance undo step.
_BEGIN_MARKER = "\x1eBEG"
_END_MARKER = "\x1eEND"
# Control channel (--control): the worker, kept alive for the whole app
# session, reports its state on the same stdout, in the same \x1e convention.
# RDY -- the model is loaded; LIS n -- the microphone is open for capture
# session n; IDL n -- it is closed again; ERR text -- what failed. The parent
# commands it on its stdin: "start n", "stop n", "quit" (EOF means quit).
_READY_MARKER = "\x1eRDY"
_LISTEN_MARKER = "\x1eLIS "
_IDLE_MARKER = "\x1eIDL "
_ERROR_MARKER = "\x1eERR "
# TIM stage seconds -- how long a worker stage took, for Monolith's voice log.
_TIMING_MARKER = "\x1eTIM "
# How long a worker told to quit is given before it is killed (background).
_REAP_GRACE_S = 5.0


def _parse_worker_line(line):
    """Classify one raw worker stdout line into a structured event, or None for
    a blank line. Pure (no I/O, no state) so it is unit-testable off-process:

      ("level", float)   mic RMS  -- drives the wave, never queued
      ("begin",)         utterance started (streaming)
      ("commit", text)   words locked in (streaming); append -- text keeps the
                         worker's own spacing (leading spaces on Whisper tokens)
      ("partial", text)  current revisable tail (streaming); replaces prior
      ("end",)           utterance finished (streaming)
      ("listening", n)   the microphone is open for capture session n
      ("idle", n)        it is closed again after session n
      ("error", text)    what failed (control channel)
      ("timing", stage, seconds)  how long a worker stage took (control)
      ("ready",)         the model is loaded (control channel)
      ("phrase", text)   a whole-utterance transcript (non-streaming path)

    Order matters: the value-bearing markers (level/commit/partial) end in a
    space and are tested before the bare boundary markers, and the \\x1e record-
    separator prefix guarantees none of these can collide with real transcribed
    text."""
    if line.startswith(_LEVEL_MARKER):
        try:
            return ("level", float(line[len(_LEVEL_MARKER):].strip()))
        except ValueError:
            return None
    if line.startswith(_COMMIT_MARKER):
        return ("commit", line[len(_COMMIT_MARKER):].rstrip("\n"))
    if line.startswith(_PARTIAL_MARKER):
        return ("partial", line[len(_PARTIAL_MARKER):].rstrip("\n"))
    for marker, kind in ((_LISTEN_MARKER, "listening"),
                         (_IDLE_MARKER, "idle")):
        if line.startswith(marker):
            try:
                return (kind, int(line[len(marker):].strip()))
            except ValueError:
                return None
    if line.startswith(_ERROR_MARKER):
        return ("error", line[len(_ERROR_MARKER):].strip())
    if line.startswith(_TIMING_MARKER):
        parts = line[len(_TIMING_MARKER):].split()
        try:
            return ("timing", parts[0], float(parts[1]))
        except (IndexError, ValueError):
            return None
    if line.startswith(_READY_MARKER):
        return ("ready",)
    if line.startswith(_BEGIN_MARKER):
        return ("begin",)
    if line.startswith(_END_MARKER):
        return ("end",)
    phrase = line.strip()
    if phrase:
        return ("phrase", phrase)
    return None


# Energy-VAD defaults (the microphone sensitivity + pause tolerance the worker
# uses when no environment override is set).  Named here so the tunable values
# live in ONE documented place and can be read by a test; the worker applies
# them via _envf, and MONOLITH_VAD_START / _SILENCE / _PREROLL still override
# each at launch for live tuning without a rebuild.  These are empirical,
# microphone- and room-dependent knobs, not derived constants:
#   START   -- how loud a frame must be to count as speech.  LOWER = catches
#              quieter speech (you need not raise your voice), at some cost in
#              noise sensitivity.
#   SILENCE -- how long a pause ENDS an utterance.  HIGHER = a natural
#              mid-sentence pause no longer cuts you off, and Whisper transcribes
#              the longer, whole-sentence utterance more accurately.
#   PREROLL -- audio kept from just before speech is detected, so the first
#              syllable is never clipped.
VAD_START_DEFAULT = 0.004
VAD_SILENCE_DEFAULT = 1.4
VAD_PREROLL_DEFAULT = 0.3


def _vdbg(msg):
    """Opt-in trace (set MONOLITH_VOICE_DEBUG=1) printed on stderr."""
    if os.environ.get("MONOLITH_VOICE_DEBUG"):
        print("[engine] " + msg, file=sys.stderr, flush=True)


def _module_available(name):
    """True iff `name` can be imported, without importing it or raising."""
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


class VoiceLog:
    """Monolith's voice log: one timestamped line per voice event -- a click,
    a command to the worker, what the worker reports and how long each of its
    stages took -- and never audio or transcribed text. The file is started
    afresh at each launch. ``path`` None keeps no log. Thread-safe; never
    raises."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._started = False
        self._t0 = time.time()

    def write(self, event):
        if not self.path:
            return
        with self._lock:
            try:
                if not self._started:
                    os.makedirs(os.path.dirname(self.path), exist_ok=True)
                with open(self.path, "a" if self._started else "w",
                          encoding="utf-8") as out:
                    out.write("%s  +%9.3f s  %s\n" % (
                        time.strftime("%H:%M:%S"), time.time() - self._t0,
                        event))
                self._started = True
            except Exception:
                pass


def _voice_log_path():
    """Where the voice log is kept: ``voice.log`` in Monolith's per-user
    configuration folder (``settings.config_dir``), or None."""
    try:
        from .settings import config_dir
        return os.path.join(config_dir(), "voice.log")
    except Exception:
        return None


class SpeechEngine:
    """Interface for a speech backend."""

    available = False
    unavailable_reason = "no speech engine"

    def start(self):
        return False

    def stop(self):
        pass

    def is_listening(self):
        return False

    def prepare(self):
        """Get ready to listen -- load what can be loaded -- without
        listening; a backend with nothing to load does nothing."""
        return None

    def note(self, event):
        """Record ``event`` in the backend's voice log, if it keeps one."""
        return None

    def shutdown(self):
        """Release the backend for good (window close)."""
        self.stop()

    @property
    def state(self):
        """``"off"``, ``"loading"``, ``"opening"`` or ``"listening"``; a
        backend with no loading phase is listening whenever it is on."""
        return "listening" if self.is_listening() else "off"

    @property
    def last_error(self):
        """Why the backend last stopped or failed, or ``""``."""
        return ""

    @property
    def dropped(self):
        return 0


class _ProcessEngine(SpeechEngine):
    """Runs the recogniser in a CHILD PROCESS -- a native crash in it can never
    reach the parent -- kept alive for the whole app session once started, so
    its model is loaded once: the first start launches it, and each start /
    stop after that is a command on its stdin (``start n`` / ``stop n``) that
    opens or closes the microphone for capture session ``n``. A reader thread
    turns its stdout lines into events (``_parse_worker_line``). Nothing on
    the GUI thread ever waits on the child: stop only sends a command, and
    ending the child (``shutdown``) is reaped on a background thread.
    Engine-neutral: a concrete backend supplies only ``_build_command()`` and
    sets ``available`` / ``unavailable_reason``."""

    def __init__(self, result_queue, log=None):
        self._queue = result_queue
        self._log = log if log is not None else VoiceLog(None)
        self._proc = None
        self._reader = None
        # The worker process's generation: its reader thread holds its own,
        # and touches shared state only while it is still current, so a
        # reader of an ended worker can never alter a newer one's
        # (finding P2-M10, 2026-09-02 audit).
        self._generation = 0
        # The capture session the parent last started, whether listening is
        # wanted, the session the worker reports the microphone open for,
        # whether its model is loaded, and why it last stopped or failed.
        self._session = 0
        self._wanted = False
        self._mic_session = None
        self._ready = False
        self._error = ""
        self._dropped = 0
        # Most recent microphone RMS reported by the worker for the current
        # session (0.0 when not listening).  Written by the reader thread and
        # read by the GUI-thread poll; a single float assignment is atomic
        # under the GIL, so no lock is needed and the reader never touches the
        # UI.
        self._level = 0.0

    @property
    def dropped(self):
        return self._dropped

    @property
    def latest_level(self):
        """The most recent microphone RMS the worker reported (0.0 when no
        worker is running or none has arrived yet).  Physical measurement, not a
        display value: any presentation gain belongs to the UI that draws it."""
        return self._level

    def is_listening(self):
        """True while listening is wanted and the worker is alive -- loading
        its model, opening the microphone, or listening."""
        p = self._proc
        return bool(self._wanted and p is not None and p.poll() is None)

    @property
    def state(self):
        """``"off"``; ``"loading"`` (the worker is loading its model);
        ``"opening"`` (loaded, the microphone not yet open for this session);
        ``"listening"`` (the worker reports it open for this session)."""
        if not self.is_listening():
            return "off"
        if not self._ready:
            return "loading"
        return "listening" if self._mic_session == self._session \
            else "opening"

    @property
    def last_error(self):
        return self._error

    def note(self, event):
        self._log.write(event)

    def prepare(self):
        """Launch the worker ahead of the first start: it loads its model
        with the microphone closed, so start then only opens the microphone.
        Does nothing when unavailable or already running. Never waits."""
        if not self.available:
            return
        p = self._proc
        if p is None or p.poll() is not None:
            self.note("warm-up: launching the voice worker")
            self._spawn()

    def start(self):
        if not self.available:
            return False
        if self._wanted:
            return True
        p = self._proc
        if p is None or p.poll() is not None:
            if not self._spawn():
                return False
        self._session += 1
        self._error = ""
        self._wanted = True
        self.note("start %d (worker %s)" % (
            self._session, "ready" if self._ready else "still loading"))
        if not self._send("start %d" % self._session):
            self._wanted = False
            return False
        return True

    def stop(self):
        """Stop listening now: the worker is told to close the microphone,
        and nothing it sends for this session is used from this instant.
        Never waits."""
        if not self._wanted:
            return
        self._wanted = False
        self._level = 0.0
        self.note("stop %d" % self._session)
        self._send("stop %d" % self._session)

    def shutdown(self):
        """End and join the worker process and reader before returning."""
        self.stop()
        self.note("shutdown")
        p = self._proc
        reader = self._reader
        self._generation += 1
        errors = []

        process_stopped = p is None
        streams_closed = p is None
        if p is not None:
            self._send_to(p, "quit")
            stdin = getattr(p, "stdin", None)
            if stdin is not None and not getattr(stdin, "closed", False):
                try:
                    stdin.close()
                except Exception as exc:
                    # Text wrappers may report a flush failure after the pipe
                    # itself has closed.  That is terminal, not a leaked
                    # handle; retain only a genuinely open stream as failure.
                    if not getattr(stdin, "closed", False):
                        errors.append(exc)
            _reap(p, _REAP_GRACE_S)
            try:
                process_stopped = p.poll() is not None
            except Exception as exc:
                errors.append(exc)
                process_stopped = False
            if not process_stopped:
                errors.append(RuntimeError(
                    "voice worker process did not stop"))

        reader_stopped = reader is None
        if reader is not None:
            try:
                reader.join(_REAP_GRACE_S)
                reader_stopped = not reader.is_alive()
            except Exception as exc:
                errors.append(exc)
                reader_stopped = False
            if not reader_stopped:
                errors.append(RuntimeError("voice reader thread did not stop"))

        if p is not None and process_stopped:
            streams_closed = True
            for stream in (getattr(p, "stdout", None),
                           getattr(p, "stderr", None)):
                if stream is None or getattr(stream, "closed", False):
                    continue
                try:
                    stream.close()
                except Exception as exc:
                    if not getattr(stream, "closed", False):
                        errors.append(exc)
                        streams_closed = False

        # Keep ownership references on incomplete teardown so a caller can
        # retry and shutdown_complete() cannot report a false success.
        if process_stopped and streams_closed:
            self._proc = None
        if reader_stopped:
            self._reader = None
        if errors:
            raise ExceptionGroup("voice worker shutdown failed", errors)

    def shutdown_complete(self):
        return self._proc is None and self._reader is None

    def _spawn(self):
        cmd = self._build_command()
        if cmd is None:
            return False
        import subprocess
        # Imported here, not at module level: the worker child runs this
        # file as a script, where a package-relative import cannot resolve.
        from .quiet_process import quiet_startupinfo
        try:
            # stderr inherits the parent console so the backend's init logs /
            # any crash trace are visible where the user launched Monolith;
            # both pipes are UTF-8 either way, so no transcription can fail to
            # cross them; and no "working in background" pointer shows while
            # the worker starts.
            p = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=None, text=True, encoding="utf-8", errors="replace",
                bufsize=1, startupinfo=quiet_startupinfo(),
                creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                               if getattr(sys, "frozen", False) else 0))
        except Exception as ex:
            self._error = "the voice worker could not be started (%s)" % ex
            self.note("worker could not be started: %s" % ex)
            return False
        self.note("worker launched (pid %s)" % p.pid)
        self._generation += 1
        self._proc = p
        self._ready = False
        self._mic_session = None
        self._reader = threading.Thread(
            target=self._read_loop, args=(self._generation, p),
            name="voice-reader", daemon=False)
        self._reader.start()
        return True

    def _send(self, command):
        p = self._proc
        return p is not None and self._send_to(p, command)

    @staticmethod
    def _send_to(p, command):
        try:
            p.stdin.write(command + "\n")
            p.stdin.flush()
            return True
        except Exception:
            return False

    def _read_loop(self, generation, p):
        _vdbg("reader thread started; waiting for the worker")
        try:
            for line in p.stdout:
                if generation != self._generation:
                    break
                ev = _parse_worker_line(line)
                if ev is None:
                    continue
                kind = ev[0]
                if kind == "ready":
                    self._ready = True
                    self.note("worker: model ready")
                    continue
                if kind == "timing":
                    self.note("worker: %s took %.3f s" % (ev[1], ev[2]))
                    continue
                if kind == "listening":
                    self._mic_session = ev[1]
                    self.note("worker: microphone open for %d" % ev[1])
                    continue
                if kind == "idle":
                    self.note("worker: microphone closed after %d" % ev[1])
                    if self._mic_session == ev[1]:
                        self._mic_session = None
                    # The capture for the current session ended without a
                    # stop (the microphone could not be opened, or failed):
                    # listening is over, and the reason is the ERR before it.
                    if ev[1] == self._session and self._wanted:
                        self._wanted = False
                        self._level = 0.0
                    continue
                if kind == "error":
                    self._error = ev[1]
                    self.note("worker error: %s" % ev[1])
                    continue
                # Text and levels count only while listening is wanted and
                # the worker is capturing for THIS session: whatever it sends
                # after a stop, or before the microphone opened for this
                # session, belongs to no session the user is in.
                if not (self._wanted and self._mic_session == self._session):
                    continue
                if kind == "level":
                    # A mic-level control event, NOT text: never queued.
                    self._level = ev[1]
                    continue
                _vdbg("worker event %r -> queue" % (ev,))
                self._emit(ev)
        except Exception as ex:
            _vdbg("reader thread error: %r" % ex)
        finally:
            self.note("worker output ended (exit code %s)" % p.poll())
            if generation == self._generation:
                if not self._error:
                    code = p.poll()
                    self._error = ("the voice worker stopped" +
                                   ("" if code is None
                                    else " (exit code %d)" % code))
                self._mic_session = None
                self._ready = False
                self._level = 0.0

    def _emit(self, phrase):
        """Put a recognised event on the queue.

        C19-M-05 (2026-09-19 audit) fix: on overflow, evict the OLDEST
        superseded ("partial", ...) record first, if one is queued, instead
        of unconditionally dropping whatever sits at the head. A partial is
        by definition a revisable tail that a later commit/partial always
        supersedes, so discarding a stale one loses nothing a timely
        consumer would have kept -- but the previous unconditional
        drop-oldest policy could just as easily evict a structural
        ("begin",) / ("commit", text) / ("end",) marker, which
        monolith_qt.commands's dictation state machine depends on to stay
        synchronized (a commit whose matching begin was evicted arrives
        while in_utterance is still False and is silently discarded --
        the words are lost, not just delayed). Only when the queue holds
        no partial record does eviction fall back to the original
        oldest-of-any-kind policy (unchanged for the non-streaming
        ("phrase", text) path, which carries no partial to prefer). Counts
        a drop for the controller's status either way, exactly as before.

        Manipulates the queue's own internal deque (``.queue``) under its
        own mutex (``.mutex``) rather than swapping in a different
        container: ``queue.Queue`` exposes both as public attributes
        precisely for this kind of in-place, thread-safe inspection, and
        every other property (bounded capacity, the not_full/not_empty
        wake-ups the subsequent put_nowait() below still goes through) is
        preserved unchanged."""
        try:
            self._queue.put_nowait(phrase)
            return
        except queue.Full:
            pass
        with self._queue.mutex:
            dq = self._queue.queue
            if len(dq) >= self._queue.maxsize:
                for i, queued in enumerate(dq):
                    if queued[0] == "partial":
                        del dq[i]
                        break
                else:
                    if dq:
                        dq.popleft()
        self._dropped += 1
        try:
            self._queue.put_nowait(phrase)
        except queue.Full:
            self._dropped += 1

    def _build_command(self):
        """Return the argv list that launches the worker child, or None."""
        raise NotImplementedError



def _reap(p, grace_s):
    """Wait for the ended worker ``p`` to exit, killing it after
    ``grace_s`` seconds."""
    import subprocess
    try:
        p.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        try:
            p.kill()
            p.wait()
        except Exception:
            pass
    except Exception:
        pass

class NullEngine(SpeechEngine):
    """Always-unavailable engine, so callers have a uniform object."""

    def __init__(self, reason="voice engine unavailable"):
        self.available = False
        self.unavailable_reason = reason


def _stream_enabled(value):
    return str(value).strip().lower() not in ("", "0", "false", "no", "off")


class WhisperEngine(_ProcessEngine):
    """faster-whisper dictation backend, isolated in a child process.

    Availability requires faster-whisper + numpy + an audio backend
    (sounddevice).  The Whisper model itself is auto-downloaded from the Hugging
    Face Hub on first use, so the probe does not check for model files."""

    def __init__(self, result_queue, model="small.en", device="cuda",
                 compute_type="float16", beam_size=5, language="en",
                 log=None):
        super().__init__(result_queue, log=log)
        self._model = os.environ.get("MONOLITH_WHISPER_MODEL", model)
        self._device = os.environ.get("MONOLITH_WHISPER_DEVICE", device)
        self._compute = os.environ.get("MONOLITH_WHISPER_COMPUTE", compute_type)
        self._beam = os.environ.get("MONOLITH_WHISPER_BEAM", str(beam_size))
        self._language = os.environ.get("MONOLITH_WHISPER_LANG", language)
        # Streaming dictation (words appear as you speak): the default. Verified
        # clean on the target GPU via the standalone worker run. Set
        # MONOLITH_WHISPER_STREAM=0 to fall back to the whole-utterance-on-pause
        # path (also the automatic fallback whenever the GPU path is
        # unavailable, via the load ladder). Beams default to 5 (accuracy-first);
        # interval is the re-transcribe cadence.
        self._stream = _stream_enabled(os.environ.get("MONOLITH_WHISPER_STREAM", "1"))
        self._interim_beam = os.environ.get("MONOLITH_WHISPER_INTERIM_BEAM", "5")
        self._final_beam = os.environ.get("MONOLITH_WHISPER_FINAL_BEAM", "5")
        self._interim_interval = os.environ.get(
            "MONOLITH_WHISPER_INTERIM_INTERVAL", "0.5")
        self.available, self.unavailable_reason = self._probe()

    def _probe(self):
        if not _module_available("faster_whisper"):
            return False, ("faster-whisper not installed "
                           "(pip install faster-whisper)")
        if not _module_available("numpy"):
            return False, "numpy not installed (pip install numpy)"
        if not _module_available("sounddevice"):
            return False, "no audio backend (pip install sounddevice)"
        return True, ""

    def _build_command(self):
        if getattr(sys, "frozen", False):
            worker_name = "MonolithWorker.exe" if os.name == "nt" else "MonolithWorker"
            worker = os.path.join(os.path.dirname(sys.executable), worker_name)
            prefix = [worker, "--voice"]
        else:
            prefix = [sys.executable, "-u", os.path.abspath(__file__), "--asr-worker"]
        cmd = prefix + [
            "--control",
            "--model", self._model,
            "--device", self._device,
            "--compute-type", self._compute,
            "--beam-size", str(self._beam),
            "--language", self._language or "",
        ]
        if self._stream:
            cmd += [
                "--stream",
                "--interim-beam", str(self._interim_beam),
                "--final-beam", str(self._final_beam),
                "--interim-interval", str(self._interim_interval),
            ]
        return cmd


def make_engine(result_queue, model_dir=None):
    """Return the faster-whisper engine if its deps are present, else a
    NullEngine carrying the reason.  `model_dir` is accepted for call-site
    compatibility and is unused (dictation transcribes all speech)."""
    eng = WhisperEngine(result_queue, log=VoiceLog(_voice_log_path()))
    if eng.available:
        return eng
    return NullEngine(eng.unavailable_reason)


# ============================================================================
# CHILD-PROCESS WORKER  (python voice_engine.py --asr-worker ...)
# ----------------------------------------------------------------------------
# Imports the native libs HERE, in the child, so a native crash dies with the
# child and never touches the GUI.  Captures the microphone, segments it with a
# simple energy VAD, transcribes each utterance with faster-whisper, and writes
# the recognised text to stdout (one finalised utterance per line).
# ============================================================================


def _cuda_dll_bin_dirs():
    """Every installed ``nvidia`` CUDA package ``bin`` directory that holds the
    runtime DLLs (cudart, cuBLAS, cuBLASLt, cuDNN, nvrtc) CTranslate2 needs on
    Windows. Empty on a machine without the pip ``nvidia-*-cu12`` wheels, so
    every path below is a clean no-op there."""
    import site
    import glob
    roots = set()
    try:
        roots.update(site.getsitepackages())
    except Exception:
        pass
    try:
        roots.add(site.getusersitepackages())
    except Exception:
        pass
    dirs = []
    for sp in roots:
        nvidia = os.path.join(sp, "nvidia")
        if os.path.isdir(nvidia):
            for d in glob.glob(os.path.join(nvidia, "*", "bin")):
                if os.path.isdir(d):
                    dirs.append(d)
    return dirs


def _add_cuda_dll_dirs():
    """Put the installed CUDA runtime DLL directories on the Windows DLL search
    path so CTranslate2 can load cuBLAS / cuDNN / cudart from the pip nvidia
    wheels -- the clean, non-invasive way to make GPU dictation self-configure
    on every launch. A no-op off Windows, without ``os.add_dll_directory``, or
    when no such packages are installed, so a CPU-only or non-NVIDIA machine is
    completely unaffected. Returns the directories added (for the log/tests)."""
    added = []
    if os.name != "nt" or not hasattr(os, "add_dll_directory"):
        return added
    for d in _cuda_dll_bin_dirs():
        try:
            os.add_dll_directory(d)
            added.append(d)
        except Exception:
            pass
    return added


def _ct2_dir():
    """CTranslate2's own package directory (where it already keeps and loads
    ``ctranslate2.dll`` / ``cudnn64_9.dll``)."""
    import ctranslate2  # type: ignore[import-not-found, import-untyped]
    return os.path.dirname(ctranslate2.__file__)


# The CUDA runtime DLLs CTranslate2's CUDA build depends on, by filename glob.
_CUDA_DLL_GLOBS = (
    "cudart64_*.dll", "cublas64_*.dll", "cublasLt64_*.dll",
    "nvrtc64_*.dll", "nvrtc-builtins64_*.dll", "cudnn*64_*.dll",
)


def _copy_cuda_dlls_next_to_ct2():
    """Self-heal for the case where :func:`_add_cuda_dll_dirs` alone is not
    enough: copy the CUDA runtime DLLs next to CTranslate2's own DLLs -- the
    load path proven to work, since CTranslate2 already loads ``cudnn64_9.dll``
    from there. Reached ONLY after a GPU smoke transcribe has failed. Guarded
    and idempotent: an already-present target is left alone and an unwritable
    one (e.g. a read-only install) is skipped rather than raised, so the caller
    degrades to the CPU fallback instead of crashing. Returns the number of
    CUDA DLLs now sitting next to CTranslate2."""
    import glob
    import shutil
    try:
        dst_dir = _ct2_dir()
    except Exception:
        return 0
    present = 0
    for src_dir in _cuda_dll_bin_dirs():
        for pat in _CUDA_DLL_GLOBS:
            for src in glob.glob(os.path.join(src_dir, pat)):
                dst = os.path.join(dst_dir, os.path.basename(src))
                try:
                    if not os.path.isfile(dst):
                        shutil.copy2(src, dst)
                    present += 1
                except Exception:
                    pass
    return present


def _gpu_smoke_ok(model, np):
    """True iff the loaded model can actually run one tiny transcribe. A GPU
    model can LOAD yet fail at the first matrix op if a CUDA DLL (cuBLAS/cudart)
    is present but not loadable -- this catches exactly that, so a broken GPU
    path is downshifted to CPU instead of silently transcribing nothing on
    every utterance."""
    try:
        segments, _info = model.transcribe(
            np.zeros(16000, dtype="float32"), beam_size=1)
        list(segments)
        return True
    except Exception as ex:
        _vdbg("worker: GPU smoke transcribe failed (%r)" % ex)
        return False


def _load_model_with_fallbacks(WhisperModel, np, model_name, device, compute):
    """Load the model on the requested device, guaranteeing a WORKING transcribe
    path: try CUDA (probe -> load -> smoke); if the smoke fails, co-locate the
    CUDA DLLs with CTranslate2 and retry CUDA once; and if CUDA still cannot
    work, fall back to CPU/int8 -- the exact behaviour before this change, so a
    non-GPU or misconfigured machine never regresses. Returns
    ``(model, device, compute)`` or ``(None, ...)`` if even CPU cannot load."""
    # CUDA device presence probe (asking CTranslate2 for "cuda" with no
    # GPU/driver can hard-crash the native layer, so verify first).
    if device == "cuda":
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() <= 0:
                _vdbg("worker: no CUDA device found -> using CPU/int8")
                device, compute = "cpu", "int8"
        except Exception as ex:
            _vdbg("worker: CUDA probe failed (%r) -> using CPU/int8" % ex)
            device, compute = "cpu", "int8"

    if device == "cuda":
        try:
            model = WhisperModel(model_name, device="cuda",
                                 compute_type=compute)
            if _gpu_smoke_ok(model, np):
                return model, "cuda", compute
            # Loaded but the first real op failed: co-locate the CUDA DLLs with
            # CTranslate2 (the verified-working placement) and retry ONCE.
            n = _copy_cuda_dlls_next_to_ct2()
            _vdbg("worker: co-located %d CUDA DLL(s) with CTranslate2; "
                  "retrying GPU" % n)
            try:
                model = WhisperModel(model_name, device="cuda",
                                     compute_type=compute)
                if _gpu_smoke_ok(model, np):
                    return model, "cuda", compute
            except Exception as ex:
                _vdbg("worker: GPU retry load failed (%r)" % ex)
        except Exception as ex:
            _vdbg("worker: GPU load failed (%r)" % ex)
        # Every CUDA avenue exhausted -> CPU.
        device, compute = "cpu", "int8"

    try:
        model = WhisperModel(model_name, device=device, compute_type=compute)
        return model, device, compute
    except Exception as ex:
        _vdbg("worker: %s/%s load failed (%r) -> falling back to CPU/int8"
              % (device, compute, ex))
        try:
            model = WhisperModel(model_name, device="cpu", compute_type="int8")
            return model, "cpu", "int8"
        except Exception as ex2:
            print("voice_engine: could not load faster-whisper model %r: %s"
                  % (model_name, ex2), file=sys.stderr, flush=True)
            return None, "cpu", "int8"


def _cached_model_ref(model_name):
    """The model's folder in the local cache, found with no network access
    (faster-whisper's own ``download_model``, ``local_files_only``) -- given a
    folder, ``WhisperModel`` never contacts the Hub -- or ``model_name``
    itself when it is not cached yet, so the first run downloads it exactly
    as before. Only the cache lookup is guarded here: every error of the
    load itself is still the fallback ladder's to handle."""
    bundled = os.environ.get('MONOLITH_BETA_WHISPER_SMALL_EN')
    if (model_name == 'small.en' and bundled and os.path.isdir(bundled)
            and os.path.isfile(os.path.join(bundled, 'model.bin'))
            and os.path.isfile(os.path.join(bundled, 'config.json'))):
        return bundled
    if os.path.isdir(model_name):
        return model_name
    try:
        from faster_whisper.utils import download_model
        return download_model(model_name, local_files_only=True)
    except Exception as ex:
        _vdbg("worker: %s is not in the local cache (%r); it will be "
              "downloaded" % (model_name, ex))
        return model_name


def _write_marker(text):
    """Write one control line to the parent (never raises)."""
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except Exception:
        pass


class _WorkerCommands:
    """The worker's side of the control channel: a thread reads the parent's
    commands off ``stream`` from the moment the worker starts -- so the pipe
    never backs up while the model loads -- numbering each; ``last_stop`` is
    the number of the latest ``stop`` / ``quit``, and the end of the stream
    counts as ``quit``. A capture started by command number ``n`` runs until
    ``last_stop > n``."""

    def __init__(self, stream):
        self._queue = queue.Queue()
        self._seq = 0
        self.last_stop = 0
        threading.Thread(target=self._read, args=(stream,),
                         name="voice-commands", daemon=True).start()

    def _read(self, stream):
        try:
            for line in stream:
                parts = line.split()
                if not parts:
                    continue
                self._seq += 1
                if parts[0] in ("stop", "quit"):
                    self.last_stop = self._seq
                self._queue.put((self._seq, parts[0],
                                 parts[1] if len(parts) > 1 else ""))
        except Exception:
            pass
        self._seq += 1
        self.last_stop = self._seq
        self._queue.put((self._seq, "quit", ""))

    def next(self):
        return self._queue.get()


class _VoiceBackpressureError(RuntimeError):
    """Capture outpaced the bounded transcription pipeline."""


class _VoiceSessionFatal(RuntimeError):
    """A session worker could not be joined; the process must restart."""


class _AudioBlockQueue:
    """Bounded session queue with deterministic, prompt close semantics."""

    def __init__(self, max_blocks):
        if type(max_blocks) is not int or max_blocks <= 0:
            raise ValueError("max_blocks must be a positive integer")
        self._queue = queue.Queue(maxsize=max_blocks)
        self._closed = False
        self._lock = threading.Lock()

    def put_audio(self, block):
        with self._lock:
            if self._closed:
                raise _VoiceBackpressureError("voice session is closed")
        try:
            self._queue.put(block, timeout=0.1)
        except queue.Full:
            raise _VoiceBackpressureError(
                "transcription could not keep up with microphone input") from None

    def get(self):
        return self._queue.get()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        # Once publication ownership has been revoked, queued audio must not
        # keep a prior session/model worker alive.  Discard it and wake the
        # consumer with the terminal sentinel.
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._queue.put_nowait(None)


def _asr_worker(argv):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="small.en")
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--compute-type", default="float16", dest="compute_type")
    ap.add_argument("--beam-size", type=int, default=5, dest="beam_size")
    ap.add_argument("--language", default="en")
    ap.add_argument("--stream", action="store_true",
                    help="incremental streaming dictation (words appear as you "
                         "speak); default off = whole-utterance on pause")
    ap.add_argument("--interim-beam", type=int, default=5, dest="interim_beam")
    ap.add_argument("--final-beam", type=int, default=5, dest="final_beam")
    ap.add_argument("--interim-interval", type=float, default=0.5,
                    dest="interim_interval")
    ap.add_argument("--control", action="store_true",
                    help="kept alive by Monolith: open and close the "
                         "microphone on the parent's start / stop commands")
    a = ap.parse_args(argv)

    # Make sure each transcription line reaches the parent the instant it is
    # written.  When stdout is a PIPE (as it is under the GUI) Python block-
    # buffers it by default, so output can appear on a console yet never arrive
    # in the app.  Force line buffering (belt-and-suspenders with `python -u`).
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

    # One lock for every line to the parent; ``live`` is the capture session
    # whose output may reach it (see _run_session).
    out_lock = threading.Lock()
    live = [None]

    def _say(line, owner):
        """Write a line a session produced -- only while it is live."""
        with out_lock:
            if live[0] != owner:
                return
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except Exception:
                pass

    def _control(line):
        """Write a control line (never raises)."""
        with out_lock:
            _write_marker(line)

    def _timing(stage, seconds):
        """Report how long a stage took: traced with MONOLITH_VOICE_DEBUG,
        and, kept alive by Monolith, sent to it for its voice log."""
        _vdbg("worker: %s took %.3f s" % (stage, seconds))
        if a.control:
            _control(_TIMING_MARKER + "%s %.3f" % (stage, seconds))

    commands = None
    if a.control:
        try:
            sys.stdin.reconfigure(encoding="utf-8")
        except Exception:
            pass
        commands = _WorkerCommands(sys.stdin)
    started = time.time()
    # Make the pip-installed CUDA runtime DLLs (cuBLAS / cuDNN / cudart)
    # loadable by CTranslate2 BEFORE it is imported, so GPU dictation
    # self-configures on every launch instead of needing a manual step. No-op
    # off Windows or without the nvidia wheels -- a CPU-only machine is
    # untouched.
    _add_cuda_dll_dirs()

    import numpy as np
    import sounddevice as sd  # type: ignore[import-untyped]
    from faster_whisper import WhisperModel  # type: ignore[import-not-found, import-untyped]
    _timing("imports", time.time() - started)

    started = time.time()
    model_name = _cached_model_ref(a.model)
    _timing("cache_lookup", time.time() - started)
    device = a.device
    compute = a.compute_type
    beam = a.beam_size
    language = a.language or None
    # Streaming config (WP: streaming dictation). Enabled by --stream or the
    # MONOLITH_WHISPER_STREAM env; OFF by default so the whole-utterance path
    # below is unchanged. Beams default to 5 (accuracy-first); the cadence is
    # how much NEW audio triggers a re-transcribe of the rolling buffer.
    def _envi(name, default):
        try:
            return int(os.environ.get(name, default))
        except (TypeError, ValueError):
            return default

    def _envf2(name, default):
        try:
            return float(os.environ.get(name, default))
        except (TypeError, ValueError):
            return default

    stream_enabled = bool(a.stream) or _stream_enabled(os.environ.get("MONOLITH_WHISPER_STREAM", ""))
    interim_beam = _envi("MONOLITH_WHISPER_INTERIM_BEAM", a.interim_beam)
    final_beam = _envi("MONOLITH_WHISPER_FINAL_BEAM", a.final_beam)
    interim_interval = _envf2("MONOLITH_WHISPER_INTERIM_INTERVAL",
                              a.interim_interval)

    _vdbg("worker: loading faster-whisper model=%s device=%s compute=%s "
          "(first run downloads the model)..." % (model_name, device, compute))
    started = time.time()
    model, device, compute = _load_model_with_fallbacks(
        WhisperModel, np, model_name, device, compute)
    _timing("model_load", time.time() - started)
    if model is None:
        _control(_ERROR_MARKER + "the speech model could not be loaded")
        return
    model_lock = threading.Lock()
    if commands is not None:
        _control(_READY_MARKER)
    _vdbg("worker: model loaded (device=%s compute=%s); opening microphone"
          % (device, compute))

    SR = 16000
    # Energy-VAD parameters (tunable via env; see module docstring).
    #   START   = how loud a frame must be to count as speech.  LOWER = more
    #             sensitive (catches quieter words) but more noise-prone.
    #   SILENCE = how long a pause ENDS an utterance.  HIGHER keeps a whole
    #             sentence together through natural mid-sentence pauses, which
    #             Whisper transcribes far more accurately than short scraps.
    #   PREROLL = audio kept from JUST BEFORE speech is detected and prepended,
    #             so the first syllable of a phrase isn't clipped (a clipped
    #             onset is a dropped or misread word).
    def _envf(name, default):
        try:
            return float(os.environ.get(name, str(default)))
        except ValueError:
            return default
    start_thr = _envf("MONOLITH_VAD_START", VAD_START_DEFAULT)
    end_sil = _envf("MONOLITH_VAD_SILENCE", VAD_SILENCE_DEFAULT)
    preroll_s = _envf("MONOLITH_VAD_PREROLL", VAD_PREROLL_DEFAULT)
    min_voiced = 0.15           # require this much ACTUAL speech to transcribe
    max_utt = 25.0             # force-cut a very long utterance (s)

    # Decide capture rate: prefer native 16 kHz; else capture at the device
    # default and resample each block to 16 kHz (Whisper expects 16 kHz mono).
    need_rs = False
    cap_sr = SR
    try:
        sd.check_input_settings(channels=1, samplerate=SR, dtype="float32")
    except Exception:
        need_rs = True
        try:
            cap_sr = int(sd.query_devices(kind="input")["default_samplerate"])
        except Exception:
            cap_sr = 48000
    frame = max(1, int(cap_sr * 0.03))      # ~30 ms capture frames

    def _resample(x):
        if not need_rs or cap_sr == SR or x.size == 0:
            return x.astype(np.float32)
        n_dst = int(round(x.size * SR / cap_sr))
        if n_dst <= 0:
            return x[:0].astype(np.float32)
        xp = np.linspace(0.0, 1.0, num=x.size, endpoint=False)
        xq = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
        return np.interp(xq, xp, x).astype(np.float32)

    from collections import deque
    dt = frame / float(cap_sr)

    def _new_preroll():
        return deque(maxlen=max(1, int(round(preroll_s / dt))))

    def _flush(frames, voiced_s, owner):
        # Only transcribe if there was enough ACTUAL speech -- this rejects
        # stray blips and stretches of near-silence (on which Whisper tends to
        # hallucinate phantom phrases like "Thank you.").
        if not frames or voiced_s < min_voiced:
            return
        audio = np.concatenate(frames).astype(np.float32)
        started = time.time()
        try:
            with model_lock:
                segments, _info = model.transcribe(
                    audio, beam_size=beam, language=language,
                    vad_filter=False)
            text = "".join(seg.text for seg in segments).strip()
        except Exception as ex:
            _vdbg("worker: transcribe error %r" % ex)
            raise RuntimeError("speech transcription failed") from ex
        _timing("transcribe", time.time() - started)
        if text:
            _vdbg("worker: transcribed %r" % text)
            _say(text, owner)

    def _process_streaming(blocks, owner):
        """Gated streaming dictation path (WP: streaming), on its own thread:
        consumes the capture's ``(samples, rms)`` blocks from ``blocks`` (None
        ends the session) and runs the SAME energy-VAD endpointing as the
        whole-utterance path below, but while speech is in progress it
        re-transcribes the rolling buffer on a cadence, drives the
        LocalAgreement committer via StreamingSession, and emits the
        newly-committed words and the current provisional tail on their own
        stdout channels. The 1.4s-silence and max_utt endpoints run the
        authoritative final pass. A block that arrives once its session is no
        longer live is dropped, not transcribed."""
        from monolith_core.streaming_session import StreamingSession
        preroll = _new_preroll()

        def _mk_transcribe(beam):
            def _fn(audio):
                started = time.time()
                with model_lock:
                    segs, _info = model.transcribe(
                        audio, beam_size=beam, language=language,
                        vad_filter=False, word_timestamps=True)
                out = []
                for s in segs:
                    for w in (getattr(s, "words", None) or []):
                        out.append((w.word, w.start, w.end))
                _timing("transcribe", time.time() - started)
                return out
            return _fn

        def _emit(marker, words):
            if not words:
                return
            _say(marker + "".join(words), owner)

        session = StreamingSession(
            _mk_transcribe(interim_beam), _mk_transcribe(final_beam),
            sample_rate=SR, interim_interval_s=interim_interval)
        s_in_speech = False
        s_silence = 0.0
        s_speech_len = 0.0
        s_voiced = 0.0

        def _finish():
            if s_voiced >= min_voiced:
                fem = session.finalize()
                _emit(_COMMIT_MARKER, fem.committed)
            session.reset()
            _say(_END_MARKER, owner)

        while True:
            item = blocks.get()
            if item is None:
                return
            if live[0] != owner:
                continue
            x, rms = item
            rx = _resample(x)
            preroll.append(rx)
            if rms >= start_thr:
                if not s_in_speech:
                    s_in_speech = True
                    for _pf in list(preroll):
                        session.add_audio(_pf)
                    s_speech_len = len(preroll) * dt
                    s_voiced = dt
                    s_silence = 0.0
                    _say(_BEGIN_MARKER, owner)
                else:
                    session.add_audio(rx)
                    s_speech_len += dt
                    s_voiced += dt
                    s_silence = 0.0
                em = session.maybe_interim()
                if em is not None:
                    _emit(_COMMIT_MARKER, em.committed)
                    _emit(_PARTIAL_MARKER, em.provisional)
                if s_speech_len >= max_utt:
                    _finish()
                    s_in_speech = False
                    s_speech_len = 0.0
                    s_voiced = 0.0
                    s_silence = 0.0
            elif s_in_speech:
                session.add_audio(rx)
                s_silence += dt
                if s_silence >= end_sil:
                    _finish()
                    s_in_speech = False
                    s_speech_len = 0.0
                    s_voiced = 0.0
                    s_silence = 0.0

    def _process_utterance(blocks, owner):
        """The whole-utterance path, on its own thread: energy-VAD
        endpointing over the capture's ``(samples, rms)`` blocks from
        ``blocks`` (None ends the session), each utterance transcribed when a
        pause ends it; its own speech state per session. A block that arrives
        once its session is no longer live is dropped, not transcribed."""
        preroll = _new_preroll()
        buf = []
        in_speech = False
        silence_run = 0.0
        speech_len = 0.0
        voiced = 0.0
        _debug = bool(os.environ.get("MONOLITH_VOICE_DEBUG"))
        _last_lvl = 0.0
        while True:
            item = blocks.get()
            if item is None:
                return
            if live[0] != owner:
                continue
            x, rms = item
            if _debug:
                now = time.time()
                if now - _last_lvl > 1.0:
                    _vdbg("worker: mic rms=%.4f (%s)"
                          % (rms, "speech" if rms >= start_thr else "quiet"))
                    _last_lvl = now
            rx = _resample(x)
            preroll.append(rx)               # always track the most recent audio
            if rms >= start_thr:
                if not in_speech:
                    # Begin an utterance, SEEDING it with the pre-roll so the
                    # onset of the first word (which dips under the threshold
                    # for an instant) is captured instead of clipped.
                    in_speech = True
                    buf = list(preroll)
                    speech_len = len(buf) * dt
                    voiced = dt
                    silence_run = 0.0
                else:
                    buf.append(rx)
                    speech_len += dt
                    voiced += dt
                    silence_run = 0.0
                if speech_len >= max_utt:
                    _flush(buf, voiced, owner)
                    in_speech = False
                    buf = []
                    speech_len = 0.0
                    voiced = 0.0
                    silence_run = 0.0
            elif in_speech:
                buf.append(rx)               # keep trailing audio through pauses
                silence_run += dt
                if silence_run >= end_sil:
                    _flush(buf, voiced, owner)
                    in_speech = False
                    buf = []
                    speech_len = 0.0
                    voiced = 0.0
                    silence_run = 0.0

    def _capture(should_stop, on_open, blocks):
        """The microphone, on the calling thread: open it, then until
        ``should_stop()`` read each ~30 ms block, emit the level, and hand the
        block to the session's processor through ``blocks`` -- never waiting
        on transcription, which runs on the processor's own thread. The
        stream is closed on the way out."""
        started = time.time()
        with sd.InputStream(channels=1, samplerate=cap_sr, dtype="float32",
                            blocksize=frame) as audio_in:
            _timing("microphone_open", time.time() - started)
            _vdbg("worker: LISTENING (%scapture=%d Hz%s)"
                  % ("streaming, " if stream_enabled else "", cap_sr,
                     " ->16k resample" if need_rs else ""))
            owner = on_open()
            _last_emit = 0.0
            while not should_stop():
                block, _of = audio_in.read(frame)
                x = block.reshape(-1)
                rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
                # Emit the mic level as a throttled (~20 Hz) control line on
                # stdout, the SAME channel the transcribed phrases use: the
                # parent's reader separates it by its marker, so it drives the
                # voice-reactive wave without ever being queued or typed.
                _now = time.time()
                if _now - _last_emit >= 0.05:
                    _last_emit = _now
                    _say("%s%.6f" % (_LEVEL_MARKER, rms), owner)
                blocks.put_audio((x, rms))

    process = _process_streaming if stream_enabled else _process_utterance

    def _run_session(owner, should_stop, announce):
        """One capture session: its processor thread, then the microphone on
        this thread until ``should_stop()``. The session is live from the
        moment the stream is open (LIS written then, under the output lock,
        when ``announce``) until it closes; its processor is then ended, and
        anything it still produces reaches no one."""
        max_blocks = max(
            16, int(math.ceil((max_utt + end_sil + preroll_s) / dt)) + 4)
        blocks = _AudioBlockQueue(max_blocks)
        processor_failed = threading.Event()
        processor_errors = queue.Queue(maxsize=1)

        def _process_owned():
            try:
                process(blocks, owner)
            except BaseException as exc:
                try:
                    processor_errors.put_nowait(exc)
                except queue.Full:
                    pass
                processor_failed.set()

        processor = threading.Thread(
            target=_process_owned, name="voice-transcribe", daemon=True)
        processor.start()

        def _opened():
            with out_lock:
                live[0] = owner
                if announce:
                    _write_marker(_LISTEN_MARKER + owner)
            return owner
        try:
            _capture(
                lambda: should_stop() or processor_failed.is_set(),
                _opened, blocks)
        finally:
            with out_lock:
                live[0] = None
            blocks.close()
            processor.join(timeout=5.0)
        if processor.is_alive():
            raise _VoiceSessionFatal(
                "the transcription worker did not stop; restarting voice")
        try:
            failure = processor_errors.get_nowait()
        except queue.Empty:
            failure = None
        if failure is not None:
            raise RuntimeError("voice processing failed") from failure

    if commands is None:
        # Run from the console: listen until the process is ended.
        _run_session("console", lambda: False, False)
        return
    # Kept alive by Monolith: each "start n" opens the microphone until a
    # later "stop" or "quit", reporting LIS n / IDL n; "quit" (or the end of
    # the parent's pipe) ends the worker.
    while True:
        seq, verb, session = commands.next()
        if verb == "quit":
            return
        if verb != "start":
            continue
        try:
            _run_session(session, lambda: commands.last_stop > seq, True)
        except _VoiceSessionFatal as ex:
            _control(_ERROR_MARKER + str(ex))
            return
        except Exception as ex:
            _control(_ERROR_MARKER +
                     "the microphone could not be used (%s)" % ex)
        _control(_IDLE_MARKER + session)


__all__ = (
    "SpeechEngine", "_ProcessEngine", "WhisperEngine", "NullEngine",
    "VoiceLog", "make_engine",
)


if __name__ == "__main__":
    # This module is launched BY FILE PATH as the transcription worker child
    # (see WhisperEngine._build_command: `python .../monolith_core/voice_engine.py
    # --asr-worker ...`). When Python runs a file directly, sys.path[0] is the
    # file's OWN directory (monolith_core/), not the project root -- so an
    # absolute `import monolith_core.streaming_session` from inside the worker
    # cannot resolve and the child dies on startup. Put the project root (the
    # parent of this monolith_core/ directory) on sys.path so the package, and
    # its relative imports, resolve. This block only runs in the child; when the
    # module is imported normally by the app, sys.path is already correct and
    # none of this executes.
    _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _root not in sys.path:
        sys.path.insert(0, _root)
    if len(sys.argv) > 1 and sys.argv[1] == "--asr-worker":
        try:
            _asr_worker(sys.argv[2:])
        except KeyboardInterrupt:
            pass
        except Exception as ex:
            import traceback
            traceback.print_exc(file=sys.stderr)
            _write_marker(_ERROR_MARKER + "the voice worker failed (%s)" % ex)
