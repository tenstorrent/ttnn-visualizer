# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
API tests for ``GET /api/operation-summaries``, what the app shell needs of every
operation without the graph and trace text of ``GET /api/operations``. #2460

The derivations themselves are held to the app's by ``test_operation_summaries_parity.py``.
These pin the route: which graph and trace each operation is summarised from, and that
it is the one ``/api/operations`` sends.
"""

import json
from http import HTTPStatus
from typing import Dict, List

import pytest
from ttnn_visualizer import operation_summaries
from ttnn_visualizer.decorators import ACTIVE_MEMORY_REPORT_HEADER
from ttnn_visualizer.operation_summaries import (
    call_site,
    linkable_device_operations,
    summarise_graph,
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
-- At operation 1's id but naming another operation: an orphan, not operation 1's (#2082).
INSERT INTO errors VALUES (1, 'ttnn.other', 'RuntimeError', 'orphan', 'trace', 't');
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
                # No graph, so nothing for the operation graph to draw.
                "graph_device_operation_count": 0,
                "linkable_device_operations": {"starts": [], "ends": []},
                "has_error": False,
            },
            {
                "id": 2,
                "name": "ttnn.add",
                "rank": 0,
                "call_site": {"file": "/m/model.py", "line": 42, "function": "forward"},
                "stack_trace_source_file_id": 7,
                "device_operation_names": ["BinaryDeviceOperation"],
                "graph_device_operation_count": 1,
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
                "graph_device_operation_count": 1,
                "linkable_device_operations": {"starts": [], "ends": []},
                "has_error": True,
            },
        ],
        "next_cursor": None,
        "has_more": False,
        "total_count": 3,
    }


def _expected_from_full_list(operation: Dict) -> Dict:
    graph = summarise_graph(json.dumps(operation["device_operations"]))
    assert graph is not None
    return {
        "id": operation["id"],
        "name": operation["name"],
        "rank": operation["rank"],
        "call_site": call_site(operation["stack_trace"]),
        "stack_trace_source_file_id": operation["stack_trace_source_file_id"],
        **graph,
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
INSERT INTO errors VALUES (1, 'ttnn.add', 'RuntimeError', 'boom', 'trace', 't', 0);
"""
# Graphs and traces ranked too. Rank 1's own rows win over rank 0's, even a NULL trace.
_FULLY_RANKED_SCHEMA = _RANKED_SCHEMA + ("""
ALTER TABLE captured_graph ADD COLUMN rank int NOT NULL DEFAULT 0;
ALTER TABLE stack_traces ADD COLUMN rank int NOT NULL DEFAULT 0;
""")
_FULLY_RANKED_REPORT = f"""
INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);
INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);
INSERT INTO captured_graph VALUES (1, '{_GRAPH_2}', 0);
INSERT INTO captured_graph VALUES (1, '{_GRAPH_3}', 1);
INSERT INTO stack_traces VALUES (1, '{_trace("/m/model.py", 1)}', NULL, 0);
INSERT INTO stack_traces VALUES (1, NULL, NULL, 1);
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
        (_FULLY_RANKED_SCHEMA, _FULLY_RANKED_REPORT, {}),
        (_FULLY_RANKED_SCHEMA, _FULLY_RANKED_REPORT, {"rank": "1"}),
    ],
    ids=[
        "single-host",
        "rank-0",
        "rank-1-falls-back-to-rank-0",
        "repeated-rows",
        "ranked-rows-rank-0",
        "ranked-rows-rank-1",
    ],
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
    assert summary["call_site"] == {
        "file": "/m/model.py",
        "line": 9,
        "function": "forward",
    }
    assert summary["device_operation_names"] == ["BinaryDeviceOperation"]


def test_another_rank_reads_its_own_graph_and_trace(client, make_report):
    instance_id = make_report(_FULLY_RANKED_REPORT, schema_sql=_FULLY_RANKED_SCHEMA)

    [summary] = _summaries(client, instance_id, rank="1")["operations"]

    assert summary["call_site"] is None
    assert summary["device_operation_names"] == ["MatmulDeviceOperation"]
    assert summary["linkable_device_operations"] == {"starts": [], "ends": []}


def test_an_unreadable_graph_at_another_rank_is_not_refused(client, make_report):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);"
        "INSERT INTO captured_graph VALUES (1, '[{', 0);"
        f"INSERT INTO captured_graph VALUES (1, '{_GRAPH_2}', 1);",
        schema_sql=_FULLY_RANKED_SCHEMA,
    )

    [summary] = _summaries(client, instance_id, rank="1")["operations"]

    assert summary["device_operation_names"] == ["BinaryDeviceOperation"]


def test_ranked_tables_are_read_at_the_requested_rank_only(client, make_report):
    """A table with a rank column has every rank's rows, so rank 0's are not rank 1's:
    an operation without rows of its own has no graph, trace or error."""
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);"
        f"INSERT INTO captured_graph VALUES (1, '{_GRAPH_2}', 0);"
        f"INSERT INTO stack_traces VALUES (1, '{_trace('/m/model.py', 1)}', NULL, 0);"
        "INSERT INTO errors VALUES (1, 'ttnn.add', 'RuntimeError', 'boom', 'trace',"
        " 't', 0);",
        schema_sql=_FULLY_RANKED_SCHEMA,
    )

    [summary] = _summaries(client, instance_id, rank="1")["operations"]

    assert summary["call_site"] is None
    assert summary["device_operation_names"] == []
    assert summary["has_error"] is False


@pytest.mark.parametrize(
    "line",
    ["0", str(2**31), "9" * 5_000],
    ids=["zero", "past-2-to-the-31", "past-python-int-string-limit"],
)
def test_a_call_site_on_a_line_no_file_has_is_none(client, make_report, line):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f'INSERT INTO stack_traces VALUES (1, \'  File "/m/model.py", line {line},'
        " in f', NULL);",
        schema_sql=SCHEMA_V2_1,
    )

    [summary] = _summaries(client, instance_id)["operations"]

    assert summary["call_site"] is None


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

    assert summary["call_site"] == {
        "file": "/m/model.py",
        "line": 3,
        "function": "forward",
    }
    assert summary["stack_trace_source_file_id"] is None


@pytest.mark.parametrize("graph", ["", "{}", '"text"', "null", '[1, "x"]'])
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


def test_a_graph_held_as_a_blob_is_read_as_its_text(client, make_report):
    blob = _GRAPH_2.replace("''", "'").encode("utf-8").hex()
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, X'{blob}');",
        schema_sql=SCHEMA_V2_1,
    )

    [summary] = _summaries(client, instance_id)["operations"]

    assert summary["device_operation_names"] == ["BinaryDeviceOperation"]


@pytest.mark.parametrize(
    "graph",
    [
        pytest.param("X'ff'", id="blob-not-utf-8"),
        pytest.param("'" + "[" * 100_000 + "]" * 100_000 + "'", id="nested-too-deep"),
        # `JSON.parse` refuses these, so the full list's body could not be read.
        pytest.param("'[{\"id\": NaN}]'", id="nan"),
        pytest.param("'[{\"id\": Infinity}]'", id="infinity"),
    ],
)
def test_a_graph_that_cannot_be_read_as_json_text_is_refused(
    client, make_report, graph
):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, {graph});",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "Operation 1" in response.get_json()["error"]


def test_a_graph_over_the_length_cap_is_refused_unparsed(
    client, make_report, monkeypatch
):
    """Hosted reports are uploaded: one graph's text must not become unbounded objects."""
    monkeypatch.setattr(operation_summaries, "MAX_GRAPH_LENGTH", len(_GRAPH_2) - 1)
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, '{_GRAPH_2}');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "Operation 1" in response.get_json()["error"]


