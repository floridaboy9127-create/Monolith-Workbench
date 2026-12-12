#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.research_http -- HTTP layer + source-adapter base
================================================================================

The single networking primitive for the research subsystem, built on Python's
standard library (urllib) so the assistant adds NO third-party dependency.  It
provides:

    HttpError                a typed error carrying status + message
    build_user_agent(cfg)    a polite, identifying User-Agent string
    http_get_json(...)       GET -> parsed JSON dict (with bounded retry)
    http_get_bytes(...)      GET -> raw bytes (for Atom/XML sources)
    SourceAdapter            the abstract base every source implements

No GUI, no model mutation.  Adapters are pure request/parse units: given a
SearchQuery and a ResearchConfig they return a SourceResult (Phase R0 model),
never raising into the caller -- every failure is captured into the result so
the federation engine (Phase R2) can report partial success honestly.

ROBUSTNESS
----------
- Per-request timeout (seconds) is always supplied; a hung host cannot stall a
  search.
- Transient statuses (429 Too Many Requests, 500/502/503/504) are retried with
  exponential backoff, honoring a Retry-After header when present.
- A descriptive User-Agent with the configured contact email routes us through
  providers' faster "polite" pools (Crossref/OpenAlex/Unpaywall) and is simple
  good-citizen behavior everywhere else.
