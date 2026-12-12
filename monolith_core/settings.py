"""monolith_core.settings -- persisted user preferences.

Pure stdlib plus the one Qt-free persistence helper ``monolith_core.doc_store``
(the shared bounded-retry ``os.replace``). No PySide6. Reads/writes a small
JSON file in the per-user config directory. Safe by construction -- every read
path is guarded and falls back to defaults, so a missing, unreadable, or corrupt
settings file can never break startup. Theme-name validity is NOT checked here
(that belongs to the theme registry); this module only persists the string.

Layout of the file (settings.json):
    {"version": 1, "theme": "Sapphire", "canvas": "studio",
     "autosave_interval_ms": 30000, "spellcheck": true,
     "reduce_motion": false, "toast_ms": 4000}

The `canvas` key selects the document canvas mode -- "studio" (the dark paper
the app shipped with) or "paper" (a white sheet). Like `theme`, this module only
persists the string; which values are valid is decided by the theme layer, and a
file missing the key falls back to the default "studio" mode.

The Preferences keys mirror the defaults their owning modules declare:
`autosave_interval_ms` (monolith_qt.autosave_controller), `spellcheck`
(monolith_qt.spell_controller), `reduce_motion` (monolith_qt.motion) and
`toast_ms` (monolith_qt.toast). This module only persists and bounds the
values; applying them to the running app belongs to the UI layer.

The `shortcut_overrides` key persists the user's rebound hotkeys as a plain
JSON object mapping a command name to a chord string. This module is
deliberately IGNORANT of what makes a chord or a command valid: canonicalising
a chord needs QKeySequence, and QKeySequence is Qt, which this module must
never import. So the validation here is STRUCTURAL only -- an entry survives if
its key and value are both non-empty strings, and is dropped otherwise.
Semantic validation (is this a real command? does this chord parse? is it a
rebindable row?) belongs to monolith_qt.keybindings, which drops any entry that
fails. In memory the value is a SORTED TUPLE of (command, chord) pairs rather
than a dict: Settings is frozen, and a mutable dict inside a frozen dataclass
both breaks the hash contract and serialises in nondeterministic order, which
would make a byte-identical round-trip unprovable. Use overrides_mapping() to
read it as a dict and overrides_tuple() to normalise one for storage.

The `cache_limits` and `features` keys follow the same pattern. `cache_limits`
maps a cache's name to its limit (bytes or entries) and `features` maps a
migration flag's name to a boolean. Both default to EMPTY -- every cache at its
shipped limit, every flag at its default -- so a fresh settings file, or one
written before these keys existed, changes nothing. This module validates them
STRUCTURALLY only (a non-empty name with a non-negative integer, or with a real
boolean); which names exist and the range a limit is clamped into belong to
their owners, monolith_core.cache_policy and monolith_core.feature_flags, which
the app applies them through at launch. In memory each is a sorted tuple of
pairs, for the same reason as `shortcut_overrides`.
"""

import json
import os
import sys
import tempfile
from dataclasses import dataclass, fields, replace

from monolith_core.durable_fs import replace_with_retry
from monolith_core.file_lock import exclusive_file_lock

APP_DIR_NAME = "Monolith"
SETTINGS_FILENAME = "settings.json"
SETTINGS_VERSION = 1
_SETTINGS_MISSING = "missing"
_SETTINGS_PRESENT = "present"
_SETTINGS_READ_ERROR = "read_error"
_SETTINGS_LOCK_TIMEOUT_S = 5.0
DEFAULT_CANVAS_MODE = "studio"
# Studio structure axis. Deep Space Blue is the app's DEFAULT appearance for a
# FRESH install: it loads -- with the structure's own accent (DEFAULT_ACCENT_NAME
# = "" -> Deep Space Blue's navy #5A9BFF) -- unless the user has EXPLICITLY chosen
# a structure. A settings file that predates this axis has no 'studio' key and so
# has made no such choice; it must keep the charcoal look it has always shown, so
# it adopts LEGACY_MIGRATION_STUDIO_NAME (Studio Dark), NOT the fresh-install
# default -- changing a returning user's appearance would be a silent regression
# (see load_settings). Validity of these strings belongs to monolith_core.theme;
# this module only persists and defaults them.
DEFAULT_STUDIO_NAME = "Deep Space Blue"
# The structure a pre-axis settings file (no 'studio' key) adopts: the original
# charcoal look those users have always had, preserved so a returning user's
# appearance never changes under them. Distinct from DEFAULT_STUDIO_NAME on
# purpose -- the fresh-install default and the existing-user migration value are
# two different intents that happened to share one constant before Deep Space
# Blue became the default.
LEGACY_MIGRATION_STUDIO_NAME = "Studio Dark"
DEFAULT_ACCENT_NAME = ""

