# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The circular buffers each device operation in an operation's captured graph allocated. #2185

A port of the circular-buffer half of `processMemoryAllocations`
(`src/functions/processMemoryAllocations.ts`), with `createCbSlotKeys` and `cbDeviceKey`
(`src/functions/cbDeviceSlots.ts`) and `getCoresInRangeList` (`src/functions/math.ts`),
and of the modal's `sortDeviceOperationsByBufferDeallocation`
(`src/model/OperationDetails.ts`), which orders the graph that walk reads; mirror a
change there. It reads nodes as `captured_graph.parse_graph` gives them, with an
older capture's `counter` already renamed to `id`, as the app's are by fetch time.

`circular_buffer_allocations` ports `getCircularBufferAllocations`
(`src/functions/allocationSizes.ts`), the allocation-size histogram's count, held to it
by the `circularBufferAllocationsParity` golden. #2460
"""

import math
import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import (
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
)

from ttnn_visualizer.agent.bounds import MAX_DETAILED_LIMIT, MAX_LIMIT, cut_text
from ttnn_visualizer.agent.js_values import (
    MISSING,
    Missing,
    NumberValue,
    js_max,
    js_number,
    js_parse_int,
    js_template,
)
from ttnn_visualizer.agent.operations import BUFFER_SIZE_UNIT
from ttnn_visualizer.agent.scope_outcomes import ScopeClose, scope_closes

# `SINGLE_DEVICE_KEY`: a graph with no device dimension accumulates into one bucket.
SINGLE_DEVICE_KEY = "single"
# The bucket for circular buffers whose `core_range_set` resolves to no cores.
UNATTRIBUTED_CORE = "?"
# A `core_range_set` listed past this is cut; `core_count` still counts the whole of it.
# Blackhole captures list every core as its own rectangle, which runs to 1,300 characters
# on a 32-device capture, and 100 rows of those would pass the answer budget.
MAX_CORE_RANGE_SET_CHARS = 200

CIRCULAR_BUFFERS_NOTE = (
    "From the operation's captured graph, as the app's per-core CB view reads it: one "
    "entry per device operation that allocated circular buffers. Sizes are bytes on "
    "each core of a buffer's range, in bytes_per_bank as l1_peak's and allocations' L1 "
    "figures are, since an L1 bank is one core's L1; allocations leave circular "
    "buffers out. A mesh records each "
    "circular buffer once per device; those copies are one row whose device_count "
    "says how many devices allocated it, and a device operation each device ran with "
    "the same buffers is one entry with its own device_count. So "
    "circular_buffer_count counts buffers, not their copies; a device operation run "
    "twice on one device is two entries. A globally allocated circular buffer is a view "
    "onto an L1 tensor already counted, so it adds no L1. max_bytes_per_core is the "
    "largest circular-buffer total on any one core; a circular buffer whose core range "
    "is empty is counted in unattributed_bytes instead. core_range_set lists inclusive "
    "core rectangles and core_count counts the distinct cores they cover; past "
    f"{MAX_CORE_RANGE_SET_CHARS} characters it is cut, and core_range_set_full_length "
    "gives its length. A graph records a program's circular buffers only at its "
    "first launch: a relaunch from the program cache frees and allocates none, so a "
    "device operation that freed but recorded no buffers is counted under "
    "unrecorded_device_operations, not as one that used none. Buffers missing from "
    "their device operation's snapshot, because a later launch freed them before the "
    "failed scope holding them closed, a later run of that operation's buffers "
    "replaced it, or the graph was cut off mid-launch after it, are counted in "
    "unlisted_circular_buffer_count, once per device section, not listed. At most "
    f"{MAX_LIMIT} rows are listed, {MAX_DETAILED_LIMIT} when include is set; the "
    "counts cover them all."
)

_FUNCTION_START = "function_start"
_FUNCTION_END = "function_end"
_ALLOCATE = "circular_buffer_allocate"
_DEALLOCATE_ALL = "circular_buffer_deallocate_all"

# ASCII, as JavaScript's `\d` is; Python's would also match other scripts' digits.
_CORE_RANGE_RECT_RE = re.compile(r"\[([^\]]+)\]")
_CORE_COORD_RE = re.compile(r"\(x=(\d+),y=(\d+)\)|(\d+)-(\d+)", re.ASCII)


@lru_cache(maxsize=4096)
def _cores_in_range_text(range_set: str) -> Tuple[Tuple[int, int], ...]:
    cores: Dict[Tuple[int, int], None] = {}
    for rect in _CORE_RANGE_RECT_RE.finditer(range_set):
        corners: List[Tuple[int, int]] = []
        for match in _CORE_COORD_RE.finditer(rect.group(1)):
            if match.group(1) is not None:
                corners.append((int(match.group(1)), int(match.group(2))))
            else:
                corners.append((int(match.group(3)), int(match.group(4))))
            if len(corners) == 2:
                break
        if len(corners) != 2:
            continue
        (ax, ay), (bx, by) = corners
        for x in range(min(ax, bx), max(ax, bx) + 1):
            for y in range(min(ay, by), max(ay, by) + 1):
                cores.setdefault((x, y), None)
    return tuple(cores)


def cores_in_range(range_set: object) -> Tuple[Tuple[int, int], ...]:
    """`getCoresInRangeList`: the distinct (x, y) cores a `core_range_set` covers.

    Reads `{[(x=0,y=0) - (x=7,y=7)]}` and `{[0-0 - 7-7]}`, unions of rectangles, and
    `{}`. Not a string is no cores; the app would throw, and no capture emits one.
    """
    if not isinstance(range_set, str):
        return ()
    return _cores_in_range_text(range_set)


def _normalised_device_id(device_id: object) -> Optional[float]:
    """`normaliseDeviceId`: a finite `Number(device_id)`, else None."""
    if isinstance(device_id, Missing) or device_id is None or device_id == "":
        return None
    number = js_number(device_id)
    return number if math.isfinite(number) else None


def _device_key(device_id: object) -> str:
    """`cbDeviceKey`."""
    normalised = _normalised_device_id(device_id)
    return SINGLE_DEVICE_KEY if normalised is None else js_template(normalised)


def _slot_keys() -> Callable[[str, str], str]:
    """`createCbSlotKeys`: a same-device repeat gets its own slot, not a fold."""
    repeats: Dict[str, int] = {}

    def slot(identity: str, device_key: str) -> str:
        repeat_key = f"{identity}|{device_key}"
        repeat = repeats.get(repeat_key, 0) + 1
        repeats[repeat_key] = repeat
        return f"{identity}|{repeat}"

    return slot


def _is_globally_allocated(value: object) -> bool:
    # `rawGlobalFlag === '1' || rawGlobalFlag === 1`; a boolean is neither.
    if isinstance(value, bool):
        return False
    return value == "1" or (isinstance(value, (int, float)) and value == 1)


def _node_id(node: Dict) -> object:
    return node.get("id", MISSING)


def _defined(value: object) -> object:
    return None if isinstance(value, Missing) else value


@dataclass
class CircularBufferRow:
    """`CBAllocationSummary`, without the expanded `cores`."""

    node_id: object
    address: NumberValue
    # Per core.
    size: NumberValue
    core_count: int
    core_range_set: object
    allocate_operation_id: object
    allocate_operation_name: object
    globally_allocated: bool
    device_count: int
    # Not in the app's summary: the devices `device_count` counts, for `fold_devices`.
    device_keys: FrozenSet[str] = frozenset()


@dataclass
class Snapshot:
    """`CBPressureSnapshot`, keyed by the `function_start` id it was taken for."""

    operation_id: object
    # The scope's name, which the app reads from its stack rather than the snapshot.
    name: object
    by_core: Dict[str, NumberValue]
    max_bytes: NumberValue
    unattributed_bytes: NumberValue
    allocations: List[CircularBufferRow]


@dataclass
class Launch:
    """A device operation's scope that freed circular buffers, as a launch does first.

    The app lists no row for one that then allocated none. It says so beside the circular
    buffers switch instead, by a finer rule: `getCircularBufferNote`
    (`src/functions/circularBufferNote.ts`).
    """

    operation_id: object
    name: object
    # The devices its frees name, for folding a mesh's per-device scopes.
    device_keys: Set[str] = field(default_factory=set)


@dataclass
class Summary:
    # In the order `cbPressureByOpId` holds them: first set, last value.
    snapshots: List[Snapshot] = field(default_factory=list)
    # The innermost `function_start` of every allocation, which is the snapshot the
    # app reads beside its rows.
    allocating_operation_ids: Set[object] = field(default_factory=set)
    # In the order they first freed.
    launches: List[Launch] = field(default_factory=list)
    # Buffers missing from the last snapshot of the scope that allocated them: a later
    # launch's free-all releasing a failed launch's buffers before its scope closes, a
    # later run of the scope's buffers that replaced it, or a later run that a graph cut
    # off mid-launch never snapshots. Not in the app, which drops them silently. #2218
    unlisted_count: int = 0

    def unrecorded(self) -> List[Launch]:
        """The launches that recorded no circular buffers: most are a cached program's
        relaunch, which a graph records no buffers for."""
        return [
            launch
            for launch in self.launches
            if launch.operation_id not in self.allocating_operation_ids
        ]


@dataclass
class _Scope:
    id: object
    name: object


@dataclass
class _Live:
    row: CircularBufferRow
    device_keys: Set[str]


def summarise(nodes: Sequence[object]) -> Summary:
    """The circular-buffer snapshots `processMemoryAllocations` builds, as `cbPressureByOpId`.

    Every snapshot is kept, including the copies each enclosing scope takes of the same
    live buffers at its `function_end`; `select_read` keeps the ones the app shows.
    """
    snapshots: Dict[object, Snapshot] = {}
    allocating: Set[object] = set()
    launches: Dict[object, Launch] = {}
    # By scope, the buffers its snapshot holds; a later snapshot replaces both.
    listed: Dict[object, Set[int]] = {}
    allocated: List[_Live] = []
    scopes: List[_Scope] = []
    bytes_by_device_core: Dict[str, NumberValue] = {}
    unattributed_by_device: Dict[str, NumberValue] = {}
    live: List[_Live] = []
    live_by_slot: Dict[str, _Live] = {}
    slot_of = _slot_keys()

    def snapshot(scope: _Scope) -> None:
        if not live and not bytes_by_device_core and not unattributed_by_device:
            return
        by_core: Dict[str, NumberValue] = {}
        max_bytes: NumberValue = 0
        for key, size in bytes_by_device_core.items():
            core = key[key.index("|") + 1 :]
            per_core = js_max(by_core.get(core, 0), size)
            by_core[core] = per_core
            if per_core > max_bytes:
                max_bytes = per_core
        unattributed: NumberValue = 0
        for size in unattributed_by_device.values():
            unattributed = js_max(unattributed, size)
        if unattributed_by_device:
            by_core[UNATTRIBUTED_CORE] = unattributed
        # Copied, because a later device still bumps a live row's count.
        snapshots[scope.id] = Snapshot(
            scope.id,
            _defined(scope.name),
            by_core,
            max_bytes,
            unattributed,
            [
                replace(entry.row, device_keys=frozenset(entry.device_keys))
                for entry in live
            ],
        )
        listed[scope.id] = {id(entry) for entry in live}

    closes_by_index, closes_at_end, _ = scope_closes(nodes)

    def close_scope(close: ScopeClose) -> None:
        # A scope a failed launch left open takes what is live only when it allocated
        # some of it: a later scope's free-all can have left that scope's own. #2099
        _, end_index = close
        ending = scopes[-1] if scopes else None
        if (
            ending is not None
            and live
            and ending.id not in snapshots
            and (
                end_index is not None
                or any(
                    entry.row.allocate_operation_id == _defined(ending.id)
                    for entry in live
                )
            )
        ):
            snapshot(ending)
        if scopes:
            scopes.pop()

    # The app's loop starts past the first node, which a capture makes `capture_start`.
    for index, node in enumerate(nodes[1:], start=1):
        if not isinstance(node, dict):
            continue
        node_type = node.get("node_type")
        raw_params = node.get("params")
        params: Dict = raw_params if isinstance(raw_params, dict) else {}

        if node_type == _FUNCTION_START:
            for close in closes_by_index.get(index, []):
                close_scope(close)
            scopes.append(_Scope(_node_id(node), params.get("name", MISSING)))
        current = scopes[-1] if scopes else None

        if node_type == _ALLOCATE and isinstance(raw_params, dict):
            if current is not None:
                allocating.add(current.id)
            size = js_parse_int(params.get("size", MISSING))
            range_set = params.get("core_range_set", MISSING)
            cores = cores_in_range(range_set)
            globally_allocated = _is_globally_allocated(
                params.get("globally_allocated")
            )
            device_key = _device_key(params.get("device_id", MISSING))
            if not globally_allocated:
                if not cores:
                    unattributed_by_device[device_key] = (
                        unattributed_by_device.get(device_key, 0) + size
                    )
                else:
                    for x, y in cores:
                        key = f"{device_key}|{x},{y}"
                        bytes_by_device_core[key] = (
                            bytes_by_device_core.get(key, 0) + size
                        )

            address = js_parse_int(params.get("address", MISSING))
            identity = "|".join(
                js_template(part)
                for part in (
                    current.id if current is not None else MISSING,
                    address,
                    size,
                    range_set,
                    globally_allocated,
                )
            )
            slot = slot_of(identity, device_key)
            existing = live_by_slot.get(slot)
            if existing is not None:
                existing.device_keys.add(device_key)
                existing.row.device_count = len(existing.device_keys)
            else:
                entry = _Live(
                    CircularBufferRow(
                        node_id=_defined(_node_id(node)),
                        address=address,
                        size=size,
                        core_count=len(cores),
                        core_range_set=_defined(range_set),
                        allocate_operation_id=(
                            _defined(current.id) if current is not None else None
                        ),
                        allocate_operation_name=(
                            _defined(current.name) if current is not None else None
                        ),
                        globally_allocated=globally_allocated,
                        device_count=1,
                    ),
                    {device_key},
                )
                live.append(entry)
                allocated.append(entry)
                live_by_slot[slot] = entry

        if node_type == _DEALLOCATE_ALL:
            if current is not None:
                launch = launches.setdefault(
                    current.id, Launch(current.id, _defined(current.name))
                )
                launch.device_keys.add(_device_key(params.get("device_id", MISSING)))
            # The innermost open scope's, when it allocated one: a capture frees before
            # it allocates, so otherwise these are the previous scope's, which its
            # `function_end` already snapshotted.
            if current is not None and any(
                entry.row.allocate_operation_id == _defined(current.id)
                for entry in live
            ):
                snapshot(current)
            bytes_by_device_core.clear()
            unattributed_by_device.clear()
            live = []
            live_by_slot = {}
            slot_of = _slot_keys()

        if node_type == _FUNCTION_END:
            # A scope that closes with buffers still live is attributed them, unless a
            # `circular_buffer_deallocate_all` already snapshotted it.
            for close in closes_by_index.get(index, []):
                close_scope(close)

    for close in closes_at_end:
        close_scope(close)

    # A missing owner id is None here, so `listed`'s raw keys match every owner that
    # is checked.
    unlisted_count = sum(
        entry.row.allocate_operation_id is not None
        and id(entry) not in listed.get(entry.row.allocate_operation_id, ())
        for entry in allocated
    )
    return Summary(
        list(snapshots.values()),
        allocating,
        list(launches.values()),
        unlisted_count,
    )


def _node_type(node: object) -> object:
    return node.get("node_type") if isinstance(node, dict) else None


def _scope_key(scopes: List[Dict]) -> object:
    # `-1` outside any scope, as the app keys it; an id-less scope is `undefined`.
    return _node_id(scopes[-1]) if scopes else -1


def _walk_scopes(
    nodes: Sequence[object],
) -> Iterator[Tuple[int, object, List[Dict]]]:
    """Each node with its index and the scopes open at it, innermost last: its own
    closes applied first and a start pushed, where `scope_closes` puts them. #2099"""
    scopes: List[Dict] = []
    closes = scope_closes(nodes)
    for index, node in enumerate(nodes):
        for _ in closes.closes_by_index.get(index, []):
            scopes.pop()
        if _node_type(node) == _FUNCTION_START and isinstance(node, dict):
            scopes.append(node)
        yield index, node, scopes


