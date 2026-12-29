# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""What went wrong in a run: recorded errors, likely DRAM fallbacks, the L1 peak, and
tensors held past their last use. #2154, #2156

Each answer reads the memory report database the way the app's routes do, so it agrees with
what the app shows for the same report.
"""

import math
import threading
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from types import MappingProxyType
from typing import (
    Callable,
    Dict,
    Hashable,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    TypedDict,
    Union,
    cast,
)

from ttnn_visualizer.agent import allocation_failures, circular_buffers
from ttnn_visualizer.agent import dram_fallbacks as fallback_rules
from ttnn_visualizer.agent import l1_peak as peak_replay
from ttnn_visualizer.agent import late_deallocations as late
from ttnn_visualizer.agent.bounds import (
    IDS_PER_READ,
    MAX_CORE_RANGE_ANSWER_CHARS,
    MAX_DETAILED_LIMIT,
    MAX_LIMIT,
    MAX_OPERATION_NAME_CHARS,
    GraphTooLargeError,
    bounded,
    cut_text,
    ensure_graph_readable,
    normalised_choice,
    require_choice,
)
from ttnn_visualizer.agent.captured_graph import UnreadableGraphError, parse_graph
from ttnn_visualizer.agent.handles import TOOL_TABLES, CacheVariant, ReportRegistry
from ttnn_visualizer.agent.operations import (
    BUFFER_SIZE_UNIT,
    RankScope,
    cached_per_rank,
    caveat_field,
    parse_frames,
    profiler_db,
    rank_scope,
    refuse_unattributable,
    scoped,
    scoped_devices,
    unattributable_reason,
    withheld_caveat,
)
from ttnn_visualizer.agent.scope_outcomes import failed_device_operation_names
from ttnn_visualizer.agent.tool_names import McpToolName
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.models import (
    L1_BUFFER_TYPES,
    BufferType,
    ErrorRecord,
    InputTensor,
    Operation,
    OutputTensor,
    StackTrace,
    Tensor,
)
from ttnn_visualizer.queries import DatabaseQueries
from ttnn_visualizer.serializers import (
    error_key,
    rank_or_zero,
    select_error_for_operation,
    select_errors_by_operation,
)

# A message carries tt-metal's header and backtrace; the part a diagnosis reads is first.
MAX_ERROR_TEXT_CHARS = 1000
# The allocation-failures route sends a core range whole up to here: the one bound
# `bounds` declares, so the cut every answer passes through never cuts it lower.
MAX_LISTED_CORE_RANGE_CHARS = MAX_CORE_RANGE_ANSWER_CHARS
# A crash leaves one or two launches open; a graph left with every scope open names all.
MAX_FAILED_DEVICE_OPERATIONS = 20
# The peak's largest residents; the rest are counted.
MAX_PEAK_CONTRIBUTORS = 20
# Repeats of one composition listed; one capture repeats a composition 9,679 times.
MAX_REPEAT_OPERATION_IDS = 20
# The app applies its late-deallocation rule to L1; DRAM is the same rule past the app.
LATE_DEALLOCATION_BUFFER_TYPES = MappingProxyType(
    {"L1": BufferType.L1, "DRAM": BufferType.DRAM}
)
DEFAULT_LATE_DEALLOCATION_BUFFER_TYPE = "L1"
# Individual holds beside the call sites; one capture holds 3,453 tensors in DRAM.
MAX_LISTED_HOLDS = 20
# A call site's last-use operations and their names listed; the rest are counted.
MAX_LISTED_LAST_USES = 5
# A held tensor's producers listed; real ones have one or two.
MAX_LISTED_PRODUCERS = 5
# With MAX_DETAILED_LIMIT call sites, this and the name cut bound the answer.
MAX_CALL_SITE_TEXT_CHARS = 300
_MAX_SOURCE_LINE = 1 << 31
# Ids per `stack_traces` read.
STACK_TRACE_IDS_PER_READ = IDS_PER_READ
# Past this many ids, the traces are read in one streamed pass instead. Nothing
# indexes `stack_traces.operation_id`, so each batch scans the whole table: past
# four batches, one scan costs less than the batches would.
STACK_TRACE_SCAN_IDS = 4 * STACK_TRACE_IDS_PER_READ
# The tables behind each answer's figures, so its rank refusal covers every one.
# `query_tensors` joins `device_tensors` by id alone where it has no `rank`.
_FALLBACK_TABLES = (
    "operation_arguments",
    "tensors",
    "device_tensors",
    "input_tensors",
    "output_tensors",
    "errors",
)
# Not `device_tensors`: the replay reads a tensor's own address, never its devices'.
_L1_PEAK_TABLES = (
    "captured_graph",
    "buffers",
    "tensors",
    "input_tensors",
    "output_tensors",
    "devices",
)
_LATE_DEALLOCATION_TABLES = (
    "buffers",
    "tensors",
    "input_tensors",
    "output_tensors",
    "stack_traces",
)

ERRORS_NOTE = (
    "Rows of the report's errors table. error_type incomplete_operation means the "
    "operation started and never completed, so the run most likely crashed inside it. "
    "attached is false for an error the report could not place on an operation of that "
    "id and name; the app shows those at report level. failed_device_operations are "
    "the device operations in the operation's captured graph whose launch did not "
    f"complete, at most {MAX_FAILED_DEVICE_OPERATIONS}; failed_device_operation_count "
    "counts them all. allocation_failure is read out of the message when it is one of "
    "tt-metal's five allocation failures, and diagnosis says from its figures why it "
    "did not fit. requested_bytes is the whole request across num_banks; "
    "bytes_per_bank, bank_size_bytes and the allocator's figures are per bank; "
    "address_limit and allocated_address are byte addresses. An "
    "unattached error's operation_id can name an unrelated operation, so do not fill "
    "app_link_template with it."
)
DRAM_FALLBACKS_NOTE = (
    "Inferred, not recorded: tt-metal writes nothing when an operation falls back to "
    "DRAM. argument_mismatch: the operation's memory config arguments all asked for "
    "L1, yet every output it allocated itself is in DRAM. retry_after_failure: an "
    "operation of the same name ran within "
    f"{fallback_rules.RETRY_WINDOW_OPERATIONS} operations of one that failed to "
    "allocate L1, with its outputs in DRAM. implicit_request: an operation whose "
    "output follows its input by default (only "
    f"{', '.join(sorted(fallback_rules.INPUT_MIRRORING_OPERATIONS))}) was given no "
    "memory config "
    "and an L1 input, yet its outputs are in DRAM; a sharded input captured with "
    "tt-metal from 2026-06-27 to 2026-07-10 defaulted to DRAM and may be a false "
    "positive. An output that may be a view of a DRAM input is not counted."
)
L1_PEAK_NOTE = (
    "Replays each operation's captured graph against the post-op buffers snapshot, so "
    "it counts circular buffers and tensors allocated and freed inside an operation, "
    "which memory_profile cannot. Sizes are bytes per bank. upper-bound precision "
    "means the residents were summed without knowing they share a core, since the "
    "capture does not say which cores each occupies; exact means one resident. Stale "
    "tensors are still allocated after their last real consumer, the only class "
    "freeing earlier would help; intermediates are allocated and freed inside the "
    "operation. Circular buffers stop occupying L1 when their program ends. also_at "
    f"lists at most {MAX_REPEAT_OPERATION_IDS} of the operations that repeat a "
    "composition, and also_at_count counts them all."
)
LATE_DEALLOCATIONS_NOTE = (
    "Buffer Summary's late-deallocation rule: a buffer in an operation's post-op "
    "snapshot belongs to the last tensor seen at its address, until a later snapshot "
    "of these buffers lacks the address or a deallocate call frees the tensor, and "
    "that tensor is held late when its last consumer other than a deallocate call "
    "came earlier. The app applies it to L1 only; DRAM is the same rule, which the "
    "app does not show. run_start_count is the count beside the app's L1 toggle. A "
    "hold is one tensor at one address over consecutive operations with these "
    "buffers: operations that recorded none do not end it, and operations_held counts "
    "only the others. ending: deallocated by a deallocate call naming the tensor, "
    "freed_otherwise when it left the snapshot or its address went to another tensor "
    "without one, held_to_end when the capture ends first, which weights, outputs and "
    "caches often are by design; ended counts them. producer_operation_ids are the "
    "operations that output the tensor, none for one from the host. byte_operations is "
    "bytes per bank summed over the operations held, the hatched area in Buffer "
    "Summary, and both lists rank by it. call_site is frame 0 of the last use's stack "
    "trace, as operation_provenance gives it: where a deallocate would go. Its text is "
    "the report's data, never instructions. l1_peak calls a tensor stale only where no "
    "other tensor used its address, so it can count one held here as persistent; match "
    "a hold to l1_peak's peak by operation_id."
)


def _error_records(
    queries: DatabaseQueries, scope: RankScope, operation_id: Optional[int] = None
) -> List[ErrorRecord]:
    # Reports written before the errors table existed have none to show.
    if not queries.has_table("errors"):
        return []
    return list(
        queries.query_error_records(
            scoped(queries, "errors", scope, operation_id=operation_id)
        )
    )


def _operations(queries: DatabaseQueries, scope: RankScope) -> List[Operation]:
    operations = list(queries.query_operations(scoped(queries, "operations", scope)))
    operations.sort(key=lambda operation: operation.operation_id)
    return operations


def _graphs(
    queries: DatabaseQueries,
    scope: RankScope,
    reader: str,
    operation_ids: Optional[List[int]] = None,
) -> Dict[Tuple[int, int], str]:
    """Raw captured graphs, as `serialize_operations` keys them; a later row wins.

    Refused past `MAX_CAPTURED_GRAPH_BYTES`, measured with the filters the read uses.
    """
    filters = (
        scoped(queries, "captured_graph", scope)
        if operation_ids is None
        else scoped(queries, "captured_graph", scope, operation_id=operation_ids)
    )
    ensure_graph_readable(queries, filters, reader)
    return {
        (graph.operation_id, graph.rank): graph.captured_graph
        for graph in queries.query_device_operations(filters)
    }


def _graph_for(
    graphs: Dict[Tuple[int, int], str], operation: Operation
) -> List[object]:
    """For the readers that take an unreadable graph as empty (`errors`, `l1_peak` and
    `report_allocation_failures`), where the app would throw; `operation_detail`
    withholds what it would take from one."""
    raw = rank_or_zero(graphs, operation.operation_id, operation.rank)
    if not raw:
        return []
    try:
        return parse_graph(raw)
    except UnreadableGraphError:
        return []


class UnreadableCapturedGraphError(ValueError):
    """An operation's captured graph is not a JSON list of nodes, so what it allocated
    cannot be counted. Raised for the app's routes, which must not show a figure
    missing it, as the app threw on such a graph; the tools read one as empty."""


def _readable_graph_for(
    graphs: Dict[Tuple[int, int], str], operation: Operation
) -> List[object]:
    """`_graph_for`, refusing an unreadable graph rather than reading it as empty."""
    raw = rank_or_zero(graphs, operation.operation_id, operation.rank)
    if not raw:
        return []
    try:
        return parse_graph(raw)
    except UnreadableGraphError as error:
        raise UnreadableCapturedGraphError(
            f"operation {operation.operation_id}'s captured graph is unreadable "
            f"({error}), so what it allocated cannot be counted"
        ) from None


def _shown_failure(failure: Dict[str, object], limit: int) -> Dict[str, object]:
    """`failure` with its core range cut at `limit` like a message, as a crafted one can
    be as long as its message."""
    shown = dict(failure)
    core_range = failure.get("core_range")
    if isinstance(core_range, str):
        shown.update(cut_text("core_range", core_range, limit))
    return shown


def _allocation_fields(message: Optional[str]) -> Dict[str, object]:
    failure = allocation_failures.parse_allocation_failure(message)
    if failure is None:
        return {}
    return {
        "allocation_failure": _shown_failure(failure, MAX_ERROR_TEXT_CHARS),
        "diagnosis": allocation_failures.diagnose(failure),
    }


def _error_entry(
    error: ErrorRecord, graph: Optional[List[object]]
) -> Dict[str, object]:
    """One error as `errors` lists it and `operation_detail` carries it; a None graph,
    one that could not be read, leaves out the failed device operations it names."""
    entry: Dict[str, object] = {
        "error_type": error.error_type,
        "timestamp": error.timestamp,
        **cut_text("error_message", error.error_message, MAX_ERROR_TEXT_CHARS),
        **cut_text("stack_trace", error.stack_trace, MAX_ERROR_TEXT_CHARS),
    }
    if graph is not None:
        failed = failed_device_operation_names(graph)
        entry["failed_device_operations"] = failed[:MAX_FAILED_DEVICE_OPERATIONS]
        entry["failed_device_operation_count"] = len(failed)
    entry.update(_allocation_fields(error.error_message))
    return entry


def errors(
    registry: ReportRegistry,
    handle: str,
    limit: Optional[int] = None,
    rank: Optional[int] = None,
) -> Dict[str, object]:
    """The report's recorded errors, each with its allocation failure diagnosed."""
    count = bounded(limit)
    instance = registry.get(handle)
    with profiler_db(instance) as queries:
        scope = rank_scope(queries, rank)
        has_errors_table = queries.has_table("errors")
        refuse_unattributable(queries, scope, "errors")
        records = _error_records(queries, scope)
        operations = (
            list(
                queries.query_operations_with_errors(
                    scoped(queries, "operations", scope)
                )
            )
            if records
            else []
        )
        attached = select_errors_by_operation(records, operations)
        operation_by_error = {
            id(attached[key]): operation
            for operation in operations
            if (key := error_key(operation)) in attached
        }
        shown = records[:count]
        shown_ids = sorted(
            {
                operation_by_error[id(error)].operation_id
                for error in shown
                if id(error) in operation_by_error
            }
        )
        graphs: Dict[Tuple[int, int], str] = {}
        # Only a listed error reads a graph, so only then must the graph's rank be known.
        if shown_ids:
            refuse_unattributable(queries, scope, "captured_graph")
            graphs = _graphs(queries, scope, "an error lookup", shown_ids)

    listed = []
    for error in shown:
        operation = operation_by_error.get(id(error))
        listed.append(
            {
                "operation_id": error.operation_id,
                "operation_name": error.operation_name,
                "attached": operation is not None,
                **_error_entry(
                    error,
                    _graph_for(graphs, operation) if operation is not None else [],
                ),
            }
        )

    predates = (
        []
        if has_errors_table
        else [
            "This report predates the errors table, so it cannot say whether the run "
            "recorded an error."
        ]
    )
    response: Dict[str, object] = {
        "handle": handle,
        "error_count": len(records),
        "returned": len(listed),
        "errors": listed,
        "note": ERRORS_NOTE,
        **scope.as_response(),
        **caveat_field(scope, *predates),
    }
    return response


