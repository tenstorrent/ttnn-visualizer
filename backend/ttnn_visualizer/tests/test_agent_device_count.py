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
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, cast

import pytest
from ttnn_visualizer.agent.failures import l1_peak
from ttnn_visualizer.agent.handles import ReportRegistry, load_report
from ttnn_visualizer.agent.operations import memory_profile
from ttnn_visualizer.tests.captured_graphs import circular_buffer
from ttnn_visualizer.tests.memory_report_db import load_memory_report
from ttnn_visualizer.tests.report_schemas import SCHEMA_V3_5

_WITHOUT_EXECUTIONS = SCHEMA_V3_5 + "DROP TABLE operation_executions;"


def _device_row(device_id: int, rank: int) -> Tuple:
    # Only `worker_l1_size` and `l1_num_banks` are read by the replay.
    return (device_id, 0, 0, 0, 0, 1499136, 64, *([0] * 11), rank)


def _report(
    tmp_path: Path,
    devices: Mapping[int, Sequence[int]],
    chips: Mapping[int, Sequence[Optional[int]]],
    schema: str = SCHEMA_V3_5,
) -> Tuple[ReportRegistry, str]:
    """Each rank's `devices` ids, and the chip each of its executions names."""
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
    return load_memory_report(tmp_path, schema, rows)


def _assert_counts(
    tmp_path: Path, report: Tuple[ReportRegistry, str], expected: Dict[int, int]
) -> None:
    registry, handle = report
    loaded = load_report(
        ReportRegistry(), memory_report_path=str(tmp_path / "profiler")
    )
    assert loaded["device_count"] == {"profiler": sum(expected.values())}
    for rank, count in expected.items():
        profile = memory_profile(registry, handle, rank=rank)
        assert cast(Dict[str, object], profile["device"])["devices"] == count
        peak = l1_peak(registry, handle, rank=rank)
        warned = re.findall(r"covers (\d+) devices", str(peak["caveat"]))
        assert warned == ([str(count)] if count > 1 else [])


@pytest.mark.parametrize(
    "devices, chips, expected",
    [
        pytest.param({0: [0, 1]}, {0: [0, 0]}, {0: 1}, id="one-chip-and-its-mesh"),
        pytest.param({0: [0, 1]}, {0: [0, 1]}, {0: 2}, id="several-chips"),
        # Not the two chips that ran: only a run on one chip is counted by its chips.
        pytest.param({0: [0, 1, 2]}, {0: [0, 1]}, {0: 3}, id="more-rows-than-chips"),
        pytest.param({0: [0, 1]}, {}, {0: 2}, id="no-executions"),
        pytest.param({0: [0, 1]}, {0: [None]}, {0: 2}, id="an-unnamed-chip"),
        pytest.param(
            {0: [0, 1], 1: [0, 1]},
            {0: [0, 0], 1: [0, 1]},
            {0: 1, 1: 2},
            id="a-rank-on-one-chip-and-one-on-two",
        ),
        pytest.param(
            {0: [0, 1], 1: [1, 2]},
            {0: [0], 1: [1]},
            {0: 1, 1: 1},
            id="each-rank-on-its-own-chip",
        ),
    ],
)
def test_a_rank_that_ran_on_one_chip_covers_one_device(
    tmp_path, devices, chips, expected
):
    _assert_counts(tmp_path, _report(tmp_path, devices, chips), expected)


def test_a_report_without_the_executions_table_counts_its_devices(tmp_path):
    report = _report(tmp_path, {0: [0, 1]}, {}, schema=_WITHOUT_EXECUTIONS)

    _assert_counts(tmp_path, report, {0: 2})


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
