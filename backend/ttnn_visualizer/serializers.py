# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import dataclasses
from collections import defaultdict
from typing import DefaultDict, Dict, Iterable, List, Mapping, Optional, Tuple, TypeVar

import orjson
from ttnn_visualizer.models import (
    BufferType,
    ErrorRecord,
    Operation,
    TensorComparisonRecord,
)
from ttnn_visualizer.operation_summaries import EMPTY_GRAPH_SUMMARY, GraphSummary

_EMPTY_DEVICE_OPERATIONS = orjson.Fragment(b"[]")

_Row = TypeVar("_Row")


def rank_or_zero(
    rows_by_key: Mapping[Tuple[int, int], _Row], row_id: int, rank: int
) -> Optional[_Row]:
    """The row at `(row_id, rank)`, else at `(row_id, 0)`.

    Rank 0 stands for every rank in a table written before it had a `rank` column.
    """
    row = rows_by_key.get((row_id, rank))
    return row if row is not None else rows_by_key.get((row_id, 0))


def _captured_graph_fragment(captured_graph):
    """Wrap a raw captured_graph JSON string so orjson splices it in as-is."""
    if isinstance(captured_graph, orjson.Fragment):
        return captured_graph
    if not captured_graph:
        return _EMPTY_DEVICE_OPERATIONS
    return orjson.Fragment(captured_graph)


def _for_operation(values_by_key, operation, default=None):
    """The value at the operation's `(operation_id, rank)`, else at rank 0.

    Unlike `rank_or_zero`, a key present at the operation's rank wins even when its
    value is `None`: a trace recorded as NULL at that rank is no trace, not a reason
    to read rank 0's.
    """
    key = (operation.operation_id, operation.rank)
    if key in values_by_key:
        return values_by_key[key]
    return values_by_key.get((operation.operation_id, 0), default)


def _stack_trace_for_operation(stack_traces_by_key, operation):
    return _for_operation(stack_traces_by_key, operation)


def _stack_trace_source_file_id_for_operation(
    stack_trace_source_file_ids_by_key, operation
):
    return _for_operation(stack_trace_source_file_ids_by_key, operation)


def error_key(operation: Operation) -> Tuple[int, int, str]:
    """What `select_errors_by_operation` keys an operation's error by."""
    return (operation.operation_id, operation.rank, operation.name)


def select_errors_by_operation(
    error_records: Iterable[ErrorRecord], operations: Iterable[Operation]
) -> Dict[Tuple[int, int, str], ErrorRecord]:
    """The error each operation shows, keyed by (operation_id, rank, name).

    The id alone is not enough: the report importer writes errors it cannot place
    on an operation at a per-file base id, which can coincide with an unrelated
    operation, so the error's operation name must match too (#2082). The name is
    part of the key because operations can share an id and rank when a capture
    runs into the next file's id range; an orphan whose name happens to match one
    of those operations still attaches to it. Rank 0 is the fallback for reports
    whose errors table predates the rank column.
    """
    errors_by_key: DefaultDict[Tuple[int, int], List[ErrorRecord]] = defaultdict(list)
    for error in error_records:
        errors_by_key[(error.operation_id, error.rank)].append(error)

    selected: Dict[Tuple[int, int, str], ErrorRecord] = {}
    for operation in operations:
        candidates = errors_by_key.get((operation.operation_id, operation.rank), []) + (
            errors_by_key.get((operation.operation_id, 0), [])
            if operation.rank != 0
            else []
        )
        match = next(
            (e for e in candidates if e.operation_name == operation.name), None
        )
        if match is not None:
            selected[error_key(operation)] = match
    return selected


def select_error_for_operation(
    error_records: Iterable[ErrorRecord], operation: Operation
) -> Optional[ErrorRecord]:
    return select_errors_by_operation(error_records, [operation]).get(
        error_key(operation)
    )