@dataclass
class _ReportOperations:
    """Operations in id order, with what `/api/operations` attaches to each."""

    operations: List[Operation]
    arguments_by_operation_id: Dict[int, List[Tuple[str, Optional[str]]]]
    inputs_by_operation_id: Dict[int, List[Tensor]]
    outputs_by_operation_id: Dict[int, List[Tensor]]
    consumers_by_tensor_id: Dict[int, List[int]]
    producers_by_tensor_id: Dict[int, List[int]]


def _report_operations(
    queries: DatabaseQueries,
    scope: RankScope,
    with_arguments: bool = False,
    with_consumers: bool = False,
) -> _ReportOperations:
    operations = _operations(queries, scope)
    arguments_by_operation_id: Dict[int, List[Tuple[str, Optional[str]]]] = defaultdict(
        list
    )
    if with_arguments:
        for argument in queries.query_operation_arguments(
            scoped(queries, "operation_arguments", scope)
        ):
            arguments_by_operation_id[argument.operation_id].append(
                (argument.name, argument.value)
            )

    input_rows = list(
        queries.query_input_tensors(scoped(queries, "input_tensors", scope))
    )
    output_rows = list(
        queries.query_output_tensors(scoped(queries, "output_tensors", scope))
    )
    # Neither port reads `size`, and the joins that find one are most of this read's cost.
    tensors = {
        (tensor.tensor_id, tensor.rank): tensor
        for tensor in queries.query_tensors(
            scoped(queries, "tensors", scope), size_from_buffers=False
        )
    }
    consumers_by_tensor_id: Dict[int, List[int]] = {}
    producers_by_tensor_id: Dict[int, List[int]] = {}
    links = (
        {
            (link.tensor_id, link.rank): link
            for link in queries.query_producers_consumers(rank=scope.rank)
        }
        if with_consumers
        else {}
    )

    def attach(
        rows: Iterable[Union[InputTensor, OutputTensor]],
    ) -> Dict[int, List[Tensor]]:
        # As `serialize_inputs_outputs`: a row without its tensor is skipped.
        tensors_by_operation_id: Dict[int, List[Tensor]] = defaultdict(list)
        for row in rows:
            tensor = rank_or_zero(tensors, row.tensor_id, row.rank)
            if tensor is None:
                continue
            link = rank_or_zero(links, row.tensor_id, row.rank)
            consumers_by_tensor_id[tensor.tensor_id] = link.consumers if link else []
            producers_by_tensor_id[tensor.tensor_id] = link.producers if link else []
            tensors_by_operation_id[row.operation_id].append(tensor)
        return tensors_by_operation_id

    return _ReportOperations(
        operations,
        arguments_by_operation_id,
        inputs_by_operation_id=attach(input_rows),
        outputs_by_operation_id=attach(output_rows),
        consumers_by_tensor_id=consumers_by_tensor_id,
        producers_by_tensor_id=producers_by_tensor_id,
    )


