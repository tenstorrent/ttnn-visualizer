# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Report handles for a stateless tool surface.

The HTTP API keys reports on an `instanceId` the browser holds and `@with_instance`
resolves from the database. A tool call has neither, so a report is loaded once by
path and addressed afterwards by an opaque handle. Nothing here touches the
application's database or a Flask app context -- the query classes only need a
path. (The report's own SQLite file is read, to answer what a report can
answer; that is the capture, not the app's session.) #1995
"""

import csv
import os
import re
import sqlite3
from collections import OrderedDict
from enum import Enum
from pathlib import Path
from typing import (
    Callable,
    Dict,
    Hashable,
    Iterable,
    List,
    Optional,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
)

from ttnn_visualizer import hardware_counters, npe_index, pipeline_stalls
from ttnn_visualizer.csv_queries import (
    PROGRAM_CACHE_HIT_COLUMN,
    PROGRAM_HASH_COLUMN,
    DeviceLogProfilerQueries,
    OpsPerformanceQueries,
)
from ttnn_visualizer.csv_rows import (
    PERF_CSV_ENCODING,
    is_blank_cell,
    is_blank_line,
    open_perf_csv,
    pandas_rows,
)
from ttnn_visualizer.models import Instance
from ttnn_visualizer.perf_report_cache import tt_perf_report_version
from ttnn_visualizer.queries import DatabaseQueries
from ttnn_visualizer.read_only_sqlite import (
    SQLITE_SIDE_FILE_SUFFIXES,
    read_only_connection,
)
from ttnn_visualizer.report_files import (
    ReportFolderRefused,
    refusal,
    uncontained_entries,
    uncontained_named,
)
from ttnn_visualizer.utils import pick_cluster_descriptor_path

# The SQLite database a memory report carries. Named here rather than imported
# because the agent surface once read no tables; its presence is what makes the
# operation, memory and tensor questions answerable, and `agent.operations`
# opens it read-only by this name. #2012
PROFILER_DB_FILE = "db.sqlite"

Cached = TypeVar("Cached")
Answer = TypeVar("Answer")


class CacheVariant(str, Enum):
    """What a handle caches. One builder per member, which is what types the cache."""

    CANONICAL_REPORT = "canonical_report"
    OPERATION_LINK = "operation_link"
    # Which signposts the performance CSV holds, read without generating a report.
    SIGNPOSTS = "signposts"
    # The performance CSV and its device log's architecture, which `tools._pin_source`
    # pins, so a later read can tell whether it is still reading the same capture.
    SOURCE = "source"
    # Each CSV row's tensor signature, which `diff_reports` matches on when asked.
    OP_SIGNATURES = "op_signatures"
    # A capture's group totals per range, which `diff_reports` compares.
    DIFF_TOTALS = "diff_totals"
    # The device log's architecture, clock and cores, which `diff_reports` compares.
    CAPTURE_FACTS = "capture_facts"
    # The detail fields no row of the whole report carries, read once per handle.
    EMPTY_DETAIL_FIELDS = "empty_detail_fields"
    # The device's cores and the report's first calls, which the `flags` group reads,
    # with the flag counts `perf_flags.flagged_rows` keeps on them.
    PERF_FLAG_INPUTS = "perf_flag_inputs"
    # Likely DRAM fallbacks by rank, which every `operation_detail` call reads.
    DRAM_FALLBACKS = "dram_fallbacks"
    # The L1 peak replay by rank, which reads every operation and captured graph.
    L1_PEAK = "l1_peak"
    # Every device op's per-core spread, from one read of the device log.
    CORE_SPREAD = "core_spread"
    # The device log's per-zone totals, which `zone_timings` gives.
    ZONE_TIMINGS = "zone_timings"
    # Every zone's intervals from one read of the device log, which `zone_intervals`
    # answers each zone from.
    ZONE_INTERVALS = "zone_intervals"
    # Buffer Summary's late deallocations by rank and buffer type.
    LATE_DEALLOCATIONS = "late_deallocations"
    # A tt-npe trace's link demand, summed per link and burst from one read.
    NOC_CONGESTION = "noc_congestion"
    # The tt-npe trace a handle first read, so its later calls answer from that read.
    NOC_SOURCE = "noc_source"
    # The operation graph by rank, which `critical_path` and `subgraph_between` read
    # whole and an agent reading a model block by block asks for again and again.
    OP_GRAPH = "op_graph"
    # Every call grouped into its configuration by rank, which `op_configurations` lists.
    OP_CONFIGURATIONS = "op_configurations"
    # The layout moves and their round trips by rank, which `layout_round_trips`
    # finds over every move's tensors and pages through.
    LAYOUT_ROUND_TRIPS = "layout_round_trips"
    # Every hardware counter column by CSV position, which `hw_utilisation` ranks and
    # `stall_breakdown` reads.
    HARDWARE_COUNTERS = "hardware_counters"
    # Frame 0 of every linked operation's stack trace by rank, which `source_lines`
    # files each performance row under.
    CALL_SITES = "call_sites"
    # Whether any op of the capture's CSV has a CB wait, which `stall_breakdown` reads.
    SUM_PROFILING = "sum_profiling"


# Snapshots narrowed by a scope -- a signpost range -- kept at once, across every
# handle. Each is a generated report of up to a whole report's rows, and an agent
# walking per-layer signposts asks for many, so they are evicted least recently
# used rather than pinned; an evicted range costs a full regeneration, since
# nothing underneath keeps generated dicts. Two is one two-capture `diff_reports`,
# and each one more holds another report's rows for the life of the process.
# The detail columns add about 3% to each, since their repeated cells are interned.
MAX_SCOPED_REPORTS = 2

# A capture's diff totals for one range, by op code and signature: about 0.4 KB a
# group, 108 KB for a local capture's 59 op codes and 202 signatures. Kept apart so a
# diff with repeats still reads each window once, and capped so a range walk is bounded.
MAX_SCOPED_DIFF_TOTALS = 64


class UnknownHandleError(ValueError):
    """Raised when a tool is called with a handle that was never loaded."""


class UnsharedSnapshot(Exception):
    """Raised by a builder whose snapshot only the asking handle may keep.

    A report generated with swallowed errors is one: kept under a `share_key`,
    every later handle on that capture would read it, so loading the report again
    would no longer regenerate it.
    """

    def __init__(self, snapshot: object):
        super().__init__("snapshot kept by its handle alone")
        self.snapshot = snapshot


class UnkeptSnapshot(Exception):
    """Raised by a builder that learns only as it builds that no handle may keep it.

    Totals read from a report generated with swallowed errors are one: the handle may
    drop or evict that report, and its next read would then disagree with them. A
    source pin that found no CSV yet is another; see `tools._pin_source`.
    """

    def __init__(self, snapshot: object):
        super().__init__("snapshot kept by no handle")
        self.snapshot = snapshot


class ReportRegistry:
    """Process-local handle → `Instance` map.

    A cache of one would be wrong here: `diff_reports` compares two reports or more,
    which is the whole point of the tool.
    """

    def __init__(self) -> None:
        self._instances: Dict[str, Instance] = {}
        self._reports: Dict[Tuple[Hashable, CacheVariant], object] = {}
        self._scoped_reports: (
            "OrderedDict[Tuple[Hashable, CacheVariant, Hashable], object]"
        ) = OrderedDict()
        self._scoped_totals: (
            "OrderedDict[Tuple[Hashable, CacheVariant, Hashable], object]"
        ) = OrderedDict()
        self._next_id = 1

    def require_contained(self, label: str, directory: Optional[str]) -> None:
        """Refuse the report folder an argument `label` named while it holds a link
        out of itself or anything but regular files and folders: see `report_files`.

        Asked before every read of a handle, so a folder changed after `load_report`
        is refused too. Listed afresh each time, which costs one listing and no call
        per regular file: a kept answer would have to know the folder had not changed,
        and its timestamps do not say so within one tick of the clock. A folder that is
        gone passes: the read that follows says so its own way. One that is there
        and cannot be listed is refused, since its files can still be opened by name
        and nothing has checked them.
        """
        if directory is None:
            return
        _require_where_it_was(label, directory)
        try:
            found = uncontained_entries(Path(directory))
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as error:
            raise ReportFolderRefused(
                f"{label} cannot be listed ({type(error).__name__}), so what it "
                "holds cannot be checked. Only a report folder that can be listed "
                "is read"
            ) from error
        if found:
            raise ReportFolderRefused(refusal(label, found))

    @staticmethod
    def require_trace_contained(label: str, npe_path: Optional[str]) -> None:
        """Refuse a tt-npe trace that is, or has beside it as its index or one of
        that index's SQLite side files, a link or anything but a regular file. By name, since a trace is named on its own: its folder is not a
        report's, and may hold what it likes."""
        if npe_path is None:
            return
        trace = Path(npe_path)
        _require_where_it_was(label, str(trace.parent))
        index = npe_index.get_index_path(trace.name).name
        names = [trace.name, index, *(f"{index}{s}" for s in SQLITE_SIDE_FILE_SUFFIXES)]
        # A trace that is a folder is refused where it is read, by name: as "not a
        # file" at load, and as "no longer a readable file" after it.
        entries = uncontained_named(trace.parent, names, (trace.name,))
        if entries:
            raise ReportFolderRefused(refusal(label, entries))

    def add(
        self,
        profiler_path: Optional[str],
        performance_path: Optional[str],
        npe_path: Optional[str] = None,
    ) -> str:
        handle = f"report-{self._next_id}"
        self._next_id += 1
        self._instances[handle] = Instance(
            instance_id=handle,
            profiler_path=profiler_path,
            performance_path=performance_path,
            npe_path=npe_path,
        )
        return handle

    def get(self, handle: str) -> Instance:
        try:
            instance = self._instances[handle]
        except KeyError:
            known = ", ".join(sorted(self._instances)) or "none"
            raise UnknownHandleError(
                f"unknown handle {handle!r}; loaded handles: {known}"
            ) from None
        self.require_contained(f"{handle}'s memory report", instance.profiler_path)
        self.require_contained(
            f"{handle}'s performance report", instance.performance_path
        )
        self.require_trace_contained(
            f"the folder of {handle}'s tt-npe trace", instance.npe_path
        )
        return instance

    def cached_report(
        self,
        handle: str,
        build: Callable[[Instance], Cached],
        variant: CacheVariant = CacheVariant.CANONICAL_REPORT,
        scope: Hashable = None,
        share_key: Hashable = None,
        keep: bool = True,
    ) -> Cached:
        """Keep one report snapshot per handle, variant and scope.

        `generate_report` re-parses the CSV, shells through tt-perf-report and
        writes three temp files; an agent asking four questions of one report
        should pay for that once. This cache pins one snapshot per handle for the
        registry's lifetime: a loaded handle keeps answering from it even if the
        source changes, and a fresh registry starts empty by construction. The
        MCP server runs in its own process, so nothing here is shared with the
        HTTP app.

        `variant` keeps what is derived from the report apart from the report
        itself: the operation link reads every captured graph, so it is resolved
        once per handle beside the snapshot it was matched against.

        `scope` keeps a narrowed read of the same report -- a signpost range, see
        `tools.SignpostRange` -- apart from the whole one. Unlike the unscoped
        snapshots, scoped ones are not pinned: at most `MAX_SCOPED_REPORTS` are
        kept, least recently used first out, and apart from them at most
        `MAX_SCOPED_DIFF_TOTALS` of the small `DIFF_TOTALS`.

        `share_key` keeps one snapshot for every handle that names the same key
        rather than one per handle. Handles are never released, so an agent that
        calls `load_report` again on an unchanged capture would otherwise pin
        another whole copy of its report each time. A key never equals a handle:
        handles are strings and the keys passed are not. A builder that raises
        `UnsharedSnapshot` has its snapshot kept under the handle instead, and
        that copy answers the handle before the shared one is asked.

        `keep=False` returns a snapshot it had to build without keeping it, for a
        caller that reads what it needs and should not pin a whole report for it. A
        builder that raises `UnkeptSnapshot` has its snapshot returned the same way.
        """
        owners = [handle] if share_key is None else [handle, share_key]
        for owner in owners:
            found, snapshot = self._lookup(owner, variant, scope)
            if found:
                # Each variant has one builder, so the key fixes the type it stored.
                return cast(Cached, snapshot)

        try:
            snapshot, owner = build(self.get(handle)), owners[-1]
        except UnsharedSnapshot as unshared:
            snapshot, owner = unshared.snapshot, handle
        except UnkeptSnapshot as unkept:
            return cast(Cached, unkept.snapshot)
        if keep:
            self._store(owner, variant, scope, snapshot)
        return cast(Cached, snapshot)

    def _scoped(
        self, variant: CacheVariant
    ) -> Tuple["OrderedDict[Tuple[Hashable, CacheVariant, Hashable], object]", int]:
        """The least-recently-used cache a scoped entry of `variant` is kept in, and
        how many it keeps."""
        if variant is CacheVariant.DIFF_TOTALS:
            return self._scoped_totals, MAX_SCOPED_DIFF_TOTALS
        return self._scoped_reports, MAX_SCOPED_REPORTS

    def _lookup(
        self, owner: Hashable, variant: CacheVariant, scope: Hashable
    ) -> Tuple[bool, object]:
        if scope is None:
            key = (owner, variant)
            return key in self._reports, self._reports.get(key)
        scoped, _ = self._scoped(variant)
        scoped_key = (owner, variant, scope)
        if scoped_key not in scoped:
            return False, None
        scoped.move_to_end(scoped_key)
        return True, scoped[scoped_key]

    def _store(
        self, owner: Hashable, variant: CacheVariant, scope: Hashable, snapshot: object
    ) -> None:
        if scope is None:
            self._reports[(owner, variant)] = snapshot
            return
        scoped, size = self._scoped(variant)
        scoped[(owner, variant, scope)] = snapshot
        while len(scoped) > size:
            scoped.popitem(last=False)

    def clear(self) -> None:
        self._instances.clear()
        self._reports.clear()
        self._scoped_reports.clear()
        self._scoped_totals.clear()
        self._next_id = 1


def read_once(
    registry: ReportRegistry,
    handle: str,
    read: Callable[[Instance], Cached],
    *,
    variant: CacheVariant,
    share_key: Hashable,
    refusals: Tuple[Type[Exception], ...],
    check: Callable[[Instance], object] = lambda _: None,
) -> Cached:
    """`read` of a handle's source once per `share_key`, a `refusals` raise cached too,
    since the same bytes fail the same way. On a miss `check` may refuse, uncached.

    The cached error drops its traceback, context and cause, whose frames would keep
    the failed read's data alive for the registry's lifetime.
    """

    def build(instance: Instance) -> Union[Cached, Exception]:
        check(instance)
        try:
            return read(instance)
        except refusals as error:
            error.__traceback__ = error.__context__ = error.__cause__ = None
            return error

    outcome = registry.cached_report(
        handle, build, variant=variant, share_key=share_key
    )
    if isinstance(outcome, Exception):
        raise outcome.with_traceback(None)
    return outcome


def _require_where_it_was(label: str, directory: str) -> None:
    """Refuse a folder that no longer resolves to itself: a handle holds each folder
    resolved, so one of its own or any above it since swapped for a link would send
    every later read somewhere the check at load never looked. A caller may still
    name a folder through a link when it loads one."""
    try:
        resolved = os.path.realpath(directory, strict=True)
    except OSError:
        # Gone: the read that follows says so its own way.
        return
    if resolved != directory:
        raise ReportFolderRefused(
            f"{label} no longer resolves to the folder it was loaded from, so it "
            "is not read: a folder on its path has been replaced by a link. Call "
            "load_report again once it is put back"
        )


def _resolved(label: str, path: Optional[str], directory: bool) -> Optional[str]:
    if path is None:
        return None
    named = Path(path).expanduser()
    if not directory:
        # A trace is named on its own, so the rule is asked of it where it was named:
        # resolved, a link out of its folder is a file in another.
        ReportRegistry.require_trace_contained(
            f"{label}'s folder", str(named.parent.resolve() / named.name)
        )
    resolved = named.resolve()
    if not (resolved.is_dir() if directory else resolved.is_file()):
        kind = "directory" if directory else "file"
        raise ValueError(f"{label} is not a {kind}: {resolved}")
    return str(resolved)


# What `op_graph.read_graph` reads beside `operations`: one place, so the tools
# reading the graph are listed by the same tables they refuse on.
GRAPH_TABLES = ("tensors", "input_tensors", "output_tensors")

# The tables each database tool reads, so answerability is decided per tool
# rather than from one probe. Kept here, beside the inventory that consumes it,
# because `agent.operations` imports this module; it has to stay in step with
# the queries those tools actually run.
TOOL_TABLES: Dict[str, frozenset] = {
    # Not `stack_traces`, even though `called_from` reads it: the raw `no such
    # table` that justified requiring it cannot happen any more, because
    # `query_operation_ids_by_stack_trace` and `query_stack_traces` each guard for
    # the table now, and for a table without the `stack_trace` column. Requiring
    # it withdrew the name search from a capture that can answer it, which is the
    # opposite of the call made for `operation_provenance` below — and that call
    # is the better one. A `called_from` search on a capture with no traces says
    # so in its caveat instead.
    "find_operations": frozenset({"operations"}),
    "memory_profile": frozenset({"buffers", "operations"}),
    "operation_detail": frozenset(
        {"operations", "buffers", "tensors", "input_tensors", "output_tensors"}
    ),
    "tensor_flow": frozenset({"operations", *GRAPH_TABLES}),
    "subgraph_between": frozenset({"operations", *GRAPH_TABLES}),
    # The performance report is optional: without a link the round trips carry no time.
    "layout_round_trips": frozenset({"operations", *GRAPH_TABLES}),
    # `stack_traces` is not required, because the tool answers the argument half
    # without it and says in the response that the capture recorded no call site --
    # 8 of 86 local captures hold the table with no rows. That reasoning covers a
    # table that is empty; a table that is *absent* is handled in `queries.py`,
    # where `query_stack_traces` now guards like its neighbours rather than letting
    # SQLite's `no such table` reach the agent. #2021
    "operation_provenance": frozenset({"operations", "operation_arguments"}),
    # The performance report is optional: without a link the configurations carry no time.
    "op_configurations": frozenset({"operations", "operation_arguments"}),
    # The errors table is optional: a report that predates it is answered with a caveat.
    "errors": frozenset({"operations"}),
    # `buffers` as the app needs it: `/api/operations` joins it for a tensor's size.
    "dram_fallbacks": frozenset(
        {
            "operations",
            "operation_arguments",
            "buffers",
            "tensors",
            "input_tensors",
            "output_tensors",
        }
    ),
    "l1_peak": frozenset(
        {
            "operations",
            "captured_graph",
            "buffers",
            "devices",
            "tensors",
            "input_tensors",
            "output_tensors",
        }
    ),
    # Not `stack_traces`: without it the holds are listed with no call site, and said so.
    "late_deallocations": frozenset(
        {"operations", "buffers", "tensors", "input_tensors", "output_tensors"}
    ),
}


# The graph, and the captured graphs the link aligns to weigh it.
_CRITICAL_PATH_TABLES = TOOL_TABLES["subgraph_between"] | {"captured_graph"}
# The captured graphs the link aligns, and the stack traces each linked row is filed by.
_SOURCE_LINES_TABLES = frozenset({"operations", "captured_graph", "stack_traces"})


def _read_profiler_db(
    profiler_path: Optional[str],
    read: Callable[[sqlite3.Connection], Answer],
    default: Answer,
) -> Answer:
    """`read` on the memory report database, or `default` when there is none to read.

    A truncated or non-SQLite file is a broken capture, and `default` is the honest
    answer for it, as for a missing one.
    """
    if profiler_path is None:
        return default
    db_file = Path(profiler_path, PROFILER_DB_FILE)
    if not db_file.is_file():
        return default
    try:
        connection = read_only_connection(db_file)
    except sqlite3.Error:
        return default
    try:
        return read(connection)
    except sqlite3.Error:
        return default
    finally:
        connection.close()


def _readable_tables(profiler_path: Optional[str]) -> frozenset:
    """The tables a memory report database actually holds, or nothing.

    Presence of the file is not enough, twice over. A zero-byte `db.sqlite`
    opens as a valid empty database, and a truncated capture can hold
    `operations` while missing `buffers` or `tensors` -- either way a presence
    check advertised all four tools and then failed them with "no such table",
    the precise thing this function exists to avoid. One `sqlite_master` read
    answers for every tool and is cheaper than the calls an agent would
    otherwise spend finding out.
    """
    return _read_profiler_db(
        profiler_path,
        lambda connection: frozenset(
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        ),
        frozenset(),
    )


# Columns tt-perf-report requires before it can produce a report without exiting.
TOP_OPS_REQUIRED_COLUMNS = frozenset({"OP CODE", "OP TYPE", "DEVICE ID"})


def _csv_columns(path: Optional[Path]) -> frozenset:
    """The CSV's header names, or nothing when it cannot be read."""
    if path is None:
        return frozenset()
    try:
        with open_perf_csv(path) as source:
            return frozenset(next(pandas_rows(source), []))
    except (OSError, UnicodeDecodeError, csv.Error):
        return frozenset()


def _scan_csv(path: Path, encoding: str, skip_preamble: bool) -> Tuple[List[str], bool]:
    """The header row pandas reads, and whether it reads a data row after it."""
    with path.open(encoding=encoding, newline="") as source:
        if skip_preamble:
            source.readline()
        header = next(pandas_rows(source), [])
        # Read to the end rather than stopping at the first row: the tools
        # decode the whole file, so a bad byte anywhere has to be found here.
        # Line by line, so a large capture is never held in memory.
        has_data_row = False
        for line in source:
            has_data_row = has_data_row or not is_blank_line(line)
    return header, has_data_row


def _checked_csv_header(
    path: Path,
    required: frozenset,
    *,
    encoding: str,
    skip_preamble: bool = False,
    strip_header: bool = False,
) -> Tuple[Optional[str], frozenset]:
    """Why the tool reading this CSV would fail on it, or None, with the header read.

    The keywords mirror how that tool reads the file, so the check refuses
    exactly what the read would: `encoding` is what it decodes with,
    `skip_preamble` drops a first line it skips, and `strip_header` strips
    header cells it strips. The header is empty when it could not be read.
    """
    try:
        header, has_data_row = _scan_csv(path, encoding, skip_preamble)
    except OSError as error:
        return f"unreadable: {error.strerror or error}", frozenset()
    except UnicodeDecodeError as error:
        return (
            f"not {error.encoding} text (byte {error.start} cannot be decoded)",
            frozenset(),
        )
    except csv.Error as error:
        return f"malformed header: {error}", frozenset()

    if strip_header:
        header = [cell.strip() for cell in header]
    columns = frozenset(header)
    # pandas reads a line of commas as a header of no names: still an empty file.
    if not has_data_row and all(is_blank_cell(cell) for cell in header):
        return "empty", columns
    absent = required - columns
    if absent:
        return f"missing columns: {', '.join(sorted(absent))}", columns
    if not has_data_row:
        return "no data rows", columns
    return None, columns


def _perf_csv_problem(path: Optional[Path]) -> Optional[str]:
    """Why tt-perf-report cannot report on this CSV, or None when it can.

    None too when there is no CSV, which `performance_csv` being null already says.
    """
    if path is None:
        return None
    return _checked_csv_header(
        path, TOP_OPS_REQUIRED_COLUMNS, encoding=PERF_CSV_ENCODING
    )[0]


def _perf_csv(instance: Instance) -> Optional[Path]:
    """The ops perf CSV the tools read, or None when the handle has none."""
    # The selector the tools actually read through, not a second glob. Picking
    # the lexicographically first file here while `get_local_ops_perf_file_path`
    # picks the newest meant `load_report` could name one capture and `top_ops`
    # analyse another in a directory holding two.
    if not instance.performance_path:
        return None
    try:
        return Path(OpsPerformanceQueries.get_local_ops_perf_file_path(instance))
    except Exception:
        return None


def perf_csv_columns(instance: Instance) -> frozenset:
    """The header of the ops perf CSV the tools read, or nothing without one."""
    return _csv_columns(_perf_csv(instance))


# The largest real cluster descriptor is 28 KB; one past this is not read at all.
MAX_DESCRIPTOR_CHARS = 1_000_000
# One chip's entry in the descriptor's `arch` mapping, as tt-metal names architectures.
_ARCH_ENTRY = re.compile(r"""\d+\s*:\s*(['"]?)([A-Za-z][A-Za-z0-9_]{0,63})\1""")


def _distinct_devices(connection: sqlite3.Connection) -> Optional[int]:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(devices)")}
    if "device_id" not in columns:
        return None
    rank_column = "rank" if "rank" in columns else "NULL"
    listed_by_rank = connection.execute(
        "SELECT rank, COUNT(*) FROM "
        f"(SELECT DISTINCT device_id, {rank_column} AS rank FROM devices) GROUP BY rank"
    ).fetchall()
    queries = DatabaseQueries(connection=connection)
    return sum(
        1 if queries.ran_on_one_chip(rank) else count for rank, count in listed_by_rank
    )


def _profiler_device_count(profiler_path: Optional[str]) -> Optional[int]:
    """Devices in the memory report database, each rank's counted, or None without them.

    Distinct, since some captures write a device's row more than once. A rank that ran
    on one chip counts one, since `devices` can list its mesh as well.
    """
    return _read_profiler_db(profiler_path, _distinct_devices, None)


def _without_comment(line: str) -> str:
    """`line` before a YAML comment: a `#` that starts it or follows whitespace.

    Found with `find`, since a regex for whitespace then `#` backtracks
    quadratically over a long run of whitespace that no `#` ends.
    """
    start = line.find("#")
    while start > 0 and not line[start - 1].isspace():
        start = line.find("#", start + 1)
    return line if start < 0 else line[:start].rstrip()


def _arch_names(entries: Iterable[str]) -> List[str]:
    names = []
    for entry in entries:
        match = _ARCH_ENTRY.fullmatch(entry.strip())
        if match is None:
            return []
        names.append(match.group(2))
    return sorted(set(names))


def _descriptor_arch_names(text: str) -> List[str]:
    """The names in a cluster descriptor's top-level `arch` mapping, or none.

    Read as text rather than parsed as YAML: a capture's file can nest or alias its
    way to a crash or a flood, and only these names are wanted. tt-metal writes the
    mapping as a block, and older releases as a flow mapping across lines.
    """
    lines = (_without_comment(line) for line in text.splitlines())
    for line in lines:
        header = line.rstrip()
        if header in ("arch:", "arch: {"):
            break
        if header.startswith("arch: {") and header.endswith("}"):
            return _arch_names(
                entry for entry in header[len("arch: {") : -1].split(",") if entry
            )
    else:
        return []
    flow = header.endswith("{")
    entries: List[str] = []
    for line in lines:
        if flow and line.strip() == "}":
            return _arch_names(entries)
        if not flow and line.strip() and not line[0].isspace():
            break
        if line.strip():
            entries.append(line.strip().rstrip(",") if flow else line)
    return [] if flow else _arch_names(entries)


def _cluster_descriptor_arch(profiler_path: Optional[str]) -> Optional[str]:
    """The chip architecture rank 0's cluster descriptor names, as it spells it.

    The memory report database records no architecture; tt-metal writes this file beside
    it. Older descriptors spell Wormhole `Wormhole`, so the name is passed through
    rather than normalised, and chips that differ are joined with commas.
    """
    if profiler_path is None:
        return None
    try:
        path, _ = pick_cluster_descriptor_path(Path(profiler_path), 0)
        if path is None:
            return None
        with path.open(encoding="utf-8", errors="replace") as source:
            text = source.read(MAX_DESCRIPTOR_CHARS + 1)
    except OSError:
        return None
    # A cut could fall inside the `arch` block, and part of it would read as all.
    if len(text) > MAX_DESCRIPTOR_CHARS:
        return None
    return ", ".join(_descriptor_arch_names(text)) or None


def _hardware(
    instance: Instance, capture: Dict[str, str], perf_csv: Optional[Path]
) -> Dict[str, object]:
    """Which architecture and how many devices, keyed by where each figure is read.

    Keyed rather than merged because a handle's two reports can come from different
    runs, and a mismatch between them is worth seeing.
    """
    arch: Dict[str, object] = {}
    if capture.get("ARCH"):
        arch["device_log"] = capture["ARCH"]
    descriptor_arch = _cluster_descriptor_arch(instance.profiler_path)
    if descriptor_arch is not None:
        arch["cluster_descriptor"] = descriptor_arch

    # The performance CSV's count is added with its signposts, read in the same pass.
    device_count: Dict[str, int] = {}
    profiler_devices = _profiler_device_count(instance.profiler_path)
    if profiler_devices is not None:
        device_count["profiler"] = profiler_devices

    result: Dict[str, object] = {"arch": arch, "device_count": device_count}
    if perf_csv is not None:
        result["tt_perf_report_version"] = tt_perf_report_version()
    return result


def _answerable_device_log_columns(instance: Instance) -> Optional[frozenset]:
    """The header of a `profile_log_device.csv` that decodes cleanly, has the columns
    `zone_timings` reads and holds at least one data row, or None. #2184"""
    path = DeviceLogProfilerQueries.device_log_path(instance)
    if path is None:
        return None
    # pandas decodes it as UTF-8, `__enter__` skips the `ARCH: …` line, and the
    # header's leading spaces are stripped before any column is looked up.
    problem, columns = _checked_csv_header(
        path,
        DeviceLogProfilerQueries.ZONE_TIMINGS_COLUMNS,
        encoding="utf-8",
        skip_preamble=True,
        strip_header=True,
    )
    return columns if problem is None else None


# The tools that cannot answer without the performance CSV, which `_inventory` lists
# only for a CSV tt-perf-report can read; `operation_detail` answers without its rows.
PERF_CSV_TOOLS = frozenset(
    {
        "top_ops",
        "op_breakdown",
        "program_cache",
        "core_spread",
        "critical_path",
        "hw_utilisation",
        "source_lines",
        "stall_breakdown",
    }
)


def _inventory(instance: Instance, perf_csv: Optional[Path]) -> Dict[str, object]:
    """What this report can actually answer.

    Reported up front because the report kinds are independent: a Blaze-style
    run is performance-only, and an agent that assumes otherwise spends calls
    discovering it one error at a time.
    """
    available: List[str] = []
    missing: List[str] = []

    def record(name: str, present: bool) -> None:
        (available if present else missing).append(name)

    perf_columns = _csv_columns(perf_csv)
    # These tools run tt-perf-report, which needs its key columns and a data row.
    perf_csv_problem = _perf_csv_problem(perf_csv)
    perf_ready = perf_csv is not None and perf_csv_problem is None

    def record_perf(name: str, also: bool = True) -> None:
        # `without_performance_csv` moves only these, so no CSV gate goes unnamed.
        assert name in PERF_CSV_TOOLS, f"{name} is gated on the CSV but not named"
        record(name, perf_ready and also)

    record_perf("top_ops")
    record_perf("op_breakdown")
    # Older captures carry neither column, and every count would then be zero.
    record_perf(
        "program_cache", {PROGRAM_HASH_COLUMN, PROGRAM_CACHE_HIT_COLUMN} <= perf_columns
    )
    counter_header = hardware_counters.discover(perf_columns)
    record_perf("hw_utilisation", counter_header.has_counters)
    record_perf("stall_breakdown", pipeline_stalls.has_thread_counters(counter_header))

    profiler_path = instance.profiler_path
    device_log_columns = _answerable_device_log_columns(instance)
    record("zone_timings", device_log_columns is not None)
    # Both read zone starts apart from ends (a phase column) as time, against a clock.
    zones_timed = (
        device_log_columns is not None
        and bool(DeviceLogProfilerQueries.ZONE_PHASE_TOKENS.keys() & device_log_columns)
        and DeviceLogProfilerQueries.clock_mhz(instance) is not None
    )
    record("zone_intervals", zones_timed)
    # Joins a perf row to its zones, so it needs the performance CSV as well.
    record_perf("core_spread", zones_timed)

    # Per tool, against the tables it reads. A partial capture can answer
    # `find_operations` and none of the rest, and saying so is the whole point
    # of this list.
    tables = _readable_tables(profiler_path)
    for tool_name, required in TOOL_TABLES.items():
        record(tool_name, required <= tables)
    # Weighs the graph by the linked rows' device time, so it needs the graph's
    # tables, the captured graphs the link aligns, and a CSV to align them with.
    record_perf("critical_path", _CRITICAL_PATH_TABLES <= tables)
    record_perf("source_lines", _SOURCE_LINES_TABLES <= tables)

    # Only its first bytes here; the first call reads it whole and refuses it then.
    record(
        "noc_congestion",
        instance.npe_path is not None
        and npe_index.looks_like_trace(Path(instance.npe_path)),
    )

    return {
        # Tool names only. `operations` used to appear here whenever a `db.sqlite`
        # was present, but no such tool was registered — so the list handed an
        # agent a name it could not call.
        "answerable": available,
        "unanswerable": missing,
        "performance_csv": perf_csv.name if perf_csv else None,
        # Why the tools that read it are unanswerable when a CSV is present,
        # so an agent can tell an empty capture from a corrupt one.
        "performance_csv_problem": perf_csv_problem,
        # Kept as a key, and now empty: the database questions have tools. What
        # stays unexposed is page-level (`buffer_pages`), which is millions of rows
        # on an ordinary capture and needs a different shape than a tool response.
        "data_present_without_tools": [],
    }


def without_performance_csv(
    loaded: Dict[str, object], problem: str
) -> Dict[str, object]:
    """`load_report`'s answer for a CSV that passes `_inventory`'s line scan but does
    not parse: why, and the tools that need it unanswerable. #2198"""
    kept: List[str] = []
    moved: List[str] = []
    for name in cast(List[str], loaded["answerable"]):
        (moved if name in PERF_CSV_TOOLS else kept).append(name)
    return {
        **loaded,
        "answerable": kept,
        "unanswerable": [*cast(List[str], loaded["unanswerable"]), *moved],
        "performance_csv_problem": problem,
    }


def _memory_report_argument(
    memory_report_path: Optional[str], profiler_path: Optional[str]
) -> Tuple[str, Optional[str]]:
    """The memory report path and the argument name it came in under.

    Both names are accepted together only when they agree, so a caller passing both
    cannot load a different report than the one it meant.
    """
    if profiler_path is not None and memory_report_path not in (None, profiler_path):
        raise ValueError(
            "memory_report_path and profiler_path name different paths; "
            "pass only memory_report_path"
        )
    if memory_report_path is not None:
        return "memory_report_path", memory_report_path
    return "profiler_path", profiler_path


def load_report(
    registry: ReportRegistry,
    profiler_path: Optional[str] = None,
    performance_path: Optional[str] = None,
    memory_report_path: Optional[str] = None,
    npe_path: Optional[str] = None,
) -> Dict[str, object]:
    """Register a report by path and describe what it holds.

    ``memory_report_path`` is the preferred name for the memory report directory;
    ``profiler_path`` is its former name, still accepted. Each new argument goes after
    the ones before it, so positional callers keep binding what they did.

    The answerable list is final only after ``tools.with_signposts``, which moves
    ``PERF_CSV_TOOLS`` to unanswerable for a CSV pandas cannot parse.
    """
    memory_label, memory_path = _memory_report_argument(
        memory_report_path, profiler_path
    )
    if memory_path is None and performance_path is None and npe_path is None:
        raise ValueError(
            "one of memory_report_path, performance_path or npe_path is required"
        )

    profiler = _resolved(memory_label, memory_path, directory=True)
    performance = _resolved("performance_path", performance_path, directory=True)
    npe = _resolved("npe_path", npe_path, directory=False)
    # Before a handle exists, so a refused folder leaves none behind to call.
    registry.require_contained(memory_label, profiler)
    registry.require_contained("performance_path", performance)
    registry.require_trace_contained("npe_path's folder", npe)
    handle = registry.add(profiler, performance, npe)
    instance = registry.get(handle)

    metadata: Dict[str, str] = {}
    if DeviceLogProfilerQueries.device_log_path(instance) is not None:
        metadata = DeviceLogProfilerQueries.read_capture_metadata(instance)

    # Found once: the newest CSV is picked by scanning the directory.
    perf_csv = _perf_csv(instance)
    return {
        "handle": handle,
        "profiler_path": profiler,
        "performance_path": performance,
        "npe_path": npe,
        "capture": metadata,
        **_hardware(instance, metadata, perf_csv),
        **_inventory(instance, perf_csv),
    }


__all__ = [
    "OpsPerformanceQueries",
    "PERF_CSV_TOOLS",
    "ReportRegistry",
    "UnknownHandleError",
    "load_report",
    "perf_csv_columns",
    "read_once",
    "without_performance_csv",
]
