# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Files every worker process shares: a polled lock, and replacing one whole."""

import os
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows, which serves one local user and is never hosted.
    fcntl = None  # type: ignore[assignment]


def can_flock() -> bool:
    """Whether this system has `flock`; without it there is no other worker to share
    with."""
    return fcntl is not None


def take_flock(descriptor: int, wait_seconds: float, poll_seconds: float) -> bool:
    """Take an exclusive `flock` on `descriptor`; False if another holds it past
    `wait_seconds`, and after a single attempt when that is 0.

    Polled with a non-blocking `flock` and a sleep, both cooperative under gevent: a
    blocking `flock` would stall the worker's whole loop while another worker holds it.
    Any `OSError` but another holder's, such as `ENOLCK`, is raised.
    """
    assert fcntl is not None
    deadline = time.monotonic() + wait_seconds
    while not try_flock(descriptor):
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_seconds)
    return True


def try_flock(descriptor: int) -> bool:
    """Take an exclusive `flock` on `descriptor` if nothing else holds it, without
    waiting. Always True without `fcntl`, where there is no other worker to hold it."""
    if fcntl is None:
        return True
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def replace_file(path: Path, contents: bytes) -> None:
    """Write `contents` to `path` whole, through a temporary file beside it and a rename,
    so a reader, or a writer killed midway, never finds half of it.

    The temporary name is fixed, so writers must hold a lock of their own around this.
    Never synced, which would stall the lock's holder: a host crash may leave it empty.
    """
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_bytes(contents)
    os.replace(temporary, path)
