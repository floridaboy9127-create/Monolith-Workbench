#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_crossref -- Crossref source adapter
================================================================================

Maps the Crossref REST /works API onto the Paper model.

Endpoint + request (verified against the Crossref REST API documentation):
    GET https://api.crossref.org/works
        query     free-text query terms
        rows      results per page (max 1000)
        offset    result offset
        filter    comma-joined "name:value" clauses
                  (from-pub-date / until-pub-date for the year window)
        sort      published | is-referenced-by-count (relevance is the
                  default ordering when `query` is present, so it is omitted)
        order     asc | desc
        mailto    polite-pool contact (from config.contact_email)

We deliberately DO NOT send `select`: Crossref does not guarantee every field
is selectable (an unknown field yields a 400), and "never trade accuracy for
speed" applies -- we take the full record so every mapped field is present.

Response shape:
    { "status": "ok", "message-type": "work-list",
      "message": { "total-results": <int>, "items": [ <work>, ... ] } }

Work fields consumed (all confirmed in the schema docs):
    DOI, title[], author[].{given, family, name, ORCID}, issued.date-parts
    (with published / published-print / published-online / created fallbacks),
    container-title[] / short-container-title[], publisher, type, subtype,
    volume, issue, page, abstract (JATS XML -> plaintext here),
    is-referenced-by-count, link[].{URL, content-type, content-version},
    license[].{URL, content-version}, URL, score.

Crossref asserts no open-access status, and `link` entries are frequently
text-and-data-mining / subscription locations -- so locations from Crossref are
recorded with is_oa=False (the OA truth is established later by OpenAlex and
Unpaywall).  This is the correct conservative behavior: we never
claim a work is open access on evidence Crossref does not provide.
================================================================================
"""

import re
import time
import html

from monolith_core.research_http import (
    SourceAdapter, http_get_json, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_CROSSREF, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    as_list, map_work_type,
    Paper, Author, Location, SourceResult,
    SORT_RECENCY, SORT_CITATIONS,
)

_BASE_URL = "https://api.crossref.org/works"

# Crossref work `type` -> our WORK_TYPES. `posted-content` is handled
# separately in _map_type() below, against `subtype` -- it never reaches
# this table.
_TYPE_MAP = {
    "journal-article": "journal-article",
    "proceedings-article": "proceedings-article",
    "book-chapter": "book-chapter",
    "book": "book",
    "monograph": "book",
    "reference-book": "book",
    "edited-book": "book",
    "dataset": "dataset",
    "report": "report",
    "report-component": "report",
    "dissertation": "thesis",
}

# Crossref link/license content-version -> our Location.version vocabulary.
_VERSION_MAP = {
    "vor": "publishedVersion",
    "am": "acceptedVersion",
}

# Crossref sort fields for our non-relevance modes (relevance is the default
# when a `query` is present, so it is sent with no `sort`).
_SORT_FIELD = {
    SORT_RECENCY: "published",
    SORT_CITATIONS: "is-referenced-by-count",
}

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_jats(value):
    """Turn a Crossref JATS-XML abstract snippet into plaintext: drop tags,
    unescape entities, squeeze whitespace. Returns None when empty."""
    if not value:
        return None
    text = _TAG_RE.sub(" ", str(value))
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    # Crossref abstracts often begin with a literal "Abstract" heading word
    # left over from the JATS title; drop a leading bare "Abstract".
    if text.lower().startswith("abstract "):
        text = text[len("abstract "):].strip()
    return text or None


def _first(seq):
    """First non-empty entry of a Crossref array field, or None."""
    if isinstance(seq, (list, tuple)):
        for item in seq:
            if item:
                return item
    elif seq:
        return seq
    return None


def _year_from_dateparts(node):
    """Extract a year from a Crossref date object {'date-parts': [[Y,M,D]]}."""
    if not isinstance(node, dict):
        return None
    dp = node.get("date-parts")
    if isinstance(dp, list) and dp and isinstance(dp[0], list) and dp[0]:
        try:
            return int(dp[0][0])
        except (TypeError, ValueError):
            return None
    return None


def _resolve_year(work):
    """Best available publication year: issued, then the published variants,
    then created (deposit date) as a last resort."""
    for key in ("issued", "published", "published-print",
                "published-online", "created"):
        y = _year_from_dateparts(work.get(key))
        if y:
            return y
    return None


def _map_type(work):
    """Map a Crossref work onto WORK_TYPES.

    `posted-content` is Crossref's umbrella type for preprints, letters,
    blog posts, posters, and anything else that doesn't fit its other
    record types -- distinguished only by `subtype`. Crossref's current
    posted-content enumeration (verified against its own schema-library
    markup guide, 2026-09-20) is exactly: preprint, letter, other, blog,
    poster. A subtype of "preprint", or no subtype at all (the ordinary
    case for a bare preprint deposit), is reported as our own
    "preprint"; every other named subtype is reported as "other" so a
    posted letter, blog post, or poster is never misreported as a
    preprint.

    This is the one case source_crossref.py cannot delegate to
    map_work_type() below: that helper maps a single raw value, and this
    decision genuinely depends on `type` AND `subtype` together. Every
    other Crossref `type` value maps through map_work_type() and
    _TYPE_MAP exactly like every other adapter's _map_type."""
    raw_type = work.get("type")
    if raw_type == "posted-content":
        sub = (work.get("subtype") or "").strip().lower()
        if sub and sub != "preprint":
            return "other"
        return "preprint"
    return map_work_type(raw_type, _TYPE_MAP)


