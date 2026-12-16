# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
API tests for ``GET /api/operation-records``: every operation as ``GET /api/operations``
sends it, without its captured graph and stack trace text. #2460

The compatibility contract is the full list's: each record is its item with
``device_operations`` and ``stack_trace`` dropped and the summaries' ``call_site``
added. Rank scoping and the legacy-rank refusal are covered with the other routes in
``test_rank_query_param.py``.
"""

from http import HTTPStatus
from typing import Dict, List

import pytest
from ttnn_visualizer.queries import DatabaseQueries
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2_1
from ttnn_visualizer.tests.views.test_operation_summaries import (
    _FULLY_RANKED_REPORT,
    _FULLY_RANKED_SCHEMA,
    _GRAPH_2,
    _RANKED_REPORT,
    _RANKED_SCHEMA,
    _REPEATED_REPORT,
    _trace,
)

ROUTE = "/api/operation-records"

# Operation 2 reads operation 1's output and writes its own; operation 3 fails.
_REPORT = f"""
INSERT INTO operations VALUES (3, 'ttnn.matmul', 3.0);
INSERT INTO operations VALUES (1, 'ttnn.to_device', 1.0);
INSERT INTO operations VALUES (2, 'ttnn.add', 2.0);
INSERT INTO operation_arguments VALUES (2, 'memory_config', 'MemoryConfig(...)');
INSERT INTO operation_arguments VALUES (2, 'dtype', 'DataType.BFLOAT16');
INSERT INTO tensors VALUES (10, '[1, 32]', 'BFLOAT16', 'TILE', NULL, 0, 1024, 1);
INSERT INTO tensors VALUES (11, '[1, 32]', 'BFLOAT16', 'TILE', NULL, 0, 2048, 1);
INSERT INTO output_tensors VALUES (1, 0, 10);
INSERT INTO input_tensors VALUES (2, 0, 10);
INSERT INTO output_tensors VALUES (2, 0, 11);
INSERT INTO captured_graph VALUES (2, '{_GRAPH_2}');
INSERT INTO source_files VALUES (7, '/m/model.py', NULL);
INSERT INTO stack_traces VALUES (2, '{_trace("/m/model.py", 42)}', 7);
INSERT INTO errors VALUES (3, 'ttnn.matmul', 'RuntimeError', 'boom', 'trace', 't');
-- At operation 1's id but naming another operation: an orphan, not operation 1's (#2082).
INSERT INTO errors VALUES (1, 'ttnn.other', 'RuntimeError', 'orphan', 'trace', 't');
"""


def _get(client, instance_id, **query):
    return client.get(ROUTE, query_string={"instanceId": instance_id, **query})


def _records(client, instance_id, **query) -> Dict:
    response = _get(client, instance_id, **query)
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    return response.get_json()


def _full_list(client, instance_id, **query) -> List[Dict]:
    response = client.get(
        "/api/operations", query_string={"instanceId": instance_id, **query}
    )
    assert response.status_code == HTTPStatus.OK
    return response.get_json()


def _summaries(client, instance_id, **query) -> List[Dict]:
    response = client.get(
        "/api/operation-summaries", query_string={"instanceId": instance_id, **query}
    )
    assert response.status_code == HTTPStatus.OK
    return response.get_json()["operations"]


def _expected_from_full_list(operation: Dict, summary: Dict) -> Dict:
    record = {
        key: value
        for key, value in operation.items()
        if key not in ("device_operations", "stack_trace")
    }
    record["call_site"] = summary["call_site"]
    return record


@pytest.mark.parametrize(
    "schema,report,query",
    [
        (SCHEMA_V2_1, _REPORT, {}),
        (_RANKED_SCHEMA, _RANKED_REPORT, {}),
        (_RANKED_SCHEMA, _RANKED_REPORT, {"rank": "1"}),
        (SCHEMA_V2_1, _REPEATED_REPORT, {}),
        (_FULLY_RANKED_SCHEMA, _FULLY_RANKED_REPORT, {}),
        (_FULLY_RANKED_SCHEMA, _FULLY_RANKED_REPORT, {"rank": "1"}),
    ],
    ids=[
        "tensors-arguments-errors",
        "rank-0",
        "rank-1-falls-back-to-rank-0",
        "repeated-keys",
        "ranked-rows-rank-0",
        "ranked-rows-rank-1",
    ],
)
def test_each_record_is_the_full_list_item_without_graph_or_trace(
    client, make_report, schema, report, query
):
    instance_id = make_report(report, schema_sql=schema)

    full_list = _full_list(client, instance_id, **query)
    summaries = _summaries(client, instance_id, **query)
    records = _records(client, instance_id, **query)

    assert records == {
        "operations": [
            _expected_from_full_list(operation, summary)
            for operation, summary in zip(full_list, summaries, strict=True)
        ],
        "next_cursor": None,
        "has_more": False,
        "total_count": len(full_list),
    }


def test_it_sends_tensors_arguments_errors_and_call_site(client, make_report):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    operations = _records(client, instance_id)["operations"]

    assert [operation["id"] for operation in operations] == [1, 2, 3]
    to_device, add, matmul = operations
    assert "device_operations" not in add and "stack_trace" not in add
    assert add["call_site"] == {
        "file": "/m/model.py",
        "line": 42,
        "function": "forward",
    }
    assert add["stack_trace_source_file_id"] == 7
    assert add["duration"] == 2.0
    assert [argument["name"] for argument in add["arguments"]] == [
        "memory_config",
        "dtype",
    ]
    assert [tensor["id"] for tensor in add["inputs"]] == [10]
    assert [tensor["id"] for tensor in add["outputs"]] == [11]
    assert to_device["call_site"] is None
    assert to_device["error"] is None
    assert matmul["error"]["error_message"] == "boom"


def test_an_empty_report_sends_an_empty_page(client, make_report):
    instance_id = make_report("", schema_sql=SCHEMA_V2_1)

    assert _records(client, instance_id) == {
        "operations": [],
        "next_cursor": None,
        "has_more": False,
        "total_count": 0,
    }


def test_no_captured_graph_is_read(client, make_report, monkeypatch):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    def _refuse(*_args, **_kwargs):
        raise AssertionError("operation-records read a captured graph")

    monkeypatch.setattr(DatabaseQueries, "query_device_operations", _refuse)
    monkeypatch.setattr(DatabaseQueries, "iter_device_operations", _refuse)
    monkeypatch.setattr(DatabaseQueries, "query_captured_graph_size", _refuse)
    monkeypatch.setattr(DatabaseQueries, "query_captured_graph_extent", _refuse)

    assert _records(client, instance_id)["total_count"] == 3


def test_a_graph_that_is_not_json_is_not_refused(client, make_report):
    """The summaries refuse such a graph with 422; records never read it."""
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);\n"
        "INSERT INTO captured_graph VALUES (1, 'not json');",
        schema_sql=SCHEMA_V2_1,
    )

    [record] = _records(client, instance_id)["operations"]

    assert record["id"] == 1
