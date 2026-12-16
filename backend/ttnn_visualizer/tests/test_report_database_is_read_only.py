# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A memory report's database is opened read-only, because a report is untrusted.

Opened read-write, SQLite rolls back a hot journal it finds beside the database and
then deletes the file that journal names as its super-journal: an uploaded
``db.sqlite-journal`` deleted any file the server could.
"""

import ast
import os
import shutil
import sqlite3
import struct
from http import HTTPStatus
from pathlib import Path
from unittest.mock import Mock

import pytest
from ttnn_visualizer.exceptions import ReportDatabaseNeedsRecovery
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.queries import DatabaseQueries, LocalQueryRunner
from ttnn_visualizer.read_only_sqlite import read_only_connection

_PAGE_SIZE = 4096
_SECTOR_SIZE = 512
_JOURNAL_MAGIC = bytes([0xD9, 0xD5, 0x05, 0xF9, 0x20, 0xA1, 0x63, 0xD7])
# The page holding SQLite's lock bytes, which a super-journal record is filed under.
_PENDING_BYTE_PAGE = (0x40000000 // _PAGE_SIZE) + 1


def _report_database(directory: Path) -> Path:
    directory.mkdir()
    database = directory / "db.sqlite"
    connection = sqlite3.connect(database)
    try:
        connection.execute(f"PRAGMA page_size={_PAGE_SIZE}")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("CREATE TABLE operations (id INTEGER)")
        connection.execute("INSERT INTO operations VALUES (1)")
        connection.commit()
    finally:
        connection.close()
    return database


def _write_hot_journal_naming(database: Path, super_journal: Path) -> Path:
    """A journal with no page records whose trailer names `super_journal`."""
    page_count = database.stat().st_size // _PAGE_SIZE
    header = _JOURNAL_MAGIC + struct.pack(
        ">IIIII", 0, 0x1234, page_count, _SECTOR_SIZE, _PAGE_SIZE
    )
    name = str(super_journal.resolve()).encode()
    trailer = (
        struct.pack(">I", _PENDING_BYTE_PAGE)
        + name
        + struct.pack(">II", len(name), sum(name))
        + _JOURNAL_MAGIC
    )
    journal = Path(f"{database}-journal")
    journal.write_bytes(header.ljust(_SECTOR_SIZE, b"\0") + trailer)
    return journal


def _instance_for(database: Path) -> Mock:
    instance = Mock()
    instance.profiler_path = str(database)
    instance.remote_connection = None
    return instance


def test_the_journal_fixture_deletes_its_target_when_opened_read_write(tmp_path):
    """Pins the fixture: without this, the test below could pass on a dud journal."""
    database = _report_database(tmp_path / "report")
    victim = tmp_path / "victim.txt"
    victim.write_text("another tenant's data")
    _write_hot_journal_naming(database, victim)

    connection = sqlite3.connect(database)
    try:
        connection.execute("SELECT * FROM operations").fetchall()
    finally:
        connection.close()

    assert not victim.exists()


def test_a_hot_journal_beside_a_report_deletes_nothing(tmp_path):
    database = _report_database(tmp_path / "report")
    victim = tmp_path / "victim.txt"
    victim.write_text("another tenant's data")
    journal = _write_hot_journal_naming(database, victim)

    with DatabaseQueries(instance=_instance_for(database)) as queries:
        with pytest.raises(ReportDatabaseNeedsRecovery):
            queries.query_runner.execute_query("SELECT * FROM operations")
        with pytest.raises(ReportDatabaseNeedsRecovery):
            list(queries.query_runner.iter_query("SELECT * FROM operations"))

    assert victim.read_text() == "another tenant's data"
    assert journal.exists()


# The metadata route is the one that matters most: a 422 from it is read by the frontend
# as a legacy report that still opens.
@pytest.mark.parametrize("route", ["/api/operations", "/api/report-metadata"])
def test_a_route_answers_a_hot_journal_with_a_409_that_says_what_to_do(
    app, client, tmp_path, route
):
    """Not a 500: a report copied while its run was still writing looks like this."""
    database = _report_database(tmp_path / "report")
    victim = tmp_path / "victim.txt"
    victim.write_text("another tenant's data")
    _write_hot_journal_naming(database, victim)
    with app.app_context():
        db.session.add(
            InstanceTable(
                instance_id="hot-journal",
                active_report={},
                profiler_path=str(database),
            )
        )
        db.session.commit()

    response = client.get(route, query_string={"instanceId": "hot-journal"})

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.get_json() == {"error": ReportDatabaseNeedsRecovery.DEFAULT_MESSAGE}
    # The body reaches untrusted callers on a hosted server.
    assert str(tmp_path) not in response.get_data(as_text=True)
    assert victim.exists()


def test_a_report_database_cannot_be_written_through_its_connection(tmp_path):
    database = _report_database(tmp_path / "report")

    with DatabaseQueries(instance=_instance_for(database)) as queries:
        assert queries.query_runner.execute_query("SELECT * FROM operations") == [(1,)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            queries.query_runner.connection.execute("INSERT INTO operations VALUES (2)")


def test_a_report_written_in_wal_mode_is_still_read(tmp_path):
    """Beside a live writer, rows can live only in the WAL."""
    database = _report_database(tmp_path / "report")
    writer = sqlite3.connect(database)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO operations VALUES (2)")
        writer.commit()
        assert Path(f"{database}-wal").stat().st_size > 0

        with DatabaseQueries(instance=_instance_for(database)) as queries:
            rows = queries.query_runner.execute_query("SELECT * FROM operations")
    finally:
        writer.close()

    assert rows == [(1,), (2,)]


def test_a_connection_the_caller_supplied_keeps_its_own_errors(tmp_path):
    """Only a database the runner opened itself is known to be a read-only report."""
    database = _report_database(tmp_path / "report")
    connection = read_only_connection(database)
    try:
        runner = LocalQueryRunner(connection=connection)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            runner.execute_query("INSERT INTO operations VALUES (2)")
    finally:
        connection.close()


def test_a_folder_name_with_uri_characters_still_opens_its_own_database(tmp_path):
    """Unencoded, `?` and `#` end the path early and SQLite opens another file."""
    database = _report_database(tmp_path / "run #2?mode=rwc")

    connection = read_only_connection(database)
    try:
        assert connection.execute("SELECT * FROM operations").fetchall() == [(1,)]
    finally:
        connection.close()


def _wal_report_copied_mid_run(tmp_path: Path, *, with_wal: bool) -> Path:
    """A WAL-mode report as a copy taken mid-run leaves it: no writer, no `-shm`."""
    source = _report_database(tmp_path / "source")
    writer = sqlite3.connect(source)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO operations VALUES (2)")
        writer.commit()
        copy = tmp_path / "copy"
        copy.mkdir()
        shutil.copy(source, copy / "db.sqlite")
        if with_wal:
            shutil.copy(f"{source}-wal", copy / "db.sqlite-wal")
    finally:
        writer.close()
    return copy / "db.sqlite"


def test_a_copied_wal_report_is_read_from_its_wal_without_the_shm(tmp_path):
    """Why an upload keeps `-wal` and may refuse `-shm`: SQLite rebuilds the index."""
    database = _wal_report_copied_mid_run(tmp_path, with_wal=True)

    with DatabaseQueries(instance=_instance_for(database)) as queries:
        rows = queries.query_runner.execute_query("SELECT * FROM operations")

    assert rows == [(1,), (2,)]


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes to a read-only folder",
)
def test_a_wal_report_in_a_folder_the_server_cannot_write_to_needs_recovery(tmp_path):
    """SQLite has to create `-shm` beside a WAL-mode database before it can read it."""
    database = _wal_report_copied_mid_run(tmp_path, with_wal=False)
    database.parent.chmod(0o555)
    try:
        with DatabaseQueries(instance=_instance_for(database)) as queries:
            with pytest.raises(ReportDatabaseNeedsRecovery):
                queries.query_runner.execute_query("SELECT * FROM operations")
    finally:
        database.parent.chmod(0o755)


# The files this app writes itself, and so may open read-write.
_MAY_CALL_SQLITE_CONNECT = {"read_only_sqlite.py", "utils.py", "npe_index.py"}


def test_reports_are_opened_only_through_the_read_only_helper():
    """A bare `sqlite3.connect` on a report is the bug; nothing else would catch one."""
    backend = Path(__file__).parent.parent
    offenders = []

    for path in sorted(backend.rglob("*.py")):
        relative = path.relative_to(backend)
        if relative.parts[0] == "tests" or str(relative) in _MAY_CALL_SQLITE_CONNECT:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            # `sqlite3.connect(…)`, or a bare `connect(…)` imported from sqlite3.
            is_connect = isinstance(node, ast.Call) and (
                (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "connect"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "sqlite3"
                )
                or (isinstance(node.func, ast.Name) and node.func.id == "connect")
            )
            if is_connect:
                offenders.append(f"{relative}:{node.lineno}")

    assert (
        offenders == []
    ), "open a report with read_only_connection (read_only_sqlite.py): " + ", ".join(
        offenders
    )
