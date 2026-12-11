# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The agent tool surface: bounded results, a stated projection, honest caveats.

The tools an agent reaches for have a failure mode the UI does not: a wrong
answer is indistinguishable from a right one, because nothing renders next to it
for a human to sanity-check. So the properties pinned here are the ones that
keep an answer honest — that the projection is canonical rather than the view's,
that a total on a partitioned run carries its caveat, that a limit is capped,
and that a zone pairing survives the chunk boundary it is invisible across.
See #1995.
"""

import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import matplotlib
import pytest
from ttnn_visualizer import csv_queries, perf_report_cache
from ttnn_visualizer.agent import handles, row_cells, server, tools
from ttnn_visualizer.agent.bounds import MAX_LIMIT
from ttnn_visualizer.agent.handles import (
    MAX_SCOPED_DIFF_TOTALS,
    MAX_SCOPED_REPORTS,
    PERF_CSV_TOOLS,
    CacheVariant,
    ReportRegistry,
    UnkeptSnapshot,
    UnknownHandleError,
    load_report,
    without_performance_csv,
)
from ttnn_visualizer.csv_queries import (
    DegradedPerformanceReport,
    DeviceLogProfilerQueries,
    ResolvedSignposts,
)
from ttnn_visualizer.event_logging import (
    EVENT_FIELD,
    EVENT_LOG_FILENAME,
    OUTCOME_FIELD,
    RECORDING_DISABLED_ENV_VAR,
    TOOL_FIELD,
    EventLogEvent,
    McpToolName,
    McpToolOutcome,
    get_application_version,
)
from ttnn_visualizer.exceptions import DataFormatError, InvalidSignpostRange
from ttnn_visualizer.models import Instance
from ttnn_visualizer.tests.event_log_readers import (
    parse_event_log_line,
    read_event_log_lines,
)
from ttnn_visualizer.tests.hardware_counter_capture import counter_rows
from ttnn_visualizer.tests.smoke_capture import (
    SIGNPOST_START_POSITION,
    SIGNPOSTED_WINDOW_IDS,
    SMOKE_CAPTURE_DIR,
    append_unparsable_row,
    load_before_csv,
    signpost,
    signposted_rows,
    smoke_rows,
    write_ops_perf,
)
from ttnn_visualizer.tests.test_device_log_columns import (
    MODERN_HEADER,
    PREAMBLE,
    _drop_column,
    modern_row,
    write_device_log,
)
from ttnn_visualizer.utils import newest_ops_perf_file

# What a CSV pandas cannot parse is refused with, ahead of pandas' own wording.
SIGNPOST_PREFIX = "could not read the report's signposts"

ZONED_ROWS = [
    # Two cores running the same zone, so `cores` counts distinctly from
    # `occurrences`.
    "1,1,1,BRISC,10,1000,0,1,,,MATMUL,ZONE_START,1,brisc.cc,",
    "1,1,1,BRISC,11,1400,0,1,,,MATMUL,ZONE_END,1,brisc.cc,",
    "1,2,1,BRISC,12,2000,0,1,,,MATMUL,ZONE_START,1,brisc.cc,",
    "1,2,1,BRISC,13,2100,0,1,,,MATMUL,ZONE_END,1,brisc.cc,",
    "1,1,1,NCRISC,14,3000,0,1,,,READ,ZONE_START,1,ncrisc.cc,",
    "1,1,1,NCRISC,15,3050,0,1,,,READ,ZONE_END,1,ncrisc.cc,",
]

# The same core coordinates on a second PCIe slot. Every capture in `reports/`
# spans several slots -- 8 and 32 -- so coordinates alone are not a core.
TWO_SLOT_ROWS = [
    "1,1,1,BRISC,10,1000,0,1,,,MATMUL,ZONE_START,1,brisc.cc,",
    "1,1,1,BRISC,11,1200,0,1,,,MATMUL,ZONE_END,1,brisc.cc,",
    "2,1,1,BRISC,12,5000,0,1,,,MATMUL,ZONE_START,1,brisc.cc,",
    "2,1,1,BRISC,13,5300,0,1,,,MATMUL,ZONE_END,1,brisc.cc,",
]

# No `type` column, so a start cannot be told from an end.
UNTYPED_HEADER = (
    "PCIe slot, core_x, core_y, RISC processor type, timer_id,"
    " time[cycles since reset], data, run host ID, zone name, source line,"
    " source file"
)
UNTYPED_ROWS = [
    "1,1,1,BRISC,10,1000,0,1,MATMUL,1,brisc.cc",
    "1,1,1,BRISC,11,1400,0,1,MATMUL,1,brisc.cc",
]


def _perf_report(rows, signpost_range_ignored=False):
    return {
        "report": rows,
        "stacked_report": [],
        "signposts": [],
        "signpost_range_ignored": signpost_range_ignored,
    }


def _row(**overrides):
    row = {
        "id": "1",
        "op_code": "Matmul",
        "device_time": "10.0",
        "cores": "64",
        "device": "0",
        "op_to_op_gap": "1.0",
        "total_percent": "50.0",
    }
    row.update(overrides)
    return row


# Claude Code cuts a tool description past this many characters.
_CLIENT_TOOL_DESCRIPTION_LIMIT = 2048

# The signposts a patched handle "holds", in file order. Every name the mocked
# tests range over is here, since a name a report lacks is now refused against this
# list before a report is generated.
_PATCHED_SIGNPOSTS = ["PERF_DECODE", "PERF_DECODE_END", "A", "B", "C", "START", "END"]


def _signposts_in(*handles):
    """Patch the signpost read: the named handles' CSVs hold `_PATCHED_SIGNPOSTS`,
    others none.

    The mocked tests write no CSV for `range_ignored` to read.
    """

    def resolve(instance):
        held = instance.instance_id in handles
        names = (
            {name: [index] for index, name in enumerate(_PATCHED_SIGNPOSTS)}
            if held
            else {}
        )
        return ResolvedSignposts(names, True, 1)

    return patch.object(tools, "_resolve_signposts", side_effect=resolve)


def _touch_after(older, newer, times=None):
    """Make `newer` the ops_perf CSV `newest_ops_perf_file` picks over `older`,
    leaving `older` untouched.

    It ranks by ctime, which a test cannot set: every `os.utime` stamps it with
    the filesystem's clock, so only the order of the calls decides. Back to back,
    both can land on one tick of a coarse clock and tie, and a tie falls to glob
    order. Touch `newer` again until its ctime is strictly later, whatever the
    timestamp resolution. Compare as it does, with the float `os.path.getctime`,
    which can call two ctimes a few nanoseconds apart equal.
    """
    deadline = time.monotonic() + 5
    while True:
        os.utime(newer, times)
        if os.path.getctime(newer) > os.path.getctime(older):
            return
        assert time.monotonic() < deadline, "ctimes never separated"
        time.sleep(0.01)


def _rewrite_capture(directory):
    write_ops_perf(directory, signposted_rows()[:-1])


def _supersede_capture(directory):
    """A newer ops_perf CSV beside the first, which stays untouched: touching it would
    change the source `_require_same_source` compares, refusing for the wrong reason."""
    original = directory / "ops_perf_results.csv"
    newer = directory / "ops_perf_results_newer.csv"
    newer.write_text(original.read_text())
    _touch_after(original, newer, (time.time() + 1, time.time() + 1))
    assert newest_ops_perf_file(directory) == newer


def _write_header_only(directory):
    """The ops_perf CSV of a run that has written its header and no row yet."""
    path = write_ops_perf(directory, signposted_rows())
    path.write_text(path.read_text().splitlines(keepends=True)[0])


# The window `signposted_rows()` bounds.
_PERF_WINDOW = tools.SignpostRange("PERF_START", "PERF_END")


def _read_whole(registry, handle):
    """`top_ops` of the whole report: it pins the CSV in `canonical_report`."""
    return tools.top_ops(registry, handle)


def _read_window(registry, handle):
    """`top_ops` of `_PERF_WINDOW`: it pins the CSV earlier, reading the signposts."""
    return tools.top_ops(registry, handle, **_PERF_WINDOW.as_overrides())


def _touch_in_order(older, newer):
    """`_touch_after`, with both mtimes aged too, for any reader that uses them."""
    os.utime(older, (1000, 1000))
    _touch_after(older, newer, (2000, 2000))


# The tools in `PERF_CSV_TOOLS` that also read the memory report database, and the
# tables they need beyond `TOOL_TABLES`'s. A new one goes in both.
_DATABASE_PERF_TOOLS = frozenset({"critical_path", "source_lines"})
_DATABASE_PERF_TOOL_TABLES = frozenset({"captured_graph", "stack_traces"})


class TestPerfCsvTools:
    """The tools a CSV that does not parse leaves unanswerable. #2198"""

    def test_they_are_the_tools_the_inventory_lists_only_for_a_readable_csv(self):
        """With everything else present, a CSV problem flips exactly these."""
        everything = frozenset().union(
            *handles.TOOL_TABLES.values(), _DATABASE_PERF_TOOL_TABLES
        )
        instance = Instance(
            instance_id="x", profiler_path="p", performance_path="q", npe_path=None
        )

        def answerable(problem):
            with (
                patch.object(handles, "_perf_csv_problem", return_value=problem),
                patch.object(
                    handles,
                    "_csv_columns",
                    return_value=frozenset(
                        {
                            "PROGRAM HASH",
                            "PROGRAM CACHE HIT",
                            "FPU Util Avg (%)",
                            "Thread 0 Stall Rate Avg (%)",
                        }
                    ),
                ),
                patch.object(
                    handles,
                    "_answerable_device_log_columns",
                    return_value=frozenset({"type"}),
                ),
                patch.object(
                    handles.DeviceLogProfilerQueries, "clock_mhz", return_value=1000
                ),
                patch.object(handles, "_readable_tables", return_value=everything),
            ):
                return set(handles._inventory(instance, Path("q.csv"))["answerable"])

        assert answerable(None) - answerable("bad") == PERF_CSV_TOOLS

    @staticmethod
    def _capture(directory, parses):
        """Beside a device log, with the program-cache and counter columns, so every
        moved tool but `critical_path` and `source_lines`, which need a database,
        starts answerable."""
        write_ops_perf(
            directory,
            counter_rows(
                [
                    {**row, "PROGRAM HASH": "1", "PROGRAM CACHE HIT": "False"}
                    for row in smoke_rows()
                ]
            ),
        )
        write_device_log(directory, MODERN_HEADER, ZONED_ROWS)
        if not parses:
            append_unparsable_row(directory)
        registry = ReportRegistry()
        loaded = tools.with_signposts(
            registry, load_report(registry, performance_path=str(directory))
        )
        return registry, loaded

    def test_a_csv_pandas_cannot_parse_moves_them_and_no_other(self, tmp_path):
        """`core_spread` and `program_cache` move with the rest, and the zone tools stay."""
        moved = PERF_CSV_TOOLS - _DATABASE_PERF_TOOLS
        _, sound = self._capture(tmp_path / "sound", parses=True)
        _, loaded = self._capture(tmp_path / "unclosed", parses=False)

        assert moved <= set(sound["answerable"])
        assert set(loaded["answerable"]) == {"zone_timings", "zone_intervals"}
        assert moved <= set(loaded["unanswerable"])
        assert len(loaded["unanswerable"]) == len(set(loaded["unanswerable"]))
        assert set(loaded["answerable"]).isdisjoint(loaded["unanswerable"])
        assert SIGNPOST_PREFIX in loaded["performance_csv_problem"]
        assert "signposts" not in loaded
        assert "signposts_problem" not in loaded

    @pytest.mark.parametrize(
        "tool", ["top_ops", "op_breakdown", "core_spread", "program_cache"]
    )
    def test_each_tool_it_moves_refuses_the_csv(self, tmp_path, tool):
        registry, loaded = self._capture(tmp_path, parses=False)

        with pytest.raises(DataFormatError, match=SIGNPOST_PREFIX):
            getattr(tools, tool)(registry, loaded["handle"])

    def test_without_performance_csv_moves_only_the_csv_tools(self):
        loaded = {
            "handle": "h",
            "answerable": ["find_operations", "top_ops", "zone_timings"],
            "unanswerable": ["critical_path"],
            "performance_csv_problem": None,
        }

        moved = without_performance_csv(loaded, "could not parse")

        assert moved == {
            "handle": "h",
            "answerable": ["find_operations", "zone_timings"],
            "unanswerable": ["critical_path", "top_ops"],
            "performance_csv_problem": "could not parse",
        }


class TestReportInventory:
    def test_a_performance_only_report_says_which_tools_apply(self, tmp_path):
        """The Blaze-shaped case: perf data, no SQLite, no graph capture.

        An agent told only "loaded" would spend a call each discovering that the
        operation questions have no input.
        """
        write_device_log(tmp_path, MODERN_HEADER, ZONED_ROWS)
        write_ops_perf(tmp_path, smoke_rows()).rename(
            tmp_path / "ops_perf_results_x.csv"
        )

        loaded = load_report(ReportRegistry(), performance_path=str(tmp_path))

        assert loaded["handle"] == "report-1"
        assert set(loaded["answerable"]) == {
            "top_ops",
            "op_breakdown",
            "zone_timings",
            "zone_intervals",
            "core_spread",
        }
        assert set(loaded["unanswerable"]) == {
            # The CSV here has no PROGRAM HASH or PROGRAM CACHE HIT column.
            "program_cache",
            # Nor any hardware counter column.
            "hw_utilisation",
            "stall_breakdown",
            "find_operations",
            "operation_detail",
            "memory_profile",
            "tensor_flow",
            "operation_provenance",
            "op_configurations",
            "errors",
            "dram_fallbacks",
            "l1_peak",
            "late_deallocations",
            "noc_congestion",
            "critical_path",
            "layout_round_trips",
            "source_lines",
            "subgraph_between",
        }
        assert loaded["capture"]["ARCH"] == "wormhole_b0"
        assert loaded["performance_csv"] == "ops_perf_results_x.csv"
        assert loaded["performance_csv_problem"] is None

    def test_it_never_names_a_tool_that_is_not_registered(self, tmp_path):
        """`operations` was listed whenever a `db.sqlite` was present, but no such
        tool existed — so an agent reading the list had a name it could not call.
        Every name in either list must be one the transport registers."""
        write_device_log(tmp_path, MODERN_HEADER, [])
        profiler = tmp_path / "profiler"
        profiler.mkdir()
        (profiler / "db.sqlite").write_text("", encoding="utf-8")

        loaded = load_report(
            ReportRegistry(),
            profiler_path=str(profiler),
            performance_path=str(tmp_path),
        )

        registered = set(server._tool_table(ReportRegistry()))
        assert set(loaded["answerable"]) | set(loaded["unanswerable"]) <= registered
        assert loaded["data_present_without_tools"] == []

    def test_a_partial_database_answers_only_what_it_can(self, tmp_path):
        """A truncated capture can hold `operations` and not `buffers`. Probing
        one table advertised all four tools and then failed three of them with
        "no such table" -- the same broken promise as naming an unregistered
        tool, for the same reason. #2012
        """
        profiler = tmp_path / "profiler"
        profiler.mkdir()
        connection = sqlite3.connect(profiler / "db.sqlite")
        connection.executescript(
            "CREATE TABLE operations (operation_id int, name text, duration float);"
        )
        connection.commit()
        connection.close()

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["answerable"] == ["find_operations", "errors"]
        assert {
            "memory_profile",
            "operation_detail",
            "tensor_flow",
            "operation_provenance",
            "dram_fallbacks",
            "l1_peak",
        } <= set(loaded["unanswerable"])

    @pytest.mark.parametrize(
        ("tables", "answerable"),
        [
            (("operations", "tensors", "input_tensors", "output_tensors"), False),
            (
                ("operations", "buffers", "tensors", "input_tensors", "output_tensors"),
                True,
            ),
        ],
    )
    def test_late_deallocations_needs_buffers_and_not_stack_traces(
        self, tmp_path, tables, answerable
    ):
        profiler = tmp_path / "profiler"
        profiler.mkdir()
        connection = sqlite3.connect(profiler / "db.sqlite")
        for table in tables:
            connection.execute(f"CREATE TABLE {table} (operation_id int)")
        connection.commit()
        connection.close()

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert ("late_deallocations" in loaded["answerable"]) is answerable
        assert ("late_deallocations" in loaded["unanswerable"]) is not answerable

    def test_an_empty_database_file_is_not_answerable(self, tmp_path):
        """A zero-byte `db.sqlite` opens as a valid empty database.

        Checking only that the file exists advertised all four database tools and
        then failed each of them with "no such table", which is the same broken
        promise as naming an unregistered tool. #2012
        """
        profiler = tmp_path / "profiler"
        profiler.mkdir()
        (profiler / "db.sqlite").write_text("", encoding="utf-8")

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["answerable"] == []
        assert "find_operations" in loaded["unanswerable"]

    @pytest.mark.parametrize("tool", ["top_ops", "op_breakdown"])
    def test_a_broken_newest_perf_csv_is_named_but_not_answerable(self, tmp_path, tool):
        """#2170: When the newest `ops_perf_results*.csv` is unreadable or empty,
        the inventory judges the file `top_ops` actually selects rather than an
        older readable capture in the same directory."""
        older = write_ops_perf(tmp_path, smoke_rows()).rename(
            tmp_path / "ops_perf_results_old.csv"
        )
        newer = tmp_path / "ops_perf_results_new.csv"
        newer.write_bytes(b"")
        _touch_in_order(older, newer)

        loaded = load_report(ReportRegistry(), performance_path=str(tmp_path))

        assert loaded["performance_csv"] == "ops_perf_results_new.csv"
        assert tool not in loaded["answerable"]
        assert tool in loaded["unanswerable"]
        assert loaded["performance_csv_problem"] == "empty"

    def test_an_empty_device_log_is_not_answerable(self, tmp_path):
        """#2184: and reads as a capture with no metadata, not a failed load."""
        (tmp_path / DeviceLogProfilerQueries.DEVICE_LOG_FILE).write_text(
            "", encoding="utf-8"
        )

        loaded = load_report(ReportRegistry(), performance_path=str(tmp_path))

        assert "zone_timings" in loaded["unanswerable"]
        assert loaded["capture"] == {}

    @pytest.mark.parametrize(
        ("header", "rows"),
        [
            pytest.param(MODERN_HEADER, [], id="header-only"),
            pytest.param(MODERN_HEADER, ["", "   "], id="blank-rows-only"),
            # One column from each half of ZONE_TIMINGS_COLUMNS.
            pytest.param(
                *_drop_column(MODERN_HEADER, ZONED_ROWS, "core_x"), id="no-core_x"
            ),
            pytest.param(
                *_drop_column(MODERN_HEADER, ZONED_ROWS, "timer_id"), id="no-timer_id"
            ),
        ],
    )
    def test_a_device_log_zone_timings_would_refuse_is_not_answerable(
        self, tmp_path, header, rows
    ):
        """#2184: listing it would only send an agent to a `DataFormatError` or an
        empty answer."""
        write_device_log(tmp_path, header, rows)

        loaded = load_report(ReportRegistry(), performance_path=str(tmp_path))

        assert "zone_timings" in loaded["unanswerable"]

    def test_an_answerable_device_log_answers_zone_timings(self, tmp_path):
        """The inventory and `query_zone_summary` read one column set, so a log
        listed as answerable is one the tool can actually summarise."""
        write_device_log(tmp_path, MODERN_HEADER, ZONED_ROWS)
        registry = ReportRegistry()

        loaded = load_report(registry, performance_path=str(tmp_path))

        assert "zone_timings" in loaded["answerable"]
        assert tools.zone_timings(registry, loaded["handle"])["zones"]

    def test_core_spread_needs_both_files(self, tmp_path):
        """It joins a perf row to its zones, so a device log alone answers nothing,
        while `zone_intervals` reads the device log alone."""
        write_device_log(tmp_path, MODERN_HEADER, ZONED_ROWS)

        loaded = load_report(ReportRegistry(), performance_path=str(tmp_path))

        assert "zone_timings" in loaded["answerable"]
        assert "zone_intervals" in loaded["answerable"]
        assert "core_spread" in loaded["unanswerable"]

    def test_core_spread_needs_zone_starts_and_ends(self, tmp_path):
        """A log that cannot tell a start from an end has no duration to spread,
        though `zone_timings` still counts its occurrences."""
        write_device_log(tmp_path, UNTYPED_HEADER, UNTYPED_ROWS)
        write_ops_perf(tmp_path, smoke_rows())

        loaded = load_report(ReportRegistry(), performance_path=str(tmp_path))

        assert "zone_timings" in loaded["answerable"]
        assert "core_spread" in loaded["unanswerable"]
        assert "zone_intervals" in loaded["unanswerable"]

    def test_a_non_utf8_device_log_does_not_break_load_report(self, tmp_path):
        """A device log with non-UTF-8 bytes in the preamble, or in a row after the
        first, is unanswerable for `zone_timings` without breaking `load_report`.
        #2184"""
        header_line = MODERN_HEADER + "\n"
        row_lines = "".join(row + "\n" for row in ZONED_ROWS)
        latin1_preamble = (PREAMBLE + ", Note: 5\xb5s\n").encode("latin-1")
        (tmp_path / DeviceLogProfilerQueries.DEVICE_LOG_FILE).write_bytes(
            latin1_preamble + (header_line + row_lines).encode("utf-8")
        )
        write_ops_perf(tmp_path, smoke_rows())

        registry = ReportRegistry()
        loaded = load_report(registry, performance_path=str(tmp_path))

        assert loaded["capture"] == {}
        assert "zone_timings" in loaded["unanswerable"]
        assert "top_ops" in loaded["answerable"]

        bad_15_field_row = (
            b"1,1,1,BRISC,18952,14595968859092,0,1025,,,BRISC-FW,ZONE_START,433,"
            b"/home/j\xf6rg/brisc.cc,\n"
        )
        early_bad_row = tmp_path / "early_bad_row"
        early_bad_row.mkdir()
        (early_bad_row / DeviceLogProfilerQueries.DEVICE_LOG_FILE).write_bytes(
            (PREAMBLE + "\n" + header_line).encode("utf-8") + bad_15_field_row
        )
        loaded_early = load_report(
            ReportRegistry(), performance_path=str(early_bad_row)
        )
        assert loaded_early["capture"]["ARCH"] == "wormhole_b0"
        assert "zone_timings" in loaded_early["unanswerable"]

        late_bad_byte = tmp_path / "late_bad_byte"
        late_bad_byte.mkdir()
        # Past the first 8 KB, so a check that only decodes the opening block of
        # the file (one read buffer) would miss it.
        valid_prefix = (PREAMBLE + "\n" + header_line + (row_lines * 120)).encode(
            "utf-8"
        )
        assert len(valid_prefix) > 8192
        (late_bad_byte / DeviceLogProfilerQueries.DEVICE_LOG_FILE).write_bytes(
            valid_prefix + bad_15_field_row
        )
        loaded_late = load_report(ReportRegistry(), performance_path=str(late_bad_byte))
        assert loaded_late["capture"]["ARCH"] == "wormhole_b0"
        assert "zone_timings" in loaded_late["unanswerable"]

    def test_a_missing_directory_is_refused_with_the_path(self, tmp_path):
        with pytest.raises(ValueError, match="performance_path is not a directory"):
            load_report(ReportRegistry(), performance_path=str(tmp_path / "absent"))

    def test_at_least_one_path_is_required(self):
        with pytest.raises(ValueError, match="one of memory_report_path"):
            load_report(ReportRegistry())

    def test_an_unknown_handle_names_the_handles_that_exist(self, tmp_path):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))

        with pytest.raises(UnknownHandleError, match="report-1"):
            registry.get("report-9")

    def test_two_reports_are_live_at_once(self, tmp_path):
        """`diff_reports` needs both, which a cache of one could not hold."""
        registry = ReportRegistry()
        first = tmp_path / "a"
        second = tmp_path / "b"
        for directory in (first, second):
            directory.mkdir()
            write_device_log(directory, MODERN_HEADER, [])

        handle_a = load_report(registry, performance_path=str(first))["handle"]
        handle_b = load_report(registry, performance_path=str(second))["handle"]

        assert handle_a != handle_b
        assert (
            registry.get(handle_a).performance_path
            != registry.get(handle_b).performance_path
        )


