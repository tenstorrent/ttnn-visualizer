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
from typing import List, Sequence, cast

_READ_CHUNK_BYTES = 64 * 1024

# How long a killed command's readers get to see end of file before they are left
# behind. Something the command started can hold a pipe open long after it.
_READER_GRACE_SECONDS = 0.5


class OutputLimitExceeded(Exception):
    """A command wrote more than it was allowed to, and was killed for it."""

    def __init__(self, limit_bytes: int):
        super().__init__(f"Command wrote more than {limit_bytes} bytes of output")
        self.limit_bytes = limit_bytes


def _as_text(captured: bytearray) -> str:
    # UTF-8 whatever the locale, and never a decoding error: the bytes are the
    # command's to choose, and a capture cut short can end mid-character.
    text = captured.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def run_bounded(
    argv: Sequence[str], *, timeout: float, max_output_bytes: int
) -> "subprocess.CompletedProcess[str]":
    """``subprocess.run(argv, capture_output=True, text=True, check=True)``, bounded.

    Each of stdout and stderr may reach *max_output_bytes*; past that the command is
    killed and ``OutputLimitExceeded`` raised. Raises ``subprocess.TimeoutExpired``
    and ``subprocess.CalledProcessError`` as ``subprocess.run`` does. Output is
    decoded as UTF-8, with undecodable bytes replaced.
    """
    command = list(argv)
    deadline = time.monotonic() + timeout
    exceeded = threading.Event()
    # Set whenever a reader finishes or the limit is passed: what the caller waits on.
    progressed = threading.Event()

    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # A binary pipe from `Popen` is buffered, which is what has `read1`.
    streams = (
        cast(io.BufferedReader, process.stdout),
        cast(io.BufferedReader, process.stderr),
    )

    def drain(stream: io.BufferedReader, captured: bytearray) -> None:
        try:
            while True:
                # `read1` returns what has arrived rather than waiting for a full
                # chunk, so the limit is noticed as the output grows.
                chunk = stream.read1(_READ_CHUNK_BYTES)
                if not chunk:
                    return
                if len(captured) + len(chunk) > max_output_bytes:
                    exceeded.set()
                    return
                captured += chunk
        finally:
            progressed.set()

    stdout, stderr = bytearray(), bytearray()
    readers: List[threading.Thread] = [
        threading.Thread(target=drain, args=(stream, captured), daemon=True)
        for stream, captured in zip(streams, (stdout, stderr))
    ]
    for reader in readers:
        reader.start()

    def stop() -> None:
        """Kill the command, and close each pipe no reader is still reading.

        Closing a pipe under a reader blocks on the reader (or, under gevent, raises
        in place of the error being reported), and the reader can outlast the command:
        something it started may hold the pipe open. Such a reader is left to reach
        end of file by itself, so the caller's deadline holds.
        """
        process.kill()
        grace_ends = time.monotonic() + _READER_GRACE_SECONDS
        for reader, stream in zip(readers, streams):
            reader.join(max(0.0, grace_ends - time.monotonic()))
            if not reader.is_alive():
                stream.close()
        process.wait()

    def timed_out() -> subprocess.TimeoutExpired:
        return subprocess.TimeoutExpired(
            command, timeout, output=_as_text(stdout), stderr=_as_text(stderr)
        )

    try:
        # Readers first: a pipe at end of file is what says the output is whole,
        # and something the command started can hold one open after it exits.
        while any(reader.is_alive() for reader in readers):
            if exceeded.is_set():
                raise OutputLimitExceeded(max_output_bytes)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise timed_out()
            progressed.wait(remaining)
            progressed.clear()
        if exceeded.is_set():
            raise OutputLimitExceeded(max_output_bytes)
        try:
            returncode = process.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise timed_out() from None
    finally:
        stop()

    if returncode != 0:
        raise subprocess.CalledProcessError(
            returncode, command, output=_as_text(stdout), stderr=_as_text(stderr)
        )

    return subprocess.CompletedProcess(
        command, returncode, stdout=_as_text(stdout), stderr=_as_text(stderr)
    )
