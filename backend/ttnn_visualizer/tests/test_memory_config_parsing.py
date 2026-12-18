# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The memory-config parse on each form the demo reports print, and in linear time on
long configs shaped to make its patterns backtrack."""

import math
import timeit
from pathlib import Path
from typing import Callable, Tuple

import pytest
from ttnn_visualizer.tests.frontend_parity import typescript_raw_string_constant
from ttnn_visualizer.utils import (
    SHARD_SPEC_PATTERN,
    parse_memory_config,
    parse_memory_config_buffer_type,
)

_PARSE_MEMORY_CONFIG_DEVICE = (
    Path(__file__).resolve().parents[3] / "src/functions/parseMemoryConfigDevice.ts"
)

# This timing harness is mirrored in tests/parseMemoryConfigDevice.spec.ts; change both.
# tests/parseAllocationFailure.spec.ts deliberately differs, reading its short message
# more often so load slows both samples alike: the fix if this fails on a busy runner.

# Small enough that a parse whose cost grows with the square of the length fails each
# check in seconds.
_WORST_CASE_LENGTH = 64 << 10
# The fastest sample that counts takes at least this long, well above a timer's noise;
# `timeit` keeps the garbage collector off while it times.
_MIN_SAMPLE_SECONDS = 0.005
_TIMED_SAMPLES = 5
# Eight times the input takes eight times as long in linear time, 64 in quadratic.
_MAX_LINEAR_GROWTH = 24

_HEAD = (
    "MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,"
    "buffer_type=BufferType::L1,"
)
# A shard spec of each printer, whole but for the orientation's value.
_OLDER_NEAR_MISS = (
    "shard_spec=ShardSpec(grid={[(x=0,y=0) - (x=7,y=7)]},shape={32, 64},"
    "orientation=ShardOrientation::"
)
_NEWER_NEAR_MISS = (
    'shard_spec=ShardSpec{grid=[{"start":{"x":0,"y":0},"end":{"x":7,"y":7}], '
    "shape=[32, 64], orientation=ShardOrientation::"
)
_UNSHARDED = {
    "memory_layout": "TensorMemoryLayout::HEIGHT_SHARDED",
    "shard_spec": "std::nullopt",
}

# Verbatim from the demo reports, one of each form they print; add a new form here. The
# cases in test_utils.py pin particular fields and edge cases of the same parse.
_PRINTER_FORMS = [
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::BLOCK_SHARDED,"
        "buffer_type=BufferType::L1,"
        "shard_spec=ShardSpec(grid={[(x=0,y=0) - (x=3,y=7)]},shape={32, 64},"
        "orientation=ShardOrientation::ROW_MAJOR,mode=ShardMode::PHYSICAL,"
        "physical_shard_shape=std::nullopt))",
        {
            "memory_layout": "TensorMemoryLayout::BLOCK_SHARDED",
            "shard_spec": {
                "grid": "(0,0) – (3,7)",
                "shape": [32, 64],
                "orientation": "ROW_MAJOR",
            },
        },
        id="older",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::WIDTH_SHARDED,"
        "buffer_type=BufferType::L1,"
        "shard_spec=ShardSpec(grid={[(x=0,y=0) - (x=7,y=2)]},shape={32, 64},"
        "orientation=ShardOrientation::ROW_MAJOR,mode=ShardMode::PHYSICAL,"
        "physical_shard_shape=std::nullopt),nd_shard_spec=std::nullopt,"
        "created_with_nd_shard_spec=0)",
        {
            "memory_layout": "TensorMemoryLayout::WIDTH_SHARDED",
            "shard_spec": {
                "grid": "(0,0) – (7,2)",
                "shape": [32, 64],
                "orientation": "ROW_MAJOR",
            },
        },
        id="older, nd_shard_spec=std::nullopt",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::WIDTH_SHARDED,"
        "buffer_type=BufferType::L1,"
        "shard_spec=ShardSpec(grid={[(x=0,y=0) - (x=7,y=2)]},shape={32, 64},"
        "orientation=ShardOrientation::ROW_MAJOR,mode=ShardMode::PHYSICAL,"
        "physical_shard_shape=std::nullopt),"
        "nd_shard_spec=NdShardSpec(shard_shape=Shape([32, 64]),"
        "grid={[(x=0,y=0) - (x=7,y=2)]},orientation=ShardOrientation::ROW_MAJOR,"
        "shard_distribution_strategy=ShardDistributionStrategy::ROUND_ROBIN_1D),"
        "created_with_nd_shard_spec=0)",
        {
            "memory_layout": "TensorMemoryLayout::WIDTH_SHARDED",
            "shard_spec": {
                "grid": "(0,0) – (7,2)",
                "shape": [32, 64],
                "orientation": "ROW_MAJOR",
            },
        },
        id="older, older nd_shard_spec",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::WIDTH_SHARDED,"
        "buffer_type=BufferType::L1,"
        "shard_spec=ShardSpec(grid={[(x=0,y=0) - (x=7,y=2)], [(x=0,y=3) - (x=2,y=3)]},"
        "shape={32, 96},orientation=ShardOrientation::ROW_MAJOR,"
        "mode=ShardMode::PHYSICAL,physical_shard_shape=std::nullopt),"
        "nd_shard_spec=NdShardSpec(shard_shape=Shape([32, 96]),"
        "grid={[(x=0,y=0) - (x=7,y=2)], [(x=0,y=3) - (x=2,y=3)]},"
        "orientation=ShardOrientation::ROW_MAJOR,"
        "shard_distribution_strategy=ShardDistributionStrategy::ROUND_ROBIN_1D),"
        "created_with_nd_shard_spec=0)",
        {
            "memory_layout": "TensorMemoryLayout::WIDTH_SHARDED",
            "shard_spec": {
                "grid": "(0,0) – (7,2), (0,3) – (2,3)",
                "shape": [32, 96],
                "orientation": "ROW_MAJOR",
            },
        },
        id="older, older nd_shard_spec, two ranges",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::BLOCK_SHARDED,"
        "buffer_type=BufferType::L1,"
        'shard_spec=ShardSpec{grid=[{"start":{"x":0,"y":0},"end":{"x":7,"y":7}],'
        " shape=[512, 32], orientation=ShardOrientation::ROW_MAJOR},"
        "nd_shard_spec=std::nullopt,created_with_nd_shard_spec=0,per_core_allocation=0,"
        "range_lockstep_allocation=0)",
        {
            "memory_layout": "TensorMemoryLayout::BLOCK_SHARDED",
            "shard_spec": {
                "grid": "(0,0) – (7,7)",
                "shape": [512, 32],
                "orientation": "ROW_MAJOR",
            },
        },
        id="newer, nd_shard_spec=std::nullopt",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,"
        "buffer_type=BufferType::L1,"
        'shard_spec=ShardSpec{grid=[{"start":{"x":0,"y":0},"end":{"x":10,"y":8},'
        ' {"start":{"x":0,"y":9},"end":{"x":8,"y":9}], shape=[64, 256],'
        " orientation=ShardOrientation::ROW_MAJOR},nd_shard_spec=std::nullopt,"
        "created_with_nd_shard_spec=0,per_core_allocation=0,"
        "range_lockstep_allocation=0)",
        {
            "memory_layout": "TensorMemoryLayout::HEIGHT_SHARDED",
            "shard_spec": {
                "grid": "(0,0) – (10,8), (0,9) – (8,9)",
                "shape": [64, 256],
                "orientation": "ROW_MAJOR",
            },
        },
        id="newer, nd_shard_spec=std::nullopt, two ranges",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::BLOCK_SHARDED,"
        "buffer_type=BufferType::L1,"
        'shard_spec=ShardSpec{grid=[{"start":{"x":0,"y":0},"end":{"x":7,"y":7}],'
        " shape=[32, 64], orientation=ShardOrientation::ROW_MAJOR},"
        'nd_shard_spec={"shard_shape":[32, 64],'
        '"grid":[{"start":{"x":0,"y":0},"end":{"x":7,"y":7}}],'
        '"orientation":"ShardOrientation::ROW_MAJOR",'
        '"shard_distribution_strategy":"ShardDistributionStrategy::GRID_2D"},'
        "created_with_nd_shard_spec=0,per_core_allocation=0,"
        "range_lockstep_allocation=0)",
        {
            "memory_layout": "TensorMemoryLayout::BLOCK_SHARDED",
            "shard_spec": {
                "grid": "(0,0) – (7,7)",
                "shape": [32, 64],
                "orientation": "ROW_MAJOR",
            },
        },
        id="newer, nd_shard_spec",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,"
        "buffer_type=BufferType::L1,"
        'shard_spec=ShardSpec{grid=[{"start":{"x":0,"y":0},"end":{"x":10,"y":8},'
        ' {"start":{"x":0,"y":9},"end":{"x":8,"y":9}], shape=[608, 16],'
        " orientation=ShardOrientation::ROW_MAJOR},"
        'nd_shard_spec={"shard_shape":[608, 16],'
        '"grid":[{"start":{"x":0,"y":0},"end":{"x":10,"y":8}},'
        ' {"start":{"x":0,"y":9},"end":{"x":8,"y":9}}],'
        '"orientation":"ShardOrientation::ROW_MAJOR",'
        '"shard_distribution_strategy":"ShardDistributionStrategy::ROUND_ROBIN_1D"},'
        "created_with_nd_shard_spec=0,per_core_allocation=0,"
        "range_lockstep_allocation=0)",
        {
            "memory_layout": "TensorMemoryLayout::HEIGHT_SHARDED",
            "shard_spec": {
                "grid": "(0,0) – (10,8), (0,9) – (8,9)",
                "shape": [608, 16],
                "orientation": "ROW_MAJOR",
            },
        },
        id="newer, nd_shard_spec, two ranges",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,"
        "buffer_type=BufferType::L1,shard_spec=std::nullopt)",
        {
            "memory_layout": "TensorMemoryLayout::INTERLEAVED",
            "shard_spec": "std::nullopt",
        },
        id="interleaved",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,"
        "buffer_type=BufferType::L1,shard_spec=std::nullopt,nd_shard_spec=std::nullopt,"
        "created_with_nd_shard_spec=0)",
        {
            "memory_layout": "TensorMemoryLayout::INTERLEAVED",
            "shard_spec": "std::nullopt",
        },
        id="interleaved, nd_shard_spec=std::nullopt",
    ),
    pytest.param(
        "MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,"
        "buffer_type=BufferType::L1,shard_spec=std::nullopt,nd_shard_spec=std::nullopt,"
        "created_with_nd_shard_spec=0,per_core_allocation=0,"
        "range_lockstep_allocation=0)",
        {
            "memory_layout": "TensorMemoryLayout::INTERLEAVED",
            "shard_spec": "std::nullopt",
        },
        id="interleaved, range_lockstep_allocation",
    ),
]


def _sample_seconds(config: str, parses: int) -> float:
    return timeit.timeit(lambda: parse_memory_config(config), number=parses)


def _fastest_samples(
    eighth_config: str, whole_config: str, parses: int
) -> Tuple[float, float]:
    eighth = whole = math.inf
    # In turns, so load that comes or goes slows both alike; the fastest of each, since
    # load only ever slows a sample down.
    for _ in range(_TIMED_SAMPLES):
        eighth = min(eighth, _sample_seconds(eighth_config, parses))
        whole = min(whole, _sample_seconds(whole_config, parses))
    return eighth, whole


def _assert_parses_in_linear_time(config_of_size: Callable[[int], str]) -> None:
    """Holds the parse to linear time by how it grows from an eighth of the length to
    all of it, which does not depend on the runner's speed."""
    eighth_config = config_of_size(_WORST_CASE_LENGTH // 8)
    whole_config = config_of_size(_WORST_CASE_LENGTH)
    # A cold first parse runs slow and would size the samples too small.
    parse_memory_config(eighth_config)
    parses = 1
    while _sample_seconds(eighth_config, parses) < _MIN_SAMPLE_SECONDS:
        parses *= 2
    eighth, whole = _fastest_samples(eighth_config, whole_config, parses)
    # A pause while sizing them can still leave the samples short; time them again.
    while eighth < _MIN_SAMPLE_SECONDS:
        parses *= 2
        eighth, whole = _fastest_samples(eighth_config, whole_config, parses)
    assert (
        whole < _MAX_LINEAR_GROWTH * eighth
    ), f"an eighth in {eighth:.4f} s, all in {whole:.4f} s"


@pytest.mark.parametrize(("memory_config", "expected"), _PRINTER_FORMS)
def test_parse_memory_config_reads_each_printer_form(memory_config, expected):
    assert parse_memory_config(memory_config) == expected
    assert parse_memory_config_buffer_type(memory_config) == "L1"


@pytest.mark.parametrize(
    "memory_config",
    [
        pytest.param(
            _HEAD + "shard_spec=ShardSpec(grid={[(x=0,y=0){]},shape={32, 64},"
            "orientation=ShardOrientation::ROW_MAJOR))",
            id="an older grid holding a brace",
        ),
        pytest.param(
            _HEAD + 'shard_spec=ShardSpec{grid=[{"start":[0]}], shape=[32, 32], '
            "orientation=ShardOrientation::ROW_MAJOR})",
            id="a newer grid holding a bracket",
        ),
    ],
)
def test_a_grid_holding_its_delimiter_reads_as_no_shard_spec(memory_config):
    assert parse_memory_config(memory_config) == _UNSHARDED


def test_the_older_grid_fragment_matches_the_apps_copy():
    fragment = typescript_raw_string_constant(
        _PARSE_MEMORY_CONFIG_DEVICE, "OLDER_GRID_SOURCE"
    )

    assert SHARD_SPEC_PATTERN.pattern.startswith(rf"shard_spec=ShardSpec\({fragment},")


@pytest.mark.parametrize(
    "unit",
    [
        pytest.param("shard_spec=ShardSpec(grid={[", id="older heads"),
        pytest.param(_OLDER_NEAR_MISS, id="older near misses"),
        pytest.param("shard_spec=ShardSpec{grid=[", id="newer heads"),
        pytest.param(_NEWER_NEAR_MISS, id="newer near misses"),
    ],
)
def test_a_long_config_parses_in_linear_time(unit):
    def config_of_size(size: int) -> str:
        return f"{_HEAD}{unit * (size // len(unit))})"

    assert parse_memory_config(config_of_size(_WORST_CASE_LENGTH)) == _UNSHARDED
    _assert_parses_in_linear_time(config_of_size)


def test_a_long_config_that_never_closes_reads_as_none_in_linear_time():
    # `re.match` tries one start, where a search would try each of the heads.
    def config_of_size(size: int) -> str:
        return "MemoryConfig(" * (size // len("MemoryConfig("))

    assert parse_memory_config(config_of_size(_WORST_CASE_LENGTH)) is None
    _assert_parses_in_linear_time(config_of_size)
