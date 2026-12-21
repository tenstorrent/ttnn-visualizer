# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The L1 peak per operation, with circular buffers and intra-op tensors. #2154

A port of `src/functions/l1PeakDecomposition.ts`, `resolveAddressLifetimes` included;
mirror a change there. `buffers` records only tensors that survive an operation, so the
peak comes from replaying the captured graph.
"""

import math
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from itertools import islice
from typing import (
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    cast,
)

from ttnn_visualizer.agent.js_values import MISSING, js_divide, js_number, js_truthy
from ttnn_visualizer.agent.late_deallocations import (
    NO_CONSUMER_OPERATION_ID,
    last_valid_consumer,
)
from ttnn_visualizer.models import L1_BUFFER_TYPES, Buffer, BufferType

# `L1_NUM_CORES`: the bank count a node without `max_size_per_bank` falls back to.
DEFAULT_BANK_COUNT = 64

_CPP_ENUM_PREFIX = "BufferType::"


class ResidentKind(str, Enum):
    CIRCULAR_BUFFER = "circular-buffer"
    # Allocated and freed inside one operation, so never in a post-op snapshot.
    INTERMEDIATE_TENSOR = "intermediate-tensor"
    PERSISTENT_TENSOR = "persistent-tensor"
    # Still allocated after its last real consumer; the only freeable class.
    STALE_TENSOR = "stale-tensor"


class Precision(str, Enum):
    EXACT = "exact"
    # A node never says which cores (#2027), so two residents may not share one.
    UPPER_BOUND = "upper-bound"


def _address(params: Dict) -> Optional[float]:
    # A null address read as 0 would collide with real buffers there.
    raw = params.get("address")
    if raw is None:
        return None
    address = js_number(raw)
    return address if math.isfinite(address) else None


def _buffer_type(value: object) -> Optional[BufferType]:
    """`toBufferType`: an enum value, its name, or its C++ name."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        try:
            return BufferType(value)
        except ValueError:
            return None
    if isinstance(value, float):
        return _buffer_type(int(value)) if value.is_integer() else None
    if not isinstance(value, str):
        return None
    if re.fullmatch(r"[0-9]+", value):
        return _buffer_type(int(value))
    if value.startswith(_CPP_ENUM_PREFIX):
        value = value[len(_CPP_ENUM_PREFIX) :]
    return BufferType.__members__.get(value)


def _is_l1_node(params: Dict) -> bool:
    # Keyed on `type`, which every capture emits; some omit `buffer_type`.
    return _buffer_type(params.get("type")) in L1_BUFFER_TYPES


def _param(params: Dict, key: str) -> float:
    """A param as the app reads it: missing is undefined, so NaN, while null is 0."""
    return js_number(params.get(key, MISSING))


def _per_bank_bytes(params: Dict, bank_count: int) -> float:
    # Differs on purpose from `getL1BufferFootprints`, which reads a 0 as no figure and
    # splits interleaved buffers evenly until #2501; the parity golden pins this rule.
    if "max_size_per_bank" in params:
        return js_number(params["max_size_per_bank"])
    cores = _param(params, "num_cores")
    divisor = cores if js_truthy(cores) else float(bank_count)
    # No bank count is no figure, not an error.
    return js_divide(_param(params, "size"), divisor)


def _params(node: object) -> Optional[Dict]:
    if not isinstance(node, dict):
        return None
    params = node.get("params")
    return params if isinstance(params, dict) else None


def _node_type(node: object) -> object:
    return node.get("node_type") if isinstance(node, dict) else None


def _intermediates(
    operations: Iterable[Tuple[int, Sequence[object]]],
) -> Set[Tuple[int, float, int]]:
    """Allocations an operation also frees, keyed by its id and their address's occurrence.

    Keyed by id across every operation, as `findIntermediates` is, so two operations that
    share an id share their keys.
    """
    found: Set[Tuple[int, float, int]] = set()
    for operation_id, nodes in operations:
        seen: Dict[float, int] = {}
        live: Dict[float, int] = {}
        for node in nodes:
            params = _params(node)
            address = _address(params) if params and _is_l1_node(params) else None
            if address is None:
                continue
            node_type = _node_type(node)
            if node_type == "buffer_allocate":
                occurrence = seen.get(address, 0) + 1
                seen[address] = occurrence
                live[address] = occurrence
            elif node_type == "buffer_deallocate" and address in live:
                found.add((operation_id, address, live.pop(address)))
    return found


@dataclass
class _Tensor:
    bytes: float
    intermediate: bool


