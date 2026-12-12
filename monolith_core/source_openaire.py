#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_openaire -- OpenAIRE Graph API adapter
================================================================================

Maps OpenAIRE -- the EU-funded scholarly graph aggregating repositories,
journals, and data sources across Europe -- into normalized Paper records. No
API key is required; an optional token (config.api_key / MONOLITH_OPENAIRE_KEY)
raises the rate limit from 60 to 7200 requests/hour.

VERIFIED API CONTRACT (OpenAIRE Graph API v2, official docs https://graph.openaire.eu/docs)
-------------------------------------------------------------------------------------------
    Endpoint : GET https://api.openaire.eu/graph/v2/researchProducts
    Auth     : none required; optional "Authorization: Bearer <token>"
    Limits   : 60 requests/hour anonymous, 7200/hour authenticated; 429 on
               exceed
    Params   : search (free text; supports AND/OR/NOT + quotes), pageSize
               (1..100), page, sortBy
    Envelope : {"header": {"numFound": int, ...}, "results": [ <product>, ...]}
    product  : id, type (publication|data|software|other), mainTitle,
               authors [{fullName, name, surname, pid:{id:{scheme,value}}}],
               bestAccessRight {code, label}, descriptions [..], publisher,
               publicationDate, pids [{scheme, value}],
               indicators.citationImpact.citationCount,
               instances [{accessRight{label}, license, urls[..], type}],
               container {name, vol, iss, sp, ep}  (publications)

OpenAIRE FACTS THAT SHAPE THE MAPPING
-------------------------------------
Open access comes from bestAccessRight.label (OPEN / OPEN SOURCE), and each
instance's urls become locations with that instance's access right and license.
DOI / arXiv id / PMID are pulled from the pids list (with instance identifiers
as a fallback). The coarse `type` is refined for publications using the first
instance's type. The abstract is the first of the `descriptions`. Citation
counts come from the BIP! citationImpact indicator. Like arXiv, no per-result
relevance score is exposed, so none is recorded; the ranker orders results.

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `OpenAireSource.search` only adds the HTTP call.
================================================================================
"""

import time

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_OPENAIRE, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list,
    Paper, Author, Location, SourceResult,
)

_BASE_URL = "https://api.openaire.eu/graph/v2/researchProducts"

# OpenAIRE caps pageSize at 100.
_MAX_PAGE_SIZE = 100

# Anonymous limit is 60 requests/hour; keep a polite >=1s spacing and rely on
# the HTTP layer's 429 + Retry-After handling for the hourly cap. A token (if
# configured) raises the limit to 7200/hour.
_OPENAIRE_MIN_INTERVAL_S = 1.0
_OPENAIRE_BACKOFF_FLOOR_S = 2.0
_THROTTLE = RateLimiter()

# Coarse product type -> WORK_TYPES. "publication" is refined from the instance
# type below; "software" is kept verbatim (no WORK_TYPES equivalent).
_TYPE_MAP = {
    "data": "dataset",
    "software": "software",
    "other": "other",
}

# instance.type (dnet:publication_resource) -> WORK_TYPES, for publications.
_INSTANCE_TYPE_MAP = {
    "article": "journal-article",
    "research article": "journal-article",
    "review": "journal-article",
    "conference object": "proceedings-article",
    "conference proceedings": "proceedings-article",
    "preprint": "preprint",
    "part of book or chapter of book": "book-chapter",
    "book": "book",
    "doctoral thesis": "thesis",
    "master thesis": "thesis",
    "thesis": "thesis",
    "bachelor thesis": "thesis",
    "report": "report",
    "data paper": "journal-article",
}

# Query operators/structure that mean "pass the query through verbatim".
_OP_MARKERS = (' AND ', ' OR ', ' NOT ', '"', '(', ')')


def build_query(text):
    """Plain multi-word queries are ANDed for precision; queries that already
    use the API's logical operators / quotes / parentheses pass through."""
    if not text:
        return ""
    t = text.strip()
    if not t:
        return ""
    if any(m in t for m in _OP_MARKERS):
        return t
    terms = t.split()
    if len(terms) <= 1:
        return t
    return " AND ".join(terms)


def _author(a):
    if not isinstance(a, dict):
        if a:
            return Author(name=str(a))
        return None
    name = a.get("fullName")
    if not name:
        return None
    orcid = None
    pid = a.get("pid")
    if isinstance(pid, dict):
        pid_id = pid.get("id")
        if isinstance(pid_id, dict) and \
                str(pid_id.get("scheme", "")).lower() == "orcid":
            orcid = pid_id.get("value")
    return Author(name=name, given=a.get("name"), family=a.get("surname"),
                  orcid=orcid)


def _pid_map(product):
    """scheme(lowercased) -> value, from top-level pids then instance ids."""
    d = {}
    def add(items):
        for p in as_list(items):
            if isinstance(p, dict):
                scheme = str(p.get("scheme", "")).strip().lower()
                val = p.get("value")
                if scheme and val and scheme not in d:
                    d[scheme] = val
    add(product.get("pids"))
    for inst in as_list(product.get("instances")):
        if isinstance(inst, dict):
            add(inst.get("pids"))
            add(inst.get("alternateIdentifiers"))
    return d


def _abstract(product):
    for d in as_list(product.get("descriptions")):
        if d and str(d).strip():
            return str(d).strip()
    return None


def _citation_count(product):
    ind = product.get("indicators")
    if isinstance(ind, dict):
        ci = ind.get("citationImpact")
        if isinstance(ci, dict):
            cc = ci.get("citationCount")
            if isinstance(cc, int):
                return cc
    return None


def _map_type(product):
    t = str(product.get("type", "")).strip().lower()
    if t in _TYPE_MAP:
        return _TYPE_MAP[t]
    if t == "publication":
        for inst in as_list(product.get("instances")):
            if isinstance(inst, dict) and inst.get("type"):
                mapped = _INSTANCE_TYPE_MAP.get(str(inst["type"]).strip().lower())
                if mapped:
                    return mapped
        return "publication"
    return t or None


def _is_open(product):
    bar = product.get("bestAccessRight")
    if isinstance(bar, dict):
        return str(bar.get("label", "")).strip().upper().startswith("OPEN")
    return False


def _locations(product):
    locations = []
    seen = set()
    for inst in as_list(product.get("instances")):
        if not isinstance(inst, dict):
            continue
        ar = inst.get("accessRight")
        inst_oa = isinstance(ar, dict) and \
            str(ar.get("label", "")).strip().upper().startswith("OPEN")
        lic = inst.get("license")
        for u in as_list(inst.get("urls")):
            if isinstance(u, str) and u and u not in seen:
                locations.append(Location(url=u, is_oa=inst_oa, license=lic,
                                          source=SOURCE_OPENAIRE))
                seen.add(u)
    return locations


def _container(product):
    c = product.get("container")
    if not isinstance(c, dict):
        return None, None, None, None
    venue = c.get("name")
    volume = c.get("vol")
    issue = c.get("iss")
    sp, ep = c.get("sp"), c.get("ep")
    if sp and ep:
        pages = "%s-%s" % (sp, ep)
    else:
        pages = sp or ep or None
    return venue, volume, issue, pages


def parse_product(product):
    """Map one OpenAIRE research product to a Paper. Returns None for an
    empty/invalid entry (no title)."""
    if not isinstance(product, dict):
        return None

    pids = _pid_map(product)
    doi = pids.get("doi")
    arxiv = pids.get("arxiv")
    pmid = pids.get("pmid")

    locations = _locations(product)
    is_oa = _is_open(product)
    venue, volume, issue, pages = _container(product)

    url = None
    if doi:
        url = "https://doi.org/" + str(doi)
    elif locations:
        url = locations[0].url

    authors = []
    for a in as_list(product.get("authors")):
        au = _author(a)
        if au is not None:
            authors.append(au)

    paper = Paper(
        title=product.get("mainTitle"),
        authors=authors,
        year=product.get("publicationDate"),
        doi=doi,
        arxiv_id=arxiv,
        pmid=pmid,
        url=url,
        venue=venue,
        publisher=product.get("publisher"),
        type=_map_type(product),
        volume=volume,
        issue=issue,
        pages=pages,
        abstract=_abstract(product),
        cited_by_count=_citation_count(product),
        is_oa=is_oa,
        locations=locations,
        source=SOURCE_OPENAIRE,
    )
    if not paper.title:
        return None
    return paper


def parse_response(data, limit):
    """Map a full OpenAIRE response into (papers, total_available).

    R3-M-03 (2026-09-12 audit fix): `limit` is the effective result ceiling
    the caller already computed and sent as `pageSize`. The loop stops
    BEFORE calling parse_product on the next raw product once `limit`
    decoded Paper objects exist, so a provider returning more products
    than requested can never have every one of them decoded regardless.
    `total_available` is read from the provider's own header numFound,
    independent of the cap."""
    papers = []
    total = None
    if isinstance(data, dict):
        for product in as_list(data.get("results")):
            if len(papers) >= limit:
                break
            p = parse_product(product)
            if p is not None:
                papers.append(p)
        header = data.get("header")
        if isinstance(header, dict):
            nf = header.get("numFound")
            if isinstance(nf, int):
                total = nf
            else:
                try:
                    total = int(nf)
                except (TypeError, ValueError):
                    total = None
    return papers, total


class OpenAireSource(SourceAdapter):
    """OpenAIRE Graph API adapter. No API key required (an optional token
    raises the rate limit)."""

    source = SOURCE_OPENAIRE
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        q = build_query(query.text)
        if not q:
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        page_size = max(1, min(_MAX_PAGE_SIZE, int(config.per_source_limit),
                               int(query.max_results)))
        params = {"search": q, "pageSize": page_size, "page": 1}

        headers = {}
        token = config.api_key(SOURCE_OPENAIRE) \
            if hasattr(config, "api_key") else None
        if token:
            headers["Authorization"] = "Bearer " + str(token)

        overall = float(getattr(config, "overall_timeout_s",
                                DEFAULT_OVERALL_TIMEOUT_S))
        read_timeout = min(float(config.source_timeout_s), overall)
        if deadline is None:
            deadline = time.monotonic() + read_timeout

        _THROTTLE.wait(_OPENAIRE_MIN_INTERVAL_S, deadline)
        try:
            data = http_get_json(
                _BASE_URL, params=params, headers=(headers or None),
                timeout=read_timeout, deadline=deadline,
                backoff_floor_s=_OPENAIRE_BACKOFF_FLOOR_S,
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
    "OpenAireSource", "parse_product", "parse_response", "build_query",
)
