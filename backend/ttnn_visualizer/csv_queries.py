# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import argparse
import csv
import io
import itertools
import json
import logging
import os
import re
import sys
import tempfile
import threading
import traceback
import warnings
from array import array
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import (
    IO,
    Any,
    Callable,
    Dict,
    Hashable,
    Iterable,
    Iterator,
    List,
    Literal,
    NamedTuple,
    Optional,
    Pattern,
    Sequence,
    Set,
    TextIO,
    Tuple,
    TypedDict,
    TypeVar,
    Union,
    cast,
    overload,
)

import _sitebuiltins
import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import orjson
import pandas as pd
from tt_perf_report import perf_report
from ttnn_visualizer import hardware_counters, pipeline_stalls
from ttnn_visualizer.capped_read import read_capped

# Importing `csv_rows` also sets the `csv` field limit every read here relies on.
from ttnn_visualizer.csv_rows import open_perf_csv, readable_csv
from ttnn_visualizer.device_architecture import DeviceArchitecture, architecture_of
from ttnn_visualizer.exceptions import (
    DataFormatError,
    InvalidSignpostRange,
    NPEManifestTooLarge,
    PerformanceReportFilesNotFoundException,
    PerformanceReportNotLoadedException,
    PerformanceSourceChanged,
    PerfReportExit,
)
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.models import Instance
from ttnn_visualizer.npe_index import read_trace_json
from ttnn_visualizer.perf_report_builder import (
    KEPT_POSITIONS_PER_NAME,
    MAX_CHECKED_SIGNPOST_NAME_CHARS,
    MAX_CHECKED_SIGNPOST_NAMES,
    SignpostsRecord,
    builds_inline,
    child_signposts,
    clear_child_signposts,
    report_frame,
    start_prebuild,
)
from ttnn_visualizer.perf_report_cache import ReportFrame, entry_key
from ttnn_visualizer.utils import newest_ops_perf_file

logger = logging.getLogger(__name__)

# The server only ever draws figures to files, and the default can resolve to an
# interactive GUI backend (macosx), which has no business in a web worker. Forced,
# so a user's MPLBACKEND can't change it.
matplotlib.use("Agg")


def _close_figures_opened_since(open_before: Set[int]) -> None:
    """Close the figures tt-perf-report opened and never closed (#2135).

    pyplot keeps every figure alive until it is closed. Closing only the new ones,
    rather than `plt.close("all")`, leaves figures that already existed alone. The
    figure registry is process-global, so a threaded worker could still see another
    request's figure here; the default gevent worker doesn't yield mid-generation.
    """
    for figure_number in set(plt.get_fignums()) - open_before:
        plt.close(figure_number)


class _BoundedOutput(io.TextIOBase):
    """A text sink keeping only its first `limit` characters."""

    def __init__(self, limit: int):
        self._limit = limit
        self._kept: List[str] = []
        self._size = 0
        self.dropped = 0

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        room = self._limit - self._size
        if room > 0:
            self._kept.append(text[:room])
            self._size += min(len(text), room)
        self.dropped += max(0, len(text) - max(room, 0))
        return len(text)

    def getvalue(self) -> str:
        return "".join(self._kept)


# Held while `sys.stdout` points at one report's buffer. The redirect is
# process-wide, so two builds on different threads overlapping it could restore
# stdout out of order and leave it on a finished build's buffer.
_PERF_REPORT_OUTPUT_LOCK = threading.Lock()


@contextmanager
def _perf_report_output_bounded():
    """Hold tt-perf-report's printing to a bounded buffer, logged at debug level.

    Builds take turns: under the default gevent worker the library call never
    yields, so the lock is never contended; under threads they already share the
    GIL for this CPU-bound call.
    """
    output = _BoundedOutput(MAX_PERF_REPORT_OUTPUT_CHARS)
    try:
        with _PERF_REPORT_OUTPUT_LOCK, redirect_stdout(output):
            yield
    finally:
        if output.getvalue().strip():
            logger.debug("tt-perf-report output: %s", output.getvalue().strip())
        if output.dropped:
            logger.debug(
                "tt-perf-report output: %d further characters dropped", output.dropped
            )


@contextmanager
def _stacked_report_plot_skipped():
    """Stop tt-perf-report drawing the stacked-report PNG, which nothing reads.

    A closed figure still holds its canvas and renderer in a reference cycle, so its
    buffer (hundreds of MB on a large capture) lives until the cyclic GC runs; not
    drawing at all also saves most of the generation time. tt-perf-report has no
    option for this, so it clears the module's `HAS_MATPLOTLIB`, which only
    `plot_stacked_report` reads (1.5.0); the stacked CSV is written before the plot.
    The tests pin the flag, in case an upstream rename silently brings the plot back.
    """
    has_matplotlib = perf_report.HAS_MATPLOTLIB
    perf_report.HAS_MATPLOTLIB = False
    try:
        yield
    finally:
        perf_report.HAS_MATPLOTLIB = has_matplotlib


_PERF_REPORT_DIR = os.path.dirname(os.path.abspath(perf_report.__file__))

# Stdlib frames that sit between a library's call and the `SystemExit`: the `exit()`
# builtin and `ArgumentParser.error`. `sys.exit` is C, so it adds no frame.
_EXIT_HELPER_FILES = frozenset(
    os.path.abspath(path)
    for path in (_sitebuiltins.__file__, argparse.__file__)
    if path is not None
)


def _raised_by_perf_report(error: BaseException) -> bool:
    """Whether tt-perf-report's own code raised this `SystemExit`.

    Decided by the innermost frame once the stdlib exit helpers are passed over, not
    by tt-perf-report being anywhere on the stack: gunicorn's timeout handler
    (`Worker.handle_abort`) exits from a frame of its own while tt-perf-report is
    still running, and that exit must propagate. #2183
    """
    frames = traceback.extract_tb(error.__traceback__)
    while frames and os.path.abspath(frames[-1].filename) in _EXIT_HELPER_FILES:
        frames.pop()
    return bool(frames) and (
        os.path.dirname(os.path.abspath(frames[-1].filename)) == _PERF_REPORT_DIR
    )


# Cell values after NaN sanitization; matches LocalCSVQueryRunner.execute_query.
CSVCell = Optional[Union[str, float, int]]
CSVQueryResult = Union[
    List[List[CSVCell]],
    List[Dict[str, CSVCell]],
]
# Filter values are compared against the column's parsed dtype, so an int64
# column needs an int: `timer_id == "5"` matches nothing. `None` means isna().
CSVFilters = Dict[str, Optional[Union[str, int]]]

# The `OP TYPE` a `signpost()` marker carries, and the `op_type` a report row is
# given for one. Named because the agent's report link drops these rows before
# aligning, and must agree with what is written here.
SIGNPOST_OP_TYPE = "signpost"

# A report row's id is its line in the CSV: data rows count from 0, plus one for
# the header and one because lines number from 1. Report rows, the `signposts` list
# and a refusal are all numbered this way, so each names the row a reader sees.
REPORT_ROW_ID_OFFSET = 2

# Raw CSV columns a signpost is read from. tt-perf-report orders rows by the host
# start time before it resolves a signpost, unless tracing mode is on.
_OP_TYPE_COLUMN = "OP TYPE"
_OP_CODE_COLUMN = "OP CODE"
_HOST_START_COLUMN = "HOST START TS"
# Read in the same pass for the agent's `load_report`, which reports the device count.
_DEVICE_ID_COLUMN = "DEVICE ID"
# Read in the same pass, so the build knows if the CSV names its architecture. #2528
_DEVICE_ARCH_COLUMN = "DEVICE ARCH"

# The `OP TYPE` of a device op: the only rows `merge_device_rows` groups across devices.
_DEVICE_OP_TYPE = "tt_dnn_device"

# The --csv column naming the per-device rows a merged row stands for (1.6.0). Bound
# from tt-perf-report, so a removal fails at import; a binding of its own, so a test
# can rename what is read without renaming what tt-perf-report writes.
_DEVICE_ROW_IDS_HEADER = perf_report.DEVICE_ROW_IDS_HEADER


def _device_row_ids(cell: str) -> Optional[List[int]]:
    """The per-device row ids a `Device Row IDs` cell names (#2177), or None when the
    row stands only for itself or the cell cannot be read.

    Never raises: the caller drops a whole row on `ValueError`, and an unreadable
    cell should cost the row its links, not the row."""
    try:
        members = [int(member) for member in cell.split()]
    except ValueError:
        logger.warning("Could not read %s cell %r", _DEVICE_ROW_IDS_HEADER, cell)
        return None
    # A row that stands only for itself has no other device's row to link, so it's
    # left off: most captures are single-device.
    return members if len(members) > 1 else None


# A row's program and whether the program cache held it. Older captures lack both.
PROGRAM_HASH_COLUMN = "PROGRAM HASH"
PROGRAM_CACHE_HIT_COLUMN = "PROGRAM CACHE HIT"

# The device log's timestamp, which no row may hold negative.
_CYCLES_COLUMN = "time[cycles since reset]"

# Signpost names a refusal lists. A capture can emit one per layer or iteration;
# the list is there to show a typo its neighbours, not to inventory the report.
MAX_LISTED_SIGNPOSTS = 20
# A name past this is counted rather than listed: it is the capture's text, and longer
# than any name the agent's tools take as a bound. #2208
MAX_LISTED_SIGNPOST_CHARS = 256

# Rows per chunk when filtering a file rather than holding it. Large enough that
# the per-chunk overhead stays negligible, small enough that a ~288 MB capture
# never lands in memory whole.
CSV_CHUNK_SIZE = 50_000

# Ceiling on zone starts held open while pairing. A well-formed capture can only
# have one open per (slot, core, RISC, nesting level) at a time -- the widest
# local capture is 32 slots x 130 cores x 5 RISCs, so ~21k -- while a malformed
# one can open a zone on every row and never close it, which is 724k on that
# same file. Ten times the legitimate worst case bounds the map at roughly 40 MB
# and still cannot be reached by a real log. Past it, starts are counted rather
# than kept, so the total reports what it could pair and says what it dropped.
MAX_OPEN_ZONE_STARTS = 200_000

# Zone markers, a start and an end each, a RISC's L1 profiler buffer holds per kernel
# run beside the firmware and kernel zones' slots: PROFILER_L1_OPTIONAL_MARKER_COUNT.
L1_ZONE_MARKER_CAPACITY = 250
# The device profiler's own zones, such as a full buffer's flush partway through a run.
PROFILER_ZONE_PREFIX = "PROFILER-"
# The firmware's own zones, in slots of their own, as tt-metal's device analyses match
# them: a firmware zone wraps each run, and a kernel zone starts it.
FIRMWARE_ZONE_SUFFIX = "-FW"
KERNEL_ZONE_SUFFIX = "-KERNEL"
RESERVED_ZONE_SUFFIXES = (FIRMWARE_ZONE_SUFFIX, KERNEL_ZONE_SUFFIX)
# How a timestamped data row's `type` begins (TS_DATA and kin); it shares the buffer.
TIMESTAMPED_PHASE_PREFIX = "TS_"
# Flushes tt-metal writes only in accumulate mode, where one buffer spans several runs.
ACCUMULATE_FLUSH_ZONES = frozenset({"PROFILER-DRAM-PUSH", "PROFILER-NOC-FLUSH"})
# Ceiling on core-RISC timelines followed at once: one per slot, core and RISC, so about
# 21k on the widest local capture, where a malformed log can start one on every row.
MAX_ZONE_TIMELINES = 200_000
# Distinct zone names counted for a refusal to list; a malformed log can name every row.
MAX_COUNTED_ZONE_NAMES = 1_000
# Intervals a pass of every zone keeps for its handle, 32 MB as int64: past it each zone
# is read alone. The largest local log, 184 MiB, holds 251k.
MAX_KEPT_ZONE_INTERVALS = 4_000_000

# Whether each CSV ran with sum profiling, one bool per file the counters route reads.
MAX_CACHED_SUM_PROFILING_FACTS = 64

# Signposts a report range is checked against before building, one read per CSV and
# tracing mode, so a refusal or a hit costs no read. Each is bounded as every record
# is: one past `MAX_CHECKED_SIGNPOST_NAMES` keeps none, and its build checks the range.
MAX_CACHED_SIGNPOST_READS = 64

# How a report with no signposts keys and builds any range: tt-perf-report ignores the
# names, so one stands for all. Still a range, so the report says it was ignored. #2620
IGNORED_SIGNPOST_RANGE: Tuple[str, None] = ("(ignored)", None)

# Ceiling on distinct `DEVICE ID`s in a performance CSV. Two tt-perf-report passes
# cost rows x devices: `merge_device_rows` walks every device for each op it
# merges, in Python, and 1.5.0's overlap sweep scans every row once per device. A
# real capture merges one op per device per pass, which is linear, but a crafted
# file giving each device its own op code makes every row a pass. Measured, such a
# row costs about 0.34 us per device on top of the ~110-175 us an honest row costs,
# so at this ceiling a crafted upload costs about twice what an honest one of the
# same size does. The upload limit bounds the size; this bounds the amplification.
# A Galaxy is 32 devices, so this is eight of them in one CSV.
MAX_PERFORMANCE_REPORT_DEVICES = 256

# tt-perf-report's output kept per report, for the debug log. It prints a warning
# per merge pass, listing every device the op is missing from, so a crafted file
# can print gigabytes; the rest is dropped.
MAX_PERF_REPORT_OUTPUT_CHARS = 64 * 1024


@dataclass
class CoreSpan:
    """One core's kernel zones for one operation, in that core's cycles.

    `start` and `end` bound every RISC's kernel on the core, which is how tt-metal
    measures `DEVICE KERNEL DURATION PER CORE`.
    """

    start: int
    end: int
    risc_cycles: Dict[str, int]

    def add(self, risc: str, start: int, end: int) -> None:
        self.start = min(self.start, start)
        self.end = max(self.end, end)
        self.risc_cycles[risc] = self.risc_cycles.get(risc, 0) + end - start


# A `(run host ID, PCIe slot)` pair: one operation's call on one device, as a perf
# row's global call count and device name it.
DeviceRun = Tuple[int, int]
# Cycles on the device's own counter, start and end inclusive.
CycleWindow = Tuple[int, int]


@dataclass(frozen=True)
class SpanRequest:
    """One perf row's kernel zones to collect: its run, and its firmware window.

    A traced op's replays share one run and slot, so the window -- the row's own
    `DEVICE FW START CYCLE` to `DEVICE FW END CYCLE` -- is what tells one replay's
    zones from the next. None takes every zone of the run, for a row without one.
    """

    run: DeviceRun
    window: Optional[CycleWindow] = None


class _RunRequests:
    """One run's requests, and which of them hold a zone.

    One device runs one op at a time, so a run's firmware windows do not overlap,
    and the one that can hold a zone is the last to start at or before it: a
    binary search, rather than a scan of every replay for every zone, which on a
    trace of a thousand replays is the difference between a read and a hang.
    """

    def __init__(self, requests: List[SpanRequest]) -> None:
        windowed = sorted(
            (request for request in requests if request.window is not None),
            key=lambda request: cast(CycleWindow, request.window),
        )
        self.starts = [cast(CycleWindow, request.window)[0] for request in windowed]
        self.windowed = windowed
        # At most one: requests are a set, and a windowless one is its run alone.
        self.whole = [request for request in requests if request.window is None]

    def holding(self, start: int, end: int) -> List[SpanRequest]:
        held = list(self.whole)
        index = bisect_right(self.starts, start) - 1
        if index >= 0:
            request = self.windowed[index]
            if end <= cast(CycleWindow, request.window)[1]:
                held.append(request)
        return held


@dataclass
class CoreSpans:
    """What `query_core_spans` read: each request's cores, and what the log held."""

    spans: Dict[SpanRequest, Dict[Tuple[int, int], CoreSpan]]
    # Every requested run with at least one paired kernel zone, inside a window or not.
    zoned: Set[DeviceRun]
    # `_ZonePairer.pairing`'s counts per run, for runs where anything failed to pair.
    pairing: Dict[DeviceRun, Dict[str, int]]
    # Kernel rows of a requested run ID that `_whole_number_rows` left out, by run host
    # ID: the slot itself may be what is broken.
    malformed: Dict[int, int]


# One core's RISC on one device: `(PCIe slot, core_x, core_y, RISC processor type)`.
RiscTimeline = Tuple[int, int, int, str]


@dataclass(slots=True)
class ZoneRepeats:
    """One zone's starts on one RISC timeline, and the cycles between them in a run."""

    occurrences: int = 0
    # Runs the zone started in, and those whose zone markers filled the L1 buffer.
    runs: int = 0
    full_runs: int = 0
    intervals: "array[int]" = field(default_factory=lambda: array("q"))


def interval_statistics(
    timelines: Iterable[ZoneRepeats],
) -> Optional[Tuple[float, int, int]]:
    """The median, min and max cycles of some timelines' intervals together."""
    cycles = [
        np.frombuffer(repeats.intervals, dtype=np.int64)
        for repeats in timelines
        if repeats.intervals
    ]
    if not cycles:
        return None
    pooled = np.concatenate(cycles)
    return float(np.median(pooled)), int(pooled.min()), int(pooled.max())


