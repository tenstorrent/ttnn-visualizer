# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A performance CSV naming no architecture is worked out for its device log's. #2528

Captures made with hardware counters, with sum or dispatch-core profiling, or without
runtime analysis leave `DEVICE ARCH` and `AVAILABLE WORKER CORE COUNT` empty, and CSVs
from tt-metal releases before the column have neither, so tt-perf-report took
Wormhole's peaks and 64 cores for a Blackhole run. Each shape here is a Blackhole demo's
first operations, matmuls among them, so FLOPs %, DRAM %, the bound and the available
cores all differ between the two architectures; the figures it must give are the ones
tt-perf-report gives the same rows when the CSV names the architecture itself.

An answer's `source` is spelled as the app and an agent read it, `device_log` and so
on, rather than taken from the enum: the values on the wire are what these pin.
"""

import contextlib
import csv
import dataclasses
import inspect
import io
import json
import os
import zipfile
from functools import lru_cache
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from unittest import mock

import pytest
from tt_perf_report import perf_report
from ttnn_visualizer import (
    csv_queries,
    hardware_counters,
    perf_report_builder,
    perf_report_cache,
    pipeline_stalls,
)
from ttnn_visualizer.agent import op_signatures, tools
from ttnn_visualizer.agent.handles import CacheVariant, ReportRegistry, load_report
from ttnn_visualizer.csv_queries import (
    DegradedPerformanceReport,
    DeviceLogMeta,
    DeviceLogProfilerQueries,
    OpsPerformanceReportQueries,
    parse_device_meta,
    resolve_signposts,
)
from ttnn_visualizer.csv_rows import open_perf_csv
from ttnn_visualizer.device_architecture import DeviceArchitecture
from ttnn_visualizer.exceptions import (
    DataFormatError,
    PerformanceReportFilesNotFoundException,
    PerformanceSourceChanged,
)
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.models import Instance
from ttnn_visualizer.tests.fixture_settings import CACHE_BYTES
from ttnn_visualizer.tests.hardware_counter_capture import (
    BLACKHOLE_PREAMBLE,
    WORMHOLE_PREAMBLE,
    counter_rows,
    write_device_log,
)
from ttnn_visualizer.tests.mcp_calls import tool_call
from ttnn_visualizer.tests.perf_report_route import REPORT_ENDPOINT, mount_capture
from ttnn_visualizer.tests.smoke_capture import (
    signpost,
    signposted_rows,
    write_ops_perf,
)
from ttnn_visualizer.tests.stall_capture import (
    CB_RESERVE_BACK,
    CB_WAIT_FRONT,
    stall_rows,
)
from ttnn_visualizer.tests.test_agent_tools import _touch_after

DEMO_REPORTS = Path(__file__).resolve().parents[3] / "demo-reports"
# A Blackhole capture whose first operations include six matmuls tt-perf-report
# derives FLOPs, DRAM and a bound for.
MATMUL_DEMO = DEMO_REPORTS / "sentence_bert.zip"
MATMUL_DEMO_ROWS = 20
# A small Blackhole capture with a memory report its CSV links to.
LINKED_DEMO = DEMO_REPORTS / "bge_m3.zip"

ARCH_COLUMN = "DEVICE ARCH"
CORE_BUDGET_COLUMN = "AVAILABLE WORKER CORE COUNT"
DISPATCH_COLUMNS = (
    "DISPATCH TOTAL CQ CMD OP TIME [ns]",
    "DISPATCH GO SEND WAIT TIME [ns]",
)

# The row fields worked out against an architecture's peaks and worker cores.
FIGURES = ("flops_percent", "dram_percent", "bound", "available_cores", "cores")

# Each architecture's device log, and the name tt-metal's default path writes in the
# CSV's own column.
ARCHITECTURES = {
    "blackhole": (BLACKHOLE_PREAMBLE, "blackhole"),
    "wormhole": (WORMHOLE_PREAMBLE, "wormhole_b0"),
}
# The worker cores each gives an op whose CSV row leaves its count empty.
AVAILABLE_CORES = {"blackhole": "110", "wormhole": "64"}

Rows = List[Dict[str, str]]


def _require_archive(archive: Path) -> None:
    # Skipped only on a checkout without the demo reports; where CI runs, a missing one
    # fails, so the #2528 cases cannot pass by not running.
    if archive.is_file():
        return
    if os.environ.get("CI"):
        pytest.fail(f"{archive} is missing; the #2528 cases read it")
    pytest.skip(f"{archive} is not available")


@lru_cache(maxsize=None)
def _archived_rows(archive: Path) -> Tuple[Dict[str, str], ...]:
    _require_archive(archive)
    with zipfile.ZipFile(archive) as opened:
        (name,) = [
            member
            for member in opened.namelist()
            if PurePosixPath(member).name.startswith("ops_perf_results")
        ]
        with opened.open(name) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            return tuple(csv.DictReader(text))


def _matmul_rows() -> Rows:
    rows = _archived_rows(MATMUL_DEMO)[:MATMUL_DEMO_ROWS]
    return [dict(row) for row in rows]


def _left_empty(rows: Rows) -> Rows:
    """What the post-processing these captures fall back to writes."""
    return [{**row, ARCH_COLUMN: "", CORE_BUDGET_COLUMN: ""} for row in rows]


def _without_the_columns(rows: Rows) -> Rows:
    dropped = (ARCH_COLUMN, CORE_BUDGET_COLUMN)
    return [{k: v for k, v in row.items() if k not in dropped} for row in rows]


def _with_cb_waits(rows: Rows) -> Rows:
    return [{**row, CB_WAIT_FRONT: "1500", CB_RESERVE_BACK: "500"} for row in rows]


def _with_dispatch_times(rows: Rows) -> Rows:
    return [{**row, **{column: "2000" for column in DISPATCH_COLUMNS}} for row in rows]


SHAPES: Dict[str, Callable[[Rows], Rows]] = {
    "counters": lambda rows: _left_empty(counter_rows(rows)),
    "sum_profiling": lambda rows: _left_empty(_with_cb_waits(rows)),
    "dispatch_cores": lambda rows: _left_empty(_with_dispatch_times(rows)),
    "no_runtime_analysis": _left_empty,
    "before_the_column": _without_the_columns,
}


def _capture(directory: Path, rows: Rows, preamble: Optional[str] = None) -> Instance:
    write_ops_perf(directory, rows)
    if preamble is not None:
        write_device_log(directory, preamble)
    return Instance(instance_id=directory.name, performance_path=str(directory))


def _named(rows: Rows, name: str) -> Rows:
    return [{**row, ARCH_COLUMN: name} for row in rows]


def _figures(report: Dict) -> List[Dict[str, object]]:
    return [{field: row.get(field) for field in FIGURES} for row in report["report"]]


def _never_in_the_worker(*args, **kwargs):
    raise AssertionError("the worker built a report that builds in a child")


class TestReport:
    @pytest.mark.parametrize("architecture", ARCHITECTURES)
    @pytest.mark.parametrize("shape", SHAPES)
    def test_a_csv_naming_none_is_worked_out_for_the_device_logs(
        self, tmp_path, shape, architecture
    ):
        preamble, csv_name = ARCHITECTURES[architecture]
        rows = SHAPES[shape](_matmul_rows())

        report = OpsPerformanceReportQueries.generate_report(
            _capture(tmp_path / "unnamed", rows, preamble)
        )
        named = OpsPerformanceReportQueries.generate_report(
            _capture(tmp_path / "named", _named(rows, csv_name))
        )

        assert report["architecture"] == {"name": architecture, "source": "device_log"}
        assert named["architecture"] == {
            "name": architecture,
            "source": "performance_csv",
        }
        assert report["report"] == named["report"]
        assert report["stacked_report"] == named["stacked_report"]

    def test_the_two_architectures_work_the_same_rows_out_apart(self, tmp_path):
        """So a report worked out for the wrong one fails the comparison above."""
        rows = SHAPES["counters"](_matmul_rows())
        blackhole, wormhole = (
            _figures(
                OpsPerformanceReportQueries.generate_report(
                    _capture(tmp_path / name, rows, ARCHITECTURES[name][0])
                )
            )
            for name in ("blackhole", "wormhole")
        )

        for field in ("flops_percent", "dram_percent", "bound"):
            assert [row[field] for row in blackhole] != [
                row[field] for row in wormhole
            ], field
        assert {row["available_cores"] for row in blackhole} == {"110"}
        assert {row["available_cores"] for row in wormhole} == {"64"}

    @pytest.mark.parametrize(
        "named, preamble, architecture",
        [
            pytest.param("wormhole_b0", BLACKHOLE_PREAMBLE, "wormhole", id="wormhole"),
            # Card names, which the report gives as tt-perf-report normalises them.
            pytest.param("p100a", WORMHOLE_PREAMBLE, "blackhole_p100", id="p100a"),
            pytest.param("p150b", WORMHOLE_PREAMBLE, "blackhole", id="p150b"),
            pytest.param(
                "blackhole_p150", WORMHOLE_PREAMBLE, "blackhole", id="blackhole_p150"
            ),
        ],
    )
    def test_a_csv_naming_its_architecture_keeps_it_whatever_the_log_names(
        self, tmp_path, named, preamble, architecture
    ):
        rows = _named(_left_empty(_matmul_rows()), named)

        report = OpsPerformanceReportQueries.generate_report(
            _capture(tmp_path / "logged", rows, preamble)
        )
        alone = OpsPerformanceReportQueries.generate_report(
            _capture(tmp_path / "alone", rows)
        )

        assert report["architecture"] == {
            "name": architecture,
            "source": "performance_csv",
        }
        assert report["report"] == alone["report"]

    def test_a_csv_naming_its_cores_but_no_architecture_is_worked_out_for_the_logs(
        self, tmp_path
    ):
        """tt-perf-report reads the CSV's own core counts for the architecture it is
        given, as it does for one the CSV names."""
        rows = [{**row, ARCH_COLUMN: ""} for row in _matmul_rows()]

        report = OpsPerformanceReportQueries.generate_report(
            _capture(tmp_path / "unnamed", rows, BLACKHOLE_PREAMBLE)
        )
        named = OpsPerformanceReportQueries.generate_report(
            _capture(tmp_path / "named", _named(rows, "blackhole"))
        )

        assert {row[CORE_BUDGET_COLUMN] for row in rows} == {"110"}
        assert report["architecture"] == {"name": "blackhole", "source": "device_log"}
        assert report["report"] == named["report"]
        assert report["stacked_report"] == named["stacked_report"]

    def test_the_csvs_first_architecture_in_file_order_is_the_one_it_names(
        self, tmp_path
    ):
        """As tt-perf-report picks one: past the empty rows, and before it sorts the
        rows by host time, which here puts a row naming another first."""
        rows = _left_empty(_matmul_rows())
        rows[3][ARCH_COLUMN] = "blackhole"
        rows[10][ARCH_COLUMN] = "wormhole_b0"
        rows[10]["HOST START TS"] = str(int(rows[0]["HOST START TS"]) - 1)

        report = OpsPerformanceReportQueries.generate_report(
            _capture(tmp_path / "partly", rows, WORMHOLE_PREAMBLE)
        )
        named = OpsPerformanceReportQueries.generate_report(
            _capture(tmp_path / "named", _named(rows, "blackhole"))
        )

        assert report["architecture"] == {
            "name": "blackhole",
            "source": "performance_csv",
        }
        assert {row["available_cores"] for row in report["report"]} == {"110"}
        assert _figures(report) == _figures(named)

    def test_a_device_log_that_cannot_be_read_leaves_the_default(
        self, tmp_path, monkeypatch
    ):
        instance = _capture(
            tmp_path / "capture", _left_empty(_matmul_rows()), BLACKHOLE_PREAMBLE
        )

        def _unreadable(performance_path):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(
            DeviceLogProfilerQueries, "read_device_meta_in", _unreadable
        )
        report = OpsPerformanceReportQueries.generate_report(instance)

        assert report["architecture"] == {
            "name": "wormhole",
            "source": "tt_perf_report_default",
        }
        assert {row["available_cores"] for row in report["report"]} == {"64"}

    def test_a_degraded_report_names_its_architecture_too(self, tmp_path, monkeypatch):
        instance = _capture(
            tmp_path / "capture", _left_empty(_matmul_rows()), BLACKHOLE_PREAMBLE
        )

        def _failed_read(*args, **kwargs):
            raise RuntimeError("raw read failed")

        monkeypatch.setattr(
            OpsPerformanceReportQueries, "read_raw_cells", staticmethod(_failed_read)
        )
        with pytest.raises(DegradedPerformanceReport) as degraded:
            OpsPerformanceReportQueries.generate_report_strict(instance)

        assert degraded.value.report["architecture"] == {
            "name": "blackhole",
            "source": "device_log",
        }

    def test_a_report_built_in_a_child_is_worked_out_for_the_device_logs(
        self, tmp_path, monkeypatch
    ):
        """The child is handed the device log's architecture in its options."""
        monkeypatch.setattr(perf_report_builder, "MAX_INLINE_REPORT_CSV_BYTES", 0)
        monkeypatch.setattr(csv_queries, "build_report_json", _never_in_the_worker)
        instance = _capture(
            tmp_path / "capture", _left_empty(_matmul_rows()), BLACKHOLE_PREAMBLE
        )
        cache_directory = tmp_path / "cache"

        def _frame():
            return OpsPerformanceReportQueries.generate_report_frame(
                instance, cache_directory, max_bytes=CACHE_BYTES
            )

        report = json.loads(
            perf_report_cache.decoded_report(_frame(), cache_directory, _frame)[1]
        )

        assert report["architecture"] == {"name": "blackhole", "source": "device_log"}
        assert {row["available_cores"] for row in report["report"]} == {"110"}

    @pytest.mark.parametrize(
        "preamble",
        [
            pytest.param(None, id="no-device-log"),
            pytest.param("CHIP_FREQ[MHz]: 1000", id="no-arch-field"),
            # Quasar's figures are #2502's: tt-perf-report has none, so nothing changes.
            pytest.param("ARCH: quasar, CHIP_FREQ[MHz]: 1000", id="quasar"),
        ],
    )
    def test_without_an_architecture_tt_perf_report_knows_its_default_is_named(
        self, tmp_path, preamble
    ):
        rows = _left_empty(_matmul_rows())

        report = OpsPerformanceReportQueries.generate_report(
            _capture(tmp_path / "unnamed", rows, preamble)
        )

        assert report["architecture"] == {
            "name": "wormhole",
            "source": "tt_perf_report_default",
        }
        assert {row["available_cores"] for row in report["report"]} == {"64"}

    def test_a_csv_naming_an_architecture_tt_perf_report_has_no_spec_for_is_refused(
        self, tmp_path
    ):
        """As data, which the route answers 422, whatever the log names: tt-perf-report
        refuses the name before `_report_architecture` would, with a bare ValueError."""
        rows = _named(_left_empty(_matmul_rows()), "quasar")

        with pytest.raises(DataFormatError, match="Unknown architecture: quasar"):
            OpsPerformanceReportQueries.generate_report(
                _capture(tmp_path / "capture", rows, BLACKHOLE_PREAMBLE)
            )


