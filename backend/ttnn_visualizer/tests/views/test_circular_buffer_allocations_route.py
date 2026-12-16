# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
API tests for ``GET /api/circular-buffer-allocations``, which serves the Allocation
sizes tab the circular buffers it counts, so it need not download
``GET /api/operations``. #2460

That the port counts as `getCircularBufferAllocations` does is pinned by
``test_circular_buffer_allocations_parity.py``, and that the route answers as the app
did from the full list by ``test_agent_failure_adapter_parity.py``. These pin the
route's own edges: its shape, an empty report, an unreadable graph, each rank's graph,
the graph guard and the single streamed read. The rank refusals are shared with the
other report routes in ``test_report_failure_routes.py``.
"""

import json
from http import HTTPStatus
from typing import Dict, List

import pytest
from ttnn_visualizer.queries import DatabaseQueries
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2_1
from ttnn_visualizer.tests.views.test_operation_summaries import (
    _FULLY_RANKED_SCHEMA,
    _RANKED_SCHEMA,
)

_ROUTE = "/api/circular-buffer-allocations"


def _cb(address: int, size: int, **params: object) -> Dict:
    return {
        "node_type": "circular_buffer_allocate",
        "params": {"address": str(address), "size": str(size), **params},
    }


def _graph(nodes: List[Dict]) -> str:
    return json.dumps([{"node_type": "function_start", "id": 1}, *nodes])


# Operation 1 holds a counted buffer beside a globally allocated view; operation 2's
# buffer is recorded once per device of a mesh; operation 3 has no graph.
_REPORT = (
    "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
    "INSERT INTO operations VALUES (2, 'ttnn.matmul', 1.0);"
    "INSERT INTO operations VALUES (3, 'ttnn.relu', 1.0);"
    "INSERT INTO captured_graph VALUES (1, "
    f"'{_graph([_cb(1000, 4096), _cb(3000, 2048, globally_allocated=1)])}');"
    "INSERT INTO captured_graph VALUES (2, "
    f"'{_graph([_cb(2000, 512, device_id=0), _cb(2000, 512, device_id=1)])}');"
)


def _get(client, instance_id: str, **params: object):
    return client.get(_ROUTE, query_string={"instanceId": instance_id, **params})


def test_each_counted_circular_buffer_is_listed_by_operation(client, make_report):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == [
        {"operation_id": 1, "address": 1000, "size": 4096},
        {"operation_id": 2, "address": 2000, "size": 512},
    ]


def test_a_fractional_size_is_sent_as_it_reads(client, make_report):
    graph = _graph(
        [
            {
                "node_type": "circular_buffer_allocate",
                "params": {"address": 1000, "size": "1.5"},
            }
        ]
    )
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )

    assert _get(client, instance_id).get_json() == [
        {"operation_id": 1, "address": 1000, "size": 1.5}
    ]


@pytest.mark.parametrize(
    "size, expected",
    [("1e20", 1e20), (str(1 << 63), 1 << 63), ("-1e20", None)],
    ids=["past-64-bits", "within-64-bits", "negative"],
)
def test_a_whole_size_past_what_orjson_writes_as_an_int_is_sent_as_a_float(
    client, make_report, size, expected
):
    # int(1e20) is past orjson's 64-bit integers, so sending it whole failed the route.
    graph = _graph(
        [
            {
                "node_type": "circular_buffer_allocate",
                "params": {"address": 1000, "size": size},
            }
        ]
    )
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.OK
    assert [entry["size"] for entry in response.get_json()] == (
        [] if expected is None else [expected]
    )


def test_an_empty_report_has_nothing(client, make_report):
    instance_id = make_report(schema_sql=SCHEMA_V2_1)

    assert _get(client, instance_id).get_json() == []


_UNREADABLE_GRAPHS = {"malformed-json": "[{not json", "not-a-list": '{"nodes": []}'}


@pytest.mark.parametrize("graph", _UNREADABLE_GRAPHS.values(), ids=_UNREADABLE_GRAPHS)
def test_an_unreadable_graph_is_unprocessable(client, make_report, graph):
    # The app threw on one; counting none would undercount the histogram silently.
    instance_id = make_report(
        _REPORT
        + "INSERT INTO operations VALUES (4, 'ttnn.exp', 1.0);"
        + f"INSERT INTO captured_graph VALUES (4, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == 422
    assert "operation 4's captured graph is unreadable" in response.get_json()["error"]


@pytest.mark.parametrize("rank, expected_size", [("0", 4096), ("1", 512)])
def test_each_rank_reads_its_own_graph(client, make_report, rank, expected_size):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);"
        f"INSERT INTO captured_graph VALUES (1, '{_graph([_cb(1000, 4096)])}', 0);"
        f"INSERT INTO captured_graph VALUES (1, '{_graph([_cb(1000, 512)])}', 1);",
        schema_sql=_FULLY_RANKED_SCHEMA,
    )

    response = _get(client, instance_id, rank=rank)

    assert response.status_code == HTTPStatus.OK
    assert [entry["size"] for entry in response.get_json()] == [expected_size]


def test_a_rank_whose_graphs_are_unranked_reads_rank_0s(client, make_report):
    # `captured_graph` has no rank column here, so every rank shares its one graph.
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);"
        f"INSERT INTO captured_graph VALUES (1, '{_graph([_cb(1000, 4096)])}');",
        schema_sql=_RANKED_SCHEMA,
    )

    response = _get(client, instance_id, rank="1")

    assert response.status_code == HTTPStatus.OK
    assert [entry["size"] for entry in response.get_json()] == [4096]


def test_the_last_row_for_an_operation_is_its_graph(client, make_report):
    # As the full list keeps the last of rows repeating a key.
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, '{_graph([_cb(1000, 4096)])}');"
        f"INSERT INTO captured_graph VALUES (1, '{_graph([_cb(1000, 512)])}');",
        schema_sql=SCHEMA_V2_1,
    )

    assert [entry["size"] for entry in _get(client, instance_id).get_json()] == [512]


@pytest.mark.parametrize("graph", ["null", " null "])
def test_a_null_graph_counts_nothing(client, make_report, graph):
    # The app read `device_operations: null` through `nodes?.forEach`.
    instance_id = make_report(
        _REPORT
        + "INSERT INTO operations VALUES (4, 'ttnn.exp', 1.0);"
        + f"INSERT INTO captured_graph VALUES (4, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.OK
    assert [entry["operation_id"] for entry in response.get_json()] == [1, 2]


def test_a_graph_nested_past_the_stack_is_unprocessable(client, make_report):
    # orjson reads 1,024 levels; building the identity recursed once per level.
    graph = _graph([_cb(1000, 4096, core_range_set="NESTED")]).replace(
        '"NESTED"', "[" * 1000 + "]" * 1000
    )
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == 422
    assert "operation 1's captured graph is unreadable (nested too deeply" in (
        response.get_json()["error"]
    )


def test_a_graph_past_the_guard_is_unprocessable(client, make_report, monkeypatch):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    monkeypatch.setattr("ttnn_visualizer.agent.bounds.MAX_CAPTURED_GRAPH_BYTES", 1)

    response = _get(client, instance_id)

    assert response.status_code == 422
    assert "circular buffer allocations" in response.get_json()["error"]


def test_graphs_are_read_in_one_stream(client, make_report, monkeypatch):
    # One unindexed pass over `captured_graph`, not a query per batch of ids.
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    reads = []
    real_iter = DatabaseQueries.iter_device_operations

    def _recording_iter(self, filters=None):
        reads.append(filters)
        return real_iter(self, filters)

    monkeypatch.setattr(DatabaseQueries, "iter_device_operations", _recording_iter)
    monkeypatch.setattr(
        DatabaseQueries,
        "query_device_operations",
        lambda *_args, **_kwargs: pytest.fail("graphs read whole"),
    )

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.OK
    assert len(reads) == 1
    assert "operation_id" not in (reads[0] or {})
    assert [entry["operation_id"] for entry in response.get_json()] == [1, 2]


def test_nodes_that_are_not_objects_are_skipped(client, make_report):
    graph = json.dumps(
        [{"node_type": "function_start", "id": 1}, None, 5, _cb(1000, 4096)]
    )
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == [{"operation_id": 1, "address": 1000, "size": 4096}]
