# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The performance CSV's rows as tt-perf-report's `pandas.read_csv` counts them, which
is how a report row's id names its CSV position. #2388"""

import csv
from typing import Iterator, List, TextIO

# pandas' tokenizer reads only these as blank (`IS_WHITESPACE`); a form feed is a cell.
_BLANKS = " \t"
_QUOTE = '"'


def pandas_rows(source: TextIO) -> Iterator[List[str]]:
    """`csv.reader`'s rows, the header first, less each line pandas skips: an empty line
    or one of only spaces and tabs. A line of commas is a row, and so is a quoted cell
    of blanks, which `csv.reader` reads as it reads the unquoted line."""
    line = ""

    def lines() -> Iterator[str]:
        nonlocal line
        for line in source:
            yield line

    for row in csv.reader(lines()):
        # A one-cell row of blanks spans one line, which says whether it was quoted.
        if len(row) > 1 or (row and (row[0].strip(_BLANKS) or _QUOTE in line)):
            yield row


__all__ = ["pandas_rows"]