def serialize_error_records(
    error_records: List[ErrorRecord], operations: Iterable[Operation]
) -> List[dict]:
    """Flat error records, each flagged with whether an operation shows it.

    An unattached record is shown by no operation, so the client surfaces it at
    report level instead.
    """
    attached_ids = {
        id(error)
        for error in select_errors_by_operation(error_records, operations).values()
    }
    return [
        {**dataclasses.asdict(error), "attached": id(error) in attached_ids}
        for error in error_records
    ]


def _device_ops_for_operation(device_ops_by_key, operation):
    return _for_operation(device_ops_by_key, operation, _EMPTY_DEVICE_OPERATIONS)


def serialize_operations(
    inputs,
    operation_arguments,
    operations,
    outputs,
    stack_traces,
    tensors,
    devices,
    producers_consumers,
    device_operations,
    error_records,
):
    tensors_dict = {(t.tensor_id, t.rank): t for t in tensors}
    device_operations_dict = {
        (do.operation_id, do.rank): _captured_graph_fragment(do.captured_graph)
        for do in device_operations
        if hasattr(do, "operation_id")
    }

    stack_traces_dict = {
        (st.operation_id, st.rank): st.stack_trace for st in stack_traces
    }
    stack_trace_source_file_ids_dict = {
        (st.operation_id, st.rank): st.source_file_id for st in stack_traces
    }

    errors_by_operation = select_errors_by_operation(error_records, operations)

    arguments_dict = _operation_arguments_by_id(operation_arguments)

    inputs_dict, outputs_dict = serialize_inputs_outputs(
        inputs, outputs, producers_consumers, tensors_dict
    )

    results = []
    for operation in operations:
        record = _operation_record(
            operation, arguments_dict, inputs_dict, outputs_dict, errors_by_operation
        )
        results.append(
            {
                **record["operation"],
                "stack_trace": _stack_trace_for_operation(stack_traces_dict, operation),
                "stack_trace_source_file_id": _stack_trace_source_file_id_for_operation(
                    stack_trace_source_file_ids_dict, operation
                ),
                "device_operations": _device_ops_for_operation(
                    device_operations_dict, operation
                ),
                **record["details"],
            }
        )
    return results


def _operation_arguments_by_id(operation_arguments) -> DefaultDict[int, list]:
    arguments_dict: DefaultDict[int, list] = defaultdict(list)
    for argument in operation_arguments:
        arguments_dict[argument.operation_id].append(argument)
    return arguments_dict


def _operation_record(
    operation, arguments_dict, inputs_dict, outputs_dict, errors_by_operation
) -> Dict[str, Dict[str, object]]:
    """What `GET /operations` and `GET /operation-records` both send of an operation,
    split around where the full list puts its trace and graph so its key order holds:
    `operation` (its columns, with `id`) before them and `details` (arguments, tensors
    and error) after."""
    operation_data = operation.to_dict()
    operation_data.pop("operation_id", None)
    operation_data["id"] = operation.operation_id

    error = errors_by_operation.get(error_key(operation))

    return {
        "operation": operation_data,
        "details": {
            "arguments": [a.to_dict() for a in arguments_dict[operation.operation_id]],
            "inputs": inputs_dict[operation.operation_id],
            "outputs": outputs_dict[operation.operation_id],
            "error": error.to_nested_dict() if error else None,
        },
    }


TraceSummary = Tuple[Optional[Dict[str, object]], Optional[int]]

_EMPTY_TRACE_SUMMARY: TraceSummary = (None, None)


class UnreadableOperationGraphError(ValueError):
    """An operation's captured graph is not JSON, or too large to read."""

    def __init__(self, operation_id: int):
        super().__init__(
            f"Operation {operation_id}'s captured graph is not valid JSON, or is too "
            "large to read."
        )
        self.operation_id = operation_id