# Integers below this add to the same double in any order, so a running total of them
# is the figure the app gets by summing every resident afresh in insertion order.
_EXACT_LIMIT = 1 << 53
# Every finite double is a whole multiple of 2^-1074, so scaled by 2^1074 any sum of
# them is an exact integer.
_SCALE = 1074
# Past this magnitude a sum of finite sizes may overflow to an infinity part way.
_OVERFLOW_GUARD = 1 << (1020 + _SCALE)


def _scaled(size: float) -> Optional[int]:
    """`size` times 2^1074, exactly; None for a non-finite size."""
    if isinstance(size, int):
        return size << _SCALE
    if not math.isfinite(size):
        return None
    numerator, denominator = size.as_integer_ratio()
    return numerator << (_SCALE + 1 - denominator.bit_length())


@dataclass(frozen=True)
class _Estimate:
    """Where the app's total for an instant lies: `value` when it is known, else
    within [`low`, `high`], scaled by 2^1074."""

    low: int = 0
    high: int = 0
    value: Optional[float] = None

    @staticmethod
    def of(total: float) -> "_Estimate":
        scaled = _scaled(total)
        if scaled is None:
            return _Estimate(value=total)
        return _Estimate(scaled, scaled, total)


def _rises(candidate: Optional[_Estimate], tightest: _Estimate) -> Optional[bool]:
    """Whether the candidate's total is above the tightest's, as the app's `>` decides;
    None when the estimates cannot tell, so the candidate must be summed afresh."""
    if tightest.value is not None and not math.isfinite(tightest.value):
        if not tightest.value < 0:
            # Nothing is above NaN or infinity.
            return False
        if candidate is None:
            return None
        return candidate.value is None or candidate.value > tightest.value
    if candidate is None:
        return None
    if candidate.value is not None and not math.isfinite(candidate.value):
        # Infinity is above any finite total; NaN and minus infinity are above none.
        return candidate.value > 0
    if candidate.low > tightest.high:
        return True
    if candidate.high <= tightest.low:
        return False
    return None


class _Totals:
    """What is resident, summed by kind as nodes apply, so each instant is compared in
    constant time rather than by summing every resident again.

    Exact only while every size is a whole number and their magnitudes sum below
    `_EXACT_LIMIT`. A fractional, non-finite or huge size makes the order of additions
    matter, so while one is resident `exact` is False and the caller sums afresh, as
    the app does.
    """

    def __init__(
        self, operation_id: int, last_use_by_address: Mapping[float, int]
    ) -> None:
        self._operation_id = operation_id
        self._last_use_by_address = last_use_by_address
        self._by_kind = {kind: 0 for kind in ResidentKind}
        self._magnitude = 0
        self._inexact = 0
        # Every finite size, exactly, scaled by 2^1074: the sum and its magnitude.
        self._sum = 0
        self._scaled_magnitude = 0
        self._finite = 0
        self._nan = 0
        self._infinite = {1: 0, -1: 0}

    def kind(self, address: float, tensor: _Tensor) -> ResidentKind:
        return _kind(tensor, self._last_use_by_address.get(address), self._operation_id)

    def add(self, kind: ResidentKind, size: float, sign: int) -> None:
        # A snapshot's size is an int; a graph's is a double.
        whole_size = isinstance(size, int) or (
            math.isfinite(size) and size.is_integer()
        )
        if whole_size and abs(size) < _EXACT_LIMIT:
            whole = int(size)
            self._by_kind[kind] += sign * whole
            self._magnitude += sign * abs(whole)
        else:
            self._inexact += sign
        scaled = _scaled(size)
        if scaled is not None:
            self._sum += sign * scaled
            self._scaled_magnitude += sign * abs(scaled)
            self._finite += sign
        elif math.isnan(size):
            self._nan += sign
        else:
            self._infinite[1 if size > 0 else -1] += sign

    @property
    def exact(self) -> bool:
        return self._inexact == 0 and self._magnitude < _EXACT_LIMIT

    def estimate(self) -> Optional[_Estimate]:
        """The app's total for this instant, or the interval it lies in; None when a
        sum near overflow leaves even that unknown.

        The app adds every resident afresh in insertion order, so a fractional size
        makes its figure depend on that order. Each of its additions rounds by at most
        2^-53 of the magnitude summed, so the figure lies within `count + 3` such
        roundings of the exact sum; this allows four times that, and the rounding of a
        whole size past 2^53 to a double. Only an instant whose interval meets the
        tightest's needs summing afresh.
        """
        if self._scaled_magnitude >= _OVERFLOW_GUARD:
            return None
        if self._nan or (self._infinite[1] and self._infinite[-1]):
            return _Estimate(value=math.nan)
        if self._infinite[1] or self._infinite[-1]:
            return _Estimate(value=math.inf if self._infinite[1] else -math.inf)
        if self.exact:
            return _Estimate.of(_total(dict(zip(ResidentKind, self.figures()))))
        error = (((self._finite + 4) * self._scaled_magnitude) >> 51) + 1
        return _Estimate(self._sum - error, self._sum + error)

    def figures(self) -> Tuple[float, float, float, float]:
        """Circular buffer, intermediate, persistent and stale bytes, as `_total` adds them."""
        return (
            float(self._by_kind[ResidentKind.CIRCULAR_BUFFER]),
            float(self._by_kind[ResidentKind.INTERMEDIATE_TENSOR]),
            float(self._by_kind[ResidentKind.PERSISTENT_TENSOR]),
            float(self._by_kind[ResidentKind.STALE_TENSOR]),
        )