def sort_by_buffer_deallocation(nodes: Sequence[object]) -> List[object]:
    """`OperationDetails.sortDeviceOperationsByBufferDeallocation`: the order the modal
    walks a graph in, which `operation_circular_buffers` therefore reads too. #2218

    Each scope's last free-all is moved to after every run of circular buffers the
    scope allocates that another node follows, so a launch's own free snapshots its
    buffers even when its scope never closes, as a failed launch's does in a capture
    written before tt-metal #53041. A scope that allocated none loses its free-all,
    so launches are read from the raw order. Scopes close where `scope_closes` closes
    them, each pass in its own nodes, as the app's do. #2099
    """
    free_all_by_scope: Dict[object, object] = {}
    kept: List[object] = []
    for _, node, scopes in _walk_scopes(nodes):
        if _node_type(node) == _DEALLOCATE_ALL:
            free_all_by_scope[_scope_key(scopes)] = node
        else:
            kept.append(node)

    ordered: List[object] = []
    for index, node, scopes in _walk_scopes(kept):
        ordered.append(node)
        if _node_type(node) == _ALLOCATE and index + 1 < len(kept):
            free_all = free_all_by_scope.get(_scope_key(scopes))
            if free_all is not None and _node_type(kept[index + 1]) != _ALLOCATE:
                ordered.append(free_all)
    return ordered


