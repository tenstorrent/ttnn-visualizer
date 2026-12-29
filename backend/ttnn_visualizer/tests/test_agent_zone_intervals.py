# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""`zone_intervals`: how long a zone that recurs within a run takes from one start to
the next, per device, core and RISC.

The fixtures write each RISC's rows in time order, as tt-metal does, and split runs the
way the reader must: at kernel starts and at changes of run host ID or trace replay.
#2155
"""

import dataclasses
import json
import logging
from contextlib import contextmanager
from itertools import zip_longest
from typing import List
from unittest.mock import patch

import pytest
from ttnn_visualizer import csv_queries
from ttnn_visualizer.agent import server, tools
from ttnn_visualizer.agent.handles import CacheVariant, ReportRegistry, load_report
from ttnn_visualizer.event_logging import McpToolOutcome
from ttnn_visualizer.models import Instance
from ttnn_visualizer.tests.mcp_calls import tool_call
from ttnn_visualizer.tests.smoke_capture import SMOKE_CAPTURE_DIR
from ttnn_visualizer.tests.test_agent_tools import (
    UNTYPED_HEADER,
    UNTYPED_ROWS,
    _write_devices,
)
from ttnn_visualizer.tests.test_device_log_columns import (
    MODERN_HEADER,
    PRE_RENAME_HEADER,
    modern_row,
    write_device_log,
)

# The fixtures' clock is 1000 MHz, so a thousand cycles is one microsecond.
RUN = 1024
LOOP = "LOOP"


def _zone(slot, x, y, risc, start, end, zone=LOOP, **ids):
    return [
        modern_row(slot, x, y, risc, start, zone, "ZONE_START", **ids),
        modern_row(slot, x, y, risc, end, zone, "ZONE_END", **ids),
    ]


def _run(slot, x, y, risc, kernel_start, loop_starts, zone=LOOP, width=100, **ids):
    """One kernel run on one RISC, with ``zone`` starting at each of ``loop_starts``."""
    kernel = f"{risc.split('_')[0]}-KERNEL"
    rows = [modern_row(slot, x, y, risc, kernel_start, kernel, "ZONE_START", **ids)]
    for start in loop_starts:
        rows += _zone(slot, x, y, risc, start, start + width, zone=zone, **ids)
    end = max(loop_starts, default=kernel_start) + width + 1
    rows.append(modern_row(slot, x, y, risc, end, kernel, "ZONE_END", **ids))
    return rows


def _every(start: int, step: int, count: int) -> List[int]:
    return [start + step * index for index in range(count)]


def _answer(directory, zone, **arguments):
    """The tool's answer on a fresh handle, or its refusal, and whether one pass of
    every zone gave it."""
    registry = ReportRegistry()
    load_report(registry, performance_path=str(directory))
    try:
        answer = tools.zone_intervals(registry, "report-1", zone, **arguments)
    except ValueError as refusal:
        answer = refusal
    kept = registry._reports.get(("report-1", CacheVariant.ZONE_INTERVALS))
    passed = getattr(kept, "zones", None)
    return answer, passed is not None and passed.intervals(zone) is not None


def _intervals(tmp_path, rows, zone=LOOP, header=MODERN_HEADER, held=True, **arguments):
    """The tool's answer, which must be the same read from one pass of every zone as
    read for the zone alone; ``held`` says whether the pass gives it, a refusal too: one
    of the arguments or of the log's shape reads no pass. #2248"""
    write_device_log(tmp_path, header, rows)
    answer, from_pass = _answer(tmp_path, zone, **arguments)
    with patch.object(
        csv_queries.DeviceLogProfilerQueries,
        "query_every_zone_intervals",
        return_value=None,
    ):
        alone, _ = _answer(tmp_path, zone, **arguments)
    assert from_pass == held
    if isinstance(answer, ValueError):
        assert (type(alone), str(alone)) == (type(answer), str(answer))
        raise answer
    assert alone == answer
    return answer


class TestIntervals:
    def test_an_interval_runs_start_to_start_within_a_run(self, tmp_path):
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100, 2100, 3600])

        answer = _intervals(tmp_path, rows)

        (timeline,) = answer["by_core_risc"]
        assert timeline == {
            "device": 0,
            "x": 1,
            "y": 1,
            "risc": "BRISC",
            "occurrences": 4,
            "runs": 1,
            "intervals": 3,
            "median_us": 1.0,
            "min_us": 1.0,
            "max_us": 1.5,
            "runs_at_marker_limit": 0,
        }
        assert answer["zone"] == LOOP
        assert answer["clock_mhz"] == 1000
        assert answer["arch"] == "wormhole_b0"
        assert "caveat" not in answer
        assert "by_core_risc_unlisted_too_long" not in answer

    def test_each_risc_is_its_own_timeline(self, tmp_path):
        """Their starts alternate in time, but a BRISC start and an NCRISC start are
        never an interval."""
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 2100]),
            *_run(0, 1, 1, "NCRISC", 0, [600, 3600]),
        ]

        answer = _intervals(tmp_path, rows)

        figures = {
            entry["risc"]: entry["median_us"] for entry in answer["by_core_risc"]
        }
        assert figures == {"BRISC": 2.0, "NCRISC": 3.0}

    def test_runs_hold_when_timelines_interleave_in_the_file(self, tmp_path):
        """One pass holds each timeline's open run, so a kernel start on one RISC must
        not end another's run, wherever their rows fall in the file."""
        brisc = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100, 2100]),
            *_run(0, 1, 1, "BRISC", 50_000, [50_100, 52_100]),
        ]
        ncrisc = _run(0, 1, 1, "NCRISC", 0, [150, 3150, 6150])
        other_device = _run(1, 1, 1, "BRISC", 0, [100, 1600])
        (tmp_path / "contiguous").mkdir()
        (tmp_path / "alternating").mkdir()

        contiguous = _intervals(
            tmp_path / "contiguous", [*brisc, *ncrisc, *other_device]
        )
        alternating = _intervals(
            tmp_path / "alternating",
            [
                row
                for rows in zip_longest(brisc, ncrisc, other_device)
                for row in rows
                if row
            ],
        )

        assert alternating["by_core_risc"] == contiguous["by_core_risc"]
        assert alternating["by_device"] == contiguous["by_device"]
        assert [entry["runs"] for entry in contiguous["by_core_risc"]] == [1, 1, 2]

    def test_devices_never_pool(self, tmp_path):
        """The same core on two devices: each device's clock is its own, so neither its
        intervals nor its summary may take the other's starts."""
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100, 2100]),
            *_run(1, 1, 1, "BRISC", 0, [150, 3150, 6150]),
        ]

        answer = _intervals(tmp_path, rows)

        assert [
            (device["device"], device["intervals"], device["median_us"])
            for device in answer["by_device"]
        ] == [(0, 2, 1.0), (1, 2, 3.0)]
        assert answer["device_count"] == 2

    def test_a_device_summary_reads_every_one_of_its_timelines(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
            *_run(0, 2, 1, "BRISC", 0, [100, 3100, 6100]),
            *_run(0, 2, 1, "NCRISC", 0, [100, 2100]),
        ]

        (device,) = _intervals(tmp_path, rows)["by_device"]

        assert device == {
            "device": 0,
            "cores": 2,
            "occurrences": 7,
            "runs": 3,
            "intervals": 4,
            "median_us": 2.5,
            "min_us": 1.0,
            "max_us": 3.0,
            "runs_at_marker_limit": 0,
        }

    def test_a_median_tied_once_rounded_ranks_the_larger_maximum_first(self, tmp_path):
        """Ranked on the figures shown: 1000.5 cycles shows as 1.0 us, as 1000 does."""
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100, 2101]),
            *_run(0, 2, 1, "BRISC", 0, [100, 1100, 2100, 3100, 4600]),
        ]

        answer = _intervals(tmp_path, rows)

        assert [
            (entry["x"], entry["median_us"], entry["max_us"])
            for entry in answer["by_core_risc"]
        ] == [(2, 1.0, 1.5), (1, 1.0, 1.001)]

    def test_devices_past_the_cap_are_counted(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
            *_run(1, 1, 1, "BRISC", 0, [100, 1100]),
        ]

        with patch.object(tools, "MAX_LIMIT", 1):
            answer = _intervals(tmp_path, rows)

        assert (answer["device_count"], len(answer["by_device"])) == (2, 1)

    def test_padded_cells_are_read_stripped(self, tmp_path):
        rows = [
            row.replace(",BRISC,", ", BRISC ,").replace(f",{LOOP},", f", {LOOP} ,")
            for row in _run(0, 1, 1, "BRISC", 0, [100, 1100])
        ]

        (timeline,) = _intervals(tmp_path, rows)["by_core_risc"]

        assert (timeline["risc"], timeline["intervals"]) == ("BRISC", 1)

    def test_a_tied_median_ranks_the_larger_maximum_first(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100, 2100, 4100]),
            *_run(0, 2, 1, "BRISC", 0, [100, 1100, 2100, 5100]),
        ]

        answer = _intervals(tmp_path, rows)

        assert [(entry["x"], entry["max_us"]) for entry in answer["by_core_risc"]] == [
            (2, 3.0),
            (1, 2.0),
        ]

    def test_timelines_rank_slowest_first_and_are_capped(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
            *_run(0, 2, 1, "BRISC", 0, [100, 3100]),
            *_run(0, 3, 1, "BRISC", 0, [100, 2100]),
        ]

        answer = _intervals(tmp_path, rows, limit=2)

        assert [entry["x"] for entry in answer["by_core_risc"]] == [2, 3]
        assert answer["returned"] == 2
        assert answer["timeline_count"] == 3

    def test_a_risc_name_too_long_to_show_is_counted_rather_than_listed(self, tmp_path):
        """Its intervals still count in its device's figures, which name no RISC."""
        at_bound = "R" * tools.MAX_RISC_NAME_LENGTH
        rows = [
            *_run(0, 1, 1, f"{at_bound}R", 0, [100, 3100]),
            *_run(0, 2, 1, at_bound, 0, [100, 2100]),
            *_run(0, 3, 1, "BRISC", 0, [100, 1100]),
        ]

        answer = _intervals(tmp_path, rows, limit=1)

        assert [(entry["x"], entry["risc"]) for entry in answer["by_core_risc"]] == [
            (2, at_bound)
        ]
        assert answer["by_core_risc_unlisted_too_long"] == 1
        assert answer["timeline_count"] == 3
        assert answer["by_device"][0]["max_us"] == 3.0
        assert f"{at_bound}R" not in json.dumps(answer)

    def test_a_risc_name_too_long_to_show_past_the_limit_is_still_counted(
        self, tmp_path
    ):
        long_risc = "R" * (tools.MAX_RISC_NAME_LENGTH + 1)
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 3100]),
            *_run(0, 2, 1, "NCRISC", 0, [100, 2100]),
            *_run(0, 3, 1, long_risc, 0, [100, 1100]),
        ]

        answer = _intervals(tmp_path, rows, limit=1)

        assert [(entry["x"], entry["risc"]) for entry in answer["by_core_risc"]] == [
            (1, "BRISC")
        ]
        assert answer["by_core_risc_unlisted_too_long"] == 1

    def test_a_zone_only_on_risc_names_too_long_to_show_still_has_device_figures(
        self, tmp_path
    ):
        long_risc = "R" * (tools.MAX_RISC_NAME_LENGTH + 1)

        answer = _intervals(tmp_path, _run(0, 1, 1, long_risc, 0, [100, 1100]))

        assert (answer["by_core_risc"], answer["returned"]) == ([], 0)
        assert answer["by_core_risc_unlisted_too_long"] == 1
        assert answer["timeline_count"] == 1
        assert answer["by_device"][0]["cores"] == 1
        assert answer["by_device"][0]["median_us"] == 1.0

    def test_the_zone_name_is_matched_whole(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100], zone="LOOP-INNER"),
            *_run(0, 2, 1, "BRISC", 0, [100, 2100]),
        ]

        answer = _intervals(tmp_path, rows, zone=f"  {LOOP} ")

        assert [entry["x"] for entry in answer["by_core_risc"]] == [2]


