# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The performance CSV's rows as tt-perf-report's `pandas.read_csv` counts them, which
is how a report row's id names its CSV position. #2388"""

import csv
from typing import Iterator, List, TextIO

# Line endings and pandas' only blanks (`IS_WHITESPACE`): a form feed is not one.
_BLANKS = " \t\r\n"


def is_blank_line(line: str) -> bool:
    """Whether pandas skips this line: an empty one, or one of only spaces and tabs."""
    return not line.strip(_BLANKS)


def pandas_rows(source: TextIO) -> Iterator[List[str]]:
    """`csv.reader`'s rows, the header first, less each line pandas skips. A line of
    commas is a row, and so is a quoted cell of blanks, which `csv.reader` reads as it
    reads the unquoted line."""
    line = ""

    def lines() -> Iterator[str]:
        nonlocal line
        for line in source:
            yield line

    for row in csv.reader(lines()):
        # Only a row of one cell or none can be a skipped line: the last line read.
        if len(row) > 1 or not is_blank_line(line):
            yield row


__all__ = ["is_blank_line", "pandas_rows"]