def select_read(summary: Summary) -> List[Snapshot]:
    """The snapshots the app shows: those of a scope that allocated circular buffers.

    The app reads `cbPressureByOpId` only at a circular buffer's row, for its innermost
    `function_start` (`DeviceOperationsFullRender.tsx`). An enclosing scope's snapshot
    repeats its child's buffers and is never read; across 49 local captures those are
    three in four. Held by `test_agent_circular_buffers.py`, not the shared golden: the
    app's lookup is inline in a component, not a function the golden can replay.
    """
    return [
        snapshot
        for snapshot in summary.snapshots
        if snapshot.operation_id in summary.allocating_operation_ids
    ]


def _devices(snapshot: Snapshot) -> FrozenSet[str]:
    return frozenset().union(*(row.device_keys for row in snapshot.allocations))


def _row_key(row: CircularBufferRow) -> Tuple[str, ...]:
    # Rendered, so rows of mixed types still sort.
    return tuple(
        js_template(part)
        for part in (
            row.address,
            row.size,
            row.core_range_set,
            row.globally_allocated,
        )
    )


def _signature(snapshot: Snapshot) -> Tuple[object, ...]:
    # Sorted: devices can allocate the same buffers in a different order.
    return (snapshot.name, tuple(sorted(map(_row_key, snapshot.allocations))))