# Preference defaults + hard bounds. The defaults deliberately equal the
# owning modules' shipped tunables (DEFAULT_INTERVAL_MS, DEFAULT_TOAST_MS,
# motion on), so a fresh settings file changes nothing about the app. Bounds
# are enforced on LOAD, so a hand-edited or corrupt value can never make
# autosave hammer the disk or a toast dwell for an hour.
DEFAULT_AUTOSAVE_INTERVAL_MS = 30000
AUTOSAVE_INTERVAL_MIN_MS = 5000
AUTOSAVE_INTERVAL_MAX_MS = 600000
DEFAULT_SPELLCHECK = True
DEFAULT_REDUCE_MOTION = False
DEFAULT_TOAST_MS = 4000
TOAST_MIN_MS = 1000
TOAST_MAX_MS = 30000
# The page-rail thumbnail strip (Phase 9) is hidden by default, and its
# visibility persists across launches like the theme. This module only persists
# the boolean; the UI layer owns showing/hiding the rail.
DEFAULT_PAGE_RAIL_VISIBLE = False
# Accessibility presentation adjustment. These are MODIFIERS over the chosen
# theme, not themes -- see monolith_core.theme.adjusted. Defaults are the exact
# identity values, so a fresh settings file (or one written before this feature
# existed) leaves the app looking precisely as it did. Bounds mirror the theme
# module's documented range and are enforced on LOAD, so a hand-edited value can
# never drive the colour math out of range.
DEFAULT_CONTRAST = 1.0
CONTRAST_MIN = 0.5
CONTRAST_MAX = 1.5
DEFAULT_BRIGHTNESS = 1.0
BRIGHTNESS_MIN = 0.5
BRIGHTNESS_MAX = 1.5
DEFAULT_HIGH_CONTRAST = False
# Media and document import in preview (import specification Phase 10): a
# format at the preview release stage (``import_release``) is offered only to
# a user who has opted in. Off until the user turns it on.
DEFAULT_IMPORT_PREVIEW = False
# Custom keyboard shortcuts. The default is EMPTY -- no overrides -- so a fresh
# settings file, or one written before this feature existed, resolves to
# exactly the shipped binding table and the app behaves precisely as it did.
DEFAULT_SHORTCUT_OVERRIDES = ()
# Cache limits and migration flags (the cache, rendering and compilation build
# sheet, Phase 0). EMPTY by default: every cache keeps the limit it shipped
# with and every flag its default (monolith_core.feature_flags).
DEFAULT_CACHE_LIMITS = ()
DEFAULT_FEATURES = ()
# Read-aloud (WP-10.4). Voice and locale are stored BY NAME, never by index:
# a Windows voice-pack install or removal renumbers the catalogue, so an index
# would silently start selecting a different voice. An empty string means "let
# the engine choose", which is what a fresh settings file gets, so the app
# behaves exactly as it did before this feature existed. The three levels are
# Qt's own -1.0..1.0 scale, where 0.0 is exactly the engine default.
DEFAULT_READALOUD_LOCALE = ""
DEFAULT_READALOUD_VOICE = ""
DEFAULT_READALOUD_RATE = 0.0
DEFAULT_READALOUD_PITCH = 0.0
DEFAULT_READALOUD_VOLUME = 1.0
READALOUD_LEVEL_MIN = -1.0
READALOUD_LEVEL_MAX = 1.0
READALOUD_VOLUME_MIN = 0.0
READALOUD_VOLUME_MAX = 1.0
# NOTE: the on-canvas non-printing marks (Phase 13) are NOT an application
# preference. Their visibility is a PER-PROJECT setting stored on the document
# (document.show_nonprinting_marks) and serialised in the .mono, so it is
# deliberately absent from this app-wide settings store.

