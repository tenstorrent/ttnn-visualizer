# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The one way this app opens a SQLite file it did not write.

A report's database is untrusted input: an upload, a synced folder, or one a colleague
sent. Everything that reads one opens it here, so the rule cannot drift between copies.
"""

import sqlite3
from pathlib import Path
from typing import Any


def read_only_connection(db_file: Path, **connect_kwargs: Any) -> sqlite3.Connection:
    """Open a SQLite file read-only; never ``sqlite3.connect(path)`` on a report.

    Opened read-write, SQLite rolls back a ``-journal`` file left beside the database
    on the first read, then deletes whatever file that journal names as its
    super-journal, so a crafted journal removes any file this process can. ``mode=ro``
    refuses the rollback instead and the read fails (``ReportDatabaseNeedsRecovery``
    is what a route answers with).

    Read-only is about the database file, not the folder: a database in WAL mode
    still has its ``-wal`` and ``-shm`` files created beside it, and SQLite may remove
    a ``-wal`` it finds beside an empty database. Nothing outside the folder is
    touched. A read-only connection cannot checkpoint either, so a report with a
    ``-wal`` is recovered again by each connection that finds no other open. And
    ``mode=ro`` never creates the database itself, so probing a path cannot leave an
    empty file behind.

    Percent-encoded by ``as_uri()``: a ``#`` or ``?`` in a folder name would otherwise
    end the path early, and SQLite would open a different file, read-write.
    """
    return sqlite3.connect(
        f"{db_file.absolute().as_uri()}?mode=ro", uri=True, **connect_kwargs
    )