def _write_devices(directory, rows, ranked=True):
    """A profiler database holding only `devices`, as `(device_id, rank)` rows."""
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "db.sqlite")
    try:
        if ranked:
            connection.execute("CREATE TABLE devices (device_id int, rank int)")
            connection.executemany("INSERT INTO devices VALUES (?, ?)", rows)
        else:
            connection.execute("CREATE TABLE devices (device_id int)")
            connection.executemany(
                "INSERT INTO devices VALUES (?)", [(device,) for device, _ in rows]
            )
        connection.commit()
    finally:
        connection.close()
    return directory


def _write_descriptor(directory, arch, name="cluster_descriptor.yaml"):
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["arch:", *(f"  {chip}: {chip_arch}" for chip, chip_arch in arch.items())]
    (directory / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestLoadReportMemoryReportPath:
    """`memory_report_path` is the preferred name; `profiler_path` still works."""

    @staticmethod
    def _memory_report(tmp_path):
        directory = tmp_path / "memory"
        directory.mkdir()
        (directory / "db.sqlite").write_text("", encoding="utf-8")
        return str(directory)

    @staticmethod
    def _call(arguments):
        handler = server._tool_table(ReportRegistry())["load_report"]["handler"]
        return handler(arguments)

    @pytest.mark.parametrize("name", ["memory_report_path", "profiler_path"])
    def test_either_name_loads_the_memory_report(self, tmp_path, name):
        path = self._memory_report(tmp_path)

        loaded = self._call({name: path})

        # The answer keeps its former key whichever name the call used.
        assert loaded["profiler_path"] == str(tmp_path.resolve() / "memory")

    def test_both_names_agreeing_load_the_one_report(self, tmp_path):
        path = self._memory_report(tmp_path)

        loaded = self._call({"memory_report_path": path, "profiler_path": path})

        assert loaded["profiler_path"] == str(tmp_path.resolve() / "memory")

    def test_both_names_disagreeing_are_refused(self, tmp_path):
        path = self._memory_report(tmp_path)
        other = tmp_path / "other"
        other.mkdir()

        with pytest.raises(ValueError, match="name different paths"):
            self._call({"memory_report_path": path, "profiler_path": str(other)})

    @pytest.mark.parametrize("name", ["memory_report_path", "profiler_path"])
    def test_a_missing_directory_is_refused_under_the_name_used(self, tmp_path, name):
        with pytest.raises(ValueError, match=f"^{name} is not a directory"):
            self._call({name: str(tmp_path / "absent")})

    def test_the_schema_offers_both_names(self):
        properties = server._tool_table(ReportRegistry())["load_report"]["schema"][
            "properties"
        ]

        assert {"memory_report_path", "profiler_path"} <= set(properties)
        assert "Deprecated" in properties["profiler_path"]["description"]


class TestReportFacts:
    """What `load_report` says the capture is, beyond which tools apply (#2152)."""

    def test_each_file_names_the_arch_it_records(self, tmp_path):
        """Keyed by source: a handle's two reports can come from different runs."""
        write_device_log(tmp_path, MODERN_HEADER, [])
        profiler = _write_devices(tmp_path / "profiler", [(0, 0)])
        _write_descriptor(profiler, {0: "blackhole", 1: "blackhole"})

        loaded = load_report(
            ReportRegistry(),
            profiler_path=str(profiler),
            performance_path=str(tmp_path),
        )

        assert loaded["arch"] == {
            "device_log": "wormhole_b0",
            "cluster_descriptor": "blackhole",
        }

    def test_a_crafted_first_line_stays_out_of_the_answers(self, tmp_path):
        """#2256: a 60,000-character ARCH made load_report answer 120,553 B."""
        log = write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                modern_row(1, 1, 1, "BRISC", 0, "MATMUL", "ZONE_START"),
                modern_row(1, 1, 1, "BRISC", 10, "MATMUL", "ZONE_END"),
            ],
        )

        def answers():
            registry = ReportRegistry()
            loaded = load_report(registry, performance_path=str(tmp_path))
            return (
                loaded,
                tools.zone_timings(registry, loaded["handle"]),
                tools.zone_intervals(registry, loaded["handle"], "MATMUL"),
            )

        real_loaded, real_timings, _ = answers()
        log.write_text(log.read_text().replace("wormhole_b0", "a" * 60_000, 1))
        loaded, timings, intervals = answers()

        assert "ARCH" not in loaded["capture"]
        assert "device_log" not in loaded["arch"]
        assert timings["arch"] is None
        assert intervals["arch"] is None
        # No bigger than the same log's answers with its real architecture.
        assert len(json.dumps(loaded)) <= len(json.dumps(real_loaded))
        assert len(json.dumps(timings)) <= len(json.dumps(real_timings))

    def test_a_profiler_only_report_takes_its_arch_from_the_descriptor(self, tmp_path):
        """The database records no architecture, and `capture` is the device log's."""
        profiler = _write_devices(tmp_path, [(0, 0)])
        _write_descriptor(profiler, {0: "wormhole_b0"})

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["capture"] == {}
        assert loaded["arch"] == {"cluster_descriptor": "wormhole_b0"}

    def test_an_older_spelling_is_passed_through(self, tmp_path):
        """2025 galaxy descriptors write `Wormhole`; no mapping is guessed."""
        profiler = _write_devices(tmp_path, [(0, 0)])
        _write_descriptor(profiler, {0: "Wormhole"})

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["arch"]["cluster_descriptor"] == "Wormhole"

    def test_chips_of_different_architectures_are_joined(self, tmp_path):
        """One type either way, so a reader never branches on the shape."""
        profiler = _write_devices(tmp_path, [(0, 0)])
        _write_descriptor(profiler, {0: "wormhole_b0", 1: "blackhole"})

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["arch"]["cluster_descriptor"] == "blackhole, wormhole_b0"

    @pytest.mark.parametrize(
        "content",
        [
            # Older tt-metal wrote the mapping in flow style across lines.
            "arch: {\n  0: Wormhole,\n  1: Wormhole,\n}\n\nchips: {\n  0: [ 3,5,0,0 ],\n}\n",
            "arch: {0: Wormhole, 1: Wormhole}\n",
            "# written by tt-metal\narch:\n  0: 'Wormhole'\n  1: \"Wormhole\"\nchips:\n",
        ],
    )
    def test_the_arch_is_read_in_every_style_tt_metal_writes(self, tmp_path, content):
        profiler = _write_devices(tmp_path, [(0, 0)])
        (profiler / "cluster_descriptor.yaml").write_text(content, encoding="utf-8")

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["arch"] == {"cluster_descriptor": "Wormhole"}

    @pytest.mark.parametrize(
        "content",
        [
            # A full YAML parse crashed or flooded the server on each of these.
            "arch: " + "[" * 50_000 + "]" * 50_000 + "\n",
            "a: &a [x, x]\nb: &b [*a, *a]\narch:\n  0: *b\n",
            "arch:\n  0: {nested: [1, 2]}\n",
            # One chip it cannot read could be another architecture.
            "arch:\n  0: blackhole\n  1: *alias\n",
            "arch:\n  0: " + "w" * 65 + "\n",
            "build: 2024-02-30\narch:\n  0: [unclosed\n",
        ],
    )
    def test_a_descriptor_it_cannot_read_plainly_is_left_out(self, tmp_path, content):
        profiler = _write_devices(tmp_path, [(0, 0)])
        (profiler / "cluster_descriptor.yaml").write_text(content, encoding="utf-8")

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["arch"] == {}
        assert loaded["device_count"] == {"profiler": 1}

    @pytest.mark.parametrize(
        "content",
        [
            "arch:  # one per chip\n  0: blackhole  # n300\n  1: blackhole\n",
            # A comment line inside the block, which YAML reads past.
            "arch:\n# per chip\n  0: blackhole\n",
        ],
    )
    def test_a_comment_is_not_part_of_the_arch(self, tmp_path, content):
        profiler = _write_devices(tmp_path, [(0, 0)])
        (profiler / "cluster_descriptor.yaml").write_text(content, encoding="utf-8")

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["arch"] == {"cluster_descriptor": "blackhole"}

    def test_a_long_run_of_whitespace_is_scanned_in_linear_time(self, tmp_path):
        """A whitespace-then-`#` regex backtracked over the run: 0.8 s at 40k spaces,
        and minutes at this size, with every tool waiting behind it."""
        profiler = _write_devices(tmp_path, [(0, 0)])
        (profiler / "cluster_descriptor.yaml").write_text(
            " " * (handles.MAX_DESCRIPTOR_CHARS - 1) + "\n", encoding="utf-8"
        )

        started = time.perf_counter()
        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert time.perf_counter() - started < 1.0
        assert loaded["arch"] == {}

    def test_odd_content_beside_a_plain_arch_does_not_refuse_the_report(self, tmp_path):
        """A YAML parse raised `ValueError` on an impossible date anywhere in the file."""
        profiler = _write_devices(tmp_path, [(0, 0)])
        (profiler / "cluster_descriptor.yaml").write_text(
            "arch:\n  0: blackhole\nbuild: 2024-02-30\nsize: " + "9" * 5000 + "\n",
            encoding="utf-8",
        )

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["arch"] == {"cluster_descriptor": "blackhole"}

    def test_a_descriptor_past_the_cap_is_left_out_rather_than_read_in_part(
        self, tmp_path
    ):
        """A cut between two chips' entries read as a cluster of one architecture."""
        content = "arch:\n  0: blackhole\n  1: wormhole_b0\nchips:\n"
        profiler = _write_devices(tmp_path, [(0, 0)])
        (profiler / "cluster_descriptor.yaml").write_text(content, encoding="utf-8")

        with patch.object(handles, "MAX_DESCRIPTOR_CHARS", content.index("  1:")):
            past = load_report(ReportRegistry(), profiler_path=str(profiler))
        with patch.object(handles, "MAX_DESCRIPTOR_CHARS", len(content)):
            within = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert past["arch"] == {}
        assert within["arch"] == {"cluster_descriptor": "blackhole, wormhole_b0"}

    def test_a_descriptor_that_is_not_utf8_is_left_out(self, tmp_path):
        profiler = _write_devices(tmp_path, [(0, 0)])
        (profiler / "cluster_descriptor.yaml").write_bytes(b"arch:\n  0: bl\xffack\n")

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["arch"] == {}

    def test_a_ranked_descriptor_family_is_read_at_rank_0(self, tmp_path):
        profiler = _write_devices(tmp_path, [(0, 0), (0, 1)])
        _write_descriptor(profiler, {0: "blackhole"}, "cluster_descriptor_1_of_2.yaml")
        _write_descriptor(
            profiler, {0: "wormhole_b0"}, "cluster_descriptor_2_of_2.yaml"
        )

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["arch"] == {"cluster_descriptor": "blackhole"}

    @pytest.mark.parametrize(
        "content", ["arch: [unclosed", "chips: {}\n", "- a list\n", "arch:\n  0:\n"]
    )
    def test_a_descriptor_that_names_no_arch_is_left_out(self, tmp_path, content):
        profiler = _write_devices(tmp_path, [(0, 0)])
        (profiler / "cluster_descriptor.yaml").write_text(content, encoding="utf-8")

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["arch"] == {}

    def test_the_performance_csv_counts_the_devices_it_has_rows_for(self, tmp_path):
        """Every answer merges a row's devices, so nothing else shows the count. Read
        in the signposts' pass, so it comes with them."""
        rows = smoke_rows()
        rows.append({**rows[0], "DEVICE ID": ""})
        write_ops_perf(tmp_path, rows)
        registry = ReportRegistry()

        loaded = tools.with_signposts(
            registry, load_report(registry, performance_path=str(tmp_path))
        )

        assert {row["DEVICE ID"] for row in smoke_rows()} == {"0", "1"}
        assert loaded["device_count"] == {"performance_csv": 2}

    def test_each_report_counts_its_devices_under_its_own_key(self, tmp_path):
        """The CSV's count is added beside the profiler's, never over it."""
        performance = tmp_path / "performance"
        write_ops_perf(performance, smoke_rows())
        profiler = _write_devices(tmp_path / "profiler", [(0, 0), (1, 0), (2, 0)])
        registry = ReportRegistry()

        loaded = tools.with_signposts(
            registry,
            load_report(
                registry,
                profiler_path=str(profiler),
                performance_path=str(performance),
            ),
        )

        assert loaded["device_count"] == {"performance_csv": 2, "profiler": 3}

    def test_the_newest_csv_is_the_one_counted(self, tmp_path):
        older = write_ops_perf(tmp_path, smoke_rows()).rename(
            tmp_path / "ops_perf_results_old.csv"
        )
        newer = write_ops_perf(
            tmp_path, [{**row, "DEVICE ID": "0"} for row in smoke_rows()]
        )
        _touch_in_order(older, newer)
        registry = ReportRegistry()

        loaded = tools.with_signposts(
            registry, load_report(registry, performance_path=str(tmp_path))
        )

        assert loaded["device_count"] == {"performance_csv": 1}

    def test_a_csv_pandas_cannot_parse_gives_no_count_and_still_loads(self, tmp_path):
        write_ops_perf(tmp_path, smoke_rows())
        append_unparsable_row(tmp_path)

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "load_report",
                    "arguments": {"performance_path": str(tmp_path)},
                },
            },
            server._tool_table(ReportRegistry()),
        )

        assert "isError" not in response["result"]
        loaded = json.loads(response["result"]["content"][0]["text"])
        assert loaded["device_count"] == {}
        assert SIGNPOST_PREFIX in loaded["performance_csv_problem"]
        assert "top_ops" in loaded["unanswerable"]

    @pytest.mark.parametrize(
        "schema",
        [
            None,
            "CREATE TABLE operations (operation_id int)",
            "CREATE TABLE devices (rank int)",
        ],
    )
    def test_a_database_without_device_ids_gives_no_count(self, tmp_path, schema):
        """A file that is not SQLite, no `devices` table, or one without `device_id`."""
        profiler = tmp_path / "profiler"
        profiler.mkdir()
        if schema is None:
            (profiler / "db.sqlite").write_bytes(b"not a database, just bytes")
        else:
            connection = sqlite3.connect(profiler / "db.sqlite")
            connection.execute(schema)
            connection.commit()
            connection.close()

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["device_count"] == {}

    def test_a_missing_tt_perf_report_gives_a_null_version(self, tmp_path):
        write_ops_perf(tmp_path, smoke_rows())
        perf_report_cache.tt_perf_report_version.cache_clear()
        try:
            with patch.object(
                perf_report_cache,
                "distribution_version",
                side_effect=perf_report_cache.PackageNotFoundError,
            ):
                loaded = load_report(ReportRegistry(), performance_path=str(tmp_path))
        finally:
            perf_report_cache.tt_perf_report_version.cache_clear()

        assert loaded["tt_perf_report_version"] is None

    def test_a_csv_without_a_device_column_gives_no_count(self, tmp_path):
        (tmp_path / "ops_perf_results.csv").write_text("OP CODE\nMatmul\n")

        loaded = load_report(ReportRegistry(), performance_path=str(tmp_path))

        assert loaded["device_count"] == {}

    def test_the_profiler_counts_every_ranks_devices_once(self, tmp_path):
        """Ids restart per rank, and some captures write a device's row twice."""
        profiler = _write_devices(tmp_path, [(0, 0), (1, 0), (0, 1), (1, 1), (1, 1)])

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["device_count"] == {"profiler": 4}

    def test_a_profiler_without_rank_counts_distinct_devices(self, tmp_path):
        profiler = _write_devices(tmp_path, [(0, 0), (0, 0), (1, 0)], ranked=False)

        loaded = load_report(ReportRegistry(), profiler_path=str(profiler))

        assert loaded["device_count"] == {"profiler": 2}

    def test_a_folder_named_with_a_hash_or_question_mark_is_read_where_it_is(
        self, tmp_path
    ):
        """A `#` or `?` ended the database URI early: SQLite opened a different path
        read-write, created an empty file there, and found no tables."""
        from ttnn_visualizer.agent import operations

        profiler = _write_devices(tmp_path / "run#1?x", [(0, 0), (1, 0)])
        connection = sqlite3.connect(profiler / "db.sqlite")
        connection.execute(
            "CREATE TABLE operations (operation_id int, name text, duration float)"
        )
        connection.execute("INSERT INTO operations VALUES (1, 'ttnn.add', 0.1)")
        connection.commit()
        connection.close()
        registry = ReportRegistry()

        loaded = load_report(registry, profiler_path=str(profiler))
        found = operations.find_operations(registry, loaded["handle"])

        assert "find_operations" in loaded["answerable"]
        assert loaded["device_count"] == {"profiler": 2}
        assert [operation["name"] for operation in found["operations"]] == ["ttnn.add"]
        assert sorted(path.name for path in tmp_path.iterdir()) == ["run#1?x"]

    def test_the_tt_perf_report_version_comes_with_a_performance_csv(self, tmp_path):
        from importlib.metadata import version

        performance = tmp_path / "performance"
        write_ops_perf(performance, smoke_rows())
        profiler = _write_devices(tmp_path / "profiler", [(0, 0)])
        registry = ReportRegistry()

        with_csv = load_report(registry, performance_path=str(performance))
        without = load_report(registry, profiler_path=str(profiler))

        assert with_csv["tt_perf_report_version"] == version("tt-perf-report")
        assert "tt_perf_report_version" not in without