def _route_report(client, instance_id: str, **query: str):
    return client.get(
        REPORT_ENDPOINT, query_string={"instanceId": instance_id, **query}
    )


class TestRoute:
    def test_a_report_built_for_one_architecture_is_not_served_for_another(
        self, app, client, tmp_path
    ):
        """The CSV is the same file throughout: only its device log names another."""
        directory = tmp_path / "capture"
        instance_id = mount_capture(
            app, directory, _left_empty(_matmul_rows()), "pytest-architecture"
        )
        write_device_log(directory, WORMHOLE_PREAMBLE)
        before = _route_report(client, instance_id)
        write_device_log(directory, BLACKHOLE_PREAMBLE)

        after = _route_report(client, instance_id)
        revalidated = client.get(
            REPORT_ENDPOINT,
            query_string={"instanceId": instance_id},
            headers={"If-None-Match": before.headers["ETag"]},
        )

        assert before.get_json()["architecture"]["name"] == "wormhole"
        assert after.get_json()["architecture"]["name"] == "blackhole"
        assert {row["available_cores"] for row in after.get_json()["report"]} == {"110"}
        assert after.headers["ETag"] != before.headers["ETag"]
        assert revalidated.status_code == 200

    def test_a_request_reads_the_device_log_once(self, app, client, tmp_path):
        """For the key a cached copy is checked against and the build alike, on the
        304 path too."""
        directory = tmp_path / "capture"
        instance_id = mount_capture(
            app, directory, _left_empty(_matmul_rows()), "pytest-one-read"
        )
        write_device_log(directory, BLACKHOLE_PREAMBLE)

        with (
            mock.patch.object(
                DeviceLogProfilerQueries,
                "perf_report_architecture",
                wraps=DeviceLogProfilerQueries.perf_report_architecture,
            ) as helper,
            mock.patch.object(
                DeviceLogProfilerQueries,
                "read_device_meta_in",
                wraps=DeviceLogProfilerQueries.read_device_meta_in,
            ) as reader,
        ):
            built = _route_report(client, instance_id)
            built_reads = (helper.call_count, reader.call_count)
            helper.reset_mock()
            reader.reset_mock()
            revalidated = client.get(
                REPORT_ENDPOINT,
                query_string={"instanceId": instance_id},
                headers={"If-None-Match": built.headers["ETag"]},
            )

        assert built.get_json()["architecture"]["name"] == "blackhole"
        assert built_reads == (1, 1)
        assert revalidated.status_code == 304
        assert (helper.call_count, reader.call_count) == (1, 1)

    @pytest.mark.parametrize(
        "shape, preamble, logged",
        [
            pytest.param(_left_empty, BLACKHOLE_PREAMBLE, "blackhole", id="blank"),
            pytest.param(_left_empty, None, None, id="no-device-log"),
            pytest.param(
                lambda rows: _named(_left_empty(rows), "wormhole_b0"),
                BLACKHOLE_PREAMBLE,
                "blackhole",
                id="csv-naming-wormhole",
            ),
        ],
    )
    def test_the_prebuild_stores_the_view_the_route_asks_for(
        self, app, client, tmp_path, monkeypatch, shape, preamble, logged
    ):
        directory = tmp_path / "capture"
        instance_id = mount_capture(
            app, directory, shape(_matmul_rows()), "pytest-prebuild"
        )
        if preamble is not None:
            write_device_log(directory, preamble)
        prebuilt = []

        def _record(source, options, cache_directory, key, build, max_bytes):
            prebuilt.append((options, key))
            return False

        monkeypatch.setattr("ttnn_visualizer.csv_queries.start_prebuild", _record)
        OpsPerformanceReportQueries.prebuild_linked_view(
            str(directory), tmp_path / "cache", CACHE_BYTES
        )
        # The view the SPA asks for first, which is the one the prebuild builds.
        response = _route_report(client, instance_id, group_by="operation")

        ((options, key),) = prebuilt
        assert options.log_architecture == logged
        assert response.headers["ETag"] == f'W/"{key}"'


