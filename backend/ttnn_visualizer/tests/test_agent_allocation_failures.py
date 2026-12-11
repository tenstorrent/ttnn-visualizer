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
import timeit
from typing import Callable, List, Optional, Set, Tuple, TypeVar

import pytest
from ttnn_visualizer.agent.allocation_failures import (
    AllocationFailureKind,
    parse_allocation_failure,
)

# The patterns as they were, the expectation on messages short enough for their
# quadratic cost.
_LAZY_PATTERNS = (
    (
        AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
        re.compile(
            r"Statically allocated circular buffers on core range (.+?) grow to (\d+) B "
            r"which is beyond max L1 size of (\d+) B"
        ),
    ),
    (
        AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
        re.compile(
            r"Statically allocated circular buffers in program \d+ clash with L1 buffers "
            r"on core range (.+?)\. L1 buffer allocated at (\d+) and static circular "
            r"buffer region ends at (\d+)"
        ),
    ),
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
_CLASH_FAILURE = {
    "kind": AllocationFailureKind.CIRCULAR_BUFFERS_CLASH.value,
    "core_range": _CORE_RANGE,
    "l1_buffer_address": 600256,
    "circular_buffer_region_end": 621824,
}
_HEADS_AND_TAILS = [
    pytest.param(_BEYOND_L1_HEAD, _BEYOND_L1_TAIL, id="beyond L1"),
    pytest.param(_CLASH_HEAD, _CLASH_TAIL, id="clash"),
]

# Heads, tails and their pieces, with `\n`, which `.` stops at, `\r`, U+2028 and U+2029,
# which only JavaScript's `.` stops at, and a digit only Python's `\d` reads.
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
    "\u2029",
]
_SEED = 2195
# Small enough that a read whose cost grows with the square of the length fails each
# check in two minutes or less, not hours.
_WORST_CASE_LENGTH = 64 << 10
# Enough reads that a timed sample takes about a millisecond, well above a timer's noise.
_READS_PER_SAMPLE = 25

_Input = TypeVar("_Input")


def _as_the_lazy_patterns_read(message: str) -> Optional[Tuple[object, ...]]:
    """The kind and the groups the old patterns found, with the figures as numbers."""
    for kind, pattern in _LAZY_PATTERNS:
        match = pattern.search(message)
        if match is not None:
            core_range, *figures = match.groups()
            return (kind.value, core_range, *map(int, figures))
    return None


def _kind_and_groups(message: str) -> Optional[Tuple[object, ...]]:
    """The parse's kind and its values, which follow the order of the patterns' groups."""
    failure = parse_allocation_failure(message)
    return None if failure is None else tuple(failure.values())


def _crafted_messages(count: int) -> List[str]:
    rng = random.Random(_SEED)
    return [
        "".join(rng.choice(_FRAGMENTS) for _ in range(rng.randint(0, 14)))
        for _ in range(count)
    ]