def serialize_operation_summaries(
    operations: Iterable[Operation],
    graph_summaries_by_key: Mapping[Tuple[int, int], Optional[GraphSummary]],
    trace_summaries_by_key: Mapping[Tuple[int, int], TraceSummary],
    error_records: Iterable[ErrorRecord],
) -> Dict[str, object]:
    """`GET /api/operation-summaries`: per operation, the fields the app shell needs. #2460

    Each operation's graph and trace are chosen as `serialize_operations` chooses them,
    at its rank and else at rank 0, so a multi-host report summarises the graph and
    trace the full list sends. A graph summary of `None` is a graph `summarise_graph`
    could not read, raised as `UnreadableOperationGraphError`.

    The envelope is #1574's paginated one, so paging can follow without a new shape;
    every operation is one page for now.
    """
    operations = list(operations)
    errors_by_operation = select_errors_by_operation(error_records, operations)

    results = []
    for operation in operations:
        graph = _for_operation(graph_summaries_by_key, operation, EMPTY_GRAPH_SUMMARY)
        if graph is None:
            raise UnreadableOperationGraphError(operation.operation_id)
        site, source_file_id = _for_operation(
            trace_summaries_by_key, operation, _EMPTY_TRACE_SUMMARY
        )
        results.append(
            {
                "id": operation.operation_id,
                "name": operation.name,
                "rank": operation.rank,
                "call_site": site,
                "stack_trace_source_file_id": source_file_id,
                **graph,
                "has_error": error_key(operation) in errors_by_operation,
            }
        )
    return {
        "operations": results,
        "next_cursor": None,
        "has_more": False,
        "total_count": len(results),
    }


def serialize_operation_records(
    inputs,
    operation_arguments,
    operations: Iterable[Operation],
    outputs,
    tensors,
    producers_consumers,
    trace_summaries_by_key: Mapping[Tuple[int, int], TraceSummary],
    error_records: Iterable[ErrorRecord],
) -> Dict[str, object]:
    """`GET /api/operation-records`: `GET /operations` without the captured graph and
    stack trace text. #2460

    Each operation is the full list's item with `device_operations` and `stack_trace`
    dropped and the summaries' `call_site` added, chosen at its rank and else at rank 0
    as the full list chooses its trace. The envelope is #1574's paginated one, sent as a
    single page, as `serialize_operation_summaries` sends it.
    """
    operations = list(operations)
    tensors_dict = {(t.tensor_id, t.rank): t for t in tensors}
    errors_by_operation = select_errors_by_operation(error_records, operations)
    arguments_dict = _operation_arguments_by_id(operation_arguments)
    inputs_dict, outputs_dict = serialize_inputs_outputs(
        inputs, outputs, producers_consumers, tensors_dict
    )

    results = []
    for operation in operations:
        record = _operation_record(
            operation, arguments_dict, inputs_dict, outputs_dict, errors_by_operation
        )
        site, source_file_id = _for_operation(
            trace_summaries_by_key, operation, _EMPTY_TRACE_SUMMARY
        )
        results.append(
            {
                **record["operation"],
                "call_site": site,
                "stack_trace_source_file_id": source_file_id,
                **record["details"],
            }
        )
    return {
        "operations": results,
        "next_cursor": None,
        "has_more": False,
        "total_count": len(results),
    }


def serialize_inputs_outputs(
    inputs,
    outputs,
    producers_consumers,
    tensors_dict,
    comparisons=None,
):
    producers_consumers_dict = {
        (pc.tensor_id, pc.rank): pc for pc in producers_consumers
    }

    def attach_tensor_data(values):
        values_dict = defaultdict(list)
        for value in values:
            tensor = rank_or_zero(tensors_dict, value.tensor_id, value.rank)
            if tensor is None:
                continue
            tensor_dict = tensor.to_dict()
            pc = rank_or_zero(producers_consumers_dict, value.tensor_id, value.rank)
            value_dict = dataclasses.asdict(value)
            value_dict.pop("tensor_id", None)
            value_dict.update(
                {
                    "id": tensor_dict.pop("tensor_id"),
                    "consumers": pc.consumers if pc else [],
                    "producers": pc.producers if pc else [],
                }
            )
            if comparisons:
                comparison = comparisons.get(value.tensor_id)
                value_dict.update({"comparison": comparison})

            values_dict[value.operation_id].append({**value_dict, **tensor_dict})
        return values_dict

    inputs_dict = attach_tensor_data(inputs)
    outputs_dict = attach_tensor_data(outputs)
    return inputs_dict, outputs_dict


