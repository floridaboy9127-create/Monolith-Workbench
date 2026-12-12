#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_pubmed -- PubMed adapter via NCBI E-utilities
================================================================================

Maps PubMed into normalized Paper records through the NCBI E-utilities. No API
key is required; a key (config.api_key / MONOLITH_NCBI_KEY) raises the rate
limit from 3 to 10 requests/second.

VERIFIED API CONTRACT (NCBI E-utilities, official docs
https://www.ncbi.nlm.nih.gov/books/NBK25499/)
------------------------------------------------------
This is a TWO-CALL flow:

  1. esearch -> the matching PMIDs
     GET https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi
         ?db=pubmed&term=<query>&retmode=json&retmax=N&retstart=0
     Response: {"esearchresult": {"count": "N", "idlist": ["pmid", ...]}}

  2. esummary -> the document summaries for those PMIDs
     GET https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi
         ?db=pubmed&id=<csv of pmids>&retmode=json
     Response: {"result": {"uids": ["pmid", ...], "<pmid>": {DocSum}, ...}}

DocSum fields: title, authors [{name, authtype}], fulljournalname / source,
volume, issue, pages, pubdate, sortpubdate, pubtype [..], elocationid
("doi: ..."), articleids [{idtype, value}]  (idtype doi / pmc / pubmed).

RATE LIMIT + DEADLINE (the two-call concern)
--------------------------------------------
NCBI permits 3 requests/second without a key (10 with one), and BOTH calls
count, so each is preceded by the same polite throttle (>=~0.34s spacing). The
single shared `deadline` is passed to BOTH http calls: by the time esummary
runs, the HTTP layer clamps its per-attempt timeout to the budget left, so the
two-call flow can never outlast the overall search window. If the budget is
exhausted after esearch, esummary fails fast and the source reports ok=False.

DELIBERATE SCOPE
----------------
esummary returns rich citation metadata but NO abstract (that would require a
third efetch/XML call). PubMed records therefore carry no abstract of their
own; because Europe PMC mirrors PubMed/MEDLINE and does supply abstracts, an
overlapping record gains its abstract on merge. cited_by_count is left None
(esummary's pmcrefcount is a PMC-only partial count); proper citation counts
come from OpenAlex/Semantic Scholar/Crossref on merge. Like arXiv, no native
relevance is recorded; the federation ranker orders results.

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `PubMedSource.search` only adds the two HTTP calls.
================================================================================
"""

import time

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_PUBMED, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    Paper, Author, Location, SourceResult, as_list,
)
from monolith_core.value_guards import is_hashable

_ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
_ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
_PUBMED_LANDING = "https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
_PMC_LANDING = "https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/"

# Identify the client to NCBI (good-citizen practice).
_TOOL = "monolith"

# esummary id-list URL stays well under NCBI's URL length guidance at our
# per-source limits, so a single esummary call covers one page of PMIDs.
_MAX_RESULTS = 200

# NCBI permits 3 requests/second without a key. A >=~0.34s spacing keeps us
# under that even when a key would allow more, so a single fixed interval is
# always compliant. Both esearch and esummary are throttled.
_PUBMED_MIN_INTERVAL_S = 0.34
_PUBMED_BACKOFF_FLOOR_S = 0.5
_THROTTLE = RateLimiter()

# PubMed publication type -> our normalized WORK_TYPES vocabulary. Matched
# case-insensitively; an unrecognized type is kept verbatim (lower-cased).
_TYPE_MAP = {
    "journal article": "journal-article",
    "review": "journal-article",
    "systematic review": "journal-article",
    "meta-analysis": "journal-article",
    "comparative study": "journal-article",
    "clinical trial": "journal-article",
    "randomized controlled trial": "journal-article",
    "case reports": "journal-article",
    "letter": "journal-article",
    "editorial": "journal-article",
    "preprint": "preprint",
    "books and documents": "book",
}


def _common_params(config):
    """The NCBI good-citizen params shared by both calls: db, json, tool,
    optional email (polite) and api_key (higher rate limit)."""
    params = {"db": "pubmed", "retmode": "json", "tool": _TOOL}
    email = getattr(config, "contact_email", "")
    if email:
        params["email"] = email
    api_key = config.api_key(SOURCE_PUBMED) \
        if hasattr(config, "api_key") else None
    if api_key:
        params["api_key"] = api_key
    return params


def parse_esearch(data):
    """Extract (pmids, total_available) from an esearch JSON response."""
    res = data.get("esearchresult") if isinstance(data, dict) else None
    if not isinstance(res, dict):
        return [], None
    pmids = [str(i) for i in as_list(res.get("idlist")) if i]
    try:
        total = int(res.get("count"))
    except (TypeError, ValueError):
        total = None
    return pmids, total


def _doi_from(rec):
    """DOI from articleids (idtype 'doi'), else parsed from elocationid."""
    for aid in as_list(rec.get("articleids")):
        if isinstance(aid, dict) and \
                str(aid.get("idtype", "")).strip().lower() == "doi":
            return aid.get("value")
    eloc = rec.get("elocationid")
    if eloc and "10." in str(eloc):
        return str(eloc)  # normalize_doi() strips a leading "doi:" prefix
    return None


def _pmcid_from(rec):
    """The PMC id (e.g. 'PMC7572531') from articleids, when present."""
    for aid in as_list(rec.get("articleids")):
        if isinstance(aid, dict) and \
                str(aid.get("idtype", "")).strip().lower() in ("pmc", "pmcid"):
            val = aid.get("value")
            if val:
                return str(val)
    return None


def _authors(rec):
    out = []
    for a in as_list(rec.get("authors")):
        if not isinstance(a, dict):
            continue
        # Skip editors; keep individual and collective authors.
        if str(a.get("authtype", "Author")).strip().lower() == "editor":
            continue
        name = a.get("name")
        if name:
            out.append(Author(name=name))
    return out


def _map_type(rec):
    for t in as_list(rec.get("pubtype")):
        if not t:
            continue
        mapped = _TYPE_MAP.get(str(t).strip().lower())
        if mapped:
            return mapped
    for t in as_list(rec.get("pubtype")):
        if t:
            return str(t).strip().lower()
    return None


def parse_summary(rec):
    """Map one esummary DocSum record to a Paper. Returns None for an
    empty/invalid entry (no title)."""
    if not isinstance(rec, dict):
        return None
    uid = rec.get("uid")

    pmcid = _pmcid_from(rec)
    locations = []
    if pmcid:
        # PMC free-full-text link (free to read; OA license not asserted here,
        # so is_oa stays False -- OA status comes from OA-aware sources/merge).
        locations.append(Location(
            url=_PMC_LANDING.format(pmcid=pmcid),
            is_oa=False, source=SOURCE_PUBMED))

    paper = Paper(
        title=rec.get("title"),
        authors=_authors(rec),
        year=rec.get("sortpubdate") or rec.get("pubdate"),
        doi=_doi_from(rec),
        pmid=uid,
        url=_PUBMED_LANDING.format(pmid=uid) if uid else None,
        venue=rec.get("fulljournalname") or rec.get("source"),
        type=_map_type(rec),
        volume=rec.get("volume"),
        issue=rec.get("issue"),
        pages=rec.get("pages"),
        abstract=None,        # esummary carries no abstract (see module docs)
        cited_by_count=None,  # esummary has no general citation count
        is_oa=False,
        locations=locations,
        source=SOURCE_PUBMED,
    )
    if not paper.title:
        return None
    return paper


def parse_esummary(data):
    """Map an esummary JSON response into a list of Papers, preserving the
    PMID order from esearch (relevance order)."""
    papers = []
    res = data.get("result") if isinstance(data, dict) else None
    if not isinstance(res, dict):
        return papers
    for uid in as_list(res.get("uids")):
        # C19-M-03 (2026-09-19 audit) fix: as_list() correctly preserves a
        # bare mapping supplied here as a single-element list (it cannot
        # reject dicts outright -- other callers of as_list legitimately
        # expect dict elements), but res.get(uid) below requires uid to be
        # HASHABLE. A malformed 'uids' entry (a dict, from a corrupted or
        # hand-edited response) raised TypeError: unhashable type: 'dict'
        # computing that key lookup. Skipped here exactly like any other
        # malformed record this function already tolerates (see the
        # isinstance/error checks below), rather than aborting the whole
        # esummary response over one bad entry.
        if not is_hashable(uid):
            continue
        rec = res.get(uid)
        if not isinstance(rec, dict) or "error" in rec:
            continue
        p = parse_summary(rec)
        if p is not None:
            papers.append(p)
    return papers


class PubMedSource(SourceAdapter):
    """PubMed adapter via NCBI E-utilities (esearch + esummary). No API key
    required (a key raises the rate limit)."""

    source = SOURCE_PUBMED
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        retmax = max(1, min(_MAX_RESULTS, int(config.per_source_limit),
                            int(query.max_results)))
        overall = float(getattr(config, "overall_timeout_s",
                                DEFAULT_OVERALL_TIMEOUT_S))
        read_timeout = min(float(config.source_timeout_s), overall)
        if deadline is None:
            deadline = time.monotonic() + overall

        common = _common_params(config)
        user_agent = build_user_agent(config)

        # --- call 1: esearch -> PMIDs -------------------------------------
        _THROTTLE.wait(_PUBMED_MIN_INTERVAL_S, deadline)
        esearch_params = dict(common)
        esearch_params.update({"term": query.text, "retmax": retmax,
                               "retstart": 0})
        try:
            es = http_get_json(
                _ESEARCH_URL, params=esearch_params,
                timeout=read_timeout, deadline=deadline,
                backoff_floor_s=_PUBMED_BACKOFF_FLOOR_S,
                user_agent=user_agent)
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        pmids, total = parse_esearch(es)
        if not pmids:
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0,
                                total_available=total)

        # --- call 2: esummary -> DocSums (shares the same deadline) -------
        _THROTTLE.wait(_PUBMED_MIN_INTERVAL_S, deadline)
        esummary_params = dict(common)
        esummary_params.update({"id": ",".join(pmids), "version": "2.0"})
        try:
            su = http_get_json(
                _ESUMMARY_URL, params=esummary_params,
                timeout=read_timeout, deadline=deadline,
                backoff_floor_s=_PUBMED_BACKOFF_FLOOR_S,
                user_agent=user_agent)
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers = parse_esummary(su)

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
    "PubMedSource", "parse_esearch", "parse_summary", "parse_esummary",
)
