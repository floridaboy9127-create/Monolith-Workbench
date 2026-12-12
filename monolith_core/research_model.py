#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.research_model -- normalized scholarly-record data model
================================================================================

The platform-agnostic data layer for the research/citation assistant.  No Qt,
no network, no LLM -- pure data classes plus the deterministic helpers that
every later phase depends on:

    Author          one contributor (display + BibTeX name forms)
    Location        one access location for a work's full text
    Paper           the normalized record every source adapter maps into
    SearchQuery     a single search request (text + filters)
    SourceResult    the envelope one source adapter returns
    SearchResponse  the merged, multi-source result handed to the UI

CONSTITUTIONAL ROLE (mirrors §1 / §2 / §3)
------------------------------------------
This is the "M" of the assistant subsystem.  Source adapters (Phase R1) READ
their provider's JSON/Atom and CONSTRUCT Paper records through here; the
federation engine (Phase R2) MERGES and RANKS them; the Qt panel (Phase R4)
only renders them.  Like models.py, this module imports nothing from a GUI
toolkit and nothing from the network layer -- the dependency arrow points
inward, never out.

DEDUPLICATION + MERGE
---------------------
Records from different sources describing the same work are collapsed by
`dedup_key()` (DOI, else arXiv id, else normalized title + first-author family
+ year).  `Paper.merge_from()` folds a duplicate into an existing record:
scalar gaps are filled, citation counts take the max, access locations and
source provenance are unioned, and the best open-access location is recomputed
across the union.  Merge is order-independent and lossless for identifiers.
================================================================================
"""

import re
import unicodedata
import hashlib

from monolith_core.value_guards import is_hashable


# ============================================================================
# Identifier + string normalization (deterministic, pure)
# ============================================================================

_DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi:",
)

_ARXIV_RE = re.compile(r"(?i)\barxiv:\s*")
_ARXIV_VERSION_RE = re.compile(r"v\d+$")
_WS_RE = re.compile(r"\s+")


def normalize_doi(raw):
    """Return a canonical, comparable DOI (lower-cased, no URL/scheme prefix)
    or None.  DOIs are case-insensitive by spec, so we lower-case for matching;
    the original-cased value is never needed once normalized."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    low = s.lower()
    for pre in _DOI_PREFIXES:
        if low.startswith(pre):
            s = s[len(pre):]
            low = s.lower()
            break
    s = s.strip().strip("/")
    if not s:
        return None
    # A DOI must contain the "10." registrant prefix to be meaningful.
    low = s.lower()
    idx = low.find("10.")
    if idx == -1:
        return None
    return low[idx:]


