# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""`run_bounded` keeps `subprocess.run`'s contract, plus a limit on what it holds.

The commands are this interpreter running a short script, never a host.
"""

import json
import os
import subprocess
import sys
import threading
import time

import pytest
from ttnn_visualizer.bounded_subprocess import OutputLimitExceeded, run_bounded

# Leaves a child holding both pipes for far longer than any timeout here, as an ssh
# `ProxyCommand` helper or connection master can.
_HOLDS_THE_PIPES_OPEN = (
    "import subprocess, sys\n"
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
)

# Comfortably past a deadline of one second, and far short of the pipes' holder.
_PROMPT_SECONDS = 5


def _python(script: str) -> list:
    return [sys.executable, "-c", script]


def _run(script: str, *, timeout: float = 30, limit: int = 1024 * 1024):
    return run_bounded(_python(script), timeout=timeout, max_output_bytes=limit)


def test_both_streams_are_returned_as_text():
    result = _run("import sys; sys.stdout.write('out'); sys.stderr.write('err')")

    assert (result.returncode, result.stdout, result.stderr) == (0, "out", "err")


def test_the_limit_is_each_stream_s_own():
    result = _run(
        "import sys; sys.stdout.write('o' * 600); sys.stderr.write('e' * 600)",
        limit=1000,
    )

    assert (len(result.stdout), len(result.stderr)) == (600, 600)


def test_output_of_exactly_the_limit_is_whole_and_one_byte_more_is_refused():
    assert _run("import sys; sys.stdout.write('x' * 1000)", limit=1000).stdout == (
        "x" * 1000
    )

    with pytest.raises(OutputLimitExceeded) as excinfo:
        _run("import sys; sys.stdout.write('x' * 1001)", limit=1000)

    assert excinfo.value.limit_bytes == 1000


def test_line_endings_are_normalised_as_text_mode_does():
    result = _run("import sys; sys.stdout.buffer.write(b'a\\r\\nb\\rc')")

    assert result.stdout == "a\nb\nc"


def test_bytes_that_are_not_utf8_are_replaced_rather_than_raised():
    result = _run("import sys; sys.stdout.buffer.write(b'ok \\xff\\xfe')")

    assert result.stdout == "ok ��"


def test_a_non_zero_exit_carries_the_code_and_both_streams():
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        _run(
            "import sys; sys.stdout.write('out'); sys.stderr.write('err'); sys.exit(3)"
        )

    error = excinfo.value
    assert (error.returncode, error.output, error.stderr) == (3, "out", "err")


def test_a_timeout_carries_what_had_been_written():
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        _run(
            "import sys, time; sys.stdout.write('partial'); sys.stdout.flush(); time.sleep(20)",
            timeout=1,
        )

    assert excinfo.value.output == "partial"


def test_a_timeout_mid_character_is_still_a_timeout():
    """The capture stops where the deadline fell, which can be inside a character."""
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        _run(
            "import sys, time; sys.stdout.buffer.write(b'\\xe2\\x82'); sys.stdout.flush(); time.sleep(20)",
            timeout=1,
        )

    assert excinfo.value.output == "�"


def test_the_timeout_holds_when_something_the_command_started_keeps_the_pipes():
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        _run(_HOLDS_THE_PIPES_OPEN, timeout=1)

    assert time.monotonic() - started < _PROMPT_SECONDS


def test_the_limit_is_reported_promptly_when_the_other_pipe_is_held_open():
    started = time.monotonic()

    with pytest.raises(OutputLimitExceeded):
        _run(
            _HOLDS_THE_PIPES_OPEN + "sys.stdout.write('x' * 100000)\n",
            timeout=10,
            limit=1000,
        )

    assert time.monotonic() - started < _PROMPT_SECONDS


def _open_descriptors() -> int:
    return len(os.listdir("/dev/fd"))


def test_a_held_open_pipe_leaves_no_thread_or_descriptor_behind():
    """Each timeout would otherwise cost a thread and two pipes until the holder exits."""
    threads, descriptors = threading.active_count(), _open_descriptors()

    for _ in range(3):
        with pytest.raises(subprocess.TimeoutExpired):
            _run(_HOLDS_THE_PIPES_OPEN, timeout=0.5)

    assert threading.active_count() == threads
    assert _open_descriptors() == descriptors


def test_a_finished_command_returns_at_once_however_long_the_timeout():
    started = time.monotonic()

    for _ in range(20):
        assert _run("print('done')", timeout=30).stdout == "done\n"

    assert time.monotonic() - started < 20


# Run in a fresh interpreter, patched as gunicorn's gevent worker patches it before
# importing the app: there `selectors` and the pipes are gevent's own.
_UNDER_GEVENT = """
from gevent import monkey

monkey.patch_all()

import json
import subprocess
import sys
import time

from ttnn_visualizer.bounded_subprocess import OutputLimitExceeded, run_bounded

HOLDS_THE_PIPES_OPEN = sys.argv[1]


def outcome(script, timeout, limit):
    started = time.monotonic()
    try:
        run_bounded(
            [sys.executable, "-c", script], timeout=timeout, max_output_bytes=limit
        )
        name = "returned"
    except (subprocess.TimeoutExpired, OutputLimitExceeded) as e:
        name = type(e).__name__
    return [name, time.monotonic() - started]


print(
    json.dumps(
        {
            "silent": outcome("import time; time.sleep(20)", 1, 1000),
            "held": outcome(HOLDS_THE_PIPES_OPEN, 1, 1000),
            "endless": outcome(
                "import sys\\nwhile True: sys.stdout.write('x' * 65536)", 10, 100000
            ),
        }
    )
)
"""


def test_timeouts_and_the_limit_are_reported_under_gevent():
    pytest.importorskip("gevent")

    completed = subprocess.run(
        [sys.executable, "-c", _UNDER_GEVENT, _HOLDS_THE_PIPES_OPEN],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    outcomes = json.loads(completed.stdout.strip().splitlines()[-1])
    assert {name: outcome[0] for name, outcome in outcomes.items()} == {
        "silent": "TimeoutExpired",
        "held": "TimeoutExpired",
        "endless": "OutputLimitExceeded",
    }
    assert all(elapsed < _PROMPT_SECONDS for _, elapsed in outcomes.values())
