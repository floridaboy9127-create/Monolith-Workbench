#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_unpaywall -- Unpaywall open-access enrichment (Stage 2)
================================================================================

Unpaywall is NOT a keyword-search source: its API resolves ONE DOI per request
and returns a single record describing where (if anywhere) a free, legal
full-text copy of that work lives. So instead of a SourceAdapter, this module
provides a *post-merge enrichment pass*: after the 12 search sources are merged
and ranked, the engine optionally runs UnpaywallEnricher over the results,
looking up DOIs that are not yet known to be open access and attaching the OA
links Unpaywall reports.

It is still surfaced to the user as a panel toggle (SOURCE_UNPAYWALL is in
ALL_SOURCES with a label and is enabled by default), but it is deliberately NOT
in the engine's SOURCE_REGISTRY, so federated_search never tries to "search" it.

VERIFIED API CONTRACT (Unpaywall REST API v2, official docs https://unpaywall.org/products/api)
-----------------------------------------------------------------------------------------------
    Endpoint : GET https://api.unpaywall.org/v2/{DOI}?email=<address>
    email    : REQUIRED on every request (identification/politeness, not auth);
               we use config.contact_email. With no email, this pass no-ops.
    Returns  : ONE JSON record (not a list). HTTP 404 if the DOI is unknown.
    Limits   : ~100,000 requests/day suggested.
    Fields   : is_oa (bool), oa_status (gold|green|bronze|hybrid|closed),
               best_oa_location { url, url_for_pdf, host_type, version,
               license, ... }, oa_locations [ {same shape} ]
    PDF rule : best/each location's full-text url is url_for_pdf, falling back
               to url.

ENRICHMENT DISCIPLINE
---------------------
- Runs only over records that have a DOI and are not already OA-with-a-link.
- Capped at _UNPAYWALL_MAX_ENRICH lookups and bounded by a deadline, so it can
  never run away or push the overall response past a sane budget.
- Degrades gracefully: any per-DOI failure (404 / timeout / rate-limit / bad
  body) skips that record and continues; the enrichment pass never raises and
  never breaks a search.
- Folds results in via Paper.merge_from (the same verified path the federation
  uses), which de-duplicates location URLs, recomputes the best OA location,
  flips is_oa, and records Unpaywall as the provenance of the OA link.
================================================================================
"""

import time
from urllib.parse import quote

from monolith_core.research_http import (
    RateLimiter,
    http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_UNPAYWALL,
)
from monolith_core.research_model import Paper, Location, as_bool

_BASE_URL = "https://api.unpaywall.org/v2/"


def _encode_doi_path(doi):
    """Percent-encode a DOI for embedding as URL path data, preserving only
    the ONE slash separating the registrant prefix from the suffix
    (R3-N-02 audit fix) -- a DOI is an opaque identifier, not URL-safe by
    construction, and can legally contain '?', '#', extra '/', or '%'.
    Encoding everything else prevents any of those from ever being
    misread as URL syntax by this call or anything downstream of it."""
    prefix, sep, suffix = str(doi).partition("/")
    if not sep:
        return quote(doi, safe="")
    return quote(prefix, safe="") + "/" + quote(suffix, safe="")


# Total wall-clock budget the engine grants this stage (seconds). Exported so
# the engine and tests share one number.
UNPAYWALL_ENRICH_BUDGET_S = 10.0

# Hard cap on how many DOIs we look up in a single enrichment pass.
_UNPAYWALL_MAX_ENRICH = 25

# Per-DOI read timeout ceiling (further clamped to the remaining budget).
_UNPAYWALL_PER_DOI_TIMEOUT_S = 6.0

# Unpaywall is lenient (~100k/day); a light >=0.1s spacing is plenty polite.
_UNPAYWALL_MIN_INTERVAL_S = 0.1
_UNPAYWALL_BACKOFF_FLOOR_S = 1.0
_THROTTLE = RateLimiter()


def parse_oa_location(loc):
    """Map one Unpaywall OA location to a Location (full text only).

    The full-text URL is url_for_pdf when present (a direct PDF), else url. When
    it is the PDF link we tag content_type='pdf' so the best-location picker
    prefers it."""
    if not isinstance(loc, dict):
        return None
    pdf = loc.get("url_for_pdf")
    url = pdf or loc.get("url")
    if not url:
        return None
    return Location(
        url=url, is_oa=True,
        version=loc.get("version"),
        license=loc.get("license"),
        content_type=("pdf" if pdf else None),
        source=SOURCE_UNPAYWALL,
    )


def parse_unpaywall(data):
    """Map an Unpaywall DOI record to (is_oa, [Location, ...]).

    The best location is listed first; remaining oa_locations follow, de-duped
    by URL. A non-OA record yields (False, [])."""
    if not isinstance(data, dict):
        return (False, [])
    is_oa = as_bool(data.get("is_oa"))
    locations = []
    seen = set()
    candidates = [data.get("best_oa_location")]
    extra = data.get("oa_locations")
    if isinstance(extra, list):
        candidates.extend(extra)
    for loc in candidates:
        L = parse_oa_location(loc)
        if L is not None and L.url and L.url not in seen:
            locations.append(L)
            seen.add(L.url)
    return (is_oa, locations)


def needs_enrichment(paper):
    """A record is a candidate iff it has a DOI and is not already open access
    with a usable OA location."""
    if paper is None or not getattr(paper, "doi", None):
        return False
    return (not paper.is_oa) or (paper.best_oa_location is None)


class UnpaywallEnricher:
    """Stage-2 open-access enrichment over already-merged, ranked papers."""

    source = SOURCE_UNPAYWALL

    def enrich(self, papers, config, deadline=None):
        """Look up OA full text for DOI-bearing, not-yet-OA papers and attach
        it in place. Returns the number of papers actually enriched. Never
        raises; honors the cap and the deadline; no-ops without an email."""
        if not papers:
            return 0
        email = (getattr(config, "contact_email", "") or "").strip()
        if not email:
            return 0  # Unpaywall requires an email; skip the pass entirely.

        per_doi_timeout = min(float(getattr(config, "source_timeout_s",
                                            _UNPAYWALL_PER_DOI_TIMEOUT_S)),
                              _UNPAYWALL_PER_DOI_TIMEOUT_S)
        user_agent = build_user_agent(config)

        enriched = 0
        budget = 0
        for paper in papers:
            if budget >= _UNPAYWALL_MAX_ENRICH:
                break
            if not needs_enrichment(paper):
                continue
            if deadline is not None and time.monotonic() >= deadline:
                break
            budget += 1
            try:
                _THROTTLE.wait(_UNPAYWALL_MIN_INTERVAL_S, deadline)
                read_timeout = per_doi_timeout
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    read_timeout = min(read_timeout, remaining)
                data = http_get_json(
                    _BASE_URL + _encode_doi_path(paper.doi),
                    params={"email": email},
                    timeout=read_timeout, deadline=deadline,
                    backoff_floor_s=_UNPAYWALL_BACKOFF_FLOOR_S,
                    user_agent=user_agent)
            except HttpError:
                continue   # 404 / network / rate-limit -> skip this DOI
            except Exception:
                continue   # defensive: a search must never break on enrichment

            is_oa, locations = parse_unpaywall(data)
            if is_oa and locations:
                patch = Paper(title=paper.title, doi=paper.doi, is_oa=True,
                              locations=locations, source=SOURCE_UNPAYWALL)
                paper.merge_from(patch)
                enriched += 1
        return enriched


__all__ = (
    "UnpaywallEnricher", "parse_unpaywall", "parse_oa_location",
    "needs_enrichment", "UNPAYWALL_ENRICH_BUDGET_S",
)