class TestLoadReportSignposts:
    """The names a range can take, listed up front rather than learnt from a refusal."""

    def _loaded(self, registry, tmp_path, rows):
        write_ops_perf(tmp_path, rows)
        return tools.with_signposts(
            registry, load_report(registry, performance_path=str(tmp_path))
        )

    def test_the_signposts_are_listed_in_the_order_a_bound_resolves_them(
        self, tmp_path
    ):
        loaded = self._loaded(ReportRegistry(), tmp_path, signposted_rows())

        assert loaded["signpost_count"] == 2
        assert loaded["signposts"] == [
            {"name": "PERF_START", "occurrences": 1},
            {"name": "PERF_END", "occurrences": 1},
        ]

    def test_a_name_that_can_bound_both_ends_says_it_occurs_twice(self, tmp_path):
        rows = smoke_rows()
        rows.insert(2, signpost("LAYER", rows[2]))
        rows.insert(9, signpost("LAYER", rows[9]))

        loaded = self._loaded(ReportRegistry(), tmp_path, rows)

        assert loaded["signposts"] == [{"name": "LAYER", "occurrences": 2}]

    def test_the_list_stops_at_the_cap_and_the_count_does_not(self, tmp_path):
        rows = smoke_rows()
        for index in range(csv_queries.MAX_LISTED_SIGNPOSTS + 5):
            rows.insert(index, signpost(f"S{index:02d}", rows[index]))

        loaded = self._loaded(ReportRegistry(), tmp_path, rows)

        assert loaded["signpost_count"] == csv_queries.MAX_LISTED_SIGNPOSTS + 5
        assert len(loaded["signposts"]) == csv_queries.MAX_LISTED_SIGNPOSTS
        assert loaded["signposts"][0]["name"] == "S00"

    def test_a_report_without_signposts_says_so(self, tmp_path):
        loaded = self._loaded(ReportRegistry(), tmp_path, smoke_rows())

        assert (loaded["signpost_count"], loaded["signposts"]) == (0, [])

    def test_a_csv_no_tool_can_read_lists_none(self, tmp_path):
        """Even when its signposts could be read: no tool would take the range."""
        rows = [
            {key: value for key, value in row.items() if key != "DEVICE ID"}
            for row in signposted_rows()
        ]

        loaded = self._loaded(ReportRegistry(), tmp_path, rows)

        assert loaded["performance_csv_problem"] == "missing columns: DEVICE ID"
        assert "signposts" not in loaded
        assert "signposts_problem" not in loaded

    def test_signposts_that_cannot_be_read_are_parsed_once_per_capture(self, tmp_path):
        """Loading the capture again, or asking it a range, parsed to the failure again."""
        write_ops_perf(tmp_path, smoke_rows())
        append_unparsable_row(tmp_path)
        registry = ReportRegistry()

        with patch.object(
            tools, "_resolve_signposts", wraps=tools._resolve_signposts
        ) as resolve:
            answers = [
                tools.with_signposts(
                    registry, load_report(registry, performance_path=str(tmp_path))
                )
                for _ in range(2)
            ]
            with pytest.raises(DataFormatError, match="could not read"):
                tools.top_ops(registry, answers[0]["handle"], start_signpost="A")

        resolve.assert_called_once()
        assert SIGNPOST_PREFIX in answers[0]["performance_csv_problem"]
        assert (
            answers[0]["performance_csv_problem"]
            == answers[1]["performance_csv_problem"]
        )

    def test_the_read_is_shared_by_every_handle_on_one_capture(self, tmp_path):
        """`load_report` again, as a refusal asks, should not read the CSV again."""
        write_ops_perf(tmp_path, signposted_rows())
        registry = ReportRegistry()
        with patch.object(
            tools, "_resolve_signposts", wraps=tools._resolve_signposts
        ) as resolve:
            for _ in range(2):
                tools.with_signposts(
                    registry, load_report(registry, performance_path=str(tmp_path))
                )

        resolve.assert_called_once()

    def test_a_name_too_long_to_pass_back_is_counted_but_not_listed(self, tmp_path):
        """The capture's text, which an agent could not pass back as a bound."""
        rows = smoke_rows()
        long_name = "x" * (tools.MAX_SIGNPOST_NAME_LENGTH + 1)
        rows.insert(2, signpost(long_name, rows[2]))
        rows.insert(4, signpost("PERF_START", rows[4]))

        loaded = self._loaded(ReportRegistry(), tmp_path, rows)

        assert loaded["signpost_count"] == 2
        assert loaded["signposts"] == [{"name": "PERF_START", "occurrences": 1}]
        assert loaded["signposts_unlisted_too_long"] == 1

    def test_a_host_time_a_chunk_types_apart_still_loads(self, tmp_path):
        """One non-numeric host time past pandas' first chunk raised `TypeError`, which
        refused the whole `load_report` on a capture that loaded before."""
        template = smoke_rows()[0]
        filler = {f"F{index}": "" for index in range(60)}
        rows = []
        for index in range(12_000):
            row = {**template, **filler, "HOST START TS": str(index)}
            if index in (10, 11_990):
                row.update({"OP TYPE": "signpost", "OP CODE": f"MARK_{index}"})
            rows.append(row)
        rows[11_900]["HOST START TS"] = "oops"
        write_ops_perf(tmp_path, rows)

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "load_report",
                    "arguments": {"performance_path": str(tmp_path)},
                },
            },
            server._tool_table(ReportRegistry()),
        )

        assert "isError" not in response["result"]
        loaded = json.loads(response["result"]["content"][0]["text"])
        assert [entry["name"] for entry in loaded["signposts"]] == [
            "MARK_10",
            "MARK_11990",
        ]
        assert {"top_ops", "op_breakdown"} <= set(loaded["answerable"])

    @pytest.mark.parametrize(
        "error, field, tools_answer",
        [
            (TypeError("'<' not supported"), "signposts_problem", True),
            (DataFormatError("EOF inside string"), "performance_csv_problem", False),
        ],
    )
    def test_a_signpost_read_that_fails_never_refuses_the_report(
        self, tmp_path, error, field, tools_answer
    ):
        """The signposts describe the capture; failing to read them is said, not raised.
        A CSV that does not parse is one no tool reading it can answer. #2198"""
        registry = ReportRegistry()
        with patch.object(tools, "_resolve_signposts", side_effect=error):
            loaded = self._loaded(registry, tmp_path, signposted_rows())

        assert loaded[field] == str(error)
        assert "signposts" not in loaded
        # Only a CSV that does not parse costs the tools their answer.
        assert ("top_ops" in loaded["answerable"]) is tools_answer

    def test_a_capture_rewritten_after_loading_is_refused(self, tmp_path):
        """The listing pins the capture at load, so a handle never mixes two."""
        registry = ReportRegistry()
        loaded = self._loaded(registry, tmp_path, signposted_rows())
        write_ops_perf(tmp_path, smoke_rows())

        with pytest.raises(ValueError, match="Call load_report again"):
            tools.op_breakdown(registry, loaded["handle"])

    def test_the_csv_is_parsed_in_chunks(self, tmp_path):
        """A whole-file parse peaked at five times the CSV's size."""
        registry = ReportRegistry()
        with patch.object(tools, "read_signposts", wraps=tools.read_signposts) as read:
            self._loaded(registry, tmp_path, signposted_rows())

        assert read.call_args.kwargs == {"low_memory": True}

    def test_a_profiler_only_report_lists_none(self, tmp_path):
        profiler = _write_devices(tmp_path, [(0, 0)])
        registry = ReportRegistry()

        loaded = tools.with_signposts(
            registry, load_report(registry, profiler_path=str(profiler))
        )

        assert "signposts" not in loaded

    def test_a_later_range_is_checked_without_reading_the_csv_again(self, tmp_path):
        registry = ReportRegistry()
        with patch.object(
            tools, "_resolve_signposts", wraps=tools._resolve_signposts
        ) as resolve:
            loaded = self._loaded(registry, tmp_path, signposted_rows())
            with pytest.raises(InvalidSignpostRange):
                tools.top_ops(registry, loaded["handle"], start_signpost="TYPO")

        resolve.assert_called_once()

    def test_the_server_lists_them_in_load_reports_answer(self, tmp_path):
        write_ops_perf(tmp_path, signposted_rows())

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "load_report",
                    "arguments": {"performance_path": str(tmp_path)},
                },
            },
            server._tool_table(ReportRegistry()),
        )

        answer = json.loads(response["result"]["content"][0]["text"])
        assert [entry["name"] for entry in answer["signposts"]] == [
            "PERF_START",
            "PERF_END",
        ]


class TestTopOps:
    @pytest.fixture(autouse=True)
    def signposted(self):
        with _signposts_in("report-1"):
            yield

    def test_a_csv_missing_device_id_converts_perf_report_exit_naming_the_csv(
        self, tmp_path
    ):
        """A CSV missing `DEVICE ID` triggers `tt-perf-report`'s `sys.exit(1)`, which
        is converted into `DataFormatError` naming only the file (never `tmp_path`) so
        the MCP server stays up. #2183"""
        csv_path = tmp_path / "ops_perf_results_no_device.csv"
        csv_path.write_text(
            "OP CODE,OP TYPE,GLOBAL CALL COUNT\nMatmul,tt_dnn_device,1\n",
            encoding="utf-8",
        )
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(tmp_path))["handle"]

        with pytest.raises(
            DataFormatError,
            match=r"ops_perf_results_no_device\.csv could not be parsed \(exit code 1\)",
        ) as exc_info:
            tools.top_ops(registry, handle)
        assert isinstance(exc_info.value.__cause__, SystemExit)
        assert str(tmp_path) not in str(exc_info.value)

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "top_ops",
                    "arguments": {"handle": handle},
                },
            },
            server._tool_table(registry),
        )
        error_text = response["result"]["content"][0]["text"]
        assert response["result"]["isError"] is True
        assert (
            "ops_perf_results_no_device.csv could not be parsed (exit code 1)"
            in error_text
        )
        assert str(tmp_path) not in error_text

    def test_a_worker_abort_mid_perf_report_still_propagates(self, tmp_path):
        """A `SystemExit` raised from a non-library frame while `tt-perf-report` is on
        the call stack (e.g. gunicorn's SIGABRT timeout handler) must propagate. #2183
        """
        write_ops_perf(tmp_path, smoke_rows())
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(tmp_path))["handle"]

        def _worker_abort(*args, **kwargs):
            raise SystemExit(1)

        with patch.object(
            csv_queries.perf_report,
            "merge_device_rows",
            side_effect=_worker_abort,
        ):
            with pytest.raises(SystemExit):
                tools.top_ops(registry, handle)

    def _registry(self, tmp_path):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))
        return registry

    def test_it_reads_the_report_unfiltered_and_says_so(self, tmp_path):
        """The #1883 lesson: a view filter handed over unannounced is a wrong answer.

        `get_performance_results_report` defaults to hiding host ops. A tool that
        inherited that default would drop rows an agent is reasoning about, so the
        projection is both explicit and reported back.
        """
        registry = self._registry(tmp_path)
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report([_row()])
        ) as generate:
            result = tools.top_ops(registry, "report-1")

        assert tools.CANONICAL_PROJECTION["hide_host_ops"] is False
        assert result["projection"]["hide_host_ops"] is False
        generate.assert_called_once()

    def test_the_projection_declares_no_filter(self, tmp_path):
        """`print_signposts` drops rows rather than only omitting a printout.

        Unranged it is inert — `ignore_signposts` returns the frame before the
        strip runs — and ranged it keeps the signposts inside the window, so a
        projection that exists to not filter must keep declaring it true. A range
        is per call and stays out of this constant: the operation link is matched
        against the whole report (#2122).
        """
        assert tools.CANONICAL_PROJECTION == {
            "hide_host_ops": False,
            "merge_devices": True,
            "print_signposts": True,
        }

    def test_a_limit_is_capped_rather_than_honoured(self, tmp_path):
        registry = self._registry(tmp_path)
        rows = [_row(id=str(index), device_time=str(index)) for index in range(500)]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1", limit=10_000)

        assert result["returned"] == MAX_LIMIT
        assert result["op_count"] == 500

    # Python's spellings, which `parseFloat` reads as NaN, and JavaScript's, which it
    # reads as infinite: device time is read the one way and other metrics the other.
    @pytest.mark.parametrize(
        "cell", ["nan", "inf", "-inf", "Infinity", "-Infinity", "1e400"]
    )
    def test_a_non_finite_metric_is_left_out_of_the_ranking_and_the_total(
        self, tmp_path, cell
    ):
        """Either would reach the client as invalid JSON."""
        registry = self._registry(tmp_path)
        rows = [_row(id="a", device_time=cell), _row(id="b", device_time="5.0")]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1")

        assert [op["id"] for op in result["ops"]] == ["b"]
        assert result["device_time_total"] == 5.0
        json.dumps(result, allow_nan=False)

    def test_device_time_ranks_and_totals_as_parse_float_reads_it(self, tmp_path):
        """As `countable_device_time` counts it, so a row's rank, its reported time and
        its share agree: `1_0` is 1, not 10, and `1abc` is 1, not left out. #2428"""
        registry = self._registry(tmp_path)
        rows = [
            _row(id="a", device_time="1_0"),
            _row(id="b", device_time="3"),
            _row(id="c", device_time="1abc"),
            _row(id="d", device_time="abc"),
        ]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1")

        assert [(op["id"], op["device_time"]) for op in result["ops"]] == [
            ("b", 3.0),
            ("a", 1.0),
            ("c", 1.0),
        ]
        assert result["device_time_total"] == 5.0

    def test_another_metric_ranks_and_totals_as_the_app_reads_it(self, tmp_path):
        """`1_0` is 1, not 10, and `1abc` is 1, not left out. #2440"""
        registry = self._registry(tmp_path)
        rows = [
            _row(id="a", op_to_op_gap="1_0"),
            _row(id="b", op_to_op_gap="3"),
            _row(id="c", op_to_op_gap="1abc"),
        ]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1", by="op_to_op_gap")

        assert [(op["id"], op["op_to_op_gap"]) for op in result["ops"]] == [
            ("b", 3.0),
            ("a", 1.0),
            ("c", 1.0),
        ]
        assert result["op_to_op_gap_total"] == 5.0

    def test_a_negative_gap_counts_as_zero_in_the_gap_total(self, tmp_path):
        """A partitioned capture's op that started before its predecessor finished
        keeps its negative gap on its row, but that is overlap, not time between ops,
        so the total counts it as 0, as tt-perf-report's `gap_time` does. #2655"""
        registry = self._registry(tmp_path)
        rows = [
            _row(id="a", op_to_op_gap="3"),
            _row(id="b", op_to_op_gap="-2"),
        ]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1", by="op_to_op_gap")

        assert [(op["id"], op["op_to_op_gap"]) for op in result["ops"]] == [
            ("a", 3.0),
            ("b", -2.0),
        ]
        assert result["op_to_op_gap_total"] == 3.0

    def test_it_ranks_by_the_requested_metric(self, tmp_path):
        registry = self._registry(tmp_path)
        rows = [
            _row(id="a", device_time="1.0", op_to_op_gap="90.0"),
            _row(id="b", device_time="50.0", op_to_op_gap="1.0"),
        ]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            by_time = tools.top_ops(registry, "report-1", by="device_time")
            by_gap = tools.top_ops(registry, "report-1", by="op_to_op_gap")

        assert [op["id"] for op in by_time["ops"]] == ["b", "a"]
        assert [op["id"] for op in by_gap["ops"]] == ["a", "b"]

    def test_a_report_is_generated_once_per_handle(self, tmp_path):
        """Four questions of one report should not run tt-perf-report four times.

        Each call re-parses the CSV, shells through the library and writes three
        temp files.
        """
        registry = self._registry(tmp_path)
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report([_row()])
        ) as generate:
            tools.top_ops(registry, "report-1")
            tools.top_ops(registry, "report-1", by="op_to_op_gap")
            tools.top_ops(registry, "report-1", limit=5)

        generate.assert_called_once()

    def test_a_range_reaches_the_generator_and_is_echoed(self, tmp_path):
        """The window is tt-perf-report's, not a cut of the whole snapshot (#2122)."""
        registry = self._registry(tmp_path)
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report([_row()])
        ) as generate:
            result = tools.top_ops(
                registry,
                "report-1",
                start_signpost="PERF_DECODE",
                end_signpost="PERF_DECODE_END",
            )

        _, overrides = generate.call_args
        assert overrides == {
            "start_signpost": "PERF_DECODE",
            "end_signpost": "PERF_DECODE_END",
        }
        assert result["projection"] == {
            **tools.CANONICAL_PROJECTION,
            "start_signpost": "PERF_DECODE",
            "end_signpost": "PERF_DECODE_END",
            "boundary_signposts_included": False,
            "signpost_range_ignored": False,
        }

    def test_an_unranged_projection_names_no_range(self, tmp_path):
        registry = self._registry(tmp_path)
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report([_row()])
        ):
            result = tools.top_ops(registry, "report-1")

        assert result["projection"] == tools.CANONICAL_PROJECTION

    def test_a_range_on_a_report_without_signposts_says_it_was_ignored(self, tmp_path):
        registry = self._registry(tmp_path)
        with (
            _signposts_in(),
            patch.object(
                tools, "_generate_canonical_report", return_value=_perf_report([_row()])
            ) as generate,
        ):
            result = tools.top_ops(registry, "report-1", start_signpost="PERF_START")

        assert result["projection"]["signpost_range_ignored"] is True
        # tt-perf-report would read the whole file for it, so the whole is what runs.
        generate.assert_called_once_with(registry.get("report-1"))

    @pytest.mark.parametrize("argument", ["start_signpost", "end_signpost"])
    def test_an_overlong_signpost_name_is_refused_before_anything_is_read(
        self, tmp_path, argument
    ):
        registry = self._registry(tmp_path)
        name = "S" * (tools.MAX_SIGNPOST_NAME_LENGTH + 1)
        with patch.object(tools, "_generate_canonical_report") as generate:
            with pytest.raises(
                ValueError, match=f"{argument} is 257 bytes as an answer writes it"
            ):
                tools.top_ops(registry, "report-1", **{argument: name})

        generate.assert_not_called()

    def test_a_signpost_name_at_the_limit_is_accepted(self, tmp_path):
        """Refused for its length is one thing; this one is refused for being
        absent, which proves it got past the length check."""
        registry = self._registry(tmp_path)
        name = "S" * tools.MAX_SIGNPOST_NAME_LENGTH
        with pytest.raises(ValueError, match="no signpost named"):
            tools.top_ops(registry, "report-1", start_signpost=name)

    def test_a_name_the_report_lacks_is_refused_without_generating(self, tmp_path):
        """Refused against the signposts already read: an agent guessing names
        pays no report generation and no second read of the CSV."""
        registry = self._registry(tmp_path)
        with (
            _signposts_in("report-1") as resolve,
            patch.object(tools, "_generate_canonical_report") as generate,
        ):
            for _ in range(3):
                with pytest.raises(ValueError, match="no signpost named 'TYPO'"):
                    tools.top_ops(registry, "report-1", start_signpost="TYPO")

        generate.assert_not_called()
        assert resolve.call_count == 1

    def test_signposts_are_read_once_per_handle(self, tmp_path):
        registry = self._registry(tmp_path)
        with (
            _signposts_in("report-1") as resolve,
            patch.object(
                tools, "_generate_canonical_report", return_value=_perf_report([_row()])
            ),
        ):
            tools.top_ops(registry, "report-1", start_signpost="A")
            tools.top_ops(registry, "report-1", start_signpost="B")
            tools.top_ops(registry, "report-1", end_signpost="END")

        assert resolve.call_count == 1

    def test_ranges_on_a_report_without_signposts_share_the_whole_snapshot(
        self, tmp_path
    ):
        """Every name is accepted there, so one copy per name would grow without
        bound on an agent's guesses."""
        registry = self._registry(tmp_path)
        with (
            _signposts_in(),
            patch.object(
                tools, "_generate_canonical_report", return_value=_perf_report([_row()])
            ) as generate,
        ):
            tools.top_ops(registry, "report-1", start_signpost="A")
            tools.top_ops(registry, "report-1", start_signpost="B", end_signpost="C")
            whole = tools.top_ops(registry, "report-1")

        generate.assert_called_once()
        assert "signpost_range_ignored" not in whole["projection"]

    @pytest.mark.parametrize(
        "start, end, expected",
        [
            (None, "END", (None, "END")),
            ("", "END", (None, "END")),
            ("START", None, ("START", None)),
        ],
    )
    def test_a_one_sided_range_reaches_the_generator(
        self, tmp_path, start, end, expected
    ):
        registry = self._registry(tmp_path)
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report([_row()])
        ) as generate:
            result = tools.top_ops(
                registry, "report-1", start_signpost=start, end_signpost=end
            )

        assert generate.call_args.kwargs == {
            "start_signpost": expected[0],
            "end_signpost": expected[1],
        }
        assert (
            result["projection"]["start_signpost"],
            result["projection"]["end_signpost"],
        ) == expected

    def test_each_range_is_kept_apart_from_the_whole_report(self, tmp_path):
        """A window served from the whole snapshot, or the reverse, is a wrong answer
        that looks right; each read is generated once and kept under its range."""
        registry = self._registry(tmp_path)
        whole = _perf_report([_row(id="1"), _row(id="2")])
        window = _perf_report([_row(id="2")])

        def generate_for(_instance, **overrides):
            return window if overrides.get("start_signpost") else whole

        with patch.object(
            tools, "_generate_canonical_report", side_effect=generate_for
        ) as generate:
            first_whole = tools.top_ops(registry, "report-1")
            first_window = tools.top_ops(registry, "report-1", start_signpost="A")
            again_whole = tools.top_ops(registry, "report-1", by="op_to_op_gap")
            again_window = tools.top_ops(registry, "report-1", start_signpost="A")

        assert generate.call_count == 2
        assert first_whole["op_count"] == again_whole["op_count"] == 2
        assert first_window["op_count"] == again_window["op_count"] == 1

    def test_an_empty_signpost_name_is_no_range(self, tmp_path):
        """`check_signpost_range` reads an empty name as no bound, so it must not
        generate a second copy of the whole report."""
        registry = self._registry(tmp_path)
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report([_row()])
        ) as generate:
            tools.top_ops(registry, "report-1")
            result = tools.top_ops(
                registry, "report-1", start_signpost="", end_signpost=""
            )

        generate.assert_called_once()
        assert result["projection"] == tools.CANONICAL_PROJECTION

    def test_a_refused_range_is_raised_and_not_kept(self, tmp_path):
        """One the pre-check passes but the generator refuses -- its own check
        stays authoritative -- is not cached either."""
        registry = self._registry(tmp_path)
        with patch.object(
            tools,
            "_generate_canonical_report",
            side_effect=[
                InvalidSignpostRange("signpost 'A' occurs once"),
                _perf_report([_row()]),
            ],
        ) as generate:
            with pytest.raises(ValueError, match="occurs once"):
                tools.top_ops(registry, "report-1", start_signpost="A")
            tools.top_ops(registry, "report-1", start_signpost="A")

        assert generate.call_count == 2

    def test_only_additive_metrics_get_a_total(self, tmp_path):
        """`dram` is GB/s and `cores` is a per-op allocation.

        Summing either across operations produces an authoritative-looking number
        that is not a bandwidth or a core count.
        """
        registry = self._registry(tmp_path)
        rows = [_row(dram="12.5", cores="64"), _row(id="2", dram="8.0", cores="32")]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            additive = tools.top_ops(registry, "report-1", by="device_time")
            per_op = tools.top_ops(registry, "report-1", by="dram")
            allocation = tools.top_ops(registry, "report-1", by="cores")

        assert "device_time_total" in additive
        assert "dram_total" not in per_op
        assert "cores_total" not in allocation

    def test_a_signpost_row_is_identifiable_in_the_response(self, tmp_path):
        """The projection keeps signpost rows on the grounds that `op_type` tells
        them apart, so the field has to reach the caller."""
        registry = self._registry(tmp_path)
        rows = [_row(op_type="signpost", op_code="start_of_layer")]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1")

        assert result["ops"][0]["op_type"] == "signpost"

    def test_an_unknown_metric_lists_the_ones_that_exist(self, tmp_path):
        registry = self._registry(tmp_path)
        with pytest.raises(ValueError, match="device_time"):
            tools.top_ops(registry, "report-1", by="wall_clock")

    def test_a_partitioned_report_carries_the_totals_caveat(self, tmp_path):
        """tt-perf-report prints this warning to the terminal; a tool response
        has no terminal, so it has to carry the warning itself.

        Ops on different sub-devices can run concurrently, so the sum is not
        elapsed time. An agent reading the total without this would conclude the
        run was twice as long as it was.
        """
        registry = self._registry(tmp_path)
        rows = [_row(id="1", sub_device_id="0"), _row(id="2", sub_device_id="1")]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1")

        assert "2 sub-devices" in result["caveat"]

    def test_measured_overlap_caveats_a_report_without_sub_devices(self, tmp_path):
        """A capture partitioned only by worker core budget has no sub-device ids,
        but tt-perf-report still measures its ops overlapping. #2240"""
        registry = self._registry(tmp_path)
        rows = [_row(id="1"), _row(id="2", overlap="4.0"), _row(id="3", overlap="")]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1")

        assert "ran concurrently" in result["caveat"]
        assert "measured overlap on 1 op:" in result["caveat"]
        assert "sub-devices" not in result["caveat"]

    def test_measured_overlap_adds_to_the_sub_device_caveat(self, tmp_path):
        registry = self._registry(tmp_path)
        rows = [
            _row(id="1", sub_device_id="0", overlap="4.0"),
            _row(id="2", sub_device_id="1", overlap="2.0"),
        ]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1")

        assert "2 sub-devices" in result["caveat"]
        assert "measured overlap on 2 ops:" in result["caveat"]
        assert "ran concurrently, so" not in result["caveat"]

    def test_a_single_sub_device_report_carries_no_caveat(self, tmp_path):
        registry = self._registry(tmp_path)
        rows = [_row(id="1", sub_device_id="0"), _row(id="2", sub_device_id="0")]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.top_ops(registry, "report-1")

        assert "caveat" not in result