# int64 holds [-2**63, 2**63), and a float holds both ends exactly.
_INT64_END = 2.0**63
_INT64_MAX = np.uint64(2**63 - 1)
# What `_whole_number_rows` leaves out, as the caveats that count it say.
UNREADABLE_NUMBER_REASON = (
    "that is not a whole number or does not fit a 64-bit integer, or a negative cycle "
    "count"
)


# Past this a float no longer holds every whole number, so a column pandas reads as floats
# can hold another cycle count than its cell's.
_FLOAT_EXACT_END = 2.0**53


def _inexact_as_floats(chunk: pd.DataFrame, columns: Sequence[str]) -> bool:
    """Whether a column reads as floats holding a whole number a float cannot: a read of
    fewer of the chunk's rows can read that column as integers, and so differently."""
    for column in columns:
        numbers = pd.to_numeric(chunk[column], errors="coerce")
        if pd.api.types.is_float_dtype(numbers) and bool(
            (numbers.abs() >= _FLOAT_EXACT_END).any()
        ):
            return True
    return False


def _fits_int64(numbers: pd.Series) -> np.ndarray:
    """Whether each cell lies in int64's range, checked in the column's own dtype: read
    as floats, an int64 column's top 512 values would round up to 2**63."""
    if pd.api.types.is_signed_integer_dtype(numbers):
        return np.ones(len(numbers), dtype=bool)
    if pd.api.types.is_unsigned_integer_dtype(numbers):
        return (numbers <= _INT64_MAX).to_numpy()
    # A cell that made the column floats rounded it too, so the top end is a float's.
    values = numbers.to_numpy(dtype=float)
    # NaN fails both comparisons, so a cell that is not a number is left out too.
    return (values >= -_INT64_END) & (values < _INT64_END)


def _is_whole(numbers: pd.Series) -> np.ndarray:
    """Whether each cell is whole, which a cast to int64 would not truncate; inf is, so
    it pairs with `_fits_int64`. tt-metal writes the five whole-number columns as
    integers. #2259"""
    if pd.api.types.is_integer_dtype(numbers):
        return np.ones(len(numbers), dtype=bool)
    values = numbers.to_numpy(dtype=float)
    return np.floor(values) == values


def _whole_number_rows(
    chunk: pd.DataFrame, columns: Sequence[str], *, non_negative: Sequence[str]
) -> Tuple[pd.DataFrame, np.ndarray]:
    """The rows whose ``columns`` hold whole numbers in int64's range, none of
    ``non_negative`` below zero, those columns as int64, and the mask that chose them,
    so each caller counts the rest its own way. Two non-negative values kept differ by
    less than 2**63."""
    numbers = chunk[list(columns)].apply(pd.to_numeric, errors="coerce")
    readable: np.ndarray = np.ones(len(chunk), dtype=bool)
    for column in columns:
        readable &= _fits_int64(numbers[column]) & _is_whole(numbers[column])
    for column in non_negative:
        readable &= (numbers[column] >= 0).to_numpy()
    # A blank cell elsewhere makes pandas read a column as floats; keys stay ints.
    whole = chunk[readable].assign(
        **{column: numbers[column][readable].astype("int64") for column in columns}
    )
    return whole, readable


def _zone_names(chunk: pd.DataFrame) -> pd.Series:
    """Each row's zone name as every zone read compares it."""
    return chunk["zone name"].astype(str).str.strip()


@dataclass(slots=True)
class _ZoneOnTimeline:
    """One zone's starts on one RISC timeline, as far as the log has read."""

    repeats: ZoneRepeats
    # A firmware or kernel zone, which neither a full buffer nor a flush cuts.
    reserved: bool
    # The run its starts so far are in, and the last of them kept.
    seq: int = -1
    starts: int = 0
    last_start: Optional[int] = None
    # The other zones' profiler flushes in the run at that start.
    flushes_then: int = 0


@dataclass(slots=True)
class _OpenRun:
    """What a RISC timeline's current run has recorded, as far as the log has read."""

    run_id: int
    # Unique to the run, so one run's zones never pair another's.
    seq: int
    # Run host IDs since the timeline's last kernel start, kept by a pass of every zone:
    # one back again would part a run that a read of one zone does not.
    seen: Optional[Set[int]]
    # Zone markers since the run began or the profiler last flushed, which empties it.
    markers: int = 0
    full: bool = False
    # The profiler's own zones in the run, in all and by name: one taints the next
    # interval of every zone but itself.
    flushes: int = 0
    flushes_by_zone: Dict[str, int] = field(default_factory=dict)
    # The zones that started in the run, which end with it.
    started: List[_ZoneOnTimeline] = field(default_factory=list)

    def close(self) -> None:
        for state in self.started:
            state.repeats.runs += 1
            if self.full and not state.reserved:
                state.repeats.full_runs += 1


@dataclass
class ZoneIntervals:
    """What a read of the device log holds of one zone: its own, or a pass of every
    zone's."""

    timelines: Dict[RiscTimeline, ZoneRepeats]
    # Starts per zone name across the log, for a refusal to list, and whether names past
    # `MAX_COUNTED_ZONE_NAMES` went uncounted; the zone asked for is always counted.
    zone_starts: Counter
    zone_names_capped: bool
    pairing: Dict[str, int]
    # Intervals left out: across one of the profiler's own zones, or out of time order.
    across_flush: int
    out_of_order: int
    # Whether the log holds an accumulate-mode flush, which the per-run count misreads.
    accumulated: bool
    # Whether the log records timestamped data, which shares the buffer with zones.
    timestamped: bool
    # Rows that `_whole_number_rows` left out.
    malformed: int
    # Rows of timelines past `MAX_ZONE_TIMELINES`, which were not followed.
    untracked: int
    # The zone's own starts left out for either reason, which a refusal reports.
    malformed_starts: int
    untracked_starts: int


@dataclass(frozen=True)
class ZoneSummary:
    """What `query_zone_summary` read: one row per zone and RISC, and what the log
    held."""

    zones: List[Dict[str, object]]
    pairing: Dict[str, int]
    # Rows that `_whole_number_rows` left out.
    malformed: int


def _unmatched_starts(open_starts: int, replaced_starts: int) -> int:
    """Starts that never ended: those still open, and those a second start replaced."""
    return open_starts + replaced_starts


def _pairing_counts(
    unmatched_starts: int = 0, unmatched_ends: int = 0, dropped_starts: int = 0
) -> Dict[str, int]:
    """What did not pair, in the shape every zone query answers it."""
    return {
        "unmatched_starts": unmatched_starts,
        "unmatched_ends": unmatched_ends,
        # Non-zero only past `MAX_OPEN_ZONE_STARTS`, which a well-formed capture cannot
        # reach. Reported so a bounded read is never mistaken for a complete one.
        "dropped_starts": dropped_starts,
    }


class _ZonePairer:
    """Pairs each zone start with the end that closes it, under the open-start ceiling.

    Shared by the zone queries so the pairing rule and what it counts cannot drift
    between them. A key names one zone on one physical core, RISC and run; what
    else it holds is the caller's business.
    """

    def __init__(
        self,
        start_token: str,
        end_token: str,
        group: Optional[Callable[[tuple], Hashable]] = None,
    ) -> None:
        self.start_token = start_token
        self.end_token = end_token
        self.open_starts: Dict[tuple, int] = {}
        self.unpaired_ends = 0
        self.dropped_starts = 0
        # Starts that a second start under their key replaced before they ended. #2249
        self.replaced_starts = 0
        # What each count is also kept by, so a caller can read the counts of some
        # keys' groups alone -- one operation's run, say -- rather than the log's.
        self.group = group
        self.unpaired_ends_by: Counter = Counter()
        self.dropped_starts_by: Counter = Counter()
        self.replaced_starts_by: Counter = Counter()

    def offer(self, key: tuple, phase: str, cycles: Union[int, float]) -> Optional[int]:
        """Take one row; return its start's cycles when the row is an end that paired."""
        if phase == self.start_token:
            if key in self.open_starts:
                self.replaced_starts += 1
                if self.group is not None:
                    self.replaced_starts_by[self.group(key)] += 1
            elif len(self.open_starts) >= MAX_OPEN_ZONE_STARTS:
                self.dropped_starts += 1
                if self.group is not None:
                    self.dropped_starts_by[self.group(key)] += 1
                return None
            self.open_starts[key] = int(cycles)
            return None
        if phase != self.end_token:
            return None
        start = self.open_starts.pop(key, None)
        if start is None:
            self.unpaired_ends += 1
            if self.group is not None:
                self.unpaired_ends_by[self.group(key)] += 1
        return start

    def pairing_by_group(self) -> Dict[Hashable, Dict[str, int]]:
        """`pairing`'s counts for each group that has any, without logging them."""
        assert self.group is not None, "constructed without a group"
        open_starts = Counter(self.group(key) for key in self.open_starts)
        groups = (
            set(open_starts)
            | set(self.replaced_starts_by)
            | set(self.unpaired_ends_by)
            | set(self.dropped_starts_by)
        )
        return {
            group: _pairing_counts(
                _unmatched_starts(open_starts[group], self.replaced_starts_by[group]),
                self.unpaired_ends_by[group],
                self.dropped_starts_by[group],
            )
            for group in groups
        }

    def pairing(self, log_file: str) -> Dict[str, int]:
        """What did not pair, in both directions, returned rather than only logged.

        A capture stopped mid-zone leaves *starts* open, which is the truncation
        case, and a capture whose first chunk begins mid-zone leaves ends without
        starts. Either way the figures describe only what paired, and a caller
        cannot see that from the figures themselves.
        """
        pairing = _pairing_counts(
            _unmatched_starts(len(self.open_starts), self.replaced_starts),
            self.unpaired_ends,
            self.dropped_starts,
        )
        if any(pairing.values()):
            logger.info(
                "%s: %d zone starts and %d ends did not pair; %d starts dropped "
                "at the open-zone ceiling",
                log_file,
                pairing["unmatched_starts"],
                pairing["unmatched_ends"],
                pairing["dropped_starts"],
            )
        return pairing


class _ZoneReader:
    """One zone's starts, followed run by run on each RISC timeline."""

    def __init__(self, zone: str, start_token: str, end_token: str) -> None:
        self.zone = zone
        self.reserved = zone.endswith(RESERVED_ZONE_SUFFIXES)
        # A firmware zone starts before the kernel start that opens its run, so it pairs
        # by run host ID; any other zone pairs within its own run.
        self.firmware = zone.endswith(FIRMWARE_ZONE_SUFFIX)
        self.start_token = start_token
        self.pairer = _ZonePairer(start_token, end_token)
        self.timelines: Dict[RiscTimeline, _ZoneOnTimeline] = {}
        self.across_flush = 0
        self.out_of_order = 0
        self.kept_intervals = 0

    def take(
        self, timeline: RiscTimeline, run: _OpenRun, phase: str, cycles: int
    ) -> None:
        """One of the zone's rows, in ``run`` on ``timeline``."""
        key = (timeline, run.run_id if self.firmware else run.seq)
        self.pairer.offer(key, phase, cycles)
        if phase != self.start_token:
            return
        state = self.timelines.get(timeline)
        if state is None:
            state = self.timelines[timeline] = _ZoneOnTimeline(
                ZoneRepeats(), self.reserved
            )
        state.repeats.occurrences += 1
        if state.seq != run.seq:
            state.seq, state.starts, state.last_start = run.seq, 0, None
        if not state.starts:
            run.started.append(state)
        state.starts += 1
        if state.last_start is not None and cycles < state.last_start:
            self.out_of_order += 1
            return
        flushes = (
            0 if self.reserved else run.flushes - run.flushes_by_zone.get(self.zone, 0)
        )
        if state.last_start is not None:
            if flushes > state.flushes_then:
                self.across_flush += 1
            else:
                state.repeats.intervals.append(cycles - state.last_start)
                self.kept_intervals += 1
        state.flushes_then = flushes
        state.last_start = cycles


@dataclass
class ZoneIntervalPass:
    """What one pass of the device log followed of its zones, which `intervals` reads
    any zone's `ZoneIntervals` from."""

    zone_starts: Counter
    zone_names_capped: bool
    # Names on rows that neither start nor end a zone, which join only their own zone's
    # read, so a pass of every zone leaves those zones to be read alone.
    read_alone: Set[str]
    accumulated: bool
    timestamped: bool
    # Rows `_whole_number_rows` left out: kernel starts and other zones' markers, which
    # every zone's read keeps or every non-reserved zone's does, and the rest by name.
    unreadable_kernel_starts: int
    unreadable_markers: int
    unreadable_others: Counter
    unreadable_starts: Counter
    untracked: int
    untracked_starts: int
    # Each zone the pass followed, read when the pass ended.
    followed: Dict[str, ZoneIntervals] = field(default_factory=dict)

    def intervals(self, zone: str) -> Optional[ZoneIntervals]:
        """``zone`` as `query_zone_intervals` reads it, or None where it must be read
        alone."""
        if zone in self.read_alone:
            return None
        found = self.followed.get(zone)
        return found if found is not None else self._read(zone, None)

    def _read(self, zone: str, reader: Optional[_ZoneReader]) -> ZoneIntervals:
        reserved = zone.endswith(RESERVED_ZONE_SUFFIXES)
        if reader is None:
            timelines: Dict[RiscTimeline, ZoneRepeats] = {}
            pairing = _pairing_counts()
            across_flush = out_of_order = 0
        else:
            timelines = {
                timeline: state.repeats for timeline, state in reader.timelines.items()
            }
            pairing = reader.pairer.pairing(DeviceLogProfilerQueries.DEVICE_LOG_FILE)
            across_flush, out_of_order = reader.across_flush, reader.out_of_order
        return ZoneIntervals(
            timelines=timelines,
            zone_starts=self.zone_starts,
            zone_names_capped=self.zone_names_capped,
            pairing=pairing,
            across_flush=across_flush,
            out_of_order=out_of_order,
            accumulated=self.accumulated and not reserved,
            timestamped=self.timestamped and not reserved,
            # The rows the zone's own read keeps, as `_zone_interval_pass` picks them.
            malformed=self.unreadable_kernel_starts
            + (0 if reserved else self.unreadable_markers)
            + self.unreadable_others[zone],
            untracked=self.untracked,
            malformed_starts=self.unreadable_starts[zone],
            untracked_starts=self.untracked_starts,
        )

    def _follow(self, readers: Dict[str, _ZoneReader]) -> "ZoneIntervalPass":
        """Read each zone the pass followed, so none of its readers is kept."""
        self.followed = {
            name: self._read(name, reader) for name, reader in readers.items()
        }
        return self


def _past_what_a_pass_holds(
    readers: Dict[str, "_ZoneReader"], read_alone: Set[str]
) -> Optional[str]:
    """Why a pass of every zone holds more than it may, or None: in all its zones, no
    more than one zone's read holds at most, and no more intervals than a handle keeps.
    """
    if len(readers) > MAX_COUNTED_ZONE_NAMES:
        return f"the log names more than {MAX_COUNTED_ZONE_NAMES} zones"
    if len(read_alone) > MAX_COUNTED_ZONE_NAMES:
        return (
            f"more than {MAX_COUNTED_ZONE_NAMES} names are on rows that neither start "
            "nor end a zone"
        )
    if sum(len(reader.timelines) for reader in readers.values()) > MAX_ZONE_TIMELINES:
        return f"its zones' timelines total more than {MAX_ZONE_TIMELINES}"
    if (
        sum(len(reader.pairer.open_starts) for reader in readers.values())
        > MAX_OPEN_ZONE_STARTS
    ):
        return f"its zones hold more than {MAX_OPEN_ZONE_STARTS} open starts"
    if (
        sum(reader.kept_intervals for reader in readers.values())
        > MAX_KEPT_ZONE_INTERVALS
    ):
        return f"its zones hold more than {MAX_KEPT_ZONE_INTERVALS} intervals"
    return None


class _Unheld(Exception):
    """A log that one pass of every zone cannot read as each zone's own read would."""

    def __init__(self, reason: str, rows_read: int) -> None:
        super().__init__(reason)
        self.reason = reason
        self.rows_read = rows_read


class ReportArchitectureSource(str, Enum):
    """Where the architecture a report's FLOPs %, DRAM %, bound and available cores are
    worked out for was read. #2528"""

    PERFORMANCE_CSV = "performance_csv"
    DEVICE_LOG = "device_log"
    # Neither the CSV nor the device log names one tt-perf-report knows: Wormhole.
    TT_PERF_REPORT_DEFAULT = "tt_perf_report_default"


