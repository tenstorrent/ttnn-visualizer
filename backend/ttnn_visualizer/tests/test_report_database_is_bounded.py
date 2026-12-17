# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A memory report's database cannot hold a worker, because a report is untrusted.

`read_only_connection` says what it refuses and why. Each test here is one way a
crafted database got past that, or one read that must still be answered.
"""

import faulthandler
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from http import HTTPStatus
from pathlib import Path
from typing import Callable, Dict, List

import pytest
from _pytest.faulthandler import fault_handler_stderr_fd_key
from gunicorn.config import Timeout
from ttnn_visualizer import npe_index, read_only_sqlite
from ttnn_visualizer.agent.handles import ReportRegistry, load_report
from ttnn_visualizer.exceptions import (
    ReportDatabaseRefused,
    ReportQueryDeadlineExceeded,
)
from ttnn_visualizer.queries import DatabaseQueries, LocalQueryRunner
from ttnn_visualizer.read_only_sqlite import (
    read_only_connection,
    refuse_a_damaged_database,
)
from ttnn_visualizer.settings import DefaultConfig
from ttnn_visualizer.tests.damaged_databases import (
    write_overflow_cycle_database,
    write_shared_subtree_database,
)
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2
from ttnn_visualizer.tests.test_demo_report_archives import DEMO_REPORT_ARCHIVES
from ttnn_visualizer.tests.views.test_hosted_captured_graph_cap import (
    _assert_discarded,
    _upload,
)

_ENDLESS = "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r)"
_ENDLESS_QUERY = f"{_ENDLESS} SELECT count(*) FROM r"
# One row at once, then a second that never comes.
_ENDLESS_AFTER_A_ROW = (
    f"SELECT 1 UNION ALL SELECT n FROM ({_ENDLESS} SELECT n FROM r WHERE n < 0)"
)
# Far inside a worker's 60 s timeout, and far past what a refusal takes.
_PROMPT_SECONDS = 5.0

# The ways a caller runs a statement. Since Python 3.11 `Connection.execute` makes its
# cursor without asking `cursor()`, so the two are separate paths into SQLite.
_WAYS_TO_EXECUTE: Dict[str, Callable[[sqlite3.Connection, str], sqlite3.Cursor]] = {
    "connection.execute": lambda connection, sql: connection.execute(sql),
    "cursor.execute": lambda connection, sql: connection.cursor().execute(sql),
}
_each_way_to_execute = pytest.mark.parametrize(
    "execute", _WAYS_TO_EXECUTE.values(), ids=_WAYS_TO_EXECUTE.keys()
)


def _view_in_place_of(table: str, select: str = f"{_ENDLESS} SELECT n FROM r") -> str:
    return f"DROP TABLE {table}; CREATE VIEW {table} AS {select};"


_ENDLESS_OPERATIONS = SCHEMA_V2 + _view_in_place_of("operations")


def _database(tmp_path: Path, script: str) -> Path:
    path = tmp_path / "db.sqlite"
    connection = sqlite3.connect(path)
    try:
        connection.executescript(script)
        connection.commit()
    finally:
        connection.close()
    return path


def _set_deadline(monkeypatch, seconds: float) -> None:
    """The deadline of connections opened from here on, hosted or not."""
    monkeypatch.setattr(read_only_sqlite, "REPORT_QUERY_SECONDS", seconds)
    monkeypatch.setattr(read_only_sqlite, "HOSTED_REPORT_QUERY_SECONDS", seconds)


def _stop_every_read(monkeypatch) -> None:
    """A deadline already past, asked about at every instruction."""
    _set_deadline(monkeypatch, -1.0)
    monkeypatch.setattr(read_only_sqlite, "_PROGRESS_CHECK_INSTRUCTIONS", 1)


class _Elapsed:
    """How long the block took, by the wall clock."""

    def __enter__(self) -> "_Elapsed":
        self._started = time.monotonic()
        return self

    def __exit__(self, *_exc) -> None:
        self.seconds = time.monotonic() - self._started


# Far past any test here. A read the bounds fail to stop never returns, and SQLite
# holds the thread, so nothing inside the process can fail the test.
_HANG_SECONDS = 120


@pytest.fixture(autouse=True)
def _a_hang_fails(pytestconfig):
    """A test here that hangs ends the run, its stack written out, where it would
    otherwise wait for CI's own timeout: a broken bound hangs rather than fails.

    Written where pytest's own `faulthandler` plugin writes, the stderr it kept
    before capturing: the captured one is lost with the process."""
    stderr = pytestconfig.stash.get(fault_handler_stderr_fd_key, None)
    faulthandler.dump_traceback_later(
        _HANG_SECONDS, exit=True, file=sys.stderr if stderr is None else stderr
    )
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()


# --- A schema holds tables and indexes only ---


def test_the_endless_view_fixture_does_not_end_by_itself(tmp_path):
    """Pins the fixture: without this, the tests below could pass on a view that ends."""
    database = _database(tmp_path, _ENDLESS_OPERATIONS)
    stop_at = time.monotonic() + 0.3
    connection = sqlite3.connect(database)
    connection.set_progress_handler(lambda: time.monotonic() > stop_at, 1000)
    try:
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            connection.execute("SELECT * FROM operations").fetchall()
    finally:
        connection.close()


def test_a_route_refuses_an_operations_view_over_an_endless_query_promptly(
    client, make_report
):
    instance_id = make_report(schema_sql=_ENDLESS_OPERATIONS)

    with _Elapsed() as elapsed:
        response = client.get(
            "/api/operations", query_string={"instanceId": instance_id}
        )

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.get_json()["error"] == ReportDatabaseRefused.DEFAULT_MESSAGE
    assert elapsed.seconds < _PROMPT_SECONDS


def _load(directory: Path, script: str) -> dict:
    directory.mkdir()
    _database(directory, script)
    return load_report(ReportRegistry(), profiler_path=str(directory))


def test_the_agent_loads_a_report_with_an_endless_devices_view_promptly(tmp_path):
    with _Elapsed() as elapsed:
        loaded = _load(tmp_path / "crafted", SCHEMA_V2 + _view_in_place_of("devices"))

    # Read as a database that holds nothing: no tool that reads it is offered, as one
    # is for the same report with `devices` a table.
    assert "find_operations" not in loaded["answerable"]
    assert "find_operations" in _load(tmp_path / "honest", SCHEMA_V2)["answerable"]
    assert elapsed.seconds < _PROMPT_SECONDS


_STAND_INS = {
    "view": _view_in_place_of("devices", "SELECT 1 AS device_id"),
    "view-nothing-reads": "CREATE VIEW spare AS SELECT 1;",
    "trigger": (
        "CREATE TRIGGER t AFTER INSERT ON devices BEGIN DELETE FROM operations; END;"
    ),
    "virtual-table": "DROP TABLE devices; CREATE VIRTUAL TABLE devices USING fts5(a);",
    "generated-column": (
        "DROP TABLE report_metadata;"
        "CREATE TABLE report_metadata (key TEXT, value TEXT AS (hex(zeroblob(9))));"
    ),
    "stored-generated-column": (
        "CREATE TABLE spare (a, b GENERATED ALWAYS AS (a + 1) STORED);"
    ),
}


@_each_way_to_execute
@pytest.mark.parametrize("stand_in", _STAND_INS.values(), ids=_STAND_INS.keys())
def test_a_schema_holding_more_than_tables_and_indexes_is_refused(
    tmp_path, stand_in, execute
):
    connection = read_only_connection(_database(tmp_path, SCHEMA_V2 + stand_in))
    try:
        # Every statement, not only the first.
        for _attempt in range(2):
            with pytest.raises(ReportDatabaseRefused):
                execute(connection, "SELECT 1")
    finally:
        connection.close()


def test_a_generated_column_would_outrun_the_deadline_were_it_read(tmp_path):
    """Pins why one is refused: its expression is a few instructions that take as long
    as the uploader likes, and the deadline is asked about between instructions. Counted
    rather than timed: SQLite asks the handler a handful of times over the whole read,
    however long that read takes."""
    terms = " + ".join(["length(hex(zeroblob(20000000)))"] * 8)
    database = _database(
        tmp_path,
        f"CREATE TABLE t (k, v AS ({terms}));" "INSERT INTO t (k) VALUES (1);",
    )
    asked = []
    connection = sqlite3.connect(database)
    connection.set_progress_handler(lambda: asked.append(1) and 0, 1000)
    try:
        assert connection.execute("SELECT v FROM t").fetchall() == [(8 * 40_000_000,)]
    finally:
        connection.close()
    # 320 MB of hex written and measured in fewer asks than there are terms' megabytes.
    assert len(asked) < 40


@pytest.mark.parametrize(
    "object_type, sql, allowed",
    [
        ("table", "CREATE TABLE t (a)", True),
        ("table", "create table if not exists t (a)", True),
        ("index", "CREATE UNIQUE INDEX i ON t (a)", True),
        # One SQLite made for a constraint.
        ("index", None, True),
        ("view", "CREATE VIEW v AS SELECT 1", False),
        ("trigger", "CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; END", False),
        # `type` is the uploader's to write; SQLite builds from the SQL.
        ("table", "CREATE VIEW t AS SELECT 1", False),
        ("index", "CREATE VIEW i AS SELECT 1", False),
        ("table", "CREATE VIRTUAL TABLE t USING fts5(a)", False),
        ("table", "CREATE /* */ VIEW t AS SELECT 1", False),
        # And neither column need be text.
        ("table", b"CREATE TABLE t (a)", False),
        (b"table", "CREATE TABLE t (a)", False),
        (None, None, False),
    ],
)
def test_only_a_table_or_an_index_is_allowed_in_a_schema(object_type, sql, allowed):
    assert read_only_sqlite._schema_object_is_allowed(object_type, sql) is allowed


def test_a_view_filed_as_a_table_is_refused(tmp_path):
    database = _database(tmp_path, _ENDLESS_OPERATIONS)
    writer = sqlite3.connect(database)
    writer.execute("PRAGMA writable_schema = ON")
    writer.execute("UPDATE sqlite_master SET type = 'table' WHERE name = 'operations'")
    writer.commit()
    writer.close()

    connection = read_only_connection(database)
    try:
        # Ours, or a newer SQLite's own "malformed database schema".
        with pytest.raises(sqlite3.DatabaseError), _Elapsed() as elapsed:
            connection.execute("SELECT * FROM operations").fetchall()
    finally:
        connection.close()
    assert elapsed.seconds < _PROMPT_SECONDS


def test_tables_and_indexes_however_written_are_read(tmp_path):
    database = _database(
        tmp_path,
        "create table lower_case (id integer primary key, name text unique);"
        "CREATE TABLE IF NOT EXISTS operations (operation_id INTEGER, name TEXT);"
        "CREATE UNIQUE INDEX by_id ON operations (operation_id);"
        "CREATE INDEX by_name ON operations (lower(name)) WHERE name IS NOT NULL;"
        "INSERT INTO operations VALUES (1, 'ttnn.add');",
    )

    connection = read_only_connection(database)
    try:
        assert connection.execute("SELECT name FROM operations").fetchall() == [
            ("ttnn.add",)
        ]
    finally:
        connection.close()


@_each_way_to_execute
def test_the_schema_is_not_trusted(tmp_path, execute):
    connection = read_only_connection(_database(tmp_path, SCHEMA_V2))
    try:
        assert execute(connection, "PRAGMA trusted_schema").fetchone() == (0,)
    finally:
        connection.close()


# A statement run any other way than `execute`: DML, as `executemany` takes no other
# before Python 3.12. Neither runs, as the schema is refused before it.
_OTHER_WAYS_TO_RUN: Dict[str, Callable[[sqlite3.Connection], object]] = {
    "connection.executemany": lambda connection: connection.executemany(
        "DELETE FROM operations WHERE operation_id = ?", [(1,)]
    ),
    "cursor.executemany": lambda connection: connection.cursor().executemany(
        "DELETE FROM operations WHERE operation_id = ?", [(1,)]
    ),
    "connection.executescript": lambda connection: connection.executescript(
        "SELECT 1;"
    ),
    "cursor.executescript": lambda connection: connection.cursor().executescript(
        "SELECT 1;"
    ),
}


@pytest.mark.parametrize(
    "run", _OTHER_WAYS_TO_RUN.values(), ids=_OTHER_WAYS_TO_RUN.keys()
)
def test_a_schema_is_refused_however_a_statement_is_run(tmp_path, run):
    connection = read_only_connection(_database(tmp_path, _ENDLESS_OPERATIONS))
    try:
        with pytest.raises(ReportDatabaseRefused):
            run(connection)
    finally:
        connection.close()


def test_the_connection_runs_its_own_statements_on_every_python():
    """Pinned by name, not by behaviour: up to Python 3.10, which CI runs, the
    inherited three go through `cursor()`, so removing one fails nothing there. From
    3.11 they make a plain cursor of their own, past every bound."""
    written_out = vars(read_only_sqlite._BoundedConnection)
    assert {"execute", "executemany", "executescript"} <= written_out.keys()


def test_a_report_is_read_through_no_other_cursor(tmp_path):
    connection = read_only_connection(_database(tmp_path, SCHEMA_V2))
    try:
        with pytest.raises(ValueError):
            connection.cursor(sqlite3.Cursor)
    finally:
        connection.close()


# --- The deadline ---


@_each_way_to_execute
def test_a_read_past_the_deadline_is_stopped(tmp_path, monkeypatch, execute):
    _set_deadline(monkeypatch, 0.2)
    database = _database(tmp_path, SCHEMA_V2)
    connection = read_only_connection(database)
    try:
        with _Elapsed() as elapsed, pytest.raises(ReportQueryDeadlineExceeded):
            execute(connection, _ENDLESS_QUERY).fetchall()
    finally:
        connection.close()
    assert elapsed.seconds < _PROMPT_SECONDS

    # Another connection, as the next request opens, starts afresh.
    afresh = read_only_connection(database)
    try:
        assert execute(afresh, "SELECT count(*) FROM operations").fetchone() == (0,)
    finally:
        afresh.close()


_FETCHES: Dict[str, Callable[[sqlite3.Cursor], object]] = {
    "fetchone": lambda cursor: (cursor.fetchone(), cursor.fetchone()),
    "fetchmany": lambda cursor: cursor.fetchmany(5),
    "fetchmany-by-arraysize": lambda cursor: (cursor.fetchmany(), cursor.fetchmany()),
    "fetchall": lambda cursor: cursor.fetchall(),
    "iteration": list,
    "next": lambda cursor: (next(cursor), next(cursor)),
}


@_each_way_to_execute
@pytest.mark.parametrize("fetch", _FETCHES.values(), ids=_FETCHES.keys())
def test_a_fetch_past_the_deadline_is_stopped(tmp_path, monkeypatch, execute, fetch):
    """The statement returns at once; it is the fetch that never would."""
    _set_deadline(monkeypatch, 0.2)
    connection = read_only_connection(_database(tmp_path, SCHEMA_V2))
    try:
        cursor = execute(connection, _ENDLESS_AFTER_A_ROW)
        with _Elapsed() as elapsed, pytest.raises(ReportQueryDeadlineExceeded):
            fetch(cursor)
    finally:
        connection.close()
    assert elapsed.seconds < _PROMPT_SECONDS


def test_a_slow_read_that_ends_inside_the_deadline_is_answered(tmp_path):
    connection = read_only_connection(_database(tmp_path, SCHEMA_V2))
    rows = 3_000_000
    try:
        # Dozens of checks of the deadline, none of which stops it.
        counted = connection.execute(
            f"WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r "
            f"WHERE n < {rows}) SELECT count(*) FROM r"
        ).fetchone()
    finally:
        connection.close()
    assert counted == (rows,)


@pytest.fixture
def stepped_clock(monkeypatch):
    """A clock that moves only when told to, asked about at every instruction."""
    now = [0.0]
    monkeypatch.setattr(read_only_sqlite, "_clock", lambda: now[0])
    monkeypatch.setattr(read_only_sqlite, "_PROGRESS_CHECK_INSTRUCTIONS", 1)
    return now


_THREE_OPERATIONS = (
    SCHEMA_V2 + "INSERT INTO operations (operation_id) VALUES (1), (2), (3);"
)


def test_time_spent_outside_sqlite_is_not_counted(tmp_path, stepped_clock):
    connection = read_only_connection(_database(tmp_path, _THREE_OPERATIONS))
    read = []
    try:
        for (operation_id,) in connection.execute(
            "SELECT operation_id FROM operations ORDER BY operation_id"
        ):
            read.append(operation_id)
            # The reader takes its time over each row, as a replay parsing a graph does.
            stepped_clock[0] += 10 * read_only_sqlite.REPORT_QUERY_SECONDS
            # As the watchdog would see it, between rows: no call into SQLite running.
            assert connection.budget.out_of_time() is False
    finally:
        connection.close()
    assert read == [1, 2, 3]


def _connection_whose_statements_cost(
    database: Path, stepped_clock: List[float], share: float
) -> sqlite3.Connection:
    """A connection where SQL's `spend()` takes `share` of the deadline inside SQLite."""
    connection = read_only_connection(database)

    def spend() -> int:
        stepped_clock[0] += share * read_only_sqlite.REPORT_QUERY_SECONDS
        return 1

    connection.create_function("spend", 0, spend)
    return connection