class TestPartitionCaveatEndToEnd:
    """The mocked rows above pin the branch; this pins the wiring underneath it.

    Between the two sits the parser -- #1994's `sub_device_id` entry in
    `REPORT_COLUMN_HEADERS` and tt-perf-report 1.3.0's `SUB DEVICE ID` column.
    Mocking `_generate_canonical_report` skips exactly that, so a rename either
    side would leave the mocked tests green and every real report uncaveated.
    Only the sub-device column is synthesised here; the rest is a real capture
    through the real report generator.
    """

    def _capture(self, tmp_path, name, sub_device_ids):
        import csv

        source = SMOKE_CAPTURE_DIR / "ops_perf_results.csv"
        if not source.is_file():
            pytest.skip(f"{source} is not present")
        rows = list(csv.DictReader(source.open()))
        destination = tmp_path / name
        destination.mkdir()
        fields = list(rows[0].keys()) + ["SUB DEVICE ID"]
        with (destination / "ops_perf_results.csv").open("w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=fields)
            writer.writeheader()
            for index, row in enumerate(rows):
                row["SUB DEVICE ID"] = sub_device_ids[index % len(sub_device_ids)]
                writer.writerow(row)
        return destination

    def _handle(self, registry, tmp_path, name, sub_device_ids):
        capture = self._capture(tmp_path, name, sub_device_ids)
        return load_report(registry, performance_path=str(capture))["handle"]

    def test_the_generated_rows_carry_the_sub_device_the_capture_recorded(
        self, tmp_path
    ):
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path, "partitioned", ["0", "1"])

        report = tools._generate_canonical_report(registry.get(handle))
        recorded = {
            str(row.get("sub_device_id", "")).strip()
            for row in report.get("report", [])
        }

        assert recorded == {"0", "1"}

    def test_a_real_partitioned_capture_is_caveated(self, tmp_path):
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path, "partitioned", ["0", "1"])

        assert "2 sub-devices" in tools.top_ops(registry, handle)["caveat"]

    def test_a_real_single_sub_device_capture_is_not(self, tmp_path):
        """The other half: a caveat on every report is a caveat nobody reads."""
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path, "whole", ["0"])

        assert "caveat" not in tools.top_ops(registry, handle)

    def test_a_diff_of_two_partitioned_captures_is_caveated(self, tmp_path):
        registry = ReportRegistry()
        before = self._handle(registry, tmp_path, "before", ["0", "1"])
        after = self._handle(registry, tmp_path, "after", ["0", "1"])

        diff = tools.diff_reports(registry, before, after)

        assert "2 sub-devices" in diff["caveat"]


class TestSignpostRangeEndToEnd:
    """A range through the real generator (#2122).

    No demo or fixture capture holds signposts, so the shared smoke helper
    inserts them, as it does for the HTTP route's signpost tests.
    """

    def _handle(self, registry, tmp_path, rows=None):
        directory = tmp_path / "signposted"
        write_ops_perf(directory, signposted_rows() if rows is None else rows)
        return load_report(registry, performance_path=str(directory))["handle"]

    def _ranged(self, registry, handle, **overrides):
        return tools.top_ops(
            registry,
            handle,
            by="total_percent",
            limit=MAX_LIMIT,
            **{**_PERF_WINDOW.as_overrides(), **overrides},
        )

    @staticmethod
    def _report_ids(registry, handle, signposts=None):
        rows = tools.canonical_report(registry, handle, signposts)["report"]
        return {int(row["id"]) for row in rows}

    @staticmethod
    def _assert_reload_shares_snapshots(registry, first, second):
        """`second`, loaded later on `first`'s unchanged capture, answers from the
        whole and ranged snapshots `first` generated."""
        with patch.object(
            tools,
            "_generate_canonical_report",
            wraps=tools._generate_canonical_report,
        ) as generate:
            whole = tools.canonical_report(registry, first)
            window = tools.canonical_report(registry, first, _PERF_WINDOW)

            assert tools.canonical_report(registry, second) is whole
            assert tools.canonical_report(registry, second, _PERF_WINDOW) is window
        assert generate.call_count == 2

    def test_the_window_holds_the_rows_between_the_signposts_and_no_other(
        self, tmp_path
    ):
        """Read from the generated rows, not the ranking: ranking drops every
        signpost, so only the rows themselves show a bound left in."""
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path)

        whole_ids = self._report_ids(registry, handle)
        ranged_ids = self._report_ids(registry, handle, _PERF_WINDOW)

        assert ranged_ids == whole_ids & set(SIGNPOSTED_WINDOW_IDS)
        assert ranged_ids
        # The bounds themselves sit just outside the window, in the whole report.
        bounds = {min(SIGNPOSTED_WINDOW_IDS) - 1, max(SIGNPOSTED_WINDOW_IDS) + 1}
        assert bounds <= whole_ids
        assert not bounds & ranged_ids
        assert self._ranged(registry, handle)["op_count"] == len(ranged_ids)

    def test_a_signpost_inside_the_window_is_kept(self, tmp_path):
        """`print_signposts` stays true so an inner marker is not stripped."""
        rows = signposted_rows()
        # Well inside the window; the end signpost moves down one and still bounds it.
        inner = SIGNPOST_START_POSITION + 4
        rows.insert(inner, signpost("PERF_INNER", rows[inner]))
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path, rows)

        report = tools.canonical_report(registry, handle, _PERF_WINDOW)["report"]

        assert any(
            row.get("op_type") == "signpost" and "PERF_INNER" in str(row.get("op_code"))
            for row in report
        )

    def test_total_percent_is_recomputed_over_the_window(self, tmp_path):
        """What a cut of the whole snapshot would get wrong, and why it regenerates."""
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path)

        whole = tools.top_ops(registry, handle, by="total_percent", limit=MAX_LIMIT)
        ranged = self._ranged(registry, handle)

        window_ids = {op["id"] for op in ranged["ops"]}
        cut_from_whole = sum(
            op["total_percent"] for op in whole["ops"] if op["id"] in window_ids
        )
        assert ranged["total_percent_total"] == pytest.approx(100.0, abs=0.5)
        assert cut_from_whole < ranged["total_percent_total"] - 1

    def test_a_name_the_report_lacks_is_refused(self, tmp_path):
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path)

        with pytest.raises(ValueError, match="no signpost named 'PERF_TYPO'"):
            self._ranged(registry, handle, start_signpost="PERF_TYPO")

    def test_an_end_before_the_start_is_refused(self, tmp_path):
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path)

        with pytest.raises(ValueError, match="before start signpost"):
            self._ranged(
                registry, handle, start_signpost="PERF_END", end_signpost="PERF_START"
            )

    def test_generating_a_report_leaves_no_figure_open(self, tmp_path):
        """tt-perf-report draws the stacked report as a pyplot figure it never
        closes; one generation per range would leave one open per range."""
        import matplotlib.pyplot as plt

        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path)
        open_before = len(plt.get_fignums())

        tools.top_ops(registry, handle)
        self._ranged(registry, handle)
        self._ranged(registry, handle, end_signpost=None)

        assert len(plt.get_fignums()) == open_before

    def test_a_range_on_a_rewritten_capture_is_refused(self, tmp_path):
        """Rows link to operations by CSV position, so a read of the rewritten
        file would put its rows under the first capture's operation ids."""
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path)
        whole = tools.top_ops(registry, handle)

        _rewrite_capture(tmp_path / "signposted")

        with pytest.raises(ValueError, match="has changed since it was first read"):
            self._ranged(registry, handle)
        # What the handle already holds still answers, from the first capture.
        assert tools.top_ops(registry, handle) == whole

    @pytest.mark.parametrize(
        "change", [_rewrite_capture, _supersede_capture], ids=["rewritten", "newer"]
    )
    @pytest.mark.parametrize(
        "first, then",
        [(_read_whole, _read_window), (_read_window, _read_whole)],
        ids=["whole first", "window first"],
    )
    def test_a_handle_loaded_before_its_csv_pins_the_first_one_read(
        self, tmp_path, first, then, change
    ):
        """With no CSV to pin at first, the first read that finds one pins it: a whole
        read as it generates the report, a window as it reads the signposts. #2227"""
        registry = ReportRegistry()
        directory = tmp_path / "signposted"
        handle = load_before_csv(registry, directory)
        # Repeated whole and ranged misses must leave it free to pin the next CSV.
        for _ in range(2):
            for read in (_read_whole, _read_window):
                with pytest.raises(FileNotFoundError):
                    read(registry, handle)

        write_ops_perf(directory, signposted_rows())
        answer = first(registry, handle)
        change(directory)

        with pytest.raises(ValueError, match="has changed since it was first read"):
            then(registry, handle)
        assert first(registry, handle) == answer

    def test_a_header_only_csv_pins_the_handle_though_its_read_fails(self, tmp_path):
        """The pin is taken before the read, so the complete CSV is then refused though
        nothing was read from the first. Matched on purpose: #2306 is to settle it."""
        registry = ReportRegistry()
        directory = tmp_path / "signposted"
        handle = load_before_csv(registry, directory)
        _write_header_only(directory)
        with pytest.raises(DataFormatError):
            tools.top_ops(registry, handle)

        write_ops_perf(directory, signposted_rows())

        with pytest.raises(ValueError, match="has changed since it was first read"):
            tools.top_ops(registry, handle)

    def test_a_newer_capture_beside_the_first_is_refused_too(self, tmp_path):
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path)
        self._ranged(registry, handle)

        _supersede_capture(tmp_path / "signposted")

        with pytest.raises(ValueError, match="has changed since it was first read"):
            tools.top_ops(registry, handle)

    def test_reloading_an_unchanged_capture_shares_its_snapshots(self, tmp_path):
        """Handles are never released, so a reload must not pin another copy."""
        registry = ReportRegistry()
        first = self._handle(registry, tmp_path)
        second = load_report(registry, performance_path=str(tmp_path / "signposted"))[
            "handle"
        ]

        self._assert_reload_shares_snapshots(registry, first, second)

    def test_a_handle_pinned_late_shares_its_snapshots_with_a_reload(self, tmp_path):
        """Pinned to no capture, it would keep its snapshots to itself, and a reload
        would generate them again. #2227"""
        registry = ReportRegistry()
        directory = tmp_path / "signposted"
        first = load_before_csv(registry, directory)
        with pytest.raises(FileNotFoundError):
            tools.top_ops(registry, first)
        write_ops_perf(directory, signposted_rows())
        second = load_report(registry, performance_path=str(directory))["handle"]

        self._assert_reload_shares_snapshots(registry, first, second)

    @pytest.mark.parametrize("signposts", [None, _PERF_WINDOW])
    def test_a_degraded_snapshot_is_not_shared_with_a_reload(self, tmp_path, signposts):
        """A swallowed failure (an EMFILE, a full temp dir) leaves rows without an
        op type. Kept under the capture, every reload would read them too."""
        registry = ReportRegistry()
        first = self._handle(registry, tmp_path)
        real = tools._generate_canonical_report
        failures = iter([True])

        def degraded_once(instance, **overrides):
            report = real(instance, **overrides)
            if next(failures, False):
                rows = [{**row, "op_type": None} for row in report["report"]]
                raise DegradedPerformanceReport({**report, "report": rows})
            return report

        with patch.object(
            tools, "_generate_canonical_report", side_effect=degraded_once
        ) as generate:
            degraded = tools.canonical_report(registry, first, signposts)
            second = load_report(
                registry, performance_path=str(tmp_path / "signposted")
            )["handle"]
            healthy = tools.canonical_report(registry, second, signposts)

            # The first handle keeps what it read rather than generating again.
            assert tools.canonical_report(registry, first, signposts) is degraded
            assert tools.canonical_report(registry, second, signposts) is healthy
        assert generate.call_count == 2
        assert all(row["op_type"] is None for row in degraded["report"])
        assert all(row["op_type"] is not None for row in healthy["report"])

    def test_a_rewritten_capture_gets_its_own_snapshot(self, tmp_path):
        registry = ReportRegistry()
        first = self._handle(registry, tmp_path)

        with patch.object(
            tools,
            "_generate_canonical_report",
            wraps=tools._generate_canonical_report,
        ) as generate:
            before = tools.canonical_report(registry, first)
            second = self._handle(registry, tmp_path, signposted_rows()[:-1])
            after = tools.canonical_report(registry, second)

        assert after is not before
        assert generate.call_count == 2
        # The first handle still answers from the capture it first read.
        assert tools.canonical_report(registry, first) is before

    def test_a_range_on_a_capture_without_signposts_is_read_whole(self, tmp_path):
        """The real signpost read, not a patched one, agrees with tt-perf-report:
        the unmodified smoke capture has no signposts, so a range reads it whole."""
        registry = ReportRegistry()
        handle = self._handle(registry, tmp_path, smoke_rows())

        whole = tools.top_ops(registry, handle, limit=MAX_LIMIT)
        ranged = tools.top_ops(
            registry, handle, limit=MAX_LIMIT, start_signpost="PERF_START"
        )

        assert ranged["projection"]["signpost_range_ignored"] is True
        assert ranged["op_count"] == whole["op_count"]
        assert ranged["ops"] == whole["ops"]

    def test_an_unreadable_capture_is_a_data_format_error_on_a_ranged_read(
        self, tmp_path
    ):
        """The signpost read now runs before any report is generated, so it is
        where a capture pandas cannot tokenise is first met. An unterminated quote
        fails that read itself; a merely ragged row would not."""
        directory = tmp_path / "unterminated"
        directory.mkdir()
        (directory / "ops_perf_results.csv").write_text(
            'OP TYPE,OP CODE\nsignpost,"A\n'
        )
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]

        with pytest.raises(
            DataFormatError, match="could not read the report's signposts"
        ):
            tools.top_ops(registry, handle, start_signpost="A")


