# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""tt-metal's circular-buffer failures in pieces, a builder for each circular-buffer
kind, and a check that a crafted message is read in linear time, for the
allocation-failure tests. #2195"""

import math
import timeit
from typing import Callable, NamedTuple, TypeVar

from ttnn_visualizer.agent.allocation_failures import AllocationFailureKind

BEYOND_L1_HEAD = "Statically allocated circular buffers on core range "
BEYOND_L1_TAIL = " grow to 1600000 B which is beyond max L1 size of 1499136 B"
CLASH_HEAD = (
    "Statically allocated circular buffers in program 166 clash with L1 buffers on "
    "core range "
)
CLASH_TAIL = (
    ". L1 buffer allocated at 600256 and static circular buffer region ends at 621824"
)
CORE_RANGE = "[(x=0,y=0) - (x=7,y=7)]"
# One of a core range set's ranges, repeated for a range longer than a cut.
LONG_CORE_RANGE_UNIT = "{(x=0,y=0) - (x=7,y=7)}"

# Small enough that a read whose cost grows with the square of the length fails each
# check in two minutes or less, not hours.
WORST_CASE_LENGTH = 64 << 10
# Enough reads that a timed sample takes about a millisecond, well above a timer's noise.
_READS_PER_SAMPLE = 25
_TIMED_SAMPLES = 5

_Input = TypeVar("_Input")


def beyond_l1_message(core_range: str) -> str:
    return f"{BEYOND_L1_HEAD}{core_range}{BEYOND_L1_TAIL}"


def clash_message(core_range: str) -> str:
    return f"{CLASH_HEAD}{core_range}{CLASH_TAIL}"


class CircularBufferMessage(NamedTuple):
    """A builder of a message that parses as *kind*, and its name in test ids."""

    build: Callable[[str], str]
    kind: AllocationFailureKind
    name: str


# Every circular-buffer kind, with the builder of a message that parses as it.
CIRCULAR_BUFFER_MESSAGES = [
    CircularBufferMessage(
        beyond_l1_message, AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1, "beyond L1"
    ),
    CircularBufferMessage(
        clash_message, AllocationFailureKind.CIRCULAR_BUFFERS_CLASH, "clash"
    ),
]


def repeated(unit: str, size: int, prefix: str = "") -> str:
    return prefix + unit * (size // len(unit))


def core_range_past(limit: int) -> str:
    """A core range just past a cut at *limit* characters."""
    return repeated(LONG_CORE_RANGE_UNIT, limit + len(LONG_CORE_RANGE_UNIT))


def _sample_seconds(read: Callable[[_Input], object], value: _Input) -> float:
    return timeit.timeit(lambda: read(value), number=_READS_PER_SAMPLE)


# The frontend's check, tests/parseAllocationFailure.spec.ts, reads its short message
# more often so load slows both samples alike: the fix if this fails on a busy runner.
def assert_reads_in_linear_time(
    read: Callable[[_Input], object], input_of_size: Callable[[int], _Input]
) -> None:
    """Holds a read to linear time by how it grows from a quarter of the length to all
    of it, which does not depend on the runner's speed."""
    quarter_input = input_of_size(WORST_CASE_LENGTH // 4)
    whole_input = input_of_size(WORST_CASE_LENGTH)
    quarter = whole = math.inf
    # In turns, so load that comes or goes slows both alike; the fastest of each, since
    # load only ever slows a sample down.
    for _ in range(_TIMED_SAMPLES):
        quarter = min(quarter, _sample_seconds(read, quarter_input))
        whole = min(whole, _sample_seconds(read, whole_input))
    # Four times the input takes four times as long in linear time, 16 in quadratic.
    assert whole < 8 * quarter, f"a quarter in {quarter:.4f} s, all in {whole:.4f} s"
