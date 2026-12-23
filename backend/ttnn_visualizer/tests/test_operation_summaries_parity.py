# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Parity between the operation summaries and what the app derives from the full list. #2460

`summarise_graph` and `call_site` in `operation_summaries.py` restate, for
`GET /api/operation-summaries`, three things the app computes at fetch from
`GET /api/operations`: `getLinkableDeviceOperations` and `getDeviceOperationNames`
(`src/functions/linkableDeviceOperations.ts`), which the
report link and the operations filter read, and `getCallSiteFrame`
(`src/functions/stackTraceSource.ts`), which labels and opens an operation's source.
This test feeds the port curated and seeded graphs and traces and writes its answers to
a golden file; `tests/operationSummariesParity.spec.ts` asserts the app's functions give
the same answers from the same inputs.

Graphs are held as the app reads them, after the `counter` rename, which
`test_operation_summaries.py` pins through the route. Only inputs where the two sides
are meant to agree: no frame on line 0 or past `2**31` (`call_site` reads those as no
call site, where the app labels them), and no trace that is neither text nor `None`
(`getCallSiteFrame` takes a string or `null`).

    pnpm run agent:parity-golden    <- regenerates tests/data/operationSummariesParity.json
"""

import json
import random
from typing import Dict, List, Optional

from ttnn_visualizer.operation_summaries import (
    call_site,
    frame_files,
    graph_nodes,
    summarise_graph,
)
from ttnn_visualizer.tests.parity_golden import Golden

GOLDEN = Golden("operationSummariesParity", __file__)
_SEED = 2460
_SEEDED_GRAPHS = 200

# Device operations, and names the device operation filter leaves out.
_NAMES = (
    "BinaryDeviceOperation",
    "MatmulDeviceOperation",
    "ttnn::add",
    "ttnn.add",
    "tt::tt_metal::Program",
    "aten::add (torch)",
    "",
)
_OTHER_NODE_TYPES = ("capture_start", "capture_end", "buffer_allocate", "tensor")


def _start(node_id: object, name: Optional[str], **params) -> Dict:
    node: Dict = {"id": node_id, "node_type": "function_start", "params": dict(params)}
    if name is not None:
        node["params"]["name"] = name
    return node


def _end(node_id: object, name: Optional[str], **params) -> Dict:
    node = _start(node_id, name, **params)
    node["node_type"] = "function_end"
    return node


_CURATED_GRAPHS: List[List[Dict]] = [
    [],
    # A device operation inside the composite that launches it.
    [
        _start(0, "ttnn::add"),
        _start(1, "BinaryDeviceOperation"),
        _end(2, "BinaryDeviceOperation"),
        _end(3, "ttnn::add"),
    ],
    # Nested device operations: the child closes first, so the orders differ.
    [
        _start(0, "MatmulDeviceOperation"),
        _start(1, "BinaryDeviceOperation"),
        _end(2, "BinaryDeviceOperation"),
        _end(3, "MatmulDeviceOperation"),
    ],
    # Sequential scopes of one name pair each end with the latest open start.
    [
        _start(0, "BinaryDeviceOperation"),
        _end(1, "BinaryDeviceOperation"),
        _start(2, "BinaryDeviceOperation"),
        _end(3, "BinaryDeviceOperation"),
    ],
    # Aborted, as a string and as a boolean, and a value that is neither.
    [
        _start(0, "MatmulDeviceOperation"),
        _end(1, "MatmulDeviceOperation", aborted="true"),
        _start(2, "BinaryDeviceOperation"),
        _end(3, "BinaryDeviceOperation", aborted=True),
        _start(4, "BinaryDeviceOperation"),
        _end(5, "BinaryDeviceOperation", aborted="false"),
    ],
    # A start no end closes, as an older capture leaves a failed launch.
    [
        _start(0, "MatmulDeviceOperation"),
        _start(1, "BinaryDeviceOperation"),
        _end(2, "BinaryDeviceOperation"),
    ],
    # An end with no start of its name.
    [_end(0, "BinaryDeviceOperation"), _start(1, "MatmulDeviceOperation")],
    # Nameless lifecycle nodes pair with each other and are no device operation.
    [
        _start(0, None),
        _start(1, "BinaryDeviceOperation"),
        _end(2, "BinaryDeviceOperation"),
        _end(3, None),
    ],
    # A nameless end closes no named start.
    [_start(0, "BinaryDeviceOperation"), _end(1, None)],
    # Names that are not strings are no name, so the end named 7 closes the start named
    # null; neither is a device operation, and the scope around them links. No graph here
    # can hold a null entry: `_graph_case` stores the graph after `graph_nodes` drops it,
    # so `tests/linkableDeviceOperations.spec.ts` alone covers one.
    [
        _start(0, "BinaryDeviceOperation"),
        {"id": 1, "node_type": "function_start", "params": {"name": None}},
        {"id": 2, "node_type": "function_end", "params": {"name": 7}},
        _end(3, "BinaryDeviceOperation"),
    ],
    # Params that are not an object, and a node with no id.
    [
        {"id": 0, "node_type": "function_start", "params": None},
        {"node_type": "function_start", "params": {"name": "BinaryDeviceOperation"}},
        {
            "id": 2,
            "node_type": "function_end",
            "params": {"name": "BinaryDeviceOperation"},
        },
        {"id": 3, "node_type": "function_end"},
    ],
    # The graph draws `Tensor::` frames, which the names leave out, and no composite,
    # Program, torch or `ttnn.` frame, nor one with an empty name.
    [
        _start(0, "ttnn::add"),
        _start(1, "Tensor::to_device"),
        _start(2, "BinaryDeviceOperation"),
        _start(3, "tt::tt_metal::Program"),
        _start(4, ""),
        _start(5, "aten::add (torch)"),
        _start(6, "ttnn.add"),
        _start(7, "Tensor::reshape (torch)"),
    ],
    # Nodes sharing an id are one frame, the last: `processInputsOutputs` keys a `Map`.
    [_start(0, "BinaryDeviceOperation"), _start(0, "ttnn::add")],
    [_start(0, "ttnn::add"), _start(0, "BinaryDeviceOperation")],
    [_start(1, "BinaryDeviceOperation"), _end(1, "BinaryDeviceOperation")],
    # Keys as a `Map` holds them: 1 and 1.0 are one, `true` and "1" are not 1, two
    # integers past 2^53 that read as one double are one, as are two missing ids; null
    # is not missing, and each list is its own key.
    [_start(1, "BinaryDeviceOperation"), _start(1.0, "MatmulDeviceOperation")],
    [_start(1, "BinaryDeviceOperation"), _start(True, "MatmulDeviceOperation")],
    [_start(1, "BinaryDeviceOperation"), _start("1", "MatmulDeviceOperation")],
    [
        _start(2**53, "BinaryDeviceOperation"),
        _start(2**53 + 1, "MatmulDeviceOperation"),
    ],
    [
        {"node_type": "function_start", "params": {"name": "BinaryDeviceOperation"}},
        {"node_type": "function_start", "params": {"name": "MatmulDeviceOperation"}},
        _start(None, "MatmulDeviceOperation"),
    ],
    [_start([1], "BinaryDeviceOperation"), _start([1], "MatmulDeviceOperation")],
    # Other node types between the lifecycle nodes.
    [
        {"id": 0, "node_type": "capture_start", "params": {}},
        _start(1, "BinaryDeviceOperation"),
        {"id": 2, "node_type": "buffer_allocate", "params": {"name": "x"}},
        _end(3, "BinaryDeviceOperation"),
        {"id": 4, "node_type": "capture_end", "params": {}},
    ],
]


def _seeded_graph(generator: random.Random) -> List[Dict]:
    nodes: List[Dict] = []
    for node_id in range(generator.randint(0, 12)):
        roll = generator.random()
        name = None if generator.random() < 0.05 else generator.choice(_NAMES)
        if roll < 0.1:
            nodes.append(
                {
                    "id": node_id,
                    "node_type": generator.choice(_OTHER_NODE_TYPES),
                    "params": {},
                }
            )
        elif roll < 0.55:
            nodes.append(_start(node_id, name))
        else:
            aborted = generator.choice((None, None, None, "true", True, "false"))
            params = {} if aborted is None else {"aborted": aborted}
            nodes.append(_end(node_id, name, **params))
    return nodes


_FRAME = '  File "{file}", line {line}, in {function}'
_CURATED_TRACES: List[Optional[str]] = [
    None,
    "",
    "no frames at all",
    _FRAME.format(file="/m/model.py", line=42, function="forward")
    + "\n    x = ttnn.add(a, b)\n",
    # Frame 0 is the call site, however many follow.
    "\n".join(
        _FRAME.format(file=f"/m/{name}.py", line=line, function="f")
        for name, line in (("inner", 3), ("outer", 30))
    ),
    # Text before the first frame.
    "Traceback (most recent call last):\n"
    + _FRAME.format(file="/m/model.py", line=7, function="<module>"),
    # Every line break the app splits on.
    "header\r\n" + _FRAME.format(file="/m/crlf.py", line=5, function="f") + "\r\n",
    "header\r" + _FRAME.format(file="/m/cr.py", line=6, function="f"),
    # A tab indent, an empty path, and a path with a space.
    "\t" + _FRAME.format(file="/m/tab.py", line=8, function="f").lstrip(),
    _FRAME.format(file="", line=9, function="f"),
    _FRAME.format(file="/m/my model.py", line=10, function="f"),
    # Not frames: a quote the path cannot hold, no line, no function.
    '  File "/m/a"b.py", line 1, in f',
    '  File "/m/model.py", line , in f',
    '  File "/m/model.py", line 1',
    "x = 1\n" + _FRAME.format(file="/m/last.py", line=2147483647, function="f"),
    # Breaks `splitlines()` takes and the app does not: inside a path they are part of
    # frame 0, and inside a function name U+2028 and U+2029 end JavaScript's `.`.
    "\n".join(
        _FRAME.format(file=file, line=line, function="f")
        for file, line in (("/m/a\u2028b.py", 3), ("/m/outer.py", 30))
    ),
    "\n".join(
        _FRAME.format(file=file, line=line, function="f")
        for file, line in (("/m/a\u2029\x85\x0b\x0c\x1c.py", 4), ("/m/outer.py", 40))
    ),
    _FRAME.format(file="/m/inner.py", line=5, function="f\u2028g")
    + "\n"
    + _FRAME.format(file="/m/outer.py", line=50, function="f"),
    # A digit JavaScript's `\d` does not take, and leading zeros it does.
    '  File "/m/model.py", line \u0663, in f\n'
    + _FRAME.format(file="/m/b.py", line=6, function="f"),
    '  File "/m/model.py", line 0000000000007, in f',
    # The function name is trimmed as JavaScript's `trim` trims: its whitespace set
    # differs from Python's `strip()` (U+FEFF is trimmed there, U+001C is not).
    _FRAME.format(file="/m/pad.py", line=11, function="  forward\t "),
    _FRAME.format(file="/m/bom.py", line=12, function="\ufeffforward\u00a0"),
    _FRAME.format(file="/m/sep.py", line=13, function="\x1cforward"),
    _FRAME.format(file="/m/empty.py", line=14, function=""),
    _FRAME.format(file="/m/blank.py", line=15, function="   "),
    # Past frame 0, where `call_site` stops, `frame_files` still reads every frame:
    # one on line 0 and one past `2**31` are frames, and an indent outside `[ \t]`
    # (a form feed, a no-break space, a line tabulation) is not.
    "\n".join(
        [_FRAME.format(file="/m/first.py", line=1, function="f")]
        + [
            _FRAME.format(file=file, line=line, function="f")
            for file, line in (("/m/zero.py", 0), ("/m/wide.py", 2**31 + 1))
        ]
        + [
            indent + _FRAME.format(file=file, line=2, function="f").lstrip()
            for indent, file in (
                ("\f", "/m/form-feed.py"),
                ("\u00a0", "/m/no-break.py"),
                (" \t ", "/m/mixed.py"),
            )
        ]
    ),
]


def _graph_case(nodes: List[Dict]) -> Dict[str, object]:
    # As the app holds the graph: the route reads the same text through `graph_nodes`.
    text = json.dumps(nodes)
    read = graph_nodes(text)
    summary = summarise_graph(text)
    assert read is not None and summary is not None
    return {"graph": read, **summary}


def _generate_golden() -> Dict[str, object]:
    generator = random.Random(_SEED)
    graphs = _CURATED_GRAPHS + [_seeded_graph(generator) for _ in range(_SEEDED_GRAPHS)]
    return {
        "graphs": [_graph_case(nodes) for nodes in graphs],
        "traces": [
            {
                "trace": trace,
                "call_site": call_site(trace),
                "frame_files": list(frame_files(trace)),
            }
            for trace in _CURATED_TRACES
        ],
    }


def test_the_golden_matches_the_port():
    GOLDEN.check(_generate_golden())


def test_the_golden_covers_linkable_and_unlinkable_scopes():
    graphs = _generate_golden()["graphs"]
    assert isinstance(graphs, list)

    def count(key: str) -> int:
        return sum(len(case["linkable_device_operations"][key]) for case in graphs)

    assert count("starts") and count("ends")
    # A device operation named but not linkable: a failed or unclosed launch.
    assert any(
        len(case["device_operation_names"])
        > len(case["linkable_device_operations"]["starts"])
        for case in graphs
    )


def test_the_golden_covers_frames_drawn_but_not_named_and_named_but_not_drawn():
    graphs = _generate_golden()["graphs"]
    assert isinstance(graphs, list)
    counts = [
        (case["graph_device_operation_count"], len(case["device_operation_names"]))
        for case in graphs
    ]
    # `Tensor::` frames are drawn and not named; a frame a later id replaces is named
    # and not drawn.
    assert any(drawn > named for drawn, named in counts)
    assert any(drawn < named for drawn, named in counts)


def test_the_golden_covers_traces_with_and_without_a_call_site():
    sites = [case["call_site"] for case in _generate_golden()["traces"]]
    assert None in sites
    assert any(site is not None for site in sites)


def test_the_golden_covers_traces_with_several_frames():
    # `frame_files` decides which paths a stack-source lookup may take, so the files
    # past frame 0 are held to the app's `parseStackTraceFrames` too.
    assert any(len(case["frame_files"]) > 1 for case in _generate_golden()["traces"])


def test_the_golden_covers_frames_only_frame_files_reads():
    # A frame `call_site` would not label, and an indent the frame pattern refuses:
    # where the two readers of the shared walk could come apart unseen.
    files = [
        file for case in _generate_golden()["traces"] for file in case["frame_files"]
    ]
    assert "/m/zero.py" in files and "/m/wide.py" in files and "/m/mixed.py" in files
    assert "/m/form-feed.py" not in files and "/m/no-break.py" not in files


def test_the_ts_spec_reads_this_golden():
    GOLDEN.check_spec_reads_it()