def normalize_arxiv_id(raw):
    """Return a canonical arXiv id (no 'arXiv:' prefix, no version suffix) or
    None.  Handles both new-style ('2103.12345') and old-style
    ('math/0309136') identifiers, and full URLs ('arxiv.org/abs/...')."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # Pull the id out of an abs/pdf URL if one was passed.
    low = s.lower()
    for marker in ("arxiv.org/abs/", "arxiv.org/pdf/"):
        pos = low.find(marker)
        if pos != -1:
            s = s[pos + len(marker):]
            break
    s = _ARXIV_RE.sub("", s).strip()
    if s.lower().endswith(".pdf"):
        s = s[:-4]
    s = s.strip().strip("/")
    if not s:
        return None
    s = _ARXIV_VERSION_RE.sub("", s)
    return s or None


def normalize_title_key(title):
    """Collapse a title to a comparison key: Unicode-normalized, case-folded,
    punctuation removed, whitespace squeezed.  Used only as a last-resort
    dedup key when no identifier is present, so it intentionally discards
    formatting noise -- but NOT the title's actual letters.

    Finding P2-H2 (2026-09-02 audit): the prior implementation stripped
    anything outside ASCII [0-9a-z], so a CJK-only (or any non-Latin-script)
    title normalized to an empty string -- collapsing every such title to
    the SAME degenerate key regardless of content, which then forced
    dedup_key()'s id(self) fallback for every non-Latin work.  NFKC folds
    compatibility variants (e.g. full-width forms) to their canonical form
    and casefold() is the Unicode-correct case-insensitive comparison
    (broader than .lower() for non-ASCII scripts); retaining every Unicode
    letter and digit (str.isalnum(), which already treats CJK and accented
    Latin as alphanumeric -- the same test _citation_keybase in
    model_document.py already relies on) instead of only ASCII a-z0-9 means
    a real title of any script normalizes to a real, stable, comparable
    key."""
    if not title:
        return ""
    s = unicodedata.normalize("NFKC", str(title)).casefold()
    s = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in s)
    s = _WS_RE.sub(" ", s).strip()
    return s


def clean_text(value):
    """Trim and squeeze internal whitespace in a free-text field; None-safe.
    Returns None for empty input so 'absent' stays distinguishable from ''."""
    if value is None:
        return None
    s = _WS_RE.sub(" ", str(value)).strip()
    return s or None


def as_list(value):
    """Normalize a JSON-decoded field that a source adapter may receive as
    a single object, a list of objects, or an absent/null key into a
    uniform list, so every unkeyed-cardinality field (authors, licenses,
    URLs, result envelopes, ...) can be iterated the same way regardless
    of which shape the specific provider record happened to take.

    REGRESSION, found during a 2026-09-09 re-verification of the shipped
    archives (not one of the 2026-09-07 audit's numbered findings): ten
    source adapters (source_core.py, source_crossref.py, source_dblp.py,
    source_doaj.py, source_europepmc.py, source_hal.py,
    source_openaire.py, source_openalex.py, source_semantic_scholar.py,
    source_zenodo.py) already imported this name from this module, and
    research_engine.py imports all ten -- so its absence broke the import
    of all eleven at once. Confirmed by a fresh isolated import sweep of
    the full archive, and by reading every one of the 39 real call sites
    across those ten files, before writing this implementation, so the
    contract below matches what every caller actually needs rather than
    a guessed-at generic default.

    ``json.loads()`` only ever produces ``None``, ``list``, ``dict``,
    ``str``, ``int``, ``float``, or ``bool``, so the two checks below
    cover the complete value space:

    - ``None`` (key absent or explicitly ``null``) -> ``[]``, so a
      ``for`` loop over the result performs zero iterations instead of
      raising.
    - an already-``list`` value -> returned as-is. Every one of the 39
      call sites only iterates the result; none mutates or appends to
      it, so returning the same object needs no defensive copy.
    - anything else -- a bare ``dict`` describing a single object (e.g.
      one author), a lone ``str`` (e.g. one URL where several would be a
      list of strings), or a lone number -- is wrapped as a single-
      element list. This is why the function cannot be ``list(value)``:
      a ``dict`` iterates over its own keys and a ``str`` iterates
      character-by-character, so a naive conversion would silently
      shred a single object or string into its keys/characters instead
      of preserving it as the one value it is -- corrupting exactly the
      kind of data this codebase's other findings (M-04, L-21) already
      show this class of API-shape defect produces.

    A pre-existing, similarly-named ``value_guards.safe_list`` was
    checked and is NOT reused here: its contract is the opposite of this
    one (reject a non-list/tuple value to a caller-supplied default,
    for validating a hand-edited save file) and would silently discard
    a legitimate single-object/single-string field instead of wrapping
    it, corrupting exactly the data this function exists to preserve."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def as_bool(value, default=False):
    """Decode a JSON-shaped boolean field strictly, without Python's
    ambient truthiness (R3-N-03 audit fix): ``bool(x)`` treats ANY
    nonempty string as True, so a provider's literal string ``"false"``
    -- OpenAlex, Semantic Scholar, and Unpaywall's ``is_oa`` /
    ``isOpenAccess`` fields have all been observed sending it --
    normalized to True exactly like the JSON boolean ``true`` would,
    silently marking a closed-access work as open.

    ``json.loads()`` only ever produces ``None``, ``list``, ``dict``,
    ``str``, ``int``, ``float``, or ``bool`` for a field's value:

    - an already-``bool`` value -> returned as-is, the ordinary case.
    - a ``str`` -> only the two documented provider spellings ``"true"``
      / ``"false"`` (case-insensitively) decode; anything else -- an
      empty string, ``"yes"``, a stray label -- is NOT guessed at and
      falls through to ``default``.
    - ``None``, or any other type (``list``, ``dict``, a number) -> not a
      documented provider alternative for a boolean field here, so also
      falls through to ``default`` rather than being coerced by
      truthiness.

    ``default`` is False (closed/not-open-access): for a field whose
    whole purpose is deciding whether a work is shown to the user as
    freely available, treating an unrecognized value as the SAFER
    (closed) interpretation is the correct default, not an arbitrary
    one."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return default


# ============================================================================
# Author
# ============================================================================

class Author:
    """One contributor.  `given`/`family` are kept separate when a source
    provides them (so BibTeX can render 'Family, Given'); `name` is always a
    usable display string."""

    __slots__ = ("name", "given", "family", "orcid")

    def __init__(self, name=None, given=None, family=None, orcid=None):
        given = clean_text(given)
        family = clean_text(family)
        disp = clean_text(name)
        if disp is None:
            if given and family:
                disp = given + " " + family
            elif family:
                disp = family
            elif given:
                disp = given
            else:
                disp = ""
        # Backfill given/family from a single display name when only the
        # display form was supplied ("Given ... Family" heuristic: last token
        # is the family name, the rest the given name).
        if family is None and given is None and disp:
            parts = disp.split(" ")
            if len(parts) >= 2:
                family = parts[-1]
                given = " ".join(parts[:-1])
            else:
                family = disp
        self.name = disp
        self.given = given
        self.family = family
        self.orcid = clean_text(orcid)

    def display(self):
        return self.name

    def to_dict(self):
        return {"name": self.name, "given": self.given,
                "family": self.family, "orcid": self.orcid}

    @staticmethod
    def from_dict(d):
        if not isinstance(d, dict):
            return Author(name=clean_text(d))
        return Author(name=d.get("name"), given=d.get("given"),
                      family=d.get("family"), orcid=d.get("orcid"))

    def __repr__(self):
        return f"Author({self.name!r})"


# ============================================================================
# Location -- one full-text access point
# ============================================================================

# Version ranking: a published version is preferable to an accepted manuscript,
# which is preferable to a submitted preprint, which beats an unknown version.
_VERSION_RANK = {
    "publishedversion": 3,
    "acceptedversion": 2,
    "submittedversion": 1,
}


class Location:
    """An access location for a work's full text reported by some source."""

    __slots__ = ("url", "is_oa", "version", "license", "content_type",
                 "source")

    def __init__(self, url, is_oa=False, version=None, license=None,
                 content_type=None, source=None):
        self.url = clean_text(url)
        self.is_oa = bool(is_oa)
        self.version = clean_text(version)
        self.license = clean_text(license)
        self.content_type = clean_text(content_type)
        self.source = clean_text(source)

    def quality(self):
        """A sortable tuple (higher is better): OA first, then a published >
        accepted > submitted version, then a PDF over HTML, then having a
        license recorded.  Used to pick the single best location on merge."""
        ver = (self.version or "").replace(" ", "").lower()
        is_pdf = (self.content_type or "").lower() == "pdf" \
            or (self.url or "").lower().endswith(".pdf")
        return (
            1 if self.is_oa else 0,
            _VERSION_RANK.get(ver, 0),
            1 if is_pdf else 0,
            1 if self.license else 0,
        )

    def to_dict(self):
        return {"url": self.url, "is_oa": self.is_oa, "version": self.version,
                "license": self.license, "content_type": self.content_type,
                "source": self.source}

    @staticmethod
    def from_dict(d):
        if not isinstance(d, dict):
            return None
        url = d.get("url")
        if not url:
            return None
        return Location(url=url, is_oa=d.get("is_oa", False),
                        version=d.get("version"), license=d.get("license"),
                        content_type=d.get("content_type"),
                        source=d.get("source"))

    def __repr__(self):
        return f"Location({self.url!r}, oa={self.is_oa})"


# ============================================================================
# Paper -- the normalized record
# ============================================================================

# Recognised work types (normalized across sources). Adapters map their
# provider-specific type strings onto one of these; an unknown type is kept
# verbatim so nothing is silently lost.
WORK_TYPES = (
    "journal-article", "proceedings-article", "preprint", "book",
    "book-chapter", "dataset", "report", "thesis", "other",
)


def map_work_type(raw, type_map):
    """Map a source's provider-specific work-type string onto one of
    WORK_TYPES using that source's own ``type_map``, or return the raw
    value verbatim (normalized) when no entry matches -- per WORK_TYPES'
    own contract immediately above: "an unknown type is kept verbatim so
    nothing is silently lost."

    REGRESSION, found during the same 2026-09-09 re-verification that
    found ``as_list`` missing (see that function's docstring for the
    full incident description). Three source adapters (source_dblp.py,
    source_openalex.py, source_semantic_scholar.py) already imported
    this name from this module -- each with the identical one-line
    wrapper ``def _map_type(raw): return map_work_type(raw, _TYPE_MAP)``
    -- and research_engine.py imports all three, so its absence broke
    their import too.

    source_core.py was checked and does NOT import this name: it needs
    per-source logic this single shared function cannot express (it
    falls back to its own already-normalized key rather than None on a
    missing raw value), so it keeps its own inline mapping instead.
    source_crossref.py's relationship to this function has a short
    history worth recording accurately rather than overwriting. It
    originally kept its own inline `posted-content`/`subtype` special
    case, which was found to be behaviorally inert (its own
    `_TYPE_MAP`-equivalent already mapped every `posted-content` type to
    "preprint" unconditionally, so the subtype check never changed the
    result for any input) and was simplified to import this function
    directly, like the three adapters above. The subtype distinction was
    then decided to matter after all: Crossref's current posted-content
    vocabulary distinguishes `preprint` from `letter`, `blog`, `poster`,
    and `other`, and a non-preprint subtype is now deliberately reported
    as "other" rather than "preprint". That two-field decision (`type`
    AND `subtype` together) is exactly what this raw-value-only function
    cannot express, so source_crossref.py once again carries a small
    inline special case ahead of it -- calling this function only for
    every Crossref type OTHER than `posted-content`. This is a genuine,
    narrow exception, not a reversion to the old dead branch: the
    special case now changes real output for real input, verified
    against Crossref's own documented posted-content enumeration.
    source_core.py's inline equivalent --
    ``_TYPE_MAP.get(str(dt).strip().lower(), str(dt).strip().lower())``
    after an ``if not dt: return None`` guard -- is a second,
    independent implementation of the exact contract below, already
    living in this codebase; it confirms this function's behavior
    rather than being guessed at.

    ``raw`` is a ``.get(\"type\")``-style field from provider JSON, so it
    is ordinarily a ``str`` or ``None`` -- a single scalar, never a
    list/dict (unlike ``as_list``'s domain of unkeyed-cardinality
    fields). A falsy ``raw`` returns ``None``: there is no type to
    report, and this must never be confused with a real value that
    simply failed to match ``type_map`` (which returns the value
    itself, normalized, on a miss -- never ``None``). Otherwise the
    value is stripped and lower-cased once, looked up in ``type_map``
    (whose keys every caller already supplies pre-stripped and
    lower-cased), and returned unchanged on a miss so an unrecognized
    provider type is preserved rather than dropped."""
    if not raw:
        return None
    key = str(raw).strip().lower()
    return type_map.get(key, key)


# The three strong-identifier domains dedup_key() prefers, in the same
# order -- named once here so has_conflicting_strong_identifier (below)
# checks exactly the domains dedup_key() itself treats as strong, and the
# two can never silently drift apart on what "a strong identifier" means.
_STRONG_ID_ATTRS = ("doi", "arxiv_id", "pmid")


class Paper:
    """One normalized scholarly work, assembled from one or more sources.

    Identity fields (doi / arxiv_id / openalex_id / s2_id / pmid) are stored
    normalized where a canonical form exists.  Everything else is bibliographic
    metadata plus access (open-access) information and source provenance.
    """

    __slots__ = (
        # identity
        "doi", "arxiv_id", "openalex_id", "s2_id", "pmid", "url",
        # bibliographic
        "title", "authors", "year", "venue", "publisher", "type",
        "volume", "issue", "pages",
        # content
        "abstract", "tldr",
        # metrics
        "cited_by_count",
        # access
        "is_oa", "best_oa_location", "locations",
        # provenance / scoring
        "sources", "relevance",
    )

    def __init__(self, title=None, authors=None, year=None, doi=None,
                 arxiv_id=None, openalex_id=None, s2_id=None, pmid=None,
                 url=None, venue=None, publisher=None, type=None, volume=None,
                 issue=None, pages=None, abstract=None, tldr=None,
                 cited_by_count=None, is_oa=False, locations=None,
                 source=None, relevance=None):
        self.doi = normalize_doi(doi)
        self.arxiv_id = normalize_arxiv_id(arxiv_id)
        self.openalex_id = clean_text(openalex_id)
        self.s2_id = clean_text(s2_id)
        self.pmid = clean_text(pmid)
        self.url = clean_text(url)

        self.title = clean_text(title)
        self.authors = list(authors) if authors else []
        self.year = self._coerce_year(year)
        self.venue = clean_text(venue)
        self.publisher = clean_text(publisher)
        self.type = clean_text(type)
        self.volume = clean_text(volume)
        self.issue = clean_text(issue)
        self.pages = clean_text(pages)

        self.abstract = clean_text(abstract)
        self.tldr = clean_text(tldr)

        self.cited_by_count = self._coerce_int(cited_by_count)

        self.is_oa = bool(is_oa)
        self.locations = [l for l in (locations or []) if l is not None]
        self.best_oa_location = self._pick_best_oa(self.locations)
        if self.best_oa_location is not None:
            self.is_oa = True

        self.sources = set()
        if source:
            self.sources.add(source)
        # Per-source native relevance, normalized 0..1 where the source exposes
        # something rankable; the federation ranker (R2) blends these.
        self.relevance = dict(relevance) if relevance else {}

    # -- coercion helpers ------------------------------------------------

    @staticmethod
    def _coerce_year(value):
        if value is None:
            return None
        try:
            y = int(str(value)[:4])
        except (TypeError, ValueError):
            return None
        # Guard against obviously bogus years from malformed dates.
        if 1400 <= y <= 2100:
            return y
        return None

    @staticmethod
    def _coerce_int(value):
        """A non-negative int, or None when `value` cannot be represented
        as one.

        M-15 (2026-09-07 audit): a plausible hostile or malformed provider
        response can supply a citation count as +/-infinity (a float that
        IS convertible via ordinary arithmetic but not via `int()`, which
        raises OverflowError rather than returning a value -- the exact
        gap `SearchQuery.__init__` already closed for `max_results`, via
        the identical fix, citing finding P2-L2, 2026-09-04 audit) or as a
        syntactically valid but semantically meaningless negative number
        (a citation count cannot be negative). The former crashed Paper
        construction outright; the latter survived construction silently
        and later crashed `rank_papers`'s `math.log1p(paper.
        cited_by_count)` call instead, since log1p is undefined below -1.
        Both are rejected here, at the single point this field is
        coerced, exactly like every other value this method already
        rejects."""
        if value is None:
            return None
        try:
            n = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return n if n >= 0 else None

    @staticmethod
    def _pick_best_oa(locations):
        """Return the highest-quality open-access location, or None."""
        oa = [l for l in locations if l is not None and l.is_oa and l.url]
        if not oa:
            return None
        return max(oa, key=lambda l: l.quality())

    # -- identity / dedup ------------------------------------------------

    def first_author_family(self):
        if self.authors:
            a = self.authors[0]
            return (a.family or a.name or "").strip()
        return ""

    def dedup_key(self):
        """A stable key collapsing records that describe the same work.
        Prefers strong identifiers; falls back to a title+author+year key."""
        if self.doi:
            return "doi:" + self.doi
        if self.arxiv_id:
            return "arxiv:" + self.arxiv_id
        if self.pmid:
            return "pmid:" + self.pmid
        sig = self._title_signature()
        if sig:
            return sig
        # No identifier and no usable title: fall back to a STABLE digest
        # over whatever sparse metadata exists, never id(self) (finding
        # P2-H2, 2026-09-02 audit).  id(self) is a Python object's memory
        # address: two separate Paper instances describing the exact same
        # real-world (sparse) work -- e.g. fetched twice from the same
        # search -- get DIFFERENT addresses and are wrongly treated as
        # distinct works, while two UNRELATED works can collide once
        # Python recycles a freed id (confirmed: of 80 distinct short-lived
        # non-Latin works, only one record was retained).  A digest over
        # author / year / venue / url is deterministic for the same
        # metadata combination regardless of which Python object holds it,
        # and two genuinely blank records (no title, author, year, venue,
        # or url at all) colliding is harmless -- there is no legitimate
        # way to distinguish two truly empty records from each other
        # either way.
        basis = "|".join((
            normalize_title_key(self.first_author_family()),
            str(self.year) if self.year else "",
            normalize_title_key(getattr(self, "venue", None) or ""),
            (self.url or "").strip().casefold(),
        ))
        digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]
        return "digest:" + digest

    def _title_signature(self):
        """The normalized title+author+year signature, or "" when the
        title itself doesn't normalize to anything usable. Shared by
        dedup_key()'s fallback and metadata_signature() below (finding
        P2-M4, 2026-09-02 audit fix) -- computed identically in exactly
        one place, so the two can never silently drift apart."""
        tkey = normalize_title_key(self.title)
        if not tkey:
            return ""
        fam = normalize_title_key(self.first_author_family())
        yr = str(self.year) if self.year else ""
        return f"title:{tkey}|{fam}|{yr}"

    def metadata_signature(self):
        """The normalized title+author+year signature, computed
        UNCONDITIONALLY regardless of whether a stronger identifier
        (DOI/arXiv/PMID) exists (finding P2-M4, 2026-09-02 audit).
        dedup_key() only reaches this construction as a last resort when no
        strong identifier is present, so a DOI-bearing record and a
        DOI-less record of the exact same work get different dedup_key()
        values and are never compared against each other by an exact-key
        merge alone. merge_papers() uses this, in a separate pass AFTER
        exact-key merging, to connect such records when their normalized
        title, first author, and year all agree -- the same confidence bar
        two DOI-less duplicates already merge on today, just checked in one
        more direction. Empty exactly when dedup_key()'s own fallback would
        have been empty (no usable title), so a title-less record is never
        blindly matched against another title-less record here."""
        return self._title_signature()

    def has_conflicting_strong_identifier(self, other):
        """True iff `self` and `other` both carry a non-null value for the
        SAME strong-identifier domain (DOI, arXiv id, or PMID -- the same
        three domains dedup_key() prefers, in the same order) and those
        values DIFFER.

        R3-M-02 (2026-09-12 audit fix): merge_papers()'s metadata-
        signature pass connects records whose normalized title, first
        author, and year all agree, WITHOUT this check -- so two records
        that merely share a common title/author/year, but that name
        genuinely different DOIs (or arXiv ids, or PMIDs), were merged
        anyway, and merge_from()'s "fill any identifier we are missing"
        rule then kept whichever value happened to be scalar-assigned
        first and silently discarded the other -- reproduced: same-title/
        author/year records with DOIs 10.7000/alpha and 10.7000/beta
        collapsed to one result, and reversing which record was processed
        first reversed which DOI survived. A domain where one or both
        records leave it unset is NOT a conflict (nothing to disagree
        about) -- that is the exact "DOI-bearing record and a DOI-less
        record of the same work" case metadata_signature()'s own docstring
        describes as the intended merge target, and remains unaffected."""
        for attr in _STRONG_ID_ATTRS:
            a = getattr(self, attr)
            b = getattr(other, attr)
            if a and b and a != b:
                return True
        return False

    # -- merge -----------------------------------------------------------

    def merge_from(self, other):
        """Fold a duplicate `other` into this record in place.  Lossless for
        identifiers; scalar gaps filled; counts maxed; lists unioned.  Safe to
        call in any order (idempotent for already-present data)."""
        if other is None or other is self:
            return self

        # Identifiers: fill any we are missing.
        for attr in ("doi", "arxiv_id", "openalex_id", "s2_id", "pmid",
                     "url", "title", "venue", "publisher", "type",
                     "volume", "issue", "pages", "abstract", "tldr"):
            if getattr(self, attr) in (None, "") and \
                    getattr(other, attr) not in (None, ""):
                setattr(self, attr, getattr(other, attr))

        if self.year is None and other.year is not None:
            self.year = other.year

        # Authors: keep the more complete list (more named contributors).
        if len(other.authors) > len(self.authors):
            self.authors = list(other.authors)

        # Citation count: the largest reported value wins (sources lag).
        if other.cited_by_count is not None:
            if self.cited_by_count is None or \
                    other.cited_by_count > self.cited_by_count:
                self.cited_by_count = other.cited_by_count

        # Access: union locations by URL, recompute OA + best location.
        seen = {l.url for l in self.locations if l.url}
        for l in other.locations:
            if l is not None and l.url and l.url not in seen:
                self.locations.append(l)
                seen.add(l.url)
        self.is_oa = self.is_oa or other.is_oa
        best = self._pick_best_oa(self.locations)
        if best is not None:
            self.best_oa_location = best
            self.is_oa = True

        # Provenance + per-source relevance.
        self.sources |= other.sources
        for src, score in other.relevance.items():
            # Keep the strongest signal a source reported for this work.
            if src not in self.relevance or score > self.relevance[src]:
                self.relevance[src] = score

        return self

    # -- serialization (for .mono persistence in R5) ---------------------

    def to_dict(self):
        return {
            "doi": self.doi, "arxiv_id": self.arxiv_id,
            "openalex_id": self.openalex_id, "s2_id": self.s2_id,
            "pmid": self.pmid, "url": self.url,
            "title": self.title,
            "authors": [a.to_dict() for a in self.authors],
            "year": self.year, "venue": self.venue,
            "publisher": self.publisher, "type": self.type,
            "volume": self.volume, "issue": self.issue, "pages": self.pages,
            "abstract": self.abstract, "tldr": self.tldr,
            "cited_by_count": self.cited_by_count,
            "is_oa": self.is_oa,
            "locations": [l.to_dict() for l in self.locations],
            "sources": sorted(self.sources),
            "relevance": dict(self.relevance),
        }

    @staticmethod
    def from_dict(d):
        if not isinstance(d, dict):
            raise ValueError("Paper.from_dict expects a dict")
        p = Paper(
            title=d.get("title"),
            authors=[Author.from_dict(a) for a in as_list(d.get("authors"))],
            year=d.get("year"), doi=d.get("doi"), arxiv_id=d.get("arxiv_id"),
            openalex_id=d.get("openalex_id"), s2_id=d.get("s2_id"),
            pmid=d.get("pmid"), url=d.get("url"), venue=d.get("venue"),
            publisher=d.get("publisher"), type=d.get("type"),
            volume=d.get("volume"), issue=d.get("issue"), pages=d.get("pages"),
            abstract=d.get("abstract"), tldr=d.get("tldr"),
            cited_by_count=d.get("cited_by_count"),
            is_oa=d.get("is_oa", False),
            locations=[Location.from_dict(l)
                       for l in as_list(d.get("locations"))],
            relevance=d.get("relevance"),
        )
        for s in as_list(d.get("sources")):
            # C19-M-03 (2026-09-19 audit) fix: as_list() correctly preserves
            # a bare mapping supplied here as a single-element list (it
            # cannot reject dicts outright -- other as_list callers, e.g.
            # authors/locations immediately above, legitimately expect dict
            # elements), but set.add() below requires s to be HASHABLE. A
            # malformed 'sources' entry (a dict) raised TypeError:
            # unhashable type: 'dict'. Skipped here exactly like the falsy
            # case immediately below already was, rather than aborting the
            # whole Paper over one bad entry.
            if s and is_hashable(s):
                p.sources.add(s)
        return p

    def __repr__(self):
        ident = self.doi or self.arxiv_id or self.pmid or "no-id"
        return f"Paper({self.title!r}, {self.year}, {ident})"


