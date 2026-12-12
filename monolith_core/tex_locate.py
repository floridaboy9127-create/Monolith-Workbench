"""monolith_core.tex_locate -- the ONE TeX-tree file locator.

Every subsystem that needs a file from Monolith's package-local TeX resources
or the installed TeX distribution
(hyphenation patterns, Latin Modern OTF cuts, TFM metrics, the
``mylatexformat`` package) previously carried its own private ``_kpsewhich``
wrapper.  Four copies had grown three different contracts: some returned a
path, one returned a bool; one bounded the child with a timeout and resolved
the binary with ``shutil.which``, the other three did neither -- so a
``kpsewhich`` that blocked (a MiKTeX on-the-fly-install prompt, a damaged
``ls-R`` database) blocked the caller for ever, and three of those callers ran
on the UI thread during window construction.

This module is the single implementation those callers now share. An exact
package-local file is authoritative and returned before any external lookup;
all other requests retain the established bounded ``kpsewhich`` path.

Contract
--------
- ``kpsewhich(name)``       -> absolute path (str) or ``None``.
- ``kpsewhich_many(names)`` -> ``{basename: path}`` for every file found.
- ``kpsewhich_exists(name)``-> ``bool``.
- ``kpsewhich_format(program, name)`` -> the path of the format file
  ``name`` the engine ``program`` (``pdftex``, ``xetex``) loads, or ``None``.
- ``prime_locations(names)`` -> locate a startup set in one child process and
  retain its answers for the rest of this process.
- ``prime_location_groups(groups)`` -> locate representative files, validate
  named siblings in their directories, then exactly query any remainder.

Every call is FAIL-SAFE and BOUNDED:

- the binary is resolved once via ``shutil.which`` and cached; with no
  ``kpsewhich`` on PATH every call returns its empty value at once, spawning
  nothing;
- ``stdin`` is ``DEVNULL`` so a child can never wait on console input;
- a hard ``timeout_s`` (default ``DEFAULT_TIMEOUT_S``) is passed to
  ``subprocess.run``, which kills the child on expiry -- an expired call
  returns its empty value and the caller falls back exactly as it would with
  no TeX tree at all;
- any other failure (``OSError``, decode error, a non-zero exit with no
  output) likewise yields the empty value, never an exception.

Windows: ``CREATE_NO_WINDOW`` keeps a console-less launch (``pythonw``) from
popping a black console for the child; on other platforms the flag is 0 and a
no-op.

Pure stdlib.  No Qt, no other monolith_core import, no side effects beyond
the cached ``shutil.which`` lookup and the explicitly requested, process-local
location prime. Package-local files are validated regular files below
``monolith_core/resources/tex``; requests containing directory components are
never redirected into that directory.
"""

import os
import shutil
import subprocess

from .quiet_process import quiet_startupinfo
import threading

__all__ = [
    "DEFAULT_TIMEOUT_S",
    "kpsewhich",
    "kpsewhich_many",
    "kpsewhich_exists",
    "kpsewhich_format",
    "kpsewhich_binary",
    "prime_location_groups",
    "prime_locations",
    "reset_binary_cache",
]

# Upper bound on how long any single kpsewhich child may run.  A healthy
# kpsewhich answers in milliseconds even for a batch of names; fifteen seconds
# is generous for a cold disk cache and short enough that a wedged child can
# never be mistaken for a hung application.
DEFAULT_TIMEOUT_S = 15.0

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Application-owned TeX resources live beside Core so every consumer resolves
# them through this one locator. Existing face/package owners still choose the
# requested filenames; this directory is data, not a second selection policy.
_BUNDLED_TEX_ROOT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "resources", "tex")

_UNRESOLVED = object()
_binary_lock = threading.Lock()
_binary = _UNRESOLVED

# Default-environment file locations learned by ``prime_locations``.  Startup
# needs the hyphenation pattern and two large TFM sets; asking for those sets in
# three separate children makes process creation and TeX-tree initialization the
# dominant launch cost on Windows.  The prime performs one union query and the
# existing single/batch APIs consume its answers without another child.  This is
# deliberately process-local: every launch revalidates against the current TeX
# tree, so changing a TeX installation cannot leave a persistent stale path.
_location_lock = threading.Lock()
_location_cache = {}


def _validated_path(name, path):
    """Return one exact regular-file path whose basename matches ``name``."""
    if not isinstance(path, str) or not path.strip():
        return None
    try:
        candidate = os.path.abspath(path.strip())
        matches = (
            os.path.normcase(os.path.basename(candidate))
            == os.path.normcase(os.path.basename(name)))
    except (OSError, TypeError, ValueError):
        return None
    if not matches:
        return None
    try:
        if not os.path.isfile(candidate):
            return None
    except OSError:
        return None
    return candidate