# Historical theme names this module itself once persisted, mapped to their
# current names. The default theme was renamed "Charcoal" -> "Sapphire" (the
# name now follows the accent, not the background), so a settings file written
# before the rename still selects the same theme instead of silently falling
# back to the default-by-unknown-name path in the theme registry. This is
# persistence-level normalisation of strings THIS module wrote in the past --
# theme-name validity in general still belongs to the theme registry.
_LEGACY_THEME_NAMES = {"Charcoal": "Sapphire"}


@dataclass(frozen=True)
class Settings:
    """The persisted preferences. Extend with new fields (each with a default)
    as later phases add options; old files missing the key fall back cleanly."""
    theme: str = DEFAULT_ACCENT_NAME
    canvas: str = DEFAULT_CANVAS_MODE
    studio: str = DEFAULT_STUDIO_NAME
    autosave_interval_ms: int = DEFAULT_AUTOSAVE_INTERVAL_MS
    spellcheck: bool = DEFAULT_SPELLCHECK
    reduce_motion: bool = DEFAULT_REDUCE_MOTION
    toast_ms: int = DEFAULT_TOAST_MS
    page_rail_visible: bool = DEFAULT_PAGE_RAIL_VISIBLE
    contrast: float = DEFAULT_CONTRAST
    brightness: float = DEFAULT_BRIGHTNESS
    high_contrast: bool = DEFAULT_HIGH_CONTRAST
    shortcut_overrides: tuple = DEFAULT_SHORTCUT_OVERRIDES
    readaloud_locale: str = DEFAULT_READALOUD_LOCALE
    readaloud_voice: str = DEFAULT_READALOUD_VOICE
    readaloud_rate: float = DEFAULT_READALOUD_RATE
    readaloud_pitch: float = DEFAULT_READALOUD_PITCH
    readaloud_volume: float = DEFAULT_READALOUD_VOLUME
    import_preview: bool = DEFAULT_IMPORT_PREVIEW
    cache_limits: tuple = DEFAULT_CACHE_LIMITS
    features: tuple = DEFAULT_FEATURES
    version: int = SETTINGS_VERSION
    math_recent_templates: tuple = ()


def _bounded_int(value, default, lo, hi):
    """`value` as an int clamped to [lo, hi]; `default` when it is not an
    integer at all (bool is deliberately rejected: True is not a duration)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(lo, min(hi, value))


def _bounded_float(value, default, lo, hi):
    """`value` as a float clamped to [lo, hi]; `default` when it is not a real
    number at all (bool is deliberately rejected, matching _bounded_int: True is
    not a contrast level, and NaN is not a preference the user expressed)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    v = float(value)
    if v != v:          # NaN
        return default
    return max(lo, min(hi, v))


def _as_bool(value, default):
    """`value` when it is a real bool; `default` otherwise. Deliberately
    strict -- truthiness of arbitrary JSON (strings, numbers) is not a
    preference the user expressed."""
    return value if isinstance(value, bool) else default


def _pairs(value):
    """`value` -- a dict, or any iterable of pairs -- as a list of its
    items; an empty list when it is neither. Never raises."""
    if isinstance(value, dict):
        return list(value.items())
    try:
        return list(value)
    except TypeError:
        return []