def _repeated(unit: str, size: int, prefix: str = "") -> str:
    return prefix + unit * (size // len(unit))


def _fastest_seconds(read: Callable[[_Input], object], value: _Input) -> float:
    """The fastest of a few samples, since a busy runner only ever slows one down."""
    return min(timeit.repeat(lambda: read(value), number=_READS_PER_SAMPLE, repeat=5))


def _assert_reads_in_linear_time(
    read: Callable[[_Input], object], input_of_size: Callable[[int], _Input]
) -> None:
    """Holds a read to linear time by how it grows from a quarter of the length to all
    of it, which does not depend on the runner's speed."""
    quarter = _fastest_seconds(read, input_of_size(_WORST_CASE_LENGTH // 4))
    whole = _fastest_seconds(read, input_of_size(_WORST_CASE_LENGTH))
    # Four times the input takes four times as long in linear time, 16 in quadratic.
    assert whole < 8 * quarter, f"a quarter in {quarter:.4f} s, all in {whole:.4f} s"


class TestCircularBufferPatterns:
    def test_a_crafted_message_parses_as_the_lazy_patterns_did(self):
        kinds: Set[Optional[object]] = set()
        for message in _crafted_messages(20_000):
            expected = _as_the_lazy_patterns_read(message)

            assert _kind_and_groups(message) == expected, repr(message)
            kinds.add(expected and expected[0])

        assert kinds == {
            AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1.value,
            AllocationFailureKind.CIRCULAR_BUFFERS_CLASH.value,
            None,
        }

    @pytest.mark.parametrize(("head", "tail"), _HEADS_AND_TAILS)
    @pytest.mark.parametrize(
        ("message_template", "core_range_template"),
        [
            pytest.param(
                "{head}a {head}b{tail}",
                "a {head}b",
                id="the first head holds the second in its core range",
            ),
            pytest.param(
                "{head}a\n{head}b{tail}",
                "b",
                id="a line break ends the first head's core range",
            ),
            pytest.param(
                "{head}a{tail}{tail}", "a", id="the first tail ends the core range"
            ),
            pytest.param(
                "{head}{tail}{tail}", "{tail}", id="a core range is never empty"
            ),
        ],
    )
    def test_a_core_range_ends_where_the_lazy_pattern_ended_it(
        self, head, tail, message_template, core_range_template
    ):
        message = message_template.format(head=head, tail=tail)
        failure = parse_allocation_failure(message)

        assert _kind_and_groups(message) == _as_the_lazy_patterns_read(message)
        assert failure is not None
        assert failure["core_range"] == core_range_template.format(head=head, tail=tail)

    @pytest.mark.parametrize(("head", "tail"), _HEADS_AND_TAILS)
    @pytest.mark.parametrize("terminator", ["\r", "\u2028", "\u2029"])
    def test_only_a_newline_ends_a_core_range(self, head, tail, terminator):
        """Python's `.` reads these as ordinary characters, where JavaScript's stops, so the
        app's copy reads this message's core range as `b`."""
        message = f"{head}a{terminator}{head}b{tail}"
        failure = parse_allocation_failure(message)

        assert _kind_and_groups(message) == _as_the_lazy_patterns_read(message)
        assert failure is not None
        assert failure["core_range"] == f"a{terminator}{head}b"

    @pytest.mark.parametrize(
        "separator",
        [pytest.param(" ", id="on its line"), pytest.param("\n", id="on a later line")],
    )
    def test_a_beyond_l1_head_without_a_tail_leaves_a_clash_to_be_found(
        self, separator
    ):
        message = (
            f"{_BEYOND_L1_HEAD}{_CORE_RANGE}{separator}"
            f"{_CLASH_HEAD}{_CORE_RANGE}{_CLASH_TAIL}"
        )

        assert _kind_and_groups(message) == _as_the_lazy_patterns_read(message)
        assert parse_allocation_failure(message) == _CLASH_FAILURE

    @pytest.mark.parametrize(
        ("prefix", "unit"),
        [
            pytest.param("", _BEYOND_L1_HEAD, id="beyond L1 heads"),
            pytest.param("", _CLASH_HEAD, id="clash heads"),
            pytest.param(
                "",
                f"{_BEYOND_L1_HEAD}x grow to 1 B which is beyond max L1 ",
                id="beyond L1 near misses",
            ),
            pytest.param(
                "",
                f"{_CLASH_HEAD}x. L1 buffer allocated at 1 and static ",
                id="clash near misses",
            ),
            pytest.param("", f"{_BEYOND_L1_HEAD}x\n", id="a head on every line"),
            pytest.param(
                "Out of Memory: Not enough space to allocate ",
                "1",
                id="a digit run after an out of memory",
            ),
        ],
    )
    def test_a_crafted_message_parses_in_linear_time(self, prefix, unit):
        message = _repeated(unit, _WORST_CASE_LENGTH, prefix)

        assert parse_allocation_failure(message) is None
        _assert_reads_in_linear_time(
            parse_allocation_failure, lambda size: _repeated(unit, size, prefix)
        )

    def test_a_failure_after_a_crafted_run_is_found(self):
        def message_of_size(size: int) -> str:
            return (
                _repeated(f"{_BEYOND_L1_HEAD}x\n", size)
                + f"{_CLASH_HEAD}{_CORE_RANGE}{_CLASH_TAIL}"
            )

        message = message_of_size(_WORST_CASE_LENGTH)

        assert parse_allocation_failure(message) == _CLASH_FAILURE
        _assert_reads_in_linear_time(parse_allocation_failure, message_of_size)
