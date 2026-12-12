#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
voice_controller.py -- THE DISPATCH STAGE (main-thread glue)  [Qt port]
================================================================================

Owns the voice pipeline's main-thread side:

    - a bounded result queue the SpeechEngine (worker thread) feeds with the
      transcribed text of each spoken utterance,
    - the SpeechEngine itself (a child-process dictation backend, or a
      NullEngine fallback when its dependencies are absent),
    - a QTimer(~16ms) poll that DRAINS the queue and, for each utterance,
      TYPES the transcribed text into the document through the existing
      CommandRegistry's INSERT_CHAR command (a tiny set of spoken control
      phrases such as "new line" map to commands instead),
    - start/stop/toggle lifecycle + user-facing status.

This is the piece that replaces the directive's "60 FPS frame loop / poll before
render_frame()" with the architecture this app actually uses: a lightweight
QTimer that only triggers the normal dirty-rect repaint WHEN input arrives.
Nothing here runs on the worker thread; the queue is the boundary.

CONSTITUTIONAL ROLE
-------------------
- COMMAND PATTERN / INPUT AGNOSTICISM: transcribed text is typed through the
  SAME CommandRegistry (INSERT_CHAR) the keyboard and ribbon use.  Voice invents
  no new actions; it reuses the registry.
- §4 PERFORMANCE: the poll is O(1) when the queue is empty (just reschedule);
  input only fires the existing dirty-rect repaint, never a full 60 FPS redraw.
- DECOUPLING: depends only on the registry's public `dispatch` and the engine
  factory.  It imports the concrete ToggleVoice command lazily to avoid an
  import cycle with the command module (which imports the Qt widgets).

NO-ERROR CONTRACT
-----------------
If the engine is unavailable, start() reports the reason via the status line and
returns False -- no thread, no poll, no crash.  Dispatch errors are swallowed by
the registry; poll/scheduling errors degrade to "not listening".