def _bundled_file(name):
    """Return one exact package-local basename request, or ``None``.

    Explicit paths and traversal-like requests keep their external lookup
    semantics and can never be redirected into package data.
    """
    if not isinstance(name, str) or not name:
        return None
    try:
        basename = os.path.basename(name)
    except (OSError, TypeError, ValueError):
        return None
    if basename != name or basename in ("", ".", ".."):
        return None
    return _validated_path(name, os.path.join(_BUNDLED_TEX_ROOT, basename))


def kpsewhich_binary():
    """The resolved ``kpsewhich`` executable path, or ``None`` when it is not
    on PATH.  Resolved once per process and cached (thread-safe)."""
    global _binary
    if _binary is _UNRESOLVED:
        with _binary_lock:
            if _binary is _UNRESOLVED:
                _binary = shutil.which("kpsewhich")
    return _binary


def reset_binary_cache():
    """Forget the cached executable path so the next call re-resolves it
    (for tests, or after the user installs / removes a TeX distribution
    while the application is running)."""
    global _binary
    with _binary_lock:
        _binary = _UNRESOLVED
    with _location_lock:
        _location_cache.clear()


def _cached_location(name):
    """Return ``(known, path)`` for a default-environment lookup."""
    with _location_lock:
        if name in _location_cache:
            return True, _location_cache[name]
    return False, None


def _remember_locations(names, found):
    """Record one completed batch's found and not-found answers."""
    with _location_lock:
        for name in names:
            _location_cache[name] = found.get(os.path.basename(name))


