#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_qt.assistant_controller -- research-assistant main-thread glue
================================================================================

The Qt-side coordinator for the research/citation assistant.  It is the only
object that talks to the research engine, and it is modeled on
``monolith_qt.voice_controller``'s shape: construct once, attach the view, drive
it with a single ``QTimer``, and tear it down cleanly on window close.

ROLE (mirrors the Constitution: MVC + command pattern + engine isolation)
-------------------------------------------------------------------------
- ENGINE ISOLATION: the controller *owns* a ``ResearchProxy`` (the single public
  entry point to the federated engine, the research-subsystem counterpart of
  ``CompilerProxy``).  The panel never touches the proxy or the engine; it talks
  only to this controller.  The controller never touches the engine's internals;
  it only submits/polls through the proxy.
- COMMAND PATTERN / INPUT AGNOSTICISM: the assistant's actions are exposed as
  ``ASSISTANT_*`` registry commands so a keyboard shortcut, the panel, and (in
  future) voice all drive the same code path -- exactly as ``TOGGLE_VOICE`` does
  for voice.  The command classes live in ``monolith_qt.commands`` (Batch B Step
  3); this controller self-registers them, lazily and guarded, just like
  ``VoiceController._register_toggle_command``.
- §4 PERFORMANCE: the proxy already runs every federated search on its OWN
  background thread, so ``poll_result()`` is non-blocking.  The ``QTimer`` tick
  is a fast main-thread *drain* only -- no network or blocking call ever runs on
  the UI thread.  The timer runs only while a search is outstanding and goes
  idle otherwise (an O(1) "nothing to do" check, never a busy loop).

THE PANEL (THE VIEW) -- a duck-typed surface, attached after construction
-------------------------------------------------------------------------
This controller is built before the panel exists (Batch B builds the controller
first), so it never imports the panel class.  ``attach_panel`` wires a view that
is expected to provide:

    query_inputs() -> dict      at minimum {"text": str, "sources": seq|None};
                                may also carry "max_results", "year_from",
                                "year_to", "open_access_only", "sort"
    set_searching(flag: bool)   show/hide the in-progress indicator
    display_results(response)   render SearchResponse.papers
    display_errors(pairs)       [(source, message), ...] per-source failures
    display_status(text: str)   the panel's status/error line
    focus_search_box()          put the keyboard cursor in the search box
    clear_results()             empty the results list

Every call into the panel is guarded, so a view that raises can never break a
search or the controller.

STALE RESULTS
-------------
Each search records the request id returned by ``proxy.submit``.  The poll drains
every ready ``(request_id, SearchResponse)`` and delivers ONLY the one whose id
matches the active request; any result from a superseded search is discarded.
Starting a new search supersedes an in-flight one (its late result is dropped on
arrival), and ``clear()`` abandons the active request entirely.

NO-ERROR / GRACEFUL-DEGRADATION CONTRACT
----------------------------------------
``ResearchConfig.load`` never raises, so the proxy normally always builds; even
so, construction is guarded -- a failure degrades to an *unavailable* assistant
(``is_available()`` is False, searches report it on the status line) rather than
crashing the app.  With no sources enabled, or a source subset that resolves to
nothing, a search reports that on the status line instead of fanning out empty.