class _EventType(Enum):
    SET_CIRCULAR_BUFFER = 0
    CLEAR_CIRCULAR_BUFFERS = 1
    SET_TENSOR = 2
    POP_TENSOR = 3


# A change to what is resident: its type, the address, and the size or tensor set.
_Event = Tuple[_EventType, float, object]


@dataclass
class _State:
    tensors: Dict[float, _Tensor] = field(default_factory=dict)
    circular_buffers: Dict[float, float] = field(default_factory=dict)
    allocations_seen: Dict[float, int] = field(default_factory=dict)
    # Kept up to date by the setters below while an operation's nodes apply.
    totals: Optional[_Totals] = None
    # What the setters changed, in order, while an operation's nodes apply: a pin-down
    # replays these rather than the nodes, so it costs the same whatever their text.
    events: Optional[List[_Event]] = None

    def track(
        self, operation_id: int, last_use_by_address: Mapping[float, int]
    ) -> _Totals:
        totals = _Totals(operation_id, last_use_by_address)
        for size in self.circular_buffers.values():
            totals.add(ResidentKind.CIRCULAR_BUFFER, size, 1)
        for address, tensor in self.tensors.items():
            totals.add(totals.kind(address, tensor), tensor.bytes, 1)
        self.totals = totals
        self.events = []
        return totals

    def untrack(self) -> List[_Event]:
        events = self.events or []
        self.totals = None
        self.events = None
        return events

    def set_circular_buffer(self, address: float, size: float) -> None:
        if self.totals is not None:
            if address in self.circular_buffers:
                self.totals.add(
                    ResidentKind.CIRCULAR_BUFFER, self.circular_buffers[address], -1
                )
            self.totals.add(ResidentKind.CIRCULAR_BUFFER, size, 1)
        if self.events is not None:
            self.events.append((_EventType.SET_CIRCULAR_BUFFER, address, size))
        self.circular_buffers[address] = size

    def clear_circular_buffers(self) -> None:
        if self.totals is not None:
            for size in self.circular_buffers.values():
                self.totals.add(ResidentKind.CIRCULAR_BUFFER, size, -1)
        if self.events is not None:
            self.events.append((_EventType.CLEAR_CIRCULAR_BUFFERS, 0.0, None))
        self.circular_buffers.clear()

    def set_tensor(self, address: float, tensor: _Tensor) -> None:
        if self.totals is not None:
            replaced = self.tensors.get(address)
            if replaced is not None:
                self.totals.add(self.totals.kind(address, replaced), replaced.bytes, -1)
            self.totals.add(self.totals.kind(address, tensor), tensor.bytes, 1)
        if self.events is not None:
            self.events.append((_EventType.SET_TENSOR, address, tensor))
        self.tensors[address] = tensor

    def pop_tensor(self, address: float) -> Optional[_Tensor]:
        tensor = self.tensors.pop(address, None)
        if tensor is not None and self.totals is not None:
            self.totals.add(self.totals.kind(address, tensor), tensor.bytes, -1)
        if tensor is not None and self.events is not None:
            self.events.append((_EventType.POP_TENSOR, address, None))
        return tensor

    @property
    def resident_count(self) -> int:
        return len(self.circular_buffers) + len(self.tensors)


def _apply(
    node: object,
    state: _State,
    operation_id: int,
    bank_count: int,
    intermediates: Set[Tuple[int, float, int]],
) -> bool:
    """Apply one node; True when it changed occupancy."""
    params = _params(node)
    if params is None:
        return False
    node_type = _node_type(node)

    if node_type == "circular_buffer_deallocate_all":
        if not state.circular_buffers:
            return False
        state.clear_circular_buffers()
        return True

    if node_type == "circular_buffer_allocate":
        address = _address(params)
        # A globally allocated CB is a view onto an L1 tensor already counted. #1651
        if _param(params, "globally_allocated") == 1 or address is None:
            return False
        state.set_circular_buffer(address, _param(params, "size"))
        return True

    address = _address(params) if _is_l1_node(params) else None
    if address is None:
        return False

    if node_type == "buffer_allocate":
        occurrence = state.allocations_seen.get(address, 0) + 1
        state.allocations_seen[address] = occurrence
        state.set_tensor(
            address,
            _Tensor(
                _per_bank_bytes(params, bank_count),
                (operation_id, address, occurrence) in intermediates,
            ),
        )
        return True

    if node_type == "buffer_deallocate":
        return state.pop_tensor(address) is not None

    return False


