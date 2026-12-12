#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_europepmc -- Europe PMC adapter (life-sciences literature)
================================================================================

Maps the Europe PMC RESTful search API into normalized Paper records. No API
key is required.

VERIFIED API CONTRACT (Europe PMC RESTful Web Service, official docs
https://europepmc.org/RestfulWebService)
--------------------------------------------------------------------
    Endpoint : GET https://www.ebi.ac.uk/europepmc/webservices/rest/search
    Params   : query (required), format=json, resultType=core (includes
               abstractText), pageSize (1..1000), cursorMark (deep paging)
    Auth     : none (rate limit 10 requests/second per IP; 429 on exceed)
    Envelope : {"hitCount": int, "nextCursorMark": str,
                "resultList": {"result": [ <record>, ... ]}}
    record   : id, source (MED/PMC/PPR/AGR/...), pmid, pmcid, doi, title,
               abstractText, authorString,
               authorList {author: [{fullName, firstName, lastName,
                    affiliation, authorId {type, value}}]},
               journalTitle (top-level convenience) and/or
               journalInfo {volume, issue, journal {title, issn}},
               journalVolume / journalIssue (flat convenience),
               pageInfo, pubYear (string), citedByCount (int),
               isOpenAccess ("Y"/"N"),
               pubTypeList {pubType: [..]} and/or pubType,
               fullTextUrlList {fullTextUrl: [{availability, availabilityCode,
                    documentStyle, site, url}]}

RAW-API DETAILS THAT ARE EASY TO GET WRONG (handled here)
---------------------------------------------------------
isOpenAccess is the STRING "Y"/"N" in the raw API (not a boolean -- that is a
common third-party normalization). Authors are under authorList.author, not a
top-level "authors" array. Journal volume/issue/title appear under journalInfo
in the raw API but some responses also expose flat convenience fields, so both
placements are read.

Europe PMC exposes no numeric relevance score, so -- like the arXiv adapter --
no native relevance is recorded; the federation ranker orders results. A
preprint is identified by source == "PPR".

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `EuropePmcSource.search` only adds the HTTP call.
================================================================================
"""

import time

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_EUROPE_PMC, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list,
    Paper, Author, Location, SourceResult,
)

_BASE_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

# Europe PMC caps pageSize at 1000.
_MAX_PAGE_SIZE = 1000

# Europe PMC permits 10 requests/second per IP. We keep a polite >=0.1s spacing
# from the client side; the retry backoff floor is a bit higher for 429s.
_EPMC_MIN_INTERVAL_S = 0.1
_EPMC_BACKOFF_FLOOR_S = 1.0
_THROTTLE = RateLimiter()

# Europe PMC publication type -> our normalized WORK_TYPES vocabulary. Matched
# case-insensitively; an unrecognized type is kept verbatim (lower-cased).
_TYPE_MAP = {
    "journal article": "journal-article",
    "research-article": "journal-article",
    "research article": "journal-article",
    "review": "journal-article",
    "review-article": "journal-article",
    "case reports": "journal-article",
    "case-report": "journal-article",
    "letter": "journal-article",
    "editorial": "journal-article",
    "preprint": "preprint",
    "book": "book",
    "book chapter": "book-chapter",
    "book-chapter": "book-chapter",
    "conference": "proceedings-article",
    "conference-proceeding": "proceedings-article",
}


def _author_orcid(author):
    """Pull an ORCID from an author's authorId block, when present."""
    aid = author.get("authorId")
    if isinstance(aid, dict) and \
            str(aid.get("type", "")).strip().upper() == "ORCID":
        return aid.get("value")
    return None


def _authors(record):
    """Authors from authorList.author (structured); fall back to splitting the
    flat authorString when no structured list is present."""
    out = []
    alist = record.get("authorList")
    authors = alist.get("author") if isinstance(alist, dict) else None
    for a in as_list(authors):
        if not isinstance(a, dict):
            continue
        name = a.get("fullName")
        if name:
            out.append(Author(name=name, given=a.get("firstName"),
                              family=a.get("lastName"),
                              orcid=_author_orcid(a)))
    if out:
        return out
    # Fallback: authorString is a comma-separated display list.
    s = record.get("authorString")
    if s:
        for part in str(s).split(","):
            part = part.strip().rstrip(".")
            if part:
                out.append(Author(name=part))
    return out


def _journal_info(record):
    jinfo = record.get("journalInfo")
    return jinfo if isinstance(jinfo, dict) else {}


def _venue(record):
    """Journal title from the flat field or journalInfo.journal.title."""
    v = record.get("journalTitle")
    if v:
        return v
    jinfo = _journal_info(record)
    journal = jinfo.get("journal")
    if isinstance(journal, dict):
        return journal.get("title")
    return None


def _volume(record):
    jinfo = _journal_info(record)
    return jinfo.get("volume") or record.get("journalVolume")


def _issue(record):
    jinfo = _journal_info(record)
    return jinfo.get("issue") or record.get("journalIssue")


def _map_type(record):
    """Map the record's publication type to our vocabulary. A PPR-source record
    is a preprint; otherwise the first recognizable pubType is mapped."""
    if str(record.get("source", "")).strip().upper() == "PPR":
        return "preprint"
    types = record.get("pubTypeList")
    candidates = []
    if isinstance(types, dict):
        candidates = as_list(types.get("pubType"))
    elif record.get("pubType") is not None:
        candidates = as_list(record.get("pubType"))
    for t in candidates:
        if not t:
            continue
        mapped = _TYPE_MAP.get(str(t).strip().lower())
        if mapped:
            return mapped
    # Keep the first verbatim (lower-cased) if nothing mapped.
    for t in candidates:
        if t:
            return str(t).strip().lower()
    return None


def _locations(record):
    """Access locations from fullTextUrlList.fullTextUrl."""
    out = []
    seen = set()
    ftul = record.get("fullTextUrlList")
    urls = ftul.get("fullTextUrl") if isinstance(ftul, dict) else None
    for u in as_list(urls):
        if not isinstance(u, dict):
            continue
        url = u.get("url")
        if not url or url in seen:
            continue
        code = str(u.get("availabilityCode", "")).strip().upper()
        avail = str(u.get("availability", "")).strip().lower()
        is_oa = code == "OA" or avail == "open access"
        style = u.get("documentStyle")
        out.append(Location(
            url=url,
            is_oa=is_oa,
            content_type=str(style).lower() if style else None,
            source=SOURCE_EUROPE_PMC,
        ))
        seen.add(url)
    return out


def parse_record(record):
    """Map one Europe PMC result record to a Paper. Returns None for an
    empty/invalid entry (no title)."""
    if not isinstance(record, dict):
        return None

    is_oa = str(record.get("isOpenAccess", "")).strip().upper() == "Y" \
        or record.get("isOpenAccess") is True

    src = record.get("source")
    rid = record.get("id")
    url = (f"https://europepmc.org/article/{src}/{rid}"
           if src and rid else None)

    paper = Paper(
        title=record.get("title"),
        authors=_authors(record),
        year=record.get("pubYear") or _journal_info(record).get(
            "yearOfPublication"),
        doi=record.get("doi"),
        pmid=record.get("pmid"),
        url=url,
        venue=_venue(record),
        type=_map_type(record),
        volume=_volume(record),
        issue=_issue(record),
        pages=record.get("pageInfo"),
        abstract=record.get("abstractText"),
        cited_by_count=record.get("citedByCount"),
        is_oa=is_oa,
        locations=_locations(record),
        source=SOURCE_EUROPE_PMC,
    )
    # Quality bar: a record with no title is not citable or displayable.
    if not paper.title:
        return None
    return paper


def parse_response(data, limit):
    """Map a full Europe PMC search response into (papers, total_available).

    R3-M-03 (2026-09-12 audit fix): `limit` is the effective result ceiling
    the caller already computed and sent as `pageSize`. The loop stops
    BEFORE calling parse_record on the next raw record once `limit`
    decoded Paper objects exist, so a provider returning more records than
    requested can never have every one of them decoded regardless.
    `total_available` is read from the provider's own `hitCount` field,
    independent of the cap."""
    papers = []
    total = None
    if isinstance(data, dict):
        rlist = data.get("resultList")
        results = rlist.get("result") if isinstance(rlist, dict) else None
        for record in as_list(results):
            if len(papers) >= limit:
                break
            p = parse_record(record)
            if p is not None:
                papers.append(p)
        hc = data.get("hitCount")
        if isinstance(hc, int):
            total = hc
    return papers, total


class EuropePmcSource(SourceAdapter):
    """Europe PMC adapter (life-sciences literature). No API key required."""

    source = SOURCE_EUROPE_PMC
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        page_size = max(1, min(_MAX_PAGE_SIZE, int(config.per_source_limit),
                               int(query.max_results)))
        # resultType=core returns abstracts. The query is passed through as the
        # user typed it (Europe PMC handles multi-word relevance search and MeSH
        # synonym expansion natively). Sort is left at the API default
        # (relevance); recency/citation ordering is applied by the federation
        # ranker, exactly as for arXiv.
        params = {
            "query": query.text,
            "format": "json",
            "resultType": "core",
            "pageSize": page_size,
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

        # Honor Europe PMC's polite request spacing (bounded by the deadline).
        _THROTTLE.wait(_EPMC_MIN_INTERVAL_S, deadline)

        try:
            data = http_get_json(
                _BASE_URL, params=params,
                timeout=read_timeout,
                deadline=deadline,
                backoff_floor_s=_EPMC_BACKOFF_FLOOR_S,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers, total = parse_response(data, page_size)

        # Client-side filters (consistent with the arXiv adapter).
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
    "EuropePmcSource", "parse_record", "parse_response",
)