def _unpacked(archive: Path, destination: Path) -> Tuple[Path, Path]:
    """A demo's memory report and performance folders."""
    _require_archive(archive)
    with zipfile.ZipFile(archive) as opened:
        opened.extractall(destination)
    (memory,) = (destination / "local" / "profiler-reports").iterdir()
    (performance,) = (destination / "local" / "performance-reports").iterdir()
    return memory, performance


def _linked_capture(destination: Path) -> Tuple[Path, Path]:
    """The linked demo, with its CSV's architecture columns left empty."""
    memory, performance = _unpacked(LINKED_DEMO, destination)
    (csv_path,) = performance.glob("ops_perf_results*.csv")
    with csv_path.open(newline="") as source:
        rows = list(csv.DictReader(source))
    csv_path.unlink()
    write_ops_perf(performance, _left_empty(rows))
    return memory, performance


def _answer(result: Dict) -> Dict:
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def _agent_loaded(registry: ReportRegistry, directory: Path) -> str:
    """A handle loaded as an agent loads one, whose signposts read pins its CSV."""
    loaded, _ = tool_call(registry, "load_report", {"performance_path": str(directory)})
    return _answer(loaded)["handle"]


# The device log a handle's capture is pinned with, if any, the architecture an answer
# must name for it, and the first line the log reads as while the report is built.
PINS = {
    "log-naming-none": (
        None,
        {"name": "wormhole", "source": "tt_perf_report_default"},
        BLACKHOLE_PREAMBLE,
    ),
    "log-naming-blackhole": (
        BLACKHOLE_PREAMBLE,
        {"name": "blackhole", "source": "device_log"},
        WORMHOLE_PREAMBLE,
    ),
}


