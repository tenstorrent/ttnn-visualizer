# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Which device operations in a captured graph failed to launch. #2154

A port of `getScopePairing`, `getCompletedScopeIndices` and `getDeviceOperationNames`
(`src/functions/linkableDeviceOperations.ts`) and of `getScopeOutcomes` and
`getFailedDeviceOperationNames` (`src/functions/scopeOutcomes.ts`); mirror a change there.
"""

from typing import Dict, Iterator, List, Optional, Set, Tuple

FUNCTION_START = "function_start"
FUNCTION_END = "function_end"
# See `isAbortedEnd`: graph params are strings, but a boolean is read the same.
_ABORTED_PARAM_VALUE = "true"


def is_device_operation(name: str) -> bool:
    """`isDeviceOperation` in `src/functions/filterOperations.ts`, kept identical."""
    return (
        name != ""
        and "(torch)" not in name
        and "::" not in name
        and "ttnn." not in name
    )


def node_name(node: Dict) -> Optional[str]:
    """A lifecycle node's `params.name`, or `None` when it has no string name."""
    params = node.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    return name if isinstance(name, str) else None


def _is_aborted_end(node: Dict) -> bool:
    params = node.get("params")
    aborted = params.get("aborted") if isinstance(params, dict) else None
    return aborted is True or aborted == _ABORTED_PARAM_VALUE


def scope_pairing(nodes: List[Dict]) -> Tuple[Dict[int, int], Set[int]]:
    """Each end's start, pairing an end with the latest open start of its name.

    One stack of open starts per name, so an end never walks past starts of other
    names: a graph of N starts and N ends of different names pairs in linear time.
    """
    open_starts_by_name: Dict[Optional[str], List[int]] = {}
    start_by_end: Dict[int, int] = {}
    aborted_ends: Set[int] = set()
    for index, node in enumerate(nodes):
        node_type = node.get("node_type")
        if node_type == FUNCTION_START:
            open_starts_by_name.setdefault(node_name(node), []).append(index)
            continue
        if node_type != FUNCTION_END:
            continue
        open_starts = open_starts_by_name.get(node_name(node))
        if not open_starts:
            continue
        start_by_end[index] = open_starts.pop()
        if _is_aborted_end(node):
            aborted_ends.add(index)
    return start_by_end, aborted_ends


def completed_scopes(nodes: List[Dict]) -> Dict[int, int]:
    """Each end's start, for the scopes a non-aborted end closes.

    `getCompletedScopeIndices`, as the end-to-start pairs it reads its indices from.
    """
    start_by_end, aborted_ends = scope_pairing(nodes)
    return {
        end: start for end, start in start_by_end.items() if end not in aborted_ends
    }


def _failed_starts(nodes: List[Dict]) -> Set[int]:
    """The start index of every scope that failed, reading a scope left open as failed.

    Called only for an operation with a recorded error, which is what makes an open
    scope a failure rather than a capture cut short.
    """
    start_by_end, aborted_ends = scope_pairing(nodes)
    open_scopes: List[Tuple[int, Optional[int]]] = []
    failed: Set[int] = set()

    for index, node in enumerate(nodes):
        node_type = node.get("node_type")
        if node_type == FUNCTION_START:
            level = node.get("stacking_level")
            level = (
                level
                if isinstance(level, int) and not isinstance(level, bool)
                else None
            )
            # A sibling no deeper than the innermost open scope closes it: older
            # tt-metal left it open when it failed.
            while (
                level is not None
                and open_scopes
                and open_scopes[-1][1] is not None
                and open_scopes[-1][1] >= level
            ):
                failed.add(open_scopes.pop()[0])
            open_scopes.append((index, level))
        elif node_type == FUNCTION_END:
            start = start_by_end.get(index)
            if start is None or all(scope[0] != start for scope in open_scopes):
                continue
            while open_scopes[-1][0] != start:
                failed.add(open_scopes.pop()[0])
            open_scopes.pop()
            if index in aborted_ends:
                failed.add(start)

    failed.update(scope[0] for scope in open_scopes)
    return failed


def _device_operation_starts(nodes: List[Dict]) -> Iterator[Tuple[int, str]]:
    """Each `function_start` naming a device operation, with its index."""
    for index, node in enumerate(nodes):
        if node.get("node_type") != FUNCTION_START:
            continue
        name = node_name(node)
        if name is not None and is_device_operation(name):
            yield index, name


def device_operation_names(nodes: List[Dict]) -> List[str]:
    """Every device operation the graph starts, failed launches included.

    `getDeviceOperationNames`: the operations list filter is where a user goes looking
    for the failed one.
    """
    return [name for _, name in _device_operation_starts(nodes)]


def failed_device_operation_names(nodes: object) -> List[str]:
    """The device operations whose launch did not complete, in captured order."""
    if not isinstance(nodes, list):
        return []
    graph = [node if isinstance(node, dict) else {} for node in nodes]
    failed = _failed_starts(graph)
    return [name for index, name in _device_operation_starts(graph) if index in failed]


__all__ = [
    "FUNCTION_END",
    "FUNCTION_START",
    "completed_scopes",
    "device_operation_names",
    "failed_device_operation_names",
    "is_device_operation",
    "node_name",
    "scope_pairing",
]
