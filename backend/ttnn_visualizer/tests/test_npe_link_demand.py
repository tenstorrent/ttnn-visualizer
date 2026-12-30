# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""What a link of a tt-npe trace carries, and its rows' demand in percent of that. #2826"""

import math
import re
from pathlib import Path
from typing import Optional

import pytest
from ttnn_visualizer.device_architecture import DeviceArchitecture
from ttnn_visualizer.npe_link_demand import (
    ARCHITECTURE_LINK_BANDWIDTH,
    UNKNOWN_DEMAND,
    convert_link_demand,
    link_bandwidth,
)

_FRONTEND = Path(__file__).resolve().parents[3] / "src" / "functions"

EAST = "NOC0_EAST"
WEST = "NOC1_WEST"
PORT = "NOC0_IN"


def _row(link: object, demand: object) -> list:
    return [0, 2, 1, link, demand]


def _step(*rows: object, **maxima: object) -> dict:
    """A timestep with these rows, and each NoC's `max_link_demand` in percent."""
    return {
        "link_demand": list(rows),
        "noc": {
            noc: {"avg_link_demand": 1.0, "max_link_demand": percent}
            for noc, percent in maxima.items()
        },
    }


def _arch(name: object) -> dict:
    return {"version": "1.0.0", "arch": name}


def _percent(demand: float, bandwidth: Optional[float]) -> object:
    row = _row(EAST, demand)
    convert_link_demand([row], bandwidth)
    return row[4]


class _CountedRows(list):
    """A timestep's rows, counting how often they are gone through."""

    passes = 0

    def __iter__(self):
        self.passes += 1
        return super().__iter__()