class _CountedName(str):
    """A name that counts how often it is compared."""

    comparisons = 0

    def __eq__(self, other):
        _CountedName.comparisons += 1
        return str.__eq__(self, other)

    def __ne__(self, other):
        _CountedName.comparisons += 1
        return str.__ne__(self, other)

    __hash__ = str.__hash__


def test_scopes_of_different_names_pair_in_linear_time(monkeypatch):
    """An end once walked past every open start of another name, so a crafted graph of
    N starts then N ends took N² comparisons: minutes at the length cap."""
    monkeypatch.setattr(_CountedName, "comparisons", 0)
    count = 2_000
    start_name, end_name = _CountedName("BinaryDeviceOperation"), _CountedName("B")
    nodes = [
        {"id": index, "node_type": "function_start", "params": {"name": start_name}}
        for index in range(count)
    ] + [
        {"id": count + index, "node_type": "function_end", "params": {"name": end_name}}
        for index in range(count)
    ]

    assert linkable_device_operations(nodes) == {"starts": [], "ends": []}
    assert _CountedName.comparisons < 10 * count


@pytest.mark.parametrize(
    "node_id, status, start_node_id",
    [
        # Read as a float, as `JSON.parse` reads it.
        pytest.param("18446744073709551616", HTTPStatus.OK, 2.0**64, id="past-64-bits"),
        pytest.param(
            "1" + "0" * 400, HTTPStatus.UNPROCESSABLE_ENTITY, None, id="past-a-double"
        ),
        pytest.param("[" * 300 + "]" * 300, HTTPStatus.OK, None, id="nested"),
    ],
)
def test_a_start_node_id_that_cannot_be_written_back_is_not_a_500(
    client, make_report, node_id, status, start_node_id
):
    """Real ids are small integers. One orjson cannot read is refused; one it reads but
    cannot write back is sent as no id."""
    graph = (
        f'[{{"id": {node_id}, "node_type": "function_start",'
        ' "params": {"name": "BinaryDeviceOperation"}},'
        ' {"id": 1, "node_type": "function_end",'
        ' "params": {"name": "BinaryDeviceOperation"}}]'
    )
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES (1, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == status
    if status == HTTPStatus.OK:
        [summary] = response.get_json()["operations"]
        [start] = summary["linkable_device_operations"]["starts"]
        assert start["start_node_id"] == start_node_id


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
