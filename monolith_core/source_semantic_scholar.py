#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_semantic_scholar -- Semantic Scholar Academic Graph adapter
================================================================================

Maps the Semantic Scholar (Ai2) Academic Graph "paper relevance search" into
normalized Paper records.  No API key is required; a key (config.api_key) is
sent when present to obtain a dedicated rate limit.

VERIFIED API CONTRACT (Semantic Scholar Academic Graph API, official docs)
--------------------------------------------------------------------------
    Endpoint : GET https://api.semanticscholar.org/graph/v1/paper/search
               (the relevance-ranked search; limit/offset pagination, returns
                full per-paper detail in one call)
    Params   : query (required), fields (comma-separated, no spaces),
               limit (<=100 for relevance search), offset
    Auth     : optional `x-api-key` request header
    Envelope : {"total": int, "offset": int, "data": [ <paper>, ... ]}
    Paper    : paperId, externalIds {DOI, ArXiv, PubMed, ...}, url, title,
               abstract, venue, publicationVenue {name,...}, year,
               publicationDate (YYYY-MM-DD), journal {name, volume, pages},
               authors [{authorId, name}], citationCount, isOpenAccess,
               openAccessPdf {url, status, license?}, publicationTypes [..],
               tldr {model, text}
    Limits   : unauthenticated is a heavily-throttled shared pool (~1 req/sec
               in practice); 429 carries a Retry-After header and the API
               REQUIRES exponential backoff.

RATE LIMITING
-------------
Like arXiv, this adapter spaces its requests from the client side (a process-
wide minimum interval guarded by a lock) so back-to-back searches do not earn
429s, and passes a retry backoff floor to the HTTP layer.  The shared HTTP
layer already honors a server-sent Retry-After and is deadline-aware, so a slow
or rate-limited Semantic Scholar can never outlast the overall search budget.

RELEVANCE
---------
The relevance-search endpoint returns results in relevance order but exposes no
numeric relevance score, so -- exactly like the arXiv adapter -- no native
relevance is recorded; the federation ranker orders results from its other
signals (title coverage, citations, corroboration, recency, open access).