class TestScopedSnapshots:
    """Ranged snapshots are evicted, not pinned; whole ones are pinned."""

    def test_the_least_recently_used_range_is_evicted_first(self, tmp_path):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))
        built = []

        def build(scope):
            def _build(_instance):
                built.append(scope)
                return scope

            return _build

        registry.cached_report("report-1", build(None))
        for scope in range(MAX_SCOPED_REPORTS):
            registry.cached_report("report-1", build(scope), scope=scope)
        # Touch the oldest, so the next one in evicts the second oldest instead.
        registry.cached_report("report-1", build(0), scope=0)
        registry.cached_report("report-1", build("new"), scope="new")
        built.clear()

        registry.cached_report("report-1", build(0), scope=0)
        registry.cached_report("report-1", build(1), scope=1)
        registry.cached_report("report-1", build(None))

        assert built == [1]

    def test_diff_totals_are_evicted_apart_from_the_reports(self, tmp_path):
        """Far more of them are kept, oldest first out, and filling them evicts no
        report."""
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))
        built = []

        def build(label):
            def _build(_instance):
                built.append(label)
                return label

            return _build

        def totals(scope):
            registry.cached_report(
                "report-1", build(scope), variant=CacheVariant.DIFF_TOTALS, scope=scope
            )

        registry.cached_report("report-1", build("report"), scope="window")
        for scope in range(MAX_SCOPED_DIFF_TOTALS + 1):
            totals(scope)
        built.clear()

        registry.cached_report("report-1", build("report"), scope="window")
        totals(1)
        totals(0)

        assert built == [0]

    def test_a_snapshot_not_kept_is_built_again(self, tmp_path):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))
        built = []

        def build(_instance):
            built.append(len(built))
            return len(built)

        registry.cached_report("report-1", build, keep=False)
        registry.cached_report("report-1", build)
        # Found now, so nothing is built whether or not it would be kept.
        registry.cached_report("report-1", build, keep=False)

        assert built == [0, 1]

    def test_a_snapshot_its_builder_declines_to_keep_is_built_again(self, tmp_path):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))
        built = []

        def build(_instance):
            built.append(len(built))
            raise UnkeptSnapshot(len(built))

        first = registry.cached_report("report-1", build)
        second = registry.cached_report("report-1", build)

        assert (first, second) == (1, 2)

    # Diff totals are kept apart from ranged reports, and `clear()` reuses
    # `report-1`, so totals it left would answer a new capture as the old one.
    @pytest.mark.parametrize(
        "variant", [CacheVariant.CANONICAL_REPORT, CacheVariant.DIFF_TOTALS]
    )
    def test_clearing_the_registry_drops_ranged_snapshots_too(self, tmp_path, variant):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))
        built = []
        registry.cached_report("report-1", built.append, variant=variant, scope="x")

        registry.clear()
        load_report(registry, performance_path=str(tmp_path))
        registry.cached_report("report-1", built.append, variant=variant, scope="x")

        assert len(built) == 2


class TestDiffReports:
    @pytest.fixture(autouse=True)
    def signposted(self):
        with _signposts_in("report-1", "report-2"):
            yield

    def _two_reports(self, tmp_path):
        registry = ReportRegistry()
        for name in ("a", "b"):
            directory = tmp_path / name
            directory.mkdir()
            write_device_log(directory, MODERN_HEADER, [])
            load_report(registry, performance_path=str(directory))
        return registry

    def test_one_range_applies_to_both_reports(self, tmp_path):
        registry = self._two_reports(tmp_path)
        with patch.object(
            tools,
            "_generate_canonical_report",
            side_effect=[_perf_report([_row()]), _perf_report([_row()])],
        ) as generate:
            diff = tools.diff_reports(
                registry,
                "report-1",
                "report-2",
                start_signpost="PERF_DECODE",
                end_signpost="PERF_DECODE_END",
            )

        assert [call.kwargs for call in generate.call_args_list] == [
            {"start_signpost": "PERF_DECODE", "end_signpost": "PERF_DECODE_END"}
        ] * 2
        assert diff["projection"]["start_signpost"] == "PERF_DECODE"
        assert diff["projection"]["signpost_range_ignored"] is False

    @pytest.mark.parametrize("ignored_side", ["report-1", "report-2"])
    def test_a_range_only_one_report_can_honour_is_refused(
        self, tmp_path, ignored_side
    ):
        """A window against a whole report reports every row outside the window
        as a change: an apparent regression, or win, made of rows."""
        registry = self._two_reports(tmp_path)
        signposted = {"report-1", "report-2"} - {ignored_side}
        with (
            _signposts_in(*signposted),
            patch.object(tools, "_generate_canonical_report") as generate,
        ):
            with pytest.raises(
                ValueError, match=f"{ignored_side!r} holds no signposts"
            ):
                tools.diff_reports(
                    registry, "report-1", "report-2", start_signpost="PERF_START"
                )

        # Refused from the signpost check alone, before either report is built.
        generate.assert_not_called()

    def test_a_range_neither_report_can_honour_is_answered_and_flagged(self, tmp_path):
        registry = self._two_reports(tmp_path)
        reports = [_perf_report([_row()]), _perf_report([_row()])]
        with (
            _signposts_in(),
            patch.object(tools, "_generate_canonical_report", side_effect=reports),
        ):
            diff = tools.diff_reports(
                registry, "report-1", "report-2", start_signpost="PERF_START"
            )

        assert diff["projection"]["signpost_range_ignored"] is True

    def test_a_name_only_the_second_report_lacks_is_refused_before_generating(
        self, tmp_path
    ):
        """The "after" capture that stopped early, or renamed a signpost: refused
        before the first report is generated, and naming the report it is about."""
        registry = self._two_reports(tmp_path)

        def resolve(instance):
            names = (
                {"PERF_DECODE": [0], "PERF_DECODE_END": [1]}
                if instance.instance_id == "report-1"
                else {"PERF_PREFILL": [0]}
            )
            return ResolvedSignposts(names, True)

        with (
            patch.object(tools, "_resolve_signposts", side_effect=resolve),
            patch.object(tools, "_generate_canonical_report") as generate,
        ):
            with pytest.raises(
                ValueError, match="'report-2': no signpost named 'PERF_DECODE'"
            ):
                tools.diff_reports(
                    registry,
                    "report-1",
                    "report-2",
                    start_signpost="PERF_DECODE",
                    end_signpost="PERF_DECODE_END",
                )

        generate.assert_not_called()

    def test_a_range_refused_for_one_report_is_not_kept_for_either(self, tmp_path):
        """The report that generated stays cached; the refused one is built again."""
        registry = self._two_reports(tmp_path)
        with patch.object(
            tools,
            "_generate_canonical_report",
            side_effect=[
                _perf_report([_row()]),
                InvalidSignpostRange("no signpost named 'PERF_DECODE_END'"),
                _perf_report([_row()]),
            ],
        ) as generate:
            with pytest.raises(ValueError, match="no signpost named"):
                tools.diff_reports(
                    registry, "report-1", "report-2", end_signpost="PERF_DECODE_END"
                )
            tools.diff_reports(
                registry, "report-1", "report-2", end_signpost="PERF_DECODE_END"
            )

        assert generate.call_count == 3

    def test_identical_reports_diff_to_zero(self, tmp_path):
        registry = self._two_reports(tmp_path)
        rows = [_row(device_time="10.0"), _row(id="2", device_time="5.0")]
        with patch.object(
            tools, "_generate_canonical_report", return_value=_perf_report(rows)
        ):
            result = tools.diff_reports(registry, "report-1", "report-2")

        assert result["delta_total"] == 0.0
        assert result["changes"] == []
        assert result["within_threshold_count"] == 1

    def test_it_groups_by_op_code_so_a_shifted_id_is_not_a_diff(self, tmp_path):
        """An inserted op renumbers every op after it; an id join would call
        each of those a change."""
        registry = self._two_reports(tmp_path)
        before = [_row(id="1", op_code="Matmul", device_time="10.0")]
        after = [
            _row(id="1", op_code="Reshard", device_time="2.0"),
            _row(id="2", op_code="Matmul", device_time="10.0"),
        ]
        with patch.object(
            tools,
            "_generate_canonical_report",
            side_effect=[_perf_report(before), _perf_report(after)],
        ):
            result = tools.diff_reports(registry, "report-1", "report-2")

        assert result["changes"] == []
        assert result["within_threshold_count"] == 1
        assert result["new"] == [
            {"op_code": "Reshard", "device_time_after": 2.0, "count_after": 1}
        ]

    def test_a_partitioned_diff_carries_the_caveat_too(self, tmp_path):
        """A delta of two unsound totals is unsound the same way — and this is the
        response most likely to be acted on, since it answers "did it help"."""
        registry = self._two_reports(tmp_path)
        before = [_row(sub_device_id="0"), _row(id="2", sub_device_id="1")]
        after = [_row(sub_device_id="0"), _row(id="2", sub_device_id="1")]
        with patch.object(
            tools,
            "_generate_canonical_report",
            side_effect=[_perf_report(before), _perf_report(after)],
        ):
            result = tools.diff_reports(registry, "report-1", "report-2")

        assert "2 sub-devices" in result["caveat"]

    def test_a_diff_of_overlapping_captures_without_sub_devices_is_caveated(
        self, tmp_path
    ):
        """A capture partitioned only by worker core budget names no sub-devices, but
        tt-perf-report still measures its ops overlapping, and the delta of its totals
        overstates elapsed time the same way. #2240"""
        registry = self._two_reports(tmp_path)
        before = [_row(id="1"), _row(id="2", overlap="4.744"), _row(id="3")]
        after = [_row(id="1"), _row(id="2"), _row(id="3", overlap="1.5")]
        with patch.object(
            tools,
            "_generate_canonical_report",
            side_effect=[_perf_report(before), _perf_report(after)],
        ):
            result = tools.diff_reports(registry, "report-1", "report-2")

        assert "ran concurrently" in result["caveat"]
        assert "measured overlap on 2 ops across the reports" in result["caveat"]
        assert "sub-devices" not in result["caveat"]

    def test_measured_overlap_adds_to_a_partitioned_diff_caveat(self, tmp_path):
        registry = self._two_reports(tmp_path)
        rows = [
            _row(id="1", sub_device_id="0", overlap="4.0"),
            _row(id="2", sub_device_id="1"),
        ]
        with patch.object(
            tools,
            "_generate_canonical_report",
            side_effect=[_perf_report(rows), _perf_report(rows)],
        ):
            result = tools.diff_reports(registry, "report-1", "report-2")

        assert "2 sub-devices" in result["caveat"]
        assert "measured overlap on 2 ops across the reports" in result["caveat"]
        assert "ran concurrently, so" not in result["caveat"]

    def test_a_diff_without_overlap_or_sub_devices_carries_no_caveat(self, tmp_path):
        registry = self._two_reports(tmp_path)
        rows = [_row(id="1"), _row(id="2", overlap="")]
        with patch.object(
            tools,
            "_generate_canonical_report",
            side_effect=[_perf_report(rows), _perf_report(rows)],
        ):
            result = tools.diff_reports(registry, "report-1", "report-2")

        assert "caveat" not in result

    @pytest.mark.parametrize("metric", ["dram", "flops", "cores"])
    def test_a_non_additive_metric_is_refused_rather_than_summed(
        self, tmp_path, metric
    ):
        """Every number in a diff is a per-op-code sum, so a rate cannot be one.

        One 10-TFLOPS matmul against two at 8 would read as 10 → 16: an apparent
        gain where every invocation regressed. Refusing beats inventing an
        aggregation the caller did not ask for.
        """
        registry = self._two_reports(tmp_path)

        with pytest.raises(ValueError, match="per-operation rate or allocation"):
            tools.diff_reports(registry, "report-1", "report-2", by=metric)

    def test_the_refusal_names_the_metrics_that_do_work(self, tmp_path):
        registry = self._two_reports(tmp_path)

        with pytest.raises(ValueError, match="device_time"):
            tools.diff_reports(registry, "report-1", "report-2", by="flops")

    def test_the_largest_movement_comes_first_in_either_direction(self, tmp_path):
        registry = self._two_reports(tmp_path)
        before = [
            _row(op_code="Slower", device_time="1.0"),
            _row(op_code="Faster", device_time="50.0"),
        ]
        after = [
            _row(op_code="Slower", device_time="8.0"),
            _row(op_code="Faster", device_time="10.0"),
        ]
        with patch.object(
            tools,
            "_generate_canonical_report",
            side_effect=[_perf_report(before), _perf_report(after)],
        ):
            result = tools.diff_reports(registry, "report-1", "report-2")

        assert [change["op_code"] for change in result["changes"]] == [
            "Faster",
            "Slower",
        ]


class TestZoneSummary:
    def test_it_pairs_starts_with_ends_per_core(self, tmp_path):
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))
        write_device_log(tmp_path, MODERN_HEADER, ZONED_ROWS)

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            summary = queries.query_zone_summary().zones

        by_zone = {entry["zone"]: entry for entry in summary}
        # 400 cycles on core (1,1) plus 100 on core (2,1).
        assert by_zone["MATMUL"]["total_cycles"] == 500
        assert by_zone["MATMUL"]["occurrences"] == 2
        assert by_zone["MATMUL"]["cores"] == 2
        assert by_zone["MATMUL"]["mean_cycles"] == 250.0
        # Costliest first, which is why anyone asks.
        assert [entry["zone"] for entry in summary] == ["MATMUL", "READ"]

    def test_a_pair_split_across_chunks_still_matches(self, tmp_path, monkeypatch):
        """The reason starts are held in a dict rather than the rows.

        A real capture is ~724k rows, so a zone's start and end routinely land in
        different chunks. Pairing within a chunk would drop most of the file.
        """
        write_device_log(tmp_path, MODERN_HEADER, ZONED_ROWS)
        monkeypatch.setattr(csv_queries, "CSV_CHUNK_SIZE", 1)
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            summary = queries.query_zone_summary().zones

        by_zone = {entry["zone"]: entry for entry in summary}
        assert by_zone["MATMUL"]["total_cycles"] == 500
        assert by_zone["MATMUL"]["occurrences"] == 2

    @pytest.mark.parametrize(
        "extra, malformed",
        [
            pytest.param([], 0, id="every-row-readable"),
            pytest.param(
                [modern_row(1, 1, 1, "BRISC", "x", "MATMUL", "ZONE_START")],
                1,
                id="one-unreadable-row",
            ),
        ],
    )
    def test_the_count_of_rows_left_out_is_returned(self, tmp_path, extra, malformed):
        write_device_log(tmp_path, MODERN_HEADER, [*ZONED_ROWS, *extra])
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            assert queries.query_zone_summary().malformed == malformed

    def test_floats_past_2_53_are_summed_without_a_guard(self, tmp_path):
        """A blank cell makes the chunk's cycles floats; unlike the all-zones interval
        pass, this read has nothing to agree with, so it sums rather than refuses."""
        top = 2**53
        write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                modern_row(1, 1, 1, "BRISC", "", "MATMUL", "ZONE_START"),
                modern_row(1, 1, 1, "BRISC", top, "MATMUL", "ZONE_START"),
                modern_row(1, 1, 1, "BRISC", top + 4, "MATMUL", "ZONE_END"),
            ],
        )
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            read = queries.query_zone_summary()

        assert read.malformed == 1
        assert not any(read.pairing.values())
        assert [(zone["occurrences"], zone["total_cycles"]) for zone in read.zones] == [
            (1, 4)
        ]

    def test_a_core_is_scoped_to_its_device(self, tmp_path):
        """`(core_x, core_y)` repeats on every PCIe slot.

        Without the slot in the identity, two devices' cores are one core: the
        count collapses, and one device's start can be closed by another's end
        — across per-device cycle counters, which makes the duration meaningless.
        The local captures span 8 and 32 slots, where this understated the core
        count by the same factor.
        """
        write_device_log(tmp_path, MODERN_HEADER, TWO_SLOT_ROWS)
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            summary = queries.query_zone_summary().zones

        assert summary[0]["cores"] == 2
        assert summary[0]["occurrences"] == 2
        # 200 cycles on slot 1 plus 300 on slot 2, each paired within its device.
        assert summary[0]["total_cycles"] == 500

    def test_unpaired_starts_and_ends_are_reported(self, tmp_path):
        """A truncated capture leaves starts open, which a total cannot show."""
        truncated = [
            "1,1,1,BRISC,10,1000,0,1,,,MATMUL,ZONE_START,1,brisc.cc,",
            "1,1,1,BRISC,11,1400,0,1,,,MATMUL,ZONE_END,1,brisc.cc,",
            # Opens and never closes: the capture stopped here.
            "1,1,1,BRISC,12,2000,0,1,,,MATMUL,ZONE_START,1,brisc.cc,",
            # Closes something that was never opened in this file.
            "1,3,3,NCRISC,13,9000,0,1,,,READ,ZONE_END,1,ncrisc.cc,",
        ]
        write_device_log(tmp_path, MODERN_HEADER, truncated)
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            read = queries.query_zone_summary()

        assert read.pairing == {
            "unmatched_starts": 1,
            "unmatched_ends": 1,
            "dropped_starts": 0,
        }
        assert read.zones[0]["occurrences"] == 1

    def test_a_capture_missing_a_column_this_query_reads_is_refused(self, tmp_path):
        """Refused here rather than by widening `REQUIRED_DEVICE_LOG_COLUMNS`.

        That list gates every route, and its own comment records that requiring
        columns a query does not read rejects captures which work fine.
        """
        header = MODERN_HEADER.replace(" core_y,", " not_core_y,")
        write_device_log(tmp_path, header, [])
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            with pytest.raises(DataFormatError, match="core_y"):
                queries.query_zone_summary()

    def test_a_capture_without_the_type_column_reports_occurrences_only(self, tmp_path):
        """`type` is deliberately not required, so durations must degrade, not lie."""
        write_device_log(tmp_path, UNTYPED_HEADER, UNTYPED_ROWS)
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            summary = queries.query_zone_summary().zones

        assert summary[0]["occurrences"] == 2
        assert summary[0]["total_cycles"] is None
        assert summary[0]["mean_cycles"] is None

    def test_the_capture_clock_is_read_from_the_preamble(self, tmp_path):
        """`offset=1` skips that line, so nothing else can reach the clock."""
        write_device_log(tmp_path, MODERN_HEADER, ZONED_ROWS)
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        metadata = DeviceLogProfilerQueries.read_capture_metadata(instance)

        assert metadata["ARCH"] == "wormhole_b0"
        assert metadata["CHIP_FREQ[MHz]"] == "1000"
        assert PREAMBLE.startswith("ARCH")


def _loaded_log(tmp_path, rows):
    """A registry holding one report loaded from a device log of ``rows``."""
    registry = ReportRegistry()
    write_device_log(tmp_path, MODERN_HEADER, rows)
    load_report(registry, performance_path=str(tmp_path))
    return registry


def _zone_log(tmp_path, zones):
    """A loaded log with one paired zone for each ``(zone, risc, cycles)``."""
    rows = [
        row
        for zone, risc, cycles in zones
        for row in (
            modern_row(1, 1, 1, risc, 0, zone, "ZONE_START"),
            modern_row(1, 1, 1, risc, cycles, zone, "ZONE_END"),
        )
    ]
    return _loaded_log(tmp_path, rows)


def _zone_timings(tmp_path, zones, **arguments):
    return tools.zone_timings(_zone_log(tmp_path, zones), "report-1", **arguments)


@contextmanager
def _counting_zone_summary():
    """`query_zone_summary` as it is, with its calls counted on the mock yielded."""
    with patch.object(
        DeviceLogProfilerQueries,
        "query_zone_summary",
        autospec=True,
        side_effect=DeviceLogProfilerQueries.query_zone_summary,
    ) as summary:
        yield summary


def _rows_left_out(rows: int) -> str:
    """The caveat `zone_timings` and `zone_intervals` give rows they left out, built
    from the reason it quotes; one test pins it word for word."""
    return (
        f"{rows} rows have a slot, core, run or cycle count "
        f"{csv_queries.UNREADABLE_NUMBER_REASON}, and were left out."
    )


