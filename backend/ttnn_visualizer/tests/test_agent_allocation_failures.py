# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The allocation-failure parse on crafted messages, which the parity golden does not
reach. #2195

The golden holds the port to the app on messages tt-metal writes. These hold that a
crafted message parses in linear time, and that the circular-buffer patterns, rewritten
for it, find what the lazy regexes they replace found.
"""

import random
import re
import time
from typing import Dict, List, Optional, Set

import pytest
from ttnn_visualizer.agent.allocation_failures import (
    AllocationFailureKind,
    parse_allocation_failure,
)

# The patterns as they were, the expectation on messages short enough for their
# quadratic cost.
_LAZY_BEYOND_L1 = re.compile(
    r"Statically allocated circular buffers on core range (.+?) grow to (\d+) B which "
    r"is beyond max L1 size of (\d+) B"
)
_LAZY_CLASH = re.compile(
    r"Statically allocated circular buffers in program \d+ clash with L1 buffers on "
    r"core range (.+?)\. L1 buffer allocated at (\d+) and static circular buffer "
    r"region ends at (\d+)"
)

_BEYOND_L1_HEAD = "Statically allocated circular buffers on core range "
_BEYOND_L1_TAIL = " grow to 1600000 B which is beyond max L1 size of 1499136 B"
_CLASH_HEAD = (
    "Statically allocated circular buffers in program 166 clash with L1 buffers on "
    "core range "
)
_CLASH_TAIL = (
    ". L1 buffer allocated at 600256 and static circular buffer region ends at 621824"
)
_CORE_RANGE = "[(x=0,y=0) - (x=7,y=7)]"

# Heads, tails and their pieces, with line breaks `.` does and does not stop at, and a
# digit only Python's `\d` reads.
_FRAGMENTS = [
    _BEYOND_L1_HEAD,
    _BEYOND_L1_TAIL,
    _CLASH_HEAD,
    _CLASH_TAIL,
    _CORE_RANGE,
    "Statically allocated circular buffers in program ",
    " clash with L1 buffers on core range ",
    " grow to ",
    " B which is beyond max L1 size of ",
    " B",
    ". L1 buffer allocated at ",
    " and static circular buffer region ends at ",
    "1",
    "12",
    "\u0663",
    " ",
    ".",
    "x",
    "\n",
    "\r",
    "\u2028",
]
_SEED = 2195
_ONE_MIB = 1 << 20


def _as_the_lazy_patterns_read(message: str) -> Optional[Dict[str, object]]:
    match = _LAZY_BEYOND_L1.search(message)
    if match is not None:
        core_range, region_end, max_l1 = match.groups()
        return {
            "kind": AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1.value,
            "core_range": core_range,
            "circular_buffer_region_end": int(region_end),
            "max_l1_bytes": int(max_l1),
        }
    match = _LAZY_CLASH.search(message)
    if match is not None:
        core_range, l1_address, region_end = match.groups()
        return {
            "kind": AllocationFailureKind.CIRCULAR_BUFFERS_CLASH.value,
            "core_range": core_range,
            "l1_buffer_address": int(l1_address),
            "circular_buffer_region_end": int(region_end),
        }
    return None


def _crafted_messages(count: int) -> List[str]:
    rng = random.Random(_SEED)
    return [
        "".join(rng.choice(_FRAGMENTS) for _ in range(rng.randint(0, 14)))
        for _ in range(count)
    ]


def _repeated(text: str) -> str:
    return text * (_ONE_MIB // len(text))


class TestCircularBufferPatterns:
    def test_a_crafted_message_parses_as_the_lazy_patterns_did(self):
        kinds: Set[Optional[object]] = set()
        for message in _crafted_messages(20_000):
            expected = _as_the_lazy_patterns_read(message)

            assert parse_allocation_failure(message) == expected, repr(message)
            kinds.add(expected and expected["kind"])

        assert kinds == {
            AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1.value,
            AllocationFailureKind.CIRCULAR_BUFFERS_CLASH.value,
            None,
        }

    @pytest.mark.parametrize(
        ("message", "core_range"),
        [
            pytest.param(
                f"{_BEYOND_L1_HEAD}a {_BEYOND_L1_HEAD}b{_BEYOND_L1_TAIL}",
                f"a {_BEYOND_L1_HEAD}b",
                id="the first head holds the second in its core range",
            ),
            pytest.param(
                f"{_BEYOND_L1_HEAD}a\n{_BEYOND_L1_HEAD}b{_BEYOND_L1_TAIL}",
                "b",
                id="a line break ends the first head's core range",
            ),
            pytest.param(
                f"{_BEYOND_L1_HEAD}a{_BEYOND_L1_TAIL}{_BEYOND_L1_TAIL}",
                "a",
                id="the first tail ends the core range",
            ),
            pytest.param(
                f"{_BEYOND_L1_HEAD}{_BEYOND_L1_TAIL}{_BEYOND_L1_TAIL}",
                _BEYOND_L1_TAIL,
                id="a core range is never empty",
            ),
        ],
    )
    def test_a_core_range_ends_where_the_lazy_pattern_ended_it(
        self, message, core_range
    ):
        failure = parse_allocation_failure(message)

        assert failure == _as_the_lazy_patterns_read(message)
        assert failure is not None and failure["core_range"] == core_range

    @pytest.mark.parametrize(
        "message",
        [
            pytest.param(_repeated(_BEYOND_L1_HEAD), id="beyond L1 heads"),
            pytest.param(_repeated(_CLASH_HEAD), id="clash heads"),
            pytest.param(
                _repeated(f"{_BEYOND_L1_HEAD}x grow to 1 B which is beyond max L1 "),
                id="beyond L1 near misses",
            ),
            pytest.param(
                _repeated(f"{_CLASH_HEAD}x. L1 buffer allocated at 1 and static "),
                id="clash near misses",
            ),
            pytest.param(_repeated(f"{_BEYOND_L1_HEAD}x\n"), id="a head on every line"),
            pytest.param(
                "Out of Memory: Not enough space to allocate " + "1" * _ONE_MIB,
                id="a digit run after an out of memory",
            ),
        ],
    )
    def test_a_crafted_message_parses_in_linear_time(self, message):
        # The lazy patterns took about 50 s on the heads; the bound is generous.
        started = time.perf_counter()

        assert parse_allocation_failure(message) is None
        assert time.perf_counter() - started < 1

    def test_a_failure_after_a_crafted_run_is_found(self):
        message = (
            _repeated(f"{_BEYOND_L1_HEAD}x\n")
            + f"{_CLASH_HEAD}{_CORE_RANGE}{_CLASH_TAIL}"
        )

        started = time.perf_counter()
        failure = parse_allocation_failure(message)

        assert time.perf_counter() - started < 1
        assert failure == {
            "kind": AllocationFailureKind.CIRCULAR_BUFFERS_CLASH.value,
            "core_range": _CORE_RANGE,
            "l1_buffer_address": 600256,
            "circular_buffer_region_end": 621824,
        }