class TestRuns:
    def test_a_kernel_start_ends_a_run(self, tmp_path):
        """Two runs under one run host ID, as a cached program's relaunch can be: the
        gap from the first run's last start to the second's first is dispatch."""
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
            *_run(0, 1, 1, "BRISC", 50_000, [50_100, 51_100]),
        ]

        (timeline,) = _intervals(tmp_path, rows)["by_core_risc"]

        assert (timeline["runs"], timeline["intervals"], timeline["max_us"]) == (
            2,
            2,
            1.0,
        )

    def test_a_new_run_host_id_ends_a_run_without_a_kernel_start(self, tmp_path):
        rows = [
            *_zone(0, 1, 1, "BRISC", 100, 200, run=1),
            *_zone(0, 1, 1, "BRISC", 1100, 1200, run=1),
            *_zone(0, 1, 1, "BRISC", 9100, 9200, run=2),
            *_zone(0, 1, 1, "BRISC", 10_100, 10_200, run=2),
        ]

        (timeline,) = _intervals(tmp_path, rows)["by_core_risc"]

        assert (timeline["runs"], timeline["intervals"], timeline["max_us"]) == (
            2,
            2,
            1.0,
        )

    def test_a_trace_replay_is_parted_by_its_kernel_start(self, tmp_path):
        """A traced op's replays share their run host ID, and each starts its kernel."""
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100], trace=3, counter=1),
            *_run(0, 1, 1, "BRISC", 9000, [9100, 10_100], trace=3, counter=2),
        ]

        (timeline,) = _intervals(tmp_path, rows)["by_core_risc"]

        assert (timeline["runs"], timeline["intervals"], timeline["max_us"]) == (
            2,
            2,
            1.0,
        )

    def test_trace_cells_that_change_at_a_flush_do_not_part_a_run(self, tmp_path):
        """As on a real all-gather capture: the trace cells fill in at the end of the
        profiler's flush, partway through one zone of one kernel run."""
        flushed = {"trace": 0, "counter": 1}
        rows = [
            modern_row(0, 1, 1, "NCRISC", 0, "NCRISC-KERNEL", "ZONE_START"),
            *_zone(0, 1, 1, "NCRISC", 100, 200),
            modern_row(0, 1, 1, "NCRISC", 1100, LOOP, "ZONE_START"),
            *_zone(0, 1, 1, "NCRISC", 1150, 1480, zone="PROFILER-NOC-QUICK-SEND")[:1],
            modern_row(
                0,
                1,
                1,
                "NCRISC",
                1480,
                "PROFILER-NOC-QUICK-SEND",
                "ZONE_END",
                **flushed,
            ),
            modern_row(0, 1, 1, "NCRISC", 1500, LOOP, "ZONE_END", **flushed),
            *_zone(0, 1, 1, "NCRISC", 2100, 2200, **flushed),
            *_zone(0, 1, 1, "NCRISC", 3100, 3200, **flushed),
            modern_row(0, 1, 1, "NCRISC", 3300, "NCRISC-KERNEL", "ZONE_END", **flushed),
        ]

        answer = _intervals(tmp_path, rows)

        (timeline,) = answer["by_core_risc"]
        assert (timeline["runs"], timeline["occurrences"]) == (1, 4)
        # 1100 to 2100 times the flush as well, so it is left out.
        assert (timeline["intervals"], timeline["max_us"]) == (2, 1.0)
        assert answer["caveat"] == (
            "1 intervals of 'LOOP' spanned one of the device profiler's own zones, such "
            "as a flush of its full buffer partway through a run, and were left out, "
            "since they time the profiler as well."
        )

    def test_the_profilers_own_zone_can_be_timed(self, tmp_path):
        """Asked for, a profiler zone is not a flush in the way of its own intervals."""
        rows = _run(
            0, 1, 1, "BRISC", 0, [100, 1100, 2100], zone="PROFILER-NOC-QUICK-PUSH"
        )

        answer = _intervals(tmp_path, rows, zone="PROFILER-NOC-QUICK-PUSH")

        assert answer["by_core_risc"][0]["intervals"] == 2
        assert "caveat" not in answer

    def test_runs_carry_across_chunks(self, tmp_path):
        """The log is read a chunk at a time, and a run's state outlives its chunk."""
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100, 3100]),
            *_run(0, 1, 1, "BRISC", 50_000, [50_100, 52_100]),
            *_run(1, 1, 1, "BRISC", 0, _every(100, 1000, 125)),
        ]
        whole = _intervals(tmp_path, rows)

        with patch.object(csv_queries, "CSV_CHUNK_SIZE", 3):
            chunked = _intervals(tmp_path, rows)

        assert chunked == whole
        assert [entry["runs_at_marker_limit"] for entry in whole["by_device"]] == [0, 1]

    def test_a_zone_that_starts_once_a_run_has_no_intervals(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100]),
            *_run(0, 1, 1, "BRISC", 50_000, [50_100]),
        ]

        answer = _intervals(tmp_path, rows, zone="BRISC-KERNEL")

        assert answer["by_core_risc"] == []
        assert answer["timeline_count"] == 0
        (device,) = answer["by_device"]
        assert (device["occurrences"], device["runs"], device["median_us"]) == (
            2,
            2,
            None,
        )
        # Its ends are read too, so nothing is unpaired.
        assert answer["caveat"] == (
            "'BRISC-KERNEL' never started twice in one run on any core's RISC, so it "
            "has no intervals: a firmware or kernel zone marks each run once, and a "
            "zone inside a loop needs two iterations in one run."
        )

    def test_timelines_without_intervals_are_counted_not_ranked(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
            *_run(0, 2, 1, "BRISC", 0, [100]),
        ]

        answer = _intervals(tmp_path, rows)

        assert [entry["x"] for entry in answer["by_core_risc"]] == [1]
        assert answer["caveat"] == (
            "1 of 2 core-RISC timelines have no usable intervals of 'LOOP', so they "
            "are not ranked."
        )

    def test_a_zone_whose_every_interval_is_left_out_is_not_said_never_to_recur(
        self, tmp_path
    ):
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100])
        rows[3:3] = _zone(0, 1, 1, "BRISC", 500, 510, zone="PROFILER-NOC-QUICK-PUSH")

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"] == []
        assert answer["caveat"].startswith(
            "'LOOP' started more than once in a run, but none of its intervals is "
            "usable: each was left out for a reason given below. 1 intervals of"
        )

    def test_a_pre_rename_log_reads_begin_and_end(self, tmp_path):
        rows = [
            f"0,1,1,BRISC,1,{cycles},0,0,{RUN},{zone},{phase},1,k.cc"
            for cycles, zone, phase in [
                (0, "BRISC-KERNEL", "begin"),
                (100, LOOP, "begin"),
                (200, LOOP, "end"),
                (2100, LOOP, "begin"),
                (2200, LOOP, "end"),
                (2300, "BRISC-KERNEL", "end"),
            ]
        ]

        (timeline,) = _intervals(tmp_path, rows, header=PRE_RENAME_HEADER)[
            "by_core_risc"
        ]

        assert timeline["median_us"] == 2.0