def _perf_report_architectures() -> Dict[DeviceArchitecture, str]:
    """The device log's architectures tt-perf-report has a spec for, by its name for
    each. Not a log naming none, which tt-perf-report would read as Wormhole."""
    known: Dict[DeviceArchitecture, str] = {}
    for architecture in DeviceArchitecture:
        if architecture is DeviceArchitecture.UNKNOWN:
            continue
        try:
            spec = perf_report.ArchitectureSpec.from_name(architecture.value)
        except ValueError:
            continue
        known[architecture] = spec.name
    return known


_PERF_REPORT_ARCHITECTURES = _perf_report_architectures()


def _perf_report_architecture(architecture: DeviceArchitecture) -> Optional[str]:
    """tt-perf-report's name for a device log's architecture, or None for one it has no
    spec for: a report naming none is then worked out for its default."""
    return _PERF_REPORT_ARCHITECTURES.get(architecture)


class ReportArchitecture(TypedDict):
    """A report's `architecture`: tt-perf-report's name for it, and where that was
    read, which JSON writes as its value."""

    name: str
    source: ReportArchitectureSource


def _report_architecture(
    csv_architecture: Optional[str], log_architecture: Optional[str]
) -> ReportArchitecture:
    """The architecture tt-perf-report worked a report out for, as it names it, and
    where that was read: the CSV's own, else the device log's, else its default."""
    if csv_architecture is not None:
        source, named = ReportArchitectureSource.PERFORMANCE_CSV, csv_architecture
    elif log_architecture is not None:
        source, named = ReportArchitectureSource.DEVICE_LOG, log_architecture
    else:
        source, named = ReportArchitectureSource.TT_PERF_REPORT_DEFAULT, None
    return {
        "name": perf_report.ArchitectureSpec.from_name(named).name,
        "source": source,
    }


@dataclass(frozen=True)
class _PerformanceReportOptions:
    start_signpost: Optional[str]
    end_signpost: Optional[str]
    print_signposts: bool
    hide_host_ops: bool
    merge_devices: bool
    tracing_mode: bool
    group_by: Optional[str]
    no_stacked_report: bool
    detail_columns: bool
    # Each merged row's per-device row ids, as `device_row_ids`, on rows that stand for
    # more than their own. Opt-in: the agent's registry keeps its reports' dicts per
    # handle and no tool reads them.
    device_row_ids: bool
    # The device log's architecture, as `_perf_report_architecture` names it, for a CSV
    # naming none: an option, so the cache key names it. #2528
    log_architecture: Optional[str]


@dataclass
class _RawCells:
    """The raw CSV's cells a report reads, for the records it keeps. #2333

    Not a dict per record: a report reads a few dozen of a capture's 100+ columns,
    and holding every record whole cost more than the CSV's own text.
    """

    header: List[str]
    has_records: bool
    cells_by_index: Dict[int, Tuple[Optional[str], ...]] = field(default_factory=dict)
    column_slots: Dict[str, int] = field(default_factory=dict)

    def get(self, index: int, column: str) -> Optional[str]:
        """The cell, or None where the record, the column or the cell is missing."""
        cells = self.cells_by_index.get(index)
        slot = self.column_slots.get(column)
        if cells is None or slot is None:
            return None
        return cells[slot]


# Characters read at a time when counting a CSV's lines.
_LINE_COUNT_CHUNK_CHARS = 1 << 20


def _physical_line_count(text_file: IO[str]) -> int:
    """`len(text.strip().split("\\n"))` over the file's text, without holding it.

    Physical lines, not records: a quoted cell spanning lines counts each. That is
    what the report has always counted to refuse a header-only CSV and to skip the
    stacked report for one row, so it stays the count. #2333
    """
    text_file.seek(0)
    newlines = 0
    # Newlines after the last non-whitespace character so far: they count only once
    # more text follows, as `strip()` drops them otherwise.
    trailing_newlines = 0
    started = False
    for chunk in iter(lambda: text_file.read(_LINE_COUNT_CHUNK_CHARS), ""):
        if not started:
            chunk = chunk.lstrip()
            if not chunk:
                continue
            started = True
        content = chunk.rstrip()
        if content:
            newlines += trailing_newlines + content.count("\n")
            trailing_newlines = chunk.count("\n", len(content))
        else:
            trailing_newlines += chunk.count("\n")
    text_file.seek(0)
    return newlines + 1


def _performance_files_missing(
    file_path: Union[str, Path],
) -> PerformanceReportFilesNotFoundException:
    """What a read raises for a performance report whose file isn't there. The path
    stays in the log: hosted error bodies reach untrusted callers."""
    # Debug, not a warning: a tab left open on a swept report asks again on each poll,
    # and the 404 already tells it what happened.
    logger.debug("Performance report file not found: %s", file_path)
    return PerformanceReportFilesNotFoundException()


@contextmanager
def _reading_performance_file(file_path: Union[str, Path]) -> Iterator[None]:
    """Turn the file at `file_path` going missing into `PerformanceReportFilesNotFoundException`.

    Wrap every step that finds, opens or reopens a performance report's file: a hosted
    upload is deleted when its retention ends, and that can land between any two of
    them. Answered with the same 404 as a report that was never loaded, never a 500.
    """
    try:
        yield
    except PerformanceReportFilesNotFoundException:
        raise
    except FileNotFoundError as error:
        raise _performance_files_missing(file_path) from error
    except PerformanceSourceChanged as error:
        # Removing a file changes its ctime, so one deleted while open reads as
        # changed; with nothing left at its path, it is gone, not rewritten.
        if os.path.exists(file_path):
            raise
        raise _performance_files_missing(file_path) from error


class LocalCSVQueryRunner:
    def __init__(
        self,
        file_path: Union[str, Path],
        offset: int = 0,
        max_rows: Optional[int] = None,
        stream: bool = False,
        strip_columns: bool = False,
    ):
        self.file_path = file_path
        self.offset = offset
        # Only safe when the caller wants the first N rows of the file. A query
        # that filters must see every row, or it silently answers from a prefix.
        self.max_rows = max_rows
        # Load the header only and leave the rows to `execute_filtered_query`.
        # A filter still has to see every row, but it does not have to hold them
        # all at once, and the device-log routes are not `@local_only`.
        self.stream = stream
        # Device log headers carry a leading space on every field after the
        # first. Stripping here keeps `self.df` and every chunk consistent.
        self.strip_columns = strip_columns
        self.df: Optional[pd.DataFrame] = None

    def __enter__(self):
        # Load the CSV file
        try:
            with _reading_performance_file(self.file_path):
                self.df = pd.read_csv(
                    self.file_path,
                    skiprows=self.offset,
                    nrows=0 if self.stream else self.max_rows,
                )
        except (pd.errors.EmptyDataError, pd.errors.ParserError) as error:
            raise self._unparseable(error) from error

        if self.strip_columns:
            self.df.columns = self.df.columns.str.strip()
        return self

    def _unparseable(self, error: Exception) -> DataFormatError:
        """A truncated or ragged file is the caller's data, not a server fault.

        `pd.read_csv` raises `EmptyDataError` for a header-only capture and
        `ParserError` for a ragged one. Left to propagate they reach the
        catch-all as a 500 with a traceback, which is both the wrong status and
        a log the caller controls. See #1946.
        """
        return DataFormatError(
            f"{Path(self.file_path).name} could not be parsed: {error}"
        )

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.df = None

    def get_csv_header(self) -> Dict[str, int]:
        if self.df is None:
            raise RuntimeError(
                "DataFrame is not loaded. Ensure the runner is used within a context."
            )
        return {col: idx + 1 for idx, col in enumerate(self.df.columns)}

    def execute_query(
        self,
        columns: Optional[List[str]] = None,
        filters: Optional[CSVFilters] = None,
        as_dict: bool = False,
        limit: Optional[int] = None,
    ) -> CSVQueryResult:
        """
        Executes a query on the loaded DataFrame with optional limit.
        :param columns: List of columns to select.
        :param filters: Dictionary of column-value pairs to filter the rows.
        :param as_dict: Whether to return results as a list of dictionaries.
        :param limit: Maximum number of rows to return.
        :return: List of lists or dictionaries containing the result rows.
        """
        if self.df is None:
            raise RuntimeError(
                "DataFrame is not loaded. Ensure the runner is used within a context."
            )

        if self.stream:
            raise RuntimeError(
                "This runner holds only the header. Use execute_filtered_query()."
            )

        df_filtered = self._apply_filters(self.df, filters)

        # Select specified columns
        if columns:
            result_df = df_filtered[columns]
        else:
            result_df = df_filtered

        # Apply limit if specified
        if limit is not None:
            result_df = result_df.head(limit)

        return self._as_result(result_df, as_dict)

    def execute_filtered_query(
        self,
        filters: CSVFilters,
        columns: Optional[List[str]] = None,
        as_dict: bool = False,
        limit: Optional[int] = None,
    ) -> CSVQueryResult:
        """Filter the file a chunk at a time, holding only what matched.

        `execute_query` filters a frame that is already resident, so its peak
        cost is the whole file plus a copy of every matching row -- on a real
        capture, ~288 MB plus a 200k-row copy to answer with 100 rows. This
        reads `CSV_CHUNK_SIZE` rows at a time and stops as soon as `limit` rows
        have matched, so a zone that matches early never pays for the rest of
        the file. Without a `limit` it still reaches EOF, but only the matches
        accumulate. See #1946.
        """
        frames: List[pd.DataFrame] = []
        collected = 0

        try:
            # Reopened here after `__enter__` read its header.
            with _reading_performance_file(self.file_path):
                chunks = pd.read_csv(
                    self.file_path, skiprows=self.offset, chunksize=CSV_CHUNK_SIZE
                )
                for chunk in chunks:
                    if self.strip_columns:
                        chunk.columns = chunk.columns.str.strip()

                    matched = self._apply_filters(chunk, filters)
                    if limit is not None:
                        matched = matched.head(limit - collected)

                    if not matched.empty:
                        frames.append(matched)
                        collected += len(matched)

                    if limit is not None and collected >= limit:
                        break
        except (pd.errors.EmptyDataError, pd.errors.ParserError) as error:
            raise self._unparseable(error) from error

        if not frames:
            return []

        result_df = pd.concat(frames)
        if columns:
            result_df = result_df[columns]

        return self._as_result(result_df, as_dict)

    @staticmethod
    def _apply_filters(df: pd.DataFrame, filters: Optional[CSVFilters]) -> pd.DataFrame:
        """Narrow `df` to the rows matching every column-value pair."""
        if not filters:
            return df

        for col, value in filters.items():
            if value is None:
                df = df[df[col].isna()]
            else:
                df = df[df[col] == value]

        return df

    @staticmethod
    def _as_result(result_df: pd.DataFrame, as_dict: bool) -> CSVQueryResult:
        """Sanitize NaN to None and shape the rows for the caller."""
        sanitized_df = result_df.applymap(lambda x: None if pd.isna(x) else x)

        if as_dict:
            sanitized_columns = {
                col: col.replace(" ", "_") for col in sanitized_df.columns
            }
            sanitized_df = sanitized_df.copy()
            sanitized_df.rename(columns=sanitized_columns, inplace=True)
            return sanitized_df.to_dict(orient="records")

        return sanitized_df.values.tolist()


class NPEQueries:
    NPE_FOLDER = "npe_viz"
    MANIFEST_FILE = "manifest.json"

    @staticmethod
    def get_npe_manifest(instance: Instance, max_bytes: Optional[int] = None):
        """The parsed manifest, refused past `max_bytes`: unread where its file is past
        it, and by the bytes read where it grew past it since."""
        if not instance.performance_path:
            raise PerformanceReportNotLoadedException()
        file_path = Path(
            instance.performance_path,
            NPEQueries.NPE_FOLDER,
            NPEQueries.MANIFEST_FILE,
        )
        return json.loads(read_capped(file_path, max_bytes, NPEManifestTooLarge))

    @staticmethod
    def get_npe_timeline(
        instance: Instance, filename: str, max_bytes: Optional[int] = None
    ) -> bytes:
        """The trace's JSON, unparsed: the client parses it, and a parse here would
        hold several times its size in memory."""
        if not filename:
            raise ValueError("filename is required")

        if not instance.performance_path:
            raise PerformanceReportNotLoadedException()

        file_path = Path(instance.performance_path, NPEQueries.NPE_FOLDER, filename)
        return read_trace_json(file_path, max_bytes)


class DeviceLogMeta(NamedTuple):
    """What `/api/performance/device-log/meta` serves of the device log's first line."""

    architecture: Optional[str] = None
    frequency: Optional[int] = None
    # Null on captures whose first line names no count, which most older ones are.
    max_cores: Optional[int] = None


# Twice the longest first-line value tt-metal writes, a 32-character RUN_ID, so a
# longer one of a known field is left out rather than filling an answer. #2256
MAX_CAPTURE_FIELD_CHARS = 64
# The fields a device log's first line is known to open with, and the shape of each
# one's value: tt-metal's `writeCSVHeader` writes the first three, and some 2026
# captures a RUN_ID. Anything else on the line is not returned: the line is the
# capture's text, and any `key: value` it held once reached an agent as server-named
# fields, whatever file the log turned out to be.
CAPTURE_FIELD_VALUES: Dict[str, Pattern[str]] = {
    "ARCH": re.compile(r"[A-Za-z0-9_]+"),
    "CHIP_FREQ[MHz]": re.compile(r"[0-9]+(?:\.[0-9]+)?"),
    "Max Compute Cores": re.compile(r"[0-9]+"),
    "RUN_ID": re.compile(r"[A-Za-z0-9_-]+"),
}
# Searched for anywhere on the line, so a missing comma or a leading BOM still reads. A
# number of ten digits or more is no count, rather than an int too long to parse.
_META_FREQUENCY = re.compile(r"CHIP_FREQ\[MHz\]:\s*(\d{1,9})(?!\d)")
_META_MAX_CORES = re.compile(r"Max Compute Cores:\s*(\d{1,9})(?!\d)")
# Read whole or not at all: not from `MY_ARCH:`, nor the start of a name past the bound.
_META_ARCHITECTURE = re.compile(
    rf"(?<!\w)ARCH:\s*(\w{{1,{MAX_CAPTURE_FIELD_CHARS}}})(?![^\s,])"
)
# The meta reads only the first line, and a log with no newline must not be read whole.
_META_LINE_LIMIT = 65536


def parse_device_meta(line: str) -> DeviceLogMeta:
    """The architecture, clock and core count a device log's first line names."""
    architecture = _META_ARCHITECTURE.search(line)
    frequency = _META_FREQUENCY.search(line)
    max_cores = _META_MAX_CORES.search(line)
    return DeviceLogMeta(
        architecture=architecture.group(1) if architecture else None,
        frequency=int(frequency.group(1)) if frequency else None,
        max_cores=int(max_cores.group(1)) if max_cores else None,
    )


def _architecture_of_meta(meta: Optional[DeviceLogMeta]) -> DeviceArchitecture:
    """The architecture a device log's first line names, unknown where it names none
    or there is no log: `architecture_in` and `perf_report_architecture_of` alike."""
    return architecture_of(DeviceLogProfilerQueries.raw_architecture_of(meta))


