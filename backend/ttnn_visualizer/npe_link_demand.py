# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The demand on a tt-npe trace's links, in percent of what a link carries.

tt-npe scales a trace's averages and maxima by link bandwidth, but writes each
`link_demand` row in bytes per cycle. Every read of a trace converts its rows here, so
the app's index and the agent tools give a link the same figure. #2826

`src/functions/npeLinkDemand.ts` does the same where the browser parses the trace.
"""

import math
from typing import Dict, Iterable, Optional, TypeGuard

from ttnn_visualizer.device_architecture import DeviceArchitecture, architecture_of

# link_demand rows are [chip_id, y, x, noc_id, demand], as the frontend's NPE_LINK.
LINK_NAME_INDEX = 3
LINK_DEMAND_INDEX = 4

# A demand that cannot be given in percent. The app shows it as no figure.
UNKNOWN_DEMAND = -1.0

# Bytes per cycle, as tt-npe's device models have it. Only for a trace that does not say
# itself, and only for real models: tt-npe's Quasar figure is a placeholder.
ARCHITECTURE_LINK_BANDWIDTH = {
    DeviceArchitecture.WORMHOLE: 30.0,
    DeviceArchitecture.BLACKHOLE: 60.9,
}

# A NoC's `max_link_demand` covers its links between routers, `NOC0_EAST` and the like,
# and leaves out a core's own ports, `_IN` and `_OUT`.
_DIRECTIONS = ("NORTH", "SOUTH", "EAST", "WEST")

# Three decimals, the most the app shows, for this and every other figure the index stores.
DECIMALS_SCALE = 1000


def _is_figure(value: object) -> TypeGuard[float]:
    return isinstance(value, (float, int)) and not isinstance(value, bool)


def _busiest_by_noc(rows: list) -> Dict[str, float]:
    """The demand on each NoC's busiest link between routers. In one pass over the rows
    for all of them, as a trace can name as many NoCs as it has rows."""
    busiest_by_noc: Dict[str, float] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) <= LINK_DEMAND_INDEX:
            continue
        link, demand = row[LINK_NAME_INDEX], row[LINK_DEMAND_INDEX]
        if not isinstance(link, str) or not _is_figure(demand):
            continue
        noc, separator, direction = link.rpartition("_")
        # "EAST" alone has no separator, so it is no link of a NoC named "".
        if separator and direction in _DIRECTIONS:
            busiest_by_noc[noc] = max(busiest_by_noc.get(noc, demand), demand)
    return busiest_by_noc


def _timestep_link_bandwidth(timestep: object) -> Optional[float]:
    """The bandwidth at which a NoC's busiest router link, a row in bytes per cycle, is the
    `max_link_demand` it gives in percent. By the first of a timestep's NoCs that has
    both, or None."""
    if not isinstance(timestep, dict):
        return None
    nocs, rows = timestep.get("noc"), timestep.get("link_demand")
    if not isinstance(nocs, dict) or not isinstance(rows, list):
        return None
    busiest_by_noc: Optional[Dict[str, float]] = None
    for name, noc in nocs.items():
        percent = noc.get("max_link_demand") if isinstance(noc, dict) else None
        if not _is_figure(percent) or percent <= 0:
            continue
        if busiest_by_noc is None:
            busiest_by_noc = _busiest_by_noc(rows)
        bandwidth = busiest_by_noc.get(name, 0) * 100 / percent
        if 0 < bandwidth < math.inf:
            return bandwidth
    return None


def traced_link_bandwidth(timesteps: Iterable[object]) -> Optional[float]:
    """What a link carries by the trace's own figures, in bytes per cycle: from the first
    timestep that tells, as a trace is of one device model.

    So a model of the user's own, or a device this app does not know, is read by its own
    bandwidth, and rows already in percent give 100 and stay as they are.
    """
    for timestep in timesteps:
        bandwidth = _timestep_link_bandwidth(timestep)
        if bandwidth is not None:
            return bandwidth
    return None


def architecture_link_bandwidth(common_info: object) -> Optional[float]:
    """What tt-npe has a link of the trace's architecture carry, or None if unknown."""
    name = common_info.get("arch") if isinstance(common_info, dict) else None
    return ARCHITECTURE_LINK_BANDWIDTH.get(architecture_of(name))


def link_bandwidth(common_info: object, timesteps: Iterable[object]) -> Optional[float]:
    """What a link of the trace carries, in bytes per cycle, or None where nothing says."""
    traced = traced_link_bandwidth(timesteps)
    return architecture_link_bandwidth(common_info) if traced is None else traced


def convert_link_demand(link_demand: object, bandwidth: Optional[float]) -> None:
    """Rewrite each row's demand from bytes per cycle to percent of `bandwidth`, or to
    `UNKNOWN_DEMAND` where that is None. A row that gives no demand is left as it is.

    Rounded, not cut as the index cuts its other figures: a link asked for all it can
    carry must read 100, never 99.999.
    """
    if not isinstance(link_demand, list):
        return
    # NaN makes every product no number, as a demand past what a float holds does.
    scale = math.nan if bandwidth is None else 100 * DECIMALS_SCALE / bandwidth
    for row in link_demand:
        if type(row) is not list or len(row) <= LINK_DEMAND_INDEX:
            continue
        demand = row[LINK_DEMAND_INDEX]
        if type(demand) is not float and type(demand) is not int:
            continue
        scaled = demand * scale + 0.5
        row[LINK_DEMAND_INDEX] = (
            math.floor(scaled) / DECIMALS_SCALE
            if math.isfinite(scaled)
            else UNKNOWN_DEMAND
        )


__all__ = [
    "ARCHITECTURE_LINK_BANDWIDTH",
    "DECIMALS_SCALE",
    "LINK_DEMAND_INDEX",
    "UNKNOWN_DEMAND",
    "architecture_link_bandwidth",
    "convert_link_demand",
    "link_bandwidth",
    "traced_link_bandwidth",
]