class TestZoneTimingsTool:
    def test_a_name_too_long_to_show_is_counted_rather_than_listed(self, tmp_path):
        result = _zone_timings(
            tmp_path,
            [
                ("Z" * (tools.MAX_ZONE_NAME_LENGTH + 1), "BRISC", 9000),
                ("MATMUL", "R" * (tools.MAX_RISC_NAME_LENGTH + 1), 8000),
                ("MATMUL", "BRISC", 500),
                ("READ", "NCRISC", 100),
            ],
            limit=1,
        )

        # The costliest two are not listed, so they do not use up the limit, and
        # READ is listable though past it.
        assert [(zone["zone"], zone["risc"]) for zone in result["zones"]] == [
            ("MATMUL", "BRISC")
        ]
        assert result["returned"] == 1
        assert result["zones_unlisted_too_long"] == 2

    def test_a_name_too_long_to_show_past_the_limit_is_still_counted(self, tmp_path):
        result = _zone_timings(
            tmp_path,
            [
                ("MATMUL", "BRISC", 9000),
                ("READ", "NCRISC", 500),
                ("Z" * (tools.MAX_ZONE_NAME_LENGTH + 1), "BRISC", 100),
            ],
            limit=1,
        )

        assert [(zone["zone"], zone["risc"]) for zone in result["zones"]] == [
            ("MATMUL", "BRISC")
        ]
        assert result["zones_unlisted_too_long"] == 1

    def test_an_entry_with_both_names_too_long_is_counted_once(self, tmp_path):
        result = _zone_timings(
            tmp_path,
            [
                (
                    "Z" * (tools.MAX_ZONE_NAME_LENGTH + 1),
                    "R" * (tools.MAX_RISC_NAME_LENGTH + 1),
                    9000,
                ),
                ("MATMUL", "BRISC", 500),
            ],
        )

        assert result["zones_unlisted_too_long"] == 1
        assert result["returned"] == 1

    def test_a_huge_name_does_not_reach_the_answer(self, tmp_path):
        """A crafted log's names are its own text, and one could fill the answer."""
        result = _zone_timings(
            tmp_path, [("Z" * 100_000, "BRISC", 9000), ("MATMUL", "BRISC", 500)]
        )

        assert result["zones_unlisted_too_long"] == 1
        assert len(json.dumps(result)) < 2_000

    def test_names_at_the_bounds_are_listed(self, tmp_path):
        zone = "Z" * tools.MAX_ZONE_NAME_LENGTH
        risc = "R" * tools.MAX_RISC_NAME_LENGTH

        result = _zone_timings(tmp_path, [(zone, risc, 500)])

        assert [(entry["zone"], entry["risc"]) for entry in result["zones"]] == [
            (zone, risc)
        ]
        assert "zones_unlisted_too_long" not in result

    def test_a_bad_limit_is_refused_before_the_log_is_read(self, tmp_path):
        registry = _zone_log(tmp_path, [("MATMUL", "BRISC", 500)])

        with (
            patch.object(DeviceLogProfilerQueries, "read_capture_metadata") as metadata,
            patch.object(DeviceLogProfilerQueries, "query_zone_summary") as summary,
            pytest.raises(ValueError, match="limit must be a whole number"),
        ):
            tools.zone_timings(registry, "report-1", limit="abc")

        metadata.assert_not_called()
        summary.assert_not_called()

    def test_cycles_are_converted_with_the_capture_clock(self, tmp_path):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, ZONED_ROWS)
        load_report(registry, performance_path=str(tmp_path))

        result = tools.zone_timings(registry, "report-1")

        matmul = next(zone for zone in result["zones"] if zone["zone"] == "MATMUL")
        assert result["clock_mhz"] == 1000.0
        # 500 cycles at 1000 MHz is 0.5 us.
        assert matmul["total_us"] == 0.5
        # The sum-across-cores reading has to be stated; the number invites the other.
        assert "occupancy" in result["note"]


class TestZoneTimingsUnreadableCells:
    """Left out and counted, as `zone_intervals` and `core_spread` count them. #2258"""

    @staticmethod
    def _answer(tmp_path, rows):
        paired = [
            modern_row(0, 1, 1, "BRISC", 100, "MATMUL", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 400, "MATMUL", "ZONE_END"),
        ]
        write_device_log(tmp_path, MODERN_HEADER, [*paired, *rows])
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))
        return tools.zone_timings(registry, "report-1")

    @pytest.mark.parametrize(
        "bad",
        [
            pytest.param(
                modern_row(0, 1, 1, "BRISC", "x", "MATMUL", "ZONE_START"),
                id="cycles-not-a-number",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", "", "MATMUL", "ZONE_START"),
                id="blank-cycles",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", "inf", "MATMUL", "ZONE_START"),
                id="inf-cycles",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", "1e300", "MATMUL", "ZONE_END"),
                id="cycles-past-int64",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", 2**63, "MATMUL", "ZONE_END"),
                id="cycles-one-past-int64",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", -5, "MATMUL", "ZONE_END"),
                id="negative-end",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", -5, "MATMUL", "ZONE_START"),
                id="negative-start",
            ),
            pytest.param(
                modern_row("x", 1, 1, "BRISC", 500, "MATMUL", "ZONE_START"),
                id="slot-not-a-number",
            ),
            pytest.param(
                modern_row("0.5", 1, 1, "BRISC", 500, "MATMUL", "ZONE_START"),
                id="slot-not-whole",
            ),
            pytest.param(
                modern_row(0, "1.5", 1, "BRISC", 500, "MATMUL", "ZONE_START"),
                id="core-x-not-whole",
            ),
            pytest.param(
                modern_row(0, 1, "x", "BRISC", 500, "MATMUL", "ZONE_START"),
                id="core-y-not-a-number",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", 500, "MATMUL", "ZONE_START", run="x"),
                id="run-not-a-number",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", "2150.5", "MATMUL", "ZONE_END"),
                id="cycles-not-whole",
            ),
        ],
    )
    def test_a_row_with_a_cell_that_cannot_be_read_is_left_out(self, tmp_path, bad):
        result = self._answer(tmp_path, [bad])

        (zone,) = result["zones"]
        assert (zone["occurrences"], zone["total_cycles"], zone["cores"]) == (1, 300, 1)
        assert result["caveat"] == _rows_left_out(1)

    def test_a_negative_core_is_kept(self, tmp_path):
        """Only cycle counts must not be negative: a core's coordinates may be."""
        result = self._answer(
            tmp_path,
            [
                modern_row(0, -1, 1, "BRISC", 500, "MATMUL", "ZONE_START"),
                modern_row(0, -1, 1, "BRISC", 700, "MATMUL", "ZONE_END"),
            ],
        )

        (zone,) = result["zones"]
        assert (zone["occurrences"], zone["total_cycles"], zone["cores"]) == (2, 500, 2)
        assert "caveat" not in result

    @pytest.mark.parametrize("cycles, total", [("1e300", 300), (-5, 300)])
    def test_an_end_that_cannot_be_read_leaves_its_start_open(
        self, tmp_path, cycles, total
    ):
        """Read, it would close the start: a total 301 digits long, or negative. The
        unpaired start is said first, then the row left out."""
        result = self._answer(
            tmp_path,
            [
                modern_row(0, 1, 1, "BRISC", 500, "MATMUL", "ZONE_START"),
                modern_row(0, 1, 1, "BRISC", cycles, "MATMUL", "ZONE_END"),
            ],
        )

        (zone,) = result["zones"]
        assert (zone["occurrences"], zone["total_cycles"]) == (1, total)
        assert result["caveat"] == (
            "1 zone starts and 0 ends did not pair, so these totals cover only the "
            "zones that did. A capture stopped mid-run is the usual cause. "
            + _rows_left_out(1)
        )

    def test_padded_zone_names_are_one_zone(self, tmp_path):
        """Names are compared stripped, and a name of only spaces is no name."""
        write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                modern_row(0, 1, 1, "BRISC", 100, " MATMUL", "ZONE_START"),
                modern_row(0, 1, 1, "BRISC", 400, "MATMUL ", "ZONE_END"),
                modern_row(0, 1, 1, "BRISC", "x", " ", "ZONE_START"),
            ],
        )
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))

        result = tools.zone_timings(registry, "report-1")

        assert [
            (zone["zone"], zone["occurrences"], zone["total_cycles"])
            for zone in result["zones"]
        ] == [("MATMUL", 1, 300)]
        assert "caveat" not in result

    def test_a_row_with_no_zone_name_is_neither_a_zone_nor_unreadable(self, tmp_path):
        """tt-metal writes timestamped data under no zone name, millions of rows."""
        result = self._answer(
            tmp_path, [modern_row(0, 1, 1, "BRISC", "x", "", "TS_DATA")]
        )

        assert [zone["zone"] for zone in result["zones"]] == ["MATMUL"]
        assert "caveat" not in result

    def test_a_log_without_phases_leaves_out_what_it_cannot_read_too(self, tmp_path):
        """It counts occurrences only, but reads each row as the other zone tools do."""
        rows = [
            modern_row(0, 1, 1, "BRISC", 100, "MATMUL", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", "x", "MATMUL", "ZONE_START"),
        ]
        write_device_log(tmp_path, *_drop_column(MODERN_HEADER, rows, "type"))
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))

        result = tools.zone_timings(registry, "report-1")

        (zone,) = result["zones"]
        assert zone["occurrences"] == 1
        assert result["caveat"] == _rows_left_out(1)

    def test_rows_left_out_in_different_chunks_are_all_counted(
        self, tmp_path, monkeypatch
    ):
        """A count reset per chunk, or a chunk the name filter empties, would lose one."""
        write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                modern_row(0, 1, 1, "BRISC", 100, "MATMUL", "ZONE_START"),
                modern_row(0, 1, 1, "BRISC", "x", "MATMUL", "ZONE_START"),
                modern_row(0, 1, 1, "BRISC", 200, "", "TS_DATA"),
                modern_row(0, 1, 1, "BRISC", "2.5", "MATMUL", "ZONE_END"),
                modern_row(0, 1, 1, "BRISC", 400, "MATMUL", "ZONE_END"),
            ],
        )
        monkeypatch.setattr(csv_queries, "CSV_CHUNK_SIZE", 1)
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))

        result = tools.zone_timings(registry, "report-1")

        (zone,) = result["zones"]
        assert (zone["occurrences"], zone["total_cycles"]) == (1, 300)
        assert result["caveat"] == _rows_left_out(2)

    def test_a_zone_whose_every_row_is_unreadable_is_not_listed(self, tmp_path):
        result = self._answer(
            tmp_path, [modern_row(0, 1, 1, "NCRISC", "x", "READ", "ZONE_START")]
        )

        assert [zone["zone"] for zone in result["zones"]] == ["MATMUL"]
        assert "zones_unlisted_too_long" not in result
        assert result["caveat"] == _rows_left_out(1)

    def test_zone_intervals_counts_the_same_unreadable_row(self, tmp_path):
        """One wording and one rule for both tools; the nameless row neither keeps.
        The one test that holds the wording; the rest build it from the reason."""
        write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                modern_row(0, 1, 1, "BRISC", 50, "BRISC-KERNEL", "ZONE_START"),
                modern_row(0, 1, 1, "BRISC", 100, "MATMUL", "ZONE_START"),
                modern_row(0, 1, 1, "BRISC", 200, "MATMUL", "ZONE_END"),
                modern_row(0, 1, 1, "BRISC", 300, "MATMUL", "ZONE_START"),
                modern_row(0, 1, 1, "BRISC", 400, "MATMUL", "ZONE_END"),
                modern_row(0, 1, 1, "BRISC", "x", "MATMUL", "ZONE_START"),
                modern_row(0, 1, 1, "BRISC", "x", "", "TS_DATA"),
            ],
        )
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))

        timings = tools.zone_timings(registry, "report-1")
        intervals = tools.zone_intervals(registry, "report-1", "MATMUL")

        unreadable = (
            "1 rows have a slot, core, run or cycle count that is not a whole number "
            "or does not fit a 64-bit integer, or a negative cycle count, and were "
            "left out."
        )
        assert unreadable in timings["caveat"]
        assert unreadable in intervals["caveat"]

    def test_a_log_pandas_cannot_parse_is_refused(self, tmp_path):
        """Refused, so the server counts it as one, not as a failure of the tool."""
        with pytest.raises(ValueError, match=DeviceLogProfilerQueries.DEVICE_LOG_FILE):
            self._answer(tmp_path, ['"unclosed,row'])

    def test_the_refusal_is_kept_and_recorded_as_one(self, tmp_path):
        """The same bytes fail the same way, so the log is read once."""
        write_device_log(tmp_path, MODERN_HEADER, ['"unclosed,row'])
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))
        with (
            patch.object(
                DeviceLogProfilerQueries,
                "read_capture_metadata",
                wraps=DeviceLogProfilerQueries.read_capture_metadata,
            ) as read,
            patch.object(server, "record_event") as record,
        ):
            responses = [
                server.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": index,
                        "method": "tools/call",
                        "params": {
                            "name": "zone_timings",
                            "arguments": {"handle": "report-1"},
                        },
                    },
                    server._tool_table(registry),
                )
                for index in range(2)
            ]

        assert all(response["result"]["isError"] for response in responses)
        assert read.call_count == 1
        assert record.call_args.kwargs["outcome"] is McpToolOutcome.REFUSED


class TestZoneTimingsRead:
    """`zone_timings` reads the log once per handle. #2248"""

    def test_the_log_is_read_once_per_handle(self, tmp_path):
        """A later call answers from the first read, its count of rows left out too."""
        write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                modern_row(1, 1, 1, "BRISC", 0, "MATMUL", "ZONE_START"),
                modern_row(1, 1, 1, "BRISC", 100, "MATMUL", "ZONE_END"),
                modern_row(1, 1, 1, "BRISC", "x", "MATMUL", "ZONE_START"),
            ],
        )
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))

        with _counting_zone_summary() as summary:
            first = tools.zone_timings(registry, "report-1")
            second = tools.zone_timings(registry, "report-1", limit=1)

        assert summary.call_count == 1
        assert second["zones"] == first["zones"]
        assert second["caveat"] == first["caveat"] == _rows_left_out(1)

    def test_a_kept_read_answers_with_the_clock_it_was_read_at(self, tmp_path):
        registry = _zone_log(tmp_path, [("MATMUL", "BRISC", 1000)])
        first = tools.zone_timings(registry, "report-1")
        log = write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                modern_row(1, 1, 1, "BRISC", 0, "MATMUL", "ZONE_START"),
                modern_row(1, 1, 1, "BRISC", 5000, "MATMUL", "ZONE_END"),
            ],
        )
        log.write_text(
            log.read_text()
            .replace("wormhole_b0", "blackhole")
            .replace("CHIP_FREQ[MHz]: 1000", "CHIP_FREQ[MHz]: 2000")
        )

        again = tools.zone_timings(registry, "report-1")
        fresh = tools.zone_timings(
            registry, load_report(registry, performance_path=str(tmp_path))["handle"]
        )

        assert again == first
        assert (fresh["arch"], fresh["clock_mhz"]) == ("blackhole", 2000.0)
        assert fresh["zones"][0]["total_us"] == 2.5

    def test_a_refusal_for_the_logs_shape_is_kept_too(self, tmp_path):
        write_device_log(
            tmp_path, MODERN_HEADER.replace(" core_y,", " not_core_y,"), []
        )
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))

        refusals = []
        with _counting_zone_summary() as summary:
            for _ in range(2):
                with pytest.raises(ValueError, match="core_y") as raised:
                    tools.zone_timings(registry, "report-1")
                refusals.append(raised.value)

        assert summary.call_count == 1
        assert str(refusals[0]) == str(refusals[1])
        assert all(
            isinstance(refusal.__cause__, DataFormatError) for refusal in refusals
        )

    def test_the_architecture_is_read_as_zone_intervals_reads_it(self, tmp_path):
        """One reader for both tools, so a first line read two ways cannot give them
        two architectures."""
        registry = _zone_log(tmp_path, [("MATMUL", "BRISC", 1000)])
        log = tmp_path / DeviceLogProfilerQueries.DEVICE_LOG_FILE
        log.write_text(log.read_text().replace("wormhole_b0", "wormhole_b0 rev2", 1))

        timings = tools.zone_timings(registry, "report-1")
        intervals = tools.zone_intervals(registry, "report-1", "MATMUL")

        assert timings["arch"] == intervals["arch"] == "wormhole_b0"


class TestPreRenameCaptures:
    def test_a_begin_end_capture_pairs_rather_than_double_counting(self, tmp_path):
        """Pre-rename logs mark boundaries in `zone phase`, not `type`.

        Reading only `type` counted a `begin` and its `end` as two occurrences
        and threw the duration between them away — one invocation reported as
        two, which is worse than reporting none.
        """
        header = (
            "PCIe slot, core_x, core_y, RISC processor type, timer_id,"
            " time[cycles since reset], stat value, run ID, run host ID,  zone name,"
            " zone phase, source line, source file"
        )
        rows = [
            "0,1,1,BRISC,924,1000,0,0,480,BRISC-FW,begin,396,brisc.cc",
            "0,1,1,BRISC,66460,1700,0,0,480,BRISC-FW,end,396,brisc.cc",
        ]
        write_device_log(tmp_path, header, rows)
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            read = queries.query_zone_summary()

        assert read.zones[0]["occurrences"] == 1
        assert read.zones[0]["total_cycles"] == 700
        assert read.pairing == {
            "unmatched_starts": 0,
            "unmatched_ends": 0,
            "dropped_starts": 0,
        }


class TestReplacedZoneStarts:
    """A second start under one key before the first's end leaves the first unpaired,
    which every zone tool counts. #2249"""

    def test_zone_timings_counts_it_in_its_caveat(self, tmp_path):
        rows = [
            modern_row(0, 1, 1, "BRISC", 100, "LOOP", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 200, "LOOP", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 300, "LOOP", "ZONE_END"),
        ]
        result = tools.zone_timings(_loaded_log(tmp_path, rows), "report-1")

        ((zone, occurrences, total),) = [
            (entry["zone"], entry["occurrences"], entry["total_cycles"])
            for entry in result["zones"]
        ]
        assert (zone, occurrences, total) == ("LOOP", 1, 100)
        assert result["caveat"].startswith("1 zone starts and 0 ends did not pair")

    def test_zone_timings_counts_one_across_traced_replays(self, tmp_path):
        """Its key spans a run host ID's replays, so a replay that lost its end leaves a
        start the next replay replaces."""
        rows = []
        for replay, lost_end in ((0, False), (1, True), (2, False)):
            base = replay * 1000
            rows += [
                modern_row(0, 1, 1, "BRISC", base, "BRISC-KERNEL", "ZONE_START"),
                modern_row(0, 1, 1, "BRISC", base + 100, "LOOP", "ZONE_START"),
                *(
                    []
                    if lost_end
                    else [modern_row(0, 1, 1, "BRISC", base + 200, "LOOP", "ZONE_END")]
                ),
                modern_row(0, 1, 1, "BRISC", base + 300, "BRISC-KERNEL", "ZONE_END"),
            ]
        result = tools.zone_timings(_loaded_log(tmp_path, rows), "report-1")

        loop = next(entry for entry in result["zones"] if entry["zone"] == "LOOP")
        assert (loop["occurrences"], loop["total_cycles"]) == (2, 200)
        assert result["caveat"].startswith("1 zone starts and 0 ends did not pair")

    def test_nested_zones_of_one_name_count_both_ways(self, tmp_path):
        """The inner start replaces the outer, and the outer end then closes nothing."""
        rows = [
            modern_row(0, 1, 1, "BRISC", 100, "LOOP", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 200, "LOOP", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 300, "LOOP", "ZONE_END"),
            modern_row(0, 1, 1, "BRISC", 400, "LOOP", "ZONE_END"),
        ]
        result = tools.zone_timings(_loaded_log(tmp_path, rows), "report-1")

        assert result["caveat"].startswith("1 zone starts and 1 ends did not pair")

    def test_starts_on_different_cores_are_not_replacements(self, tmp_path):
        rows = [
            modern_row(0, 1, 1, "BRISC", 100, "LOOP", "ZONE_START"),
            modern_row(0, 2, 1, "BRISC", 150, "LOOP", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 300, "LOOP", "ZONE_END"),
            modern_row(0, 2, 1, "BRISC", 350, "LOOP", "ZONE_END"),
        ]

        result = tools.zone_timings(_loaded_log(tmp_path, rows), "report-1")

        assert "caveat" not in result
        assert [entry["occurrences"] for entry in result["zones"]] == [2]

    def test_the_pairer_counts_it_for_its_group_too(self):
        pairer = csv_queries._ZonePairer(
            "ZONE_START", "ZONE_END", group=lambda key: key[0]
        )
        pairer.offer(("a", 1), "ZONE_START", 100)
        pairer.offer(("a", 1), "ZONE_START", 200)
        pairer.offer(("b", 1), "ZONE_START", 300)

        assert pairer.offer(("a", 1), "ZONE_END", 400) == 200
        assert pairer.pairing("log")["unmatched_starts"] == 2
        paired_otherwise = {"unmatched_ends": 0, "dropped_starts": 0}
        assert pairer.pairing_by_group() == {
            "a": {"unmatched_starts": 1, **paired_otherwise},
            "b": {"unmatched_starts": 1, **paired_otherwise},
        }

    def test_each_replacement_counts_once(self):
        pairer = csv_queries._ZonePairer("ZONE_START", "ZONE_END")
        for cycles in (100, 200, 300):
            pairer.offer(("a",), "ZONE_START", cycles)

        assert pairer.offer(("a",), "ZONE_END", 400) == 300
        assert pairer.pairing("log")["unmatched_starts"] == 2

    def test_one_at_the_open_start_ceiling_is_replaced_not_dropped(self, monkeypatch):
        monkeypatch.setattr(csv_queries, "MAX_OPEN_ZONE_STARTS", 1)
        pairer = csv_queries._ZonePairer("ZONE_START", "ZONE_END")
        pairer.offer(("a",), "ZONE_START", 100)
        pairer.offer(("a",), "ZONE_START", 200)

        assert pairer.pairing("log") == {
            "unmatched_starts": 2,
            "unmatched_ends": 0,
            "dropped_starts": 0,
        }