def overrides_tuple(value):
    """`value` -- a dict, or any iterable of (command, chord) pairs -- as the
    canonical storage form: a tuple of (command, chord) pairs sorted by command.

    Structural validation only, and deliberately total: anything that is not a
    pair of non-empty strings is DROPPED rather than raised on, matching the
    every-read-path-is-guarded contract the rest of this module keeps. A later
    duplicate command wins, so a hand-edited file with a repeated key resolves
    deterministically instead of by dict iteration order.
    """
    clean = {}
    for item in _pairs(value):
        try:
            command, chord = item
        except (TypeError, ValueError):
            continue
        if not isinstance(command, str) or not isinstance(chord, str):
            continue
        command = command.strip()
        chord = chord.strip()
        if not command or not chord:
            continue
        clean[command] = chord
    return tuple(sorted(clean.items()))


def cache_limits_tuple(value):
    """`value` -- a dict, or any iterable of (cache name, limit) pairs -- as
    the canonical storage form: a tuple of (name, limit) pairs sorted by name.

    Structural validation only (see the module docstring): an entry survives
    when its name is a non-empty string and its limit a non-negative integer
    (a bool is not one); anything else is dropped. Whether the name is a real
    cache, and the range its limit is clamped into, are
    monolith_core.cache_policy's to decide. A later duplicate name wins."""
    clean = {}
    for item in _pairs(value):
        try:
            name, limit = item
        except (TypeError, ValueError):
            continue
        if not isinstance(name, str):
            continue
        name = name.strip()
        if not name:
            continue
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            continue
        clean[name] = limit
    return tuple(sorted(clean.items()))


def features_tuple(value):
    """`value` -- a dict, or any iterable of (flag name, on) pairs -- as the
    canonical storage form: a tuple of (name, bool) pairs sorted by name.

    Structural validation only: an entry survives when its name is a
    non-empty string and its value a real bool; anything else is dropped.
    Whether the name is a real flag is monolith_core.feature_flags's to
    decide. A later duplicate name wins."""
    clean = {}
    for item in _pairs(value):
        try:
            name, on = item
        except (TypeError, ValueError):
            continue
        if not isinstance(name, str) or not isinstance(on, bool):
            continue
        name = name.strip()
        if not name:
            continue
        clean[name] = on
    return tuple(sorted(clean.items()))


def overrides_mapping(settings):
    """The shortcut overrides of `settings` as a plain dict, for lookup.

    Accepts a Settings instance or the raw field value, so a caller holding
    either can resolve without a type dance."""
    raw = getattr(settings, "shortcut_overrides", settings)
    return dict(overrides_tuple(raw))


def config_dir():
    """Per-user, writable config directory for Monolith (not created here).

    Windows: %APPDATA%\\Monolith
    macOS:   ~/Library/Application Support/Monolith
    other:   $XDG_CONFIG_HOME/Monolith or ~/.config/Monolith
    """
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library",
                            "Application Support")
    else:
        base = (os.environ.get("XDG_CONFIG_HOME")
                or os.path.join(os.path.expanduser("~"), ".config"))
    return os.path.join(base, APP_DIR_NAME)


def settings_path():
    """Full path to the settings file."""
    return os.path.join(config_dir(), SETTINGS_FILENAME)


def math_recent_ids(value):
    """Bounded stable identifiers only; catalog validity belongs to its consumer."""
    if not isinstance(value,(list,tuple)):
        return ()
    result=[]
    for item in value:
        if (type(item) is str and 0<len(item)<=80 and item not in result
                and all(c.isascii() and (c.isalnum() or c in "_.-") for c in item)):
            result.append(item)
            if len(result)==12:
                break
    return tuple(result)


def load_settings():
    """Return Settings read from disk, or defaults on any problem. Never raises.

    Tolerant of every malformation: not-a-dict, missing keys, wrong types -- any
    of these yields a safe default for that field rather than an error."""
    status, raw = _read_settings_image()
    if status != _SETTINGS_PRESENT:
        return Settings()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return Settings()
    return _settings_from_mapping(data)