@_each_way_to_execute
def test_the_deadline_is_one_connections_across_its_statements(
    tmp_path, stepped_clock, execute
):
    database = _database(tmp_path, SCHEMA_V2)
    connection = _connection_whose_statements_cost(database, stepped_clock, 0.4)
    try:
        # Two statements fit; none of them alone is past the deadline.
        assert execute(connection, "SELECT spend()").fetchall() == [(1,)]
        assert execute(connection, "SELECT spend()").fetchall() == [(1,)]
        with pytest.raises(ReportQueryDeadlineExceeded):
            for _statement in range(2):
                execute(connection, "SELECT spend()").fetchall()
    finally:
        connection.close()

    afresh = _connection_whose_statements_cost(database, stepped_clock, 0.4)
    try:
        assert execute(afresh, "SELECT spend()").fetchall() == [(1,)]
    finally:
        afresh.close()


def test_the_deadline_counts_each_row_of_an_iteration(tmp_path, stepped_clock):
    database = _database(
        tmp_path,
        SCHEMA_V2 + "INSERT INTO operations (operation_id) VALUES (1), (2), (3), (4);",
    )
    connection = _connection_whose_statements_cost(database, stepped_clock, 0.4)
    read = []
    try:
        with pytest.raises(ReportQueryDeadlineExceeded):
            for row in connection.execute("SELECT spend() FROM operations"):
                read.append(row)
    finally:
        connection.close()
    assert 1 <= len(read) < 4


