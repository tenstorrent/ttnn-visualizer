# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""What `GET /api/operation-summaries` derives from each operation's graph and trace. #2460

For the app shell (the footer range slider, the report-link status and the load
recorder), which reads a few fields of every operation. The whole operations list
carries each operation's captured graph and stack trace text, most of its bytes; these
are the fields the shell needs, derived on the server, so a reader of them need not
download either.

Each derivation restates what the app computes at fetch from the full list, and must
give the same answer. `test_operation_summaries_parity.py` writes a golden of these
functions' answers, and `tests/operationSummariesParity.spec.ts` holds the app's to it.
"""

import re
from typing import Dict, Hashable, Iterator, List, Optional

from ttnn_visualizer.agent.captured_graph import (
    GraphNotAListError,
    UnreadableGraphError,
    parse_graph,
)
from ttnn_visualizer.agent.js_values import MISSING, js_map_key, js_trim
from ttnn_visualizer.agent.scope_outcomes import (
    FUNCTION_END,
    FUNCTION_START,
    completed_scopes,
    device_operation_names,
    is_device_operation,
    is_extended_device_operation,
    node_name,
)

GraphSummary = Dict[str, object]

EMPTY_GRAPH_SUMMARY: GraphSummary = {
    "device_operation_names": [],
    "graph_device_operation_count": 0,
    "linkable_device_operations": {"starts": [], "ends": []},
}

# The most graph text (characters, or bytes for a BLOB) the route parses for one
# operation, and the most bytes the hosted app reads in any one graph (`views.py`).
# Parsing turns text into objects several times its size; the largest graph in a real
# report is about 420 KB.
MAX_GRAPH_LENGTH = 16 * 1024 * 1024

# `LINE_BREAK_REGEX` and `TRACE_FRAME_REGEX` in `src/functions/stackTraceSource.ts`,
# restated with JavaScript's semantics rather than shared with `parse_frames`, whose
# `splitlines()` also breaks at U+2028 and others: a path holding one is a frame in the
# app and none there (`TestFrameParity`). JavaScript's `.` stops at U+2028 and U+2029
# as well as CR and LF, and its `\d` is ASCII only.
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_TRACE_FRAME = re.compile(
    r'[ \t]*File "([^"]*)", line ([0-9]+), in ([^\n\r\u2028\u2029]*)'
)
# A line past any file's is the trace's text, as `failures._call_site` bounds it, and an
# integer this wide would not fit the response.
_MAX_SOURCE_LINE = 1 << 31


def graph_nodes(raw: object) -> Optional[List[Dict]]:
    """A captured graph's nodes as the app reads them, or `None` when it is not JSON
    or is larger than `MAX_GRAPH_LENGTH`.

    Read as the app reads the full list's graph: empty text is no nodes (the list sends
    `[]`), and JSON that is not a list is no nodes (`Array.isArray` guards every walk).
    Text that is not JSON at all makes the full list's body unparseable, so it is
    reported rather than read as no nodes, as is text with `NaN` or `Infinity`, which
    `JSON.parse` refuses too. Entries that are not objects are dropped; the app has
    never met one, since the capture writes only objects.

    Read strictly (see `parse_graph`), so a number past a double's range or nesting
    past 1,024 levels is unreadable here, where the app would read it; no real capture
    has either.
    """
    if not raw:
        return []
    if isinstance(raw, bytes):
        if len(raw) > MAX_GRAPH_LENGTH:
            return None
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str) or len(raw) > MAX_GRAPH_LENGTH:
        return None
    try:
        nodes = parse_graph(raw, strict=True)
    except GraphNotAListError:
        return []
    except UnreadableGraphError:
        return None
    return [node for node in nodes if isinstance(node, dict)]


def _node_id(node: Dict) -> object:
    """A node's `id`, or `None` for one that is a list or object. Real ids are integers;
    a nested one could be read here but too deep to write back."""
    node_id = node.get("id")
    return None if isinstance(node_id, (list, dict)) else node_id


def linkable_device_operations(nodes: List[Dict]) -> Dict[str, List[Dict[str, object]]]:
    """`getLinkableDeviceOperations` in `src/functions/linkableDeviceOperations.ts`.

    The device operations that can have produced a perf row, in start and end order,
    each with the `function_start` node that opens its scope. A scope counts only when
    a non-aborted end of the same name closes it.

    Lenient where `_device_operation_names` in `agent/linking.py` refuses: a lifecycle
    node without a name pairs and is skipped, as the app skips it, so the shell's link
    matches the one the app computes from the full list.
    """
    completed = completed_scopes(nodes)
    completed_starts = set(completed.values())

    starts: List[Dict[str, object]] = []
    ends: List[Dict[str, object]] = []
    for index, node in enumerate(nodes):
        node_type = node.get("node_type")
        if node_type == FUNCTION_START and index in completed_starts:
            scopes, start = starts, index
        elif node_type == FUNCTION_END and index in completed:
            scopes, start = ends, completed[index]
        else:
            continue
        name = node_name(node)
        if name is not None and is_device_operation(name):
            scopes.append({"name": name, "start_node_id": _node_id(nodes[start])})
    return {"starts": starts, "ends": ends}


def graph_device_operation_count(nodes: List[Dict]) -> int:
    """`countDeviceOperations` in `src/components/operation-graph/opGraphDeviceSubgraph.ts`
    over the frames `processInputsOutputs` makes of the graph: how many device operations
    the operation graph draws for it, which the operations list never needs.

    `processInputsOutputs` keys the nodes by id in a `Map`, so of nodes sharing an id
    only the last is a frame. A frame is drawn when its name is a non-empty string
    `is_extended_device_operation` admits, which, unlike `device_operation_names`, takes
    `Tensor::` frames. #2460
    """
    by_id: Dict[Hashable, Dict] = {}
    for index, node in enumerate(nodes):
        by_id[js_map_key(node.get("id", MISSING), index)] = node
    count = 0
    for node in by_id.values():
        if node.get("node_type") != FUNCTION_START:
            continue
        name = node_name(node)
        if name and is_extended_device_operation(name):
            count += 1
    return count


def summarise_graph(raw: object) -> Optional[GraphSummary]:
    """One operation's graph fields of the summary, or `None` when its graph is
    unreadable (see `graph_nodes`)."""
    nodes = graph_nodes(raw)
    if nodes is None:
        return None
    return {
        "device_operation_names": device_operation_names(nodes),
        "graph_device_operation_count": graph_device_operation_count(nodes),
        "linkable_device_operations": linkable_device_operations(nodes),
    }


def _trace_frames(trace: object) -> Iterator["re.Match[str]"]:
    """Each line of *trace* that is a frame, split where the app splits, in order.

    The one walk `call_site` and `frame_files` both read, so the frame the app opens
    and the files it may ask for cannot come to be found differently. A trace that is
    not text (a BLOB) has no frame.
    """
    if not isinstance(trace, str):
        return
    start = 0
    while True:
        line_break = _LINE_BREAK.search(trace, start)
        end = line_break.start() if line_break else len(trace)
        match = _TRACE_FRAME.fullmatch(trace, start, end)
        if match is not None:
            yield match
        if line_break is None:
            return
        start = line_break.end()


def call_site(trace: object) -> Optional[Dict[str, object]]:
    """`{file, line, function}` of frame 0, as `getCallSiteFrame` in
    `src/functions/stackTraceSource.ts` finds it: the first line, split where the app
    splits, that is a frame. The function is the text after `, in `, trimmed as
    JavaScript's `trim` does.

    Read one line at a time and stopping there, as the app does. A frame on line 0 or
    past `2**31` is no call site here, where the app would label it; no real trace has
    one. A trace that is not text (a BLOB) names no frame.
    """
    match = next(_trace_frames(trace), None)
    if match is None:
        return None
    digits = match.group(2).lstrip("0") or "0"
    line = int(digits) if len(digits) < 12 else _MAX_SOURCE_LINE
    if not 0 < line < _MAX_SOURCE_LINE:
        return None
    return {
        "file": match.group(1),
        "line": line,
        "function": js_trim(match.group(3)),
    }


def frame_files(trace: object) -> Iterator[str]:
    """The file of every frame in *trace*, as `parseStackTraceFrames` in
    `src/functions/stackTraceSource.ts` finds them: the paths the app can ask a frame's
    source by. `tests/operationSummariesParity.spec.ts` holds the app to the golden
    `test_operation_summaries_parity.py` writes from this."""
    return (match.group(1) for match in _trace_frames(trace))


__all__ = [
    "EMPTY_GRAPH_SUMMARY",
    "MAX_GRAPH_LENGTH",
    "GraphSummary",
    "call_site",
    "frame_files",
    "graph_device_operation_count",
    "graph_nodes",
    "linkable_device_operations",
    "summarise_graph",
]
