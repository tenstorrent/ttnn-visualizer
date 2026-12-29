# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The allocation-failure parse on crafted messages, which the parity golden does not
reach. #2195

The golden holds the port to the app on messages tt-metal writes. These hold that a
crafted message parses in linear time, and that the circular-buffer patterns, rewritten
for it, find what the lazy regexes they replace found, and that a figure no tt-metal
writes, past 64 bits, makes a message no failure. One more holds the shared test
messages to every circular-buffer kind the parse can return.
"""

import random
import re
from typing import List, Optional, Set, Tuple

import pytest
from ttnn_visualizer.agent.allocation_failures import (
    AllocationFailureKind,
    parse_allocation_failure,
)
from ttnn_visualizer.tests.allocation_failure_messages import (
    BEYOND_L1_HEAD,
    BEYOND_L1_TAIL,
    CIRCULAR_BUFFER_MESSAGES,
    CLASH_HEAD,
    CLASH_TAIL,
    CORE_RANGE,
    WORST_CASE_LENGTH,
    assert_reads_in_linear_time,
    clash_message,
    repeated,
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

_CLASH_FAILURE = {
    "kind": AllocationFailureKind.CIRCULAR_BUFFERS_CLASH.value,
    "core_range": CORE_RANGE,
    "l1_buffer_address": 600256,
    "circular_buffer_region_end": 621824,
}
_HEADS_AND_TAILS = [
    pytest.param(BEYOND_L1_HEAD, BEYOND_L1_TAIL, id="beyond L1"),
    pytest.param(CLASH_HEAD, CLASH_TAIL, id="clash"),
]

# Heads, tails and their pieces, with `\n`, which `.` stops at, `\r`, U+2028 and U+2029,
# which only JavaScript's `.` stops at, and a digit only Python's `\d` reads.
_FRAGMENTS = [
    BEYOND_L1_HEAD,
    BEYOND_L1_TAIL,
    CLASH_HEAD,
    CLASH_TAIL,
    CORE_RANGE,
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

# A message of each kind as tt-metal writes it, each figure a field.
_FIGURE_TEMPLATES = [
    (
        AllocationFailureKind.BANK_OUT_OF_MEMORY,
        "Out of Memory: Not enough space to allocate {} B L1 buffer across {} banks, "
        "where each bank needs to store {} B, but bank size is {} B (allocated: {} B, "
        "free: {} B, largest free block: {} B)",
    ),
    (
        AllocationFailureKind.BANK_OUT_OF_MEMORY_WITH_DEPENDENCIES,
        "Out of Memory: Not enough space after considering dependencies to allocate {} "
        "B L1 across {} banks ({} B per bank), bank size is {} B (allocated: {} B, "
        "free: {} B, largest free block: {} B). After subtracting 1 dependency "
        "range(s) and 0 additional occupied range(s), {} B remained placeable across 2 "
        "window(s), largest {} B",
    ),
    (
        AllocationFailureKind.BELOW_INTERLEAVED_ADDRESS_LIMIT,
        "Out of Memory: Cannot allocate at an address below {}. Allocation at {}",
    ),
    (
        AllocationFailureKind.CIRCULAR_BUFFERS_BEYOND_L1,
        f"{BEYOND_L1_HEAD}{CORE_RANGE} grow to {{}} B which is beyond max L1 size of "
        "{} B",
    ),
    (
        AllocationFailureKind.CIRCULAR_BUFFERS_CLASH,
        f"{CLASH_HEAD}{CORE_RANGE}. L1 buffer allocated at {{}} and static circular "
        "buffer region ends at {}",
    ),
]
_FIGURE_CASES = [
    pytest.param(kind, template, field, id=f"{kind.value} figure {field + 1}")
    for kind, template in _FIGURE_TEMPLATES
    for field in range(template.count("{}"))
]
# The largest unsigned 64-bit integer, which the parse reads.
_LARGEST_FIGURE = "18446744073709551615"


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


def _with_figure(template: str, field: int, figure: str) -> str:
    """*template* with *figure* in *field* and a 1 in every other."""
    figures = ["1"] * template.count("{}")
    figures[field] = figure
    return template.format(*figures)


def _crafted_messages(count: int) -> List[str]:
    rng = random.Random(_SEED)
    return [
        "".join(rng.choice(_FRAGMENTS) for _ in range(rng.randint(0, 14)))
        for _ in range(count)
    ]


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
        message = f"{BEYOND_L1_HEAD}{CORE_RANGE}{separator}" + clash_message(CORE_RANGE)

        assert _kind_and_groups(message) == _as_the_lazy_patterns_read(message)
        assert parse_allocation_failure(message) == _CLASH_FAILURE

    @pytest.mark.parametrize(
        ("prefix", "unit"),
        [
            pytest.param("", BEYOND_L1_HEAD, id="beyond L1 heads"),
            pytest.param("", CLASH_HEAD, id="clash heads"),
            pytest.param(
                "",
                f"{BEYOND_L1_HEAD}x grow to 1 B which is beyond max L1 ",
                id="beyond L1 near misses",
            ),
            pytest.param(
                "",
                f"{CLASH_HEAD}x. L1 buffer allocated at 1 and static ",
                id="clash near misses",
            ),
            pytest.param("", f"{BEYOND_L1_HEAD}x\n", id="a head on every line"),
            pytest.param(
                "Out of Memory: Not enough space to allocate ",
                "1",
                id="a digit run after an out of memory",
            ),
        ],
    )
    def test_a_crafted_message_parses_in_linear_time(self, prefix, unit):
        message = repeated(unit, WORST_CASE_LENGTH, prefix)

        assert parse_allocation_failure(message) is None
        assert_reads_in_linear_time(
            parse_allocation_failure, lambda size: repeated(unit, size, prefix)
        )

    def test_a_failure_after_a_crafted_run_is_found(self):
        def message_of_size(size: int) -> str:
            return repeated(f"{BEYOND_L1_HEAD}x\n", size) + clash_message(CORE_RANGE)

        message = message_of_size(WORST_CASE_LENGTH)

        assert parse_allocation_failure(message) == _CLASH_FAILURE
        assert_reads_in_linear_time(parse_allocation_failure, message_of_size)


def test_the_shared_messages_build_every_circular_buffer_kind():
    """The tests that loop over them would otherwise skip a kind added later."""
    assert {builder.kind for builder in CIRCULAR_BUFFER_MESSAGES} == {
        kind
        for kind in AllocationFailureKind
        if kind.name.startswith("CIRCULAR_BUFFERS_")
    }


class TestFigures:
    @pytest.mark.parametrize(("kind", "template", "field"), _FIGURE_CASES)
    def test_the_largest_64_bit_figure_is_read(self, kind, template, field):
        failure = parse_allocation_failure(
            _with_figure(template, field, _LARGEST_FIGURE)
        )

        assert failure is not None
        assert failure["kind"] == kind.value
        assert int(_LARGEST_FIGURE) in failure.values()

    @pytest.mark.parametrize(("kind", "template", "field"), _FIGURE_CASES)
    @pytest.mark.parametrize(
        "figure",
        [
            pytest.param("18446744073709551616", id="one past 64 bits"),
            pytest.param("9" * 40_000, id="past int's 4,300 digits"),
        ],
    )
    def test_a_message_with_a_figure_past_64_bits_is_no_failure(
        self, kind, template, field, figure
    ):
        """tt-metal writes none, and `int` refuses the longer one, so the message is
        malformed, as the app reads it."""
        assert parse_allocation_failure(_with_figure(template, field, figure)) is None

    def test_the_templates_hold_every_kind(self):
        assert {kind for kind, _ in _FIGURE_TEMPLATES} == set(AllocationFailureKind)
