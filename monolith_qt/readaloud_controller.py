"""
monolith_qt.readaloud_controller -- the speaker half of read-aloud.

This is the ONLY place QTextToSpeech is touched. The decision of WHAT to speak
lives in monolith_core.readaloud, which is Qt-free and headless-testable; this
module owns the audio device, walks the utterance list, and maps the engine's
word-boundary progress back onto glyph ranges for the canvas highlight.

Shape mirrors monolith_qt.voice_controller deliberately -- available(),
unavailable_reason(), a registry-registered toggle, and a
Null fallback that reports unavailability instead of raising. Anyone who has
read the dictation controller can read this one.

WHY WORD-BOUNDARY DRIVEN
------------------------
QTextToSpeech emits sayingWord(word, id, start, length) as it speaks. Driving
the highlight from that signal is the only approach that stays correct when the
rate changes mid-sentence; a timer-estimated highlight drifts further out of
step the longer it runs, which is precisely when someone proofreading by ear
would notice.

ENGINE CHOICE
-------------
Measured on the target machine rather than assumed: winrt exposes 3 voices,
sapi exposes 2, and winrt's set is a strict superset. winrt is therefore
preferred, with sapi as an automatic fallback if winrt ever reports an error
state, and the platform default if neither is present. mock is Qt's test engine
and produces no audio -- it is excluded from selection and from the voice count
that decides whether to advise installing more voices.
"""

from monolith_core.readaloud import (
    DEFAULT_OPTIONS, segment_document, utterance_at,
    first_utterance_at_or_after, word_span,
)
from monolith_qt.exception_diagnostics import record_exception

# Engines in preference order, best first. mock is deliberately absent.
PREFERRED_ENGINES = ("winrt", "sapi")
# Qt's test engine. It enumerates voices that cannot speak, so it must never be
# selected and must never be counted when deciding whether the user should be
# told to install more voices.
MOCK_ENGINE = "mock"

# Speed presets, on Qt's -1.0..1.0 rate scale where 0.0 is the engine default.
# Ordered slowest to fastest so stepping is a simple index walk.
RATE_PRESETS = (-0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0)
RATE_LABELS = ("Slowest", "Slower", "Slow", "Normal",
               "Fast", "Faster", "Very fast", "Fastest")


def available_engines():
    """Real speech engines present, mock excluded. Empty when the module is
    absent entirely."""
    try:
        from PySide6.QtTextToSpeech import QTextToSpeech
    except Exception:
        return ()
    try:
        return tuple(e for e in QTextToSpeech.availableEngines()
                     if e != MOCK_ENGINE)
    except Exception:
        return ()


def choose_engine():
    """The engine to use, or "" when none is usable."""
    engines = available_engines()
    for name in PREFERRED_ENGINES:
        if name in engines:
            return name
    return engines[0] if engines else ""


def nearest_rate_index(rate):
    """The preset index closest to `rate`, so a hand-edited settings value
    still steps sensibly rather than resetting."""
    try:
        value = float(rate)
    except (TypeError, ValueError):
        value = 0.0
    best, best_gap = 0, None
    for index, preset in enumerate(RATE_PRESETS):
        gap = abs(preset - value)
        if best_gap is None or gap < best_gap:
            best, best_gap = index, gap
    return best


class NullReader:
    """The always-unavailable reader.

    Used when QtTextToSpeech is missing, when no real engine is installed, or
    when the engine reports an error. It answers every call safely and reports
    WHY it is unavailable, so the UI can disable the control with the reason
    shown rather than presenting a button that silently does nothing -- exactly
    what voice_engine.NullEngine does for dictation."""

    def __init__(self, reason="Text-to-speech is not available on this system"):
        self._reason = reason

    def available(self):
        return False

    def unavailable_reason(self):
        return self._reason

    def is_reading(self):
        return False

    def voices(self):
        return ()

    def locales(self):
        return ()

    def start(self, *args, **kwargs):
        return False

    def stop(self):
        return False

    def pause(self):
        return False

    def resume(self):
        return False

    def toggle(self, *args, **kwargs):
        return False

    def preview(self, text):
        return False

    def step_rate(self, delta):
        return False

    def rate_labels(self):
        return RATE_LABELS

    def rate_index(self):
        return nearest_rate_index(0.0)

    def apply_settings(self, settings):
        return False

    def settings_closed(self):
        return None

    def shutdown(self):
        return None