FILTERS
-------
The year window and open-access-only flag are applied client-side (consistent
with the arXiv adapter), so the adapter depends only on the relevance-search
parameters that are part of the verified contract above.

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `SemanticScholarSource.search` only adds the HTTP call.
================================================================================
"""

import time

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_SEMANTIC_SCHOLAR, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list, as_bool, map_work_type,
    Paper, Author, Location, SourceResult,
)

_BASE_URL = "https://api.semanticscholar.org/graph/v1/paper/search"

# Relevance search caps `limit` at 100; we never request more than we map.
_MAX_LIMIT = 100

# The exact response fields we map (comma-separated, no spaces, as the API
# requires). Requesting only what we use keeps the response fast and small.
_FIELDS = ",".join((
    "paperId", "externalIds", "url", "title", "abstract", "venue",
    "publicationVenue", "year", "publicationDate", "journal", "authors",
    "citationCount", "isOpenAccess", "openAccessPdf", "publicationTypes",
    "tldr",
))

# Semantic Scholar asks unauthenticated callers to keep a low request rate
# (~1 req/sec in practice) and returns HTTP 429 (with Retry-After) otherwise.
# We honor that from the client side with a process-wide minimum interval
# guarded by a lock, and use the same value as the retry backoff floor. Exposed
# as a module attribute so tests can lower it (set to 0 to disable the wait).
_S2_MIN_INTERVAL_S = 1.0
_S2_BACKOFF_FLOOR_S = 1.0
_THROTTLE = RateLimiter()


_TYPE_MAP = {
    "journalarticle": "journal-article",
    "review": "journal-article",
    "metaanalysis": "journal-article",
    "casereport": "journal-article",
    "clinicaltrial": "journal-article",
    "study": "journal-article",
    "conference": "proceedings-article",
    "book": "book",
    "booksection": "book-chapter",
    "dataset": "dataset",
}


def _map_type(raw):
    return map_work_type(raw, _TYPE_MAP)


def _first_type(publication_types):
    """Map the first recognized publicationTypes entry to our vocabulary."""
    if not isinstance(publication_types, list):
        return None
    for t in publication_types:
        mapped = _map_type(t)
        if mapped:
            return mapped
    return None


def _external_ids(item):
    """Return the externalIds dict, defensively (always a dict)."""
    ext = item.get("externalIds")
    return ext if isinstance(ext, dict) else {}


def _venue(item):
    """Best available venue string: explicit `venue`, else the journal name,
    else the publicationVenue name."""
    venue = item.get("venue")
    if not venue:
        journal = item.get("journal")
        if isinstance(journal, dict):
            venue = journal.get("name")
    if not venue:
        pv = item.get("publicationVenue")
        if isinstance(pv, dict):
            venue = pv.get("name")
    return venue


def _tldr_text(item):
    """The TLDR summary text, when present (tldr is {model, text})."""
    t = item.get("tldr")
    if isinstance(t, dict):
        return t.get("text")
    return None


def _locations(item):
    """Build access locations from openAccessPdf (the only access link the
    search payload provides). Returns [] when no public PDF is offered."""
    out = []
    oa = item.get("openAccessPdf")
    if isinstance(oa, dict) and oa.get("url"):
        out.append(Location(
            url=oa.get("url"),
            is_oa=True,
            license=oa.get("license"),
            content_type="pdf",
            source=SOURCE_SEMANTIC_SCHOLAR,
        ))
    return out


def parse_paper(item):
    """Map one Semantic Scholar paper dict to a Paper. Returns None for an
    empty/invalid entry (no title)."""
    if not isinstance(item, dict):
        return None

    authors = []
    for a in as_list(item.get("authors")):
        if isinstance(a, dict) and a.get("name"):
            authors.append(Author(name=a.get("name")))

    ext = _external_ids(item)

    journal = item.get("journal")
    volume = pages = None
    if isinstance(journal, dict):
        volume = journal.get("volume")
        pages = journal.get("pages")

    # Year: prefer the integer `year`; fall back to publicationDate
    # (YYYY-MM-DD), which Paper coerces to a year.
    year = item.get("year")
    if year is None:
        year = item.get("publicationDate")

    paper = Paper(
        title=item.get("title"),
        authors=authors,
        year=year,
        doi=ext.get("DOI"),
        arxiv_id=ext.get("ArXiv"),
        pmid=ext.get("PubMed"),
        s2_id=item.get("paperId"),
        url=item.get("url"),
        venue=_venue(item),
        type=_first_type(item.get("publicationTypes")),
        volume=volume,
        pages=pages,
        abstract=item.get("abstract"),
        tldr=_tldr_text(item),
        cited_by_count=item.get("citationCount"),
        is_oa=as_bool(item.get("isOpenAccess")),
        locations=_locations(item),
        source=SOURCE_SEMANTIC_SCHOLAR,
    )
    # Quality bar: a record with no title is not citable or displayable, so it
    # is dropped regardless of any identifiers it carries.
    if not paper.title:
        return None
    return paper


def parse_response(data, limit):
    """Map a full Semantic Scholar /paper/search response into
    (papers, total_available).

    R3-M-03 (2026-09-12 audit fix): `limit` is the effective result ceiling
    the caller already computed and sent as `limit`. The loop stops BEFORE
    calling parse_paper on the next raw item once `limit` decoded Paper
    objects exist, so a provider returning more records than requested can
    never have every one of them decoded regardless. `total_available` is
    read from the provider's own `total` field, independent of the cap."""
    papers = []
    total = None
    if isinstance(data, dict):
        for item in as_list(data.get("data")):
            if len(papers) >= limit:
                break
            p = parse_paper(item)
            if p is not None:
                papers.append(p)
        t = data.get("total")
        if isinstance(t, int):
            total = t
    return papers, total


class SemanticScholarSource(SourceAdapter):
    """Semantic Scholar Academic Graph relevance-search adapter. No API key
    required (a key is used when configured for a dedicated rate limit)."""

    source = SOURCE_SEMANTIC_SCHOLAR
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        limit = max(1, min(_MAX_LIMIT, int(config.per_source_limit),
                           int(query.max_results)))
        params = {
            "query": query.text,
            "fields": _FIELDS,
            "limit": limit,
            "offset": 0,
        }

        # Coherent budget: per-attempt read timeout is the configured per-source
        # value, never beyond the overall window; the absolute `deadline` (the
        # federation's shared one, or one derived here for standalone/test use)
        # bounds total time across retries so this source can never outlast the
        # whole search.
        overall = float(getattr(config, "overall_timeout_s",
                                DEFAULT_OVERALL_TIMEOUT_S))
        read_timeout = min(float(config.source_timeout_s), overall)
        if deadline is None:
            deadline = time.monotonic() + read_timeout

        # Optional API key (dedicated rate limit when present).
        headers = {}
        api_key = config.api_key(self.source) \
            if hasattr(config, "api_key") else None
        if api_key:
            headers["x-api-key"] = api_key

        # Honor Semantic Scholar's polite request spacing (bounded by deadline).
        _THROTTLE.wait(_S2_MIN_INTERVAL_S, deadline)

        try:
            data = http_get_json(
                _BASE_URL, params=params,
                headers=(headers or None),
                timeout=read_timeout,
                deadline=deadline,
                backoff_floor_s=_S2_BACKOFF_FLOOR_S,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers, total = parse_response(data, limit)

        # Client-side filters (consistent with the arXiv adapter): the
        # relevance-search endpoint's server-side filter params are not relied
        # upon, so the year window and OA flag are enforced here.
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
    "SemanticScholarSource", "parse_paper", "parse_response",
)
