#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_doaj -- Directory of Open Access Journals (DOAJ) adapter
================================================================================

Maps the DOAJ article search API into normalized Paper records. No API key is
required (DOAJ keys exist only for publishers submitting data).

VERIFIED API CONTRACT (DOAJ Public API v4, official docs https://doaj.org/api/)
-------------------------------------------------------------------------------
    Endpoint : GET https://doaj.org/api/search/articles/{query}
               (the search string is an Elasticsearch query string carried in
                the URL PATH; the unversioned /api/search/... routes to the
                current API version)
    Params   : page, pageSize (<=100), sort (field or field:direction)
    Auth     : none for searching
    Envelope : {"total": int, "page": int, "pageSize": int,
                "results": [ {"id": str, "bibjson": {...}}, ... ]}
    bibjson  : title, abstract, year (string), month, keywords [str],
               author [{name, affiliation, orcid_id}],
               identifier [{type, id}]  (type is lower-cased: doi/pissn/eissn),
               link [{url, type, content_type}]  (content_type: PDF/HTML/...),
               journal {title, publisher, volume, number, country, language[],
                        start_page?, end_page?}
               (start_page/end_page may appear under bibjson.journal OR at the
                bibjson top level depending on the record; both are read.)
    Limits   : 2 requests/second across all routes (bursts of up to 5 queued).
    Syntax   : Elasticsearch query string, but wildcard '*', regular-expression,
               fuzzy '~', and proximity searches are DISABLED server-side -- the
               query builder below never emits them.

DOAJ FACTS THAT SIMPLIFY THE MAPPING
------------------------------------
Every DOAJ record is open access by definition, so is_oa is True and every
full-text link is an open-access location. Every record is a journal article,
so the work type is "journal-article". DOAJ exposes neither citation counts nor
a numeric relevance score, so cited_by_count stays None and -- exactly like the
arXiv adapter -- no native relevance is recorded; the federation ranker orders
results from its other signals.

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `DOAJSource.search` only adds the HTTP call.
================================================================================
"""

import time
import urllib.parse

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_DOAJ, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list,
    Paper, Author, Location, SourceResult,
)

# Trailing slash matters: the Elasticsearch query string is appended (URL-
# encoded) directly to this path.
_BASE_URL = "https://doaj.org/api/search/articles/"

# DOAJ caps pageSize at 100.
_MAX_PAGE_SIZE = 100

# DOAJ permits 2 requests/second (bursts of 5). We keep a polite >=0.5s spacing
# from the client side and use it as the retry backoff floor. Exposed as a
# module attribute so tests can lower it (set to 0 to disable the wait).
_DOAJ_MIN_INTERVAL_S = 0.5
_DOAJ_BACKOFF_FLOOR_S = 0.5
_THROTTLE = RateLimiter()

# Elasticsearch boolean operators (case-sensitive in DOAJ). Used to detect an
# explicit query we pass through verbatim.
_DOAJ_BOOL_OPS = ("and", "or", "not")


def _build_query(query):
    """Build a DOAJ Elasticsearch query string.

    DOAJ searches across all fields and ANDs bare terms for precision. If the
    user typed an explicit query -- a field qualifier (``field:value``), a
    boolean operator (AND/OR/NOT), a quoted phrase, or a parenthesised group --
    we pass it through verbatim; otherwise we AND the whitespace-separated
    terms. The builder never emits wildcard/regex/fuzzy/proximity syntax (all
    disabled by DOAJ)."""
    text = (query.text or "").strip()
    if not text:
        return ""
    low = text.lower()
    has_field = ":" in text
    padded = f" {low} "
    has_bool = any(f" {op} " in padded for op in _DOAJ_BOOL_OPS)
    has_quote = '"' in text
    has_group = "(" in text or ")" in text
    if has_field or has_bool or has_quote or has_group:
        return text
    terms = text.split()
    return " AND ".join(terms)


def _doi(bibjson):
    """Return the DOI from bibjson.identifier (type 'doi'), else None."""
    for ident in as_list(bibjson.get("identifier")):
        if isinstance(ident, dict) and \
                str(ident.get("type", "")).strip().lower() == "doi":
            return ident.get("id")
    return None


def _pages(bibjson):
    """Compose a 'first-last' page span. start_page/end_page may live under
    bibjson.journal or at the bibjson top level (the API is inconsistent), so
    both are checked."""
    journal = bibjson.get("journal")
    journal = journal if isinstance(journal, dict) else {}
    first = journal.get("start_page") or bibjson.get("start_page")
    last = journal.get("end_page") or bibjson.get("end_page")
    if first and last:
        return f"{first}-{last}"
    return first or last or None


def _locations(bibjson):
    """Build open-access locations from bibjson.link (every DOAJ link is OA)."""
    out = []
    seen = set()
    for link in as_list(bibjson.get("link")):
        if not isinstance(link, dict):
            continue
        url = link.get("url")
        if not url or url in seen:
            continue
        ct = link.get("content_type")
        out.append(Location(
            url=url,
            is_oa=True,
            content_type=str(ct).lower() if ct else None,
            source=SOURCE_DOAJ,
        ))
        seen.add(url)
    return out


def parse_article(record):
    """Map one DOAJ article record to a Paper. Returns None for an empty/invalid
    entry (no title)."""
    if not isinstance(record, dict):
        return None
    bibjson = record.get("bibjson")
    if not isinstance(bibjson, dict):
        return None

    authors = []
    for a in as_list(bibjson.get("author")):
        if isinstance(a, dict) and a.get("name"):
            authors.append(Author(name=a.get("name"), orcid=a.get("orcid_id")))

    journal = bibjson.get("journal")
    journal = journal if isinstance(journal, dict) else {}

    locations = _locations(bibjson)
    # Canonical URL: the first full-text link, when present (DOAJ records carry
    # their access links rather than a single landing field).
    url = locations[0].url if locations else None

    paper = Paper(
        title=bibjson.get("title"),
        authors=authors,
        year=bibjson.get("year"),
        doi=_doi(bibjson),
        url=url,
        venue=journal.get("title"),
        publisher=journal.get("publisher"),
        type="journal-article",
        volume=journal.get("volume"),
        issue=journal.get("number"),
        pages=_pages(bibjson),
        abstract=bibjson.get("abstract"),
        cited_by_count=None,
        is_oa=True,
        locations=locations,
        source=SOURCE_DOAJ,
    )
    # Quality bar: a record with no title is not citable or displayable.
    if not paper.title:
        return None
    return paper


def parse_response(data, limit):
    """Map a full DOAJ /search/articles response into (papers, total_available).

    R3-M-03 (2026-09-12 audit fix): `limit` is the effective result ceiling
    the caller already computed and sent as `pageSize`. The loop stops
    BEFORE calling parse_article on the next raw record once `limit`
    decoded Paper objects exist, so a provider returning more records than
    requested can never have every one of them decoded regardless.
    `total_available` is read from the provider's own `total` field,
    independent of the cap."""
    papers = []
    total = None
    if isinstance(data, dict):
        for record in as_list(data.get("results")):
            if len(papers) >= limit:
                break
            p = parse_article(record)
            if p is not None:
                papers.append(p)
        t = data.get("total")
        if isinstance(t, int):
            total = t
    return papers, total


class DOAJSource(SourceAdapter):
    """DOAJ article-search adapter. No API key required; every result is an
    open-access journal article."""

    source = SOURCE_DOAJ
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        page_size = max(1, min(_MAX_PAGE_SIZE, int(config.per_source_limit),
                               int(query.max_results)))
        # The Elasticsearch query string is carried in the URL path, fully
        # percent-encoded (the server decodes it before parsing). The sort is
        # left at the API default (relevance); recency/citation ordering is
        # applied by the federation ranker, exactly as for arXiv.
        search_query = _build_query(query)
        url = _BASE_URL + urllib.parse.quote(search_query, safe="")
        params = {"page": 1, "pageSize": page_size}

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

        # Honor DOAJ's polite request spacing (bounded by the deadline).
        _THROTTLE.wait(_DOAJ_MIN_INTERVAL_S, deadline)

        try:
            data = http_get_json(
                url, params=params,
                timeout=read_timeout,
                deadline=deadline,
                backoff_floor_s=_DOAJ_BACKOFF_FLOOR_S,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers, total = parse_response(data, page_size)

        # Client-side year filter (consistent with the arXiv adapter). Every
        # DOAJ record is open access, so open_access_only is a no-op but is
        # applied explicitly so the contract matches the other adapters.
        if query.year_from or query.year_to:
            lo = query.year_from or 0
            hi = query.year_to or 9999
            papers = [p for p in papers
                      if p.year is None or (lo <= p.year <= hi)]
        if query.open_access_only:
            papers = [p for p in papers if p.is_oa]

        return SourceResult(self.source, ok=True, papers=papers[:page_size],
                            elapsed_s=time.time() - t0, total_available=total)


__all__ = (
    "DOAJSource", "parse_article", "parse_response",
)
