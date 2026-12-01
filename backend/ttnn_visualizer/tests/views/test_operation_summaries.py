# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
API tests for ``GET /api/operation-summaries``, what the app shell reads of every
operation without the graph and trace text of ``GET /api/operations``. #2460

The derivations themselves are held to the app's by ``test_operation_summaries_parity.py``.
These pin the route: which graph and trace each operation is summarised from, and that
it is the one ``/api/operations`` sends.
"""

import json
from http import HTTPStatus
from typing import Dict, List

import pytest
from ttnn_visualizer.decorators import ACTIVE_MEMORY_REPORT_HEADER
from ttnn_visualizer.operation_summaries import (
    call_site,
    device_operation_names,
    graph_nodes,
    linkable_device_operations,
)
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2, SCHEMA_V2_1

ROUTE = "/api/operation-summaries"


def _start(node_id: int, name: str, **params) -> Dict:
    return {
        "counter": node_id,
        "node_type": "function_start",
        "params": {"name": name, **params},
    }


def _end(node_id: int, name: str, **params) -> Dict:
    return {
        "counter": node_id,
        "node_type": "function_end",
        "params": {"name": name, **params},
    }


def _graph(*nodes: Dict) -> str:
    return json.dumps(list(nodes)).replace("'", "''")


def _trace(path: str, line: int) -> str:
    return f'  File "{path}", line {line}, in forward\n    x = ttnn.add(a, b)\n'


# Operation 2 runs a device operation inside a composite; operation 3's launch aborts.
_GRAPH_2 = _graph(
    _start(0, "ttnn::add"),
    _start(1, "BinaryDeviceOperation"),
    _end(2, "BinaryDeviceOperation"),
    _end(3, "ttnn::add"),
)
_GRAPH_3 = _graph(
    _start(0, "MatmulDeviceOperation"),
    _end(1, "MatmulDeviceOperation", aborted="true"),
)

_REPORT = f"""
INSERT INTO operations VALUES (3, 'ttnn.matmul', 1.0);
INSERT INTO operations VALUES (1, 'ttnn.to_device', 1.0);
INSERT INTO operations VALUES (2, 'ttnn.add', 1.0);
INSERT INTO captured_graph VALUES (2, '{_GRAPH_2}');
INSERT INTO captured_graph VALUES (3, '{_GRAPH_3}');
INSERT INTO source_files VALUES (7, '/m/model.py', NULL);
INSERT INTO stack_traces VALUES (2, '{_trace("/m/model.py", 42)}', 7);
INSERT INTO errors VALUES (3, 'ttnn.matmul', 'RuntimeError', 'boom', 'trace', 't');
"""


def _get(client, instance_id, **query):
    return client.get(ROUTE, query_string={"instanceId": instance_id, **query})


def _summaries(client, instance_id, **query) -> Dict:
    response = _get(client, instance_id, **query)
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    return response.get_json()


def _full_list(client, instance_id, **query) -> List[Dict]:
    response = client.get(
        "/api/operations", query_string={"instanceId": instance_id, **query}
    )
    assert response.status_code == HTTPStatus.OK
    return response.get_json()


def test_it_summarises_every_operation_in_id_order(client, make_report):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    assert _summaries(client, instance_id) == {
        "operations": [
            {
                "id": 1,
                "name": "ttnn.to_device",
                "rank": 0,
                "call_site": None,
                "stack_trace_source_file_id": None,
                "device_operation_names": [],
                "linkable_device_operations": {"starts": [], "ends": []},
                "has_error": False,
            },
            {
                "id": 2,
                "name": "ttnn.add",
                "rank": 0,
                "call_site": {"file": "/m/model.py", "line": 42},
                "stack_trace_source_file_id": 7,
                "device_operation_names": ["BinaryDeviceOperation"],
                "linkable_device_operations": {
                    "starts": [{"name": "BinaryDeviceOperation", "start_node_id": 1}],
                    "ends": [{"name": "BinaryDeviceOperation", "start_node_id": 1}],
                },
                "has_error": False,
            },
            {
                "id": 3,
                "name": "ttnn.matmul",
                "rank": 0,
                "call_site": None,
                "stack_trace_source_file_id": None,
                # Listed, so the operations filter finds the failed launch, but not
                # linkable: it never reached the device.
                "device_operation_names": ["MatmulDeviceOperation"],
                "linkable_device_operations": {"starts": [], "ends": []},
                "has_error": True,
            },
        ],
        "next_cursor": None,
        "has_more": False,
        "total_count": 3,
    }


def _expected_from_full_list(operation: Dict) -> Dict:
    nodes = graph_nodes(json.dumps(operation["device_operations"]))
    assert nodes is not None
    return {
        "id": operation["id"],
        "name": operation["name"],
        "rank": operation["rank"],
        "call_site": call_site(operation["stack_trace"]),
        "stack_trace_source_file_id": operation["stack_trace_source_file_id"],
        "device_operation_names": device_operation_names(nodes),
        "linkable_device_operations": linkable_device_operations(nodes),
        "has_error": operation["error"] is not None,
    }


# Rank 1's operation has its own graph and trace; rank 0's is read from tables that
# predate the rank column, so the full list falls back to the rank-0 rows for both.
_UNIQUE_OPERATION_ID = "CREATE TABLE operations (\n    operation_id int UNIQUE,"
assert _UNIQUE_OPERATION_ID in SCHEMA_V2_1
_RANKED_SCHEMA = SCHEMA_V2_1.replace(
    _UNIQUE_OPERATION_ID, "CREATE TABLE operations (\n    operation_id int,"
) + (
    """
