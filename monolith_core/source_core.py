#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_core -- CORE (core.ac.uk) adapter [API KEY REQUIRED]
================================================================================

Maps CORE -- the open-access aggregator of repository + journal full texts --
into normalized Paper records.

KEY GATING (the defining trait of this source)
----------------------------------------------
CORE requires an API key (register at https://core.ac.uk/services/api), supplied
via config.api_key(SOURCE_CORE) / the MONOLITH_CORE_KEY environment variable.
The configuration layer already lists CORE in KEY_REQUIRED_SOURCES, so it
defaults OFF and config.enabled_sources() omits it whenever no key is set --
meaning the federation never even builds this adapter without a key. As
defense-in-depth (and for direct/test calls), search() also short-circuits when
no key is present: it returns an ok, empty result and makes NO HTTP call. The
source is thus gracefully inert until a key is provided, and fully active once
it is -- no errors, no surprises.

VERIFIED API CONTRACT (CORE API v3, official docs https://api.core.ac.uk/docs/v3)
--------------------------------------------------------------------------------
    Endpoint : GET https://api.core.ac.uk/v3/search/works
    Auth     : REQUIRED -- header "Authorization: Bearer <API_KEY>"
    Params   : q (query; supports AND/OR/NOT operators), limit, offset,
               sort=relevance
    Envelope : {"totalHits": int, "limit": int, "offset": int,
                "results": [ <work>, ... ]}
    work     : id, title, abstract, authors [{name}], yearPublished (int),
               publishedDate (ISO), doi, publisher, journals [{title}],
               documentType, fieldOfStudy [..], citationCount,
               downloadUrl (direct full text), sourceFulltextUrls [url, ..]

CORE FACTS THAT SHAPE THE MAPPING
---------------------------------
CORE indexes open-access outputs, so a record with a retrievable full text
(downloadUrl or sourceFulltextUrls) is treated as open access and those URLs
become OA locations. `abstract` is mapped, but `fullText` (which CORE also
returns, and which can be enormous) is deliberately NOT stored. CORE's
search/works does not reliably carry volume/issue/pages, so those are left for
other sources to fill on merge. Like arXiv, no native relevance is recorded;
the federation ranker orders results.

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `CoreSource.search` only adds the HTTP call.
================================================================================
"""

import time

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_CORE, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list,
    Paper, Author, Location, SourceResult,
)

_BASE_URL = "https://api.core.ac.uk/v3/search/works"
_CORE_WORK_LANDING = "https://core.ac.uk/works/{id}"

# CORE's keyed tier is rate limited; keep a polite >=1s spacing and lean on the
# HTTP layer's 429 + Retry-After handling for the per-window caps.
_CORE_MIN_INTERVAL_S = 1.0
_CORE_BACKOFF_FLOOR_S = 1.0
_THROTTLE = RateLimiter()

# CORE documentType -> our normalized WORK_TYPES vocabulary. Matched
# case-insensitively; an unrecognized type (e.g. CORE's generic "research") is
# kept verbatim (lower-cased), consistent with the other adapters.
_TYPE_MAP = {
    "journal article": "journal-article",
    "journal-article": "journal-article",
    "article": "journal-article",
    "preprint": "preprint",
    "thesis": "thesis",
    "dataset": "dataset",
    "book": "book",
    "bookchapter": "book-chapter",
    "book chapter": "book-chapter",
    "book-chapter": "book-chapter",
    "report": "report",
    "conference object": "proceedings-article",
    "conference": "proceedings-article",
    "proceedings": "proceedings-article",
    "presentation": "other",
    "slides": "other",
}


def _authors(work):
    out = []
    for a in as_list(work.get("authors")):
        if isinstance(a, dict):
            name = a.get("name")
        else:
            name = a
        if name:
            out.append(Author(name=str(name)))
    return out


def _venue(work):
    for j in as_list(work.get("journals")):
        if isinstance(j, dict) and j.get("title"):
            return j.get("title")
    return None


def _map_type(work):
    dt = work.get("documentType")
    if not dt:
        return None
    return _TYPE_MAP.get(str(dt).strip().lower(), str(dt).strip().lower())


def _fulltext_urls(work):
    """Distinct full-text URLs: the primary downloadUrl first, then any
    sourceFulltextUrls."""
    urls = []
    seen = set()
    dl = work.get("downloadUrl")
    if isinstance(dl, str) and dl and dl not in seen:
        urls.append(dl)
        seen.add(dl)
    for u in as_list(work.get("sourceFulltextUrls")):
        if isinstance(u, str) and u and u not in seen:
            urls.append(u)
            seen.add(u)
    return urls


def _landing_url(work):
    wid = work.get("id")
    if wid:
        return _CORE_WORK_LANDING.format(id=wid)
    doi = work.get("doi")
    if doi:
        return "https://doi.org/" + str(doi)
    ft = _fulltext_urls(work)
    return ft[0] if ft else None


def parse_work(work):
    """Map one CORE work to a Paper. Returns None for an empty/invalid entry
    (no title)."""
    if not isinstance(work, dict):
        return None

    ft_urls = _fulltext_urls(work)
    is_oa = bool(ft_urls)  # a retrievable full text => open access
    locations = [Location(url=u, is_oa=True, source=SOURCE_CORE)
                 for u in ft_urls]

    publisher = work.get("publisher")
    if isinstance(publisher, str):
        publisher = publisher.strip().strip("'").strip() or None

    paper = Paper(
        title=work.get("title"),
        authors=_authors(work),
        year=work.get("yearPublished") or work.get("publishedDate"),
        doi=work.get("doi"),
        url=_landing_url(work),
        venue=_venue(work),
        publisher=publisher,
        type=_map_type(work),
        abstract=work.get("abstract"),  # NOT fullText (can be enormous)
        cited_by_count=work.get("citationCount"),
        is_oa=is_oa,
        locations=locations,
        source=SOURCE_CORE,
    )
    if not paper.title:
        return None
    return paper


def parse_response(data, query, limit):
    """Map a full CORE search response into (papers, total_available).

    R3-M-03 (2026-09-12 audit fix): `limit` is the effective result ceiling
    the caller already computed and sent as `limit`. The loop stops BEFORE
    calling parse_work on the next raw work once `limit` decoded Paper
    objects exist, so a provider returning more works than requested can
    never have every one of them decoded regardless. `total_available` is
    read from the provider's own `totalHits` field, independent of the cap."""
    papers = []
    total = None
    if isinstance(data, dict):
        for work in as_list(data.get("results")):
            if len(papers) >= limit:
                break
            p = parse_work(work)
            if p is not None:
                papers.append(p)
        th = data.get("totalHits")
        if isinstance(th, int):
            total = th
    return papers, total


class CoreSource(SourceAdapter):
    """CORE (core.ac.uk) adapter. API key REQUIRED; gracefully inert without
    one (the engine already skips key-required sources that have no key)."""

    source = SOURCE_CORE
    requires_key = True

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        api_key = config.api_key(SOURCE_CORE) \
            if hasattr(config, "api_key") else None
        if not api_key:
            # Gracefully inert: no key -> contribute nothing, no HTTP call.
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        limit = max(1, min(int(config.per_source_limit),
                           int(query.max_results)))
        overall = float(getattr(config, "overall_timeout_s",
                                DEFAULT_OVERALL_TIMEOUT_S))
        read_timeout = min(float(config.source_timeout_s), overall)
        if deadline is None:
            deadline = time.monotonic() + read_timeout

        # CORE accepts AND/OR/NOT operators in q; the user's text is passed
        # through unchanged. sort=relevance matches the documented default;
        # recency/citation ordering is applied by the federation ranker.
        params = {"q": query.text, "limit": limit, "offset": 0,
                  "sort": "relevance"}
        headers = {"Authorization": "Bearer " + str(api_key)}

        _THROTTLE.wait(_CORE_MIN_INTERVAL_S, deadline)
        try:
            data = http_get_json(
                _BASE_URL, params=params, headers=headers,
                timeout=read_timeout, deadline=deadline,
                backoff_floor_s=_CORE_BACKOFF_FLOOR_S,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers, total = parse_response(data, query, limit)

        # Client-side filters (consistent with the arXiv adapter).
        if query.year_from or query.year_to:
            lo = query.year_from or 0
            hi = query.year_to or 9999
            papers = [p for p in papers
                      if p.year is None or (lo <= p.year <= hi)]
        if query.open_access_only:
            papers = [p for p in papers if p.is_oa]

        return SourceResult(self.source, ok=True, papers=papers[:limit],
                            elapsed_s=time.time() - t0, total_available=total)


__all__ = (
    "CoreSource", "parse_work", "parse_response",
)