@dataclass
class Resident:
    address: float
    # Per bank, as `max_size_per_bank` is.
    bytes: float
    kind: ResidentKind
    # The last operation that really consumed the tensor; None for a circular buffer.
    last_used_by_operation_id: Optional[int]


@dataclass
class Decomposition:
    """One operation's tightest instant, split by what each resident is."""

    operation_id: int
    total_bytes: float
    circular_buffer_bytes: float
    intermediate_tensor_bytes: float
    persistent_tensor_bytes: float
    stale_tensor_bytes: float
    precision: Precision
    contributors: List[Resident]
    # Allocations dropped at this operation's boundary because the snapshot freed them.
    reconciled_away_count: int = 0


def _kind(tensor: _Tensor, last_use: Optional[int], operation_id: int) -> ResidentKind:
    # Intermediate first: the graph shows this occurrence freed here, while the last
    # use is inferred from whichever tensor once sat at this address.
    if tensor.intermediate:
        return ResidentKind.INTERMEDIATE_TENSOR
    if (
        last_use is not None
        and last_use > NO_CONSUMER_OPERATION_ID
        and last_use < operation_id
    ):
        return ResidentKind.STALE_TENSOR
    return ResidentKind.PERSISTENT_TENSOR


def _total(totals: Mapping[ResidentKind, float]) -> float:
    # Added in the app's order: from Python 3.12, `sum()` can differ in the last bit.
    return (
        totals[ResidentKind.CIRCULAR_BUFFER]
        + totals[ResidentKind.INTERMEDIATE_TENSOR]
        + totals[ResidentKind.PERSISTENT_TENSOR]
        + totals[ResidentKind.STALE_TENSOR]
    )


def _total_bytes(
    state: _State, operation_id: int, last_use_by_address: Mapping[float, int]
) -> float:
    """`_measure`'s `total_bytes`, without building a resident per entry.

    Summed in the same order, so the figure matches bit for bit: most instants are
    measured only to be beaten, and this is what they are compared on.
    """
    totals = {kind: 0.0 for kind in ResidentKind}
    for size in state.circular_buffers.values():
        totals[ResidentKind.CIRCULAR_BUFFER] += size
    for address, tensor in state.tensors.items():
        kind = _kind(tensor, last_use_by_address.get(address), operation_id)
        totals[kind] += tensor.bytes
    return _total(totals)


def _measure(
    state: _State, operation_id: int, last_use_by_address: Mapping[float, int]
) -> Decomposition:
    contributors: List[Resident] = []
    totals = {kind: 0.0 for kind in ResidentKind}

    for address, size in state.circular_buffers.items():
        totals[ResidentKind.CIRCULAR_BUFFER] += size
        contributors.append(Resident(address, size, ResidentKind.CIRCULAR_BUFFER, None))

    for address, tensor in state.tensors.items():
        last_use = last_use_by_address.get(address)
        kind = _kind(tensor, last_use, operation_id)
        totals[kind] += tensor.bytes
        contributors.append(Resident(address, tensor.bytes, kind, last_use))

    return Decomposition(
        operation_id=operation_id,
        total_bytes=_total(totals),
        circular_buffer_bytes=totals[ResidentKind.CIRCULAR_BUFFER],
        intermediate_tensor_bytes=totals[ResidentKind.INTERMEDIATE_TENSOR],
        persistent_tensor_bytes=totals[ResidentKind.PERSISTENT_TENSOR],
        stale_tensor_bytes=totals[ResidentKind.STALE_TENSOR],
        precision=_precision(state.resident_count),
        contributors=contributors,
    )


def _precision(resident_count: int) -> Precision:
    return Precision.UPPER_BOUND if resident_count > 1 else Precision.EXACT


@dataclass
class _Instant:
    """The tightest instant so far, known by its estimate; its residents, and its
    total when only an interval is known, are rebuilt only if needed (`_rebuild`)."""

    # How many of the operation's events lead to it.
    event_count: int
    resident_count: int
    # Known when the sizes are whole, or the instant was summed afresh.
    total_bytes: Optional[float]
    # Known only when the sizes are whole.
    figures: Optional[Tuple[float, float, float, float]]
    built: Optional[Decomposition] = None

    def decomposition(self, operation_id: int) -> Decomposition:
        assert self.figures is not None and self.total_bytes is not None
        circular, intermediate, persistent, stale = self.figures
        return Decomposition(
            operation_id=operation_id,
            total_bytes=self.total_bytes,
            circular_buffer_bytes=circular,
            intermediate_tensor_bytes=intermediate,
            persistent_tensor_bytes=persistent,
            stale_tensor_bytes=stale,
            precision=_precision(self.resident_count),
            contributors=[],
        )