@contextlib.contextmanager
def _log_rewritten_during_the_build(rewritten: str) -> Iterator[List[Optional[str]]]:
    """The device log's first line reads as `rewritten` while
    `_generate_canonical_report` runs; yields the folders it is read in meanwhile."""
    generate = tools._generate_canonical_report
    read = DeviceLogProfilerQueries.read_device_meta_in
    building = False
    reads: List[Optional[str]] = []

    def _read(performance_path: Optional[str]) -> Optional[DeviceLogMeta]:
        if not building:
            return read(performance_path)
        reads.append(performance_path)
        return parse_device_meta(rewritten)

    def _build(
        instance: Instance, *, source: Optional[FileSource] = None, **overrides: object
    ) -> Dict:
        nonlocal building
        building = True
        try:
            return generate(instance, source=source, **overrides)
        finally:
            building = False

    with (
        mock.patch.object(
            DeviceLogProfilerQueries, "read_device_meta_in", side_effect=_read
        ),
        mock.patch.object(tools, "_generate_canonical_report", side_effect=_build),
    ):
        yield reads


@contextlib.contextmanager
def _around_the_check(
    before: Callable[[], object] = lambda: None,
    after: Callable[[], object] = lambda: None,
) -> Iterator[List[Tuple[bool, bool]]]:
    """`before` and `after` run either side of each capture check. Yields the checks as
    they ran: whether each was given its caller's first line, and whether it refused."""
    check = tools._require_same_source
    ran: List[Tuple[bool, bool]] = []

    def _checked(*args: Any, **kwargs: Any) -> object:
        bound = inspect.signature(check).bind(*args, **kwargs).arguments
        given = bound.get("timed") is not None
        before()
        try:
            pinned = check(*args, **kwargs)
        except ValueError:
            ran.append((given, True))
            raise
        ran.append((given, False))
        after()
        return pinned

    with mock.patch.object(tools, "_require_same_source", side_effect=_checked):
        yield ran