class DeviceLogProfilerQueries:
    DEVICE_LOG_FILE = "profile_log_device.csv"
    # What the zone queries index, in the order they index it: they read each row
    # by position, so the order is part of the contract.
    _ZONE_COLUMNS = (
        "zone name",
        "RISC processor type",
        "PCIe slot",
        "core_x",
        "core_y",
        "run host ID",
        _CYCLES_COLUMN,
    )
    # The same columns as a set to check a header against. Kept apart from
    # REQUIRED_DEVICE_LOG_COLUMNS because only the zone queries need them; see the
    # comment in `_zone_phase` before folding the two together.
    ZONE_SUMMARY_COLUMNS = frozenset(_ZONE_COLUMNS)
    # The `_ZONE_COLUMNS` the zone readers hold as whole numbers.
    _WHOLE_NUMBER_COLUMNS = (
        "PCIe slot",
        "core_x",
        "core_y",
        "run host ID",
        _CYCLES_COLUMN,
    )
    # Of those, the ones a negative value makes unreadable: the "negative cycle
    # count" of UNREADABLE_NUMBER_REASON.
    _NON_NEGATIVE_COLUMNS = (_CYCLES_COLUMN,)
    # The column that marks a zone's start and end, with its two tokens, in the
    # order one is preferred when a capture has both. Two spellings of the same
    # fact, neither required: a current capture writes `type` as ZONE_START /
    # ZONE_END, and a pre-rename one `zone phase` as begin/end (`PRE_RENAME_HEADER`
    # pins that shape). The agent inventory reads this too, so it never lists a
    # log `core_spread` or `zone_intervals` would refuse.
    ZONE_PHASE_TOKENS: Dict[str, Tuple[str, str]] = {
        "type": ("ZONE_START", "ZONE_END"),
        "zone phase": ("begin", "end"),
    }
    # Only the columns something downstream depends on. Everything else in the
    # file is passed through untouched, because which columns exist varies by
    # producer and gating on them rejects captures that work fine: the segformer
    # demo reports have no "meta data", the smoke fixture has no "run ID", and a
    # current tt-metal adds "trace id" / "trace id counter" that none of the
    # others have.
    REQUIRED_DEVICE_LOG_COLUMNS = [
        "timer_id",  # query_by_timer_id filters on it
        "zone name",  # query_zone_statistics filters on it
        # No query here reads this one. It is the join key back to
        # `ops_perf_results` (#1941), and `PerformanceLog` declares it required,
        # so a capture without it would be served to a client expecting it.
        "run host ID",
    ]
    # Every column `zone_timings` needs: `__enter__` refuses a log without the
    # required ones, and `query_zone_summary` then groups by the rest. The agent
    # inventory checks this set so it never lists a log the tool would refuse.
    ZONE_TIMINGS_COLUMNS = frozenset(REQUIRED_DEVICE_LOG_COLUMNS) | ZONE_SUMMARY_COLUMNS

    # The `type` column's vocabulary, as tt-metal writes it. Deliberately not
    # required -- older captures predate the column -- but pinned here so the
    # fixture tests have one list to check against rather than a copy each.
    # `scripts/smoke_test.py` keeps its own copy because it does not import
    # this package.
    DEVICE_LOG_ENTRY_TYPES = frozenset({"ZONE_START", "ZONE_END", "TS_DATA"})

    def __init__(
        self,
        instance: Instance,
        max_rows: Optional[int] = None,
        stream: bool = False,
    ):
        """Read the device log for ``instance``.

        ``max_rows`` stops `pd.read_csv` short. A real capture is ~724k rows and
        ~288 MB parsed, so a route that only ever serves the first N rows should
        pass it. A route that filters must not: `query_zone_statistics` has to
        see the whole file to know what matched.

        ``stream`` is what such a route passes instead. The header is loaded so
        the columns can still be validated, and `query_zone_statistics` walks
        the rows in chunks rather than holding them. See #1946.
        """
        self.instance = instance
        self.max_rows = max_rows
        self.stream = stream
        self.runner: Optional[LocalCSVQueryRunner] = None

    def __enter__(self):
        """
        Determine the appropriate query runner based on the instance's remote connection.
        """
        if not self.instance.performance_path:
            raise PerformanceReportNotLoadedException()
        self.runner = LocalCSVQueryRunner(
            file_path=Path(self.instance.performance_path).joinpath(
                self.DEVICE_LOG_FILE
            ),
            offset=1,  # Skip the first line for device log files
            max_rows=self.max_rows,
            stream=self.stream,
            # Every field after the first carries a leading space in the header.
            strip_columns=True,
        )

        self.runner.__enter__()

        self._require_columns(self.runner.df)

        return self

    def _require_columns(self, df: pd.DataFrame) -> None:
        """Refuse a capture whose header is missing a column we name.

        Serving a short row is how #1941 went unnoticed: the header used to be
        overwritten positionally, so a file with the right column *count* was
        relabelled rather than rejected.
        """
        missing = [
            column
            for column in self.REQUIRED_DEVICE_LOG_COLUMNS
            if column not in df.columns
        ]
        if missing:
            raise DataFormatError(
                f"{self.DEVICE_LOG_FILE} is missing expected columns: "
                f"{', '.join(missing)}"
            )

    def __exit__(self, exc_type, exc_val, exc_tb):
        """
        Ensure resources are cleaned up when exiting the context.
        """
        if self.runner:
            self.runner.__exit__(exc_type, exc_val, exc_tb)

    def query_by_timer_id(self, timer_id: int, as_dict: bool = False) -> CSVQueryResult:
        """Filter rows by a specific timer_id.

        `timer_id` is an int64 column, so this takes an `int`: comparing it
        against a `str` silently matched nothing.
        """
        if self.runner is None:
            raise RuntimeError(
                "DeviceLogProfilerQueries must be used as a context manager"
            )
        return self.runner.execute_query(
            columns=[],
            filters={"timer_id": timer_id},
            as_dict=as_dict,
        )

    def query_zone_statistics(
        self, zone_name: str, as_dict: bool = False, limit: Optional[int] = None
    ) -> CSVQueryResult:
        """
        Example query: Retrieve statistics for a specific zone name.
        """
        if self.runner is None:
            raise RuntimeError(
                "DeviceLogProfilerQueries must be used as a context manager"
            )
        # Chunked: a single zone matches 200k+ rows on a real capture, and the
        # route is reachable by anyone under SERVER_MODE.
        return self.runner.execute_filtered_query(
            filters={"zone name": zone_name},
            as_dict=as_dict,
            limit=limit,
        )

    @overload
    def get_all_entries(
        self, as_dict: Literal[False] = False, limit: Optional[int] = None
    ) -> List[List[CSVCell]]: ...

    @overload
    def get_all_entries(
        self, as_dict: Literal[True], limit: Optional[int] = None
    ) -> List[Dict[str, CSVCell]]: ...

    def get_all_entries(
        self, as_dict: bool = False, limit: Optional[int] = None
    ) -> CSVQueryResult:
        """
        Fetch all entries from the device log.
        """
        if self.runner is None:
            raise RuntimeError(
                "DeviceLogProfilerQueries must be used as a context manager"
            )
        return self.runner.execute_query(columns=None, as_dict=as_dict, limit=limit)

    @classmethod
    def read_capture_metadata(cls, instance: Instance) -> Dict[str, str]:
        """The `ARCH: …, CHIP_FREQ[MHz]: …` line every device log opens with.

        Only the fields of `CAPTURE_FIELD_VALUES`, each where its value has that
        field's shape and at most `MAX_CAPTURE_FIELD_CHARS` characters, so a key the
        line holds can be missing here. A field the line repeats keeps the first value
        that reads, as `parse_device_meta` does.

        `__enter__` skips the line (`offset=1`) because pandas would read it as a
        header, so the only way to the clock is to read the line directly — and
        without the clock a cycle count cannot be turned into a duration.

        An unreadable file, or a first line that is not UTF-8, gives `{}` rather
        than raising: the clock is then unknown, and callers must treat it so.
        A broken device log must not fail `load_report` for a capture whose ops
        perf CSV is fine. #2184
        """
        if not instance.performance_path:
            raise PerformanceReportNotLoadedException()
        path = Path(instance.performance_path, cls.DEVICE_LOG_FILE)
        try:
            with open(path, "rb") as handle:
                raw = handle.readline(_META_LINE_LIMIT)
                first_line = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return {}

        fields = first_line.split(",")
        if len(raw) == _META_LINE_LIMIT and not raw.endswith(b"\n"):
            # The read stopped inside the line, so its last field may be cut short:
            # a clock cut from 1000 to 10 still has a clock's shape.
            fields = fields[:-1]
        metadata: Dict[str, str] = {}
        for field in fields:
            key, separator, value = field.partition(":")
            key, value = key.strip(), value.strip()
            shape = CAPTURE_FIELD_VALUES.get(key)
            if (
                not separator
                or shape is None
                or key in metadata
                or len(value) > MAX_CAPTURE_FIELD_CHARS
                or shape.fullmatch(value) is None
            ):
                continue
            metadata[key] = value
        return metadata

    def _zone_phase(self, purpose: str) -> Tuple[Optional[str], str, str]:
        """Check the columns the zone queries index, and pick the phase spelling.

        Returns the column that marks a zone's start and end with its two tokens,
        or `(None, "", "")` for a capture that marks neither.
        """
        if self.runner is None:
            raise RuntimeError(
                "DeviceLogProfilerQueries must be used as a context manager"
            )

        # Checked here rather than added to `REQUIRED_DEVICE_LOG_COLUMNS`: that
        # list gates every route, and its comment records that gating on columns
        # a query does not read rejects captures which work fine. These are the
        # ones the zone queries index, so a capture missing one fails here with a
        # reason instead of a `KeyError` mid-parse.
        available = set(self.runner.df.columns if self.runner.df is not None else [])
        missing = sorted(self.ZONE_SUMMARY_COLUMNS - available)
        if missing:
            raise DataFormatError(
                f"{self.DEVICE_LOG_FILE} cannot be {purpose}; missing: "
                f"{', '.join(missing)}"
            )

        # Reading only `type` counted a pre-rename begin *and* its end as two
        # occurrences and discarded the duration between them -- one invocation
        # reported as two, which is worse than reporting none.
        for column, (start_token, end_token) in self.ZONE_PHASE_TOKENS.items():
            if column in available:
                return column, start_token, end_token
        return None, "", ""

    def _required_zone_phase(self, purpose: str, needs: str) -> Tuple[str, str, str]:
        """`_zone_phase` for a query that cannot read a log without one: ``needs`` says
        what the log then lacks."""
        phase_column, start_token, end_token = self._zone_phase(purpose)
        if phase_column is None:
            raise DataFormatError(
                f"{self.DEVICE_LOG_FILE} marks no zone starts or ends (neither a "
                f"`type` nor a `zone phase` column), so {needs}"
            )
        return phase_column, start_token, end_token

    def _zone_chunks(self, columns: List[str]) -> Iterator[pd.DataFrame]:
        """The log in `CSV_CHUNK_SIZE` chunks, holding only ``columns``.

        A parse failure surfaces while iterating, so it is turned into the
        runner's `DataFormatError` here rather than in each caller's loop.
        """
        runner = self.runner
        assert runner is not None, "checked by `_zone_phase`"
        wanted = set(columns)
        try:
            # Reopened for each pass, after `__enter__` read its header. Closed as the
            # generator is, so a read given up partway leaves no file open.
            with (
                _reading_performance_file(runner.file_path),
                pd.read_csv(
                    runner.file_path,
                    skiprows=runner.offset,
                    chunksize=CSV_CHUNK_SIZE,
                    # The header carries a leading space on every field after the
                    # first, so the names are matched stripped.
                    usecols=lambda name: name.strip() in wanted,
                ) as chunks,
            ):
                for chunk in chunks:
                    chunk.columns = chunk.columns.str.strip()
                    yield chunk
        except (pd.errors.EmptyDataError, pd.errors.ParserError) as error:
            raise runner._unparseable(error) from error

    @classmethod
    def device_log_path(cls, instance: Instance) -> Optional[Path]:
        """`device_log_in` the report's folder."""
        return cls.device_log_in(instance.performance_path)

    @classmethod
    def device_log_in(cls, performance_path: Optional[str]) -> Optional[Path]:
        """The device log in the report folder `performance_path`, or None where it has
        none: a directory is none."""
        if not performance_path:
            return None
        path = Path(performance_path, cls.DEVICE_LOG_FILE)
        return path if path.is_file() else None

    @classmethod
    def read_device_meta(cls, instance: Instance) -> Optional[DeviceLogMeta]:
        """`read_device_meta_in` the report's folder."""
        return cls.read_device_meta_in(instance.performance_path)

    @classmethod
    def read_device_meta_in(
        cls, performance_path: Optional[str]
    ) -> Optional[DeviceLogMeta]:
        """The device log's first line as `/api/performance/device-log/meta` reads it,
        or None where the report folder `performance_path` has no device log.

        The route and the agent's flags read the device's core count through this one
        reader, so they cannot disagree about a device. Decoded leniently: a stray byte
        anywhere in the first block of the file must not cost the line.
        """
        path = cls.device_log_in(performance_path)
        if path is None:
            return None
        with (
            _reading_performance_file(path),
            open(path, "r", encoding="utf-8", errors="ignore") as handle,
        ):
            return parse_device_meta(handle.readline(_META_LINE_LIMIT).strip())

    @classmethod
    def architecture(cls, instance: Instance) -> DeviceArchitecture:
        """`architecture_in` the report's folder."""
        return cls.architecture_in(instance.performance_path)

    @classmethod
    def architecture_in(cls, performance_path: Optional[str]) -> DeviceArchitecture:
        """The architecture the device log in the report folder `performance_path`
        names, unknown where it names none or cannot be read; the counters route and
        the agent name fill hints for it alike."""
        try:
            meta = cls.read_device_meta_in(performance_path)
        except OSError:
            meta = None
        return _architecture_of_meta(meta)

    @staticmethod
    def raw_architecture_of(meta: Optional[DeviceLogMeta]) -> Optional[str]:
        """The architecture a device log's first line names, as it spells it, or None:
        not tt-perf-report's name for it, which `perf_report_architecture_of` gives."""
        return meta.architecture if meta is not None else None

    @classmethod
    def perf_report_architecture(cls, instance: Instance) -> Optional[str]:
        """`perf_report_architecture_in` the report's folder."""
        return cls.perf_report_architecture_in(instance.performance_path)

    @classmethod
    def perf_report_architecture_in(
        cls, performance_path: Optional[str]
    ) -> Optional[str]:
        """tt-perf-report's name for the architecture the device log in the report
        folder `performance_path` names, which a CSV naming none is worked out for, or
        None.

        The one reader of it every key of the report is built from: the route's, the
        prebuild's and the agent's. #2528
        """
        return _perf_report_architecture(cls.architecture_in(performance_path))

    @staticmethod
    def perf_report_architecture_of(meta: Optional[DeviceLogMeta]) -> Optional[str]:
        """`perf_report_architecture` of a first line the caller has read already."""
        return _perf_report_architecture(_architecture_of_meta(meta))

    @classmethod
    def clock_mhz(cls, instance: Instance) -> Optional[int]:
        """`clock_of` the device log's first line."""
        return cls.clock_of(cls.read_device_meta(instance))

    @staticmethod
    def clock_of(meta: Optional[DeviceLogMeta]) -> Optional[int]:
        """The device clock a device log's first line names, or None where it names none.

        A zero clock is none: no cycle count can be read as time against it. The
        agent's inventory, `core_spread` and `zone_intervals` all ask this, so each
        tool is listed exactly when it can read cycles as time.
        """
        return meta.frequency if meta is not None and meta.frequency else None

    def query_zone_summary(self) -> ZoneSummary:
        """Aggregate the whole log into one row per (zone, RISC).

        The two existing zone queries both need you to already know the zone you
        are looking for — `query_zone_statistics` takes a name and
        `query_by_timer_id` takes an id. Nothing answers "what is in this
        capture", which is the first question anyone asks of a log they did not
        produce, so an agent handed this file has no way in.

        Durations come from pairing each `ZONE_START` with the `ZONE_END` that
        closes it on the same physical core, RISC and run. The open starts are
        held in a dict rather than the rows, so a pair split across two chunks
        still matches and peak memory tracks concurrently-open zones (tens)
        rather than the file (~288 MB, ~724k rows). Cycles are a per-core
        counter, so a difference is only meaningful within one core — which is
        what the pairing key has to guarantee.

        A core is `(PCIe slot, core_x, core_y)`, not `(core_x, core_y)`: the two
        captures in `reports/` span 32 and 8 slots, so coordinates alone collide
        across devices and one device's start would close against another's end.

        Returns a `ZoneSummary`: the rows, a count of what did not pair, and how
        many rows `_whole_number_rows` left out. A truncated capture leaves starts
        open, which is invisible in a total that reports only what matched.
        """
        phase_column, start_token, end_token = self._zone_phase("summarised by zone")

        occurrences: Dict[tuple, int] = defaultdict(int)
        cycle_totals: Dict[tuple, int] = defaultdict(int)
        cores_seen: Dict[tuple, set] = defaultdict(set)
        zone_keys: List[tuple] = []
        pairer = _ZonePairer(start_token, end_token)

        columns = list(self._ZONE_COLUMNS) + ([phase_column] if phase_column else [])
        malformed = 0

        # No `_inexact_as_floats` guard, which keeps the all-zones interval pass equal to
        # its one-zone reads: no other read has to agree with this one.
        for chunk in self._zone_chunks(columns):
            names = _zone_names(chunk)
            named = (names != "") & (names != "nan")
            # Read as the other zone queries read them, so all three apply the same rule;
            # each counts the rows it would have used. #2258
            chunk, readable = _whole_number_rows(
                (chunk if named.all() else chunk[named]).assign(
                    **{"zone name": names[named]}
                ),
                self._WHOLE_NUMBER_COLUMNS,
                non_negative=self._NON_NEGATIVE_COLUMNS,
            )
            malformed += int((~readable).sum())
            # Zipped column-wise rather than `itertuples`, which renames any
            # field that is not a valid identifier -- "zone name" arrives as
            # `_1` and every lookup by name silently misses.
            for values in zip(*(chunk[column].tolist() for column in columns)):
                zone = values[0]
                risc = str(values[1]).strip()
                cycles = values[6]
                phase = str(values[7]).strip() if phase_column else ""

                zone_key = (zone, risc)
                if zone_key not in cores_seen:
                    zone_keys.append(zone_key)
                # Slot included: coordinates repeat on every device.
                core = (values[2], values[3], values[4])
                cores_seen[zone_key].add(core)

                if not phase_column:
                    occurrences[zone_key] += 1
                    continue

                start = pairer.offer((zone, risc, core, values[5]), phase, cycles)
                if start is None:
                    continue

                occurrences[zone_key] += 1
                # TODO(#2312): an end recorded before its start still totals negative.
                cycle_totals[zone_key] += cycles - start

        summary = []
        for zone, risc in zone_keys:
            zone_key = (zone, risc)
            count = occurrences[zone_key]
            total_cycles = cycle_totals[zone_key]
            summary.append(
                {
                    "zone": zone,
                    "risc": risc,
                    "occurrences": count,
                    "cores": len(cores_seen[zone_key]),
                    "total_cycles": total_cycles if phase_column else None,
                    "mean_cycles": (
                        round(total_cycles / count, 1)
                        if phase_column and count
                        else None
                    ),
                }
            )

        # Costliest first: the reason to ask is to find where the time went. A
        # capture with neither boundary column has no durations to sort on, so it
        # falls back to the count.
        summary.sort(
            key=lambda entry: (
                int(entry["total_cycles"] or 0),
                int(entry["occurrences"] or 0),
            ),
            reverse=True,
        )

        return ZoneSummary(
            zones=summary,
            pairing=pairer.pairing(self.DEVICE_LOG_FILE),
            malformed=malformed,
        )

    def query_core_spans(self, requests: Set[SpanRequest]) -> CoreSpans:
        """Each core's kernel zones for the given perf rows' runs and windows.

        A perf row's `GLOBAL CALL COUNT` is the `run host ID` of its zones, and its
        `DEVICE ID` is their `PCIe slot`. Keying on both keeps one device's cores
        apart from another's, whose cycle counters are not comparable. Neither
        tells a traced op's replays apart, nor one capture's run from another's
        that reused its call counts, so a request with a firmware window takes
        only the zones inside it: that reproduces tt-metal's per-core figures on
        traced captures, and a log beside another run's perf CSV leaves the
        window empty.

        Rows of other runs are dropped a chunk at a time before pairing, so the
        open starts held are only the requested runs'. Pairing counts are kept per
        run, so a caller reads only its own operations'. A kernel row whose slot,
        core or cycles `_whole_number_rows` cannot read is left out and counted
        rather than failing every operation's read.
        """
        # Spread is a spread of durations, and without a phase there are none.
        phase_column, start_token, end_token = self._required_zone_phase(
            "split into per-core kernel spans", "it holds no kernel durations"
        )

        spans: Dict[SpanRequest, Dict[Tuple[int, int], CoreSpan]] = {
            request: {} for request in requests
        }
        by_run: Dict[DeviceRun, List[SpanRequest]] = defaultdict(list)
        for request in requests:
            by_run[request.run].append(request)
        lookup = {run: _RunRequests(wanted) for run, wanted in by_run.items()}
        zoned: Set[DeviceRun] = set()
        malformed: Counter = Counter()
        run_ids = {run_id for run_id, _ in by_run}
        # The key ends `(…, slot, x, y, run_id)`; its run is the run ID and slot.
        pairer = _ZonePairer(
            start_token, end_token, group=lambda key: (key[-1], key[2])
        )
        columns = list(self._ZONE_COLUMNS) + [phase_column]

        for chunk in self._zone_chunks(columns):
            # A run cell that is not a number makes pandas read the chunk's run IDs
            # as strings, which match no requested run, so they are read as numbers
            # first: the stray cell, not its chunk, is what is left out.
            chunk = chunk.assign(
                **{"run host ID": pd.to_numeric(chunk["run host ID"], errors="coerce")}
            )
            # The run filter first: it is a numeric hash test, and it leaves the
            # string work below the requested runs' rows.
            chunk = chunk[chunk["run host ID"].isin(run_ids)]
            # BRISC-, NCRISC- and TRISC-KERNEL: the firmware zones wrap them, and
            # tt-metal's per-core figures read the kernels.
            chunk = chunk[_zone_names(chunk).str.endswith(KERNEL_ZONE_SUFFIX)]
            whole, readable = _whole_number_rows(
                chunk,
                self._WHOLE_NUMBER_COLUMNS,
                non_negative=self._NON_NEGATIVE_COLUMNS,
            )
            if not readable.all():
                malformed.update(chunk["run host ID"][~readable].astype(int).tolist())
            chunk = whole
            for zone, risc, slot, x, y, run_id, cycles, phase in zip(
                *(chunk[column].tolist() for column in columns)
            ):
                run = (run_id, slot)
                wanted = lookup.get(run)
                if wanted is None:
                    continue
                risc = str(risc).strip()
                start = pairer.offer(
                    (str(zone).strip(), risc, slot, x, y, run_id),
                    str(phase).strip(),
                    cycles,
                )
                if start is None:
                    continue
                end = cycles
                zoned.add(run)
                for request in wanted.holding(start, end):
                    cores = spans[request]
                    span = cores.setdefault((x, y), CoreSpan(start, end, {}))
                    span.add(risc, start, end)

        pairer.pairing(self.DEVICE_LOG_FILE)
        return CoreSpans(
            spans=spans,
            zoned=zoned,
            pairing=cast(Dict[DeviceRun, Dict[str, int]], pairer.pairing_by_group()),
            malformed=dict(malformed),
        )

    def query_zone_intervals(self, zone: str) -> ZoneIntervals:
        """Cycles from each start of ``zone`` to its next in one run, per RISC timeline.

        tt-metal writes each RISC's markers in time order, so a run ends as its rows
        arrive: at a kernel start, which also parts a traced op's replays, or a new run
        host ID. The trace columns are not read: they can change partway through a run.
        """
        read = self._zone_interval_pass(zone).intervals(zone)
        assert read is not None, "only a pass of every zone leaves one to be read alone"
        return read

    def query_every_zone_intervals(self) -> Optional[ZoneIntervalPass]:
        """Every zone as `query_zone_intervals` reads it, from one pass, or None for a
        log that pass cannot hold. #2248

        A row of one zone can part a run another zone's read never sees, so the pass
        refuses a run host ID that comes back on a timeline before a kernel start.
        """
        try:
            return self._zone_interval_pass(None)
        except _Unheld as unheld:
            logger.info(
                "%s: one pass of every zone gave up in its first %d rows, as %s; "
                "each zone is read alone",
                self.DEVICE_LOG_FILE,
                unheld.rows_read,
                unheld.reason,
            )
            return None

    def _zone_interval_pass(self, only: Optional[str]) -> ZoneIntervalPass:
        """Follow ``only``, or every zone, through the rows its read keeps."""
        phase_column, start_token, end_token = self._required_zone_phase(
            "read for zone intervals", "no zone start can be told apart"
        )
        every = only is None
        columns = list(self._ZONE_COLUMNS) + [phase_column]
        # Each kept row's flags ride beside its cells, named apart from any log column.
        row_columns = [*columns, "_kernel_start", "_marker", "_flush"]

        readers: Dict[str, _ZoneReader] = {}
        if only is not None:
            readers[only] = _ZoneReader(only, start_token, end_token)
        # Nothing counts markers for a zone the cap never cuts.
        count_markers = every or not readers[cast(str, only)].reserved
        open_runs: Dict[RiscTimeline, _OpenRun] = {}
        seqs = itertools.count()
        zone_starts: Counter = Counter()
        read_alone: Set[str] = set()
        unreadable_others: Counter = Counter()
        unreadable_starts: Counter = Counter()
        unreadable_kernel_starts = unreadable_markers = untracked = untracked_starts = 0
        accumulated = timestamped = zone_names_capped = False
        rows_read = 0

        def unheld(reason: str) -> _Unheld:
            return _Unheld(reason, rows_read)

        for chunk in self._zone_chunks(columns):
            rows_read += len(chunk)
            names = _zone_names(chunk)
            phases = chunk[phase_column].astype(str).str.strip()
            starts = phases == start_token
            starts_or_ends = starts | (phases == end_token)
            timestamped = timestamped or bool(
                phases.str.startswith(TIMESTAMPED_PHASE_PREFIX).any()
            )
            for name, count in names[starts].value_counts().items():
                if (
                    name == only
                    or name in zone_starts
                    or len(zone_starts) < MAX_COUNTED_ZONE_NAMES
                ):
                    zone_starts[name] += count
                elif every:
                    raise unheld(
                        f"the log starts more than {MAX_COUNTED_ZONE_NAMES} zones"
                    )
                else:
                    zone_names_capped = True
            # Firmware and kernel zones have slots of their own, outside the L1 cap.
            reserved = names.str.endswith(RESERVED_ZONE_SUFFIXES)
            kernel_starts = names.str.endswith(KERNEL_ZONE_SUFFIX) & starts
            markers = ~reserved & starts_or_ends
            flushes = markers & names.str.startswith(PROFILER_ZONE_PREFIX)
            accumulated = accumulated or bool(
                (flushes & names.isin(ACCUMULATE_FLUSH_ZONES)).any()
            )
            if every:
                read_alone.update(names[~starts_or_ends].unique().tolist())
                kept = starts_or_ends
            else:
                kept = kernel_starts | (names == only)
                if count_markers:
                    kept = kept | markers
            chunk = chunk[kept].assign(
                **{
                    "zone name": names[kept],
                    "RISC processor type": chunk["RISC processor type"][kept]
                    .astype(str)
                    .str.strip(),
                    phase_column: phases[kept],
                    "_kernel_start": kernel_starts[kept],
                    "_marker": markers[kept],
                    "_flush": flushes[kept],
                }
            )

            if every and _inexact_as_floats(chunk, self._WHOLE_NUMBER_COLUMNS):
                raise unheld("a chunk reads as floats past what they hold exactly")
            whole, readable = _whole_number_rows(
                chunk,
                self._WHOLE_NUMBER_COLUMNS,
                non_negative=self._NON_NEGATIVE_COLUMNS,
            )
            if not readable.all():
                unreadable = ~readable
                kernel = chunk["_kernel_start"].to_numpy(dtype=bool)
                marker = chunk["_marker"].to_numpy(dtype=bool)
                unreadable_kernel_starts += int((unreadable & kernel).sum())
                unreadable_markers += int((unreadable & marker).sum())
                unreadable_names = chunk["zone name"]
                unreadable_others.update(
                    unreadable_names[unreadable & ~kernel & ~marker].tolist()
                )
                unreadable_starts.update(
                    unreadable_names[
                        unreadable & (chunk[phase_column] == start_token).to_numpy()
                    ].tolist()
                )
            chunk = whole

            for (
                name,
                risc,
                slot,
                x,
                y,
                run_id,
                cycles,
                phase,
                kernel_start,
                marker,
                flush,
            ) in zip(*(chunk[column].tolist() for column in row_columns)):
                timeline = (slot, x, y, risc)
                run = open_runs.get(timeline)
                if run is None:
                    if len(open_runs) >= MAX_ZONE_TIMELINES:
                        if every:
                            raise unheld(
                                f"the log has more than {MAX_ZONE_TIMELINES} core-RISC "
                                "timelines"
                            )
                        untracked += 1
                        untracked_starts += name == only and phase == start_token
                        continue
                    run = open_runs[timeline] = _OpenRun(
                        run_id, next(seqs), seen={run_id} if every else None
                    )
                elif run.run_id != run_id or kernel_start:
                    seen = run.seen
                    if seen is not None:
                        if kernel_start:
                            seen = set()
                        elif run_id in seen:
                            raise unheld(
                                "a run host ID comes back on a timeline before its "
                                "next kernel start"
                            )
                        seen.add(run_id)
                    run.close()
                    run = open_runs[timeline] = _OpenRun(run_id, next(seqs), seen=seen)

                if flush:
                    run.markers = 0
                    run.flushes += 1
                    run.flushes_by_zone[name] = run.flushes_by_zone.get(name, 0) + 1
                elif marker:
                    run.markers += 1
                    run.full = run.full or run.markers >= L1_ZONE_MARKER_CAPACITY
                reader = readers.get(name)
                if reader is None:
                    if not every or not name:
                        continue
                    reader = readers[name] = _ZoneReader(name, start_token, end_token)
                reader.take(timeline, run, phase, cycles)

            if every:
                past = _past_what_a_pass_holds(readers, read_alone)
                if past is not None:
                    raise unheld(past)

        for run in open_runs.values():
            run.close()
        return ZoneIntervalPass(
            zone_starts=zone_starts,
            zone_names_capped=zone_names_capped,
            read_alone=read_alone,
            accumulated=accumulated,
            timestamped=timestamped,
            unreadable_kernel_starts=unreadable_kernel_starts,
            unreadable_markers=unreadable_markers,
            unreadable_others=unreadable_others,
            unreadable_starts=unreadable_starts,
            untracked=untracked,
            untracked_starts=untracked_starts,
        )._follow(readers)

    @staticmethod
    def get_raw_csv(instance: Instance):
        if not instance.performance_path:
            raise PerformanceReportNotLoadedException()
        file_path = Path(
            instance.performance_path, DeviceLogProfilerQueries.DEVICE_LOG_FILE
        )
        with _reading_performance_file(file_path), open(file_path, "r") as f:
            return f.read()


