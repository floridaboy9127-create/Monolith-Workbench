#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
monolith_core.research_config -- research-assistant configuration
================================================================================

Loads the assistant's runtime configuration from an optional per-user JSON file
with environment/credential-provider overrides, and exposes it as an immutable
ResearchConfig object the engine and adapters read.

No GUI, no network.  A missing file yields defaults.  A present but unreadable
or malformed file raises ``ResearchConfigError`` so configuration loss is not
silently mistaken for absence.  Secrets are never accepted from JSON; keyed
sources receive them through an injected credential provider or environment.

CONFIG RESOLUTION ORDER (lowest to highest precedence)
------------------------------------------------------
  1. Built-in defaults (below).
  2. JSON file: the path passed to load(), else $MONOLITH_RESEARCH_CONFIG,
     else the OS per-user MONOLITH configuration directory.
  3. Environment variables (override the file):
       MONOLITH_RESEARCH_EMAIL     polite-pool contact email
       MONOLITH_S2_KEY             Semantic Scholar API key
       MONOLITH_CORE_KEY           CORE API key
       MONOLITH_NCBI_KEY           NCBI / PubMed E-utilities key
       MONOLITH_OPENAIRE_KEY       OpenAIRE token (optional; raises rate limit)

WHY A POLITE-POOL EMAIL MATTERS
-------------------------------
Crossref, OpenAlex, and Unpaywall route identified traffic (a contact email in
the request) through faster, more reliable "polite" pools.  Supplying one is
the difference between robust throughput and aggressive rate-limiting, so the
config surfaces it as a first-class, source-independent setting.
================================================================================
"""

import hashlib
import os
import json
import math
import stat
from collections.abc import Mapping
from types import MappingProxyType


# The canonical source identifiers used throughout the subsystem.  Adapters,
# the engine, config, and the UI all refer to a source by these exact strings.
SOURCE_ARXIV = "arxiv"
SOURCE_OPENALEX = "openalex"
SOURCE_CROSSREF = "crossref"
SOURCE_SEMANTIC_SCHOLAR = "semantic_scholar"
SOURCE_EUROPE_PMC = "europe_pmc"
SOURCE_PUBMED = "pubmed"
SOURCE_CORE = "core"
SOURCE_DBLP = "dblp"
SOURCE_DOAJ = "doaj"
SOURCE_ZENODO = "zenodo"
SOURCE_HAL = "hal"
SOURCE_OPENAIRE = "openaire"
SOURCE_UNPAYWALL = "unpaywall"

ALL_SOURCES = (
    SOURCE_ARXIV, SOURCE_OPENALEX, SOURCE_CROSSREF, SOURCE_SEMANTIC_SCHOLAR,
    SOURCE_EUROPE_PMC, SOURCE_PUBMED, SOURCE_CORE, SOURCE_DBLP, SOURCE_DOAJ,
    SOURCE_ZENODO, SOURCE_HAL, SOURCE_OPENAIRE, SOURCE_UNPAYWALL,
)

# Enrichment-only sources: they run as a post-merge pass (one DOI at a time),
# never as a federated-search adapter, so they are NOT offered as searchable
# sources.  Unpaywall is the only one today (see research_engine, where it is
# intentionally absent from SOURCE_REGISTRY).
_NON_SEARCH_SOURCES = (SOURCE_UNPAYWALL,)

# The sources a build can SEARCH -- the full catalog minus the enrichment-only
# ones.  This is the single, LIGHT source of truth for "which sources are
# searchable", decoupled from the adapter CLASSES (which live in
# research_engine and pull in every source_* module).  The assistant panel reads
# this to populate its source toggles WITHOUT importing the engine, so the whole
# research subsystem -- engine, adapters, worker thread -- stays dormant until
# the first real search.  research_engine performs an unconditional runtime
# validation that its SOURCE_REGISTRY keys equal this set, including under -O.
SEARCH_SOURCE_IDS = tuple(s for s in ALL_SOURCES if s not in _NON_SEARCH_SOURCES)

# Sources that REQUIRE an API key to function. They stay disabled (and are
# skipped by the engine) until their key is present, so they never error.
KEY_REQUIRED_SOURCES = (SOURCE_CORE,)

# Human-readable labels for the UI (Phase R4).
SOURCE_LABELS = {
    SOURCE_ARXIV: "arXiv",
    SOURCE_OPENALEX: "OpenAlex",
    SOURCE_CROSSREF: "Crossref",
    SOURCE_SEMANTIC_SCHOLAR: "Semantic Scholar",
    SOURCE_EUROPE_PMC: "Europe PMC",
    SOURCE_PUBMED: "PubMed",
    SOURCE_CORE: "CORE",
    SOURCE_DBLP: "dblp",
    SOURCE_DOAJ: "DOAJ",
    SOURCE_ZENODO: "Zenodo",
    SOURCE_HAL: "HAL",
    SOURCE_OPENAIRE: "OpenAIRE",
    SOURCE_UNPAYWALL: "Unpaywall",
}

# Default per-source enablement. Every no-key source defaults ON for maximum
# coverage; the single key-required source (CORE) defaults OFF and flips on
# automatically when its key is configured (see _resolve_enabled).
_DEFAULT_ENABLED = {s: (s not in KEY_REQUIRED_SOURCES) for s in ALL_SOURCES}

DEFAULT_PER_SOURCE_LIMIT = 25     # max records requested from each source
DEFAULT_TOTAL_LIMIT = 50          # max records shown after merge+rank
DEFAULT_SOURCE_TIMEOUT_S = 15.0   # per-source network timeout (fast sources)
DEFAULT_OVERALL_TIMEOUT_S = 35.0  # ceiling for a whole federated search;
#                                   wide enough to include a slow arXiv (its
#                                   adapter floors its own read timeout at 30s)
DEFAULT_CACHE_TTL_S = 86400       # 24h cache lifetime for identical queries

MAX_PER_SOURCE_LIMIT = 200
MAX_TOTAL_LIMIT = 1000
MAX_SOURCE_TIMEOUT_S = 120.0
MAX_OVERALL_TIMEOUT_S = 300.0
MAX_CACHE_TTL_S = 7 * 24 * 60 * 60
MAX_CONFIG_BYTES = 256 * 1024
_DEFAULT_CREDENTIAL_PROVIDER = object()


class ResearchConfigError(ValueError):
    """An explicitly present research configuration is invalid or unreadable."""


def default_config_path():
    """The config file path resolution (env override, else per-user config).
    Returns a path string; the file need not exist."""
    env = os.environ.get("MONOLITH_RESEARCH_CONFIG")
    if env:
        return env
    base = (os.environ.get("LOCALAPPDATA")
            or os.environ.get("XDG_CONFIG_HOME")
            or os.path.join(os.path.expanduser("~"), ".config"))
    return os.path.join(base, "MONOLITH", "research.json")


def _as_bool(value, fallback, name):
    if value is None:
        return fallback
    if type(value) is not bool:
        raise ResearchConfigError("%s must be a JSON boolean" % name)
    return value


def _bounded_float(value, fallback, name, maximum):
    if value is None:
        return fallback
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResearchConfigError("%s must be a finite number" % name)
    result = float(value)
    if not math.isfinite(result) or not 0 < result <= maximum:
        raise ResearchConfigError(
            "%s must be in (0, %s]" % (name, maximum))
    return result


def _bounded_int(value, fallback, name, maximum):
    if value is None:
        return fallback
    if type(value) is not int or not 0 < value <= maximum:
        raise ResearchConfigError(
            "%s must be a native integer in [1, %d]" % (name, maximum))
    return value


def _validate_posix_config_stat(info):
    """Fail closed unless ``info`` describes this user's private file."""
    if not stat.S_ISREG(info.st_mode):
        raise ResearchConfigError("research configuration is not a regular file")
    if info.st_uid != os.geteuid():
        raise ResearchConfigError(
            "research configuration is not owned by the current user")
    if stat.S_IMODE(info.st_mode) & (stat.S_IRWXG | stat.S_IRWXO):
        raise ResearchConfigError(
            "research configuration permissions must exclude group and other")


