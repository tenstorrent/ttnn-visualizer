# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
API tests for ``GET /api/allocation-failures`` and ``GET /api/dram-fallbacks``, which
serve the performance view the agent ports' answers so it need not download
``GET /api/operations``. #2460 The rank tests also cover
``GET /api/circular-buffer-allocations``, whose own edges are pinned by
``test_circular_buffer_allocations_route.py``.

That each answers as the app did from the full list is pinned by
``test_agent_failure_adapter_parity.py``. These pin the routes' own edges: the failed
device operations, a figure no tt-metal message holds, an empty or older report, the
rank, and the graph guard.
"""

import json
from http import HTTPStatus
from typing import Dict

import pytest
from ttnn_visualizer.agent import failures
from ttnn_visualizer.tests.allocation_failure_messages import BEYOND_L1_HEAD, CORE_RANGE
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2, SCHEMA_V2_1
from ttnn_visualizer.tests.test_agent_failures import _OUT_OF_MEMORY
from ttnn_visualizer.tests.views.test_operation_summaries import (
    _RANKED_REPORT,
    _RANKED_SCHEMA,
)

_FAILURES = "/api/allocation-failures"
_FALLBACKS = "/api/dram-fallbacks"
_ROUTES = (_FAILURES, _FALLBACKS, "/api/circular-buffer-allocations")


def _node(node_type: str, name: str) -> Dict:
    return {"node_type": node_type, "params": {"name": name}}


# The conv launch never ends: the failure stopped it.
_FAILED_GRAPH = json.dumps(
    [
        _node("function_start", "ttnn::conv2d"),
        _node("function_start", "Conv2dDeviceOperation"),
    ]
)
_FAILED_REPORT = (
    "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
    "INSERT INTO operations VALUES (2, 'ttnn.conv2d', 1.0);"
    f"INSERT INTO captured_graph VALUES (2, '{_FAILED_GRAPH}');"
    "INSERT INTO errors VALUES (1, 'ttnn.add', 'RuntimeError', 'boom', '', '');"
    "INSERT INTO errors VALUES "
    f"(2, 'ttnn.conv2d', 'TT_THROW', '{_OUT_OF_MEMORY}', '', '');"
)


# Figures no tt-metal message holds, each with a route it stopped: one past `int`'s
# 4,300 digits, and one past the 64 bits orjson writes.
_FIGURES_PAST_64_BITS = [
    pytest.param(_FAILURES, "9" * 40_000, id="allocation failures, past int's digits"),
    pytest.param(_FALLBACKS, "9" * 40_000, id="DRAM fallbacks, past int's digits"),
    pytest.param(_FAILURES, "18446744073709551616", id="allocation failures, 2^64"),
]


def _get(client, instance_id: str, route: str, **params: object):
    return client.get(route, query_string={"instanceId": instance_id, **params})


def test_a_failure_names_the_device_operations_it_stopped(client, make_report):
    instance_id = make_report(_FAILED_REPORT, schema_sql=SCHEMA_V2_1)

    response = _get(client, instance_id, _FAILURES)

    assert response.status_code == HTTPStatus.OK
    [entry] = response.get_json()
    assert entry["operation_id"] == 2
    assert entry["operation_name"] == "ttnn.conv2d"
    assert entry["failure"]["kind"] == "bank_out_of_memory"
    assert entry["failure"]["requested_bytes"] == 3276800
    assert entry["failed_device_operations"] == ["Conv2dDeviceOperation"]


@pytest.mark.parametrize(("route", "figure"), _FIGURES_PAST_64_BITS)
def test_an_error_with_a_figure_past_64_bits_is_no_failure(
    client, make_report, route, figure
):
    """It no longer fails the route, and another operation's failure is still read.
    #2195"""
    message = (
        f"{BEYOND_L1_HEAD}{CORE_RANGE} grow to {figure} B which is beyond max L1 size "
        "of 1499136 B"
    )
    instance_id = make_report(
        f"{_FAILED_REPORT}INSERT INTO operations VALUES (3, 'ttnn.conv2d', 1.0);"
        "INSERT INTO errors VALUES "
        f"(3, 'ttnn.conv2d', 'TT_THROW', '{message}', '', '');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id, route)

    assert response.status_code == HTTPStatus.OK
    listed_ids = [entry.get("operation_id") for entry in response.get_json()]
    assert listed_ids == ([2] if route == _FAILURES else [])


def test_a_report_without_an_errors_table_has_no_failures(client, make_report):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);",
        schema_sql=SCHEMA_V2.replace("CREATE TABLE errors (", "CREATE TABLE _gone ("),
    )

    for route in _ROUTES:
        response = _get(client, instance_id, route)
        assert response.status_code == HTTPStatus.OK
        assert response.get_json() == []


def test_an_empty_report_has_nothing(client, make_report):
    instance_id = make_report(schema_sql=SCHEMA_V2_1)

    for route in _ROUTES:
        assert _get(client, instance_id, route).get_json() == []


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("rank", ["abc", "-1"])
def test_an_invalid_rank_is_refused(client, make_report, route, rank):
    instance_id = make_report(schema_sql=SCHEMA_V2_1)

    assert _get(client, instance_id, route, rank=rank).status_code == 400


@pytest.mark.parametrize("route", _ROUTES)
def test_a_nonzero_rank_on_a_report_without_ranks_is_unprocessable(
    client, make_report, route
):
    instance_id = make_report(schema_sql=SCHEMA_V2_1)

    assert _get(client, instance_id, route, rank="1").status_code == 422