class ReadAloudController:
    """Owns the speech engine and walks the document's utterance list."""

    def __init__(self, document, page_view=None, registry=None,
                 status_setter=None, settings=None, parent=None):
        self._doc = document
        self._pv = page_view
        self._reg = registry
        self._status = status_setter or (lambda message: None)
        self._options = DEFAULT_OPTIONS
        self._utterances = ()
        self._position = 0
        self._paused = False
        self._reason = ""
        self._tts = None
        self._engine_generation = 0
        self._expected_utterance_id = None
        self._preview_utterance_id = None
        # M-10 (2026-09-07 audit): preview() used to unconditionally discard
        # an active read (clearing _utterances/_position/_paused and calling
        # tts.stop()) despite its own docstring's claim of separation. These
        # three flags are what actually make that separation real -- see
        # preview()'s and _on_state's own docstrings for the exact state
        # machine, which was verified against QTextToSpeech's real,
        # synchronous stateChanged emission timing (empirically confirmed:
        # both say() and stop() fire stateChanged from INSIDE the call
        # itself, same thread, before the call returns -- not assumed from
        # documentation).
        # _preview_guard: True for exactly the one synchronous Ready that
        # preview()'s own tts.stop() fires when interrupting a real
        # in-progress read, so _on_state does not mistake that interruption
        # for the read's current utterance finishing normally.
        self._preview_guard = False
        # _preview_active: True from the moment preview()'s sample is
        # spoken until ITS OWN completion Ready arrives -- the signal that
        # a real advance-the-read Ready has finally arrived, versus one
        # still belonging to the preview.
        self._preview_active = False
        # _resume_after_preview: True iff a real read was actively playing
        # (not merely present-but-paused) at the moment preview() was
        # called -- decides whether _on_state re-speaks the interrupted
        # utterance once the preview finishes, or leaves things as the user
        # had them (nothing playing, or deliberately paused).
        self._resume_after_preview = False
        # Kept for the LAZY QTextToSpeech construction below.
        self._parent = parent
        self._closed = False
        self._failed = False
        # The last selection to apply; applied to the engine when it is built.
        self._pending_settings = settings
        self._rate_index = nearest_rate_index(
            getattr(settings, "readaloud_rate", 0.0) if settings else 0.0)

        # The engine NAME is resolved construction-free (choose_engine reads
        # QTextToSpeech.availableEngines(), a class method -- no instance). The
        # QTextToSpeech INSTANCE (the SAPI/winrt initialisation) is NOT built
        # here: _ensure_tts builds it on the first read or settings-dialog use,
        # connects its signals, and applies the cached selection; _teardown_tts
        # releases it when read-aloud goes idle. So no speech engine is
        # constructed at startup, and availability is answered from the engine
        # name rather than a resident instance.
        self._engine_name = choose_engine()
        if not self._engine_name:
            self._reason = ("No speech engine is installed. On Windows, add "
                            "voices under Settings > Time & language > "
                            "Speech.")
            return
        self._register_commands()

    # -- availability ------------------------------------------------------

    def available(self):
        """True when read-aloud can run, WITHOUT building the engine: an engine
        is installed (``choose_engine`` found one) and nothing has permanently
        failed or been closed. The ``QTextToSpeech`` instance is built lazily, so
        availability is answered from the construction-free engine probe rather
        than from a resident instance -- and ``make_reader`` therefore still
        returns a real reader iff an engine is installed, exactly as before."""
        return (bool(self._engine_name) and not self._failed
                and not self._closed)

    def unavailable_reason(self):
        return self._reason

    def is_reading(self):
        return bool(self._utterances) and not self._paused and self.available()

    # -- catalogue ---------------------------------------------------------

    def locales(self):
        """Every locale the engine exposes. This is where both languages and
        accents come from -- en_GB and en_US are distinct entries."""
        tts = self._ensure_tts()
        if not tts:
            return ()
        try:
            return tuple(tts.availableLocales())
        except Exception as exc:
            record_exception("readaloud", "list_locales", exc)
            return ()

    def voices(self, locale=None):
        """Voices for `locale`, or for the engine's current locale.

        availableVoices() only ever reports the CURRENT locale's voices, so
        asking for another locale means setting it, reading, and restoring --
        which this does, leaving the engine exactly as it found it."""
        tts = self._ensure_tts()
        if not tts:
            return ()
        try:
            if locale is None:
                return tuple(tts.availableVoices())
            previous = tts.locale()
            try:
                tts.setLocale(locale)
                return tuple(tts.availableVoices())
            finally:
                # A catalogue exception must never leave the engine on the
                # temporary locale (finding P2-L8, 2026-09-02 audit): this
                # restore now runs unconditionally once `previous` has been
                # captured, instead of sitting after the catalogue call where
                # an exception there skipped it entirely.
                tts.setLocale(previous)
        except Exception as exc:
            record_exception("readaloud", "list_voices", exc)
            return ()

    # -- selection ---------------------------------------------------------

    def apply_settings(self, settings):
        """Apply a saved selection to the engine.

        Locale and voice are matched BY NAME. A stored voice that no longer
        exists -- because a voice pack was removed -- falls back to the engine
        default and says so, rather than reading in whatever voice happens to
        occupy that index now.

        The selection is always remembered (``_pending_settings``) so a later
        ``_ensure_tts`` applies it even when the engine is dormant now -- a
        settings save from Preferences must not build the engine. When the engine
        is already resident the selection is also applied live, exactly as
        before."""
        if settings is None:
            return False
        self._pending_settings = settings
        self._rate_index = nearest_rate_index(
            getattr(settings, "readaloud_rate", 0.0))
        tts = self._tts
        if tts is None:
            return True
        applied = True
        wanted_locale = (getattr(settings, "readaloud_locale", "") or "").strip()
        wanted_voice = (getattr(settings, "readaloud_voice", "") or "").strip()
        if wanted_locale:
            match = None
            catalogue_ok = True
            try:
                locales = tuple(tts.availableLocales())
            except Exception as exc:
                record_exception("readaloud", "list_locales_for_apply", exc)
                locales = ()
                catalogue_ok = False
                applied = False
            for locale in locales:
                try:
                    if locale.name() == wanted_locale:
                        match = locale
                        break
                except Exception as exc:
                    record_exception(
                        "readaloud", "inspect_locale_name", exc)
                    applied = False
                    continue
            if match is not None:
                try:
                    tts.setLocale(match)
                except Exception as exc:
                    record_exception("readaloud", "set_locale", exc)
                    applied = False
            elif catalogue_ok:
                self._status("Saved language %s is no longer installed; "
                             "using the default voice." % wanted_locale)
        if wanted_voice:
            match = None
            catalogue_ok = True
            try:
                voices = tuple(tts.availableVoices())
            except Exception as exc:
                record_exception("readaloud", "list_voices_for_apply", exc)
                voices = ()
                catalogue_ok = False
                applied = False
            for voice in voices:
                try:
                    if voice.name() == wanted_voice:
                        match = voice
                        break
                except Exception as exc:
                    record_exception(
                        "readaloud", "inspect_voice_name", exc)
                    applied = False
                    continue
            if match is not None:
                try:
                    tts.setVoice(match)
                except Exception as exc:
                    record_exception("readaloud", "set_voice", exc)
                    applied = False
            elif catalogue_ok:
                self._status("Saved voice %s is no longer installed; "
                             "using the default voice." % wanted_voice)
        if not self._apply_levels(
                getattr(settings, "readaloud_pitch", 0.0),
                getattr(settings, "readaloud_volume", 1.0)):
            applied = False
        return applied

    def _apply_levels(self, pitch=None, volume=None):
        if not self._tts:
            return False
        applied = True
        try:
            self._tts.setRate(RATE_PRESETS[self._rate_index])
        except Exception as exc:
            record_exception("readaloud", "set_rate", exc)
            applied = False
        if pitch is not None:
            try:
                self._tts.setPitch(float(pitch))
            except Exception as exc:
                record_exception("readaloud", "set_pitch", exc)
                applied = False
        if volume is not None:
            try:
                self._tts.setVolume(float(volume))
            except Exception as exc:
                record_exception("readaloud", "set_volume", exc)
                applied = False
        return applied

    # -- speed -------------------------------------------------------------

    def rate_label(self):
        return RATE_LABELS[self._rate_index]

    def rate_labels(self):
        """The speed presets' names, slowest to fastest -- index-aligned with
        RATE_PRESETS, so a menu built from them can name a speed by index."""
        return RATE_LABELS

    def rate_index(self):
        """The index of the speed preset in force: the saved speed, or the
        speed a READ_FASTER / READ_SLOWER step has moved it to since."""
        return self._rate_index

    def step_rate(self, delta):
        """Move one preset faster (+1) or slower (-1).

        The new rate is applied immediately, so it takes effect at the next
        utterance rather than at the next relaunch. It deliberately does NOT
        restart the current sentence: interrupting mid-word to re-speak it is
        more jarring than letting the sentence finish at the old speed."""
        if not self.available():
            return False
        index = max(0, min(len(RATE_PRESETS) - 1, self._rate_index + int(delta)))
        if index == self._rate_index:
            return False
        self._rate_index = index
        # Apply live when the engine is resident (takes effect at the next
        # utterance); when dormant the new index is cached and applied at the
        # next read via _apply_levels -- no engine is built just to change speed.
        if self._tts is not None:
            if not self._apply_levels():
                self._status(
                    "Reading speed was selected but could not be applied; "
                    "details were recorded.")
                return False
        self._status("Reading speed: %s" % self.rate_label())
        return True

    # -- transport ---------------------------------------------------------

    def start(self, from_caret=True):
        """Segment the document and begin reading."""
        tts = self._ensure_tts()
        if not tts:
            self._status(self._reason)
            return False
        pages = getattr(self._doc, "pages", ()) or ()
        self._utterances = segment_document(pages, self._options)
        if not self._utterances:
            self._status("There is nothing to read.")
            return False
        self._position = 0
        if from_caret:
            position = self._caret_position()
            if position is None:
                # P4-N-02 (audit fix): _caret_position() now returns None
                # only when nothing remains to read from here at all --
                # report that and refuse to start, rather than silently
                # falling back to position 0 and restarting from the very
                # first utterance in the document.
                self._status("There is no more text to read from here.")
                return False
            self._position = position
        self._paused = False
        return self._speak_current()

    def _caret_position(self):
        """The utterance to resume reading from: the one covering the caret
        if there is one, else the first that begins at or after it
        (P4-N-02 audit fix) -- so a caret sitting between utterances (most
        commonly at the document's own end) resumes reading forward from
        there instead of restarting at the very first utterance. None only
        when no utterance remains at or after the caret at all."""
        try:
            page_idx = int(getattr(self._doc, "active_idx", 0))
            caret = int(getattr(self._doc, "caret", 0))
        except Exception:
            return None
        found = utterance_at(self._utterances, page_idx, caret)
        if found is not None:
            return found
        return first_utterance_at_or_after(self._utterances, page_idx, caret)

    def _speak_current(self):
        if not self._tts or self._position >= len(self._utterances):
            self.stop()
            return False
        if not self._apply_levels():
            self._status(
                "Read-aloud could not apply the selected voice levels; "
                "details were recorded.")
            self.stop()
            return False
        try:
            self._preview_utterance_id = None
            self._expected_utterance_id = self._tts.enqueue(
                self._utterances[self._position].text)
        except Exception as exc:
            record_exception("readaloud", "enqueue", exc)
            self._status(
                "Read-aloud could not start the next utterance; details "
                "were recorded.")
            self.stop()
            return False
        return True

    def stop(self):
        self._utterances = ()
        self._position = 0
        self._paused = False
        self._expected_utterance_id = None
        self._preview_utterance_id = None
        stopped = True
        if self._tts:
            try:
                self._tts.stop()
            except Exception as exc:
                record_exception("readaloud", "stop", exc)
                stopped = False
        self._clear_highlight()
        # Reading is over -> return to dormant. Deferred (off any stateChanged
        # handler that may be on the stack right now) and guarded by is-idle, so
        # a quick stop-then-restart keeps the engine.
        self._schedule_idle_teardown()
        return stopped

    def pause(self):
        if not self._tts or not self._utterances or self._paused:
            return False
        try:
            self._tts.pause()
        except Exception as exc:
            record_exception("readaloud", "pause", exc)
            self._status("Read-aloud could not pause; details were recorded.")
            return False
        self._paused = True
        return True

    def resume(self):
        if not self._tts or not self._paused:
            return False
        try:
            self._tts.resume()
        except Exception as exc:
            record_exception("readaloud", "resume", exc)
            self._status("Read-aloud could not resume; details were recorded.")
            return False
        self._paused = False
        return True

    def toggle(self):
        if not self.available():
            self._status(self._reason)
            return False
        if not self._utterances:
            return self.start()
        if self._paused:
            return self.resume()
        return self.pause()

    def preview(self, text):
        """Speak a one-off sample, suspending -- never discarding -- an
        active read.

        M-10 (2026-09-07 audit): this method previously called tts.stop()
        and unconditionally cleared self._utterances/_position/_paused,
        discarding an active read outright despite this docstring's own
        long-standing claim of separation from start(). Empirically
        verified (not assumed) against a real QTextToSpeech instance:
        stop() on an in-progress utterance fires stateChanged(Ready)
        SYNCHRONOUSLY, inside the stop() call itself, before this method
        even reaches tts.say() -- so simply leaving _utterances populated
        here, without also telling _on_state that this particular Ready
        is the interruption itself and not the read's current utterance
        finishing, would make _on_state advance the real read's position
        out from under it before the preview has even started speaking.

        _preview_guard absorbs exactly that one synchronous Ready.
        _preview_active then covers the whole time the sample itself is
        speaking, so an unrelated Ready cannot be misread as "the preview
        just finished" mid-flight. When the preview's own genuine
        completion Ready arrives, _on_state re-speaks the interrupted
        utterance from its start via the existing _speak_current() --
        deliberately not attempting exact mid-utterance resume, which is
        not guaranteed identical across engines (this module's own
        ENGINE CHOICE section: measured per engine, not assumed).

        A read that was only PRESENT but already paused before this call
        is left paused afterward -- preview never resumes something the
        user explicitly paused; _resume_after_preview is set only when a
        read was genuinely playing at the moment of the call."""
        if not text:
            return False
        tts = self._ensure_tts()
        if not tts:
            return False
        was_reading = bool(self._utterances) and not self._paused
        try:
            self._preview_guard = was_reading
            self._resume_after_preview = was_reading
            tts.stop()
            self._preview_active = True
            if not self._apply_levels():
                raise RuntimeError("speech levels could not be applied")
            self._preview_utterance_id = tts.enqueue(str(text))
            return True
        except Exception as exc:
            record_exception("readaloud", "preview", exc)
            self._preview_guard = False
            self._preview_active = False
            self._resume_after_preview = False
            self._preview_utterance_id = None
            self._status(
                "Voice preview could not be played; details were recorded.")
            if was_reading and self._utterances and not self._paused:
                self._speak_current()
            return False

    def shutdown(self):
        self._closed = True
        self.stop()
        # At window close it is safe to release synchronously (not inside a
        # signal handler); belt-and-suspenders with the deferred teardown stop()
        # scheduled.
        self._teardown_tts(strict=True)

    def shutdown_complete(self):
        return self._closed and self._tts is None

    # -- engine lifecycle (lazy build / dormant teardown) ------------------

    def _ensure_tts(self):
        """Build the speech engine on first real use and return it.

        The ``QTextToSpeech`` instance -- the SAPI/winrt initialisation deferred
        from ``__init__`` -- is constructed here, its ``sayingWord`` /
        ``stateChanged`` signals connected, and the cached selection applied, so
        nothing of the speech engine is resident until reading or the settings
        dialog actually needs it. Idempotent; returns the engine, or ``None`` when
        no engine is installed, a build failed, or the reader is closed. On a
        build failure it records the reason and marks the reader unavailable (the
        same fail path ``__init__`` used to take eagerly)."""
        if self._tts is not None:
            # A native owner retained after failed teardown exists only so
            # shutdown can retry it; it is never published as a usable engine.
            return None if self._failed else self._tts
        if self._closed or self._failed or not self._engine_name:
            return None
        try:
            from PySide6.QtTextToSpeech import QTextToSpeech
            tts = QTextToSpeech(self._engine_name, self._parent)
        except Exception as exc:
            record_exception("readaloud", "construct_engine", exc)
            self._failed = True
            self._reason = (
                "Speech engine could not start; details were recorded.")
            return None
        try:
            state = tts.state()
        except Exception as exc:
            record_exception("readaloud", "probe_engine_state", exc)
            return self._reject_constructed_tts(
                tts, "The speech engine state could not be verified.",
                "release_after_state_probe")
        if state == QTextToSpeech.State.Error:
            return self._reject_constructed_tts(
                tts, "The speech engine reported an error.",
                "release_error_engine")
        generation = self._engine_generation + 1
        try:
            self._engine_generation = generation
            tts.sayingWord.connect(
                lambda word, utterance_id, start, length, active=generation:
                self._on_word(word, utterance_id, start, length, active))
            tts.stateChanged.connect(
                lambda state, active=generation: self._on_state(state, active))
        except Exception as exc:
            record_exception("readaloud", "connect_engine_signals", exc)
            return self._reject_constructed_tts(
                tts, "The speech engine signals could not be connected.",
                "release_after_signal_connect")
        self._tts = tts
        if self._pending_settings is not None:
            if not self.apply_settings(self._pending_settings):
                self._status(
                    "Read-aloud started with some saved voice settings "
                    "unapplied; details were recorded.")
        return self._tts

    def _reject_constructed_tts(self, tts, reason, release_operation):
        """Reject an unpublished native engine without losing ownership.

        The handle is installed only as teardown ownership, marked failed so
        `_ensure_tts` cannot return it, and cleared only after stop/deleteLater
        both succeed. A failed release is durably recorded and remains visible
        to `shutdown_complete` for retry at the close gate.
        """
        self._tts = tts
        self._failed = True
        self._reason = reason
        try:
            self._teardown_tts(strict=True)
        except Exception as exc:
            record_exception("readaloud", release_operation, exc)
        return None

    def _teardown_tts(self, *, strict=False):
        """Release the speech engine so read-aloud returns to dormant -- no engine
        handle held between uses.

        Qt-safe: the engine generation is invalidated first, so every trailing
        signal is ignored even while the ownership handle is retained.  The
        handle is cleared only after ``stop`` and ``deleteLater`` both succeed;
        a failed final teardown therefore remains retryable and can never make
        :meth:`shutdown_complete` report a false success.  Deletion is still
        deferred, never synchronous inside the engine's signal handler."""
        tts = self._tts
        self._engine_generation += 1
        self._expected_utterance_id = None
        self._preview_utterance_id = None
        if tts is not None:
            errors = []
            try:
                tts.stop()
            except Exception as exc:
                errors.append(exc)
            if not errors:
                try:
                    tts.deleteLater()
                except Exception as exc:
                    errors.append(exc)
            if not errors:
                self._tts = None
                return
            if not strict:
                self._failed = True
                self._reason = "The speech engine could not be released."
            if strict and errors:
                raise ExceptionGroup(
                    "read-aloud engine teardown failed", errors)

    def _schedule_idle_teardown(self):
        """Ask for a teardown-to-dormant on the next event-loop turn, so the
        engine is never destroyed from inside the ``stateChanged`` / ``sayingWord``
        handler that may be on the stack right now."""
        try:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, self._teardown_if_idle)
        except Exception as exc:
            record_exception("readaloud", "schedule_idle_teardown", exc)

    def _teardown_if_idle(self):
        """Tear the engine down only when read-aloud is genuinely idle -- no
        utterance list in progress (a paused read keeps its list, and so keeps
        the engine). A stop-then-restart is safe: if a new read has begun by the
        time this deferred call runs, the list is non-empty and the engine is
        kept."""
        if self._utterances:
            return
        self._teardown_tts()

    def settings_closed(self):
        """The settings dialog has closed. Return the engine to dormant if no
        read is in progress. Called by the window after the modal dialog's
        ``exec`` returns; deferred and idle-guarded like the reading path."""
        self._schedule_idle_teardown()

    # -- engine signals ----------------------------------------------------

    def _on_word(self, word, utterance_id, start, length,
                 engine_generation=None):
        """Word-boundary progress -> a glyph span on the canvas.

        Render-only: the span is handed to page_view.set_speech_span, which
        paints an overlay and never touches the model."""
        if (engine_generation is not None
                and engine_generation != self._engine_generation):
            return
        # Preview boundaries never paint the document.  For a real read, only
        # the id returned by the exact enqueue that selected ``_position`` is
        # authoritative; queued late boundaries from stop/preview/restart are
        # ignored even if the position now names another utterance.
        if self._preview_active:
            return
        if (utterance_id != self._expected_utterance_id
                or not self._utterances
                or self._position >= len(self._utterances)):
            return
        current = self._utterances[self._position]
        first, last = word_span(current, start, length)
        if self._pv is None:
            return
        try:
            self._pv.set_speech_span(current.page_idx, first, last)
        except Exception:
            pass

    def _on_state(self, state, engine_generation=None):
        """Advance at the end of each utterance -- or, first, handle a
        preview in flight (M-10, 2026-09-07 audit; see preview()'s own
        docstring for the full reasoning and the empirical basis for this
        ordering).

        Re-applying the levels before each one is what makes a mid-read speed
        or voice change take effect at the next sentence instead of being
        ignored until the reader is restarted."""
        try:
            from PySide6.QtTextToSpeech import QTextToSpeech
        except Exception:
            return
        if (engine_generation is not None
                and engine_generation != self._engine_generation):
            return
        if state != QTextToSpeech.State.Ready:
            return
        if self._preview_guard:
            # The one synchronous Ready preview()'s own tts.stop() fires
            # when interrupting a real in-progress read -- not a real
            # advance. Consumed once; the NEXT Ready is the preview's own
            # genuine completion, handled below.
            self._preview_guard = False
            return
        if self._preview_active:
            self._preview_active = False
            self._preview_utterance_id = None
            if self._resume_after_preview:
                self._resume_after_preview = False
                # Re-checked here, not trusted from preview()'s own
                # snapshot: an explicit stop() during the preview already
                # clears _utterances/_paused, and must stay cancelled
                # rather than being resumed out from under it.
                if self._utterances and not self._paused:
                    self._speak_current()
            return
        if not self._utterances or self._paused:
            return
        self._position += 1
        if self._position >= len(self._utterances):
            self.stop()
            return
        self._speak_current()

    def _clear_highlight(self):
        if self._pv is None:
            return
        try:
            self._pv.clear_speech_span()
        except Exception:
            pass

    # -- registry ----------------------------------------------------------

    def _register_commands(self):
        """Register the transport commands, mirroring how VoiceController
        registers its own toggle."""
        if self._reg is None:
            return
        try:
            from monolith_qt.commands import (
                ToggleReadAloudCommand, StopReadAloudCommand,
                ReadFasterCommand, ReadSlowerCommand,
            )
        except Exception as exc:
            record_exception("readaloud", "load_commands", exc)
            return
        try:
            self._reg.register("TOGGLE_READ_ALOUD", ToggleReadAloudCommand(
                self.toggle, status_setter=self._status))
            self._reg.register("STOP_READ_ALOUD", StopReadAloudCommand(
                self.stop, status_setter=self._status))
            self._reg.register("READ_FASTER", ReadFasterCommand(
                lambda: self.step_rate(1), status_setter=self._status))
            self._reg.register("READ_SLOWER", ReadSlowerCommand(
                lambda: self.step_rate(-1), status_setter=self._status))
        except Exception as exc:
            record_exception("readaloud", "register_commands", exc)
            self._reason = (
                "Read-aloud commands could not be registered; details were "
                "recorded.")


def make_reader(document, page_view=None, registry=None, status_setter=None,
                settings=None, parent=None):
    """Build a reader, or a NullReader when speech is unavailable.

    The factory shape monolith_core.voice_engine.make_engine established: the
    caller never has to test for availability before constructing, and never
    receives something that raises on use."""
    try:
        controller = ReadAloudController(
            document, page_view=page_view, registry=registry,
            status_setter=status_setter, settings=settings, parent=parent)
    except Exception as exc:
        return NullReader("Read-aloud could not start: %s" % exc)
    if not controller.available():
        return NullReader(controller.unavailable_reason())
    return controller
