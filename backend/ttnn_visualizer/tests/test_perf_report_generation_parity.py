# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Report generation's output, pinned byte for byte while its memory use changes. #2333

The golden (``tests/data/perfReportGenerationParity.json``) was written by the
generator as it was before it stopped holding the whole CSV as text and every raw
row as a dict. Each case is a capture shape that reading the raw CSV differently
could answer differently: line endings, blank lines and records, short rows, a
repeated header, a cell spanning lines, and the option combinations the route and
the agent ask for.

To refresh the golden after an intentional change to the report's content, and
only then, since what it holds is the output a change like #2333 must not move:

    pnpm run perf:generation-golden

An opt-in check compares every ``ops_perf_results*.csv`` under a directory of real
captures against digests written earlier, for a change that must not move any of
them. Write the digests before the change, then compare after it:

    PERF_REPORT_PARITY_DIR=~/reports PERF_REPORT_PARITY_DIGESTS=/tmp/digests.json \
        UPDATE_PERF_GENERATION_GOLDEN=1 uv run pytest -k local_captures <this file>
    PERF_REPORT_PARITY_DIR=~/reports PERF_REPORT_PARITY_DIGESTS=/tmp/digests.json \
        uv run pytest -k local_captures <this file>
"""

import csv
import hashlib
import io
import json
import os
from pathlib import Path
from typing import Callable, Dict, List, Optional

import orjson
import pytest
from ttnn_visualizer.csv_queries import (
    PROGRAM_CACHE_HIT_COLUMN,
    PROGRAM_HASH_COLUMN,
    OpsPerformanceReportQueries,
    _generate_performance_report,
)
from ttnn_visualizer.exceptions import DataFormatError
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.tests.hardware_counter_capture import (
    CP1252_MISREADS,
    counter_rows,
    with_misread_text,
)
from ttnn_visualizer.tests.smoke_capture import (
    BYTE_ORDER_MARK,
    MARKED_STARTS,
    after_mark,
    signposted_rows,
    smoke_rows,
    write_marked_copy,
)

GOLDEN_PATH = (
    Path(__file__).resolve().parents[3]
    / "tests"
    / "data"
    / "perfReportGenerationParity.json"
)
_UPDATE = "UPDATE_PERF_GENERATION_GOLDEN"
_LOCAL_DIR = "PERF_REPORT_PARITY_DIR"
_LOCAL_DIGESTS = "PERF_REPORT_PARITY_DIGESTS"

# What the performance route asks for by default, which is also the linked view.
_ROUTE_OPTIONS: Dict[str, object] = {
    "hide_host_ops": True,
    "group_by": "operation",
    "device_row_ids": True,
}
# What the agent's canonical report asks for.
_AGENT_OPTIONS: Dict[str, object] = {
    "hide_host_ops": False,
    "detail_columns": True,
    "no_stacked_report": True,
}


def _csv_text(rows: List[Dict[str, str]]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def _smoke() -> str:
    return _csv_text(smoke_rows())


def _with_program_hashes() -> str:
    cache_hits = ["True", "False", ""]
    return _csv_text(
        [
            {
                **row,
                PROGRAM_HASH_COLUMN: f"{position * 7919}" if position % 4 else "",
                PROGRAM_CACHE_HIT_COLUMN: cache_hits[position % 3],
            }
            for position, row in enumerate(smoke_rows())
        ]
    )


# A line of the smoke capture whose row the merged report keeps (id 5), so a change
# to it reaches the output.
_REPORTED_LINE = 4


def _lines() -> List[str]:
    return _smoke().split("\n")


def _with_blank_record() -> str:
    lines = _lines()
    return "\n".join(lines[:6] + [""] + lines[6:])


def _short_row() -> str:
    """A row cut off before its pass-through columns, as a truncated write leaves it."""
    lines = _lines()
    lines[_REPORTED_LINE] = ",".join(lines[_REPORTED_LINE].split(",")[:60])
    return "\n".join(lines)


def _repeated_header() -> str:
    """An earlier column named like a pass-through one: a dict of the row keeps the later."""
    lines = _lines()
    header = lines[0].split(",")
    header[header.index("PM IDEAL [ns]") - 1] = "PM IDEAL [ns]"
    lines[0] = ",".join(header)
    return "\n".join(lines)


def _multiline_cell() -> str:
    rows = smoke_rows()
    reported = _REPORTED_LINE - 1
    rows[reported] = {**rows[reported], "ATTRIBUTES": "first line\nsecond line"}
    return _csv_text(rows)


def _one_row() -> str:
    return _csv_text(smoke_rows()[:1])


def _header_only() -> str:
    return _lines()[0] + "\n"


_CASES: Dict[str, Callable[[], str]] = {
    "smoke": _smoke,
    "crlf": lambda: _smoke().replace("\n", "\r\n"),
    "trailing-blank-lines": lambda: _smoke() + "\n\n  \n",
    "leading-blank-line": lambda: "\n" + _smoke(),
    "blank-record": _with_blank_record,
    "short-row": _short_row,
    "repeated-header": _repeated_header,
    "multiline-cell": _multiline_cell,
    "one-row": _one_row,
    "header-only": _header_only,
    "program-hashes": _with_program_hashes,
    "counters": lambda: _csv_text(counter_rows()),
    "signposted": lambda: _csv_text(signposted_rows()),
}

_OPTIONS: Dict[str, Dict[str, object]] = {
    "route": _ROUTE_OPTIONS,
    "agent": _AGENT_OPTIONS,
    "per-device": {**_ROUTE_OPTIONS, "merge_devices": False, "device_row_ids": False},
    "tracing": {**_ROUTE_OPTIONS, "tracing_mode": True},
}

# Signposts only matter where there are some, and the other shapes are read once.
_RANGED_OPTIONS: Dict[str, object] = {
    **_ROUTE_OPTIONS,
    "start_signpost": "PERF_START",
    "end_signpost": "PERF_END",
}


def _matrix() -> List[tuple]:
    pairs = [("smoke", name) for name in _OPTIONS]
    pairs += [("counters", "route"), ("counters", "agent")]
    pairs += [("signposted", "route"), ("signposted", "ranged")]
    pairs += [
        (case, "route")
        for case in _CASES
        if case not in {"smoke", "counters", "signposted"}
    ]
    pairs += [("program-hashes", "agent")]
    return pairs


def _generated(csv_path: Path, options: Dict[str, object]) -> Dict[str, object]:
    """The report's bytes as the route serves them, or the refusal it answers with."""
    source = FileSource.at(csv_path)
    try:
        report = _generate_performance_report(
            source, OpsPerformanceReportQueries._report_options(**options)
        )
    except DataFormatError as error:
        return {"error": f"{type(error).__name__}: {error}"}
    return {"report": orjson.dumps(report).decode()}