# ============================================================================
# SearchQuery
# ============================================================================

SORT_RELEVANCE = "relevance"
SORT_RECENCY = "recency"
SORT_CITATIONS = "citations"
_SORTS = (SORT_RELEVANCE, SORT_RECENCY, SORT_CITATIONS)


class SearchQuery:
    """A single search request: free text plus optional filters.  `sources`
    of None means 'every enabled source'; an explicit tuple restricts the
    fan-out.  All fields are validated/clamped so a malformed request from the
    UI can never reach an adapter in a bad state."""

    __slots__ = ("text", "max_results", "year_from", "year_to",
                 "open_access_only", "sources", "sort")

    def __init__(self, text, max_results=25, year_from=None, year_to=None,
                 open_access_only=False, sources=None, sort=SORT_RELEVANCE):
        self.text = clean_text(text) or ""
        try:
            self.max_results = max(1, min(200, int(max_results)))
        except (TypeError, ValueError, OverflowError):
            # OverflowError: int(float('inf')) raises rather than returning a
            # value -- this class's own docstring promises every field is
            # validated/clamped so a malformed request can never reach an
            # adapter in a bad state (finding P2-L2, 2026-09-02 audit).
            self.max_results = 25
        self.year_from = Paper._coerce_year(year_from)
        self.year_to = Paper._coerce_year(year_to)
        if (self.year_from and self.year_to
                and self.year_from > self.year_to):
            self.year_from, self.year_to = self.year_to, self.year_from
        self.open_access_only = bool(open_access_only)
        if isinstance(sources, str):
            # A bare string is one source id, not a sequence of characters
            # to be exploded by tuple() -- sources="arxiv" must become
            # ("arxiv",), not ("a","r","x","i","v") (finding P2-L2,
            # 2026-09-02 audit).
            self.sources = (sources,) if sources else None
        else:
            self.sources = tuple(sources) if sources else None
        self.sort = sort if sort in _SORTS else SORT_RELEVANCE

    def is_empty(self):
        return not self.text.strip()

    def to_dict(self):
        return {"text": self.text, "max_results": self.max_results,
                "year_from": self.year_from, "year_to": self.year_to,
                "open_access_only": self.open_access_only,
                "sources": list(self.sources) if self.sources else None,
                "sort": self.sort}

    def __repr__(self):
        return f"SearchQuery({self.text!r}, max={self.max_results})"