def serialize_buffer_pages(buffer_pages):
    # Collect device-specific data if needed

    # Serialize each buffer page to a dictionary using dataclasses.asdict
    buffer_pages_list = [page.to_dict() for page in buffer_pages]

    # Optionally, modify or adjust the serialized data as needed
    for page_data in buffer_pages_list:
        # Set a custom id field if needed
        page_data["id"] = f"{page_data['operation_id']}_{page_data['page_index']}"

        # If the buffer_type is handled by an enum, adjust it similarly to your BufferPage model
        if "buffer_type" in page_data and isinstance(
            page_data["buffer_type"], BufferType
        ):
            page_data["buffer_type"] = page_data["buffer_type"].value

    return buffer_pages_list


def serialize_buffer_chunks(buffer_chunks):
    """
    Serialize ``BufferChunk`` rows for the ``/api/buffer-pages`` response.

    The synthetic ``id`` encodes the full GROUP BY tuple — ``operation_id``,
    ``device_id``, ``address``, ``bank_id``, ``core_x``, ``core_y``,
    ``buffer_type``, ``rank`` — so rows from multi-device / mixed-rank /
    mixed-type responses cannot collide on the same id. ``BufferChunk.to_dict``
    already unwraps the ``buffer_type`` enum to its int value, so the f-string
    embeds the same scalar the client sees.
    """
    result = [chunk.to_dict() for chunk in buffer_chunks]
    for chunk in result:
        chunk["id"] = (
            f"{chunk['operation_id']}_{chunk['device_id']}_{chunk['address']}_"
            f"{chunk['bank_id']}_{chunk['core_x']}_{chunk['core_y']}_"
            f"{chunk['buffer_type']}_{chunk['rank']}"
        )
    return result


def comparisons_by_tensor_id(
    local_comparisons: List[TensorComparisonRecord],
    global_comparisons: List[TensorComparisonRecord],
) -> DefaultDict[int, dict[str, TensorComparisonRecord]]:
    comparisons: DefaultDict[int, dict[str, TensorComparisonRecord]] = defaultdict(dict)
    for local_comparison in local_comparisons:
        comparisons[local_comparison.tensor_id].update({"local": local_comparison})
    for global_comparison in global_comparisons:
        comparisons[global_comparison.tensor_id].update({"global": global_comparison})
    return comparisons


