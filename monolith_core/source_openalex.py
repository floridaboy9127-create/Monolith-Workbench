#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_openalex -- OpenAlex source adapter
================================================================================

Maps the OpenAlex /works API onto the Paper model.

Endpoint + request (verified against the OpenAlex Work-object documentation):
    GET https://api.openalex.org/works
        search       free-text query over title, abstract, and fulltext
        per-page     page size (1..200)
        page         1-based page index
        filter       comma-joined "field:value" clauses
                     (from_publication_date / to_publication_date for the year
                      window; open_access.is_oa:true for OA-only)
        sort         relevance_score:desc | publication_date:desc |
                     cited_by_count:desc
        select       trims the payload to the fields we map
        mailto       polite-pool contact (from config.contact_email)

Response shape:
    { "meta": { "count": <int>, "page": <int>, "per_page": <int> },
      "results": [ <work>, ... ] }

Work fields consumed (all confirmed in the docs):
    id, doi, title / display_name, publication_year, type, cited_by_count,
    relevance_score, authorships[].author.{display_name, orcid},
    primary_location / best_oa_location / locations[] .{is_oa,
        landing_page_url, pdf_url, version, license, source.display_name},
    open_access.{is_oa, oa_url}, biblio.{volume, issue, first_page, last_page},
    abstract_inverted_index  (word -> [positions]; OpenAlex ships no plaintext
        abstract for legal reasons, so we reconstruct it here).