class TestLinkBandwidth:
    @pytest.mark.parametrize(
        "written, percent, bandwidth",
        [
            # As tt-npe writes them: a float's demand, and a double's percentage.
            (224.80001831054688, 749.3333943684896, 30.0),
            (320.0, 525.4515139758053, 60.9),
            (28.125, 25.0, 112.5),
        ],
        ids=["wormhole", "blackhole", "a-model-of-the-users-own"],
    )
    def test_a_timestep_that_gives_its_busiest_link_both_ways_tells_it(
        self, written, percent, bandwidth
    ):
        steps = [_step(_row(WEST, 1.5), _row(EAST, written), NOC0=percent, NOC1=5.0)]

        assert link_bandwidth(_arch("grendel"), steps) == pytest.approx(bandwidth)

    def test_the_traces_own_figure_comes_before_its_architectures(self):
        steps = [_step(_row(EAST, 45.0), NOC0=100.0)]

        assert link_bandwidth(_arch("wormhole_b0"), steps) == 45.0

    def test_a_trace_already_in_percent_is_left_as_it_is(self):
        rows = [_row(EAST, 218.667), _row(WEST, 100.0), _row(PORT, 0.123)]
        steps = [_step(*rows, NOC0=218.667, NOC1=100.0)]

        bandwidth = link_bandwidth(_arch("wormhole_b0"), steps)
        convert_link_demand(rows, bandwidth)

        assert bandwidth == 100.0
        assert [row[4] for row in rows] == [218.667, 100.0, 0.123]

    @pytest.mark.parametrize("direction", ["NORTH", "SOUTH", "EAST", "WEST"])
    def test_a_link_to_any_neighbour_can_be_the_busiest(self, direction):
        steps = [_step(_row(f"NOC1_{direction}", 45.0), NOC1=100.0)]

        assert link_bandwidth(_arch("grendel"), steps) == 45.0

    @pytest.mark.parametrize(
        "step",
        [
            _step(_row(EAST, 15.0), _row(WEST, 60.0), NOC0=50.0, NOC1=None),
            _step(_row(EAST, 60.0), _row(WEST, 15.0), NOC0=None, NOC1=50.0),
        ],
        ids=["noc0", "noc1"],
    )
    def test_a_nocs_maximum_is_held_against_its_own_links(self, step):
        """The other NoC is busier and gives no maximum."""
        assert link_bandwidth(_arch("grendel"), [step]) == 30.0

    def test_a_cores_own_port_is_not_the_link_its_maximum_names(self):
        """tt-npe's per-NoC maximum is over the links between routers only."""
        steps = [_step(_row(PORT, 60.0), _row(EAST, 15.0), NOC0=50.0)]

        assert link_bandwidth(_arch("grendel"), steps) == 30.0

    @pytest.mark.parametrize(
        "rows",
        [
            [_row("NOC0_SOUTH", 45.0), _row(EAST, 15.0)],
            [_row(EAST, 15.0), _row("NOC0_SOUTH", 45.0)],
        ],
        ids=["busiest-first", "busiest-last"],
    )
    def test_a_nocs_maximum_is_that_of_its_busiest_link(self, rows):
        assert link_bandwidth(_arch("grendel"), [_step(*rows, NOC0=100.0)]) == 45.0

    @pytest.mark.parametrize("noc", ["NOC_0", "NOC0_EAST", ""])
    def test_a_link_is_named_for_its_noc_whatever_the_noc_is_called(self, noc):
        steps = [_step(_row(f"{noc}_EAST", 45.0), **{noc: 100.0})]

        assert link_bandwidth(_arch("grendel"), steps) == 45.0

    def test_the_first_noc_that_tells_it_is_the_one_believed(self):
        rows = [_row(EAST, 45.0), _row(WEST, 30.0)]

        assert link_bandwidth({}, [_step(*rows, NOC0=100.0, NOC1=100.0)]) == 45.0
        assert link_bandwidth({}, [_step(*rows, NOC1=100.0, NOC0=100.0)]) == 30.0

    def test_a_timesteps_rows_are_gone_through_once_for_all_its_nocs(self):
        """A trace can name as many NoCs as it has rows."""
        rows = _CountedRows([_row(EAST, 45.0)])
        others = {f"NOC{noc}": 100.0 for noc in range(1, 100)}
        step = {**_step(**others, NOC0=100.0), "link_demand": rows}

        assert link_bandwidth(_arch("grendel"), [step]) == 45.0
        assert rows.passes == 1

    def test_rows_are_not_gone_through_where_no_noc_gives_a_maximum(self):
        rows = _CountedRows([_row(EAST, 45.0)])
        step = {**_step(NOC0=0.0, NOC1=None), "link_demand": rows}

        assert link_bandwidth(_arch("blackhole"), [step]) == 60.9
        assert rows.passes == 0

    @pytest.mark.parametrize(
        "silent",
        [
            _step(NOC0=0.0, NOC1=0.0),
            _step(_row(PORT, 60.0), NOC0=0.0),
            _step(_row(PORT, 60.0), NOC0=200.0),
            _step(_row(EAST, 60.0)),
            _step(_row(EAST, 60.0), NOC0=None),
            _step(_row(EAST, 60.0), NOC0=True),
            _step(_row(EAST, 60.0), NOC0="200.0"),
            _step(_row(EAST, True), NOC0=200.0),
            _step(_row(EAST, "60.0"), NOC0=200.0),
            _step(_row(7, 60.0), NOC0=200.0),
            _step(_row([EAST], 60.0), NOC0=200.0),
            _step(_row("EAST", 60.0), **{"": 200.0}),
            _step([0, 2, 1, EAST], EAST, None, NOC0=200.0),
            _step(_row(EAST, 1e300), NOC0=1e-300),
            _step(_row(EAST, -60.0), NOC0=-200.0),
            {"link_demand": [_row(EAST, 60.0)], "noc": {"NOC0": 200.0}},
            {"link_demand": [_row(EAST, 60.0)], "noc": [200.0]},
            # As tt-npe wrote its figures until June 2025.
            {
                "link_demand": [_row(EAST, 60.0)],
                "noc": {"NOC0": ["max_link_demand", 200.0]},
            },
            {"link_demand": EAST, "noc": {"NOC0": {"max_link_demand": 200.0}}},
            {},
            None,
            7,
        ],
        ids=[
            "idle",
            "ports-only",
            "ports-with-a-maximum",
            "no-nocs",
            "null-maximum",
            "bool-maximum",
            "text-maximum",
            "bool-demand",
            "text-demand",
            "numeric-link",
            "link-in-a-list",
            "a-direction-and-no-noc",
            "not-rows",
            "past-a-float",
            "negative",
            "a-noc-that-is-no-object",
            "nocs-in-a-list",
            "figures-in-a-list",
            "rows-in-no-list",
            "empty",
            "null",
            "number",
        ],
    )
    def test_a_timestep_that_does_not_say_both_leaves_it_to_the_next(self, silent):
        telling = _step(_row(EAST, 45.0), NOC0=100.0)

        assert link_bandwidth(_arch("blackhole"), [silent, telling]) == 45.0
        assert link_bandwidth(_arch("blackhole"), [silent]) == 60.9

    @pytest.mark.parametrize(
        "name, bandwidth",
        [
            ("wormhole_b0", 30.0),
            ("Wormhole", 30.0),
            ("blackhole", 60.9),
            ("quasar", None),
            ("grendel", None),
            ("T3K", None),
            ("", None),
            (None, None),
            (7, None),
        ],
    )
    def test_a_trace_that_does_not_say_goes_by_its_architecture(self, name, bandwidth):
        steps = [{"link_demand": [_row(EAST, 45.0)], "noc": {"NOC0": {}}}]

        assert link_bandwidth(_arch(name), steps) == bandwidth

    @pytest.mark.parametrize("common_info", [None, [], "wormhole_b0", {}])
    def test_a_trace_that_names_no_architecture_has_none(self, common_info):
        assert link_bandwidth(common_info, []) is None


