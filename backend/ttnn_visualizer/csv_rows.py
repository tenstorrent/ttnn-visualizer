# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""How the performance CSV is opened and decoded (`open_perf_csv`), how long a cell
its readers take, and its rows as tt-perf-report's `pandas.read_csv` counts them,
which is how a report row's id names its CSV position. #2388 #2473 #2524"""

import csv
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional, TextIO, Union

from ttnn_visualizer.exceptions import DataFormatError

# UTF-8 read past a leading byte-order mark, as pandas reads it: Excel's "CSV UTF-8"
# writes one. #2473
PERF_CSV_ENCODING = "utf-8-sig"

# The longest cell a `csv` reader takes, set for the whole process: the module has no
# per-reader limit. Its default, 128 Ki characters, refused captures that pandas, and
# so tt-perf-report, reads whole. A reader holds 6-12 bytes per character of its
# longest cell, so this bounds that at 12-24 MiB; a longer cell is a `csv.Error`. #2524
MAX_PERF_CSV_FIELD_CHARS = 2 << 20
csv.field_size_limit(MAX_PERF_CSV_FIELD_CHARS)

# pandas' only blanks (`IS_WHITESPACE`): a form feed or a no-break space is text.
_BLANKS = " \t"
_LINE_ENDINGS = "\r\n"


def open_perf_csv(path: Union[str, Path], newline: Optional[str] = "") -> TextIO:
    """The performance CSV, open to read as text and decoded as pandas decodes it."""
    return open(path, encoding=PERF_CSV_ENCODING, newline=newline)


@contextmanager
def readable_csv() -> Iterator[None]:
    """A CSV the reader refuses, as the `DataFormatError` every read of one raises."""
    try:
        yield
    except (csv.Error, UnicodeDecodeError) as error:
        raise DataFormatError(
            f"the performance CSV could not be read: {error}"
        ) from error


def is_blank_cell(cell: str) -> bool:
    """Whether the cell holds only pandas' blanks, spaces and tabs, or nothing."""
    return not cell.strip(_BLANKS)


def is_blank_line(line: str) -> bool:
    """Whether pandas skips this line: an empty one, or one of only spaces and tabs."""
    return not line.strip(_BLANKS + _LINE_ENDINGS)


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


__all__ = [
    "MAX_PERF_CSV_FIELD_CHARS",
    "PERF_CSV_ENCODING",
    "is_blank_cell",
    "is_blank_line",
    "open_perf_csv",
    "pandas_rows",
    "readable_csv",
]