_Item = TypeVar("_Item")


def _first_fit(
    items: Sequence[_Item],
    key: Callable[[_Item], object],
    devices: Callable[[_Item], FrozenSet[str]],
) -> List[List[_Item]]:
    """Group items of one key on disjoint devices, each into the earliest group that
    has none of its devices, so launch-major and device-major orders group alike."""
    groups: List[List[_Item]] = []
    open_groups: Dict[object, List[Tuple[List[_Item], Set[str]]]] = {}
    for item in items:
        item_devices = devices(item)
        candidates = open_groups.setdefault(key(item), [])
        for group, taken in candidates:
            if not taken & item_devices:
                group.append(item)
                taken |= item_devices
                break
        else:
            group = [item]
            groups.append(group)
            candidates.append((group, set(item_devices)))
    return groups


def fold_devices(snapshots: Sequence[Snapshot]) -> List[Snapshot]:
    """One entry for a device operation each device of a mesh ran with the same buffers.

    The app folds a mesh's copies of a buffer only within one scope. Most mesh captures
    give each device a scope of its own -- 12 of the 13 local ones, all but the newest
    -- so the app lists the same device operation once per device, and a count over
    its sections multiplies by the device count. This folds those sections as the app
    folds rows: same name and same buffers, in any order, on devices none of them
    shares. Not in the app, so not in the shared golden. A
    repeat on a device already in the entry is a real second launch and stays its own
    entry, as one-device captures repeat a program inside one operation.
    """
    folded: List[Snapshot] = []
    for first, *others in _first_fit(snapshots, _signature, _devices):
        merged = list(first.allocations)
        # Paired by key, in the entry's order; equal signatures make it one-to-one.
        order = sorted(range(len(merged)), key=lambda index: _row_key(merged[index]))
        for other in others:
            for index, row in zip(order, sorted(other.allocations, key=_row_key)):
                devices = merged[index].device_keys | row.device_keys
                merged[index] = replace(
                    merged[index], device_keys=devices, device_count=len(devices)
                )
        folded.append(replace(first, allocations=merged))
    return folded