def _authors(work):
    out = []
    for a in as_list(work.get("author")):
        if not isinstance(a, dict):
            continue
        given = a.get("given")
        family = a.get("family")
        name = a.get("name")          # organization-style author entries
        orcid = a.get("ORCID")
        if family or given:
            out.append(Author(given=given, family=family, orcid=orcid))
        elif name:
            out.append(Author(name=name, orcid=orcid))
    return out


def _locations(work):
    """Locations from the `link` array plus the DOI resolver landing page.
    Crossref does not assert OA, so every location is is_oa=False here."""
    out = []
    seen = set()
    for ln in as_list(work.get("link")):
        if not isinstance(ln, dict):
            continue
        url = ln.get("URL")
        if not url or url in seen:
            continue
        ctype = (ln.get("content-type") or "").lower()
        is_pdf = ctype == "application/pdf" or url.lower().endswith(".pdf")
        version = _VERSION_MAP.get(
            (ln.get("content-version") or "").lower())
        out.append(Location(
            url=url, is_oa=False, version=version,
            license=None,
            content_type="pdf" if is_pdf else "html",
            source=SOURCE_CROSSREF))
        seen.add(url)
    landing = work.get("URL")
    if landing and landing not in seen:
        out.append(Location(url=landing, is_oa=False, content_type="html",
                            source=SOURCE_CROSSREF))
    return out


def _license_url(work):
    """First license URL recorded on the work (records licensing, not OA).

    Finding (flagged during the P2-L3 fix, 2026-09-04 audit): shared the
    identical `work.get("license", []) or []` gap `parse_response` had --
    `or []` only rescues a FALSY value, so a truthy non-list "license"
    field would raise TypeError iterating it. Reuses the SAME `_as_list`
    helper already defined in this file for that fix, rather than
    restating the guard a second time."""
    for lic in as_list(work.get("license")):
        if isinstance(lic, dict) and lic.get("URL"):
            return lic.get("URL")
    return None


def parse_work(work):
    """Map one Crossref work dict to a Paper, or None for a titleless record."""
    if not isinstance(work, dict):
        return None

    title = _first(work.get("title"))
    venue = _first(work.get("container-title")) \
        or _first(work.get("short-container-title"))

    relevance = {}
    score = work.get("score")
    if isinstance(score, (int, float)) and score:
        relevance[SOURCE_CROSSREF] = float(score)

    locations = _locations(work)
    # Stamp the work-level license onto any location that lacks one.
    lic = _license_url(work)
    if lic:
        for loc in locations:
            if not loc.license:
                loc.license = lic

    url = work.get("URL")
    doi = work.get("DOI")
    if not url and doi:
        url = "https://doi.org/" + str(doi)

    paper = Paper(
        title=title,
        authors=_authors(work),
        year=_resolve_year(work),
        doi=doi,
        url=url,
        venue=venue,
        publisher=work.get("publisher"),
        type=_map_type(work),
        volume=work.get("volume"),
        issue=work.get("issue"),
        pages=work.get("page"),
        abstract=_strip_jats(work.get("abstract")),
        cited_by_count=work.get("is-referenced-by-count"),
        is_oa=False,                       # Crossref does not assert OA
        locations=locations,
        source=SOURCE_CROSSREF,
        relevance=relevance,
    )
    if not paper.title:
        return None
    return paper


def parse_response(data, query, limit):
    """Map a Crossref /works response into (papers, total_available).

    R3-M-03 (2026-09-12 audit fix): `limit` is the effective result ceiling
    the caller already computed and sent as `rows` -- a provider returning
    more records than requested previously had every one decoded into a
    `Paper` object regardless. The loop stops BEFORE calling parse_work on
    the next raw item once `limit` decoded Paper objects exist, so an
    oversized response can never construct the first excess object.
    `total_available` is read from the provider's own `total-results`
    field, independent of how many records this pass actually decodes."""
    papers = []
    total = None
    if isinstance(data, dict):
        message = data.get("message")
        if isinstance(message, dict):
            for w in as_list(message.get("items")):
                if len(papers) >= limit:
                    break
                p = parse_work(w)
                if p is not None:
                    papers.append(p)
            tr = message.get("total-results")
            if isinstance(tr, int):
                total = tr
    return papers, total


def _build_filter(query):
    """Compose the Crossref `filter` value from the query's year window.
    Crossref offers no reliable open-access filter, so open_access_only is not
    applied server-side (the federation engine filters merged results)."""
    clauses = []
    if query.year_from:
        clauses.append(f"from-pub-date:{query.year_from:04d}-01-01")
    if query.year_to:
        clauses.append(f"until-pub-date:{query.year_to:04d}-12-31")
    return ",".join(clauses)


class CrossrefSource(SourceAdapter):
    """Crossref REST /works adapter. No API key required."""

    source = SOURCE_CROSSREF
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        rows = max(1, min(1000, int(config.per_source_limit),
                          int(query.max_results)))
        params = {
            "query": query.text,
            "rows": rows,
            "offset": 0,
        }
        sort_field = _SORT_FIELD.get(query.sort)
        if sort_field:
            params["sort"] = sort_field
            params["order"] = "desc"
        filt = _build_filter(query)
        if filt:
            params["filter"] = filt
        if getattr(config, "contact_email", ""):
            params["mailto"] = config.contact_email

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

        try:
            data = http_get_json(
                _BASE_URL, params=params,
                timeout=read_timeout,
                deadline=deadline,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        papers, total = parse_response(data, query, rows)
        return SourceResult(self.source, ok=True, papers=papers[:rows],
                            elapsed_s=time.time() - t0, total_available=total)


__all__ = (
    "CrossrefSource", "parse_work", "parse_response", "_strip_jats",
)