def _rebuild(
    carried_in: Tuple[Dict[float, _Tensor], Dict[float, float]],
    events: Sequence[_Event],
    event_count: int,
    *,
    operation_id: int,
    last_use_by_address: Mapping[float, int],
) -> Decomposition:
    """The instant after the operation's first `event_count` events, residents and
    all, replayed from what it carried in. The events were parsed from the graph once,
    so a replay costs the same per event whatever the nodes' text held."""
    tensors, circular_buffers = dict(carried_in[0]), dict(carried_in[1])
    for event_type, address, value in islice(events, event_count):
        if event_type is _EventType.SET_TENSOR:
            tensors[address] = cast(_Tensor, value)
        elif event_type is _EventType.POP_TENSOR:
            del tensors[address]
        elif event_type is _EventType.SET_CIRCULAR_BUFFER:
            circular_buffers[address] = cast(float, value)
        else:
            circular_buffers.clear()
    return _measure(
        _State(tensors, circular_buffers), operation_id, last_use_by_address
    )


class ReplayTooCostlyError(ValueError):
    """The replay would sum residents afresh far more often than its input is long, or
    would take longer than a request may.

    Only a request bounds it (`bound_work`): fractional sizes, or whole sizes past 2^53,
    can leave instants within rounding of each other, and each such tie is summed
    afresh. A non-finite total is compared exactly, so never ties. The main pass is
    linear, but over graphs that may run to 2^30 bytes together, so it is bounded
    by time alone (`ReplayDeadlineError`). #2460
    """


class ReplayDeadlineError(ReplayTooCostlyError):
    """The bounded replay ran past its deadline: unlike the other refusals, an answer
    to how busy the machine was, not to the report alone. #2460"""


# Work is counted in units of one resident summed afresh, about 0.1 µs. Pinning an
# instant down replays a prefix of its operation's events and measures what that
# leaves, which cost about this many units per event and per resident. The events are
# parsed once, in the main pass, so neither cost grows with the graph's text.
_REPLAYED_EVENT_COST = 2
_MEASURED_RESIDENT_COST = 5
# Summing afresh is allowed this many units per carried-in resident and per node that
# changed occupancy, and at least `_FRESH_WORK_FLOOR`, so the bounded replay stays
# linear in its input; and never more than `_FRESH_WORK_LIMIT`, about 4 s of ties.
# The units bound only the ties: the main pass parses and applies every node, about
# 80 ns a character of graph, so the whole bounded replay also stops at
# `_REPLAY_DEADLINE_SECONDS`. It is checked before each graph is read and every
# `_DEADLINE_CHECK_NODES` nodes, so one graph's parse, up to about 11 s at
# `MAX_CAPTURED_GRAPH_BYTES`, can run past it; the request still ends well inside a
# worker's 60 s timeout. Nothing is checked once the last graph is replayed: the
# deadline stops work still to do, and refusing a finished replay would save none.
# `GET /api/l1-peak` keeps its answer per report
# (`cached_l1_peak_answer`), so it pays for a replay once.
_FRESH_WORK_RATIO = 64
_FRESH_WORK_FLOOR = 5_000_000
_FRESH_WORK_LIMIT = 40_000_000
_REPLAY_DEADLINE_SECONDS = 10.0
_DEADLINE_CHECK_NODES = 1024
# Patched by tests.
_clock = time.monotonic
_TIES_CAUSE = (
    "fractional sizes, or whole sizes past 2^53, leave too many instants within "
    "rounding of each other"
)


