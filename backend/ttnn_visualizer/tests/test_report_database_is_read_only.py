# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A memory report's database is opened read-only, because a report is untrusted.

Opened read-write, SQLite rolls back a hot journal it finds beside the database and
then deletes the file that journal names as its super-journal: an uploaded
``db.sqlite-journal`` deleted any file the server could.
"""

import ast
import logging
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
from http import HTTPStatus
from pathlib import Path
from unittest.mock import Mock

import pytest
from ttnn_visualizer.exceptions import (
    ReportDatabaseNeedsRecovery,
    UploadHoldsUnfinishedWrite,
)
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.queries import DatabaseQueries, LocalQueryRunner
from ttnn_visualizer.read_only_sqlite import (
    read_only_connection,
    remove_stale_side_files,
)

_TROUBLESHOOTING_DOCS = (
    Path(__file__).resolve().parents[3] / "docs" / "src" / "troubleshooting.md"
)
_DOCUMENTED_STEP_HEADING = "## A report was left part-way through a write"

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


def _hot_journal_header(database: Path) -> bytes:
    page_count = database.stat().st_size // _PAGE_SIZE
    header = _JOURNAL_MAGIC + struct.pack(
        ">IIIII", 0, 0x1234, page_count, _SECTOR_SIZE, _PAGE_SIZE
    )
    return header.ljust(_SECTOR_SIZE, b"\0")


def _write_hot_journal_of_an_interrupted_run(database: Path) -> Path:
    """What a writer killed mid-transaction leaves: a journal naming no other file."""
    journal = Path(f"{database}-journal")
    journal.write_bytes(_hot_journal_header(database))
    return journal


def _write_hot_journal_naming(database: Path, super_journal: Path) -> Path:
    """A journal with no page records whose trailer names `super_journal`."""
    name = str(super_journal.resolve()).encode()
    trailer = (
        struct.pack(">I", _PENDING_BYTE_PAGE)
        + name
        + struct.pack(">II", len(name), sum(name))
        + _JOURNAL_MAGIC
    )
    journal = Path(f"{database}-journal")
    journal.write_bytes(_hot_journal_header(database) + trailer)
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


@pytest.mark.parametrize(
    "refusal", [ReportDatabaseNeedsRecovery, UploadHoldsUnfinishedWrite]
)
def test_no_message_the_app_returns_carries_the_recovery_command(refusal):
    """A read-write open is only safe on a report from the reader's own run, and the
    app cannot tell: the command stays in the documentation, behind that condition."""
    message = refusal.DEFAULT_MESSAGE

    assert "sqlite3" not in message
    assert "python" not in message
    assert _DOCUMENTED_STEP_HEADING.removeprefix("## ") in message


def _documented_recovery_section() -> str:
    page = _TROUBLESHOOTING_DOCS.read_text(encoding="utf-8")
    _, found, section = page.partition(f"{_DOCUMENTED_STEP_HEADING}\n")
    assert found, f"{_TROUBLESHOOTING_DOCS.name} lost {_DOCUMENTED_STEP_HEADING!r}"
    return section.split("\n## ")[0]


def _documented_recovery_command() -> str:
    step = re.search(r'^python3 -c "([^"]+)"$', _documented_recovery_section(), re.M)
    assert step, "the documented recovery step lost its command"
    return step.group(1)


def test_the_documented_step_is_introduced_by_the_condition_that_makes_it_safe():
    section = _documented_recovery_section()

    condition = section.find(
        "Only for a report from your own run, on the machine that ran it."
    )
    assert 0 <= condition < section.find("python3 -c")


def test_the_documented_step_makes_an_interrupted_report_readable(tmp_path):
    """Copying such a report again copies its journal too, so the documentation gives
    the step that clears it: it is run here as written, where the report is."""
    database = _report_database(tmp_path / "report")
    journal = _write_hot_journal_of_an_interrupted_run(database)
    with DatabaseQueries(instance=_instance_for(database)) as queries:
        with pytest.raises(ReportDatabaseNeedsRecovery):
            queries.query_runner.execute_query("SELECT * FROM operations")

    subprocess.run(
        [sys.executable, "-c", _documented_recovery_command()],
        cwd=database.parent,
        check=True,
    )

    assert not journal.exists()
    with DatabaseQueries(instance=_instance_for(database)) as queries:
        assert queries.query_runner.execute_query("SELECT * FROM operations") == [(1,)]


def test_the_documented_step_creates_nothing_beside_a_database_of_another_name(
    tmp_path,
):
    """It names `db.sqlite`; where the journal belongs to another file it must fail
    rather than leave an empty database and the journal behind."""
    folder = tmp_path / "report"
    folder.mkdir()
    (folder / "x.sqlite-journal").write_bytes(b"journal")

    ran = subprocess.run(
        [sys.executable, "-c", _documented_recovery_command()],
        cwd=folder,
        capture_output=True,
        text=True,
        check=False,
    )

    assert ran.returncode != 0
    assert "unable to open database file" in ran.stderr
    assert [path.name for path in folder.iterdir()] == ["x.sqlite-journal"]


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


# Every `sqlite3.connect` call outside the tests, by file: the read-only helper's own,
# the instance database's path migration, and the NPE index the app builds (its
# temporary file, and one in memory). A new call anywhere changes a count.
_SQLITE_CONNECT_CALLS = {"read_only_sqlite.py": 1, "utils.py": 1, "npe_index.py": 2}


def _sqlite_connect_calls(tree: ast.AST) -> int:
    """Calls to `sqlite3.connect` in a module, under whatever name it was imported."""
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "sqlite3"
            }
        elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
            functions |= {
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "connect"
            }

    def is_connect(call: ast.Call) -> bool:
        called = call.func
        if isinstance(called, ast.Name):
            return called.id in functions
        return (
            isinstance(called, ast.Attribute)
            and called.attr == "connect"
            and isinstance(called.value, ast.Name)
            and called.value.id in modules
        )

    return sum(
        isinstance(node, ast.Call) and is_connect(node) for node in ast.walk(tree)
    )


@pytest.mark.parametrize(
    ("source", "calls"),
    [
        ("import sqlite3\nsqlite3.connect(p)", 1),
        ("import sqlite3 as sq\nsq.connect(p)", 1),
        ("from sqlite3 import connect\nconnect(p)", 1),
        ("from sqlite3 import connect as open_db\nopen_db(p)", 1),
        ("import sqlite3\nsocket.connect(p)\nconnect(p)", 0),
    ],
)
def test_the_connect_scan_sees_through_an_import_alias(source, calls):
    assert _sqlite_connect_calls(ast.parse(source)) == calls


def test_reports_are_opened_only_through_the_read_only_helper():
    """A bare `sqlite3.connect` on a report is the bug; nothing else would catch one."""
    backend = Path(__file__).parent.parent
    found = {}

    for path in sorted(backend.rglob("*.py")):
        relative = path.relative_to(backend)
        if relative.parts[0] == "tests":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if calls := _sqlite_connect_calls(tree):
            found[str(relative)] = calls

    assert found == _SQLITE_CONNECT_CALLS, (
        "open a report with read_only_connection (read_only_sqlite.py), "
        "not sqlite3.connect"
    )


# ---- side files an earlier copy left -------------------------------------------------


def test_a_wal_left_by_an_earlier_copy_is_not_read_with_the_new_database(tmp_path):
    """A read-only open never clears a `-wal`, so a re-sync or re-upload has to."""
    database = _wal_report_copied_mid_run(tmp_path, with_wal=True)
    with DatabaseQueries(instance=_instance_for(database)) as queries:
        assert queries.query_runner.execute_query("SELECT * FROM operations") == [
            (1,),
            (2,),
        ]
    assert Path(f"{database}-wal").exists()

    # The run finished and the report was copied again: one file, with every row.
    finished = _report_database(tmp_path / "finished")
    writer = sqlite3.connect(finished)
    writer.executemany("INSERT INTO operations VALUES (?)", [(2,), (3,), (4,)])
    writer.commit()
    writer.close()
    shutil.copy(finished, database)

    remove_stale_side_files(database, {database})

    assert sorted(path.name for path in database.parent.iterdir()) == ["db.sqlite"]
    with DatabaseQueries(instance=_instance_for(database)) as queries:
        rows = queries.query_runner.execute_query("SELECT * FROM operations")
    assert rows == [(1,), (2,), (3,), (4,)]


def test_a_side_file_that_arrived_with_the_copy_is_kept(tmp_path):
    database = tmp_path / "db.sqlite"
    wal, journal = tmp_path / "db.sqlite-wal", tmp_path / "db.sqlite-journal"
    for path in (database, wal, journal):
        path.write_bytes(b"x")

    remove_stale_side_files(database, {database, wal})

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "db.sqlite",
        "db.sqlite-wal",
    ]


def test_a_stale_side_file_that_is_a_link_is_removed_and_not_followed(tmp_path):
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("not the report's")
    report = tmp_path / "report"
    report.mkdir()
    database = report / "db.sqlite"
    database.write_bytes(b"x")
    (report / "db.sqlite-wal").symlink_to(elsewhere)

    remove_stale_side_files(database, {database})

    assert [path.name for path in report.iterdir()] == ["db.sqlite"]
    assert elsewhere.read_text() == "not the report's"


def test_a_stale_side_file_that_cannot_be_removed_is_logged_and_left(tmp_path, caplog):
    database = tmp_path / "db.sqlite"
    database.write_bytes(b"x")
    (tmp_path / "db.sqlite-journal").mkdir()

    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.read_only_sqlite"):
        remove_stale_side_files(database, {database})

    assert "Could not remove stale" in caplog.text