================================================================================
"""

import abc
import math
import ssl
import sys
import json
import time
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request


# Build version string surfaced in the User-Agent. Kept local so the network
# layer needs nothing from the GUI package.
_CLIENT_NAME = "Monolith-Research"
_CLIENT_VERSION = "1.0"

# Statuses worth retrying: rate-limit + transient server errors.
_RETRYABLE_STATUS = frozenset((429, 500, 502, 503, 504))
_DEFAULT_RETRIES = 2
_BACKOFF_BASE_S = 0.8
_MAX_BACKOFF_S = 8.0
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class HttpError(Exception):
    """Network/HTTP failure with an optional HTTP status code.

    `is_timeout` flags a read/connect timeout specifically: timeouts are not
    retried (retrying with the same budget only lengthens the wait), whereas
    429/5xx and transient connection errors are."""

    def __init__(self, message, status=None, is_timeout=False,
                 retry_after=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.is_timeout = bool(is_timeout)
        # Server-advised wait before retrying (seconds), parsed from a
        # Retry-After header when the provider sent one; None otherwise.
        self.retry_after = retry_after

    def __str__(self):
        if self.status is not None:
            return f"HTTP {self.status}: {self.message}"
        return self.message


# Server-authentication EKU OID; a CA in the Windows store is usable as a trust
# anchor for TLS when it carries this purpose (or is trusted for all purposes).
_SERVER_AUTH_OID = "1.3.6.1.5.5.7.3.1"


def _build_ssl_context():
    """A TLS context that trusts what the host OS trusts, with verification
    always ON (never an insecure bypass).

    Why this exists: some providers (notably export.arxiv.org) present a chain
    whose issuer is not in Python's bundled CA paths on Windows, yielding
    'unable to get local issuer certificate' even though the browser/OS trust
    it. We start from the default context, opportunistically add certifi's
    bundle when it is installed (no hard dependency), and on Windows load the
    system ROOT and intermediate CA stores so an OS-trusted chain verifies.
    """
    try:
        ctx = ssl.create_default_context()
    except Exception:
        return None  # fall back to urlopen's own default context

    # Opportunistic: use certifi's Mozilla bundle if the package is present.
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass

    # On Windows, OpenSSL does not read the system store; pull it in so we
    # trust the same roots/intermediates the OS does. enum_certificates is
    # Windows-only, hence the guard.
    if sys.platform == "win32":
        for store_name in ("ROOT", "CA"):
            try:
                for cert_der, encoding, trust in \
                        ssl.enum_certificates(store_name):
                    if encoding != "x509_asn":
                        continue
                    usable = (trust is True
                              or (isinstance(trust, set)
                                  and _SERVER_AUTH_OID in trust))
                    if not usable:
                        continue
                    try:
                        ctx.load_verify_locations(cadata=cert_der)
                    except ssl.SSLError:
                        # A malformed/duplicate cert in the store is skipped
                        # rather than aborting the whole context build.
                        pass
            except Exception:
                pass
    return ctx


# Built once at import; reused for every HTTPS request.
_SSL_CONTEXT = _build_ssl_context()


def build_user_agent(config):
    """A polite, identifying User-Agent. Includes the configured contact email
    when present (the 'polite pool' signal); otherwise a project URL marker."""
    contact = getattr(config, "contact_email", "") or ""
    contact = contact.strip()
    if contact:
        return (f"{_CLIENT_NAME}/{_CLIENT_VERSION} "
                f"(mailto:{contact})")
    return (f"{_CLIENT_NAME}/{_CLIENT_VERSION} "
            f"(+https://github.com/; research assistant)")


def _retry_after_seconds(headers):
    """Parse a Retry-After header (delta-seconds form) into a float, or
    None.

    L-19 (2026-09-07 audit): the prior guard was ``max(0.0, float(val))``
    alone. ``float("inf")`` (or "Infinity", both accepted by Python's
    float()) passes straight through unclamped -- ``inf > 0.0`` is True,
    so max() returns it as-is -- and the caller's own backoff eventually
    reaches ``time.sleep(delay)`` with that infinite value, which raises
    OverflowError (empirically confirmed: "timestamp out of range for
    platform time_t"). NaN already happened to be clamped to 0.0 by this
    same max() call (nan > 0.0 is False), but only incidentally, not by
    intent -- math.isfinite() now rejects both explicitly, on purpose,
    matching this project's own established idiom for exactly this class
    of gap rather than relying on max()'s incidental behavior with NaN
    continuing to hold."""
    if headers is None:
        return None
    val = headers.get("Retry-After")
    if not val:
        return None
    try:
        seconds = float(val)
    except (TypeError, ValueError):
        # HTTP-date form is uncommon for these APIs; fall back to backoff.
        return None
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _read_limited(response, limit=_MAX_RESPONSE_BYTES):
    """Read a response without allowing a peer to exhaust process memory."""
    chunks = []
    total = 0
    while True:
        chunk = response.read(min(64 * 1024, limit + 1 - total))
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            raise HttpError("response exceeds %d byte limit" % limit)
        chunks.append(chunk)


# The only URL schemes the research layer will ever open.  urllib's default
# opener also handles file:, ftp: and data: URLs, so a URL that reached this
# layer from a provider payload (a landing / PDF link) could otherwise read a
# local file into a "response".  Every adapter today passes a fixed https API
# root, so this is defence in depth, not a live bug (2026-09-07 audit, D-18).
_ALLOWED_SCHEMES = frozenset(("https", "http"))


def _check_scheme(url):
    """Raise HttpError unless ``url`` is an absolute http(s) URL."""
    try:
        scheme = urllib.parse.urlsplit(url).scheme.lower()
    except (TypeError, ValueError, AttributeError):
        scheme = ""
    if scheme not in _ALLOWED_SCHEMES:
        raise HttpError("refused URL scheme %r (only http/https are opened)"
                        % (scheme or "<none>"))


def _open(url, headers, timeout):
    """Single GET attempt. Returns (status, body_bytes, headers) or raises
    HttpError. Wraps urllib's exception zoo into one typed error."""
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        # context applies to HTTPS; it is ignored for plain HTTP.
        with urllib.request.urlopen(
                req, timeout=timeout, context=_SSL_CONTEXT) as resp:
            body = _read_limited(resp)
            return resp.status, body, resp.headers
    except urllib.error.HTTPError as ex:
        # An HTTP error response still carries a body + headers we want
        # (status for retry logic, Retry-After for backoff, body for
        # diagnostics).
        try:
            body = _read_limited(ex)
        except Exception:
            body = b""
        retry_after = _retry_after_seconds(getattr(ex, "headers", None))
        raise HttpError(_short_reason(ex), status=ex.code,
                        retry_after=retry_after) from None
    except urllib.error.URLError as ex:
        reason = getattr(ex, "reason", ex)
        is_to = isinstance(reason, (socket.timeout, TimeoutError))
        raise HttpError(f"network error: {reason}", is_timeout=is_to) from None
    except (socket.timeout, TimeoutError):
        raise HttpError(f"timed out after {timeout:g}s",
                        is_timeout=True) from None
    except Exception as ex:  # extremely defensive: never leak a raw exception
        raise HttpError(f"request failed: {ex}") from None


def _short_reason(http_error):
    reason = getattr(http_error, "reason", None)
    if reason:
        return str(reason)
    return getattr(http_error, "msg", "") or "request failed"


def _request(url, params=None, headers=None, timeout=12.0,
             retries=_DEFAULT_RETRIES, accept="application/json",
             deadline=None, backoff_floor_s=0.0):
    """Perform a GET with bounded retry/backoff. Returns (body_bytes, charset).
    Raises HttpError on final failure.

    `deadline` (optional, an absolute time.monotonic() value) bounds the TOTAL
    time this request -- across all retries -- may consume: each attempt's
    timeout is clamped to the time left, and a retry is skipped if its backoff
    would run past the deadline. This is how the federation guarantees a single
    source can never outlast the overall search budget.

    `backoff_floor_s` raises the minimum wait between retries (arXiv requires
    >=3s); a server-sent Retry-After, when present, takes precedence over both
    the exponential backoff and this floor."""
    # Checked ONCE, before the retry loop: a refused scheme is structural, not
    # transient, so it must not burn the retry budget as a status-less error.
    _check_scheme(url)
    if params:
        # R3-N-02 (audit fix): merge params through the URL's actual
        # structure via urlsplit/urlunsplit rather than testing the raw
        # string for "?" -- that test can't tell a genuine existing query
        # string apart from a "?" that is really part of the path (e.g. an
        # unencoded identifier), and blindly appending after a "#" lands
        # the new params inside a FRAGMENT, which is never transmitted to
        # the server at all. doseq keeps list-valued params correct;
        # safe="" so reserved chars in filter values (':', ',') are
        # percent-encoded as providers expect.
        scheme, netloc, path, query, fragment = urllib.parse.urlsplit(url)
        new_query = urllib.parse.urlencode(params, doseq=True)
        query = f"{query}&{new_query}" if query else new_query
        full_url = urllib.parse.urlunsplit(
            (scheme, netloc, path, query, fragment))
    else:
        full_url = url

    hdrs = {"Accept": accept}
    if headers:
        hdrs.update(headers)

    attempt = 0
    last_error = None
    while attempt <= retries:
        # Deadline-aware per-attempt timeout: never let a single attempt run
        # past the overall budget the caller allotted this request.
        eff_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise (last_error or HttpError(
                    "timed out (time budget exhausted)", is_timeout=True))
            eff_timeout = min(timeout, remaining)
        try:
            status, body, resp_headers = _open(full_url, hdrs, eff_timeout)
            charset = "utf-8"
            try:
                ct = resp_headers.get_content_charset()
                if ct:
                    charset = ct
            except Exception:
                pass
            return body, charset
        except HttpError as ex:
            last_error = ex
            # Retry 429/5xx and transient connection errors, but NOT timeouts:
            # re-issuing a timed-out request with the same budget only makes
            # the total wait longer.
            retryable = (ex.status in _RETRYABLE_STATUS
                         or (ex.status is None and not ex.is_timeout))
            if not retryable or attempt >= retries:
                raise
            # Back off: exponential, raised to the caller's floor, and
            # overridden by a server-sent Retry-After when present.
            delay = min(_MAX_BACKOFF_S, _BACKOFF_BASE_S * (2 ** attempt))
            if backoff_floor_s:
                delay = max(delay, float(backoff_floor_s))
            if ex.retry_after is not None:
                delay = max(delay, float(ex.retry_after))
            # If sleeping the backoff would leave no room to actually retry
            # inside the deadline, stop now rather than burning the budget.
            if deadline is not None and (time.monotonic() + delay) >= deadline:
                raise
            time.sleep(delay)
            attempt += 1
    # Unreachable, but keep a definite failure path.
    raise last_error or HttpError("request failed")


def http_get_json(url, params=None, headers=None, timeout=12.0,
                  retries=_DEFAULT_RETRIES, user_agent=None,
                  deadline=None, backoff_floor_s=0.0):
    """GET `url` (+params) and parse the body as JSON. Raises HttpError on a
    network/HTTP failure or on invalid JSON. `deadline` / `backoff_floor_s` are
    forwarded to `_request` (see it for their semantics)."""
    hdrs = dict(headers or {})
    if user_agent:
        hdrs.setdefault("User-Agent", user_agent)
    body, charset = _request(url, params=params, headers=hdrs,
                             timeout=timeout, retries=retries,
                             accept="application/json",
                             deadline=deadline,
                             backoff_floor_s=backoff_floor_s)
    try:
        text = body.decode(charset, errors="replace")
        return json.loads(text)
    except Exception as ex:
        raise HttpError(f"invalid JSON response: {ex}") from None


def http_get_bytes(url, params=None, headers=None, timeout=12.0,
                   retries=_DEFAULT_RETRIES, user_agent=None,
                   accept="application/atom+xml, text/xml, */*",
                   deadline=None, backoff_floor_s=0.0):
    """GET `url` (+params) and return the raw response bytes. Used for XML
    sources (arXiv) so the parser can read the original bytes directly --
    xml.etree.ElementTree.fromstring rejects a unicode string that carries an
    XML encoding declaration, so decoding first would be wrong. Raises
    HttpError on a network/HTTP failure. `deadline` / `backoff_floor_s` are
    forwarded to `_request`."""
    hdrs = dict(headers or {})
    if user_agent:
        hdrs.setdefault("User-Agent", user_agent)
    body, _charset = _request(url, params=params, headers=hdrs,
                              timeout=timeout, retries=retries, accept=accept,
                              deadline=deadline,
                              backoff_floor_s=backoff_floor_s)
    return body


class RateLimiter:
    """Process-wide, thread-safe minimum spacing between requests to ONE
    provider -- the polite client-side throttle every source adapter enforces.

    Each adapter owns one instance at module scope (the same lifetime the
    former per-module lock + timestamp pair had) and calls ``wait`` before
    each request with its provider's minimum interval.  The interval is passed
    PER CALL rather than fixed at construction so the adapters' existing
    module-level ``_<SOURCE>_MIN_INTERVAL_S`` attributes stay the single
    tunable a test lowers (``0`` disables the wait entirely).

    ``wait`` holds the lock ACROSS the sleep so two requests from different
    threads can never fire within the interval, and bounds the sleep by
    ``deadline`` (an absolute ``time.monotonic()`` value, or ``None``) so
    throttling can never push a request past its own time budget.  Before
    this class existed the identical routine was copied into eleven adapters
    (2026-09-07 audit, D-04); this is the one implementation they now share.
    """

    __slots__ = ("_lock", "_last_request_monotonic")

    def __init__(self):
        self._lock = threading.Lock()
        self._last_request_monotonic = 0.0

    @property
    def last_request_monotonic(self):
        """``time.monotonic()`` stamp of the most recent admitted request
        (0.0 before the first)."""
        return self._last_request_monotonic

    def wait(self, interval_s, deadline=None):
        """Block until at least ``interval_s`` seconds have passed since the
        previous admitted request, then stamp this one.  A non-positive or
        non-numeric interval returns immediately without stamping."""
        try:
            interval = float(interval_s)
        except (TypeError, ValueError):
            return
        if not interval > 0.0:
            return
        with self._lock:
            now = time.monotonic()
            pause = interval - (now - self._last_request_monotonic)
            if pause > 0.0:
                if deadline is not None:
                    pause = min(pause, max(0.0, deadline - now))
                if pause > 0.0:
                    time.sleep(pause)
            self._last_request_monotonic = time.monotonic()


class SourceAdapter(abc.ABC):
    """Abstract base for a single scholarly source.

    Subclasses set `source` (the canonical id from research_config) and
    `requires_key`, and implement `search`.  `search` MUST NOT raise: it
    captures any failure into the returned SourceResult so one bad source can
    never abort a federated query.
    """

    #: Canonical source id (one of research_config.ALL_SOURCES).
    source = "abstract"
    #: Whether this source needs an API key to function.
    requires_key = False

    @abc.abstractmethod
    def search(self, query, config, deadline=None):
        """Run `query` against this source under `config`; return a
        SourceResult. Never raises.

        `deadline` (optional, an absolute time.monotonic() value) is the shared
        federation deadline: the adapter must finish -- including retries --
        within it, so no single source can outlast the overall search. When
        None (standalone / test use), the adapter derives its own deadline from
        `config`."""
        raise NotImplementedError


__all__ = (
    "HttpError", "build_user_agent",
    "http_get_json", "http_get_bytes",
    "RateLimiter", "SourceAdapter",
)