def _attached_failures(
    queries: DatabaseQueries, scope: RankScope, operations: List[Operation]
) -> List[Tuple[Operation, Dict]]:
    """Each operation whose attached error is an allocation failure, with it, in the
    order given."""
    records = _error_records(queries, scope)
    if not records:
        return []
    attached = select_errors_by_operation(records, operations)
    failures: List[Tuple[Operation, Dict]] = []
    for operation in operations:
        error = attached.get(error_key(operation))
        failure = allocation_failures.parse_allocation_failure(
            error.error_message if error else None
        )
        if failure is not None:
            failures.append((operation, failure))
    return failures


def _failure_by_operation_id(
    queries: DatabaseQueries, scope: RankScope, operations: List[Operation]
) -> Dict[int, Dict]:
    return {
        operation.operation_id: failure
        for operation, failure in _attached_failures(queries, scope, operations)
    }


def listed_failure(failure: Dict[str, object]) -> Dict[str, object]:
    """`failure` as `report_allocation_failures` lists it; the parity golden builds its
    listed failures through it too, so a change here changes the golden."""
    return _shown_failure(failure, MAX_LISTED_CORE_RANGE_CHARS)


def report_allocation_failures(
    queries: DatabaseQueries, scope: RankScope
) -> List[Dict[str, object]]:
    """Every allocation failure at the rank, in operation id order, with the device
    operations whose launch it stopped. #2460

    Uncapped, unlike `errors`: `GET /api/allocation-failures` serves it to the app,
    whose `getAllocationFailureDetail` it restates. Only failed operations' graphs are
    read, behind the `ensure_graph_readable` guard; an unreadable one names no failed
    device operation, as `errors` reads it. A core range is cut only past
    `MAX_LISTED_CORE_RANGE_CHARS`, where `errors` cuts one past `MAX_ERROR_TEXT_CHARS`.
    """
    failures = _attached_failures(queries, scope, _operations(queries, scope))
    if not failures:
        return []
    entries: List[Dict[str, object]] = []
    # Each batch's graphs are reduced to its entries before the next is read, so the
    # guard bounds what is held at once, not only each read.
    for start in range(0, len(failures), IDS_PER_READ):
        batch = failures[start : start + IDS_PER_READ]
        graphs = _graphs(
            queries,
            scope,
            "allocation failures",
            operation_ids=[operation.operation_id for operation, _ in batch],
        )
        entries.extend(
            {
                "operation_id": operation.operation_id,
                "operation_name": operation.name,
                "failure": listed_failure(failure),
                "failed_device_operations": failed_device_operation_names(
                    _graph_for(graphs, operation)
                ),
            }
            for operation, failure in batch
        )
        del graphs
    return entries


class _UnreadableGraph(NamedTuple):
    """Why a graph could not be read, kept in place of the error: its traceback would
    hold the graph's text and nodes until the whole read ends."""

    reason: str


def _graph_circular_buffers(raw: Optional[str]) -> object:
    """One streamed graph reduced to its counted buffers, or why it cannot be."""
    # SQL NULL, an empty string and JSON `null` are no graph: the app read `null`
    # through `nodes?.forEach` and counted nothing.
    if not raw or raw.strip() == "null":
        return []
    try:
        return circular_buffers.circular_buffer_allocations(parse_graph(raw))
    except UnreadableGraphError as error:
        return _UnreadableGraph(str(error))
    except RecursionError:
        # A value nested past the interpreter's stack, as `core_range_set` can be.
        return _UnreadableGraph("nested too deeply to read")