@pytest.mark.parametrize("batch_rows", [1, 1000], ids=["row-by-row", "in-batches"])
def test_a_streamed_read_yields_every_row_in_order(tmp_path, batch_rows):
    """Two and a half batches: a stream that stopped at its first `fetchmany`, or
    lost the last short one, would show."""
    inserted = list(range(2500))
    database = _database(
        tmp_path,
        SCHEMA_V2
        + "INSERT INTO operations (operation_id) VALUES "
        + ", ".join(f"({operation_id})" for operation_id in inserted)
        + ";",
    )
    runner = LocalQueryRunner(connection=read_only_connection(database))
    try:
        rows = runner.iter_query(
            "SELECT operation_id FROM operations ORDER BY operation_id",
            batch_rows=batch_rows,
        )
        assert [operation_id for (operation_id,) in rows] == inserted
    finally:
        runner.connection.close()


def test_a_database_the_app_wrote_is_read_without_a_deadline(tmp_path, monkeypatch):
    _stop_every_read(monkeypatch)
    database = _database(tmp_path, "CREATE TABLE meta (key TEXT, value TEXT);")

    for connection in (
        read_only_connection(database, deadline=False),
        # The NPE index: reading a large local trace's timesteps may take longer.
        npe_index._open_index(database),
    ):
        try:
            assert connection.execute("SELECT count(*) FROM meta").fetchone() == (0,)
        finally:
            connection.close()


