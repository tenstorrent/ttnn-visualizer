# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Merged rows name the per-device rows they stand for (#2177).

With devices unmerged, the frontend links every device's row of an operation
through the merged report's `device_row_ids`, read from the `Device Row IDs`
column tt-perf-report writes from its own `merge_device_rows` (#2178) rather than
reproduced. These check what that field claims against the unmerged report, and
that reading it can never cost the report.
"""

import logging
from pathlib import Path
from typing import Dict, List

import pytest
from tt_perf_report import perf_report
from ttnn_visualizer import csv_queries
from ttnn_visualizer.agent import tools
from ttnn_visualizer.agent.handles import ReportRegistry, load_report
from ttnn_visualizer.csv_queries import OpsPerformanceReportQueries
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import Instance, InstanceTable
from ttnn_visualizer.tests.smoke_capture import (
    SMOKE_CAPTURE_DIR,
    signposted_rows,
    smoke_rows,
    write_ops_perf,
)

REPORT_ENDPOINT = "/api/performance/perf-results/report"

# One operation per entry, in host order: (op code, {device: kernel duration}).
# Device 2 never runs the first Untilize, so its rows pair one op later than a
# file-position grouping would; the AllGather is a collective, which the merge
# keeps by device rather than by duration.
CRAFTED_FILE_ORDER = [
    ("Untilize", 0, 100),
    ("AllGather", 2, 50),
    ("Untilize", 1, 300),
    ("AllGather", 0, 50),
    ("Transpose", 2, 900),
    ("AllGather", 1, 50),
    ("Transpose", 0, 100),
    ("Transpose", 1, 100),
]
# Report ids count the header and from 1, so the first data row is 2.
CRAFTED_GROUPS = [{2, 4}, {3, 5, 7}, {6, 8, 9}]


def _generate(instance: Instance, **options) -> List[Dict]:
    return OpsPerformanceReportQueries.generate_report(
        instance, hide_host_ops=True, tracing_mode=False, **options
    )["report"]


def _smoke_instance() -> Instance:
    smoke_rows()  # skips when the capture is absent
    return Instance(
        instance_id="pytest-device-row-ids", performance_path=str(SMOKE_CAPTURE_DIR)
    )


def _crafted_instance(tmp_path: Path) -> Instance:
    template = smoke_rows()[0]
    rows = [
        {
            **template,
            "OP CODE": op_code,
            "DEVICE ID": str(device),
            "HOST START TS": str(1000 + position),
            "DEVICE KERNEL DURATION [ns]": str(duration),
        }
        for position, (op_code, device, duration) in enumerate(CRAFTED_FILE_ORDER)
    ]
    write_ops_perf(tmp_path, rows)
    return Instance(
        instance_id="pytest-device-row-ids-crafted", performance_path=str(tmp_path)
    )


def _members_by_row(report: List[Dict]) -> Dict[str, List[int]]:
    return {row["id"]: row["device_row_ids"] for row in report}


@pytest.mark.parametrize(
    "make_instance",
    [lambda tmp_path: _smoke_instance(), _crafted_instance],
    ids=["aligned", "device-missing-an-op"],
)
def test_merged_rows_partition_the_unmerged_device_rows(make_instance, tmp_path):
    """What the frontend relies on, whatever pairing the merge settles on."""
    instance = make_instance(tmp_path)
    merged = _generate(instance, merge_devices=True, device_row_ids=True)
    unmerged = _generate(instance, merge_devices=False)
    unmerged_by_id = {int(row["id"]): row for row in unmerged}

    # A row that stands only for itself carries no list: it is its own group.
    groups = [row.get("device_row_ids", [int(row["id"])]) for row in merged]
    members = [member for group in groups for member in group]
    device_row_ids = {
        row_id
        for row_id, row in unmerged_by_id.items()
        if row["op_type"] == csv_queries._DEVICE_OP_TYPE
    }
    assert len(members) == len(set(members))
    assert set(members) == device_row_ids

    for row, group in zip(merged, groups):
        assert int(row["id"]) in group
        assert {unmerged_by_id[member]["raw_op_code"] for member in group} == {
            row["raw_op_code"]
        }


def test_a_device_missing_an_op_pairs_by_op_not_by_position(tmp_path):
    """Pins tt-perf-report's own pairing of the crafted capture. A failure after a
    version bump means upstream regrouped: re-read the merge before updating
    `CRAFTED_GROUPS`, as the partition test above still holds either way."""
    merged = _generate(
        _crafted_instance(tmp_path), merge_devices=True, device_row_ids=True
    )
    members = _members_by_row(merged)

    assert sorted(map(set, members.values()), key=min) == CRAFTED_GROUPS
    for row_id, row_members in members.items():
        assert int(row_id) in row_members


def test_a_single_device_capture_carries_no_members(tmp_path, caplog):
    """Every merged row of one device stands only for itself, so none has another
    device's row to link, and a column of blank cells is not mistaken for a missing
    one."""
    template = smoke_rows()[0]
    write_ops_perf(
        tmp_path,
        [
            {**template, "DEVICE ID": "0", "HOST START TS": str(1000 + position)}
            for position in range(3)
        ],
    )
    instance = Instance(
        instance_id="pytest-device-row-ids-single", performance_path=str(tmp_path)
    )

    with caplog.at_level(logging.WARNING, logger=csv_queries.logger.name):
        merged = _generate(instance, merge_devices=True, device_row_ids=True)

    assert len(merged) == 3
    assert not any("device_row_ids" in row for row in merged)
    assert "wrote no" not in caplog.text


@pytest.mark.parametrize(
    "options",
    [
        {"merge_devices": False, "device_row_ids": True},
        {"merge_devices": True},
    ],
    ids=["unmerged", "not-asked-for"],
)
def test_the_field_is_absent_unless_asked_of_a_merged_report(options):
    report = _generate(_smoke_instance(), **options)

    assert report
    assert not any("device_row_ids" in row for row in report)


def test_the_agent_does_not_ask_for_it(tmp_path):
    write_ops_perf(tmp_path, smoke_rows())
    registry = ReportRegistry()
    handle = load_report(registry, performance_path=str(tmp_path))["handle"]

    report = tools.canonical_report(registry, handle)["report"]

    assert report
    assert not any("device_row_ids" in row for row in report)


def test_rows_the_merge_passes_through_carry_no_members(tmp_path, caplog):
    """Signposts and host ops leave their `Device Row IDs` cell blank, which must
    read as no members rather than as an unreadable cell."""
    rows = signposted_rows()
    rows.append({**rows[0], "OP TYPE": "python_fallback", "OP CODE": "HostOp"})
    write_ops_perf(tmp_path, rows)
    instance = Instance(
        instance_id="pytest-device-row-ids-passthrough", performance_path=str(tmp_path)
    )

    with caplog.at_level(logging.WARNING, logger=csv_queries.logger.name):
        report = OpsPerformanceReportQueries.generate_report(
            instance, hide_host_ops=False, merge_devices=True, device_row_ids=True
        )["report"]

    device_rows = [
        row for row in report if row["op_type"] == csv_queries._DEVICE_OP_TYPE
    ]
    passed_through = [
        row for row in report if row["op_type"] != csv_queries._DEVICE_OP_TYPE
    ]
    assert {row["op_type"] for row in passed_through} == {"signpost", "python_fallback"}
    assert not any("device_row_ids" in row for row in passed_through)
    assert device_rows
    for row in device_rows:
        assert int(row["id"]) in row["device_row_ids"]
    assert "Could not read" not in caplog.text
    assert "wrote no" not in caplog.text


@pytest.mark.parametrize(
    "cell, members",
    [("", None), ("7", None), ("3 6", [3, 6]), ("3 6 9", [3, 6, 9])],
    ids=["blank", "itself-only", "pair", "triple"],
)
def test_a_cell_reads_as_its_members(cell, members):
    assert csv_queries._device_row_ids(cell) == members


def test_an_unreadable_cell_reads_as_no_members(caplog):
    """It must not raise: the report's reader drops a whole row on `ValueError`."""
    with caplog.at_level(logging.WARNING, logger=csv_queries.logger.name):
        assert csv_queries._device_row_ids("3 x") is None

    (warning,) = [
        record for record in caplog.records if "Could not read" in record.getMessage()
    ]
    assert "3 x" in warning.getMessage()


def test_a_csv_without_the_column_is_logged(monkeypatch, caplog):
    # Only the name the reader looks for is changed: tt-perf-report reads its own
    # constant when writing, so patching that would rename the column too.
    monkeypatch.setattr(csv_queries, "_DEVICE_ROW_IDS_HEADER", "Renamed")
    instance = _smoke_instance()

    with caplog.at_level(logging.WARNING, logger=csv_queries.logger.name):
        report = _generate(instance, merge_devices=True, device_row_ids=True)

    assert len(report) == len(_generate(instance, merge_devices=True))
    assert not any("device_row_ids" in row for row in report)
    assert "wrote no Renamed column" in caplog.text


def test_the_column_it_reads_is_still_upstream():
    """A rename would leave every report without the field, so pin the name."""
    assert (
        csv_queries._DEVICE_ROW_IDS_HEADER
        == perf_report.DEVICE_ROW_IDS_HEADER
        == "Device Row IDs"
    )


@pytest.fixture
def smoke_instance_id(app):
    smoke_rows()  # skips when the capture is absent
    with app.app_context():
        db.session.add(
            InstanceTable(
                instance_id="pytest-device-row-ids-route",
                active_report={},
                performance_path=str(SMOKE_CAPTURE_DIR),
            )
        )
        db.session.commit()
    return "pytest-device-row-ids-route"


@pytest.mark.parametrize("merge_devices", ["true", "false"])
def test_the_route_asks_for_it_only_when_merged(
    client, smoke_instance_id, merge_devices
):
    response = client.get(
        REPORT_ENDPOINT,
        query_string={"instanceId": smoke_instance_id, "merge_devices": merge_devices},
    )

    assert response.status_code == 200
    report = response.get_json()["report"]
    assert report
    with_members = [row for row in report if "device_row_ids" in row]
    if merge_devices == "false":
        assert not with_members
        return
    # The frontend keys its links on `String(member)`, so members must come through
    # the JSON as plain ints, the row's own id among them.
    assert with_members
    for row in with_members:
        assert all(type(member) is int for member in row["device_row_ids"])
        assert int(row["id"]) in row["device_row_ids"]