class TestMarkerLimit:
    CAPACITY = csv_queries.L1_ZONE_MARKER_CAPACITY

    def test_a_run_that_fills_the_l1_buffer_is_counted(self, tmp_path):
        """125 zones are 250 markers, all one run can record."""
        rows = _run(0, 1, 1, "ERISC", 0, _every(100, 1000, self.CAPACITY // 2))

        answer = _intervals(tmp_path, rows)

        (timeline,) = answer["by_core_risc"]
        assert timeline["runs_at_marker_limit"] == 1
        assert answer["by_device"][0]["runs_at_marker_limit"] == 1
        assert "filled its L1 profiler buffer: 250 markers (125 zones)" in (
            answer["caveat"]
        )

    def test_one_zone_short_of_it_is_not(self, tmp_path):
        rows = _run(0, 1, 1, "ERISC", 0, _every(100, 1000, self.CAPACITY // 2 - 1))

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["runs_at_marker_limit"] == 0
        assert "caveat" not in answer

    def test_other_zones_in_the_run_fill_it_too(self, tmp_path):
        loops = _every(100, 1000, self.CAPACITY // 2 - 10)
        others = [
            row
            for start in _every(500, 1000, 10)
            for row in _zone(0, 1, 1, "ERISC", start, start + 10, zone="OTHER")
        ]
        rows = _run(0, 1, 1, "ERISC", 0, loops)
        rows = [rows[0], *sorted(rows[1:-1] + others, key=_cycles), rows[-1]]

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["runs_at_marker_limit"] == 1

    def test_firmware_and_kernel_zones_have_slots_of_their_own(self, tmp_path):
        rows = [
            modern_row(0, 1, 1, "ERISC", 0, "ERISC-FW", "ZONE_START"),
            *_run(0, 1, 1, "ERISC", 10, _every(100, 1000, self.CAPACITY // 2 - 1)),
            modern_row(0, 1, 1, "ERISC", 10**9, "ERISC-FW", "ZONE_END"),
        ]

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["runs_at_marker_limit"] == 0

    def test_a_flush_partway_lets_a_run_hold_more_than_a_buffer(self, tmp_path):
        """The profiler's flush is a zone of its own, and it empties the buffer."""
        # One zone short of a full buffer on each side of the flush.
        each = self.CAPACITY // 2 - 1
        loops = _every(100, 1000, 2 * each)
        rows = _run(0, 1, 1, "BRISC", 0, loops)
        flush = loops[each] - 500
        rows[1 + 2 * each : 1 + 2 * each] = _zone(
            0, 1, 1, "BRISC", flush, flush + 10, zone="PROFILER-NOC-QUICK-PUSH"
        )

        answer = _intervals(tmp_path, rows)

        (timeline,) = answer["by_core_risc"]
        assert (timeline["occurrences"], timeline["runs_at_marker_limit"]) == (
            2 * each,
            0,
        )
        assert timeline["intervals"] == 2 * each - 2
        assert answer["caveat"].startswith("1 intervals of 'LOOP' spanned one of")

    def test_the_buffer_can_fill_again_after_a_flush(self, tmp_path):
        rows = _run(0, 1, 1, "BRISC", 0, _every(100, 1000, self.CAPACITY // 2))
        rows[1:1] = _zone(0, 1, 1, "BRISC", 50, 60, zone="PROFILER-NOC-QUICK-PUSH")

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["runs_at_marker_limit"] == 1

    def test_a_full_run_stays_counted_after_a_flush(self, tmp_path):
        loops = _every(100, 1000, self.CAPACITY // 2 + 2)
        rows = _run(0, 1, 1, "BRISC", 0, loops)
        flush = loops[self.CAPACITY // 2] - 500
        at = 1 + 2 * (self.CAPACITY // 2)
        rows[at:at] = _zone(
            0, 1, 1, "BRISC", flush, flush + 10, zone="PROFILER-NOC-QUICK-PUSH"
        )

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["runs_at_marker_limit"] == 1

    def test_timestamped_rows_do_not_count_toward_the_limit(self, tmp_path):
        rows = _run(0, 1, 1, "NCRISC", 0, _every(100, 1000, self.CAPACITY // 2 - 1))
        rows[1:1] = [
            modern_row(0, 1, 1, "NCRISC", 50 + index, "", "TS_DATA")
            for index in range(4)
        ]

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["runs_at_marker_limit"] == 0
        assert "This log also records timestamped data" in answer["caveat"]

    def test_a_kernel_zone_carries_no_marker_limit_caveats(self, tmp_path):
        """The limit never cuts a zone with a slot of its own, so neither timestamped
        data nor accumulate mode can make it miss one."""
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100])
        rows[1:1] = [
            modern_row(0, 1, 1, "BRISC", 50, "", "TS_DATA"),
            *_zone(0, 1, 1, "BRISC", 60, 70, zone="PROFILER-DRAM-PUSH"),
        ]

        answer = _intervals(tmp_path, rows, zone="BRISC-KERNEL")

        assert "runs_at_marker_limit" not in answer["caveat"]

    def test_a_kernel_zone_is_never_cut_short(self, tmp_path):
        rows = _run(0, 1, 1, "ERISC", 0, _every(100, 1000, self.CAPACITY // 2))

        answer = _intervals(tmp_path, rows, zone="ERISC-KERNEL")

        assert answer["by_device"][0]["runs_at_marker_limit"] == 0
        assert "filled its L1 profiler buffer" not in answer["caveat"]

    def test_an_accumulate_mode_log_says_the_count_can_miss(self, tmp_path):
        """One buffer spans several runs, so no single run need reach the count."""
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100])
        rows[-1:-1] = _zone(0, 1, 1, "BRISC", 1300, 1310, zone="PROFILER-DRAM-PUSH")

        answer = _intervals(tmp_path, rows)

        assert answer["caveat"] == (
            "This log holds PROFILER-DRAM-PUSH or PROFILER-NOC-FLUSH zones, which "
            "tt-metal writes only in its accumulate mode, where one L1 buffer spans "
            "several runs: runs_at_marker_limit can miss a run whose zones it cut short."
        )

    def test_the_limit_is_per_run(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "ERISC", 0, _every(100, 1000, 100)),
            *_run(0, 1, 1, "ERISC", 10**7, _every(10**7 + 100, 1000, 100)),
        ]

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["runs_at_marker_limit"] == 0


def _cycles(row: str) -> int:
    return int(row.split(",")[5])


class TestGaps:
    def test_timestamped_data_is_said_to_share_the_buffer(self, tmp_path):
        rows = _run(0, 1, 1, "NCRISC", 0, [100, 1100])
        rows.insert(2, modern_row(0, 1, 1, "NCRISC", 150, "", "TS_DATA"))

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["intervals"] == 1
        assert answer["caveat"].startswith("This log also records timestamped data")

    def test_unpaired_starts_and_ends_are_said(self, tmp_path):
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100])[:-1] + [
            modern_row(0, 1, 1, "BRISC", 2100, LOOP, "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 3000, "BRISC-KERNEL", "ZONE_END"),
        ]

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["occurrences"] == 3
        assert "1 starts and 0 ends of 'LOOP' did not pair" in answer["caveat"]

    def test_a_start_replaced_before_its_end_is_unpaired(self, tmp_path):
        rows = [
            modern_row(0, 1, 1, "BRISC", 0, "BRISC-KERNEL", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 100, LOOP, "ZONE_START"),
            *_zone(0, 1, 1, "BRISC", 1100, 1200),
            modern_row(0, 1, 1, "BRISC", 1300, "BRISC-KERNEL", "ZONE_END"),
        ]

        answer = _intervals(tmp_path, rows)

        assert "1 starts and 0 ends of 'LOOP' did not pair" in answer["caveat"]

    def test_zones_never_pair_across_runs(self, tmp_path):
        """A start whose end was lost and an end whose start was lost, in two runs of
        one run host ID, are two unpaired markers, not one zone."""
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100])[:-1],
            modern_row(0, 1, 1, "BRISC", 2100, LOOP, "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 3000, "BRISC-KERNEL", "ZONE_END"),
            modern_row(0, 1, 1, "BRISC", 50_000, "BRISC-KERNEL", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 50_200, LOOP, "ZONE_END"),
        ]

        answer = _intervals(tmp_path, rows)

        assert "1 starts and 1 ends of 'LOOP' did not pair" in answer["caveat"]

    def test_a_firmware_zone_across_dispatches_has_no_intervals(self, tmp_path):
        """Each start falls in the run before its own kernel start: three runs, none
        holding two starts, and pairs kept by run host ID."""
        rows = []
        for start in (0, 10_000, 20_000):
            rows += [
                modern_row(0, 1, 1, "BRISC", start, "BRISC-FW", "ZONE_START"),
                *_run(0, 1, 1, "BRISC", start + 10, [start + 100]),
                modern_row(0, 1, 1, "BRISC", start + 500, "BRISC-FW", "ZONE_END"),
            ]

        answer = _intervals(tmp_path, rows, zone="BRISC-FW")

        (device,) = answer["by_device"]
        assert (
            device["runs"],
            device["median_us"],
            device["runs_at_marker_limit"],
        ) == (
            3,
            None,
            0,
        )
        assert "did not pair" not in answer["caveat"]

    def test_a_firmware_zone_pairs_across_its_kernel_start(self, tmp_path):
        """Its start comes before the kernel start that opens its run."""
        rows = [
            modern_row(0, 1, 1, "BRISC", 0, "BRISC-FW", "ZONE_START"),
            *_run(0, 1, 1, "BRISC", 10, [100]),
            modern_row(0, 1, 1, "BRISC", 500, "BRISC-FW", "ZONE_END"),
        ]

        answer = _intervals(tmp_path, rows, zone="BRISC-FW")

        assert "did not pair" not in answer["caveat"]

    def test_a_start_out_of_time_order_is_left_out(self, tmp_path):
        rows = _run(0, 1, 1, "BRISC", 0, [100, 3100, 2100])

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["intervals"] == 1
        assert "1 starts of 'LOOP' came before the start ahead of them" in (
            answer["caveat"]
        )

    def test_the_next_interval_runs_from_the_last_start_kept(self, tmp_path):
        rows = _run(0, 1, 1, "BRISC", 0, [100, 3100, 2100, 4100])

        (timeline,) = _intervals(tmp_path, rows)["by_core_risc"]

        assert (timeline["intervals"], timeline["min_us"], timeline["max_us"]) == (
            2,
            1.0,
            3.0,
        )

    @pytest.mark.parametrize(
        "bad, held",
        [
            pytest.param(
                modern_row(0, 1, 1, "BRISC", "x", LOOP, "ZONE_START"),
                True,
                id="not-a-number",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", "1e300", LOOP, "ZONE_START"),
                False,
                id="cycles-past-int64",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", str(2**63), LOOP, "ZONE_START"),
                True,
                id="cycles-at-2-63",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", -5, LOOP, "ZONE_START"),
                True,
                id="negative-cycles",
            ),
            pytest.param(
                modern_row("1e30", 1, 1, "BRISC", 1500, LOOP, "ZONE_START"),
                False,
                id="slot-past-int64",
            ),
            pytest.param(
                modern_row("-1e30", 1, 1, "BRISC", 1500, LOOP, "ZONE_START"),
                False,
                id="slot-below-int64",
            ),
            pytest.param(
                modern_row(0, "1e30", 1, "BRISC", 1500, LOOP, "ZONE_START"),
                False,
                id="core-past-int64",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", 1500, LOOP, "ZONE_START", run="1e30"),
                False,
                id="run-past-int64",
            ),
            pytest.param(
                modern_row("0.5", 1, 1, "BRISC", 1500, LOOP, "ZONE_START"),
                True,
                id="slot-not-whole",
            ),
            pytest.param(
                modern_row(0, "1.5", 1, "BRISC", 1500, LOOP, "ZONE_START"),
                True,
                id="core-not-whole",
            ),
            pytest.param(
                modern_row(0, 1, "1.5", "BRISC", 1500, LOOP, "ZONE_START"),
                True,
                id="core-y-not-whole",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", "1500.5", LOOP, "ZONE_START"),
                True,
                id="cycles-not-whole",
            ),
            pytest.param(
                modern_row(0, 1, 1, "BRISC", 1500, LOOP, "ZONE_START", run="1.5"),
                True,
                id="run-not-whole",
            ),
        ],
    )
    def test_unreadable_rows_are_left_out_and_counted(self, tmp_path, bad, held):
        """Cast to int64, a cell past it would wrap, and a fraction truncate, into some
        other device, core, run or time. One past a float's exact range is read per
        zone."""
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100, 2100])
        rows.insert(3, bad)

        answer = _intervals(tmp_path, rows, held=held)

        assert answer["by_core_risc"][0]["intervals"] == 2
        assert answer["by_core_risc"][0]["max_us"] == 1.0
        assert (
            "1 rows have a slot, core, run or cycle count "
            f"{csv_queries.UNREADABLE_NUMBER_REASON}, and were left out."
        ) in answer["caveat"]

    def test_large_whole_numbers_are_kept_and_subtracted(self, tmp_path):
        """An int64 column keeps its top value, which as a float rounds up to 2**63."""
        top = 2**63 - 1
        rows = [
            modern_row(top, top, 1, "BRISC", 0, "BRISC-KERNEL", "ZONE_START"),
            *(
                modern_row(top, top, 1, "BRISC", cycles, LOOP, "ZONE_START")
                for cycles in (0, 2**62, top)
            ),
        ]

        answer = _intervals(tmp_path, rows)

        (entry,) = answer["by_core_risc"]
        assert (entry["device"], entry["x"]) == (top, top)
        assert (entry["occurrences"], entry["intervals"]) == (3, 2)
        assert entry["max_us"] == round(2**62 / 1000, 3)
        assert "left out" not in answer.get("caveat", "")

    def test_the_top_value_beside_one_past_it_is_kept_exactly(self, tmp_path):
        """2**63 makes pandas read the column as uint64, which still holds the top."""
        top = 2**63 - 1
        rows = [
            modern_row(0, 1, 1, "BRISC", 0, "BRISC-KERNEL", "ZONE_START"),
            *(
                modern_row(0, 1, 1, "BRISC", cycles, LOOP, "ZONE_START")
                for cycles in (top - 2000, top - 1000, top, str(2**63))
            ),
        ]

        answer = _intervals(tmp_path, rows)

        (entry,) = answer["by_core_risc"]
        assert (entry["occurrences"], entry["intervals"]) == (3, 2)
        assert (entry["min_us"], entry["max_us"]) == (1.0, 1.0)
        assert "1 rows have a slot, core, run or cycle count" in answer["caveat"]

    def test_a_float_column_drops_the_top_value_and_counts_it(self, tmp_path):
        """A blank cell makes the column floats, where the top rounds up to 2**63."""
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100, 2100])
        rows.insert(3, modern_row(0, 1, 1, "BRISC", "", LOOP, "ZONE_START"))
        rows.insert(-1, modern_row(0, 1, 1, "BRISC", 2**63 - 1, LOOP, "ZONE_START"))

        answer = _intervals(tmp_path, rows, held=False)

        (entry,) = answer["by_core_risc"]
        assert (entry["intervals"], entry["max_us"]) == (2, 1.0)
        assert "2 rows have a slot, core, run or cycle count" in answer["caveat"]

    def test_a_negative_core_is_kept(self, tmp_path):
        """Only a cycle count is refused below zero."""
        answer = _intervals(tmp_path, _run(0, -1, 1, "BRISC", 0, [100, 1100, 2100]))

        (entry,) = answer["by_core_risc"]
        assert (entry["x"], entry["intervals"]) == (-1, 2)
        assert "left out" not in answer.get("caveat", "")

    def test_a_later_chunk_past_int64_reads_as_the_whole_log_does(self, tmp_path):
        """Each chunk infers its own dtypes, so only the last one reads as uint64."""
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100, 2100])
        rows.insert(-1, modern_row(0, 1, 1, "BRISC", str(2**63), LOOP, "ZONE_START"))
        whole = _intervals(tmp_path, rows)

        with patch.object(csv_queries, "CSV_CHUNK_SIZE", 3):
            chunked = _intervals(tmp_path, rows)

        assert chunked == whole
        assert whole["by_core_risc"][0]["intervals"] == 2
        assert "1 rows have a slot, core, run or cycle count" in whole["caveat"]

    def test_starts_whose_difference_would_overflow_answer_rather_than_fail(
        self, tmp_path
    ):
        """No two cycle counts kept are 2**63 or more apart, since none is negative."""
        rows = [
            modern_row(0, 1, 1, "BRISC", 0, "BRISC-KERNEL", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", "-9e18", LOOP, "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", "9e18", LOOP, "ZONE_START"),
        ]

        answer = _intervals(tmp_path, rows, held=False)

        assert answer["by_device"][0]["occurrences"] == 1
        assert "1 rows have a slot, core, run or cycle count" in answer["caveat"]

    def test_starts_past_the_open_start_ceiling_say_the_log_is_malformed(
        self, tmp_path
    ):
        rows = [
            modern_row(0, 1, 1, "BRISC", 0, "BRISC-KERNEL", "ZONE_START"),
            modern_row(0, 1, 1, "BRISC", 100, LOOP, "ZONE_START"),
            modern_row(0, 2, 1, "BRISC", 0, "BRISC-KERNEL", "ZONE_START"),
            modern_row(0, 2, 1, "BRISC", 100, LOOP, "ZONE_START"),
        ]

        with patch.object(csv_queries, "MAX_OPEN_ZONE_STARTS", 1):
            answer = _intervals(tmp_path, rows, held=False)

        assert (
            "1 starts went unpaired past the open-zone ceiling, which a well-formed "
            "capture does not reach: treat this log as malformed."
        ) in answer["caveat"]

    def test_timelines_past_the_ceiling_are_left_out_and_counted(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
            *_run(0, 2, 1, "BRISC", 0, [100, 1100]),
        ]

        with patch.object(csv_queries, "MAX_ZONE_TIMELINES", 1):
            answer = _intervals(tmp_path, rows, held=False)

        assert answer["timeline_count"] == 1
        # A kernel start and two zones' starts and ends: the kernel's end is not read.
        assert "5 rows belong to core-RISC timelines past the" in answer["caveat"]


# An unreadable kernel start, another zone's marker, and firmware and kernel ends.
UNREADABLE_OF_EVERY_KIND = [
    modern_row(0, 1, 1, "BRISC", 0, "BRISC-FW", "ZONE_START"),
    modern_row(0, 1, 1, "BRISC", "x", "BRISC-KERNEL", "ZONE_START"),
    *_zone(0, 1, 1, "BRISC", 100, 150),
    modern_row(0, 1, 1, "BRISC", "y", "OTHER", "ZONE_START"),
    *_zone(0, 1, 1, "BRISC", 1100, 1150),
    modern_row(0, 1, 1, "BRISC", "z", "BRISC-FW", "ZONE_END"),
    modern_row(0, 1, 1, "BRISC", "w", "NCRISC-FW", "ZONE_END"),
    modern_row(0, 1, 1, "BRISC", -5, "BRISC-KERNEL", "ZONE_END"),
]


class TestOneRead:
    """Every zone comes from one pass of the log, kept per handle. #2248"""

    @staticmethod
    def _loaded(tmp_path, rows, header=MODERN_HEADER):
        write_device_log(tmp_path, header, rows)
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))
        return registry

    @staticmethod
    def _every_zone(tmp_path):
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))
        with csv_queries.DeviceLogProfilerQueries(instance, stream=True) as queries:
            return queries.query_every_zone_intervals()

    @staticmethod
    @contextmanager
    def _counting(method):
        """The calls of `DeviceLogProfilerQueries.<method>` while the block runs."""
        calls = []
        original = getattr(csv_queries.DeviceLogProfilerQueries, method)

        def counted(self, *arguments):
            calls.append(arguments)
            return original(self, *arguments)

        with patch.object(csv_queries.DeviceLogProfilerQueries, method, counted):
            yield calls

    def test_the_log_is_read_once_for_every_zone_and_refusal(self, tmp_path):
        registry = self._loaded(
            tmp_path,
            [
                *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
                *_run(0, 1, 1, "NCRISC", 0, [100, 2100], zone="OTHER"),
            ],
        )

        with self._counting("_zone_chunks") as reads:
            loop = tools.zone_intervals(registry, "report-1", LOOP)
            other = tools.zone_intervals(registry, "report-1", "OTHER")
            with pytest.raises(ValueError, match="no zone named 'LOPO'"):
                tools.zone_intervals(registry, "report-1", "LOPO")

        assert len(reads) == 1
        assert loop["by_core_risc"][0]["median_us"] == 1.0
        assert other["by_core_risc"][0]["median_us"] == 2.0

    def test_a_kept_read_answers_with_the_clock_it_was_read_at(self, tmp_path):
        """A log rewritten since must not pair its new clock with the old intervals."""
        registry = self._loaded(tmp_path, _run(0, 1, 1, "BRISC", 0, [100, 1100]))
        first = tools.zone_intervals(registry, "report-1", LOOP)
        log = write_device_log(
            tmp_path, MODERN_HEADER, _run(0, 1, 1, "BRISC", 0, [100, 5100])
        )
        log.write_text(
            log.read_text()
            .replace("wormhole_b0", "blackhole")
            .replace("CHIP_FREQ[MHz]: 1000", "CHIP_FREQ[MHz]: 2000")
        )

        again = tools.zone_intervals(registry, "report-1", LOOP)
        fresh = tools.zone_intervals(
            registry,
            load_report(registry, performance_path=str(tmp_path))["handle"],
            LOOP,
        )

        assert again == first
        assert (fresh["arch"], fresh["clock_mhz"]) == ("blackhole", 2000)
        assert fresh["by_core_risc"][0]["median_us"] == 2.5

    @pytest.mark.parametrize(
        "zone, between",
        [
            # A firmware zone's read keeps no other zone's rows, so they cannot part it.
            ("BRISC-FW", LOOP),
            # Nor does a firmware zone's row part another zone's run.
            (LOOP, "BRISC-FW"),
        ],
    )
    def test_a_run_host_id_back_before_a_kernel_start_is_read_per_zone(
        self, tmp_path, zone, between
    ):
        rows = [
            *_zone(0, 1, 1, "BRISC", 0, 5, zone=zone),
            *_zone(0, 1, 1, "BRISC", 10, 20, zone=between, run=2),
            *_zone(0, 1, 1, "BRISC", 1000, 1005, zone=zone),
        ]

        answer = _intervals(tmp_path, rows, zone=zone, held=False)

        assert self._every_zone(tmp_path) is None
        assert answer["by_core_risc"][0]["median_us"] == 1.0

    def test_a_zone_also_named_on_other_rows_is_read_alone(self, tmp_path):
        """Such a row joins only its own zone's read, so one pass leaves that zone."""
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
            modern_row(0, 1, 1, "BRISC", 1200, LOOP, "TS_DATA"),
            *_run(0, 1, 1, "NCRISC", 0, [100, 2100], zone="OTHER"),
        ]

        answer = _intervals(tmp_path, rows, held=False)
        every = self._every_zone(tmp_path)

        assert every.read_alone == {LOOP}
        assert every.intervals(LOOP) is None
        assert every.intervals("OTHER") is not None
        assert answer["by_core_risc"][0]["intervals"] == 1

    @staticmethod
    def _fields(read):
        """Every field of a read, its timelines and zone counts in order."""
        fields = dataclasses.asdict(read)
        fields["timelines"] = [
            (timeline, dataclasses.astuple(repeats))
            for timeline, repeats in read.timelines.items()
        ]
        fields["zone_starts"] = list(read.zone_starts.items())
        return fields

    @pytest.mark.parametrize(
        "rows",
        [
            pytest.param(
                [
                    modern_row(0, 1, 1, "BRISC", 0, "BRISC-KERNEL", "ZONE_START"),
                    *_zone(0, 1, 1, "BRISC", 10, 20, zone="BRISC-FW"),
                    *_zone(0, 1, 1, "BRISC", 30, 40, zone="PROFILER-NOC-FLUSH"),
                    *_zone(0, 1, 1, "BRISC", 1010, 1020, zone="BRISC-FW"),
                ],
                id="a firmware zone across another zone's flush",
            ),
            pytest.param(UNREADABLE_OF_EVERY_KIND, id="unreadable rows of every kind"),
            pytest.param(
                [
                    row
                    for run in (5, 6, 5, 6)
                    for row in [
                        modern_row(0, 1, 1, "BRISC", 0, "BRISC-FW", "ZONE_START", run),
                        *_run(0, 1, 1, "BRISC", 1, [100, 1100], run=run),
                        modern_row(0, 1, 1, "BRISC", 1300, "BRISC-FW", "ZONE_END", run),
                    ]
                ],
                id="a traced replay with firmware rows",
            ),
            pytest.param(
                [
                    modern_row(0, 1, 1, "BRISC", 0, "BRISC-KERNEL", "ZONE_START"),
                    *_zone(0, 1, 1, "BRISC", 10, 20, zone="PROFILER-NOC-FLUSH"),
                    *_zone(0, 1, 1, "BRISC", 30, 40, zone="PROFILER-DRAM-PUSH"),
                    *_zone(0, 1, 1, "BRISC", 1010, 1020, zone="PROFILER-NOC-FLUSH"),
                    *_zone(0, 1, 1, "BRISC", 2010, 2020, zone="PROFILER-NOC-FLUSH"),
                ],
                id="a flush zone across another flush",
            ),
        ],
    )
    def test_every_zone_of_a_log_the_pass_holds_reads_as_it_would_alone(
        self, tmp_path, rows
    ):
        write_device_log(tmp_path, MODERN_HEADER, rows)
        instance = Instance(instance_id="pytest", performance_path=str(tmp_path))

        every = self._every_zone(tmp_path)

        assert every is not None
        for zone in [*every.zone_starts, "BRISC-KERNEL", "NCRISC-FW", "LOPO"]:
            with csv_queries.DeviceLogProfilerQueries(instance, stream=True) as queries:
                alone = queries.query_zone_intervals(zone)
            assert self._fields(every.intervals(zone)) == self._fields(alone), zone

    def test_an_unreadable_row_counts_for_each_zone_whose_read_keeps_it(self, tmp_path):
        """A zone's read keeps the kernel starts and its own rows, and a zone the L1
        cap cuts keeps the other zones' markers too: two of the unreadable rows each."""
        write_device_log(tmp_path, MODERN_HEADER, UNREADABLE_OF_EVERY_KIND)

        every = self._every_zone(tmp_path)

        zones = [LOOP, "OTHER", "BRISC-FW", "NCRISC-FW", "BRISC-KERNEL"]
        reads = {zone: every.intervals(zone) for zone in zones}
        assert {zone: read.malformed for zone, read in reads.items()} == dict.fromkeys(
            zones, 2
        )
        assert [zone for zone, read in reads.items() if read.malformed_starts] == [
            "OTHER",
            "BRISC-KERNEL",
        ]

    def test_a_chunk_read_as_floats_past_their_exact_range_is_read_per_zone(
        self, tmp_path
    ):
        """A cell only the pass keeps makes the column floats, which round these starts;
        the zone's own read keeps them whole."""
        start = 2**53 + 1
        rows = [
            modern_row(0, 1, 1, "BRISC", 0, "BRISC-KERNEL", "ZONE_START"),
            *_zone(0, 1, 1, "BRISC", start, start + 5),
            modern_row(0, 1, 1, "BRISC", "x", "BRISC-FW", "ZONE_END"),
            *_zone(0, 1, 1, "BRISC", start + 10, start + 15),
        ]

        answer = _intervals(tmp_path, rows, held=False)

        assert self._every_zone(tmp_path) is None
        assert answer["by_core_risc"][0]["median_us"] == 0.01

    @pytest.mark.parametrize(
        "cap, value",
        [("MAX_COUNTED_ZONE_NAMES", 2), ("MAX_ZONE_TIMELINES", 1)],
    )
    def test_a_log_past_what_one_zones_read_holds_is_read_per_zone(
        self, tmp_path, cap, value
    ):
        write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
                *_run(0, 2, 1, "BRISC", 0, [100], zone="OTHER"),
            ],
        )

        with patch.object(csv_queries, cap, value):
            assert self._every_zone(tmp_path) is None

    def test_a_pass_past_its_zones_timelines_in_all_is_read_per_zone(self, tmp_path):
        """One timeline holds a kernel zone and LOOP: each zone's read fits the one
        timeline allowed, but the pass holds two in all."""
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100])

        with patch.object(csv_queries, "MAX_ZONE_TIMELINES", 1):
            answer = _intervals(tmp_path, rows, held=False)
            assert self._every_zone(tmp_path) is None

        assert answer["by_core_risc"][0]["median_us"] == 1.0

    def test_a_pass_past_the_intervals_it_keeps_is_read_per_zone(self, tmp_path):
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100, 2100])

        with patch.object(csv_queries, "MAX_KEPT_ZONE_INTERVALS", 1):
            answer = _intervals(tmp_path, rows, held=False)

        assert answer["by_core_risc"][0]["intervals"] == 2

    @pytest.mark.parametrize("names, held", [("AB", True), ("ABC", False)])
    def test_names_on_other_rows_past_the_names_counted_are_read_per_zone(
        self, tmp_path, names, held
    ):
        write_device_log(
            tmp_path,
            MODERN_HEADER,
            [
                *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
                *(
                    modern_row(0, 1, 1, "BRISC", 1300 + index, name, "TS_DATA")
                    for index, name in enumerate(names)
                ),
            ],
        )

        with patch.object(csv_queries, "MAX_COUNTED_ZONE_NAMES", 2):
            assert (self._every_zone(tmp_path) is not None) == held

    def test_a_pass_that_gives_up_logs_why_and_where(self, tmp_path, caplog):
        write_device_log(
            tmp_path, MODERN_HEADER, _run(0, 1, 1, "BRISC", 0, [100, 1100, 2100])
        )

        with (
            patch.object(csv_queries, "MAX_KEPT_ZONE_INTERVALS", 1),
            caplog.at_level(logging.INFO, logger=csv_queries.logger.name),
        ):
            assert self._every_zone(tmp_path) is None

        assert (
            "one pass of every zone gave up in its first 8 rows, as its zones hold "
            "more than 1 intervals"
        ) in caplog.text

    def test_cycle_counts_past_a_floats_exact_range_read_whole_are_held(self, tmp_path):
        """No cell makes the column floats, so the pass reads them as int64, exactly:
        as floats, 2**53 + 1 would round to 2**53."""
        start = 2**53 + 1
        rows = _run(0, 1, 1, "BRISC", start - 1, [start, start + 1003])

        answer = _intervals(tmp_path, rows)

        assert answer["by_core_risc"][0]["median_us"] == 1.003

    @pytest.mark.parametrize(
        "rows",
        [
            pytest.param(
                [
                    *_zone(0, 1, 1, "BRISC", 0, 5),
                    *_zone(0, 1, 1, "BRISC", 10, 20, zone="BRISC-FW", run=2),
                    *_zone(0, 1, 1, "BRISC", 1000, 1005),
                ],
                id="a log the pass cannot hold",
            ),
            pytest.param(
                [
                    *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
                    modern_row(0, 1, 1, "BRISC", 1300, LOOP, "TS_DATA"),
                ],
                id="a zone the pass leaves to be read alone",
            ),
        ],
    )
    def test_a_zone_read_alone_costs_one_read_a_call_after_the_pass(
        self, tmp_path, rows
    ):
        """The first call reads the pass and the zone alone, each later call the zone
        alone, and never the pass again."""
        registry = self._loaded(tmp_path, rows)

        with self._counting("_zone_chunks") as reads:
            for _ in range(2):
                tools.zone_intervals(registry, "report-1", LOOP)

        assert len(reads) == 3

    @pytest.mark.parametrize(
        "rows",
        [
            pytest.param(_run(0, 1, 1, "BRISC", 0, [100, 1100]), id="a zone it holds"),
            pytest.param(
                [
                    *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
                    modern_row(0, 1, 1, "BRISC", 1300, LOOP, "TS_DATA"),
                ],
                id="a zone it leaves to be read alone",
            ),
            pytest.param(
                [
                    *_zone(0, 1, 1, "BRISC", 0, 5),
                    *_zone(0, 1, 1, "BRISC", 10, 20, zone="BRISC-FW", run=2),
                    *_zone(0, 1, 1, "BRISC", 1000, 1005),
                ],
                id="a log the pass cannot hold",
            ),
        ],
    )
    def test_each_call_reads_the_logs_first_line_once(self, tmp_path, rows):
        """For its clock and its architecture alike, the first call's pass included."""
        registry = self._loaded(tmp_path, rows)
        meta = csv_queries.DeviceLogProfilerQueries.read_device_meta_in

        reads = []
        for _ in range(2):
            with patch.object(
                csv_queries.DeviceLogProfilerQueries, "read_device_meta_in", wraps=meta
            ) as reader:
                answer = tools.zone_intervals(registry, "report-1", LOOP)
            assert (answer["arch"], answer["clock_mhz"]) == ("wormhole_b0", 1000)
            reads.append(reader.call_count)

        assert reads == [1, 1]

    def test_a_refusal_for_the_logs_shape_is_kept_too(self, tmp_path):
        registry = self._loaded(tmp_path, UNTYPED_ROWS, header=UNTYPED_HEADER)

        with self._counting("query_every_zone_intervals") as reads:
            for _ in range(2):
                with pytest.raises(ValueError, match="marks no zone starts or ends"):
                    tools.zone_intervals(registry, "report-1", "MATMUL")

        assert len(reads) == 1


