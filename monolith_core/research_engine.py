#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.research_engine -- federated search engine + proxy
================================================================================

Fans a SearchQuery out across every enabled source adapter, merges and ranks
the results into one SearchResponse, and exposes it through a proxy that keeps
the GUI thread free -- the same engine-isolation pattern compiler.py uses.

PIECES
------
    SOURCE_REGISTRY        source id -> adapter class (the wired sources)
    build_adapters         resolve the adapters to run for a query/config
    federated_search       concurrent fan-out + merge + rank -> SearchResponse
    merge_papers           lossless de-duplication across sources
    rank_papers            deterministic, transparent ranking
    AsyncResearchEngine    background worker (submit / poll_result / shutdown)
    ResearchProxy          the ONLY public entry point for the front-end

CONCURRENCY MODEL
-----------------
Each adapter runs on its OWN daemon thread writing into a result queue.  The
coordinator collects results until the per-search overall deadline
(config.overall_timeout_s); any source that has not reported by then is recorded
as a timeout (its straggler thread is a daemon, so it neither blocks the result
nor the interpreter on exit).  This bounds a federated search's wall-clock time
regardless of one slow provider, and -- combined with each adapter's no-raise
contract -- guarantees a result even under partial failure.

RANKING
-------
Ranking is deterministic and explainable (no opaque magic): per-source native
relevance is normalized to 0..1 and blended with query-term title coverage,
how many sources returned the work, a log-scaled citation signal, a mild
recency signal, and a small open-access nudge.  The `sort` mode re-orders by
recency or citations when requested, always with the blended score as the
tie-breaker so ordering is stable run to run.
================================================================================
"""

import copy
from collections import OrderedDict
import math
import sys
import time
import queue
import threading
import datetime

from monolith_core.async_runtime import replace_queued, publish_latest

from monolith_core.research_model import (
    SourceResult, SearchResponse, normalize_title_key,
    SORT_RECENCY, SORT_CITATIONS,
)
from monolith_core.research_config import (
    ResearchConfig, SOURCE_OPENALEX, SOURCE_CROSSREF, SOURCE_ARXIV,
    SOURCE_SEMANTIC_SCHOLAR, SOURCE_DOAJ, SOURCE_DBLP, SOURCE_EUROPE_PMC,
    SOURCE_PUBMED, SOURCE_CORE, SOURCE_ZENODO, SOURCE_HAL, SOURCE_OPENAIRE,
    SOURCE_UNPAYWALL, SEARCH_SOURCE_IDS,
)
from monolith_core.source_openalex import OpenAlexSource
from monolith_core.source_crossref import CrossrefSource
from monolith_core.source_arxiv import ArxivSource
from monolith_core.source_semantic_scholar import SemanticScholarSource
from monolith_core.source_doaj import DOAJSource
from monolith_core.source_dblp import DblpSource
from monolith_core.source_europepmc import EuropePmcSource
from monolith_core.source_pubmed import PubMedSource
from monolith_core.source_core import CoreSource
from monolith_core.source_zenodo import ZenodoSource
from monolith_core.source_hal import HalSource
from monolith_core.source_openaire import OpenAireSource
# Unpaywall is a Stage-2 enrichment pass, NOT a search adapter: it resolves one
# DOI at a time, so it is intentionally absent from SOURCE_REGISTRY below and is
# run after merge+rank instead (see federated_search).
from monolith_core.source_unpaywall import (
    UnpaywallEnricher, UNPAYWALL_ENRICH_BUDGET_S,
)


# Source id -> adapter class. CORE is key-required: it is built only when a key
# is configured (config.enabled_sources() omits keyless key-required sources).
SOURCE_REGISTRY = {
    SOURCE_OPENALEX: OpenAlexSource,
    SOURCE_CROSSREF: CrossrefSource,
    SOURCE_ARXIV: ArxivSource,
    SOURCE_SEMANTIC_SCHOLAR: SemanticScholarSource,
    SOURCE_DOAJ: DOAJSource,
    SOURCE_DBLP: DblpSource,
    SOURCE_EUROPE_PMC: EuropePmcSource,
    SOURCE_PUBMED: PubMedSource,
    SOURCE_CORE: CoreSource,
    SOURCE_ZENODO: ZenodoSource,
    SOURCE_HAL: HalSource,
    SOURCE_OPENAIRE: OpenAireSource,
}

# A timed-out adapter may be stuck below Python's cancellation boundary (for
# example in DNS).  Bound those stragglers process-wide rather than creating an
# unbounded daemon thread population on repeated searches.
_SOURCE_WORKER_SLOTS = threading.BoundedSemaphore(24)

def validate_source_registry():
    """Validate the catalog in normal and optimized Python runtimes."""
    registered = set(SOURCE_REGISTRY)
    declared = set(SEARCH_SOURCE_IDS)
    if registered != declared:
        raise RuntimeError(
            "research source drift: SOURCE_REGISTRY %r != SEARCH_SOURCE_IDS %r"
            % (sorted(registered), sorted(declared)))
    return True


validate_source_registry()


def available_source_ids():
    """The source ids this build can actually query (have an adapter)."""
    return tuple(SOURCE_REGISTRY.keys())


def build_adapters(config, query=None):
    """Instantiate the adapters to run: the config's enabled sources, narrowed
    to the query's `sources` when it specifies a subset, and to those that have
    a registered adapter in this build."""
    enabled = list(config.enabled_sources())
    if query is not None and query.sources:
        # Finding P2-L2 (2026-09-04 audit): SearchQuery.__init__ normalises
        # only the CONTAINER (a bare string becomes a one-item tuple) --
        # never each element -- so an element that is itself unhashable (a
        # list, a dict) survives construction and raises TypeError at
        # set() below. A selector this malformed cannot be resolved to any
        # real source id, so it degrades to "no sources matched" -- the
        # same well-formed empty SearchResponse federated_search already
        # returns for an empty adapter list -- rather than raising out of
        # this public entry point over a data-shape problem.
        try:
            wanted = set(query.sources)
        except TypeError:
            wanted = set()
        enabled = [s for s in enabled if s in wanted]
    adapters = []
    for sid in enabled:
        cls = SOURCE_REGISTRY.get(sid)
        if cls is not None:
            adapters.append(cls())
    return adapters


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------

def merge_papers(per_source_results):
    """Collapse duplicate works across sources into one record each, preserving
    first-seen order. Lossless: duplicates are folded in via Paper.merge_from
    (identifiers filled, citation counts maxed, locations + provenance
    unioned).

    Two passes (finding P2-M4, 2026-09-02 audit). The first merges exact
    dedup_key() matches -- two DOIs, two arXiv ids, two title+author+year
    keys, and so on -- but dedup_key() only ever returns ONE identity
    domain per paper, strong identifiers preferred, so a paper reported by
    one source with a DOI and by another source without one produces two
    DIFFERENT keys and never collides here even though they describe the
    same work. The second pass closes that gap: it connects surviving
    groups whose metadata_signature() -- the same normalized
    title+author+year construction, computed unconditionally regardless of
    whether a stronger identifier exists -- agrees exactly, folding the
    later group into the earlier one via the same merge_from() the first
    pass already uses."""
    order = []
    by_key = {}
    for res in per_source_results:
        for paper in res.papers:
            # Finding P2-L2 (2026-09-04 audit): SourceResult.__init__ does
            # `self.papers = list(papers) if papers else []` with no
            # per-element filtering, so `SourceResult(src, papers=[None])`
            # is trivially constructible through the public API and would
            # reach `paper.dedup_key()` below and raise AttributeError.
            # Skipped like any other malformed item elsewhere in this
            # codebase (a decoded paste item, an import_citation_record
            # entry) -- one bad entry never aborts the merge of the rest.
            if paper is None or not hasattr(paper, "dedup_key"):
                continue
            key = paper.dedup_key()
            existing = by_key.get(key)
            if existing is None:
                by_key[key] = paper
                order.append(key)
            else:
                existing.merge_from(paper)

    by_signature = {}
    merged_away = set()
    for key in order:
        paper = by_key[key]
        sig = paper.metadata_signature()
        if not sig:
            continue
        target_key = by_signature.get(sig)
        if target_key is None:
            by_signature[sig] = key
        else:
            # R3-M-02 (2026-09-12 audit fix): a shared title/first-author/
            # year signature is not enough on its own -- if both groups
            # also carry a non-null value for the SAME strong-identifier
            # domain (DOI, arXiv id, PMID) and those values genuinely
            # differ, merging would silently discard one of two real,
            # conflicting identities (merge_from's own "fill any we are
            # missing" rule keeps whichever happened to be scalar-assigned
            # first). Left as two separate records instead -- the same
            # conservative choice this pass already makes for a paper with
            # no usable title at all (skipped above), rather than guessing
            # which identifier is the "real" one.
            target = by_key[target_key]
            if target.has_conflicting_strong_identifier(paper):
                continue
            target.merge_from(paper)
            merged_away.add(key)

    return [by_key[k] for k in order if k not in merged_away]


# ---------------------------------------------------------------------------
# Rank
# ---------------------------------------------------------------------------

# Blended-relevance weights. They sum (with the OA nudge) to ~1.0 and are kept
# here, named, so the ranking is auditable rather than hidden in a formula.
_W_NATIVE = 0.40       # source-reported relevance (normalized per source)
_W_TITLE = 0.30        # fraction of query terms present in the title
_W_SOURCES = 0.12      # corroboration: how many sources returned the work
_W_CITES = 0.10        # log-scaled citation count
_W_RECENCY = 0.05      # mild preference for newer work
_OA_NUDGE = 0.03       # small bonus for an open-access full text
_RECENCY_WINDOW_YEARS = 30


def _log1p_nonnegative_int(value):
    """math.log1p for a non-negative int of any size, including one too
    large for float() to accept (L15-N-04, 2026-09-15 audit).

    Paper._coerce_int() bounds cited_by_count below at zero but not above,
    and Python ints are arbitrary precision, so a provider (or a malformed
    response) can hand back a value with thousands of digits. math.log1p
    converts its argument to a C double first; a value that large is nowhere
    near representable as one, so the direct call raises OverflowError
    before any log is computed -- crashing rank_papers() outright for the
    whole result set over one paper's field, not just returning a poor
    score for it.

    An ordinary citation count takes the plain math.log1p path, unchanged.
    Only on overflow does this shift the value down to at most 53 bits (the
    exact range a float can hold) and add back the shift in the equivalent
    log(2) term: log(v) == log(mantissa * 2**shift) == log(mantissa) +
    shift*log(2). Using log1p(mantissa) instead of log(mantissa) keeps the
    same function throughout; the "+1" it adds is negligible at this
    magnitude. This only has to preserve relative order for ranking, not
    reproduce an exact value, so the approximation is fit for purpose."""
    if value <= 0:
        return 0.0
    try:
        return math.log1p(value)
    except OverflowError:
        shift = max(0, value.bit_length() - 53)
        mantissa = value >> shift
        return math.log1p(mantissa) + shift * math.log(2.0)


def _blended_score(paper, terms, src_max, max_cited, cur_year):
    """Compute a 0..~1 relevance score for one paper. Pure + deterministic."""
    # Native relevance: best per-source score, each normalized by that source's
    # maximum in this result set (scores are not comparable across sources).
    native = 0.0
    for src, score in paper.relevance.items():
        ceiling = src_max.get(src, 0.0)
        if ceiling > 0:
            native = max(native, score / ceiling)

    # Title coverage: fraction of query terms appearing in the title.
    coverage = 0.0
    if terms:
        title_words = set(normalize_title_key(paper.title).split())
        if title_words:
            hits = sum(1 for t in terms if t in title_words)
            coverage = hits / len(terms)

    # Citation signal: log-scaled, normalized to the set's maximum.
    cites = 0.0
    if max_cited > 0 and paper.cited_by_count:
        cites = (_log1p_nonnegative_int(paper.cited_by_count)
                 / _log1p_nonnegative_int(max_cited))

    # Recency: linearly from 0 (>= window years old) to 1 (current year).
    recency = 0.0
    if paper.year:
        recency = (paper.year - (cur_year - _RECENCY_WINDOW_YEARS)) \
            / float(_RECENCY_WINDOW_YEARS)
        recency = max(0.0, min(1.0, recency))

    sources = min(len(paper.sources) / 3.0, 1.0)
    oa = _OA_NUDGE if paper.is_oa else 0.0

    return (_W_NATIVE * native + _W_TITLE * coverage
            + _W_SOURCES * sources + _W_CITES * cites
            + _W_RECENCY * recency + oa)


def rank_papers(papers, query, limit=None):
    """Order merged papers by the requested sort mode (default: blended
    relevance) and truncate to `limit`. Deterministic for stable output."""
    if not papers:
        return []

    # Per-source maxima for normalizing native relevance scores.
    src_max = {}
    for p in papers:
        for src, score in p.relevance.items():
            if score > src_max.get(src, 0.0):
                src_max[src] = score
    max_cited = 0
    for p in papers:
        if p.cited_by_count and p.cited_by_count > max_cited:
            max_cited = p.cited_by_count

    cur_year = datetime.datetime.now().year
    terms = [t for t in normalize_title_key(query.text).split() if t]

    scored = [(_blended_score(p, terms, src_max, max_cited, cur_year), p)
              for p in papers]

    if query.sort == SORT_RECENCY:
        scored.sort(key=lambda t: (-(t[1].year or 0), -t[0],
                                   t[1].title or ""))
    elif query.sort == SORT_CITATIONS:
        scored.sort(key=lambda t: (-(t[1].cited_by_count or 0), -t[0],
                                   t[1].title or ""))
    else:
        scored.sort(key=lambda t: (-t[0], -(t[1].cited_by_count or 0),
                                   -(t[1].year or 0), t[1].title or ""))

    ranked = [p for _score, p in scored]
    if limit and limit > 0:
        ranked = ranked[:limit]
    return ranked


# ---------------------------------------------------------------------------
# Federated search (concurrent, bounded)
# ---------------------------------------------------------------------------

def _run_one(adapter, query, config, out_q, deadline=None):
    """Worker body for one source. Adapters honor a no-raise contract, but we
    guard anyway so a programming error in one adapter cannot poison the run.
    `deadline` is the federation's shared absolute monotonic deadline; the
    adapter clamps its own read timeout + retries to it so no single source can
    outlast the overall search."""
    if not _SOURCE_WORKER_SLOTS.acquire(blocking=False):
        out_q.put(SourceResult(adapter.source, ok=False,
                               error="source worker pool saturated"))
        return
    try:
        try:
            result = adapter.search(query, config, deadline=deadline)
            # Finding P2-L2 (2026-09-04 audit): SourceAdapter.search's own
            # contract promises a SourceResult AND promises never to
            # raise, but nothing enforced the first half of that promise.
            # An adapter that returns None (or any other non-SourceResult)
            # WITHOUT raising would reach federated_search's collector as
            # `res`, whose `res.source` lookup then raises AttributeError
            # from a public entry point over one misbehaving adapter.
            # Enforced here, at the one seam every adapter's result
            # already passes through -- the same seam the crash guard
            # immediately below enforces the "never raises" half at.
            if not isinstance(result, SourceResult):
                result = SourceResult(
                    adapter.source, ok=False,
                    error="adapter returned %s instead of a SourceResult"
                    % (type(result).__name__,))
            out_q.put(result)
        except Exception as ex:  # defensive: should never happen
            out_q.put(SourceResult(adapter.source, ok=False,
                                   error=f"adapter crashed: {ex}"))
    finally:
        _SOURCE_WORKER_SLOTS.release()


def _filter_open_access_only(papers, open_access_only):
    """`papers` unchanged if `open_access_only` is falsy; otherwise only
    those with `is_oa` True.

    M-14 (2026-09-07 audit): most source adapters apply
    `query.open_access_only` themselves before returning results, but
    Crossref cannot -- its own `_build_filter` docstring says so
    explicitly, stating this filtering is deferred to "the federation
    engine" filtering merged results. No such filter previously existed
    anywhere in this module, so a Crossref-only non-open record survived
    an `open_access_only` query untouched. `is_oa` is `Paper`'s own
    positive-evidence field (set directly by a source that DOES assert
    it, by `_pick_best_oa` finding a genuine OA location, or by Unpaywall
    enrichment discovering one) -- exactly the "explicit positive
    evidence" the audit's own recommendation calls for, so no second,
    source-specific check is added here.

    Called AFTER Unpaywall enrichment in `federated_search`, never
    before: enrichment can set `is_oa` True on a paper that arrived
    without it, and filtering earlier would wrongly discard a paper this
    same search is about to confirm is genuinely open access."""
    if not open_access_only:
        return papers
    return [p for p in papers if p.is_oa]


def federated_search(query, config, adapters=None):
    """Run `query` across all resolved sources concurrently, merge + rank, and
    return a SearchResponse. Bounded by config.overall_timeout_s; partial
    results are returned with timed-out sources flagged. Never raises."""
    if query is None or query.is_empty():
        return SearchResponse(query, papers=[], per_source=[], elapsed_s=0.0)

    if adapters is None:
        adapters = build_adapters(config, query)
    if not adapters:
        return SearchResponse(query, papers=[], per_source=[], elapsed_s=0.0)

    t0 = time.monotonic()
    # One shared deadline for the whole search: every adapter clamps its read
    # timeout and retries to it (single source of truth), and the collector
    # below stops waiting at it. This is what makes the budget coherent -- a
    # single slow source (arXiv) can neither outlast nor hang the search.
    deadline = t0 + float(config.overall_timeout_s)
    out_q = queue.Queue()
    for adapter in adapters:
        threading.Thread(
            target=_run_one, args=(adapter, query, config, out_q, deadline),
            daemon=True, name=f"research-{adapter.source}").start()

    collected = {}
    expected = [a.source for a in adapters]
    while len(collected) < len(expected):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            res = out_q.get(timeout=remaining)
        except queue.Empty:
            break
        collected[res.source] = res

    timeout_msg = f"timed out (> {float(config.overall_timeout_s):g}s overall)"
    for sid in expected:
        if sid not in collected:
            collected[sid] = SourceResult(sid, ok=False, error=timeout_msg)
    per_source = [collected[sid] for sid in expected]

    merged = merge_papers(per_source)
    # R3-M-01 (2026-09-12 audit fix): rank the FULL merged set -- no limit
    # here. rank_papers has exactly one caller (this one); each source
    # adapter already caps its own fetch size (e.g. CrossrefSource's own
    # `rows` is bounded by config.per_source_limit), so the merged set
    # reaching this point is already naturally bounded, not unbounded work.
    ranked = rank_papers(merged, query, limit=None)

    # Stage 2 (optional): Unpaywall open-access enrichment over the FULL
    # ranked set (previously only the already-truncated top `limit`; see
    # the R3-M-01 note below for why truncating first was the defect).
    # Enrichment is gated on the panel toggle and on having a contact email
    # (Unpaywall requires one), runs within its own bounded budget and
    # lookup cap regardless of how many candidates it is handed, and is
    # wrapped so it can never break or hang a search.
    if config.is_source_enabled(SOURCE_UNPAYWALL) and config.contact_email:
        try:
            # R3-N-01 (audit fix): intersect with the search's own shared
            # `deadline` (line ~399) instead of granting a fresh budget from
            # whatever moment enrichment happens to start -- the module's own
            # invariant is that nothing may outlast that one deadline, and an
            # unconditional `now + UNPAYWALL_ENRICH_BUDGET_S` ignored it
            # entirely, letting enrichment extend the total search past
            # config.overall_timeout_s regardless of how much of it
            # collection/merge/rank had already spent. Skip the call outright
            # once the shared deadline has already passed, rather than still
            # attempting a doomed enrichment with sub-zero time left.
            now = time.monotonic()
            enrich_deadline = min(deadline, now + float(UNPAYWALL_ENRICH_BUDGET_S))
            if enrich_deadline > now:
                UnpaywallEnricher().enrich(ranked, config, deadline=enrich_deadline)
        except Exception:
            pass  # enrichment is best-effort; never let it affect the response

    # M-14 (2026-09-07 audit): enforce open_access_only as an explicit,
    # universal post-filter -- see _filter_open_access_only's own
    # docstring for why this belongs here (after enrichment, not before)
    # and why per-source filtering alone was insufficient (Crossref
    # cannot filter server-side and relied on a federation-level filter
    # that did not previously exist).
    ranked = _filter_open_access_only(ranked, query.open_access_only)

    # R3-M-01 (2026-09-12 audit fix): the display limit is applied HERE,
    # last -- after ranking the complete set, after enrichment, and after
    # the universal open-access filter -- not folded into rank_papers's own
    # early truncation above. Previously ranking truncated to this same
    # limit BEFORE the filter ran: a high-ranked but ineligible record
    # could occupy every retained slot, and the filter then had nothing
    # eligible left to return even when plenty of lower-ranked eligible
    # records were already present in `merged` (reproduced: two high-
    # ranked non-open records and three lower-ranked open records, limit
    # 2, returned zero -- filtering the full set first, THEN truncating to
    # 2, correctly returns two of the three eligible records). A plain
    # slice, not a second rank_papers call: the set is already in its
    # final, correctly-ordered form, and re-ranking after filtering could
    # shift results (rank_papers renormalizes per-source relevance maxima
    # against whatever set it is given) for no reason.
    limit = min(int(query.max_results), int(config.total_limit))
    if limit and limit > 0:
        ranked = ranked[:limit]

    return SearchResponse(query, papers=ranked, per_source=per_source,
                          elapsed_s=time.monotonic() - t0)


# ---------------------------------------------------------------------------
# Async worker (keeps the GUI thread free) + proxy
# ---------------------------------------------------------------------------

def _cache_key(query, config_fingerprint):
    """A hashable, deterministic key for `query`. SearchQuery defines no
    __eq__/__hash__ of its own, so two separately-constructed instances with
    identical fields need this to be recognized as the same search. Returns
    None (meaning: never cache this one) if the query contains anything
    unhashable -- the P2-L2 audit already found query.sources can carry a
    non-string entry that survives construction; this must degrade to an
    automatic cache-miss, never crash a search (finding P2-L4, 2026-09-02
    audit)."""
    key = (config_fingerprint, query.text, query.max_results,
           query.year_from, query.year_to,
           query.open_access_only, query.sources, query.sort)
    try:
        hash(key)
    except TypeError:
        return None
    return key


_CACHE_MAX_ENTRIES = 64
_CACHE_MAX_BYTES = 16 * 1024 * 1024


def _owned_size(value):
    """Conservative retained-size estimate for one detached response graph."""
    total = 0
    seen = set()
    pending = [value]
    while pending:
        current = pending.pop()
        marker = id(current)
        if marker in seen:
            continue
        seen.add(marker)
        try:
            total += sys.getsizeof(current)
        except TypeError:
            continue
        if isinstance(current, dict):
            pending.extend(current.keys())
            pending.extend(current.values())
        elif isinstance(current, (list, tuple, set, frozenset)):
            pending.extend(current)
        else:
            for slot in getattr(type(current), "__slots__", ()):
                if isinstance(slot, str) and hasattr(current, slot):
                    pending.append(getattr(current, slot))
    return total


def _cacheable_response(response):
    return all(result.ok for result in response.per_source)


class AsyncResearchEngine:
    """Background worker that runs federated searches off the main thread.
    GUI submits a query and polls for the (request_id, SearchResponse) result;
    the worker never blocks the caller. Mirrors AsyncLatexCompiler's shape."""

    def __init__(self, config):
        self._config = config
        self.results_queue = queue.Queue(maxsize=1)
        self._in_queue = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._next_id = 1
        self._queue_lock = threading.Lock()
        # Maps _cache_key(query) -> (timestamp, SearchResponse). Only ever
        # touched from this engine's own single worker thread (_run_loop),
        # so no additional lock is needed. Wires up config.cache_enabled /
        # cache_ttl_s, which previously existed but nothing consulted
        # (finding P2-L4, 2026-09-02 audit).
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self._config_fingerprint = config.fingerprint()
        # This is an owned resource, not fire-and-forget work.  A daemon
        # thread would let the process discard a search in the middle of a
        # network/cache operation and, more importantly, would let the UI
        # report a successful shutdown while the old engine was still live.
        self._worker = threading.Thread(
            target=self._run_loop, name="ResearchEngineWorker", daemon=False)
        self._worker.start()

    @property
    def config(self):
        return self._config

    def submit(self, query):
        """Queue a search; return its request id, or ``None`` if this
        engine has already been shut down. Non-blocking.

        N-14 (2026-09-11 audit) fix: previously had NO check on ``_stop``
        at all -- the only one of the three sibling engines
        (AsyncStatsEngine, AsyncPageWorker are the other two) missing
        even the basic guard, so a submission racing an in-progress
        shutdown could always enqueue real work that the worker would
        then compute and publish after shutdown() had already returned.
        Checked both before AND under _queue_lock (the same double-check
        shape as AsyncStatsEngine.submit, which has the fuller reasoning
        for why this closes the race completely regardless of how
        submit() and shutdown() interleave): the outer check is a fast
        path avoiding needless lock contention once this engine has been
        down for a while; the inner one, taken under the SAME lock
        shutdown() uses for its own queue replacement, is what makes the
        guarantee correct rather than merely likely."""
        if self._stop.is_set():
            return None
        with self._queue_lock:
            if self._stop.is_set():
                return None
            req_id = self._next_id
            self._next_id += 1
            replace_queued(self._in_queue, (req_id, query))
        return req_id

    def poll_result(self):
        """Non-blocking fetch of the next (request_id, SearchResponse), or
        None when nothing is ready."""
        try:
            return self.results_queue.get_nowait()
        except queue.Empty:
            return None

    def shutdown(self, timeout_s=2.0):
        """Request stop and wait boundedly for definitive termination.

        A source adapter can still be inside its bounded network request when
        shutdown begins.  In that case this method returns ``False`` and
        deliberately retains ``_worker`` so the owner can retry.  It never
        launches an untracked reaper and never claims completion merely
        because a timeout elapsed.
        """
        self._stop.set()
        with self._queue_lock:
            replace_queued(self._in_queue, None)
        if threading.current_thread() is self._worker:
            raise RuntimeError("research engine worker cannot join itself")
        self._worker.join(max(0.0, float(timeout_s)))
        return not self._worker.is_alive()

    def shutdown_complete(self):
        """Return whether the owned worker has definitively terminated."""
        return not self._worker.is_alive()

    def _run_loop(self):
        while not self._stop.is_set():
            try:
                item = self._in_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            req_id, query = item
            try:
                response = self._search_with_cache(query)
            except Exception as ex:  # defensive; federated_search is no-raise
                response = SearchResponse(
                    query, papers=[],
                    per_source=[SourceResult(
                        "engine", ok=False,
                        error=f"search failed: {ex}")])
            # N-14 (2026-09-11 audit) fix: re-checked immediately before
            # publish, mirroring AsyncStatsEngine/AsyncPageWorker's
            # identical fix -- a shutdown requested while this (possibly
            # slow, network-bound) search was still running previously
            # had no effect until AFTER the stale response was already
            # published.
            if self._stop.is_set():
                return
            publish_latest(self.results_queue, (req_id, response))

    def _search_with_cache(self, query):
        """federated_search(query, self._config), transparently served from
        an in-memory cache when config.cache_enabled and a fresh (within
        cache_ttl_s) entry exists for an identical query (finding P2-L4,
        2026-09-02 audit -- these settings existed but nothing consulted
        them). Cache lives for this engine's own lifetime; a fresh submit()
        after shutdown()/reconstruction starts empty."""
        if not self._config.cache_enabled:
            return federated_search(query, self._config)
        key = _cache_key(query, self._config_fingerprint)
        if key is None:
            return federated_search(query, self._config)
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None:
            ts, response, _size = cached
            if now - ts < self._config.cache_ttl_s:
                self._cache.move_to_end(key)
                return copy.deepcopy(response)
            self._cache_bytes -= cached[2]
            del self._cache[key]
        response = federated_search(query, self._config)
        completed_at = time.monotonic()
        if _cacheable_response(response):
            detached = copy.deepcopy(response)
            size = _owned_size(detached)
            if size <= _CACHE_MAX_BYTES:
                self._cache[key] = (completed_at, detached, size)
                self._cache_bytes += size
                self._prune_cache(completed_at)
        return response

    def _prune_cache(self, now):
        """Drop entries past cache_ttl_s so a long session with many
        distinct queries doesn't grow this dict unbounded."""
        ttl = self._config.cache_ttl_s
        expired = [k for k, (ts, _r, _size) in self._cache.items()
                  if now - ts >= ttl]
        for k in expired:
            self._cache_bytes -= self._cache.pop(k)[2]
        while (len(self._cache) > _CACHE_MAX_ENTRIES
               or self._cache_bytes > _CACHE_MAX_BYTES):
            _key, (_ts, _response, size) = self._cache.popitem(last=False)
            self._cache_bytes -= size


class ResearchProxy:
    """The single public entry point to the research engine for the front-end
    (engine isolation). Owns an AsyncResearchEngine; callers submit/poll or use
    the blocking helper for scripts/tests."""

    def __init__(self, config=None):
        self._config = config or ResearchConfig.load()
        self._engine = AsyncResearchEngine(self._config)

    @property
    def config(self):
        return self._config

    def enabled_sources(self):
        """Sources that are both enabled in config AND have an adapter."""
        registered = set(SOURCE_REGISTRY.keys())
        return tuple(s for s in self._config.enabled_sources()
                     if s in registered)

    def submit(self, query):
        return self._engine.submit(query)

    def poll_result(self):
        return self._engine.poll_result()

    def shutdown(self):
        return self._engine.shutdown()

    def shutdown_complete(self):
        return self._engine.shutdown_complete()


__all__ = (
    "SOURCE_REGISTRY", "validate_source_registry",
    "available_source_ids", "build_adapters",
    "federated_search", "merge_papers", "rank_papers",
    "AsyncResearchEngine", "ResearchProxy",
)
