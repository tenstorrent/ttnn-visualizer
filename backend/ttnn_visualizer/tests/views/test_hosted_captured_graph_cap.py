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
import re
import sqlite3
from http import HTTPStatus
from io import BytesIO
from itertools import count
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
from ttnn_visualizer import queries, views
from ttnn_visualizer.agent import bounds
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.queries import DatabaseQueries
from ttnn_visualizer.read_only_sqlite import read_only_connection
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
def test_a_local_read_past_the_hosted_caps_is_answered(
    app, client, make_report, monkeypatch, route
):
    app.config["SERVER_MODE"] = False
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1)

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


def test_an_operation_not_in_the_report_is_not_found_before_it_is_measured(
    app, client, make_report, monkeypatch
):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1)

    response = _get(client, "/api/operations/999", instance_id)

    assert response.status_code == HTTPStatus.NOT_FOUND


def test_past_both_bounds_the_total_is_named(app, client, make_report, monkeypatch):
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1)

    response = _get(client, "/api/operations", instance_id)

    assert response.get_json()["error"] == _total_refusal(1)


class _GraphRead(Exception):
    """A captured graph read where none may happen."""


# Fetches PyPI's release feed; it reads no report.
_UNSWEPT_ROUTES = {"/api/latest-version"}


def test_no_other_hosted_route_reads_a_captured_graph(
    app, client, make_report, monkeypatch
):
    """Every GET route under /api, past both bounds, with the graph reads failing: the
    routes answering 413 are exactly `_ROUTES`, and no other one reads a graph. A route
    reading `captured_graph` through its own SQL, rather than `query_device_operations`
    or `iter_device_operations`, is not caught here."""
    app.config["SERVER_MODE"] = True
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    _cap(monkeypatch, 1, 1)

    def _read(*_args, **_kwargs):
        raise _GraphRead

    monkeypatch.setattr(DatabaseQueries, "query_device_operations", _read)
    monkeypatch.setattr(DatabaseQueries, "iter_device_operations", _read)

    refused, read = set(), set()
    for rule in app.url_map.iter_rules():
        path = rule.rule
        if not path.startswith("/api/") or path in _UNSWEPT_ROUTES:
            continue
        if "GET" not in (rule.methods or set()):
            continue
        try:
            response = _get(client, re.sub(r"<[^>]*>", "2", path), instance_id)
        except _GraphRead:
            read.add(path)
            continue
        except Exception:
            # A route failing for reasons of its own read no graph.
            continue
        if response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
            refused.add(path)

    assert read == set()
    assert refused == {
        route.replace("/2", "/<operation_id>") for route, _, _ in _ROUTES.values()
    }


def _count_measures(monkeypatch) -> List[object]:
    """The captured-graph measures run, one entry each, as SQL reaches SQLite."""
    measures: List[object] = []
    query_table = DatabaseQueries._query_table

    def _counting(self, table_name, filters=None, *args, **kwargs):
        if table_name == "captured_graph" and "SUM(" in str(
            kwargs.get("select_clause")
        ):
            measures.append(filters)
        return query_table(self, table_name, filters, *args, **kwargs)

    monkeypatch.setattr(DatabaseQueries, "_query_table", _counting)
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
    ],
    ids=["total", "largest-graph"],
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
    _cap(monkeypatch, _TOTAL, len(_LARGE_GRAPH))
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
    assert opened == [(saved, {"immutable": True})]


@pytest.mark.parametrize("immutable", [False, True], ids=["read-only", "immutable"])
def test_a_read_only_connection_cannot_write(tmp_path, immutable):
    path = tmp_path / "wal.sqlite"
    writer = sqlite3.connect(path)
    writer.executescript("PRAGMA journal_mode=WAL; CREATE TABLE t (x);")
    writer.close()

    connection = read_only_connection(path, immutable=immutable)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        connection.execute("INSERT INTO t VALUES (1)")
    assert connection.execute("SELECT COUNT(*) FROM t").fetchone() == (0,)
    connection.close()

    # Only an immutable open leaves a WAL database without its index and log files.
    assert (sorted(entry.name for entry in tmp_path.iterdir()) == ["wal.sqlite"]) is (
        immutable
    )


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
    _cap(monkeypatch, 1, 1)

    response = _upload(client, "mine", b"not a database")

    assert response.status_code == HTTPStatus.OK