class _WorkBudget:
    def __init__(self, bounded: bool) -> None:
        self._bounded = bounded
        self._linear = 0
        self._fresh = 0
        self._deadline = _clock() + _REPLAY_DEADLINE_SECONDS if bounded else math.inf

    def tick(self, operation_id: int) -> None:
        """Refuse once the bounded replay has run past its deadline."""
        if self._bounded and _clock() > self._deadline:
            raise ReplayDeadlineError(
                f"replaying L1 up to operation {operation_id} would take longer than "
                f"a request may: its captured graphs take more than "
                f"{_REPLAY_DEADLINE_SECONDS:g} s to replay"
            )

    def replayed(self, count: int) -> None:
        """Count carried-in residents, or nodes that changed occupancy: a node that
        changes nothing costs next to nothing, so it earns no allowance."""
        self._linear += count

    def charge(self, units: int, operation_id: int) -> None:
        self._fresh += units
        if not self._bounded:
            return
        if self._fresh > _FRESH_WORK_LIMIT:
            raise ReplayTooCostlyError(
                f"replaying L1 up to operation {operation_id} would sum residents "
                f"afresh for longer than a request may take: {_TIES_CAUSE}"
            )
        if (
            self._fresh > _FRESH_WORK_FLOOR
            and self._fresh > _FRESH_WORK_RATIO * self._linear
        ):
            raise ReplayTooCostlyError(
                f"replaying L1 up to operation {operation_id} would sum its residents "
                f"afresh more than {_FRESH_WORK_RATIO} times over: {_TIES_CAUSE}"
            )


class _TopContenders:
    """The best-ranked operation of each of the `count` best-ranked compositions so far,
    as `top_compositions` would pick them from every operation replayed yet.

    A composition's best rank only improves as operations are replayed, and two
    operations never rank equal, since the rank ends in the id. So once `count`
    compositions each rank strictly ahead of an operation, or its own composition does,
    it can never be listed: its residents need not be built. #2460
    """

    def __init__(self, count: int) -> None:
        self._count = count
        self._best: Dict[Tuple[object, ...], Tuple[bool, float, int]] = {}

    def admits(self, entry: Decomposition) -> bool:
        if self._count <= 0:
            return False
        rank = _ranked(entry)
        best = self._best.get(_composition(entry))
        if best is not None:
            return rank < best
        return len(self._best) < self._count or rank < max(self._best.values())

    def record(self, entry: Decomposition) -> None:
        if self._count <= 0:
            return
        rank = _ranked(entry)
        key = _composition(entry)
        best = self._best.get(key)
        if best is not None:
            self._best[key] = min(best, rank)
        elif len(self._best) < self._count:
            self._best[key] = rank
        else:
            worst = max(self._best, key=self._best.__getitem__)
            if rank < self._best[worst]:
                del self._best[worst]
                self._best[key] = rank


def _largest(contributors: List[Resident]) -> Resident:
    """The first of `contributors` once sorted largest first, as the peak's are, without
    sorting them: the first of the largest, since the sort is stable. A NaN orders
    against nothing, so a list holding one is sorted, as the peak's is, to match."""
    if any(math.isnan(resident.bytes) for resident in contributors):
        return sorted(contributors, key=lambda resident: -resident.bytes)[0]
    return max(contributors, key=lambda resident: resident.bytes)


@dataclass
class L1PeakResult:
    by_operation_id: Dict[int, Decomposition]
    peak: Optional[Decomposition]
    reconciled_away_count: int
    capacity_bytes: Optional[int]
    # The peak is past the device's own L1, so the replay is not a measurement.
    exceeds_capacity: bool


