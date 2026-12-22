# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The tools themselves. Every one returns an aggregate or a bounded slice.

A perf report is 10^4-10^5 rows of ~35 fields, so no tool returns the table: an
agent's context is a tighter budget than the browser heap that already forced
server-side windowing on the NPE view. #1995
"""

import contextlib
import contextvars
import io
import logging
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from enum import Enum
from typing import (
    Callable,
    Dict,
    Hashable,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Sized,
    Tuple,
    TypedDict,
    TypeVar,
    cast,
)

from ttnn_visualizer import hardware_counters
from ttnn_visualizer.agent import (
    op_signatures,
    perf_detail,
    perf_flags,
    report_diff,
    row_cells,
)
from ttnn_visualizer.agent.bounds import (
    MAX_DETAILED_LIMIT,
    MAX_LIMIT,
    MAX_NAMED_IDS,
    bounded,
    cut_op_code,
    echoed,
    name_fits,
    require_choice,
    require_name_fits,
    shown_op_code,
)
from ttnn_visualizer.agent.handles import (
    CacheVariant,
    ReportRegistry,
    UnkeptSnapshot,
    UnsharedSnapshot,
    perf_csv_columns,
    read_once,
    without_performance_csv,
)
from ttnn_visualizer.cells import finite_number, whole_number
from ttnn_visualizer.csv_queries import (
    L1_ZONE_MARKER_CAPACITY,
    MAX_COUNTED_ZONE_NAMES,
    MAX_LISTED_SIGNPOSTS,
    MAX_ZONE_TIMELINES,
    REPORT_ROW_ID_OFFSET,
    SIGNPOST_OP_TYPE,
    UNREADABLE_NUMBER_REASON,
    CoreSpan,
    CoreSpans,
    DegradedPerformanceReport,
    DeviceLogMeta,
    DeviceLogProfilerQueries,
    DeviceRun,
    OpsPerformanceQueries,
    OpsPerformanceReportQueries,
    ReportArchitecture,
    ResolvedSignposts,
    SpanRequest,
    ZoneIntervalPass,
    ZoneIntervals,
    ZoneRepeats,
    ZoneSummary,
    _reading_performance_file,
    _require_unchanged,
    check_signpost_range,
    interval_statistics,
    read_signposts,
    signpost_range_ignored,
)
from ttnn_visualizer.csv_rows import open_perf_csv
from ttnn_visualizer.device_architecture import DeviceArchitecture
from ttnn_visualizer.exceptions import (
    DataFormatError,
    InvalidSignpostRange,
    PerformanceReportNotLoadedException,
    PerformanceSourceChanged,
)
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.models import Instance

logger = logging.getLogger(__name__)

_Read = TypeVar("_Read")
_Item = TypeVar("_Item")

# The projection every tool reads through, stated rather than defaulted.
#
# `get_performance_results_report` defaults `hide_host_ops` and `merge_devices`
# to true and can narrow to a signpost range. Those are view choices: handed to
# an agent unannounced they produce confident reasoning over a partial set,
# which is how #1883 lost six features to a filtered link status.
#
# So nothing here drops a row unless asked. Host ops stay in, and
# `print_signposts` is true because the name understates it: `filter_by_signpost`
# drops the signpost rows themselves when it is false, rather than only omitting
# them from a printout. With no range it is inert -- no range means
# `ignore_signposts`, which returns the frame before the strip can run. With a
# range (#2122) it keeps the signposts inside the window; the two that bound it
# are excluded by tt-perf-report itself, which keeps rows strictly after the
# start and strictly before the end. Rows carry `op_type`, so an agent can tell
# a marker from an operation.
#
# A range is not part of this projection: the operation link is matched against
# the whole report, so a range is passed per call and echoed by `projection`.
#
# `merge_devices` is the one filter kept, and deliberately: unmerged rows report
# the same op once per device, so a merged row is the unit an op is reported in
# rather than a subset of the report. Every response repeats this projection.
CANONICAL_PROJECTION: Dict[str, object] = {
    "hide_host_ops": False,
    "merge_devices": True,
    "print_signposts": True,
}

# The hardware counters a row carries as sort keys: each unit's per-core average, named
# as the row names it so none reads as the perf model's `fpu_util_percent`.
COUNTER_METRICS: Dict[str, hardware_counters.HeadlineUnit] = {
    unit.row_key: unit
    for unit in hardware_counters.HEADLINE_UNITS
    if unit.unit
    in (
        hardware_counters.CounterUnit.FPU,
        hardware_counters.CounterUnit.SFPU,
        hardware_counters.CounterUnit.MATH,
    )
}

# Sort keys an agent may ask for, mapped to the report's own field names.
SORTABLE_METRICS: Dict[str, str] = {
    "device_time": "device_time",
    "op_to_op_gap": "op_to_op_gap",
    "total_percent": "total_percent",
    "flops": "flops",
    "dram": "dram",
    "cores": "cores",
    **{metric: unit.row_key for metric, unit in COUNTER_METRICS.items()},
}
DEFAULT_METRIC = "device_time"

# Metrics a report-level sum is meaningful for. `dram` is GB/s, `flops` is
# TFLOPS and `cores` is a per-op allocation: adding them across operations
# produces an authoritative-looking number that is dimensionally nonsense.
ADDITIVE_METRICS = frozenset({"device_time", "op_to_op_gap", "total_percent"})


def metric_number(row: Dict, metric: str = DEFAULT_METRIC) -> Optional[float]:
    """A row's metric, unrounded, or None where it is blank, unreadable or not finite.

    A text column is read as the app reads it (`row_cells`), so a row ranks, reports
    and sums the number the app shows, and device time read this way is what
    `countable_device_time` counts in a share. The counter metrics are not text: the
    backend fills them as numbers (`hardware_counters.cell_value`), which the app takes
    as they come. #2428 #2440
    """
    column = SORTABLE_METRICS[metric]
    return row_cells.column_number(column, row.get(column))


def countable_device_time(row: Dict) -> Optional[float]:
    """A row's device time, or None where it is blank, non-finite or not positive.

    `metric_number`'s read of the cell, then `isCountableDeviceTime` in
    `src/functions/durationBuckets.ts`, which the app counts a share's device time
    with; mirror a change there.
    """
    value = metric_number(row, "device_time")
    return value if value is not None and value > 0 else None


def _counted_op_to_op_gap(row: Dict) -> Optional[float]:
    """A row's op-to-op gap as a total counts it, or None where it is blank.

    A partitioned capture keeps a negative gap where an op started before its
    predecessor finished. That is overlap, not time between ops, so like
    tt-perf-report's `visible_gap` a total counts it as 0 (#2655). Mirrors
    `countedOpToOpGap` in `src/functions/perfFunctions.tsx`, except on a blank:
    None here, so `diff_reports` lists a group with no gap as unmeasured rather
    than as a move from 0; the app's 0 only ever adds to a sum.
    """
    value = metric_number(row, "op_to_op_gap")
    return None if value is None else max(value, 0.0)


def _summed_metric(row: Dict, metric: str) -> Optional[float]:
    """A row's metric as a report-level total adds it: `metric_number`, except that a
    negative op-to-op gap counts as 0 (`_counted_op_to_op_gap`)."""
    if metric == "op_to_op_gap":
        return _counted_op_to_op_gap(row)
    return metric_number(row, metric)


def _rounded(value: Optional[float]) -> Optional[float]:
    """Nanosecond precision is plenty, and a 17-digit float is context spent."""
    return None if value is None else report_diff.as_answered(value)


def is_signpost_row(row: Dict) -> bool:
    return row.get("op_type") == SIGNPOST_OP_TYPE


def csv_position(row: Dict) -> Optional[int]:
    """The CSV data row a report row's id names, as tt-perf-report numbers them, or None
    for an id that is not a whole number."""
    row_id = whole_number(row.get("id"))
    return None if row_id is None else row_id - REPORT_ROW_ID_OFFSET


def perf_rows(rows: List[Dict], perf_ids: Sequence[object]) -> List[Dict]:
    """The rows `perf_ids` name, in their order, read up to the last of them; refused for
    an id no row has, as an operation_id passed by mistake is, and for a signpost."""
    wanted = {str(perf_id) for perf_id in perf_ids}
    by_id: Dict[str, Dict] = {}
    for candidate in rows:
        row_id = str(candidate.get("id"))
        if row_id in wanted and row_id not in by_id:
            by_id[row_id] = candidate
            if len(by_id) == len(wanted):
                break
    named = []
    for perf_id in perf_ids:
        row = by_id.get(str(perf_id))
        if row is None:
            raise ValueError(
                f"no performance row has id {echoed(perf_id)}; pass a top_ops row's "
                "id, not an operation_id"
            )
        if is_signpost_row(row):
            raise ValueError(
                f"row {perf_id} is the signpost {shown_op_code(_display_op_code(row))}, "
                "which runs on no core"
            )
        named.append(row)
    return named


def costliest_rows(
    rows: Iterable[Dict], eligible: Callable[[Dict], bool] = lambda row: True
) -> List[Dict]:
    """The eligible rows with a countable device time, costliest first."""
    timed = [
        (time, row)
        for row in rows
        if eligible(row) and (time := countable_device_time(row)) is not None
    ]
    timed.sort(key=lambda entry: entry[0], reverse=True)
    return [row for _, row in timed]


def share_percent(part: Optional[float], whole: float) -> Optional[float]:
    """Percent of `whole`, to three significant figures so a sliver stays non-zero."""
    if part is None or whole <= 0:
        return None
    return float(f"{part / whole * 100:.3g}")


# Microseconds, as tt-perf-report writes `device_time`.
DEVICE_TIME_UNIT = "us"


def device_time_header(report_total: Optional[float] = None) -> Dict[str, object]:
    """The unit and projection of the device times an answer states and, given one, the
    total its shares divide by, rounded as each device time is."""
    header: Dict[str, object] = {
        "device_time_unit": DEVICE_TIME_UNIT,
        "projection": projection(None),
    }
    if report_total is not None:
        header["report_device_time_total"] = round(report_total, 3)
    return header


# Longer than any signpost a model emits, and short enough that a refusal or a
# projection echoing the name stays small; in an answer's bytes, as `name_fits` counts.
MAX_SIGNPOST_NAME_LENGTH = 256


class _SignpostOverrides(TypedDict, total=False):
    """A range as `_generate_canonical_report` takes it, typed by key: mypy checks
    every value of a plain dict passed as `**` against `source` too."""

    start_signpost: Optional[str]
    end_signpost: Optional[str]


@dataclass(frozen=True)
class SignpostRange:
    """A window of the report, bounded as `tt-perf-report --start-signpost` bounds it.

    The bounds are passed to tt-perf-report rather than cut from the whole
    snapshot: it recomputes `Total %` over the window and leaves the first
    operation's op-to-op gap blank, since no operation precedes it inside the
    window, and a cut snapshot would disagree on both with the signposted run an
    agent is checking against. Row ids are CSV positions either way, so a windowed row
    keeps the id the whole report gives it. #2122
    """

    start: Optional[str]
    end: Optional[str]

    @classmethod
    def of(
        cls, start: Optional[str] = None, end: Optional[str] = None
    ) -> Optional["SignpostRange"]:
        """The range asked for, or None for none.

        An empty name is no bound, as `check_signpost_range` reads it, so it must
        not key a second snapshot of the same whole report.
        """
        for label, name in (("start_signpost", start), ("end_signpost", end)):
            if name:
                require_name_fits(label, "signpost", name, MAX_SIGNPOST_NAME_LENGTH)
        start, end = start or None, end or None
        if start is None and end is None:
            return None
        return cls(start, end)

    def as_overrides(self) -> _SignpostOverrides:
        return {"start_signpost": self.start, "end_signpost": self.end}


# Set on a report generated with swallowed errors, which may be missing rows by chance.
_DEGRADED_KEY = "degraded"


def canonical_report(
    registry: ReportRegistry,
    handle: str,
    signposts: Optional[SignpostRange] = None,
    keep: bool = True,
) -> Dict:
    """One generated report per handle and range; see `ReportRegistry.cached_report`.

    A range on a report with no signposts is answered from the whole snapshot:
    tt-perf-report would read the whole file for it anyway, and generating it
    once per name asked would cache an identical copy for each. A refused range
    raises `InvalidSignpostRange`, a `ValueError`, and is not cached. It is
    refused against the signposts already read for the handle, before the CSV is
    read again: an agent guessing names would otherwise pay a full read per guess.

    Every read that misses the cache first checks the capture is the one
    `_pin_source` pinned for the handle (see `_require_same_source`), then builds
    from that pin: its CSV and its log's architecture. A CSV rewritten after the check
    is refused as the check refuses one rewritten before it.
    Snapshots are kept per capture rather than per handle, so handles loaded on the
    same unchanged CSV share one. The rows are shared with them: copy a row before
    changing it.
    A report generated with swallowed errors is the exception: it is marked `degraded`
    and kept by the handle that read it alone, so loading the report again regenerates
    it. `keep=False` reads a report no tool has kept without keeping it.
    """
    _require_performance_report(registry, handle)
    ignored = range_ignored(registry, handle, signposts)
    if signposts is not None and not ignored:
        check_range(registry, handle, signposts)
    scope = None if ignored else signposts
    overrides: _SignpostOverrides = scope.as_overrides() if scope is not None else {}

    share_key = _pin_source(registry, handle)

    def build(instance: Instance) -> Dict:
        capture = _require_same_source(registry, handle, instance)
        try:
            return _generate_canonical_report(
                instance, **_pinned_build(capture), **overrides
            )
        except PerformanceSourceChanged:
            changed = (
                _CHANGED_WHILE_READ if capture is None else _CHANGED_SINCE_FIRST_READ
            )
            raise _capture_changed(handle, changed) from None
        except DegradedPerformanceReport as degraded:
            raise UnsharedSnapshot({**degraded.report, _DEGRADED_KEY: True}) from None

    report = registry.cached_report(
        handle, build, scope=scope, share_key=share_key, keep=keep
    )
    return {**report, "signpost_range_ignored": True} if ignored else report


def _require_performance_report(registry: ReportRegistry, handle: str) -> None:
    """Refuse, as the agent's to fix, a performance read of a handle loaded without one."""
    if not registry.get(handle).performance_path:
        raise ValueError(
            f"{handle!r} was loaded without a performance_path, so it holds no "
            "performance report; call load_report with one"
        )


