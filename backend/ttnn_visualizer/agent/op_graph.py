# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The operation graph as a whole: one edge per tensor, from its producer to each consumer.

`tensor_flow` answers one tensor at a time, which leaves an agent walking the graph call
by call for any question about its shape (#2174). This module reads every edge at once
and answers over all of them, along with the tensors each operation read and wrote.

`find_critical_path` is a port of `findCriticalPath`
(`src/components/operation-graph/opGraphCriticalPath.ts`), and `kept_operation_ids` of
`getKeptOperations` (`opGraphBuilder.ts`) with deallocate ops hidden, as the graph view
hides them by default. The `opGraphCriticalPathParity` golden holds both to the app;
mirror a change on either side, then `pnpm run agent:parity-golden`.
"""

from collections import defaultdict, deque
from dataclasses import dataclass, field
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
)

from ttnn_visualizer.agent.late_deallocations import is_deallocate
from ttnn_visualizer.queries import DatabaseQueries

# `US_TO_NS` in `src/functions/perfOverlay.ts`: the app weighs the path in nanoseconds.
_US_TO_NS = 1000


@dataclass(frozen=True, slots=True)
class GraphEdge:
    source: int
    target: int
    tensor_id: int


@dataclass(frozen=True)
class OpGraph:
    names: Dict[int, str]
    # Every edge, which decides what `kept_operation_ids` keeps, as in `getKeptOperations`.
    edges: List[GraphEdge]
    # The edges the graph view draws: no edge from an operation to itself, which one
    # that reads a tensor it also writes would add. Both tools search these.
    drawn_edges: List[GraphEdge]
    outgoing: Dict[int, List[GraphEdge]] = field(default_factory=dict)
    incoming: Dict[int, List[GraphEdge]] = field(default_factory=dict)
    # Each operation's tensors by id, ascending. The edges cannot give these: a tensor
    # the model was handed has no producer, so no edge reaches the operation reading it.
    inputs_by_operation: Dict[int, List[int]] = field(default_factory=dict)
    outputs_by_operation: Dict[int, List[int]] = field(default_factory=dict)


def edges_within(
    edges: Iterable[GraphEdge], members: AbstractSet[int]
) -> List[GraphEdge]:
    """The edges whose two ends are both in `members`."""
    return [edge for edge in edges if edge.source in members and edge.target in members]


def build_graph(
    names: Mapping[int, str],
    edges: Iterable[GraphEdge],
    inputs_by_operation: Optional[Mapping[int, List[int]]] = None,
    outputs_by_operation: Optional[Mapping[int, List[int]]] = None,
) -> OpGraph:
    """An edge whose endpoint is not one of `names` is dropped, as `buildOpGraph` drops
    an edge to an operation it did not keep. The graph takes the tensor lists it is
    given, sorted in place."""
    kept = edges_within(edges, names.keys())
    drawn = [edge for edge in kept if edge.source != edge.target]
    outgoing: Dict[int, List[GraphEdge]] = defaultdict(list)
    incoming: Dict[int, List[GraphEdge]] = defaultdict(list)
    for edge in drawn:
        outgoing[edge.source].append(edge)
        incoming[edge.target].append(edge)
    return OpGraph(
        dict(names),
        kept,
        drawn,
        dict(outgoing),
        dict(incoming),
        _tensors_within(inputs_by_operation, names),
        _tensors_within(outputs_by_operation, names),
    )


def _tensors_within(
    tensors_by_operation: Optional[Mapping[int, List[int]]], names: Mapping[int, str]
) -> Dict[int, List[int]]:
    """The lists of `names`' operations, sorted in place rather than copied: a sorted
    copy replaced its original, so none was kept twice, but every list was briefly
    held twice, which raised the read's peak (about 129 MB against 116 MB at 100k
    operations)."""
    if not tensors_by_operation:
        return {}
    within: Dict[int, List[int]] = {}
    for operation_id, tensor_ids in tensors_by_operation.items():
        if operation_id in names:
            tensor_ids.sort()
            within[operation_id] = tensor_ids
    return within


def read_graph(
    queries: DatabaseQueries, operations_filter: Dict[str, object], rank: Optional[int]
) -> OpGraph:
    """Every operation in scope and every producer-to-consumer edge between them.

    Tensors are not parsed: an edge needs only their ids, and building a `Tensor`
    parses its memory config.
    """
    names = {
        operation.operation_id: operation.name
        for operation in queries.query_operations(filters=operations_filter)
    }
    edges: List[GraphEdge] = []
    inputs_by_operation: Dict[int, List[int]] = defaultdict(list)
    outputs_by_operation: Dict[int, List[int]] = defaultdict(list)
    for link in queries.query_producers_consumers(rank=rank):
        for consumer in link.consumers:
            inputs_by_operation[consumer].append(link.tensor_id)
        for producer in link.producers:
            outputs_by_operation[producer].append(link.tensor_id)
            edges.extend(
                GraphEdge(producer, consumer, link.tensor_id)
                for consumer in link.consumers
            )
    return build_graph(names, edges, inputs_by_operation, outputs_by_operation)


def kept_operation_ids(graph: OpGraph) -> FrozenSet[int]:
    """`getKeptOperations` with `hideDeallocate`, the graph view's default.

    Connectivity is decided before deallocate ops go, as there, so hiding them never
    drops a neighbour that was only connected through one.
    """
    connected = {edge.source for edge in graph.edges} | {
        edge.target for edge in graph.edges
    }
    return frozenset(
        operation_id
        for operation_id in connected
        if not is_deallocate(graph.names.get(operation_id))
    )


@dataclass(frozen=True)
class CriticalPath:
    # Source to sink.
    operation_ids: List[int]
    total: float
    # A cycle leaves its members and everything downstream of them unordered, so the
    # path covers the acyclic portion only and the total understates.
    has_cycle: bool


EMPTY_CRITICAL_PATH = CriticalPath([], 0.0, False)


def _is_preferred_chain(cost_delta: float, count_delta: int, id_delta: int) -> bool:
    """Cost, then chain length, then operation id: `isPreferredChain`.

    The relaxation and the end-node scan both decide through this one comparator,
    because the result only stays independent of input order while they agree.
    """
    return cost_delta > 0 or (
        cost_delta == 0 and (count_delta > 0 or (count_delta == 0 and id_delta < 0))
    )


def find_critical_path(
    operation_ids: Sequence[int],
    edges: Sequence[GraphEdge],
    weight_by_id: Mapping[int, float],
) -> CriticalPath:
    """Longest cumulative-weight path, where weight is carried by the operations.

    An operation with no weight costs 0 and stays traversable, so a gap in the
    performance report shortens the total rather than severing the path. The app's
    folded blocks (`memberOperationIds`) have no equivalent here: this graph never
    folds, so every node is one operation.
    """
    if not operation_ids:
        return EMPTY_CRITICAL_PATH

    in_degree = {operation_id: 0 for operation_id in operation_ids}
    outgoing: Dict[int, List[GraphEdge]] = defaultdict(list)
    for edge in edges:
        # An unmatched target would sit in-degree bound and read as a cycle.
        if edge.source in in_degree and edge.target in in_degree:
            outgoing[edge.source].append(edge)
            in_degree[edge.target] += 1

    # Summed in nanoseconds, as the app sums them: in microseconds 3.3 + 6.6 falls
    # short of 9.9 and a tie the app sees would be broken on cost instead.
    weight = {
        operation_id: weight_by_id.get(operation_id, 0.0) * _US_TO_NS
        for operation_id in operation_ids
    }
    cost = dict(weight)
    count = {operation_id: 1 for operation_id in operation_ids}
    predecessor: Dict[int, int] = {}

    # Sources in input order: every tie settles on operation id, so sorting them
    # would buy nothing, as the app's comment says.
    order = [
        operation_id for operation_id in operation_ids if in_degree[operation_id] == 0
    ]
    head = 0
    while head < len(order):
        node = order[head]
        head += 1
        for edge in outgoing.get(node, []):
            target = edge.target
            candidate_cost = cost[node] + weight[target]
            candidate_count = count[node] + 1
            current = predecessor.get(target)
            if _is_preferred_chain(
                candidate_cost - cost[target],
                candidate_count - count[target],
                # A target without a predecessor holds its own single operation,
                # always shorter than the chain arriving, so the id never decides.
                0 if current is None else node - current,
            ):
                cost[target] = candidate_cost
                count[target] = candidate_count
                predecessor[target] = node
            in_degree[target] -= 1
            if in_degree[target] == 0:
                order.append(target)

    if not order:
        return CriticalPath([], 0.0, True)

    end = order[0]
    for node in order:
        if _is_preferred_chain(
            cost[node] - cost[end], count[node] - count[end], node - end
        ):
            end = node

    path: List[int] = []
    step: Optional[int] = end
    while step is not None:
        path.append(step)
        step = predecessor.get(step)
    path.reverse()
    return CriticalPath(path, cost[end] / _US_TO_NS, len(order) < len(operation_ids))


def _reachable(
    start: int, neighbours: Mapping[int, List[GraphEdge]], forwards: bool
) -> Set[int]:
    # Iterative: a report holds 10^4 operations, past Python's recursion limit.
    seen = {start}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for edge in neighbours.get(node, []):
            nxt = edge.target if forwards else edge.source
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def operations_between(graph: OpGraph, source: int, target: int) -> Set[int]:
    """Every operation on some path from `source` to `target`; empty when none exists."""
    if source not in graph.names or target not in graph.names:
        return set()
    if source == target:
        return {source}
    downstream = _reachable(source, graph.outgoing, forwards=True)
    if target not in downstream:
        return set()
    return downstream & _reachable(target, graph.incoming, forwards=False)


__all__ = [
    "EMPTY_CRITICAL_PATH",
    "CriticalPath",
    "GraphEdge",
    "OpGraph",
    "build_graph",
    "edges_within",
    "find_critical_path",
    "kept_operation_ids",
    "operations_between",
    "read_graph",
]
