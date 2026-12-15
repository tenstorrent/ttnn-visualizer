# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The smoke performance capture, the signposted copy of it the range tests share, and
the byte-order-mark starts and marked-copy writer the mark tests share.

Anchored on this file rather than the working directory, so a test run from
anywhere but the repo root fails or skips for a reason rather than skipping
silently. The HTTP route's signpost tests and the agent tools' read the same
window, so its positions are stated once here.
"""

import codecs
import csv
from pathlib import Path
from typing import Dict, List, Optional

import pytest
from ttnn_visualizer.agent import tools
from ttnn_visualizer.agent.handles import ReportRegistry, load_report

SMOKE_CAPTURE_DIR = (
    Path(__file__).resolve().parents[3]
    / "scripts"
    / "fixtures"
    / "smoke-performance-report"
)
SMOKE_CAPTURE = SMOKE_CAPTURE_DIR / "ops_perf_results.csv"

# Where `signposted_rows` inserts its two signposts, as data positions after
# insertion, and the report ids of the rows strictly between them: positions
# 5-12, ids 7-14, ids counting the header and from 1.
SIGNPOST_START_POSITION = 4
SIGNPOST_END_POSITION = 13
SIGNPOSTED_WINDOW_IDS = range(7, 15)

BYTE_ORDER_MARK = codecs.BOM_UTF8

# How a CSV re-saved as Excel's "CSV UTF-8" starts: with the byte-order mark pandas
# reads past, alone or before a line pandas skips. #2473
MARKED_STARTS = [
    pytest.param(BYTE_ORDER_MARK, id="byte-order-mark"),
    # Read as plain UTF-8, the bare mark still passes the counter, op-signature,
    # sum-profiling and report tests: only this start, a marked blank line, fails them.
    pytest.param(BYTE_ORDER_MARK + b" \t \n", id="byte-order-mark-then-blank-line"),
]


def smoke_rows() -> List[Dict[str, str]]:
    if not SMOKE_CAPTURE.is_file():
        pytest.skip(f"{SMOKE_CAPTURE} is not present")
    with SMOKE_CAPTURE.open(newline="") as source:
        return list(csv.DictReader(source))


def signpost(
    name: str, like: Dict[str, str], host_start: Optional[int] = None
) -> Dict[str, str]:
    """A signpost row shaped like `like`, at its host time unless told otherwise."""
    row = {**like, "OP CODE": name, "OP TYPE": "signpost"}
    if host_start is not None:
        row["HOST START TS"] = str(host_start)
    return row


def signposted_rows() -> List[Dict[str, str]]:
    """The smoke rows with `PERF_START` and `PERF_END` bounding `SIGNPOSTED_WINDOW_IDS`."""
    rows = smoke_rows()
    rows.insert(
        SIGNPOST_START_POSITION,
        signpost("PERF_START", rows[SIGNPOST_START_POSITION]),
    )
    rows.insert(
        SIGNPOST_END_POSITION, signpost("PERF_END", rows[SIGNPOST_END_POSITION])
    )
    return rows


def host_time_reversed_rows() -> List[Dict[str, str]]:
    """The smoke rows with PERF_START twice, its later row the earlier by host time.

    Positions: PERF_START at 4 and 15, PERF_END at 13. By host time a bound on
    PERF_START is the one at 15, after the end; in file order, as tracing mode reads
    it, the one at 4. So PERF_START..PERF_END holds rows only in tracing mode, and
    PERF_END..PERF_START only without it.
    """
    rows = smoke_rows()
    host_starts = [int(row["HOST START TS"]) for row in rows]
    rows.insert(4, signpost("PERF_START", rows[4], max(host_starts) + 1000))
    rows.insert(13, signpost("PERF_END", rows[13]))
    rows.insert(15, signpost("PERF_START", rows[15], min(host_starts) - 1000))
    return rows


def write_ops_perf(directory: Path, rows: List[Dict[str, str]]) -> Path:
    """Write `rows` as the directory's `ops_perf_results.csv`, in UTF-8 as tt-metal
    writes it, creating the directory."""
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / "ops_perf_results.csv"
    with destination.open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    return destination


def after_mark(start: bytes) -> bytes:
    """What one of `MARKED_STARTS` holds after its byte-order mark."""
    return start.removeprefix(BYTE_ORDER_MARK)


def write_marked_copy(csv_path: Path, directory: Path, start: bytes) -> Path:
    """Copy `csv_path` into `directory` under its own name, with `start` before its
    first byte, creating the directory."""
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / csv_path.name
    destination.write_bytes(start + csv_path.read_bytes())
    return destination


def load_before_csv(registry: ReportRegistry, directory: Path) -> str:
    """A handle on `directory`, loaded as the server loads one before the run has
    written its ops_perf CSV: with no CSV, no signposts are read, so none can fail."""
    directory.mkdir()
    loaded = tools.with_signposts(
        registry, load_report(registry, performance_path=str(directory))
    )
    assert "signposts_problem" not in loaded
    return str(loaded["handle"])


def append_unparsable_row(directory: Path) -> None:
    """Append a row with a quote left open to the directory's `ops_perf_results.csv`:
    its lines pass a line scan, and pandas cannot tokenise it."""
    with (directory / "ops_perf_results.csv").open("a") as out:
        out.write('"unclosed,row\n')


def write_unterminated_ops_perf(directory: Path) -> Path:
    """Write a capture cut off inside a quoted cell as the directory's
    `ops_perf_results.csv`, creating it: the signpost read itself can't parse it.

    A merely ragged row would not do: that read keeps a few columns and tolerates an
    extra field, so the failure would come from tt-perf-report instead.
    """
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / "ops_perf_results.csv"
    destination.write_text('OP TYPE,OP CODE\nsignpost,"A\n')
    return destination
