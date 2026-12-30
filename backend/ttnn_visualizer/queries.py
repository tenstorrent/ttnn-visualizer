# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import dataclasses
import enum
import logging
import sqlite3
import types
from pathlib import Path
from typing import (
    AbstractSet,
    Any,
    Dict,
    Generator,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Type,
    Union,
    get_args,
    get_origin,
)

from ttnn_visualizer.exceptions import (
    DatabaseFileNotFoundException,
    ProfilerReportNotLoadedException,
    ReportDatabaseNeedsRecovery,
)
from ttnn_visualizer.models import (
    Buffer,
    BufferChunk,
    BufferPage,
    BufferType,
    Device,
    DeviceOperation,
    ErrorRecord,
    InputTensor,
    Instance,
    Operation,
    OperationArgument,
    OutputTensor,
    ProducersConsumers,
    SourceFile,
    StackTrace,
    Tensor,
    TensorComparisonRecord,
    TensorLifetime,
)
from ttnn_visualizer.read_only_sqlite import read_only_connection

logger = logging.getLogger(__name__)


def _captured_graph_bytes(sqlite_version: Tuple[int, int, int]) -> str:
    """A captured graph's bytes, in SQL. `octet_length` takes them from the row without
    loading the graph, but SQLite has it only from 3.43; before that the graph is
    loaded to be cast."""
    if sqlite_version >= (3, 43, 0):
        return "octet_length(captured_graph)"
    return "LENGTH(CAST(captured_graph AS BLOB))"


_CAPTURED_GRAPH_BYTES = _captured_graph_bytes(sqlite3.sqlite_version_info)
# Every read and measure of `captured_graph` scans the table itself, so a measure
# counts exactly the rows the read behind it returns.
_CAPTURED_GRAPH_TABLE = "captured_graph NOT INDEXED"


class GraphExtent(NamedTuple):
    """What a read of `captured_graph` would hold: its graphs' bytes, the bytes of the
    largest one, and its rows, each of which a read holds whatever its graph."""

    total: int
    largest: int
    rows: int