PORT NOTE
---------
This is the Qt counterpart of the constitution `voice_controller.py`.  The
dispatch logic, the spoken control-phrase table, the dictation typing path, and
the start/stop/toggle lifecycle are reproduced verbatim.  The ONLY adaptations
are the main-thread poll (Tk `root.after` -> a single-shot `QTimer`) and the
import paths (`monolith_core.voice_engine` for the engine factory and
`monolith_qt.commands` for the ToggleVoice command).
================================================================================
"""

import os
import queue

from PySide6.QtCore import QTimer

from monolith_core.voice_engine import make_engine


# Opt-in tracing for the voice pipeline.  Set MONOLITH_VOICE_DEBUG=1 before
# launching Monolith (from a terminal) to print, on stderr, exactly what the
# poll loop hears (each transcribed utterance) and whether it was typed or
# mapped to a control command -- so a "Listening but nothing happens" report can
# be pinned to a specific stage.
_VOICE_DEBUG = bool(os.environ.get("MONOLITH_VOICE_DEBUG"))


def _dbg(msg):
    if _VOICE_DEBUG:
        import sys
        print("[voice] " + msg, file=sys.stderr, flush=True)


class VoiceController:
    """Main-thread coordinator for voice input.  Construct once, hand it the
    registry (and a `parent` QObject the poll timer is owned by), then
    `toggle()` from the ribbon button."""

    def __init__(self, registry, status_setter=None, model_dir=None,
                 poll_ms=16, queue_size=8, engine=None, on_state_change=None,
                 parent=None, edit_barrier=None):
        self._registry = registry
        self._status = status_setter or (lambda _m: None)
        self._poll_ms = int(poll_ms)
        self._on_state_change = on_state_change
        # M-01 (2026-09-07 audit): monolith_qt.edit_barrier.EditBarrier,
        # shared with PageView (via attach_edit_barrier) and FormatPainter.
        # None (unwired -- e.g. a standalone test) is a fully safe default:
        # _poll below simply never defers, exactly the pre-fix behavior.
        self._edit_barrier = edit_barrier

        self._queue = queue.Queue(maxsize=int(queue_size))
        # Engine injected (tests) or chosen by the factory (production).  The
        # dictation backend transcribes free speech, so no keyword vocabulary
        # is passed.
        self._engine = (engine if engine is not None
                        else make_engine(self._queue, model_dir=model_dir))

        self._running = False
        # The state last announced on the status line / to the ribbon.
        self._announced = "off"
        self._last_dropped = 0

        # Level callback (voice-reactive wave): fed the latest mic RMS from the
        # GUI-thread poll while listening.  None until the ribbon registers one.
        self._on_level = None

        # Single-shot poll timer, re-armed each cycle -- the Qt equivalent of
        # the constitution's root.after re-scheduling.  Owned by `parent` so
        # its lifetime is tied to the window.
        self._timer = QTimer(parent)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._poll)

        # Register a TOGGLE_VOICE command so voice can also be toggled through
        # the registry (keyboard / spoken command parity).  Best-effort and
        # lazy: commands.py imports the Qt widgets, so a failure here (e.g.
        # headless) just means the ribbon button drives toggle() directly
        # instead.
        self._register_toggle_command()

    def _register_toggle_command(self):
        try:
            from monolith_qt.commands import ToggleVoiceCommand
            self._registry.register("TOGGLE_VOICE",
                                    ToggleVoiceCommand(self, self._status))
        except Exception:
            pass

    # -- state (safe from the main thread / ribbon) -------------------------

    @property
    def available(self):
        return bool(getattr(self._engine, "available", False))

    @property
    def unavailable_reason(self):
        return getattr(self._engine, "unavailable_reason", "") or ""

    def is_listening(self):
        return self._running

    def set_state_callback(self, cb):
        """Register a callback(listening: bool) the ribbon uses to keep the
        button's appearance in sync, including when voice stops itself."""
        self._on_state_change = cb

    def set_level_callback(self, cb):
        """Register a callback(level: float) fed the latest microphone RMS while
        listening.  It is invoked from the GUI-thread poll (never the reader
        thread), so a Qt widget may be updated directly from it.  The value is
        the engine's physical measurement; any display gain is the caller's."""
        self._on_level = cb

    # -- lifecycle -----------------------------------------------------------

    def _drain_queue(self):
        """Discard every phrase currently waiting in the result queue.

        A phrase already produced by the worker thread and sitting in the
        queue when a session boundary is crossed cannot belong to whichever
        session is about to run next -- draining unconditionally needs no
        change to the worker thread in voice_engine.py and is exact, unlike
        tagging results with a session generation the producer would have to
        stamp (finding P2-H5, 2026-09-02 audit: a phrase queued before Stop
        was previously replayed after the next Start)."""
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def start(self):
        if self._running:
            return True
        if not self.available:
            self._status("Voice unavailable — " +
                         (self.unavailable_reason or "no engine"))
            return False
        # Drain any phrase left over from a prior session BEFORE the engine
        # (re)starts, so nothing already queued can be mistaken for freshly
        # dictated text once polling resumes (finding P2-H5, 2026-09-02
        # audit).  This closes the race stop()'s own drain below cannot: the
        # worker thread may push one more phrase in the gap between
        # `_running = False` and the OS-level recogniser actually halting,
        # after that drain has already run.  Draining again here, strictly
        # before `self._engine.start()` is called, is airtight -- whatever is
        # in the queue at this instant was necessarily produced by a session
        # that is not this one, because this one has not started yet.
        self._drain_queue()
        if not self._engine.start():
            self._status("Voice failed to start")
            return False
        self._running = True
        self._last_dropped = getattr(self._engine, "dropped", 0)
        self._announced = None
        _dbg("engine started; poll loop scheduled every %dms" % self._poll_ms)
        self._schedule()
        self._announce()
        return True

    def stop(self):
        was = self._running
        self._running = False
        try:
            self._timer.stop()
        except Exception:
            pass
        try:
            self._engine.stop()
        except Exception:
            pass
        # P4-M-02 (audit fix): finalize any utterance still open exactly the
        # way a normal streamed "end" record already does via _apply_one.
        # DictationEndCommand is the one idempotent finalizer that discards a
        # lingering provisional tail and clears in_utterance/checkpoint_taken;
        # without this, manual Stop mid-utterance left that provisional text
        # in the document -- indistinguishable from committed text -- with
        # dictation state stuck open. A no-op when no utterance is active.
        self._dispatch("DICTATION_END")
        # Discard any phrase the worker already queued but the poll loop had
        # not yet consumed, so it cannot survive to be replayed by a later
        # Start (finding P2-H5, 2026-09-02 audit).  start() drains again
        # before the engine restarts as the airtight close of the residual
        # race this call alone cannot cover.
        self._drain_queue()
        if was:
            self._status("Voice off")
        self._announced = "off"
        self._notify()
        return False

    def warm_up(self):
        """Have the backend load ahead of the first Start -- the voice
        worker loads its model with the microphone closed -- so Start only
        opens the microphone. Nothing is heard or typed until Start. Never
        waits; does nothing when voice is unavailable."""
        if not self.available:
            return
        prepare = getattr(self._engine, "prepare", None)
        if prepare is not None:
            try:
                prepare()
            except Exception:
                pass

    def shutdown(self):
        """Window close: stop listening and end the backend for good.

        Unexpected backend failures propagate to the window's bounded
        diagnostics boundary; they are not converted into apparent success.
        """
        self.stop()
        shutdown = getattr(self._engine, "shutdown", None)
        if shutdown is not None:
            shutdown()

    def shutdown_complete(self):
        complete = getattr(self._engine, "shutdown_complete", None)
        if callable(complete):
            return bool(complete())
        return not bool(self._engine.is_listening())

    # The status line for each state the backend reports while on.
    _STATE_TEXT = {"loading": "Loading voice model…",
                   "opening": "Opening microphone…",
                   "listening": "Listening…"}

    def state(self):
        """The voice state, for display: ``"off"``, ``"loading"`` (the
        backend is loading its model), ``"opening"`` (opening the microphone)
        or ``"listening"`` (the microphone is open)."""
        if not self._running:
            return "off"
        return getattr(self._engine, "state", "listening") or "listening"

    def _announce(self):
        """Put the current state on the status line and the ribbon, once per
        change."""
        state = self.state()
        if state == self._announced:
            return
        self._announced = state
        self._note("state: %s" % state)
        text = self._STATE_TEXT.get(state)
        if text:
            self._status(text)
        self._notify()

    def toggle(self):
        """Flip listening on/off.  Returns the new listening state (bool).
        A click turns voice off only while the microphone is actually on: a
        click while the model loads or the microphone opens keeps it armed,
        so the microphone opens the moment it is ready and no click is ever
        taken as off."""
        before = self.state()
        if self._running:
            if before in ("loading", "opening"):
                self._note("click while %s: kept on" % before)
                return True
            self.stop()
        else:
            self.start()
        self._note("click: %s -> %s" % (before, self.state()))
        return self._running

    def _note(self, event):
        note = getattr(self._engine, "note", None)
        if note is not None:
            try:
                note(event)
            except Exception:
                pass

    # -- poll (main thread) --------------------------------------------------

    def _schedule(self):
        try:
            self._timer.start(self._poll_ms)
        except Exception:
            pass

    def _schedule_now(self):
        """Re-arm the poll on the very next event-loop iteration (0 ms).

        WP-V2 uses this to continue draining a backlog one utterance at a time
        while still yielding control between utterances: a 0 ms single-shot
        QTimer fires after the current slot returns, so the event loop gets its
        turn (repaint, input) before the next utterance is applied.  This is
        what lets a burst drain across frames instead of blocking in one go."""
        try:
            self._timer.start(0)
        except Exception:
            pass

    def _poll(self):
        if not self._running:
            return
        # If the worker ended on its own (e.g. the audio device vanished),
        # reflect that rather than polling a dead engine forever.
        if not self._engine.is_listening():
            self._running = False
            # P4-M-02 (audit fix): the worker can legitimately die
            # mid-utterance (an interim/final transcriber exception
            # propagates straight out of StreamingSession.maybe_interim /
            # finalize and crashes the child process -- a supported recovery
            # boundary, not a theoretical one), so this detected-termination
            # path needs the same finalizer manual Stop and a normal "end"
            # record already get.
            self._dispatch("DICTATION_END")
            reason = getattr(self._engine, "last_error", "") or ""
            self._status("Voice stopped — " + reason if reason
                         else "Voice stopped")
            self._announced = "off"
            _dbg("worker is no longer listening -> stopping (it exited/crashed)")
            self._notify()
            return
        # M-01 (2026-09-07 audit): a pagination pass may be mid-restructure
        # during one of its own yields (see monolith_qt.edit_barrier's
        # module docstring for the exact hazard) -- defer this tick's write
        # rather than risk _apply_one mutating the document while
        # PageView._auto_paginate is partway through splitting/merging
        # pages. The queued phrase is left untouched (get_nowait() is never
        # reached), so nothing is lost or reordered, only delayed until the
        # barrier releases; the normal idle cadence below retries it.
        self._announce()
        barrier = self._edit_barrier
        if barrier is not None and barrier.is_held():
            self._schedule()
            return
        handled = self._drain_one()
        # Forward the latest microphone level to the level callback, if any.  It
        # is read here on the GUI thread from the engine's atomic latest_level
        # and delivered on the GUI thread, so the voice-reactive wave is driven
        # without the reader thread ever touching a widget.  Guarded so a
        # callback fault never disturbs the dictation poll.
        cb = self._on_level
        if cb is not None:
            try:
                cb(float(getattr(self._engine, "latest_level", 0.0) or 0.0))
            except Exception:
                pass
        # Surface engine-side overflow (real-time backpressure) once per rise.
        d = getattr(self._engine, "dropped", 0)
        if d > self._last_dropped:
            self._last_dropped = d
            self._status("Listening… (dropping stale audio to keep up)")
        # WP-V2 time-slice: apply at most ONE utterance per poll tick.  If this
        # tick consumed one, a backlog may remain, so re-arm on the next event
        # loop iteration (0 ms) -- the queue drains one utterance per frame with
        # the loop breathing between each, instead of emptying the whole backlog
        # in a single blocking burst.  When the queue was already empty this
        # tick, fall back to the normal idle poll cadence.  Deciding on "did I
        # consume an item" rather than peeking queue.empty() avoids the
        # documented Queue.empty() race at the cost of exactly one extra 0 ms
        # tick after a backlog clears.
        if handled:
            self._schedule_now()
        else:
            self._schedule()

    # Whole-utterance spoken EDITING commands.  The engine now does dictation
    # (free speech -> text), so by default every transcribed utterance is TYPED
    # into the document verbatim.  A tiny set of control phrases is the
    # exception -- these are things you'd say to format, not words you'd want
    # literally on the page.  Matching is on the normalised utterance (lower
    # case, trailing punctuation stripped); anything else is typed.
    _EDIT_COMMANDS = {
        "new line": "RETURN",
        "new paragraph": "RETURN",
        "undo that": "UNDO",
        "scratch that": "UNDO",
    }

    def _apply_one(self, event):
        """Apply ONE dequeued worker event. The queue now carries structured
        tuples (see voice_engine._parse_worker_line):

          ("phrase", text)  -- whole-utterance (streaming OFF): control-phrase
                               table, else type it. UNCHANGED from before.
          ("begin",)        -- streaming: open the utterance's single undo step
          ("commit", text)  -- streaming: append the newly-committed words
          ("partial", text) -- streaming: revisable tail; NOT shown yet (the
                               live preview is the next stage), so discarded
          ("end",)          -- streaming: close the utterance

        Returns True when a non-empty event was handled. Streaming text is routed
        straight to the DICTATION_* commands (kept decoupled: dispatch only), so
        this controller still never touches the document directly. NOTE: spoken
        control phrases ('scratch that') are intercepted only on the ("phrase")
        path; in streaming mode they are dictated as literal text -- a known
        streaming-mode limitation, not a regression of the non-streaming path."""
        if not event:
            return False
        kind = event[0]
        if kind == "phrase":
            text = (event[1] or "").strip()
            if not text:
                return False
            key = " ".join(text.lower().strip(" .,!?;:").split())
            cmd = self._EDIT_COMMANDS.get(key)
            if cmd is not None:
                _dbg("heard %r -> edit command %s" % (text, cmd))
                self._dispatch(cmd)
                return True
            _dbg("heard %r -> typing %d chars" % (text, len(text)))
            self._type_text(text)
            return True
        if kind == "begin":
            self._dispatch("DICTATION_BEGIN")
            return True
        if kind == "commit":
            self._dispatch("DICTATION_COMMIT", text=event[1])
            return True
        if kind == "partial":
            self._dispatch("DICTATION_PARTIAL", text=event[1])
            return True
        if kind == "end":
            self._dispatch("DICTATION_END")
            return True
        return False

    def _dispatch(self, name, **kwargs):
        """Guarded registry dispatch -- a command fault never disturbs the poll
        loop, mirroring the existing spoken-command dispatch discipline."""
        try:
            self._registry.dispatch(name, **kwargs)
        except Exception as ex:
            _dbg("dispatch %s RAISED %r" % (name, ex))

    def _drain(self):
        """Pop every queued utterance and apply it: type the transcribed text
        into the document (the dictation path), or, for a recognised control
        phrase, dispatch that command instead.  Returns the number of utterances
        handled (for tests / diagnostics)."""
        n = 0
        while True:
            try:
                phrase = self._queue.get_nowait()
            except queue.Empty:
                break
            if self._apply_one(phrase):
                n += 1
        return n

    def _drain_one(self):
        """Pop and apply AT MOST ONE queued utterance (WP-V2 time-slice unit).

        Returns True if a queue item was consumed this call (even a blank one,
        so the caller keeps draining until the queue is genuinely empty), and
        False when the queue was already empty.  `_poll` uses that boolean to
        choose between an immediate 0 ms re-arm (backlog may remain) and the
        normal idle cadence.  Bounding the drain to one utterance per tick keeps
        a large backlog from blocking the GUI in a single burst: the utterances
        are applied across frames while the event loop keeps breathing, and text
        and order are preserved because the queue is FIFO and each utterance is
        applied through the same `_apply_one` path as the drain-everything case."""
        try:
            phrase = self._queue.get_nowait()
        except queue.Empty:
            return False
        self._apply_one(phrase)
        return True

    def _type_text(self, text):
        """Type `text` into the document through the SAME INSERT_CHAR command the
        keyboard uses (input agnosticism), as ONE batched insertion followed by a
        trailing space so consecutive utterances don't run together.

        The whole phrase (plus its trailing space) is dispatched in a SINGLE
        INSERT_CHAR.  The command's document.insert_char accepts a multi-character
        string: it stamps every character with the live pen state and splices the
        run as ONE undo step with ONE observer notification, then repaints ONCE.
        So a dictated phrase is byte-identical in the document to the same phrase
        typed by hand -- same glyphs, same per-glyph attributes, same trailing
        space -- while the page reflows and repaints ONCE per utterance instead of
        once per character.

        This is WP-V1: the previous per-character dispatch turned one phrase into
        N synchronous reflow/repaint cycles (the dictation lag); routing the
        phrase through insert_char's existing batch path collapses them to one.
        A recognised control phrase never reaches here (see _drain), and the
        keyboard insert path is untouched."""
        try:
            self._registry.dispatch("INSERT_CHAR", char=text + " ")
        except Exception as ex:
            _dbg("INSERT_CHAR %r RAISED %r" % (text, ex))

    def _notify(self):
        if self._on_state_change is not None:
            try:
                self._on_state_change(self._running)
            except Exception:
                pass


__all__ = ("VoiceController",)
