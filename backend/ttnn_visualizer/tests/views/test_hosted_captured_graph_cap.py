# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
Under ``SERVER_MODE``, a read of more captured graph than the hosted app takes is
refused with a 413 before any graph is read, as is a memory report upload holding one.
Local installs read and upload such a report as before, measured only by the agent's
own bound where a read had it.

The caps are pinned as literals once; every other test patches them down to the
report's own sizes, so the reports stay small.
"""

import json
import re
import sqlite3
from http import HTTPStatus
from io import BytesIO
from itertools import count
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
from ttnn_visualizer import queries, views
from ttnn_visualizer.agent import bounds
from ttnn_visualizer.exceptions import ReportDatabaseRefused
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.queries import DatabaseQueries, LocalQueryRunner
from ttnn_visualizer.read_only_sqlite import read_only_connection
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2_1
from ttnn_visualizer.tests.test_agent_failures import _OUT_OF_MEMORY
from ttnn_visualizer.tests.views.test_operation_summaries import (
    _FULLY_RANKED_SCHEMA,
    _RANKED_SCHEMA,
)
from ttnn_visualizer.utils import PROFILER_UPLOADS_SESSION_KEY


def _device() -> str:
    # The replay reads `worker_l1_size` and `l1_num_banks`; the rest are unread.
    columns = [0, 0, 0, 0, 0, 1499136, 64] + [0] * 11
    return f"INSERT INTO devices VALUES ({', '.join(map(str, columns))});"


def _graph(circular_buffer_count: int) -> str:
    return json.dumps(
        [
            {
                "node_type": "circular_buffer_allocate",
                "params": {"address": str(1000 + index), "size": "64"},
            }
            for index in range(circular_buffer_count)
        ]
    )


_SMALL_GRAPH = _graph(1)
_LARGE_GRAPH = _graph(4)
_TOTAL = len(_SMALL_GRAPH) + len(_LARGE_GRAPH)

_OPERATIONS = (
    _device()
    + "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
    + "INSERT INTO operations VALUES (2, 'ttnn.matmul', 1.0);"
    + "INSERT INTO errors VALUES "
    + f"(2, 'ttnn.matmul', 'TT_THROW', '{_OUT_OF_MEMORY}', '', '');"
)
# Operation 2 holds the larger graph, so its detail reads it, and its allocation
# failure has the failures read it too.
_REPORT = (
    _OPERATIONS
    + f"INSERT INTO captured_graph VALUES (1, '{_SMALL_GRAPH}');"
    + f"INSERT INTO captured_graph VALUES (2, '{_LARGE_GRAPH}');"
)

# Each route that reads whole captured graphs, with the total, the largest graph and
# the rows its read holds: the report's for the report-wide reads, operation 2's for
# its detail.
_ROUTES: Dict[str, Tuple[str, int, int, int]] = {
    "operations": ("/api/operations", _TOTAL, len(_LARGE_GRAPH), 2),
    "operation-detail": (
        "/api/operations/2",
        len(_LARGE_GRAPH),
        len(_LARGE_GRAPH),
        1,
    ),
    "operation-summaries": (
        "/api/operation-summaries",
        _TOTAL,
        len(_LARGE_GRAPH),
        2,
    ),
    "allocation-failures": (
        "/api/allocation-failures",
        _TOTAL,
        len(_LARGE_GRAPH),
        2,
    ),
    "circular-buffer-allocations": (
        "/api/circular-buffer-allocations",
        _TOTAL,
        len(_LARGE_GRAPH),
        2,
    ),
    "l1-peak": ("/api/l1-peak", _TOTAL, len(_LARGE_GRAPH), 2),
}
_ROUTE_PARAMS = pytest.mark.parametrize(
    "route, total, largest, rows", _ROUTES.values(), ids=_ROUTES.keys()
)
_EACH_ROUTE = pytest.mark.parametrize(
    "route", [route for route, *_ in _ROUTES.values()], ids=_ROUTES.keys()
)

_GRAPH_TABLE = (
    "CREATE TABLE captured_graph (\n    operation_id int,\n    captured_graph text\n);"
)


def _with_graph_table(definition: str) -> str:
    assert _GRAPH_TABLE in SCHEMA_V2_1
    return SCHEMA_V2_1.replace(_GRAPH_TABLE, definition)


def _total_refusal(cap: int) -> str:
    return (
        f"The memory report holds more than {cap:,} bytes of captured graph, the most "
        "this server opens. Open it in a local install of TT-NN Visualizer instead."
    )


def _rows_refusal(cap: int) -> str:
    return (
        f"The memory report holds more than {cap:,} captured graph rows, the most "
        "this server opens. Open it in a local install of TT-NN Visualizer instead."
    )


def _graph_refusal(cap: int) -> str:
    return (
        f"One of the memory report's captured graphs holds more than {cap:,} bytes, "
        "the most this server opens. Open the memory report in a local install of "
        "TT-NN Visualizer instead."
    )


def _cap(
    monkeypatch, total: int = 1 << 30, largest: int = 1 << 30, rows: int = 1 << 30
) -> None:
    monkeypatch.setattr(views, "MAX_HOSTED_CAPTURED_GRAPH_BYTES", total)
    monkeypatch.setattr(views, "MAX_GRAPH_LENGTH", largest)
    monkeypatch.setattr(views, "MAX_HOSTED_CAPTURED_GRAPH_ROWS", rows)


def _get(client, route: str, instance_id: str, **params: object):
    return client.get(route, query_string={"instanceId": instance_id, **params})


def _refuse(monkeypatch, *methods: str) -> None:
    def _called(*_args, **_kwargs):
        raise AssertionError("refused before this was called")

    for method in methods:
        monkeypatch.setattr(DatabaseQueries, method, _called)


def _refuse_graph_reads(monkeypatch) -> None:
    _refuse(monkeypatch, "query_device_operations", "iter_device_operations")


def test_the_hosted_caps_are_pinned():
    # Sized from real captures: 55.6 MB of graph in the largest report, about 420 KB
    # in its largest graph, and 9,940 graphs in the one with the most. A change to any
    # is a decision, not a refactor.
    assert views.MAX_HOSTED_CAPTURED_GRAPH_BYTES == 134_217_728
    assert views.MAX_GRAPH_LENGTH == 16_777_216
    assert views.MAX_HOSTED_CAPTURED_GRAPH_ROWS == 65_536


@_ROUTE_PARAMS
def test_a_read_past_the_hosted_total_is_refused_before_any_graph_is_read(
    app, client, make_report, monkeypatch, route, total, largest, rows
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, total - 1)
    _refuse_graph_reads(monkeypatch)

    response = _get(client, route, instance_id)

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _total_refusal(total - 1)


@_ROUTE_PARAMS
def test_a_graph_past_the_hosted_bound_is_refused_before_any_graph_is_read(
    app, client, make_report, monkeypatch, route, total, largest, rows
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, total, largest - 1)
    _refuse_graph_reads(monkeypatch)

    response = _get(client, route, instance_id)

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _graph_refusal(largest - 1)


@_ROUTE_PARAMS
def test_a_read_at_the_hosted_caps_is_answered(
    app, client, make_report, monkeypatch, route, total, largest, rows
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, total, largest, rows)

    assert _get(client, route, instance_id).status_code == HTTPStatus.OK


@_ROUTE_PARAMS
def test_a_read_past_the_hosted_rows_is_refused_before_any_graph_is_read(
    app, client, make_report, monkeypatch, route, total, largest, rows
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, total, largest, rows - 1)
    _refuse_graph_reads(monkeypatch)

    response = _get(client, route, instance_id)

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _rows_refusal(rows - 1)


# Rows that hold no graph pass the byte bounds, yet a read holds each of them. #2725
_NULL_GRAPH_ROWS = (
    _OPERATIONS + "INSERT INTO captured_graph VALUES (2, NULL), (2, NULL), (2, NULL);"
)


@_EACH_ROUTE
def test_null_graph_rows_are_refused_on_each_route(
    app, client, make_report, monkeypatch, route
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_NULL_GRAPH_ROWS, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, rows=2)
    _refuse_graph_reads(monkeypatch)

    response = _get(client, route, instance_id)

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _rows_refusal(2)


def test_null_graph_rows_measure_no_bytes_but_their_rows(measured, graph_bytes):
    assert measured(_NULL_GRAPH_ROWS).query_captured_graph_extent() == (0, 0, 3)


def test_past_the_rows_and_the_largest_graph_the_rows_are_named(
    app, client, make_report, monkeypatch
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, _TOTAL, 1, 1)

    response = _get(client, "/api/operations", instance_id)

    assert response.get_json()["error"] == _rows_refusal(1)


@_EACH_ROUTE
def test_a_local_read_past_the_hosted_caps_is_answered(
    app, client, make_report, monkeypatch, route
):
    app.config["SERVER_MODE"] = False
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1, 1)

    assert _get(client, route, instance_id).status_code == HTTPStatus.OK


# The routes the agent's own 1 GiB bound doesn't guard, which read locally unmeasured.
_UNBOUNDED_LOCALLY = ["operations", "operation-detail", "operation-summaries"]


@pytest.mark.parametrize(
    "route", [_ROUTES[name][0] for name in _UNBOUNDED_LOCALLY], ids=_UNBOUNDED_LOCALLY
)
def test_a_local_read_the_agent_does_not_bound_is_not_measured(
    app, client, make_report, monkeypatch, route
):
    app.config["SERVER_MODE"] = False
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _refuse(monkeypatch, "query_captured_graph_extent")

    assert _get(client, route, instance_id).status_code == HTTPStatus.OK


def test_a_graph_behind_a_nul_is_measured_whole(
    app, client, make_report, monkeypatch, graph_bytes
):
    # SQLite counts a text's characters only up to its first NUL; the read takes it all.
    app.config["SERVER_MODE"] = True
    instance_id = make_report(
        _OPERATIONS
        + "INSERT INTO captured_graph VALUES (1, char(0) || printf('%.*c', 5000, 'x'));",
        schema_sql=SCHEMA_V2_1,
    )
    _cap(monkeypatch, 5000)

    response = _get(client, "/api/operations", instance_id)

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _total_refusal(5000)


@pytest.fixture
def generated_graph_report(make_report, app):
    """A report whose `captured_graph` column is generated by a function the app does
    not have, so evaluating it fails where a read, which takes it as empty, does not."""
    instance_id = make_report(
        _OPERATIONS, schema_sql=_with_graph_table("CREATE TABLE _unused (x int);")
    )
    connection = sqlite3.connect(_stored_instance(app, instance_id).profiler_path)
    connection.create_function(
        "graph_text", 0, lambda: _LARGE_GRAPH, deterministic=True
    )
    connection.executescript(
        "CREATE TABLE captured_graph (operation_id int, captured_graph text "
        "GENERATED ALWAYS AS (graph_text()) VIRTUAL);"
        "INSERT INTO captured_graph (operation_id) VALUES (1), (2);"
    )
    connection.commit()
    connection.close()
    return instance_id


@_EACH_ROUTE
@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "hosted"])
def test_a_generated_graph_column_is_refused_unevaluated(
    app, client, generated_graph_report, monkeypatch, route, server_mode
):
    """Refused before any read, so its expression, which would fail, never runs; and
    in every mode, as any generated column is (`read_only_connection`)."""
    app.config["SERVER_MODE"] = server_mode
    _cap(monkeypatch, 1, 1, 1)

    response = _get(client, route, generated_graph_report)

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.get_json()["error"] == ReportDatabaseRefused.DEFAULT_MESSAGE


@_EACH_ROUTE
@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "hosted"])
def test_a_graph_table_without_its_column_is_read_as_empty(
    app, client, make_report, route, server_mode
):
    app.config["SERVER_MODE"] = server_mode
    instance_id = make_report(
        _OPERATIONS + "INSERT INTO captured_graph VALUES (1), (2);",
        schema_sql=_with_graph_table("CREATE TABLE captured_graph (operation_id int);"),
    )

    assert _get(client, route, instance_id).status_code == HTTPStatus.OK


def test_rows_of_a_graph_table_without_its_column_are_counted(
    app, client, make_report, monkeypatch
):
    # The reads take such a table row by row, each graph as empty.
    app.config["SERVER_MODE"] = True
    instance_id = make_report(
        _OPERATIONS + "INSERT INTO captured_graph VALUES (1), (2);",
        schema_sql=_with_graph_table("CREATE TABLE captured_graph (operation_id int);"),
    )
    _cap(monkeypatch, rows=1)
    _refuse_graph_reads(monkeypatch)

    response = _get(client, "/api/operations", instance_id)

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _rows_refusal(1)


# Rank 1's graph is the larger, so a cap that holds rank 0's whole graph refuses it.
_RANKED_REPORT = (
    _device()
    + "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
    + "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);"
    + f"INSERT INTO captured_graph VALUES (1, '{_SMALL_GRAPH}', 0);"
    + f"INSERT INTO captured_graph VALUES (1, '{_LARGE_GRAPH}', 1);"
)


@pytest.mark.parametrize(
    "route",
    [route.replace("/2", "/1") for route, *_ in _ROUTES.values()],
    ids=_ROUTES.keys(),
)
def test_each_read_is_measured_at_its_own_rank(
    app, client, make_report, monkeypatch, route
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_RANKED_REPORT, schema_sql=_FULLY_RANKED_SCHEMA)
    _cap(monkeypatch, len(_SMALL_GRAPH))

    assert _get(client, route, instance_id, rank="0").status_code == HTTPStatus.OK
    assert (
        _get(client, route, instance_id, rank="1").status_code
        == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    )


def test_an_operation_detail_measures_only_its_own_graph(
    app, client, make_report, monkeypatch
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, len(_SMALL_GRAPH))

    assert _get(client, "/api/operations/1", instance_id).status_code == HTTPStatus.OK
    assert (
        _get(client, "/api/operations/2", instance_id).status_code
        == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    )


def test_an_operation_not_in_the_report_is_not_found_before_it_is_measured(
    app, client, make_report, monkeypatch
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1, 1)

    response = _get(client, "/api/operations/999", instance_id)

    assert response.status_code == HTTPStatus.NOT_FOUND


def test_past_every_bound_the_total_is_named(app, client, make_report, monkeypatch):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1, 1)

    response = _get(client, "/api/operations", instance_id)

    assert response.get_json()["error"] == _total_refusal(1)


# Fetches PyPI's release feed; it reads no report.
_UNSWEPT_ROUTES = {"/api/latest-version"}


def test_no_other_hosted_route_reads_a_captured_graph(
    app, client, make_report, monkeypatch
):
    """Every GET route under /api, past every bound, with each graph read recorded: the
    routes answering 413 are exactly `_ROUTES`, and none reads a graph. A route reading
    `captured_graph` through its own SQL, rather than `query_device_operations` or
    `iter_device_operations`, is not caught here."""
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1, 1)
    reads: List[str] = []

    def _query(*_args, **_kwargs):
        reads.append("query_device_operations")
        return []

    def _iter(*_args, **_kwargs):
        reads.append("iter_device_operations")
        return iter(())

    monkeypatch.setattr(DatabaseQueries, "query_device_operations", _query)
    monkeypatch.setattr(DatabaseQueries, "iter_device_operations", _iter)

    refused, read = set(), set()
    for rule in app.url_map.iter_rules():
        path = rule.rule
        if not path.startswith("/api/") or path in _UNSWEPT_ROUTES:
            continue
        if "GET" not in (rule.methods or set()):
            continue
        reads.clear()
        response = _get(client, re.sub(r"<[^>]*>", "2", path), instance_id)
        if reads:
            read.add(path)
        if response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
            refused.add(path)

    assert read == set()
    assert refused == {
        route.replace("/2", "/<operation_id>") for route, *_ in _ROUTES.values()
    }


def _count_measures(monkeypatch) -> List[List[Any]]:
    """The parameters of each captured-graph measure that reaches SQLite."""
    measures: List[List[Any]] = []
    execute_query = LocalQueryRunner.execute_query

    def _counting(self, query, params=None):
        if "FROM captured_graph NOT INDEXED" in query and "SUM(" in query:
            measures.append(list(params or []))
        return execute_query(self, query, params)

    monkeypatch.setattr(LocalQueryRunner, "execute_query", _counting)
    return measures


@pytest.mark.parametrize("route", ["/api/circular-buffer-allocations", "/api/l1-peak"])
def test_a_hosted_agent_route_measures_its_graphs_once(
    app, client, make_report, monkeypatch, route
):
    # The guard and the agent's own bound read the same filters, so one pass serves both.
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    measures = _count_measures(monkeypatch)

    assert _get(client, route, instance_id).status_code == HTTPStatus.OK
    assert len(measures) == 1


@pytest.mark.parametrize(
    "caps, status",
    [
        ((1 << 30, 1 << 30), HTTPStatus.OK),
        ((1, 1), HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
    ],
    ids=["answer", "refusal"],
)
def test_a_kept_l1_peak_answer_is_not_measured_again(
    app, client, make_report, monkeypatch, caps, status
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, *caps)
    first = _get(client, "/api/l1-peak", instance_id)
    _refuse(monkeypatch, "query_captured_graph_extent")

    second = _get(client, "/api/l1-peak", instance_id)

    assert first.status_code == second.status_code == status
    assert second.get_json() == first.get_json()


_JOURNAL_MODES = {"default-mode": "", "wal-mode": "PRAGMA journal_mode=WAL;"}


@pytest.fixture
def report_bytes(tmp_path):
    """The bytes of a memory report database built from `inserts` and `schema`."""
    numbers = count()

    def _build(inserts: str, schema: str = SCHEMA_V2_1, mode: str = "") -> bytes:
        path = tmp_path / f"report-{next(numbers)}.sqlite"
        connection = sqlite3.connect(path)
        connection.executescript(mode + schema + inserts)
        connection.commit()
        connection.close()
        return path.read_bytes()

    return _build


def _upload(client, instance_id: str, database: bytes, **others: bytes):
    parts = [(BytesIO(database), "report/db.sqlite")]
    parts.extend((BytesIO(body), f"report/{name}") for name, body in others.items())
    return client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": instance_id},
        data={"files": parts},
        content_type="multipart/form-data",
    )


def _profiler_root(app) -> Path:
    return (
        Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config["PROFILER_DIRECTORY_NAME"]
    )


def _stored_instance(app, instance_id: str) -> InstanceTable:
    with app.app_context():
        return InstanceTable.query.filter_by(instance_id=instance_id).first()


def _assert_discarded(app, client, instance_id: str) -> None:
    assert not any(_profiler_root(app).iterdir())
    assert _stored_instance(app, instance_id).profiler_path is None
    with client.session_transaction() as flask_session:
        assert not flask_session.get(PROFILER_UPLOADS_SESSION_KEY)


@pytest.mark.parametrize("mode", _JOURNAL_MODES.values(), ids=_JOURNAL_MODES.keys())
@pytest.mark.parametrize(
    "caps, refusal",
    [
        ((_TOTAL - 1, 1 << 30), _total_refusal(_TOTAL - 1)),
        ((_TOTAL, len(_LARGE_GRAPH) - 1), _graph_refusal(len(_LARGE_GRAPH) - 1)),
        ((_TOTAL, 1 << 30, 1), _rows_refusal(1)),
        ((_TOTAL - 1, 1 << 30, 1), _total_refusal(_TOTAL - 1)),
    ],
    ids=["total", "largest-graph", "rows", "total-before-rows"],
)
def test_a_hosted_upload_past_the_caps_is_refused_and_discarded(
    app, client, monkeypatch, report_bytes, caps, refusal, mode
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, *caps)

    response = _upload(client, "mine", report_bytes(_REPORT, mode=mode))

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == refusal
    _assert_discarded(app, client, "mine")


def test_a_refused_upload_is_discarded_whole(app, client, monkeypatch, report_bytes):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, _TOTAL - 1)

    response = _upload(
        client,
        "mine",
        report_bytes(_REPORT),
        **{"config.json": b"{}", "nested/notes.txt": b"notes"},
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    _assert_discarded(app, client, "mine")


@pytest.mark.parametrize("mode", _JOURNAL_MODES.values(), ids=_JOURNAL_MODES.keys())
def test_a_hosted_upload_at_the_caps_is_saved_as_it_was(
    app, client, monkeypatch, report_bytes, mode
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, _TOTAL, len(_LARGE_GRAPH), 2)
    database = report_bytes(_REPORT, mode=mode)

    response = _upload(client, "mine", database)

    assert response.status_code == HTTPStatus.OK
    folder = _profiler_root(app) / response.get_json()["path"]
    assert Path(_stored_instance(app, "mine").profiler_path) == folder / "db.sqlite"
    assert [path.name for path in folder.iterdir()] == ["db.sqlite"]
    assert (folder / "db.sqlite").read_bytes() == database


@pytest.mark.parametrize(
    "cap, status",
    [
        (len(_LARGE_GRAPH), HTTPStatus.OK),
        (len(_LARGE_GRAPH) - 1, HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
    ],
    ids=["each-rank-fits", "a-rank-is-past"],
)
def test_a_hosted_upload_is_measured_by_its_largest_rank(
    app, client, monkeypatch, report_bytes, cap, status
):
    # A read holds one rank, so ranks that each fit are saved, whatever their sum.
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, cap)

    response = _upload(
        client, "mine", report_bytes(_RANKED_REPORT, schema=_FULLY_RANKED_SCHEMA)
    )

    assert response.status_code == status


@pytest.mark.parametrize("mode", _JOURNAL_MODES.values(), ids=_JOURNAL_MODES.keys())
def test_a_hosted_upload_of_null_graph_rows_is_refused_and_discarded(
    app, client, monkeypatch, report_bytes, mode
):
    # The issue's own report: rows that hold no graph pass the byte bounds. #2725
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, rows=2)

    response = _upload(client, "mine", report_bytes(_NULL_GRAPH_ROWS, mode=mode))

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _rows_refusal(2)
    _assert_discarded(app, client, "mine")


# Rank 0 holds the graph; rank 1 holds the most rows, none with a graph.
_ROWS_APART_FROM_BYTES = (
    "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
    "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);"
    "INSERT INTO captured_graph VALUES (1, printf('%.*c', 150, 'x'), 0);"
    "INSERT INTO captured_graph VALUES (1, NULL, 1), (2, NULL, 1), (3, NULL, 1);"
)


@pytest.mark.parametrize("mode", _JOURNAL_MODES.values(), ids=_JOURNAL_MODES.keys())
@pytest.mark.parametrize(
    "rows, status",
    [(3, HTTPStatus.OK), (2, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)],
    ids=["each-rank-fits", "a-rank-is-past"],
)
def test_a_hosted_upload_is_measured_by_its_rank_with_the_most_rows(
    app, client, monkeypatch, report_bytes, mode, rows, status
):
    # Rank 0 holds the most graph, so measuring that rank alone would save this.
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, 150, 150, rows)

    response = _upload(
        client,
        "mine",
        report_bytes(_ROWS_APART_FROM_BYTES, schema=_FULLY_RANKED_SCHEMA, mode=mode),
    )

    assert response.status_code == status
    if status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
        assert response.get_json()["error"] == _rows_refusal(rows)
        _assert_discarded(app, client, "mine")


def test_a_hosted_upload_is_opened_read_only(app, client, monkeypatch, report_bytes):
    app.config["SERVER_MODE"] = True
    opened = []

    def _recording(db_file, **kwargs):
        opened.append((db_file, kwargs))
        return read_only_connection(db_file, **kwargs)

    monkeypatch.setattr(views, "read_only_connection", _recording)

    response = _upload(client, "mine", report_bytes(_REPORT))

    assert response.status_code == HTTPStatus.OK
    saved = Path(_stored_instance(app, "mine").profiler_path)
    # Once to check its pages, once to measure its graphs.
    assert opened == [(saved, {"immutable": True, "check_same_thread": False})]


def _wal_database(tmp_path) -> Path:
    path = tmp_path / "wal.sqlite"
    writer = sqlite3.connect(path)
    writer.executescript("PRAGMA journal_mode=WAL; CREATE TABLE t (x);")
    writer.close()
    return path


@pytest.mark.parametrize("immutable", [False, True], ids=["read-only", "immutable"])
def test_a_read_only_connection_cannot_write(tmp_path, immutable):
    connection = read_only_connection(_wal_database(tmp_path), immutable=immutable)

    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        connection.execute("INSERT INTO t VALUES (1)")
    assert connection.execute("SELECT COUNT(*) FROM t").fetchone() == (0,)
    connection.close()


def test_an_immutable_connection_writes_nothing_beside_the_database(tmp_path):
    connection = read_only_connection(_wal_database(tmp_path), immutable=True)
    connection.execute("SELECT COUNT(*) FROM t").fetchone()
    connection.close()

    assert [entry.name for entry in tmp_path.iterdir()] == ["wal.sqlite"]


def test_a_graph_too_large_to_measure_is_refused_at_upload(
    app, client, monkeypatch, report_bytes
):
    # SQLite before 3.43 loads a graph to measure it, and may not have the memory.
    app.config["SERVER_MODE"] = True

    def _out_of_memory(*_args, **_kwargs):
        raise MemoryError

    monkeypatch.setattr(
        DatabaseQueries, "query_largest_rank_graph_extent", _out_of_memory
    )

    response = _upload(client, "mine", report_bytes(_REPORT))

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == views._UNMEASURABLE_GRAPHS
    _assert_discarded(app, client, "mine")


def test_a_hosted_upload_sqlite_cannot_read_is_saved_as_before(
    app, client, monkeypatch
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, 1, 1, 1)

    response = _upload(client, "mine", b"not a database")

    assert response.status_code == HTTPStatus.OK


def test_a_local_upload_is_saved_without_measuring(
    app, client, monkeypatch, report_bytes
):
    app.config["SERVER_MODE"] = False
    _cap(monkeypatch, 1, 1, 1)
    _refuse(
        monkeypatch, "query_captured_graph_extent", "query_largest_rank_graph_extent"
    )

    response = _upload(client, "mine", report_bytes(_REPORT))

    assert response.status_code == HTTPStatus.OK


_OCTET_LENGTH = "octet_length(captured_graph)"
_CAST_LENGTH = "LENGTH(CAST(captured_graph AS BLOB))"
_SQLITE_VERSIONS = {"from-3.43": (3, 43, 0), "before-3.43": (3, 42, 0)}


@pytest.fixture(params=_SQLITE_VERSIONS.values(), ids=_SQLITE_VERSIONS.keys())
def graph_bytes(request, monkeypatch):
    """The measure as SQLite from 3.43 and before runs it, where this SQLite can."""
    if request.param > sqlite3.sqlite_version_info:
        pytest.skip("this SQLite has no octet_length")
    monkeypatch.setattr(
        queries, "_CAPTURED_GRAPH_BYTES", queries._captured_graph_bytes(request.param)
    )


@pytest.mark.parametrize(
    "version, expression",
    [((3, 43, 0), _OCTET_LENGTH), ((3, 42, 9), _CAST_LENGTH)],
    ids=["from-3.43", "before-3.43"],
)
def test_graphs_are_measured_without_being_loaded_where_sqlite_can(version, expression):
    # `octet_length` takes a graph's bytes from its row; the cast loads it whole.
    assert queries._captured_graph_bytes(version) == expression


def test_the_measure_suits_this_sqlite():
    assert queries._CAPTURED_GRAPH_BYTES == queries._captured_graph_bytes(
        sqlite3.sqlite_version_info
    )


@pytest.fixture
def measured(make_report, app):
    """`DatabaseQueries` on a report built from `inserts` and `schema`."""
    opened = []

    def _open(inserts: str, schema: str = SCHEMA_V2_1) -> DatabaseQueries:
        instance_id = make_report(inserts, schema_sql=schema)
        path = _stored_instance(app, instance_id).profiler_path
        opened.append(DatabaseQueries(connection=sqlite3.connect(path)))
        return opened[-1]

    yield _open
    for db in opened:
        db.query_runner.close()


def test_the_extent_is_the_total_the_largest_graph_and_the_rows(measured, graph_bytes):
    assert measured(_REPORT).query_captured_graph_extent() == (
        _TOTAL,
        len(_LARGE_GRAPH),
        2,
    )


def test_the_extent_follows_the_filters(measured, graph_bytes):
    db = measured(_RANKED_REPORT, schema=_FULLY_RANKED_SCHEMA)

    assert db.query_captured_graph_extent({"rank": 0}) == (
        len(_SMALL_GRAPH),
        len(_SMALL_GRAPH),
        1,
    )


def test_the_extent_is_measured_once_per_filters(measured, monkeypatch):
    db = measured(_RANKED_REPORT, schema=_FULLY_RANKED_SCHEMA)
    measures = _count_measures(monkeypatch)

    db.query_captured_graph_extent({"rank": 0})
    db.query_captured_graph_extent({"rank": 0})
    db.query_captured_graph_extent({"rank": 1})

    assert measures == [[0], [1]]


def test_the_extent_is_kept_per_list_of_operations(measured, monkeypatch):
    db = measured(_REPORT)
    measures = _count_measures(monkeypatch)

    assert db.query_captured_graph_extent({"operation_id": [1]}) == (
        len(_SMALL_GRAPH),
        len(_SMALL_GRAPH),
        1,
    )
    assert db.query_captured_graph_extent({"operation_id": [2]}) == (
        len(_LARGE_GRAPH),
        len(_LARGE_GRAPH),
        1,
    )
    assert measures == [[1], [2]]


@pytest.mark.parametrize(
    "inserts, schema, extent",
    [
        (
            _RANKED_REPORT,
            _FULLY_RANKED_SCHEMA,
            (len(_LARGE_GRAPH), len(_LARGE_GRAPH), 1),
        ),
        (_REPORT, SCHEMA_V2_1, (_TOTAL, len(_LARGE_GRAPH), 2)),
    ],
    ids=["ranked", "unranked-is-one-rank"],
)
def test_the_largest_rank_is_what_one_read_could_hold(
    measured, graph_bytes, inserts, schema, extent
):
    assert measured(inserts, schema=schema).query_largest_rank_graph_extent() == extent


@pytest.mark.parametrize(
    "inserts, rows",
    [("", 0), ("INSERT INTO captured_graph VALUES (1, NULL);", 1)],
    ids=["no-rows", "null-graph"],
)
def test_no_graph_measures_no_bytes(measured, graph_bytes, inserts, rows):
    db = measured(inserts)

    assert db.query_captured_graph_extent() == (0, 0, rows)
    assert db.query_largest_rank_graph_extent() == (0, 0, rows)


_WITHOUT_GRAPH_COLUMN = _with_graph_table(
    "CREATE TABLE captured_graph (operation_id int);"
)


@pytest.mark.parametrize(
    "schema, inserts, rows",
    [
        ("CREATE TABLE operations (x);", "", 0),
        (_WITHOUT_GRAPH_COLUMN, "", 0),
        # The reads still take each row, its graph as empty.
        (_WITHOUT_GRAPH_COLUMN, "INSERT INTO captured_graph VALUES (1), (2);", 2),
    ],
    ids=["no-table", "no-column", "no-column-with-rows"],
)
def test_a_report_without_graphs_to_read_measures_only_its_rows(
    measured, schema, inserts, rows
):
    db = measured(inserts, schema=schema)

    assert db.query_captured_graph_extent() == (0, 0, rows)
    assert db.query_largest_rank_graph_extent() == (0, 0, rows)


def test_a_generated_graph_column_measures_no_bytes(generated_graph_report, app):
    # Its expression would fail here, so counting its rows must not evaluate it.
    path = _stored_instance(app, generated_graph_report).profiler_path
    with DatabaseQueries(connection=sqlite3.connect(path)) as db:
        assert db.query_captured_graph_extent() == (0, 0, 2)
        assert db.query_largest_rank_graph_extent() == (0, 0, 2)


def test_the_extent_counts_bytes_past_a_nul(measured, graph_bytes):
    inserts = (
        "INSERT INTO captured_graph VALUES (1, 'ééé');"
        "INSERT INTO captured_graph VALUES (2, char(0) || 'xyz');"
        "INSERT INTO captured_graph VALUES (3, X'00010203');"
    )

    assert measured(inserts).query_captured_graph_extent() == (14, 6, 3)


def test_the_agent_bound_counts_bytes_past_a_nul(measured, monkeypatch):
    db = measured(
        "INSERT INTO captured_graph VALUES (1, char(0) || printf('%.*c', 99, 'x'));"
    )
    monkeypatch.setattr(bounds, "MAX_CAPTURED_GRAPH_BYTES", 99)

    with pytest.raises(bounds.GraphTooLargeError, match="100 bytes of captured graph"):
        bounds.ensure_graph_readable(db, None, "a test")


def test_the_agent_bound_counts_every_graph_the_read_holds(measured, monkeypatch):
    db = measured(_REPORT)
    monkeypatch.setattr(bounds, "MAX_CAPTURED_GRAPH_BYTES", _TOTAL)
    bounds.ensure_graph_readable(db, None, "a test")
    monkeypatch.setattr(bounds, "MAX_CAPTURED_GRAPH_BYTES", _TOTAL - 1)

    with pytest.raises(bounds.GraphTooLargeError, match=f"{_TOTAL:,} bytes"):
        bounds.ensure_graph_readable(db, None, "a test")


def _index_graphs_apart_from_their_rows(path: str) -> None:
    """Give `captured_graph` an index whose entries are two empty graphs, unlike its
    rows, so a measure that read the index would count 4 bytes."""
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE other (captured_graph text);"
        "INSERT INTO other VALUES ('[]'), ('[]');"
        "CREATE INDEX other_graphs ON other (captured_graph);"
        "CREATE INDEX graphs ON captured_graph (captured_graph);"
    )
    [(other_root,)] = connection.execute(
        "SELECT rootpage FROM sqlite_master WHERE name = 'other_graphs'"
    ).fetchall()
    connection.execute("PRAGMA writable_schema = ON")
    connection.execute(
        "UPDATE sqlite_master SET rootpage = ? WHERE name = 'graphs'", (other_root,)
    )
    connection.commit()
    connection.close()


@_ROUTE_PARAMS
def test_the_measure_counts_the_rows_not_an_index(
    app, client, make_report, monkeypatch, route, total, largest, rows
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _index_graphs_apart_from_their_rows(
        _stored_instance(app, instance_id).profiler_path
    )
    _cap(monkeypatch, total - 1)

    response = _get(client, route, instance_id)

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE


def test_an_upload_whose_index_shares_another_indexs_pages_is_refused_unmeasured(
    app, client, monkeypatch, tmp_path
):
    """Two indexes on one page is damage SQLite never writes, so an upload of it is
    refused whole before it is measured. A report already on disk is measured by its
    rows (`test_the_measure_counts_the_rows_not_an_index`)."""
    app.config["SERVER_MODE"] = True
    path = tmp_path / "indexed.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA_V2_1 + _REPORT)
    connection.close()
    _index_graphs_apart_from_their_rows(str(path))
    _cap(monkeypatch, _TOTAL - 1)
    _refuse(monkeypatch, "query_largest_rank_graph_extent")

    response = _upload(client, "mine", path.read_bytes())

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.get_json()["error"] == ReportDatabaseRefused.DAMAGED_MESSAGE
    _assert_discarded(app, client, "mine")


def _recorded_statements(db, monkeypatch) -> List[str]:
    statements: List[str] = []
    execute_query = LocalQueryRunner.execute_query

    def _recording(self, query, params=None):
        statements.append(query)
        return execute_query(self, query, params)

    monkeypatch.setattr(LocalQueryRunner, "execute_query", _recording)
    db.query_largest_rank_graph_extent()
    return statements


def test_the_largest_rank_is_measured_without_sorting_graphs(
    measured, graph_bytes, monkeypatch
):
    # Grouping sorts what it reads: flattened into the grouping, the measure would
    # sort each graph and measure it afterwards, rather than sort its byte count.
    db = measured(_RANKED_REPORT, schema=_FULLY_RANKED_SCHEMA)
    [grouped] = [
        statement
        for statement in _recorded_statements(db, monkeypatch)
        if "GROUP BY" in statement
    ]
    opcodes = [
        row[1] for row in db.query_runner.connection.execute(f"EXPLAIN {grouped}")
    ]
    sorted_at = opcodes.index("SorterInsert")

    assert "Function" in opcodes[:sorted_at]
    assert "Function" not in opcodes[sorted_at:]


def test_the_rows_by_rank_are_counted_without_reading_a_graph(measured, monkeypatch):
    # No row holds graph bytes, so only the rows are counted, and grouping them sorts
    # only what it reads.
    db = measured(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
        "INSERT INTO captured_graph VALUES (1, NULL, 0), (2, NULL, 1);",
        schema=_FULLY_RANKED_SCHEMA,
    )
    [grouped] = [
        statement
        for statement in _recorded_statements(db, monkeypatch)
        if "GROUP BY" in statement
    ]
    columns_read: List[Tuple[str, str]] = []

    def _authorise(action, table, column, *_):
        if action == sqlite3.SQLITE_READ:
            columns_read.append((table, column))
        return sqlite3.SQLITE_OK

    connection = db.query_runner.connection
    connection.set_authorizer(_authorise)
    try:
        connection.execute(grouped).fetchall()
    finally:
        connection.set_authorizer(None)

    assert ("captured_graph", "rank") in columns_read
    assert ("captured_graph", "captured_graph") not in columns_read


def test_the_largest_rank_and_the_largest_graph_can_differ(measured, graph_bytes):
    # Rank 0 holds the most graph, in two graphs; rank 1 holds the largest graph.
    db = measured(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
        "INSERT INTO operations VALUES (2, 'ttnn.add', 1.0, 0);"
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);"
        "INSERT INTO captured_graph VALUES (1, printf('%.*c', 150, 'x'), 0);"
        "INSERT INTO captured_graph VALUES (2, printf('%.*c', 150, 'x'), 0);"
        "INSERT INTO captured_graph VALUES (1, printf('%.*c', 200, 'x'), 1);",
        schema=_FULLY_RANKED_SCHEMA,
    )

    assert db.query_largest_rank_graph_extent() == (300, 200, 2)


def test_the_largest_rank_counts_null_graph_rows(measured, graph_bytes):
    db = measured(_ROWS_APART_FROM_BYTES, schema=_FULLY_RANKED_SCHEMA)

    assert db.query_largest_rank_graph_extent() == (150, 150, 3)


# A ranked `captured_graph` without its graph column: two rows at rank 1.
_RANKED_ROWS_WITHOUT_GRAPHS = (
    "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
    "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 1);"
    "INSERT INTO captured_graph VALUES (1, 0), (2, 1), (3, 1);"
)


def _ranked_schema_without_graphs() -> str:
    assert _GRAPH_TABLE in _FULLY_RANKED_SCHEMA
    return _FULLY_RANKED_SCHEMA.replace(
        _GRAPH_TABLE, "CREATE TABLE captured_graph (operation_id int);"
    )


def test_ranked_rows_without_graphs_are_counted_by_rank(measured):
    db = measured(_RANKED_ROWS_WITHOUT_GRAPHS, schema=_ranked_schema_without_graphs())

    assert db.query_largest_rank_graph_extent() == (0, 0, 2)


def test_ranked_rows_with_no_graph_bytes_measure_only_their_rows(measured, graph_bytes):
    db = measured(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
        "INSERT INTO captured_graph VALUES (1, NULL, 0), (2, '', 1), (3, NULL, 2);",
        schema=_FULLY_RANKED_SCHEMA,
    )

    assert db.query_largest_rank_graph_extent() == (0, 0, 1)


_TEXT_RANK_SCHEMA = SCHEMA_V2_1 + (
    "ALTER TABLE operations ADD COLUMN rank int NOT NULL DEFAULT 0;"
    "ALTER TABLE captured_graph ADD COLUMN rank text COLLATE RTRIM;"
)


@pytest.mark.parametrize(
    "first, second, extent",
    [
        # Under RTRIM a read's `rank = ?` matches both, so they are one rank.
        ("'0'", "'0 '", (200, 100, 2)),
        # A rank the report makes as large as it likes is still only a rank.
        ("printf('%.*c', 1000, 'r')", "0", (100, 100, 1)),
    ],
    ids=["collated-alike", "large-text"],
)
def test_ranks_are_grouped_as_a_read_matches_them(
    measured, graph_bytes, first, second, extent
):
    db = measured(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
        f"INSERT INTO captured_graph VALUES (1, printf('%.*c', 100, 'x'), {first});"
        f"INSERT INTO captured_graph VALUES (2, printf('%.*c', 100, 'x'), {second});",
        schema=_TEXT_RANK_SCHEMA,
    )

    assert db.query_largest_rank_graph_extent() == extent


def test_a_hosted_upload_whose_ranks_collate_alike_is_refused_whole(
    app, client, monkeypatch, report_bytes
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, total=150)

    response = _upload(
        client,
        "mine",
        report_bytes(
            "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);"
            "INSERT INTO captured_graph VALUES (1, printf('%.*c', 100, 'x'), '0');"
            "INSERT INTO captured_graph VALUES (2, printf('%.*c', 100, 'x'), '0 ');",
            schema=_TEXT_RANK_SCHEMA,
        ),
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _total_refusal(150)
    _assert_discarded(app, client, "mine")


@pytest.mark.parametrize(
    "rows, status",
    [(2, HTTPStatus.OK), (1, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)],
    ids=["each-rank-fits", "a-rank-is-past"],
)
def test_a_ranked_upload_without_graphs_is_refused_by_its_rows(
    app, client, monkeypatch, report_bytes, rows, status
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, rows=rows)

    response = _upload(
        client,
        "mine",
        report_bytes(
            _RANKED_ROWS_WITHOUT_GRAPHS, schema=_ranked_schema_without_graphs()
        ),
    )

    assert response.status_code == status
    if status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
        assert response.get_json()["error"] == _rows_refusal(rows)
        _assert_discarded(app, client, "mine")


# `captured_graph` ranked, `operations` not: the agent's reads then take every rank.
_RANKED_GRAPHS_ONLY_SCHEMA = (
    SCHEMA_V2_1 + "ALTER TABLE captured_graph ADD COLUMN rank int NOT NULL DEFAULT 0;"
)


def test_an_upload_whose_operations_carry_no_rank_is_measured_whole(
    app, client, monkeypatch, report_bytes
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, len(_LARGE_GRAPH))

    response = _upload(
        client,
        "mine",
        report_bytes(
            _OPERATIONS
            + f"INSERT INTO captured_graph VALUES (1, '{_SMALL_GRAPH}', 0);"
            + f"INSERT INTO captured_graph VALUES (2, '{_LARGE_GRAPH}', 1);",
            schema=_RANKED_GRAPHS_ONLY_SCHEMA,
        ),
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _total_refusal(len(_LARGE_GRAPH))


def test_an_upload_whose_operations_carry_no_rank_has_its_rows_counted_whole(
    app, client, monkeypatch, report_bytes
):
    # One row at each rank: counted apart, each would fit.
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, rows=1)

    response = _upload(
        client,
        "mine",
        report_bytes(
            _OPERATIONS
            + "INSERT INTO captured_graph VALUES (1, NULL, 0), (2, NULL, 1);",
            schema=_RANKED_GRAPHS_ONLY_SCHEMA,
        ),
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _rows_refusal(1)


def test_a_ranked_generated_graph_column_measures_no_bytes(make_report, app):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0, 0);",
        schema_sql=_RANKED_SCHEMA.replace(
            _GRAPH_TABLE, "CREATE TABLE _unused (x int);"
        ),
    )
    path = _stored_instance(app, instance_id).profiler_path
    writer = sqlite3.connect(path)
    writer.create_function("graph_text", 0, lambda: _LARGE_GRAPH, deterministic=True)
    writer.executescript(
        "CREATE TABLE captured_graph (operation_id int, rank int, captured_graph text "
        "GENERATED ALWAYS AS (graph_text()) VIRTUAL);"
        "INSERT INTO captured_graph (operation_id, rank) VALUES (1, 0), (1, 1);"
    )
    writer.close()

    with DatabaseQueries(connection=sqlite3.connect(path)) as db:
        assert db.query_largest_rank_graph_extent() == (0, 0, 1)


def test_the_l1_peak_measures_before_it_needs_a_device(
    app, client, make_report, monkeypatch
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT.replace(_device(), ""), schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1, 1)

    response = _get(client, "/api/l1-peak", instance_id)

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE


def _mid_run_copy(tmp_path) -> Tuple[bytes, bytes]:
    """A WAL report copied while its run still wrote: the graphs are in its -wal only."""
    path = tmp_path / "running.sqlite"
    writer = sqlite3.connect(path, isolation_level=None)
    writer.executescript("PRAGMA journal_mode=WAL;" + SCHEMA_V2_1 + _OPERATIONS)
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute(f"INSERT INTO captured_graph VALUES (1, '{_SMALL_GRAPH}')")
    writer.execute(f"INSERT INTO captured_graph VALUES (2, '{_LARGE_GRAPH}')")
    copy = path.read_bytes(), Path(f"{path}-wal").read_bytes()
    writer.close()
    return copy


@pytest.mark.parametrize(
    "cap, status",
    [(_TOTAL, HTTPStatus.OK), (_TOTAL - 1, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)],
    ids=["at-the-cap", "past-the-cap"],
)
def test_an_uploaded_wal_is_measured_with_its_database(
    app, client, monkeypatch, tmp_path, cap, status
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, cap)
    database, wal = _mid_run_copy(tmp_path)

    response = _upload(client, "mine", database, **{"db.sqlite-wal": wal})

    assert response.status_code == status
    if status != HTTPStatus.OK:
        _assert_discarded(app, client, "mine")
        return
    folder = _profiler_root(app) / response.get_json()["path"]
    assert sorted(path.name for path in folder.iterdir()) == [
        "db.sqlite",
        "db.sqlite-wal",
    ]
    assert (folder / "db.sqlite").read_bytes() == database
    assert (folder / "db.sqlite-wal").read_bytes() == wal
