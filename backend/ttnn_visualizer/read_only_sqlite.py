# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The one way this app opens a SQLite file it did not write.

A report's database is untrusted input: an upload, a synced folder, or one a colleague
sent. Everything that reads one opens it here, so the rule cannot drift between copies.
"""

import importlib
import logging
import math
import os
import re
import shlex
import sqlite3
import sys
import time
import weakref
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Collection, Dict, Optional, TypeVar

from flask import current_app, has_app_context
from ttnn_visualizer.exceptions import (
    ReportDatabaseRefused,
    ReportQueryDeadlineExceeded,
)

logger = logging.getLogger(__name__)

Result = TypeVar("Result")

# The most SQLite may work for one connection, across all its statements, under
# SERVER_MODE (`_hosted_query_seconds`). A route opens a connection per request, so
# this bounds what one request can make SQLite do: by default the hosted app is one
# worker, SQLite does not yield while it runs, and a worker silent past its timeout is
# killed with every request it holds. So the deadline is half the timeout the worker
# runs with, and at most this: the rest is the request's to build its answer, and the
# worker's to send the heartbeat a read held back. Time outside SQLite, such as
# parsing the rows read, is not counted.
#
# Measured on an M-series laptop, the slowest single read (every chunk of a legacy
# report, aggregated from `buffer_pages`) and all 21 unfiltered reads together took
# SQLite 3 s and 5 s on the largest demo report (63 MB), 12 s and 19 s at 257 MB, and
# 22 s and 32 s at 301 MB; no route makes them all in one request. So a legacy report
# past roughly 400 MB loses that one read here, where it used to answer inside the
# worker's timeout, and keeps the rest.
HOSTED_REPORT_QUERY_SECONDS = 30.0
# The same anywhere else: a local install, whose reports are its user's own, and the
# MCP tools. At 1.25 GB that slowest read took SQLite 55 s, so this is twice the
# longest read seen. It is there to end a read that never would, not to hurry one.
REPORT_QUERY_SECONDS = 120.0
# SQLite asks whether to stop every this many of its virtual machine's instructions,
# about 5 ms of work. Each ask takes the GIL back, which waits on any other thread
# running Python, so asking ten times as often made a read twelve times slower
# beside one busy thread and cost nothing less without.
_PROGRESS_CHECK_INSTRUCTIONS = 100_000
# How often the watchdog looks for a read past its deadline.
_WATCHDOG_TICK_SECONDS = 0.25
# Patched by tests.
_clock = time.monotonic

# What a report's schema may hold, by `sqlite_master.type`, and how the SQL of each
# begins. SQLite builds an object from the SQL, whatever `type` says beside it, so both
# are checked. An index SQLite made for a constraint has no SQL.
_ALLOWED_SCHEMA_SQL = {
    "table": re.compile(r"\s*CREATE\s+TABLE\b", re.IGNORECASE),
    "index": re.compile(r"\s*CREATE\s+(UNIQUE\s+)?INDEX\b", re.IGNORECASE),
}
# A column computed from an expression, stored (3) or not (2): reading one runs the
# expression, and one instruction of it can take a second (`hex(zeroblob(...))`).
_GENERATED_COLUMNS = (
    "SELECT 1 FROM sqlite_master AS m, pragma_table_xinfo(m.name) AS x "
    "WHERE m.type = 'table' AND x.hidden IN (2, 3) LIMIT 1"
)
# As much of an uploader's name for a schema object as the log keeps.
_LOGGED_NAME_CHARACTERS = 80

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


class _QueryBudget:
    """The time SQLite has worked for one connection, and whether that ran out."""

    __slots__ = ("entered", "exceeded", "limit", "spent")

    def __init__(self) -> None:
        self.limit = math.inf
        self.spent = 0.0
        self.entered: Optional[float] = None
        self.exceeded = False

    def out_of_time(self) -> bool:
        # The watchdog asks from its own thread while the reading thread ends a call
        # (`end_call`), so each is read once, `spent` first. A call that ends between
        # the two reads is then missed by this one check, never counted twice: `entered` is cleared before `spent`
        # grows, so a later `spent` would count it twice, with `running`.
        spent = self.spent
        entered = self.entered
        running = 0.0 if entered is None else _clock() - entered
        if spent + running > self.limit:
            self.exceeded = True
        return self.exceeded

    def end_call(self, entered: float) -> None:
        """Count the call into SQLite that began at ``entered`` as spent: `entered`
        is cleared first, for `out_of_time`."""
        self.entered = None
        self.spent += _clock() - entered


class _BoundedCursor(sqlite3.Cursor):
    """A cursor whose every call into SQLite is counted against its connection's
    budget, and whose connection checks the schema before its first statement."""

    connection: "_BoundedConnection"

    def execute(self, sql: str, parameters: Any = (), /) -> "_BoundedCursor":
        self.connection.prepare_for_reads()
        return self.connection.timed(super().execute, sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> "_BoundedCursor":
        self.connection.prepare_for_reads()
        return self.connection.timed(super().executemany, sql, parameters)

    def executescript(self, script: str, /) -> sqlite3.Cursor:
        self.connection.prepare_for_reads()
        return self.connection.timed(super().executescript, script)

    def fetchone(self) -> Any:
        return self.connection.timed(super().fetchone)

    def fetchmany(self, size: Optional[int] = None) -> list:
        if size is None:
            size = self.arraysize
        return self.connection.timed(super().fetchmany, size)

    def fetchall(self) -> list:
        return self.connection.timed(super().fetchall)

    def __next__(self) -> Any:
        # `timed`, written out: this runs once a row, and the call costs as much again.
        budget = self.connection.budget
        entered = budget.entered = _clock()
        try:
            return super().__next__()
        except sqlite3.OperationalError as error:
            if budget.exceeded:
                raise ReportQueryDeadlineExceeded() from error
            raise
        finally:
            budget.entered = None  # Before `spent` grows: see `out_of_time`.
            budget.spent += _clock() - entered


class _BoundedConnection(sqlite3.Connection):
    """What ``read_only_connection`` returns: see there for what it refuses."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.budget = _QueryBudget()
        self._prepared = False

    def cursor(self, factory: Any = _BoundedCursor) -> Any:
        if not issubclass(factory, _BoundedCursor):
            raise ValueError("a report is read only through the cursor that bounds it")
        return super().cursor(factory)

    # Written out, not inherited: since Python 3.11 the inherited three make a plain
    # cursor without asking `cursor()`, so nothing here would run.
    def execute(self, sql: str, parameters: Any = (), /) -> Any:
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> Any:
        return self.cursor().executemany(sql, parameters)

    def executescript(self, script: str, /) -> Any:
        return self.cursor().executescript(script)

    def timed(self, call: Callable[..., Result], *args: Any) -> Result:
        """``call``, a call into SQLite, with its time counted against the budget."""
        budget = self.budget
        entered = budget.entered = _clock()
        try:
            return call(*args)
        except sqlite3.OperationalError as error:
            if budget.exceeded:
                raise ReportQueryDeadlineExceeded() from error
            raise
        finally:
            budget.end_call(entered)

    def prepare_for_reads(self) -> None:
        """Before the first statement: stop the schema calling out, then refuse one
        that holds more than tables and indexes, or a column that is computed.

        On the first statement rather than on opening, so opening still reads nothing:
        a database that cannot be read fails where it did, on its first read.
        """
        if self._prepared:
            return
        plain = super().cursor()
        try:
            self.timed(plain.execute, "PRAGMA trusted_schema = OFF")
            self.timed(plain.execute, "SELECT type, name, sql FROM sqlite_master")
            rows = self.timed(plain.fetchall)
            for object_type, name, sql in rows:
                if not _schema_object_is_allowed(object_type, sql):
                    self._refuse(f"{object_type!r:.20} {name!r}")
            self.timed(plain.execute, _GENERATED_COLUMNS)
            if self.timed(plain.fetchone) is not None:
                self._refuse("a generated column")
        finally:
            plain.close()
        self._prepared = True

    def _refuse(self, held: str) -> None:
        # What it held stays in the log, cut short: it is the uploader's text.
        logger.warning("Refused a database holding %s", held[:_LOGGED_NAME_CHARACTERS])
        raise ReportDatabaseRefused()


