# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Parity between the two places that turn a trace's link demand into percent. #2826

`npe_link_demand.py` converts every trace the server reads, and
`src/functions/npeLinkDemand.ts` the ones the browser parses itself. This test converts
curated and seeded traces here and writes them to a golden file, and
`tests/npeLinkDemandParity.spec.ts` asserts the app gives the same rows from the same
traces.

    pnpm run agent:parity-golden    <- regenerates tests/data/npeLinkDemandParity.json
"""

import copy
import random
from typing import Dict, List

from ttnn_visualizer.npe_link_demand import (
    UNKNOWN_DEMAND,
    convert_link_demand,
    link_bandwidth,
)
from ttnn_visualizer.tests.parity_golden import Golden

GOLDEN = Golden("npeLinkDemandParity", __file__)
_SEED = 2826

NORTH, SOUTH = "NOC1_NORTH", "NOC0_SOUTH"
EAST, WEST, PORT = "NOC0_EAST", "NOC1_WEST", "NOC0_IN"


def _step(*rows: object, **maxima: object) -> Dict:
    """A timestep with these rows, and each NoC's `max_link_demand` in percent."""
    return {
        "link_demand": list(rows),
        "noc": {noc: {"max_link_demand": percent} for noc, percent in maxima.items()},
    }


def _trace(arch: object, *steps: object) -> Dict:
    return {"common_info": {"arch": arch}, "timestep_data": list(steps)}


def _curated() -> Dict[str, Dict]:
    full = [0, 1, 2, WEST, 60.9], [0, 1, 1, EAST, 30.0], [0, 1, 1, PORT, 45]
    return {
        "a Wormhole trace without maxima": _trace("wormhole_b0", _step(*full)),
        "a Blackhole trace without maxima": _trace("blackhole", _step(*full)),
        "an architecture without a known bandwidth": _trace("quasar", _step(*full)),
        "no architecture": {"timestep_data": [_step(*full)]},
        "an architecture that is not a name": _trace(7, _step(*full)),
        "its own bandwidth, before its architecture's": _trace(
            "wormhole_b0", _step(*full, NOC0=20.0, NOC1=56.25)
        ),
        "already in percent": _trace("wormhole_b0", _step(*full, NOC0=30.0, NOC1=60.9)),
        "a later timestep that tells": _trace(
            "quasar",
            None,
            {},
            _step(NOC0=0.0),
            _step([0, 1, 1, PORT, 45.0], NOC0=50.0),
            _step([0, 1, 1, EAST, 0.0], NOC0=50.0),
            _step([0, 1, 1, EAST, 45.0], NOC0=None),
            _step([0, 1, 1, EAST, 45.0], NOC0=True),
            {"link_demand": [[0, 1, 1, EAST, 45.0]], "noc": {"NOC0": 50.0}},
            # As tt-npe wrote its figures until June 2025.
            {
                "link_demand": [[0, 1, 1, EAST, 45.0]],
                "noc": {"NOC0": ["max_link_demand", 50.0]},
            },
            {"link_demand": None, "noc": {"NOC0": {"max_link_demand": 50.0}}},
            _step([0, 1, 1, EAST, 45.0], NOC0=50.0),
        ),
        "a busier NoC1 without a maximum": _trace(
            "quasar",
            _step([0, 1, 1, EAST, 15.0], [0, 1, 1, WEST, 60.0], NOC0=50.0, NOC1=None),
        ),
        "a busier NoC0 without a maximum": _trace(
            "quasar",
            _step([0, 1, 1, EAST, 60.0], [0, 1, 1, WEST, 15.0], NOC0=None, NOC1=50.0),
        ),
        **{
            f"{busiest} as the busiest link": _trace(
                "quasar",
                _step(
                    [0, 1, 1, busiest, 45.0], [0, 1, 1, quieter, 15.0], **{noc: 150.0}
                ),
            )
            for noc, busiest, quieter in (
                ("NOC0", EAST, SOUTH),
                ("NOC0", SOUTH, EAST),
                ("NOC1", NORTH, WEST),
                ("NOC1", WEST, NORTH),
            )
        },
        "a NoC that is null": _trace(
            "quasar",
            {
                "link_demand": [[0, 1, 1, EAST, 15.0], [0, 1, 1, WEST, 45.0]],
                "noc": {"NOC0": None, "NOC1": {"max_link_demand": 150.0}},
            },
        ),
        "a maximum so small that the bandwidth is infinite": _trace(
            "wormhole_b0", _step([0, 1, 1, EAST, 45.0], NOC0=5e-324)
        ),
        "link names that are not text": _trace(
            "quasar",
            _step(
                [0, 1, 1, [EAST], 60.0],
                [0, 1, 1, None, 60.0],
                [0, 1, 1, 7, 60.0],
                [0, 1, 1, EAST, 15.0],
                NOC0=50.0,
            ),
        ),
        # In JavaScript, "EAST" cut at the underscore it lacks is "EAS".
        "link names without an underscore": _trace(
            "quasar",
            _step(
                [0, 1, 1, "NOC0EAST", 60.0],
                [0, 1, 1, "EAST", 60.0],
                [0, 1, 1, EAST, 15.0],
                EAS=50.0,
                NOC0=50.0,
            ),
        ),
        "a NoC name with an underscore": _trace(
            "quasar", _step([0, 1, 1, "NOC_0_EAST", 45.0], NOC=50.0, NOC_0=150.0)
        ),
        'a NoC named "" and a link named "EAST"': _trace(
            "quasar",
            _step([0, 1, 1, "EAST", 60.0], [0, 1, 1, "_EAST", 45.0], **{"": 150.0}),
        ),
        "rows that give no demand, beside one that does": _trace(
            "quasar",
            _step(
                None,
                7,
                EAST,
                [],
                [0, 1, 1, EAST],
                [0, 1, 1, EAST, None],
                [0, 1, 1, EAST, "60"],
                [0, 1, 1, EAST, True],
                [0, 1, 1, EAST, 15.0],
                NOC0=50.0,
            ),
        ),
        "a demand past what a number holds in percent": _trace(
            "wormhole_b0", _step([0, 1, 1, EAST, 1.7e308], [0, 1, 1, WEST, -1.7e308])
        ),
        "a row with its fabric scope": _trace(
            "wormhole_b0", _step([0, 1, 1, EAST, 15.0, None], [0, 1, 1, WEST, 15.0, 2])
        ),
    }


