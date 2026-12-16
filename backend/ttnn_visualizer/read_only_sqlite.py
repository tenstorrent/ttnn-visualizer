# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The one way this app opens a SQLite file it did not write.

A report's database is untrusted input: an upload, a synced folder, or one a colleague
sent. Everything that reads one opens it here, so the rule cannot drift between copies.
"""

import logging
import sqlite3
from pathlib import Path
from typing import Any, Collection

logger = logging.getLogger(__name__)

# What SQLite names the files it keeps beside a database: the rollback journal, the
# write-ahead log and the index over that log.
SQLITE_SIDE_FILE_SUFFIXES = ("-journal", "-wal", "-shm")


def remove_stale_side_files(
    fresh_copy: Path, arrived_with_it: Collection[Path]
) -> None:
    """Remove the side files an earlier copy of ``fresh_copy`` left beside it.

    A sync or upload that brings a newer copy of a database overwrites the files it
    carries and leaves the rest. Opened read-write, SQLite cleared those itself on the
    first read; a read-only open cannot, so they would outlive the copy they belong to:

    - a ``-wal`` from the earlier copy is read over the new database, which then shows
      the old rows;
    - a ``-journal`` from it makes every read fail (``ReportDatabaseNeedsRecovery``).

    One that came with this copy (``arrived_with_it``) belongs to it and stays. Applied
    to any file, as SQLite names side files after whatever the database is called.
    """
    for suffix in SQLITE_SIDE_FILE_SUFFIXES:
        side_file = fresh_copy.with_name(f"{fresh_copy.name}{suffix}")
        if side_file in arrived_with_it:
            continue
        try:
            # A link is removed, never followed.
            side_file.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            logger.warning("Could not remove stale %s: %s", side_file, error)
        else:
            logger.info("Removed %s, left by an earlier copy", side_file)


def read_only_connection(
    db_file: Path, immutable: bool = False, **connect_kwargs: Any
) -> sqlite3.Connection:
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

    ``immutable`` also skips locking and change detection, so SQLite reads the database
    file alone and writes nothing beside it, not even a WAL database's index. Only for
    a file nothing else writes, such as an upload being checked.

    Percent-encoded by ``as_uri()``: a ``#`` or ``?`` in a folder name would otherwise
    end the path early, and SQLite would open a different file, read-write.
    """
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    return sqlite3.connect(
        f"{db_file.absolute().as_uri()}?{query}", uri=True, **connect_kwargs
    )
