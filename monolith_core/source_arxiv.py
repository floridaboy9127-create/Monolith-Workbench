#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.source_arxiv -- arXiv source adapter
================================================================================

Maps the arXiv API onto the Paper model.  Unlike OpenAlex and
Crossref, arXiv returns an ATOM XML feed, so this adapter uses http_get_bytes
and the standard-library xml.etree.ElementTree parser.

Endpoint + request (verified against the arXiv API User's Manual):
    GET https://export.arxiv.org/api/query
        search_query   field-scoped query; topical text is sent as all:<text>
        start          0-based paging offset
        max_results    page size
        sortBy         relevance | submittedDate | lastUpdatedDate
        sortOrder      ascending | descending

Atom namespaces (exact, from the manual):
    atom        http://www.w3.org/2005/Atom
    opensearch  http://a9.com/-/spec/opensearch/1.1/
    arxiv       http://arxiv.org/schemas/atom

Entry fields consumed:
    <id>            the abs URL incl. version  -> normalized arXiv id
    <title>         title (whitespace squeezed)
    <summary>       abstract
    <author><name>  authors
    <published>     publication timestamp      -> year
    <link>          rel/type/title/href; the PDF link has title="pdf" /
                    type="application/pdf"; the alternate link is the abs page
    arxiv:doi       published-version DOI (when the e-print was published)
    arxiv:journal_ref  journal reference (used as venue when published)

Every arXiv e-print is open access, so the PDF and abstract-page locations are
recorded with is_oa=True and the work is flagged open access.  arXiv exposes no
citation count and no numeric relevance score, so those stay None/empty and the
federation ranker relies on the other available signals.

XML parsing reads the original response BYTES (ElementTree rejects a unicode
string that declares an encoding), and every field access is defensive so a
partially-formed entry degrades to None rather than raising.
================================================================================
"""

import time
import xml.etree.ElementTree as ET

from monolith_core.research_http import (
    RateLimiter,
    SourceAdapter, http_get_bytes, build_user_agent, HttpError,
)
from monolith_core.research_config import (
    SOURCE_ARXIV, DEFAULT_OVERALL_TIMEOUT_S,
)
from monolith_core.research_model import (
    Paper, Author, Location, SourceResult,
    SORT_RELEVANCE, SORT_RECENCY, SORT_CITATIONS, clean_text,
)

_BASE_URL = "https://export.arxiv.org/api/query"

# arXiv's export API is markedly slower than the JSON sources and can take well
# over ten seconds under load, so we give it a generous read-timeout floor
# rather than letting the fast-source default cut it off. The federation's
# overall deadline (config.overall_timeout_s) is wide enough to include it, and
# the adapter now clamps the read timeout to that deadline so a slow arXiv can
# never outlast the whole search (see ArxivSource.search).
_ARXIV_TIMEOUT_FLOOR_S = 30.0

# arXiv asks callers to leave a >=3s gap between successive requests (its export
# API is slow and, as of early 2026, enforces this with HTTP 429 -- the official
# manual asks for a 3-second delay between repeated calls). We honor it from the
# client side with a process-wide minimum interval guarded by a lock, so back-
# to-back searches and test loops self-space instead of being rate-limited. The
# same value is used as the retry backoff floor for arXiv. Exposed as a module
# attribute so tests can lower it (set to 0 to disable the wait).
_ARXIV_MIN_INTERVAL_S = 3.0
_THROTTLE = RateLimiter()


_NS = {
    "a": "http://www.w3.org/2005/Atom",
    "o": "http://a9.com/-/spec/opensearch/1.1/",
    "arxiv": "http://arxiv.org/schemas/atom",
}

# arXiv sortBy values for our three sort modes. arXiv has no citation ordering,
# so SORT_CITATIONS falls back to relevance (the ranker re-sorts by citation
# count across merged sources afterward).
_SORT_BY = {
    SORT_RELEVANCE: "relevance",
    SORT_RECENCY: "submittedDate",
    SORT_CITATIONS: "relevance",
}


def _entry_links(entry):
    """Return (pdf_url, abs_url) from an entry's <link> elements."""
    pdf_url = None
    abs_url = None
    for ln in entry.findall("a:link", _NS):
        href = ln.get("href")
        if not href:
            continue
        rel = (ln.get("rel") or "").lower()
        typ = (ln.get("type") or "").lower()
        title = (ln.get("title") or "").lower()
        if title == "pdf" or typ == "application/pdf":
            pdf_url = href
        elif rel == "alternate" or typ == "text/html":
            abs_url = href
    return pdf_url, abs_url


def parse_entry(entry):
    """Map one Atom <entry> Element to a Paper, or None when it has no title."""
    title = clean_text(entry.findtext("a:title", namespaces=_NS))
    if not title:
        return None

    abstract = clean_text(entry.findtext("a:summary", namespaces=_NS))
    id_url = entry.findtext("a:id", namespaces=_NS)
    published = entry.findtext("a:published", namespaces=_NS)
    doi = clean_text(entry.findtext("arxiv:doi", namespaces=_NS))
    journal_ref = clean_text(entry.findtext("arxiv:journal_ref",
                                            namespaces=_NS))

    authors = []
    for au in entry.findall("a:author", _NS):
        name = clean_text(au.findtext("a:name", namespaces=_NS))
        if name:
            authors.append(Author(name=name))

    pdf_url, abs_url = _entry_links(entry)
    landing = abs_url or id_url

    locations = []
    if pdf_url:
        locations.append(Location(
            url=pdf_url, is_oa=True, version="submittedVersion",
            content_type="pdf", source=SOURCE_ARXIV))
    if landing:
        locations.append(Location(
            url=landing, is_oa=True, content_type="html",
            source=SOURCE_ARXIV))

    paper = Paper(
        title=title,
        authors=authors,
        year=published,                 # Paper coerces the ISO date to a year
        doi=doi,                        # present only when the e-print was published
        arxiv_id=id_url,                # normalized (prefix/version stripped)
        url=landing,
        venue=journal_ref,              # journal reference when published
        publisher=None,
        type="preprint",
        abstract=abstract,
        cited_by_count=None,            # arXiv exposes none
        is_oa=True,                     # every arXiv e-print is open access
        locations=locations,
        source=SOURCE_ARXIV,
    )
    return paper


_ATOM_FEED_TAG = "{http://www.w3.org/2005/Atom}feed"


class _RejectDoctypeBuilder(ET.TreeBuilder):
    """ElementTree target that refuses any DOCTYPE declaration, regardless
    of the feed's encoding (R3-N-04 audit fix). The prior approach
    byte-scanned the raw prolog for markup tokens before any decoding
    happened, so it only ever recognized ASCII/UTF-8 spellings and the
    UTF-8 BOM -- a UTF-16 feed's different BOM and interleaved zero bytes
    never matched any of its patterns, so the scan concluded "no DOCTYPE"
    without having examined anything meaningful, and a malicious UTF-16
    feed reached ElementTree's entity expansion untouched. This callback
    fires from the parser itself, after it has already correctly decoded
    the byte stream per the feed's own encoding declaration, so it is
    encoding-independent by construction rather than by enumeration.
    ``xml.etree.ElementTree`` EXPANDS internal entities, so a feed
    carrying ``<!DOCTYPE ... [ <!ENTITY ... > ]>`` can force a "billion
    laughs" memory-exhaustion expansion; a legitimate arXiv Atom feed
    never carries a prolog DTD, so refusing one closes that DoS on ANY
    input while a real feed passes untouched. External-entity resolution
    is already refused by expat, so this closes the one remaining entity
    vector."""

    def doctype(self, name, pubid, system):
        raise HttpError(
            "arXiv feed carries an XML DOCTYPE, which is not permitted "
            "(possible entity-expansion payload)")


def parse_feed(xml_bytes, limit):
    """Parse an arXiv Atom feed (bytes) into (papers, total_available).
    Raises HttpError on malformed XML so the adapter can report it cleanly.

    R3-M-03 (2026-09-12 audit fix): `limit` is the effective result ceiling
    the caller already computed and sent as `max_results`. The loop stops
    BEFORE calling parse_entry on the next raw <entry> once `limit` decoded
    Paper objects exist, so a provider returning more entries than
    requested can never have every one of them decoded regardless.
    `total_available` is read from the feed's own <o:totalResults>,
    independent of the cap."""
    try:
        root = ET.fromstring(
            xml_bytes, parser=ET.XMLParser(target=_RejectDoctypeBuilder()))
    except ET.ParseError as ex:
        raise HttpError(f"malformed Atom feed: {ex}") from None

    # A 200-OK body that parses but is NOT an Atom feed (e.g. an HTML overload
    # or error page arXiv sometimes returns) would otherwise yield zero entries
    # and masquerade as a legitimate empty result. Treat it as an error so the
    # adapter reports it honestly instead of as a silent "no results".
    if root.tag != _ATOM_FEED_TAG:
        raise HttpError(
            "unexpected non-Atom response from arXiv "
            f"(root <{root.tag}>); the service may be overloaded") from None

    papers = []
    for entry in root.findall("a:entry", _NS):
        if len(papers) >= limit:
            break
        p = parse_entry(entry)
        if p is not None:
            papers.append(p)

    total = None
    total_text = root.findtext("o:totalResults", namespaces=_NS)
    if total_text:
        try:
            total = int(total_text.strip())
        except (TypeError, ValueError):
            total = None
    return papers, total


# arXiv search-field prefixes and boolean operators (from the API User's
# Manual). Used to detect when the user typed an explicit query we should pass
# through verbatim, versus free text we scope across all fields.
_ARXIV_FIELD_PREFIXES = ("ti:", "au:", "abs:", "co:", "jr:", "cat:",
                         "rn:", "id:", "all:")
_ARXIV_BOOL_OPS = ("and", "or", "not", "andnot")


def _build_search_query(query):
    """Build a robust arXiv ``search_query``.

    arXiv treats a bare space in ``search_query`` as a separator that EXTENDS
    the query across fields, not as a within-field AND, and it has no implicit
    AND between unscoped words -- so a naive ``all:graph neural networks`` is
    parsed as ``all:graph`` plus two loose terms and returns erratic or empty
    results. The manual's robust form scopes each term and joins them with AND
    (e.g. ``all:graph AND all:neural AND all:networks``).

    If the user already typed an explicit query -- a field prefix (ti:, au:,
    ...), a boolean operator (AND/OR/NOT/ANDNOT), or a double-quoted phrase --
    we pass it through verbatim and let arXiv parse it. Otherwise we scope each
    whitespace-separated term to ``all:`` and AND them together."""
    text = (query.text or "").strip()
    if not text:
        return ""
    low = text.lower()
    has_field = any(p in low for p in _ARXIV_FIELD_PREFIXES)
    padded = f" {low} "
    has_bool = any(f" {op} " in padded for op in _ARXIV_BOOL_OPS)
    has_quote = '"' in text
    if has_field or has_bool or has_quote:
        return text
    terms = text.split()
    return " AND ".join("all:" + t for t in terms)


class ArxivSource(SourceAdapter):
    """arXiv Atom API adapter. No API key required."""

    source = SOURCE_ARXIV
    requires_key = False

    def search(self, query, config, deadline=None):
        t0 = time.time()
        if query is None or query.is_empty():
            return SourceResult(self.source, ok=True, papers=[],
                                elapsed_s=time.time() - t0)

        max_results = max(1, min(int(config.per_source_limit),
                                 int(query.max_results)))
        params = {
            "search_query": _build_search_query(query),
            "start": 0,
            "max_results": max_results,
            "sortBy": _SORT_BY.get(query.sort, "relevance"),
            "sortOrder": "descending",
        }

        # Coherent time budget. arXiv is slow, so its per-attempt read timeout
        # is floored well above the fast-source default -- but never beyond the
        # federation's overall window, so a single source can't be configured
        # to outlast the whole search. The absolute `deadline` (preferred: the
        # federation's shared one; else derived from the overall budget for
        # standalone/test use) bounds the TOTAL time across retries.
        overall = float(getattr(config, "overall_timeout_s",
                                DEFAULT_OVERALL_TIMEOUT_S))
        read_timeout = min(
            max(float(config.source_timeout_s), _ARXIV_TIMEOUT_FLOOR_S),
            overall)
        if deadline is None:
            deadline = time.monotonic() + overall

        # Honor arXiv's polite request spacing (bounded by the deadline so it
        # can never push this request past its budget).
        _THROTTLE.wait(_ARXIV_MIN_INTERVAL_S, deadline)

        try:
            body = http_get_bytes(
                _BASE_URL, params=params,
                timeout=read_timeout,
                deadline=deadline,
                backoff_floor_s=_ARXIV_MIN_INTERVAL_S,
                user_agent=build_user_agent(config))
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        try:
            papers, total = parse_feed(body, max_results)
        except HttpError as ex:
            return SourceResult(self.source, ok=False, error=str(ex),
                                elapsed_s=time.time() - t0)

        # The arXiv API query does not support a year window, so honor
        # SearchQuery's year filters here for consistency with the other
        # sources.
        if query.year_from or query.year_to:
            lo = query.year_from or 0
            hi = query.year_to or 9999
            papers = [p for p in papers
                      if p.year is None or (lo <= p.year <= hi)]
        if query.open_access_only:
            # Every arXiv record is OA, so this is a no-op, but kept explicit
            # so the contract matches the other adapters.
            papers = [p for p in papers if p.is_oa]

        return SourceResult(self.source, ok=True, papers=papers[:max_results],
                            elapsed_s=time.time() - t0, total_available=total)


__all__ = (
    "ArxivSource", "parse_entry", "parse_feed",
)
