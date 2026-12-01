# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Chains of layout and memory moves that end where they started (#2174).

A tilize undone by an untilize, or an interleaved tensor sharded and unsharded again,
costs device time and leaves the tensor as it was. Finding one by hand means walking
`tensor_flow` a step at a time; this reads every move at once.

Pure code: the tool in `linking.py` reads the graph and the tensors, and this decides
which chains are round trips.
"""

from dataclasses import astuple, dataclass
from typing import (
    AbstractSet,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

# Operations that change only where or how a tensor is stored. Names are compared with
# their `ttnn.` or `ttnn::` prefix removed. `typecast` and `to_dtype` are left out: a
# change of dtype is often a deliberate precision choice rather than a layout one.
LAYOUT_MOVE_OPERATIONS = frozenset(
    {
        "to_layout",
        "tilize",
        "untilize",
        "tilize_with_val_padding",
        "untilize_with_unpadding",
        "to_memory_config",
        "interleaved_to_sharded",
        "sharded_to_interleaved",
        "reshard",
        "move",
    }
)

# Bounds the search through a fan of moves. Tilize, shard, reshard, unshard and
# untilize is five, the longest plausible chain that undoes itself.
MAX_ROUND_TRIP_MOVES = 6

_OPERATION_PREFIXES = ("ttnn.", "ttnn::")


def _bare_name(name: str) -> str:
    lowered = name.strip().lower()
    for prefix in _OPERATION_PREFIXES:
        if lowered.startswith(prefix):
            return lowered[len(prefix) :]
    return lowered


def is_layout_move(name: Optional[str]) -> bool:
    return name is not None and _bare_name(name) in LAYOUT_MOVE_OPERATIONS


def enum_suffix(value: Optional[str]) -> Optional[str]:
    """`Layout.TILE`, `Layout::TILE` and `TILE` alike read as `TILE`."""
    if not value:
        return None
    return value.rsplit("::", 1)[-1].rsplit(".", 1)[-1].strip().upper() or None


@dataclass(frozen=True)
class TensorState:
    """Where and how a tensor is stored. The shard spec is not part of it: the parser
    reads only the older `ShardSpec(...)` form, so a newer capture's would read as
    absent on both sides of a reshard.

    A field is None where the report gives none: a host tensor has no buffer type or
    memory layout, and an unparsed memory config gives no memory layout."""

    layout: Optional[str]
    buffer_type: Optional[str]
    memory_layout: Optional[str]

    def differs_from(self, other: "TensorState") -> bool:
        """Whether a field both states know reads differently. A field one of them
        lacks is no evidence of a move: the move may have left it as it was."""
        # Every field, so one added to the state is compared without a second list.
        return any(
            mine is not None and theirs is not None and mine != theirs
            for mine, theirs in zip(astuple(self), astuple(other))
        )

    def as_response(self) -> Dict[str, Optional[str]]:
        return {
            "layout": self.layout,
            "buffer_type": self.buffer_type,
            "memory_layout": self.memory_layout,
        }


def tensor_state(
    layout: Optional[str], buffer_type: Optional[str], memory_config: object
) -> TensorState:
    """A tensor's state from its raw layout, its buffer type by name, and its memory
    config as `parse_memory_config` leaves it."""
    memory_layout = (
        memory_config.get("memory_layout") if isinstance(memory_config, dict) else None
    )
    return TensorState(
        layout=enum_suffix(layout),
        buffer_type=enum_suffix(buffer_type),
        memory_layout=enum_suffix(memory_layout),
    )


# Where a tensor's buffers sit: a device, address and buffer type for each device that
# holds it, as a tensor spread over a mesh has one per device. Only a tensor with an
# address has one, since a host tensor has no buffer to share.
StorageLocation = FrozenSet[Tuple[Optional[int], int, Optional[str]]]


@dataclass(frozen=True)
class RoundTrip:
    # In the order they ran.
    operation_ids: List[int]
    # The tensor the first move read, then each move's output.
    tensor_ids: List[int]
    states: List[TensorState]


def move_operation_ids(
    names: Mapping[int, str],
    operation_ids: Iterable[int],
    inputs_by_operation: Mapping[int, Sequence[int]],
    outputs_by_operation: Mapping[int, Sequence[int]],
) -> List[int]:
    """The operations of `operation_ids` that move one tensor into a new one, in id
    order.

    A move that hands back the tensor it was given changed nothing, so it is no step.
    """
    moves = []
    for operation_id in sorted(set(operation_ids)):
        inputs = inputs_by_operation.get(operation_id, ())
        outputs = outputs_by_operation.get(operation_id, ())
        if (
            is_layout_move(names.get(operation_id))
            and len(inputs) == 1
            and len(outputs) == 1
            and inputs[0] != outputs[0]
        ):
            moves.append(operation_id)
    return moves


def identity_move_ids(
    names: Mapping[int, str],
    inputs_by_operation: Mapping[int, Sequence[int]],
    outputs_by_operation: Mapping[int, Sequence[int]],
) -> Set[int]:
    """The layout moves that hand back a tensor they were given, as `to_layout` does
    for a tensor already in the layout asked for. They changed nothing, so they are
    neither a move nor a write to that tensor."""
    return {
        operation_id
        for operation_id, output_ids in outputs_by_operation.items()
        if is_layout_move(names.get(operation_id))
        and any(
            tensor_id in inputs_by_operation.get(operation_id, ())
            for tensor_id in output_ids
        )
    }


def readers_of_moved_tensors(
    moves: Sequence[int],
    inputs_by_operation: Mapping[int, Sequence[int]],
    outputs_by_operation: Mapping[int, Sequence[int]],
) -> Dict[int, List[int]]:
    """Each move's output and the operations other than moves that read it.

    Only these can write that tensor in place under a new id, so only their outputs
    need reading to find out.
    """
    move_set = set(moves)
    moved = {outputs_by_operation[operation_id][0] for operation_id in moves}
    readers: Dict[int, List[int]] = {}
    for operation_id, input_ids in inputs_by_operation.items():
        if operation_id in move_set:
            continue
        for tensor_id in input_ids:
            if tensor_id in moved:
                readers.setdefault(tensor_id, []).append(operation_id)
    return readers


def in_place_writers(
    readers_by_tensor: Mapping[int, Sequence[int]],
    outputs_by_operation: Mapping[int, Sequence[int]],
    location_by_tensor: Mapping[int, StorageLocation],
    unlocated: AbstractSet[int] = frozenset(),
) -> Dict[int, List[int]]:
    """The readers of each tensor that write a new tensor into its buffer.

    An in-place operation such as `ttnn.multiply_` can record its result under a new
    id at the address of the tensor it read, so no operation lists that tensor as an
    output. A view that shares the buffer without writing it reads the same way and
    ends a chain too: that misses a round trip rather than inventing one.

    For the same reason, a tensor in `unlocated` -- on a device, but with no address
    the report gives -- counts every reader that writes a tensor other than it.
    """
    writers: Dict[int, List[int]] = {}
    for tensor_id, readers in readers_by_tensor.items():
        location = location_by_tensor.get(tensor_id)
        if location is None and tensor_id not in unlocated:
            continue
        for operation_id in readers:
            if any(
                output_id != tensor_id
                and (
                    location is None
                    or not location.isdisjoint(
                        location_by_tensor.get(output_id, frozenset())
                    )
                )
                for output_id in outputs_by_operation.get(operation_id, ())
            ):
                writers.setdefault(tensor_id, []).append(operation_id)
    return writers


def find_round_trips(
    moves: Sequence[int],
    inputs_by_operation: Mapping[int, Sequence[int]],
    outputs_by_operation: Mapping[int, Sequence[int]],
    state_by_tensor: Mapping[int, TensorState],
    in_place_writers_by_tensor: Optional[Mapping[int, Sequence[int]]] = None,
    identity_moves: AbstractSet[int] = frozenset(),
) -> List[RoundTrip]:
    """Every shortest chain of moves whose last output is stored as its first input was.

    Each move starts a search unless an earlier trip already holds it, so a long
    trip is not listed again from its second move. Within one search, a branch
    stops at the first state that matches the start: past it the chain is a round
    trip followed by something else, and before any other state it is a move that
    changed nothing visible, which the search from the next move covers.

    A chain is a round trip only if some state between its ends differs from the
    start in a field both know, so a field the report left out on one side is no
    excursion.

    A chain does not pass a tensor that another operation writes between the move
    that made it and the move that reads it, such as an in-place softmax between a
    tilize and an untilize: what comes back is not what left. `outputs_by_operation`
    must hold every operation, not only the moves, for those writes to be seen, and
    `in_place_writers_by_tensor` adds the ones that write it under a new id. A move
    in `identity_moves` hands its tensor back unchanged, so it writes nothing.
    """
    writers_by_tensor: Dict[int, List[int]] = {}
    for operation_id, output_ids in outputs_by_operation.items():
        if operation_id in identity_moves:
            continue
        for tensor_id in output_ids:
            writers_by_tensor.setdefault(tensor_id, []).append(operation_id)
    for tensor_id, writer_ids in (in_place_writers_by_tensor or {}).items():
        writers_by_tensor.setdefault(tensor_id, []).extend(writer_ids)

    moves_by_input: Dict[int, List[int]] = {}
    for operation_id in moves:
        moves_by_input.setdefault(inputs_by_operation[operation_id][0], []).append(
            operation_id
        )

    used: Set[int] = set()
    trips: List[RoundTrip] = []
    for start in moves:
        if start in used:
            continue
        start_tensor = inputs_by_operation[start][0]
        start_state = state_by_tensor.get(start_tensor)
        if start_state is None:
            continue
        found = _search(
            [start],
            [start_tensor],
            start_state,
            moves_by_input,
            outputs_by_operation,
            writers_by_tensor,
            state_by_tensor,
        )
        for trip in found:
            used.update(trip.operation_ids)
        trips.extend(found)
    return trips


def _search(
    path: List[int],
    tensors: List[int],
    start_state: TensorState,
    moves_by_input: Mapping[int, List[int]],
    outputs_by_operation: Mapping[int, Sequence[int]],
    writers_by_tensor: Mapping[int, Sequence[int]],
    state_by_tensor: Mapping[int, TensorState],
) -> List[RoundTrip]:
    # Recursive: the depth is bounded by `MAX_ROUND_TRIP_MOVES`.
    output = outputs_by_operation[path[-1]][0]
    state = state_by_tensor.get(output)
    if state is None:
        return []
    chain = tensors + [output]
    states = [state_by_tensor[tensor] for tensor in chain]
    if state == start_state:
        # Back where it started, so the branch ends here either way.
        if any(middle.differs_from(start_state) for middle in states[1:-1]):
            return [RoundTrip(list(path), chain, states)]
        return []
    if len(path) >= MAX_ROUND_TRIP_MOVES:
        return []
    # No check against the moves earlier trips used: each move reads one tensor and
    # runs after its producer, so a later start never reaches one of them.
    found: List[RoundTrip] = []
    produced_by = path[-1]
    writers = writers_by_tensor.get(output, ())
    for following in moves_by_input.get(output, ()):
        if following in path or any(
            produced_by < writer < following for writer in writers
        ):
            # Operation ids run in execution order, so a writer between the two
            # changed the tensor before the following move read it.
            continue
        found.extend(
            _search(
                path + [following],
                chain,
                start_state,
                moves_by_input,
                outputs_by_operation,
                writers_by_tensor,
                state_by_tensor,
            )
        )
    return found


__all__ = [
    "LAYOUT_MOVE_OPERATIONS",
    "MAX_ROUND_TRIP_MOVES",
    "RoundTrip",
    "StorageLocation",
    "TensorState",
    "enum_suffix",
    "find_round_trips",
    "identity_move_ids",
    "in_place_writers",
    "is_layout_move",
    "move_operation_ids",
    "readers_of_moved_tensors",
    "tensor_state",
]