def _options_named(name: str) -> Dict[str, object]:
    return _RANGED_OPTIONS if name == "ranged" else _OPTIONS[name]


def _generate_all(tmp_path: Path) -> Dict[str, Dict[str, object]]:
    generated = {}
    for case, options_name in _matrix():
        csv_path = tmp_path / case / "ops_perf_results.csv"
        if not csv_path.exists():
            csv_path.parent.mkdir(parents=True)
            # Bytes, so the line endings each case wrote are the file's.
            csv_path.write_bytes(_CASES[case]().encode())
        generated[f"{case}/{options_name}"] = _generated(
            csv_path, _options_named(options_name)
        )
    return generated


def test_generation_matches_golden(tmp_path):
    smoke_rows()  # skips when the capture is absent
    generated = _generate_all(tmp_path)

    if os.environ.get(_UPDATE):
        GOLDEN_PATH.write_text(json.dumps(generated, indent=2) + "\n")

    committed = json.loads(GOLDEN_PATH.read_text())
    assert sorted(generated) == sorted(committed)
    for key, expected in committed.items():
        # Compared as text, not parsed, so key order and number formatting count.
        assert generated[key] == expected, f"{key} no longer matches the golden"


@pytest.mark.parametrize(
    "case, answer, options_name",
    [
        *(
            pytest.param(case, answer, options_name, id=f"{case}-{options_name}")
            for case, answer in [
                ("smoke", "report"),
                # Small enough for the report's own line count to decide: it refuses a
                # header-only CSV and skips the stacked report of one row.
                ("one-row", "report"),
                ("header-only", "error"),
            ]
            for options_name in ["route", "agent"]
        ),
        pytest.param("signposted", "report", "ranged", id="signposted-ranged"),
        pytest.param("counters", "report", "route", id="counters-route"),
        pytest.param("crlf", "report", "route", id="crlf-route"),
    ],
)
@pytest.mark.parametrize("start", MARKED_STARTS)
def test_a_byte_order_mark_changes_no_report(
    tmp_path, start, case, answer, options_name
):
    """pandas reads past the mark, and so must the report's own reads of the CSV. #2473"""
    unmarked = tmp_path / "unmarked" / "ops_perf_results.csv"
    unmarked.parent.mkdir()
    unmarked.write_bytes(after_mark(start) + _CASES[case]().encode())
    marked = write_marked_copy(unmarked, tmp_path / "marked", BYTE_ORDER_MARK)

    unmarked_report, marked_report = (
        _generated(path, _options_named(options_name)) for path in (unmarked, marked)
    )
    assert answer in unmarked_report
    assert marked_report == unmarked_report


@pytest.mark.parametrize("options_name", ["route", "agent"])
@pytest.mark.parametrize("text", CP1252_MISREADS)
def test_a_cp1252_locale_reads_the_capture_as_utf_8(
    tmp_path, text, options_name, cp1252_locale
):
    """Not in the locale's encoding, which would garble a cell or refuse the CSV. #2473"""
    csv_path = tmp_path / "ops_perf_results.csv"
    csv_path.write_bytes(_csv_text(with_misread_text(counter_rows(), text)).encode())

    generated = _generated(csv_path, _OPTIONS[options_name])

    assert generated.get("error") is None
    assert text in generated["report"]


def _digest(csv_path: Path, options: Dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(_generated(csv_path, options)).encode()
    ).hexdigest()


def _local_captures() -> Optional[List[Path]]:
    directory = os.environ.get(_LOCAL_DIR)
    if not directory:
        return None
    return sorted(Path(directory).expanduser().rglob("ops_perf_results*.csv"))


def test_local_captures_match_digests():
    captures = _local_captures()
    digests_path = os.environ.get(_LOCAL_DIGESTS)
    if captures is None or not digests_path:
        pytest.skip(f"set {_LOCAL_DIR} and {_LOCAL_DIGESTS} to compare real captures")
    # A directory holding none would compare nothing, and pass.
    assert captures, f"no ops_perf_results*.csv under {os.environ[_LOCAL_DIR]}"

    generated = {
        f"{capture}|{name}": _digest(capture, options)
        for capture in captures
        for name, options in (("route", _ROUTE_OPTIONS), ("agent", _AGENT_OPTIONS))
    }
    if os.environ.get(_UPDATE):
        Path(digests_path).write_text(json.dumps(generated, indent=2) + "\n")

    committed = json.loads(Path(digests_path).read_text())
    differing = sorted(key for key in committed if generated.get(key) != committed[key])
    assert not differing, f"{len(differing)} differ: {differing[:10]}"
