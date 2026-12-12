#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_zenodo -- Zenodo (CERN) adapter
================================================================================

Maps Zenodo -- CERN's general-purpose open repository -- into normalized Paper
records. Zenodo mints DataCite DOIs for datasets, software, preprints, reports,
theses, and conference materials, so it broadens the citable record types the
journal-focused sources miss. No API key is required (all record metadata is
public).

VERIFIED API CONTRACT (Zenodo REST API, official docs https://developers.zenodo.org)
------------------------------------------------------------------------------------
    Endpoint : GET https://zenodo.org/api/records
    Auth     : none for public metadata
    Params   : q (Elasticsearch query string), size (<=25 anonymous), page,
               sort (bestmatch | mostrecent | -mostrecent)
    Limits   : 25 results/page and 30 requests/minute for anonymous clients
               (Zenodo search-API limits, Nov 2025); 429 on exceed
    Envelope : {"hits": {"total": int, "hits": [ <record>, ... ]}}

ROBUST TO BOTH RECORD SHAPES (legacy v1 *and* the current InvenioRDM)
---------------------------------------------------------------------
Zenodo migrated to InvenioRDM, which changed the record JSON. Rather than bet on
one shape, every field is read defensively from both:

    creators       legacy [{name, affiliation, orcid}]
                   invenio [{person_or_org:{name, given_name, family_name,
                            identifiers:[{scheme:"orcid", identifier}]}}]
    resource_type  legacy {type, subtype, title}
                   invenio {id:"publication-article", title:{en:...}}
    doi            top-level "doi" / metadata.doi / pids.doi.identifier
    access         legacy metadata.access_right=="open"
                   invenio access.files=="public" / access.status=="open"

`description` (HTML) is stripped to a plain-text abstract; the (potentially
enormous) file contents are never fetched. Like arXiv, no native relevance is
recorded; the federation ranker orders results.

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `ZenodoSource.search` only adds the HTTP call.
================================================================================
"""

import re
import html
import time

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_ZENODO, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list,
    Paper, Author, Location, SourceResult,
)

_BASE_URL = "https://zenodo.org/api/records"
_RECORD_LANDING = "https://zenodo.org/records/{id}"

# Anonymous Zenodo search is capped at 25 results/page and 30 requests/minute,
# so keep a polite >=2s spacing (<=30/min). 429s are handled by the HTTP layer.
_MAX_PAGE_SIZE = 25
_ZENODO_MIN_INTERVAL_S = 2.0
_ZENODO_BACKOFF_FLOOR_S = 2.0
_THROTTLE = RateLimiter()

# resource-type key -> our normalized WORK_TYPES vocabulary. Anything not listed
# (e.g. "software", "poster", "presentation") is kept verbatim, consistent with
# the other adapters.
_TYPE_MAP = {
    "article": "journal-article",
    "preprint": "preprint",
    "conferencepaper": "proceedings-article",
    "thesis": "thesis",
    "report": "report",
    "book": "book",
    "section": "book-chapter",
    "dataset": "dataset",
}

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(s):
    """Reduce an HTML description to plain text."""
    if not s:
        return None
    text = _TAG_RE.sub(" ", str(s))
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _author_from(c):
    """One creator -> Author, handling legacy and InvenioRDM shapes."""
    if not isinstance(c, dict):
        if c:
            return Author(name=str(c))
        return None
    # InvenioRDM nests the person under person_or_org.
    person = c.get("person_or_org") if isinstance(c.get("person_or_org"),
                                                   dict) else None
    if person:
        name = person.get("name")
        orcid = None
        for ident in as_list(person.get("identifiers")):
            if isinstance(ident, dict) and \
                    str(ident.get("scheme", "")).lower() == "orcid":
                orcid = ident.get("identifier")
                break
        if name:
            return Author(name=name, given=person.get("given_name"),
                          family=person.get("family_name"), orcid=orcid)
        return None
    # Legacy flat creator.
    name = c.get("name")
    if name:
        return Author(name=name, orcid=c.get("orcid"))
    return None


def _authors(md):
    out = []
    for c in as_list(md.get("creators")):
        a = _author_from(c)
        if a is not None:
            out.append(a)
    return out


def _resource_type_key(rt):
    """A lowercase type key from either record shape."""
    if isinstance(rt, str):
        return rt.strip().lower() or None
    if not isinstance(rt, dict):
        return None
    rid = rt.get("id")
    if rid:
        rid = str(rid)
        return (rid.rsplit("-", 1)[-1] if "-" in rid else rid).lower()
    sub = rt.get("subtype")
    if sub:
        return str(sub).strip().lower()
    typ = rt.get("type")
    if typ:
        return str(typ).strip().lower()
    return None


def _map_type(md):
    key = _resource_type_key(md.get("resource_type"))
    if not key:
        return None
    return _TYPE_MAP.get(key, key)


def _doi(record, md):
    d = record.get("doi") or md.get("doi")
    if d:
        return d
    pids = record.get("pids")
    if isinstance(pids, dict) and isinstance(pids.get("doi"), dict):
        return pids["doi"].get("identifier")
    return None


def _is_open(record, md):
    ar = md.get("access_right")
    if ar:
        return str(ar).strip().lower() == "open"
    access = record.get("access")
    if isinstance(access, dict):
        if access.get("files"):
            return str(access.get("files")).strip().lower() == "public"
        if access.get("status"):
            return str(access.get("status")).strip().lower() == "open"
    return True  # Zenodo records default to open access


def _venue(record, md):
    jt = md.get("journal_title")
    if jt:
        return jt
    j = md.get("journal")
    if isinstance(j, dict) and j.get("title"):
        return j.get("title")
    cf = record.get("custom_fields")
    if isinstance(cf, dict):
        jj = cf.get("journal:journal")
        if isinstance(jj, dict) and jj.get("title"):
            return jj.get("title")
    return None


def _landing_url(record):
    links = record.get("links")
    if isinstance(links, dict):
        for k in ("self_html", "html"):
            if links.get(k):
                return links[k]
    rid = record.get("id")
    if rid is not None:
        return _RECORD_LANDING.format(id=rid)
    return None


def parse_record(record):
    """Map one Zenodo record to a Paper. Returns None for an empty/invalid
    entry (no title)."""
    if not isinstance(record, dict):
        return None
    md = record.get("metadata")
    if not isinstance(md, dict):
        md = {}

    is_oa = _is_open(record, md)
    landing = _landing_url(record)
    locations = []
    if landing:
        locations.append(Location(url=landing, is_oa=is_oa,
                                  source=SOURCE_ZENODO))

    paper = Paper(
        title=md.get("title"),
        authors=_authors(md),
        year=md.get("publication_date"),
        doi=_doi(record, md),
        url=landing,
        venue=_venue(record, md),
        type=_map_type(md),
        abstract=_strip_html(md.get("description")),
        is_oa=is_oa,
        locations=locations,
        source=SOURCE_ZENODO,
    )
    if not paper.title:
        return None
    return paper


def parse_response(data):
    """Map a full Zenodo search response into (papers, total_available)."""
    papers = []
    total = None
    if isinstance(data, dict):
        hits = data.get("hits")
        if isinstance(hits, dict):
            for record in as_list(hits.get("hits")):
                p = parse_record(record)
                if p is not None:
                    papers.append(p)
            th = hits.get("total")
            if isinstance(th, int):
                total = th
            elif isinstance(th, dict) and isinstance(th.get("value"), int):
                total = th.get("value")
    return papers, total


class ZenodoSource(SourceAdapter):
    """Zenodo (CERN) adapter. No API key required."""

    source = SOURCE_ZENODO
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        size = max(1, min(_MAX_PAGE_SIZE, int(config.per_source_limit),
                          int(query.max_results)))
        # Zenodo accepts Elasticsearch query-string syntax; the user's text is
        # passed through unchanged. Sort is left at the API default (bestmatch /
        # relevance); recency/citation ordering is applied by the ranker.
        params = {"q": query.text, "size": size, "page": 1}

        overall = float(getattr(config, "overall_timeout_s",
                                DEFAULT_OVERALL_TIMEOUT_S))
        read_timeout = min(float(config.source_timeout_s), overall)
        if deadline is None:
            deadline = time.monotonic() + read_timeout

        _THROTTLE.wait(_ZENODO_MIN_INTERVAL_S, deadline)
        try:
            data = http_get_json(
                _BASE_URL, params=params,
                timeout=read_timeout, deadline=deadline,
                backoff_floor_s=_ZENODO_BACKOFF_FLOOR_S,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers, total = parse_response(data)

        # Client-side filters (consistent with the arXiv adapter).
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
    "ZenodoSource", "parse_record", "parse_response",
)