def _validate_windows_config_descriptor(fd, info):
    """Validate owner and broad-write ACLs on an already-open Windows file."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    file_attribute_reparse_point = 0x400
    if not stat.S_ISREG(info.st_mode) or (
            getattr(info, "st_file_attributes", 0)
            & file_attribute_reparse_point):
        raise ResearchConfigError(
            "research configuration is not a regular non-reparse file")

    class SidAndAttributes(ctypes.Structure):
        _fields_ = (("Sid", ctypes.c_void_p),
                    ("Attributes", wintypes.DWORD))

    class TokenUser(ctypes.Structure):
        _fields_ = (("User", SidAndAttributes),)

    class Trustee(ctypes.Structure):
        _fields_ = (("pMultipleTrustee", ctypes.c_void_p),
                    ("MultipleTrusteeOperation", ctypes.c_int),
                    ("TrusteeForm", ctypes.c_int),
                    ("TrusteeType", ctypes.c_int),
                    ("ptstrName", ctypes.c_void_p))

    class ExplicitAccess(ctypes.Structure):
        _fields_ = (("grfAccessPermissions", wintypes.DWORD),
                    ("grfAccessMode", ctypes.c_int),
                    ("grfInheritance", wintypes.DWORD),
                    ("Trustee", Trustee))

    advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    kernel = ctypes.WinDLL("Kernel32.dll", use_last_error=True)
    get_security = advapi.GetSecurityInfo
    get_security.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    get_security.restype = wintypes.DWORD
    open_token = advapi.OpenProcessToken
    open_token.argtypes = (wintypes.HANDLE, wintypes.DWORD,
                           ctypes.POINTER(wintypes.HANDLE))
    open_token.restype = wintypes.BOOL
    get_token = advapi.GetTokenInformation
    get_token.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    get_token.restype = wintypes.BOOL
    equal_sid = advapi.EqualSid
    equal_sid.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    equal_sid.restype = wintypes.BOOL
    create_sid = advapi.CreateWellKnownSid
    create_sid.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
                           ctypes.POINTER(wintypes.DWORD))
    create_sid.restype = wintypes.BOOL
    effective_rights = advapi.GetEffectiveRightsFromAclW
    effective_rights.argtypes = (ctypes.c_void_p, ctypes.POINTER(Trustee),
                                 ctypes.POINTER(wintypes.DWORD))
    effective_rights.restype = wintypes.DWORD
    explicit_entries = advapi.GetExplicitEntriesFromAclW
    explicit_entries.argtypes = (
        ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG),
        ctypes.POINTER(ctypes.POINTER(ExplicitAccess)))
    explicit_entries.restype = wintypes.DWORD
    get_current_process = kernel.GetCurrentProcess
    get_current_process.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    local_free = kernel.LocalFree
    local_free.argtypes = (ctypes.c_void_p,)
    local_free.restype = ctypes.c_void_p

    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    entries = ctypes.POINTER(ExplicitAccess)()
    owner_security_information = 0x00000001
    dacl_security_information = 0x00000004
    status = get_security(
        wintypes.HANDLE(msvcrt.get_osfhandle(fd)), 1,
        owner_security_information | dacl_security_information,
        ctypes.byref(owner), None, ctypes.byref(dacl), None,
        ctypes.byref(descriptor))
    if status:
        raise ResearchConfigError(
            "research configuration security metadata cannot be read "
            "(error %d)" % status)
    token = wintypes.HANDLE()
    try:
        if not owner.value or not dacl.value:
            raise ResearchConfigError(
                "research configuration has no private owner/DACL")
        if not open_token(get_current_process(), 0x0008, ctypes.byref(token)):
            raise ResearchConfigError(
                "current-user security identity cannot be read")
        required = wintypes.DWORD()
        get_token(token, 1, None, 0, ctypes.byref(required))
        if not required.value:
            raise ResearchConfigError(
                "current-user security identity cannot be read")
        token_buffer = ctypes.create_string_buffer(required.value)
        if not get_token(token, 1, token_buffer, required,
                         ctypes.byref(required)):
            raise ResearchConfigError(
                "current-user security identity cannot be read")
        current_sid = ctypes.cast(
            token_buffer, ctypes.POINTER(TokenUser)).contents.User.Sid
        if not equal_sid(owner, current_sid):
            raise ResearchConfigError(
                "research configuration is not owned by the current user")

        # Reject write/delete/ACL rights granted to every SID other than the
        # owner, SYSTEM, Administrators, or the ACL's owner placeholders.
        # Enumerating all trustees (rather than checking only Everyone/Users)
        # also catches a grant to one named account or a custom local group.
        # Read access is harmless because this JSON is explicitly non-secret,
        # but another local identity must not be able to alter search policy.
        broad_write = 0x000D0116
        allowed_sids = [current_sid]
        allowed_buffers = []
        for well_known_sid in (3, 22, 26, 44):
            sid_size = wintypes.DWORD(68)
            sid_buffer = ctypes.create_string_buffer(sid_size.value)
            if not create_sid(well_known_sid, None, sid_buffer,
                              ctypes.byref(sid_size)):
                raise ResearchConfigError(
                    "research configuration ACL cannot be validated")
            allowed_buffers.append(sid_buffer)
            allowed_sids.append(ctypes.cast(sid_buffer, ctypes.c_void_p))
        entry_count = wintypes.ULONG()
        acl_status = explicit_entries(
            dacl, ctypes.byref(entry_count), ctypes.byref(entries))
        if acl_status:
            raise ResearchConfigError(
                "research configuration ACL cannot be validated "
                "(error %d)" % acl_status)
        for index in range(entry_count.value):
            trustee = entries[index].Trustee
            if trustee.TrusteeForm != 0 or not trustee.ptstrName:
                raise ResearchConfigError(
                    "research configuration ACL has an unsupported trustee")
            if any(equal_sid(trustee.ptstrName, allowed)
                   for allowed in allowed_sids):
                continue
            rights = wintypes.DWORD()
            acl_status = effective_rights(
                dacl, ctypes.byref(trustee), ctypes.byref(rights))
            if acl_status:
                raise ResearchConfigError(
                    "research configuration ACL cannot be validated "
                    "(error %d)" % acl_status)
            if rights.value & broad_write:
                raise ResearchConfigError(
                    "research configuration is writable by a broad principal")
    finally:
        if entries:
            local_free(entries)
        if token:
            close_handle(token)
        if descriptor:
            local_free(descriptor)


def _open_validated_config(path):
    """Open and validate one descriptor before any configuration byte read."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) \
        | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ResearchConfigError(
            "research configuration cannot be opened: %s" % exc) from None
    try:
        info = os.fstat(fd)
        if info.st_size > MAX_CONFIG_BYTES:
            raise ResearchConfigError(
                "research configuration exceeds %d bytes" % MAX_CONFIG_BYTES)
        if os.name == "nt":
            _validate_windows_config_descriptor(fd, info)
        else:
            _validate_posix_config_stat(info)
        return fd
    except Exception:
        os.close(fd)
        raise