def check_range(
    registry: ReportRegistry, handle: str, signposts: SignpostRange
) -> None:
    """Refuse a range this handle's signposts cannot honour, naming the handle.

    `diff_reports` asks it of every capture before generating any, so the
    refusal has to say which one it is about. A name the report lacks is refused
    here, listing the names `load_report` lists rather than every one the CSV holds.
    """
    resolved = _signposts(registry, handle)
    if not signpost_range_ignored(resolved, signposts.start, signposts.end):
        for name in (signposts.start, signposts.end):
            if name and name not in resolved.positions_by_name:
                raise InvalidSignpostRange(
                    f"{handle!r}: {_unknown_signpost(name, resolved)}"
                )
    try:
        check_signpost_range(resolved, signposts.start, signposts.end)
    except InvalidSignpostRange as error:
        raise InvalidSignpostRange(f"{handle!r}: {error}") from error


def _unknown_signpost(name: str, resolved: ResolvedSignposts) -> str:
    named, listed, too_long = _listable_signposts(resolved)
    refusal = f"no signpost named {name!r} in this report; " + (
        f"it holds {', '.join(repr(known) for known, _ in listed)}"
        if listed
        else "none of its signpost names is short enough to list"
    )
    unlisted, too_long_note = _unlisted_names(
        len(named), listed, too_long, MAX_SIGNPOST_NAME_LENGTH
    )
    if unlisted:
        refusal += f" and {unlisted} more"
    return refusal + too_long_note


class _Capture(NamedTuple):
    """What a report is read from: its CSV, and the architecture its device log names,
    which a CSV naming none is worked out for (#2528)."""

    csv: FileSource
    log_architecture: Optional[str]


class _PinnedBuild(TypedDict, total=False):
    """What a build reads from its pinned capture, as `_generate_canonical_report`
    takes it."""

    source: FileSource
    log_architecture: Optional[str]


def _pinned_build(capture: Optional[_Capture]) -> _PinnedBuild:
    """A pinned capture's CSV and its log's architecture, even None. Nothing with no
    pin: the build then reads the newest CSV and the device log as it finds them."""
    if capture is None:
        return {}
    return {"source": capture.csv, "log_architecture": capture.log_architecture}


class _TimedLine(NamedTuple):
    """A device log's first line, and the clock it names."""

    meta: DeviceLogMeta
    clock_mhz: int

    @property
    def arch(self) -> Optional[str]:
        """The `arch` `zone_intervals` and `core_spread` answer with."""
        return DeviceLogProfilerQueries.raw_architecture_of(self.meta)


def _source_now(
    instance: Instance, timed: Optional[_TimedLine] = None
) -> Optional[_Capture]:
    """The capture a report would be read from now, or None when it has no CSV. Its
    architecture is `timed`'s where `_require_timed_line` has read the device log's
    first line, so it is not read again; None means not read, never a log naming none.

    None leaves nothing to compare, and the read that follows fails on its own.
    """
    try:
        source = OpsPerformanceReportQueries.report_source(instance)
    except (FileNotFoundError, PerformanceReportNotLoadedException):
        return None
    log_architecture = (
        DeviceLogProfilerQueries.perf_report_architecture(instance)
        if timed is None
        else DeviceLogProfilerQueries.perf_report_architecture_of(timed.meta)
    )
    return _Capture(source, log_architecture)


def _pin_source(registry: ReportRegistry, handle: str) -> Optional[_Capture]:
    """The capture pinned by the handle's first read that finds one, or None until
    then: a None is not kept, so a handle loaded before its CSV was written pins the
    first CSV a read finds."""

    def pin(instance: Instance) -> Optional[_Capture]:
        source = _source_now(instance)
        if source is None:
            raise UnkeptSnapshot(None)
        return source

    return registry.cached_report(handle, pin, variant=CacheVariant.SOURCE)


def _require_same_source(
    registry: ReportRegistry,
    handle: str,
    instance: Instance,
    timed: Optional[_TimedLine] = None,
) -> Optional[_Capture]:
    """Refuse to read a capture other than the one `_pin_source` pinned for the handle,
    and return that pin: None while the handle has found no CSV. A caller that has
    read the device log's first line passes `timed`, as `_source_now` takes it.

    The whole snapshot and the operation link come from that capture, and rows are
    matched to operations by CSV position. A read of a rewritten or newer CSV would
    put its rows under the old link's operation ids, and a device log now naming
    another architecture would work a CSV naming none out for that one, so either is
    refused and a fresh handle asked for. A CSV naming its own architecture is refused
    on such a log too, though its figures would not change: the pin never reads the CSV.
    """
    pinned = _pin_source(registry, handle)
    if pinned is not None and _source_now(instance, timed) != pinned:
        raise _capture_changed(handle, _CHANGED_SINCE_FIRST_READ)
    return pinned


_CHANGED_SINCE_FIRST_READ = (
    "has changed since it was first read, so a new read would not line up with what "
    "the handle already read or linked from it"
)
_CHANGED_WHILE_READ = "changed while it was read"


def _capture_changed(handle: str, changed: str) -> ValueError:
    return ValueError(
        f"the performance capture behind {handle!r} {changed}. Call load_report "
        "again for a fresh handle."
    )


def range_ignored(
    registry: ReportRegistry, handle: str, signposts: Optional[SignpostRange]
) -> bool:
    """Whether tt-perf-report would read the whole file for this range.

    `signpost_range_ignored` itself, asked before generating rather than after:
    the handle's signposts are read once, three columns, without a report.
    """
    if signposts is None:
        return False
    return signpost_range_ignored(
        _signposts(registry, handle), signposts.start, signposts.end
    )


# Threads the pinned capture to each reader without changing its signature, so a
# reader can open the pinned CSV and bracket the read with `_require_unchanged`.
_current_capture: contextvars.ContextVar[Optional["_Capture"]] = contextvars.ContextVar(
    "ttnn_visualizer.agent.tools._current_capture", default=None
)


def _pinned_capture() -> Optional["_Capture"]:
    """The capture `_per_capture` pinned for this read, or `None` outside one."""
    return _current_capture.get()


def _per_capture(
    registry: ReportRegistry,
    handle: str,
    variant: CacheVariant,
    read: Callable[[Instance], _Read],
) -> _Read:
    """`read` of the handle's capture, once per capture -- or why it cannot be read.

    The read opens the pinned CSV and brackets its own file use with the source
    check, so a rewrite or a newer sibling CSV between the check and the read, or
    during it, is refused as `_capture_changed` rather than silently read: as the
    canonical report already does since #2755 (#2785).
    """
    _require_performance_report(registry, handle)
    share_key = _pin_source(registry, handle)

    # A hit answers from the first read even if the CSV has changed since, saying
    # nothing: unlike `noc_congestion._pinned_read`'s, this read is never the answer.
    def build(instance: Instance) -> _Read:
        capture = _require_same_source(registry, handle, instance)
        token = _current_capture.set(capture)
        try:
            return read(instance)
        except PerformanceSourceChanged:
            # Uncached, as the ValueError is not in refusals: the next read may find a
            # settled source, and this handle's read already linked to the first one.
            raise _capture_changed(handle, _CHANGED_SINCE_FIRST_READ) from None
        finally:
            _current_capture.reset(token)

    return read_once(
        registry,
        handle,
        build,
        variant=variant,
        share_key=share_key,
        refusals=(DataFormatError,),
    )


def _per_handle(
    registry: ReportRegistry,
    handle: str,
    variant: CacheVariant,
    read: Callable[[Instance], _Read],
) -> _Read:
    """`read` of the handle's device log, once per handle -- or why it cannot be read."""
    return read_once(
        registry,
        handle,
        read,
        variant=variant,
        share_key=None,
        refusals=(DataFormatError,),
    )


@contextlib.contextmanager
def _as_refusal() -> Iterator[None]:
    """A `DataFormatError` raised as the ValueError the server records as a refusal: a log
    of the wrong shape is a deliberate refusal, not an unexpected failure."""
    try:
        yield
    except DataFormatError as error:
        raise ValueError(str(error)) from error


def _signposts(registry: ReportRegistry, handle: str) -> ResolvedSignposts:
    """The handle's signposts, read once per capture -- or why they cannot be."""
    return _per_capture(registry, handle, CacheVariant.SIGNPOSTS, _resolve_signposts)


def _resolve_signposts(instance: Instance) -> ResolvedSignposts:
    capture = _pinned_capture()
    if capture is None:
        path = OpsPerformanceQueries.get_local_ops_perf_file_path(instance)
        with open_perf_csv(path) as csv_file:
            # In chunks: `load_report` reads this for every handle, and a whole-file
            # parse peaked at five times the CSV's size.
            return read_signposts(csv_file, low_memory=True)
    with (
        _reading_performance_file(capture.csv.path),
        open_perf_csv(capture.csv.path) as csv_file,
    ):
        _require_unchanged(capture.csv, csv_file)
        resolved = read_signposts(csv_file, low_memory=True)
        # As the build checks: a rewrite in place during the read mixes two captures.
        _require_unchanged(capture.csv, csv_file)
        return resolved


def _shown_and_dropped(
    items: Iterable[_Item],
    shown: Callable[[_Item], bool],
    limit: Optional[int] = None,
) -> Tuple[List[_Item], int]:
    """Up to `limit` of the items `shown` keeps, in order, and how many it left out."""
    kept, dropped, _ = _listing(items, shown, limit)
    return kept, dropped


def _listing(
    items: Iterable[_Item],
    shown: Callable[[_Item], bool],
    limit: Optional[int] = None,
) -> Tuple[List[_Item], int, int]:
    """Up to `limit` of the items `shown` keeps, in order, how many it left out, and
    how many it would keep but left out past `limit`."""
    kept: List[_Item] = []
    dropped = past_limit = 0
    for item in items:
        if not shown(item):
            dropped += 1
        elif limit is None or len(kept) < limit:
            kept.append(item)
        else:
            past_limit += 1
    return kept, dropped, past_limit


def _short_names(
    named: Sequence[Tuple[str, int]], max_length: int, limit: int
) -> Tuple[List[Tuple[str, int]], int]:
    """Up to `limit` names, with their counts and in order, short enough to show an
    agent, and how many were too long."""
    return _shown_and_dropped(
        named, lambda entry: name_fits(entry[0], max_length), limit
    )


def _unlisted_names(
    total: int, listed: Sized, too_long: int, max_length: int
) -> Tuple[int, str]:
    """How many short names a refusal's list left out, and its note on the long ones."""
    too_long_note = (
        f"; {too_long} more have names past {max_length} bytes, which are not listed"
        if too_long
        else ""
    )
    return total - too_long - len(listed), too_long_note


def _listable_signposts(
    resolved: ResolvedSignposts,
) -> Tuple[List[Tuple[str, int]], List[Tuple[str, int]], int]:
    """Every signpost name with its occurrences, the ones `load_report` lists, and how
    many are too long to list; an unknown name's refusal lists the same ones."""
    named = resolved.occurrences()
    listed, too_long = _short_names(
        named, MAX_SIGNPOST_NAME_LENGTH, MAX_LISTED_SIGNPOSTS
    )
    return named, listed, too_long