class OpsPerformanceQueries:
    PERF_RESULTS_PREFIX = "ops_perf_results"

    def __init__(self, instance: Instance):
        """
        Initialize the performance profiler with a instance object.
        """
        self.instance = instance
        self.runner: Optional[LocalCSVQueryRunner] = None

    def __enter__(self):
        """

        :return:
        """
        file_path = OpsPerformanceQueries.get_local_ops_perf_file_path(self.instance)
        self.runner = LocalCSVQueryRunner(file_path=file_path, offset=0)
        self.runner.__enter__()
        self.runner.df.columns = self.runner.df.columns.str.strip()

        return self

    @staticmethod
    def get_local_ops_perf_file_path(instance):
        if not instance.performance_path:
            raise PerformanceReportNotLoadedException()
        performance_path = Path(instance.performance_path)

        # A file can be listed, then gone before its time is read.
        with _reading_performance_file(performance_path):
            latest_file = newest_ops_perf_file(performance_path)
        if latest_file is None:
            raise _performance_files_missing(performance_path)
        return str(latest_file)

    @staticmethod
    def get_remote_ops_perf_file_path(instance):
        from ttnn_visualizer.sftp_operations import resolve_file_path

        remote_profile_folder = instance.remote_profile_folder.remotePath
        return resolve_file_path(
            instance.remote_connection,
            f"{remote_profile_folder}/{OpsPerformanceQueries.PERF_RESULTS_PREFIX}*",
        )

    @staticmethod
    def get_raw_csv(instance):
        file_path = OpsPerformanceQueries.get_local_ops_perf_file_path(instance)
        with (
            _reading_performance_file(file_path),
            open_perf_csv(file_path, newline=None) as f,
        ):
            return f.read()

    def __exit__(self, exc_type, exc_val, exc_tb):
        """
        Clean up resources when exiting the context.
        """
        if self.runner:
            self.runner.__exit__(exc_type, exc_val, exc_tb)

    def query_by_op_code(self, op_code: str, as_dict: bool = False) -> CSVQueryResult:
        """
        Query for rows with a specific OP CODE.
        """
        if self.runner is None:
            raise RuntimeError(
                "OpsPerformanceQueries must be used as a context manager"
            )
        return self.runner.execute_query(
            filters={"OP CODE": op_code}, as_dict=as_dict, columns=None
        )

    @overload
    def get_all_entries(
        self, as_dict: Literal[False] = False, limit: Optional[int] = None
    ) -> List[List[CSVCell]]: ...

    @overload
    def get_all_entries(
        self, as_dict: Literal[True], limit: Optional[int] = None
    ) -> List[Dict[str, CSVCell]]: ...

    def get_all_entries(
        self, as_dict: bool = False, limit: Optional[int] = None
    ) -> CSVQueryResult:
        """
        Fetch all entries from the performance log.
        """
        if self.runner is None:
            raise RuntimeError(
                "OpsPerformanceQueries must be used as a context manager"
            )
        return self.runner.execute_query(columns=[], as_dict=as_dict, limit=limit)

    @staticmethod
    def get_all_folders(directory: str) -> List[str]:
        """
        Get a list of all folder names in the specified directory.

        :param directory: Path to the /profiles directory.
        :return: List of folder names.
        """
        try:
            return [
                folder.name for folder in Path(directory).iterdir() if folder.is_dir()
            ]
        except Exception as e:
            raise RuntimeError(f"Error accessing directory: {e}")


def _intern_detail_cells(row: Dict) -> None:
    """Share one copy of each repeated cell: kernel paths repeat across a run's rows."""
    for key in OpsPerformanceReportQueries.DETAIL_COLUMNS:
        value = row.get(key)
        if isinstance(value, str):
            row[key] = sys.intern(value)