def test_a_local_upload_is_saved_without_measuring(
    app, client, monkeypatch, report_bytes
):
    app.config["SERVER_MODE"] = False
    _cap(monkeypatch, 1, 1)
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


def test_the_extent_is_the_total_and_the_largest_graph(measured, graph_bytes):
    assert measured(_REPORT).query_captured_graph_extent() == (
        _TOTAL,
        len(_LARGE_GRAPH),
    )


def test_the_extent_follows_the_filters(measured, graph_bytes):
    db = measured(_RANKED_REPORT, schema=_FULLY_RANKED_SCHEMA)

    assert db.query_captured_graph_extent({"rank": 0}) == (
        len(_SMALL_GRAPH),
        len(_SMALL_GRAPH),
    )


def test_the_extent_is_measured_once_per_filters(measured, monkeypatch):
    db = measured(_RANKED_REPORT, schema=_FULLY_RANKED_SCHEMA)
    measures = _count_measures(monkeypatch)

    db.query_captured_graph_extent({"rank": 0})
    db.query_captured_graph_extent({"rank": 0})
    db.query_captured_graph_extent({"rank": 1})

    assert measures == [{"rank": 0}, {"rank": 1}]


@pytest.mark.parametrize(
    "inserts, schema, extent",
    [
        (
            _RANKED_REPORT,
            _FULLY_RANKED_SCHEMA,
            (len(_LARGE_GRAPH), len(_LARGE_GRAPH)),
        ),
        (_REPORT, SCHEMA_V2_1, (_TOTAL, len(_LARGE_GRAPH))),
    ],
    ids=["ranked", "unranked-is-one-rank"],
)
def test_the_largest_rank_is_what_one_read_could_hold(
    measured, graph_bytes, inserts, schema, extent
):
    assert measured(inserts, schema=schema).query_largest_rank_graph_extent() == extent


@pytest.mark.parametrize(
    "inserts",
    ["", "INSERT INTO captured_graph VALUES (1, NULL);"],
    ids=["no-rows", "null-graph"],
)
def test_no_graph_measures_nothing(measured, graph_bytes, inserts):
    db = measured(inserts)

    assert db.query_captured_graph_extent() == (0, 0)
    assert db.query_largest_rank_graph_extent() == (0, 0)


@pytest.mark.parametrize(
    "schema",
    [
        "CREATE TABLE operations (x);",
        _with_graph_table("CREATE TABLE captured_graph (operation_id int);"),
    ],
    ids=["no-table", "no-column"],
)
def test_a_report_without_graphs_to_read_measures_nothing(measured, schema):
    db = measured("", schema=schema)

    assert db.query_captured_graph_extent() == (0, 0)
    assert db.query_largest_rank_graph_extent() == (0, 0)


def test_a_generated_graph_column_measures_nothing(generated_graph_report, app):
    path = _stored_instance(app, generated_graph_report).profiler_path
    with DatabaseQueries(connection=sqlite3.connect(path)) as db:
        assert db.query_captured_graph_extent() == (0, 0)
        assert db.query_largest_rank_graph_extent() == (0, 0)


def test_the_extent_counts_bytes_past_a_nul(measured, graph_bytes):
    inserts = (
        "INSERT INTO captured_graph VALUES (1, 'ééé');"
        "INSERT INTO captured_graph VALUES (2, char(0) || 'xyz');"
        "INSERT INTO captured_graph VALUES (3, X'00010203');"
    )

    assert measured(inserts).query_captured_graph_extent() == (14, 6)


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