def serialize_operation(
    buffers,
    inputs,
    operation,
    operation_arguments,
    outputs,
    stack_trace,
    tensors,
    global_tensor_comparisons,
    local_tensor_comparisons,
    devices,
    producers_consumers,
    device_operations,
    error_record=None,
):
    tensors_dict = {(t.tensor_id, t.rank): t for t in tensors}
    comparisons = comparisons_by_tensor_id(
        local_tensor_comparisons, global_tensor_comparisons
    )

    inputs_dict, outputs_dict = serialize_inputs_outputs(
        inputs,
        outputs,
        producers_consumers,
        tensors_dict,
        comparisons,
    )

    buffer_list = [buffer.to_dict() for buffer in buffers]

    l1_sizes = [d.worker_l1_size for d in devices]
    arguments_data = [argument.to_dict() for argument in operation_arguments]
    operation_data = operation.to_dict()
    operation_data["id"] = operation.operation_id

    inputs_data = inputs_dict.get(operation.operation_id)
    outputs_data = outputs_dict.get(operation.operation_id)

    id = operation_data.pop("operation_id", None)

    # The operation's rank's row, else any rank's. Of repeated rows, the last, as
    # `serialize_operations` and the operation summaries keep, so an expanded operation
    # draws the graph its badge counts. #2460
    same_rank_row = None
    any_rank_row = None
    for do in device_operations:
        if do.operation_id == operation.operation_id:
            any_rank_row = do
            if do.rank == operation.rank:
                same_rank_row = do
    chosen_row = same_rank_row if same_rank_row is not None else any_rank_row
    device_operations_data = (
        _captured_graph_fragment(chosen_row.captured_graph)
        if chosen_row is not None
        else _EMPTY_DEVICE_OPERATIONS
    )

    # Convert error record to nested dict if it exists (excludes operation_id and operation_name)
    error_data = error_record.to_nested_dict() if error_record else None

    return {
        **operation_data,
        "id": id,
        "l1_sizes": l1_sizes,
        "device_operations": device_operations_data,
        "stack_trace": stack_trace.stack_trace if stack_trace else None,
        "stack_trace_source_file_id": (
            stack_trace.source_file_id
            if stack_trace and stack_trace.source_file_id is not None
            else None
        ),
        "buffers": buffer_list,
        "arguments": arguments_data,
        "inputs": inputs_data or [],
        "outputs": outputs_data or [],
        "error": error_data,
    }


def serialize_operation_buffers(operation: Operation, operation_buffers):
    buffer_data = []
    for b in operation_buffers:
        buffer_dict = {
            "device_id": b.device_id,
            "address": b.address,
            "buffer_type": (
                b.buffer_type.value
                if hasattr(b.buffer_type, "value")
                else b.buffer_type
            ),
            "buffer_layout": b.buffer_layout,
            "size": b.max_size_per_bank,
            "rank": b.rank,
        }
        buffer_data.append(buffer_dict)

    return {
        "id": operation.operation_id,
        "name": operation.name,
        "buffers": buffer_data,
    }


def serialize_devices(devices):
    return [d.to_dict() for d in devices]


def serialize_operations_buffers(operations, buffers):
    # Pre-serialize all buffers once using optimized method with defaultdict
    serialized_buffers = defaultdict(list)
    for b in buffers:
        buffer_dict = {
            "device_id": b.device_id,
            "address": b.address,
            "buffer_type": (
                b.buffer_type.value
                if hasattr(b.buffer_type, "value")
                else b.buffer_type
            ),
            "buffer_layout": b.buffer_layout,
            "size": b.max_size_per_bank,
            "rank": b.rank,
        }
        serialized_buffers[b.operation_id].append(buffer_dict)

    results = []
    for operation in operations:
        operation_buffers = serialized_buffers[operation.operation_id]
        results.append(
            {
                "id": operation.operation_id,
                "name": operation.name,
                "buffers": operation_buffers,
            }
        )

    return results


def serialize_buffer(buffer):
    return {
        "buffer_type": buffer.buffer_type,
        "device_id": buffer.device_id,
        "size": buffer.max_size_per_bank,
        "address": buffer.address,
        "rank": buffer.rank,
    }


def serialize_tensors(
    tensors, producers_consumers, local_comparisons, global_comparisons
):
    producers_consumers_dict = {
        (pc.tensor_id, pc.rank): pc for pc in producers_consumers
    }
    results = []
    comparisons = comparisons_by_tensor_id(local_comparisons, global_comparisons)
    for tensor in tensors:
        tensor_data = tensor.to_dict()
        tensor_id = tensor_data.pop("tensor_id")
        pc = rank_or_zero(producers_consumers_dict, tensor_id, tensor.rank)
        tensor_data.update(
            {
                "id": tensor_id,
                "comparison": comparisons.get(tensor_id),
                "consumers": pc.consumers if pc else [],
                "producers": pc.producers if pc else [],
            }
        )
        results.append(tensor_data)

    return results