def with_signposts(
    registry: ReportRegistry, loaded: Dict[str, object]
) -> Dict[str, object]:
    """`load_report`'s answer with the signposts a range can name, or, for a CSV the
    read cannot parse, with the tools that need it moved to unanswerable.

    Read once per capture, through the cache a range is later checked against, and
    only for a CSV `top_ops` can read. Listed as a refusal lists them, in the order
    a bound resolves them, with how often each occurs: one name bounds both ends
    only if it occurs twice.
    """
    if loaded.get("performance_csv") is None or loaded.get("performance_csv_problem"):
        return loaded
    try:
        resolved = _signposts(registry, str(loaded["handle"]))
    except DataFormatError as error:
        # It passes the inventory's line scan but does not parse, so no tool needing it
        # can answer.
        return without_performance_csv(loaded, str(error))
    except (OSError, TypeError, ValueError) as error:
        return {**loaded, "signposts_problem": str(error)}
    # A longer name cannot be passed back as a bound, and is the capture's text, not ours.
    named, usable, too_long = _listable_signposts(resolved)
    result: Dict[str, object] = {
        **loaded,
        "signpost_count": len(named),
        "signposts": [
            {"name": name, "occurrences": occurrences} for name, occurrences in usable
        ],
    }
    if too_long:
        result["signposts_unlisted_too_long"] = too_long
    if resolved.device_count is not None:
        device_count = cast(Dict[str, int], loaded.get("device_count") or {})
        result["device_count"] = {
            "performance_csv": resolved.device_count,
            **device_count,
        }
    return result


# The projection key a range adds, and the one `is_ranged` reads it back by.
_START_SIGNPOST_KEY = "start_signpost"


def projection(
    signposts: Optional[SignpostRange], ignored: bool = False
) -> Dict[str, object]:
    """The projection a response read through, including any range it was asked.

    `signpost_range_ignored` is true when the report holds no signposts, which
    tt-perf-report answers with the whole file: the rows are then not the window
    the range names.
    """
    result: Dict[str, object] = dict(CANONICAL_PROJECTION)
    if signposts is not None:
        result.update(
            {
                _START_SIGNPOST_KEY: signposts.start,
                "end_signpost": signposts.end,
                "boundary_signposts_included": False,
                "signpost_range_ignored": ignored,
            }
        )
    return result


def is_ranged(response_projection: object) -> bool:
    """Whether a response's projection says it was read over a signpost range."""
    return (
        isinstance(response_projection, dict)
        and _START_SIGNPOST_KEY in response_projection
    )


# How a report is generated rather than what it reads, so not part of the
# projection: no tool reads the stacked report, and `include` reads the detail columns.
_GENERATION_OPTIONS: Dict[str, object] = {
    "no_stacked_report": True,
    "detail_columns": True,
}


def _generate_canonical_report(
    instance: Instance, *, source: Optional[FileSource] = None, **overrides: object
) -> Dict:
    """Run the report with stdout captured, raising `DegradedPerformanceReport`
    for one generated with swallowed errors. A `source` the caller pinned is read as
    `generate_report_strict` reads it.

    `tt_perf_report` prints its progress and the temp paths it writes to. On a
    stdio transport that lands in the middle of a JSON-RPC frame and corrupts
    the stream, so it is captured here rather than at the transport -- a tool
    called in-process should not write to stdout either.
    """
    arguments = {**CANONICAL_PROJECTION, **_GENERATION_OPTIONS, **overrides}
    captured = io.StringIO()
    try:
        with contextlib.redirect_stdout(captured):
            return OpsPerformanceReportQueries.generate_report_strict(
                instance, source=source, **arguments
            )
    finally:
        # Logged on a raise too: a degraded run's output is the one worth reading.
        if captured.getvalue().strip():
            logger.debug("tt-perf-report output: %s", captured.getvalue().strip())


def partitioned_caveat(rows: List[Dict]) -> Optional[str]:
    """Totals assume ops ran sequentially, which a partitioned run breaks.

    tt-perf-report prints this warning itself when a report carries more than one
    sub-device, but it prints it to the terminal -- no tool response carries it.
    An agent summing device time across subdevices that ran concurrently would
    overstate the total and understate every op's share, so any tool reporting a
    total says so here. It also fires where tt-perf-report measured ops overlapping,
    which a capture partitioned only by worker core budget shows without sub-device
    ids. It counts those ops rather than summing their overlap, which merged
    devices' rows do not add up to.
    """
    sub_devices = _sub_devices(rows)
    overlapped = _overlapped_ops(rows)
    sentences = []
    if len(sub_devices) > 1:
        sentences.append(
            f"This report spans {len(sub_devices)} sub-devices "
            f"({named_sub_devices(sub_devices)}). Ops on different sub-devices can run "
            "concurrently, so summed device time, total percentages and op-to-op gaps "
            "overstate elapsed time. Compare ops within one sub-device instead."
        )
    if overlapped:
        # A capture partitioned only by worker core budget has no sub-device ids,
        # yet tt-perf-report can still measure its ops overlapping (#2240).
        if not sentences:
            sentences.append(
                "Ops in this report ran concurrently, so summed device time, total "
                "percentages and op-to-op gaps overstate elapsed time."
            )
        sentences.append(
            f"tt-perf-report measured overlap on {overlapped} "
            f"op{'' if overlapped == 1 else 's'}: a row's overlap is the device time "
            "other ops on the same device had already covered."
        )
    return " ".join(sentences) or None


def _overlapped_ops(rows: List[Dict]) -> int:
    return sum(1 for row in rows if (overlap_us(row) or 0) > 0)


def _sub_devices(rows: List[Dict]) -> set:
    return {
        str(row.get("sub_device_id", "")).strip()
        for row in rows
        if str(row.get("sub_device_id", "")).strip()
    }


# A caveat names at most this many sub-devices. tt-metal's manager holds a handful.
MAX_NAMED_SUB_DEVICES = MAX_NAMED_IDS
# tt-metal's SubDeviceId is a uint8, which the CSV writes as a number of up to three
# digits. The shape is what is checked, not the range.
_SUB_DEVICE_ID = re.compile(r"[0-9]{1,3}")


def named_sub_devices(sub_devices: Iterable[str]) -> str:
    """The sub-device ids a caveat names, in order: only ids of the shape tt-metal
    writes, and at most `MAX_NAMED_SUB_DEVICES` of them, with the rest counted.

    The ids are a CSV column's text and the caveat is the server's own sentence, the
    one an agent is told to read before acting. Joined whole, a crafted column wrote
    what it liked there, one cell after another.
    """
    distinct = set(sub_devices)
    numbered = sorted(
        (name for name in distinct if _SUB_DEVICE_ID.fullmatch(name)), key=int
    )
    named = numbered[:MAX_NAMED_SUB_DEVICES]
    unnamed = len(distinct) - len(named)
    if not named:
        return "none with an id tt-metal writes, so none is named"
    return ", ".join(named) + (f" and {unnamed} more" if unnamed else "")


def tt_perf_report_architecture_field(
    architecture: Optional[ReportArchitecture],
) -> Dict[str, object]:
    """For an answer with `project_row`'s rows: the `architecture` their report records,
    which tt-perf-report worked their bound, cores, FLOPs and DRAM out for. #2528"""
    return {"tt_perf_report_architecture": architecture}


def project_row(row: Dict, metric: str = DEFAULT_METRIC) -> Dict[str, object]:
    """One performance row as every tool reports it.

    Shared so a row reads the same wherever it appears: `top_ops` ranks it and
    `operation_detail` lists it under the operation that launched it, and two
    projections of one CSV row that disagreed would be the drift the link exists
    to prevent.
    """
    return {
        "id": row.get("id"),
        **cut_op_code("op_code", _display_op_code(row)),
        metric: metric_value(row, metric),
        "cores": metric_number(row, "cores"),
        "bound": row.get("bound") or None,
        # Without it a null bound reads as "fine" when the op was never modelled (#2064).
        "bound_analysis": row.get("bound_analysis") or None,
        "op_category": row.get("op_category") or None,
        "overlap": _rounded(overlap_us(row)),
    }


def overlap_us(row: Dict) -> Optional[float]:
    """The op's device time other ops on the same device had already covered, in μs.

    tt-perf-report leaves it blank unless it measured overlap on a partitioned
    capture, and blank reads as None. Not a sort metric: on merged devices each row
    takes one device's timing, so the values do not add up to any device's overlap.
    """
    return row_cells.column_number("overlap", row.get("overlap"))


def metric_value(row: Dict, metric: str = DEFAULT_METRIC) -> Optional[float]:
    """A row's metric as `project_row` gives it."""
    return _rounded(metric_number(row, metric))


def raw_op_code(row: Dict) -> str:
    """A row's op code before tt-perf-report adds a matmul's shapes or conv config."""
    return str(row.get("raw_op_code") or row.get("op_code") or "").strip()


def _display_op_code(row: Dict) -> object:
    """A row's op code as tt-perf-report names it, else its raw one."""
    return row.get("op_code") or row.get("raw_op_code")


def empty_detail_fields(
    registry: ReportRegistry, handle: str, groups: Sequence[perf_detail.DetailGroup]
) -> perf_detail.EmptyFields:
    """The detail fields no row of the whole report carries, read once per handle."""
    if not perf_detail.has_fields(groups):
        return {}

    def build(instance: Instance) -> perf_detail.EmptyFields:
        return perf_detail.empty_fields(
            canonical_report(registry, handle)["report"], perf_csv_columns(instance)
        )

    return registry.cached_report(
        handle, build, variant=CacheVariant.EMPTY_DETAIL_FIELDS
    )


def row_limit(limit: Optional[int], groups: Sequence[perf_detail.DetailGroup]) -> int:
    return bounded(limit, MAX_DETAILED_LIMIT if groups else MAX_LIMIT)


def _device_meta(instance: Instance) -> Optional[DeviceLogMeta]:
    """The device log's meta, or None where the view's request for it fails."""
    try:
        return DeviceLogProfilerQueries.read_device_meta(instance)
    except OSError:
        return None


def device_architecture(registry: ReportRegistry, handle: str) -> DeviceArchitecture:
    """The architecture the handle's device log names, as the counters route reads it."""
    return DeviceLogProfilerQueries.architecture(registry.get(handle))


def counters_architecture(
    registry: ReportRegistry, handle: str, groups: Sequence[perf_detail.DetailGroup]
) -> DeviceArchitecture:
    """The architecture the `counters` fields' fill hints name groups for, when asked."""
    if perf_detail.DetailGroup.COUNTERS not in groups:
        return DeviceArchitecture.UNKNOWN
    return device_architecture(registry, handle)


def read_flag_inputs(
    registry: ReportRegistry, handle: str, groups: Sequence[perf_detail.DetailGroup]
) -> Optional[perf_flags.FlagInputs]:
    """What the flags read besides a row, when `include` asks for them; once per handle.

    The whole report even for a ranged call: a program first called before a window
    makes its calls inside it repeats, and a window does not change the device's cores.
    """
    if perf_detail.DetailGroup.FLAGS not in groups:
        return None

    def build(instance: Instance) -> perf_flags.FlagInputs:
        return perf_flags.flag_inputs(
            canonical_report(registry, handle)["report"], _device_meta(instance)
        )

    return registry.cached_report(handle, build, variant=CacheVariant.PERF_FLAG_INPUTS)


def top_ops(
    registry: ReportRegistry,
    handle: str,
    by: str = DEFAULT_METRIC,
    limit: Optional[int] = None,
    start_signpost: Optional[str] = None,
    end_signpost: Optional[str] = None,
    include: Optional[List[str]] = None,
) -> Dict[str, object]:
    """The costliest ops by one metric, with the projection that produced them."""
    require_choice("metric", by, SORTABLE_METRICS)
    groups = perf_detail.parse_include(include)
    count = row_limit(limit, groups)

    signposts = SignpostRange.of(start_signpost, end_signpost)
    report = canonical_report(registry, handle, signposts)
    rows = report.get("report", [])
    valued = [
        (value, row) for row in rows if (value := metric_number(row, by)) is not None
    ]
    valued.sort(key=lambda entry: entry[0], reverse=True)
    ranked = [row for _, row in valued[:count]]

    total: float = sum(_summed_metric(row, by) or 0.0 for _, row in valued)
    empty = empty_detail_fields(registry, handle, groups)
    flag_inputs = read_flag_inputs(registry, handle, groups)
    ignored = bool(report.get("signpost_range_ignored"))
    ops = [
        {
            **project_row(row, by),
            "device": row.get("device"),
            "sub_device_id": row.get("sub_device_id") or None,
            # The projection keeps signpost rows deliberately, so the field that
            # tells a marker from an operation has to survive into the response.
            "op_type": row.get("op_type") or None,
            **perf_detail.detail_fields(row, groups, empty),
            **perf_flags.flag_fields(row, flag_inputs),
        }
        for row in ranked
    ]
    # Keyed by the range read, which a report with no signposts reads whole.
    flagged = perf_flags.flagged_rows(
        rows, flag_inputs, key=("range", None if ignored else signposts)
    )

    result: Dict[str, object] = {
        "handle": handle,
        "metric": by,
        "op_count": len(rows),
        "returned": len(ops),
        "ops": ops,
        "projection": projection(signposts, ignored),
        **tt_perf_report_architecture_field(report.get("architecture")),
        **perf_detail.summary(
            groups, empty, counters_architecture(registry, handle, groups)
        ),
        **perf_flags.summary(flag_inputs, flagged),
    }
    if by in ADDITIVE_METRICS:
        result[f"{by}_total"] = round(total, 3)
    caveats = [partitioned_caveat(rows), _uncounted_caveat(by, ops)]
    if any(caveats):
        result["caveat"] = " ".join(caveat for caveat in caveats if caveat)
    return result