def test_the_hosted_deadline_leaves_a_request_half_its_workers_timeout():
    assert (
        read_only_sqlite.HOSTED_REPORT_QUERY_SECONDS
        <= float(DefaultConfig.GUNICORN_TIMEOUT) / 2
    )
    assert (
        read_only_sqlite.HOSTED_REPORT_QUERY_SECONDS
        < read_only_sqlite.REPORT_QUERY_SECONDS
    )


@pytest.mark.parametrize(
    "argv, env_args, seconds",
    [
        # As the `ttnn-visualizer` command starts it.
        (
            ["/venv/bin/gunicorn", "-t", "60", "-k", "gevent", "app:create_app()"],
            "",
            30.0,
        ),
        # Started by hand, on gunicorn's own default.
        (["gunicorn", "-k", "gevent", "app:create_app()"], "", Timeout.default / 2),
        (["gunicorn", "--timeout=20", "app"], "", 10.0),
        (["/venv/lib/gunicorn/__main__.py", "-t", "20", "app"], "", 10.0),
        (["gunicorn", "app"], "--timeout 40", 20.0),
        # The command line wins over the environment, as in gunicorn.
        (["gunicorn", "-t", "24", "app"], "--timeout 100", 12.0),
        (
            ["gunicorn", "-t", "0", "app"],
            "",
            read_only_sqlite.HOSTED_REPORT_QUERY_SECONDS,
        ),
        # Not a gunicorn worker, such as `flask run`.
        (["flask", "run"], "", read_only_sqlite.HOSTED_REPORT_QUERY_SECONDS),
    ],
    ids=[
        "cli",
        "gunicorn-default",
        "argv",
        "python-m",
        "env",
        "argv-over-env",
        "off",
        "not-gunicorn",
    ],
)
def test_the_hosted_deadline_is_half_the_timeout_the_worker_runs_with(
    monkeypatch, argv, env_args, seconds
):
    """A worker silent past its timeout is killed, whatever `GUNICORN_TIMEOUT` says:
    only the `ttnn-visualizer` command passes that on."""
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("GUNICORN_CMD_ARGS", env_args)
    read_only_sqlite._gunicorn_worker_timeout.cache_clear()
    try:
        assert read_only_sqlite._hosted_query_seconds() == seconds
    finally:
        read_only_sqlite._gunicorn_worker_timeout.cache_clear()