class OpsPerformanceReportQueries:
    REPORT_COLUMN_HEADERS = {
        "id": "ID",
        "total_percent": "Total %",
        "bound": "Bound",
        "op_code": "OP Code",
        "device": "Device",
        "device_time": "Device Time",
        "op_to_op_gap": "Op-to-Op Gap",
        "cores": "Cores",
        "dram": "DRAM",
        "dram_percent": "DRAM %",
        "flops": "FLOPs",
        "flops_percent": "FLOPs %",
        "math_fidelity": "Math Fidelity",
        "output_datatype": "Output Datatype",
        "input_0_datatype": "Input 0 Datatype",
        "input_1_datatype": "Input 1 Datatype",
        "dram_sharded": "DRAM Sharded",
        "input_0_memory": "Input 0 Memory",
        "inner_dim_block_size": "Inner Dim Block Size",
        "output_subblock_h": "Output Subblock H",
        "output_subblock_w": "Output Subblock W",
        "global_call_count": "Global Call Count",
        "sub_device_id": "Sub Device ID",
        "available_cores": "Available Cores",
        "op_category": "Op Category",
        "bound_analysis": "Bound Analysis",
        # Blank unless tt-perf-report measured ops overlapping on a partitioned capture (#2240).
        "overlap": "Overlap",
        "advice": "Advice",
        "raw_op_code": "Raw OP Code",
    }

    STACKED_REPORT_COLUMNS = [
        "%",
        "OP Code Joined",
        "Device_Time_Sum_us",
        "Ops_count",
        "Op_Category",
        "Flops_min",
        "Flops_max",
        "Flops_mean",
        "Flops_std",
        "Flops_weighted_mean",
    ]

    STACKED_REPORT_COLUMNS_WITH_DEVICE = [
        "%",
        "OP Code Joined",
        "Device",
        "Device_Time_Sum_us",
        "Ops_count",
        "Op_Category",
        "Flops_min",
        "Flops_max",
        "Flops_mean",
        "Flops_std",
        "Flops_weighted_mean",
    ]

    PASSTHROUGH_COLUMNS = {
        "pm_ideal_ns": "PM IDEAL [ns]",
        "device_kernel_duration": pipeline_stalls.KERNEL_DURATION_COLUMN,
        "brisc_kernel_duration": "DEVICE BRISC KERNEL DURATION [ns]",
        "ncrisc_kernel_duration": "DEVICE NCRISC KERNEL DURATION [ns]",
        "trisc0_kernel_duration": "DEVICE TRISC0 KERNEL DURATION [ns]",
        "trisc1_kernel_duration": "DEVICE TRISC1 KERNEL DURATION [ns]",
        "trisc2_kernel_duration": "DEVICE TRISC2 KERNEL DURATION [ns]",
        "erisc_kernel_duration": "DEVICE ERISC KERNEL DURATION [ns]",
        "device_fw_start_cycle": "DEVICE FW START CYCLE",
        "device_fw_end_cycle": "DEVICE FW END CYCLE",
        "metal_trace_id": "METAL TRACE ID",
        "metal_trace_replay_session_id": "METAL TRACE REPLAY SESSION ID",
    }

    # Raw columns the app does not show, copied only when `detail_columns` asks, so the
    # app's rows keep their size (#2159). The agent tools read them (#2153).
    DETAIL_COLUMNS = {
        "raw_math_fidelity": "MATH FIDELITY",
        "device_kernel_duration_per_core_min": "DEVICE KERNEL DURATION PER CORE MIN [ns]",
        "device_kernel_duration_per_core_max": "DEVICE KERNEL DURATION PER CORE MAX [ns]",
        "device_kernel_duration_per_core_avg": pipeline_stalls.PER_CORE_KERNEL_COLUMN,
        "device_kernel_first_to_last_start": "DEVICE KERNEL FIRST TO LAST START [ns]",
        "device_compute_cb_wait_front": pipeline_stalls.CB_WAIT_COLUMNS[
            pipeline_stalls.CbWaitZone.WAIT_FRONT
        ],
        "device_compute_cb_reserve_back": pipeline_stalls.CB_WAIT_COLUMNS[
            pipeline_stalls.CbWaitZone.RESERVE_BACK
        ],
        # The CSV's own: tt-perf-report's `cores` counts a DRAM-sharded matmul's
        # DRAM-interface workers instead.
        "core_count": pipeline_stalls.CORE_COUNT_COLUMN,
        "dispatch_total_cq_cmd_op_time": "DISPATCH TOTAL CQ CMD OP TIME [ns]",
        "dispatch_go_send_wait_time": "DISPATCH GO SEND WAIT TIME [ns]",
        "compute_kernel_source": hardware_counters.COMPUTE_KERNEL_SOURCE_COLUMN,
        "compute_kernel_hash": "COMPUTE KERNEL HASH",
        "data_movement_kernel_source": "DATA MOVEMENT KERNEL SOURCE",
        "data_movement_kernel_hash": "DATA MOVEMENT KERNEL HASH",
        "pm_compute_ns": "PM COMPUTE [ns]",
        "pm_bandwidth_ns": "PM BANDWIDTH [ns]",
        "pm_fpu_util": "PM FPU UTIL (%)",
        "noc_util": "NOC UTIL (%)",
        "multicast_noc_util": "MULTICAST NOC UTIL (%)",
        "dram_bw_util": "DRAM BW UTIL (%)",
        "dram_bw_util_per_ctrl": "DRAM BW UTIL PER CTRL (%)",
        "eth_bw_util": "ETH BW UTIL (%)",
        "npe_cong_impact": "NPE CONG IMPACT (%)",
    }

    # The raw columns `set_op_type_from_results` and `set_hash_from_results` read: a
    # report reads only the raw columns it names, so one missing here reads as None.
    RAW_ROW_COLUMNS = (
        _OP_TYPE_COLUMN,
        PROGRAM_HASH_COLUMN,
        PROGRAM_CACHE_HIT_COLUMN,
    )

    DEFAULT_START_SIGNPOST = None
    DEFAULT_END_SIGNPOST = None
    DEFAULT_IGNORE_SIGNPOSTS = True
    DEFAULT_PRINT_SIGNPOSTS = True
    DEFAULT_MIN_PERCENTAGE = 0.5
    DEFAULT_ID_RANGE = None
    DEFAULT_LOG_ARCHITECTURE = None
    DEFAULT_NO_ADVICE = False
    DEFAULT_TRACING_MODE = False
    DEFAULT_RAW_OP_CODES = True
    DEFAULT_NO_HOST_OPS = False
    DEFAULT_NO_STACKED_REPORT = False
    DEFAULT_DETAIL_COLUMNS = False
    DEFAULT_DEVICE_ROW_IDS = False
    DEFAULT_NO_STACK_BY_IN0 = True
    DEFAULT_MERGE_DEVICES = True
    DEFAULT_STACKED_CSV_FILE = None  # Stacked report CSV output file
    DEFAULT_NO_SUMMARY = False
    DEFAULT_SUMMARY_FILE = None  # Stacked report output file
    DEFAULT_CLASSIC_COLORS = False  # Colour scheme for plotted stacked report
    DEFAULT_GROUP_BY = None  # Group by method for stacked report

    @classmethod
    def _resolve_report_column_indexes(cls, header):
        header_index_by_name = {
            column_name: index for index, column_name in enumerate(header)
        }
        column_indexes = {}

        # The --csv puts a column's unit in its header ("Device Time [μs]"), so a
        # table name is looked up under the label tt-perf-report writes it with.
        csv_labels = perf_report.report_csv_column_labels
        for column, header_name in cls.REPORT_COLUMN_HEADERS.items():
            column_indexes[column] = header_index_by_name.get(
                csv_labels.get(header_name, header_name)
            )

        return column_indexes

    @classmethod
    def _parse_report_row(cls, column_indexes, row):
        return {
            column: cls._unescape_csv_formula(row[index])
            for column, index in column_indexes.items()
            if index is not None and index < len(row)
        }

    @staticmethod
    def _unescape_csv_formula(value):
        # tt-perf-report prefixes formula-like strings with an apostrophe for CSV safety.
        if (
            isinstance(value, str)
            and len(value) > 1
            and value[0] == "'"
            and value[1] in "=+-@\t\r"
        ):
            return value[1:]
        return value

    @staticmethod
    def read_raw_cells(
        csv_file: IO[str],
        kept_indexes: Set[int],
        columns_for: Callable[[List[str]], Iterable[str]],
    ) -> "_RawCells":
        """The columns `columns_for` picks from the header, for the records at
        `kept_indexes` only. #2333

        Read as `csv.DictReader` reads it, so every cell is the one a dict of its
        row would hold: the header is the first record even when it is blank, blank
        records are skipped and not counted, a short record has `None` past its end,
        and a column named twice is read from the later one.

        A record it can't read, such as one with a cell past `MAX_PERF_CSV_FIELD_CHARS`,
        is a `DataFormatError`, as in every other read of the CSV. #2524
        """
        csv_file.seek(0)
        with readable_csv():
            reader = csv.reader(csv_file)
            header = next(reader, None)
            if header is None:
                return _RawCells(header=[], has_records=False)

            position_by_name = {name: position for position, name in enumerate(header)}
            wanted = [
                name
                for name in dict.fromkeys(columns_for(header))
                if name in position_by_name
            ]
            positions = [position_by_name[name] for name in wanted]
            cells_by_index: Dict[int, Tuple[Optional[str], ...]] = {}
            index = -1
            for record in reader:
                if not record:
                    continue
                index += 1
                if index in kept_indexes:
                    cells_by_index[index] = tuple(
                        record[position] if position < len(record) else None
                        for position in positions
                    )
        return _RawCells(
            header=header,
            has_records=index >= 0,
            cells_by_index=cells_by_index,
            column_slots={name: slot for slot, name in enumerate(wanted)},
        )

    @staticmethod
    def set_op_type_from_results(processed_row, idx, raw_cells: "_RawCells"):
        processed_row["op_type"] = raw_cells.get(idx, _OP_TYPE_COLUMN)
        return processed_row

    @staticmethod
    def cleanup_temp_files(files):
        for file in files:
            if isinstance(file, tempfile._TemporaryFileWrapper):
                file_path = file.name
            else:
                file_path = file
            if os.path.exists(file_path):
                try:
                    os.unlink(file_path)
                    logger.info(f"Deleted temporary file: {file_path}")
                except Exception as e:
                    logger.warning(f"Could not delete temporary file {file_path}: {e}")

    @staticmethod
    def set_hash_from_results(processed_row, idx, raw_cells: "_RawCells"):
        hash_value = raw_cells.get(idx, PROGRAM_HASH_COLUMN)
        processed_row["hash"] = hash_value if hash_value else None

        cache_hit_value = raw_cells.get(idx, PROGRAM_CACHE_HIT_COLUMN)
        if cache_hit_value == "True":
            processed_row["cache_hit"] = True
        elif cache_hit_value == "False":
            processed_row["cache_hit"] = False
        else:
            processed_row["cache_hit"] = None

        return processed_row

    @staticmethod
    def report_source(instance) -> FileSource:
        """The CSV a report would be generated from now, and its identity on disk.

        The newest `ops_perf_results` file, so a capture written later is a
        different source, and so is the same file rewritten in place.
        """
        file_path = OpsPerformanceQueries.get_local_ops_perf_file_path(instance)
        with _reading_performance_file(file_path):
            return FileSource.at(file_path)

    @staticmethod
    def read_sum_profiled(path: str, *, source: Optional[FileSource] = None) -> bool:
        """Whether any op of the CSV at `path` carries a CB wait, which only sum
        profiling writes: read once per file, up to the first such op. A row that can't
        be read before one counts as none; a file that can't be read raises OSError,
        and one that changes during the scan raises PerformanceSourceChanged; neither
        is cached. #2372

        With `source`, checks the pinned CSV under `_reading_performance_file` and
        refuses a change before or during the read as `PerformanceSourceChanged`
        (or `PerformanceReportFilesNotFoundException` if gone).
        """
        if source is None:
            return _sum_profiled(FileSource.at(path))
        with _reading_performance_file(source.path):
            if FileSource.at(source.path) != source:
                raise PerformanceSourceChanged(subject=Path(source.path).name)
            return _sum_profiled(source)

    @staticmethod
    def sum_profiled_or_false_if_unreadable(path: str) -> bool:
        """`read_sum_profiled` for the counters route, of the CSV it read its row from:
        a file gone, unreadable, or changed during the scan can't fail that row's
        counters."""
        try:
            return OpsPerformanceReportQueries.read_sum_profiled(path)
        except (OSError, PerformanceSourceChanged):
            return False

    @classmethod
    def generate_report(cls, instance, **kwargs) -> Dict:
        """Build the performance report afresh; the caller owns the dicts it gets.

        Never cached: holding dicts costs over twice the memory of their JSON. A
        caller that only serialises the report should use `generate_report_json`.
        """
        try:
            return cls.generate_report_strict(instance, **kwargs)
        except DegradedPerformanceReport as degraded:
            return degraded.report

    @classmethod
    def generate_report_strict(
        cls, instance, *, source: Optional[FileSource] = None, **kwargs
    ) -> Dict:
        """`generate_report`, but a report built with swallowed errors is raised.

        `DegradedPerformanceReport` carries it, so a caller that keeps reports
        beyond one request can keep a partial one apart from a healthy one. A caller
        that has pinned the CSV passes it as `source`, which the build refuses if it
        has been rewritten since.

        A CSV naming no architecture is built for `log_architecture` if that key is
        passed, even as None (tt-perf-report's default), and for the device log's if
        it is left out.
        """
        return _generate_performance_report(
            *cls._source_and_options(instance, kwargs, source=source)
        )

    @classmethod
    def generate_report_json(
        cls, instance, *, source: Optional[FileSource] = None, **kwargs
    ) -> bytes:
        """The performance report as JSON, built afresh in this process, from `source`
        as `generate_report_strict` builds it.

        Uncached: the route serves reports through `generate_report_frame`.
        """
        return build_report_json(
            *cls._source_and_options(instance, kwargs, source=source)
        )[0]

    @classmethod
    def generate_report_frame(
        cls,
        instance,
        cache_directory: Path,
        *,
        max_bytes: int,
        source: Optional[FileSource] = None,
        **kwargs,
    ) -> ReportFrame:
        """The performance report as a zstd frame, stored in `cache_directory`, built
        from `source` as `generate_report_strict` builds it.

        A large CSV builds in a child process, once however many requests want it.
        A degraded report is served with no key and never stored, and a build that
        raises stores nothing, though a worker whose builds of it fail or degrade
        twice in a row answers as the second did for a while, if it failed with an
        error the route answers (`perf_report_builder.report_frame`). The frame is
        not decoded here, so a damaged entry surfaces in `decoded_report`.
        #2333

        A signpost range is checked first; see `_range_checked_options`.
        """
        source, options = cls._source_and_options(
            instance, kwargs, range_checked=True, source=source
        )
        return report_frame(
            source,
            options,
            cache_directory,
            entry_key(source, options),
            lambda: build_report_json(source, options),
            max_bytes=max_bytes,
        )

    @classmethod
    def report_entry_key(
        cls, instance, *, source: Optional[FileSource] = None, **kwargs
    ) -> str:
        """The key a healthy report of `instance` built with `kwargs`, from `source` if
        the caller pinned one, is stored under, without building it: what a client's
        cached copy is validated by. `kwargs` are read as `generate_report_strict` reads
        them. Raises as `generate_report_frame` would for a range the report can't
        honour."""
        return entry_key(
            *cls._source_and_options(
                instance, kwargs, range_checked=True, source=source
            )
        )

    @staticmethod
    def prebuild_linked_view(
        performance_path: str, cache_directory: Path, max_bytes: int
    ) -> bool:
        """Start building the view a newly opened report first shows, if large.

        Returns whether a build started; see `start_prebuild`.
        """
        csv_path = newest_ops_perf_file(Path(performance_path))
        if csv_path is None:
            return False
        source = FileSource.at(csv_path)
        options = linked_view_options(performance_path)
        return start_prebuild(
            source,
            options,
            cache_directory,
            entry_key(source, options),
            lambda: build_report_json(source, options),
            max_bytes=max_bytes,
        )

    @classmethod
    def _source_and_options(
        cls,
        instance,
        kwargs: Dict[str, Any],
        range_checked: bool = False,
        source: Optional[FileSource] = None,
    ) -> Tuple[FileSource, _PerformanceReportOptions]:
        """The CSV a report of `instance` is built from, `source` if the caller pinned
        one, and the options it is built and keyed with: `kwargs`, with the device
        log's architecture unless they name one, even None.
        """
        if source is None:
            source = cls.report_source(instance)
        if "log_architecture" not in kwargs:
            kwargs = {
                **kwargs,
                "log_architecture": DeviceLogProfilerQueries.perf_report_architecture(
                    instance
                ),
            }
        if range_checked:
            return source, cls._range_checked_options(source, **kwargs)
        return source, cls._report_options(**kwargs)

    @classmethod
    def _report_options(cls, **kwargs) -> _PerformanceReportOptions:
        return _PerformanceReportOptions(
            start_signpost=kwargs.get("start_signpost", cls.DEFAULT_START_SIGNPOST),
            end_signpost=kwargs.get("end_signpost", cls.DEFAULT_END_SIGNPOST),
            print_signposts=kwargs.get("print_signposts", cls.DEFAULT_PRINT_SIGNPOSTS),
            hide_host_ops=kwargs.get("hide_host_ops", cls.DEFAULT_NO_HOST_OPS),
            merge_devices=kwargs.get("merge_devices", cls.DEFAULT_MERGE_DEVICES),
            tracing_mode=kwargs.get("tracing_mode", cls.DEFAULT_TRACING_MODE),
            group_by=kwargs.get("group_by", cls.DEFAULT_GROUP_BY),
            no_stacked_report=kwargs.get(
                "no_stacked_report", cls.DEFAULT_NO_STACKED_REPORT
            ),
            detail_columns=kwargs.get("detail_columns", cls.DEFAULT_DETAIL_COLUMNS),
            device_row_ids=kwargs.get("device_row_ids", cls.DEFAULT_DEVICE_ROW_IDS),
            log_architecture=kwargs.get(
                "log_architecture", cls.DEFAULT_LOG_ARCHITECTURE
            ),
        )

    @classmethod
    def _range_checked_options(
        cls, source: FileSource, **kwargs
    ) -> _PerformanceReportOptions:
        """`_report_options`, with a signpost range checked against `source` first.

        A range the report can't honour is refused before anything is built or
        looked up, and a report with no signposts keys any range as
        `IGNORED_SIGNPOST_RANGE`. A range on a CSV whose signposts this worker
        doesn't hold is left to its build's child, which checks it the same way. #2620
        """
        options = cls._report_options(**kwargs)
        if not (options.start_signpost or options.end_signpost):
            return options
        record = _held_signposts(source, options.tracing_mode)
        if record is None:
            return options
        return range_checked_against(record, options)

    @classmethod
    def _generate_report_uncached(
        cls, csv_file: IO[str], options: _PerformanceReportOptions
    ):
        """The report of the CSV `csv_file` reads, which must be seekable.

        Read from the file rather than from its text, which held a copy of the
        whole CSV, and a second one split into lines, for the whole build. #2333
        """
        # Validate that we have CSV data with rows
        line_count = _physical_line_count(csv_file)
        logger.info(f"CSV has {line_count} lines (header + data rows)")

        if line_count < 2:
            raise DataFormatError(
                f"CSV must have at least header + 1 data row, got {line_count} lines"
            )

        # Resolved before generating, so a range tt-perf-report would answer from
        # other rows is refused without running it, and the `signposts` list below
        # offers only ranges this accepts.
        resolved_signposts = read_signposts(
            csv_file, options.tracing_mode, read_architecture=True
        )
        check_signpost_range(
            resolved_signposts, options.start_signpost, options.end_signpost
        )
        _check_device_count(resolved_signposts)
        # tt-perf-report reads a CSV's own architecture and takes Wormhole for one
        # naming none, so only then is it given the device log's. #2528
        log_architecture = (
            options.log_architecture
            if resolved_signposts.architecture is None
            else None
        )

        # Determine if we should skip stacked report
        data_row_count = line_count - 1
        no_stacked_report = options.no_stacked_report

        if data_row_count <= 1:
            logger.info("Skipping stacked report generation: insufficient data rows")
            no_stacked_report = True

        # A swallowed failure still returns a report, but one that may only be
        # missing rows by chance (EMFILE, a full temp dir), so it is never stored; a
        # worker serves one again only if the build before it failed or degraded too.
        # A fault in the rows' own data is refused instead (`DataFormatError`); only
        # the optional stacked report degrades for one.
        degraded = False

        try:
            csv_summary_file = tempfile.NamedTemporaryFile(delete=False)
            csv_output_file = tempfile.NamedTemporaryFile(suffix=".csv", delete=False)
            # The perf_report library creates files with format: {csv_summary_name}.csv and {csv_summary_name}.png
            summary_csv_path = f"{csv_summary_file.name}.csv"
            summary_png_path = f"{csv_summary_file.name}.png"
            csv_summary_file.close()
            csv_output_file.close()

            start_signpost = options.start_signpost
            end_signpost = options.end_signpost
            print_signposts = options.print_signposts
            no_host_ops = options.hide_host_ops
            merge_devices = options.merge_devices
            tracing_mode = options.tracing_mode
            group_by = options.group_by

            if start_signpost or end_signpost:
                ignore_signposts = False
            else:
                ignore_signposts = cls.DEFAULT_IGNORE_SIGNPOSTS

            # Only a merged build's `--csv` names any row's device rows.
            read_device_rows = options.device_row_ids and merge_devices
            open_figures = set(plt.get_fignums())
            try:
                with (
                    _stacked_report_plot_skipped(),
                    _perf_report_output_bounded(),
                ):
                    perf_report.generate_perf_report(
                        [csv_file],
                        start_signpost,
                        end_signpost,
                        ignore_signposts,
                        print_signposts,
                        cls.DEFAULT_MIN_PERCENTAGE,
                        cls.DEFAULT_ID_RANGE,
                        log_architecture,
                        csv_output_file.name,
                        cls.DEFAULT_NO_ADVICE,
                        tracing_mode,
                        cls.DEFAULT_RAW_OP_CODES,
                        no_host_ops,
                        cls.DEFAULT_NO_SUMMARY,
                        group_by,
                        cls.DEFAULT_CLASSIC_COLORS,
                        csv_summary_file.name,
                        no_stacked_report,
                        cls.DEFAULT_NO_STACK_BY_IN0,
                        cls.DEFAULT_STACKED_CSV_FILE,
                        not merge_devices,
                    )
            except SystemExit as e:
                # tt-perf-report calls sys.exit(1) on unparseable inputs (e.g. missing
                # DEVICE ID). Convert library exits so the MCP server stays up and the
                # HTTP route returns 422, while letting worker aborts propagate. #2183
                if not _raised_by_perf_report(e):
                    raise
                logger.exception("tt-perf-report exited while loading report")
                # Only a genuine int is echoed: `sys.exit("...")` carries free text.
                exit_code = (
                    e.code
                    if isinstance(e.code, int) and not isinstance(e.code, bool)
                    else None
                )
                raise PerfReportExit(exit_code) from e
            except Exception as e:
                logger.error(f"Error loading report: {e}")
                logger.error(f"Full traceback:\n{traceback.format_exc()}")
                raise DataFormatError(e)
            finally:
                _close_figures_opened_since(open_figures)

            # Each kept row's cells from tt-perf-report, the raw record it came from,
            # and the per-device rows it stands for: the raw CSV is read once these
            # are known, for those records only.
            parsed_rows: List[Tuple[Dict, int, Optional[List[int]]]] = []
            output_failed = False

            try:
                logger.info(f"Processing CSV output file: {csv_output_file.name}")
                if os.path.exists(csv_output_file.name):
                    try:
                        with open(csv_output_file.name, newline="") as csvfile:
                            reader = csv.reader(csvfile, delimiter=",")
                            header = next(reader, None)

                            if not header:
                                logger.warning(
                                    "CSV output file is empty, no report data generated"
                                )
                            else:
                                column_indexes = cls._resolve_report_column_indexes(
                                    header
                                )
                                # Read by itself rather than through
                                # REPORT_COLUMN_HEADERS, which would put the raw cell on
                                # every row, asked for or not.
                                device_row_ids_index = (
                                    header.index(_DEVICE_ROW_IDS_HEADER)
                                    if read_device_rows
                                    and _DEVICE_ROW_IDS_HEADER in header
                                    else None
                                )
                                if read_device_rows and device_row_ids_index is None:
                                    # tt-perf-report writes the column whatever the
                                    # input, so its absence is a version mismatch. The
                                    # frontend falls back to linking only the row the
                                    # merge kept.
                                    logger.warning(
                                        "tt-perf-report wrote no %s column",
                                        _DEVICE_ROW_IDS_HEADER,
                                    )
                                id_index = column_indexes.get("id")
                                for row in reader:
                                    try:
                                        if id_index is None or id_index >= len(row):
                                            raise ValueError(
                                                "Report row is missing its ID"
                                            )

                                        op_id = int(row[id_index])
                                        processed_row = cls._parse_report_row(
                                            column_indexes, row
                                        )
                                        device_row_ids = (
                                            _device_row_ids(row[device_row_ids_index])
                                            if device_row_ids_index is not None
                                            and device_row_ids_index < len(row)
                                            else None
                                        )

                                        if (
                                            "advice" in processed_row
                                            and processed_row["advice"]
                                        ):
                                            processed_row["advice"] = processed_row[
                                                "advice"
                                            ].split(" • ")
                                        else:
                                            processed_row["advice"] = []

                                        parsed_rows.append(
                                            (
                                                processed_row,
                                                op_id - REPORT_ROW_ID_OFFSET,
                                                device_row_ids,
                                            )
                                        )
                                    except (ValueError, IndexError) as e:
                                        # Its start only: a cell can hold
                                        # MAX_PERF_CSV_FIELD_CHARS characters.
                                        logger.error(
                                            "Skipping report row %.40r: %s; "
                                            "it starts %.200r",
                                            (
                                                row[id_index]
                                                if id_index is not None
                                                and id_index < len(row)
                                                else None
                                            ),
                                            e,
                                            row,
                                        )
                                        continue
                    except csv.Error as e:
                        logger.exception("Could not read tt-perf-report's output")
                        raise DataFormatError(
                            f"the report tt-perf-report wrote could not be read: {e}"
                        ) from e
                else:
                    logger.warning(
                        f"CSV output file not created: {csv_output_file.name}"
                    )
            except DataFormatError:
                # tt-perf-report can write a cell longer than any reader takes from a
                # CSV whose own cells are shorter: a halo op's code is four slices of
                # its attributes. Refused, as the raw read refuses, rather than served
                # as a report with no rows. #2524
                raise
            except Exception as e:
                logger.error(f"Error processing CSV output file: {e}")
                parsed_rows = []
                output_failed = True
                degraded = True

            passthrough_columns = (
                {**cls.PASSTHROUGH_COLUMNS, **cls.DETAIL_COLUMNS}
                if options.detail_columns
                else cls.PASSTHROUGH_COLUMNS
            )

            # Found once, from the header the raw read takes, so the counter cells it
            # holds and the counter keys each row gains can't disagree.
            counter_header = hardware_counters.discover(())
            counter_columns: Dict[str, str] = {}

            def raw_columns(raw_header: List[str]) -> List[str]:
                nonlocal counter_header, counter_columns
                counter_header = hardware_counters.discover(dict.fromkeys(raw_header))
                counter_columns = hardware_counters.report_columns(
                    counter_header, detail=options.detail_columns
                )
                return [
                    *passthrough_columns.values(),
                    *counter_columns.values(),
                    *cls.RAW_ROW_COLUMNS,
                ]

            try:
                logger.info("Reading the raw CSV's cells for the report's rows...")
                raw_cells = cls.read_raw_cells(
                    csv_file, {idx for _, idx, _ in parsed_rows}, raw_columns
                )
                # Signpost names are not unique, but tt-perf-report resolves a name
                # to one of its rows, so the list holds one entry per name at that row.
                signposts = resolved_signposts.listing()
            except DataFormatError:
                # The CSV's own data, which every build would fail on alike: refused,
                # as the counters route refuses it, rather than served without the
                # columns only this read finds. #2524
                raise
            except Exception:
                logger.exception("Error reading the raw CSV's cells")
                raw_cells = _RawCells(header=[], has_records=False)
                # The signposts went with the raw rows when both came from one read,
                # so a degraded report keeps the shape it always had.
                signposts = []
                degraded = True

            logger.info(f"Found {len(signposts)} signposts...")
            if not raw_cells.has_records:
                # The header's columns as a dict of the first record holds them, so
                # none without a record, or once the raw read has failed.
                counter_header = hardware_counters.discover(())
                counter_columns = {}

            report: List[Dict] = []

            if not output_failed:
                try:
                    for processed_row, idx, device_row_ids in parsed_rows:
                        try:
                            for key, column in passthrough_columns.items():
                                processed_row[key] = raw_cells.get(idx, column)
                            if options.detail_columns:
                                _intern_detail_cells(processed_row)
                            for key, column in counter_columns.items():
                                processed_row[key] = hardware_counters.cell_value(
                                    raw_cells.get(idx, column)
                                )

                            # Get the op type from the raw file for this row as it is
                            # not returned from tt-perf-report
                            cls.set_op_type_from_results(processed_row, idx, raw_cells)
                            cls.set_hash_from_results(processed_row, idx, raw_cells)
                            # Attached last, after every other key, so the field adds
                            # to the serialised row without reordering it.
                            if device_row_ids:
                                processed_row["device_row_ids"] = device_row_ids

                            report.append(processed_row)
                        except (ValueError, IndexError) as e:
                            logger.error(f"Error processing row {processed_row}: {e}")
                            continue
                except Exception:
                    logger.exception(
                        "Error merging the raw CSV's cells into the report"
                    )
                    report = []
                    degraded = True

            stacked_report: List[Dict] = []

            if not no_stacked_report:
                try:
                    logger.info(f"Processing stacked report file: {summary_csv_path}")
                    if os.path.exists(summary_csv_path):
                        with open(summary_csv_path, newline="") as csvfile:
                            reader = csv.reader(csvfile, delimiter=",")
                            next(reader, None)

                            # Use the appropriate column list based on merge_devices flag
                            stacked_columns = (
                                cls.STACKED_REPORT_COLUMNS_WITH_DEVICE
                                if not merge_devices
                                else cls.STACKED_REPORT_COLUMNS
                            )

                            for row in reader:
                                processed_row = {
                                    column: row[index]
                                    for index, column in enumerate(stacked_columns)
                                    if index < len(row)
                                }

                                # Map "OP Code Joined" to "op_code" for consistency with non-stacked report
                                if "OP Code Joined" in processed_row:
                                    processed_row["op_code"] = processed_row[
                                        "OP Code Joined"
                                    ]
                                    del processed_row["OP Code Joined"]

                                stacked_report.append(processed_row)
                    else:
                        logger.warning(
                            f"Stacked report file not created: {summary_csv_path}"
                        )
                except Exception:
                    # Optional, unlike the rows: one it can't read, a cell past the
                    # bound or a parse error included, leaves the rest served, degraded.
                    logger.exception("Error processing stacked report")
                    degraded = True
            else:
                logger.info("Skipping stacked report processing as per configuration")

            result = {
                "report": report,
                "stacked_report": stacked_report,
                "signposts": signposts,
                # True when a range was asked of a report with no signposts, which
                # tt-perf-report answers with the whole file: the rows are not the
                # window the range names, and a reader must be told.
                "signpost_range_ignored": signpost_range_ignored(
                    resolved_signposts, options.start_signpost, options.end_signpost
                ),
                # Whether the CSV has any counter column, which the headline keys on
                # the rows cannot say for a capture of other groups only. #2371
                "has_hardware_counters": counter_header.has_counters,
                # A merged row is one device's, so a reader names which on a report
                # of more than one.
                "device_count": resolved_signposts.device_count,
                # What FLOPs %, DRAM %, bound and available cores are worked out for.
                "architecture": _report_architecture(
                    resolved_signposts.architecture, log_architecture
                ),
            }
            if degraded:
                raise DegradedPerformanceReport(result)
            return result

        finally:
            # Ensure cleanup always happens, even if exceptions are raised
            cls.cleanup_temp_files(
                [csv_output_file, summary_csv_path, summary_png_path, csv_summary_file]
            )


