# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The join between a performance row and the memory report operation that launched it.

The two halves of a report number different things: `top_ops` ids are rows of the
performance CSV, and every memory report tool takes the database's `operation_id`. Nothing
in either report carries the other's id -- the captured graph records no device
operation id, and the CSV records no memory report operation -- so an agent holding the
slowest row had no way to ask where in the model it came from.

The app already answers this for the report link, by aligning the sequence of device
operations each memory report operation launched against the performance rows, in order.
This is a port of that match (`src/functions/deviceOperationMatching.ts`) rather than a
second answer to the same question: two joins that disagreed would send an agent and a
person looking at the same report to different operations. `TestMatcherParity` restates
the frontend suite's cases, which catches drift in this port only: a change to the app's
matcher fails nothing here, so it must be mirrored by hand -- the TypeScript side points
back to this module for that reason. A shared run id would replace both (#1800).

This module sits above `tools` and `operations` and is the only one that reads both,
which is what keeps those two from importing each other.
"""

import logging
import re
import sqlite3
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

from tt_perf_report.perf_report import HOST_OP_MARKER
from ttnn_visualizer.agent import (
    failures,
    op_graph,
    operations,
    perf_detail,
    perf_flags,
    report_diff,
    source_lines,
    tools,
)
from ttnn_visualizer.agent.bounds import (
    MAX_DETAILED_LIMIT,
    MAX_LIMIT,
    MAX_UNEXPECTED_ERROR_CHARS,
    GraphTooLargeError,
    bounded,
    cut_text,
    ensure_graph_readable,
    page_of,
    parsed_offset,
    shown_in_text,
)
from ttnn_visualizer.agent.captured_graph import UnreadableGraphError, parse_graph
from ttnn_visualizer.agent.handles import CacheVariant, ReportRegistry
from ttnn_visualizer.agent.layout_round_trips import (
    LAYOUT_MOVE_OPERATIONS,
    RoundTrip,
    find_round_trips,
    identity_move_ids,
    in_place_writers,
    move_operation_ids,
    readers_of_moved_tensors,
)
from ttnn_visualizer.agent.op_configurations import (
    DeviceTime,
    answer_configurations,
    read_configurations,
)
from ttnn_visualizer.agent.scope_outcomes import completed_scopes, is_device_operation
from ttnn_visualizer.csv_queries import ReportArchitecture
from ttnn_visualizer.models import Instance
from ttnn_visualizer.queries import DatabaseQueries

logger = logging.getLogger(__name__)


class LinkStatus(str, Enum):
    LINKED = "linked"
    # Both halves were read and they do not describe the same run, or not in an order
    # this match can recover.
    UNLINKED = "unlinked"
    # One half is missing or unreadable, so whether they match was never asked.
    UNAVAILABLE = "unavailable"


class NodeOrder(str, Enum):
    """Which captured order a device operation sequence was read in."""

    FUNCTION_START = "function_start"
    FUNCTION_END = "function_end"


class MatchedOn(str, Enum):
    FUNCTION_START = "function_start"
    FUNCTION_END = "function_end"
    FUNCTION_START_COLLAPSED = "function_start_collapsed"
    FUNCTION_END_COLLAPSED = "function_end_collapsed"


class UnlinkedReason(str, Enum):
    """Why a row on a linked pair has no memory report operation. Exhaustive: host ops
    and signposts are kept out of the alignment, and every other row either
    aligned or came after the last one that did."""

    SIGNPOST = "signpost"
    HOST_OP = "host_op"
    PAST_PROFILER_CAPTURE = "past_profiler_capture"


class DeviceOperation(NamedTuple):
    """One device operation a memory report operation launched, in launch order."""

    operation_id: int
    name: str


class UnlinkedRows(NamedTuple):
    """The rows a linked pair left without an operation, counted by why.

    Counted rather than listed so the answer stays one size whatever the capture: a
    report with hundreds of host ops would otherwise outweigh the rows `top_ops` was
    asked for. The first row past the memory report capture is named because it is the
    one place the two reports stopped agreeing; host ops and signposts are expected.
    """

    by_reason: Dict[str, int]
    first_past_profiler_capture_id: Optional[str]

    @property
    def total(self) -> int:
        return sum(self.by_reason.values())


@dataclass(frozen=True)
class OperationLink:
    status: LinkStatus
    rank: Optional[int] = None
    reason: Optional[str] = None
    # Which captured order matched, for a reader asking why two reports linked.
    matched_on: Optional[MatchedOn] = None
    operation_by_perf_id: Dict[str, int] = field(default_factory=dict)
    perf_rows_by_operation: Dict[int, List[Dict]] = field(default_factory=dict)
    # Each linked operation's `operation_device_time`, for tools weighing every one.
    device_time_by_operation: Dict[int, float] = field(default_factory=dict)
    # What every device-time share in `operation_detail` divides by.
    report_device_time_total: float = 0.0
    # Said beside every share, since a share assumes the ops ran one after another.
    partitioned_caveat: Optional[str] = None
    # The rows of a linked pair without an operation. Only `top_ops` returns them:
    # the rows have no operation, so they belong to no one operation's detail.
    unlinked: Optional[UnlinkedRows] = None
    # What the rows were worked out for, which `operation_detail` names. #2528
    architecture: Optional[ReportArchitecture] = None

    def as_response(self) -> Dict[str, object]:
        response: Dict[str, object] = {"status": self.status.value}
        if self.status is LinkStatus.LINKED:
            response["rank"] = self.rank
            response["matched_on"] = self.matched_on.value if self.matched_on else None
            response["matched_rows"] = len(self.operation_by_perf_id)
        if self.reason:
            response["reason"] = self.reason
        return response


def _align(
    device_operations: Sequence[DeviceOperation], rows: Sequence[Dict]
) -> List[Dict]:
    """Pair each device operation with the row at its index, or nothing at all.

    Trailing rows are tolerated, as the frontend tolerates them. A partial match is
    never returned: a prefix that happened to agree is not evidence the rest does.
    """
    if not device_operations or len(device_operations) > len(rows):
        return []
    if any(
        rows[index].get("raw_op_code") != operation.name
        for index, operation in enumerate(device_operations)
    ):
        return []
    return list(rows[: len(device_operations)])


def collapse_multidevice_operations(
    device_operations: Sequence[DeviceOperation], num_devices: int
) -> List[DeviceOperation]:
    """Keep one of each device operation recorded exactly once per device.

    Some multi-device captures record each device operation once per device and
    others once, and nothing in the report says which (#1810). So this is the
    fallback for the duplicated shape, tried only once the raw list has failed.
    """
    if num_devices <= 1:
        return list(device_operations)
    counts = Counter(device_operations)
    collapsed: List[DeviceOperation] = []
    seen = set()
    for operation in device_operations:
        if operation not in seen and counts[operation] == num_devices:
            collapsed.append(operation)
            seen.add(operation)
    return collapsed


class Match(NamedTuple):
    device_operations: List[DeviceOperation]
    rows: List[Dict]
    matched_on: MatchedOn


def _attempt(
    candidates: Sequence[DeviceOperation],
    rows: Sequence[Dict],
    matched_on: MatchedOn,
    num_devices: Optional[int] = None,
) -> Optional[Match]:
    """One alignment, collapsed first when `num_devices` is given."""
    if num_devices is None:
        operations_to_align = list(candidates)
    else:
        if num_devices <= 1:
            return None
        operations_to_align = collapse_multidevice_operations(candidates, num_devices)
        # A smaller subset can prefix-match and falsely mark a report linked, so the
        # collapse must account for every operation exactly once per device.
        if len(operations_to_align) * num_devices != len(candidates):
            return None
    aligned = _align(operations_to_align, rows)
    return Match(operations_to_align, aligned, matched_on) if aligned else None


# TODO(#1936): join on `operation_executions.global_call_count` where a capture
# carries it, and keep this positional match as the fallback for older captures.
def match_device_operations(
    function_start: Sequence[DeviceOperation],
    function_end: Sequence[DeviceOperation],
    rows: Sequence[Dict],
    num_devices: int,
) -> Optional[Match]:
    """`matchDeviceOperationOrdersToPerf`, tried in the same order.

    Start order first, because most captures are parent-first. End order is the
    fallback for nested operations whose child is enqueued before its parent (#1860),
    and only when both orders hold the same operations, since alignment tolerating
    trailing rows would let a shorter list match. `_device_operation_names` already
    drops a start its capture never closed from both orders, so names read from a
    graph always pass; the check guards orders assembled any other way. The raw orders are tried before either collapse, so a
    spurious collapsed prefix cannot pre-empt a complete end-order match.
    """
    alignable = [row for row in rows if not tools.is_signpost_row(row)]

    first = _attempt(function_start, alignable, MatchedOn.FUNCTION_START)
    if first:
        return first
    if Counter(function_start) != Counter(function_end):
        return None
    return (
        _attempt(function_end, alignable, MatchedOn.FUNCTION_END)
        or _attempt(
            function_start, alignable, MatchedOn.FUNCTION_START_COLLAPSED, num_devices
        )
        or _attempt(
            function_end, alignable, MatchedOn.FUNCTION_END_COLLAPSED, num_devices
        )
    )


def _redacted(error: Exception) -> str:
    """An error's text with the system temp directory masked.

    tt-perf-report works through temp files and names them when it fails. A reason is
    returned to whoever called the tool, and where its temp files live is not part of
    the answer; the full text goes to the log.

    Masked only as a whole path component: on Linux the directory is `/tmp`, and a
    plain replace also ate the start of the `tmpXXXX` names `tempfile` gives its files.
    """
    directory = re.escape(tempfile.gettempdir())
    masked = re.sub(rf"(?<![\w.-]){directory}(?![\w.-])", "<tmp>", str(error))
    # A library's message can quote the cell it failed on, at any length.
    return shown_in_text(masked, MAX_UNEXPECTED_ERROR_CHARS)


def _device_operation_names(raw: Optional[str]) -> Dict[NodeOrder, List[str]]:
    """One operation's device operation names, in each captured order.

    Only device operations that completed are named: one whose launch threw never
    reached the device, so it has no perf row, and left in it would take the next
    same-named row and shift every later row onto the wrong operation. Newer captures
    close a failed scope with a `function_end` marked `aborted`; older ones leave the
    `function_start` unclosed. Each end closes the latest open start of its name.
    Mirrors `getLinkableDeviceOperations` in
    `src/functions/linkableDeviceOperations.ts`, as `linkable_device_operations` in
    `operation_summaries.py` does for the app shell, but strict where both are lenient:
    see the nameless node below.
    """
    names: Dict[NodeOrder, List[str]] = {order: [] for order in NodeOrder}
    if not raw:
        return names
    nodes = parse_graph(raw)

    lifecycle: List[Tuple[NodeOrder, str, Dict]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        try:
            order = NodeOrder(node.get("node_type"))
        except ValueError:
            continue
        # A lifecycle node without a name is refused, not skipped: dropping it
        # shortens the order, and a prefix match can still mark the link linked
        # with later rows on the wrong operation. The app and the operation
        # summaries differ here: they skip a nameless node, and a nameless
        # `function_end` closes nothing there, so its start is quietly left out
        # rather than refused. tt-metal copies the start's name onto the end, so no
        # real capture takes either path.
        params = node.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        if not isinstance(name, str) or not isinstance(params, dict):
            raise UnreadableGraphError(f"a {order.value} node carries no name")
        lifecycle.append((order, name, node))

    completed: Set[int] = {
        index
        for end, start in completed_scopes([node for _, _, node in lifecycle]).items()
        for index in (start, end)
    }

    for index, (order, name, _) in enumerate(lifecycle):
        if index in completed and is_device_operation(name):
            names[order].append(name)
    return names


def device_operation_orders(
    names_by_operation: Dict[int, Dict[NodeOrder, List[str]]],
) -> Dict[NodeOrder, List[DeviceOperation]]:
    """Both launch orders, with operations walked by id.

    By id because that is the order the app matches in: `GET /operations` sorts on
    `operation_id` (`views.py`) before the frontend builds either list, and table order
    can differ from it. Within an operation, nodes keep their captured order.
    """
    orders: Dict[NodeOrder, List[DeviceOperation]] = {order: [] for order in NodeOrder}
    for operation_id in sorted(names_by_operation):
        for order, names in names_by_operation[operation_id].items():
            orders[order].extend(DeviceOperation(operation_id, name) for name in names)
    return orders


def is_host_op_row(row: Dict) -> bool:
    """`perf_report.is_host_op`, applied to a row this package has already parsed."""
    return HOST_OP_MARKER in str(row.get("op_code") or "")


def _pairable(row: Dict) -> bool:
    """A row a device operation could pair with: host ops and signposts launch none."""
    return not is_host_op_row(row) and not tools.is_signpost_row(row)


def _unlinked_reason(row: Dict) -> UnlinkedReason:
    if tools.is_signpost_row(row):
        return UnlinkedReason.SIGNPOST
    if is_host_op_row(row):
        return UnlinkedReason.HOST_OP
    return UnlinkedReason.PAST_PROFILER_CAPTURE


def unlinked_rows(
    rows: Sequence[Dict], operation_by_perf_id: Dict[str, int]
) -> UnlinkedRows:
    """The rows a linked pair left without an operation, and why."""
    by_reason = {reason.value: 0 for reason in UnlinkedReason}
    first_past_capture: Optional[str] = None
    for row in rows:
        perf_id = str(row.get("id"))
        if perf_id in operation_by_perf_id:
            continue
        reason = _unlinked_reason(row)
        by_reason[reason.value] += 1
        if (
            reason is UnlinkedReason.PAST_PROFILER_CAPTURE
            and first_past_capture is None
        ):
            first_past_capture = perf_id
    return UnlinkedRows(by_reason, first_past_capture)


def _read_profiler_side(
    instance: Instance,
) -> Tuple[Optional[int], Dict[int, Dict[NodeOrder, List[str]]], int, bool]:
    """Rank, device operation names per operation, device count, captured-graph flag.

    Each graph is reduced to its device operation names, so only the names outlive
    this call: a captured graph is the largest column in the report, and the match
    needs none of the rest. The read is not streamed -- `query_device_operations`
    returns every matching graph at once -- which is what `MAX_CAPTURED_GRAPH_BYTES`
    bounds.
    """
    with operations.profiler_db(instance) as queries:
        # Rank 0, which is what the app links against. The CSV carries no rank, so
        # which host's operations it pairs with is the app's convention rather than
        # something the report states -- hence `rank` in the response.
        scope = operations.rank_scope(queries, None)
        # Both tables are filtered to that rank below, and the filter no-ops on one
        # without the column: graphs from every rank would then collide on id, and
        # the device count would sum the ranks.
        operations.refuse_unattributable(queries, scope, "captured_graph", "devices")
        graph_filters = operations.scoped(queries, "captured_graph", scope)
        ensure_graph_readable(queries, graph_filters, "the link")
        operation_ids = {
            operation.operation_id
            for operation in queries.query_operations(
                filters=operations.scoped(queries, "operations", scope)
            )
        }
        names_by_operation: Dict[int, Dict[NodeOrder, List[str]]] = {}
        has_graph = False
        for device_operation in queries.query_device_operations(filters=graph_filters):
            has_graph = True
            if device_operation.operation_id not in operation_ids:
                continue
            try:
                names_by_operation[device_operation.operation_id] = (
                    _device_operation_names(device_operation.captured_graph)
                )
            except UnreadableGraphError as error:
                raise UnreadableGraphError(
                    f"the captured graph for operation "
                    f"{device_operation.operation_id} cannot be read ({error})"
                ) from None
        # Distinct ids, as the app counts them: `fetchDevices` drops repeated device
        # ids (#425) before the count reaches the matcher, and a raw row count would
        # expect a different number of copies per operation from the collapse. Not
        # `covered_device_count`: the app's matcher takes the listed count too, and the
        # two have to link the same rows.
        num_devices = len(operations.scoped_devices(queries, scope))
    return scope.rank, names_by_operation, num_devices, has_graph


class _UncachedLink(Exception):
    """A link built from a read that failed and might not fail again.

    Raised out of the cache so the next call retries, as a canonical report that
    failed outright is -- a link cached from a passing failure would contradict a
    `top_ops` that later read the same report fine.
    """

    def __init__(self, link: OperationLink):
        super().__init__(link.reason)
        self.link = link


def _build_link(
    registry: ReportRegistry, handle: str, instance: Instance
) -> OperationLink:
    if not instance.performance_path:
        return OperationLink(
            LinkStatus.UNAVAILABLE,
            reason="this handle was loaded without a performance_path",
        )
    if not instance.profiler_path:
        return OperationLink(
            LinkStatus.UNAVAILABLE,
            reason="this handle was loaded without a memory_report_path",
        )

    try:
        rank, names_by_operation, num_devices, has_graph = _read_profiler_side(instance)
    except operations.ProfilerDatabaseMissingError as error:
        return OperationLink(LinkStatus.UNAVAILABLE, reason=str(error))
    # A memory report database `top_ops` never needed must not cost it its answer. Not
    # cached: a locked database raises the same `sqlite3.Error` as a corrupt one, and
    # re-reading a corrupt one fails on its first query.
    except sqlite3.Error as error:
        logger.warning("memory report database unreadable for the link: %s", error)
        raise _UncachedLink(
            OperationLink(
                LinkStatus.UNAVAILABLE,
                reason=f"the memory report database could not be read: {_redacted(error)}",
            )
        ) from None
    except (GraphTooLargeError, operations.UnattributableRankError) as error:
        logger.warning("%s", error)
        return OperationLink(LinkStatus.UNAVAILABLE, reason=str(error))
    except UnreadableGraphError as error:
        # Refused rather than skipped: dropping one operation's device ops shifts
        # every later one, and repeated names after it can still align -- a
        # misattribution that reads as a link. The app does not link this capture
        # either; the graph breaks `GET /operations`.
        logger.warning("%s", error)
        return OperationLink(LinkStatus.UNAVAILABLE, reason=str(error))

    if not has_graph:
        return OperationLink(
            LinkStatus.UNAVAILABLE,
            rank=rank,
            reason=(
                "this capture records no captured graph, so it holds no device "
                "operations to align against the performance rows"
            ),
        )

    try:
        report = tools.canonical_report(registry, handle)
    # Broad on purpose: tt-perf-report raises whatever its parse hits, and a CSV it
    # cannot read must cost `operation_detail` its perf rows, not the whole answer
    # about a memory report operation that was read fine. The traceback is logged because
    # this also catches bugs of our own, which nothing re-raises. Not cached, as the
    # canonical report is not: a temp-file failure in tt-perf-report can pass.
    except Exception as error:
        logger.warning(
            "performance report unreadable for the link: %s", error, exc_info=True
        )
        raise _UncachedLink(
            OperationLink(
                LinkStatus.UNAVAILABLE,
                rank=rank,
                reason=f"the performance report could not be read: {_redacted(error)}",
            )
        ) from None

    all_rows = list(report.get("report", []))
    orders = device_operation_orders(names_by_operation)
    # The match runs against the app's pinned link view
    # (`LINKED_PERFORMANCE_REPORT_FILTERS`): devices merged, host ops hidden, no
    # signpost range. Host ops have no device operation to pair with, and alignment
    # is positional, so one host op mid-report would shift every later row.
    #
    # Filtered from `top_ops`'s canonical snapshot rather than generated again,
    # because `hide_host_ops` only drops rows: tt-perf-report filters on
    # `HOST_OP_MARKER` and keeps each surviving row's id, which is its CSV position.
    # `TestLinkViewEndToEnd` pins that against the real generator, and `TestLinkView`
    # pins the rest of the canonical projection to the app's link view.
    match = match_device_operations(
        orders[NodeOrder.FUNCTION_START],
        orders[NodeOrder.FUNCTION_END],
        [row for row in all_rows if _pairable(row)],
        num_devices,
    )
    if match is None:
        return OperationLink(
            LinkStatus.UNLINKED,
            rank=rank,
            reason=(
                "the device operations this memory report launched do not line up, "
                "in order, with the performance rows -- usually two different runs, or "
                "a performance capture that stopped early. No id is guessed; use "
                "find_operations with the op name instead."
            ),
        )

    operation_by_perf_id: Dict[str, int] = {}
    perf_rows_by_operation: Dict[int, List[Dict]] = {}
    for operation, row in zip(match.device_operations, match.rows):
        operation_by_perf_id[str(row.get("id"))] = operation.operation_id
        perf_rows_by_operation.setdefault(operation.operation_id, []).append(row)
    return OperationLink(
        LinkStatus.LINKED,
        rank=rank,
        matched_on=match.matched_on,
        operation_by_perf_id=operation_by_perf_id,
        perf_rows_by_operation=perf_rows_by_operation,
        device_time_by_operation={
            operation_id: device_time
            for operation_id, rows in perf_rows_by_operation.items()
            if (device_time := operation_device_time(rows)) is not None
        },
        unlinked=unlinked_rows(all_rows, operation_by_perf_id),
        # Every pairable row, paired or not. Operation Details (#2111) sums the same
        # rows: it fetches with host ops hidden, and a signpost's device time is blank.
        report_device_time_total=sum(
            device_time
            for row in all_rows
            if _pairable(row)
            and (device_time := tools.countable_device_time(row)) is not None
        ),
        partitioned_caveat=tools.partitioned_caveat(all_rows),
        architecture=report.get("architecture"),
    )


def operation_link(registry: ReportRegistry, handle: str) -> OperationLink:
    """The link for one handle, resolved once: it reads every captured graph.

    A link that failed on a read which might succeed next time is returned without
    being cached, so the next call tries again.
    """
    try:
        return registry.cached_report(
            handle,
            lambda instance: _build_link(registry, handle, instance),
            variant=CacheVariant.OPERATION_LINK,
        )
    except _UncachedLink as uncached:
        return uncached.link


# The one full statement of what `operation_id` means; the tool description points
# here rather than restating it, so the two cannot drift.
TOP_OPS_LINK_NOTE = (
    "operation_id is the memory report database id for this row, to pass to "
    "operation_provenance or operation_detail, and it belongs to the rank named in "
    "operation_link. It is null on every row when the two reports did not link. On a "
    "linked pair it is null for a row with no memory report operation: a host op, a "
    "signpost, or a row past the end of a memory report capture that stopped before the "
    "performance one did -- matched_rows says how many rows linked, "
    "unlinked_by_reason counts every row that did not by why, including rows the "
    "ranking leaves out for having no value for the metric, and "
    "first_past_profiler_capture_id names the first row past the memory report capture."
)

# `operation_link.scope` on a linked tool read over a signpost range: the link's
# counts are the whole report's, not the window's.
WHOLE_REPORT_SCOPE = "whole_report"

# What a signpost range does not narrow. The link is matched against the whole
# report, because alignment is positional and a window would start it mid-run.
RANGED_LINK_NOTE = (
    "A signpost range narrows the ranked rows only: operation_id and every count "
    "in operation_link are from the whole report, so a row's operation_id is the "
    "one it has unranged, and matched_rows and unlinked_by_reason count rows "
    "outside the window too."
)


# `source_lines` has no ranked rows, and its one unlinked_by_reason is the unlinked
# group's, which counts the window's rows, unlike the whole-report counts in top_ops'.
SOURCE_LINES_RANGED_LINK_NOTE = (
    "A signpost range narrows the grouped rows only: operation_link's matched_rows "
    "counts the whole report's rows, while every group, the unlinked group's "
    "unlinked_by_reason included, counts the window's rows only."
)


def _scope_link_response(
    response: Dict[str, object],
    projection: object,
    note: Optional[str] = None,
    ranged_note: str = RANGED_LINK_NOTE,
) -> None:
    """`note` on a link response, and on a ranged read the whole-report scope and
    `ranged_note` saying so. Read from the projection, which already names any range
    it read, so the note can never disagree with it."""
    ranged = tools.is_ranged(projection)
    if ranged:
        response["scope"] = WHOLE_REPORT_SCOPE
    notes = [text for text in (note, ranged_note if ranged else None) if text]
    if notes:
        response["note"] = " ".join(notes)


def top_ops(
    registry: ReportRegistry,
    handle: str,
    by: str = tools.DEFAULT_METRIC,
    limit: Optional[int] = None,
    start_signpost: Optional[str] = None,
    end_signpost: Optional[str] = None,
    include: Optional[List[str]] = None,
) -> Dict[str, object]:
    """`tools.top_ops`, with each row's memory report operation id where one is known.

    Ids are CSV positions in a ranged report as in the whole one, so the
    whole-report link answers a windowed row too.
    """
    result = tools.top_ops(
        registry,
        handle,
        by=by,
        limit=limit,
        start_signpost=start_signpost,
        end_signpost=end_signpost,
        include=include,
    )
    link = operation_link(registry, handle)
    ops = result.get("ops")
    for row in ops if isinstance(ops, list) else []:
        row["operation_id"] = link.operation_by_perf_id.get(str(row.get("id")))
    response = link.as_response()
    # Only a handle with a memory report has an operation_id worth explaining.
    if registry.get(handle).profiler_path:
        _scope_link_response(response, result.get("projection"), TOP_OPS_LINK_NOTE)
    if link.status is LinkStatus.LINKED and link.unlinked is not None:
        response["unlinked_row_count"] = link.unlinked.total
        response["unlinked_by_reason"] = link.unlinked.by_reason
        response["first_past_profiler_capture_id"] = (
            link.unlinked.first_past_profiler_capture_id
        )
    result["operation_link"] = response
    return result


def _timed_rows(rows: Sequence[Dict]) -> List[Tuple[Dict, float]]:
    return [
        (row, device_time)
        for row in rows
        if (device_time := tools.countable_device_time(row)) is not None
    ]


def operation_device_time(rows: Sequence[Dict]) -> Optional[float]:
    """An operation's device time over every row it launched, or None if none is timed.

    Summed, since an operation's device operations run one after another.
    `operation_detail` sums the same rows, and `critical_path` and `op_configurations`
    read it through the link's `device_time_by_operation`, so none of them disagree.
    The graph view takes the slowest row instead (`aggregatePerfByOp`), so on an
    operation launching several the agent and the view differ.
    """
    return _summed(_timed_rows(rows))


def _summed(timed: Sequence[Tuple[Dict, float]]) -> Optional[float]:
    return sum(device_time for _, device_time in timed) if timed else None


def _device_time_summary(
    rows: Sequence[Dict], report_total: float
) -> Dict[str, object]:
    """The operation's device time over all its rows, and the slowest of them."""
    timed = _timed_rows(rows)
    # `operation_device_time`'s sum, from rows already filtered once.
    total = _summed(timed)
    if total is None:
        return {}
    slowest, _ = max(timed, key=lambda pair: pair[1])
    return {
        "device_time": round(total, 3),
        "device_time_share_percent": tools.share_percent(total, report_total),
        "slowest_perf_id": slowest.get("id"),
    }


def operation_detail(
    registry: ReportRegistry,
    handle: str,
    operation_id: int,
    rank: Optional[int] = None,
    include: Optional[List[str]] = None,
) -> Dict[str, object]:
    """`operations.operation_detail`, with the performance rows it launched."""
    groups = perf_detail.parse_include(include)
    result = operations.operation_detail(
        registry,
        handle,
        operation_id=operation_id,
        rank=rank,
        detail_fields=partial(
            failures.operation_failure_fields,
            registry,
            handle,
            circular_buffer_limit=tools.row_limit(MAX_LIMIT, groups),
        ),
    )
    link = _link_at_rank(operation_link(registry, handle), result.get("rank"))
    if link.status is LinkStatus.LINKED:
        rows = link.perf_rows_by_operation.get(int(operation_id), [])
        empty = tools.empty_detail_fields(registry, handle, groups)
        flag_inputs = tools.read_flag_inputs(registry, handle, groups)
        result["perf_rows"] = [
            {
                **tools.project_row(row),
                "device_time_share_percent": tools.share_percent(
                    tools.countable_device_time(row), link.report_device_time_total
                ),
                **perf_detail.detail_fields(row, groups, empty),
                **perf_flags.flag_fields(row, flag_inputs),
            }
            for row in rows[: tools.row_limit(MAX_LIMIT, groups)]
        ]
        result["perf_row_count"] = len(rows)
        # The unit is stated because this response's other duration is host seconds,
        # and the two invite being compared; the total only beside shares it divides.
        result.update(
            tools.device_time_header(link.report_device_time_total if rows else None)
        )
        result.update(tools.tt_perf_report_architecture_field(link.architecture))
        result.update(
            perf_detail.summary(
                groups, empty, tools.counters_architecture(registry, handle, groups)
            )
        )
        flagged = perf_flags.flagged_rows(
            rows, flag_inputs, key=("operation", link.rank, int(operation_id))
        )
        result.update(perf_flags.summary(flag_inputs, flagged))
        if rows:
            result.update(_device_time_summary(rows, link.report_device_time_total))
            if link.partitioned_caveat:
                result["caveat"] = operations.joined_caveat(
                    result.get("caveat"), link.partitioned_caveat
                )
    result["operation_link"] = link.as_response()
    return result


CRITICAL_PATH_PROJECTION = (
    "one edge per tensor, from the operation that produced it to each one that "
    "consumed it; operations with no edge and deallocate operations left out, as the "
    "graph view leaves them out; each operation weighed by the summed device time of "
    "the performance rows it launched"
)


def _rank_mismatch_reason(
    link_rank: Optional[int], rank: object, subject: str = "this operation"
) -> str:
    # Ids restart per rank, so another rank's operation N is not the one the
    # linked rows belong to.
    return (
        f"performance rows are linked to rank {link_rank} only; "
        f"{subject} was read at rank {rank}"
    )


def _require_link(link: OperationLink, purpose: str) -> None:
    """Refuse a tool that cannot answer without the link, saying why it is missing."""
    if link.status is not LinkStatus.LINKED:
        raise ValueError(
            f"{purpose}, which needs the performance report linked to the memory "
            f"report: {link.reason or link.status.value}"
        )


def _require_link_rank(link: OperationLink, rank: object, subject: str) -> None:
    """Refuse an answer read at a rank the linked rows do not belong to."""
    if rank != link.rank:
        raise ValueError(_rank_mismatch_reason(link.rank, rank, subject))


def _link_at_rank(
    link: OperationLink, rank: object, subject: str = "this operation"
) -> OperationLink:
    """`link`, or why it is unavailable to an answer read at a rank its rows are not."""
    if link.status is LinkStatus.LINKED and rank != link.rank:
        return OperationLink(
            LinkStatus.UNAVAILABLE,
            rank=link.rank,
            reason=_rank_mismatch_reason(link.rank, rank, subject),
        )
    return link


def critical_path(
    registry: ReportRegistry,
    handle: str,
    limit: Optional[int] = None,
    rank: Optional[int] = None,
) -> Dict[str, object]:
    """The longest chain of cumulative device time through the operation graph."""
    link = operation_link(registry, handle)
    _require_link(link, "the critical path needs device time per operation")
    instance = registry.get(handle)
    with operations.profiler_db(instance) as queries:
        scope = operations.rank_scope(queries, rank)
        _require_link_rank(link, scope.rank, "the graph")
        graph = operations.read_scoped_graph(registry, handle, queries, scope)

    kept = op_graph.kept_operation_ids(graph)
    # `find_critical_path` drops an edge to an operation not kept, as the app's does.
    # An operation that reads a tensor it also writes is not a cycle, since that edge
    # is not drawn.
    path = op_graph.find_critical_path(
        sorted(kept), graph.drawn_edges, link.device_time_by_operation
    )

    cap = bounded(limit, MAX_LIMIT)
    uncosted = [
        operation_id
        for operation_id in path.operation_ids
        if operation_id not in link.device_time_by_operation
    ]
    caveats = []
    if not kept:
        # An empty path reads as "nothing took time" unless it says the graph was
        # the reason: a capture can carry the tensor tables with no rows in them.
        caveats.append(
            "The graph holds no tensor edge between two operations other than "
            "deallocate operations, so there is no path to follow: the report "
            "recorded which operations ran but not what flowed between them."
        )
    if uncosted:
        caveats.append(
            f"{len(uncosted)} of the path's {len(path.operation_ids)} operations "
            "launched no performance row with a device time, and each counts as 0: a "
            "gap in the performance report shortens the path rather than breaking it, "
            "so a chain through those operations may be longer than this one."
        )
    if path.has_cycle:
        caveats.append(
            "The graph holds a cycle, so the path covers its acyclic portion only and "
            "the total understates."
        )
    if link.partitioned_caveat:
        caveats.append(link.partitioned_caveat)
    result: Dict[str, object] = {
        "handle": handle,
        "path_length": len(path.operation_ids),
        "device_time": round(path.total, 3),
        "device_time_share_percent": tools.share_percent(
            path.total, link.report_device_time_total
        ),
        **tools.device_time_header(link.report_device_time_total),
        "operations": [
            {
                "operation_id": operation_id,
                "name": graph.names.get(operation_id),
                "device_time": (
                    round(link.device_time_by_operation[operation_id], 3)
                    if operation_id in link.device_time_by_operation
                    else None
                ),
            }
            for operation_id in path.operation_ids[:cap]
        ],
        "truncated": len(path.operation_ids) > cap,
        "uncosted_operation_count": len(uncosted),
        "uncosted_operation_ids": uncosted[:MAX_LIMIT],
        "has_cycle": path.has_cycle,
        "graph_projection": CRITICAL_PATH_PROJECTION,
        **scope.as_response(),
        **operations.caveat_field(scope, *caveats),
        "operation_link": link.as_response(),
    }
    return result


ROUND_TRIP_SHARD_SPEC_CAVEAT = (
    "A tensor's state is its layout, buffer type and memory layout. Shard specs are "
    "not compared, so a chain that changes the shard grid or shape and "
    "changes it back under the same memory layout is not found, and a chain that "
    "ends under the same memory layout with another shard grid or shape is listed, "
    "though it changed the shards."
)


class _RoundTripSearch(NamedTuple):
    move_operation_count: int
    trips: Tuple[RoundTrip, ...]


def _read_round_trips(
    graph: op_graph.OpGraph, queries: DatabaseQueries, scope: operations.RankScope
) -> _RoundTripSearch:
    # Every operation, not the graph view's kept ones: a move with no edge, from
    # a tensor nothing produced to one nothing reads, is still a move to count.
    moves = move_operation_ids(
        graph.names,
        graph.names.keys(),
        graph.inputs_by_operation,
        graph.outputs_by_operation,
    )
    readers_by_tensor = readers_of_moved_tensors(
        moves, graph.inputs_by_operation, graph.outputs_by_operation
    )
    storage = operations.tensor_storage(
        queries,
        scope,
        [
            *(
                tensor_id
                for operation_id in moves
                for tensor_id in (
                    *graph.inputs_by_operation[operation_id],
                    *graph.outputs_by_operation[operation_id],
                )
            ),
            # Where those readers write, to find one writing a moved tensor in place.
            *(
                tensor_id
                for readers in readers_by_tensor.values()
                for operation_id in readers
                for tensor_id in graph.outputs_by_operation.get(operation_id, ())
            ),
        ],
    )
    trips = find_round_trips(
        moves,
        graph.inputs_by_operation,
        graph.outputs_by_operation,
        storage.states,
        in_place_writers(
            readers_by_tensor,
            graph.outputs_by_operation,
            storage.locations,
            storage.unlocated,
        ),
        identity_move_ids(
            graph.names, graph.inputs_by_operation, graph.outputs_by_operation
        ),
    )
    return _RoundTripSearch(len(moves), tuple(trips))


ROUND_TRIPS_UNLINKED_CAVEAT = (
    "No device time: the performance report is not linked to the memory report, so "
    "the round trips are listed in operation order rather than by cost."
)


def _uncosted_round_trip_caveat(uncosted: int) -> str:
    operations_text = "1 operation" if uncosted == 1 else f"{uncosted} operations"
    each = "it counts" if uncosted == 1 else "each counts"
    return (
        f"{operations_text} across the round trips launched no performance row with "
        f"a device time, and {each} as 0: a move done on the host launches no device "
        "program, so 0 can be its real cost, but otherwise those trips may cost more "
        "than they show."
    )


def layout_round_trips(
    registry: ReportRegistry,
    handle: str,
    limit: Optional[int] = None,
    rank: Optional[int] = None,
    offset: Optional[int] = None,
) -> Dict[str, object]:
    """Chains of layout and memory moves that leave a tensor stored as it started,
    a page from `offset`."""
    # First, so a bad argument is refused before the graph and tensors are read.
    count = bounded(limit, MAX_LIMIT)
    requested_start = parsed_offset(offset)
    instance = registry.get(handle)
    with operations.profiler_db(instance) as queries:
        scope = operations.rank_scope(queries, rank)
        graph = operations.read_scoped_graph(registry, handle, queries, scope)
        search = operations.cached_per_rank(
            registry,
            handle,
            CacheVariant.LAYOUT_ROUND_TRIPS,
            queries,
            scope,
            partial(_read_round_trips, graph),
        )

    link = _link_at_rank(operation_link(registry, handle), scope.rank, "the graph")
    linked = link.status is LinkStatus.LINKED
    time_by_operation = link.device_time_by_operation if linked else {}

    def costed(trip: RoundTrip) -> float:
        return sum(
            time_by_operation.get(operation_id, 0.0)
            for operation_id in trip.operation_ids
        )

    # A copy: the search is kept for the handle, and sorted only here.
    trips = (
        sorted(search.trips, key=lambda trip: (-costed(trip), trip.operation_ids[0]))
        if linked
        else list(search.trips)
    )
    start, shown, next_offset = page_of(trips, requested_start, count)

    def uncosted_of(trip: RoundTrip) -> List[int]:
        return [
            operation_id
            for operation_id in trip.operation_ids
            if operation_id not in time_by_operation
        ]

    # Over every trip, not the page, as `device_time_total` is.
    uncosted_ids = {
        operation_id for trip in trips for operation_id in uncosted_of(trip)
    }
    answered: List[Dict[str, object]] = []
    for trip in shown:
        entry: Dict[str, object] = {
            "operations": [
                {
                    "operation_id": operation_id,
                    "name": graph.names.get(operation_id),
                    **(
                        {
                            "device_time": (
                                round(time_by_operation[operation_id], 3)
                                if operation_id in time_by_operation
                                else None
                            )
                        }
                        if linked
                        else {}
                    ),
                }
                for operation_id in trip.operation_ids
            ],
            "tensor_ids": trip.tensor_ids,
            "from_state": trip.states[0].as_response(),
            "through_states": [state.as_response() for state in trip.states[1:-1]],
        }
        if linked:
            entry["device_time"] = round(costed(trip), 3)
            entry["uncosted_operation_count"] = len(uncosted_of(trip))
        answered.append(entry)

    caveats = [ROUND_TRIP_SHARD_SPEC_CAVEAT]
    if not graph.edges:
        caveats.append(
            "The graph holds no tensor edge between two operations, so no chain can "
            "be followed: the report recorded which operations ran but not what "
            "flowed between them."
        )
    if not linked:
        caveats.append(ROUND_TRIPS_UNLINKED_CAVEAT)
    elif uncosted_ids:
        caveats.append(_uncosted_round_trip_caveat(len(uncosted_ids)))
    if linked and link.partitioned_caveat:
        caveats.append(link.partitioned_caveat)

    result: Dict[str, object] = {
        "handle": handle,
        "round_trip_count": len(trips),
        "move_operation_count": search.move_operation_count,
        "offset": start,
        "returned": len(shown),
        "next_offset": next_offset,
        "round_trips": answered,
        "move_operations": sorted(LAYOUT_MOVE_OPERATIONS),
    }
    if linked:
        # Over the operations rather than the trips: two trips from one fan share
        # their first move, which ran once.
        total = sum(
            time_by_operation.get(operation_id, 0.0)
            for operation_id in {
                operation_id for trip in trips for operation_id in trip.operation_ids
            }
        )
        result.update(
            {
                "device_time_total": round(total, 3),
                "device_time_share_percent": tools.share_percent(
                    total, link.report_device_time_total
                ),
                **tools.device_time_header(link.report_device_time_total),
            }
        )
    result.update(
        {
            **scope.as_response(),
            **operations.caveat_field(scope, *caveats),
            "operation_link": link.as_response(),
        }
    )
    return result


def op_configurations(
    registry: ReportRegistry,
    handle: str,
    name_contains: Optional[str] = None,
    config_digest: Optional[str] = None,
    limit: Optional[int] = None,
    rank: Optional[int] = None,
    offset: Optional[int] = None,
) -> Dict[str, object]:
    """Each operation's distinct argument combinations, with device time when linked."""
    instance = registry.get(handle)
    with operations.profiler_db(instance) as queries:
        scope = operations.rank_scope(queries, rank)
        operations.refuse_unattributable(queries, scope, "operation_arguments")
        read = operations.cached_per_rank(
            registry,
            handle,
            CacheVariant.OP_CONFIGURATIONS,
            queries,
            scope,
            read_configurations,
        )
    link = _link_at_rank(operation_link(registry, handle), scope.rank, "the grouping")
    device_time = None
    if link.status is LinkStatus.LINKED:
        device_time = DeviceTime(
            by_operation_id=link.device_time_by_operation,
            report_total=link.report_device_time_total,
            caveat=link.partitioned_caveat,
        )
    return answer_configurations(
        handle,
        read,
        scope,
        device_time,
        link.as_response(),
        name_contains=name_contains,
        config_digest=config_digest,
        limit=limit,
        offset=offset,
    )


def _read_call_sites(
    queries: DatabaseQueries, scope: operations.RankScope, operation_ids: Iterable[int]
) -> Dict[int, Optional[source_lines.CallSite]]:
    """`failures.read_call_sites`, logged: the first read on a large capture reads
    every linked operation's trace, and the log says how long it took over how many."""
    started = time.perf_counter()
    sites = failures.read_call_sites(queries, scope, operation_ids)
    logger.info(
        "read the call sites of %d linked operations at rank %s in %.2f s",
        len(sites),
        scope.rank,
        time.perf_counter() - started,
    )
    return sites


def source_lines_by_call_site(
    registry: ReportRegistry,
    handle: str,
    limit: Optional[int] = None,
    start_signpost: Optional[str] = None,
    end_signpost: Optional[str] = None,
    rank: Optional[int] = None,
    offset: Optional[int] = None,
    path_contains: Optional[str] = None,
) -> Dict[str, object]:
    """The performance rows rolled up by the call site of their linked operation, as
    the stacked table's Source line grouping rolls them up, a page from `offset`,
    narrowed by `path_contains` to the call sites whose path contains it. The shares
    stay of every row read, filtered or not. #2359 #2369 #2401"""
    count = bounded(limit, MAX_DETAILED_LIMIT)
    # As `op_configurations` reads name_contains: spaces alone filter nothing.
    # A path_contains that is not a string fails instead of being refused (#2347).
    needle = (path_contains or "").strip().lower()
    requested_start = parsed_offset(offset)
    signposts = tools.SignpostRange.of(start_signpost, end_signpost)
    # First, so a range the report lacks is refused before any trace is read.
    report = tools.canonical_report(registry, handle, signposts)
    link = operation_link(registry, handle)
    _require_link(
        link,
        "grouping by source line needs each performance row's memory report operation",
    )
    instance = registry.get(handle)
    with operations.profiler_db(instance) as queries:
        scope = operations.rank_scope(queries, rank)
        _require_link_rank(link, scope.rank, "the grouping")
        operations.refuse_unattributable(queries, scope, "stack_traces")
        if not queries.report_records_stack_traces():
            raise ValueError(
                "this capture records no stack traces, so no performance row has a "
                "source line to be grouped by: every linked row would read no_trace. "
                "op_breakdown groups the same rows by op or op_category instead."
            )
        call_site_by_operation = operations.cached_per_rank(
            registry,
            handle,
            CacheVariant.CALL_SITES,
            queries,
            scope,
            # Every linked operation's, so a range asked later reads no trace again.
            partial(_read_call_sites, operation_ids=link.perf_rows_by_operation),
        )
        # As the app disables Source line when no operation has a call site. After
        # the read, which is cached, so a trace on another rank alone counts for none.
        if not any(site is not None for site in call_site_by_operation.values()):
            at_rank = "" if scope.rank is None else f" at rank {scope.rank}"
            raise ValueError(
                f"no linked operation's stack trace{at_rank} names a Python frame,"
                " so no performance row has a source line to be grouped "
                "by: every linked row would read no_trace, and the app disables Source "
                "line for the same capture. op_breakdown groups the same rows by op or "
                "op_category instead."
            )

    rows = [row for row in report.get("report", []) if not tools.is_signpost_row(row)]
    groups = source_lines.source_line_groups(
        rows,
        link.operation_by_perf_id,
        call_site_by_operation,
        tools.countable_device_time,
        lambda row: _unlinked_reason(row).value,
    )
    device_time_total = sum(group.device_time for group in groups)

    def share(device_time: float) -> Optional[float]:
        return tools.share_percent(device_time, device_time_total)

    # Narrowed after the grouping, so the shares and the no_trace caveat below still
    # read every group. Matched on the whole path, not the cut an answer shows.
    matching = (
        [
            group
            for group in groups
            if group.kind is source_lines.SourceLineKind.LINE
            and needle in str((group.call_site or {}).get("file", "")).lower()
        ]
        if needle
        else groups
    )
    start, shown, next_offset = page_of(matching, requested_start, count)
    # Only the groups after the page: those before it were an earlier page's.
    rest = matching[start + len(shown) :]
    result: Dict[str, object] = {
        "handle": handle,
        "row_count": len(rows),
        **cut_text(
            "path_contains", path_contains or None, failures.MAX_CALL_SITE_TEXT_CHARS
        ),
        "group_count": len(matching),
        "offset": start,
        "returned": len(shown),
        "next_offset": next_offset,
        "device_time_unit": tools.DEVICE_TIME_UNIT,
        "device_time_total": report_diff.as_answered(device_time_total),
        "groups": [
            source_lines.group_entry(group, failures.call_site_entry, share)
            for group in shown
        ],
        "projection": tools.projection(
            signposts, bool(report.get("signpost_range_ignored"))
        ),
        "note": source_lines.SOURCE_LINES_NOTE,
        **scope.as_response(),
    }
    if needle:
        matching_time = sum(group.device_time for group in matching)
        result["matching_row_count"] = sum(group.row_count for group in matching)
        result["matching_device_time"] = report_diff.as_answered(matching_time)
        result["matching_device_time_share_percent"] = share(matching_time)
    if rest:
        rest_time = sum(group.device_time for group in rest)
        result["rest"] = {
            "group_count": len(rest),
            "device_time": report_diff.as_answered(rest_time),
            "device_time_share_percent": share(rest_time),
            "row_count": sum(group.row_count for group in rest),
        }
    caveats: List[str] = []
    if needle:
        left_out = _pathless_groups_left_out(groups)
        if left_out:
            caveats.append(left_out)
    untraced = next(
        (
            group
            for group in groups
            if group.kind is source_lines.SourceLineKind.NO_TRACE
        ),
        None,
    )
    if untraced is not None:
        caveats.append(
            f"{len(untraced.operation_ids)} linked operations, launching "
            f"{untraced.row_count} rows, have no source line: they recorded no stack "
            "trace, or none naming a frame this tool can read."
        )
    partitioned = tools.partitioned_caveat(rows)
    if partitioned:
        caveats.append(partitioned)
    result.update(operations.caveat_field(scope, *caveats))
    link_response = link.as_response()
    _scope_link_response(
        link_response,
        result["projection"],
        ranged_note=SOURCE_LINES_RANGED_LINK_NOTE,
    )
    result["operation_link"] = link_response
    return result


def _pathless_groups_left_out(
    groups: Sequence[source_lines.SourceLineGroup],
) -> Optional[str]:
    """What a path filter leaves out for having no path, or None when it leaves out
    nothing that way."""
    left_out = [
        f"the {group.kind.value} group ({group.row_count} "
        f"{'row' if group.row_count == 1 else 'rows'})"
        for group in groups
        if group.kind is not source_lines.SourceLineKind.LINE
    ]
    if not left_out:
        return None
    return (
        f"path_contains leaves out {' and '.join(left_out)}, which "
        f"{'have' if len(left_out) > 1 else 'has'} no path; device_time_total and "
        "every share are still of every row read."
    )


PROGRAM_CACHE_LINK_NOTE = (
    "first_repeat_miss_operation_id is the memory report database id of the operation that "
    "launched the op code's first repeat miss, to pass to operation_provenance for its "
    "call site. It is null when the reports did not link, or for a row with no "
    "memory report operation."
)


def program_cache(
    registry: ReportRegistry, handle: str, limit: Optional[int] = None
) -> Dict[str, object]:
    """`tools.program_cache`, with the operation behind each op code's first repeat miss."""
    result = tools.program_cache(registry, handle, limit=limit)
    link = operation_link(registry, handle)
    entries = result.get("op_codes")
    for entry in entries if isinstance(entries, list) else []:
        miss = entry.get("first_repeat_miss_perf_id")
        entry["first_repeat_miss_operation_id"] = (
            None if miss is None else link.operation_by_perf_id.get(str(miss))
        )
    response = link.as_response()
    if registry.get(handle).profiler_path:
        response["note"] = PROGRAM_CACHE_LINK_NOTE
    result["operation_link"] = response
    return result


__all__ = [
    "CRITICAL_PATH_PROJECTION",
    "PROGRAM_CACHE_LINK_NOTE",
    "TOP_OPS_LINK_NOTE",
    "DeviceOperation",
    "LinkStatus",
    "MatchedOn",
    "NodeOrder",
    "OperationLink",
    "UnlinkedReason",
    "UnlinkedRows",
    "collapse_multidevice_operations",
    "critical_path",
    "device_operation_orders",
    "is_host_op_row",
    "layout_round_trips",
    "match_device_operations",
    "op_configurations",
    "operation_detail",
    "operation_device_time",
    "operation_link",
    "program_cache",
    "source_lines_by_call_site",
    "top_ops",
    "unlinked_rows",
]