def _uncounted_caveat(metric: str, ops: List[Dict]) -> Optional[str]:
    """Why ranking by a hardware counter came back empty."""
    unit = COUNTER_METRICS.get(metric)
    if unit is None or ops:
        return None
    return (
        f"No row carries {metric}, a hardware counter: it is "
        f"{hardware_counters.label_fill_hint(unit.label)}, and an operation without a "
        "compute kernel never has one."
    )


PROGRAM_CACHE_NOTE = (
    "A row is its program's first call when no earlier row in the report has its "
    "program hash, and a repeat call otherwise, as the performance view counts them. "
    "A first call builds its program, so it misses the cache by design. A repeat call "
    "should hit it: a repeat miss built a program the run had already built, which the "
    "performance view flags as a recompute candidate. Calls are grouped by the raw op "
    "code, so one entry holds every shape of an op. first_repeat_miss_perf_id numbers "
    "a row of the performance CSV, not an operation. Rows are merged across devices, so "
    "each carries the cache result of the device its row was taken from."
)


@dataclass
class _ProgramCalls:
    op_code: str
    calls: int = 0
    programs: int = 0
    repeat_calls: int = 0
    repeat_hits: int = 0
    repeat_misses: int = 0
    repeat_unrecorded: int = 0
    first_repeat_miss_perf_id: Optional[str] = None


def _program_calls_entry(entry: _ProgramCalls) -> Dict[str, object]:
    fields = asdict(entry)
    return {**cut_op_code("op_code", fields.pop("op_code")), **fields}


def program_cache(
    registry: ReportRegistry, handle: str, limit: Optional[int] = None
) -> Dict[str, object]:
    """How often each op code built a program again rather than reusing it.

    A hash's first row in report order is a first call (`perf_flags.program_calls`),
    and a later row is a repeat that hit, missed or recorded nothing
    (`perf_flags.repeat_cache_outcome`, the port of `getRepeatCacheOutcome`). A miss is
    the performance view's recompute candidate, and its table footer leaves unrecorded
    repeats out of its hit percentage. The whole report, since a program first called
    before a window would read as a first call inside it.
    """
    count = bounded(limit)
    rows = canonical_report(registry, handle).get("report", [])
    calls_by_op_code: Dict[str, _ProgramCalls] = {}
    for row, first in perf_flags.program_calls(rows):
        op_code = raw_op_code(row)
        entry = calls_by_op_code.setdefault(op_code, _ProgramCalls(op_code))
        entry.calls += 1
        if first:
            entry.programs += 1
            continue
        entry.repeat_calls += 1
        outcome = perf_flags.repeat_cache_outcome(
            row.get("hash"), first, row.get("cache_hit")
        )
        if outcome is perf_flags.RepeatCacheOutcome.HIT:
            entry.repeat_hits += 1
        elif outcome is perf_flags.RepeatCacheOutcome.MISS:
            entry.repeat_misses += 1
            if entry.first_repeat_miss_perf_id is None:
                entry.first_repeat_miss_perf_id = row.get("id")
        else:
            entry.repeat_unrecorded += 1

    entries = list(calls_by_op_code.values())
    repeat_calls = sum(entry.repeat_calls for entry in entries)
    repeat_hits = sum(entry.repeat_hits for entry in entries)
    repeat_misses = sum(entry.repeat_misses for entry in entries)
    repeat_unrecorded = sum(entry.repeat_unrecorded for entry in entries)
    # Out of the repeats that recorded a result: an unrecorded one is neither.
    recorded = repeat_hits + repeat_misses
    ranked = sorted(
        entries,
        key=lambda entry: (-entry.repeat_misses, -entry.repeat_calls, entry.op_code),
    )[:count]
    result: Dict[str, object] = {
        "handle": handle,
        "calls": sum(entry.calls for entry in entries),
        "programs": sum(entry.programs for entry in entries),
        "repeat_calls": repeat_calls,
        "repeat_hits": repeat_hits,
        "repeat_misses": repeat_misses,
        "repeat_unrecorded": repeat_unrecorded,
        "repeat_hit_percent": (
            round(repeat_hits / recorded * 100, 3) if recorded else None
        ),
        "op_code_count": len(entries),
        "returned": len(ranked),
        "grouped_by": "raw_op_code",
        "op_codes": [_program_calls_entry(entry) for entry in ranked],
        "projection": projection(None),
        "note": PROGRAM_CACHE_NOTE,
    }
    caveats = []
    if not entries:
        caveats.append(
            "No row carries a program hash, so there is nothing to count: the capture "
            "has no PROGRAM HASH column, leaves it empty, or holds no device "
            "operations."
        )
    if repeat_unrecorded:
        caveats.append(
            f"{repeat_unrecorded} of {repeat_calls} repeat calls recorded no cache "
            "result. They count as neither hits nor misses, and "
            + (
                "the hit percentage is out of the rest."
                if recorded
                else "there is no hit percentage."
            )
        )
    if perf_flags.cache_looks_disabled(repeat_hits, repeat_misses):
        caveats.append(perf_flags.CACHE_DISABLED_CAVEAT)
    if caveats:
        result["caveat"] = " ".join(caveats)
    return result


@dataclass(frozen=True)
class _ZoneTimingsRead:
    """`zone_timings`' read of the device log, kept per handle with the clock and
    architecture its first line named then. #2248"""

    summary: ZoneSummary
    arch: Optional[str]
    clock_mhz: Optional[float]


def _zone_timings_read(registry: ReportRegistry, handle: str) -> _ZoneTimingsRead:
    def read(instance: Instance) -> _ZoneTimingsRead:
        metadata = DeviceLogProfilerQueries.read_capture_metadata(instance)
        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            summary = queries.query_zone_summary()
        return _ZoneTimingsRead(
            summary,
            # As `_TimedLine.arch` spells it, so the zone tools cannot differ.
            DeviceLogProfilerQueries.raw_architecture_of(
                DeviceLogProfilerQueries.read_device_meta(instance)
            ),
            finite_number(metadata.get("CHIP_FREQ[MHz]")),
        )

    return _per_handle(registry, handle, CacheVariant.ZONE_TIMINGS, read)


def zone_timings(
    registry: ReportRegistry, handle: str, limit: Optional[int] = None
) -> Dict[str, object]:
    """Per-zone, per-RISC totals from the device profiler log."""
    _require_performance_report(registry, handle)
    count = bounded(limit)
    with _as_refusal():
        read = _zone_timings_read(registry, handle)
    summary, clock_mhz = read.summary, read.clock_mhz
    # Filtered whole, so the limit counts only entries whose names can be shown.
    listed, too_long = _shown_and_dropped(
        summary.zones,
        lambda entry: name_fits(cast(str, entry["zone"]), MAX_ZONE_NAME_LENGTH)
        and _risc_shown(cast(str, entry["risc"])),
        count,
    )

    zones = []
    for entry in listed:
        total_cycles = cast(Optional[int], entry["total_cycles"])
        zones.append(
            {
                **entry,
                # A megahertz clock ticks once per microsecond, so cycles over
                # MHz is already microseconds.
                # `is not None`, not truthiness: a zone that opened and closed
                # on the same cycle is a measured zero, not a missing duration.
                "total_us": (
                    round(total_cycles / clock_mhz, 3)
                    if total_cycles is not None and clock_mhz
                    else None
                ),
            }
        )

    result: Dict[str, object] = {
        "handle": handle,
        "arch": read.arch,
        "clock_mhz": clock_mhz,
        "returned": len(zones),
        "zones": zones,
        # Said plainly because the number invites the other reading: a zone on 130
        # cores reports the sum of all 130, not how long the phase took.
        "note": (
            "Cycles are summed across every core that ran the zone, so these are "
            "occupancy totals rather than elapsed time. Durations need the `type` "
            "column to pair starts with ends; a capture without it reports "
            "occurrences only."
        ),
    }
    if too_long:
        result["zones_unlisted_too_long"] = too_long
    caveats = [_pairing_caveat(summary.pairing, "these totals")]
    if summary.malformed:
        caveats.append(_unreadable_rows_caveat(summary.malformed))
    caveat = " ".join(filter(None, caveats))
    if caveat:
        result["caveat"] = caveat
    return result


def _require_distinct_captures(registry: ReportRegistry, handles: List[str]) -> None:
    """Refuse a capture given twice: it would be compared with itself, or counted twice
    in a median. By its CSV alone: a diff compares nothing an architecture changes."""
    handle_by_csv: Dict[FileSource, str] = {}
    for handle in handles:
        capture = _pin_source(registry, handle)
        if capture is None:
            continue
        earlier = handle_by_csv.get(capture.csv)
        if earlier is not None:
            given = (
                f"{handle!r} is given twice"
                if earlier == handle
                else f"{earlier!r} and {handle!r} are the same capture"
            )
            raise ValueError(f"{given}; pass each capture once")
        handle_by_csv[capture.csv] = handle


def _read_op_signatures(instance: Instance) -> Optional[op_signatures.Signatures]:
    capture = _pinned_capture()
    if capture is None:
        path = OpsPerformanceQueries.get_local_ops_perf_file_path(instance)
        with open_perf_csv(path) as csv_file:
            return op_signatures.read_signatures(csv_file)
    with (
        _reading_performance_file(capture.csv.path),
        open_perf_csv(capture.csv.path) as csv_file,
    ):
        _require_unchanged(capture.csv, csv_file)
        signatures = op_signatures.read_signatures(csv_file)
        _require_unchanged(capture.csv, csv_file)
        return signatures


def _op_signatures(registry: ReportRegistry, handle: str) -> op_signatures.Signatures:
    """The handle's tensor signatures by CSV position, read once per capture."""
    try:
        signatures = _per_capture(
            registry, handle, CacheVariant.OP_SIGNATURES, _read_op_signatures
        )
    except DataFormatError as error:
        # A refusal, as the same unreadable CSV is when the report is generated.
        raise ValueError(f"{handle!r}: {error}") from error
    if signatures is None:
        raise ValueError(
            f"the performance CSV behind {handle!r} has no INPUT_n or OUTPUT_n "
            "columns, so its operations have no signature to match on; use match "
            "op_code"
        )
    return signatures


def _read_hardware_counters(instance: Instance) -> hardware_counters.CounterTable:
    capture = _pinned_capture()
    if capture is None:
        path = OpsPerformanceQueries.get_local_ops_perf_file_path(instance)
        with open_perf_csv(path) as csv_file:
            return hardware_counters.read_table(csv_file)
    with (
        _reading_performance_file(capture.csv.path),
        open_perf_csv(capture.csv.path) as csv_file,
    ):
        _require_unchanged(capture.csv, csv_file)
        table = hardware_counters.read_table(csv_file)
        _require_unchanged(capture.csv, csv_file)
        return table


def counter_table(
    registry: ReportRegistry, handle: str
) -> hardware_counters.CounterTable:
    """Every counter column of the handle's capture by CSV position, read once per
    capture, and empty for a capture without them."""
    try:
        return _per_capture(
            registry,
            handle,
            CacheVariant.HARDWARE_COUNTERS,
            _read_hardware_counters,
        )
    except DataFormatError as error:
        raise ValueError(f"{handle!r}: {error}") from error


def _read_sum_profiled(instance: Instance) -> bool:
    capture = _pinned_capture()
    if capture is None:
        return OpsPerformanceReportQueries.read_sum_profiled(
            OpsPerformanceQueries.get_local_ops_perf_file_path(instance)
        )
    # Path-stat bracket, as `_sum_profiled`'s file-level cache opens its own CSV:
    # a rewrite or newer sibling of the pinned path is refused as `_capture_changed`.
    if FileSource.at(capture.csv.path) != capture.csv:
        raise PerformanceSourceChanged(subject=os.path.basename(capture.csv.path))
    found = OpsPerformanceReportQueries.read_sum_profiled(capture.csv.path)
    if FileSource.at(capture.csv.path) != capture.csv:
        raise PerformanceSourceChanged(subject=os.path.basename(capture.csv.path))
    return found