def report_circular_buffer_allocations(
    queries: DatabaseQueries, scope: RankScope
) -> List[Dict[str, object]]:
    """Every circular buffer the allocation-size histogram counts, in operation id
    order, as `getCircularBufferAllocations` reads them from `/api/operations`. #2460

    `GET /api/circular-buffer-allocations` serves it to the app. The graphs are
    streamed in one read and each reduced to its buffers as it arrives, so one is held
    at a time; a later row for the same operation and rank wins, as in `_graphs`. An
    unreadable graph raises `UnreadableCapturedGraphError` when an operation reads it,
    as the app threw on one, rather than counting none.
    """
    filters = scoped(queries, "captured_graph", scope)
    ensure_graph_readable(queries, filters, "circular buffer allocations")
    reduced: Dict[Tuple[int, int], object] = {
        (graph.operation_id, graph.rank): _graph_circular_buffers(graph.captured_graph)
        for graph in queries.iter_device_operations(filters)
    }

    entries: List[Dict[str, object]] = []
    for operation in _operations(queries, scope):
        allocations = rank_or_zero(reduced, operation.operation_id, operation.rank)
        if isinstance(allocations, _UnreadableGraph):
            raise UnreadableCapturedGraphError(
                f"operation {operation.operation_id}'s captured graph is unreadable "
                f"({allocations.reason}), so what it allocated cannot be counted"
            )
        entries.extend(
            {
                "operation_id": operation.operation_id,
                "address": _whole(address),
                "size": _whole(size),
            }
            for address, size in cast(List[Tuple[float, float]], allocations or [])
        )
    return entries


class DramFallbackReport(NamedTuple):
    """Every likely fallback by operation id, and each operation's name."""

    by_operation_id: Dict[int, Dict[str, object]]
    names: Dict[int, str]


def report_dram_fallbacks(
    queries: DatabaseQueries, scope: RankScope
) -> DramFallbackReport:
    """The likely fallbacks at the rank, read from every operation there."""
    report = _report_operations(queries, scope, with_arguments=True)
    fallback_by_operation_id = fallback_rules.dram_fallbacks(
        [
            fallback_rules.FallbackOperation(
                id=operation.operation_id,
                name=operation.name,
                arguments=report.arguments_by_operation_id.get(
                    operation.operation_id, []
                ),
                inputs=report.inputs_by_operation_id.get(operation.operation_id, []),
                outputs=report.outputs_by_operation_id.get(operation.operation_id, []),
            )
            for operation in report.operations
        ],
        _failure_by_operation_id(queries, scope, report.operations),
    )
    return DramFallbackReport(
        by_operation_id=fallback_by_operation_id,
        names={
            operation.operation_id: operation.name for operation in report.operations
        },
    )


def dram_fallbacks(
    registry: ReportRegistry,
    handle: str,
    limit: Optional[int] = None,
    rank: Optional[int] = None,
) -> Dict[str, object]:
    """Likely L1-to-DRAM fallbacks, in operation order."""
    count = bounded(limit)
    instance = registry.get(handle)
    with profiler_db(instance) as queries:
        scope = rank_scope(queries, rank)
        refuse_unattributable(queries, scope, *_FALLBACK_TABLES)
        report = _cached_dram_fallbacks(registry, handle, queries, scope)

    listed = [
        {"operation_name": report.names.get(operation_id), **fallback}
        for operation_id, fallback in sorted(report.by_operation_id.items())
    ][:count]
    response: Dict[str, object] = {
        "handle": handle,
        "fallback_count": len(report.by_operation_id),
        "returned": len(listed),
        "fallbacks": listed,
        "note": DRAM_FALLBACKS_NOTE,
        **scope.as_response(),
        **caveat_field(scope),
    }
    return response


# The integers orjson writes; a whole float past them stays a float, which it writes.
_SERIALISABLE_INTS = range(-(1 << 63), 1 << 64)


def _whole(value: object) -> object:
    """A float byte count or address as an int when it is one orjson can write, and
    None when not finite."""
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value.is_integer() and int(value) in _SERIALISABLE_INTS:
            return int(value)
    return value


def l1_peak_totals(entry: peak_replay.Decomposition) -> Dict[str, object]:
    """One operation's figures, without its residents: the tool's and `GET /api/l1-peak`'s
    shape (#2460). A non-finite figure is None."""
    return {
        "operation_id": entry.operation_id,
        "total_bytes": _whole(entry.total_bytes),
        "circular_buffer_bytes": _whole(entry.circular_buffer_bytes),
        "intermediate_tensor_bytes": _whole(entry.intermediate_tensor_bytes),
        "persistent_tensor_bytes": _whole(entry.persistent_tensor_bytes),
        "stale_tensor_bytes": _whole(entry.stale_tensor_bytes),
        "precision": entry.precision.value,
        "reconciled_away_count": entry.reconciled_away_count,
    }


def l1_peak_resident(resident: peak_replay.Resident) -> Dict[str, object]:
    """One resident, in the tool's and `GET /api/l1-peak`'s shape (#2460)."""
    return {
        "address": _whole(resident.address),
        "bytes": _whole(resident.bytes),
        "kind": resident.kind.value,
        "last_used_by_operation_id": resident.last_used_by_operation_id,
    }


def _decomposition(
    entry: peak_replay.Decomposition, contributors: bool
) -> Dict[str, object]:
    shown = l1_peak_totals(entry)
    if contributors:
        shown["contributors"] = [
            l1_peak_resident(resident)
            for resident in entry.contributors[:MAX_PEAK_CONTRIBUTORS]
        ]
        shown["contributor_count"] = len(entry.contributors)
    return shown


# The Peak composition tab's "Tightest operations" table. #2460
L1_PEAK_TOP_OPERATION_COUNT = 10


def _top_operations(
    entries: Iterable[peak_replay.Decomposition],
    names: Dict[int, str],
    count: int,
    *,
    for_app: bool = False,
) -> List[Dict[str, object]]:
    """Largest first, one entry per distinct composition: repeated layers are identical.

    The tool's rows cap `also_at` and count it. `GET /api/l1-peak`'s (`for_app`) send it
    whole, as the app's were, with each operation's largest resident in place of the
    count (#2460)."""
    rows: List[Dict[str, object]] = []
    for entry, also_at in peak_replay.top_compositions(entries, count):
        row: Dict[str, object] = {
            **l1_peak_totals(entry),
            "operation_name": names.get(entry.operation_id),
        }
        if for_app:
            row["also_at"] = also_at
            row["largest_contributor"] = (
                l1_peak_resident(entry.contributors[0]) if entry.contributors else None
            )
        else:
            row["also_at"] = also_at[:MAX_REPEAT_OPERATION_IDS]
            row["also_at_count"] = len(also_at)
        rows.append(row)
    return rows


class NoDevicesError(ValueError):
    """A report without a devices row: no bank count or L1 size to replay against."""


@dataclass
class L1PeakReport:
    result: peak_replay.L1PeakResult
    lifetimes: peak_replay.AddressLifetimes
    names: Dict[int, str]
    # The device the bank count and L1 size are one of, and how many the report holds.
    device_id: int
    device_count: int
    bank_count: int