def _run_result(args, timeout_s, env=None):
    """Run ``kpsewhich`` and return its ``CompletedProcess``, or ``None`` on
    a launch/timeout/decode failure.

    ``env`` is the child's environment: ``None`` (the default) inherits this
    process's environment unchanged, exactly as before -- so every existing
    caller is unaffected -- while a caller that must bound where Kpathsea
    searches passes one (``latex_security.hardened_tex_environment``), under
    which Kpathsea falls back to the installed distribution's own trees."""
    binary = kpsewhich_binary()
    if binary is None:
        return None
    try:
        timeout = float(timeout_s)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_S
    if not timeout > 0.0:
        timeout = DEFAULT_TIMEOUT_S
    try:
        return subprocess.run(
            [binary, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_NO_WINDOW,
            startupinfo=quiet_startupinfo(),
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _run(args, timeout_s, env=None):
    """Run ``kpsewhich`` with ``args`` and return its stdout text, or ``None``
    on any failure (no binary, timeout, OSError, decode failure)."""
    completed = _run_result(args, timeout_s, env=env)
    if completed is None:
        return None
    return completed.stdout or ""


def kpsewhich(name, timeout_s=DEFAULT_TIMEOUT_S, env=None):
    """Locate one file in the TeX tree.  Returns its path, or ``None``.
    ``env`` is passed through to the child (see :func:`_run`)."""
    if not name or not isinstance(name, str):
        return None
    bundled = _bundled_file(name)
    if bundled:
        return bundled
    if env is None:
        known, path = _cached_location(name)
        if known:
            return path
    out = _run([name], timeout_s, env=env)
    if out is None:
        return None
    path = out.strip()
    return path or None


def kpsewhich_many(names, timeout_s=DEFAULT_TIMEOUT_S, env=None):
    """Locate several files in ONE kpsewhich call.

    Returns ``{basename: path}`` for every file kpsewhich found.  kpsewhich
    prints one path per located file and OMITS files it cannot find (no blank
    line), so results are matched back to requests by basename, never by line
    position -- a missing file is simply absent from the dict, which callers
    treat as ``None``, identical to the single-name locator.  Any failure
    yields ``{}``.
    """
    wanted = list(dict.fromkeys(
        n for n in (names or ()) if n and isinstance(n, str)))
    if not wanted:
        return {}
    found = {}
    external = []
    for name in wanted:
        bundled = _bundled_file(name)
        if bundled:
            found[os.path.basename(name)] = bundled
        else:
            external.append(name)
    unresolved = []
    if env is None:
        for name in external:
            known, path = _cached_location(name)
            if known:
                if path:
                    found[os.path.basename(name)] = path
            else:
                unresolved.append(name)
    else:
        unresolved = external
    if not unresolved:
        return found
    out = _run(unresolved, timeout_s, env=env)
    if out is None:
        return found
    newly_found = {}
    for line in out.splitlines():
        path = line.strip()
        if path:
            newly_found[os.path.basename(path)] = path
    found.update(newly_found)
    return found


def prime_locations(names, timeout_s=DEFAULT_TIMEOUT_S):
    """Locate ``names`` in one default-environment ``kpsewhich`` process.

    The complete answer, including files not found by this completed batch, is
    retained only for this Python process.  Later :func:`kpsewhich` and
    :func:`kpsewhich_many` calls therefore preserve their contracts while
    avoiding repeated startup children.  A child failure (``None`` from
    :func:`_run`) records nothing, so the ordinary call sites retain their
    established retry/fallback behaviour.
    """
    wanted = list(dict.fromkeys(
        n for n in (names or ()) if n and isinstance(n, str)))
    if not wanted:
        return {}
    cached = {}
    external = []
    for name in wanted:
        bundled = _bundled_file(name)
        if bundled:
            cached[os.path.basename(name)] = bundled
        else:
            external.append(name)
    unresolved = []
    for name in external:
        known, path = _cached_location(name)
        if known:
            if path:
                cached[os.path.basename(name)] = path
        else:
            unresolved.append(name)
    if not unresolved:
        return cached
    completed = _run_result(unresolved, timeout_s, env=None)
    if completed is None:
        return cached
    out = completed.stdout or ""
    found = {}
    for line in out.splitlines():
        path = line.strip()
        if path:
            found[os.path.basename(path)] = path
    # A zero exit means the complete batch answer is authoritative, including
    # absences.  A non-zero exit can still have produced useful paths, but its
    # omissions may reflect a transient TeX setup fault; retain only successes
    # so the existing callers can retry the unresolved names.
    if completed.returncode == 0:
        _remember_locations(unresolved, found)
    else:
        with _location_lock:
            for name in unresolved:
                path = found.get(os.path.basename(name))
                if path:
                    _location_cache[name] = path
    cached.update(found)
    return cached


def prime_location_groups(groups, timeout_s=DEFAULT_TIMEOUT_S):
    """Prime files that are installed in shared directories efficiently.

    ``groups`` is an iterable of ``(representative_name, sibling_names)``.
    Representatives are resolved in one :func:`prime_locations` call.  Each
    requested sibling is then accepted only when a regular file with that exact
    basename exists beside its representative.  Any name not established that
    way is passed to :func:`prime_locations` for an ordinary exact TeX-tree
    lookup, preserving correctness on distributions whose layout differs.

    The resulting mapping and process-local cache have the same basename-to-
    path contract as :func:`prime_locations`.  A failed representative query
    does not suppress the exact fallback.
    """
    normalized = []
    for representative, siblings in (groups or ()):
        if not representative or not isinstance(representative, str):
            continue
        members = tuple(dict.fromkeys(
            name for name in (siblings or ())
            if name and isinstance(name, str)))
        normalized.append((representative, members))
    if not normalized:
        return {}

    result = prime_locations(
        [representative for representative, _members in normalized],
        timeout_s=timeout_s)
    with _location_lock:
        representative_paths = {
            representative: (
                result.get(os.path.basename(representative))
                or _location_cache.get(representative))
            for representative, _members in normalized
        }

    for representative, members in normalized:
        representative_path = representative_paths.get(representative)
        if not representative_path:
            continue
        directory = os.path.dirname(representative_path)
        for name in members:
            candidate = os.path.join(directory, os.path.basename(name))
            if os.path.isfile(candidate):
                with _location_lock:
                    _location_cache[name] = candidate
                result[os.path.basename(name)] = candidate

    unresolved = []
    for _representative, members in normalized:
        for name in members:
            known, path = _cached_location(name)
            if not known or not path:
                unresolved.append(name)
    result.update(prime_locations(unresolved, timeout_s=timeout_s))
    return result


def kpsewhich_exists(name, timeout_s=DEFAULT_TIMEOUT_S, env=None):
    """True when kpsewhich can locate ``name``.  ``env`` is passed through to
    the child (see :func:`_run`)."""
    return kpsewhich(name, timeout_s, env=env) is not None


def kpsewhich_format(program, name, timeout_s=DEFAULT_TIMEOUT_S, env=None):
    """Locate the format file ``name`` (e.g. ``pdflatex.fmt``) as the engine
    ``program`` (e.g. ``pdftex``) finds it -- ``kpsewhich -engine=<program>
    <name>``, the lookup a format search needs, since formats live in
    per-engine directories.  Returns its path, or ``None``."""
    if not name or not isinstance(name, str):
        return None
    if not program or not isinstance(program, str):
        return None
    out = _run(["-engine=" + program, name], timeout_s, env=env)
    if out is None:
        return None
    path = out.strip()
    return path or None