def _settings_from_mapping(data):
    """Build Settings from one already-read JSON image."""
    if not isinstance(data, dict):
        return Settings()
    # Deep Space Blue is the app's default appearance for a FRESH install and
    # must LOAD unless the user has EXPLICITLY chosen a structure. A file with a
    # 'studio' key recorded a choice, so honour its theme + studio as saved (an
    # empty accent is valid: it means the structure's own default accent --
    # Studio Dark's Sapphire, Deep Space Blue's navy #5A9BFF). A file WITHOUT a
    # 'studio' key predates the structure axis and so made no such choice: it
    # keeps the charcoal look it has always shown (LEGACY_MIGRATION_STUDIO_NAME
    # = Studio Dark), NOT the fresh-install default -- silently flipping a
    # returning user's appearance would be a regression. A true fresh install
    # (no settings file at all) never reaches here: it returns Settings() above,
    # whose studio field defaults to Deep Space Blue. Canvas mode and every other
    # preference in the file are preserved regardless.
    if "studio" in data:
        studio = data.get("studio", DEFAULT_STUDIO_NAME)
        if not isinstance(studio, str) or not studio.strip():
            studio = DEFAULT_STUDIO_NAME
        theme = data.get("theme", DEFAULT_ACCENT_NAME)
        if not isinstance(theme, str):
            theme = DEFAULT_ACCENT_NAME
        theme = _LEGACY_THEME_NAMES.get(theme, theme)
    else:
        studio = LEGACY_MIGRATION_STUDIO_NAME
        theme = DEFAULT_ACCENT_NAME
    canvas = data.get("canvas", DEFAULT_CANVAS_MODE)
    if not isinstance(canvas, str) or not canvas.strip():
        canvas = DEFAULT_CANVAS_MODE
    autosave_interval_ms = _bounded_int(
        data.get("autosave_interval_ms", DEFAULT_AUTOSAVE_INTERVAL_MS),
        DEFAULT_AUTOSAVE_INTERVAL_MS,
        AUTOSAVE_INTERVAL_MIN_MS, AUTOSAVE_INTERVAL_MAX_MS)
    spellcheck = _as_bool(data.get("spellcheck", DEFAULT_SPELLCHECK),
                          DEFAULT_SPELLCHECK)
    reduce_motion = _as_bool(data.get("reduce_motion", DEFAULT_REDUCE_MOTION),
                             DEFAULT_REDUCE_MOTION)
    toast_ms = _bounded_int(data.get("toast_ms", DEFAULT_TOAST_MS),
                            DEFAULT_TOAST_MS, TOAST_MIN_MS, TOAST_MAX_MS)
    page_rail_visible = _as_bool(
        data.get("page_rail_visible", DEFAULT_PAGE_RAIL_VISIBLE),
        DEFAULT_PAGE_RAIL_VISIBLE)
    contrast = _bounded_float(data.get("contrast", DEFAULT_CONTRAST),
                              DEFAULT_CONTRAST, CONTRAST_MIN, CONTRAST_MAX)
    brightness = _bounded_float(data.get("brightness", DEFAULT_BRIGHTNESS),
                                DEFAULT_BRIGHTNESS,
                                BRIGHTNESS_MIN, BRIGHTNESS_MAX)
    high_contrast = _as_bool(data.get("high_contrast", DEFAULT_HIGH_CONTRAST),
                             DEFAULT_HIGH_CONTRAST)
    shortcut_overrides = overrides_tuple(
        data.get("shortcut_overrides", DEFAULT_SHORTCUT_OVERRIDES))
    readaloud_locale = data.get("readaloud_locale", DEFAULT_READALOUD_LOCALE)
    if not isinstance(readaloud_locale, str):
        readaloud_locale = DEFAULT_READALOUD_LOCALE
    readaloud_voice = data.get("readaloud_voice", DEFAULT_READALOUD_VOICE)
    if not isinstance(readaloud_voice, str):
        readaloud_voice = DEFAULT_READALOUD_VOICE
    readaloud_rate = _bounded_float(
        data.get("readaloud_rate", DEFAULT_READALOUD_RATE),
        DEFAULT_READALOUD_RATE, READALOUD_LEVEL_MIN, READALOUD_LEVEL_MAX)
    readaloud_pitch = _bounded_float(
        data.get("readaloud_pitch", DEFAULT_READALOUD_PITCH),
        DEFAULT_READALOUD_PITCH, READALOUD_LEVEL_MIN, READALOUD_LEVEL_MAX)
    readaloud_volume = _bounded_float(
        data.get("readaloud_volume", DEFAULT_READALOUD_VOLUME),
        DEFAULT_READALOUD_VOLUME, READALOUD_VOLUME_MIN, READALOUD_VOLUME_MAX)
    import_preview = _as_bool(data.get("import_preview",
                                       DEFAULT_IMPORT_PREVIEW),
                              DEFAULT_IMPORT_PREVIEW)
    cache_limits = cache_limits_tuple(
        data.get("cache_limits", DEFAULT_CACHE_LIMITS))
    features = features_tuple(data.get("features", DEFAULT_FEATURES))
    version = data.get("version", SETTINGS_VERSION)
    if not isinstance(version, int):
        version = SETTINGS_VERSION
    return Settings(theme=theme, canvas=canvas, studio=studio,
                    autosave_interval_ms=autosave_interval_ms,
                    spellcheck=spellcheck, reduce_motion=reduce_motion,
                    toast_ms=toast_ms, page_rail_visible=page_rail_visible,
                    contrast=contrast, brightness=brightness,
                    high_contrast=high_contrast,
                    shortcut_overrides=shortcut_overrides,
                    readaloud_locale=readaloud_locale,
                    readaloud_voice=readaloud_voice,
                    readaloud_rate=readaloud_rate,
                    readaloud_pitch=readaloud_pitch,
                    readaloud_volume=readaloud_volume,
                    import_preview=import_preview,
                    cache_limits=cache_limits,
                    features=features,
                    version=version,
                    math_recent_templates=math_recent_ids(data.get("math_recent_templates",())))