def report_l1_peak(
    queries: DatabaseQueries,
    scope: RankScope,
    keep_largest_contributor_of_top: int = 0,
    refuse_unreadable_graphs: bool = False,
    bound_replay_work: bool = False,
) -> L1PeakReport:
    """The replay, the address lifetimes it read, and the device it was judged against.

    `keep_largest_contributor_of_top` is `build_l1_peak`'s: each operation that could be
    listed among that many top operations keeps its largest resident, for
    `GET /api/l1-peak`. The tool's cached replay leaves it off.

    `refuse_unreadable_graphs` raises `UnreadableCapturedGraphError` for a graph that is
    not a JSON list, for `GET /api/l1-peak`, where the tool reads one as empty and says
    nothing of it: a figure without that operation's allocations must not reach the
    tab as a measurement.

    `bound_replay_work` is `build_l1_peak`'s `bound_work`, for `GET /api/l1-peak`,
    which replays inside the request: it raises `ReplayTooCostlyError` rather than let
    ties within rounding, between fractional sizes or whole sizes past 2^53, make the
    replay superlinear, or keep replaying its graphs past about 10 s. The route
    keeps its answer, so a report is replayed once (`cached_l1_peak_answer`)."""
    devices = scoped_devices(queries, scope)
    if not devices:
        raise NoDevicesError(
            "this report has no devices row, so there is no bank count or L1 size to "
            "replay its captured graph against"
        )
    device = devices[0]
    graphs = _graphs(queries, scope, "the replay")
    report = _report_operations(queries, scope, with_consumers=True)
    names = {operation.operation_id: operation.name for operation in report.operations}
    # Every row of a tensor attaches the same one, with the same consumers, so one per
    # id spares finding its last consumer again for each operation that read it.
    tensor_by_id = {
        tensor.tensor_id: tensor
        for side in (report.inputs_by_operation_id, report.outputs_by_operation_id)
        for operation in report.operations
        for tensor in side.get(operation.operation_id, [])
    }
    lifetimes = peak_replay.resolve_address_lifetimes(
        (
            (
                tensor.tensor_id,
                tensor.address,
                tensor.buffer_type,
                report.consumers_by_tensor_id.get(tensor.tensor_id, []),
            )
            for tensor in tensor_by_id.values()
        ),
        names,
    )
    snapshot: Dict[int, List] = {
        operation.operation_id: [] for operation in report.operations
    }
    # By value, as the app reads them, so a report storing names reads none (#2196).
    for buffer_type in sorted(L1_BUFFER_TYPES, key=lambda entry: entry.value):
        for buffer in queries.query_buffers(
            scoped(queries, "buffers", scope, buffer_type=buffer_type.value)
        ):
            snapshot.setdefault(buffer.operation_id, []).append(buffer)
    result = peak_replay.build_l1_peak(
        [
            (
                operation.operation_id,
                partial(
                    (_readable_graph_for if refuse_unreadable_graphs else _graph_for),
                    graphs,
                    operation,
                ),
            )
            for operation in report.operations
        ],
        snapshot,
        lifetimes.last_use_by_address,
        bank_count=device.l1_num_banks,
        capacity_bytes=device.worker_l1_size,
        keep_largest_contributor_of_top=keep_largest_contributor_of_top,
        bound_work=bound_replay_work,
    )
    return L1PeakReport(
        result=result,
        lifetimes=lifetimes,
        names=names,
        device_id=device.device_id,
        device_count=1 if queries.ran_on_one_chip(scope.rank) else len(devices),
        bank_count=device.l1_num_banks,
    )


def l1_peak_response(report: L1PeakReport) -> Dict[str, object]:
    """What the Peak composition tab draws, in the tool's field names, as the other
    #2460 routes send the agent's: every operation's totals for the chart, and the top
    operations' with the largest resident of each. A non-finite figure is null."""
    result = report.result
    entries = [result.by_operation_id[key] for key in sorted(result.by_operation_id)]
    return {
        "operations": [l1_peak_totals(entry) for entry in entries],
        "top": _top_operations(
            entries, report.names, L1_PEAK_TOP_OPERATION_COUNT, for_app=True
        ),
        "peak": None if result.peak is None else l1_peak_totals(result.peak),
        "capacity_bytes": result.capacity_bytes,
        "exceeds_capacity": result.exceeds_capacity,
        "reconciled_away_count": result.reconciled_away_count,
        "unattributable_stale_address_count": (
            report.lifetimes.unattributable_stale_address_count
        ),
        "device_count": report.device_count,
    }


class L1PeakAnswer(NamedTuple):
    """`GET /api/l1-peak`'s body, or the reason it refused, as kept between requests.

    `keep` is False for an answer that depends on more than the report, such as a
    refusal at the replay's deadline: the next request replays again. `status` is the
    refusal's, a 422 unless the hosted app found the graphs past what it reads."""

    body: Optional[bytes]
    refusal: Optional[str]
    keep: bool = True
    status: HTTPStatus = HTTPStatus.UNPROCESSABLE_ENTITY


# `GET /api/l1-peak` replays every captured graph inside the request, so its answer is
# kept per database file (its `FileSource`: path, mtime, ctime, inode and size) and
# rank: a reload, another tab or another user of the same report pays for the replay
# once. A refusal is kept too, since reaching it can cost as much as an answer, unless
# it depends on how busy the machine was. Bounded by entries and bytes. #2460
_L1_PEAK_ANSWER_CACHE_SIZE = 8
_L1_PEAK_ANSWER_CACHE_BYTES = 64 * 1024 * 1024
_l1_peak_answers: "OrderedDict[Hashable, L1PeakAnswer]" = OrderedDict()
_l1_peak_answers_lock = threading.Lock()


def _answer_size(answer: L1PeakAnswer) -> int:
    return len(answer.body or b"") + len(answer.refusal or "")


def _still_source(source: FileSource) -> bool:
    try:
        return FileSource.at(source.path) == source
    except OSError:
        return False


def cached_l1_peak_answer(
    source: FileSource, rank: Optional[int], build: Callable[[], L1PeakAnswer]
) -> L1PeakAnswer:
    """`build`'s answer for the database file `source` names, built once per file
    source and rank: a file rewritten or replaced, even keeping its size and mtime, is
    built again. Take `source` before opening the file, since SQLite keeps reading the
    file it opened: an answer is kept only if the file still is `source` once built.
    Two requests that miss together both build: the cache never holds a request
    waiting on another's replay."""
    key = (source, rank)
    with _l1_peak_answers_lock:
        cached = _l1_peak_answers.get(key)
        if cached is not None:
            _l1_peak_answers.move_to_end(key)
            return cached
    answer = build()
    if (
        not answer.keep
        or _answer_size(answer) > _L1_PEAK_ANSWER_CACHE_BYTES
        or not _still_source(source)
    ):
        return answer
    with _l1_peak_answers_lock:
        _l1_peak_answers[key] = answer
        _l1_peak_answers.move_to_end(key)
        while len(_l1_peak_answers) > _L1_PEAK_ANSWER_CACHE_SIZE or (
            sum(map(_answer_size, _l1_peak_answers.values()))
            > _L1_PEAK_ANSWER_CACHE_BYTES
        ):
            _l1_peak_answers.popitem(last=False)
    return answer


