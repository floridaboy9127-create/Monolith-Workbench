"""Small standard-library durability primitives shared by Core stores."""

from __future__ import annotations

import os
import time


DEFAULT_REPLACE_TIMEOUT_S = 0.75
DEFAULT_RETRY_INITIAL_S = 0.01
DEFAULT_RETRY_MAX_S = 0.10


def replace_with_retry(source, destination,
                       timeout_s=DEFAULT_REPLACE_TIMEOUT_S,
                       initial_delay_s=DEFAULT_RETRY_INITIAL_S,
                       max_delay_s=DEFAULT_RETRY_MAX_S):
    """Atomically replace with bounded retries for Windows sharing locks."""
    timeout = max(0.0, float(timeout_s))
    delay = max(0.0, float(initial_delay_s))
    max_delay = max(delay, float(max_delay_s))
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise
            sleep_for = min(delay, remaining)
            if sleep_for > 0.0:
                time.sleep(sleep_for)
            delay = min(max_delay, max(delay * 2.0, 0.001))


def fsync_directory(path):
    """Flush directory-entry updates where the filesystem exposes it.

    Returns True when the directory descriptor was flushed.  Platforms and
    network filesystems that do not support directory fsync return False; file
    data must already have been flushed before this function is called.
    """
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(os.fspath(path), flags)
    except OSError:
        return False
    try:
        try:
            os.fsync(descriptor)
        except OSError:
            return False
        return True
    finally:
        os.close(descriptor)


__all__ = (
    "DEFAULT_REPLACE_TIMEOUT_S", "DEFAULT_RETRY_INITIAL_S",
    "DEFAULT_RETRY_MAX_S", "replace_with_retry", "fsync_directory",
)