@pytest.mark.parametrize(
    "server_mode, deadline, status",
    [
        (True, "HOSTED_REPORT_QUERY_SECONDS", HTTPStatus.SERVICE_UNAVAILABLE),
        (False, "REPORT_QUERY_SECONDS", HTTPStatus.SERVICE_UNAVAILABLE),
        # Each has its own: the hosted app's is not a local install's.
        (False, "HOSTED_REPORT_QUERY_SECONDS", HTTPStatus.OK),
        (True, "REPORT_QUERY_SECONDS", HTTPStatus.OK),
    ],
    ids=["hosted", "local", "local-not-hosted's", "hosted-not-local's"],
)
def test_a_route_answers_a_read_stopped_at_its_deadline(
    app, client, make_report, monkeypatch, server_mode, deadline, status
):
    app.config["SERVER_MODE"] = server_mode
    instance_id = make_report()
    monkeypatch.setattr(read_only_sqlite, deadline, -1.0)
    monkeypatch.setattr(read_only_sqlite, "_PROGRESS_CHECK_INSTRUCTIONS", 1)

    response = client.get("/api/operations", query_string={"instanceId": instance_id})

    assert response.status_code == status
    if status != HTTPStatus.OK:
        assert (
            response.get_json()["error"] == ReportQueryDeadlineExceeded.DEFAULT_MESSAGE
        )


