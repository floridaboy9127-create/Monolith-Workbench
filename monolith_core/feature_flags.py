"""
monolith_core.feature_flags -- the kill switches of the cache, rendering and
compilation migrations (Phase 0 of that build sheet).  Qt-free; imports
nothing from the rest of Monolith.

Each later phase of the sheet replaces a working path with a new one -- the
unified artifact store, the disk artifact tier, the build scheduler, the
incremental compile workspaces -- and the sheet requires one flag per
migration, so the new path can be switched off and the proven one used
instead until the new one has passed its parity gates.  This module is the
one registry of those flags.

  artifact_store       Phase 1: the unified artifact store and its keys.
  disk_artifacts       Phase 2: the disk artifact tier and its quota.
  scheduler            Phase 3: the build scheduler and publication gate.
  incremental_compile  Phase 4: warm incremental compile workspaces.

How the flags combine (the window builds what they switch on,
monolith_qt.app):

  artifact_store       the canvas's LaTeX blocks are artifacts
                       (monolith_qt.block_artifacts) and the export keeps its
                       figure and block PDFs in the store; off, the standing
                       block render cache and figure cache are used.
  disk_artifacts       only with artifact_store: the store's folder is the
                       persistent per-user one, shared across sessions; off,
                       a private folder removed when the window closes.
  scheduler            the export and Check Document run their compiles on
                       the build scheduler; with artifact_store on too, so do
                       the canvas's blocks and the format builds (the
                       artifact-backed block cache is the one that runs on
                       it), and every TeX process shares one lane.
  incremental_compile  the export's warm compile workspace (Phase 4,
                       monolith_core.compile_workspace); with artifact_store
                       on too, an export whose exact input state the store
                       holds is that stored PDF, not a compile.

The sheet also names a ``page_index`` migration.  That one is already done
(the previous build sheet made the page layout index the only pagination
path, and the path it replaced is gone), so there is nothing for such a flag
to switch to, and it is deliberately not defined.

Released migrations are on by default.  ``inline_math_editor`` completed its
Phase 10 source qualification and is enabled here; the permanent flag remains
its emergency kill switch.
The proven path stays behind each flag as its kill switch: a flag switched
off -- in the settings file or through ``MONOLITH_FEATURES`` -- runs it
exactly as it ran before the sheet.

WHERE A FLAG'S VALUE COMES FROM, last one winning:
  1. its default (above);
  2. the settings file's ``features`` object (monolith_core.settings),
     applied by the app at launch through ``configure``;
  3. the ``MONOLITH_FEATURES`` environment variable -- a comma-separated
     list of names, each optionally prefixed ``+`` (on, the same as no
     prefix) or ``-`` (off), e.g. ``scheduler,-artifact_store`` -- so a test
     run can switch a path without touching the user's settings.
An unknown name is ignored wherever it appears.

READ ONCE.  The app configures the flags at launch, before any subsystem is
constructed, and each subsystem reads its flag when it is constructed: a
cache architecture switched in the middle of a session would strand what the
old one holds.  ``configure`` may be called again (a test, a harness); what
was constructed before it keeps the value it read.
"""

import os

ENV_VAR = "MONOLITH_FEATURES"

ARTIFACT_STORE = "artifact_store"
DISK_ARTIFACTS = "disk_artifacts"
SCHEDULER = "scheduler"
INCREMENTAL_COMPILE = "incremental_compile"
INLINE_MATH_EDITOR = "inline_math_editor"

# name -> (default, the build-sheet phase that puts a path behind it).
_FLAGS = {
    ARTIFACT_STORE: (True, 1),
    DISK_ARTIFACTS: (True, 2),
    SCHEDULER: (True, 3),
    INCREMENTAL_COMPILE: (True, 4),
    INLINE_MATH_EDITOR: (True, 10),
}


def names():
    """Every flag's name, in the order of the phases that use them."""
    return tuple(sorted(_FLAGS, key=lambda n: (_FLAGS[n][1], n)))


def default(name):
    """The default of the flag ``name`` (KeyError for an unknown flag)."""
    return _FLAGS[name][0]


def phase(name):
    """The build-sheet phase whose new path the flag ``name`` switches."""
    return _FLAGS[name][1]


def parse_env(text):
    """``MONOLITH_FEATURES``-style ``text`` as ``{name: bool}``, unknown
    names left out (see the module docstring for the syntax).  Never
    raises."""
    out = {}
    if not isinstance(text, str):
        return out
    for token in text.split(","):
        token = token.strip()
        if not token:
            continue
        value = True
        if token[0] in "+-":
            value = token[0] == "+"
            token = token[1:].strip()
        if token in _FLAGS:
            out[token] = value
    return out


def _settings_values(values):
    """The well-formed entries of a settings ``features`` value -- a mapping
    or an iterable of ``(name, bool)`` pairs -- as ``{name: bool}``: a
    known name with a real boolean.  Never raises."""
    if isinstance(values, dict):
        items = list(values.items())
    else:
        try:
            items = list(values or ())
        except TypeError:
            items = []
    out = {}
    for item in items:
        try:
            name, value = item
        except (TypeError, ValueError):
            continue
        if name in _FLAGS and isinstance(value, bool):
            out[name] = value
    return out


def _resolve(settings_values, env_text):
    state = {name: spec[0] for name, spec in _FLAGS.items()}
    state.update(_settings_values(settings_values))
    state.update(parse_env(env_text))
    return state


_state = _resolve((), os.environ.get(ENV_VAR))


def configure(settings_values=()):
    """Resolve every flag from its default, ``settings_values`` (the
    settings file's ``features``) and the ``MONOLITH_FEATURES`` environment
    variable as it stands now (see the module docstring).  Returns the
    resolved values."""
    global _state
    _state = _resolve(settings_values, os.environ.get(ENV_VAR))
    return dict(_state)


def enabled(name):
    """Whether the flag ``name`` is on (KeyError for an unknown flag: asking
    for one is a programming error)."""
    return _state[name]


def state():
    """Every flag's value now, by name."""
    return dict(_state)


__all__ = ("ENV_VAR", "ARTIFACT_STORE", "DISK_ARTIFACTS", "SCHEDULER",
           "INCREMENTAL_COMPILE", "INLINE_MATH_EDITOR", "names", "default",
           "phase", "parse_env", "configure", "enabled", "state")