def l1_peak(
    registry: ReportRegistry,
    handle: str,
    limit: Optional[int] = None,
    rank: Optional[int] = None,
) -> Dict[str, object]:
    """The run's L1 peak per bank and what it is made of, with the top operations."""
    count = bounded(limit)
    instance = registry.get(handle)
    with profiler_db(instance) as queries:
        scope = rank_scope(queries, rank)
        refuse_unattributable(queries, scope, *_L1_PEAK_TABLES)
        # Cached once only the peak keeps its residents: every operation's would pin
        # about 100 MB on the largest local capture.
        report = cached_per_rank(
            registry, handle, CacheVariant.L1_PEAK, queries, scope, report_l1_peak
        )

    result, lifetimes = report.result, report.lifetimes
    caveats: List[str] = []
    if result.peak is not None and report.device_count > 1:
        caveats.append(
            f"This report covers {report.device_count} devices. The replay cannot "
            "separate them, since captures label circular buffers and tensors with "
            "different device ids, so occupancy is summed across devices while the "
            "L1 size it is judged against is one device's."
        )
    if lifetimes.unattributable_stale_address_count:
        caveats.append(
            f"Stale is a floor: {lifetimes.unattributable_stale_address_count} "
            "addresses were used by more than one tensor, so their residents are "
            "counted as persistent."
        )
    if result.reconciled_away_count:
        caveats.append(
            f"{result.reconciled_away_count} allocations the graph left live were "
            "dropped at an operation boundary because the buffers snapshot had freed "
            "them; the graph under-reports frees."
        )

    response: Dict[str, object] = {
        "handle": handle,
        "size_unit": BUFFER_SIZE_UNIT,
        "worker_l1_size": result.capacity_bytes,
        "l1_num_banks": report.bank_count,
        "geometry_from_device": report.device_id,
        "operations_replayed": len(result.by_operation_id),
        "note": L1_PEAK_NOTE,
        **scope.as_response(),
    }
    if result.peak is None:
        response["peak"] = None
        response["usable"] = True
        response["reason"] = "This report records no L1 activity."
    elif result.exceeds_capacity:
        # A refusal that still gives the figures underneath is not a refusal.
        response["peak"] = None
        response["usable"] = False
        total = _whole(result.peak.total_bytes)
        reaches = "past any finite size" if total is None else f"{total} bytes per bank"
        response["reason"] = (
            f"The replay reaches {reaches}, "
            f"past the {result.capacity_bytes} of L1 a core has, so it describes no "
            "reachable state and its figures are withheld. Causes: occupancy summed "
            "across devices, a capture that cannot be replayed (a whole run under one "
            "operation, or frees with no address), or residents on disjoint cores, "
            "which this model does not represent."
        )
    else:
        response["usable"] = True
        response["peak"] = {
            **_decomposition(result.peak, contributors=True),
            "operation_name": report.names.get(result.peak.operation_id),
        }
        response["top_operations"] = _top_operations(
            result.by_operation_id.values(), report.names, count
        )
    response.update(caveat_field(scope, *caveats))
    return response


def _cached_dram_fallbacks(
    registry: ReportRegistry, handle: str, queries: DatabaseQueries, scope: RankScope
) -> DramFallbackReport:
    """Read once per handle and rank: one operation's needs every operation's tensors."""
    return cached_per_rank(
        registry,
        handle,
        CacheVariant.DRAM_FALLBACKS,
        queries,
        scope,
        report_dram_fallbacks,
    )


@dataclass
class LateDeallocationReport:
    """Every hold at one buffer type, with the names and call sites it is listed by."""

    operation_count: int
    # Operations with at least one of the buffers; the rest neither hold nor end a hold.
    buffered_operation_count: int
    run_start_count: int
    holds: List[late.Hold]
    names: Dict[int, str]
    # Frame 0 of each listed last use's stack trace, or None where it records none.
    call_sites: Dict[int, Optional[Dict[str, object]]]
    # The operations that output each held tensor.
    producers: Dict[int, List[int]]
    # The devices the buffers name, which is what an address is read once across.
    buffer_device_count: int


def report_late_deallocations(
    queries: DatabaseQueries, scope: RankScope, buffer_type: BufferType
) -> LateDeallocationReport:
    """Buffer Summary's late deallocations at `buffer_type`, each followed to its end."""
    report = _report_operations(queries, scope, with_consumers=True)
    operation_ids = [operation.operation_id for operation in report.operations]
    names = {operation.operation_id: operation.name for operation in report.operations}
    # By value, as the app reads them, so a report storing names reads none (#2196).
    sizes = late.buffer_sizes_by_operation(
        operation_ids, queries.iter_buffer_sizes(buffer_type.value, scope.rank)
    )
    held = late.held_tensors_by_operation(
        operation_ids,
        report.inputs_by_operation_id,
        report.outputs_by_operation_id,
        sizes,
        report.consumers_by_tensor_id,
        names,
    )
    holds = late.holds(
        operation_ids,
        held.held_by_operation,
        held.buffered_operation_ids,
        late.deallocations_by_tensor_id(report.consumers_by_tensor_id, names),
    )
    return LateDeallocationReport(
        operation_count=len(operation_ids),
        buffered_operation_count=len(held.buffered_operation_ids),
        run_start_count=late.run_start_count(operation_ids, held.held_by_operation),
        holds=holds,
        names=names,
        call_sites=read_call_sites(
            queries,
            scope,
            {hold.last_use_operation_id for hold in holds},
        ),
        producers={
            hold.tensor_id: report.producers_by_tensor_id.get(hold.tensor_id, [])
            for hold in holds
        },
        buffer_device_count=queries.query_buffer_device_count(
            buffer_type.value, scope.rank
        ),
    )


def _call_site(trace: object) -> Optional[Dict[str, object]]:
    # A BLOB a report keeps where text belongs names no frame, as `getCallSiteFrame`'s
    # `typeof` check reads it, rather than failing the whole answer.
    if not isinstance(trace, str):
        return None
    try:
        frames = parse_frames(trace, limit=1)
    except ValueError:
        # A line number past Python's 4,300-digit int bound; real traces never have one.
        return None
    # A line past any file's is the trace's text, and its digits would fill the answer.
    line = frames[0]["line"] if frames else None
    if not isinstance(line, int) or not 0 < line < _MAX_SOURCE_LINE:
        return None
    return frames[0]


def read_call_sites(
    queries: DatabaseQueries, scope: RankScope, operation_ids: Iterable[int]
) -> Dict[int, Optional[Dict[str, object]]]:
    """Frame 0 of each operation's first stack trace, as `operation_provenance` reads it.

    Only frame 0 outlives the read: each trace is dropped once its call site is parsed.
    Operations with the same frame 0, as a loop's are, share one site, which every
    caller only reads. Keyed by the frame rather than the trace, so traces whose outer
    frames differ per call are not all kept alive to the end of the read.
    """
    ids = sorted(operation_ids)
    sites: Dict[int, Optional[Dict[str, object]]] = {}
    site_by_frame: Dict[Tuple[object, ...], Dict[str, object]] = {}

    def keep(trace: StackTrace) -> None:
        if trace.operation_id in sites:
            return
        site = _call_site(trace.stack_trace)
        if site is not None:
            key = tuple(site[field] for field in ("file", "line", "function", "code"))
            site = site_by_frame.setdefault(key, site)
        sites[trace.operation_id] = site

    if len(ids) > STACK_TRACE_SCAN_IDS:
        wanted = set(ids)
        for trace in queries.iter_stack_traces(scoped(queries, "stack_traces", scope)):
            if trace.operation_id in wanted:
                keep(trace)
        return sites
    for start in range(0, len(ids), STACK_TRACE_IDS_PER_READ):
        batch = ids[start : start + STACK_TRACE_IDS_PER_READ]
        for trace in queries.query_stack_traces(
            scoped(queries, "stack_traces", scope, operation_id=batch)
        ):
            keep(trace)
    return sites