# --- One instruction that is most of a read, and a damaged database ---


def test_a_count_over_a_shared_subtree_is_stopped(tmp_path, monkeypatch):
    """`COUNT(*)` is one instruction, so the progress handler is never asked: it is the
    watchdog that ends this."""
    database = tmp_path / "db.sqlite"
    assert write_shared_subtree_database(database) > 10**12
    assert database.stat().st_size < 32 * 1024
    _set_deadline(monkeypatch, 0.3)

    connection = read_only_connection(database)
    try:
        with _Elapsed() as elapsed, pytest.raises(ReportQueryDeadlineExceeded):
            connection.execute("SELECT COUNT(*) FROM operations").fetchone()
    finally:
        connection.close()
    assert elapsed.seconds < _PROMPT_SECONDS


def test_a_read_that_returns_while_the_watchdog_asks_is_not_past_its_deadline(
    monkeypatch,
):
    """The watchdog asks from its own thread, and the reading thread clears `entered`
    as its call into SQLite returns: here, while the watchdog looks at the clock."""
    budget = read_only_sqlite._QueryBudget()
    budget.limit = 1.0
    budget.entered = 0.0

    def _clock_as_the_read_returns() -> float:
        budget.entered = None
        return 100.0

    monkeypatch.setattr(read_only_sqlite, "_clock", _clock_as_the_read_returns)

    assert budget.out_of_time() is True


# The slots themselves, which the properties below stand in front of.
_ENTERED = vars(read_only_sqlite._QueryBudget)["entered"]
_SPENT = vars(read_only_sqlite._QueryBudget)["spent"]


class _CallEndsAsEnteredIsRead(read_only_sqlite._QueryBudget):
    """A budget whose running call ends, on the reading thread, just after the
    watchdog has read when it began."""

    __slots__ = ()

    @property  # type: ignore[override]
    def entered(self):
        began = _ENTERED.__get__(self)
        if began is not None:
            self.end_call(began)
        return began

    @entered.setter
    def entered(self, value):
        _ENTERED.__set__(self, value)


def test_a_call_that_ends_while_the_watchdog_asks_is_not_counted_twice(monkeypatch):
    """A 20 s call ends between the watchdog's reads of `spent` and `entered`: counted
    as running and as spent, it would look like 40 s and stop every later read."""
    monkeypatch.setattr(read_only_sqlite, "_clock", lambda: 20.0)
    budget = _CallEndsAsEnteredIsRead()
    budget.limit = 30.0
    budget.entered = 0.0

    assert budget.out_of_time() is False
    assert budget.spent == 20.0


class _RecordsEnteredAsSpentGrows(read_only_sqlite._QueryBudget):
    __slots__ = ("seen",)

    @property  # type: ignore[override]
    def spent(self):
        return _SPENT.__get__(self)

    @spent.setter
    def spent(self, value):
        if value:
            self.seen.append(self.entered)
        _SPENT.__set__(self, value)