class TestOpenZoneCeiling:
    def test_starts_past_the_ceiling_are_counted_rather_than_held(
        self, tmp_path, monkeypatch
    ):
        """A malformed log can open a zone on every row and close none.

        The map is bounded so the read cannot be made to grow with the file, and
        what the bound cost is reported — a truncated read must not be
        indistinguishable from a complete one.
        """
        monkeypatch.setattr(csv_queries, "MAX_OPEN_ZONE_STARTS", 2)
        never_closed = [
            f"1,{index},1,BRISC,{index},1000,0,1,,,LEAK,ZONE_START,1,brisc.cc,"
            for index in range(5)
        ]
        write_device_log(tmp_path, MODERN_HEADER, never_closed)
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            pairing = queries.query_zone_summary().pairing

        assert pairing["unmatched_starts"] == 2
        assert pairing["dropped_starts"] == 3

    def test_the_caveat_says_the_log_is_malformed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(csv_queries, "MAX_OPEN_ZONE_STARTS", 1)
        registry = ReportRegistry()
        write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                "1,1,1,BRISC,1,1000,0,1,,,LEAK,ZONE_START,1,brisc.cc,",
                "1,2,1,BRISC,2,1000,0,1,,,LEAK,ZONE_START,1,brisc.cc,",
            ],
        )
        load_report(registry, performance_path=str(tmp_path))

        result = tools.zone_timings(registry, "report-1")

        assert "open-zone ceiling" in result["caveat"]
        assert "malformed" in result["caveat"]


class TestZeroDuration:
    def test_a_zone_that_opened_and_closed_on_one_cycle_reports_zero(self, tmp_path):
        """Zero is a measurement; `None` means the capture could not say."""
        instant = [
            "1,1,1,BRISC,10,1000,0,1,,,INSTANT,ZONE_START,1,brisc.cc,",
            "1,1,1,BRISC,11,1000,0,1,,,INSTANT,ZONE_END,1,brisc.cc,",
        ]
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, instant)
        load_report(registry, performance_path=str(tmp_path))

        result = tools.zone_timings(registry, "report-1")

        assert result["zones"][0]["total_cycles"] == 0
        assert result["zones"][0]["total_us"] == 0.0


class TestTransport:
    def _table(self):
        return server._tool_table(ReportRegistry())

    def test_it_advertises_every_tool_with_a_schema(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self._table()
        )

        advertised = {tool["name"] for tool in response["result"]["tools"]}
        assert advertised == {
            "load_report",
            "top_ops",
            "op_breakdown",
            "program_cache",
            "zone_timings",
            "zone_intervals",
            "core_spread",
            "hw_utilisation",
            "stall_breakdown",
            "noc_congestion",
            "diff_reports",
            "find_operations",
            "operation_detail",
            "memory_profile",
            "tensor_flow",
            "operation_provenance",
            "op_configurations",
            "errors",
            "dram_fallbacks",
            "l1_peak",
            "late_deallocations",
            "critical_path",
            "layout_round_trips",
            "source_lines",
            "subgraph_between",
        }
        assert all(
            tool["inputSchema"]["type"] == "object"
            for tool in response["result"]["tools"]
        )

    def test_a_notification_is_not_answered(self):
        """A response to a notification is a protocol violation."""
        assert (
            server.handle_message(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}, self._table()
            )
            is None
        )

    def test_a_refused_call_comes_back_as_content_not_a_protocol_error(self):
        """The model should read the reason and act on it, which an error frame
        does not let it do."""
        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "top_ops", "arguments": {"handle": "absent"}},
            },
            self._table(),
        )

        assert response["result"]["isError"] is True
        assert "unknown handle" in response["result"]["content"][0]["text"]
        assert "error" not in response

    def test_a_refused_signpost_range_comes_back_as_content(self, tmp_path):
        """`InvalidSignpostRange` is a `ValueError`, so the model reads why."""
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))
        with (
            _signposts_in("report-1"),
            patch.object(tools, "_generate_canonical_report") as generate,
            patch.object(server, "record_event") as record,
        ):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "top_ops",
                        "arguments": {"handle": "report-1", "start_signpost": "TYPO"},
                    },
                },
                server._tool_table(registry),
            )

        assert response["result"]["isError"] is True
        assert "no signpost named 'TYPO'" in response["result"]["content"][0]["text"]
        assert record.call_args.kwargs["outcome"] is McpToolOutcome.REFUSED
        # Refused from the argument the server passed through, not a stubbed raise.
        generate.assert_not_called()

    @pytest.mark.parametrize("tool", ["top_ops", "op_breakdown", "diff_reports"])
    def test_the_signpost_arguments_are_advertised(self, tool):
        """A client sends only what the schema declares; a range missing from it
        would be invisible to agents however well the tool handled one."""
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self._table()
        )

        schema = next(
            entry["inputSchema"]
            for entry in response["result"]["tools"]
            if entry["name"] == tool
        )
        assert {"start_signpost", "end_signpost"} <= set(schema["properties"])

    def test_a_one_sided_ranged_diff_comes_back_as_content(self, tmp_path):
        registry = ReportRegistry()
        for name in ("a", "b"):
            directory = tmp_path / name
            directory.mkdir()
            write_device_log(directory, MODERN_HEADER, [])
            load_report(registry, performance_path=str(directory))
        with (
            _signposts_in("report-1"),
            patch.object(server, "record_event") as record,
        ):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "diff_reports",
                        "arguments": {
                            "handle_a": "report-1",
                            "handle_b": "report-2",
                            "start_signpost": "PERF_DECODE",
                        },
                    },
                },
                server._tool_table(registry),
            )

        text = response["result"]["content"][0]["text"]
        assert response["result"]["isError"] is True
        assert "'report-2' holds no signposts" in text
        assert record.call_args.kwargs["outcome"] is McpToolOutcome.REFUSED

    @pytest.mark.parametrize("frame", ["[]", "null", "7", '"text"'])
    def test_a_non_object_frame_is_refused_rather_than_fatal(self, frame):
        """`json.loads` returns whatever the client sent. Calling `.get` on a list
        raised out of `serve` and ended the session on one malformed frame."""
        import json as json_module

        response = server.handle_message(json_module.loads(frame), self._table())

        assert response["error"]["code"] == -32600

    @pytest.mark.parametrize("params", [[], "text", 7])
    def test_non_object_params_are_refused(self, params):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
            self._table(),
        )

        assert response["error"]["code"] == -32602

    def test_a_non_string_method_is_refused(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": 123}, self._table()
        )

        assert response["error"]["code"] == -32600

    def test_ping_is_answered(self):
        """The protocol's liveness check. A `-32601` here reads as a failed health
        check and a compliant client may restart the server."""
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 7, "method": "ping"}, self._table()
        )

        assert response["result"] == {}
        assert "error" not in response

    def test_an_unknown_method_is_a_protocol_error(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/list"}, self._table()
        )

        assert response["error"]["code"] == -32601

    def test_initialize_reports_the_tools_capability(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 4, "method": "initialize", "params": {}},
            self._table(),
        )

        assert response["result"]["capabilities"] == {"tools": {}}
        assert response["result"]["serverInfo"]["name"] == "ttnn-visualizer"
        assert response["result"]["serverInfo"]["version"] == get_application_version()

    def test_every_tool_has_a_title_and_says_it_only_reads(self):
        """A client that honours the hints can call these without asking first."""
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self._table()
        )

        for tool in response["result"]["tools"]:
            assert tool["title"].strip(), tool["name"]
            assert tool["annotations"] == {
                "readOnlyHint": True,
                "idempotentHint": True,
                "openWorldHint": False,
            }

    def test_initialize_gives_the_rules_every_tool_shares(self):
        """Clients put `instructions` in the system prompt, ahead of any call, so the
        rules a wrong call would break are read before one is made."""
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 4, "method": "initialize", "params": {}},
            self._table(),
        )

        instructions = response["result"]["instructions"]
        assert instructions == server.INSTRUCTIONS
        assert "Call load_report first" in instructions
        assert "Two id spaces overlap" in instructions
        assert "operation_id" in instructions
        # Long instructions get cut by clients, and the system prompt is every turn's.
        assert len(instructions) <= 2000

    def test_every_tool_description_fits_what_a_client_reads_of_it(self):
        """A sentence past the client's cut never reaches the agent. #2232"""
        table = server._tool_table(ReportRegistry())

        assert {
            name: len(spec["description"])
            for name, spec in table.items()
            if len(spec["description"]) > _CLIENT_TOOL_DESCRIPTION_LIMIT
        } == {}

    def test_the_instructions_name_only_registered_tools(self):
        """A tool renamed or removed must not live on in the system prompt."""
        fields = {
            "app_link",
            "app_link_template",
            "end_signpost",
            "operation_id",
            "ops_perf_results",
            "perf_id",
            "perf_rows",
            "profile_log_device",
            "signpost_range_ignored",
            "start_signpost",
            "tensor_size_unit",
        }
        named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", server.INSTRUCTIONS))
        registered = {member.value for member in McpToolName}

        assert named - fields <= registered
        assert {"load_report", "top_ops", "operation_provenance"} <= named

    def test_the_operation_id_argument_says_which_id_it_takes(self):
        """Where a client that drops `instructions` still reads it."""
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self._table()
        )
        schemas = {
            tool["name"]: tool["inputSchema"]["properties"]
            for tool in response["result"]["tools"]
        }

        for tool in ("operation_detail", "operation_provenance"):
            assert (
                "never a top_ops row's id"
                in schemas[tool]["operation_id"]["description"]
            )
        assert (
            "never an operation_id" in schemas["core_spread"]["perf_id"]["description"]
        )

    def test_op_breakdown_advertises_its_groupings_and_counts_groups(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self._table()
        )
        schema = next(
            tool["inputSchema"]["properties"]
            for tool in response["result"]["tools"]
            if tool["name"] == "op_breakdown"
        )

        assert schema["group_by"]["enum"] == ["op", "op_category"]
        assert schema["by"]["enum"] == sorted(tools.ADDITIVE_METRICS)
        assert schema["limit"]["description"].startswith("Groups to return")

    def test_op_breakdown_refuses_a_range_the_report_cannot_honour(self, tmp_path):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))
        with (
            _signposts_in("report-1"),
            patch.object(tools, "_generate_canonical_report") as generate,
            patch.object(server, "record_event") as record,
        ):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "op_breakdown",
                        "arguments": {"handle": "report-1", "start_signpost": "TYPO"},
                    },
                },
                server._tool_table(registry),
            )

        assert response["result"]["isError"] is True
        text = response["result"]["content"][0]["text"]
        assert "no signpost named 'TYPO'" in text and "'PERF_DECODE'" in text
        assert record.call_args.kwargs["outcome"] is McpToolOutcome.REFUSED
        generate.assert_not_called()

    @pytest.mark.parametrize(
        "tool", ["op_breakdown", "top_ops", "program_cache", "core_spread"]
    )
    def test_a_performance_tool_on_a_profiler_only_handle_says_why(
        self, tmp_path, tool
    ):
        """It said `failed: No performance report loaded for this instance`, an
        error in the app's words, where it is the agent's to fix."""
        profiler = _write_devices(tmp_path / "profiler", [(0, 0)])
        registry = ReportRegistry()
        load_report(registry, profiler_path=str(profiler))

        with patch.object(server, "record_event") as record:
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": {"handle": "report-1"}},
                },
                server._tool_table(registry),
            )

        assert response["result"]["isError"] is True
        assert "loaded without a performance_path" in (
            response["result"]["content"][0]["text"]
        )
        assert record.call_args.kwargs["outcome"] is McpToolOutcome.REFUSED

    def test_op_breakdown_answers_through_the_server(self, tmp_path):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, [])
        load_report(registry, performance_path=str(tmp_path))
        rows = [_row(op_code="MatmulDeviceOperation 32 x 64", op_category="Compute")]
        with (
            _signposts_in("report-1"),
            patch.object(
                tools, "_generate_canonical_report", return_value=_perf_report(rows)
            ),
            patch.object(server, "record_event"),
        ):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "op_breakdown",
                        "arguments": {"handle": "report-1", "group_by": "op"},
                    },
                },
                server._tool_table(registry),
            )

        answer = json.loads(response["result"]["content"][0]["text"])
        assert answer["grouped_by"] == "op"
        assert answer["groups"][0]["op"] == "MatmulDeviceOperation"

    def test_a_figure_that_is_not_finite_reads_as_null(self):
        """Bare `NaN` and `Infinity` are not JSON, and a client would refuse the frame."""
        text = server._answer_text(
            {"total": float("inf"), "rows": [{"share": float("nan")}, 1.5]}
        )

        assert json.loads(text) == {"total": None, "rows": [{"share": None}, 1.5]}

    def test_a_lone_surrogate_is_escaped_rather_than_sent_bare(self):
        """What a non-UTF-8 file name decodes to; strict parsers refuse it bare."""
        import orjson

        registry = ReportRegistry()
        out = io.StringIO()
        frames = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": {}},
            }
            for name in ("load_report", "top_ops")
        ]

        def refuse(arguments):
            raise ValueError("no CSV named caf\udce9.csv")

        table = {
            "load_report": {
                **server._tool_table(registry)["load_report"],
                "handler": lambda arguments: {"csv": "caf\udce9.csv", "note": "a — b"},
            },
            "top_ops": {**server._tool_table(registry)["top_ops"], "handler": refuse},
        }
        with (
            patch.object(server, "_tool_table", return_value=table),
            patch.object(server, "record_event"),
        ):
            server.serve(
                io.StringIO("".join(json.dumps(frame) + "\n" for frame in frames)),
                out,
                registry,
            )

        answer, refusal = [orjson.loads(line) for line in out.getvalue().splitlines()]
        text = answer["result"]["content"][0]["text"]
        # Escaped in the text, as before compact answers, and every other character
        # kept as written.
        assert '"csv":"caf\\udce9.csv"' in text
        assert '"note":"a — b"' in text
        text.encode("utf-8")
        assert refusal["result"]["content"][0]["text"] == (
            "no CSV named caf\\udce9.csv"
        )

    def test_an_answer_is_compact_json_with_its_text_as_written(self):
        table = self._table()
        table["load_report"]["handler"] = lambda arguments: {
            "note": "Wormhole — 8 devices",
            "ids": [1, 2],
        }

        with patch.object(server, "record_event"):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "load_report", "arguments": {}},
                },
                table,
            )

        text = response["result"]["content"][0]["text"]
        assert text == '{"note":"Wormhole — 8 devices","ids":[1,2]}'

    def test_the_frame_on_the_wire_stays_ascii(self):
        """The answer keeps its non-ASCII text, but stdout may not be UTF-8, so the
        frame around it escapes it, and the client reads it back unchanged."""
        registry = ReportRegistry()
        out = io.StringIO()
        frame = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "load_report", "arguments": {}},
        }

        with (
            patch.object(
                server,
                "_tool_table",
                return_value={
                    "load_report": {
                        **server._tool_table(registry)["load_report"],
                        "handler": lambda arguments: {"note": "a — b"},
                    }
                },
            ),
            patch.object(server, "record_event"),
        ):
            server.serve(io.StringIO(json.dumps(frame) + "\n"), out, registry)

        line = out.getvalue()
        assert line.isascii()
        answer = json.loads(json.loads(line)["result"]["content"][0]["text"])
        assert answer == {"note": "a — b"}

    def test_initialize_reports_the_package_version(self):
        # Equality with the real helper alone would pass if both sides were
        # "unknown"; a sentinel proves the value is read from the helper.
        with patch.object(server, "get_application_version", return_value="9.9.9"):
            response = server.handle_message(
                {"jsonrpc": "2.0", "id": 5, "method": "initialize", "params": {}},
                self._table(),
            )

        assert response["result"]["serverInfo"]["version"] == "9.9.9"

    def test_a_successful_call_is_recorded(self):
        table = self._table()
        table["load_report"]["handler"] = lambda arguments: {"handle": "report-1"}

        with patch.object(server, "record_event") as record:
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "load_report", "arguments": {}},
                },
                table,
            )

        assert "error" not in response
        record.assert_called_once_with(
            EventLogEvent.MCP_TOOL_CALLED,
            server_mode=False,
            tool=McpToolName.LOAD_REPORT,
            outcome=McpToolOutcome.OK,
        )

    def test_a_refused_call_is_recorded(self):
        with patch.object(server, "record_event") as record:
            server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "top_ops", "arguments": {"handle": "absent"}},
                },
                self._table(),
            )

        record.assert_called_once_with(
            EventLogEvent.MCP_TOOL_CALLED,
            server_mode=False,
            tool=McpToolName.TOP_OPS,
            outcome=McpToolOutcome.REFUSED,
        )

    def test_an_unknown_tool_is_not_recorded(self):
        with patch.object(server, "record_event") as record:
            server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "not_a_tool", "arguments": {}},
                },
                self._table(),
            )

        record.assert_not_called()

    def test_an_unexpected_failure_is_recorded_as_error(self):
        table = self._table()

        def fail(_arguments):
            raise RuntimeError("boom")

        table["load_report"]["handler"] = fail

        with patch.object(server, "record_event") as record:
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "load_report", "arguments": {}},
                },
                table,
            )

        assert response["result"]["isError"] is True
        record.assert_called_once_with(
            EventLogEvent.MCP_TOOL_CALLED,
            server_mode=False,
            tool=McpToolName.LOAD_REPORT,
            outcome=McpToolOutcome.ERROR,
        )

    def test_a_disabled_recorder_still_answers(self, monkeypatch, event_log_directory):
        monkeypatch.setenv(RECORDING_DISABLED_ENV_VAR, "true")
        table = self._table()
        table["load_report"]["handler"] = lambda arguments: {"handle": "report-1"}

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "load_report", "arguments": {}},
            },
            table,
        )

        assert response["result"]["content"][0]["text"]
        assert "error" not in response
        assert not (event_log_directory / EVENT_LOG_FILENAME).exists()

    def test_an_unregistered_name_is_not_recorded_by_the_helper(self):
        with patch.object(server, "record_event") as record:
            server._record_tool_call("not_a_tool", McpToolOutcome.OK)

        record.assert_not_called()

    def test_a_successful_call_writes_a_schema_line(self, event_log_directory):
        table = self._table()
        table["load_report"]["handler"] = lambda arguments: {"handle": "report-1"}

        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "load_report", "arguments": {}},
            },
            table,
        )

        (line,) = read_event_log_lines(event_log_directory)
        fields = parse_event_log_line(line)

        assert fields[EVENT_FIELD] == EventLogEvent.MCP_TOOL_CALLED.value
        assert fields[TOOL_FIELD] == McpToolName.LOAD_REPORT.value
        assert fields[OUTCOME_FIELD] == McpToolOutcome.OK.value


def test_registered_tools_are_the_mcp_tool_name_vocabulary():
    """A handwritten table can still omit an enum member, or sneak in a string key."""
    assert {member.value for member in McpToolName} == set(
        server._tool_table(ReportRegistry())
    )


def test_main_skips_compaction_when_recording_is_disabled(monkeypatch):
    order = []
    monkeypatch.setattr(server, "compact_if_needed", lambda: order.append("compact"))
    monkeypatch.setattr(server, "serve", lambda *args, **kwargs: order.append("serve"))
    monkeypatch.setattr(server, "is_recording_enabled", lambda: False)
    monkeypatch.setattr(server, "get_recording_disabled_reason", lambda: "opt-out")

    server.main()

    assert order == ["serve"]


def test_main_compacts_then_serves_when_recording_is_enabled(monkeypatch):
    order = []
    monkeypatch.setattr(server, "compact_if_needed", lambda: order.append("compact"))
    monkeypatch.setattr(server, "serve", lambda *args, **kwargs: order.append("serve"))
    monkeypatch.setattr(server, "is_recording_enabled", lambda: True)
    monkeypatch.setattr(server, "get_event_log_path", lambda: "/tmp/events.log")
    monkeypatch.setattr(server, "describe_opt_out", lambda: "opt-out")

    server.main()

    assert order == ["compact", "serve"]


def test_main_serves_when_event_log_startup_raises(monkeypatch):
    def raise_no_home():
        raise RuntimeError("Could not determine home directory.")

    order = []
    monkeypatch.setattr(server, "is_recording_enabled", raise_no_home)
    monkeypatch.setattr(server, "compact_if_needed", lambda: order.append("compact"))
    monkeypatch.setattr(server, "serve", lambda *args, **kwargs: order.append("serve"))

    server.main()

    assert order == ["serve"]


