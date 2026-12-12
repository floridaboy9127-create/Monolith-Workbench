#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_hal -- HAL (Archive ouverte HAL) adapter
================================================================================

Maps HAL -- France's national open archive, operated by the CCSD/CNRS -- into
normalized Paper records. HAL is dense in mathematics, physics, and computer
science (a strong fit for a LaTeX-centric tool) and carries a lot of deposited
full-text PDFs. No API key is required; metadata is open.

VERIFIED API CONTRACT (HAL search API, official docs https://api.archives-ouvertes.fr/docs/search)
-------------------------------------------------------------------------------------------------
    Endpoint : GET https://api.archives-ouvertes.fr/search/
    Backend  : Apache Solr. Returns only docid + label_s unless `fl` lists the
               wanted fields.
    Params   : q (Solr query), wt=json, fl (comma-separated field list),
               rows (max results), start (offset), sort
    Envelope : {"response": {"numFound": int, "start": int, "docs": [ {..}, ..]}}
    Fields   : uri_s (HAL landing page), title_s (multivalued), abstract_s
               (multivalued), authFullName_s (multivalued "Given Family"),
               doiId_s, arxivId_s, docType_s (code), journalTitle_s, volume_s,
               issue_s, page_s, producedDateY_i / publicationDateY_i (int year),
               submitType_s ("file" => full text deposited in HAL),
               fileMain_s (the deposited PDF URL), publisher_s

docType_s CODES (official ref/doctype) mapped to WORK_TYPES
-----------------------------------------------------------
ART=journal article, COMM=conference paper, OUV/DOUV=book, COUV=book chapter,
THESE/HDR=thesis, REPORT=report, UNDEFINED=preprint (pre-publication / working
paper); POSTER/PATENT/LECTURE/IMG/VIDEO/SON/MAP/OTHER -> other.

HAL FACTS THAT SHAPE THE MAPPING
--------------------------------
Open access is signalled by submitType_s == "file" (HAL holds the full text);
that PDF is fileMain_s and becomes an OA location, with uri_s as the landing
page. Solr's `_s` fields may be multivalued (arrays), so title/abstract take the
first value and authors iterate the list. Like arXiv, no native relevance is
recorded; the federation ranker orders results.

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `HalSource.search` only adds the HTTP call.
================================================================================
"""

import time

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_HAL, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list,
    Paper, Author, Location, SourceResult,
)

_BASE_URL = "https://api.archives-ouvertes.fr/search/"

# Fields requested from Solr (HAL returns only docid+label_s otherwise).
_FIELDS = (
    "docid,label_s,uri_s,title_s,abstract_s,authFullName_s,doiId_s,"
    "arxivId_s,docType_s,journalTitle_s,volume_s,issue_s,page_s,"
    "producedDateY_i,publicationDateY_i,producedDate_s,submitType_s,"
    "fileMain_s,publisher_s"
)

# HAL has no documented hard rate limit; keep a polite >=1s spacing.
_HAL_MIN_INTERVAL_S = 1.0
_HAL_BACKOFF_FLOOR_S = 1.0
_THROTTLE = RateLimiter()

# docType_s code -> our normalized WORK_TYPES vocabulary. An unrecognized code
# is kept verbatim (lower-cased), consistent with the other adapters.
_TYPE_MAP = {
    "ART": "journal-article",
    "COMM": "proceedings-article",
    "OUV": "book",
    "DOUV": "book",
    "COUV": "book-chapter",
    "THESE": "thesis",
    "HDR": "thesis",
    "REPORT": "report",
    "UNDEFINED": "preprint",
    "POSTER": "other",
    "PATENT": "other",
    "LECTURE": "other",
    "IMG": "other",
    "VIDEO": "other",
    "SON": "other",
    "MAP": "other",
    "OTHER": "other",
}

# Solr structural characters / tokens: if the query already uses them, it is
# passed through verbatim; otherwise bare terms are ANDed for precision.
_SOLR_MARKERS = (':', '"', '(', ')', '[', ']', '{', '}', '^', '~', '*', '?',
                 '\\', '+')


def _first(value):
    """First non-empty element of a (possibly multivalued Solr) field."""
    if isinstance(value, list):
        for v in value:
            if v not in (None, ""):
                return v
        return None
    if value in (None, ""):
        return None
    return value


def build_query(text):
    """Plain multi-word queries are ANDed for precision; queries that already
    use Solr operators/field syntax are passed through verbatim."""
    if not text:
        return ""
    t = text.strip()
    if not t:
        return ""
    has_marker = any(m in t for m in _SOLR_MARKERS)
    has_bool = any(op in t for op in (" AND ", " OR ", " NOT ", " && ", " || "))
    if has_marker or has_bool:
        return t
    terms = t.split()
    if len(terms) <= 1:
        return t
    return " AND ".join(terms)


def _map_type(code):
    if not code:
        return None
    c = str(code).strip()
    return _TYPE_MAP.get(c.upper(), c.lower())


def _year(doc):
    for k in ("producedDateY_i", "publicationDateY_i"):
        v = _first(doc.get(k))
        if v not in (None, ""):
            return v
    return _first(doc.get("producedDate_s"))


def parse_doc(doc):
    """Map one HAL Solr doc to a Paper. Returns None for an empty/invalid
    entry (no title)."""
    if not isinstance(doc, dict):
        return None

    has_fulltext = str(_first(doc.get("submitType_s")) or "").lower() == "file"
    fmain = _first(doc.get("fileMain_s"))
    uri = _first(doc.get("uri_s"))
    is_oa = has_fulltext or bool(fmain)

    locations = []
    if fmain:
        locations.append(Location(url=fmain, is_oa=True, source=SOURCE_HAL))
    if uri:
        locations.append(Location(url=uri, is_oa=is_oa, source=SOURCE_HAL))

    authors = [Author(name=n) for n in as_list(doc.get("authFullName_s")) if n]

    paper = Paper(
        title=_first(doc.get("title_s")),
        authors=authors,
        year=_year(doc),
        doi=_first(doc.get("doiId_s")),
        arxiv_id=_first(doc.get("arxivId_s")),
        url=uri,
        venue=_first(doc.get("journalTitle_s")),
        publisher=_first(doc.get("publisher_s")),
        type=_map_type(_first(doc.get("docType_s"))),
        volume=_first(doc.get("volume_s")),
        issue=_first(doc.get("issue_s")),
        pages=_first(doc.get("page_s")),
        abstract=_first(doc.get("abstract_s")),
        is_oa=is_oa,
        locations=locations,
        source=SOURCE_HAL,
    )
    if not paper.title:
        return None
    return paper


def parse_response(data, limit):
    """Map a full HAL Solr response into (papers, total_available).

    R3-M-03 (2026-09-12 audit fix): `limit` is the effective result ceiling
    the caller already computed and sent as `rows`. The loop stops BEFORE
    calling parse_doc on the next raw doc once `limit` decoded Paper
    objects exist, so a provider returning more docs than requested can
    never have every one of them decoded regardless. `total_available` is
    read from the provider's own `numFound` field, independent of the cap."""
    papers = []
    total = None
    if isinstance(data, dict):
        resp = data.get("response")
        if isinstance(resp, dict):
            for doc in as_list(resp.get("docs")):
                if len(papers) >= limit:
                    break
                p = parse_doc(doc)
                if p is not None:
                    papers.append(p)
            nf = resp.get("numFound")
            if isinstance(nf, int):
                total = nf
    return papers, total


class HalSource(SourceAdapter):
    """HAL (Archive ouverte HAL) adapter. No API key required."""

    source = SOURCE_HAL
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

        rows = max(1, min(int(config.per_source_limit), int(query.max_results)))
        params = {"q": q, "wt": "json", "fl": _FIELDS, "rows": rows,
                  "start": 0}

        overall = float(getattr(config, "overall_timeout_s",
                                DEFAULT_OVERALL_TIMEOUT_S))
        read_timeout = min(float(config.source_timeout_s), overall)
        if deadline is None:
            deadline = time.monotonic() + read_timeout

        _THROTTLE.wait(_HAL_MIN_INTERVAL_S, deadline)
        try:
            data = http_get_json(
                _BASE_URL, params=params,
                timeout=read_timeout, deadline=deadline,
                backoff_floor_s=_HAL_BACKOFF_FLOOR_S,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers, total = parse_response(data, rows)

        # Client-side filters (consistent with the arXiv adapter).
        if query.year_from or query.year_to:
            lo = query.year_from or 0
            hi = query.year_to or 9999
            papers = [p for p in papers
                      if p.year is None or (lo <= p.year <= hi)]
        if query.open_access_only:
            papers = [p for p in papers if p.is_oa]

        return SourceResult(self.source, ok=True, papers=papers[:rows],
                            elapsed_s=time.time() - t0, total_available=total)


__all__ = (
    "HalSource", "parse_doc", "parse_response", "build_query",
)