def test_a_call_leaves_entered_before_it_adds_to_spent(tmp_path):
    """The order `out_of_time` relies on, for each way a read is timed: a statement,
    a fetch and a row of an iteration."""
    connection = read_only_connection(_database(tmp_path, "CREATE TABLE t (x);"))
    try:
        budget = connection.budget = _RecordsEnteredAsSpentGrows()
        budget.seen = []
        cursor = connection.execute("SELECT 1 UNION ALL SELECT 2")
        cursor.fetchone()
        next(cursor)
    finally:
        connection.close()
    assert len(budget.seen) > 3
    assert set(budget.seen) == {None}


def test_the_watchdog_outlives_a_connection_it_cannot_check(monkeypatch):
    """Whatever goes wrong checking one connection, the next is still checked."""
    checked = []

    class _Budget:
        entered = 0.0

        def __init__(self, fails: bool) -> None:
            self._fails = fails

        def out_of_time(self) -> bool:
            checked.append(self._fails)
            if self._fails:
                raise TypeError("as the race once raised")
            return True

    class _Connection:
        def __init__(self, fails: bool) -> None:
            self.budget = _Budget(fails)
            self.interrupted = False

        def interrupt(self) -> None:
            self.interrupted = True

    failing, overdue = _Connection(fails=True), _Connection(fails=False)
    monkeypatch.setattr(
        read_only_sqlite,
        "_watched",
        {1: lambda: failing, 2: lambda: overdue},
    )

    class _Stop(Exception):
        pass

    ticks = []

    def _sleep(_seconds: float) -> None:
        if len(ticks) == 2:
            raise _Stop
        ticks.append(1)

    with pytest.raises(_Stop):
        read_only_sqlite._interrupt_overdue_reads(_sleep)

    # Both connections, on both ticks: the failure ended neither the pass nor the loop.
    assert checked == [True, False, True, False]
    assert overdue.interrupted


