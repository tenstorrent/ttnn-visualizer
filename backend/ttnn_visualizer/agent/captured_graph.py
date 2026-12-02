# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Reading a captured graph's JSON into the nodes every port walks. #2185

Shared so the link, the failure tools and the circular-buffer port read a graph one way:
the same refusal for one that is not a list of nodes, and the same `counter` rename the
app applies at fetch (`updateDeviceOperationId`, `src/hooks/useAPI.tsx`), so a port
reading node ids never meets an older capture's `counter` on its own.
"""

import json
from typing import List

import orjson


class UnreadableGraphError(ValueError):
    """A captured graph that is not a JSON list of nodes."""


class GraphNotAListError(UnreadableGraphError):
    """A captured graph that is JSON, but not a list of nodes."""


def parse_graph(raw: str, strict: bool = False) -> List[object]:
    """A captured graph's nodes, with an older capture's `counter` renamed to `id`.

    Raises `UnreadableGraphError` when `raw` is not a JSON list. Renamed in place, as
    the app does: the nodes are this call's own.

    `strict` reads only what orjson reads. That is nearer the browser's `JSON.parse`,
    which refuses `NaN` and `Infinity` as orjson does, and it yields only values orjson
    can write back: integers within 64 bits, nesting within its limits.
    """
    try:
        nodes = orjson.loads(raw)
    except orjson.JSONDecodeError as error:
        if strict:
            raise UnreadableGraphError(str(error)) from None
        # orjson refuses what `json` reads (`NaN`, `Infinity`, numbers past a double's
        # range, nesting past 1,024), so only a graph it refuses pays for the slower
        # parse. An integer past 64 bits it reads as a float, as `JSON.parse` does.
        try:
            nodes = json.loads(raw)
        except (ValueError, RecursionError) as error:
            raise UnreadableGraphError(str(error)) from None
    if not isinstance(nodes, list):
        raise GraphNotAListError("not a list of nodes")
    for node in nodes:
        if isinstance(node, dict) and "counter" in node:
            counter = node.pop("counter")
            # JSON holds no `undefined`, so an `id` key present is one the app keeps.
            node.setdefault("id", counter)
    return nodes


__all__ = ["GraphNotAListError", "UnreadableGraphError", "parse_graph"]
