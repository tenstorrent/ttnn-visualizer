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
from typing import Dict, List, Optional

from ttnn_visualizer.agent.captured_graph import UnreadableGraphError, parse_graph
from ttnn_visualizer.agent.failures import call_site as trace_call_site
from ttnn_visualizer.agent.scope_outcomes import is_device_operation, scope_pairing

_FUNCTION_START = "function_start"
_FUNCTION_END = "function_end"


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
    """Frame 0 of the trace, as `getCallSiteFrame` in `src/functions/stackTraceSource.ts`
    finds it, reduced to what labels and opens it.

    Read by `failures.call_site`, so a frame on line 0 or past `2**31` is no call site
    here, where the app would label it; no real trace has one.
    """
    frame = trace_call_site(trace)
    if frame is None:
        return None
    return {"file": frame["file"], "line": frame["line"]}


__all__ = [
    "call_site",
    "device_operation_names",
    "graph_nodes",
    "linkable_device_operations",
]