def test_the_watchdog_is_not_a_greenlet(tmp_path):
    """Under the hosted app's gevent worker a greenlet waits for the read it is there
    to stop. In a process of its own, as patching threads cannot be undone."""
    database = tmp_path / "db.sqlite"
    write_shared_subtree_database(database)
    script = (
        "from gevent import monkey; monkey.patch_all()\n"
        "import sys\n"
        "from pathlib import Path\n"
        "from ttnn_visualizer import read_only_sqlite\n"
        "from ttnn_visualizer.exceptions import ReportQueryDeadlineExceeded\n"
        "read_only_sqlite.REPORT_QUERY_SECONDS = 0.3\n"
        "connection = read_only_sqlite.read_only_connection(Path(sys.argv[1]))\n"
        "try:\n"
        "    connection.execute('SELECT COUNT(*) FROM operations').fetchone()\n"
        "except ReportQueryDeadlineExceeded:\n"
        "    print('stopped')\n"
    )

    finished = subprocess.run(
        [sys.executable, "-c", script, str(database)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert finished.stdout.strip() == "stopped", finished.stderr


def test_the_overflow_fixture_reads_as_far_more_than_its_file_holds(tmp_path):
    """Pins the fixture: the name is as long as the cell says, from three pages."""
    database = tmp_path / "db.sqlite"
    declared = write_overflow_cycle_database(database, declared_bytes=5_000_000)
    connection = sqlite3.connect(database)
    try:
        (name,) = connection.execute("SELECT name FROM operations").fetchone()
    finally:
        connection.close()
    assert len(name) == declared > 300 * database.stat().st_size


_DAMAGED = {
    "shared-subtree": write_shared_subtree_database,
    "overflow-cycle": write_overflow_cycle_database,
}
_each_damaged = pytest.mark.parametrize(
    "write_damaged", _DAMAGED.values(), ids=_DAMAGED.keys()
)


@_each_damaged
def test_a_damaged_database_is_refused_without_reading_what_it_claims(
    tmp_path, write_damaged
):
    database = tmp_path / "db.sqlite"
    write_damaged(database)
    connection = read_only_connection(database, immutable=True)
    try:
        with _Elapsed() as elapsed, pytest.raises(ReportDatabaseRefused) as refused:
            refuse_a_damaged_database(connection)
    finally:
        connection.close()
    assert str(refused.value) == ReportDatabaseRefused.DAMAGED_MESSAGE
    assert elapsed.seconds < _PROMPT_SECONDS


@_each_damaged
def test_a_hosted_upload_of_a_damaged_database_is_refused_and_discarded(
    app, client, tmp_path, write_damaged
):
    app.config["SERVER_MODE"] = True
    database = tmp_path / "db.sqlite"
    write_damaged(database)

    with _Elapsed() as elapsed:
        response = _upload(client, "mine", database.read_bytes())

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.get_json()["error"] == ReportDatabaseRefused.DAMAGED_MESSAGE
    assert elapsed.seconds < _PROMPT_SECONDS
    _assert_discarded(app, client, "mine")


def _check_uploads_as_under_gevent(monkeypatch) -> List[int]:
    """The threads each upload's page check runs on, with gevent taken as running."""
    from gevent import monkey

    monkeypatch.setattr(monkey, "is_module_patched", lambda name: name == "threading")
    checked_on = []
    execute = read_only_sqlite._BoundedConnection.execute

    def _recording(self, sql, *args):
        if "quick_check" in sql:
            checked_on.append(threading.get_ident())
        return execute(self, sql, *args)

    monkeypatch.setattr(read_only_sqlite._BoundedConnection, "execute", _recording)
    return checked_on


@_each_damaged
def test_under_gevent_a_hosted_upload_is_checked_on_another_thread(
    app, client, tmp_path, monkeypatch, write_damaged
):
    """The pass over the whole file leaves the worker's hub free to serve the rest,
    and the connection it shares with the measure can be used there."""
    checked_on = _check_uploads_as_under_gevent(monkeypatch)
    app.config["SERVER_MODE"] = True
    database = tmp_path / "db.sqlite"
    write_damaged(database)

    response = _upload(client, "mine", database.read_bytes())

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.get_json()["error"] == ReportDatabaseRefused.DAMAGED_MESSAGE
    assert len(checked_on) == 1
    assert checked_on[0] != threading.get_ident()
    _assert_discarded(app, client, "mine")


def test_under_gevent_a_sound_hosted_upload_is_measured_after_its_check(
    app, client, tmp_path, monkeypatch
):
    """The measure reads on the request's thread through the connection the check
    used on another."""
    checked_on = _check_uploads_as_under_gevent(monkeypatch)
    app.config["SERVER_MODE"] = True

    response = _upload(client, "mine", _database(tmp_path, SCHEMA_V2).read_bytes())

    assert response.status_code == HTTPStatus.OK
    assert len(checked_on) == 1
    assert checked_on[0] != threading.get_ident()


def test_a_hosted_upload_holding_a_view_is_refused_and_discarded(app, client, tmp_path):
    app.config["SERVER_MODE"] = True
    database = _database(tmp_path, _ENDLESS_OPERATIONS)

    with _Elapsed() as elapsed:
        response = _upload(client, "mine", database.read_bytes())

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.get_json()["error"] == ReportDatabaseRefused.DEFAULT_MESSAGE
    assert elapsed.seconds < _PROMPT_SECONDS
    _assert_discarded(app, client, "mine")


def test_a_hosted_upload_stopped_at_the_deadline_is_refused_and_discarded(
    app, client, tmp_path, monkeypatch
):
    app.config["SERVER_MODE"] = True
    database = _database(tmp_path, SCHEMA_V2)
    _stop_every_read(monkeypatch)

    response = _upload(client, "mine", database.read_bytes())

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.get_json()["error"] == ReportQueryDeadlineExceeded.DEFAULT_MESSAGE
    _assert_discarded(app, client, "mine")


def test_a_local_upload_holding_a_view_is_kept_and_its_reads_refused(
    app, client, tmp_path
):
    """Only the hosted app checks an upload; a local one is its user's own to read."""
    app.config["SERVER_MODE"] = False
    database = _database(tmp_path, _ENDLESS_OPERATIONS)

    uploaded = _upload(client, "mine", database.read_bytes())
    read = client.get("/api/operations", query_string={"instanceId": "mine"})

    assert uploaded.status_code == HTTPStatus.OK
    assert read.status_code == HTTPStatus.CONFLICT


# --- What must still be read ---


@pytest.mark.parametrize(
    "archive_path", DEMO_REPORT_ARCHIVES, ids=lambda path: path.name
)
def test_the_demo_reports_are_read(archive_path, tmp_path):
    with zipfile.ZipFile(archive_path) as archive:
        databases = [name for name in archive.namelist() if name.endswith("/db.sqlite")]
        assert databases
        for name in databases:
            connection = read_only_connection(Path(archive.extract(name, tmp_path)))
            try:
                refuse_a_damaged_database(connection)
                with DatabaseQueries(connection=connection) as db:
                    assert list(db.query_devices())
                    assert list(db.query_operations())
                    assert list(db.query_tensors())
            finally:
                connection.close()