def _python_scalar_to_sql_literal(value: Any) -> str:
    """Serialize a Python default suitable for SQLite SELECT clause literals."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, enum.Enum):
        return _python_scalar_to_sql_literal(value.value)
    raise TypeError(f"Unsupported default type for SQL literal: {type(value)!r}")


def _fallback_sql_literal_for_annotation(tp: Any) -> str:
    if tp is int:
        return "0"
    if tp is float:
        return "0.0"
    if tp is bool:
        return "0"
    if tp is str:
        return "''"
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return "0"
    origin = get_origin(tp)
    args = get_args(tp)
    if (origin is Union or origin is types.UnionType) and args:
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _fallback_sql_literal_for_annotation(non_none[0])
        return "NULL"
    return "NULL"


def _sql_literal_for_missing_field(field: dataclasses.Field[Any]) -> str:
    """
    SQL expression when the report table omits a dataclass field (older schema).
    """
    if field.default is not dataclasses.MISSING:
        return _python_scalar_to_sql_literal(field.default)
    if field.default_factory is not dataclasses.MISSING:
        return _python_scalar_to_sql_literal(field.default_factory())  # type: ignore[misc]
    return _fallback_sql_literal_for_annotation(field.type)


# What SQLite says when a read-only connection would have to write: here, to roll
# back a journal left beside the database. The text is fixed, and the error code
# that would say the same is not on the exception before Python 3.11.
_READ_ONLY_REFUSAL = "attempt to write a readonly database"


# How many rows of a few numbers each a streamed read fetches at once.
_SMALL_ROW_BATCH = 1000


class LocalQueryRunner:
    def __init__(self, instance: Optional[Instance] = None, connection=None):
        # Only a database this runner opened itself is known to be a report opened
        # read-only; a caller's own connection keeps its own errors.
        self._opened_report_read_only = connection is None

        if connection:
            self.connection = connection
        else:
            if not instance or not instance.profiler_path:
                raise ProfilerReportNotLoadedException()
            db_path = str(instance.profiler_path)
            if not Path(db_path).exists():
                # The path stays in the log: hosted error bodies reach untrusted
                # callers, and the server's layout is none of theirs (ITSEC-595).
                logger.warning("Memory report database not found: %s", db_path)
                raise DatabaseFileNotFoundException("Memory report database not found.")
            try:
                self.connection = read_only_connection(
                    Path(db_path), isolation_level=None, timeout=30
                )
            except sqlite3.OperationalError:
                if Path(db_path).exists():
                    raise
                # Removed since the check above: a hosted upload's retention can end
                # between the two. The same 404 as one that was never there.
                logger.warning("Memory report database not found: %s", db_path)
                raise DatabaseFileNotFoundException(
                    "Memory report database not found."
                ) from None

    def execute_query(self, query: str, params: Optional[List] = None) -> List:
        """
        Executes a query locally using SQLite.
        """
        cursor = self.connection.cursor()
        try:
            self._execute(cursor, query, params)
            return cursor.fetchall()
        finally:
            cursor.close()

    def iter_query(
        self, query: str, params: Optional[List] = None, *, batch_rows: int = 1
    ) -> Iterator[Tuple[Any, ...]]:
        """
        Executes a query locally, yielding rows one at a time rather than
        holding the whole result. The cursor closes once the rows run out or
        the caller stops reading.

        ``batch_rows`` is how many rows are fetched, and so held, at once. A report's
        cursor times each call into SQLite, which nearly doubles the cost of stepping
        row by row; a batch is one call. Only for rows known to be small: a captured
        graph is one row.
        """
        cursor = self.connection.cursor()
        try:
            self._execute(cursor, query, params)
            if batch_rows == 1:
                yield from cursor
                return
            while rows := cursor.fetchmany(batch_rows):
                yield from rows
        finally:
            cursor.close()

    def _execute(
        self, cursor: sqlite3.Cursor, query: str, params: Optional[List]
    ) -> None:
        try:
            cursor.execute(query, params or [])
        except sqlite3.OperationalError as error:
            if self._opened_report_read_only and _READ_ONLY_REFUSAL in str(error):
                raise ReportDatabaseNeedsRecovery() from error
            raise

    def close(self):
        if self.connection:
            self.connection.close()


# A ``source_files`` row a read can return: one with contents. The probe, the frontend's
# list of linkable files and the read, which checks ``bool(contents)`` in Python
# (``_source_file_has_contents``), must agree on it, or a frame links to a file that will
# not open. Hence an empty BLOB counts as empty too: SQLite never equates it with ``''``.
# The comparison spares SQLite the character count ``length(contents) > 0`` makes, but
# not the read: SQLite still loads every file's text to compare it.
_SERVABLE_SOURCE_FILE = "contents IS NOT NULL AND contents NOT IN ('', x'')"


class DatabaseQueries:

    instance: Optional[Instance] = None
    query_runner: LocalQueryRunner

    def __init__(self, instance: Optional[Instance] = None, connection=None):
        self.instance = instance

        if connection:
            self.query_runner = LocalQueryRunner(connection=connection)
        else:
            if not instance:
                raise ValueError(
                    "Must provide either an existing connection or instance"
                )
            self.query_runner = LocalQueryRunner(instance=instance)

        # A report DB is read-only for the lifetime of this context manager, so neither
        # its schema nor its data can change under us. The schema probes are worth
        # caching because they run on nearly every read: `merge_rank_filter` alone
        # probes per table per call, a dozen-plus times on `/operations` and
        # `/tensors`. The graph measure is kept so that a guard and the agent's bound
        # behind it, asking with the same filters, measure once.
        self._table_exists_cache: Dict[str, bool] = {}
        self._table_columns_cache: Dict[str, List[str]] = {}
        self._graph_extent_cache: Dict[Tuple[str, Tuple[Any, ...]], GraphExtent] = {}

    def _check_table_exists(self, table_name: str) -> bool:
        """
        Checks if a table exists in the database.
        This method works for both local and remote databases.
        """
        cached = self._table_exists_cache.get(table_name)
        if cached is not None:
            return cached

        # Properly format the table name into the query string with single quotes
        query = "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?"

        # Use the execute_query method to handle both local and remote cases.
        rows = self.query_runner.execute_query(query, [table_name])

        exists = bool(rows)
        self._table_exists_cache[table_name] = exists
        return exists

    def _get_table_columns(self, table_name: str) -> List[str]:
        """
        Gets the list of column names for a table.
        """
        cached = self._table_columns_cache.get(table_name)
        if cached is not None:
            return cached

        query = f"PRAGMA table_info({table_name})"
        rows = self.query_runner.execute_query(query)
        columns = [row[1] for row in rows]  # row[1] is the column name
        self._table_columns_cache[table_name] = columns
        return columns

    def _dataclass_select_clause(
        self,
        table_name: str,
        model_cls: Type[Any],
        *,
        table_alias: Optional[str] = None,
        ignore_table_columns: Optional[AbstractSet[str]] = None,
    ) -> str:
        """
        Build ``SELECT`` expressions for ``model_cls`` fields in field order.

        Reads only columns that exist on the table (plus SQL literals for fields
        missing on older schemas). Unknown extra columns on the table are ignored,
        so TTNN can add columns without breaking the visualizer.
        """
        alias = table_alias or table_name
        raw_cols = set(self._get_table_columns(table_name))
        if ignore_table_columns:
            raw_cols -= ignore_table_columns
        parts: List[str] = []
        for field in dataclasses.fields(model_cls):
            if field.name in raw_cols:
                parts.append(f"{alias}.{field.name}")
            else:
                parts.append(_sql_literal_for_missing_field(field))
        return ", ".join(parts)

    def _query_table(
        self,
        table_name: str,
        filters: Optional[Dict[str, Union[Any, List[Any]]]] = None,
        additional_conditions: Optional[str] = None,
        additional_params: Optional[List[Any]] = None,
        columns: Optional[List[str]] = None,
        select_clause: Optional[str] = None,
    ) -> List[Any]:
        query, params = self._table_query(
            table_name,
            filters,
            additional_conditions,
            additional_params,
            columns,
            select_clause,
        )
        return self.query_runner.execute_query(query, params)

    def _table_query(
        self,
        table_name: str,
        filters: Optional[Dict[str, Union[Any, List[Any]]]] = None,
        additional_conditions: Optional[str] = None,
        additional_params: Optional[List[Any]] = None,
        columns: Optional[List[str]] = None,
        select_clause: Optional[str] = None,
    ) -> Tuple[str, List[Any]]:
        """The query `_query_table` runs and its parameters, for a caller streaming it."""
        if select_clause is not None:
            columns_str = select_clause
        elif columns:
            columns_str = ", ".join(columns)
        else:
            columns_str = "*"
        query = f"SELECT {columns_str} FROM {table_name} WHERE 1=1"
        params = []

        if filters:
            for column, value in filters.items():
                if value is None:  # Skip filters with None values
                    continue

                if isinstance(value, list):  # Handle list-based filters
                    if len(value) == 0:  # Skip empty lists
                        continue
                    placeholders = ", ".join(["?"] * len(value))
                    query += f" AND {column} IN ({placeholders})"
                    params.extend(value)
                else:
                    query += f" AND {column} = ?"
                    params.append(value)

        if additional_conditions:
            query += f" {additional_conditions}"
            if additional_params:
                params.extend(additional_params)

        return query, params

    def merge_rank_filter(
        self,
        table_name: str,
        filters: Optional[Dict[str, Any]],
        rank: Optional[int],
    ) -> Dict[str, Any]:
        """
        Return a copy of filters with rank = rank if the table has a rank column.
        No-op when the schema has no rank column (old reports).

        ``rank=None`` means "every rank", which for a report route is almost never
        what you want: ids restart at 1 per rank, so an unfiltered read unions the
        ranks and collides. Report routes get their rank from
        ``views._rank_query_param()``, which defaults to 0 and never returns None.
        Pass None only for a genuinely rank-agnostic aggregate. #1842
        """
        out = dict(filters or {})
        if rank is None:
            return out
        if not self._check_table_exists(table_name):
            return out
        if "rank" not in self._get_table_columns(table_name):
            return out
        out["rank"] = rank
        return out

    def report_has_rank_column(self) -> bool:
        """
        True if the report DB uses the multi-host schema (``rank`` on ``operations``).
        Used to reject ``?rank=N`` (N != 0) on legacy databases that only represent rank 0.
        """
        if not self._check_table_exists("operations"):
            return False
        return "rank" in self._get_table_columns("operations")

    def query_buffer_totals_by_operation(self, rank: Optional[int] = None) -> List[Any]:
        """Allocation totals per operation and buffer type, summed in SQL.

        Returns ``(operation_id, buffer_type, device_id, total_size, buffer_count)``
        rows. ``device_id`` is grouped rather than summed over, so a caller that
        adds devices together knows it did.

        Aggregated here rather than by the caller, for the reason
        ``query_zone_summary`` is: ``buffers`` is the largest table in a report
        after ``buffer_pages`` -- 1.17M rows on a 287 MB capture, 11.7M on a
        report ten times that -- and materialising it as dataclasses to sum it
        costs ~390 bytes of process memory per row with no bound. The GROUP BY
        returns a few thousand rows regardless of report size.

        ``max_size_per_bank`` is per bank, and the bank count differs by memory
        type, so totals are grouped by ``buffer_type`` and never summed across
        it.
        """
        filters = self.merge_rank_filter("buffers", {}, rank)
        query = (
            "SELECT operation_id, buffer_type, device_id, "
            "SUM(max_size_per_bank), COUNT(*) FROM buffers WHERE 1=1"
        )
        params: List[Any] = []
        if "rank" in filters:
            query += " AND rank = ?"
            params.append(filters["rank"])
        query += " GROUP BY operation_id, buffer_type, device_id"
        return self.query_runner.execute_query(query, params)

    def iter_l1_extents_by_operation(
        self, rank: Optional[int] = None
    ) -> Iterator[Tuple[Any, ...]]:
        """L1 extents per operation, deduplicated in SQL, ordered by operation.

        Yields ``(operation_id, device_id, address, size)`` rows, one per
        address on each device with the largest ``max_size_per_bank`` recorded
        there -- the dedupe ``computeL1PressureForOperation`` does in the app.
        Rows without an address, or of zero size, occupy nothing and are left
        out. Streamed rather than returned, for the reason
        ``query_buffer_totals_by_operation`` aggregates: L1 rows are most of
        ``buffers``, and a caller measuring one operation at a time need hold
        only that operation's.
        """
        filters = self.merge_rank_filter("buffers", {}, rank)
        query = (
            "SELECT operation_id, device_id, address, MAX(max_size_per_bank) "
            "FROM buffers WHERE buffer_type IN (?, ?) "
            "AND address IS NOT NULL AND max_size_per_bank > 0"
        )
        params: List[Any] = [BufferType.L1.value, BufferType.L1.name]
        if "rank" in filters:
            query += " AND rank = ?"
            params.append(filters["rank"])
        query += " GROUP BY operation_id, device_id, address ORDER BY operation_id"
        yield from self.query_runner.iter_query(
            query, params, batch_rows=_SMALL_ROW_BATCH
        )

    def iter_buffer_sizes(
        self, buffer_type: int, rank: Optional[int] = None
    ) -> Iterator[Tuple[Any, ...]]:
        """``(operation_id, address, max_size_per_bank)`` for one buffer type, streamed
        in operation order.

        The columns Buffer Summary's late-deallocation overlay reads from
        ``/api/operation-buffers``, filtered by value as that route filters them,
        without a ``Buffer`` per row: 3.2M of them held 870 MB on one capture.
        """
        filters = self.merge_rank_filter("buffers", {}, rank)
        query = (
            "SELECT operation_id, address, max_size_per_bank FROM buffers "
            "WHERE buffer_type = ?"
        )
        params: List[Any] = [buffer_type]
        if "rank" in filters:
            query += " AND rank = ?"
            params.append(filters["rank"])
        query += " ORDER BY operation_id"
        yield from self.query_runner.iter_query(
            query, params, batch_rows=_SMALL_ROW_BATCH
        )

    def query_buffer_device_count(
        self, buffer_type: int, rank: Optional[int] = None
    ) -> int:
        """How many devices the rows ``iter_buffer_sizes`` reads name.

        Can be fewer than ``devices`` lists: on a mesh, a buffer names the mesh and
        none of its chips. #2225
        """
        ((count,),) = self._query_table(
            "buffers",
            self.merge_rank_filter("buffers", {"buffer_type": buffer_type}, rank),
            columns=["COUNT(DISTINCT device_id)"],
        )
        return int(count)

    def has_table(self, table_name: str) -> bool:
        """True if the report holds ``table_name``, which older captures may not."""
        return self._check_table_exists(table_name)

    def table_has_rank_column(self, table_name: str) -> bool:
        """
        True if ``table_name`` carries ``rank``, so a rank filter can reach it.

        ``merge_rank_filter`` no-ops silently for a table without the column,
        which is what keeps an older schema from raising -- but a caller that
        *reports* a rank alongside the rows needs to know the filter was dropped,
        or it attributes one rank's figures to another. #1842
        """
        return "rank" in self._get_table_columns(table_name)

    def query_operation_ranks(self) -> List[int]:
        """
        The distinct ranks ``operations`` holds, ascending, or ``[]`` without the
        column.

        A ``SELECT DISTINCT`` rather than a read through ``query_operations``,
        which builds an ``Operation`` dataclass per row across every rank to
        produce a handful of integers.
        """
        if not self.table_has_rank_column("operations"):
            return []
        rows = self.query_runner.execute_query(
            "SELECT DISTINCT rank FROM operations ORDER BY rank"
        )
        return [int(row[0]) for row in rows if row[0] is not None]

    def query_operation_ids_by_stack_trace(
        self, needle: str, rank: Optional[int] = None
    ) -> List[int]:
        """Operation ids whose stack trace contains ``needle``, matched in SQL.

        Filtered here rather than by the caller, for the reason
        ``query_buffer_totals_by_operation`` aggregates here: a trace averages
        7 KB and the largest local report holds 70 MB of them, so reading the
        column into Python to substring-match it costs the whole table in
        resident memory -- measured at 808 MB on a report ten times that size,
        against 32 MB for this query. The text never crosses the boundary.

        ``LIKE`` with a ``%…%`` pattern is already case-insensitive for ASCII;
        ``lower()`` on both sides says so rather than relying on it. Returns
        ``[]`` when the table or its trace column is absent, which is a fact
        about the capture rather than an error.
        """
        if not self._stack_traces_hold_traces():
            return []
        filters = self.merge_rank_filter("stack_traces", {}, rank)
        # Escaped, because the caller passes a substring and `LIKE` reads a pattern.
        # `_` matches any single character and it is in every Python function name,
        # so `run_downsample_if_req` also matched `runXdownsampleYifZreq`; a needle
        # of `%` matched every operation while the response still named the filter.
        escaped = (
            needle.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        query = (
            "SELECT DISTINCT operation_id FROM stack_traces "
            "WHERE lower(stack_trace) LIKE ? ESCAPE '\\'"
        )
        params: List[Any] = [f"%{escaped}%"]
        if "rank" in filters:
            query += " AND rank = ?"
            params.append(filters["rank"])
        rows = self.query_runner.execute_query(query, params)
        return [int(row[0]) for row in rows if row[0] is not None]

    def _stack_traces_hold_traces(self) -> bool:
        # A table without the column holds no trace, as `query_stack_traces` reads
        # it, and SQL that names the column would fail with `no such column`.
        return self._check_table_exists("stack_traces") and (
            "stack_trace" in self._get_table_columns("stack_traces")
        )

    def report_records_stack_traces(self) -> bool:
        """Whether this capture holds any stack trace at all.

        Lets a caller tell "no operation came from there" apart from "this capture
        cannot say", which are different answers to a `called_from` search. An
        ``EXISTS`` rather than a count: the question is only whether the table has
        a row, and the column is the largest text in the report.
        """
        if not self._stack_traces_hold_traces():
            return False
        rows = self.query_runner.execute_query(
            "SELECT EXISTS(SELECT 1 FROM stack_traces WHERE stack_trace IS NOT NULL)"
        )
        return bool(rows and rows[0][0])

    def report_has_tensor_size_column(self) -> bool:
        """
        True if ``tensors`` carries its own ``size``, which is a whole-tensor
        byte count.

        When it does not, ``query_tensors`` substitutes
        ``b.max_size_per_bank AS size`` -- a per-bank figure in the same unit as
        a buffer allocation. Callers that report the unit have to tell the two
        apart, so the probe is here rather than in each of them.
        """
        return "size" in self._get_table_columns("tensors")

    def query_device_operations(
        self, filters: Optional[Dict[str, Union[Any, List[Any]]]] = None
    ) -> List[DeviceOperation]:
        if not self._check_table_exists("captured_graph"):
            return []
        select_clause = self._dataclass_select_clause("captured_graph", DeviceOperation)
        rows = self._query_table(
            _CAPTURED_GRAPH_TABLE, filters, select_clause=select_clause
        )
        return [DeviceOperation(*row) for row in rows]

    def iter_device_operations(
        self, filters: Optional[Dict[str, Union[Any, List[Any]]]] = None
    ) -> Iterator[DeviceOperation]:
        """`query_device_operations`, streamed: the graphs are most of a report's
        text, so a caller reading every one holds one row at a time."""
        if not self._check_table_exists("captured_graph"):
            return
        select_clause = self._dataclass_select_clause("captured_graph", DeviceOperation)
        for row in self.query_runner.iter_query(
            *self._table_query(
                _CAPTURED_GRAPH_TABLE, filters, select_clause=select_clause
            )
        ):
            yield DeviceOperation(*row)

    def query_captured_graph_extent(
        self, filters: Optional[Dict[str, Union[Any, List[Any]]]] = None
    ) -> GraphExtent:
        """Bytes of captured graph the same `filters` would read, the most any one of
        those graphs holds, and the rows that hold them, measured in one pass without
        reading any.

        `query_device_operations` loads every row it matches at once, so a caller that
        must bound memory asks this first, with the filters it will read with. They
        are applied in SQL, so a rank filter narrows what is measured. Bytes, since
        SQLite counts a text's characters only up to its first NUL, where a read takes
        the whole of it. Rows too, since a read holds each one whatever its graph, and
        reads a table without the graph column row by row, taking each graph as empty.
        Kept per query for this connection's life.
        """
        if not self._check_table_exists("captured_graph"):
            return GraphExtent(0, 0, 0)
        graph_bytes = self._captured_graph_bytes_expression()
        query, params = self._table_query(
            _CAPTURED_GRAPH_TABLE,
            filters,
            select_clause=(
                f"COALESCE(SUM({graph_bytes}), 0), "
                f"COALESCE(MAX({graph_bytes}), 0), COUNT(*)"
            ),
        )
        key = (query, tuple(params))
        cached = self._graph_extent_cache.get(key)
        if cached is not None:
            return cached
        [(total, largest, rows)] = self.query_runner.execute_query(query, params)
        extent = GraphExtent(int(total), int(largest), int(rows))
        self._graph_extent_cache[key] = extent
        return extent

    def query_largest_rank_graph_extent(self) -> GraphExtent:
        """`query_captured_graph_extent` of the rank holding the most captured graph,
        the largest graph of any rank, and the rows of the rank holding the most: the
        most one read could hold, since a read holds one rank. Each is its own most, as
        the rank with the most rows need not hold the most graph. Where reads are not
        scoped to one rank the table is measured whole: one without `rank`, which every
        read takes, or a report whose `operations` has none, of which the agent's reads
        take every rank.

        Each rank is measured in one SQL statement, under the read's deadline, grouped
        as the read's `rank = ?` filter matches, by the column's own type and collation.
        Only the rank and each graph's byte count are sorted, never a graph: the inner
        `LIMIT -1` keeps SQLite from flattening the measure into the grouping. A table
        holding no graph bytes has only its rows counted, and no graph is read."""
        whole = self.query_captured_graph_extent()
        if (
            "rank" not in self._get_table_columns("captured_graph")
            or not self.report_has_rank_column()
        ):
            return whole
        if whole.total == 0:
            [(rows,)] = self.query_runner.execute_query(
                "SELECT COALESCE(MAX(n), 0) FROM "
                f"(SELECT COUNT(*) AS n FROM {_CAPTURED_GRAPH_TABLE} GROUP BY rank)"
            )
            return GraphExtent(0, whole.largest, int(rows))
        [(total, rows)] = self.query_runner.execute_query(
            "SELECT COALESCE(MAX(t), 0), COALESCE(MAX(n), 0) FROM "
            "(SELECT COALESCE(SUM(b), 0) AS t, COUNT(*) AS n FROM "
            f"(SELECT rank, {self._captured_graph_bytes_expression()} AS b "
            f"FROM {_CAPTURED_GRAPH_TABLE} LIMIT -1) GROUP BY rank)"
        )
        return GraphExtent(int(total), whole.largest, int(rows))

    def _captured_graph_bytes_expression(self) -> str:
        """The bytes a read takes of each row's graph, in SQL: NULL where it takes none,
        so a column it would not evaluate is never evaluated by a measure either."""
        return _CAPTURED_GRAPH_BYTES if self._reads_captured_graph() else "NULL"

    def _reads_captured_graph(self) -> bool:
        """Whether a read takes graphs from `captured_graph`'s own column. One that
        `PRAGMA table_info` does not list, such as a generated column, a read takes as
        empty (`_dataclass_select_clause`), so a measure must not evaluate it either."""
        return self._check_table_exists("captured_graph") and (
            "captured_graph" in self._get_table_columns("captured_graph")
        )

    def _operation_arguments_query(
        self, filters: Optional[Dict[str, Union[Any, List[Any]]]]
    ) -> Tuple[str, List[Any]]:
        """The query both argument reads run, and its parameters."""
        select_clause = self._dataclass_select_clause(
            "operation_arguments", OperationArgument
        )
        return self._table_query(
            "operation_arguments", filters, select_clause=select_clause
        )

    def query_operation_arguments(
        self, filters: Optional[Dict[str, Union[Any, List[Any]]]] = None
    ) -> Generator[OperationArgument, None, None]:
        rows = self.query_runner.execute_query(
            *self._operation_arguments_query(filters)
        )
        for row in rows:
            yield OperationArgument(*row)

    def iter_operation_arguments(
        self, filters: Optional[Dict[str, Union[Any, List[Any]]]] = None
    ) -> Iterator[OperationArgument]:
        """`query_operation_arguments`, streamed: a caller reading every argument of a
        capture holds one row at a time rather than all of them at once."""
        for row in self.query_runner.iter_query(
            *self._operation_arguments_query(filters)
        ):
            yield OperationArgument(*row)

    def query_operations(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[Operation, None, None]:
        select_clause = self._dataclass_select_clause("operations", Operation)
        rows = self._query_table("operations", filters, select_clause=select_clause)
        for row in rows:
            yield Operation(*row)

    def query_operations_with_errors(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[Operation, None, None]:
        """Operations whose id has at least one error row, at any rank.

        Narrowed with a subquery rather than by binding the error ids, for the
        reason ``query_tensor_comparisons`` gives. The subquery ignores rank so
        the rank-0 fallback in ``select_errors_by_operation`` can still match.
        """
        select_clause = self._dataclass_select_clause("operations", Operation)
        rows = self._query_table(
            "operations",
            filters,
            additional_conditions="AND operation_id IN (SELECT operation_id FROM errors)",
            select_clause=select_clause,
        )
        for row in rows:
            yield Operation(*row)

    def query_buffers(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[Buffer, None, None]:
        select_clause = self._dataclass_select_clause("buffers", Buffer)
        rows = self._query_table("buffers", filters, select_clause=select_clause)
        for row in rows:
            yield Buffer(*row)

    def query_stack_traces(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[StackTrace, None, None]:
        # Guarded like `query_source_files` and `query_devices`: a capture without
        # the table is a capture that records no call sites, and a caller asking
        # for one should hear that rather than a raw `no such table`.
        if not self._check_table_exists("stack_traces"):
            return
        select_clause = self._dataclass_select_clause("stack_traces", StackTrace)
        rows = self._query_table("stack_traces", filters, select_clause=select_clause)
        for row in rows:
            yield StackTrace(*row)

    def iter_stack_traces(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Iterator[StackTrace]:
        """`query_stack_traces`, streamed: the traces are the largest text in a
        report, so a caller reading every one holds one row at a time."""
        if not self._check_table_exists("stack_traces"):
            return
        select_clause = self._dataclass_select_clause("stack_traces", StackTrace)
        for row in self.query_runner.iter_query(
            *self._table_query("stack_traces", filters, select_clause=select_clause)
        ):
            yield StackTrace(*row)

    def iter_stack_traces_containing(self, needle: str) -> Iterator[object]:
        """Every stack trace whose text contains *needle* exactly, streamed.

        ``instr`` rather than ``LIKE``: the needle is a path, read literally and with
        its case. A report without the table, or without the trace column, has none.
        """
        if not needle or not self._stack_traces_hold_traces():
            return
        for row in self.query_runner.iter_query(
            "SELECT stack_trace FROM stack_traces "
            "WHERE stack_trace IS NOT NULL AND instr(stack_trace, ?) > 0",
            [needle],
        ):
            yield row[0]

    def iter_stack_trace_source_refs(self) -> Iterator[Tuple[int, object]]:
        """``(source_file_id, stack_trace)`` of every trace the writer paired with a
        source file, streamed: the traces are the largest text in a report.

        A report without the table, or from before the column, pairs none, as does
        one whose table lacks the trace column itself.
        """
        if not self._stack_traces_hold_traces():
            return
        if "source_file_id" not in self._get_table_columns("stack_traces"):
            return
        for row in self.query_runner.iter_query(
            "SELECT source_file_id, stack_trace FROM stack_traces "
            "WHERE source_file_id IS NOT NULL AND stack_trace IS NOT NULL"
        ):
            yield row[0], row[1]

    def query_source_files(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[SourceFile, None, None]:
        if not self._check_table_exists("source_files"):
            return
        select_clause = self._dataclass_select_clause("source_files", SourceFile)
        rows = self._query_table("source_files", filters, select_clause=select_clause)
        for row in rows:
            yield SourceFile(*row)

    def get_source_file_by_id(self, source_file_id: int) -> Optional[SourceFile]:
        rows = list(self.query_source_files(filters={"id": source_file_id}))
        return rows[0] if rows else None

    def get_source_file_by_path(self, path: str) -> Optional[SourceFile]:
        rows = list(self.query_source_files(filters={"path": path}))
        return rows[0] if rows else None

    def get_source_file_path_if_present(
        self,
        *,
        source_file_id: Optional[int] = None,
        file_path: Optional[str] = None,
    ) -> Optional[str]:
        """
        Return ``source_files.path`` for the first row whose ``contents`` is
        non-empty. The contents are not returned, but SQLite still reads them to
        test them, so a probe's cost grows with the file's size.

        Used by availability probes (``GET /api/remote/stack-trace/test``).
        ``source_file_id`` is preferred over ``file_path`` (mirrors
        ``lookup_report_source_file``).
        """
        if source_file_id is None and not file_path:
            return None
        if not self._check_table_exists("source_files"):
            return None
        if source_file_id is not None:
            rows = self.query_runner.execute_query(
                "SELECT path FROM source_files "
                f"WHERE id = ? AND {_SERVABLE_SOURCE_FILE} "
                "LIMIT 1",
                [source_file_id],
            )
            if rows:
                return rows[0][0]
        if file_path:
            rows = self.query_runner.execute_query(
                "SELECT path FROM source_files "
                f"WHERE path = ? AND {_SERVABLE_SOURCE_FILE} "
                "LIMIT 1",
                [file_path],
            )
            if rows:
                return rows[0][0]
        return None

    def query_source_file_index(self) -> List[Tuple[int, str]]:
        """``(id, path)`` of every ``source_files`` row a read can return.

        The same rows ``get_source_file_path_if_present`` approves: a path and
        non-empty contents. The contents are not returned, but SQLite still reads
        them to test them.
        """
        if not self._check_table_exists("source_files"):
            return []
        rows = self.query_runner.execute_query(
            "SELECT id, path FROM source_files "
            f"WHERE path IS NOT NULL AND {_SERVABLE_SOURCE_FILE} "
            "ORDER BY id"
        )
        return [(row[0], row[1]) for row in rows]

    def query_source_file_paths(self) -> List[str]:
        """The path of every ``source_files`` row, readable or not, without reading
        any contents: a path names its own file even where it has none to serve.
        """
        if not self._check_table_exists("source_files"):
            return []
        rows = self.query_runner.execute_query(
            "SELECT path FROM source_files WHERE path IS NOT NULL"
        )
        return [row[0] for row in rows]

    def query_error_records(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[ErrorRecord, None, None]:
        select_clause = self._dataclass_select_clause("errors", ErrorRecord)
        rows = self._query_table("errors", filters, select_clause=select_clause)
        for row in rows:
            yield ErrorRecord(*row)

    def query_tensor_comparisons(
        self,
        local: bool = True,
        filters: Optional[Dict[str, Any]] = None,
        rank: Optional[int] = None,
    ) -> Generator[TensorComparisonRecord, None, None]:
        """
        Yield comparison records, optionally narrowed to one rank's tensors.

        Older reports' comparison tables have no ``rank`` column, so a rank is
        applied indirectly, through the tensor ids that belong to it. That
        narrowing is expressed as a subquery rather than by reading the ids out
        and binding one parameter each: a report with more tensors than SQLite's
        variable cap (32766) would fail outright, and every report would pay a
        parameter list that grows with its tensor count.

        Caveat: with ids restarting per rank, a record for ``tensor_id = 1``
        matches that id on every rank. The tables have carried ``rank`` since
        tt-metal's report schema 3.3, but this method does not filter on it yet.
        """
        if local:
            table_name = "local_tensor_comparison_records"
        else:
            table_name = "global_tensor_comparison_records"
        select_clause = self._dataclass_select_clause(
            table_name, TensorComparisonRecord
        )

        additional_conditions = None
        additional_params: Optional[List[Any]] = None
        if rank is not None and "rank" in self._get_table_columns("tensors"):
            additional_conditions = (
                "AND tensor_id IN (SELECT tensor_id FROM tensors WHERE rank = ?)"
            )
            additional_params = [rank]

        rows = self._query_table(
            table_name,
            filters,
            additional_conditions=additional_conditions,
            additional_params=additional_params,
            select_clause=select_clause,
        )
        for row in rows:
            yield TensorComparisonRecord(*row)

    def query_buffer_pages(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[BufferPage, None, None]:
        select_clause = self._dataclass_select_clause("buffer_pages", BufferPage)
        rows = self._query_table("buffer_pages", filters, select_clause=select_clause)
        for row in rows:
            yield BufferPage(*row)

    def buffer_chunks_source_table(self) -> Optional[str]:
        """
        Pick the source table for per-(op, addr, bank, core) chunk reads.

        Returns ``"buffer_chunks"`` when the new pre-aggregated table is
        present, ``"buffer_pages"`` when only the legacy table exists, and
        ``None`` when neither is available.
        """
        if self._check_table_exists("buffer_chunks"):
            return "buffer_chunks"
        if self._check_table_exists("buffer_pages"):
            return "buffer_pages"
        return None

    def query_buffer_chunks(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[BufferChunk, None, None]:
        """
        Yield ``BufferChunk`` rows from whichever source table is available.

        Prefers a pre-aggregated ``buffer_chunks`` table; falls back to a
        ``GROUP BY`` aggregation over the legacy ``buffer_pages`` table.
        """
        source = self.buffer_chunks_source_table()
        if source == "buffer_chunks":
            select_clause = self._dataclass_select_clause("buffer_chunks", BufferChunk)
            rows = self._query_table(
                "buffer_chunks", filters, select_clause=select_clause
            )
            for row in rows:
                yield BufferChunk(*row)
            return
        if source == "buffer_pages":
            yield from self._aggregate_buffer_pages_to_chunks(filters)

    def _aggregate_buffer_pages_to_chunks(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[BufferChunk, None, None]:
        """
        Group ``buffer_pages`` rows into ``BufferChunk`` rows on the fly.

        Mirrors the client-side ``aggregatePagesToChunks`` fallback in
        ``src/functions/normalizeBufferPagesResponse.ts`` so both paths emit
        identical chunks: ``chunk_address = MIN(page_address)`` and
        ``chunk_size = MAX(page_address + page_size) - MIN(page_address)``
        per ``(operation_id, device_id, address, bank_id, core_x, core_y,
        buffer_type[, rank])``.
        """
        page_columns = set(self._get_table_columns("buffer_pages"))
        has_rank = "rank" in page_columns

        where_parts: List[str] = ["1=1"]
        params: List[Any] = []
        if filters:
            for column, value in filters.items():
                if value is None:
                    continue
                if isinstance(value, list):
                    if not value:
                        continue
                    placeholders = ", ".join(["?"] * len(value))
                    where_parts.append(f"{column} IN ({placeholders})")
                    params.extend(value)
                else:
                    where_parts.append(f"{column} = ?")
                    params.append(value)
        where_clause = " AND ".join(where_parts)

        rank_select = "rank" if has_rank else "0"
        rank_group = ", rank" if has_rank else ""

        query = f"""
            SELECT
                operation_id,
                device_id,
                address,
                bank_id,
                core_x,
                core_y,
                MIN(page_address) AS chunk_address,
                MAX(page_address + page_size) - MIN(page_address) AS chunk_size,
                MAX(page_size) AS page_size,
                COUNT(*) AS num_pages,
                buffer_type,
                {rank_select} AS rank
            FROM buffer_pages
            WHERE {where_clause}
            GROUP BY
                operation_id, device_id, address,
                bank_id, core_x, core_y, buffer_type{rank_group}
        """

        rows = self.query_runner.execute_query(query, params)
        for row in rows:
            yield BufferChunk(*row)

    def _rank_scoped_join(self, alias: str, table: str, on: str) -> str:
        """Join condition `on`, also matching `<alias>.rank` to `t.rank` where `table`
        and `tensors` both have `rank`, since tensor ids restart on every rank.

        The query must read `tensors` as `t`, and the arguments go into the SQL as
        they are, so pass literals only, never request data. A table without `rank`,
        such as an early `tensor_lifetime`, joins on `on` alone by design.
        """
        if all(self.table_has_rank_column(name) for name in ("tensors", table)):
            return f"{on} AND {alias}.rank = t.rank"
        return on

    def query_tensors(
        self,
        filters: Optional[Dict[str, Any]] = None,
        size_from_buffers: bool = True,
    ) -> Generator[Tensor, None, None]:
        """`size_from_buffers=False` leaves `size` None where `tensors` has no column
        for it, skipping the input, output and `buffers` joins that find one."""
        tensor_columns = self._get_table_columns("tensors")
        size_on_tensors = "size" in tensor_columns
        rank_on_tensors = "rank" in tensor_columns

        device_tensors_exists = self._check_table_exists("device_tensors")
        tensor_lifetime_exists = self._check_table_exists("tensor_lifetime")

        select_core = """
                        t.tensor_id, t.shape, t.dtype, t.layout, t.memory_config,
                        t.device_id, t.address, t.buffer_type"""
        select_parts = [select_core.strip()]
        if rank_on_tensors:
            select_parts.append("t.rank")
        if size_on_tensors:
            select_parts.append("t.size")
        elif size_from_buffers:
            select_parts.append("b.max_size_per_bank AS size")
        else:
            select_parts.append("NULL AS size")

        if device_tensors_exists:
            select_parts.append(
                "GROUP_CONCAT(dt.device_id || ':' || dt.address, ',') AS device_tensors_data"
            )
        else:
            select_parts.append("NULL AS device_tensors_data")

        if tensor_lifetime_exists:
            select_parts.extend(
                [
                    "tl.producer_operation_id",
                    "tl.last_use_operation_id",
                    "tl.deallocate_operation_id",
                    "tl.producer_source_file",
                    "tl.producer_source_line",
                    "tl.last_use_source_file",
                    "tl.last_use_source_line",
                ]
            )
        else:
            select_parts.extend(
                [
                    "NULL AS producer_operation_id",
                    "NULL AS last_use_operation_id",
                    "NULL AS deallocate_operation_id",
                    "NULL AS producer_source_file",
                    "NULL AS producer_source_line",
                    "NULL AS last_use_source_file",
                    "NULL AS last_use_source_line",
                ]
            )

        select_sql = ",\n                        ".join(select_parts)

        group_by = "t.tensor_id"
        if rank_on_tensors:
            group_by += ", t.rank"

        optional_joins: List[str] = []
        if device_tensors_exists:
            dt_join = self._rank_scoped_join(
                "dt", "device_tensors", "dt.tensor_id = t.tensor_id"
            )
            optional_joins.append(f"LEFT JOIN device_tensors dt ON {dt_join}")
        if tensor_lifetime_exists:
            tl_join = self._rank_scoped_join(
                "tl", "tensor_lifetime", "tl.tensor_id = t.tensor_id"
            )
            optional_joins.append(f"LEFT JOIN tensor_lifetime tl ON {tl_join}")

        if size_on_tensors or not size_from_buffers:
            join_lines = optional_joins
        else:
            it_join = self._rank_scoped_join(
                "it", "input_tensors", "it.tensor_id = t.tensor_id"
            )
            ot_join = self._rank_scoped_join(
                "ot", "output_tensors", "ot.tensor_id = t.tensor_id"
            )
            buf_join = self._rank_scoped_join(
                "b",
                "buffers",
                "b.operation_id = COALESCE(it.operation_id, ot.operation_id) "
                "AND t.address = b.address AND t.device_id = b.device_id",
            )
            join_lines = [
                f"LEFT JOIN input_tensors it ON {it_join}",
                f"LEFT JOIN output_tensors ot ON {ot_join}",
                f"LEFT JOIN buffers b ON {buf_join}",
                *optional_joins,
            ]
        join_sql = "".join(f"\n                    {line}" for line in join_lines)
        query = f"""
                    SELECT
                        {select_sql}
                    FROM tensors t{join_sql}
                    WHERE 1=1
                """
        params: List[Any] = []

        if filters:
            for column, value in filters.items():
                if value is None:
                    continue

                if isinstance(value, list):
                    if len(value) == 0:
                        continue
                    placeholders = ", ".join(["?"] * len(value))
                    query += f" AND t.{column} IN ({placeholders})"
                    params.extend(value)
                else:
                    query += f" AND t.{column} = ?"
                    params.append(value)

        query += f" GROUP BY {group_by}"

        rows = self.query_runner.execute_query(query, params)
        for row in rows:
            i = 8
            rank_val = row[i] if rank_on_tensors else 0
            if rank_on_tensors:
                i += 1
            size = row[i]
            i += 1
            device_tensors_data = row[i]
            i += 1

            # Lifetime columns are always present in the SELECT (either real or NULL).
            (
                producer_operation_id,
                last_use_operation_id,
                deallocate_operation_id,
                producer_source_file,
                producer_source_line,
                last_use_source_file,
                last_use_source_line,
            ) = row[i : i + 7]

            # Only build a TensorLifetime object when the LEFT JOIN produced at
            # least one non-NULL value, i.e. this tensor has a lifetime row.
            # An all-NULL result means the table exists but has no entry for
            # this tensor_id, so we keep lifetime=None to avoid sending empty
            # objects for every unmatched tensor in large responses.
            lifetime: Optional[TensorLifetime] = None
            lifetime_values = (
                producer_operation_id,
                last_use_operation_id,
                deallocate_operation_id,
                producer_source_file,
                producer_source_line,
                last_use_source_file,
                last_use_source_line,
            )
            if tensor_lifetime_exists and any(v is not None for v in lifetime_values):
                lifetime = TensorLifetime(
                    producer_operation_id=producer_operation_id,
                    last_use_operation_id=last_use_operation_id,
                    deallocate_operation_id=deallocate_operation_id,
                    producer_source_file=producer_source_file,
                    producer_source_line=producer_source_line,
                    last_use_source_file=last_use_source_file,
                    last_use_source_line=last_use_source_line,
                )

            device_addresses: List[Any] = []

            if device_tensors_data:
                # Keyed by device id: the joins above repeat each pair once per
                # operation that reads or writes the tensor, and the list is
                # indexed by device id, so a repeat must not take a new slot.
                address_by_device_id: Dict[int, int] = {}
                for pair in device_tensors_data.split(","):
                    if pair:
                        device_id_str, address_str = pair.split(":")
                        address_by_device_id[int(device_id_str)] = int(address_str)

                device_addresses = [
                    address_by_device_id.get(device_id)
                    for device_id in range(max(address_by_device_id, default=-1) + 1)
                ]

            yield Tensor(
                row[0],
                row[1],
                row[2],
                row[3],
                row[4],
                row[5],
                row[6],
                row[7],
                device_addresses,
                size=size,
                lifetime=lifetime,
                rank=rank_val,
            )

    def query_input_tensors(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[InputTensor, None, None]:
        select_clause = self._dataclass_select_clause("input_tensors", InputTensor)
        rows = self._query_table("input_tensors", filters, select_clause=select_clause)
        for row in rows:
            yield InputTensor(*row)

    def query_output_tensors(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[OutputTensor, None, None]:
        select_clause = self._dataclass_select_clause("output_tensors", OutputTensor)
        rows = self._query_table("output_tensors", filters, select_clause=select_clause)
        for row in rows:
            yield OutputTensor(*row)

    def query_devices(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Generator[Device, None, None]:
        # Guarded like `query_device_operations` and `query_source_files`. A
        # report missing this table otherwise fails the caller outright, and the
        # agent tools pay a full buffers scan before finding out.
        if not self._check_table_exists("devices"):
            return
        select_clause = self._dataclass_select_clause(
            "devices",
            Device,
            ignore_table_columns=frozenset({"num_storage_cores"}),
        )
        rows = self._query_table("devices", filters, select_clause=select_clause)
        for row in rows:
            yield Device(*row)

    def covered_device_count(self, listed_by_rank: Mapping[Optional[int], int]) -> int:
        """How many devices these ranks' memory figures cover, of those ``devices`` lists.

        A rank that used one chip covers one, however many it lists: tt-metal numbers a
        mesh and its chips in one id space, so a one-chip run can list both. #2225
        """
        if all(listed < 2 for listed in listed_by_rank.values()):
            return sum(listed_by_rank.values())
        one_chip = self._one_chip_ranks()
        return sum(
            1 if rank in one_chip else listed for rank, listed in listed_by_rank.items()
        )

    def _one_chip_ranks(self) -> Set[Optional[int]]:
        """The ranks whose executions all name one chip and whose buffers name at most
        one device, since a second device can hold tensors and run nothing.

        No rank qualifies without executions, which captures before schema 3.5 lack.
        """
        chips_by_rank = self._ids_by_rank("operation_executions", "physical_device_id")
        ranks = {
            rank
            for rank, chips in chips_by_rank.items()
            if len(chips) == 1 and None not in chips
        }
        # `buffers` is a report's largest table, so it is read only for these.
        holders_by_rank = self._ids_by_rank("buffers", "device_id") if ranks else {}
        # A row without a rank could be any rank's.
        unranked = holders_by_rank.get(None, set())
        return {
            rank
            for rank in ranks
            if len(holders_by_rank.get(rank, set()) | unranked) < 2
        }

    def _ids_by_rank(
        self, table_name: str, id_column: str
    ) -> Dict[Optional[int], Set[Optional[int]]]:
        """The distinct ``id_column`` values of each rank's rows, in one read of the table
        however many ranks it holds; nothing when it lacks the column.

        Not ``GROUP BY rank``, which sorts every row first: 3.8 s against 1 s over 15M.
        """
        ids: Dict[Optional[int], Set[Optional[int]]] = {}
        if id_column not in self._get_table_columns(table_name):
            return ids
        rank_column = "rank" if self.table_has_rank_column(table_name) else "NULL"
        for rank, value in self._query_table(
            table_name, columns=[f"DISTINCT {rank_column}", id_column]
        ):
            ids.setdefault(rank, set()).add(value)
        return ids

    def query_tensor_storage(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> List[Tuple[int, Any, Any, Any, Any, Any]]:
        """``(tensor_id, layout, memory_config, address, buffer_type, device_id)`` of
        each ``tensors`` row `filters` match, as stored; ``device_id`` is None where
        the table has no such column.

        `query_tensors` without its joins: `device_tensors` has no index on
        ``tensor_id`` in real captures, so its join scans the table once per
        tensor, and how a tensor is stored needs none of it.
        """
        device_column = (
            "device_id"
            if "device_id" in self._get_table_columns("tensors")
            else "NULL AS device_id"
        )
        return [
            tuple(row)
            for row in self._query_table(
                "tensors",
                filters,
                columns=[
                    "tensor_id",
                    "layout",
                    "memory_config",
                    "address",
                    "buffer_type",
                    device_column,
                ],
            )
        ]

    def iter_device_tensor_locations(
        self, filters: Optional[Dict[str, Any]] = None
    ) -> Iterator[Tuple[int, Any, Any]]:
        """``(tensor_id, device_id, address)`` of each ``device_tensors`` row `filters`
        match, streamed; none where the capture has no such table.

        For a caller wanting many tensors' rows: with no index on ``tensor_id``, one
        pass over the table costs less than a filtered read per batch of ids.
        """
        if not self._check_table_exists("device_tensors"):
            return
        for row in self.query_runner.iter_query(
            *self._table_query(
                "device_tensors", filters, columns=["tensor_id", "device_id", "address"]
            )
        ):
            yield tuple(row)

    def query_producers_consumers(
        self, rank: Optional[int] = None
    ) -> Generator[ProducersConsumers, None, None]:
        rank_on_tensors = self.table_has_rank_column("tensors")
        it_join = self._rank_scoped_join(
            "it", "input_tensors", "it.tensor_id = t.tensor_id"
        )
        ot_join = self._rank_scoped_join(
            "ot", "output_tensors", "ot.tensor_id = t.tensor_id"
        )

        rank_select = ", t.rank" if rank_on_tensors else ""
        group_by = "t.tensor_id" + (", t.rank" if rank_on_tensors else "")

        where_sql = "WHERE 1=1"
        params: List[Any] = []
        if rank_on_tensors and rank is not None:
            where_sql += " AND t.rank = ?"
            params.append(rank)

        query = f"""
            SELECT
                t.tensor_id{rank_select},
                GROUP_CONCAT(ot.operation_id, ', ') AS consumers,
                GROUP_CONCAT(it.operation_id, ', ') AS producers
            FROM
                tensors t
            LEFT JOIN
                input_tensors it ON {it_join}
            LEFT JOIN
                output_tensors ot ON {ot_join}
            {where_sql}
            GROUP BY
                {group_by}
        """
        rows = self.query_runner.execute_query(query, params)
        for row in rows:
            # SQL aliases: ot AS "consumers", it AS "producers" (names are swapped vs semantics).
            if rank_on_tensors:
                tensor_id, rank_val, producers_data, consumers_data = row
            else:
                tensor_id, producers_data, consumers_data = row
                rank_val = 0
            producers = sorted(
                set(map(int, producers_data.strip('"').split(",")))
                if producers_data
                else []
            )
            consumers = sorted(
                set(map(int, consumers_data.strip('"').split(",")))
                if consumers_data
                else []
            )
            yield ProducersConsumers(tensor_id, producers, consumers, rank_val)

    def query_report_metadata(
        self,
    ) -> list[tuple[str, str | None]]:
        """
        Returns all rows from report_metadata (key, value).
        Caller must ensure the table exists (e.g. via _check_table_exists).
        """
        rows = self._query_table("report_metadata", columns=["key", "value"])
        return rows

    def query_next_buffer(
        self, operation_id: int, address: str, rank: Optional[int] = None
    ) -> Optional[Buffer]:
        buf_cols = self._get_table_columns("buffers")
        col_sql = self._dataclass_select_clause(
            "buffers", Buffer, table_alias="buffers"
        )
        where_extra = ""
        params: List[Any] = [address, operation_id]
        if rank is not None and "rank" in buf_cols:
            where_extra = " AND buffers.rank = ?"
            params.append(rank)
        query = f"""
            SELECT
                {col_sql}
            FROM
                buffers
            WHERE
                buffers.address = ?
                AND buffers.operation_id > ?{where_extra}
            ORDER BY buffers.operation_id
        """
        rows = self.query_runner.execute_query(query, params)
        return Buffer(*rows[0]) if rows else None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if isinstance(self.query_runner, LocalQueryRunner):
            self.query_runner.close()