def build_l1_peak(
    operations: Sequence[Tuple[int, Callable[[], Sequence[object]]]],
    snapshot_by_operation_id: Mapping[int, List[Buffer]],
    last_use_by_address: Mapping[float, int],
    bank_count: Optional[int] = None,
    capacity_bytes: Optional[int] = None,
    keep_contributors: bool = False,
    keep_largest_contributor_of_top: int = 0,
    bound_work: bool = False,
) -> L1PeakResult:
    """Replay each operation's graph, in execution order, keeping its tightest instant.

    Each operation comes with a callable that reads its graph, so a caller can parse
    one at a time. Each graph is read once, unless an operation id repeats: then every
    graph is read first for its intermediates, which `findIntermediates` keys by id
    across every operation.

    Only the peak keeps its `contributors` unless `keep_contributors`: the tool reads
    no other operation's, and every operation's runs to hundreds of thousands of
    residents on a large capture. The app keeps them all, so the parity test asks to.
    `keep_largest_contributor_of_top` keeps, as `contributors[0]`, the largest resident
    of each operation that `top_compositions` could list among that many: what
    `GET /api/l1-peak` shows beside its top operations (#2460). Any other operation's
    residents are never built, nor sorted, unless it is the peak.

    Each instant is compared on running totals (`_Totals.estimate`), and summed afresh
    only when it comes within rounding of the tightest, so the figures match the app's
    insertion-order sums bit for bit. `bound_work` raises `ReplayTooCostlyError` when
    such ties would make the replay superlinear, or when the replay, main pass
    included, still has graphs to replay past `_REPLAY_DEADLINE_SECONDS`, as only a
    request needs.
    """
    banks = bank_count if bank_count is not None else DEFAULT_BANK_COUNT
    operation_ids = [operation_id for operation_id, _ in operations]
    budget = _WorkBudget(bound_work)

    def read_all() -> Iterable[Tuple[int, Sequence[object]]]:
        for operation_id, read in operations:
            budget.tick(operation_id)
            yield operation_id, read()

    shared_intermediates = (
        _intermediates(read_all())
        if len(set(operation_ids)) < len(operation_ids)
        else None
    )
    state = _State()
    # A repeated id replaces its earlier entry, which could leave a contender ranked
    # that is no longer listed, so every operation is admitted then.
    contenders = _TopContenders(
        keep_largest_contributor_of_top if shared_intermediates is None else 0
    )
    keeps_every_largest = (
        keep_largest_contributor_of_top > 0 and shared_intermediates is not None
    )
    by_operation_id: Dict[int, Decomposition] = {}
    reconciled_away = 0
    peak: Optional[Decomposition] = None
    peak_keeps_largest = False

    for operation_id, read in operations:
        budget.tick(operation_id)
        nodes = read()
        intermediates = (
            shared_intermediates
            if shared_intermediates is not None
            else _intermediates([(operation_id, nodes)])
        )
        state.allocations_seen.clear()
        carried_in = (dict(state.tensors), dict(state.circular_buffers))
        budget.replayed(state.resident_count)
        totals = state.track(operation_id, last_use_by_address)
        events = cast(List[_Event], state.events)
        rebuild = partial(
            _rebuild,
            carried_in,
            events,
            operation_id=operation_id,
            last_use_by_address=last_use_by_address,
        )
        # Seeded from the state carried in, so a first node that frees is measured too.
        tightest = _measure(state, operation_id, last_use_by_address)
        tightest_estimate = _Estimate.of(tightest.total_bytes)
        # Set once a node's instant is tighter than the one carried in.
        pending: Optional[_Instant] = None
        for index, node in enumerate(nodes):
            if index % _DEADLINE_CHECK_NODES == _DEADLINE_CHECK_NODES - 1:
                budget.tick(operation_id)
            if not _apply(node, state, operation_id, banks, intermediates):
                continue
            budget.replayed(1)
            candidate = totals.estimate()
            rises = _rises(candidate, tightest_estimate)
            if rises is None and pending is not None and pending.total_bytes is None:
                # Too close to call on an interval: pin the tightest down first.
                budget.charge(
                    _REPLAYED_EVENT_COST * pending.event_count
                    + _MEASURED_RESIDENT_COST * pending.resident_count,
                    operation_id,
                )
                pending.built = rebuild(pending.event_count)
                pending.total_bytes = pending.built.total_bytes
                tightest_estimate = _Estimate.of(pending.total_bytes)
                rises = _rises(candidate, tightest_estimate)
            if rises is None:
                budget.charge(state.resident_count, operation_id)
                total = _total_bytes(state, operation_id, last_use_by_address)
                candidate = _Estimate.of(total)
                rises = total > cast(float, tightest_estimate.value)
            if rises:
                assert candidate is not None
                pending = _Instant(
                    len(events),
                    state.resident_count,
                    candidate.value,
                    totals.figures() if totals.exact else None,
                )
                tightest_estimate = candidate
        state.untrack()
        if pending is not None and pending.total_bytes is None:
            pending.built = rebuild(pending.event_count)
            pending.total_bytes = pending.built.total_bytes
        tightest_total = (
            tightest.total_bytes
            if pending is None
            else cast(float, pending.total_bytes)
        )

        # The snapshot is what survived: the graph under-reports frees (#2025).
        snapshot = snapshot_by_operation_id.get(operation_id)
        reconciled_here = 0
        if snapshot is not None:
            survivors = {
                buffer.address: buffer
                for buffer in snapshot
                if buffer.buffer_type in L1_BUFFER_TYPES
            }
            for address in list(state.tensors):
                if address not in survivors:
                    del state.tensors[address]
                    reconciled_here += 1
            # A survivor the replay never saw is an allocation the graph dropped.
            for address, buffer in survivors.items():
                state.tensors[address] = _Tensor(buffer.max_size_per_bank, False)
        reconciled_away += reconciled_here

        # Reconciliation can add residents, so this instant can hold the peak.
        after = _measure(state, operation_id, last_use_by_address)
        # A program's circular buffers stop occupying L1 when it stops executing.
        state.circular_buffers.clear()

        after_is_tighter = after.total_bytes > tightest_total
        best_total = after.total_bytes if after_is_tighter else tightest_total
        # Strictly greater, so the peak names the first operation to reach it.
        is_peak = best_total > 0 and (peak is None or best_total > peak.total_bytes)
        # Built from the running figures alone, without its residents.
        from_figures = False
        if after_is_tighter:
            best = after
        elif pending is None:
            best = tightest
        elif pending.built is not None:
            best = pending.built
        elif is_peak or keep_contributors or pending.figures is None:
            best = rebuild(pending.event_count)
        else:
            best = pending.decomposition(operation_id)
            from_figures = True
        # Judged on the figures, so only an operation that could be listed has its
        # residents built for its largest.
        keeps_largest = keeps_every_largest or contenders.admits(best)
        if keeps_largest and from_figures:
            assert pending is not None
            best = rebuild(pending.event_count)
        contenders.record(best)
        best.reconciled_away_count = reconciled_here
        by_operation_id[operation_id] = best
        if is_peak:
            if peak is not None and not keep_contributors:
                peak.contributors = peak.contributors[:1] if peak_keeps_largest else []
            peak = best
            peak_keeps_largest = keeps_largest
        if is_peak or keep_contributors:
            best.contributors.sort(key=lambda resident: -resident.bytes)
        else:
            best.contributors = (
                [_largest(best.contributors)]
                if keeps_largest and best.contributors
                else []
            )

    return L1PeakResult(
        by_operation_id=by_operation_id,
        peak=peak,
        reconciled_away_count=reconciled_away,
        capacity_bytes=capacity_bytes,
        exceeds_capacity=(
            capacity_bytes is not None
            and peak is not None
            and peak.total_bytes > capacity_bytes
        ),
    )