def _schema_object_is_allowed(object_type: object, sql: object) -> bool:
    """Whether a `sqlite_master` row is a table or an index. Its columns are whatever
    the uploader stored, so neither is taken to be text."""
    allowed = (
        _ALLOWED_SCHEMA_SQL.get(object_type) if isinstance(object_type, str) else None
    )
    if allowed is None:
        return False
    return sql is None or (isinstance(sql, str) and allowed.match(sql) is not None)


# The connections the watchdog looks at, by `id`: each leaves when it is collected.
_watched: Dict[int, "weakref.ref[_BoundedConnection]"] = {}
# The process the watchdog runs in. A forked worker has the name but not the thread.
_watchdog_process: Optional[int] = None


def _unpatched(module: str, name: str) -> Any:
    """``module.name`` as the interpreter made it, whatever gevent put in its place."""
    try:
        from gevent import monkey
    except ImportError:
        return getattr(importlib.import_module(module), name)
    return monkey.get_original(module, name)


def _watch(connection: _BoundedConnection) -> None:
    """Have the watchdog interrupt ``connection`` once its reads are past the deadline.

    SQLite asks the progress handler between instructions, and one instruction can be
    most of a read: ``COUNT(*)`` is one, and a b-tree whose pages share a child makes
    it count for hours from a 28 KB file. ``interrupt()`` reaches inside it. The
    watchdog is one thread of the operating system's, not a greenlet: under the gevent
    worker a greenlet would wait for the very read it is there to stop, while SQLite
    lets go of the GIL as it runs.
    """
    global _watchdog_process
    key = id(connection)
    _watched[key] = weakref.ref(connection, lambda _gone: _watched.pop(key, None))
    if _watchdog_process != os.getpid():
        _watchdog_process = os.getpid()
        _unpatched("_thread", "start_new_thread")(
            _interrupt_overdue_reads, (_unpatched("time", "sleep"),)
        )


