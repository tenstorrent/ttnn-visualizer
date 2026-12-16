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


def take_flock(descriptor: int, wait_seconds: float, poll_seconds: float) -> bool:
    """Take an exclusive `flock` on `descriptor`; False if another holds it past
    `wait_seconds`.

    Polled with a non-blocking `flock` and a sleep, both cooperative under gevent: a
    blocking `flock` would stall the worker's whole loop while another worker holds it.
    """
    assert fcntl is not None
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() > deadline:
                return False
            time.sleep(poll_seconds)


def replace_file(path: Path, contents: bytes) -> None:
    """Write `contents` to `path` whole, through a temporary file beside it and a rename,
    so a reader, or a writer killed midway, never finds half of it.

    The temporary name is fixed, so writers must hold a lock of their own around this.
    """
    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("wb") as file:
        file.write(contents)
        file.flush()
        # On disk before the rename, so a host crash can't leave the name on an empty file.
        os.fsync(file.fileno())
    os.replace(temporary, path)