The JSON->Paper mapping lives in pure module functions so it is unit-testable
without the network; `OpenAlexSource.search` only adds the HTTP call.
================================================================================
"""

import time

from monolith_core.research_http import (
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_OPENALEX, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list, as_bool, map_work_type,
    Paper, Author, Location, SourceResult,
    SORT_RELEVANCE, SORT_RECENCY, SORT_CITATIONS,
)

_BASE_URL = "https://api.openalex.org/works"

# Trim the payload to exactly what we map (faster, lighter, polite).
_SELECT_FIELDS = ",".join((
    "id", "doi", "title", "display_name", "publication_year", "type",
    "cited_by_count", "relevance_score", "authorships", "primary_location",
    "best_oa_location", "locations", "open_access", "biblio",
    "abstract_inverted_index",
))

# OpenAlex work `type` -> our normalized WORK_TYPES vocabulary.
_TYPE_MAP = {
    "article": "journal-article",
    "journal-article": "journal-article",
    "review": "journal-article",
    "proceedings-article": "proceedings-article",
    "preprint": "preprint",
    "posted-content": "preprint",
    "book-chapter": "book-chapter",
    "book": "book",
    "monograph": "book",
    "dataset": "dataset",
    "report": "report",
    "dissertation": "thesis",
}

# OpenAlex sort expressions for our three sort modes. With a `search` term
# present, relevance_score is the meaningful default ordering.
_SORT_MAP = {
    SORT_RELEVANCE: "relevance_score:desc",
    SORT_RECENCY: "publication_date:desc",
    SORT_CITATIONS: "cited_by_count:desc",
}


def _abstract_from_inverted_index(inv):
    """Reconstruct plaintext from OpenAlex's abstract_inverted_index
    (word -> [positions]). Returns None when absent/empty."""
    if not isinstance(inv, dict) or not inv:
        return None
    placed = []
    for word, positions in inv.items():
        if not isinstance(positions, (list, tuple)):
            continue
        for pos in positions:
            try:
                placed.append((int(pos), word))
            except (TypeError, ValueError):
                continue
    if not placed:
        return None
    placed.sort(key=lambda t: t[0])
    return " ".join(word for _pos, word in placed)


def _map_type(raw):
    return map_work_type(raw, _TYPE_MAP)


def _pages(biblio):
    """Compose a 'first-last' page span from biblio, or a single page, or
    None."""
    if not isinstance(biblio, dict):
        return None
    first = biblio.get("first_page")
    last = biblio.get("last_page")
    if first and last:
        return f"{first}-{last}"
    return first or last or None


def _location_from(node, source_name):
    """Build a Location from an OpenAlex location node (primary_location /
    best_oa_location / a locations[] entry). Returns None when it has no URL."""
    if not isinstance(node, dict):
        return None
    pdf_url = node.get("pdf_url")
    landing = node.get("landing_page_url")
    url = pdf_url or landing
    if not url:
        return None
    src = node.get("source")
    src_name = source_name
    if isinstance(src, dict) and src.get("display_name"):
        src_name = src.get("display_name")
    return Location(
        url=url,
        is_oa=as_bool(node.get("is_oa")),
        version=node.get("version"),
        license=node.get("license"),
        content_type="pdf" if pdf_url else "html",
        source=src_name or SOURCE_OPENALEX,
    )


def _collect_locations(work):
    """Union of primary_location, best_oa_location, and locations[], keyed by
    URL so the same link is not duplicated."""
    out = []
    seen = set()
    nodes = []
    if isinstance(work.get("primary_location"), dict):
        nodes.append(work["primary_location"])
    if isinstance(work.get("best_oa_location"), dict):
        nodes.append(work["best_oa_location"])
    locs = work.get("locations")
    if isinstance(locs, list):
        nodes.extend(n for n in locs if isinstance(n, dict))
    for node in nodes:
        loc = _location_from(node, None)
        if loc is not None and loc.url not in seen:
            out.append(loc)
            seen.add(loc.url)
    return out


def parse_work(work):
    """Map one OpenAlex work dict to a Paper. Returns None for an empty/invalid
    entry (e.g. no title and no identifiers)."""
    if not isinstance(work, dict):
        return None

    authors = []
    for a in as_list(work.get("authorships")):
        if not isinstance(a, dict):
            continue
        au = a.get("author") or {}
        name = au.get("display_name")
        orcid = au.get("orcid")
        if name:
            authors.append(Author(name=name, orcid=orcid))

    venue = None
    publisher = None
    primary = work.get("primary_location")
    if isinstance(primary, dict):
        src = primary.get("source")
        if isinstance(src, dict):
            venue = src.get("display_name")
            publisher = src.get("host_organization_name")

    oa = work.get("open_access") or {}
    is_oa = as_bool(oa.get("is_oa")) if isinstance(oa, dict) else False

    relevance = {}
    rscore = work.get("relevance_score")
    if isinstance(rscore, (int, float)):
        relevance[SOURCE_OPENALEX] = float(rscore)

    # Landing URL preference: DOI (stable) -> primary landing -> OpenAlex id.
    url = work.get("doi")
    if not url and isinstance(primary, dict):
        url = primary.get("landing_page_url")
    if not url:
        url = work.get("id")

    paper = Paper(
        title=work.get("title") or work.get("display_name"),
        authors=authors,
        year=work.get("publication_year"),
        doi=work.get("doi"),
        openalex_id=work.get("id"),
        url=url,
        venue=venue,
        publisher=publisher,
        type=_map_type(work.get("type")),
        volume=(work.get("biblio") or {}).get("volume")
        if isinstance(work.get("biblio"), dict) else None,
        issue=(work.get("biblio") or {}).get("issue")
        if isinstance(work.get("biblio"), dict) else None,
        pages=_pages(work.get("biblio")),
        abstract=_abstract_from_inverted_index(
            work.get("abstract_inverted_index")),
        cited_by_count=work.get("cited_by_count"),
        is_oa=is_oa,
        locations=_collect_locations(work),
        source=SOURCE_OPENALEX,
        relevance=relevance,
    )
    # Quality bar: a reference with no title is not citable or displayable, so
    # a titleless record is dropped regardless of any identifiers it carries.
    if not paper.title:
        return None
    return paper


def parse_response(data, limit):
    """Map a full OpenAlex /works response into (papers, total_available).

    R3-M-03 (2026-09-12 audit fix): `limit` is the effective result ceiling
    the caller already computed and sent as `per-page` -- a provider that
    returns more records than requested (malfunctioning, misconfigured, or
    adversarial) previously had every one of them decoded into a `Paper`
    object regardless (reproduced: a 100,000-record response decoded into
    100,000 Paper objects under a request for at most 200). The loop stops
    BEFORE calling parse_work on the next raw record once `limit` decoded
    Paper objects exist, so an oversized response can never construct the
    first excess object, let alone all of them. `total_available` is read
    from the provider's own `meta.count` field, entirely independent of how
    many records this pass actually decodes, so it keeps reporting the true
    total regardless of the cap."""
    papers = []
    if isinstance(data, dict):
        for w in as_list(data.get("results")):
            if len(papers) >= limit:
                break
            p = parse_work(w)
            if p is not None:
                papers.append(p)
        meta = data.get("meta")
        total = meta.get("count") if isinstance(meta, dict) else None
    else:
        total = None
    return papers, total


def _build_filter(query):
    """Compose the OpenAlex `filter` value from the query's year window and
    open-access flag. Returns "" when no filters apply."""
    clauses = []
    if query.year_from:
        clauses.append(f"from_publication_date:{query.year_from:04d}-01-01")
    if query.year_to:
        clauses.append(f"to_publication_date:{query.year_to:04d}-12-31")
    if query.open_access_only:
        clauses.append("open_access.is_oa:true")
    return ",".join(clauses)


class OpenAlexSource(SourceAdapter):
    """OpenAlex /works adapter. No API key required."""

    source = SOURCE_OPENALEX
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        per_page = max(1, min(200, int(config.per_source_limit),
                              int(query.max_results)))
        params = {
            "search": query.text,
            "per-page": per_page,
            "page": 1,
            "select": _SELECT_FIELDS,
            "sort": _SORT_MAP.get(query.sort, _SORT_MAP[SORT_RELEVANCE]),
        }
        filt = _build_filter(query)
        if filt:
            params["filter"] = filt
        if getattr(config, "contact_email", ""):
            params["mailto"] = config.contact_email

        # Coherent budget: the per-attempt read timeout is the configured
        # per-source value, never beyond the overall window; the absolute
        # `deadline` (the federation's shared one, or one derived here for
        # standalone/test use) bounds total time across retries so this source
        # can never outlast the whole search.
        overall = float(getattr(config, "overall_timeout_s",
                                DEFAULT_OVERALL_TIMEOUT_S))
        read_timeout = min(float(config.source_timeout_s), overall)
        if deadline is None:
            deadline = time.monotonic() + read_timeout

        try:
            data = http_get_json(
                _BASE_URL, params=params,
                timeout=read_timeout,
                deadline=deadline,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers, total = parse_response(data, per_page)
        # R3-M-03 (2026-09-12 audit fix): defensive second bound,
        # independent of parse_response's own loop -- slicing here costs
        # nothing extra (the list is already at-or-under per_page under
        # normal operation) and protects the return path even if
        # parse_response's own cap were ever bypassed or miscounted.
        return SourceResult(self.source, ok=True, papers=papers[:per_page],
                            elapsed_s=time.time() - t0, total_available=total)


__all__ = (
    "OpenAlexSource", "parse_work", "parse_response",
    "_abstract_from_inverted_index",
)