class TestAgentTools:
    @pytest.mark.parametrize("architecture", ARCHITECTURES)
    @pytest.mark.parametrize("shape", SHAPES)
    def test_the_tools_read_the_apps_figures(
        self, app, client, tmp_path, shape, architecture
    ):
        directory = tmp_path / "capture"
        instance_id = mount_capture(
            app, directory, SHAPES[shape](_matmul_rows()), f"pytest-{shape}"
        )
        write_device_log(directory, ARCHITECTURES[architecture][0])
        shown = _route_report(client, instance_id).get_json()["report"]
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]

        read = {
            row["id"]: row for row in tools.canonical_report(registry, handle)["report"]
        }
        top_ops = _answer(
            tool_call(registry, "top_ops", {"handle": handle, "limit": 100})[0]
        )

        assert {row["available_cores"] for row in shown} == {
            AVAILABLE_CORES[architecture]
        }
        for row in shown:
            assert {field: read[row["id"]][field] for field in FIGURES} == {
                field: row[field] for field in FIGURES
            }
        bound_by_id = {row["id"]: row["bound"] or None for row in shown}
        for op in top_ops["ops"]:
            if op["id"] in bound_by_id:
                assert op["bound"] == bound_by_id[op["id"]]
        assert top_ops["tt_perf_report_architecture"] == {
            "name": architecture,
            "source": "device_log",
        }

    @pytest.mark.parametrize(
        "tool, arguments",
        [
            ("top_ops", {}),
            ("core_spread", {"limit": 5}),
            ("operation_detail", {"operation_id": 1, "include": ["cores"]}),
        ],
    )
    def test_each_answer_with_report_rows_names_their_architecture(
        self, tmp_path, tool, arguments
    ):
        memory, performance = _linked_capture(tmp_path)
        registry = ReportRegistry()
        handle = load_report(
            registry,
            memory_report_path=str(memory),
            performance_path=str(performance),
        )["handle"]

        answer = _answer(tool_call(registry, tool, {"handle": handle, **arguments})[0])

        assert answer["tt_perf_report_architecture"] == {
            "name": "blackhole",
            "source": "device_log",
        }
        rows = answer.get("ops") or answer.get("perf_rows")
        assert rows
        if tool == "operation_detail":
            assert {row["available_cores"] for row in rows} == {110}

    def test_a_device_log_naming_another_architecture_is_another_capture(
        self, tmp_path
    ):
        """A handle loaded after it reads it, not the snapshot of the CSV it shares;
        one loaded before it is told to load the report again."""
        directory = tmp_path / "capture"
        write_ops_perf(directory, _left_empty(_matmul_rows()))
        registry = ReportRegistry()
        before = load_report(registry, performance_path=str(directory))["handle"]
        unlogged = _answer(tool_call(registry, "top_ops", {"handle": before})[0])
        write_device_log(directory, BLACKHOLE_PREAMBLE)
        after = load_report(registry, performance_path=str(directory))["handle"]

        logged = _answer(tool_call(registry, "top_ops", {"handle": after})[0])
        refused, _ = tool_call(registry, "core_spread", {"handle": before})

        assert unlogged["tt_perf_report_architecture"] == {
            "name": "wormhole",
            "source": "tt_perf_report_default",
        }
        assert logged["tt_perf_report_architecture"] == {
            "name": "blackhole",
            "source": "device_log",
        }
        assert refused["isError"] is True
        assert "load_report again" in refused["content"][0]["text"]

    def test_core_spread_reads_the_device_logs_first_line_once(self, tmp_path):
        """For its clock, its capture check and its index's architecture alike: on a
        network-mounted folder each read is a round trip. A first call also reads it
        to pin the capture and in the report build's own check, three in all."""
        _, performance = _linked_capture(tmp_path)
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(performance))["handle"]
        arguments = {"handle": handle, "limit": 5}

        reads = []
        for _ in range(2):
            with mock.patch.object(
                DeviceLogProfilerQueries,
                "read_device_meta_in",
                wraps=DeviceLogProfilerQueries.read_device_meta_in,
            ) as reader:
                answer = _answer(tool_call(registry, "core_spread", arguments)[0])
            assert answer["arch"] == "blackhole"
            reads.append(reader.call_count)

        assert reads == [3, 1]

    @pytest.mark.parametrize(
        "load, checks",
        [
            # Its own check pins the capture as it finds it then, the rewritten log,
            # and refuses the line it was given.
            pytest.param(
                lambda registry, directory: load_report(
                    registry, performance_path=str(directory)
                )["handle"],
                [(True, True)],
                id="pinned-by-the-check",
            ),
            # Its own check passes the line it was given, read before the rewrite; the
            # report is not built yet, and its build's check refuses the log it reads.
            pytest.param(
                _agent_loaded, [(True, False), (False, True)], id="pinned-at-load"
            ),
        ],
    )
    def test_core_spread_refuses_a_log_rewritten_after_it_read_the_clock(
        self, tmp_path, load, checks
    ):
        """It answers with the clock and architecture of the line it read first, so
        that line must be the capture's. `checks` are the capture checks as they ran:
        given that line or not, and refused or not."""
        _, performance = _linked_capture(tmp_path)
        registry = ReportRegistry()
        handle = load(registry, performance)
        log = performance / DeviceLogProfilerQueries.DEVICE_LOG_FILE
        _, zones = log.read_text().split("\n", 1)

        with _around_the_check(
            before=lambda: log.write_text(f"{WORMHOLE_PREAMBLE}\n{zones}")
        ) as ran:
            refused, _ = tool_call(registry, "core_spread", {"handle": handle})

        assert refused["isError"] is True
        assert "load_report again" in refused["content"][0]["text"]
        assert ran == checks

    def test_a_csv_naming_its_architecture_is_refused_on_a_log_naming_another(
        self, tmp_path
    ):
        """As `_require_same_source` says, though its figures would not change: the pin
        never reads the CSV."""
        directory = tmp_path / "capture"
        write_ops_perf(directory, _matmul_rows())
        write_device_log(directory, WORMHOLE_PREAMBLE)
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]
        read = _answer(tool_call(registry, "top_ops", {"handle": handle})[0])
        write_device_log(directory, BLACKHOLE_PREAMBLE)

        refused, _ = tool_call(registry, "core_spread", {"handle": handle})

        assert read["tt_perf_report_architecture"] == {
            "name": "blackhole",
            "source": "performance_csv",
        }
        assert refused["isError"] is True
        assert "load_report again" in refused["content"][0]["text"]

    @pytest.mark.parametrize(
        "first_read",
        [
            pytest.param(
                lambda registry, handle, other: tools.top_ops(registry, handle),
                id="top_ops",
            ),
            # Its facts and totals kept, a later diff would read it from them alone.
            pytest.param(tools.diff_reports, id="diff_reports"),
        ],
    )
    def test_one_csv_is_one_capture_to_diff_whatever_its_log_named(
        self, tmp_path, first_read
    ):
        """A diff compares nothing an architecture changes, so a handle read before the
        device log was written and one loaded after it give one capture twice."""
        directory = tmp_path / "capture"
        rows = _left_empty(_matmul_rows())
        write_ops_perf(directory, rows)
        write_ops_perf(tmp_path / "other", rows)
        registry = ReportRegistry()
        unlogged = load_report(registry, performance_path=str(directory))["handle"]
        other = load_report(registry, performance_path=str(tmp_path / "other"))[
            "handle"
        ]
        first_read(registry, unlogged, other)
        write_device_log(directory, BLACKHOLE_PREAMBLE)
        logged = load_report(registry, performance_path=str(directory))["handle"]

        with pytest.raises(
            ValueError, match=f"{unlogged!r} and {logged!r} are the same capture"
        ):
            tools.diff_reports(registry, unlogged, logged)

    @pytest.mark.parametrize("pin", PINS)
    def test_a_miss_is_built_for_the_architecture_its_check_compared(
        self, tmp_path, pin
    ):
        """The build reads no log: one rewritten after the check still gives the
        snapshot the architecture its share key names, even none."""
        preamble, named, rewritten = PINS[pin]
        directory = tmp_path / "capture"
        _capture(directory, _left_empty(_matmul_rows()), preamble)
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]

        with _log_rewritten_during_the_build(rewritten) as reads:
            answer = tools.top_ops(registry, handle)

        assert answer["tt_perf_report_architecture"] == named
        assert reads == []

    @pytest.mark.parametrize("pin", PINS)
    def test_a_range_is_built_for_the_architecture_its_check_compared(
        self, tmp_path, pin
    ):
        """As the whole report is: the build takes the range and the pinned
        architecture together, and reads no log."""
        preamble, named, rewritten = PINS[pin]
        directory = tmp_path / "capture"
        rows = _left_empty(_matmul_rows())
        rows.insert(3, signpost("start", rows[3]))
        rows.insert(15, signpost("end", rows[15]))
        _capture(directory, rows, preamble)
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]

        with _log_rewritten_during_the_build(rewritten) as reads:
            answer = tools.top_ops(
                registry,
                handle,
                start_signpost="start",
                end_signpost="end",
                include=["cores"],
            )

        assert answer["projection"]["signpost_range_ignored"] is False
        assert answer["op_count"] < len(rows)
        assert answer["tt_perf_report_architecture"] == named
        assert answer["ops"]
        assert {op["available_cores"] for op in answer["ops"]} == {
            int(AVAILABLE_CORES[named["name"]])
        }
        assert reads == []

    def test_a_miss_is_built_from_the_csv_its_check_compared(self, tmp_path):
        """One rewritten after the check is refused as the check refuses one, and
        nothing is kept under the share key of the capture it replaced: a handle
        that pinned that capture too is refused, not answered from it."""
        directory = tmp_path / "capture"
        write_ops_perf(directory, _left_empty(_matmul_rows()))
        registry = ReportRegistry()
        first, second = (_agent_loaded(registry, directory) for _ in range(2))
        replaced = tools._pin_source(registry, first)

        with _around_the_check(
            after=lambda: write_ops_perf(directory, _left_empty(_matmul_rows())[:5])
        ):
            refused, _ = tool_call(registry, "top_ops", {"handle": first})
        shared, _ = tool_call(registry, "top_ops", {"handle": second})

        assert (replaced, CacheVariant.CANONICAL_REPORT) not in registry._reports
        for answer in (refused, shared):
            assert answer["isError"] is True
            assert "load_report again" in answer["content"][0]["text"]

    def test_signposts_refuses_a_csv_rewritten_after_the_check(self, tmp_path):
        """A rewrite between check and read in `_signposts` is refused and
        uncached: a later call still refuses, and no stale snapshot sits under
        the replaced capture's share key. #2785"""
        directory = tmp_path / "capture"
        write_ops_perf(directory, _left_empty(_matmul_rows()))
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]
        replaced = tools._pin_source(registry, handle)

        with _around_the_check(
            after=lambda: write_ops_perf(directory, _left_empty(_matmul_rows())[:5])
        ):
            with pytest.raises(ValueError, match="load_report again"):
                tools._signposts(registry, handle)

        assert (replaced, CacheVariant.SIGNPOSTS) not in registry._reports
        with pytest.raises(ValueError, match="load_report again"):
            tools._signposts(registry, handle)

    def test_op_signatures_refuses_a_csv_rewritten_after_the_check(self, tmp_path):
        """Same for `_op_signatures`: a rewrite between its check and its read is
        refused and uncached. #2785"""
        directory = tmp_path / "capture"
        write_ops_perf(directory, _left_empty(_matmul_rows()))
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]
        replaced = tools._pin_source(registry, handle)

        with _around_the_check(
            after=lambda: write_ops_perf(directory, _left_empty(_matmul_rows())[:5])
        ):
            with pytest.raises(ValueError, match="load_report again"):
                tools._op_signatures(registry, handle)

        assert (replaced, CacheVariant.OP_SIGNATURES) not in registry._reports
        with pytest.raises(ValueError, match="load_report again"):
            tools._op_signatures(registry, handle)

    def test_counter_table_refuses_a_csv_rewritten_after_the_check(self, tmp_path):
        """Same for `counter_table`: a rewrite between its check and its read is
        refused and uncached. #2785"""
        directory = tmp_path / "capture"
        write_ops_perf(directory, _left_empty(counter_rows(_matmul_rows())))
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]
        replaced = tools._pin_source(registry, handle)

        with _around_the_check(
            after=lambda: write_ops_perf(
                directory, _left_empty(counter_rows(_matmul_rows()))[:5]
            )
        ):
            with pytest.raises(ValueError, match="load_report again"):
                tools.counter_table(registry, handle)

        assert (replaced, CacheVariant.HARDWARE_COUNTERS) not in registry._reports
        with pytest.raises(ValueError, match="load_report again"):
            tools.counter_table(registry, handle)

    def test_sum_profiled_refuses_a_csv_rewritten_after_the_check(self, tmp_path):
        """Same for `sum_profiled`: a rewrite between its check and its read is
        refused and uncached. #2785"""
        directory = tmp_path / "capture"
        write_ops_perf(directory, _left_empty(_with_cb_waits(_matmul_rows())))
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]
        replaced = tools._pin_source(registry, handle)

        with _around_the_check(
            after=lambda: write_ops_perf(
                directory, _left_empty(_with_cb_waits(_matmul_rows()))[:5]
            )
        ):
            with pytest.raises(ValueError, match="load_report again"):
                tools.sum_profiled(registry, handle)

        assert (replaced, CacheVariant.SUM_PROFILING) not in registry._reports
        with pytest.raises(ValueError, match="load_report again"):
            tools.sum_profiled(registry, handle)

    def test_sum_profiled_reports_missing_csv_deleted_after_the_check(self, tmp_path):
        """Deleting the pinned CSV between check and read raises the same
        not-found error as the other per-capture readers. #2785"""
        directory = tmp_path / "capture"
        csv_path = write_ops_perf(
            directory, _left_empty(_with_cb_waits(_matmul_rows()))
        )
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]
        tools._pin_source(registry, handle)

        with _around_the_check(after=csv_path.unlink):
            with pytest.raises(PerformanceReportFilesNotFoundException):
                tools.sum_profiled(registry, handle)

    def test_per_capture_readers_ignore_a_newer_sibling_csv_after_the_check(
        self, tmp_path
    ):
        """A newer `ops_perf_results` file dropped between check and read is
        ignored: every per-capture reader opens the pinned CSV and returns its
        answer rather than the sibling's. #2785"""
        pinned_rows = _left_empty(_with_cb_waits(counter_rows(_matmul_rows())))
        pinned_rows.insert(2, signpost("pinned_sp", pinned_rows[2]))
        sibling_rows = _left_empty(_matmul_rows())[:5]
        sibling_rows.insert(1, signpost("sibling_sp", sibling_rows[1]))

        def _write_sibling(directory: Path, pinned: Path) -> Path:
            sibling = directory / "ops_perf_results_2026_01_01.csv"
            with sibling.open("w", encoding="utf-8", newline="") as out:
                writer = csv.DictWriter(out, fieldnames=list(sibling_rows[0].keys()))
                writer.writeheader()
                writer.writerows(sibling_rows)
            _touch_after(pinned, sibling)
            return sibling

        checks = [
            (
                "signposts",
                lambda r, h: tools._signposts(r, h),
                lambda res: "pinned_sp" in res.positions_by_name
                and "sibling_sp" not in res.positions_by_name,
            ),
            (
                "op_signatures",
                lambda r, h: tools._op_signatures(r, h),
                lambda res: len(res.by_position) == len(pinned_rows),
            ),
            (
                "counter_table",
                lambda r, h: tools.counter_table(r, h),
                lambda res: res.header.has_counters
                and res.row_count == len(pinned_rows),
            ),
            (
                "sum_profiled",
                lambda r, h: tools.sum_profiled(r, h),
                lambda res: res is True,
            ),
        ]
        for name, call, matches_pinned in checks:
            directory = tmp_path / name
            pinned = write_ops_perf(directory, pinned_rows)
            registry = ReportRegistry()
            handle = load_report(registry, performance_path=str(directory))["handle"]
            tools._pin_source(registry, handle)
            created: List[Path] = []

            with _around_the_check(
                after=lambda d=directory, p=pinned, out=created: out.append(
                    _write_sibling(d, p)
                )
            ):
                result = call(registry, handle)

            assert created and csv_queries.newest_ops_perf_file(directory) == created[0]
            assert matches_pinned(result), name

    @pytest.mark.parametrize("torn", [False, True], ids=["parsed", "torn"])
    @pytest.mark.parametrize(
        ("reader", "variant", "target", "attr"),
        [
            pytest.param(
                tools._signposts,
                CacheVariant.SIGNPOSTS,
                tools,
                "read_signposts",
                id="signposts",
            ),
            pytest.param(
                tools._op_signatures,
                CacheVariant.OP_SIGNATURES,
                op_signatures,
                "read_signatures",
                id="op_signatures",
            ),
            pytest.param(
                tools.counter_table,
                CacheVariant.HARDWARE_COUNTERS,
                hardware_counters,
                "read_table",
                id="counter_table",
            ),
            pytest.param(
                tools.sum_profiled,
                CacheVariant.SUM_PROFILING,
                pipeline_stalls,
                "capture_has_cb_waits",
                id="sum_profiled",
            ),
        ],
    )
    def test_per_capture_readers_refuse_a_csv_rewritten_during_the_read(
        self, tmp_path, reader, variant, target, attr, torn
    ):
        """A rewrite in place while a per-capture reader parses the CSV is
        refused and uncached -- both when the parse finishes and when a torn
        row first raises `DataFormatError`. #2785"""
        csv_queries.clear_csv_read_caches()
        directory = tmp_path / "capture"
        rows = _left_empty(_with_cb_waits(counter_rows(_matmul_rows())))
        write_ops_perf(directory, rows)
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]
        replaced = tools._pin_source(registry, handle)
        original = getattr(target, attr)

        def _rewrite_mid_read(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            write_ops_perf(directory, rows[:5])
            if torn:
                raise DataFormatError("torn row during mid-read rewrite")
            return result

        with mock.patch.object(target, attr, side_effect=_rewrite_mid_read):
            with pytest.raises(ValueError, match="load_report again"):
                reader(registry, handle)

        assert (replaced, variant) not in registry._reports
        if variant is CacheVariant.SUM_PROFILING:
            assert csv_queries._sum_profiled.cache_info().currsize == 0
        with pytest.raises(ValueError, match="load_report again"):
            reader(registry, handle)

    def test_a_csv_changing_as_an_unpinned_build_reads_it_is_refused_as_such(
        self, tmp_path
    ):
        """With no CSV when the check ran there is no first read for it to name."""
        directory = tmp_path / "capture"
        directory.mkdir()
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]

        with mock.patch.object(
            OpsPerformanceReportQueries,
            "generate_report_strict",
            side_effect=PerformanceSourceChanged(subject="ops_perf_results.csv"),
        ):
            refused, _ = tool_call(registry, "top_ops", {"handle": handle})

        text = refused["content"][0]["text"]
        assert refused["isError"] is True
        assert "changed while it was read" in text
        assert "first read" not in text
        assert "load_report again" in text

    def test_a_csv_changing_as_an_unpinned_per_capture_read_runs_is_refused_as_such(
        self, tmp_path
    ):
        """An unpinned `_per_capture` read whose CSV changes mid-read reports
        'changed while it was read', matching `canonical_report`."""
        directory = tmp_path / "capture"
        directory.mkdir()
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]
        rows = _left_empty(_matmul_rows())
        has_cb_waits = pipeline_stalls.capture_has_cb_waits

        def rewrite_during_scan(csv_file):
            found = has_cb_waits(csv_file)
            write_ops_perf(directory, rows[:5])
            return found

        with (
            _around_the_check(after=lambda: write_ops_perf(directory, rows)),
            mock.patch.object(
                pipeline_stalls,
                "capture_has_cb_waits",
                side_effect=rewrite_during_scan,
            ),
        ):
            with pytest.raises(ValueError) as exc_info:
                tools.sum_profiled(registry, handle)

        message = str(exc_info.value)
        assert "changed while it was read" in message
        assert "first read" not in message
        assert "load_report again" in message

    @pytest.mark.parametrize("pin", PINS)
    def test_the_build_reads_no_log_for_a_csv_the_check_pinned(self, tmp_path, pin):
        """A handle loaded before its CSV was written has no pin to look up: the check
        pins the CSV that has appeared since, and the build takes that pin."""
        preamble, named, rewritten = PINS[pin]
        directory = tmp_path / "capture"
        directory.mkdir()
        if preamble is not None:
            write_device_log(directory, preamble)
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]

        with (
            _around_the_check(
                before=lambda: write_ops_perf(directory, _left_empty(_matmul_rows()))
            ),
            _log_rewritten_during_the_build(rewritten) as reads,
        ):
            report = tools.canonical_report(registry, handle)

        assert report["architecture"] == named
        assert reads == []

    @pytest.mark.parametrize(
        "named, rows_architecture",
        [
            pytest.param(
                None,
                {"name": "blackhole", "source": "device_log"},
                id="csv-naming-none",
            ),
            # The one capture whose two differ: the rows are the CSV's, the counters
            # the log's.
            pytest.param(
                "wormhole_b0",
                {"name": "wormhole", "source": "performance_csv"},
                id="csv-naming-wormhole",
            ),
        ],
    )
    @pytest.mark.parametrize(
        "tool, rows",
        [("hw_utilisation", counter_rows), ("stall_breakdown", stall_rows)],
    )
    def test_each_counter_answer_names_their_architecture(
        self, tmp_path, tool, rows, named, rows_architecture
    ):
        """Each capture's device log names Blackhole."""
        written = rows()
        directory = tmp_path / "capture"
        _capture(
            directory,
            written if named is None else _named(written, named),
            BLACKHOLE_PREAMBLE,
        )
        registry = ReportRegistry()
        handle = load_report(registry, performance_path=str(directory))["handle"]

        answer = _answer(tool_call(registry, tool, {"handle": handle})[0])

        assert answer["tt_perf_report_architecture"] == rows_architecture
        assert answer["architecture"] == "blackhole"


