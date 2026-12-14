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
route's own edges: its shape, an empty report, an unreadable graph, the rank, the graph
guard and the batched read.
"""

import json
from http import HTTPStatus
from typing import Dict, List

import pytest
from ttnn_visualizer.agent import failures
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2_1
from ttnn_visualizer.tests.views.test_operation_summaries import (
    _FULLY_RANKED_SCHEMA,
    _RANKED_REPORT,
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


@pytest.mark.parametrize("rank", ["abc", "-1"])
def test_an_invalid_rank_is_refused(client, make_report, rank):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    assert _get(client, instance_id, rank=rank).status_code == 400


def test_a_nonzero_rank_on_a_report_without_ranks_is_unprocessable(client, make_report):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    assert _get(client, instance_id, rank="1").status_code == 422


def test_a_rank_the_report_does_not_hold_is_refused(client, make_report):
    instance_id = make_report(_RANKED_REPORT, schema_sql=_RANKED_SCHEMA)

    response = _get(client, instance_id, rank="5")

    assert response.status_code == 400
    assert "no rank 5" in response.get_json()["error"]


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


def test_a_graph_past_the_guard_is_unprocessable(client, make_report, monkeypatch):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    monkeypatch.setattr("ttnn_visualizer.agent.bounds.MAX_CAPTURED_GRAPH_CHARS", 1)

    response = _get(client, instance_id)

    assert response.status_code == 422
    assert "circular buffer allocations" in response.get_json()["error"]


def test_graphs_are_read_in_batches(client, make_report, monkeypatch):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    read_ids = []
    real_graphs = failures._graphs

    def _recording_graphs(queries, scope, reader, operation_ids=None):
        read_ids.append(operation_ids)
        return real_graphs(queries, scope, reader, operation_ids)

    monkeypatch.setattr(failures, "_graphs", _recording_graphs)
    monkeypatch.setattr(failures, "IDS_PER_READ", 2)

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.OK
    assert read_ids == [[1, 2], [3]]
    assert [entry["operation_id"] for entry in response.get_json()] == [1, 2]