@dataclass
class AddressLifetimes:
    last_use_by_address: Dict[float, int]
    # Addresses hosting more than one lifetime, left unclassified: stale is a floor. #2029
    unattributable_stale_address_count: int


def resolve_address_lifetimes(
    tensors: Iterable[Tuple[int, Optional[int], object, List[int]]],
    operation_names_by_id: Mapping[int, str],
) -> AddressLifetimes:
    """Last real use per address, where that has one answer.

    `tensors` is every operation's inputs and outputs, as (tensor id, address, buffer
    type, consumers).
    """
    last_use_by_tensor: Dict[int, Tuple[int, int]] = {}
    for tensor_id, tensor_address, buffer_type, consumers in tensors:
        if tensor_address is None or buffer_type not in L1_BUFFER_TYPES:
            continue
        last_use_by_tensor[tensor_id] = (
            tensor_address,
            last_valid_consumer(consumers, operation_names_by_id),
        )

    uses_by_address: Dict[float, List[int]] = {}
    for used_address, last_use in last_use_by_tensor.values():
        uses_by_address.setdefault(used_address, []).append(last_use)

    last_use_by_address: Dict[float, int] = {}
    unattributable = 0
    for address, uses in uses_by_address.items():
        # A tensor only deallocate calls consumed has no last use to be late against.
        real = [use for use in uses if use > NO_CONSUMER_OPERATION_ID]
        if len(real) == 1:
            last_use_by_address[address] = real[0]
        elif len(real) > 1:
            unattributable += 1
    return AddressLifetimes(last_use_by_address, unattributable)


def _ranked(entry: Decomposition) -> Tuple[bool, float, int]:
    """`compareTotalsDescending`, then lower id: NaN last, since it orders against nothing."""
    total = entry.total_bytes
    if math.isnan(total):
        return (True, 0.0, entry.operation_id)
    return (False, -total, entry.operation_id)


def _composition(entry: Decomposition) -> Tuple[object, ...]:
    # As the app's joined string key: every NaN is one key, and -0 already equals 0.
    return tuple(
        "NaN" if math.isnan(value) else value
        for value in (
            entry.total_bytes,
            entry.circular_buffer_bytes,
            entry.intermediate_tensor_bytes,
            entry.persistent_tensor_bytes,
            entry.stale_tensor_bytes,
        )
    )


def top_compositions(
    entries: Iterable[Decomposition], count: int
) -> List[Tuple[Decomposition, List[int]]]:
    """`getTopL1PeakOperations`: the largest, one per distinct composition.

    Repeated layers are byte-identical, so each composition is kept once, with the
    later operations that repeat it.
    """
    by_composition: Dict[Tuple[object, ...], Tuple[Decomposition, List[int]]] = {}
    for entry in sorted(entries, key=_ranked):
        key = _composition(entry)
        if key in by_composition:
            by_composition[key][1].append(entry.operation_id)
        else:
            by_composition[key] = (entry, [])
    return list(by_composition.values())[:count]


__all__ = [
    "DEFAULT_BANK_COUNT",
    "AddressLifetimes",
    "Decomposition",
    "L1PeakResult",
    "Precision",
    "ReplayDeadlineError",
    "ReplayTooCostlyError",
    "Resident",
    "ResidentKind",
    "build_l1_peak",
    "resolve_address_lifetimes",
    "top_compositions",
]
