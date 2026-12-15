# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Parity between `circular_buffer_allocations` and the app's
`getCircularBufferAllocations`. #2460

`circular_buffer_allocations` in `agent/circular_buffers.py` restates, for
`GET /api/circular-buffer-allocations`, the circular buffers the Allocation sizes tab
counts from each operation's graph (`src/functions/allocationSizes.ts`). This test feeds
the port curated and seeded graphs and writes its answers to a golden file;
`tests/circularBufferAllocationsParity.spec.ts` asserts the app's function gives the
same answers from the same graphs.

Graphs are held as the app reads them, after the `counter` rename. Only inputs where the
two sides are meant to agree: no null node, which the app's loop throws on and the port
skips.

    pnpm run agent:parity-golden    <- regenerates tests/data/circularBufferAllocationsParity.json
"""

import math
import random
from typing import Any, Dict, List, Tuple

from ttnn_visualizer.agent.circular_buffers import circular_buffer_allocations
from ttnn_visualizer.tests.parity_golden import Golden

GOLDEN = Golden("circularBufferAllocationsParity", __file__)
_SEED = 2460
_SEEDED_GRAPHS = 200


def _start(node_id: object = 1) -> Dict:
    return {"id": node_id, "node_type": "function_start", "params": {}}


def _cb(**params: object) -> Dict:
    return {"node_type": "circular_buffer_allocate", "params": params}


def _counted(address: object = "1000", size: object = "4096", **params: object) -> Dict:
    return _cb(address=address, size=size, **params)


# Absent where None.
_ODD_ADDRESSES: Tuple[object, ...] = (
    None,
    "abc",
    "0x10",
    " 1000 ",
    True,
    "",
    [],
    {},
    "Infinity",
)
_ODD_SIZES: Tuple[object, ...] = (
    0,
    "0.5",
    "abc",
    "NaN",
    "Infinity",
    "1.5",
    1,
    None,
    "1e3",
)

_CURATED: List[List[Any]] = [
    [],
    [_start(), _counted()],
    # Before any device operation: its scope reads as null.
    [_counted(), _start(), _counted()],
    # Globally allocated as each form `Number` reads as 1, and some it does not.
    *[
        [_start(), _counted(globally_allocated=flag)]
        for flag in (1, "1", True, "1.0", " 1", [1], 0, "0", False, "true", None, 2)
    ],
    # Addresses: absent, null, unreadable, hex, padded, boolean, empty, an infinity.
    *[
        [
            _start(),
            _cb(size="4096", **({} if address is None else {"address": address})),
        ]
        for address in _ODD_ADDRESSES
    ],
    [_start(), _cb(address=None, size="4096")],
    # Sizes: zero, below a byte, unreadable, an infinity, fractional, absent, null.
    *[
        [_start(), _cb(address="1000", **({} if size is None else {"size": size}))]
        for size in _ODD_SIZES
    ],
    [_start(), _cb(address="1000", size=None)],
    # A mesh fold, a same-device repeat, and repeats paired across devices.
    [_start(), _counted(device_id=0), _counted(device_id=1)],
    [_start(), _counted(device_id=0), _counted(device_id=0)],
    [
        _start(),
        _counted(device_id=0),
        _counted(device_id=1),
        _counted(device_id=0),
        _counted(device_id=1),
    ],
    # Device ids `normaliseDeviceId` reads alike, or as no device.
    [_start(), _counted(device_id="1"), _counted(device_id=1.0)],
    [_start(), _counted(device_id=""), _counted(device_id=None), _counted()],
    [_start(), _counted(device_id="abc"), _counted(device_id=True)],
    # The scope and core range set are part of a buffer's identity.
    [_start(1), _counted(), _start(2), _counted()],
    [_start(1), _counted(), _start(1), _counted()],
    [_start(None), _counted(), _start(), _counted()],
    [_start("1"), _counted(), _start(1), _counted()],
    [{"node_type": "function_start"}, _counted(), _start(), _counted()],
    # Only a copy on another device depends on the scope: a same-device repeat counts
    # twice whatever the identity, while a copy elsewhere folds only within one scope.
    [_start(10), _counted(device_id=0), _start(20), _counted(device_id=1)],
    [_start(10), _counted(device_id=0), _start(10), _counted(device_id=1)],
    [_counted(device_id=0), _start(20), _counted(device_id=1)],
    [_counted(device_id=0), _start(None), _counted(device_id=1)],
    [
        {"node_type": "function_start"},
        _counted(device_id=0),
        _start(20),
        _counted(device_id=1),
    ],
    [_start(), _counted(core_range_set="{[(x=0,y=0) - (x=1,y=1)]}"), _counted()],
    [_start(), _counted(core_range_set=None), _counted()],
    [_start(), _counted(size="4096"), _counted(size=4096), _counted(size="4096.0")],
    # Nodes and params the walk passes over.
    [_start(), 5, "text", [], {}, {"node_type": None}, _counted()],
    [
        _start(),
        {"node_type": "circular_buffer_allocate"},
        {"node_type": "circular_buffer_allocate", "params": None},
        {"node_type": "circular_buffer_allocate", "params": "abc"},
        {"node_type": "circular_buffer_allocate", "params": [1]},
        _counted(),
    ],
    [
        _start(),
        {"node_type": "buffer_allocate", "params": {"address": "1", "size": "1"}},
    ],
]

_ADDRESSES = ("1000", "2000", 3000, None, "abc")
_SIZES = ("4096", 512, "0", "1.5", "abc")
_DEVICES = (None, 0, 1, "1")
_RANGES = (None, "{[(x=0,y=0) - (x=0,y=0)]}", "{[(x=1,y=1) - (x=1,y=1)]}")
_FLAGS = (None, 0, 1, "1")


def _seeded_graph(rng: random.Random) -> List[object]:
    graph: List[object] = []
    for _ in range(rng.randint(0, 12)):
        if rng.random() < 0.2:
            graph.append(_start(rng.choice((1, 2, 3, None))))
            continue
        params: Dict[str, object] = {}
        for key, choices in (
            ("address", _ADDRESSES),
            ("size", _SIZES),
            ("device_id", _DEVICES),
            ("core_range_set", _RANGES),
            ("globally_allocated", _FLAGS),
        ):
            value = rng.choice(choices)
            if value is not None or rng.random() < 0.5:
                params[key] = value
        graph.append(_cb(**params))
    return graph


def _figure(value: float) -> object:
    # As JSON writes the app's number: an integral one without a point.
    return int(value) if math.isfinite(value) and value.is_integer() else value


def _case(graph: List[object]) -> Dict[str, object]:
    return {
        "graph": graph,
        "allocations": [
            [_figure(address), _figure(size)]
            for address, size in circular_buffer_allocations(graph)
        ],
    }


def _generate_golden() -> Dict[str, object]:
    rng = random.Random(_SEED)
    graphs = _CURATED + [_seeded_graph(rng) for _ in range(_SEEDED_GRAPHS)]
    return {"graphs": [_case(graph) for graph in graphs]}


def test_the_golden_matches_the_port():
    GOLDEN.check(_generate_golden())


def test_the_golden_covers_counted_and_skipped_buffers():
    cases = _generate_golden()["graphs"]
    assert isinstance(cases, list)
    counts = [len(case["allocations"]) for case in cases]
    assert 0 in counts
    assert any(count > 1 for count in counts)


def test_a_mesh_folds_where_a_same_device_repeat_counts_twice():
    fold = circular_buffer_allocations(
        [_start(), _counted(device_id=0), _counted(device_id=1)]
    )
    repeat = circular_buffer_allocations(
        [_start(), _counted(device_id=0), _counted(device_id=0)]
    )

    assert fold == [(1000.0, 4096.0)]
    assert repeat == [(1000.0, 4096.0)] * 2


def test_the_ts_spec_reads_this_golden():
    GOLDEN.check_spec_reads_it()
