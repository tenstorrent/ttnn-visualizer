# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A memory report's database is opened read-only, because a report is untrusted.

Opened read-write, SQLite rolls back a hot journal it finds beside the database and
then deletes the file that journal names as its super-journal: an uploaded
``db.sqlite-journal`` deleted any file the server could.
"""

import sqlite3
import struct
from pathlib import Path
from unittest.mock import Mock

import pytest
from ttnn_visualizer.queries import DatabaseQueries, read_only_report_connection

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
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            queries.query_runner.execute_query("SELECT * FROM operations")

    assert victim.read_text() == "another tenant's data"
    assert journal.exists()


def test_a_report_database_cannot_be_written_through_its_connection(tmp_path):
    database = _report_database(tmp_path / "report")

    with DatabaseQueries(instance=_instance_for(database)) as queries:
        assert queries.query_runner.execute_query("SELECT * FROM operations") == [(1,)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            queries.query_runner.execute_query("INSERT INTO operations VALUES (2)")


def test_a_folder_name_with_uri_characters_still_opens_its_own_database(tmp_path):
    """Unencoded, `?` and `#` end the path early and SQLite opens another file."""
    database = _report_database(tmp_path / "run #2?mode=rwc")

    connection = read_only_report_connection(database)
    try:
        assert connection.execute("SELECT * FROM operations").fetchall() == [(1,)]
    finally:
        connection.close()