class _OrderedExporter:
    def __init__(self, order):
        self._order = order

    def start(self):
        self._order.append("export-start")
        return self

    def stop(self):
        self._order.append("export-stop")


def _patch_main_for_export(monkeypatch, order, *, can_export=True, recording=True):
    """Stub ``main()``'s collaborators so only its ordering and decisions run."""
    handlers = []
    monkeypatch.setattr(server, "compact_if_needed", lambda: order.append("compact"))
    monkeypatch.setattr(server, "serve", lambda *args, **kwargs: order.append("serve"))
    monkeypatch.setattr(server, "is_recording_enabled", lambda: recording)
    monkeypatch.setattr(server, "get_event_log_path", lambda: "/tmp/events.log")
    monkeypatch.setattr(server, "describe_opt_out", lambda: "opt-out")
    monkeypatch.setattr(server, "get_recording_disabled_reason", lambda: "opt-out")

    def _prepare():
        order.append("prepare")
        return SimpleNamespace(can_export=can_export)

    monkeypatch.setattr(server, "prepare_usage_collection_config", _prepare)
    monkeypatch.setattr(server, "describe_usage_collection", lambda *args, **kw: "")
    monkeypatch.setattr(
        server,
        "start_usage_exporter",
        lambda config: _OrderedExporter(order).start() if config.can_export else None,
    )
    monkeypatch.delenv("SERVER_MODE", raising=False)
    # Never replace pytest's own SIGTERM handler.
    monkeypatch.setattr(server.signal, "getsignal", lambda signum: signal.SIG_DFL)
    monkeypatch.setattr(
        server.signal,
        "signal",
        lambda signum, handler: handlers.append((signum, handler)) or signal.SIG_DFL,
    )
    return handlers


def test_main_exports_around_serving_when_collection_can_export(monkeypatch):
    """#2282: an agent-only user's usage is pushed without the app ever launching."""
    order = []
    handlers = _patch_main_for_export(monkeypatch, order)

    server.main()

    assert order == ["compact", "prepare", "export-start", "serve", "export-stop"]
    # Installed for serving, deferred while the final push runs, so a repeated
    # SIGTERM cannot raise inside ``stop()`` and drop it, then restored.
    assert handlers == [
        (signal.SIGTERM, server._exit_on_sigterm),
        (signal.SIGTERM, server._defer_sigterm),
        (signal.SIGTERM, signal.SIG_DFL),
    ]


def test_main_exits_without_interpreter_shutdown_after_sigterm(monkeypatch):
    """Interpreter shutdown flushes stdout, which blocks for good on a full pipe."""
    order = []
    handlers = _patch_main_for_export(monkeypatch, order)

    def _terminated(*_args, **_kwargs):
        order.append("serve")
        raise server._Terminated(0)

    monkeypatch.setattr(server, "serve", _terminated)
    monkeypatch.setattr(
        server.os, "_exit", lambda code: order.append(f"os._exit({code})")
    )

    server.main()

    assert order == [
        "compact",
        "prepare",
        "export-start",
        "serve",
        "export-stop",
        "os._exit(0)",
    ]
    assert handlers[-1] == (signal.SIGTERM, signal.SIG_DFL)


def test_main_exits_normally_when_stdin_closes(monkeypatch):
    order = []
    _patch_main_for_export(monkeypatch, order)
    monkeypatch.setattr(
        server.os, "_exit", lambda code: order.append(f"os._exit({code})")
    )

    server.main()

    assert "os._exit(0)" not in order


def test_main_starts_no_exporter_without_an_endpoint(monkeypatch):
    order = []
    handlers = _patch_main_for_export(monkeypatch, order, can_export=False)

    server.main()

    assert order == ["compact", "prepare", "serve"]
    # Behaviour without collection is unchanged: the default SIGTERM stays.
    assert handlers == []


def test_main_prepares_no_collection_under_the_recording_opt_out(monkeypatch):
    order = []
    handlers = _patch_main_for_export(monkeypatch, order, recording=False)

    server.main()

    assert order == ["serve"]
    assert handlers == []


def test_main_stops_the_exporter_when_serving_raises(monkeypatch):
    order = []
    _patch_main_for_export(monkeypatch, order)

    def _broken_serve(*args, **kwargs):
        order.append("serve")
        raise KeyboardInterrupt

    monkeypatch.setattr(server, "serve", _broken_serve)

    with pytest.raises(KeyboardInterrupt):
        server.main()

    assert order[-2:] == ["serve", "export-stop"]


@pytest.mark.parametrize("value", ["true", "1", "Ture", ""])
def test_main_exports_nothing_under_server_mode(monkeypatch, value):
    """Aggregate collection is local-only; an unreadable value counts as hosted.

    That includes an empty one, which the app refuses to start on."""
    order = []
    handlers = _patch_main_for_export(monkeypatch, order)
    monkeypatch.setenv("SERVER_MODE", value)

    server.main()

    assert order == ["compact", "serve"]
    assert handlers == []


@pytest.mark.parametrize("value", ["false", "0", None])
def test_main_exports_when_server_mode_reads_as_local(monkeypatch, value):
    order = []
    _patch_main_for_export(monkeypatch, order)
    if value is None:
        monkeypatch.delenv("SERVER_MODE", raising=False)
    else:
        monkeypatch.setenv("SERVER_MODE", value)

    server.main()

    assert "export-start" in order


def test_main_serves_when_preparing_collection_raises(monkeypatch):
    order = []
    _patch_main_for_export(monkeypatch, order)

    def _no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(server, "prepare_usage_collection_config", _no_home)

    server.main()

    assert order == ["compact", "serve"]


def test_sigterm_handler_raises_a_clean_exit():
    with pytest.raises(server._Terminated) as exit_info:
        server._exit_on_sigterm(signal.SIGTERM, None)

    assert isinstance(exit_info.value, SystemExit)
    assert exit_info.value.code == 0


_INITIALIZE_REQUEST = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": server.PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


def _start_exporting_server(tmp_path):
    """Run the real MCP server opted in to collection, once its start push has landed.

    Returns the process, the file the fake curl appends a line to per call, and the
    collection config. Stdin stays open until the start push lands: closed at once, a
    start push still running when ``stop()`` gives up joining would skip the exit push,
    and how fast it runs depends on the machine.
    """
    home = tmp_path / "home"
    usage_directory = home / ".ttnn-visualizer" / "usage"
    usage_directory.mkdir(parents=True)
    config_path = usage_directory / "collection.json"
    config_path.write_text(
        json.dumps(
            {"enabled": True, "remote_write_endpoint": "http://127.0.0.1:9/v1/metrics"}
        )
    )
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    calls_path = tmp_path / "curl-calls"
    fake_curl = bin_directory / "curl"
    # Answers on stdout as real curl does with ``write-out``: were curl's stdout
    # inherited rather than captured, this would land in the protocol stream.
    fake_curl.write_text(
        f"#!/bin/sh\ncat > /dev/null\necho called >> '{calls_path}'\nprintf 200\n"
    )
    fake_curl.chmod(0o755)
    # Built from scratch, so a developer's own opt-out or config cannot leak in.
    environment = {
        "HOME": str(home),
        # This process's matplotlib cache rather than one under the fresh ``HOME``:
        # importing the server builds the font cache, which on macOS runs
        # ``system_profiler`` for several seconds per test, and counts against the
        # start-push deadline below.
        "MPLCONFIGDIR": matplotlib.get_configdir(),
        "PATH": f"{bin_directory}{os.pathsep}{os.environ.get('PATH', '')}",
        "PYTHONIOENCODING": "utf-8",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "ttnn_visualizer.agent.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    deadline = time.monotonic() + 30
    while not calls_path.exists():
        if process.poll() is not None or time.monotonic() >= deadline:
            process.kill()
            _stdout, stderr = process.communicate()
            pytest.fail(f"the start push never ran: {stderr}")
        time.sleep(0.05)
    return process, calls_path, config_path


def _finish(process, finish):
    """Run ``finish`` against ``process``, killing it if anything goes wrong."""
    try:
        return finish()
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


@pytest.mark.skipif(os.name == "nt", reason="the fake curl is a shell script")
def test_mcp_stdout_is_only_protocol_while_exporting(tmp_path):
    """curl runs beside the protocol stream, so none of its output may reach stdout."""
    process, calls_path, config_path = _start_exporting_server(tmp_path)

    stdout, stderr = _finish(
        process,
        lambda: process.communicate(json.dumps(_INITIALIZE_REQUEST) + "\n", timeout=60),
    )

    assert process.returncode == 0, stderr
    responses = [json.loads(line) for line in stdout.splitlines()]
    assert [response["id"] for response in responses] == [1]
    assert all(response["jsonrpc"] == "2.0" for response in responses)
    # One push at start and one on exit.
    assert calls_path.read_text().splitlines() == ["called", "called"]
    assert "machine_id" in json.loads(config_path.read_text())
    # The collection status is reported, on stderr.
    assert "Aggregate usage collection is ENABLED" in stderr


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM and the fake curl are POSIX")
def test_mcp_pushes_on_exit_after_sigterm(tmp_path):
    """A host that terminates the server rather than closing stdin still gets the
    final push: the signal must interrupt the blocked stdin read and reach the
    ``finally``."""
    process, calls_path, _config_path = _start_exporting_server(tmp_path)

    def _terminate():
        # Stdin stays open, so only the signal can end ``serve()``.
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=30)
        return process.stdout.read(), process.stderr.read()

    stdout, stderr = _finish(process, _terminate)

    assert process.returncode == 0, stderr
    assert stdout == ""
    assert calls_path.read_text().splitlines() == ["called", "called"]


@pytest.mark.skipif(os.name == "nt", reason="SIGTERM and the fake curl are POSIX")
def test_mcp_sigterm_ends_a_server_whose_client_stopped_reading(tmp_path):
    """With stdout's pipe full, a flush at interpreter exit would block for good, and
    a SIGTERM still ignored after the final push could never end it."""
    process, calls_path, _config_path = _start_exporting_server(tmp_path)
    pings = "".join(
        json.dumps({"jsonrpc": "2.0", "id": index, "method": "ping"}) + "\n"
        for index in range(20_000)
    )

    def _send_without_reading():
        try:
            process.stdin.write(pings)
            process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def _terminate():
        sender = threading.Thread(target=_send_without_reading, daemon=True)
        sender.start()
        # Long enough for the replies to fill the pipe nobody reads.
        time.sleep(2)
        process.send_signal(signal.SIGTERM)
        return process.wait(timeout=30)

    assert _finish(process, _terminate) == 0
    assert calls_path.read_text().splitlines() == ["called", "called"]


class TestProjectRow:
    def test_a_row_says_which_roofline_model_ran_and_its_category(self):
        """A blank bound means "never modelled" or "measured, fine"; only bound_analysis tells which."""
        projected = tools.project_row(
            _row(bound="", bound_analysis="none", op_category="Other")
        )

        assert projected["bound"] is None
        assert projected["bound_analysis"] == "none"
        assert projected["op_category"] == "Other"

    # Python's spellings, which `parseFloat` reads as NaN, and JavaScript's, which it
    # reads as infinite: device time is read the one way and other metrics the other.
    @pytest.mark.parametrize(
        "cell", ["nan", "inf", "-inf", "Infinity", "-Infinity", "1e400"]
    )
    def test_a_non_finite_cell_is_null(self, cell):
        assert tools.project_row(_row(device_time=cell))["device_time"] is None

    @pytest.mark.parametrize(
        ("cell", "expected"),
        [("1abc", 1.0), ("1_0", 1.0), ("0", 0.0), ("-2", -2.0), ("\uff11", None)],
    )
    def test_device_time_is_reported_as_parse_float_reads_it(self, cell, expected):
        """The number a share counts, so a row ranked by it never reports another; a
        time that is not positive is still reported, though no share counts it. #2428"""
        assert tools.project_row(_row(device_time=cell))["device_time"] == expected

    @pytest.mark.parametrize(
        "metric", ["device_time", "op_to_op_gap", "total_percent", "flops", "dram"]
    )
    @pytest.mark.parametrize(
        ("cell", "expected"), [("1abc", 1.0), ("1_0", 1.0), ("\uff11", None)]
    )
    def test_a_metric_is_reported_as_parse_float_reads_it(self, metric, cell, expected):
        """As `enrichRowData` reads it, where Python's `float` refuses `1abc`, reads
        `1_0` as 10 and reads a full-width one as 1. #2440"""
        assert tools.project_row(_row(**{metric: cell}), metric)[metric] == expected

    @pytest.mark.parametrize(
        "metric", ["device_time", "op_to_op_gap", "total_percent", "flops", "dram"]
    )
    @pytest.mark.parametrize("cell", ["Infinity", "-Infinity", "1e400"])
    def test_a_metric_parse_float_reads_as_infinite_is_null(self, metric, cell):
        """An infinity would reach the client as invalid JSON. `parseFloat` reads
        Python's `inf` as NaN, so these are the cells that hold the check. #2440"""
        assert tools.project_row(_row(**{metric: cell}), metric)[metric] is None

    @pytest.mark.parametrize("metric", ["flops", "dram"])
    def test_a_blank_flops_or_dram_is_null_and_a_zero_is_zero(self, metric):
        """`row.dram ? parseFloat(row.dram) : null`: only a blank cell is falsy."""
        assert tools.metric_number(_row(**{metric: ""}), metric) is None
        assert tools.metric_number(_row(**{metric: "0"}), metric) == 0.0

    @pytest.mark.parametrize(
        ("cell", "expected"),
        [
            ("1.5", 1.0),
            ("64abc", 64.0),
            ("1_0", 1.0),
            ("\uff11", None),
            ("", None),
            ("1e400", 1.0),
            ("Infinity", None),
            ("inf", None),
        ],
    )
    def test_cores_are_reported_as_parse_int_reads_them(self, cell, expected):
        """`parseInt(row.cores, 10)`, so a fraction is cut, as the app shows it. #2440"""
        assert tools.project_row(_row(cores=cell))["cores"] == expected
        assert tools.project_row(_row(cores=cell), "cores")["cores"] == expected

    def test_a_counter_metric_is_read_as_the_number_the_backend_filled(self):
        """The backend fills counter columns as numbers, which the app takes as they
        come, so there is no text to read another way."""
        assert tools.metric_number(_row(hw_fpu_util=12.5), "hw_fpu_util") == 12.5
        assert tools.metric_number(_row(hw_fpu_util=None), "hw_fpu_util") is None

    def test_every_text_metric_is_read_as_the_app_reads_it(self):
        """A text column added to `SORTABLE_METRICS` without a `row_cells` read would
        fall back to Python's `float` unnoticed; the counter metrics are numbers the
        backend filled. #2440"""
        columns = {
            column
            for metric, column in tools.SORTABLE_METRICS.items()
            if metric not in tools.COUNTER_METRICS
        }

        assert columns <= row_cells.COLUMNS
        assert (
            not {tools.SORTABLE_METRICS[metric] for metric in tools.COUNTER_METRICS}
            & row_cells.COLUMNS
        )

    def test_a_row_without_the_columns_reports_them_as_null(self):
        projected = tools.project_row(_row())

        assert projected["bound_analysis"] is None
        assert projected["op_category"] is None
        assert projected["overlap"] is None

    def test_a_row_reports_the_overlap_tt_perf_report_measured(self):
        """`Overlap [μs]` is blank unless tt-perf-report measured ops overlapping.
        #2240"""
        assert tools.project_row(_row(overlap="12.5"))["overlap"] == 12.5

    def test_a_row_rounds_overlap_to_the_nanosecond_like_its_other_figures(self):
        assert tools.project_row(_row(overlap="4.74396484375"))["overlap"] == 4.744
        assert tools.project_row(_row(overlap=""))["overlap"] is None


class TestCountedOpToOpGap:
    """A gap as a total counts it: tt-perf-report's `visible_gap`, and the app's
    `countedOpToOpGap`, except that a blank is None here. #2655"""

    @pytest.mark.parametrize("gap", ["", None, "abc", "nan"])
    def test_a_blank_or_unreadable_gap_is_none_so_a_diff_can_call_it_unmeasured(
        self, gap
    ):
        assert tools._counted_op_to_op_gap({"op_to_op_gap": gap}) is None

    @pytest.mark.parametrize("gap, counted", [("-3", 0.0), ("0", 0.0), ("2.5", 2.5)])
    def test_a_negative_gap_counts_as_zero_and_a_positive_one_as_itself(
        self, gap, counted
    ):
        assert tools._counted_op_to_op_gap({"op_to_op_gap": gap}) == counted


class TestCountableDeviceTime:
    """Restates `isCountableDeviceTime`'s cases (`tests/durationBuckets.spec.ts`), on
    the cell as `enrichRowData` reads it with `parseFloat`: a share counted any other
    way would disagree with the app's."""

    @pytest.mark.parametrize(
        "device_time",
        [
            "",
            None,
            "0",
            0,
            "-5",
            "nan",
            "inf",
            "-inf",
            "1e400",
            "Infinity",
            True,
            "abc",
            # `parseFloat` stops at the x, so this is 0.
            "0x10",
            # A full-width one, which Python's `float` reads as 1 and `parseFloat` refuses.
            "\uff11",
        ],
    )
    def test_a_blank_unreadable_non_finite_or_non_positive_time_counts_for_nothing(
        self, device_time
    ):
        assert tools.countable_device_time({"device_time": device_time}) is None

    @pytest.mark.parametrize(
        ("device_time", "expected"), [("0.5", 0.5), ("12345", 12345.0), (3, 3.0)]
    )
    def test_a_positive_finite_time_counts(self, device_time, expected):
        assert tools.countable_device_time({"device_time": device_time}) == expected

    @pytest.mark.parametrize(
        ("device_time", "expected"),
        [
            ("1abc", 1.0),
            ("1_0", 1.0),
            ("1e", 1.0),
            (" 2", 2.0),
            ("2.5ms", 2.5),
            ("+2", 2.0),
            (".5x", 0.5),
        ],
    )
    def test_a_cell_counts_as_parse_float_reads_it(self, device_time, expected):
        """Its leading decimal, where Python's `float` refuses the cell or reads
        `1_0` as 10. #2428"""
        assert tools.countable_device_time({"device_time": device_time}) == expected

    def test_a_row_without_the_column_counts_for_nothing(self):
        assert tools.countable_device_time({}) is None


class TestRowSelection:
    """How the tools name rows by id, and rank the costliest."""

    ROWS = [
        {"id": "2", "op_code": "Add", "device_time": "4"},
        {"id": "3", "op_code": "PERF_START", "op_type": "signpost"},
        {"id": "4", "op_code": "Matmul", "device_time": "9"},
        {"id": "5", "op_code": "Untilize", "device_time": "0"},
        {"id": "6", "op_code": "Gelu", "device_time": "6"},
    ]

    def test_ids_name_their_rows_in_the_order_given(self):
        rows = tools.perf_rows(self.ROWS, [6, "2"])

        assert [row["op_code"] for row in rows] == ["Gelu", "Add"]

    def test_ids_are_read_no_further_than_the_last_one_found(self):
        """`core_spread` names one row of a report that can hold 10^5."""

        class _Unread(dict):
            def get(self, key, default=None):
                raise AssertionError("read a row past the last id asked for")

        rows = tools.perf_rows([*self.ROWS, _Unread()], ["4", "2"])

        assert [row["op_code"] for row in rows] == ["Matmul", "Add"]

    @pytest.mark.parametrize(
        ("perf_id", "refusal"),
        [("99", "not an operation_id"), ("3", "is the signpost 'PERF_START'")],
    )
    def test_an_unknown_id_or_a_signpost_is_refused(self, perf_id, refusal):
        with pytest.raises(ValueError, match=refusal):
            tools.perf_rows(self.ROWS, [perf_id])

    def test_the_costliest_rows_are_the_app_countable_ones_by_device_time(self):
        """A zero device time is not countable, as `isCountableDeviceTime` reads it."""
        rows = tools.costliest_rows(self.ROWS)

        assert [row["id"] for row in rows] == ["4", "6", "2"]
        assert [
            row["id"]
            for row in tools.costliest_rows(self.ROWS, lambda row: row["id"] != "4")
        ] == ["6", "2"]

    @pytest.mark.parametrize(
        ("row_id", "position"), [("2", 0), (7, 5), ("x", None), (None, None)]
    )
    def test_a_rows_csv_position_is_its_id_less_the_header(self, row_id, position):
        assert tools.csv_position({"id": row_id}) == position