def _read_settings_image():
    """Return ``(status, bytes_or_none)`` for one on-disk byte image.

    Missing is intentionally distinct from a read failure.  A writer may
    initialize a genuinely absent file, but it must never treat an unreadable
    existing file as empty settings and replace it with defaults.
    """
    try:
        with open(settings_path(), "rb") as fh:
            return _SETTINGS_PRESENT, fh.read()
    except FileNotFoundError:
        return _SETTINGS_MISSING, None
    except OSError:
        return _SETTINGS_READ_ERROR, None


def save_settings(settings, base):
    """Write Settings to disk atomically. Returns True on success, False on any
    failure. Never raises, so a save problem can never crash the caller.

    QA-M4 (2026-09-06 audit): every caller already follows the identical
    load-modify-save pattern -- ``base = load_settings(); updated =
    replace(base, one_field=new_value); save_settings(updated, base)`` -- so
    ``base`` is always already sitting in the caller's own local scope at
    the call site; it costs nothing new to obtain. Without it, two callers
    that loaded before either saved could silently erase each other's
    change: owner A changes theme and saves; owner B, still holding its
    OWN earlier load, changes only canvas and saves -- overwriting A's
    theme update with B's now-stale COPY of the old theme, not because B
    ever touched theme, but because a whole-object save cannot tell "B's
    intended change" from "B's stale carry-through" apart.

    ``base`` is the Settings this update was computed FROM (the caller's own
    prior ``load_settings()`` result, before its edit). Immediately before
    writing, this re-reads the CURRENT on-disk Settings and merges
    field-by-field: a field is taken from ``settings`` (the caller's new
    value) only where it actually differs from ``base`` -- a real, intended
    change -- and from the freshly re-read on-disk state everywhere else, so
    a concurrent writer's own unrelated, already-saved change is never
    clobbered by this caller's stale copy of that same field. A field this
    caller DID intend to change always wins for that field, exactly as
    before.

    The write goes to a temp file in the same directory and is then atomically
    renamed into place, so a crash mid-write can never leave a half-written
    (and therefore unreadable) settings file.

    The complete read/parse/merge/write sequence is protected by the shared
    kernel-backed cross-process lock.  An unreadable or malformed existing
    file aborts the save instead of being treated as missing, while a truly
    absent file may be initialized from defaults.  The lock is released by
    the operating system after a crash and never falls back to an unlocked
    write."""
    tmp_path = None
    try:
        directory = config_dir()
        os.makedirs(directory, exist_ok=True)
        final_path = settings_path()
        # The lock spans the one read, parse, merge, temporary publication,
        # and atomic replace.  No second process using this API can land a
        # write between comparison and replace, and a read/parse failure is
        # never mistaken for an absent file.
        with exclusive_file_lock(
                final_path + ".lock", timeout_s=_SETTINGS_LOCK_TIMEOUT_S):
            status, raw = _read_settings_image()
            if status == _SETTINGS_READ_ERROR:
                return False
            if status == _SETTINGS_MISSING:
                on_disk = Settings()
            else:
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return False
                if not isinstance(data, dict):
                    return False
                on_disk = _settings_from_mapping(data)
            changed = {f.name: getattr(settings, f.name)
                       for f in fields(Settings)
                       if getattr(settings, f.name) != getattr(base, f.name)}
            merged = replace(on_disk, **changed)
            fd, tmp_path = tempfile.mkstemp(
                prefix=".%s." % os.path.basename(final_path), suffix=".tmp",
                dir=directory)
            payload = {"version": int(merged.version),
                       "theme": str(merged.theme),
                       "canvas": str(merged.canvas),
                       "studio": str(merged.studio),
                       "autosave_interval_ms": _bounded_int(
                           merged.autosave_interval_ms,
                           DEFAULT_AUTOSAVE_INTERVAL_MS,
                           AUTOSAVE_INTERVAL_MIN_MS, AUTOSAVE_INTERVAL_MAX_MS),
                       "spellcheck": bool(merged.spellcheck),
                       "reduce_motion": bool(merged.reduce_motion),
                       "toast_ms": _bounded_int(
                           merged.toast_ms, DEFAULT_TOAST_MS,
                           TOAST_MIN_MS, TOAST_MAX_MS),
                       "page_rail_visible": bool(merged.page_rail_visible),
                       "contrast": _bounded_float(
                           merged.contrast, DEFAULT_CONTRAST,
                           CONTRAST_MIN, CONTRAST_MAX),
                       "brightness": _bounded_float(
                           merged.brightness, DEFAULT_BRIGHTNESS,
                           BRIGHTNESS_MIN, BRIGHTNESS_MAX),
                       "high_contrast": bool(merged.high_contrast),
                       "shortcut_overrides": dict(overrides_tuple(
                           merged.shortcut_overrides)),
                       "readaloud_locale": str(merged.readaloud_locale),
                       "readaloud_voice": str(merged.readaloud_voice),
                       "readaloud_rate": _bounded_float(
                           merged.readaloud_rate, DEFAULT_READALOUD_RATE,
                           READALOUD_LEVEL_MIN, READALOUD_LEVEL_MAX),
                       "readaloud_pitch": _bounded_float(
                           merged.readaloud_pitch, DEFAULT_READALOUD_PITCH,
                           READALOUD_LEVEL_MIN, READALOUD_LEVEL_MAX),
                       "readaloud_volume": _bounded_float(
                           merged.readaloud_volume, DEFAULT_READALOUD_VOLUME,
                           READALOUD_VOLUME_MIN, READALOUD_VOLUME_MAX),
                       "import_preview": bool(merged.import_preview),
                       "cache_limits": dict(cache_limits_tuple(
                           merged.cache_limits)),
                       "features": dict(features_tuple(merged.features)),
                       "math_recent_templates": list(math_recent_ids(merged.math_recent_templates))}
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            replace_with_retry(tmp_path, final_path)
            tmp_path = None
            return True
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return False