def test_every_view_of_one_capture_is_worked_out_alike(tmp_path):
    """Every view of one capture is, the agent's detail columns included."""
    instance = _capture(
        tmp_path / "capture", _left_empty(_matmul_rows()), BLACKHOLE_PREAMBLE
    )
    views = [
        {},
        {"merge_devices": False},
        {"hide_host_ops": True, "group_by": "operation"},
        {"detail_columns": True, "no_stacked_report": True},
    ]

    architectures = [
        OpsPerformanceReportQueries.generate_report(instance, **view)["architecture"]
        for view in views
    ]

    assert architectures == [{"name": "blackhole", "source": "device_log"}] * len(views)


def test_the_architectures_passed_on_are_those_tt_perf_report_has_figures_for(
    monkeypatch,
):
    """By its name for each: today Wormhole's and Blackhole's, and with no edit here a
    spec it adds, such as Quasar's (#2502), or renames. Not a log naming none, though
    tt-perf-report reads no name as Wormhole."""
    specs = {"": "wormhole", "wormhole_b0": "wormhole", "quasar": "quasar_a0"}

    def _from_name(name: Optional[str]) -> SimpleNamespace:
        if name not in specs:
            raise ValueError(f"Unknown architecture: {name}")
        return SimpleNamespace(name=specs[name])

    assert csv_queries._PERF_REPORT_ARCHITECTURES == {
        DeviceArchitecture.WORMHOLE: "wormhole",
        DeviceArchitecture.BLACKHOLE: "blackhole",
    }

    monkeypatch.setattr(perf_report.ArchitectureSpec, "from_name", _from_name)

    assert csv_queries._perf_report_architectures() == {
        DeviceArchitecture.WORMHOLE: "wormhole",
        DeviceArchitecture.QUASAR: "quasar_a0",
    }


