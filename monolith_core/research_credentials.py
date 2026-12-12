"""Read research API credentials from the operating-system secret store.

No project/config file is consulted and no value is persisted by Monolith.
Windows uses Credential Manager directly; macOS uses Keychain's ``security``
client; Linux uses Secret Service's ``secret-tool`` when installed. Missing
entries/backends are an empty mapping; a present backend error is explicit.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys


TARGET_PREFIX = "MonolithWorkbench/research/"
MAX_CREDENTIAL_BYTES = 16 * 1024
SOURCES = ("semantic_scholar", "core", "pubmed", "openaire")


class ResearchCredentialError(RuntimeError):
    """The configured OS credential backend failed unexpectedly."""


def _bounded_secret(raw, source):
    if len(raw) > MAX_CREDENTIAL_BYTES:
        raise ResearchCredentialError(
            "credential is too large for source %s" % source)
    if b"\x00" in raw:
        try:
            value = raw.decode("utf-16-le")
        except UnicodeError as exc:
            raise ResearchCredentialError(
                "credential encoding is invalid for source %s" % source
            ) from exc
    else:
        try:
            value = raw.decode("utf-8")
        except UnicodeError as exc:
            raise ResearchCredentialError(
                "credential encoding is invalid for source %s" % source
            ) from exc
    value = value.rstrip("\x00").strip()
    if not value or any(ord(character) < 0x20 for character in value):
        raise ResearchCredentialError(
            "credential value is invalid for source %s" % source)
    return value


def _windows_credentials():
    import ctypes
    from ctypes import wintypes

    class CredentialAttribute(ctypes.Structure):
        pass

    class Credential(ctypes.Structure):
        _fields_ = (
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(wintypes.BYTE)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.POINTER(CredentialAttribute)),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        )

    advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    cred_read = advapi.CredReadW
    cred_read.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(Credential)),
    )
    cred_read.restype = wintypes.BOOL
    cred_free = advapi.CredFree
    cred_free.argtypes = (ctypes.c_void_p,)
    cred_free.restype = None
    error_not_found = 1168
    backend_unavailable = {5, 1312}  # access denied / no logon session
    credential_type_generic = 1
    found = {}
    for source in SOURCES:
        pointer = ctypes.POINTER(Credential)()
        if not cred_read(TARGET_PREFIX + source, credential_type_generic, 0,
                         ctypes.byref(pointer)):
            error = ctypes.get_last_error()
            if error == error_not_found:
                continue
            if error in backend_unavailable:
                # Sandboxed/service sessions may have no user vault. Research
                # remains available without keyed sources, as on platforms
                # with no credential backend.
                return {}
            raise ResearchCredentialError(
                "Windows Credential Manager read failed for source %s "
                "(error %d)" % (source, error))
        try:
            size = int(pointer.contents.CredentialBlobSize)
            raw = ctypes.string_at(pointer.contents.CredentialBlob, size)
            found[source] = _bounded_secret(raw, source)
        finally:
            cred_free(pointer)
    return found


def _command_credentials(command_for):
    found = {}
    for source in SOURCES:
        result = subprocess.run(
            command_for(source), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=3.0, check=False)
        if result.returncode != 0:
            if result.returncode == 1:  # both supported clients: not found
                continue
            raise ResearchCredentialError(
                "OS credential client failed for source %s" % source)
        found[source] = _bounded_secret(result.stdout.rstrip(b"\r\n"), source)
    return found


def load_research_credentials():
    """Return source -> secret from the current user's OS credential store."""
    if os.name == "nt":
        return _windows_credentials()
    if sys.platform == "darwin":
        security = shutil.which("security")
        if security is None:
            return {}
        return _command_credentials(
            lambda source: [security, "find-generic-password", "-s",
                            TARGET_PREFIX + source, "-w"])
    secret_tool = shutil.which("secret-tool")
    if secret_tool is None:
        return {}
    return _command_credentials(
        lambda source: [secret_tool, "lookup", "application",
                        "MonolithWorkbench", "purpose", "research",
                        "source", source])


__all__ = (
    "TARGET_PREFIX", "MAX_CREDENTIAL_BYTES", "SOURCES",
    "ResearchCredentialError", "load_research_credentials",
)
