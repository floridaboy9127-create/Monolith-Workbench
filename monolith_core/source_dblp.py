#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_dblp -- dblp computer-science bibliography adapter
================================================================================

Maps the dblp publication search API into normalized Paper records. No API key
is required; all dblp metadata is released as open data (CC0).

VERIFIED API CONTRACT (dblp search API, official FAQ https://dblp.org/faq/)
---------------------------------------------------------------------------
    Endpoint : GET https://dblp.org/search/publ/api
    Params   : q (query), format=json, h (max hits, capped at 1000),
               f (first-hit offset), c (completion terms; we send c=0)
    Auth     : none
    Envelope : {"result": {"hits": {"@total": "N",
                 "hit": <object|list of> {"@score","@id",
                   "info": {...}, "url": "..."} }}}
    info     : title, authors.author (<object|list of> {"@pid","text"}),
               venue (<string|list>), year (string), volume, number, pages,
               type (e.g. "Journal Articles", "Conference and Workshop
               Papers"), access ("open"/"closed"), doi, ee (electronic-edition
               URL, <string|list>), url (dblp record page)

dblp JSON QUIRKS (handled defensively)
--------------------------------------
dblp's JSON collapses single-element arrays to a single object. So `hit`,
`authors.author`, `venue`, and `ee` may each be either one object/string OR a
list; every one is normalized to a list before use.

dblp FACTS THAT SHAPE THE MAPPING
---------------------------------
dblp carries no abstracts and no citation counts, so those stay None. Open
access is signalled by info.access == "open" (the `ee` link is then an OA
location). A DOI, when not given directly, is recovered from a doi.org `ee`
link. Like the arXiv adapter, no native relevance is recorded (dblp's @score is
an opaque CompleteSearch integer); the federation ranker orders results.

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `DblpSource.search` only adds the HTTP call.
================================================================================
"""

import time

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_DBLP, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list, map_work_type,
    Paper, Author, Location, SourceResult,
)

_BASE_URL = "https://dblp.org/search/publ/api"

# dblp caps hits at 1000.
_MAX_HITS = 1000

# dblp publishes no formal rate limit but throttles abusive clients (429/503).
# We keep a polite >=1s spacing from the client side and use it as the retry
# backoff floor. Exposed as a module attribute so tests can lower it.
_DBLP_MIN_INTERVAL_S = 1.0
_DBLP_BACKOFF_FLOOR_S = 1.0
_THROTTLE = RateLimiter()

# dblp publication `type` -> our normalized WORK_TYPES vocabulary. Matched
# case-insensitively; an unrecognized type is kept verbatim (lower-cased).
_TYPE_MAP = {
    "journal articles": "journal-article",
    "conference and workshop papers": "proceedings-article",
    "informal and other publications": "preprint",
    "informal publications": "preprint",
    "books and theses": "book",
    "parts in books or collections": "book-chapter",
    "editorship": "other",
    "reference works": "other",
    "data and artifacts": "dataset",
    "withdrawn items": "other",
}


def _map_type(raw):
    return map_work_type(raw, _TYPE_MAP)


def _authors(info):
    """Build the author list from info.authors.author (single or list; each is
    a {"@pid","text"} object or a bare string)."""
    out = []
    authors_node = info.get("authors")
    if not isinstance(authors_node, dict):
        return out
    for a in as_list(authors_node.get("author")):
        if isinstance(a, dict):
            name = a.get("text")
        else:
            name = a
        if name:
            out.append(Author(name=str(name)))
    return out


def _venue(info):
    """The venue string (dblp may give a list; take the first)."""
    venue = info.get("venue")
    if isinstance(venue, list):
        return venue[0] if venue else None
    return venue


def _ee_urls(info):
    """All electronic-edition URLs (string or list)."""
    return [u for u in as_list(info.get("ee")) if isinstance(u, str) and u]


def _doi(info):
    """The DOI: the explicit info.doi if present, else recovered from a
    doi.org electronic-edition link."""
    doi = info.get("doi")
    if doi:
        return doi
    for url in _ee_urls(info):
        if "doi.org/" in url.lower():
            return url
    return None


def parse_hit(hit):
    """Map one dblp hit to a Paper. Returns None for an empty/invalid entry
    (no title)."""
    if not isinstance(hit, dict):
        return None
    info = hit.get("info")
    if not isinstance(info, dict):
        return None

    is_open = str(info.get("access", "")).strip().lower() == "open"
    locations = [Location(url=url, is_oa=is_open, source=SOURCE_DBLP)
                 for url in _ee_urls(info)]

    paper = Paper(
        title=info.get("title"),
        authors=_authors(info),
        year=info.get("year"),
        doi=_doi(info),
        url=info.get("url"),
        venue=_venue(info),
        type=_map_type(info.get("type")),
        volume=info.get("volume"),
        issue=info.get("number"),
        pages=info.get("pages"),
        abstract=None,        # dblp carries no abstracts
        cited_by_count=None,  # dblp carries no citation counts
        is_oa=is_open,
        locations=locations,
        source=SOURCE_DBLP,
    )
    # Quality bar: a record with no title is not citable or displayable.
    if not paper.title:
        return None
    return paper


def parse_response(data, query):
    """Map a full dblp publication-search response into
    (papers, total_available)."""
    papers = []
    total = None
    if isinstance(data, dict):
        result = data.get("result")
        hits = result.get("hits") if isinstance(result, dict) else None
        if isinstance(hits, dict):
            for hit in as_list(hits.get("hit")):
                p = parse_hit(hit)
                if p is not None:
                    papers.append(p)
            try:
                total = int(hits.get("@total"))
            except (TypeError, ValueError):
                total = None
    return papers, total


class DblpSource(SourceAdapter):
    """dblp computer-science bibliography adapter. No API key required."""

    source = SOURCE_DBLP
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        hits = max(1, min(_MAX_HITS, int(config.per_source_limit),
                          int(query.max_results)))
        # dblp's CompleteSearch ANDs the query terms by default and prefix-
        # matches the right-most term, so the user's text is passed through as
        # the `q` parameter unchanged. c=0 drops the unused completion terms.
        params = {
            "q": query.text,
            "format": "json",
            "h": hits,
            "f": 0,
            "c": 0,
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

        # Honor dblp's polite request spacing (bounded by the deadline).
        _THROTTLE.wait(_DBLP_MIN_INTERVAL_S, deadline)

        try:
            data = http_get_json(
                _BASE_URL, params=params,
                timeout=read_timeout,
                deadline=deadline,
                backoff_floor_s=_DBLP_BACKOFF_FLOOR_S,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers, total = parse_response(data, query)

        # Client-side filters (consistent with the arXiv adapter): dblp has no
        # reliable server-side year/OA filtering via this endpoint, so the year
        # window and OA flag are enforced here.
        if query.year_from or query.year_to:
            lo = query.year_from or 0
            hi = query.year_to or 9999
            papers = [p for p in papers
                      if p.year is None or (lo <= p.year <= hi)]
        if query.open_access_only:
            papers = [p for p in papers if p.is_oa]

        return SourceResult(self.source, ok=True, papers=papers,
                            elapsed_s=time.time() - t0, total_available=total)


__all__ = (
    "DblpSource", "parse_hit", "parse_response",
)