THREADING
---------
All of ``search``/``clear``/``_poll`` run on the main (GUI) thread; the only
cross-thread boundary is the proxy's internal, thread-safe queues.  No lock is
needed here because ``_active_req_id`` is read and written on the main thread
only.
================================================================================
"""

from PySide6.QtCore import QTimer

from monolith_core.research_model import SearchQuery, SORT_RELEVANCE
from monolith_core.research_config import (
    SEARCH_SOURCE_IDS, SOURCE_LABELS, ResearchConfig,
)


# Poll cadence while a search is outstanding.  The proxy does the work off the
# UI thread; this only governs how promptly a finished result is drained, so a
# value in the 50-100 ms band is responsive without being a busy loop.
_DEFAULT_POLL_MS = 75


class AssistantController:
    """Main-thread coordinator for the research assistant.  Construct once with
    the command registry, attach the panel via :meth:`attach_panel`, and stop it
    in the window's ``closeEvent`` via :meth:`shutdown`."""

    def __init__(self, registry, status_setter=None, proxy=None,
                 parent=None, poll_ms=_DEFAULT_POLL_MS):
        self._registry = registry
        # A safe default so the app status bar is optional (mirrors
        # VoiceController): callers in tests can omit it entirely.
        self._status = status_setter or (lambda _m: None)
        try:
            self._poll_ms = max(10, int(poll_ms))
        except (TypeError, ValueError):
            self._poll_ms = _DEFAULT_POLL_MS

        # Engine isolation with LAZY construction. An injected proxy (tests) is
        # used as-is and never rebuilt or torn down. In production the proxy is
        # NOT built here: _ensure_proxy builds it on the first search and the
        # controller retains that single instance until shutdown.  Retention is
        # required because ResearchProxy owns the bounded, success-only result
        # cache; rebuilding it after every request silently discarded that
        # cache and its configuration fingerprint. _owns_proxy records that we
        # built (and therefore may tear down) the proxy, so an injected test
        # proxy is left intact.
        self._owns_proxy = proxy is None
        self._proxy = proxy

        self._panel = None
        self._active_req_id = None
        self._closed = False

        # Single-shot poll timer, re-armed each cycle while a search is
        # outstanding, owned by ``parent`` so its lifetime is tied to the
        # window -- the exact pattern VoiceController uses.
        self._timer = QTimer(parent)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._poll)

        # Self-register the ASSISTANT_* commands.  Lazy + guarded exactly like
        # VoiceController: the command classes are added to monolith_qt.commands
        # in Batch B Step 3, so until then the import fails and this is a silent
        # no-op (the panel and shortcut simply have nothing to dispatch yet).
        self._register_commands()

    # -- command self-registration ------------------------------------------

    def _register_commands(self):
        try:
            from monolith_qt.commands import (
                AssistantSearchCommand,
                AssistantFocusCommand,
                AssistantClearCommand,
            )
        except Exception:
            return
        try:
            self._registry.register(
                "ASSISTANT_SEARCH", AssistantSearchCommand(self, self._status))
            self._registry.register(
                "ASSISTANT_FOCUS", AssistantFocusCommand(self, self._status))
            self._registry.register(
                "ASSISTANT_CLEAR", AssistantClearCommand(self, self._status))
        except Exception:
            pass

    # -- view attachment -----------------------------------------------------

    def attach_panel(self, panel):
        """Attach the assistant panel (the view).  See the module docstring for
        the small duck-typed surface the panel is expected to provide."""
        self._panel = panel

    # -- queries the panel / commands ask ------------------------------------

    def is_available(self):
        """True when a search can run, WITHOUT building the proxy.

        When a proxy exists (an injected test proxy, or a production proxy
        currently resident for an in-flight or just-finished search), the
        assistant is available. When dormant (production, proxy not yet built or
        already torn down), it is available iff we own the proxy and so can build
        it on demand -- the proxy nearly always builds (``ResearchConfig.load``
        never raises), so this matches the eager behaviour. False once closed, or
        when a proxy was injected as ``None`` (the deliberately-unavailable
        controller)."""
        if self._closed:
            return False
        if self._proxy is not None:
            return True
        return self._owns_proxy

    def enabled_sources(self):
        """The sources that will actually be queried -- those both enabled in
        config AND backed by an adapter in this build -- computed WITHOUT building
        the proxy.

        When a proxy is resident its own answer is authoritative (unchanged).
        When dormant, the identical set is derived construction-free: the light
        searchable-source catalog (``research_config.SEARCH_SOURCE_IDS``)
        intersected with the config's enabled sources (``ResearchConfig.load``),
        which is exactly what ``ResearchProxy.enabled_sources`` computes -- so the
        panel can populate its source toggles and ``search_query`` can gate while
        the engine (and its adapters) stay UNIMPORTED and the engine thread stays
        dormant. Empty on any fault or when closed."""
        if self._closed:
            return ()
        proxy = self._proxy
        if proxy is not None:
            try:
                return tuple(proxy.enabled_sources())
            except Exception:
                return ()
        try:
            registered = set(SEARCH_SOURCE_IDS)
            return tuple(s for s in ResearchConfig.load().enabled_sources()
                         if s in registered)
        except Exception:
            return ()

    def source_labels(self):
        """A copy of the source-id -> human-label map, for the panel's toggle
        checkboxes."""
        return dict(SOURCE_LABELS)

    # -- actions -------------------------------------------------------------

    def search(self):
        """Read the attached panel's inputs, build a :class:`SearchQuery`, and
        run it.  The panel's Search action and the ``ASSISTANT_SEARCH`` command
        both funnel through here.  No-op (with a status message) when no panel
        is attached."""
        panel = self._panel
        if panel is None:
            self._status_line("Research panel is not ready")
            return None
        try:
            inputs = panel.query_inputs() or {}
        except Exception:
            inputs = {}
        return self.search_query(
            inputs.get("text", ""),
            sources=inputs.get("sources"),
            max_results=inputs.get("max_results"),
            year_from=inputs.get("year_from"),
            year_to=inputs.get("year_to"),
            open_access_only=inputs.get("open_access_only", False),
            sort=inputs.get("sort", SORT_RELEVANCE),
        )

    def search_query(self, text, *, sources=None, max_results=None,
                     year_from=None, year_to=None, open_access_only=False,
                     sort=SORT_RELEVANCE):
        """Build and submit a :class:`SearchQuery` directly -- the panel-free
        path used by the ``ASSISTANT_SEARCH`` command and by tests.  Returns the
        request id, or ``None`` when the search could not be started."""
        if not self.is_available():
            self._status_line("Research assistant unavailable")
            return None

        active_sources = self.enabled_sources()
        if not active_sources:
            self._status_line("No research sources are enabled")
            return None

        # SearchQuery validates/clamps every field, so a malformed input from
        # the panel can never reach an adapter in a bad state.  Pass
        # max_results only when supplied, so the model's own default applies
        # otherwise (no magic number duplicated here).
        kwargs = {
            "sources": sources,
            "year_from": year_from,
            "year_to": year_to,
            "open_access_only": open_access_only,
            "sort": sort,
        }
        if max_results is not None:
            kwargs["max_results"] = max_results
        query = SearchQuery(text, **kwargs)

        if query.is_empty():
            self._status_line("Enter a search query")
            return None

        # If the query restricts the fan-out to a subset of sources, make sure
        # at least one of them is actually enabled/available; otherwise the
        # search would resolve to nothing and look like a silent "no results".
        if query.sources:
            wanted = set(query.sources)
            effective = [s for s in active_sources if s in wanted]
            if not effective:
                self._status_line("Selected sources are unavailable")
                return None
        else:
            effective = list(active_sources)

        # First real use: build the proxy now (constructs AsyncResearchEngine and
        # starts its worker thread). No research thread existed before this point.
        proxy = self._ensure_proxy()
        if proxy is None:
            self._status_line("Research assistant unavailable")
            return None
        try:
            req_id = proxy.submit(query)
        except Exception as ex:
            self._status_line("Search could not start: %s" % ex)
            return None
        if req_id is None:
            # N-14 (2026-09-11 audit) fix: submit() now reports a
            # shut-down engine this same way (see AsyncResearchEngine.
            # submit's own docstring) instead of never returning None at
            # all -- treated exactly like this method's other "nothing
            # was actually submitted" cases above, rather than proceeding
            # to show a search in progress that will never resolve.
            self._status_line("Research assistant unavailable")
            return None

        self._active_req_id = req_id
        self._set_searching(True)
        n = len(effective)
        self._status_line(
            "Searching %d source%s\u2026" % (n, "" if n == 1 else "s"))
        self._schedule()
        return req_id

    def focus_search(self):
        """Put the keyboard focus in the panel's search box (the
        ``ASSISTANT_FOCUS`` command target)."""
        self._call_panel("focus_search_box")

    def clear(self):
        """Clear the results, errors, and status together as one state
        transition; abandon any in-flight search.  A late result from the
        abandoned request is ignored on arrival (id mismatch).

        L-09 (2026-09-07 audit): previously left the panel's per-source
        error line showing whatever was last displayed by _deliver --
        clear_results empties the results list and _status_line("Cleared")
        replaces the STATUS line, but neither one is the errors line
        (display_errors, a separate panel widget). Clearing errors here,
        the same way _deliver already does when a fresh search's response
        carries none, closes that gap without a second, independently-
        written notion of "no errors" -- display_errors([]) is the exact
        call _deliver makes for an error-free response."""
        self._active_req_id = None
        self._stop_timer()
        self._set_searching(False)
        self._call_panel("clear_results")
        self._call_panel("display_errors", [])
        self._status_line("Cleared")

    def insert_citation(self, paper):
        """Insert a citation chip for ``paper`` at the caret -- the panel's
        per-result Insert action.  Routes through the ``INSERT_CITATION``
        registry command so the library update + document mutation live in
        one place (monolith_qt.commands).  A missing paper or a dispatch
        fault is swallowed so a panel click can never take the window down."""
        if paper is None:
            return
        try:
            self._registry.dispatch("INSERT_CITATION", paper=paper)
        except Exception:
            pass

    # -- poll (main thread) --------------------------------------------------

    def _poll(self):
        # Invariant: the timer runs iff a request is still outstanding.  Make
        # the idle transition explicit on every exit path rather than relying
        # on single-shot auto-stop, so the invariant holds even if the timer's
        # mode is ever changed.
        if self._active_req_id is None:
            self._stop_timer()
            return
        delivered = self._drain()
        if self._active_req_id is not None and not delivered:
            # Still waiting for our result -> keep polling.
            self._schedule()
        else:
            # Delivered (or abandoned mid-drain) -> the search is over: go
            # idle.  The controller-owned proxy remains alive until shutdown so
            # its bounded result cache survives across searches.
            self._stop_timer()

    def _drain(self):
        """Pop every ready ``(request_id, SearchResponse)`` from the proxy.
        Deliver the one matching the active request; discard any stale result
        from a superseded search.  Returns True iff the active result was
        delivered this cycle."""
        proxy = self._proxy
        if proxy is None:
            return False
        delivered = False
        while True:
            try:
                item = proxy.poll_result()
            except Exception:
                break
            if item is None:
                break
            try:
                req_id, response = item
            except (TypeError, ValueError):
                # Malformed item -> skip it; never let it abort the drain.
                continue
            if req_id == self._active_req_id:
                self._active_req_id = None
                self._deliver(response)
                delivered = True
                # Keep draining so any trailing stale results are discarded.
        return delivered

    def _deliver(self, response):
        """Hand a matched :class:`SearchResponse` to the panel and summarise it
        on the status line."""
        self._set_searching(False)
        self._call_panel("display_results", response)

        try:
            errors = list(response.errors())
        except Exception:
            errors = []
        self._call_panel("display_errors", errors)

        try:
            papers = list(getattr(response, "papers", []) or [])
        except Exception:
            papers = []
        try:
            ok = list(response.ok_sources())
        except Exception:
            ok = []

        n = len(papers)
        if n == 0:
            if errors and not ok:
                self._status_line("No results \u2014 every source failed")
            else:
                self._status_line("No results")
            return
        msg = "%d result%s" % (n, "" if n == 1 else "s")
        if errors:
            e = len(errors)
            msg += " (%d source%s unavailable)" % (e, "" if e == 1 else "s")
        self._status_line(msg)

    # -- lifecycle -----------------------------------------------------------

    def _ensure_proxy(self):
        """Build the research proxy on first real use and return it.

        Production only: ``ResearchProxy()`` -- which constructs
        ``AsyncResearchEngine`` and starts its worker thread -- is deferred to
        here, so no research thread exists until a search is actually run.
        Idempotent: an already-built proxy is returned unchanged. Returns ``None``
        on a build failure or when the controller does not own the proxy (an
        injected proxy set to ``None`` is never fabricated). Guarded, the same
        fail-safe the eager construction had."""
        if self._proxy is not None:
            return self._proxy
        if not self._owns_proxy:
            return None
        try:
            # Deferred import: pulling in research_engine here (rather than at
            # module load) keeps the engine and its dozen source_* adapters
            # UNIMPORTED until the first real search -- the module top no longer
            # drags them into app startup.
            from monolith_core.research_engine import ResearchProxy
            self._proxy = ResearchProxy()
        except Exception:
            self._proxy = None
        return self._proxy

    def _teardown_proxy(self):
        """Stop and release the controller-owned proxy during final shutdown.

        Only a proxy WE built is torn down -- an injected test proxy is left
        intact (``_owns_proxy`` is False for injected proxies). Guarded and
        idempotent (a ``None`` proxy is a no-op), and it only releases the
        proxy, never touching poll/request state."""
        if not self._owns_proxy:
            return
        proxy = self._proxy
        if proxy is not None:
            stopped = proxy.shutdown()
            complete = getattr(proxy, "shutdown_complete", None)
            if callable(complete):
                stopped = bool(complete())
            elif stopped is None:
                # Compatibility for injected synchronous proxies whose
                # shutdown contract predates the explicit postcondition.
                stopped = True
            if not stopped:
                raise RuntimeError(
                    "research proxy worker did not terminate before timeout")
            self._proxy = None

    def shutdown(self):
        """Stop polling and definitively shut the proxy worker down.

        Called from the window's final-close gate alongside the other owned
        workers.  An incomplete teardown is intentionally observable: the
        proxy reference remains owned and a later close-gate pass retries it.

        CPQ-L2 (Phase 2 audit): this used to restate _teardown_proxy()'s
        proxy-stopping logic inline, and the restatement DROPPED its
        ``if not self._owns_proxy: return`` guard -- so shutdown() called
        proxy.shutdown() on an INJECTED, externally owned proxy (a test
        harness's own proxy, or any future caller providing one), which
        _teardown_proxy() itself has always correctly refused to touch.
        Delegating to _teardown_proxy() removes the duplicate logic and the
        bug in the same stroke: there is now exactly one place that decides
        whether this controller may shut a proxy down."""
        self._closed = True
        self._active_req_id = None
        self._stop_timer()
        self._teardown_proxy()

    def shutdown_complete(self):
        if not self._closed or self._timer.isActive():
            return False
        if not self._owns_proxy or self._proxy is None:
            return True
        complete = getattr(self._proxy, "shutdown_complete", None)
        return bool(complete()) if callable(complete) else False

    # -- internals -----------------------------------------------------------

    def _schedule(self):
        try:
            self._timer.start(self._poll_ms)
        except Exception:
            pass

    def _stop_timer(self):
        try:
            self._timer.stop()
        except Exception:
            pass

    def _set_searching(self, flag):
        self._call_panel("set_searching", bool(flag))

    def _status_line(self, msg):
        # Mirror the message to BOTH the app status bar (like VoiceController)
        # and the panel's own status/error line.  Both are guarded so a status
        # sink that raises can never break a search.
        try:
            self._status(msg)
        except Exception:
            pass
        self._call_panel("display_status", msg)

    def _call_panel(self, method, *args):
        panel = self._panel
        if panel is None:
            return
        fn = getattr(panel, method, None)
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:
            pass


__all__ = ("AssistantController",)