class TestConvertLinkDemand:
    @pytest.mark.parametrize("bandwidth", [30.0, 60.9])
    @pytest.mark.parametrize("percent", [0.0, 50.0, 100.0, 150.0, 618.75])
    def test_a_link_asked_for_a_share_of_its_bandwidth_reads_as_that_share(
        self, bandwidth, percent
    ):
        assert _percent(bandwidth * percent / 100, bandwidth) == percent

    def test_a_full_link_reads_100_however_its_bandwidth_was_told(self):
        """Cut to three decimals rather than rounded, some of these would read 99.999."""
        for demand in (30.0, 60.900001525878906, 28.1, 7.3):
            for percent in (33.3333333, 47.1, 99.9999999, 250.7):
                told = link_bandwidth(
                    {}, [_step(_row(EAST, demand * percent / 100), NOC0=percent)]
                )

                assert _percent(demand, told) == 100.0

    def test_a_whole_number_is_converted_as_the_same_float_is(self):
        assert _percent(45, 30.0) == _percent(45.0, 30.0) == 150.0
        assert type(_percent(45, 30.0)) is float

    def test_a_link_with_no_known_bandwidth_has_no_percentage(self):
        rows = [_row(EAST, 45.0), _row(PORT, 0), _row(WEST, 0.0)]

        convert_link_demand(rows, None)

        assert [row[4] for row in rows] == [UNKNOWN_DEMAND] * 3

    @pytest.mark.parametrize("demand", [1.7e308, -1.7e308, math.nan, math.inf])
    def test_a_demand_past_what_a_float_holds_in_percent_has_none(self, demand):
        assert _percent(demand, 30.0) == UNKNOWN_DEMAND

    @pytest.mark.parametrize(
        "row",
        [
            [],
            [0, 2, 1, EAST],
            _row(EAST, None),
            _row(EAST, "45.0"),
            _row(EAST, True),
            _row(EAST, [45.0]),
            {"demand": 45.0},
            "0,2,1,NOC0_EAST,45.0",
            None,
            7,
        ],
    )
    @pytest.mark.parametrize("bandwidth", [30.0, None])
    def test_a_row_without_a_demand_is_left_as_it_is(self, row, bandwidth):
        rows = [row, _row(EAST, 15.0)]

        convert_link_demand(rows, bandwidth)

        assert rows[0] is row
        assert rows[1][4] == (UNKNOWN_DEMAND if bandwidth is None else 50.0)

    @pytest.mark.parametrize("link_demand", [None, {}, EAST, 7])
    def test_what_is_not_a_list_of_rows_is_left_alone(self, link_demand):
        convert_link_demand(link_demand, 30.0)

    def test_a_rows_other_cells_are_kept(self):
        row = [3, 2, 1, EAST, 15.0, None]

        convert_link_demand([row], 30.0)

        assert row == [3, 2, 1, EAST, 50.0, None]


def test_the_browsers_copy_gives_each_architecture_the_same_bandwidth():
    source = (_FRONTEND / "npeLinkDemand.ts").read_text(encoding="utf-8")
    table = re.search(r"ARCHITECTURE_LINK_BANDWIDTH[^{]*{(.*?)}", source, re.DOTALL)
    assert table is not None

    assert {
        DeviceArchitecture[name]: float(bandwidth)
        for name, bandwidth in re.findall(
            r"\[DeviceArchitecture\.(\w+)\]: ([\d.]+)", table.group(1)
        )
    } == ARCHITECTURE_LINK_BANDWIDTH
