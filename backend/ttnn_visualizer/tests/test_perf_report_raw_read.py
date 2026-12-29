# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""How report generation reads the raw CSV without holding it whole. #2333

It used to hold the CSV's text, a copy split into lines, and a dict of every raw
record. Each read below must answer as that did, which the generation golden pins
end to end; these name the rule each one keeps.
"""

import csv
import io
import sys
import tracemalloc
from pathlib import Path
from typing import List

import pytest
from ttnn_visualizer import csv_queries
from ttnn_visualizer.csv_queries import (
    OpsPerformanceReportQueries,
    _generate_performance_report,
    _physical_line_count,
)
from ttnn_visualizer.csv_rows import MAX_PERF_CSV_FIELD_CHARS
from ttnn_visualizer.exceptions import DataFormatError
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.tests.smoke_capture import smoke_rows

# Generation used to peak at 12-14 times the CSV's size, and peaks at about 6.5 now
# on this capture: the bound sits between, so either a regression or a noisy
# measure fails it only past what the change saved.
MAX_PEAK_TO_CSV_SIZE = 9
# Copies of the smoke capture's 24 rows: about 7.6 MiB, past the fixed cost of a
# build, which dominates a small CSV's ratio.
_SMOKE_REPEATS = 250


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n",
        "  \n \t\n",
        "header",
        "header\n",
        "header\nrow",
        "header\nrow\n",
        "\n\nheader\nrow\n\n  \n",
        "header\n\nrow",
        'header\n"cell\nspanning"\n',
        "header\nrow \n\n",
        "header\x1c\nrow\x85",
    ],
)
def test_lines_count_as_the_stripped_text_split(text):
    assert _physical_line_count(io.StringIO(text)) == len(text.strip().split("\n"))


def test_lines_count_across_reads(monkeypatch):
    """Whitespace and newlines split between reads count as they would in one."""
    monkeypatch.setattr(csv_queries, "_LINE_COUNT_CHUNK_CHARS", 3)
    for text in ["header\n\n\nrow\n\n", "\n \n header \n\n  row  \n \n", "a\nb\nc"]:
        assert _physical_line_count(io.StringIO(text)) == len(text.strip().split("\n"))


def test_counting_leaves_the_file_at_its_start():
    csv_file = io.StringIO("header\nrow\n")
    _physical_line_count(csv_file)
    assert csv_file.read() == "header\nrow\n"


def _all_columns(header: List[str]) -> List[str]:
    return header


def _as_dict_reader_reads(text: str, column: str) -> List[object]:
    return [record.get(column) for record in csv.DictReader(io.StringIO(text))]


def _as_read(text: str, column: str, records: int) -> List[object]:
    cells = OpsPerformanceReportQueries.read_raw_cells(
        io.StringIO(text), set(range(records)), _all_columns
    )
    return [cells.get(index, column) for index in range(records)]


@pytest.mark.parametrize(
    "text, column",
    [
        ("a,b\n1,2\n3,4\n", "b"),
        # A blank record is skipped and not counted, so later records keep their index.
        ("a,b\n1,2\n\n3,4\n", "b"),
        # A short record has nothing past its end.
        ("a,b,c\n1,2,3\n4\n", "c"),
        # A column named twice reads from the later.
        ("a,b,a\n1,2,3\n4,5,6\n", "a"),
        # The earlier of the two, past a record's end, is still read from the later.
        ("a,b,a\n1,2\n", "a"),
        ("a,b\n1,2\n", "absent"),
        ('a,b\n"x\ny",2\n3,4\n', "b"),
    ],
)
def test_cells_read_as_a_dict_of_the_record_holds_them(text, column):
    expected = _as_dict_reader_reads(text, column)
    assert _as_read(text, column, len(expected)) == expected


def test_only_kept_records_are_held():
    cells = OpsPerformanceReportQueries.read_raw_cells(
        io.StringIO("a,b\n1,2\n3,4\n5,6\n"), {1}, _all_columns
    )
    assert cells.cells_by_index == {1: ("3", "4")}
    assert cells.get(0, "a") is None
    assert cells.get(1, "a") == "3"
    assert cells.has_records


def test_only_picked_columns_are_held():
    cells = OpsPerformanceReportQueries.read_raw_cells(
        io.StringIO("a,b,c\n1,2,3\n"), {0}, lambda header: ["c", "missing"]
    )
    assert cells.cells_by_index == {0: ("3",)}
    assert cells.get(0, "a") is None


@pytest.mark.parametrize("text", ["", "a,b\n", "a,b\n\n\n"])
def test_a_csv_without_records_has_none(text):
    cells = OpsPerformanceReportQueries.read_raw_cells(
        io.StringIO(text), {0}, _all_columns
    )
    assert not cells.has_records
    assert cells.get(0, "a") is None


def test_a_cell_past_the_csv_modules_default_is_read():
    """128 Ki characters, which tt-perf-report's pandas read takes. #2524"""
    long_cell = "x" * (128 * 1024 + 1)
    cells = OpsPerformanceReportQueries.read_raw_cells(
        io.StringIO(f"a,b\n{long_cell},2\n3,4\n"), {0, 1}, _all_columns
    )

    assert cells.get(0, "a") == long_cell
    assert cells.get(1, "b") == "4"


def test_a_cell_past_the_bound_is_unreadable_wherever_it_is():
    """As every other read of the CSV answers it, in a record kept or not. #2524"""
    long_cell = "x" * (MAX_PERF_CSV_FIELD_CHARS + 1)

    with pytest.raises(DataFormatError, match=r"field larger than field limit"):
        OpsPerformanceReportQueries.read_raw_cells(
            io.StringIO(f"a,b\n1,2\n{long_cell},4\n"), {0}, _all_columns
        )


def test_a_nul_in_a_cell_is_read_where_the_csv_module_reads_one():
    """Python 3.11's `csv` reads a NUL; 3.10's refuses its line, which the report then
    refuses as every other read of the CSV does."""
    text = "a,b\nx\x00y,2\n"

    if sys.version_info >= (3, 11):
        cells = OpsPerformanceReportQueries.read_raw_cells(
            io.StringIO(text), {0}, _all_columns
        )
        assert cells.get(0, "a") == "x\x00y"
    else:
        with pytest.raises(DataFormatError, match="line contains NUL"):
            OpsPerformanceReportQueries.read_raw_cells(
                io.StringIO(text), {0}, _all_columns
            )


def _repeated_smoke_capture(path: Path) -> Path:
    rows = smoke_rows()
    with path.open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        for repeat in range(_SMOKE_REPEATS):
            for row in rows:
                writer.writerow(
                    {
                        **row,
                        "GLOBAL CALL COUNT": str(
                            int(row["GLOBAL CALL COUNT"]) + repeat * 10_000
                        ),
                        "HOST START TS": str(
                            int(row["HOST START TS"]) + repeat * 10**9
                        ),
                    }
                )
    return path


def test_generation_peaks_at_a_small_multiple_of_the_csv(tmp_path):
    csv_path = _repeated_smoke_capture(tmp_path / "ops_perf_results.csv")
    options = OpsPerformanceReportQueries._report_options(
        hide_host_ops=True, group_by="operation", device_row_ids=True
    )
    # Under a run that already traces (`-X tracemalloc`, a profiler), what was traced
    # before is subtracted, and tracing is left on for whoever started it.
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        report = _generate_performance_report(FileSource.at(csv_path), options)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        if not was_tracing:
            tracemalloc.stop()

    assert report["report"]
    assert peak < MAX_PEAK_TO_CSV_SIZE * csv_path.stat().st_size