@dataclass
class ResolvedSignposts:
    """Each signpost name's rows, in the order tt-perf-report resolves a bound.

    `generate_perf_report` sorts rows by `HOST START TS` before it filters, unless
    tracing mode is on, so a bound names its signpost's earliest occurrence by host
    time rather than its first in the file -- the end its second when it names the
    start too. The window is then cut by file position. Rows are numbered by file
    position here, which is also how report rows are numbered.
    """

    positions_by_name: Dict[str, List[int]]
    sorted_by_host_time: bool
    # Distinct finite `DEVICE ID`s the rows name, read as numbers as tt-perf-report
    # reads them, or None when the CSV has no such column.
    device_count: Optional[int] = None
    # The first `DEVICE ARCH` the rows name, as tt-perf-report picks one, or None:
    # read only when asked.
    architecture: Optional[str] = None

    def _in_bound_order(self) -> List[Tuple[str, List[int]]]:
        return sorted(self.positions_by_name.items(), key=lambda item: item[1][0])

    def listing(self) -> List[Dict[str, object]]:
        """One entry per name, at the row a bound on that name resolves to.

        Ordered by those rows, so a picker that offers only later entries as an end
        offers only ranges `check_signpost_range` accepts.
        """
        return [
            {"id": positions[0] + REPORT_ROW_ID_OFFSET, "op_code": name}
            for name, positions in self._in_bound_order()
        ]

    def occurrences(self) -> List[Tuple[str, int]]:
        """Each name with how often it occurs, in `listing`'s order."""
        return [(name, len(positions)) for name, positions in self._in_bound_order()]