ALTER TABLE operations ADD COLUMN rank int NOT NULL DEFAULT 0;
ALTER TABLE errors ADD COLUMN rank int NOT NULL DEFAULT 0;
"""
)
_RANKED_REPORT = f"""
INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);
INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);
INSERT INTO captured_graph VALUES (1, '{_GRAPH_2}');
INSERT INTO stack_traces VALUES (1, '{_trace("/m/model.py", 9)}', NULL);
"""
# Rows repeating a key: the full list keeps the last of each.
_REPEATED_REPORT = f"""
INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);
INSERT INTO captured_graph VALUES (1, '{_GRAPH_3}');
INSERT INTO captured_graph VALUES (1, '{_GRAPH_2}');
INSERT INTO stack_traces VALUES (1, '{_trace("/m/first.py", 1)}', NULL);
INSERT INTO stack_traces VALUES (1, '{_trace("/m/last.py", 2)}', NULL);
"""


@pytest.mark.parametrize(
    "schema, report, query",
    [
        (SCHEMA_V2_1, _REPORT, {}),
        (_RANKED_SCHEMA, _RANKED_REPORT, {}),
        (_RANKED_SCHEMA, _RANKED_REPORT, {"rank": "1"}),
        (SCHEMA_V2_1, _REPEATED_REPORT, {}),
    ],
    ids=["single-host", "rank-0", "rank-1-falls-back-to-rank-0", "repeated-rows"],
)
def test_each_summary_reads_the_graph_and_trace_the_full_list_sends(
    client, make_report, schema, report, query
):
    instance_id = make_report(report, schema_sql=schema)

    summaries = _summaries(client, instance_id, **query)["operations"]

    assert summaries == [
        _expected_from_full_list(operation)
        for operation in _full_list(client, instance_id, **query)
    ]
    assert summaries


def test_another_rank_reads_rank_zero_graph_and_trace_from_unranked_tables(
    client, make_report
):
    instance_id = make_report(_RANKED_REPORT, schema_sql=_RANKED_SCHEMA)

    [summary] = _summaries(client, instance_id, rank="1")["operations"]

    assert summary["rank"] == 1
    assert summary["call_site"] == {"file": "/m/model.py", "line": 9}
    assert summary["device_operation_names"] == ["BinaryDeviceOperation"]


def test_a_report_without_graph_or_trace_tables_summarises_neither(client, make_report):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);",
        schema_sql=SCHEMA_V2_1
        + "DROP TABLE captured_graph; DROP TABLE stack_traces; DROP TABLE errors;",
    )

    [summary] = _summaries(client, instance_id)["operations"]

    assert summary["call_site"] is None
    assert summary["stack_trace_source_file_id"] is None
    assert summary["device_operation_names"] == []
    assert summary["linkable_device_operations"] == {"starts": [], "ends": []}
    assert summary["has_error"] is False


def test_a_report_from_before_source_files_has_no_source_file_ids(client, make_report):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO stack_traces VALUES (1, '{_trace('/m/model.py', 3)}');",
        schema_sql=SCHEMA_V2,
    )

    [summary] = _summaries(client, instance_id)["operations"]

    assert summary["call_site"] == {"file": "/m/model.py", "line": 3}
    assert summary["stack_trace_source_file_id"] is None


@pytest.mark.parametrize("graph", ["", "{}", '"text"'])
def test_a_graph_that_is_empty_or_not_a_list_has_no_device_operations(
    client, make_report, graph
):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )

    [summary] = _summaries(client, instance_id)["operations"]

    assert summary["device_operation_names"] == []
    assert summary["linkable_device_operations"] == {"starts": [], "ends": []}


def test_a_graph_that_is_not_json_is_refused(client, make_report):
    """The full list splices the text in, so its body cannot be parsed either: the app
    reads that as an unavailable link, which an empty summary would turn into unlinked.
    """
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        "INSERT INTO captured_graph VALUES (1, '[{');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "Operation 1" in response.get_json()["error"]


def test_a_graph_no_operation_reads_is_not_refused(client, make_report):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        "INSERT INTO captured_graph VALUES (2, '[{');",
        schema_sql=SCHEMA_V2_1,
    )

    assert _summaries(client, instance_id)["total_count"] == 1


def test_an_empty_report_has_no_operations(client, make_report):
    instance_id = make_report(schema_sql=SCHEMA_V2_1)

    assert _summaries(client, instance_id) == {
        "operations": [],
        "next_cursor": None,
        "has_more": False,
        "total_count": 0,
    }


def test_it_names_the_report_it_answered_for(client, make_report):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    response = _get(client, instance_id)

    assert ACTIVE_MEMORY_REPORT_HEADER in response.headers


def test_it_needs_an_instance(client):
    assert client.get(ROUTE).status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.parametrize("rank", ["one", "-1", "99999999999999999999"])
def test_an_invalid_rank_is_refused(client, make_report, rank):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    assert _get(client, instance_id, rank=rank).status_code == HTTPStatus.BAD_REQUEST


def test_a_nonzero_rank_on_a_report_without_ranks_is_refused(client, make_report):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    response = _get(client, instance_id, rank="1")

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
