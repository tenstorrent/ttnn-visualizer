# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A performance CSV with a cell past the `csv` module's default limit, 128 Ki
characters, which tt-perf-report reads whole. Its report keeps every column and
signpost up to `MAX_PERF_CSV_FIELD_CHARS` and is refused past it, and neither a
refusal nor a degraded report is built again on every request: twice in a row, then
answered as the second was. #2524"""

from http import HTTPStatus
from unittest import mock

import pytest
from ttnn_visualizer import perf_report_builder
from ttnn_visualizer.csv_queries import OpsPerformanceReportQueries
from ttnn_visualizer.csv_rows import MAX_PERF_CSV_FIELD_CHARS
from ttnn_visualizer.exceptions import (
    InvalidSignpostRange,
    PerformanceReportBuildFailed,
    PerfReportExit,
)
from ttnn_visualizer.tests.perf_report_route import (
    REPORT_ENDPOINT,
    counted_builds,
    mount_capture,
)
from ttnn_visualizer.tests.smoke_capture import (
    signposted_rows,
    smoke_rows,
    write_ops_perf,
)

# The `csv` module's own default, which `csv_rows` replaces as it is imported.
CSV_MODULE_DEFAULT_FIELD_CHARS = 128 * 1024

FIELD_PAST_THE_BOUND = f"field larger than field limit ({MAX_PERF_CSV_FIELD_CHARS})"
UNREADABLE_CELL = f"the performance CSV could not be read: {FIELD_PAST_THE_BOUND}"
UNREADABLE_OUTPUT_CELL = (
    f"the report tt-perf-report wrote could not be read: {FIELD_PAST_THE_BOUND}"
)


def _with_long_attributes(rows, length):
    """`rows` with the first record's ATTRIBUTES cell `length` characters long: a
    column no report row reads, so only the raw read meets it."""
    return [{**rows[0], "ATTRIBUTES": "x" * length}, *rows[1:]]


def _with_long_halo_attributes(rows):
    """`rows` with the first record a halo op whose ATTRIBUTES, half the bound long,
    tt-perf-report makes an op code about four times as long from."""
    attributes = "padding=window_hw=stride_hw=dilation_hw=" + "z" * (
        MAX_PERF_CSV_FIELD_CHARS // 2
    )
    halo = {**rows[0], "OP CODE": "HaloDeviceOperation", "ATTRIBUTES": attributes}
    return [halo, *rows[1:]]


@pytest.fixture
def mounted(app, tmp_path):
    return lambda rows, instance_id: mount_capture(
        app, tmp_path / instance_id, rows, instance_id
    )


@pytest.fixture
def inline(monkeypatch):
    """Every CSV builds in the worker: one with a cell past the bound is past the
    inline threshold too."""
    monkeypatch.setattr(perf_report_builder, "MAX_INLINE_REPORT_CSV_BYTES", 1 << 40)


def _get(client, instance_id):
    return client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})


@pytest.mark.parametrize(
    "length",
    [CSV_MODULE_DEFAULT_FIELD_CHARS + 1, MAX_PERF_CSV_FIELD_CHARS],
    ids=["past-the-csv-module-default", "at-the-bound"],
)
def test_a_long_cell_keeps_every_column_and_signpost(client, mounted, inline, length):
    """The capture the report used to serve with every row's raw columns None and no
    signposts, with a 200, and build again on every request."""
    plain = _get(client, mounted(signposted_rows(), "pytest-plain-cells"))
    instance_id = mounted(
        _with_long_attributes(signposted_rows(), length), "pytest-long-cell"
    )
    with counted_builds() as build:
        responses = [_get(client, instance_id) for _ in range(2)]

    assert [response.status_code for response in responses] == [HTTPStatus.OK] * 2
    report = responses[0].get_json()
    assert report == plain.get_json()
    assert all(row["op_type"] is not None for row in report["report"])
    assert [signpost["op_code"] for signpost in report["signposts"]] == [
        "PERF_START",
        "PERF_END",
    ]
    # Healthy, so stored and served from its entry.
    assert responses[0].headers["ETag"] == responses[1].headers["ETag"]
    assert build.call_count == 1


def test_a_cell_past_the_bound_is_refused_and_not_built_on_each_request(
    client, mounted, inline
):
    instance_id = mounted(
        _with_long_attributes(smoke_rows(), MAX_PERF_CSV_FIELD_CHARS + 1),
        "pytest-too-long-cell",
    )
    with counted_builds() as build:
        responses = [_get(client, instance_id) for _ in range(4)]

    assert [response.status_code for response in responses] == [
        HTTPStatus.UNPROCESSABLE_ENTITY
    ] * 4
    assert {response.get_json()["error"] for response in responses} == {UNREADABLE_CELL}
    assert build.call_count == 2