def sum_profiled(registry: ReportRegistry, handle: str) -> bool:
    """Whether the handle's capture had sum profiling, read from its CSV, every device's
    rows, by the counters route's reader. Kept here once per capture, above that
    reader's own per-file cache; a failed read fails the call and is not kept."""
    return _per_capture(
        registry, handle, CacheVariant.SUM_PROFILING, _read_sum_profiled
    )


def hardware_counter_table(
    registry: ReportRegistry, handle: str
) -> hardware_counters.CounterTable:
    """`counter_table`, refused, naming the flag, for a capture without counters."""
    table = counter_table(registry, handle)
    if not table.header.has_counters:
        raise ValueError(
            f"the performance CSV behind {handle!r} has no hardware counter columns. "
            f"Capture with {hardware_counters.CAPTURE_FLAG}=<groups>, such as "
            f"{hardware_counters.EXAMPLE_GROUPS} in one pass, or all with "
            f"{hardware_counters.MULTIPASS_FLAG}."
        )
    return table


def _op_code_key(row: Dict) -> Optional[str]:
    return str(_display_op_code(row) or "").strip() or None


def _signature_key(
    row: Dict, signatures: List[Optional[str]]
) -> Optional[Tuple[str, str]]:
    op_code = raw_op_code(row)
    if not op_code:
        return None
    position = csv_position(row)
    signature = (
        signatures[position]
        if position is not None and 0 <= position < len(signatures)
        else None
    )
    return op_code, signature or ""


def _readable_signatures(
    registry: ReportRegistry, handle: str
) -> Optional[List[Optional[str]]]:
    """The handle's signatures, or None where they cannot be read: a diff by op code
    must not fail on them."""
    try:
        return _op_signatures(registry, handle).by_position
    except (OSError, ValueError):
        return None


# The summable metrics, all summed in one pass.
_DIFF_METRICS = tuple(sorted(ADDITIVE_METRICS))

# By match; signature totals are None where the CSV's signatures could not be read.
_DiffTotals = Dict[report_diff.DiffMatch, Optional[report_diff.CaptureTotals]]


def _diff_totals(
    registry: ReportRegistry,
    handle: str,
    signposts: Optional[SignpostRange],
    ignored: bool,
    keep_report: bool,
    grouping: report_diff.DiffMatch,
) -> _DiffTotals:
    """A capture's group totals for every summable metric, by op code and, once a
    signature diff asks, by signature, kept per handle and range: asked again with other
    thresholds, another metric or a match already read, a diff reads no report.

    Kept by the handle alone, as a degraded report is, so loading the capture again
    reads it again. Unless `keep_report`, a report no tool has kept is read for its
    totals and dropped, so its signature totals are summed with its op codes rather
    than at a later signature diff that would generate it again. A degraded report's
    totals are not kept at all: the handle may drop or evict that report, and its next
    read would then disagree with them.
    """

    def summed(
        report: Dict, key_of: Callable[[Dict], Optional[Hashable]]
    ) -> report_diff.CaptureTotals:
        rows = report.get("report", [])
        return report_diff.capture_totals(
            rows,
            _DIFF_METRICS,
            _summed_metric,
            key_of,
            frozenset(_sub_devices(rows)),
            bool(report.get(_DEGRADED_KEY)),
            _overlapped_ops(rows),
        )

    def by_signature(report: Dict) -> Optional[report_diff.CaptureTotals]:
        # A second read of the CSV, so an op code diff doesn't pay for it.
        signatures = _readable_signatures(registry, handle)
        if signatures is None:
            return None
        return summed(report, lambda row: _signature_key(row, signatures))

    def build(instance: Instance) -> _DiffTotals:
        report = canonical_report(registry, handle, signposts, keep=keep_report)
        totals: _DiffTotals = {
            report_diff.DiffMatch.OP_CODE: summed(report, _op_code_key)
        }
        if not keep_report or grouping is report_diff.DiffMatch.SIGNATURE:
            totals[report_diff.DiffMatch.SIGNATURE] = by_signature(report)
        if report.get(_DEGRADED_KEY):
            raise UnkeptSnapshot(totals)
        return totals

    totals = registry.cached_report(
        handle,
        build,
        variant=CacheVariant.DIFF_TOTALS,
        scope=None if ignored else signposts,
    )
    if (
        grouping is report_diff.DiffMatch.SIGNATURE
        and report_diff.DiffMatch.SIGNATURE not in totals
    ):
        report = canonical_report(registry, handle, signposts, keep=keep_report)
        if report.get(_DEGRADED_KEY):
            # Not kept, as no degraded report's totals are.
            return {**totals, report_diff.DiffMatch.SIGNATURE: by_signature(report)}
        # Kept beside the op code totals, so the next signature diff reads no report.
        totals[report_diff.DiffMatch.SIGNATURE] = by_signature(report)
    return totals


def _measured_fields(calls_by_side: Dict[str, Tuple[int, int]]) -> Dict[str, int]:
    """Each side's measured calls where any side's figure covers fewer calls than ran,
    given (measured, calls) by side: without them a partial total reads as a speed-up.
    """
    if all(measured == calls for measured, calls in calls_by_side.values()):
        return {}
    return {
        f"measured_{side}": measured for side, (measured, _) in calls_by_side.items()
    }


def _percent_of(move: float, before: float) -> Optional[float]:
    """A `report_diff.delta` as a percentage of the figure it moved from; None from zero."""
    return share_percent(move, abs(report_diff.as_answered(before)))


def _read_device_facts(instance: Instance) -> Dict[str, object]:
    # Read as the flags read the device's cores, so the two cannot disagree about it.
    meta = _device_meta(instance) or DeviceLogMeta()
    return {
        "arch": meta.architecture,
        "clock_mhz": meta.frequency,
        "max_compute_cores": meta.max_cores,
    }


def _capture_facts(
    registry: ReportRegistry, handle: str, match: report_diff.DiffMatch
) -> Dict[str, object]:
    """What a capture ran on: its device log's header, read once per capture as its
    rows are, and its CSV's devices; with signatures, how it records tensor sizes."""
    facts = dict(
        _per_capture(registry, handle, CacheVariant.CAPTURE_FACTS, _read_device_facts)
    )
    try:
        facts["device_count"] = _signposts(registry, handle).device_count
    except (DataFormatError, OSError, ValueError):
        facts["device_count"] = None
    if match is report_diff.DiffMatch.SIGNATURE:
        logical = _op_signatures(registry, handle).logical_sizes
        facts[report_diff.TENSOR_SIZES] = (
            report_diff.LOGICAL_TENSOR_SIZES
            if logical
            else report_diff.PADDED_TENSOR_SIZES
        )
    return facts


def _compared_facts(
    registry: ReportRegistry, handles: List[str], match: report_diff.DiffMatch
) -> Tuple[Dict[str, Dict[str, object]], Dict[str, List[str]]]:
    """Each fact the captures disagree on, by handle; and each fact some or all of them
    lack, with the handles that lack it: unknown on every side is not equal."""
    facts_by_handle = {
        handle: _capture_facts(registry, handle, match) for handle in handles
    }
    compared = (
        report_diff.COMPARED_FACTS
        if match is report_diff.DiffMatch.SIGNATURE
        else report_diff.HARDWARE_FACTS
    )
    mismatched: Dict[str, Dict[str, object]] = {}
    unverified: Dict[str, List[str]] = {}
    for fact in compared:
        known = {
            handle: facts[fact]
            for handle, facts in facts_by_handle.items()
            if facts.get(fact) is not None
        }
        if len(set(known.values())) > 1:
            mismatched[fact] = known
        if len(known) < len(facts_by_handle):
            unverified[fact] = [
                handle for handle in facts_by_handle if handle not in known
            ]
    return mismatched, unverified


def _pairing_caveat(pairing: Dict[str, int], figures: str) -> Optional[str]:
    """Say what did not pair, which is invisible from the paired figures themselves.

    A truncated capture leaves starts open and a capture that begins mid-zone
    leaves ends unmatched. Either way ``figures`` describe only what paired.
    """
    if not any(pairing.values()):
        return None
    caveat = (
        f"{pairing['unmatched_starts']} zone starts and "
        f"{pairing['unmatched_ends']} ends did not pair, so {figures} "
        "cover only the zones that did. A capture stopped mid-run is the "
        "usual cause."
    )
    if pairing["dropped_starts"]:
        caveat += (
            f" A further {pairing['dropped_starts']} starts were dropped at "
            "the open-zone ceiling, which a well-formed capture does not "
            "reach — treat this log as malformed."
        )
    return caveat


# The cells a zone read leaves a row out for, as its caveat and refusal name them.
_UNREADABLE_CELLS = f"a slot, core, run or cycle count {UNREADABLE_NUMBER_REASON}"


def _unreadable_rows_caveat(malformed: int) -> str:
    """Say how many rows a zone read left out as unreadable, in the words
    `zone_timings` and `zone_intervals` share."""
    return f"{malformed} rows have {_UNREADABLE_CELLS}, and were left out."


CORE_SPREAD_NOTE = (
    "A core's span runs from its first kernel start to its last kernel end across "
    "its RISCs, which is how tt-metal measures per-core kernel duration; by_risc "
    "gives each RISC's own kernel time. imbalance is max over median. Cores are "
    "compared within the one device each op names, since device clocks are not "
    "comparable: a merged row is the slowest device's, except an all-gather, "
    "reduce-scatter or all-reduce, whose row is the first device's but whose "
    "device_time is the mean across devices, so its core spans need not match it. "
    "per_core_*_us are the performance CSV's own figures, where it has them. A row "
    "reads only the zones inside its own firmware cycles, so each replay of a traced "
    "op is its own. slowest_cores are the device log's NOC coordinates, not logical "
    "worker coordinates. Times are microseconds."
)

# Enough to say where the stragglers sit without listing a 130-core grid.
SLOWEST_CORES = 5
# tt-metal's `RiscType` has 32 members and a Quasar Tensix core runs 24 of them;
# more names than that are the capture's text.
MAX_LISTED_RISCS = 32

_PERF_PER_CORE_FIELDS = ("per_core_min_us", "per_core_max_us", "per_core_avg_us")


def _spread(durations_us: List[float]) -> Dict[str, Optional[float]]:
    median = statistics.median(durations_us)
    longest = max(durations_us)
    return {
        "min_us": _rounded(min(durations_us)),
        "median_us": _rounded(median),
        "max_us": _rounded(longest),
        # Null rather than infinite: a median of zero cycles has no ratio.
        "imbalance": round(longest / median, 3) if median else None,
    }


def _core_figures(cores: Dict[tuple, CoreSpan], clock_mhz: float) -> Dict[str, object]:
    """One op's spread across its cores, and per RISC, in microseconds."""
    # A megahertz clock ticks once per microsecond, so cycles over MHz is already
    # microseconds.
    core_us = {
        core: (span.end - span.start) / clock_mhz for core, span in cores.items()
    }
    risc_us: Dict[str, List[float]] = defaultdict(list)
    for span in cores.values():
        for risc, cycles in span.risc_cycles.items():
            risc_us[risc].append(cycles / clock_mhz)
    slowest = sorted(core_us.items(), key=lambda item: item[1], reverse=True)
    listed, too_long, past_cap = _listing(
        sorted(risc_us), _risc_shown, MAX_LISTED_RISCS
    )
    figures: Dict[str, object] = {
        "cores_in_log": len(cores),
        "core_span": _spread(list(core_us.values())),
        "by_risc": {risc: _spread(risc_us[risc]) for risc in listed},
        "slowest_cores": [
            {"x": int(x), "y": int(y), "span_us": _rounded(duration)}
            for (x, y), duration in slowest[:SLOWEST_CORES]
        ],
    }
    if too_long:
        figures["by_risc_unlisted_too_long"] = too_long
    if past_cap:
        figures["by_risc_unlisted_past_cap"] = past_cap
    return figures


def _spannable(row: Dict) -> bool:
    """Whether a row is a device op with zones the log could hold."""
    return (
        not is_signpost_row(row)
        and whole_number(row.get("global_call_count")) is not None
        and whole_number(row.get("device")) is not None
    )


def _spread_rows(
    rows: List[Dict], perf_id: Optional[str], limit: Optional[int]
) -> List[Dict]:
    """The one row asked for, or the costliest device ops by device time."""
    if perf_id is None:
        return costliest_rows(rows, _spannable)[: bounded(limit, MAX_DETAILED_LIMIT)]

    (row,) = perf_rows(rows, [perf_id])
    if not _spannable(row):
        raise ValueError(
            f"row {perf_id} ({shown_op_code(_display_op_code(row))}) has no global "
            "call count or device, so it is a host op with no zones in the device log"
        )
    return [row]