@pytest.mark.parametrize("route", _ROUTES)
def test_a_rank_the_report_does_not_hold_is_refused(client, make_report, route):
    instance_id = make_report(_RANKED_REPORT, schema_sql=_RANKED_SCHEMA)

    response = _get(client, instance_id, route, rank="5")

    assert response.status_code == 400
    assert "no rank 5" in response.get_data(as_text=True)


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize(
    "report",
    ["", "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);"],
    ids=["no-operations", "rank-1-only"],
)
def test_no_rank_named_reads_empty_where_rank_0_is_absent(
    client, make_report, route, report
):
    instance_id = make_report(report, schema_sql=_RANKED_SCHEMA)

    response = _get(client, instance_id, route)

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == []


@pytest.mark.parametrize("route", _ROUTES)
def test_a_held_rank_is_read(client, make_report, route):
    instance_id = make_report(_RANKED_REPORT, schema_sql=_RANKED_SCHEMA)

    response = _get(client, instance_id, route, rank="1")

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == []


# Operation 2 failed on rank 1 only.
_RANKED_FAILURE_REPORT = (
    "INSERT INTO operations VALUES (2, 'ttnn.conv2d', 1.0, 0);"
    "INSERT INTO operations VALUES (2, 'ttnn.conv2d', 1.0, 1);"
    f"INSERT INTO captured_graph VALUES (2, '{_FAILED_GRAPH}');"
    "INSERT INTO errors VALUES "
    f"(2, 'ttnn.conv2d', 'TT_THROW', '{_OUT_OF_MEMORY}', '', '', 1);"
)


@pytest.mark.parametrize("rank, expected_ids", [("0", []), ("1", [2])])
def test_each_rank_reads_its_own_failures(client, make_report, rank, expected_ids):
    instance_id = make_report(_RANKED_FAILURE_REPORT, schema_sql=_RANKED_SCHEMA)

    response = _get(client, instance_id, _FAILURES, rank=rank)

    assert response.status_code == HTTPStatus.OK
    assert [entry["operation_id"] for entry in response.get_json()] == expected_ids


def test_a_failed_graph_past_the_guard_is_unprocessable(
    client, make_report, monkeypatch
):
    instance_id = make_report(_FAILED_REPORT, schema_sql=SCHEMA_V2_1)
    monkeypatch.setattr(
        "ttnn_visualizer.agent.bounds.MAX_CAPTURED_GRAPH_CHARS",
        len(_FAILED_GRAPH) - 1,
    )

    response = _get(client, instance_id, _FAILURES)

    assert response.status_code == 422
    assert "allocation failures" in response.get_data(as_text=True)


def test_only_failed_operations_graphs_are_read(client, make_report, monkeypatch):
    instance_id = make_report(_FAILED_REPORT, schema_sql=SCHEMA_V2_1)
    read_ids = []
    real_graphs = failures._graphs

    def _recording_graphs(queries, scope, reader, operation_ids=None):
        read_ids.append(operation_ids)
        return real_graphs(queries, scope, reader, operation_ids)

    monkeypatch.setattr(failures, "_graphs", _recording_graphs)

    assert _get(client, instance_id, _FAILURES).status_code == HTTPStatus.OK
    assert read_ids == [[2]]


def test_failed_graphs_are_read_in_batches(client, make_report, monkeypatch):
    graphs = {
        operation_id: json.dumps(
            [
                _node("function_start", f"ttnn::op{operation_id}"),
                _node("function_start", f"Op{operation_id}DeviceOperation"),
            ]
        )
        for operation_id in (1, 2, 3)
    }
    instance_id = make_report(
        "".join(
            f"INSERT INTO operations VALUES ({operation_id}, 'ttnn.op', 1.0);"
            f"INSERT INTO captured_graph VALUES ({operation_id}, '{graph}');"
            "INSERT INTO errors VALUES "
            f"({operation_id}, 'ttnn.op', 'TT_THROW', '{_OUT_OF_MEMORY}', '', '');"
            for operation_id, graph in graphs.items()
        ),
        schema_sql=SCHEMA_V2_1,
    )
    read_ids = []
    real_graphs = failures._graphs

    def _recording_graphs(queries, scope, reader, operation_ids=None):
        read_ids.append(operation_ids)
        return real_graphs(queries, scope, reader, operation_ids)

    monkeypatch.setattr(failures, "_graphs", _recording_graphs)
    monkeypatch.setattr(failures, "IDS_PER_READ", 1)

    response = _get(client, instance_id, _FAILURES)

    assert response.status_code == HTTPStatus.OK
    assert read_ids == [[1], [2], [3]]
    assert {
        entry["operation_id"]: entry["failed_device_operations"]
        for entry in response.get_json()
    } == {
        operation_id: [f"Op{operation_id}DeviceOperation"] for operation_id in (1, 2, 3)
    }


@pytest.mark.parametrize(
    "graph_row",
    ["INSERT INTO captured_graph VALUES (2, 'not json');", ""],
    ids=["unreadable", "missing"],
)
def test_a_failure_without_a_readable_graph_names_no_device_operation(
    client, make_report, graph_row
):
    instance_id = make_report(
        "INSERT INTO operations VALUES (2, 'ttnn.conv2d', 1.0);"
        + graph_row
        + "INSERT INTO errors VALUES "
        f"(2, 'ttnn.conv2d', 'TT_THROW', '{_OUT_OF_MEMORY}', '', '');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id, _FAILURES)

    assert response.status_code == HTTPStatus.OK
    [entry] = response.get_json()
    assert entry["failed_device_operations"] == []