def test_a_cell_tt_perf_report_writes_past_the_bound_is_refused(
    client, mounted, inline
):
    """Every cell of the CSV is within the bound, but not of the report tt-perf-report
    writes of it, which used to come back with no rows."""
    instance_id = mounted(_with_long_halo_attributes(smoke_rows()), "pytest-long-halo")
    with counted_builds() as build:
        responses = [_get(client, instance_id) for _ in range(3)]

    assert [response.status_code for response in responses] == [
        HTTPStatus.UNPROCESSABLE_ENTITY
    ] * 3
    assert {response.get_json()["error"] for response in responses} == {
        UNREADABLE_OUTPUT_CELL
    }
    assert build.call_count == 2


def test_a_capture_fixed_in_place_is_built_at_once(client, mounted, inline, tmp_path):
    """A refusal is kept for the CSV it was made of, so a fixed copy is answered at
    once rather than refused until it expires."""
    instance_id = mounted(
        _with_long_attributes(smoke_rows(), MAX_PERF_CSV_FIELD_CHARS + 1),
        "pytest-fixed-cell",
    )
    refused = [_get(client, instance_id) for _ in range(2)]
    write_ops_perf(tmp_path / instance_id, smoke_rows())

    fixed = _get(client, instance_id)

    assert [response.status_code for response in refused] == [
        HTTPStatus.UNPROCESSABLE_ENTITY
    ] * 2
    assert fixed.status_code == HTTPStatus.OK


def test_a_child_refuses_a_cell_past_the_bound_and_none_starts_for_each_request(
    client, mounted, monkeypatch
):
    """A CSV holding one is past the inline threshold, so a child builds it: its
    refusal reaches the route with its message."""
    started = []
    build_in_child = perf_report_builder._build_in_child

    def _build_in_child(source, *args):
        started.append(source)
        return build_in_child(source, *args)

    monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)
    instance_id = mounted(
        _with_long_attributes(smoke_rows(), MAX_PERF_CSV_FIELD_CHARS + 1),
        "pytest-too-long-cell-in-a-child",
    )

    responses = [_get(client, instance_id) for _ in range(3)]

    assert [response.status_code for response in responses] == [
        HTTPStatus.UNPROCESSABLE_ENTITY
    ] * 3
    assert {response.get_json()["error"] for response in responses} == {UNREADABLE_CELL}
    assert len(started) == 2


def test_a_report_degraded_twice_is_served_again_without_a_build(client, mounted):
    """A raw read failing with no fault in the CSV still serves the rest of the report,
    unstored, which each request used to build again."""
    instance_id = mounted(smoke_rows(), "pytest-degraded")
    unreadable = mock.patch.object(
        OpsPerformanceReportQueries,
        "read_raw_cells",
        side_effect=OSError("Too many open files"),
    )
    with unreadable, counted_builds() as build:
        responses = [_get(client, instance_id) for _ in range(4)]

    assert [response.status_code for response in responses] == [HTTPStatus.OK] * 4
    assert all("ETag" not in response.headers for response in responses)
    assert len({response.data for response in responses}) == 1
    assert all(row["op_type"] is None for row in responses[0].get_json()["report"])
    assert build.call_count == 2


@pytest.mark.parametrize(
    "error, status",
    [
        (PerfReportExit(1), HTTPStatus.UNPROCESSABLE_ENTITY),
        (
            PerformanceReportBuildFailed("exited with 1"),
            HTTPStatus.INTERNAL_SERVER_ERROR,
        ),
        (InvalidSignpostRange("no signpost named 'x'"), HTTPStatus.BAD_REQUEST),
    ],
    ids=["tt-perf-report-exited", "build-failed", "range-refused"],
)
def test_a_failure_kept_is_answered_as_its_build_was(client, mounted, error, status):
    """The same status and body for every request, from two builds."""
    instance_id = mounted(smoke_rows(), "pytest-kept-failure")
    failing = mock.patch(
        "ttnn_visualizer.csv_queries.build_report_json", side_effect=error
    )
    with failing as build:
        responses = [_get(client, instance_id) for _ in range(3)]

    assert [response.status_code for response in responses] == [status] * 3
    assert len({response.data for response in responses}) == 1
    assert build.call_count == 2