def _unrecorded_by_name(
    launches: Sequence[Launch],
) -> Tuple[int, List[Dict[str, object]]]:
    """How many unrecorded launches there are, and them by name: a mesh's per-device
    scopes folded as `fold_devices` folds sections, in the order each name first
    launched."""
    launch_counts: Dict[str, int] = {}
    devices_by_name: Dict[str, Set[str]] = {}
    names: Dict[str, object] = {}
    for group in _first_fit(
        launches,
        lambda launch: js_template(launch.name),
        lambda launch: frozenset(launch.device_keys),
    ):
        key = js_template(group[0].name)
        names.setdefault(key, group[0].name)
        launch_counts[key] = launch_counts.get(key, 0) + 1
        devices = devices_by_name.setdefault(key, set())
        for launch in group:
            devices |= launch.device_keys
    return sum(launch_counts.values()), [
        {
            "name": name,
            "launch_count": launch_counts[key],
            "device_count": len(devices_by_name[key]),
        }
        for key, name in names.items()
    ]


def _figure(value: NumberValue) -> Optional[NumberValue]:
    # JSON holds no NaN; a size no capture writes reads as unknown.
    return value if math.isfinite(value) else None


def response(
    snapshots: Sequence[Snapshot],
    unrecorded: Sequence[Launch] = (),
    limit: int = MAX_LIMIT,
    unlisted_count: int = 0,
) -> Dict[str, object]:
    """`operation_detail`'s `circular_buffers`, with at most `limit` rows listed."""
    remaining = limit
    device_operations: List[Dict[str, object]] = []
    for snapshot in snapshots:
        if remaining <= 0:
            break
        rows = snapshot.allocations[:remaining]
        remaining -= len(rows)
        device_operations.append(
            {
                "name": snapshot.name,
                "device_count": len(_devices(snapshot)),
                "circular_buffer_count": len(snapshot.allocations),
                "max_bytes_per_core": _figure(snapshot.max_bytes),
                "unattributed_bytes": _figure(snapshot.unattributed_bytes),
                "circular_buffers": [
                    {
                        "address": _figure(row.address),
                        "size_per_core": _figure(row.size),
                        **cut_text(
                            "core_range_set",
                            row.core_range_set,
                            MAX_CORE_RANGE_SET_CHARS,
                        ),
                        "core_count": row.core_count,
                        "device_count": row.device_count,
                        "globally_allocated": row.globally_allocated,
                    }
                    for row in rows
                ],
            }
        )
    rows_total = sum(len(snapshot.allocations) for snapshot in snapshots)
    unrecorded_count, unrecorded_by_name = _unrecorded_by_name(unrecorded)
    result: Dict[str, object] = {
        "circular_buffer_count": rows_total,
        "globally_allocated_count": sum(
            row.globally_allocated
            for snapshot in snapshots
            for row in snapshot.allocations
        ),
        "device_operation_count": len(snapshots),
        "device_operations": device_operations,
        "unrecorded_launch_count": unrecorded_count,
        "unrecorded_device_operations": unrecorded_by_name[:MAX_LIMIT],
        "unlisted_circular_buffer_count": unlisted_count,
        "size_unit": BUFFER_SIZE_UNIT,
        "note": CIRCULAR_BUFFERS_NOTE,
    }
    if rows_total > limit or len(unrecorded_by_name) > MAX_LIMIT:
        result["truncated"] = True
    return result