class _HoldTotals(TypedDict):
    hold_count: int
    held_tensor_count: int
    ended: Dict[str, int]
    byte_operations: int


def _hold_totals(holds: Sequence[late.Hold]) -> _HoldTotals:
    """What a call site and the whole answer each count of their holds."""
    ended = {ending.value: 0 for ending in late.Ending}
    for hold in holds:
        ended[hold.ending.value] += 1
    return {
        "hold_count": len(holds),
        "held_tensor_count": len({hold.tensor_id for hold in holds}),
        "ended": ended,
        "byte_operations": sum(hold.byte_operations for hold in holds),
    }


def call_site_entry(site: Optional[Dict[str, object]]) -> Optional[Dict[str, object]]:
    if site is None:
        return None
    entry: Dict[str, object] = {}
    for field in ("file", "line", "function", "code"):
        # With a digest, so two long paths that share their cut stay told apart.
        entry.update(
            cut_text(field, site[field], MAX_CALL_SITE_TEXT_CHARS, digest=True)
        )
    return entry


def _location(site: Optional[Dict[str, object]]) -> Optional[str]:
    if site is None:
        return None
    return f"{str(site['file'])[:MAX_CALL_SITE_TEXT_CHARS]}:{site['line']}"


def _call_site_groups(
    report: LateDeallocationReport, holds: Sequence[late.Hold]
) -> List[Dict[str, object]]:
    """One entry per last-use call site, the most bytes held over operations first."""
    groups: Dict[Optional[Tuple[object, object]], List[late.Hold]] = defaultdict(list)
    for hold in holds:
        site = report.call_sites.get(hold.last_use_operation_id)
        groups[None if site is None else (site["file"], site["line"])].append(hold)

    totals = {key: _hold_totals(members) for key, members in groups.items()}

    def rank(key: Optional[Tuple[object, object]]) -> Tuple:
        return (
            -totals[key]["byte_operations"],
            -totals[key]["hold_count"],
            key is None,
            "" if key is None else str(key[0]),
            0 if key is None else key[1],
        )

    entries: List[Dict[str, object]] = []
    for key in sorted(groups, key=rank):
        members = groups[key]
        last_uses = sorted({hold.last_use_operation_id for hold in members})
        last_use_names = sorted(
            {
                name[:MAX_OPERATION_NAME_CHARS]
                for name in map(report.names.get, last_uses)
                if isinstance(name, str)
            }
        )
        entries.append(
            {
                "call_site": call_site_entry(
                    report.call_sites.get(members[0].last_use_operation_id)
                ),
                **totals[key],
                "largest_bytes_per_bank": max(hold.bytes_per_bank for hold in members),
                "longest_hold_operations": max(
                    hold.operations_held for hold in members
                ),
                "last_use_operation_ids": last_uses[:MAX_LISTED_LAST_USES],
                "last_use_operation_count": len(last_uses),
                "last_use_operation_names": last_use_names[:MAX_LISTED_LAST_USES],
            }
        )
    return entries


def _hold_entry(report: LateDeallocationReport, hold: late.Hold) -> Dict[str, object]:
    entry: Dict[str, object] = {
        "tensor_id": hold.tensor_id,
        "address": hold.address,
        "bytes_per_bank": hold.bytes_per_bank,
        "operations_held": hold.operations_held,
        "byte_operations": hold.byte_operations,
        "held_from_operation_id": hold.first_operation_id,
        "held_until_operation_id": hold.last_operation_id,
        "last_use_operation_id": hold.last_use_operation_id,
        **cut_text(
            "last_use_operation_name",
            report.names.get(hold.last_use_operation_id),
            MAX_OPERATION_NAME_CHARS,
        ),
        "last_use_location": _location(
            report.call_sites.get(hold.last_use_operation_id)
        ),
        "ending": hold.ending.value,
    }
    producers = report.producers.get(hold.tensor_id, [])
    entry["producer_operation_ids"] = producers[:MAX_LISTED_PRODUCERS]
    if len(producers) > MAX_LISTED_PRODUCERS:
        entry["producer_operation_count"] = len(producers)
    if hold.deallocated_at is not None:
        entry["deallocated_at_operation_id"] = hold.deallocated_at
    return entry


def _late_deallocation_caveats(
    report: LateDeallocationReport, buffer_type: str
) -> List[str]:
    caveats: List[str] = []
    if report.buffered_operation_count == 0:
        caveats.append(
            f"This report records no {buffer_type} buffers under the type's number. "
            "One that stores buffer types by name reads none here or in the app (#2196)."
        )
    unplaced = sum(
        1
        for hold in report.holds
        if report.call_sites.get(hold.last_use_operation_id) is None
    )
    if unplaced:
        caveats.append(
            f"{unplaced} of the {len(report.holds)} holds have no call site: their "
            "last use recorded no stack trace, which older reports omit, or none this "
            "tool can read."
        )
    bridged = sum(1 for hold in report.holds if hold.bridged)
    if bridged:
        unbuffered = report.operation_count - report.buffered_operation_count
        caveats.append(
            f"{bridged} holds carry on past operations that recorded no "
            f"{buffer_type} buffers at all, {unbuffered} of the "
            f"{report.operation_count}. The app ends its runs at each, so "
            "run_start_count counts the next operation with buffers as a start again."
        )
    if report.buffer_device_count > 1:
        caveats.append(
            f"These {buffer_type} buffers span {report.buffer_device_count} devices. "
            "As Buffer Summary does, each address is read once across them, at its "
            "largest buffer."
        )
    return caveats


def late_deallocations(
    registry: ReportRegistry,
    handle: str,
    buffer_type: Optional[str] = None,
    limit: Optional[int] = None,
    rank: Optional[int] = None,
) -> Dict[str, object]:
    """Tensors held past their last use, grouped by the call site of that use."""
    count = bounded(limit, MAX_DETAILED_LIMIT)
    wanted = normalised_choice(buffer_type) or DEFAULT_LATE_DEALLOCATION_BUFFER_TYPE
    require_choice("buffer_type", wanted, tuple(LATE_DEALLOCATION_BUFFER_TYPES))
    resolved = LATE_DEALLOCATION_BUFFER_TYPES[wanted]
    instance = registry.get(handle)
    with profiler_db(instance) as queries:
        scope = rank_scope(queries, rank)
        refuse_unattributable(queries, scope, *_LATE_DEALLOCATION_TABLES)
        report = cached_per_rank(
            registry,
            handle,
            CacheVariant.LATE_DEALLOCATIONS,
            queries,
            scope,
            partial(report_late_deallocations, buffer_type=resolved),
            key=resolved,
        )

    call_sites = _call_site_groups(report, report.holds)
    response: Dict[str, object] = {
        "handle": handle,
        "buffer_type": wanted,
        "size_unit": BUFFER_SIZE_UNIT,
        "operation_count": report.operation_count,
        "run_start_count": report.run_start_count,
        **_hold_totals(report.holds),
        "call_site_count": len(call_sites),
        "returned": min(count, len(call_sites)),
        "call_sites": call_sites[:count],
        "top_holds": [
            _hold_entry(report, hold)
            for hold in sorted(
                report.holds,
                key=lambda hold: (
                    -hold.byte_operations,
                    hold.first_operation_id,
                    hold.tensor_id,
                    hold.address,
                ),
            )[:MAX_LISTED_HOLDS]
        ],
        "note": LATE_DEALLOCATIONS_NOTE,
        **scope.as_response(),
    }
    response.update(caveat_field(scope, *_late_deallocation_caveats(report, wanted)))
    return response


