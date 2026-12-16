# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Reading the performance CSV's rows as tt-perf-report's `pandas.read_csv` counts
them, pinned against pandas itself. #2388"""

import csv
import io

import pandas as pd
import pytest
from ttnn_visualizer.csv_rows import (
    MAX_PERF_CSV_FIELD_CHARS,
    PERF_CSV_ENCODING,
    is_blank_cell,
    is_blank_line,
    pandas_rows,
)
from ttnn_visualizer.tests.smoke_capture import MARKED_STARTS

HEADER = "a,b,c\n"
BEFORE = "1,p,10\n"
AFTER = "2,q,20\n"


def _rows(text):
    return list(pandas_rows(io.StringIO(text, newline="")))


def report_frame(text):
    """The CSV as tt-perf-report reads it, each cell as its text."""
    rows = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    assert len(rows) == len(pd.read_csv(io.StringIO(text), low_memory=False))
    return rows


def _pandas_rows(text):
    rows = report_frame(text)
    return [list(rows.columns), *rows.values.tolist()]


def _padded(rows):
    width = len(rows[0])
    return [row + [""] * (width - len(row)) for row in rows]


@pytest.mark.parametrize(
    "line",
    [
        pytest.param("\n", id="empty"),
        pytest.param("   \n", id="spaces"),
        pytest.param("\t\t\n", id="tabs"),
        pytest.param(" \t \n", id="spaces-and-tabs"),
        pytest.param(" \t\r\n", id="spaces-and-tabs-crlf"),
        pytest.param(" \t\r", id="spaces-and-tabs-cr"),
    ],
)
def test_a_line_pandas_skips_is_no_row(line):
    text = HEADER + BEFORE + line + AFTER

    assert (
        _rows(text)
        == _pandas_rows(text)
        == [["a", "b", "c"], ["1", "p", "10"], ["2", "q", "20"]]
    )


@pytest.mark.parametrize(
    "line, cells",
    [
        pytest.param(",,\n", ["", "", ""], id="commas"),
        pytest.param(",\n", ["", ""], id="one-comma"),
        pytest.param(" , ,\n", [" ", " ", ""], id="spaces-and-commas"),
        pytest.param('" \t "\n', [" \t "], id="quoted-blanks"),
        pytest.param('""\n', [""], id="quoted-empty"),
        pytest.param('"  "  \n', ["    "], id="quoted-blanks-then-blanks"),
        pytest.param('  "  "\n', ['  "  "'], id="blanks-then-quoted-blanks"),
        pytest.param("\f\n", ["\f"], id="form-feed"),
        pytest.param("\u00a0\n", ["\u00a0"], id="no-break-space"),
    ],
)
def test_a_line_pandas_keeps_is_a_row(line, cells):
    text = HEADER + BEFORE + line + AFTER

    rows = _rows(text)

    assert rows[2] == cells
    assert _padded(rows) == _pandas_rows(text)


@pytest.mark.parametrize("ending", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize(
    "text",
    ["", " ", " \t", "\f", "\u00a0", ",", '""', "a"],
    ids=[
        "empty",
        "space",
        "spaces-and-tabs",
        "form-feed",
        "no-break-space",
        "comma",
        "quoted-empty",
        "text",
    ],
)
def test_a_blank_line_is_one_pandas_skips(text, ending):
    skipped = len(report_frame(HEADER + text + ending + AFTER)) == 1
    assert is_blank_line(text + ending) is skipped


@pytest.mark.parametrize(
    ("cell", "blank"),
    [("", True), (" \t ", True), ("\f", False), ("\u00a0", False), ("a", False)],
    ids=["empty", "spaces-and-tabs", "form-feed", "no-break-space", "text"],
)
def test_a_blank_cell_is_one_a_skipped_line_could_hold(cell, blank):
    assert is_blank_cell(cell) is blank
    assert is_blank_line(cell + "\n") is blank


def test_a_quoted_newline_stays_in_its_row_with_its_blank_lines():
    text = HEADER + BEFORE + '3,"multi\n \t \n\nline",30\n' + AFTER

    rows = _rows(text)

    assert rows[2] == ["3", "multi\n \t \n\nline", "30"]
    assert rows == _pandas_rows(text)


@pytest.mark.parametrize(
    "tail, count",
    [
        pytest.param(" \t", 2, id="blanks-without-a-newline"),
        pytest.param(" \t\n", 2, id="blanks"),
        pytest.param("\n\n", 2, id="empty-lines"),
        pytest.param('" \t "', 3, id="quoted-blanks"),
    ],
)
def test_a_last_line_is_read_as_pandas_reads_it(tail, count):
    text = HEADER + BEFORE + AFTER + tail

    assert len(_rows(text)) - 1 == len(_pandas_rows(text)) - 1 == count


def test_the_header_is_the_first_line_pandas_does_not_skip():
    text = "\n \t \n" + HEADER + BEFORE

    assert _rows(text) == _pandas_rows(text) == [["a", "b", "c"], ["1", "p", "10"]]


@pytest.mark.parametrize("start", MARKED_STARTS)
def test_a_byte_order_mark_is_no_part_of_the_header(start):
    data = start + (HEADER + BEFORE).encode()
    source = io.TextIOWrapper(io.BytesIO(data), PERF_CSV_ENCODING, newline="")
    frame = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False)

    assert (
        list(pandas_rows(source))
        == [list(frame.columns), *frame.values.tolist()]
        == [["a", "b", "c"], ["1", "p", "10"]]
    )


def test_a_csv_of_blank_lines_has_no_rows():
    text = "\n \t \n\t"

    assert _rows(text) == []
    with pytest.raises(pd.errors.EmptyDataError):
        pd.read_csv(io.StringIO(text))


def test_a_cell_is_read_whole_up_to_the_bound_and_refused_past_it():
    """Past the `csv` module's own default, 128 Ki characters, which pandas reads.
    #2524"""
    longest = "x" * MAX_PERF_CSV_FIELD_CHARS

    assert _rows(HEADER + f"1,{longest},10\n") == [
        ["a", "b", "c"],
        ["1", longest, "10"],
    ]
    with pytest.raises(csv.Error, match="field larger than field limit"):
        _rows(HEADER + f"1,{longest}x,10\n")


def test_every_csv_reader_in_the_process_takes_cells_up_to_2_mi_characters():
    """The `csv` module's limit is one for the process. A reader holds 6-12 bytes per
    character of its longest cell, so raising this raises what a read can hold."""
    assert csv.field_size_limit() == MAX_PERF_CSV_FIELD_CHARS == 2 * 1024 * 1024
