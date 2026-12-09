# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Captured-graph nodes for the circular-buffer tests, built in one place. #2185

`test_agent_circular_buffers.py`, `test_agent_failure_parity.py` and
`test_agent_failures.py` all build these nodes; one builder keeps a node's shape from
drifting between them when the port starts reading another param. A module rather than
helpers in ``conftest.py``, for the reason ``event_log_readers.py`` gives.

Values are written as given. A capture writes strings or integers, never a float; the
parity golden feeds both, to hold the app's `parseInt` reading of them.
"""

from typing import Dict, List, Optional

# Two by two cores, in the legacy corner syntax most local captures write.
CORE_RANGE_SET = "{[(x=0,y=0) - (x=1,y=1)]}"


def circular_buffer(
    address: object = "100",
    size: object = "4096",
    core_range_set: Optional[str] = CORE_RANGE_SET,
    device_id: object = None,
    globally_allocated: object = "0",
) -> Dict:
    """A `circular_buffer_allocate` node; a None range or device is left out."""
    params: Dict = {"address": address, "size": size}
    if core_range_set is not None:
        params["core_range_set"] = core_range_set
    params["globally_allocated"] = globally_allocated
    if device_id is not None:
        params["device_id"] = device_id
    return {"node_type": "circular_buffer_allocate", "params": params}


class CapturedGraph:
    """A graph whose nodes carry the ids the app keys snapshots by, in order.

    It opens with `capture_start`, which the app's walk skips.
    """

    def __init__(self) -> None:
        self.nodes: List[object] = [
            {"id": 0, "node_type": "capture_start", "params": {}}
        ]
        # The names of the scopes `end` has not closed, innermost last.
        self._open: List[str] = []

    def add(self, node: object) -> "CapturedGraph":
        """Append `node`, numbered next unless it is not a dict or has an id."""
        if isinstance(node, dict) and "id" not in node:
            node = {"id": len(self.nodes), **node}
        self.nodes.append(node)
        return self

    def start(self, name: str, stacking_level: Optional[int] = None) -> "CapturedGraph":
        node: Dict = {"node_type": "function_start", "params": {"name": name}}
        if stacking_level is not None:
            node["stacking_level"] = stacking_level
        self._open.append(name)
        return self.add(node)

    def end(self, name: Optional[str] = None, **params: object) -> "CapturedGraph":
        """A `function_end`, named after the innermost scope `end` has not closed, as a
        capture names it, unless `name` says otherwise. Scopes pair ends to starts by
        name, so an end without one would close nothing. #2099

        `params` adds the rest, such as `aborted`. A named end closes the innermost open
        scope of that name and those inside it, as the app pairs it; one naming no open
        scope closes nothing.
        """
        if name is None:
            name = self._open.pop() if self._open else None
        elif name in self._open:
            del self._open[len(self._open) - 1 - self._open[::-1].index(name) :]
        named: Dict = {} if name is None else {"name": name}
        return self.add({"node_type": "function_end", "params": {**named, **params}})

    def capture_end(self) -> "CapturedGraph":
        """The node every real graph ends with, which lets the modal's sort move the
        last launch's free-all after its buffers."""
        return self.add({"node_type": "capture_end", "params": {}})

    def free_all(self, device_id: object = None) -> "CapturedGraph":
        """A launch's free-all; a capture names its device, and a None one is left out."""
        params: Dict = {} if device_id is None else {"device_id": device_id}
        return self.add(
            {"node_type": "circular_buffer_deallocate_all", "params": params}
        )

    def cb(
        self,
        address: object = "100",
        size: object = "4096",
        core_range_set: Optional[str] = CORE_RANGE_SET,
        device_id: object = None,
        globally_allocated: object = "0",
    ) -> "CapturedGraph":
        return self.add(
            circular_buffer(
                address, size, core_range_set, device_id, globally_allocated
            )
        )

    def tensor(self) -> "CapturedGraph":
        # Read by the app's tensor arm of the same loop; the port passes it over.
        return self.add(
            {
                "node_type": "buffer_allocate",
                "params": {
                    "address": "900",
                    "type": "L1",
                    "size": "65536",
                    "num_cores": "64",
                },
            }
        )