def _span_request(row: Dict) -> SpanRequest:
    """A spannable row's run, and its firmware window where it has one."""
    run = (
        cast(int, whole_number(row.get("global_call_count"))),
        cast(int, whole_number(row.get("device"))),
    )
    start = whole_number(row.get("device_fw_start_cycle"))
    end = whole_number(row.get("device_fw_end_cycle"))
    window = (start, end) if start is not None and end is not None else None
    if window is not None and window[0] > window[1]:
        window = None
    return SpanRequest(run, window)


@dataclass(frozen=True)
class _CoreSpreadIndex:
    """Every device op's spread, kept per handle so drilling in costs one log read.

    An op's figures grow with the RISCs it lists, to about 16 KB at
    `MAX_LISTED_RISCS`.
    """

    figures: Dict[SpanRequest, Dict[str, object]]
    zoned: frozenset
    # Runs where some row's own window held zones: a row of one with an empty
    # window lost its replay's zones, rather than reading another execution's log.
    windows_held: frozenset
    pairing: Dict[DeviceRun, Dict[str, int]]
    malformed: Dict[int, int]
    # How many of the report's rows share each run, which a windowless row's
    # figures pool over.
    rows_per_run: Dict[DeviceRun, int]
    # The log's clock and architecture when the figures were read, kept with them:
    # a log rewritten since must not pair its new clock with the old figures.
    clock_mhz: int
    arch: Optional[str]


def _core_spread_index(
    registry: ReportRegistry, handle: str, rows: List[Dict], timed: _TimedLine
) -> _CoreSpreadIndex:
    def build(instance: Instance) -> _CoreSpreadIndex:
        requests = [_span_request(row) for row in rows if _spannable(row)]
        with _as_refusal(), DeviceLogProfilerQueries(instance, stream=True) as queries:
            read: CoreSpans = queries.query_core_spans(set(requests))
        held = [request for request, cores in read.spans.items() if cores]
        return _CoreSpreadIndex(
            figures={
                request: _core_figures(read.spans[request], timed.clock_mhz)
                for request in held
            },
            zoned=frozenset(read.zoned),
            windows_held=frozenset(
                request.run for request in held if request.window is not None
            ),
            pairing=read.pairing,
            malformed=read.malformed,
            rows_per_run=dict(Counter(request.run for request in requests)),
            clock_mhz=timed.clock_mhz,
            arch=timed.arch,
        )

    return registry.cached_report(handle, build, variant=CacheVariant.CORE_SPREAD)


def _summed_pairing(
    pairing: Dict[DeviceRun, Dict[str, int]], runs: Set[DeviceRun]
) -> Dict[str, int]:
    """The pairing counts of the given runs only."""
    summed = {"unmatched_starts": 0, "unmatched_ends": 0, "dropped_starts": 0}
    for run in runs:
        for name, count in pairing.get(run, {}).items():
            summed[name] += count
    return summed


def core_spread(
    registry: ReportRegistry,
    handle: str,
    perf_id: Optional[str] = None,
    limit: Optional[int] = None,
) -> Dict[str, object]:
    """How evenly one operation's kernel time fell across the cores that ran it.

    A perf row times an op once, as its slowest core; whether every core took that
    long or a few stragglers set it is in the device log. The row's global call
    count is the log's `run host ID` and its device the log's `PCIe slot`, so
    each op is read on the one device its row came from, and the row's firmware
    window keeps a traced op's replays, or another run's zones under the same call
    count, out of it. #2173
    """
    _require_performance_report(registry, handle)
    instance = registry.get(handle)
    # The cheap refusals first: they need no report generated. One read of the log's
    # first line gives the clock, the capture check and the index alike.
    timed = _require_timed_line(handle, instance, "per-core kernel zones to read")
    # A cached report answers without asking where it came from, and the log is
    # read live: rows of a rewritten CSV would be joined to zones they never had.
    _require_same_source(registry, handle, instance, timed)
    report = canonical_report(registry, handle)
    report_rows = report.get("report", [])
    rows = _spread_rows(report_rows, perf_id, limit)
    index = _core_spread_index(registry, handle, report_rows, timed)

    ops: List[Dict[str, object]] = []
    short = over = absent = outside = lost = pooled = 0
    for row in rows:
        request = _span_request(row)
        figures = index.figures.get(request)
        # As the entry reports it, so a caveat never counts cores the entry doesn't show.
        perf_cores = metric_number(row, "cores")
        detail = perf_detail.detail_fields(row, (perf_detail.DetailGroup.CORES,))
        call_count, device = request.run
        entry: Dict[str, object] = {
            **project_row(row),
            "device": device,
            "global_call_count": call_count,
            "in_log": figures is not None,
            **{name: detail.get(name) for name in _PERF_PER_CORE_FIELDS},
        }
        if figures is None:
            if request.run in index.windows_held:
                lost += 1
            elif request.run in index.zoned:
                outside += 1
            else:
                absent += 1
        else:
            entry.update(figures)
            cores_in_log = cast(int, figures["cores_in_log"])
            if perf_cores is not None and cores_in_log < perf_cores:
                short += 1
            if perf_cores is not None and cores_in_log > perf_cores:
                over += 1
            if request.window is None and index.rows_per_run.get(request.run, 0) > 1:
                pooled += 1
        ops.append(entry)

    result: Dict[str, object] = {
        "handle": handle,
        "arch": index.arch,
        "clock_mhz": index.clock_mhz,
        "returned": len(ops),
        "ops": ops,
        "projection": projection(None),
        **tt_perf_report_architecture_field(report.get("architecture")),
        "note": CORE_SPREAD_NOTE,
    }
    caveats = []
    if absent:
        caveats.append(
            f"{absent} of {len(ops)} operations have no kernel zones in the device "
            "log for their call count and device (in_log is false): the log covers "
            "other runs, or it stopped before them."
        )
    if outside:
        caveats.append(
            f"{outside} of {len(ops)} operations have kernel zones under their call "
            "count and device, but none inside the row's own firmware cycles "
            "(in_log is false): the log's zones for that call count belong to "
            "another execution, so this device log is likely not the one this "
            "performance CSV was captured with."
        )
    if lost:
        caveats.append(
            f"{lost} of {len(ops)} operations have no kernel zones inside their own "
            "firmware cycles, while other rows of their call count and device do "
            "(in_log is false). A profiler buffer that filled partway through a "
            "trace drops later replays' zones this way; tt-metal reports that only "
            "in its host log. A device log from another execution is the other "
            "cause."
        )
    if pooled:
        caveats.append(
            f"{pooled} of {len(ops)} operations share their call count and device "
            "with other rows -- a traced op's replays -- and their rows carry no "
            "firmware cycles to tell them apart, so their figures pool every such "
            "row's zones."
        )
    if short:
        caveats.append(
            f"{short} of {len(ops)} operations recorded kernel zones on fewer cores "
            "than their row's cores, so their spread covers only the cores that did. "
            "Dropped "
            "markers or a truncated capture would cause it; tt-metal reports a full "
            "profiler buffer only in its host log, never in the device log."
        )
    if over:
        caveats.append(
            f"{over} of {len(ops)} operations recorded kernel zones on more cores "
            "than their row's cores, as a DRAM-sharded matmul's helper cores do: "
            "their median and imbalance mix cores with different roles, while "
            "max_us and slowest_cores still name the cores that set the time."
        )
    runs = {_span_request(row).run for row in rows}
    malformed = sum(
        index.malformed.get(run_id, 0) for run_id in {run_id for run_id, _ in runs}
    )
    if malformed:
        # No "run": `query_core_spans` keeps only rows of a requested run before this.
        caveats.append(
            f"{malformed} kernel rows of these operations' call counts have a slot, "
            f"core or cycle count {UNREADABLE_NUMBER_REASON}, and were left out, so the "
            "figures cover only the rows that were readable."
        )
    pairing_caveat = _pairing_caveat(
        _summed_pairing(index.pairing, runs), "these spans"
    )
    if pairing_caveat:
        caveats.append(pairing_caveat)
    if caveats:
        result["caveat"] = " ".join(caveats)
    return result


# Zone names a refusal lists, most started first.
MAX_LISTED_ZONES = MAX_LISTED_SIGNPOSTS
# A zone name past this many bytes is the capture's text, not ours: no zone tool shows
# it, and a zone asked for by such a name is refused, as a signpost's is.
MAX_ZONE_NAME_LENGTH = MAX_SIGNPOST_NAME_LENGTH
# A RISC name past this many bytes is the capture's text too; tt-metal's longest,
# QUASAR_NEO3_TRISC3, is 18.
MAX_RISC_NAME_LENGTH = 32


def _risc_shown(risc: str) -> bool:
    return name_fits(risc, MAX_RISC_NAME_LENGTH)


ZONE_INTERVALS_NOTE = (
    "An interval runs from one start of the zone to its next start on the same core's "
    "RISC within one run: for a zone placed once per loop iteration, one iteration's "
    "time. A run begins at each kernel start, which also parts a traced op's replays, "
    "and at each change of run host ID, so dispatch between runs is never an interval. "
    "Devices are never pooled, since each runs its own clock: by_device gives each "
    "device's intervals, and by_core_risc ranks the core-RISC timelines that have "
    "intervals by median interval, slowest first. Cores are the device log's NOC "
    "coordinates. Times are microseconds."
)


def _require_timed_line(handle: str, instance: Instance, what: str) -> _TimedLine:
    """A handle's device log's first line and the clock it names; refused, as having no
    ``what``, without a log or a clock. `_inventory`'s `zones_timed` lists a tool on
    the same terms."""
    log = DeviceLogProfilerQueries.DEVICE_LOG_FILE
    if DeviceLogProfilerQueries.device_log_path(instance) is None:
        raise ValueError(
            f"{handle!r} has no {log} beside its performance CSV, so there are no {what}"
        )
    meta = DeviceLogProfilerQueries.read_device_meta(instance)
    clock_mhz = DeviceLogProfilerQueries.clock_of(meta)
    if meta is None or clock_mhz is None:
        raise ValueError(
            f"{log} records no positive CHIP_FREQ[MHz] in its first line, so its "
            "cycles cannot be read as time"
        )
    return _TimedLine(meta, clock_mhz)


def _interval_figures(
    timelines: Sequence[ZoneRepeats], clock_mhz: int
) -> Dict[str, Optional[float]]:
    """The median, min and max of some timelines' intervals together, in µs."""
    statistics = interval_statistics(timelines)
    if statistics is None:
        return {"median_us": None, "min_us": None, "max_us": None}
    median, least, most = statistics
    return {
        "median_us": _rounded(median / clock_mhz),
        "min_us": _rounded(least / clock_mhz),
        "max_us": _rounded(most / clock_mhz),
    }


def _repeats_figures(
    timelines: Sequence[ZoneRepeats],
    clock_mhz: int,
    figures: Optional[Dict[str, Optional[float]]] = None,
) -> Dict:
    """What `by_device` and `by_core_risc` both give, over some timelines together;
    ``figures`` are their interval figures where already read."""
    return {
        "occurrences": sum(repeats.occurrences for repeats in timelines),
        "runs": sum(repeats.runs for repeats in timelines),
        "intervals": sum(len(repeats.intervals) for repeats in timelines),
        **(figures or _interval_figures(timelines, clock_mhz)),
        "runs_at_marker_limit": sum(repeats.full_runs for repeats in timelines),
    }


@dataclass(frozen=True)
class _ZoneIntervalsRead:
    """Every zone's intervals from one read of the device log, kept per handle with the
    clock and architecture the log named then, so a later call reads nothing more --
    except where the pass cannot hold the log, or leaves the zone asked for to be read
    alone, when each call reads that zone alone. #2248"""

    # None where one pass cannot read the log as each zone's own read would.
    zones: Optional[ZoneIntervalPass]
    clock_mhz: int
    arch: Optional[str]


def _zone_intervals_read(
    registry: ReportRegistry, handle: str, timed: _TimedLine
) -> _ZoneIntervalsRead:
    """Every zone's intervals, read at `timed`'s clock and architecture where the
    handle has read none yet."""

    def read(instance: Instance) -> _ZoneIntervalsRead:
        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            zones = queries.query_every_zone_intervals()
        return _ZoneIntervalsRead(zones, timed.clock_mhz, timed.arch)

    return _per_handle(registry, handle, CacheVariant.ZONE_INTERVALS, read)


def _zone_read(
    registry: ReportRegistry, handle: str, zone: str, timed: _TimedLine
) -> Tuple[ZoneIntervals, int, Optional[str]]:
    """``zone``'s read, with the clock and architecture it was read at: from the
    handle's read of every zone, or alone at ``timed``'s where that cannot hold it."""
    instance = registry.get(handle)
    with _as_refusal():
        kept = _zone_intervals_read(registry, handle, timed)
        found = kept.zones.intervals(zone) if kept.zones is not None else None
        if found is not None:
            return found, kept.clock_mhz, kept.arch
        with DeviceLogProfilerQueries(instance, stream=True) as queries:
            read = queries.query_zone_intervals(zone)
    return read, timed.clock_mhz, timed.arch


