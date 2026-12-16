# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
Under ``SERVER_MODE``, a read of more captured graph than the hosted app takes is
refused with a 413 before any graph is read, as is a memory report upload holding one.
Local installs read and upload such a report as before, without measuring it.

The caps are pinned as literals once; every other test patches them down to the
report's own sizes, so the reports stay small.
"""

import json
import sqlite3
from http import HTTPStatus
from io import BytesIO
from itertools import count
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
from ttnn_visualizer import queries, views
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.queries import DatabaseQueries
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2_1
from ttnn_visualizer.tests.test_agent_failures import _OUT_OF_MEMORY
from ttnn_visualizer.tests.views.test_operation_summaries import _FULLY_RANKED_SCHEMA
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

# Each route that reads whole captured graphs, with the total and the largest graph
# its read holds: the report's for the report-wide reads, operation 2's for its detail.
_ROUTES: Dict[str, Tuple[str, int, int]] = {
    "operations": ("/api/operations", _TOTAL, len(_LARGE_GRAPH)),
    "operation-detail": (
        "/api/operations/2",
        len(_LARGE_GRAPH),
        len(_LARGE_GRAPH),
    ),
    "operation-summaries": ("/api/operation-summaries", _TOTAL, len(_LARGE_GRAPH)),
    "allocation-failures": ("/api/allocation-failures", _TOTAL, len(_LARGE_GRAPH)),
    "circular-buffer-allocations": (
        "/api/circular-buffer-allocations",
        _TOTAL,
        len(_LARGE_GRAPH),
    ),
    "l1-peak": ("/api/l1-peak", _TOTAL, len(_LARGE_GRAPH)),
}
_ROUTE_PARAMS = pytest.mark.parametrize(
    "route, total, largest", _ROUTES.values(), ids=_ROUTES.keys()
)
_EACH_ROUTE = pytest.mark.parametrize(
    "route", [route for route, _, _ in _ROUTES.values()], ids=_ROUTES.keys()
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


def _graph_refusal(cap: int) -> str:
    return (
        f"One of the memory report's captured graphs holds more than {cap:,} bytes, "
        "the most this server opens. Open the memory report in a local install of "
        "TT-NN Visualizer instead."
    )


def _cap(monkeypatch, total: int, largest: int = 1 << 30) -> None:
    monkeypatch.setattr(views, "MAX_HOSTED_CAPTURED_GRAPH_BYTES", total)
    monkeypatch.setattr(views, "MAX_GRAPH_LENGTH", largest)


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
    # in its largest graph. A change to either is a decision, not a refactor.
    assert views.MAX_HOSTED_CAPTURED_GRAPH_BYTES == 134_217_728
    assert views.MAX_GRAPH_LENGTH == 16_777_216


@_ROUTE_PARAMS
def test_a_read_past_the_hosted_total_is_refused_before_any_graph_is_read(
    app, client, make_report, monkeypatch, route, total, largest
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
    app, client, make_report, monkeypatch, route, total, largest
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
    app, client, make_report, monkeypatch, route, total, largest
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, total, largest)

    assert _get(client, route, instance_id).status_code == HTTPStatus.OK


@_EACH_ROUTE
def test_a_local_read_is_answered_without_measuring(
    app, client, make_report, monkeypatch, route
):
    app.config["SERVER_MODE"] = False
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1)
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
def test_a_generated_graph_column_is_never_evaluated(
    app, client, generated_graph_report, monkeypatch, route
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, 1, 1)

    assert _get(client, route, generated_graph_report).status_code == HTTPStatus.OK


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
    [route.replace("/2", "/1") for route, _, _ in _ROUTES.values()],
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


@pytest.fixture
def report_bytes(tmp_path):
    """The bytes of a memory report database built from `inserts` and `schema`."""
    numbers = count()

    def _build(inserts: str, schema: str = SCHEMA_V2_1) -> bytes:
        path = tmp_path / f"report-{next(numbers)}.sqlite"
        connection = sqlite3.connect(path)
        connection.executescript(schema + inserts)
        connection.commit()
        connection.close()
        return path.read_bytes()

    return _build


def _upload(client, instance_id: str, database: bytes):
    return client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": instance_id},
        data={"files": [(BytesIO(database), "report/db.sqlite")]},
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


@pytest.mark.parametrize(
    "caps, refusal",
    [
        ((_TOTAL - 1, 1 << 30), _total_refusal(_TOTAL - 1)),
        ((_TOTAL, len(_LARGE_GRAPH) - 1), _graph_refusal(len(_LARGE_GRAPH) - 1)),
    ],
    ids=["total", "largest-graph"],
)
def test_a_hosted_upload_past_the_caps_is_refused_and_discarded(
    app, client, monkeypatch, report_bytes, caps, refusal
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, *caps)

    response = _upload(client, "mine", report_bytes(_REPORT))

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == refusal
    _assert_discarded(app, client, "mine")


def test_a_hosted_upload_at_the_caps_is_saved(app, client, monkeypatch, report_bytes):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, _TOTAL, len(_LARGE_GRAPH))

    response = _upload(client, "mine", report_bytes(_REPORT))

    assert response.status_code == HTTPStatus.OK
    folder = response.get_json()["path"]
    assert Path(_stored_instance(app, "mine").profiler_path) == (
        _profiler_root(app) / folder / "db.sqlite"
    )


def test_a_hosted_upload_is_measured_across_every_rank(
    app, client, monkeypatch, report_bytes
):
    # Each rank's graph fits on its own; a report it accepts must fit every read.
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, len(_LARGE_GRAPH))

    response = _upload(
        client, "mine", report_bytes(_RANKED_REPORT, schema=_FULLY_RANKED_SCHEMA)
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.get_json()["error"] == _total_refusal(len(_LARGE_GRAPH))


class _ConnectRecorder:
    """`sqlite3` as `views` uses it, recording each database it connects to."""

    Error = sqlite3.Error

    def __init__(self) -> None:
        self.connections: List[Tuple[object, Dict[str, object]]] = []

    def connect(self, database, **kwargs):
        self.connections.append((database, kwargs))
        return sqlite3.connect(database, **kwargs)


def test_a_hosted_upload_is_measured_read_only(app, client, monkeypatch, report_bytes):
    app.config["SERVER_MODE"] = True
    recorder = _ConnectRecorder()
    monkeypatch.setattr(views, "sqlite3", recorder)

    response = _upload(client, "mine", report_bytes(_REPORT))

    assert response.status_code == HTTPStatus.OK
    saved = Path(_stored_instance(app, "mine").profiler_path)
    assert recorder.connections == [
        (f"{saved.resolve().as_uri()}?mode=ro", {"uri": True})
    ]


def test_a_hosted_upload_sqlite_cannot_read_is_saved_as_before(
    app, client, monkeypatch
):
    app.config["SERVER_MODE"] = True
    _cap(monkeypatch, 1, 1)

    response = _upload(client, "mine", b"not a database")

    assert response.status_code == HTTPStatus.OK


def test_a_local_upload_is_saved_without_measuring(
    app, client, monkeypatch, report_bytes
):
    app.config["SERVER_MODE"] = False
    _cap(monkeypatch, 1, 1)
    _refuse(monkeypatch, "query_captured_graph_extent")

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


def _measure(make_report, app, inserts: str, schema: str = SCHEMA_V2_1, **filters):
    instance_id = make_report(inserts, schema_sql=schema)
    connection = sqlite3.connect(_stored_instance(app, instance_id).profiler_path)
    with DatabaseQueries(connection=connection) as db:
        return (
            db.query_captured_graph_extent(filters or None),
            db.query_captured_graph_size(filters or None),
        )


def test_the_extent_is_the_total_and_the_largest_graph(make_report, app, graph_bytes):
    assert _measure(make_report, app, _REPORT)[0] == (_TOTAL, len(_LARGE_GRAPH))


def test_the_extent_follows_the_filters(make_report, app, graph_bytes):
    assert _measure(
        make_report, app, _RANKED_REPORT, schema=_FULLY_RANKED_SCHEMA, rank=0
    )[0] == (len(_SMALL_GRAPH), len(_SMALL_GRAPH))


@pytest.mark.parametrize(
    "inserts",
    ["", "INSERT INTO captured_graph VALUES (1, NULL);"],
    ids=["no-rows", "null-graph"],
)
def test_no_graph_measures_nothing(make_report, app, graph_bytes, inserts):
    assert _measure(make_report, app, inserts) == ((0, 0), 0)


@pytest.mark.parametrize(
    "schema",
    [
        "CREATE TABLE operations (x);",
        _with_graph_table("CREATE TABLE captured_graph (operation_id int);"),
    ],
    ids=["no-table", "no-column"],
)
def test_a_report_without_graphs_to_read_measures_nothing(make_report, app, schema):
    assert _measure(make_report, app, "", schema=schema) == ((0, 0), 0)


def test_a_generated_graph_column_measures_nothing(generated_graph_report, app):
    connection = sqlite3.connect(
        _stored_instance(app, generated_graph_report).profiler_path
    )
    with DatabaseQueries(connection=connection) as db:
        assert db.query_captured_graph_extent() == (0, 0)
        assert db.query_captured_graph_size() == 0


def test_the_extent_counts_bytes_past_a_nul(make_report, app, graph_bytes):
    inserts = (
        "INSERT INTO captured_graph VALUES (1, 'ééé');"
        "INSERT INTO captured_graph VALUES (2, char(0) || 'xyz');"
        "INSERT INTO captured_graph VALUES (3, X'00010203');"
    )

    assert _measure(make_report, app, inserts)[0] == (14, 6)