def operation_circular_buffers(
    nodes: Sequence[object], limit: int = MAX_LIMIT
) -> Dict[str, object]:
    """The circular buffers an operation's captured graph allocated, as the app shows
    them but with a mesh's per-device sections folded, with at most `limit` listed.

    Snapshots are read in the modal's order; launches in the raw one, since the sort
    drops the free-all of a scope that allocated nothing.
    """
    summary = summarise(sort_by_buffer_deallocation(nodes))
    return response(
        fold_devices(select_read(summary)),
        summarise(nodes).unrecorded(),
        limit,
        summary.unlisted_count,
    )


def _graph_node_address(params: Dict) -> Optional[float]:
    """`getGraphNodeAddress`: null or absent is none, which `Number` would read as 0."""
    value = params.get("address", MISSING)
    if isinstance(value, Missing) or value is None:
        return None
    address = js_number(value)
    return address if math.isfinite(address) else None


def _is_global_view(params: Dict) -> bool:
    """`isGloballyAllocatedCircularBuffer`, `Number(flag) === 1`, which reads `true`,
    `"1.0"` and `" 1"` as set, where `processMemoryAllocations`' check does not."""
    return js_number(params.get("globally_allocated", MISSING)) == 1


def circular_buffer_allocations(nodes: Sequence[object]) -> List[Tuple[float, float]]:
    """`getCircularBufferAllocations` for one operation's graph: the `(address, size)`
    of each circular buffer it counts, in graph order. #2460

    A mesh records one node per device for a circular buffer; they fold to one, while a
    repeat on one device is a second allocation, as Operation details counts them.
    """
    allocations: List[Tuple[float, float]] = []
    slot_of = _slot_keys()
    counted: Set[str] = set()
    scope_id: object = None
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_type = node.get("node_type")
        if node_type == _FUNCTION_START:
            scope_id = _node_id(node)
            continue
        params = node.get("params")
        if node_type != _ALLOCATE or not isinstance(params, dict):
            continue
        address = _graph_node_address(params)
        size = js_number(params.get("size", MISSING))
        if (
            _is_global_view(params)
            or address is None
            or not (math.isfinite(size) and size >= 1)
        ):
            continue
        identity = "|".join(
            js_template(value)
            for value in (
                scope_id,
                address,
                size,
                params.get("core_range_set", MISSING),
            )
        )
        slot = slot_of(identity, _device_key(params.get("device_id", MISSING)))
        if slot in counted:
            continue
        counted.add(slot)
        allocations.append((address, size))
    return allocations


__all__ = [
    "CIRCULAR_BUFFERS_NOTE",
    "MAX_CORE_RANGE_SET_CHARS",
    "SINGLE_DEVICE_KEY",
    "CircularBufferRow",
    "Launch",
    "Snapshot",
    "Summary",
    "circular_buffer_allocations",
    "cores_in_range",
    "fold_devices",
    "operation_circular_buffers",
    "response",
    "select_read",
    "sort_by_buffer_deallocation",
    "summarise",
]
