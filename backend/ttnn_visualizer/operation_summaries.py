# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""What `GET /api/operation-summaries` derives from each operation's graph and trace. #2460

The app shell (the footer range slider, the report-link status and the load recorder)
reads a few fields of every operation. Before this, it read them from the whole
operations list, which carries each operation's captured graph and stack trace text:
most of its bytes. These are the fields it needs, derived on the server, so the shell
never downloads either.

Each derivation restates what the app computes at fetch from the full list, and must
give the same answer. `test_operation_summaries_parity.py` writes a golden of these
functions' answers, and `tests/operationSummariesParity.spec.ts` holds the app's to it.
"""

import json
import re
from typing import Dict, List, Optional

from ttnn_visualizer.agent.captured_graph import UnreadableGraphError, parse_graph
from ttnn_visualizer.agent.scope_outcomes import is_device_operation, scope_pairing

_FUNCTION_START = "function_start"
_FUNCTION_END = "function_end"

# `LINE_BREAK_REGEX` and `TRACE_FRAME_REGEX` in `src/functions/stackTraceSource.ts`,
# restated with JavaScript's semantics rather than shared with `parse_frames`, whose
# `splitlines()` also breaks at U+2028 and others: a path holding one is a frame in the
# app and none there (`TestFrameParity`). JavaScript's `.` stops at U+2028 and U+2029
# as well as CR and LF, and its `\d` is ASCII only.
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_TRACE_FRAME = re.compile(
    r'[ \t]*File "([^"]*)", line ([0-9]+), in [^\n\r\u2028\u2029]*'
)
# A line past any file's is the trace's text, as `failures._call_site` bounds it, and an
# integer this wide would not fit the response.
_MAX_SOURCE_LINE = 1 << 31


def graph_nodes(raw: object) -> Optional[List[Dict]]:
    """A captured graph's nodes as the app reads them, or `None` when it is not JSON.

    Read as the app reads the full list's graph: empty text is no nodes (the list sends
    `[]`), and JSON that is not a list is no nodes (`Array.isArray` guards every walk).
    Text that is not JSON at all makes the full list's body unparseable, so it is
    reported rather than read as no nodes. Entries that are not objects are dropped;
    the app has never met one, since the capture writes only objects.
    """
    if not raw:
        return []
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str):
        return None
    try:
        nodes = parse_graph(raw)
    except UnreadableGraphError:
        try:
            json.loads(raw)
        except ValueError:
            return None
        return []
    return [node for node in nodes if isinstance(node, dict)]


def _name(node: Dict) -> Optional[str]:
    params = node.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    return name if isinstance(name, str) else None


def linkable_device_operations(nodes: List[Dict]) -> Dict[str, List[Dict[str, object]]]:
    """`getLinkableDeviceOperations` in `src/functions/linkableDeviceOperations.ts`.

    The device operations that can have produced a perf row, in start and end order,
    each with the `function_start` node that opens its scope. A scope counts only when
    a non-aborted end of the same name closes it.

    Lenient where `_device_operation_names` in `agent/linking.py` refuses: a lifecycle
    node without a name pairs and is skipped, as the app skips it, so the shell's link
    matches the one the app computes from the full list.
    """
    start_by_end, aborted_ends = scope_pairing(nodes)
    completed = {
        end: start for end, start in start_by_end.items() if end not in aborted_ends
    }
    completed_starts = set(completed.values())

    starts: List[Dict[str, object]] = []
    ends: List[Dict[str, object]] = []
    for index, node in enumerate(nodes):
        node_type = node.get("node_type")
        if node_type == _FUNCTION_START and index in completed_starts:
            scopes, start = starts, index
        elif node_type == _FUNCTION_END and index in completed:
            scopes, start = ends, completed[index]
        else:
            continue
        name = _name(node)
        if name is not None and is_device_operation(name):
            scopes.append({"name": name, "start_node_id": nodes[start].get("id")})
    return {"starts": starts, "ends": ends}


def device_operation_names(nodes: List[Dict]) -> List[str]:
    """`getDeviceOperationNames` in `src/functions/linkableDeviceOperations.ts`.

    Every device operation the graph starts, failed launches included: the operations
    list filter is where a user goes looking for the failed one.
    """
    names: List[str] = []
    for node in nodes:
        if node.get("node_type") != _FUNCTION_START:
            continue
        name = _name(node)
        if name is not None and is_device_operation(name):
            names.append(name)
    return names


def call_site(trace: object) -> Optional[Dict[str, object]]:
    """`{file, line}` of frame 0, as `getCallSiteFrame` in `src/functions/stackTraceSource.ts`
    finds it: the first line, split where the app splits, that is a frame.

    Read one line at a time and stopping there, as the app does. A frame on line 0 or
    past `2**31` is no call site here, where the app would label it; no real trace has
    one. A trace that is not text (a BLOB) names no frame.
    """
    if not isinstance(trace, str):
        return None
    start = 0
    while True:
        line_break = _LINE_BREAK.search(trace, start)
        end = line_break.start() if line_break else len(trace)
        match = _TRACE_FRAME.fullmatch(trace, start, end)
        if match is not None:
            digits = match.group(2).lstrip("0") or "0"
            line = int(digits) if len(digits) < 12 else _MAX_SOURCE_LINE
            if not 0 < line < _MAX_SOURCE_LINE:
                return None
            return {"file": match.group(1), "line": line}
        if line_break is None:
            return None
        start = line_break.end()


__all__ = [
    "call_site",
    "device_operation_names",
    "graph_nodes",
    "linkable_device_operations",
]
