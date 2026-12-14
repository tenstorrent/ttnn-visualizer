# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""tt-metal's circular-buffer failures in pieces, and a check that a crafted message is
read in linear time, for the allocation-failure tests. #2195"""

import timeit
from typing import Callable, TypeVar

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

# Small enough that a read whose cost grows with the square of the length fails each
# check in two minutes or less, not hours.
WORST_CASE_LENGTH = 64 << 10
# Enough reads that a timed sample takes about a millisecond, well above a timer's noise.
_READS_PER_SAMPLE = 25

_Input = TypeVar("_Input")


def repeated(unit: str, size: int, prefix: str = "") -> str:
    return prefix + unit * (size // len(unit))


def _fastest_seconds(read: Callable[[_Input], object], value: _Input) -> float:
    """The fastest of a few samples, since a busy runner only ever slows one down."""
    return min(timeit.repeat(lambda: read(value), number=_READS_PER_SAMPLE, repeat=5))


def assert_reads_in_linear_time(
    read: Callable[[_Input], object], input_of_size: Callable[[int], _Input]
) -> None:
    """Holds a read to linear time by how it grows from a quarter of the length to all
    of it, which does not depend on the runner's speed."""
    quarter = _fastest_seconds(read, input_of_size(WORST_CASE_LENGTH // 4))
    whole = _fastest_seconds(read, input_of_size(WORST_CASE_LENGTH))
    # Four times the input takes four times as long in linear time, 16 in quadratic.
    assert whole < 8 * quarter, f"a quarter in {quarter:.4f} s, all in {whole:.4f} s"