# ============================================================================
# SourceResult / SearchResponse
# ============================================================================

class SourceResult:
    """What one source adapter returns for one query: its papers plus enough
    diagnostics to surface partial-failure honestly in the UI."""

    __slots__ = ("source", "ok", "papers", "error", "elapsed_s",
                 "total_available")

    def __init__(self, source, ok=True, papers=None, error=None,
                 elapsed_s=0.0, total_available=None):
        self.source = source
        self.ok = bool(ok)
        self.papers = list(papers) if papers else []
        self.error = clean_text(error)
        try:
            self.elapsed_s = float(elapsed_s)
        except (TypeError, ValueError):
            self.elapsed_s = 0.0
        self.total_available = total_available

    def __repr__(self):
        state = "ok" if self.ok else f"error: {self.error}"
        return (f"SourceResult({self.source}, {len(self.papers)} papers, "
                f"{state})")


class SearchResponse:
    """The merged, multi-source answer handed to the UI: the ranked papers,
    the per-source envelopes (so the UI can show which sources answered), and
    the collected errors."""

    __slots__ = ("query", "papers", "per_source", "elapsed_s")

    def __init__(self, query, papers=None, per_source=None, elapsed_s=0.0):
        self.query = query
        self.papers = list(papers) if papers else []
        self.per_source = list(per_source) if per_source else []
        try:
            self.elapsed_s = float(elapsed_s)
        except (TypeError, ValueError):
            self.elapsed_s = 0.0

    def errors(self):
        """[(source, message)] for every source that failed."""
        return [(r.source, r.error) for r in self.per_source
                if not r.ok and r.error]

    def ok_sources(self):
        return [r.source for r in self.per_source if r.ok]

    def __repr__(self):
        return (f"SearchResponse({len(self.papers)} papers from "
                f"{len(self.ok_sources())} sources)")


__all__ = (
    "normalize_doi", "normalize_arxiv_id", "normalize_title_key", "clean_text",
    "as_list", "as_bool", "map_work_type",
    "Author", "Location", "Paper", "WORK_TYPES",
    "SearchQuery", "SORT_RELEVANCE", "SORT_RECENCY", "SORT_CITATIONS",
    "SourceResult", "SearchResponse",
)