class ResearchConfig:
    """Resolved configuration for the research assistant.  Construct via
    ResearchConfig.load(); the __init__ takes an already-merged dict so the
    resolution policy lives in one place (load)."""

    __slots__ = (
        "contact_email", "enabled", "api_keys", "per_source_limit",
        "total_limit", "source_timeout_s", "overall_timeout_s",
        "cache_ttl_s", "cache_enabled",
    )

    def __init__(self, *, contact_email, enabled, api_keys, per_source_limit,
                 total_limit, source_timeout_s, overall_timeout_s,
                 cache_ttl_s, cache_enabled):
        if (not isinstance(contact_email, str) or len(contact_email) > 320
                or any(ord(ch) < 0x20 for ch in contact_email)):
            raise ResearchConfigError("contact_email is not a bounded text value")
        if not isinstance(enabled, Mapping):
            raise ResearchConfigError("enabled must be a source mapping")
        normalized_enabled = {}
        for source, state in enabled.items():
            if source not in ALL_SOURCES or type(state) is not bool:
                raise ResearchConfigError("enabled contains an invalid source state")
            normalized_enabled[source] = state
        if not isinstance(api_keys, Mapping):
            raise ResearchConfigError("api_keys must be a source mapping")
        normalized_keys = {}
        for source, value in api_keys.items():
            if (source not in ALL_SOURCES or not isinstance(value, str)
                    or not value.strip()):
                raise ResearchConfigError("api_keys contains an invalid credential")
            normalized_keys[source] = value.strip()
        per_source_limit = _bounded_int(
            per_source_limit, DEFAULT_PER_SOURCE_LIMIT,
            "per_source_limit", MAX_PER_SOURCE_LIMIT)
        total_limit = _bounded_int(
            total_limit, DEFAULT_TOTAL_LIMIT, "total_limit", MAX_TOTAL_LIMIT)
        source_timeout_s = _bounded_float(
            source_timeout_s, DEFAULT_SOURCE_TIMEOUT_S,
            "source_timeout_s", MAX_SOURCE_TIMEOUT_S)
        overall_timeout_s = _bounded_float(
            overall_timeout_s, DEFAULT_OVERALL_TIMEOUT_S,
            "overall_timeout_s", MAX_OVERALL_TIMEOUT_S)
        if source_timeout_s > overall_timeout_s:
            raise ResearchConfigError(
                "source_timeout_s must not exceed overall_timeout_s")
        cache_ttl_s = _bounded_int(
            cache_ttl_s, DEFAULT_CACHE_TTL_S,
            "cache_ttl_s", MAX_CACHE_TTL_S)
        cache_enabled = _as_bool(cache_enabled, True, "cache_enabled")
        object.__setattr__(self, "contact_email", contact_email)
        object.__setattr__(
            self, "enabled", MappingProxyType(normalized_enabled))
        object.__setattr__(
            self, "api_keys", MappingProxyType(normalized_keys))
        object.__setattr__(self, "per_source_limit", per_source_limit)
        object.__setattr__(self, "total_limit", total_limit)
        object.__setattr__(self, "source_timeout_s", source_timeout_s)
        object.__setattr__(self, "overall_timeout_s", overall_timeout_s)
        object.__setattr__(self, "cache_ttl_s", cache_ttl_s)
        object.__setattr__(self, "cache_enabled", cache_enabled)

    def __setattr__(self, _name, _value):
        raise AttributeError("ResearchConfig is immutable")

    def __delattr__(self, _name):
        raise AttributeError("ResearchConfig is immutable")

    # -- queries the engine / adapters ask -------------------------------

    def is_source_enabled(self, source):
        return bool(self.enabled.get(source, False))

    def enabled_sources(self):
        """Sources that are both switched on and (if key-required) keyed."""
        out = []
        for s in ALL_SOURCES:
            if not self.enabled.get(s, False):
                continue
            if s in KEY_REQUIRED_SOURCES and not self.api_keys.get(s):
                continue
            out.append(s)
        return tuple(out)

    def api_key(self, source):
        return self.api_keys.get(source) or None

    def fingerprint(self):
        """A deterministic, non-secret identity for result-affecting policy."""
        value = {
            "contact_email": self.contact_email,
            "enabled": sorted(self.enabled.items()),
            "keyed_sources": sorted(
                source for source, value in self.api_keys.items() if value),
            "per_source_limit": self.per_source_limit,
            "total_limit": self.total_limit,
            "source_timeout_s": self.source_timeout_s,
            "overall_timeout_s": self.overall_timeout_s,
        }
        encoded = json.dumps(
            value, sort_keys=True, ensure_ascii=True,
            separators=(",", ":")).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()

    # -- construction ----------------------------------------------------

    @staticmethod
    def _read_file(path):
        if not path:
            return {}
        fd = _open_validated_config(os.fspath(path))
        if fd is None:
            return {}
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                fd = None
                data = json.load(f)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ResearchConfigError(
                "research configuration cannot be read: %s" % exc) from None
        finally:
            if fd is not None:
                os.close(fd)
        if not isinstance(data, dict):
            raise ResearchConfigError("research configuration must be an object")
        return data

    @classmethod
    def load(cls, path=None, *,
             credential_provider=_DEFAULT_CREDENTIAL_PROVIDER):
        """Resolve config from defaults <- file <- environment."""
        file_data = cls._read_file(path or default_config_path())

        # contact email
        contact_email = (os.environ.get("MONOLITH_RESEARCH_EMAIL")
                         or file_data.get("contact_email") or "")
        contact_email = str(contact_email).strip()
        if len(contact_email) > 320 or any(ord(ch) < 0x20 for ch in contact_email):
            raise ResearchConfigError("contact_email is not a bounded text value")

        # per-source enablement (file 'sources' block overrides defaults)
        enabled = dict(_DEFAULT_ENABLED)
        src_block = file_data.get("sources")
        if isinstance(src_block, dict):
            for s in ALL_SOURCES:
                if s in src_block:
                    enabled[s] = _as_bool(
                        src_block[s], enabled[s], "sources.%s" % s)

        # Secrets never come from the synchronized/project-readable JSON file.
        if file_data.get("api_keys"):
            raise ResearchConfigError(
                "api_keys are not permitted in the research config file; "
                "use the credential provider or environment")
        api_keys = {}
        if credential_provider is _DEFAULT_CREDENTIAL_PROVIDER:
            from .research_credentials import load_research_credentials
            credential_provider = load_research_credentials
        if credential_provider is not None:
            try:
                supplied = credential_provider()
            except Exception as exc:
                raise ResearchConfigError(
                    "credential provider failed (%s)" %
                    type(exc).__name__) from exc
            if not isinstance(supplied, Mapping):
                raise ResearchConfigError(
                    "credential_provider must return a source-key mapping")
            for source, value in supplied.items():
                if source in ALL_SOURCES and isinstance(value, str) and value.strip():
                    api_keys[source] = value.strip()
        env_key_map = {
            SOURCE_SEMANTIC_SCHOLAR: "MONOLITH_S2_KEY",
            SOURCE_CORE: "MONOLITH_CORE_KEY",
            SOURCE_PUBMED: "MONOLITH_NCBI_KEY",
            SOURCE_OPENAIRE: "MONOLITH_OPENAIRE_KEY",
        }
        for s, env_name in env_key_map.items():
            v = os.environ.get(env_name)
            if v and v.strip():
                api_keys[s] = v.strip()

        # A key-required source with a key present is implicitly enabled
        # unless the file explicitly turned it off.
        for s in KEY_REQUIRED_SOURCES:
            if api_keys.get(s) and (not isinstance(src_block, dict)
                                    or s not in src_block):
                enabled[s] = True

        # numeric tunables
        per_source_limit = _bounded_int(
            file_data.get("per_source_limit"), DEFAULT_PER_SOURCE_LIMIT,
            "per_source_limit", MAX_PER_SOURCE_LIMIT)
        total_limit = _bounded_int(
            file_data.get("total_limit"), DEFAULT_TOTAL_LIMIT,
            "total_limit", MAX_TOTAL_LIMIT)
        source_timeout_s = _bounded_float(
            file_data.get("source_timeout_s"), DEFAULT_SOURCE_TIMEOUT_S,
            "source_timeout_s", MAX_SOURCE_TIMEOUT_S)
        overall_timeout_s = _bounded_float(
            file_data.get("overall_timeout_s"), DEFAULT_OVERALL_TIMEOUT_S,
            "overall_timeout_s", MAX_OVERALL_TIMEOUT_S)
        cache_ttl_s = _bounded_int(
            file_data.get("cache_ttl_s"), DEFAULT_CACHE_TTL_S,
            "cache_ttl_s", MAX_CACHE_TTL_S)
        cache_enabled = _as_bool(
            file_data.get("cache_enabled"), True, "cache_enabled")

        return cls(
            contact_email=contact_email,
            enabled=enabled,
            api_keys=api_keys,
            per_source_limit=per_source_limit,
            total_limit=total_limit,
            source_timeout_s=source_timeout_s,
            overall_timeout_s=overall_timeout_s,
            cache_ttl_s=cache_ttl_s,
            cache_enabled=cache_enabled,
        )

    def __repr__(self):
        return (f"ResearchConfig(email={'set' if self.contact_email else 'unset'}, "
                f"sources={len(self.enabled_sources())} active)")


__all__ = (
    "ResearchConfig", "ResearchConfigError", "default_config_path",
    "MAX_CONFIG_BYTES",
    "ALL_SOURCES", "KEY_REQUIRED_SOURCES", "SOURCE_LABELS",
    "SEARCH_SOURCE_IDS",
    "SOURCE_ARXIV", "SOURCE_OPENALEX", "SOURCE_CROSSREF",
    "SOURCE_SEMANTIC_SCHOLAR", "SOURCE_EUROPE_PMC", "SOURCE_PUBMED",
    "SOURCE_CORE", "SOURCE_DBLP", "SOURCE_DOAJ", "SOURCE_ZENODO",
    "SOURCE_HAL", "SOURCE_OPENAIRE", "SOURCE_UNPAYWALL",
)
