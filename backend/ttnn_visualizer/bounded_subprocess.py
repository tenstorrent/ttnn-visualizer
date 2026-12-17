# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Run a command and capture its output, up to a limit.

``subprocess.run(capture_output=True)`` holds everything the command writes until it
exits. For a command whose output a remote host decides, that is as much memory as
the host cares to send before the timeout.
"""

import os
import selectors
import subprocess
import time
from typing import Sequence

_READ_CHUNK_BYTES = 64 * 1024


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

    Both pipes are read from this thread, as they become readable, so nothing is left
    reading one when the call returns: something the command started (a
    ``ProxyCommand`` helper, a connection master) can hold a pipe open long after the
    command, and a reader parked on it would keep its thread, the pipe and what it
    had captured for as long. POSIX only, as the server is: a pipe cannot be waited
    on this way on Windows.
    """
    command = list(argv)
    deadline = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()

    def timed_out() -> subprocess.TimeoutExpired:
        return subprocess.TimeoutExpired(
            command, timeout, output=_as_text(stdout), stderr=_as_text(stderr)
        )

    # Unbuffered, so a pipe is only ever read here, through its descriptor.
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
    )
    assert process.stdout is not None and process.stderr is not None
    pipes = (process.stdout, process.stderr)
    selector = selectors.DefaultSelector()
    try:
        for pipe, captured in zip(pipes, (stdout, stderr)):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe.fileno(), selectors.EVENT_READ, captured)

        # The pipes first: one at end of file is what says the output is whole, and
        # something the command started can hold one open after it exits.
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise timed_out()
            for key, _ in selector.select(remaining):
                try:
                    chunk = os.read(key.fd, _READ_CHUNK_BYTES)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                if len(key.data) + len(chunk) > max_output_bytes:
                    raise OutputLimitExceeded(max_output_bytes)
                key.data.extend(chunk)

        try:
            returncode = process.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise timed_out() from None
    finally:
        selector.close()
        process.kill()
        for pipe in pipes:
            pipe.close()
        process.wait()

    if returncode != 0:
        raise subprocess.CalledProcessError(
            returncode, command, output=_as_text(stdout), stderr=_as_text(stderr)
        )

    return subprocess.CompletedProcess(
        command, returncode, stdout=_as_text(stdout), stderr=_as_text(stderr)
    )