def _interrupt_overdue_reads(sleep: Callable[[float], None]) -> None:
    while True:
        sleep(_WATCHDOG_TICK_SECONDS)
        # One step of the interpreter, so safe beside the thread that adds to it.
        for reference in list(_watched.values()):
            connection = reference()
            if connection is None or connection.budget.entered is None:
                continue
            try:
                if connection.budget.out_of_time():
                    connection.interrupt()
            except sqlite3.Error:
                # Closed since it was found running.
                pass
            except Exception:
                # Nothing that goes wrong with one connection may end the thread:
                # every read after would run without it.
                logger.exception("The read watchdog could not check a connection")
            del connection


@lru_cache(maxsize=None)
def _gunicorn_worker_timeout() -> Optional[float]:
    """The timeout gunicorn kills this worker after, if gunicorn runs it.

    Read from the command line the worker inherits, then `GUNICORN_CMD_ARGS`, as
    gunicorn reads them; gunicorn's own default (30 s) without either, not
    `GUNICORN_TIMEOUT`'s, which only the `ttnn-visualizer` command passes on. A config
    file that sets it is not read: the CLI warns of one in the working folder.
    """
    started_as = Path(sys.argv[0])
    # `gunicorn`, or `python -m gunicorn`, whose first argument is its `__main__.py`.
    if "gunicorn" not in started_as.name and started_as.parent.name != "gunicorn":
        return None
    from gunicorn.config import Config, Timeout

    parser = Config().parser()
    for args in (sys.argv[1:], shlex.split(os.environ.get("GUNICORN_CMD_ARGS", ""))):
        timeout = parser.parse_known_args(args)[0].timeout
        if timeout is not None:
            return float(timeout)
    return float(Timeout.default)