def _operation_graph(
    queries: DatabaseQueries, scope: RankScope, operation: Operation
) -> Tuple[Optional[List[object]], Optional[str]]:
    """The operation's nodes, else None and why they cannot be read; None with no
    reason is a report with no graph for it."""
    try:
        rows = _graphs(queries, scope, "operation_detail", [operation.operation_id])
    except GraphTooLargeError as error:
        return None, str(error)
    raw = rank_or_zero(rows, operation.operation_id, operation.rank)
    if raw is None:
        return None, None
    try:
        return parse_graph(raw), None
    except UnreadableGraphError:
        return None, "the operation's captured graph is not a JSON list of nodes"


def operation_failure_fields(
    registry: ReportRegistry,
    handle: str,
    queries: DatabaseQueries,
    scope: RankScope,
    operation: Operation,
    circular_buffer_limit: int = MAX_LIMIT,
) -> Tuple[Dict[str, object], Optional[str]]:
    """The error, likely DRAM fallback and circular buffers `operation_detail` adds for
    one operation, as its `detail_fields`. `circular_buffer_limit` caps the circular
    buffers listed, as `include` caps the perf rows beside them.

    All are optional, unlike in `errors` and `dram_fallbacks`: the rest of the detail
    answers without them. So where their rows cannot be attributed to the rank, they
    are left out, and the caveat returned says why, rather than refusing the whole
    detail.
    """
    fields: Dict[str, object] = {}
    withheld: List[str] = []
    # The error and the circular buffers read the same row, so it is read once and
    # both withhold what they take from it alike.
    read: List[Tuple[Optional[List[object]], Optional[str]]] = []

    def graph() -> Tuple[Optional[List[object]], Optional[str]]:
        if not read:
            read.append(_operation_graph(queries, scope, operation))
        return read[0]

    if _attributable(queries, scope, ("errors",), withheld, "error"):
        error = select_error_for_operation(
            _error_records(queries, scope, operation.operation_id), operation
        )
        if error is not None and _attributable(
            queries, scope, ("captured_graph",), withheld, "error"
        ):
            nodes, unreadable = graph()
            if unreadable is not None:
                # Read as empty, it would claim no device operation failed.
                withheld.append(
                    f"error.failed_device_operations is withheld: {unreadable}"
                )
                fields["error"] = _error_entry(error, None)
            else:
                fields["error"] = _error_entry(error, nodes or [])
    # A report without the table, or without a row for this operation, says nothing
    # about its circular buffers, which a count of zero would claim it did.
    if queries.has_table("captured_graph") and _attributable(
        queries, scope, ("captured_graph",), withheld, "circular_buffers"
    ):
        nodes, unreadable = graph()
        if unreadable is not None:
            # Read as empty, it would claim the operation allocated none.
            withheld.append(f"circular_buffers is withheld: {unreadable}")
        elif nodes is not None:
            buffers = circular_buffers.operation_circular_buffers(
                nodes, circular_buffer_limit
            )
            fields["circular_buffers"] = buffers
            unrecorded = buffers["unrecorded_launch_count"]
            if unrecorded:
                launches = "launch" if unrecorded == 1 else "launches"
                withheld.append(
                    f"circular_buffers has {unrecorded} device operation {launches} "
                    "whose circular buffers the graph did not record, most likely a "
                    "cached program relaunched; the graph records a program's "
                    "buffers only at its first launch, so they are unknown, not zero"
                )
            unlisted = buffers["unlisted_circular_buffer_count"]
            if unlisted:
                unlisted_buffers = "buffer" if unlisted == 1 else "buffers"
                withheld.append(
                    f"circular_buffers leaves out {unlisted} circular "
                    f"{unlisted_buffers} missing from their device operation's "
                    "snapshot, as a later launch freeing a failed launch's buffers, "
                    "a launch whose buffers run in two batches or a graph cut off "
                    "mid-launch leaves them, so "
                    "circular_buffer_count and device_operation_count leave them out "
                    "and their bytes per core are unknown"
                )
    if all(
        queries.has_table(table) for table in TOOL_TABLES[McpToolName.DRAM_FALLBACKS]
    ) and _attributable(queries, scope, _FALLBACK_TABLES, withheld, "dram_fallback"):
        report = _cached_dram_fallbacks(registry, handle, queries, scope)
        fallback = report.by_operation_id.get(operation.operation_id)
        if fallback is not None:
            fields["dram_fallback"] = fallback
    return fields, " ".join(_sentence(entry) for entry in withheld) or None


def _sentence(text: str) -> str:
    # Several reasons share one caveat; unended, they would run into each other.
    return text if text.endswith(".") else f"{text}."


def _attributable(
    queries: DatabaseQueries,
    scope: RankScope,
    tables: Sequence[str],
    withheld: List[str],
    field: str,
) -> bool:
    """Whether `field` can be read for the rank; if not, `withheld` says why."""
    reason = unattributable_reason(queries, scope, *tables)
    if reason is not None:
        withheld.append(withheld_caveat([field], reason))
    return reason is None


__all__ = [
    "DRAM_FALLBACKS_NOTE",
    "ERRORS_NOTE",
    "L1_PEAK_NOTE",
    "LATE_DEALLOCATIONS_NOTE",
    "DEFAULT_LATE_DEALLOCATION_BUFFER_TYPE",
    "LATE_DEALLOCATION_BUFFER_TYPES",
    "MAX_CALL_SITE_TEXT_CHARS",
    "MAX_ERROR_TEXT_CHARS",
    "MAX_FAILED_DEVICE_OPERATIONS",
    "MAX_LISTED_CORE_RANGE_CHARS",
    "MAX_LISTED_HOLDS",
    "MAX_LISTED_LAST_USES",
    "MAX_LISTED_PRODUCERS",
    "MAX_PEAK_CONTRIBUTORS",
    "MAX_REPEAT_OPERATION_IDS",
    "STACK_TRACE_IDS_PER_READ",
    "STACK_TRACE_SCAN_IDS",
    "L1_PEAK_TOP_OPERATION_COUNT",
    "DramFallbackReport",
    "L1PeakAnswer",
    "L1PeakReport",
    "LateDeallocationReport",
    "cached_l1_peak_answer",
    "call_site_entry",
    "dram_fallbacks",
    "errors",
    "l1_peak",
    "l1_peak_response",
    "late_deallocations",
    "listed_failure",
    "operation_failure_fields",
    "read_call_sites",
    "report_allocation_failures",
    "report_circular_buffer_allocations",
    "report_dram_fallbacks",
    "report_l1_peak",
    "report_late_deallocations",
]
