# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""How many devices each answer says a memory report covers. #2225

tt-metal numbers a mesh and its chips in one id space, so `devices` can list two for a
run on one chip. `load_report`, `memory_profile` and `l1_peak` each state a count, and
these hold them to one rule. `late_deallocations` counts the devices its buffers name
instead, which `test_agent_late_deallocations.py` holds.
"""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, cast

import pytest
from ttnn_visualizer.agent.failures import l1_peak
from ttnn_visualizer.agent.handles import ReportRegistry, load_report
from ttnn_visualizer.agent.operations import memory_profile
from ttnn_visualizer.models import BufferType
from ttnn_visualizer.queries import DatabaseQueries, LocalQueryRunner
from ttnn_visualizer.tests.captured_graphs import circular_buffer
from ttnn_visualizer.tests.memory_report_db import load_memory_report
from ttnn_visualizer.tests.report_schemas import SCHEMA_V3_5

_WITHOUT_EXECUTIONS = SCHEMA_V3_5 + "DROP TABLE operation_executions;"
_WITHOUT_BUFFERS = SCHEMA_V3_5 + "DROP TABLE buffers;"


def _device_row(device_id: int, rank: int) -> Tuple:
    # Only `worker_l1_size` and `l1_num_banks` are read by the replay.
    return (device_id, 0, 0, 0, 0, 1499136, 64, *([0] * 11), rank)


def _report(
    tmp_path: Path,
    devices: Mapping[int, Sequence[int]],
    chips: Mapping[int, Sequence[Optional[int]]],
    holders: Mapping[int, Sequence[int]],
    schema: str = SCHEMA_V3_5,
    buffer_type: BufferType = BufferType.L1,
) -> Tuple[ReportRegistry, str]:
    """Each rank's `devices` ids, the chip each of its executions names, and the device
    each of its buffers names."""
    graph = json.dumps([circular_buffer("5000", "3000")])
    rows: List[Tuple[str, Tuple]] = []
    for rank, device_ids in devices.items():
        rows += [("devices", _device_row(device, rank)) for device in device_ids]
        rows += [
            ("operations", (1, "ttnn.add", 1.0, rank)),
            ("captured_graph", (1, graph, rank)),
        ]
        rows += [
            ("operation_executions", (index, 1, 1, chip, 0, 0, 0, rank))
            for index, chip in enumerate(chips.get(rank, ()))
        ]
        rows += [
            ("buffers", (1, holder, 9000 + index, 1, buffer_type.value, 0, rank))
            for index, holder in enumerate(holders.get(rank, ()))
        ]
    return load_memory_report(tmp_path, schema, rows)


def _loaded_count(tmp_path: Path) -> object:
    path = str(tmp_path / "profiler")
    return load_report(ReportRegistry(), memory_report_path=path)["device_count"]


def _assert_counts(
    tmp_path: Path, report: Tuple[ReportRegistry, str], expected: Dict[int, int]
) -> None:
    registry, handle = report
    assert _loaded_count(tmp_path) == {"profiler": sum(expected.values())}
    for rank, count in expected.items():
        profile = memory_profile(registry, handle, rank=rank)
        assert cast(Dict[str, object], profile["device"])["devices"] == count
        peak = l1_peak(registry, handle, rank=rank)
        warned = re.findall(r"covers (\d+) devices", str(peak["caveat"]))
        assert warned == ([str(count)] if count > 1 else [])


@pytest.mark.parametrize(
    "devices, chips, holders, expected",
    [
        pytest.param(
            {0: [0, 1]}, {0: [0, 0]}, {0: [1, 1]}, {0: 1}, id="one-chip-and-its-mesh"
        ),
        pytest.param(
            {0: [0, 1]}, {0: [0, 0]}, {}, {0: 1}, id="one-chip-and-no-buffers"
        ),
        # It ran nothing, but the replay adds up what both hold.
        pytest.param(
            {0: [0, 1]},
            {0: [0]},
            {0: [0, 1]},
            {0: 2},
            id="a-second-device-with-tensors",
        ),
        pytest.param({0: [0, 1]}, {0: [0, 1]}, {0: [1]}, {0: 2}, id="several-chips"),
        # Not the two chips that ran: only a run on one chip is counted by its chips.
        pytest.param(
            {0: [0, 1, 2]}, {0: [0, 1]}, {0: [2]}, {0: 3}, id="more-rows-than-chips"
        ),
        pytest.param({0: [0, 1]}, {}, {0: [1]}, {0: 2}, id="no-executions"),
        pytest.param({0: [0, 1]}, {0: [None]}, {0: [1]}, {0: 2}, id="an-unnamed-chip"),
        pytest.param(
            {0: [0, 1]},
            {0: [0, None]},
            {0: [1]},
            {0: 2},
            id="a-chip-and-an-unnamed-one",
        ),
        pytest.param(
            {0: [0, 1], 1: [0, 1]},
            {0: [0, 0], 1: [0, 1]},
            {0: [1], 1: [1]},
            {0: 1, 1: 2},
            id="a-rank-on-one-chip-and-one-on-two",
        ),
        pytest.param(
            {0: [0, 1], 1: [0, 1]},
            {0: [0], 1: [0]},
            {0: [1], 1: [0, 1]},
            {0: 1, 1: 2},
            id="a-second-device-with-tensors-on-one-rank",
        ),
        pytest.param(
            {0: [0, 1], 1: [1, 2]},
            {0: [0], 1: [1]},
            {0: [1], 1: [2]},
            {0: 1, 1: 1},
            id="each-rank-on-its-own-chip",
        ),
    ],
)
def test_a_rank_that_used_one_chip_covers_one_device(
    tmp_path, devices, chips, holders, expected
):
    _assert_counts(tmp_path, _report(tmp_path, devices, chips, holders), expected)


def test_a_second_device_holding_only_dram_is_counted(tmp_path):
    report = _report(
        tmp_path, {0: [0, 1]}, {0: [0]}, {0: [0, 1]}, buffer_type=BufferType.DRAM
    )

    _assert_counts(tmp_path, report, {0: 2})


def test_a_report_without_the_executions_table_counts_its_devices(tmp_path):
    report = _report(tmp_path, {0: [0, 1]}, {}, {0: [1]}, schema=_WITHOUT_EXECUTIONS)

    _assert_counts(tmp_path, report, {0: 2})


def test_a_report_without_the_buffers_table_still_loads_with_a_count(tmp_path):
    _report(tmp_path, {0: [0, 1]}, {0: [0]}, {}, schema=_WITHOUT_BUFFERS)

    assert _loaded_count(tmp_path) == {"profiler": 1}


def test_buffers_without_a_rank_count_against_every_rank():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript("""
            CREATE TABLE operation_executions (physical_device_id int, rank int);
            CREATE TABLE buffers (device_id int);
            INSERT INTO operation_executions VALUES (0, 0);
            INSERT INTO buffers VALUES (0), (1);
            """)

        assert DatabaseQueries(connection=connection).covered_device_count({0: 2}) == 2


@pytest.mark.parametrize(
    "devices, chips, reads",
    [
        pytest.param(
            [0, 1], [0], {"operation_executions": 1, "buffers": 1}, id="one-chip"
        ),
        pytest.param([0, 1], [0, 1], {"operation_executions": 1}, id="several-chips"),
        pytest.param([0], [0], {}, id="one-device-listed"),
    ],
)
def test_the_tables_are_read_once_for_every_rank_and_only_when_they_can_decide(
    tmp_path, monkeypatch, devices, chips, reads
):
    ranks = range(3)
    _report(
        tmp_path,
        {rank: devices for rank in ranks},
        {rank: chips for rank in ranks},
        {rank: [devices[-1]] for rank in ranks},
    )
    read: Counter[str] = Counter()
    execute_query = LocalQueryRunner.execute_query

    def counted(self, query, params=None):
        read.update(re.findall(r"FROM (operation_executions|buffers)\b", query))
        return execute_query(self, query, params)

    monkeypatch.setattr(LocalQueryRunner, "execute_query", counted)

    _loaded_count(tmp_path)

    assert read == reads


def test_a_mesh_that_ran_on_one_chip_peaks_at_that_chip_s_figure(tmp_path):
    """tt-metal records a program's circular buffers against every chip of the mesh, so
    a count of one is only right while the replay does not add those copies up."""
    graph = [circular_buffer("5000", "3000", device_id=str(chip)) for chip in (0, 1)]
    registry, handle = load_memory_report(
        tmp_path,
        SCHEMA_V3_5,
        [
            ("devices", _device_row(0, 0)),
            ("devices", _device_row(1, 0)),
            ("operations", (1, "ttnn.add", 1.0, 0)),
            ("captured_graph", (1, json.dumps(graph), 0)),
            ("operation_executions", (0, 1, 0, 0, 0, 0, 0, 0)),
        ],
    )

    result = l1_peak(registry, handle)

    assert result["peak"]["total_bytes"] == 3000
    assert "devices" not in result["caveat"]