def resolve_signposts(
    csv_file: IO[str],
    tracing_mode: bool = False,
    low_memory: bool = False,
    read_architecture: bool = False,
) -> ResolvedSignposts:
    """Read a perf CSV's signposts as `generate_perf_report` orders them.

    The read and sort are pandas', as the library's are, so equal timestamps order
    the same way in both. Only the columns it needs are parsed. The file is rewound
    before and after, so the caller can hand it on.

    `low_memory` parses in chunks, as tt-perf-report does not: on every local
    capture it resolves the same positions, and peaks at a fraction of the memory.
    A chunk can type a column apart from the rest, though -- one non-numeric host
    time leaves ints and strings that cannot be sorted together, and a chunk of
    numeric names with a blank reads "7" as 7.0 -- so a host time, name or device id
    read that way is read again as text, in one more chunked pass for all of them:
    the text a whole-file parse keeps for a column it cannot type.

    `read_architecture` also reads `DEVICE ARCH`, which only a report's build needs.
    """
    wanted = {_OP_TYPE_COLUMN, _OP_CODE_COLUMN, _HOST_START_COLUMN, _DEVICE_ID_COLUMN}
    if read_architecture:
        wanted.add(_DEVICE_ARCH_COLUMN)

    def read(columns: Set[str], as_text: bool = False) -> pd.DataFrame:
        csv_file.seek(0)
        # Its warning is about a mixed column, which is read again below.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", pd.errors.DtypeWarning)
            return pd.read_csv(
                csv_file,
                usecols=lambda column: column in columns,
                low_memory=low_memory,
                dtype=str if as_text else None,
            )

    rows = read(wanted)
    if low_memory:
        # The three the answer depends on: the sort, the names and the device count.
        mixed = {
            column
            for column in (_HOST_START_COLUMN, _OP_CODE_COLUMN, _DEVICE_ID_COLUMN)
            if column in rows.columns
            and pd.api.types.infer_dtype(rows[column], skipna=True).startswith("mixed")
        }
        if mixed:
            # One pass for all, as each parses the whole file again; the chunk-typed
            # columns go first, so they are never held beside their text.
            rows = rows.drop(columns=list(mixed))
            as_text = read(mixed, as_text=True)
            for column in mixed:
                rows[column] = as_text[column]
    csv_file.seek(0)

    architecture = None
    if _DEVICE_ARCH_COLUMN in rows.columns:
        # Before the sort: tt-perf-report takes the first in file order.
        architecture = _first_architecture(rows.pop(_DEVICE_ARCH_COLUMN))
    sorted_by_host_time = _HOST_START_COLUMN in rows.columns and not tracing_mode
    if sorted_by_host_time:
        rows = rows.sort_values(by=_HOST_START_COLUMN)

    positions_by_name: Dict[str, List[int]] = defaultdict(list)
    if _OP_TYPE_COLUMN in rows.columns and _OP_CODE_COLUMN in rows.columns:
        # A nameless signpost cannot be asked for: tt-perf-report matches on the
        # name, and a missing one never equals anything.
        signposts = rows[
            (rows[_OP_TYPE_COLUMN] == SIGNPOST_OP_TYPE) & rows[_OP_CODE_COLUMN].notna()
        ]
        for position, name in zip(signposts.index, signposts[_OP_CODE_COLUMN]):
            positions_by_name[str(name)].append(int(position))

    device_count = None
    if _DEVICE_ID_COLUMN in rows.columns:
        # "1" and "1.0" are one device to the library, and text it cannot read as
        # a number none, so they are counted as it counts them.
        device_ids = pd.to_numeric(rows[_DEVICE_ID_COLUMN], errors="coerce")
        device_count = int(device_ids[np.isfinite(device_ids)].nunique())
    return ResolvedSignposts(
        dict(positions_by_name), sorted_by_host_time, device_count, architecture
    )


def _first_architecture(column: pd.Series) -> Optional[str]:
    """`ArchitectureSpec._get_arch_name_from_df`'s pick from `DEVICE ARCH`, before it
    falls back to Wormhole: the first neither missing nor empty. #2528"""
    named = column.dropna()
    named = named[named != ""]
    return None if named.empty else str(named.iloc[0])


def read_signposts(
    csv_file: IO[str],
    tracing_mode: bool = False,
    low_memory: bool = False,
    read_architecture: bool = False,
) -> ResolvedSignposts:
    """`resolve_signposts`, with an unreadable capture answered as the caller's data.

    `EmptyDataError` and `ParserError` are both `ValueError`s: a ragged or
    truncated capture is the caller's data, answered as such rather than a 500.
    Shared by the report route and the agent tools, so a bad capture reads the
    same through either.
    """
    try:
        return resolve_signposts(csv_file, tracing_mode, low_memory, read_architecture)
    except ValueError as error:
        raise DataFormatError(
            f"could not read the report's signposts: {error}"
        ) from error


def _check_device_count(signposts: ResolvedSignposts) -> None:
    """Refuse a capture naming more devices than any real one, before generating."""
    if (
        signposts.device_count is not None
        and signposts.device_count > MAX_PERFORMANCE_REPORT_DEVICES
    ):
        raise DataFormatError(
            f"the report names {signposts.device_count} devices, more than the "
            f"{MAX_PERFORMANCE_REPORT_DEVICES} a performance report can have"
        )


def signpost_range_ignored(
    signposts: ResolvedSignposts,
    start_signpost: Optional[str],
    end_signpost: Optional[str],
) -> bool:
    """Whether a range was asked of a report with no signposts to narrow it by.

    tt-perf-report answers that with the whole file. The range is not wrong so much
    as inapplicable -- a comparison report captured without signposts is the usual
    case -- so the report is returned whole, and says so.
    """
    return bool(start_signpost or end_signpost) and not signposts.positions_by_name


def check_signpost_range(
    signposts: ResolvedSignposts,
    start_signpost: Optional[str],
    end_signpost: Optional[str],
) -> None:
    """Refuse a signpost range tt-perf-report would answer from different rows.

    `filter_by_signpost` only warns about a name it cannot find. With neither name
    found it falls back to the rows after the last signpost, and with one found it
    drops the other bound, so a mistyped name returns a full-looking report of the
    wrong window. An end that falls before the start returns no rows at all.

    A report with no signposts at all is answered, not refused: tt-perf-report then
    uses the whole file and says so rather than picking some other window, and the
    report carries a `signpost_range_ignored` flag so a reader is told too.

    Ids are the ones the report and its `signposts` list give rows, so a refusal
    names the same row a reader sees.
    """
    if signpost_range_ignored(signposts, start_signpost, end_signpost):
        return
    if not start_signpost and not end_signpost:
        return

    positions_by_name = signposts.positions_by_name

    # The app's refusal; `agent.tools.check_range` refuses an agent's unknown name first.
    def occurrences(name: str) -> List[int]:
        if name in positions_by_name:
            return positions_by_name[name]
        names = [str(entry["op_code"]) for entry in signposts.listing()]
        shown = [known for known in names if len(known) <= MAX_LISTED_SIGNPOST_CHARS]
        listed = ", ".join(repr(known) for known in shown[:MAX_LISTED_SIGNPOSTS])
        refusal = f"no signpost named {name!r} in this report; " + (
            f"it holds {listed}"
            if listed
            else "none of its signpost names is short enough to list"
        )
        if len(shown) > MAX_LISTED_SIGNPOSTS:
            refusal += f" and {len(shown) - MAX_LISTED_SIGNPOSTS} more"
        if len(names) > len(shown):
            refusal += (
                f"; {len(names) - len(shown)} more have names past "
                f"{MAX_LISTED_SIGNPOST_CHARS} characters, which are not listed"
            )
        raise InvalidSignpostRange(refusal)

    start = occurrences(start_signpost)[0] if start_signpost else None
    if not end_signpost:
        return

    end_occurrences = occurrences(end_signpost)
    end_is_second = end_signpost == start_signpost
    if end_is_second and len(end_occurrences) < 2:
        raise InvalidSignpostRange(
            f"signpost {end_signpost!r} occurs once, so it cannot bound both ends "
            "of a range: a range that starts and ends on one name ends at its "
            "second occurrence"
        )
    end = end_occurrences[1 if end_is_second else 0]

    if start is not None and end < start:
        order = "host start time" if signposts.sorted_by_host_time else "file position"
        raise InvalidSignpostRange(
            f"end signpost {end_signpost!r} resolves to id "
            f"{end + REPORT_ROW_ID_OFFSET}, before start signpost {start_signpost!r} "
            f"at id {start + REPORT_ROW_ID_OFFSET}, so this range holds no rows: the "
            f"start is its name's first occurrence by {order} and the end its "
            f"{'second' if end_is_second else 'first'}"
        )


class DegradedPerformanceReport(Exception):
    """A report generated with swallowed errors, raised so the cache never stores it.

    The partial report rides on the exception, so a caller that stores reports
    stores only those returned; the agent's registry likewise keeps it per handle,
    not shared.
    """

    def __init__(self, report: Dict):
        super().__init__("performance report generated with swallowed errors")
        self.report = report


def _generate_performance_report(
    source: FileSource, options: _PerformanceReportOptions
) -> Dict:
    csv_path = Path(source.path)
    # With universal newlines, as `read_text` read it, so a cell's line breaks read as
    # they did when the whole text was held. #2333
    with (
        _reading_performance_file(csv_path),
        open_perf_csv(csv_path, newline=None) as csv_file,
    ):
        # The file is read in several passes, not held whole, so it must be the one
        # `source` names from open to the last read: a rewrite in place between two
        # passes would join one capture's rows to another's cells. #2333
        _require_unchanged(source, csv_file)
        try:
            report = OpsPerformanceReportQueries._generate_report_uncached(
                csv_file, options
            )
        except PerfReportExit as e:
            # tt-perf-report exits on a capture rewritten in place mid-read too.
            _require_unchanged(source, csv_file)
            # Named here, not in the cached generator, so its signature stays
            # (csv_file, options). The basename only: hosted error bodies reach users.
            raise PerfReportExit(e.exit_code, subject=csv_path.name) from e.__cause__
        except DegradedPerformanceReport:
            # A partial report is still served, so it must not mix captures either.
            _require_unchanged(source, csv_file)
            raise
        except DataFormatError:
            # A capture rewritten in place mid-read can fail to parse for that alone,
            # which `PerformanceSourceChanged` says.
            _require_unchanged(source, csv_file)
            raise
        _require_unchanged(source, csv_file)
        return report


def build_report_json(
    source: FileSource, options: _PerformanceReportOptions
) -> Tuple[bytes, bool]:
    """The report's JSON, and whether it is healthy: a degraded one must not be
    stored. Bytes rather than the dicts: under half the memory, and a hit skips
    serialisation."""
    try:
        return orjson.dumps(_generate_performance_report(source, options)), True
    except DegradedPerformanceReport as degraded:
        return orjson.dumps(degraded.report), False


def report_options(fields: Dict[str, Any]) -> _PerformanceReportOptions:
    """Options from `dataclasses.asdict` of some, as a build process receives them."""
    return _PerformanceReportOptions(**fields)


# What the Performance route asks for with no filter touched, which is also the
# view the operations list links to: one prebuild serves both, keyed as
# `linked_view_options` keys it. The route's `hide_host_ops` default differs from the
# class's, so a test pins this to what the route parses from the SPA's query.
LINKED_VIEW_OPTIONS = OpsPerformanceReportQueries._report_options(
    hide_host_ops=True,
    group_by="operation",
    device_row_ids=True,
)


def linked_view_options(performance_path: str) -> _PerformanceReportOptions:
    """`LINKED_VIEW_OPTIONS` for the report folder `performance_path`, with the
    architecture its device log names: the options its prebuild is keyed by."""
    return replace(
        LINKED_VIEW_OPTIONS,
        log_architecture=DeviceLogProfilerQueries.perf_report_architecture_in(
            performance_path
        ),
    )


def _require_unchanged(source: FileSource, csv_file: IO[str]) -> None:
    if FileSource.of(source.path, os.fstat(csv_file.fileno())) != source:
        raise PerformanceSourceChanged(subject=Path(source.path).name)


_T = TypeVar("_T")


def read_pinned_performance_csv(source: FileSource, read: Callable[[TextIO], _T]) -> _T:
    """Open the CSV `source` pins, verify it matches before and after `read`, and
    return `read`'s result.

    The trailing check runs even when `read` raises (e.g. `DataFormatError` on a
    torn row), so a rewrite during the read raises `PerformanceSourceChanged`
    rather than caching a parse failure under the old pin. A file gone before or
    during the read raises `PerformanceReportFilesNotFoundException`.
    """
    with (
        _reading_performance_file(source.path),
        open_perf_csv(source.path) as csv_file,
    ):
        _require_unchanged(source, csv_file)
        try:
            return read(csv_file)
        finally:
            _require_unchanged(source, csv_file)


def clear_csv_read_caches() -> None:
    """Forget what this process has read of CSVs: whether each ran with sum
    profiling, and the signposts a report range is checked against."""
    _sum_profiled.cache_clear()
    _read_signposts_once.cache_clear()
    clear_child_signposts()


def signposts_record(source: FileSource, tracing_mode: bool) -> SignpostsRecord:
    """`source`'s signposts as a report range is checked against them: each name's
    first two positions, nothing if there are too many names to keep, or why they
    can't be read.

    Opened as the build opens it, so names read alike, and read in chunks.
    """
    with (
        _reading_performance_file(source.path),
        open_perf_csv(source.path, newline=None) as csv_file,
    ):
        _require_unchanged(source, csv_file)
        try:
            signposts = read_signposts(csv_file, tracing_mode, low_memory=True)
        except DataFormatError as error:
            record: SignpostsRecord = {"error": str(error)}
        else:
            record = _checkable(signposts)
        # As the build checks: a rewrite in place during the read mixes two captures.
        _require_unchanged(source, csv_file)
    return record


def _checkable(signposts: ResolvedSignposts) -> SignpostsRecord:
    positions_by_name = signposts.positions_by_name
    if (
        len(positions_by_name) > MAX_CHECKED_SIGNPOST_NAMES
        or sum(map(len, positions_by_name)) > MAX_CHECKED_SIGNPOST_NAME_CHARS
    ):
        return {}
    # A range needs no occurrence past a name's second: the end, when it names both.
    return {
        "positions_by_name": {
            name: positions[:KEPT_POSITIONS_PER_NAME]
            for name, positions in positions_by_name.items()
        },
        "sorted_by_host_time": signposts.sorted_by_host_time,
    }


def range_checked_against(
    record: SignpostsRecord, options: _PerformanceReportOptions
) -> _PerformanceReportOptions:
    """`options` as a report of the CSV whose signposts `record` holds is keyed and
    built: a range it can't honour refused, and any range on a report with no
    signposts made `IGNORED_SIGNPOST_RANGE`. One of too many names checks nothing.

    The worker checks with it before building, and a build's child with the record
    it hands on, so the two answer a range alike. #2620
    """
    start, end = options.start_signpost, options.end_signpost
    if not (start or end):
        return options
    if "error" in record:
        raise DataFormatError(record["error"])
    if "positions_by_name" not in record:
        return options
    signposts = ResolvedSignposts(
        record["positions_by_name"], record["sorted_by_host_time"]
    )
    check_signpost_range(signposts, start, end)
    if not signpost_range_ignored(signposts, start, end):
        return options
    return _range_ignored(options)


def ignored_range_key(
    source: FileSource, options: _PerformanceReportOptions
) -> Optional[str]:
    """The key a ranged report of `source` is stored under once its CSV proves to
    have no signposts, or None for a report asked for whole: besides the key it was
    asked for, the only one a build child may store a report under. #2620"""
    if not (options.start_signpost or options.end_signpost):
        return None
    return entry_key(source, _range_ignored(options))


def _range_ignored(options: _PerformanceReportOptions) -> _PerformanceReportOptions:
    ignored_start, ignored_end = IGNORED_SIGNPOST_RANGE
    return replace(options, start_signpost=ignored_start, end_signpost=ignored_end)


def _held_signposts(
    source: FileSource, tracing_mode: bool
) -> Optional[SignpostsRecord]:
    """What a range on `source` is checked against before building, or None to leave
    it to the build.

    Read here only for a CSV this worker would build itself: a larger one is parsed
    only in a build's child, so its signposts are those such a child handed on.
    """
    if builds_inline(source):
        return _read_signposts_once(source, tracing_mode)
    # None until a child of this worker has read the CSV, so a first range goes to
    # one: #2695 tracks refusing it before any build.
    return child_signposts(source, tracing_mode)


# A CSV that can't be parsed is cached too, as a record; one that changed is raised
# and read again.
@lru_cache(maxsize=MAX_CACHED_SIGNPOST_READS)
def _read_signposts_once(source: FileSource, tracing_mode: bool) -> SignpostsRecord:
    return signposts_record(source, tracing_mode)


@lru_cache(maxsize=MAX_CACHED_SUM_PROFILING_FACTS)
def _sum_profiled(source: FileSource) -> bool:
    with open_perf_csv(source.path) as csv_file:
        _require_unchanged(source, csv_file)
        try:
            found = pipeline_stalls.capture_has_cb_waits(csv_file)
        except DataFormatError as error:
            _require_unchanged(source, csv_file)
            logger.warning("Read %s as without sum profiling: %s", source.path, error)
            return False
        _require_unchanged(source, csv_file)
        return found