class TestRefusals:
    def test_a_zone_whose_starts_were_all_unreadable_says_so(self, tmp_path):
        """Only its own starts are counted, not another zone's unreadable rows."""
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100])
        rows[1] = modern_row(0, 1, 1, "BRISC", "x", LOOP, "ZONE_START")
        rows[3] = modern_row(0, 1, 1, "BRISC", -5, LOOP, "ZONE_START")
        rows.append(modern_row(0, 2, 1, "BRISC", "z", "OTHER", "ZONE_START"))

        with pytest.raises(ValueError) as refusal:
            _intervals(tmp_path, rows)

        assert str(refusal.value) == (
            "'LOOP' starts 2 times in profile_log_device.csv, but none could be read: "
            "2 have a slot, core, run or cycle count "
            f"{csv_queries.UNREADABLE_NUMBER_REASON}, and 0 lie on core-RISC timelines "
            "past the 200000 followed at once"
        )

    def test_a_zone_the_log_lacks_is_refused_as_absent_beside_unreadable_rows(
        self, tmp_path
    ):
        """Other zones' unreadable rows do not make its refusal theirs."""
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100])
        rows.insert(1, modern_row(0, 1, 1, "BRISC", "x", LOOP, "ZONE_START"))

        with pytest.raises(ValueError) as refusal:
            _intervals(tmp_path, rows, zone="LOPO")

        assert str(refusal.value).startswith(
            "no zone named 'LOPO' starts in profile_log_device.csv. Its zones by "
            "starts, most first: 'LOOP' (3)"
        )

    def test_a_zone_past_the_timeline_ceiling_says_so(self, tmp_path):
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100])

        with (
            patch.object(csv_queries, "MAX_ZONE_TIMELINES", 0),
            patch.object(tools, "MAX_ZONE_TIMELINES", 0),
            pytest.raises(ValueError) as refusal,
        ):
            _intervals(tmp_path, rows, held=False)

        assert str(refusal.value).endswith(
            ": 0 have a slot, core, run or cycle count "
            f"{csv_queries.UNREADABLE_NUMBER_REASON}, and 2 lie on core-RISC timelines "
            "past the 0 followed at once"
        )

    def test_the_zone_asked_for_is_counted_past_the_names_cap(self, tmp_path):
        """Uncounted, its unreadable starts would read as a zone the log lacks."""
        rows = [
            *_run(0, 2, 1, "BRISC", 0, [100], zone="OTHER"),
            modern_row(0, 1, 1, "BRISC", "x", LOOP, "ZONE_START"),
        ]

        with (
            patch.object(csv_queries, "MAX_COUNTED_ZONE_NAMES", 1),
            pytest.raises(ValueError) as refusal,
        ):
            _intervals(tmp_path, rows, held=False)

        assert str(refusal.value).startswith(
            "'LOOP' starts 1 times in profile_log_device.csv, but none could be read"
        )

    def test_a_refusal_says_when_the_zone_names_were_capped(self, tmp_path):
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100])

        with (
            patch.object(csv_queries, "MAX_COUNTED_ZONE_NAMES", 1),
            patch.object(tools, "MAX_COUNTED_ZONE_NAMES", 1),
            pytest.raises(ValueError) as refusal,
        ):
            _intervals(tmp_path, rows, zone="LOPO", held=False)

        assert str(refusal.value).endswith(
            "; the log names more zones than the 1 counted"
        )

    def test_an_oversized_zone_name_is_not_listed(self, tmp_path):
        """It is the capture's text, read by an agent that acts on a refusal."""
        long_name = "Z" * (tools.MAX_ZONE_NAME_LENGTH + 1)
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100]),
            *_run(0, 2, 1, "BRISC", 0, [100], zone=long_name),
        ]

        with pytest.raises(ValueError) as refusal:
            _intervals(tmp_path, rows, zone="LOPO")

        assert long_name not in str(refusal.value)
        assert str(refusal.value).endswith(
            "; 1 more have names past 256 bytes, which are not listed"
        )

    def test_an_oversized_zone_argument_is_refused(self, tmp_path):
        with pytest.raises(
            ValueError, match="zone is 257 bytes as an answer writes it; a zone name is"
        ):
            _intervals(
                tmp_path, _run(0, 1, 1, "BRISC", 0, [100]), zone="Q" * 257, held=False
            )

    def test_a_log_with_no_zone_starts_says_so(self, tmp_path):
        rows = [modern_row(0, 1, 1, "BRISC", 100, LOOP, "ZONE_END")]

        with pytest.raises(ValueError) as refusal:
            _intervals(tmp_path, rows)

        assert str(refusal.value) == (
            "profile_log_device.csv records no zone starts, so there is no 'LOOP' to time"
        )

    def test_an_unknown_zone_names_the_zones_the_log_starts(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100, 2100]),
            *_run(0, 2, 1, "BRISC", 0, [100], zone="OTHER"),
        ]

        with pytest.raises(ValueError) as refusal:
            _intervals(tmp_path, rows, zone="LOPO")

        assert str(refusal.value) == (
            "no zone named 'LOPO' starts in profile_log_device.csv. Its zones by "
            "starts, most first: 'LOOP' (3), 'BRISC-KERNEL' (2), 'OTHER' (1)"
        )

    def test_the_listed_zones_are_capped(self, tmp_path):
        rows = _run(0, 1, 1, "BRISC", 0, [100, 1100, 2100])

        with (
            patch.object(tools, "MAX_LISTED_ZONES", 1),
            pytest.raises(ValueError, match="'LOOP' \\(3\\), and 1 more$"),
        ):
            _intervals(tmp_path, rows, zone="LOPO")

    def test_the_names_too_long_to_list_are_not_counted_among_the_more(self, tmp_path):
        rows = [
            *_run(0, 1, 1, "BRISC", 0, [100, 1100, 2100, 3100]),
            *_run(0, 2, 1, "BRISC", 0, [100], zone="OTHER"),
            *_run(
                0, 3, 1, "BRISC", 0, [100], zone="Z" * (tools.MAX_ZONE_NAME_LENGTH + 1)
            ),
        ]

        with (
            patch.object(tools, "MAX_LISTED_ZONES", 1),
            pytest.raises(ValueError) as refusal,
        ):
            _intervals(tmp_path, rows, zone="LOPO")

        assert str(refusal.value) == (
            "no zone named 'LOPO' starts in profile_log_device.csv. Its zones by "
            "starts, most first: 'LOOP' (4), and 2 more; 1 more have names past 256 "
            "bytes, which are not listed"
        )

    def test_a_blank_zone_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="zone must name a zone the device log"):
            _intervals(tmp_path, _run(0, 1, 1, "BRISC", 0, [100]), zone=" ", held=False)

    def test_a_report_without_a_device_log_is_refused(self, tmp_path):
        registry = ReportRegistry()
        load_report(registry, performance_path=str(tmp_path))

        with pytest.raises(ValueError, match="has no profile_log_device.csv"):
            tools.zone_intervals(registry, "report-1", LOOP)

    def test_a_log_without_a_clock_is_refused(self, tmp_path):
        log = write_device_log(tmp_path, MODERN_HEADER, _run(0, 1, 1, "BRISC", 0, [1]))
        log.write_text(log.read_text().replace(", CHIP_FREQ[MHz]: 1000", ""))
        registry = ReportRegistry()
        loaded = load_report(registry, performance_path=str(tmp_path))

        assert "zone_intervals" in loaded["unanswerable"]
        with pytest.raises(ValueError, match="no positive CHIP_FREQ"):
            tools.zone_intervals(registry, "report-1", LOOP)

    def test_a_log_that_cannot_tell_starts_from_ends_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="marks no zone starts or ends"):
            _intervals(
                tmp_path, UNTYPED_ROWS, zone="MATMUL", header=UNTYPED_HEADER, held=False
            )