def _unreadable_zone(zone: str, read: ZoneIntervals) -> str:
    return (
        f"{zone!r} starts {read.zone_starts[zone]} times in "
        f"{DeviceLogProfilerQueries.DEVICE_LOG_FILE}, but none could be read: "
        f"{read.malformed_starts} have {_UNREADABLE_CELLS}, and "
        f"{read.untracked_starts} lie on core-RISC timelines "
        f"past the {MAX_ZONE_TIMELINES} followed at once"
    )


def _unknown_zone(zone: str, read: ZoneIntervals) -> str:
    log = DeviceLogProfilerQueries.DEVICE_LOG_FILE
    if not read.zone_starts:
        return f"{log} records no zone starts, so there is no {zone!r} to time"
    listed, too_long = _short_names(
        read.zone_starts.most_common(), MAX_ZONE_NAME_LENGTH, MAX_LISTED_ZONES
    )
    named = ", ".join(f"{name!r} ({count})" for name, count in listed)
    refusal = f"no zone named {zone!r} starts in {log}. " + (
        f"Its zones by starts, most first: {named}"
        if named
        else "None of its zone names is short enough to list"
    )
    unlisted, too_long_note = _unlisted_names(
        len(read.zone_starts), listed, too_long, MAX_ZONE_NAME_LENGTH
    )
    if unlisted:
        refusal += f", and {unlisted} more"
    refusal += too_long_note
    if read.zone_names_capped:
        refusal += (
            f"; the log names more zones than the {MAX_COUNTED_ZONE_NAMES} counted"
        )
    return refusal


def zone_intervals(
    registry: ReportRegistry, handle: str, zone: str, limit: Optional[int] = None
) -> Dict[str, object]:
    """How long a zone that recurs within a run takes from one start to the next.

    A zone placed once per loop iteration gives the iteration's steady-state time, read
    per device, core and RISC and never pooled across devices. #2155
    """
    _require_performance_report(registry, handle)
    if not isinstance(zone, str) or not zone.strip():
        raise ValueError("zone must name a zone the device log records")
    name = zone.strip()
    require_name_fits("zone", "zone", name, MAX_ZONE_NAME_LENGTH)
    count = bounded(limit)
    instance = registry.get(handle)
    read, clock_mhz, arch = _zone_read(
        registry, handle, name, _require_timed_line(handle, instance, "zones to time")
    )
    if not read.timelines:
        if read.zone_starts.get(name):
            raise ValueError(_unreadable_zone(name, read))
        raise ValueError(_unknown_zone(name, read))

    by_device: Dict[int, List[Tuple[Tuple[int, int, str], ZoneRepeats]]] = defaultdict(
        list
    )
    for (slot, x, y, risc), repeats in read.timelines.items():
        by_device[slot].append(((x, y, risc), repeats))
    devices = [
        {
            "device": slot,
            "cores": len({(x, y) for (x, y, _), _ in by_device[slot]}),
            **_repeats_figures([repeats for _, repeats in by_device[slot]], clock_mhz),
        }
        for slot in sorted(by_device)
    ]

    # Ranked on the figures as shown, so a tie the answer shows is broken by the
    # maximum it shows; only the timelines returned are built into entries.
    figures_by_timeline = {
        timeline: _interval_figures([repeats], clock_mhz)
        for timeline, repeats in read.timelines.items()
        if repeats.intervals
    }
    ranked = sorted(
        figures_by_timeline,
        key=lambda timeline: (
            -cast(float, figures_by_timeline[timeline]["median_us"]),
            -cast(float, figures_by_timeline[timeline]["max_us"]),
            timeline,
        ),
    )
    listed, too_long = _shown_and_dropped(
        ranked, lambda timeline: _risc_shown(timeline[3]), count
    )
    shown = []
    for timeline in listed:
        slot, x, y, risc = timeline
        shown.append(
            {
                "device": slot,
                "x": x,
                "y": y,
                "risc": risc,
                **_repeats_figures(
                    [read.timelines[timeline]],
                    clock_mhz,
                    figures_by_timeline[timeline],
                ),
            }
        )
    result: Dict[str, object] = {
        "handle": handle,
        "zone": name,
        "arch": arch,
        "clock_mhz": clock_mhz,
        "device_count": len(devices),
        "by_device": devices[:MAX_LIMIT],
        "timeline_count": len(ranked),
        "returned": len(shown),
        "by_core_risc": shown,
        "note": ZONE_INTERVALS_NOTE,
    }
    if too_long:
        result["by_core_risc_unlisted_too_long"] = too_long

    caveats = _zone_interval_caveats(name, read, len(ranked))
    if caveats:
        result["caveat"] = " ".join(caveats)
    return result


def _zone_interval_caveats(zone: str, read: ZoneIntervals, recurring: int) -> List[str]:
    caveats = []
    timelines = len(read.timelines)
    # A run counts once per start's timeline, so more starts than runs means a repeat.
    repeated = any(
        repeats.occurrences > repeats.runs for repeats in read.timelines.values()
    )
    if not repeated:
        caveats.append(
            f"{zone!r} never started twice in one run on any core's RISC, so it has no "
            "intervals: a firmware or kernel zone marks each run once, and a zone "
            "inside a loop needs two iterations in one run."
        )
    elif not recurring:
        caveats.append(
            f"{zone!r} started more than once in a run, but none of its intervals is "
            "usable: each was left out for a reason given below."
        )
    elif recurring < timelines:
        caveats.append(
            f"{timelines - recurring} of {timelines} core-RISC timelines have no usable "
            f"intervals of {zone!r}, so they are not ranked."
        )
    full_runs = sum(repeats.full_runs for repeats in read.timelines.values())
    if full_runs:
        full_timelines = sum(
            1 for repeats in read.timelines.values() if repeats.full_runs
        )
        caveats.append(
            f"On {full_runs} runs across {full_timelines} core-RISC timelines, the zones "
            f"a RISC recorded filled its L1 profiler buffer: {L1_ZONE_MARKER_CAPACITY} "
            f"markers ({L1_ZONE_MARKER_CAPACITY // 2} zones) since the run began or the "
            "profiler last flushed it (runs_at_marker_limit). tt-metal records no zone "
            "while the buffer is full, so those runs can be missing occurrences from "
            "then until the run ended or the profiler flushed; the intervals they "
            "recorded are still the zone's."
        )
    if read.accumulated:
        caveats.append(
            "This log holds PROFILER-DRAM-PUSH or PROFILER-NOC-FLUSH zones, which "
            "tt-metal writes only in its accumulate mode, where one L1 buffer spans "
            "several runs: runs_at_marker_limit can miss a run whose zones it cut short."
        )
    if read.timestamped:
        caveats.append(
            "This log also records timestamped data (TS_ rows, such as NoC traces), "
            "which shares the L1 buffer with zones but is not counted, so a run can "
            "fill it short of the count: runs_at_marker_limit can miss a run that lost "
            "zones."
        )
    pairing = read.pairing
    # Not `_pairing_caveat`: an interval needs only starts, so the figures are not
    # limited to the zones that paired, as that wording says.
    if pairing["unmatched_starts"] or pairing["unmatched_ends"]:
        caveats.append(
            f"{pairing['unmatched_starts']} starts and {pairing['unmatched_ends']} ends "
            f"of {zone!r} did not pair, so markers were dropped or the capture stopped "
            "mid-zone. An interval across a dropped start spans two occurrences, which "
            "max_us would show."
        )
    if pairing["dropped_starts"]:
        caveats.append(
            f"{pairing['dropped_starts']} starts went unpaired past the open-zone "
            "ceiling, which a well-formed capture does not reach: treat this log as "
            "malformed."
        )
    if read.across_flush:
        caveats.append(
            f"{read.across_flush} intervals of {zone!r} spanned one of the device "
            "profiler's own zones, such as a flush of its full buffer partway through a "
            "run, and were left out, since they time the profiler as well."
        )
    if read.out_of_order:
        caveats.append(
            f"{read.out_of_order} starts of {zone!r} came before the start ahead of "
            "them in their run. tt-metal writes each RISC's markers in time order, so "
            "this log was written some other way, and those intervals are left out."
        )
    if read.malformed:
        caveats.append(_unreadable_rows_caveat(read.malformed))
    if read.untracked:
        caveats.append(
            f"{read.untracked} rows belong to core-RISC timelines past the "
            f"{MAX_ZONE_TIMELINES} followed at once, which a well-formed capture does "
            "not reach, and were left out: treat this log as malformed."
        )
    return caveats