@pytest.mark.parametrize(
    "preamble, named",
    [
        pytest.param(WORMHOLE_PREAMBLE, "wormhole", id="wormhole"),
        pytest.param(BLACKHOLE_PREAMBLE, "blackhole", id="blackhole"),
        pytest.param("ARCH: quasar, CHIP_FREQ[MHz]: 1000", None, id="quasar"),
        pytest.param("ARCH: unheard_of, CHIP_FREQ[MHz]: 1000", None, id="unknown-name"),
        pytest.param("CHIP_FREQ[MHz]: 1000", None, id="no-arch-field"),
        pytest.param(None, None, id="no-device-log"),
    ],
)
def test_the_pin_and_core_spreads_check_read_one_architecture(
    tmp_path, preamble, named
):
    """The pin reads the folder's log, and `core_spread`'s check a first line it has
    read already: were they to differ, every call would refuse an unchanged handle."""
    if preamble is not None:
        write_device_log(tmp_path, preamble)
    folder = str(tmp_path)

    pinned = DeviceLogProfilerQueries.perf_report_architecture_in(folder)
    checked = DeviceLogProfilerQueries.perf_report_architecture_of(
        DeviceLogProfilerQueries.read_device_meta_in(folder)
    )

    assert pinned == checked == named


@pytest.mark.parametrize("low_memory", [False, True])
def test_reading_the_architecture_changes_nothing_else_the_signposts_pass_reads(
    tmp_path, low_memory
):
    """Signposts, a numeric name and two devices' ids read alike with the column."""
    rows = signposted_rows()
    rows.insert(8, signpost("7", rows[8]))
    rows = [{**row, ARCH_COLUMN: ""} for row in rows]
    rows[5][ARCH_COLUMN] = "blackhole"
    path = write_ops_perf(tmp_path, rows)

    with open_perf_csv(path, newline=None) as csv_file:
        read = resolve_signposts(
            csv_file, low_memory=low_memory, read_architecture=True
        )
        unread = resolve_signposts(csv_file, low_memory=low_memory)

    assert (read.architecture, unread.architecture) == ("blackhole", None)
    assert dataclasses.replace(read, architecture=None) == unread
    assert "7" in unread.positions_by_name and unread.device_count == 2