class TestServer:
    def _call(self, registry, arguments):
        return tool_call(registry, "zone_intervals", arguments)

    def test_it_answers_through_the_server(self, tmp_path):
        registry = ReportRegistry()
        write_device_log(tmp_path, MODERN_HEADER, _run(0, 1, 1, "BRISC", 0, [1, 1001]))
        load_report(registry, performance_path=str(tmp_path))

        result, outcome = self._call(registry, {"handle": "report-1", "zone": LOOP})

        assert result.get("isError") is not True
        assert '"median_us":1.0' in result["content"][0]["text"]
        assert outcome is McpToolOutcome.OK

    @pytest.mark.parametrize(
        "header, rows, zone, refusal",
        [
            (MODERN_HEADER, None, "LOPO", "no zone named 'LOPO'"),
            (UNTYPED_HEADER, UNTYPED_ROWS, "MATMUL", "marks no zone starts or ends"),
        ],
    )
    def test_a_refusal_through_the_server_is_recorded_as_one(
        self, tmp_path, header, rows, zone, refusal
    ):
        registry = ReportRegistry()
        write_device_log(tmp_path, header, rows or _run(0, 1, 1, "BRISC", 0, [1]))
        load_report(registry, performance_path=str(tmp_path))

        result, outcome = self._call(registry, {"handle": "report-1", "zone": zone})

        assert result["isError"] is True
        assert refusal in result["content"][0]["text"]
        assert outcome is McpToolOutcome.REFUSED

    def test_a_kept_refusal_is_recorded_as_one_on_every_call(self, tmp_path):
        """The second call raises the kept error, which must still be the ValueError
        the server records as a refusal."""
        registry = ReportRegistry()
        write_device_log(tmp_path, UNTYPED_HEADER, UNTYPED_ROWS)
        load_report(registry, performance_path=str(tmp_path))

        outcomes = [
            self._call(registry, {"handle": "report-1", "zone": "MATMUL"})[1]
            for _ in range(2)
        ]

        assert outcomes == [McpToolOutcome.REFUSED] * 2

    def test_a_profiler_only_handle_is_refused_as_the_agents_to_fix(self, tmp_path):
        registry = ReportRegistry()
        load_report(registry, profiler_path=str(_write_devices(tmp_path, [(0, 0)])))

        result, outcome = self._call(registry, {"handle": "report-1", "zone": LOOP})

        assert result["isError"] is True
        assert "loaded without a performance_path" in result["content"][0]["text"]
        assert outcome is McpToolOutcome.REFUSED

    def test_the_schema_requires_the_zone(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            server._tool_table(ReportRegistry()),
        )
        (schema,) = [
            tool["inputSchema"]
            for tool in response["result"]["tools"]
            if tool["name"] == "zone_intervals"
        ]

        assert schema["required"] == ["handle", "zone"]
        assert schema["properties"]["zone"]["maxLength"] == tools.MAX_ZONE_NAME_LENGTH


