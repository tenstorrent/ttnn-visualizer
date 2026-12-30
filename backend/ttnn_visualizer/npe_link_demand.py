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
from typing import Iterable, Optional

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

# To three decimals, like every other figure the index stores.
_DECIMALS_SCALE = 1000


def _largest(figures: Iterable[object]) -> float:
    return max(
        (
            figure
            for figure in figures
            if isinstance(figure, (float, int)) and not isinstance(figure, bool)
        ),
        default=0,
    )


def _noc_link_bandwidth(name: str, noc: object, rows: list) -> Optional[float]:
    """The bandwidth at which a NoC's busiest router link, a row in bytes per cycle, is the
    `max_link_demand` it gives in percent; None unless the timestep has both."""
    percent = _largest([noc.get("max_link_demand")]) if isinstance(noc, dict) else 0
    if percent <= 0:
        return None
    links = [f"{name}_{direction}" for direction in _DIRECTIONS]
    busiest = _largest(
        row[LINK_DEMAND_INDEX]
        for row in rows
        if isinstance(row, list)
        and len(row) > LINK_DEMAND_INDEX
        and row[LINK_NAME_INDEX] in links
    )
    bandwidth = busiest * 100 / percent
    return bandwidth if 0 < bandwidth < math.inf else None


def _timestep_link_bandwidth(timestep: object) -> Optional[float]:
    """The bandwidth by the first of a timestep's NoCs that tells, or None."""
    if not isinstance(timestep, dict):
        return None
    nocs, rows = timestep.get("noc"), timestep.get("link_demand")
    if not isinstance(nocs, dict) or not isinstance(rows, list):
        return None
    for name, noc in nocs.items():
        bandwidth = _noc_link_bandwidth(name, noc, rows)
        if bandwidth is not None:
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
    scale = math.nan if bandwidth is None else 100 * _DECIMALS_SCALE / bandwidth
    for row in link_demand:
        if type(row) is not list or len(row) <= LINK_DEMAND_INDEX:
            continue
        demand = row[LINK_DEMAND_INDEX]
        if type(demand) is not float and type(demand) is not int:
            continue
        scaled = demand * scale + 0.5
        row[LINK_DEMAND_INDEX] = (
            math.floor(scaled) / _DECIMALS_SCALE
            if math.isfinite(scaled)
            else UNKNOWN_DEMAND
        )


__all__ = [
    "ARCHITECTURE_LINK_BANDWIDTH",
    "LINK_DEMAND_INDEX",
    "UNKNOWN_DEMAND",
    "architecture_link_bandwidth",
    "convert_link_demand",
    "link_bandwidth",
    "traced_link_bandwidth",
]