def _random_trace(rng: random.Random) -> Dict:
    """A trace of three timesteps that gives its bandwidth from one of them on, or never."""
    arch, carried = rng.choice(
        [("wormhole_b0", 30.0), ("blackhole", 60.900001525878906), ("quasar", 28.1)]
    )
    steps = []
    tells_from = rng.randrange(4)
    for index in range(3):
        rows: List[List] = [
            [rng.randrange(2), 1, 1, rng.choice([EAST, WEST, PORT]), demand]
            for demand in (rng.uniform(0.001, 400.0) for _ in range(12))
        ]
        busiest = {
            noc: max((r[4] for r in rows if r[3] == link), default=0.0) * 100 / carried
            for noc, link in (("NOC0", EAST), ("NOC1", WEST))
        }
        steps.append(_step(*rows, **(busiest if index >= tells_from else {})))
    return _trace(arch, *steps)


def _converted(trace: Dict) -> Dict:
    trace = copy.deepcopy(trace)
    steps = trace["timestep_data"]
    bandwidth = link_bandwidth(trace.get("common_info"), steps)
    for step in steps:
        if isinstance(step, dict):
            convert_link_demand(step.get("link_demand"), bandwidth)
    return trace


def _cases() -> List[Dict]:
    rng = random.Random(_SEED)
    traces = {
        **_curated(),
        **{f"seeded {i}": _random_trace(rng) for i in range(20)},
    }
    return [
        {"name": name, "trace": trace, "converted": _converted(trace)}
        for name, trace in traces.items()
    ]


def test_the_golden_matches_the_converter():
    GOLDEN.check({"cases": _cases()})


def test_the_seeded_traces_reach_both_a_known_and_an_unknown_bandwidth():
    demands = {
        row[4] == UNKNOWN_DEMAND
        for case in _cases()
        if case["name"].startswith("seeded")
        for step in case["converted"]["timestep_data"]
        for row in step["link_demand"]
    }

    assert demands == {True, False}


def test_the_ts_spec_reads_this_golden():
    GOLDEN.check_spec_reads_it()