def test_the_smoke_capture_reads_end_to_end():
    """The committed capture holds only firmware and kernel zones, which start once a
    run, so it reads whole and has no intervals."""
    if not (
        SMOKE_CAPTURE_DIR / csv_queries.DeviceLogProfilerQueries.DEVICE_LOG_FILE
    ).is_file():
        pytest.skip(f"{SMOKE_CAPTURE_DIR} is not present")
    registry = ReportRegistry()
    handle = load_report(registry, performance_path=str(SMOKE_CAPTURE_DIR))["handle"]

    answer = tools.zone_intervals(registry, handle, "BRISC-KERNEL")

    assert answer["by_device"][0]["occurrences"] > 0
    assert (answer["timeline_count"], answer["by_core_risc"]) == (0, [])
    assert "never started twice in one run" in answer["caveat"]

    # The one real tt-metal capture here: one pass holds it, as each zone's read would.
    instance = Instance(instance_id="pytest", performance_path=str(SMOKE_CAPTURE_DIR))
    with csv_queries.DeviceLogProfilerQueries(instance, stream=True) as queries:
        every = queries.query_every_zone_intervals()
    assert every is not None
    assert every.zone_starts
    for zone in every.zone_starts:
        with csv_queries.DeviceLogProfilerQueries(instance, stream=True) as queries:
            alone = queries.query_zone_intervals(zone)
        assert TestOneRead._fields(every.intervals(zone)) == TestOneRead._fields(
            alone
        ), zone
