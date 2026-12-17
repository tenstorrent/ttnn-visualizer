# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Run a command and capture its output, up to a limit.

``subprocess.run(capture_output=True)`` holds everything the command writes until it
exits. For a command whose output a remote host decides, that is as much memory as
the host cares to send before the timeout.
"""

import io
import subprocess
import threading
import time
from typing import IO, List, Sequence

_READ_CHUNK_BYTES = 64 * 1024


class OutputLimitExceeded(Exception):
    """A command wrote more than it was allowed to, and was killed for it."""

    def __init__(self, limit_bytes: int):
        super().__init__(f"Command wrote more than {limit_bytes} bytes of output")
        self.limit_bytes = limit_bytes


def _as_text(captured: bytearray) -> str:
    # What ``text=True`` does: the locale's encoding, and universal newlines.
    return io.TextIOWrapper(io.BytesIO(bytes(captured))).read()


def run_bounded(
    argv: Sequence[str], *, timeout: float, max_output_bytes: int
) -> "subprocess.CompletedProcess[str]":
    """``subprocess.run(argv, capture_output=True, text=True, check=True)``, bounded.

    Each of stdout and stderr may reach *max_output_bytes*; past that the command is
    killed and ``OutputLimitExceeded`` raised. Raises ``subprocess.TimeoutExpired``
    and ``subprocess.CalledProcessError`` as ``subprocess.run`` does.
    """
    deadline = time.monotonic() + timeout
    exceeded = threading.Event()

    with subprocess.Popen(
        list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        assert process.stdout is not None and process.stderr is not None

        def drain(stream: IO[bytes], captured: bytearray) -> None:
            while True:
                # `read1` returns what has arrived rather than waiting for a full
                # chunk, so the limit is noticed as the output grows.
                chunk = stream.read1(_READ_CHUNK_BYTES)  # type: ignore[attr-defined]
                if not chunk:
                    return
                if len(captured) + len(chunk) > max_output_bytes:
                    exceeded.set()
                    process.kill()
                    return
                captured += chunk

        stdout, stderr = bytearray(), bytearray()
        readers: List[threading.Thread] = [
            threading.Thread(target=drain, args=(stream, captured), daemon=True)
            for stream, captured in ((process.stdout, stdout), (process.stderr, stderr))
        ]
        for reader in readers:
            reader.start()

        try:
            # Readers first: a pipe at end of file is what says the output is whole,
            # and something the command started can hold one open after it exits.
            for reader in readers:
                reader.join(max(0.0, deadline - time.monotonic()))
                if reader.is_alive():
                    raise subprocess.TimeoutExpired(list(argv), timeout)
            returncode = process.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            raise subprocess.TimeoutExpired(
                list(argv), timeout, output=_as_text(stdout), stderr=_as_text(stderr)
            ) from None

    if exceeded.is_set():
        raise OutputLimitExceeded(max_output_bytes)

    if returncode != 0:
        raise subprocess.CalledProcessError(
            returncode, list(argv), output=_as_text(stdout), stderr=_as_text(stderr)
        )

    return subprocess.CompletedProcess(
        list(argv), returncode, stdout=_as_text(stdout), stderr=_as_text(stderr)
    )