def _hosted_query_seconds() -> float:
    timeout = _gunicorn_worker_timeout()
    # 0 turns gunicorn's timeout off.
    if not timeout:
        return HOSTED_REPORT_QUERY_SECONDS
    return min(HOSTED_REPORT_QUERY_SECONDS, timeout / 2)


def _query_seconds() -> float:
    if has_app_context() and current_app.config.get("SERVER_MODE"):
        return _hosted_query_seconds()
    return REPORT_QUERY_SECONDS


def off_the_hub(call: Callable[[], Result]) -> Result:
    """``call()`` on a thread of gevent's pool when gevent runs this process, so the
    worker's other requests go on while it runs; here otherwise. Only for work that
    lets go of the GIL, as SQLite and zlib do, and touches no greenlet: the greenlet
    waiting here yields to the rest."""
    try:
        from gevent import get_hub, monkey
    except ImportError:
        return call()
    if not monkey.is_module_patched("threading"):
        return call()
    return get_hub().threadpool.apply(call)


def refuse_a_damaged_database(connection: sqlite3.Connection) -> None:
    """Refuse a database whose pages do not form the tree SQLite expects.

    Two pages pointing at the same child make a small file read as trillions of rows,
    and an overflow page pointing at itself makes a 12 KB file return a 900 MB value.
    ``quick_check`` follows every page once and stops at the first it meets twice, so
    it costs one pass over the file however the pages point. For a file that will not
    change, such as an upload: nothing rechecks it later.

    A pass over the whole file is seconds a GB, so under gevent it runs on another
    thread (``off_the_hub``), and ``connection`` must be opened with
    ``check_same_thread=False``. It still counts against the connection's deadline.
    """
    rows = off_the_hub(lambda: connection.execute("PRAGMA quick_check(1)").fetchall())
    if rows != [("ok",)]:
        logger.warning("Refused a database that fails SQLite's quick_check")
        raise ReportDatabaseRefused(ReportDatabaseRefused.DAMAGED_MESSAGE)


def read_only_connection(
    db_file: Path,
    immutable: bool = False,
    *,
    deadline: bool = True,
    **connect_kwargs: Any,
) -> sqlite3.Connection:
    """Open a SQLite file read-only; never ``sqlite3.connect(path)`` on a report.

    Three things are refused, each a ``sqlite3.Error`` raised by the read that meets it:

    - a write, below;
    - a schema holding anything but tables and indexes, or a generated column
      (``ReportDatabaseRefused``), checked before the connection's first statement.
      A view answers to a table's name, so one named ``operations`` over an endless
      query would run inside the app's own reads, and a generated column runs its
      expression inside them. With ``trusted_schema`` off, what remains of the schema
      (expression indexes, ``CHECK``s) cannot call a function with side effects;
    - more of SQLite's time over the connection's life than a read may take, under
      SERVER_MODE half the worker's timeout up to 30 s, and 120 s elsewhere
      (``ReportQueryDeadlineExceeded``), so tables crafted to make the app's own
      joins slow cannot hold a worker. Both the
      progress handler and a watchdog thread end it (``_watch``). ``deadline=False``
      is for a database the app wrote itself, whose reads no upload shapes.

    These hold for every statement: the connection makes no other kind of cursor.
    ``backup()`` is the one read they do not cover, and nothing calls it.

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
    connection = sqlite3.connect(
        f"{db_file.absolute().as_uri()}?{query}",
        uri=True,
        factory=_BoundedConnection,
        **connect_kwargs,
    )
    if deadline:
        connection.budget.limit = _query_seconds()
        connection.set_progress_handler(
            connection.budget.out_of_time, _PROGRESS_CHECK_INSTRUCTIONS
        )
        _watch(connection)
    return connection