def diff_reports(
    registry: ReportRegistry,
    handle_a: str,
    handle_b: str,
    by: str = DEFAULT_METRIC,
    limit: Optional[int] = None,
    start_signpost: Optional[str] = None,
    end_signpost: Optional[str] = None,
    match: str = report_diff.DiffMatch.OP_CODE.value,
    min_percent: Optional[float] = None,
    min_delta: Optional[float] = None,
    repeats_a: Optional[List[str]] = None,
    repeats_b: Optional[List[str]] = None,
) -> Dict[str, object]:
    """Per-group deltas between two reports, with noise and one-sided groups kept apart.

    Grouped by op code, or raw op code and tensors, rather than joined on op id: the
    question is "did my change help", and a change that adds or reorders ops shifts
    every id after it, so an id join would report a diff for ops that did not change.
    What counts as a change is `report_diff`'s.

    One range applies to every capture, which is the before-and-after case: the same
    signposts in each run.
    """
    require_choice("metric", by, SORTABLE_METRICS)
    # Refused rather than aggregated some other way. A diff groups by op code and
    # compares the two sides, so for a rate or an allocation every number in the
    # response is a sum of them: one 10-TFLOPS matmul against two at 8 reads as
    # 10 -> 16, an apparent gain where every invocation regressed. Whether the
    # right comparison is a mean, a max, or per-invocation is a product question,
    # and answering it wrongly is worse than not answering it.
    if by not in ADDITIVE_METRICS:
        raise ValueError(
            f"{by!r} is a per-operation rate or allocation, so summing it across a "
            f"report is not meaningful; diff_reports accepts "
            f"{', '.join(sorted(ADDITIVE_METRICS))}. Use top_ops to rank by {by!r}."
        )
    require_choice("match", match, report_diff.DIFF_MATCHES)
    grouping = report_diff.DiffMatch(match)
    metric = report_diff.DIFF_METRICS[by]
    thresholds = report_diff.Thresholds(
        min_percent=report_diff.threshold(
            "min_percent", min_percent, report_diff.DEFAULT_MIN_PERCENT
        ),
        min_delta=report_diff.threshold("min_delta", min_delta, metric.min_delta),
    )
    # A signature row runs to a few hundred characters, as an `include` row does.
    count = bounded(
        limit,
        (
            MAX_DETAILED_LIMIT
            if grouping is report_diff.DiffMatch.SIGNATURE
            else MAX_LIMIT
        ),
    )
    # Four lists beside the changes, at a hundred rows each, would pass the answer
    # budget; their counts say how many more there are.
    side_count = min(count, MAX_DETAILED_LIMIT)
    before = report_diff.side_handles("repeats_a", handle_a, repeats_a)
    after = report_diff.side_handles("repeats_b", handle_b, repeats_b)
    handles = before + after
    for handle in handles:
        _require_performance_report(registry, handle)
    _require_distinct_captures(registry, handles)

    signposts = SignpostRange.of(start_signpost, end_signpost)
    ignored = [range_ignored(registry, handle, signposts) for handle in handles]
    # Refused: a window against a whole report shows every row outside it as a change.
    # Checked with every other refusal, before any report is generated.
    if any(ignored) and not all(ignored):
        unsignposted = handles[ignored.index(True)]
        raise ValueError(
            f"{unsignposted!r} holds no signposts, so the range would read it whole "
            "while another report is read as a window, and every row outside the "
            "window would show as a change. Diff without a range, or against a "
            "capture with the same signposts."
        )
    if signposts is not None and not ignored[0]:
        for handle in handles:
            check_range(registry, handle, signposts)
    if grouping is report_diff.DiffMatch.SIGNATURE:
        for handle in handles:
            _op_signatures(registry, handle)

    def totals_of(handle: str) -> report_diff.CaptureTotals:
        # A repeat is there for its totals, so only the compared captures keep a report.
        totals = _diff_totals(
            registry,
            handle,
            signposts,
            ignored[0],
            keep_report=handle in (handle_a, handle_b),
            grouping=grouping,
        )[grouping]
        if totals is None:
            raise ValueError(
                f"the signatures behind {handle!r} could not be read when its totals "
                "were; call load_report again for a fresh handle"
            )
        return totals

    totals_by_handle = {handle: totals_of(handle) for handle in handles}
    side_before = report_diff.Side.of(
        [totals_by_handle[handle].by_metric[by] for handle in before]
    )
    side_after = report_diff.Side.of(
        [totals_by_handle[handle].by_metric[by] for handle in after]
    )
    comparison = report_diff.classify(side_before, side_after, thresholds)

    def named(group: Hashable) -> Dict[str, object]:
        return report_diff.group_fields(group, grouping)

    def change_entry(change: report_diff.Change) -> Dict[str, object]:
        was, now = change.before, change.after
        entry: Dict[str, object] = {
            **named(change.group),
            f"{by}_before": _rounded(was.total),
            f"{by}_after": _rounded(now.total),
            "delta": change.delta,
            "delta_percent": _percent_of(change.delta, was.total),
            "count_before": was.count,
            "count_after": now.count,
            **_measured_fields(
                {
                    "before": (was.measured, was.count),
                    "after": (now.measured, now.count),
                }
            ),
        }
        return entry

    def one_sided_entry(
        group: Hashable, side: report_diff.Side, label: str
    ) -> Dict[str, object]:
        figure = side.figures_by_group.get(group)
        calls = side.calls_by_group[group][0]
        # With no figure, a capture left every call blank, which measured_ says.
        measured = (
            figure.measured
            if figure is not None
            else side.least_measured_by_group[group]
        )
        return {
            **named(group),
            f"{by}_{label}": _rounded(figure.total) if figure is not None else None,
            f"count_{label}": calls,
            **_measured_fields({label: (measured, calls)}),
        }

    def unmeasured_entry(group: Hashable) -> Dict[str, object]:
        return {
            **named(group),
            "count_before": side_before.calls_by_group[group][0],
            "count_after": side_after.calls_by_group[group][0],
            "measured_before": side_before.least_measured_by_group[group],
            "measured_after": side_after.least_measured_by_group[group],
        }

    changes = [change_entry(change) for change in comparison.changes[:count]]
    result: Dict[str, object] = {
        "metric": by,
        "before": handle_a,
        "after": handle_b,
        "grouped_by": grouping.value,
        "thresholds": {
            "min_percent": thresholds.min_percent,
            "min_delta": thresholds.min_delta,
            "min_delta_unit": metric.unit,
        },
        "change_count": len(comparison.changes),
        "within_threshold_count": comparison.within_threshold_count,
        "returned": len(changes),
        "changes": changes,
        "new_count": len(comparison.new),
        "new": [
            one_sided_entry(group, side_after, "after")
            for group in comparison.new[:side_count]
        ],
        "missing_count": len(comparison.missing),
        "missing": [
            one_sided_entry(group, side_before, "before")
            for group in comparison.missing[:side_count]
        ],
        "unmeasured_count": len(comparison.unmeasured),
        "unmeasured": [
            unmeasured_entry(group) for group in comparison.unmeasured[:side_count]
        ],
    }
    if len(handles) > 2:
        result.update(
            {
                "repeats_before": before[1:],
                "repeats_after": after[1:],
                "inconsistent_count": len(comparison.inconsistent),
                "inconsistent": [
                    {
                        **named(group),
                        "calls_before": list(
                            side_before.calls_by_group.get(group, (0,) * len(before))
                        ),
                        "calls_after": list(
                            side_after.calls_by_group.get(group, (0,) * len(after))
                        ),
                    }
                    for group in comparison.inconsistent[:side_count]
                ],
            }
        )
    delta_total = report_diff.delta(side_before.total, side_after.total)
    result.update(
        {
            f"{by}_total_before": _rounded(side_before.total),
            f"{by}_total_after": _rounded(side_after.total),
            "delta_total": delta_total,
            "delta_total_percent": _percent_of(delta_total, side_before.total),
            "projection": projection(signposts, ignored[0]),
            "note": report_diff.DIFF_NOTE,
        }
    )

    caveats = []
    mismatched, unverified = _compared_facts(registry, handles, grouping)
    if mismatched:
        result["mismatched"] = mismatched
        caveats.append(report_diff.mismatch_caveat(mismatched))
    if unverified:
        result["unverified"] = unverified
        caveats.append(report_diff.unverified_caveat(unverified))
    degraded = [handle for handle in handles if totals_by_handle[handle].degraded]
    if degraded:
        caveats.append(report_diff.degraded_caveat(degraded))
    if grouping is report_diff.DiffMatch.SIGNATURE:
        caveats.append(report_diff.SIGNATURE_NOISE_CAVEAT)
    if metric.caveat:
        caveats.append(metric.caveat)
    if comparison.unmeasured:
        caveats.append(
            f"{len(comparison.unmeasured)} groups ran in both reports with no {by} on "
            "one side, where tt-perf-report left it blank; they are listed under "
            "unmeasured, and each side's total covers only the calls with a figure."
        )
    sub_devices = sorted(
        set().union(*(totals_by_handle[handle].sub_devices for handle in handles))
    )
    # A delta of two unsound totals is unsound the same way, and this is the
    # response most likely to be acted on -- it answers "did my change help".
    if len(sub_devices) > 1:
        caveats.append(
            f"The reports span {len(sub_devices)} sub-devices "
            f"({named_sub_devices(sub_devices)}). Ops on different sub-devices "
            "can run concurrently, so these summed totals -- and the delta "
            "between them -- overstate elapsed time."
        )
    # A capture partitioned only by worker core budget names no sub-devices, yet
    # tt-perf-report can still measure its ops overlapping (#2240).
    overlapped = sum(totals_by_handle[handle].overlapped_ops for handle in handles)
    if overlapped:
        if len(sub_devices) <= 1:
            caveats.append(
                "Ops in these reports ran concurrently, so these summed totals -- and "
                "the delta between them -- overstate elapsed time."
            )
        caveats.append(
            f"tt-perf-report measured overlap on {overlapped} "
            f"op{'' if overlapped == 1 else 's'} across the reports compared."
        )
    if caveats:
        result["caveat"] = " ".join(caveats)
    return result


class BreakdownGrouping(str, Enum):
    """Two of the stacked table's groupings, named as `tt-perf-report --group-by` names
    the first; the third, by input-0 memory, is not offered."""

    OP = "op"
    OP_CATEGORY = "op_category"


BREAKDOWN_GROUPINGS = frozenset(grouping.value for grouping in BreakdownGrouping)


OP_BREAKDOWN_NOTE = (
    "Grouped as the performance view's stacked table and tt-perf-report's stacked "
    "report group rows: by op, the op code's first word, which keeps every shape of "
    "an op in one entry and files every host op under (torch); or by op_category. "
    "Signposts are left out. Each share is of the rows read: "
    "device_time_share_percent of device_time_total, op_to_op_gap_share_percent of "
    "op_to_op_gap_total. total_percent sums tt-perf-report's Total %, the share of "
    "device time and op-to-op gap together. A row's op-to-op gap is the time before "
    "it, a negative gap (an op that started before its predecessor finished) counts as "
    "0, and a host op has no device time."
)


@dataclass
class _Share:
    key: Optional[str]
    count: int = 0
    device_time: float = 0.0
    op_to_op_gap: float = 0.0
    total_percent: float = 0.0

    def add_row(self, row: Dict) -> None:
        self.count += 1
        self.device_time += countable_device_time(row) or 0.0
        self.op_to_op_gap += _counted_op_to_op_gap(row) or 0.0
        self.total_percent += metric_number(row, "total_percent") or 0.0

    def add(self, other: "_Share") -> None:
        self.count += other.count
        self.device_time += other.device_time
        self.op_to_op_gap += other.op_to_op_gap
        self.total_percent += other.total_percent


def _breakdown_key(row: Dict, grouping: BreakdownGrouping) -> Optional[str]:
    """The stacked table's key: the op code's first word, or the category.

    `generate_stacked_report` in tt-perf-report takes `OP Code`'s first word.
    """
    if grouping is BreakdownGrouping.OP_CATEGORY:
        return row.get("op_category") or None
    words = str(row.get("op_code") or "").split()
    return words[0] if words else None


def _breakdown_group(
    grouping: BreakdownGrouping, key: Optional[str]
) -> Dict[str, object]:
    # A category is one of tt-perf-report's own names, never the capture's text.
    if grouping is BreakdownGrouping.OP_CATEGORY:
        return {grouping.value: key}
    return cut_op_code(grouping.value, key)


def op_breakdown(
    registry: ReportRegistry,
    handle: str,
    group_by: str = BreakdownGrouping.OP.value,
    by: str = DEFAULT_METRIC,
    limit: Optional[int] = None,
    start_signpost: Optional[str] = None,
    end_signpost: Optional[str] = None,
) -> Dict[str, object]:
    """Where a report's time went, per op or category, as shares of its totals.

    The performance view's stacked table, built from the rows: tt-perf-report's
    stacked report is not generated (`_GENERATION_OPTIONS`), and it carries no
    op-to-op gap. As there, signposts are left out and a host op is counted with
    no device time.
    """
    require_choice("grouping", group_by, BREAKDOWN_GROUPINGS)
    require_choice("metric", by, ADDITIVE_METRICS)
    grouping = BreakdownGrouping(group_by)
    count = bounded(limit)

    signposts = SignpostRange.of(start_signpost, end_signpost)
    report = canonical_report(registry, handle, signposts)
    rows = [row for row in report.get("report", []) if not is_signpost_row(row)]

    share_by_key: Dict[Optional[str], _Share] = {}
    for row in rows:
        key = _breakdown_key(row, grouping)
        share = share_by_key.get(key)
        if share is None:
            share = share_by_key[key] = _Share(key)
        share.add_row(row)

    device_time_total = sum(share.device_time for share in share_by_key.values())
    gap_total = sum(share.op_to_op_gap for share in share_by_key.values())

    def entry(share: _Share) -> Dict[str, object]:
        return {
            "count": share.count,
            "device_time": _rounded(share.device_time),
            "device_time_share_percent": share_percent(
                share.device_time, device_time_total
            ),
            "op_to_op_gap": _rounded(share.op_to_op_gap),
            "op_to_op_gap_share_percent": share_percent(share.op_to_op_gap, gap_total),
            "total_percent": _rounded(share.total_percent),
        }

    ranked = sorted(
        share_by_key.values(),
        key=lambda share: (-getattr(share, by), share.key is None, share.key or ""),
    )
    shown, rest = ranked[:count], ranked[count:]
    result: Dict[str, object] = {
        "handle": handle,
        "grouped_by": grouping.value,
        "metric": by,
        "row_count": len(rows),
        "group_count": len(share_by_key),
        "returned": len(shown),
        "device_time_total": _rounded(device_time_total),
        "op_to_op_gap_total": _rounded(gap_total),
        "groups": [
            {**_breakdown_group(grouping, share.key), **entry(share)} for share in shown
        ],
        "projection": projection(signposts, bool(report.get("signpost_range_ignored"))),
        "note": OP_BREAKDOWN_NOTE,
    }
    if rest:
        merged = _Share(None)
        for share in rest:
            merged.add(share)
        result["rest"] = {"group_count": len(rest), **entry(merged)}
    caveat = partitioned_caveat(rows)
    if caveat:
        result["caveat"] = caveat
    return result


def _stderr_log() -> None:
    """Keep stdout clear for whatever transport imports this."""
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)


__all__ = [
    "BREAKDOWN_GROUPINGS",
    "BreakdownGrouping",
    "CANONICAL_PROJECTION",
    "COUNTER_METRICS",
    "CORE_SPREAD_NOTE",
    "DEFAULT_METRIC",
    "DEVICE_TIME_UNIT",
    "MAX_LISTED_RISCS",
    "MAX_RISC_NAME_LENGTH",
    "MAX_SIGNPOST_NAME_LENGTH",
    "MAX_ZONE_NAME_LENGTH",
    "OP_BREAKDOWN_NOTE",
    "PROGRAM_CACHE_NOTE",
    "SORTABLE_METRICS",
    "SignpostRange",
    "ZONE_INTERVALS_NOTE",
    "canonical_report",
    "check_range",
    "is_ranged",
    "core_spread",
    "costliest_rows",
    "countable_device_time",
    "counter_table",
    "csv_position",
    "counters_architecture",
    "device_architecture",
    "device_time_header",
    "hardware_counter_table",
    "diff_reports",
    "empty_detail_fields",
    "is_signpost_row",
    "metric_number",
    "metric_value",
    "op_breakdown",
    "partitioned_caveat",
    "perf_rows",
    "program_cache",
    "project_row",
    "projection",
    "raw_op_code",
    "range_ignored",
    "read_flag_inputs",
    "row_limit",
    "share_percent",
    "sum_profiled",
    "top_ops",
    "tt_perf_report_architecture_field",
    "with_signposts",
    "zone_intervals",
    "zone_timings",
]
