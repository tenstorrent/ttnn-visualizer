# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Parity between the agent's ports and the app's TypeScript they restate. #2154

The agent restates `parseAllocationFailure.ts`, `scopeOutcomes.ts`, `getDramFallbacks.ts`,
`resolveAddressLifetimes`, `l1PeakDecomposition.ts` and the circular-buffer half of
`processMemoryAllocations.ts` (#2185) in Python. This test feeds the ports
a seeded matrix of inputs and writes their answers to a golden file, and
`tests/agentFailureParity.spec.ts` asserts the app's functions give the same answers. A
change on either side then fails a test instead of drifting.

    pnpm run agent:parity-golden    <- regenerates tests/data/agentFailureParity.json
"""

import dataclasses
import math
import random
from functools import partial
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Tuple

import pytest
from ttnn_visualizer.agent import (
    allocation_failures,
    circular_buffers,
    dram_fallbacks,
    failures,
    l1_peak,
)
from ttnn_visualizer.agent.scope_outcomes import failed_device_operation_names
from ttnn_visualizer.models import Buffer, BufferType
from ttnn_visualizer.tests.allocation_failure_messages import (
    CIRCULAR_BUFFER_MESSAGES,
    core_range_past,
)
from ttnn_visualizer.tests.captured_graphs import CORE_RANGE_SET, CapturedGraph
from ttnn_visualizer.tests.parity_golden import Golden, round_trip

GOLDEN = Golden("agentFailureParity", __file__)
_SEED = 2154


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


def _camel_keys(entry: Dict) -> Dict:
    return {_camel(key): value for key, value in entry.items()}


def _messages() -> List[str]:
    """Every allocation failure kind and figure branch, some wrapped as tt-metal stores them."""
    messages: List[str] = []
    for buffer_type in ("L1", "L1_SMALL", "DRAM", "UNKNOWN"):
        for per_bank, bank, figures in (
            (819200, 1382720, None),
            (2000000, 1382720, None),
            (2000000, 1382720, (1000, 1381720, 1381720)),
            (819200, 1382720, (1000000, 382720, 300000)),
            (819200, 1382720, (300000, 1082720, 300000)),
            (819200, 1382720, (563520, 819200, 300000)),
            (819200, 1382720, (300000, 1082720, 900000)),
            (819200, 1382720, (563520, 819200, 819200)),
        ):
            request = per_bank * 4
            plain = (
                f"Out of Memory: Not enough space to allocate {request} B {buffer_type} "
                f"buffer across 4 banks, where each bank needs to store {per_bank} B, but "
                "bank size is "
            )
            if figures is None:
                messages += [plain + f"only {bank} B", plain + f"{bank} B"]
                continue
            allocated, free, largest = figures
            stats = (
                f"(allocated: {allocated} B, free: {free} B, largest free block: "
                f"{largest} B)"
            )
            messages.append(plain + f"{bank} B {stats}")
            dependencies = (
                "Out of Memory: Not enough space after considering dependencies to "
                f"allocate {request} B {buffer_type} across 4 banks ({per_bank} B per "
                f"bank), bank size is {bank} B {stats}"
            )
            messages.append(dependencies)
            for placeable, largest_placeable in ((0, 0), (900000, 819200)):
                messages.append(
                    f"{dependencies}. After subtracting 1 dependency range(s) and 2 "
                    f"additional occupied range(s), {placeable} B remained placeable "
                    f"across 2 window(s), largest {largest_placeable} B"
                )
    # A gap that is not a whole KiB, and the lowest address, beside the usual case.
    messages += [
        f"Out of Memory: Cannot allocate at an address below 1048576. Allocation at {at}"
        for at in (1015808, 1000000, 0)
    ]
    messages += [
        "Statically allocated circular buffers on core range [(x=0,y=0) - (x=7,y=7)] "
        "grow to 1600000 B which is beyond max L1 size of 1499136 B",
        "Statically allocated circular buffers in program 166 clash with L1 buffers on "
        "core range [(x=0,y=0) - (x=4,y=7)]. L1 buffer allocated at 600256 and static "
        "circular buffer region ends at 621824",
        "Operation 'ttnn.add' started but never completed (likely crashed)",
        "Out of Memory: a message this app does not know",
        "",
    ]
    # The stored message wraps the text in a TT_FATAL header and a backtrace.
    return [
        (
            f"TT_FATAL @ bank_manager.cpp:123: false\ninfo:\n{message}\nbacktrace:\n --- f()"
            if index % 3 == 0
            else message
        )
        for index, message in enumerate(messages)
    ]


# The byte counts are formatted differently on each side, so a diagnosis's wording is
# compared by which of these fragments, common to both, its sentence carries.
DETAIL_PHRASES = [
    "more than an empty bank holds",
    "could not use it",
    "space reserved by other allocators overlaps it",
    "leave a placeable window",
    "no single block holds",
    "Short by",
    "below the interleaved region",
    "past the end of L1",
    "overlap the L1 buffer at",
]


def _allocation_failure_cases() -> List[Dict]:
    cases = []
    for message in _messages():
        failure = allocation_failures.parse_allocation_failure(message)
        diagnosis = allocation_failures.diagnose(failure) if failure else None
        cases.append(
            {
                "message": message,
                "failure": _camel_keys(failure) if failure else None,
                "reason": diagnosis["reason"] if diagnosis else None,
                "phrases": (
                    [
                        phrase
                        for phrase in DETAIL_PHRASES
                        if phrase in diagnosis["detail"]
                    ]
                    if diagnosis
                    else None
                ),
            }
        )
    return cases


def _listed_allocation_failure_cases() -> List[Dict]:
    """Circular-buffer failures as `GET /api/allocation-failures` lists them, through the
    route's own `listed_failure`, with a core range past its cut, which a parse alone
    never gives; tests/failureResponses.spec.ts reads them. #2195"""
    core_range = core_range_past(failures.MAX_LISTED_CORE_RANGE_CHARS)
    cases = []
    for builder in CIRCULAR_BUFFER_MESSAGES:
        failure = allocation_failures.parse_allocation_failure(
            builder.build(core_range)
        )
        assert failure is not None
        cases.append({"failure": _camel_keys(failures.listed_failure(failure))})
    return cases


_GRAPH_NAMES = ["Matmul", "ttnn.matmul", "Conv2d", "ttnn::to", "(torch) add"]


def _scope(node_type: str, name: str, level: Optional[int] = None, **params) -> Dict:
    node: Dict = {"node_type": node_type, "params": {"name": name, **params}}
    if level is not None:
        node["stacking_level"] = level
    return node


def _curated_graphs() -> List[List[Dict]]:
    """Each scope rule once, since a random graph rarely lands on a boundary."""
    start, end = "function_start", "function_end"
    return [
        # A sibling at the same level closes the scope older tt-metal left open.
        [
            _scope(start, "Matmul", 1),
            _scope(start, "Conv2d", 1),
            _scope(end, "Conv2d"),
            _scope(end, "Matmul"),
        ],
        # A deeper one nests, and so does one in a capture without levels.
        [
            _scope(start, "Matmul", 1),
            _scope(start, "Conv2d", 2),
            _scope(end, "Conv2d"),
            _scope(end, "Matmul"),
        ],
        [
            _scope(start, "Matmul"),
            _scope(start, "Conv2d"),
            _scope(end, "Conv2d"),
            _scope(end, "Matmul"),
        ],
        # An aborted end, an end closing the scopes inside it, one with nothing open, one left open.
        [_scope(start, "Matmul"), _scope(end, "Matmul", aborted="true")],
        [_scope(start, "Matmul"), _scope(start, "Conv2d"), _scope(end, "Matmul")],
        [_scope(end, "Matmul"), _scope(start, "Conv2d")],
        # Nodes with null params, no name or no type.
        [
            {"node_type": start, "params": None},
            {"node_type": start, "params": {}},
            {"params": {"name": "Matmul"}},
            {"node_type": end, "params": None},
        ],
        # A name that is not a string is no name: each end here closes the first start,
        # failing the Matmul open inside it.
        [
            {"node_type": start, "params": {"name": None}},
            _scope(start, "Matmul"),
            {"node_type": end, "params": {"name": 7}},
            _scope(end, "Matmul"),
        ],
        [
            {"node_type": start, "params": {}},
            _scope(start, "Matmul"),
            {"node_type": end, "params": {"name": None}},
            _scope(end, "Matmul"),
        ],
    ]


def _failed_device_operation_cases(rng: random.Random) -> List[Dict]:
    cases = [
        {"nodes": nodes, "failed": failed_device_operation_names(nodes)}
        for nodes in _curated_graphs()
    ]
    for _ in range(80):
        nodes: List[Dict] = []
        levelled = rng.random() < 0.5
        for _ in range(rng.randint(0, 10)):
            if rng.random() < 0.55:
                node: Dict = {
                    "node_type": "function_start",
                    "params": {"name": rng.choice(_GRAPH_NAMES)},
                }
                if levelled and rng.random() < 0.9:
                    node["stacking_level"] = rng.randint(0, 3)
            else:
                node = {
                    "node_type": "function_end",
                    "params": {"name": rng.choice(_GRAPH_NAMES)},
                }
                node["params"].update(
                    rng.choice(
                        [
                            {},
                            {},
                            {"aborted": "true"},
                            {"aborted": True},
                            {"aborted": "false"},
                        ]
                    )
                )
            nodes.append(node)
        cases.append({"nodes": nodes, "failed": failed_device_operation_names(nodes)})
    return cases


def _memory_config(buffer_type: str) -> str:
    return f"MemoryConfig(buffer_type=BufferType::{buffer_type})"


_FALLBACK_ERRORS = [
    "Out of Memory: Not enough space to allocate 32 B L1 buffer across 4 banks, where "
    "each bank needs to store 8 B, but bank size is only 4 B",
    "Out of Memory: Not enough space to allocate 32 B DRAM buffer across 4 banks, where "
    "each bank needs to store 8 B, but bank size is only 4 B",
    "Statically allocated circular buffers on core range [(x=0,y=0) - (x=7,y=7)] grow "
    "to 1600000 B which is beyond max L1 size of 1499136 B",
    "Operation 'ttnn.add' started but never completed (likely crashed)",
    "Out of Memory: Cannot allocate at an address below 1048576. Allocation at 1015808",
]


def _tensor(rng: random.Random, tensor_id: int) -> Dict:
    buffer_type = rng.choice([0, 0, 1, 3, None])
    address = rng.choice([None, 1000, 2000]) if buffer_type is not None else None
    return {
        "id": tensor_id,
        "shape": rng.choice(
            [
                "Shape([1, 32, 32])",
                "Shape([1, 1024])",
                "torch.Size([32, 32])",
                "?",
                "Shape([1 2])",
            ]
        ),
        "address": address,
        "device_id": rng.choice([0, 1]),
        "device_addresses": rng.choice([[], [address], [None, 1000], [1000, 2000]]),
        "buffer_type": buffer_type,
    }


def _fallback_operation(operation: Dict) -> dram_fallbacks.FallbackOperation:
    def tensor(entry: Dict) -> SimpleNamespace:
        buffer_type = entry["buffer_type"]
        return SimpleNamespace(
            **{
                **entry,
                "buffer_type": None if buffer_type is None else BufferType(buffer_type),
            }
        )

    return dram_fallbacks.FallbackOperation(
        id=operation["id"],
        name=operation["name"],
        arguments=[
            (argument["name"], argument["value"]) for argument in operation["arguments"]
        ],
        inputs=[tensor(entry) for entry in operation["inputs"]],  # type: ignore[misc]
        outputs=[tensor(entry) for entry in operation["outputs"]],  # type: ignore[misc]
    )


def _dram(tensor_id: int, address: int = 5000) -> Dict:
    return {
        "id": tensor_id,
        "shape": "Shape([1, 32])",
        "address": address,
        "device_id": 0,
        "device_addresses": [address],
        "buffer_type": 0,
    }


def _l1(tensor_id: int) -> Dict:
    return {**_dram(tensor_id, 6000), "buffer_type": 1}


def _operation(
    operation_id: int,
    name: str,
    outputs: List[Dict],
    error: Optional[str] = None,
    request: Optional[str] = None,
    inputs: Optional[List[Dict]] = None,
) -> Dict:
    return {
        "id": operation_id,
        "name": name,
        "arguments": (
            []
            if request is None
            else [{"name": "memory_config", "value": _memory_config(request)}]
        ),
        "inputs": inputs or [],
        "outputs": outputs,
        "error": None if error is None else {"error_message": error},
    }


def _curated_fallback_runs() -> List[List[Dict]]:
    """Each retry rule once: in the window, at its edge, past it, kept in L1, a CB failure
    with and without an L1 request, an interleaved address-limit failure with and without
    a DRAM request, and a later failure overwriting an earlier one. Then the implicit
    request: a split with an L1 input and none, an L1 output, an explicit request either
    way, an op that doesn't mirror its input, and a retry outranking it."""
    oom_l1, oom_dram, cb = _FALLBACK_ERRORS[0], _FALLBACK_ERRORS[1], _FALLBACK_ERRORS[2]
    below_limit = _FALLBACK_ERRORS[4]
    # Unreadable shapes count as NaN, which equals nothing, so this output is no view.
    unreadable = {**_dram(10), "shape": "Shape([1 2])"}
    view_like = {
        **_operation(1, "ttnn.reshape", [unreadable], request="L1"),
        "inputs": [{**unreadable, "id": 11}],
    }
    # Against an input's 2 at the same address, a count of 3 is no view, so it flags,
    # and an unreadable shape can't rule a view out. A count of 2 may be a view, so it
    # doesn't flag where a NaN would: that holds the trim, not just the regex.
    # JavaScript's `\s` takes a BOM and not U+001C, Python's the reverse.
    shape_whitespace = [
        [
            {
                **_operation(
                    1, "ttnn.reshape", [{**_dram(10), "shape": shape}], request="L1"
                ),
                "inputs": [{**_dram(11), "shape": "Shape([2])"}],
            }
        ]
        for shape in (
            "Shape([1,\ufeff3])",
            "Shape([1,\x1c3])",
            "Shape([\u00a03 ])",
            "Shape([1,\ufeff2])",
            "Shape([\u00a02 ])",
            # A dimension of whitespace alone is dropped, so these count 2 too.
            "Shape([2,\ufeff])",
            "Shape([2,])",
        )
    ]
    # Requests the memory config pattern must read as the backend's does: Python's `$`
    # allows one trailing newline, and its `.` takes `\r`, U+2028 and U+2029 but not
    # `\n`, so a newline inside the parentheses is no request.
    unusual_requests = [
        [
            {
                **_operation(1, "ttnn.matmul", [_dram(12)]),
                "arguments": [{"name": "memory_config", "value": value}],
            }
        ]
        for value in (
            _memory_config("L1") + "\n",
            "MemoryConfig(buffer_type=BufferType::L1,\r)",
            "MemoryConfig(buffer_type=BufferType::L1,\u2028)",
            "MemoryConfig(buffer_type=BufferType::L1,\u2029)",
            "MemoryConfig(buffer_type=BufferType::L1,\n)",
        )
    ]
    # Sized apart from the input, so the outputs are no view of it.
    split_output = {**_dram(20), "shape": "Shape([1, 16])"}
    # One flagged case per mirroring op, so the app's list must equal this one.
    implicit_requests = (
        [
            [_operation(1, name, [split_output], inputs=[_l1(21)])]
            for name in sorted(dram_fallbacks.INPUT_MIRRORING_OPERATIONS)
        ]
        + [
            [_operation(1, name, [split_output], request=request, inputs=inputs)]
            for name, request, inputs in (
                ("ttnn.split", None, [{**_l1(21), "buffer_type": 3}]),
                ("ttnn.split", None, [_dram(21)]),
                ("ttnn.split", None, []),
                ("ttnn.split", "L1", [_l1(21)]),
                ("ttnn.split", "DRAM", [_l1(21)]),
                ("ttnn.concat", None, [_l1(21)]),
                ("ttnn.conv2d", None, [_l1(21)]),
            )
        ]
        + [
            [_operation(1, "ttnn.split", [split_output, _l1(22)], inputs=[_l1(21)])],
            [
                _operation(1, "ttnn.split", [], _FALLBACK_ERRORS[0], inputs=[_l1(21)]),
                _operation(2, "ttnn.split", [split_output], inputs=[_l1(21)]),
            ],
        ]
    )
    return [
        [view_like],
        *implicit_requests,
        *shape_whitespace,
        *unusual_requests,
        [
            _operation(1, "ttnn.matmul", [], oom_l1),
            _operation(2, "ttnn.matmul", [_dram(1)]),
        ],
        [
            _operation(1, "ttnn.matmul", [], oom_l1),
            _operation(2, "ttnn.add", []),
            _operation(3, "ttnn.add", []),
            _operation(4, "ttnn.matmul", [_dram(9)]),
        ],
        [
            _operation(1, "ttnn.matmul", [], oom_l1),
            _operation(2, "ttnn.add", []),
            _operation(3, "ttnn.add", []),
            _operation(4, "ttnn.add", []),
            _operation(5, "ttnn.matmul", [_dram(2)]),
        ],
        [
            _operation(1, "ttnn.matmul", [], oom_l1),
            _operation(2, "ttnn.matmul", [_l1(3)]),
        ],
        [
            _operation(1, "ttnn.matmul", [], oom_dram),
            _operation(2, "ttnn.matmul", [_dram(4)]),
        ],
        [
            _operation(1, "ttnn.conv2d", [], cb, "L1"),
            _operation(2, "ttnn.conv2d", [_dram(5)]),
        ],
        [
            _operation(1, "ttnn.conv2d", [], cb),
            _operation(2, "ttnn.conv2d", [_dram(6)]),
        ],
        [
            _operation(1, "ttnn.matmul", [], oom_l1, "DRAM"),
            _operation(2, "ttnn.matmul", [_dram(7)]),
        ],
        [
            _operation(1, "ttnn.matmul", [], below_limit),
            _operation(2, "ttnn.matmul", [_dram(12)]),
        ],
        [
            _operation(1, "ttnn.matmul", [], below_limit, "DRAM"),
            _operation(2, "ttnn.matmul", [_dram(13)]),
        ],
        [
            _operation(1, "ttnn.matmul", [], oom_l1),
            _operation(2, "ttnn.matmul", [], oom_l1),
            _operation(3, "ttnn.matmul", [_dram(8)], request="L1"),
        ],
    ]


def _dram_fallback_case(operations: List[Dict]) -> Dict:
    failures = {
        operation["id"]: failure
        for operation in operations
        if (
            failure := allocation_failures.parse_allocation_failure(
                (operation["error"] or {}).get("error_message")
            )
        )
    }
    fallbacks = dram_fallbacks.dram_fallbacks(
        [_fallback_operation(operation) for operation in operations], failures
    )
    return {
        "operations": operations,
        "fallbacks": [
            [operation_id, _app_fallback(fallback)]
            for operation_id, fallback in fallbacks.items()
        ],
    }


def _dram_fallback_cases(rng: random.Random) -> List[Dict]:
    cases = [_dram_fallback_case(run) for run in _curated_fallback_runs()]
    tensor_id = 0
    for _ in range(30):
        operations = []
        for operation_id in range(1, rng.randint(2, 6)):
            arguments = [
                {
                    "name": rng.choice(
                        [
                            "memory_config",
                            "output_mem_config",
                            "intermediate_memory_config",
                        ]
                    ),
                    "value": rng.choice(
                        [
                            _memory_config("L1"),
                            _memory_config("DRAM"),
                            _memory_config("L1_SMALL"),
                            "MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED)",
                            "Tensor(MemoryConfig(buffer_type=BufferType::L1))",
                            "tt::tt_metal::" + _memory_config("L1"),
                            None,
                        ]
                    ),
                }
                for _ in range(rng.randint(0, 2))
            ]
            inputs: List[Dict] = []
            outputs: List[Dict] = []
            for side, count in (
                (inputs, rng.randint(0, 2)),
                (outputs, rng.randint(0, 2)),
            ):
                for _ in range(count):
                    tensor_id += 1
                    side.append(_tensor(rng, tensor_id))
            operations.append(
                {
                    "id": operation_id,
                    "name": rng.choice(["ttnn.matmul", "ttnn.conv2d", "ttnn.split"]),
                    "arguments": arguments,
                    "inputs": inputs,
                    "outputs": outputs,
                    "error": (
                        {"error_message": rng.choice(_FALLBACK_ERRORS)}
                        if rng.random() < 0.35
                        else None
                    ),
                }
            )
        cases.append(_dram_fallback_case(operations))
    return cases


def _app_fallback(fallback: Dict) -> Dict:
    entry = _camel_keys(fallback)
    if "requestedBufferType" in entry:
        entry["requestedBufferType"] = BufferType[entry["requestedBufferType"]].value
    return entry


def _lifetime_tensors(operations: List[Dict]):
    for operation in operations:
        for side in ("inputs", "outputs"):
            for tensor in operation[side]:
                buffer_type = tensor["buffer_type"]
                yield (
                    tensor["id"],
                    tensor["address"],
                    None if buffer_type is None else BufferType(buffer_type),
                    tensor["consumers"],
                )


def _address_lifetime_cases(rng: random.Random) -> List[Dict]:
    cases = []
    for _ in range(40):
        count = rng.randint(1, 6)
        names = {
            operation_id: rng.choice(
                ["ttnn.add", "ttnn.deallocate", "TTNN::Deallocate"]
            )
            for operation_id in range(1, count + 1)
        }
        operations = []
        for operation_id in range(1, count + 1):
            tensors = [
                {
                    "id": rng.randint(1, 8),
                    "address": rng.choice([None, 100, 200, 300]),
                    "buffer_type": rng.choice([0, 1, 3, None]),
                    "consumers": sorted(
                        rng.sample(
                            range(1, count + 3), rng.randint(0, min(3, count + 2))
                        )
                    ),
                }
                for _ in range(rng.randint(0, 3))
            ]
            operations.append(
                {
                    "id": operation_id,
                    "name": names[operation_id],
                    "inputs": tensors[:1],
                    "outputs": tensors[1:],
                }
            )
        lifetimes = l1_peak.resolve_address_lifetimes(
            _lifetime_tensors(operations), names
        )
        cases.append(
            {
                "operations": operations,
                "lastUseByAddress": sorted(lifetimes.last_use_by_address.items()),
                "unattributableStaleAddressCount": lifetimes.unattributable_stale_address_count,
            }
        )
    return cases


def _graph_node(rng: random.Random) -> Dict:
    kind = rng.choice(
        [
            "buffer_allocate",
            "buffer_allocate",
            "buffer_deallocate",
            "circular_buffer_allocate",
            "circular_buffer_deallocate_all",
            "function_start",
            "capture_start",
        ]
    )
    if kind in ("function_start", "capture_start"):
        return {
            "node_type": kind,
            "params": None if kind == "capture_start" else {"name": "Op"},
        }
    address = rng.choice(["100", "200", 300, "0x190", None, "abc"])
    if kind == "circular_buffer_allocate":
        return {
            "node_type": kind,
            "params": {
                "address": address,
                "size": rng.choice(["4096", 2048]),
                "globally_allocated": rng.choice(["0", "1", 0]),
            },
        }
    if kind == "circular_buffer_deallocate_all":
        return {"node_type": kind, "params": {}}
    params: Dict = {
        "address": address,
        "type": rng.choice(["L1", "L1_SMALL", "DRAM", "BufferType::L1", "1", "\u00b2"]),
        "size": rng.choice(["65536", 32768]),
        "num_cores": rng.choice(["0", 0, "8", 4]),
    }
    if rng.random() < 0.7:
        params["max_size_per_bank"] = rng.choice(["1024", 2048, "512"])
    return {"node_type": kind, "params": params}


def _snapshot_buffers(snapshot: Dict[int, List[Dict]]) -> Dict[int, List[Buffer]]:
    return {
        operation_id: [
            Buffer(
                operation_id, 0, entry["address"], entry["size"], entry["buffer_type"]
            )
            for entry in buffers
        ]
        for operation_id, buffers in snapshot.items()
    }


def _app_decomposition(entry: l1_peak.Decomposition) -> Dict:
    return {
        "operationId": entry.operation_id,
        # A bank count of 0 splits over no banks, so these can be NaN or Infinity.
        "totalBytes": _json_number(entry.total_bytes),
        "circularBufferBytes": _json_number(entry.circular_buffer_bytes),
        "intermediateTensorBytes": _json_number(entry.intermediate_tensor_bytes),
        "persistentTensorBytes": _json_number(entry.persistent_tensor_bytes),
        "staleTensorBytes": _json_number(entry.stale_tensor_bytes),
        "precision": entry.precision.value,
        "contributors": [
            {
                "address": resident.address,
                "bytes": _json_number(resident.bytes),
                "kind": resident.kind.value,
                "lastUsedByOperationId": resident.last_used_by_operation_id,
            }
            for resident in entry.contributors
        ],
        "reconciledAwayCount": entry.reconciled_away_count,
    }


def _graph_readers(
    operations: List[Dict],
) -> List[Tuple[int, Callable[[], List[Dict]]]]:
    """`build_l1_peak`'s input: each operation's id, and a callable reading its graph."""
    return [
        (operation["id"], partial(list, operation["device_operations"]))
        for operation in operations
    ]


def _l1_peak_case(
    operations: List[Dict],
    snapshot: Dict[int, List[Dict]],
    last_use: Dict[float, int],
    bank_count: Optional[int],
    capacity: Optional[int],
) -> Dict:
    result = l1_peak.build_l1_peak(
        _graph_readers(operations),
        _snapshot_buffers(snapshot),
        last_use,
        bank_count=bank_count,
        capacity_bytes=capacity,
        # The app keeps every operation's residents; the tool keeps only the peak's.
        keep_contributors=True,
    )
    return {
        "operations": operations,
        "snapshot": sorted(snapshot.items()),
        "lastUseByAddress": sorted(last_use.items()),
        "bankCount": bank_count,
        "capacityBytes": capacity,
        "result": {
            "byOperationId": [
                [operation_id, _app_decomposition(entry)]
                for operation_id, entry in result.by_operation_id.items()
            ],
            "peakOperationId": result.peak.operation_id if result.peak else None,
            "reconciledAwayCount": result.reconciled_away_count,
            "capacityBytes": result.capacity_bytes,
            "exceedsCapacity": result.exceeds_capacity,
        },
    }


def _l1_peak_cases(rng: random.Random) -> List[Dict]:
    allocate: Dict = {
        "node_type": "buffer_allocate",
        "params": {"address": "100", "type": "L1", "size": "1000", "num_cores": "1"},
    }
    free = {
        "node_type": "buffer_deallocate",
        "params": {"address": "100", "type": "L1"},
    }
    # `allocate` with no core count, so a bank count splits it.
    allocation_by_size = {
        size: {
            **allocate,
            "params": {**allocate["params"], "size": size, "num_cores": "0"},
        }
        for size in ("1000", "0")
    }
    # Two operations sharing an id share their intermediates, as `findIntermediates` keys them.
    cases = [
        _l1_peak_case(
            [
                {"id": 1, "device_operations": [allocate, free]},
                {"id": 1, "device_operations": [allocate]},
            ],
            {},
            {},
            64,
            None,
        ),
        # Every memory node with null params, which the replay skips.
        _l1_peak_case(
            [
                {
                    "id": 1,
                    "device_operations": [
                        {"node_type": node_type, "params": None}
                        for node_type in (
                            "buffer_allocate",
                            "buffer_deallocate",
                            "circular_buffer_allocate",
                            "circular_buffer_deallocate_all",
                        )
                    ],
                }
            ],
            {},
            {},
            64,
            None,
        ),
        # Figures as `Number` reads them: after JavaScript's whitespace but not Python's,
        # and never with an underscore, which Python's `int(…, 0)` takes.
        _l1_peak_case(
            [
                {
                    "id": 1,
                    "device_operations": [
                        {
                            "node_type": "buffer_allocate",
                            "params": {
                                "address": "\ufeff100",
                                "type": "L1",
                                "size": "\u30001000",
                                "num_cores": "\ufeff2",
                            },
                        },
                        {
                            "node_type": "buffer_allocate",
                            "params": {
                                "address": "0x1_0",
                                "type": "L1",
                                "size": "1000",
                                "num_cores": "1",
                            },
                        },
                        {
                            "node_type": "buffer_allocate",
                            "params": {
                                "address": "\x1c200",
                                "type": "L1",
                                "size": "1000",
                                "num_cores": "\x1c2",
                            },
                        },
                    ],
                }
            ],
            {},
            {},
            64,
            None,
        ),
        # A recorded 0 stays a size here: see `getRecordedSize` in bufferFootprints.ts.
        _l1_peak_case(
            [
                {
                    "id": 1,
                    "device_operations": [
                        {
                            "node_type": "buffer_allocate",
                            "params": {
                                "address": address,
                                "type": "L1",
                                "size": "1000",
                                "num_cores": num_cores,
                                "max_size_per_bank": recorded,
                            },
                        }
                        for address, num_cores, recorded in (
                            ("100", "2", "0"),
                            ("200", "0", 0),
                        )
                    ],
                }
            ],
            {},
            {},
            64,
            None,
        ),
        # A bank count of 0 stays a 0 in both ports. 1000 bytes over no banks give Infinity,
        # past the capacity; 0 bytes give NaN, seen once an operation starts holding them.
        _l1_peak_case(
            [{"id": 1, "device_operations": [allocation_by_size["1000"]]}],
            {},
            {},
            0,
            1499136,
        ),
        _l1_peak_case(
            [
                {"id": 1, "device_operations": [allocation_by_size["0"]]},
                {"id": 2, "device_operations": []},
            ],
            {},
            {},
            0,
            None,
        ),
        # No bank count falls back to 64 banks in both ports: 1000 bytes give 15.625.
        _l1_peak_case(
            [{"id": 1, "device_operations": [allocation_by_size["1000"]]}],
            {},
            {},
            None,
            None,
        ),
    ]
    for _ in range(30):
        operations: List[Dict] = [
            {
                "id": operation_id,
                "device_operations": [
                    _graph_node(rng) for _ in range(rng.randint(0, 9))
                ],
            }
            for operation_id in range(1, rng.randint(2, 6))
        ]
        snapshot: Dict[int, List[Dict]] = {
            operation["id"]: [
                {
                    "address": rng.choice([100, 200, 300, 400]),
                    "size": rng.choice([1024, 4096]),
                    "buffer_type": rng.choice([0, 1, 3]),
                }
                for _ in range(rng.randint(0, 2))
            ]
            for operation in operations
            if rng.random() < 0.8
        }
        last_use: Dict[float, int] = {
            address: rng.randint(-1, 5)
            for address in (100, 200, 300, 400)
            if rng.random() < 0.5
        }
        bank_count: Optional[int] = rng.choice([None, 64, 120])
        capacity: Optional[int] = rng.choice([None, 1499136, 3000])
        cases.append(
            _l1_peak_case(operations, snapshot, last_use, bank_count, capacity)
        )
    return cases


def _json_number(value: float) -> object:
    # JSON holds no NaN or Infinity, so those travel as the strings `Number()` reads.
    if math.isfinite(value):
        return value
    return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")


def _top_operation_case(entries: List[List[float]], count: int) -> Dict:
    decompositions = [
        l1_peak.Decomposition(
            operation_id=int(fields[0]),
            total_bytes=fields[1],
            circular_buffer_bytes=fields[2],
            intermediate_tensor_bytes=fields[3],
            persistent_tensor_bytes=fields[4],
            stale_tensor_bytes=fields[5],
            precision=l1_peak.Precision.EXACT,
            contributors=[],
        )
        for fields in entries
    ]
    return {
        "entries": [[_json_number(value) for value in fields] for fields in entries],
        "count": count,
        "top": [
            [entry.operation_id, also_at]
            for entry, also_at in l1_peak.top_compositions(decompositions, count)
        ],
    }


def _top_operation_cases(rng: random.Random) -> List[Dict]:
    nan, inf = math.nan, math.inf
    # A tie broken by id, a repeat, the count cutting a list, and the non-finite
    # totals a device with no banks reaches -- each once, since a random list
    # rarely holds all of them.
    cases = [
        _top_operation_case(
            [
                [3, 4096, 4096, 0, 0, 0],
                [1, 4096, 0, 4096, 0, 0],
                [2, 4096, 4096, 0, 0, 0],
                [4, 1024, 1024, 0, 0, 0],
            ],
            2,
        ),
        _top_operation_case(
            [
                [1, nan, nan, 0, 0, 0],
                [2, inf, inf, 0, 0, 0],
                [3, nan, nan, 0, 0, 0],
                [4, inf, inf, 0, 0, 0],
                [5, -0.0, 0, 0, 0, -0.0],
                [6, 0, 0, 0, 0, 0],
            ],
            10,
        ),
    ]
    sizes = [0, 512, 1024, inf, nan]
    for _ in range(20):
        entries = []
        for operation_id in rng.sample(range(1, 30), rng.randint(0, 12)):
            parts = [rng.choice(sizes) for _ in range(4)]
            entries.append([operation_id, sum(parts), *parts])
        cases.append(_top_operation_case(entries, rng.randint(1, 10)))
    return cases


# Every `core_range_set` form a capture writes: legacy and current corners, a union of
# rectangles, reversed corners, and the empty set.
_CORE_RANGE_SETS = [
    CORE_RANGE_SET,
    "{[0-0 - 1-1]}",
    "{[0-0 - 1-0], [1-0 - 1-1]}",
    "{[1-1 - 0-0]}",
    "{}",
]


# Never `params: null`, an unparseable size or a missing `core_range_set` below: the app
# throws on each, and no capture writes one, so `test_agent_circular_buffers.py` holds
# the port's reading of them instead.
def _curated_cb_graphs() -> List[List[object]]:
    mesh = CapturedGraph().start("ttnn::add").start("BinaryNg").free_all()
    for device in range(4):
        mesh.cb(device_id=device)
    repeat = CapturedGraph().start("Matmul").free_all()
    # The last is device 1 again, written as a capture that emits it as a string does.
    for device_id in (0, 1, 0, 1, "1"):
        repeat.cb(device_id=device_id)
    return [
        # Every local capture's order: free all, allocate, end.
        mesh.end().end().nodes,
        repeat.end().nodes,
        # The order the app's free-all branch was written for.
        CapturedGraph().start("Tilize").cb().cb("200").free_all().end().nodes,
        # A second batch in one scope; the scope keeps the first.
        CapturedGraph().start("Conv").free_all().cb().free_all().cb("200").end().nodes,
        # Each enclosing scope snapshots its child's buffers again.
        CapturedGraph()
        .start("ttnn::to_layout")
        .start("ttnn::tilize")
        .start("Tilize")
        .free_all()
        .cb()
        .end()
        .end()
        .end()
        .nodes,
        # Globally allocated, every range form, and a tensor between them.
        CapturedGraph()
        .start("Sharded")
        .free_all()
        .cb(globally_allocated="1")
        .cb(globally_allocated=1)
        .tensor()
        .cb(core_range_set=_CORE_RANGE_SETS[1], size=2048)
        .cb(core_range_set=_CORE_RANGE_SETS[2], size="1024abc")
        .cb(core_range_set=_CORE_RANGE_SETS[3], address=300)
        .cb(core_range_set=_CORE_RANGE_SETS[4], device_id="abc")
        .end()
        .nodes,
        # Sibling device operations in every capture's order: each one's free releases
        # the last one's buffers, which must not be taken as its own. #2185
        CapturedGraph()
        .start("ttnn::embedding")
        .start("Embeddings")
        .free_all()
        .cb(device_id=0)
        .end()
        .start("Embeddings")
        .free_all()
        .cb("200", device_id=1)
        .end()
        .end()
        .nodes,
        # A buffer before any scope opens joins the next scope's snapshot.
        CapturedGraph().cb().start("Late").cb("200").end().nodes,
        # Figures after JavaScript's whitespace, which Python's `str.strip` keeps, and
        # after Python's, which JavaScript's does not skip: device "\x1c1" is no device.
        CapturedGraph()
        .start("Whitespace")
        .free_all()
        .cb(size="\ufeff4096", device_id=1)
        .cb("\u3000200", device_id="\ufeff1")
        .cb("300", device_id="\x1c1")
        .end()
        .nodes,
        *_curated_scope_graphs(),
    ]


def _curated_scope_graphs() -> List[List[object]]:
    """Each place a scope closes other than at its own end, and an end that closes
    none: the walks close scopes where `scope_closes` does. #2099"""
    return [
        # An aborted end closes its scope: the buffer after it has no owner.
        CapturedGraph()
        .start("Conv2d")
        .free_all()
        .cb()
        .end("Conv2d", aborted="true")
        .cb("200")
        .nodes,
        # A scope left open closes at its enclosing end and takes its own buffers.
        CapturedGraph()
        .start("ttnn.conv2d")
        .start("Conv2d")
        .free_all()
        .cb()
        .end("ttnn.conv2d")
        .nodes,
        # A stray end closes nothing, so the open scope keeps what follows.
        CapturedGraph()
        .start("Conv2d")
        .end("ttnn.matmul", aborted="true")
        .free_all()
        .cb()
        .end("Conv2d")
        .nodes,
        # Crossed ends: the outer end closes both, and the inner end closes nothing.
        CapturedGraph()
        .start("A")
        .start("B")
        .free_all()
        .cb()
        .end("A")
        .cb("200")
        .end("B")
        .nodes,
        # Cut off after a launch's buffers: its scope closes at the graph's end.
        CapturedGraph().start("ttnn::matmul").start("Matmul").free_all().cb().nodes,
        # A sibling at the same stacking level closes the one a failed launch left open.
        CapturedGraph()
        .start("Matmul", stacking_level=1)
        .free_all()
        .cb()
        .start("Untilize", stacking_level=1)
        .free_all()
        .cb("200")
        .end("Untilize")
        .nodes,
        # What is live when a scope left open closes is a later launch's, not its own.
        CapturedGraph()
        .start("Matmul")
        .free_all()
        .cb()
        .start("Untilize")
        .free_all()
        .cb("200")
        .end("Untilize")
        .nodes,
    ]


def _cb_graph(rng: random.Random) -> List[object]:
    graph = CapturedGraph()
    depth = 0
    for _ in range(rng.randint(1, 24)):
        kind = rng.choice(["start", "start", "end", "free", "cb", "cb", "cb", "tensor"])
        if kind == "start":
            graph.start(rng.choice(["Tilize", "Matmul", "ttnn::add"]))
            depth += 1
        elif kind == "end" and depth:
            graph.end()
            depth -= 1
        elif kind == "free":
            graph.free_all()
        elif kind == "tensor":
            graph.tensor()
        elif kind == "cb":
            params: Dict = {
                "core_range_set": rng.choice(_CORE_RANGE_SETS),
                "globally_allocated": rng.choice(["0", "1", 0, 1]),
            }
            device = rng.choice([0, 1, "1", "", None])
            if device is not None:
                params["device_id"] = device
            graph.cb(
                rng.choice(["100", "200", 300]),
                rng.choice(["4096", 2048, "1024abc"]),
                **params,
            )
    for _ in range(depth):
        graph.end()
    return graph.nodes


def _app_snapshot(snapshot: circular_buffers.Snapshot) -> Dict:
    """`CBPressureSnapshot`, less each row's expanded `cores` and its `nodeId`."""
    figures = [
        snapshot.max_bytes,
        snapshot.unattributed_bytes,
        *snapshot.by_core.values(),
    ]
    assert all(math.isfinite(value) for value in figures), "a size the app reads as NaN"
    return {
        "byCore": snapshot.by_core,
        "maxBytes": snapshot.max_bytes,
        "unattributedBytes": snapshot.unattributed_bytes,
        "allocations": [
            {
                "address": row.address,
                "size": row.size,
                "numCores": row.core_count,
                "coreRangeSet": row.core_range_set,
                "allocateOperationId": row.allocate_operation_id,
                "allocateOperationName": row.allocate_operation_name,
                "globallyAllocated": row.globally_allocated,
                "deviceCount": row.device_count,
            }
            for row in snapshot.allocations
        ],
    }


def _circular_buffer_cases(rng: random.Random) -> List[Dict]:
    graphs = _curated_cb_graphs() + [_cb_graph(rng) for _ in range(40)]
    return [
        {
            "nodes": nodes,
            "snapshots": [
                [snapshot.operation_id, _app_snapshot(snapshot)]
                for snapshot in circular_buffers.summarise(nodes).snapshots
            ],
        }
        for nodes in graphs
    ]


def _curated_order_graphs() -> List[List[object]]:
    return [
        # #2218: a failed launch's scope never closes, and its free moves after its
        # buffers because `capture_end` follows them.
        CapturedGraph()
        .start("ttnn::matmul")
        .start("Tilize")
        .free_all()
        .cb()
        .end()
        .start("Matmul")
        .free_all()
        .cb("200")
        .cb("300")
        .capture_end()
        .nodes,
        # The same cut off after its buffers: nothing follows them, so their free is
        # dropped.
        CapturedGraph().start("Matmul").free_all().cb().cb("200").nodes,
        # A tensor splits one scope's buffers, so its free follows each run.
        CapturedGraph()
        .start("Conv")
        .free_all()
        .cb()
        .tensor()
        .cb("200")
        .end()
        .capture_end()
        .nodes,
        # A cached relaunch allocates nothing, so its free is dropped.
        CapturedGraph().start("Matmul").free_all().end().capture_end().nodes,
        # A free outside any scope, keyed as the app keys it.
        CapturedGraph().free_all().cb().start("Late").cb("200").end().nodes,
        # A parent that allocates before its child launches.
        CapturedGraph()
        .start("UpSample")
        .free_all()
        .cb()
        .start("HaloDeviceOperation")
        .free_all()
        .cb("200")
        .end()
        .end()
        .capture_end()
        .nodes,
        # A stray end closes nothing, so the free-all stays with its scope's buffers.
        CapturedGraph()
        .start("Conv2d")
        .free_all()
        .end("ttnn.matmul", aborted="true")
        .cb()
        .tensor()
        .end("Conv2d")
        .nodes,
        # A scope left open does not carry into the second pass: the buffer before any
        # scope keys the free-all outside every scope.
        CapturedGraph().free_all().cb().tensor().start("Matmul").cb("200").nodes,
        # The enclosing end closes the scope left open, so the free-all after it is
        # the enclosing scope's.
        CapturedGraph()
        .start("ttnn.model")
        .start("ttnn.conv2d")
        .start("Conv2d")
        .end("ttnn.conv2d")
        .free_all()
        .cb()
        .end("ttnn.model")
        .nodes,
        *_curated_scope_graphs(),
    ]


def _order_case(nodes: List[object]) -> Dict:
    position_by_node = {id(node): index for index, node in enumerate(nodes)}
    return {
        "nodes": nodes,
        "order": [
            position_by_node[id(node)]
            for node in circular_buffers.sort_by_buffer_deallocation(nodes)
        ],
    }


def _device_operation_order_cases(rng: random.Random) -> List[Dict]:
    graphs = _curated_order_graphs()
    for _ in range(40):
        nodes = _cb_graph(rng)
        if rng.random() < 0.5:
            nodes.append({"id": len(nodes), "node_type": "capture_end", "params": {}})
        graphs.append(nodes)
    return [_order_case(nodes) for nodes in graphs]


def _generate_golden() -> Dict:
    rng = random.Random(_SEED)
    return {
        "detailPhrases": DETAIL_PHRASES,
        "allocationFailures": _allocation_failure_cases(),
        "listedAllocationFailures": _listed_allocation_failure_cases(),
        "failedDeviceOperations": _failed_device_operation_cases(rng),
        "dramFallbacks": _dram_fallback_cases(rng),
        "addressLifetimes": _address_lifetime_cases(rng),
        "l1Peak": _l1_peak_cases(rng),
        "topOperations": _top_operation_cases(rng),
        "circularBuffers": _circular_buffer_cases(rng),
        "deviceOperationOrder": _device_operation_order_cases(rng),
    }


def test_the_ports_reproduce_the_golden():
    GOLDEN.check(_generate_golden())


def test_every_buffer_type_gets_the_same_bank_diagnosis():
    """Interleaved L1 can use the whole bank since tt-metal #31987, so L1 reads like DRAM."""
    by_figures: Dict[Tuple, Dict[str, Optional[Dict[str, str]]]] = {}
    for message in _messages():
        failure = allocation_failures.parse_allocation_failure(message)
        if not failure or failure["kind"] not in allocation_failures.BANK_KINDS:
            continue
        figures = tuple(
            (key, value) for key, value in failure.items() if key != "buffer_type"
        )
        by_figures.setdefault(figures, {})[failure["buffer_type"]] = (
            allocation_failures.diagnose(failure)
        )

    assert by_figures
    for diagnoses in by_figures.values():
        assert diagnoses["L1"] == diagnoses["DRAM"]
        assert diagnoses["L1"] == diagnoses["L1_SMALL"]


def test_the_golden_exercises_every_branch():
    """A matrix that never reached a branch would leave it unchecked on both sides."""
    golden = _generate_golden()
    kinds = {
        case["failure"]["kind"]
        for case in golden["allocationFailures"]
        if case["failure"]
    }
    reasons = {
        case["reason"] for case in golden["allocationFailures"] if case["reason"]
    }
    signals = {
        fallback["signal"]
        for case in golden["dramFallbacks"]
        for _, fallback in case["fallbacks"]
    }
    l1_peak_entries = [
        entry
        for case in golden["l1Peak"]
        for _, entry in case["result"]["byOperationId"]
    ]
    resident_kinds = {
        contributor["kind"]
        for entry in l1_peak_entries
        for contributor in entry["contributors"]
    }

    assert kinds == {kind.value for kind in allocation_failures.AllocationFailureKind}
    assert reasons == {
        reason.value for reason in allocation_failures.AllocationFailureReason
    }
    assert signals == {signal.value for signal in dram_fallbacks.DramFallbackSignal}
    assert resident_kinds == {kind.value for kind in l1_peak.ResidentKind}
    assert {
        phrase
        for case in golden["allocationFailures"]
        for phrase in case["phrases"] or []
    } == set(DETAIL_PHRASES)
    assert golden["listedAllocationFailures"]
    assert all(
        "coreRangeFullLength" in case["failure"]
        for case in golden["listedAllocationFailures"]
    )
    assert any(case["failed"] for case in golden["failedDeviceOperations"])
    assert any(
        case["unattributableStaleAddressCount"] for case in golden["addressLifetimes"]
    )
    assert any(case["result"]["exceedsCapacity"] for case in golden["l1Peak"])
    assert any(entry["totalBytes"] == "NaN" for entry in l1_peak_entries)
    # A component's NaN too, or the TS spec's decoding of components goes unchecked.
    assert any(entry["persistentTensorBytes"] == "NaN" for entry in l1_peak_entries)
    assert any(entry["totalBytes"] == "Infinity" for entry in l1_peak_entries)
    assert any(entry["reconciledAwayCount"] for entry in l1_peak_entries)
    assert any(
        also_at for case in golden["topOperations"] for _, also_at in case["top"]
    )
    assert any(
        len(case["top"]) < len(case["entries"]) for case in golden["topOperations"]
    )
    rows = [
        row
        for case in golden["circularBuffers"]
        for _, snapshot in case["snapshots"]
        for row in snapshot["allocations"]
    ]
    assert any(row["deviceCount"] > 1 for row in rows)
    assert any(row["globallyAllocated"] for row in rows)
    assert any(row["numCores"] == 0 for row in rows)
    assert any(row["allocateOperationId"] is None for row in rows)
    assert any(
        snapshot["unattributedBytes"]
        for case in golden["circularBuffers"]
        for _, snapshot in case["snapshots"]
    )
    # A repeat on one device: two rows of one identity in one snapshot.
    assert any(
        len(identities) > len(set(identities))
        for case in golden["circularBuffers"]
        for identities in (
            [
                (row["address"], row["size"], row["coreRangeSet"])
                for _, snapshot in case["snapshots"]
                for row in snapshot["allocations"]
            ],
        )
    )
    # Snapshots taken at a free-all and at a scope's end, and a graph with several.
    # Each prefix also closes the scopes it leaves open, which snapshots them at its
    # last node, whatever that is, so only these two are required. #2099
    taken_at = {
        case["nodes"][next_id]["node_type"]
        for case in golden["circularBuffers"]
        for next_id in _snapshot_triggers(case["nodes"])
    }
    assert {"circular_buffer_deallocate_all", "function_end"} <= taken_at
    assert any(len(case["snapshots"]) > 1 for case in golden["circularBuffers"])
    # The sort moves a free, follows two runs with one, and drops one.
    orders = [case["order"] for case in golden["deviceOperationOrder"]]
    assert any(order != sorted(order) for order in orders)
    assert any(len(order) > len(set(order)) for order in orders)
    assert any(
        len(set(order)) < len(case["nodes"])
        for case, order in zip(golden["deviceOperationOrder"], orders)
    )


def _snapshot_triggers(nodes: List[Dict]) -> List[int]:
    """The index of the node at which each snapshot of `nodes` is taken."""
    triggers = []
    for index in range(1, len(nodes)):
        before = {
            snapshot.operation_id: snapshot
            for snapshot in circular_buffers.summarise(nodes[:index]).snapshots
        }
        after = {
            snapshot.operation_id: snapshot
            for snapshot in circular_buffers.summarise(nodes[: index + 1]).snapshots
        }
        if before != after:
            triggers.append(index)
    return triggers


def test_the_tool_s_replay_differs_only_in_the_residents_it_keeps():
    """The tool drops every operation's residents but the peak's, and skips building
    them for an instant it only compares; neither may change a figure."""
    rng = random.Random(_SEED)
    for case in _l1_peak_cases(rng):
        args = (
            _graph_readers(case["operations"]),
            _snapshot_buffers(dict(case["snapshot"])),
            dict(case["lastUseByAddress"]),
        )
        kwargs = {
            "bank_count": case["bankCount"],
            "capacity_bytes": case["capacityBytes"],
        }
        full = l1_peak.build_l1_peak(*args, **kwargs, keep_contributors=True)
        trimmed = l1_peak.build_l1_peak(*args, **kwargs)

        for operation_id, entry in full.by_operation_id.items():
            kept = trimmed.by_operation_id[operation_id]
            expected = (
                entry.contributors
                if full.peak is not None and kept is trimmed.peak
                else []
            )
            assert kept.contributors == expected
            assert round_trip(
                {**_app_decomposition(kept), "contributors": []}
            ) == round_trip({**_app_decomposition(entry), "contributors": []})
        assert (trimmed.peak and trimmed.peak.operation_id) == (
            full.peak and full.peak.operation_id
        )


@pytest.mark.parametrize("count", [1, 3, 10])
def test_the_route_s_replay_keeps_each_listed_operation_s_largest_resident(count):
    """`GET /api/l1-peak` keeps the first resident, in the app's order, of every
    operation it lists among its top `count`, and the peak's whole list, and no figure
    moves. #2460 An operation that can never be listed has none built."""
    rng = random.Random(_SEED)
    for case in _l1_peak_cases(rng):
        args = (
            _graph_readers(case["operations"]),
            _snapshot_buffers(dict(case["snapshot"])),
            dict(case["lastUseByAddress"]),
        )
        kwargs = {
            "bank_count": case["bankCount"],
            "capacity_bytes": case["capacityBytes"],
        }
        full = l1_peak.build_l1_peak(*args, **kwargs, keep_contributors=True)
        largest = l1_peak.build_l1_peak(
            *args, **kwargs, keep_largest_contributor_of_top=count
        )

        for operation_id, entry in full.by_operation_id.items():
            kept = largest.by_operation_id[operation_id]
            if largest.peak is not None and kept is largest.peak:
                assert kept.contributors == entry.contributors
            assert round_trip(
                {**_app_decomposition(kept), "contributors": []}
            ) == round_trip({**_app_decomposition(entry), "contributors": []})
        listed = l1_peak.top_compositions(largest.by_operation_id.values(), count)
        for kept, _also_at in listed:
            assert kept.contributors[:1] == (
                full.by_operation_id[kept.operation_id].contributors[:1]
            )


def test_an_operation_that_can_never_be_listed_has_no_residents_built(monkeypatch):
    """Two compositions rank ahead of the third operation from the start, so with two
    listed its tightest instant is never rebuilt for its residents. #2460"""
    rebuilt: List[int] = []
    rebuild = l1_peak._rebuild
    monkeypatch.setattr(
        l1_peak,
        "_rebuild",
        lambda *args, **kwargs: rebuilt.append(kwargs["operation_id"])
        or rebuild(*args, **kwargs),
    )
    # Each tightest instant is mid-graph, so only a rebuild gives its residents.
    graphs = [
        [_allocate(1, 300), _free(1)],
        [_allocate(2, 200), _free(2)],
        [_allocate(3, 100), _free(3)],
    ]

    result = _replay(graphs, keep_largest_contributor_of_top=2)

    assert 3 not in rebuilt
    assert result.by_operation_id[3].contributors == []
    assert result.by_operation_id[3].total_bytes == 100
    assert result.by_operation_id[2].contributors[0].bytes == 200


def test_a_repeated_layer_has_no_residents_built(monkeypatch):
    """A later operation with an earlier one's composition is only ever listed in the
    earlier one's `also_at`, however many are listed. #2460"""
    rebuilt: List[int] = []
    rebuild = l1_peak._rebuild
    monkeypatch.setattr(
        l1_peak,
        "_rebuild",
        lambda *args, **kwargs: rebuilt.append(kwargs["operation_id"])
        or rebuild(*args, **kwargs),
    )
    graphs = [
        [_allocate(1, 300), _free(1)],
        [_allocate(2, 100), _free(2)],
        [_allocate(3, 100), _free(3)],
    ]

    result = _replay(graphs, keep_largest_contributor_of_top=10)

    assert rebuilt == [1, 2]
    assert result.by_operation_id[3].contributors == []
    assert [
        entry.operation_id
        for entry, _ in l1_peak.top_compositions(result.by_operation_id.values(), 10)
    ] == [1, 2]


def test_the_largest_resident_is_the_first_of_the_largest_without_a_sort():
    """Equal sizes keep the earlier resident, as the stable sort the peak's go through
    does, and a NaN falls back to that sort so it orders as the peak's. #2460"""
    first = l1_peak.Resident(1, 64, l1_peak.ResidentKind.PERSISTENT_TENSOR, None)
    second = l1_peak.Resident(2, 64, l1_peak.ResidentKind.PERSISTENT_TENSOR, None)
    smaller = l1_peak.Resident(3, 8, l1_peak.ResidentKind.PERSISTENT_TENSOR, None)
    unknown = l1_peak.Resident(4, math.nan, l1_peak.ResidentKind.STALE_TENSOR, None)

    assert l1_peak._largest([smaller, first, second]) is first
    with_nan = [smaller, unknown, first, second]
    assert (
        l1_peak._largest(with_nan)
        is sorted(with_nan, key=lambda resident: -resident.bytes)[0]
    )


def test_a_node_that_is_not_an_object_is_skipped():
    """The app's functions throw on one, so the golden cannot hold it."""
    nodes = [1, "Matmul", None, [], {"node_type": "function_start"}]

    result = l1_peak.build_l1_peak([(1, partial(list, nodes))], {}, {})

    assert failed_device_operation_names(nodes) == []
    assert result.peak is None


@pytest.mark.parametrize(
    "keep",
    [{}, {"keep_largest_contributor_of_top": 10}, {"keep_contributors": True}],
    ids=["peak-only", "largest", "all"],
)
def test_an_operation_is_replayed_in_time_linear_in_its_nodes(monkeypatch, keep):
    """Each instant is compared on running totals, and the tightest one's residents are
    built once rather than at every rise: `GET /api/l1-peak` replays in the request.
    #2460 Summing every resident after each node made an operation that ends with n
    buffers live cost n^2."""
    measured = []
    measure = l1_peak._measure
    monkeypatch.setattr(
        l1_peak, "_measure", lambda *args: measured.append(1) or measure(*args)
    )
    monkeypatch.setattr(
        l1_peak, "_total_bytes", lambda *_args: pytest.fail("summed afresh")
    )
    nodes = [
        {
            "node_type": "buffer_allocate",
            "params": {"address": index * 64, "type": "L1", "max_size_per_bank": 64},
        }
        for index in range(500)
    ]

    result = l1_peak.build_l1_peak([(1, partial(list, nodes))], {}, {}, **keep)

    assert result.peak is not None
    assert result.peak.total_bytes == 500 * 64
    assert len(result.peak.contributors) == 500
    # Seeded, after the snapshot, and the tightest instant rebuilt.
    assert len(measured) == 3


_KEEP_OPTIONS = pytest.mark.parametrize(
    "keep",
    [{}, {"keep_largest_contributor_of_top": 10}, {"keep_contributors": True}],
    ids=["peak-only", "largest", "all"],
)


def _allocate(address: int, size: object) -> Dict:
    params = {"address": address, "type": "L1", "max_size_per_bank": size}
    return {"node_type": "buffer_allocate", "params": params}


def _free(address: int) -> Dict:
    params = {"address": address, "type": "L1"}
    return {"node_type": "buffer_deallocate", "params": params}


def _circular_buffer(address: int, size: object) -> Dict:
    params = {"address": address, "size": size}
    return {"node_type": "circular_buffer_allocate", "params": params}


def _replay(
    graphs: List[List], last_use: Optional[Dict[float, int]] = None, **kwargs
) -> l1_peak.L1PeakResult:
    return l1_peak.build_l1_peak(
        [(index + 1, partial(list, nodes)) for index, nodes in enumerate(graphs)],
        {},
        last_use or {},
        **kwargs,
    )


def _fingerprint(result: l1_peak.L1PeakResult) -> str:
    # `repr` tells -0.0 from 0.0 and keeps every bit of a float.
    return repr(dataclasses.asdict(result))


_HUGE = 1 << 53


# Each case breaks if one branch of the running-total comparison does: the figure the
# app's insertion-order sums give, and what the wrong branch would report instead.
_RUNNING_TOTAL_CASES = {
    # A circular buffer reallocated in place is subtracted first: not 150.
    "cb-replaced-in-place": (
        [[_circular_buffer(1, 100), _circular_buffer(1, 50)]],
        100,
    ),
    # A later instant that only equals the tightest does not replace it.
    "equal-instant": ([[_allocate(1, 100), _free(1), _allocate(2, 100)]], 100),
    # A rise found on an interval is kept: not 100.
    "fractional-rise": ([[_allocate(1, 100), _allocate(2, 1.5)]], 101.5),
    # A fractional size is not whole: not "no L1 activity".
    "fractional-freed": ([[_allocate(1, 0.5), _free(1)]], 0.5),
    # Past 2^53 the order of additions decides, so the app reads 2^53: not 2^53 + 2.
    "past-2^53": (
        [
            [_allocate(1, _HUGE * 2), _free(1)],
            [_allocate(10, _HUGE - 1), _allocate(11, 1), _allocate(12, 1)]
            + [_allocate(13, 1)],
        ],
        None,
    ),
    # 64 sizes of 2^-53 each round away when the app adds them to 1, but their exact
    # sum does not: the interval must be wide enough to hold both, so the later
    # 1 + 2^-52 rises above the app's 1.0. A narrower one reads 1.0 with 65 residents.
    "rounding-interval-width": (
        [
            [_allocate(0, 1.0)]
            + [_allocate(address, 2.0**-53) for address in range(1, 65)]
            + [_free(address) for address in range(65)]
            + [_allocate(100, 1.0 + 2.0**-52), _free(100)]
        ],
        1.0 + 2.0**-52,
    ),
}


@_KEEP_OPTIONS
@pytest.mark.parametrize(
    "graphs, peak_bytes", _RUNNING_TOTAL_CASES.values(), ids=_RUNNING_TOTAL_CASES
)
def test_each_running_total_branch_gives_the_apps_figure(graphs, peak_bytes, keep):
    result = _replay(graphs, **keep)

    assert result.peak is not None
    if peak_bytes is None:
        assert result.by_operation_id[2].total_bytes == float(_HUGE)
    else:
        assert result.peak.total_bytes == peak_bytes
    if graphs[0][-1] == _allocate(2, 100) and result.peak.contributors:
        # The first instant to reach the tightest names its resident.
        assert result.peak.contributors[0].address == 1


# Each case breaks if the running totals attribute a resident to the wrong kind. The
# first operation holds the peak, so the second is not rebuilt: the MCP tool reports
# its figures by kind from the running totals.
_RUNNING_KIND_CASES = {
    # 100 B persistent replaced in place by 50 B intermediate is taken off as
    # persistent: not persistent 300 B and intermediate -50 B.
    "tensor-replaced-in-place": (
        [
            [_allocate(9, 1000), _free(9)],
            [_allocate(1, 100), _allocate(1, 50), _allocate(2, 200), _free(1)],
        ],
        {},
        (0.0, 50.0, 200.0, 0.0),
    ),
    # A tensor carried in after its last use is stale: not persistent 150 B.
    "carried-in-stale": (
        [[_allocate(9, 1000), _free(9), _allocate(1, 100)], [_allocate(2, 50)]],
        {1: 1},
        (0.0, 0.0, 50.0, 100.0),
    ),
}


@_KEEP_OPTIONS
@pytest.mark.parametrize(
    "graphs, last_use, figures", _RUNNING_KIND_CASES.values(), ids=_RUNNING_KIND_CASES
)
def test_each_running_total_counts_a_resident_as_its_kind(
    graphs, last_use, figures, keep
):
    result = _replay(graphs, last_use, **keep)
    entry = result.by_operation_id[2]

    assert result.peak is result.by_operation_id[1]

    assert (
        entry.circular_buffer_bytes,
        entry.intermediate_tensor_bytes,
        entry.persistent_tensor_bytes,
        entry.stale_tensor_bytes,
    ) == figures


def _random_graph(rng: random.Random) -> List:
    sizes: List[object] = rng.choice(
        [
            [32, 64, 1024, 4096],
            [1.5, 0.5, 163840 / 27, 0.1, 0.2, 0.3, 3.0],
            [_HUGE, _HUGE - 1, _HUGE + 2, 1 << 60, 1, 2, 3],
            ["7", None, "nan", math.inf, -math.inf, -32, 0, -0.0, 1e308, 5e-324],
        ]
    )
    nodes: List = [{"node_type": "function_start", "params": {}}]
    live: List[int] = []
    for _ in range(rng.randint(0, 30)):
        roll = rng.random()
        address = rng.choice([100, 200, 300, 400, 500])
        size = rng.choice(sizes)
        if roll < 0.35:
            nodes.append(_allocate(address, size))
            live.append(address)
        elif roll < 0.6 and live:
            nodes.append(_free(live.pop(rng.randrange(len(live)))))
        elif roll < 0.9:
            nodes.append(_circular_buffer(address, size))
        else:
            nodes.append({"node_type": "circular_buffer_deallocate_all", "params": {}})
    return nodes


def _random_case(rng: random.Random) -> Tuple[List[List], Dict[float, int]]:
    graphs = [_random_graph(rng) for _ in range(rng.randint(1, 4))]
    # Last uses before, at and after each operation, so carried-in tensors are stale.
    last_use: Dict[float, int] = {
        address: rng.randint(0, len(graphs) + 1)
        for address in rng.sample([100, 200, 300, 400, 500], rng.randint(0, 5))
    }
    return graphs, last_use


@_KEEP_OPTIONS
def test_the_running_totals_match_summing_every_instant_afresh(monkeypatch, keep):
    """Summing every resident afresh at each node is what the app does. The reference
    has no estimate and no running figures, so it sums each instant afresh and
    rebuilds every operation's tightest one from its nodes. #2460"""
    cases = [_random_case(rng) for rng in map(random.Random, range(600))]
    replayed = [_fingerprint(_replay(*case, **keep)) for case in cases]

    monkeypatch.setattr(l1_peak._Totals, "estimate", lambda _self: None)
    monkeypatch.setattr(l1_peak._Totals, "exact", property(lambda _self: False))
    monkeypatch.setattr(
        l1_peak._Totals, "figures", lambda _self: pytest.fail("read running figures")
    )

    assert [_fingerprint(_replay(*case, **keep)) for case in cases] == replayed


def _ties(live: int, cycles: int) -> List:
    """`live` fractional allocations, then one freed and reallocated `cycles` times:
    each reallocation ties the tightest instant within rounding."""
    nodes = [_allocate(address, 163840 / 27) for address in range(live)]
    for _ in range(cycles):
        nodes += [_free(0), _allocate(0, 163840 / 27)]
    return nodes


def test_a_bounded_replay_refuses_ties_past_its_work_limit(monkeypatch):
    monkeypatch.setattr(l1_peak, "_FRESH_WORK_FLOOR", 0)
    monkeypatch.setattr(l1_peak, "_FRESH_WORK_RATIO", 1)

    unbounded = _replay([_ties(20, 20)])

    assert unbounded.peak is not None
    with pytest.raises(l1_peak.ReplayTooCostlyError, match="within rounding"):
        _replay([_ties(20, 20)], bound_work=True)


def test_a_bounded_replay_of_fractional_sizes_without_ties_is_not_refused(monkeypatch):
    monkeypatch.setattr(l1_peak, "_FRESH_WORK_FLOOR", 0)
    monkeypatch.setattr(l1_peak, "_FRESH_WORK_RATIO", 1)
    monkeypatch.setattr(
        l1_peak, "_total_bytes", lambda *_args: pytest.fail("summed afresh")
    )

    result = _replay(
        [[_allocate(address, 163840 / 27) for address in range(500)]], bound_work=True
    )

    assert result.peak is not None
    assert len(result.peak.contributors) == 500


# The work limit's thresholds, in units of one resident summed afresh: each test
# names them as numbers, so changing one fails a test.
def test_a_bounded_replay_may_sum_five_million_residents_afresh_whatever_its_input():
    budget = l1_peak._WorkBudget(bounded=True)

    budget.charge(5_000_000, 1)
    with pytest.raises(l1_peak.ReplayTooCostlyError, match="64 times over"):
        budget.charge(1, 1)


def test_a_bounded_replay_may_sum_64_residents_afresh_per_unit_of_input():
    budget = l1_peak._WorkBudget(bounded=True)
    budget.replayed(100_000)

    budget.charge(6_400_000, 1)
    with pytest.raises(l1_peak.ReplayTooCostlyError, match="64 times over"):
        budget.charge(1, 1)


def test_a_bounded_replay_sums_no_more_than_forty_million_residents_afresh():
    """About 4 s: past it a request is refused however long its input. #2460"""
    budget = l1_peak._WorkBudget(bounded=True)
    budget.replayed(10**9)

    budget.charge(40_000_000, 1)
    with pytest.raises(l1_peak.ReplayTooCostlyError, match="longer than a request"):
        budget.charge(1, 1)


def test_an_unbounded_replay_is_never_refused():
    l1_peak._WorkBudget(bounded=False).charge(10**12, 1)


class _Clock:
    """A clock that moves on only when told to, or by `step` seconds a reading."""

    def __init__(self, step: float = 0.0) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(l1_peak, "_clock", clock)
    return clock


def test_a_bounded_replay_may_run_for_ten_seconds(clock):
    budget = l1_peak._WorkBudget(bounded=True)

    clock.now = 10.0
    budget.tick(1)
    clock.now = 10.001
    with pytest.raises(l1_peak.ReplayTooCostlyError, match="more than 10 s"):
        budget.tick(1)


def test_an_unbounded_replay_has_no_deadline(clock):
    budget = l1_peak._WorkBudget(bounded=False)

    clock.now = 10**9
    budget.tick(1)


_SKIPPED = {"node_type": "function_start", "params": {}}


def test_the_deadline_is_checked_within_one_operations_nodes(clock):
    """One large graph is enough to run past it: each 1,024th node checks. #2460"""
    clock.step = 1.0
    # One reading sets the deadline at 11, one is taken before the graph is read, then
    # one per 1,024 nodes: the tenth of those reads 12.
    _replay([[_SKIPPED] * (9 * 1_024)], bound_work=True)

    with pytest.raises(l1_peak.ReplayTooCostlyError, match="operation 1 would take"):
        _replay([[_SKIPPED] * (10 * 1_024)], bound_work=True)


def test_the_deadline_is_checked_before_each_graph_is_read(clock):
    clock.step = 1.0
    reads = []

    def graph(operation_id: int) -> List:
        reads.append(operation_id)
        return [_allocate(operation_id, 64)]

    operations = [(index, partial(graph, index)) for index in range(1, 21)]
    # The deadline is set at 11; the reading before the eleventh graph is 12.
    with pytest.raises(l1_peak.ReplayTooCostlyError, match="operation 11 would take"):
        l1_peak.build_l1_peak(operations, {}, {}, bound_work=True)
    assert reads == list(range(1, 11))


def test_the_deadline_is_checked_while_repeated_ids_are_read_ahead(clock):
    """A repeated id makes the replay read every graph first, for its intermediates:
    that pass is checked too, so it stops before reading all 20. #2460"""
    clock.step = 1.0
    reads = []

    def graph(index: int) -> List:
        reads.append(index)
        return [_allocate(index, 64)]

    operations = [(index % 5, partial(graph, index)) for index in range(20)]
    with pytest.raises(l1_peak.ReplayTooCostlyError, match="would take longer"):
        l1_peak.build_l1_peak(operations, {}, {}, bound_work=True)
    assert reads == list(range(10))


class _RecordedBudget(l1_peak._WorkBudget):
    budgets: List["_RecordedBudget"] = []

    def __init__(self, bounded: bool) -> None:
        super().__init__(bounded)
        self.budgets.append(self)


@pytest.fixture
def recorded_budgets(monkeypatch):
    _RecordedBudget.budgets = []
    monkeypatch.setattr(l1_peak, "_WorkBudget", _RecordedBudget)
    return _RecordedBudget.budgets


def test_the_work_limit_counts_carried_residents_and_nodes_that_change_occupancy(
    recorded_budgets,
):
    """A node that changes no L1 occupancy costs next to nothing, so it earns no
    allowance: a report padded with them cannot buy minutes of ties. #2460"""
    skipped = {"node_type": "function_start", "params": {}}

    _replay(
        [
            [_allocate(1, 64), skipped, _allocate(2, 64), skipped],
            # Two carried in, one freed, and a free of nothing.
            [skipped] * 50 + [_free(1), _free(9)],
        ],
        bound_work=True,
    )

    assert recorded_budgets[0]._linear == 2 + 2 + 1


def test_a_pin_down_is_charged_the_prefix_it_replays_and_the_residents_it_measures(
    recorded_budgets,
):
    """Two fractional residents, then one allocated, freed and reallocated: the
    reallocation ties the instant found on an interval, which is rebuilt from its
    operation's first three nodes and then measured with three residents. #2460"""
    result = _replay(
        [[_allocate(1, 163840 / 27), _allocate(2, 163840 / 27)] + _pin_down_once(3)],
        bound_work=True,
    )

    assert result.peak is not None
    # Rebuilt through the third event, with three residents, then the tie summed
    # afresh with three residents.
    assert recorded_budgets[0]._fresh == 2 * 3 + 5 * 3 + 3


def test_a_pin_down_replays_parsed_events_whatever_the_nodes_text(
    monkeypatch, recorded_budgets
):
    """Each node is parsed once, so a size padded to a million characters costs a
    pin-down no more than a plain one: the work limit then bounds time. #2460"""
    applied = []
    apply = l1_peak._apply
    monkeypatch.setattr(
        l1_peak, "_apply", lambda *args: applied.append(1) or apply(*args)
    )
    plain = _pin_downs(50)
    padded = [_allocate(0, " " * 1_000_000 + "1.5")] + plain

    _replay([[_allocate(0, 1.5)] + plain], bound_work=True)
    _replay([padded], bound_work=True)

    assert len(applied) == 2 * len(padded)
    assert recorded_budgets[0]._fresh == recorded_budgets[1]._fresh


def test_a_refusal_names_what_can_tie():
    """Non-finite totals are compared exactly; fractional sizes and whole sizes past
    2^53 are what leave instants within rounding of each other. #2460"""
    budget = l1_peak._WorkBudget(bounded=True)

    with pytest.raises(
        l1_peak.ReplayTooCostlyError,
        match=r"fractional sizes, or whole sizes past 2\^53, leave",
    ):
        budget.charge(40_000_001, 1)


def _pin_down_once(address: int) -> List:
    return [
        _allocate(address, 163840 / 27),
        _free(address),
        _allocate(address, 163840 / 27),
    ]


def _pin_downs(count: int) -> List:
    """Two fractional residents, then `count` tensors each allocated, freed and
    reallocated: every reallocation ties an instant known only by its interval, so
    the replay pins that instant down by replaying the operation up to it."""
    nodes = [_allocate(1, 163840 / 27), _allocate(2, 163840 / 27)]
    for index in range(count):
        nodes += _pin_down_once(10_000 + index)
    return nodes


def test_a_tie_heavy_replay_under_the_floor_is_served():
    """500 fractional residents and 500 ties sum 262,500 afresh, past 64 per unit of
    input but under the floor, in about 0.03 s. #2460"""
    result = _replay([_ties(500, 500)], bound_work=True)

    assert result.peak is not None


def test_a_long_report_the_ratio_keeps_under_the_limit_is_served():
    """2,000 operations carrying 100 fractional residents, each with 30 ties: about
    6 million summed afresh, past the floor but within 64 per unit of input. #2460"""
    graphs = [[_allocate(address, 163840 / 27) for address in range(100)]] + [
        [node for _ in range(30) for node in (_free(0), _allocate(0, 163840 / 27))]
        for _ in range(1_999)
    ]

    result = _replay(graphs, bound_work=True)

    assert result.peak is not None


@pytest.mark.parametrize(
    "padding",
    [0, 200_000],
    ids=["alone", "after-operations-that-change-no-L1"],
)
def test_an_operation_whose_ties_each_force_a_pin_down_is_refused(monkeypatch, padding):
    """Unbounded, 2,667 pin-downs replay the operation's prefix each time, for about
    3 s. Bounded, the replay is refused after about 900, in about 0.3 s, however many
    nodes that change no L1 came before. #2460"""
    rebuilds = []
    rebuild = l1_peak._rebuild
    monkeypatch.setattr(
        l1_peak,
        "_rebuild",
        lambda *args, **kwargs: rebuilds.append(1) or rebuild(*args, **kwargs),
    )
    skipped = {"node_type": "function_start", "params": {}}
    graphs = [[skipped] * 1_000 for _ in range(padding // 1_000)] + [_pin_downs(2_667)]

    with pytest.raises(l1_peak.ReplayTooCostlyError, match="64 times over"):
        _replay(graphs, bound_work=True)
    assert len(rebuilds) < 1_000


@pytest.mark.parametrize("nodes", [{"node_type": "function_start"}, "Matmul", None, 7])
def test_a_graph_that_is_not_a_list_names_no_failure(nodes):
    """The app's replay throws on one, so the golden cannot hold it."""
    assert failed_device_operation_names(nodes) == []


def test_the_ts_spec_reads_this_golden():
    GOLDEN.check_spec_reads_it()
