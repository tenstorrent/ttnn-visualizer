# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The performance-row to profiler-operation join: `agent/linking.py`.

Two properties matter more than coverage here. The match must agree with the app's
own report link, or an agent and a person looking at one report are sent to
different operations -- so `TestMatcherParity` restates the frontend suite's cases
(`tests/deviceOperationMatching.spec.ts`). And a pair that does not link must say so
and leave every id null, because a guessed id answers confidently about the wrong
operation.
"""

import csv
import json
import re
import sqlite3
import tempfile
from pathlib import Path
from typing import Dict, List, Optional
from unittest.mock import patch

import pytest
from ttnn_visualizer.agent import (
    app_links,
    bounds,
    linking,
    operations,
    perf_detail,
    scope_outcomes,
    server,
    tools,
)
from ttnn_visualizer.agent.bounds import (
    CUT_DIGEST_CHARS,
    MAX_DETAILED_LIMIT,
    MAX_LIMIT,
    MAX_OP_CODE_CHARS,
)
from ttnn_visualizer.agent.captured_graph import UnreadableGraphError
from ttnn_visualizer.agent.handles import CacheVariant, ReportRegistry, load_report
from ttnn_visualizer.agent.linking import (
    DeviceOperation,
    LinkStatus,
    MatchedOn,
    NodeOrder,
    UnlinkedReason,
)
from ttnn_visualizer.csv_queries import ResolvedSignposts
from ttnn_visualizer.tests.smoke_capture import (
    SMOKE_CAPTURE_DIR,
    smoke_rows,
    write_ops_perf,
)
from ttnn_visualizer.tests.test_device_log_columns import (
    MODERN_HEADER,
    write_device_log,
)


def _op(name: str, operation_id: int) -> DeviceOperation:
    return DeviceOperation(operation_id, name)


def _perf_row(name: str, row_id: int, op_type: Optional[str] = "tt_dnn_device"):
    return {
        "id": str(row_id),
        "raw_op_code": name,
        "op_code": name,
        "device_time": "1.0",
        "op_type": op_type,
    }


def _perf_rows_for(names: List[str]):
    return [_perf_row(name, index) for index, name in enumerate(names)]


def _duplicated_per_device(names: List[str], num_devices: int):
    return [
        _op(name, index + 1)
        for index, name in enumerate(names)
        for _ in range(num_devices)
    ]


def _matched(start, end, rows, num_devices):
    match = linking.match_device_operations(start, end, rows, num_devices)
    if match is None:
        return []
    return [
        (operation.name, operation.operation_id, row["id"])
        for operation, row in zip(match.device_operations, match.rows)
    ]


class TestMatcherParity:
    """The frontend suite's cases (`tests/deviceOperationMatching.spec.ts`).

    This catches drift in the port only. A change to the app's matcher fails nothing
    here, so a case added there has to be added here too; the spec says so.
    """

    def test_a_multi_device_report_recording_each_op_once_matches_directly(self):
        """#1810: two devices, one entry per device op, and a genuinely repeated
        `Pad` that the collapse mistakes for per-device duplication."""
        ops = [
            _op("PadDeviceOperation", 5),
            _op("TransposeDeviceOperation", 5),
            _op("PadDeviceOperation", 5),
            _op("MatmulDeviceOperation", 6),
        ]
        rows = _perf_rows_for(
            [
                "PadDeviceOperation",
                "TransposeDeviceOperation",
                "PadDeviceOperation",
                "MatmulDeviceOperation",
            ]
        )

        assert [row_id for _, _, row_id in _matched(ops, ops, rows, 2)] == [
            "0",
            "1",
            "2",
            "3",
        ]
        # The collapse alone keeps only the twice-seen `Pad`, so only the direct
        # pass links this report.
        assert len(linking.collapse_multidevice_operations(ops, 2)) == 1

    def test_leading_interleaved_and_trailing_signposts_are_all_dropped(self):
        """#1943: the ids are the rows' own, so they still join the unfiltered report."""
        ops = [_op("Alpha", 1), _op("Beta", 2), _op("Gamma", 3)]
        rows = [
            _perf_row("tt_forward_START", 0, "signpost"),
            _perf_row("Alpha", 1),
            _perf_row("phase_start", 2, "signpost"),
            _perf_row("Beta", 3),
            _perf_row("Gamma", 4),
            _perf_row("phase_end", 5, "signpost"),
            _perf_row("tt_forward_END", 6, "signpost"),
        ]

        assert [row_id for _, _, row_id in _matched(ops, ops, rows, 1)] == [
            "1",
            "3",
            "4",
        ]

    def test_signposts_are_dropped_before_aligning(self):
        rows = [_perf_row("start", 0, "signpost"), _perf_row("Alpha", 1)]
        assert _matched([_op("Alpha", 1)], [_op("Alpha", 1)], rows, 1) == [
            ("Alpha", 1, "1")
        ]

    def test_signposts_are_dropped_on_the_collapsed_fallback_too(self):
        ops = _duplicated_per_device(["Alpha", "Beta"], 2)
        rows = [
            _perf_row("start", 0, "signpost"),
            _perf_row("Alpha", 1),
            _perf_row("Beta", 2),
        ]
        assert _matched(ops, ops, rows, 2) == [("Alpha", 1, "1"), ("Beta", 2, "2")]

    def test_a_report_that_disagrees_once_signposts_are_dropped_is_rejected(self):
        ops = [_op("Alpha", 1), _op("Beta", 2)]
        rows = [_perf_row("Alpha", 0), _perf_row("marker", 1, "signpost")]
        assert _matched(ops, ops, rows, 1) == []

    def test_a_row_with_an_unresolved_op_type_is_kept(self):
        rows = [_perf_row("Alpha", 0, None)]
        assert _matched([_op("Alpha", 1)], [_op("Alpha", 1)], rows, 1) == [
            ("Alpha", 1, "0")
        ]

    def test_it_collapses_a_report_that_records_each_op_once_per_device(self):
        ops = _duplicated_per_device(["Alpha", "Beta", "Gamma"], 2)
        assert _matched(ops, ops, _perf_rows_for(["Alpha", "Beta", "Gamma"]), 2) == [
            ("Alpha", 1, "0"),
            ("Beta", 2, "1"),
            ("Gamma", 3, "2"),
        ]

    def test_it_collapses_a_32_device_report_to_the_merged_rows(self):
        ops = _duplicated_per_device(["Alpha", "Beta"], 32)
        assert len(_matched(ops, ops, _perf_rows_for(["Alpha", "Beta"]), 32)) == 2

    def test_it_matches_when_the_devices_table_is_empty(self):
        ops = [_op("Alpha", 1), _op("Beta", 2)]
        assert len(_matched(ops, ops, _perf_rows_for(["Alpha", "Beta"]), 0)) == 2

    def test_a_single_device_report_keeps_repeated_ops(self):
        ops = [_op("Alpha", 1), _op("Alpha", 1), _op("Beta", 2)]
        rows = _perf_rows_for(["Alpha", "Alpha", "Beta"])
        assert len(_matched(ops, ops, rows, 1)) == 3

    def test_trailing_rows_are_tolerated(self):
        ops = [_op("Alpha", 1)]
        rows = _perf_rows_for(["Alpha", "HostOp", "HostOp"])
        assert _matched(ops, ops, rows, 1) == [("Alpha", 1, "0")]

    @pytest.mark.parametrize(
        "ops, names, num_devices",
        [
            ([_op("Alpha", 1), _op("Beta", 2)], ["Alpha", "Gamma"], 1),
            ([_op("Alpha", 1), _op("Beta", 2)], ["Alpha", "Gamma"], 2),
            (
                [_op("Alpha", 1), _op("Beta", 2), _op("Gamma", 3)],
                ["Alpha", "Beta"],
                1,
            ),
            ([], ["Alpha"], 1),
            # The direct pass agrees on a prefix, then the collapse rejects it.
            (_duplicated_per_device(["Alpha", "Beta"], 2), ["Alpha", "Alpha"], 2),
        ],
    )
    def test_no_partial_match_is_returned(self, ops, names, num_devices):
        assert _matched(ops, ops, _perf_rows_for(names), num_devices) == []

    def test_it_falls_back_to_function_end_order_for_nested_ops(self):
        start = [
            _op("SparseMatmulDeviceOperation", 59),
            _op("UnaryDeviceOperation", 59),
        ]
        end = [
            _op("UnaryDeviceOperation", 59),
            _op("SparseMatmulDeviceOperation", 59),
        ]
        rows = _perf_rows_for(["UnaryDeviceOperation", "SparseMatmulDeviceOperation"])

        match = linking.match_device_operations(start, end, rows, 1)

        assert match is not None and match.matched_on is MatchedOn.FUNCTION_END

    def test_complete_end_order_beats_a_spurious_collapsed_start_prefix(self):
        start = [
            _op("Pad", 1),
            _op("Pad", 1),
            _op("Matmul", 2),
            _op("Outer", 3),
            _op("Inner", 3),
        ]
        end = [
            _op("Pad", 1),
            _op("Pad", 1),
            _op("Matmul", 2),
            _op("Inner", 3),
            _op("Outer", 3),
        ]
        rows = _perf_rows_for(["Pad", "Pad", "Matmul", "Inner", "Outer"])

        assert [name for name, _, _ in _matched(start, end, rows, 2)] == [
            "Pad",
            "Pad",
            "Matmul",
            "Inner",
            "Outer",
        ]

    def test_a_duplicated_nested_sequence_matches_on_the_collapsed_end_pass(self):
        start = [_op("Outer", 1), _op("Outer", 1), _op("Inner", 1), _op("Inner", 1)]
        end = [_op("Inner", 1), _op("Inner", 1), _op("Outer", 1), _op("Outer", 1)]

        match = linking.match_device_operations(
            start, end, _perf_rows_for(["Inner", "Outer"]), 2
        )

        assert match is not None
        assert [operation.name for operation in match.device_operations] == [
            "Inner",
            "Outer",
        ]
        assert match.matched_on is MatchedOn.FUNCTION_END_COLLAPSED

    def test_a_collapsed_end_prefix_omitting_unduplicated_ops_is_rejected(self):
        start = [
            _op("Outer", 1),
            _op("Inner", 1),
            _op("Outer", 1),
            _op("Inner", 1),
            _op("Matmul", 2),
        ]
        end = [
            _op("Inner", 1),
            _op("Outer", 1),
            _op("Inner", 1),
            _op("Outer", 1),
            _op("Matmul", 2),
        ]
        rows = _perf_rows_for(["Inner", "Outer", "Matmul"])

        assert _matched(start, end, rows, 2) == []

    def test_start_order_is_preferred_when_both_align(self):
        start = [_op("Alpha", 10), _op("Alpha", 20)]
        end = [_op("Alpha", 20), _op("Alpha", 10)]
        rows = _perf_rows_for(["Alpha", "Alpha"])

        assert [
            operation_id for _, operation_id, _ in _matched(start, end, rows, 1)
        ] == [
            10,
            20,
        ]

    @pytest.mark.parametrize(
        "start, end, names",
        [
            (
                [_op("Outer", 1), _op("Inner", 1)],
                [_op("Inner", 1)],
                ["Inner", "Outer"],
            ),
            (
                [_op("Outer", 1), _op("Inner", 1)],
                [_op("Inner", 1), _op("Different", 1)],
                ["Inner", "Different"],
            ),
            (
                [_op("Alpha", 1), _op("Alpha", 1), _op("Beta", 1)],
                [_op("Alpha", 1), _op("Beta", 1), _op("Beta", 1)],
                ["Alpha", "Beta", "Beta"],
            ),
        ],
        ids=["incomplete", "different-operation", "different-duplicate-counts"],
    )
    def test_end_order_is_refused_unless_it_holds_the_same_operations(
        self, start, end, names
    ):
        assert _matched(start, end, _perf_rows_for(names), 1) == []

    def test_collapse_keeps_only_keys_seen_once_per_device(self):
        ops = [_op("Alpha", 1), _op("Alpha", 1), _op("Beta", 2)]
        assert linking.collapse_multidevice_operations(ops, 1) == ops
        assert [o.name for o in linking.collapse_multidevice_operations(ops, 2)] == [
            "Alpha"
        ]

    @pytest.mark.parametrize(
        "name, expected",
        [
            ("MatmulDeviceOperation", True),
            ("ttnn.matmul", False),
            ("Tensor::to_device", False),
            ("aten::add (torch)", False),
            ("", False),
        ],
    )
    def test_device_operation_names_match_the_frontend_filter(self, name, expected):
        assert scope_outcomes.is_device_operation(name) is expected


class TestFailedDeviceOperations:
    """A device operation whose launch threw has no perf row, so it is not named.

    `tests/linkableDeviceOperations.spec.ts` states these cases for the app's side.
    """

    @pytest.mark.parametrize("aborted", [True, False])
    def test_the_failed_device_operation_is_dropped_from_both_orders(self, aborted):
        names = linking._device_operation_names(
            _failed_graph("FirstDeviceOperation", failed="Matmul", aborted=aborted)
        )

        assert names[NodeOrder.FUNCTION_START] == ["FirstDeviceOperation"]
        assert names[NodeOrder.FUNCTION_END] == ["FirstDeviceOperation"]

    @pytest.mark.parametrize(
        "aborted, linkable",
        [(True, False), ("true", False), ("True", True), ("false", True)],
    )
    def test_the_aborted_marker_is_read_exactly(self, aborted, linkable):
        """The string tt-metal writes, or a boolean; nothing looser, as in the app."""
        nodes = [
            {"node_type": "function_start", "params": {"name": "Matmul"}},
            {
                "node_type": "function_end",
                "params": {"name": "Matmul", "aborted": aborted},
            },
        ]

        names = linking._device_operation_names(json.dumps(nodes))

        expected = ["Matmul"] if linkable else []
        assert names[NodeOrder.FUNCTION_START] == expected
        assert names[NodeOrder.FUNCTION_END] == expected

    @pytest.mark.parametrize(
        "names, nested, starts, ends",
        [
            (("ttnn.matmul", "Matmul"), True, ["Matmul"], ["Matmul"]),
            (("Outer", "Inner"), True, ["Outer", "Inner"], ["Inner", "Outer"]),
            (("Matmul", "Matmul"), False, ["Matmul", "Matmul"], ["Matmul", "Matmul"]),
        ],
        ids=["host-side-skipped", "child-first", "sequential-same-name"],
    )
    def test_completed_scopes_pair_in_either_nesting(self, names, nested, starts, ends):
        orders = linking._device_operation_names(_graph(*names, nested=nested))

        assert orders[NodeOrder.FUNCTION_START] == starts
        assert orders[NodeOrder.FUNCTION_END] == ends

    def test_an_end_with_no_open_start_of_its_name_is_ignored(self):
        nodes = [
            {"node_type": "function_end", "params": {"name": "Stray"}},
            {"node_type": "function_start", "params": {"name": "Matmul"}},
            {"node_type": "function_end", "params": {"name": "Other"}},
            {"node_type": "function_end", "params": {"name": "Matmul"}},
        ]

        names = linking._device_operation_names(json.dumps(nodes))

        assert names[NodeOrder.FUNCTION_START] == ["Matmul"]
        assert names[NodeOrder.FUNCTION_END] == ["Matmul"]

    def test_an_entry_that_is_not_a_node_is_skipped(self):
        nodes = [
            {"node_type": "function_start", "params": {"name": "Matmul"}},
            None,
            {"node_type": "function_end", "params": {"name": "Matmul"}},
        ]

        names = linking._device_operation_names(json.dumps(nodes))

        assert names[NodeOrder.FUNCTION_START] == ["Matmul"]
        assert names[NodeOrder.FUNCTION_END] == ["Matmul"]

    @pytest.mark.parametrize("name", [None, 7])
    def test_a_scope_whose_name_is_not_a_string_refuses_the_graph(self, name):
        """The app skips it; here it refuses, as a node with no name does."""
        nodes = [
            {"node_type": "function_start", "params": {"name": name}},
            {"node_type": "function_start", "params": {"name": "Matmul"}},
            {"node_type": "function_end", "params": {"name": "Matmul"}},
            {"node_type": "function_end", "params": {"name": name}},
        ]

        with pytest.raises(UnreadableGraphError, match="carries no name"):
            linking._device_operation_names(json.dumps(nodes))

    def test_a_same_named_retry_links_to_its_own_row(self, linked):
        """The failed matmul must not take the retry's row and shift the add."""
        operations = [*_OPERATIONS[:2], (3, "ttnn.matmul"), (4, "ttnn.add")]
        graphs = {
            1: _GRAPHS[1],
            2: _failed_graph(failed="MatmulDeviceOperation"),
            3: _graph("ttnn.matmul", "MatmulDeviceOperation"),
            4: _graph("ttnn.add", "BinaryNgDeviceOperation"),
        }
        registry, handle, _ = linked(graphs=graphs, operations=operations)

        link = linking.operation_link(registry, handle)

        assert link.status is LinkStatus.LINKED
        assert link.operation_by_perf_id == {"3": 3, "5": 4}


class TestLinkView:
    def test_the_canonical_projection_is_the_apps_link_view_but_for_host_ops(self):
        """`LINKED_PERFORMANCE_REPORT_FILTERS`: merged, host ops hidden, no range.

        The link filters host ops out of the canonical rows itself, so everything
        else about the projection must already be the app's link view, or a change
        to it would move the link silently.
        """
        assert tools.CANONICAL_PROJECTION["merge_devices"] is True
        assert tools.CANONICAL_PROJECTION["hide_host_ops"] is False
        assert "start_signpost" not in tools.CANONICAL_PROJECTION
        assert "end_signpost" not in tools.CANONICAL_PROJECTION


class TestLinkViewEndToEnd:
    """Filtering the canonical rows must equal what the app links against.

    The mocked tests below hand both views identical ids by construction, so only the
    real generator can show that tt-perf-report keeps each row's id through
    `hide_host_ops` and drops nothing but host ops.
    """

    SMOKE_CAPTURE = SMOKE_CAPTURE_DIR

    def _capture_with_a_host_op(self, tmp_path) -> Path:
        source = self.SMOKE_CAPTURE / "ops_perf_results.csv"
        if not source.is_file():
            pytest.skip(f"{source} is not present")
        rows = list(csv.DictReader(source.open()))
        # Mid-report, so a filter that renumbered would shift every later id.
        host_op = {
            **rows[len(rows) // 2],
            "OP CODE": "aten::add (torch)",
            "OP TYPE": "python_fallback",
        }
        rows.insert(len(rows) // 2, host_op)
        destination = tmp_path / "with-host-op"
        destination.mkdir()
        with (destination / "ops_perf_results.csv").open("w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        return destination

    def test_the_filtered_canonical_rows_are_the_link_view(self, tmp_path):
        registry = ReportRegistry()
        capture = self._capture_with_a_host_op(tmp_path)
        handle = load_report(registry, performance_path=str(capture))["handle"]
        instance = registry.get(handle)

        canonical = tools._generate_canonical_report(instance)["report"]
        hidden = tools._generate_canonical_report(instance, hide_host_ops=True)[
            "report"
        ]
        derived = [row for row in canonical if not linking.is_host_op_row(row)]

        assert len(derived) < len(canonical)
        assert [(row["id"], row.get("raw_op_code")) for row in derived] == [
            (row["id"], row.get("raw_op_code")) for row in hidden
        ]


def _graph(*names: str, nested: bool = True) -> str:
    """A captured graph; `nested` closes names in reverse, as a parent wraps a child."""
    nodes: List[Dict[str, object]] = [{"node_type": "capture_start", "params": None}]
    for name in names:
        nodes.append({"node_type": "function_start", "params": {"name": name}})
    for name in reversed(names) if nested else names:
        nodes.append({"node_type": "function_end", "params": {"name": name}})
    return json.dumps(nodes)


def _failed_graph(*completed: str, failed: str, aborted: bool = True) -> str:
    """A captured graph whose last device operation threw at launch.

    `aborted` is the shape since tt-metal #53041, which closes the failed scope with a
    `function_end` marked `aborted`; without it, the older shape leaves it unclosed.
    """
    nodes: List[Dict[str, object]] = [
        {"node_type": "capture_start", "params": None},
        {"node_type": "function_start", "params": {"name": "ttnn.matmul"}},
    ]
    for name in completed:
        nodes.append({"node_type": "function_start", "params": {"name": name}})
        nodes.append({"node_type": "function_end", "params": {"name": name}})
    nodes.append({"node_type": "function_start", "params": {"name": failed}})
    if aborted:
        nodes.append(
            {"node_type": "function_end", "params": {"name": failed, "aborted": "true"}}
        )
        nodes.append(
            {
                "node_type": "function_end",
                "params": {"name": "ttnn.matmul", "aborted": "true"},
            }
        )
    return json.dumps(nodes)


_PROFILER_SQL = """
CREATE TABLE operations (operation_id int UNIQUE, name text, duration float);
CREATE TABLE captured_graph (operation_id int, captured_graph text);
CREATE TABLE devices (device_id int, l1_num_banks int, l1_bank_size int);
CREATE TABLE buffers (
    operation_id int, device_id int, address int, max_size_per_bank int,
    buffer_type text, buffer_layout int
);
CREATE TABLE tensors (
    tensor_id int UNIQUE, shape text, dtype text, layout text, memory_config text,
    device_id int, address int, buffer_type text
);
CREATE TABLE input_tensors (operation_id int, input_index int, tensor_id int);
CREATE TABLE output_tensors (operation_id int, output_index int, tensor_id int);
INSERT INTO devices VALUES (0, 64, 1370848);
"""

_OPERATIONS = [(1, "ttnn.from_torch"), (2, "ttnn.matmul"), (3, "ttnn.add")]

# The two rank-scoped columns `operation_detail` checks, plus the tables the link
# itself reads, all carrying `rank` so a two-rank report is attributable.
_RANKED_PROFILER_SQL = """
CREATE TABLE operations (
    operation_id int, name text, duration float, rank int NOT NULL DEFAULT 0
);
CREATE TABLE captured_graph (
    operation_id int, captured_graph text, rank int NOT NULL DEFAULT 0
);
CREATE TABLE devices (
    device_id int, l1_num_banks int, l1_bank_size int, rank int NOT NULL DEFAULT 0
);
CREATE TABLE buffers (
    operation_id int, device_id int, address int, max_size_per_bank int,
    buffer_type text, buffer_layout int, rank int NOT NULL DEFAULT 0
);
CREATE TABLE tensors (
    tensor_id int, shape text, dtype text, layout text, memory_config text,
    device_id int, address int, buffer_type text, rank int NOT NULL DEFAULT 0
);
CREATE TABLE input_tensors (
    operation_id int, input_index int, tensor_id int, rank int NOT NULL DEFAULT 0
);
CREATE TABLE output_tensors (
    operation_id int, output_index int, tensor_id int, rank int NOT NULL DEFAULT 0
);
"""


def _write_profiler(
    directory: Path,
    graphs: Optional[dict],
    operations=_OPERATIONS,
    devices: int = 1,
) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "db.sqlite")
    try:
        connection.executescript(_PROFILER_SQL)
        connection.executemany(
            "INSERT INTO operations VALUES (?, ?, 0.1)", list(operations)
        )
        connection.executemany(
            "INSERT INTO devices VALUES (?, 64, 1370848)",
            [(device,) for device in range(1, devices)],
        )
        if graphs is None:
            connection.execute("DROP TABLE captured_graph")
        else:
            connection.executemany(
                "INSERT INTO captured_graph VALUES (?, ?)", list(graphs.items())
            )
        connection.commit()
    finally:
        connection.close()
    return str(directory)


# Rank 1's graphs launch nothing rank 0's rows hold, so reading them changes the match.
_OTHER_RANK_GRAPHS = {
    operation_id: _graph(name, "OtherRankDeviceOperation")
    for operation_id, name in [*_OPERATIONS, (4, "ttnn.relu")]
}


def _write_ranked_profiler(
    directory: Path, graphs: dict, rank_zero_devices: int = 1
) -> str:
    """Two ranks, where rank 1 differs from rank 0 in every table the link reads.

    So a read that leaks rank 1 changes the result rather than repeating rank 0's:
    its graphs are written after rank 0's and launch other device operations, it has
    more devices, and it holds an operation 4 that rank 0 has only an orphan graph
    for.
    """
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "db.sqlite")
    try:
        connection.executescript(_RANKED_PROFILER_SQL)
        connection.executemany(
            "INSERT INTO operations VALUES (?, ?, 0.1, 0)", _OPERATIONS
        )
        connection.executemany(
            "INSERT INTO operations VALUES (?, ?, 0.1, 1)",
            [*_OPERATIONS, (4, "ttnn.relu")],
        )
        connection.executemany(
            "INSERT INTO captured_graph VALUES (?, ?, 0)",
            [*graphs.items(), (4, _graph("ttnn.relu", "OrphanDeviceOperation"))],
        )
        connection.executemany(
            "INSERT INTO captured_graph VALUES (?, ?, 1)",
            list(_OTHER_RANK_GRAPHS.items()),
        )
        connection.executemany(
            "INSERT INTO devices VALUES (?, 64, 1370848, ?)",
            [(device, 0) for device in range(rank_zero_devices)]
            + [(device, 1) for device in range(rank_zero_devices + 2)],
        )
        connection.commit()
    finally:
        connection.close()
    return str(directory)


_GRAPHS = {
    # Host-side work only, so it launches no device operation.
    1: _graph("ttnn.from_torch", "Tensor::to_device"),
    2: _graph("ttnn.matmul", "MatmulDeviceOperation"),
    3: _graph("ttnn.add", "BinaryNgDeviceOperation"),
}

# CSV row numbers, as tt-perf-report assigns them: not 1..n, and not the profiler's
# ids, which is the whole reason the join is needed. The host op sits mid-report, so
# a link run over the canonical rows rather than the link view would fail.
_CANONICAL_ROWS = [
    _perf_row("signpost-start", 2, "signpost"),
    _perf_row("MatmulDeviceOperation", 3),
    {**_perf_row("aten::add (torch)", 4, "python_fallback"), "device_time": "0.5"},
    {**_perf_row("BinaryNgDeviceOperation", 5), "device_time": "9.0"},
]


def _report_for(rows):
    def generate(instance, **overrides):
        # A ranged read is the rows after the leading signpost, ids unchanged, as
        # tt-perf-report numbers a window by CSV position.
        window = rows[2:] if overrides.get("start_signpost") else rows
        return {"report": window, "stacked_report": [], "signposts": []}

    return generate


@pytest.fixture
def linked(tmp_path):
    """A registry with one handle, and the canonical report patched in for it."""

    patches = []

    def _linked(
        graphs: Optional[dict] = _GRAPHS,
        profiler=True,
        performance=True,
        rows=_CANONICAL_ROWS,
        profiler_path: Optional[str] = None,
        **profiler_options,
    ):
        registry = ReportRegistry()
        perf_dir = tmp_path / "perf"
        perf_dir.mkdir(exist_ok=True)
        write_device_log(perf_dir, MODERN_HEADER, [])
        if profiler_path is None and profiler:
            profiler_path = _write_profiler(
                tmp_path / "profiler", graphs, **profiler_options
            )
        handle = load_report(
            registry,
            profiler_path=profiler_path,
            performance_path=str(perf_dir) if performance else None,
        )["handle"]
        patcher = patch.object(
            tools, "_generate_canonical_report", side_effect=_report_for(rows)
        )
        patches.append(patcher)
        generate = patcher.start()
        # The CSV is never written here, so the signpost check reads this instead.
        signposts = patch.object(
            tools,
            "_resolve_signposts",
            return_value=ResolvedSignposts({"signpost-start": [0]}, True),
        )
        patches.append(signposts)
        signposts.start()
        return registry, handle, generate

    yield _linked
    for patcher in patches:
        patcher.stop()


class TestTopOpsLink:
    def test_each_row_carries_its_profiler_operation_id(self, linked):
        registry, handle, _ = linked()

        result = linking.top_ops(registry, handle)

        by_id = {row["id"]: row["operation_id"] for row in result["ops"]}
        assert by_id["3"] == 2
        assert by_id["5"] == 3
        assert result["operation_link"]["status"] == LinkStatus.LINKED.value
        assert result["operation_link"]["matched_rows"] == 2
        assert result["operation_link"]["matched_on"] == "function_start"

    def test_a_host_op_row_has_no_operation_id(self, linked):
        registry, handle, _ = linked()

        result = linking.top_ops(registry, handle)

        assert {row["id"]: row["operation_id"] for row in result["ops"]}["4"] is None

    def test_the_report_is_generated_once(self, linked):
        """The link view is filtered from the canonical snapshot, not run again."""
        registry, handle, generate = linked()

        linking.top_ops(registry, handle)
        linking.top_ops(registry, handle, by="op_to_op_gap")
        linking.operation_detail(registry, handle, operation_id=2)

        generate.assert_called_once()

    def test_a_ranged_row_keeps_the_operation_id_it_has_unranged(self, linked):
        """The link is matched against the whole report; a window only narrows
        the ranked rows (#2122).

        Ranged first, on a fresh registry: asked the other way round the whole
        report's link is already cached, and a link built from the window would
        pass unnoticed.
        """
        registry, handle, _ = linked()

        ranged = linking.top_ops(registry, handle, start_signpost="signpost-start")
        whole = linking.top_ops(registry, handle)

        whole_ids = {row["id"]: row["operation_id"] for row in whole["ops"]}
        ranged_ids = {row["id"]: row["operation_id"] for row in ranged["ops"]}
        assert ranged_ids == {"4": None, "5": 3}
        assert all(whole_ids[row_id] == ranged_ids[row_id] for row_id in ranged_ids)
        # Both matched rows, though only one is in the window.
        assert ranged["operation_link"]["matched_rows"] == 2

    def test_a_ranged_link_says_its_counts_are_the_whole_reports(self, linked):
        registry, handle, _ = linked()

        whole = linking.top_ops(registry, handle)["operation_link"]
        ranged = linking.top_ops(registry, handle, start_signpost="signpost-start")[
            "operation_link"
        ]

        assert "scope" not in whole
        assert ranged["scope"] == linking.WHOLE_REPORT_SCOPE
        assert linking.RANGED_LINK_NOTE in ranged["note"]
        assert ranged["matched_rows"] == whole["matched_rows"]
        assert ranged["unlinked_by_reason"] == whole["unlinked_by_reason"]

    def test_an_end_only_range_reaches_the_generator_and_scopes_the_link(self, linked):
        """`linking.top_ops` is what the server calls, so an end bound it dropped
        would read to the end of the report while the projection echoed none."""
        registry, handle, generate = linked()

        result = linking.top_ops(registry, handle, end_signpost="signpost-start")

        ranged = [
            call.kwargs
            for call in generate.call_args_list
            if call.kwargs.get("end_signpost")
        ]
        assert ranged == [{"start_signpost": None, "end_signpost": "signpost-start"}]
        assert result["projection"]["end_signpost"] == "signpost-start"
        assert result["operation_link"]["scope"] == linking.WHOLE_REPORT_SCOPE

    def test_a_ranged_call_generates_the_window_and_the_whole_once_each(self, linked):
        """What the top_ops description promises about cost on a linked handle."""
        registry, handle, generate = linked()

        linking.top_ops(registry, handle, start_signpost="signpost-start")
        linking.top_ops(registry, handle, start_signpost="signpost-start")

        assert generate.call_count == 2
        assert {
            bool(call.kwargs.get("start_signpost")) for call in generate.call_args_list
        } == {True, False}

    def test_an_ignored_range_on_a_linked_handle_is_still_whole_report_scoped(
        self, linked
    ):
        """No signposts, so the read is whole -- and the link's counts are the
        whole report's either way, which is all the scope says."""
        registry, handle, _ = linked()

        with patch.object(
            tools, "_resolve_signposts", return_value=ResolvedSignposts({}, True)
        ):
            result = linking.top_ops(registry, handle, start_signpost="anything")

        assert result["projection"]["signpost_range_ignored"] is True
        assert result["operation_link"]["scope"] == linking.WHOLE_REPORT_SCOPE

    def test_a_ranged_call_on_a_performance_only_handle_has_no_link_scope(self, linked):
        """No profiler report, no operation_id to explain, so no scope either."""
        registry, handle, _ = linked(profiler=False)

        result = linking.top_ops(registry, handle, start_signpost="signpost-start")

        assert "scope" not in result["operation_link"]

    def test_the_canonical_projection_still_keeps_host_ops(self, linked):
        registry, handle, _ = linked()

        linking.operation_link(registry, handle)
        result = linking.top_ops(registry, handle)

        assert result["op_count"] == len(_CANONICAL_ROWS)

    def test_operations_are_matched_in_id_order_not_table_order(self, linked):
        """The app sorts `GET /operations` by id before matching (`views.py`).

        The walk follows the captured graph rows, so those are reversed too.
        """
        registry, handle, _ = linked(
            graphs=dict(reversed(list(_GRAPHS.items()))),
            operations=list(reversed(_OPERATIONS)),
        )

        result = linking.top_ops(registry, handle)

        assert result["operation_link"]["status"] == LinkStatus.LINKED.value
        assert {row["id"]: row["operation_id"] for row in result["ops"]}["3"] == 2

    def test_an_unlinked_pair_says_so_and_guesses_nothing(self, linked):
        registry, handle, _ = linked(
            graphs={**_GRAPHS, 3: _graph("ttnn.add", "SomethingElse")}
        )

        result = linking.top_ops(registry, handle)

        link = result["operation_link"]
        assert link["status"] == LinkStatus.UNLINKED.value
        assert "find_operations" in link["reason"]
        assert "matched_rows" not in link and "matched_on" not in link
        assert all(row["operation_id"] is None for row in result["ops"])

    def test_every_unlinked_row_is_counted_by_its_reason(self, linked):
        """`top_ops` ranks only rows with a value for its metric, so a signpost
        never appears among its rows; this is the only place it is accounted
        for. Rows 6 and 7 are past the last operation the profiler captured."""
        registry, handle, _ = linked(
            rows=[
                *_CANONICAL_ROWS,
                _perf_row("MatmulDeviceOperation", 6),
                _perf_row("MatmulDeviceOperation", 7),
            ]
        )

        link = linking.top_ops(registry, handle)["operation_link"]

        assert link["unlinked_by_reason"] == {
            UnlinkedReason.SIGNPOST.value: 1,
            UnlinkedReason.HOST_OP.value: 1,
            UnlinkedReason.PAST_PROFILER_CAPTURE.value: 2,
        }
        assert link["first_past_profiler_capture_id"] == "6"
        assert link["unlinked_row_count"] == 4
        assert link["matched_rows"] + link["unlinked_row_count"] == 6

    def test_a_capture_that_ran_to_the_end_names_no_first_row_past_it(self, linked):
        registry, handle, _ = linked()

        link = linking.top_ops(registry, handle)["operation_link"]

        assert (
            link["unlinked_by_reason"][UnlinkedReason.PAST_PROFILER_CAPTURE.value] == 0
        )
        assert link["first_past_profiler_capture_id"] is None

    def test_the_unlinked_rows_cost_the_same_however_many_there_are(self, linked):
        """Counted, not listed: hundreds of host ops must not outweigh the ranking."""
        host_ops = [
            _perf_row(f"op-{index} (torch)", 100 + index, "python_fallback")
            for index in range(MAX_LIMIT * 5)
        ]
        registry, handle, _ = linked(rows=[*_CANONICAL_ROWS, *host_ops])

        link = linking.top_ops(registry, handle, limit=1)["operation_link"]

        assert link["unlinked_row_count"] == MAX_LIMIT * 5 + 2
        assert not any(isinstance(value, list) for value in link.values())
        # The note is a fixed string; everything else is a handful of scalars.
        assert len(json.dumps({**link, "note": None})) < 400

    def test_an_unlinked_pair_counts_no_unlinked_rows(self, linked):
        """Every row is unlinked then, which `status` already says."""
        registry, handle, _ = linked(
            graphs={**_GRAPHS, 3: _graph("ttnn.add", "SomethingElse")}
        )

        link = linking.top_ops(registry, handle)["operation_link"]

        assert "unlinked_by_reason" not in link and "unlinked_row_count" not in link

    def test_operation_detail_carries_no_unlinked_rows(self, linked):
        """They belong to no operation, so they are not any one operation's detail."""
        registry, handle, _ = linked()

        result = linking.operation_detail(registry, handle, operation_id=2)

        assert "unlinked_by_reason" not in result["operation_link"]

    def test_a_performance_only_handle_still_answers(self, linked):
        registry, handle, _ = linked(profiler=False)

        result = linking.top_ops(registry, handle)

        assert result["operation_link"]["status"] == LinkStatus.UNAVAILABLE.value
        assert "note" not in result["operation_link"]
        assert result["ops"]

    def test_a_handle_with_a_profiler_report_carries_the_note(self, linked):
        registry, handle, _ = linked()

        link = linking.top_ops(registry, handle)["operation_link"]

        assert link["note"] == linking.TOP_OPS_LINK_NOTE

    def test_a_profiler_directory_without_a_database_still_answers(
        self, linked, tmp_path
    ):
        empty = tmp_path / "no-database"
        empty.mkdir()
        registry, handle, _ = linked(profiler_path=str(empty))

        result = linking.top_ops(registry, handle)

        assert result["ops"]
        assert result["operation_link"]["status"] == LinkStatus.UNAVAILABLE.value
        assert "db.sqlite" in result["operation_link"]["reason"]

    def test_an_unreadable_profiler_database_still_answers(self, linked, tmp_path):
        """A database `top_ops` never needed must not cost it its answer."""
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "db.sqlite").write_bytes(b"this is not a database" * 100)
        registry, handle, _ = linked(profiler_path=str(broken))

        result = linking.top_ops(registry, handle)

        assert result["ops"]
        assert result["operation_link"]["status"] == LinkStatus.UNAVAILABLE.value
        assert "could not be read" in result["operation_link"]["reason"]


class TestGraphReading:
    def test_a_capture_without_a_captured_graph_is_unavailable(self, linked):
        registry, handle, _ = linked(graphs=None)

        link = linking.operation_link(registry, handle)

        assert link.status is LinkStatus.UNAVAILABLE
        assert "captured graph" in (link.reason or "")

    @pytest.mark.parametrize("graph", ["{not json", '{"node_type": "x"}'])
    def test_an_unreadable_graph_refuses_the_link_rather_than_shifting_it(
        self, linked, graph, caplog
    ):
        """Skipping one operation's device ops could still align, wrongly."""
        registry, handle, _ = linked(graphs={**_GRAPHS, 2: graph})

        link = linking.operation_link(registry, handle)

        assert link.status is LinkStatus.UNAVAILABLE
        assert "operation 2" in (link.reason or "")
        assert not link.operation_by_perf_id
        assert "operation 2" in caplog.text

    def test_nodes_that_are_not_lifecycle_nodes_are_skipped(self, linked):
        graph = json.dumps(
            [
                "not a node",
                {"node_type": "capture_start", "params": None},
                {"node_type": "buffer_allocate", "params": "text"},
                {"node_type": "function_start", "params": {"name": "Matmul"}},
                {"node_type": "function_end", "params": {"name": "Matmul"}},
            ]
        )
        rows = [_perf_row("Matmul", 7)]
        registry, handle, _ = linked(graphs={2: graph}, rows=rows)

        link = linking.operation_link(registry, handle)

        assert link.status is LinkStatus.LINKED
        assert link.operation_by_perf_id == {"7": 2}

    @pytest.mark.parametrize("params", [None, "text", {}, {"name": 7}])
    @pytest.mark.parametrize("node_type", ["function_start", "function_end"])
    def test_a_lifecycle_node_without_a_name_refuses_the_link(
        self, linked, node_type, params
    ):
        """Dropping it shortens the order, and a prefix can still align wrongly."""
        nodes = json.loads(_GRAPHS[2])
        nodes.insert(1, {"node_type": node_type, "params": params})
        registry, handle, _ = linked(graphs={**_GRAPHS, 2: json.dumps(nodes)})

        link = linking.operation_link(registry, handle)

        assert link.status is LinkStatus.UNAVAILABLE
        assert "operation 2" in (link.reason or "")
        assert node_type in (link.reason or "")
        assert not link.operation_by_perf_id

    def test_a_child_first_capture_links_on_function_end(self, linked):
        """#1860: the child's workload is enqueued, and profiled, before its parent."""
        rows = [_perf_row("Inner", 7), _perf_row("Outer", 8)]
        registry, handle, _ = linked(
            graphs={2: _graph("ttnn.matmul", "Outer", "Inner")}, rows=rows
        )

        link = linking.operation_link(registry, handle)

        assert link.matched_on is MatchedOn.FUNCTION_END
        assert link.operation_by_perf_id == {"7": 2, "8": 2}

    def test_a_multi_device_capture_links_on_the_collapse(self, linked):
        """The device count comes from the `devices` table."""
        graphs = {
            2: _graph("ttnn.matmul", "Matmul", "Matmul", nested=False),
            3: _graph("ttnn.add", "Add", "Add", nested=False),
        }
        rows = [_perf_row("Matmul", 7), _perf_row("Add", 8)]
        registry, handle, _ = linked(graphs=graphs, rows=rows, devices=2)

        link = linking.operation_link(registry, handle)

        assert link.matched_on is MatchedOn.FUNCTION_START_COLLAPSED
        assert link.operation_by_perf_id == {"7": 2, "8": 3}

    @pytest.mark.parametrize(
        "devices, launches, linked_status",
        [
            # One device written twice: a raw count of 2 would collapse the two
            # launches onto one row, which the app refuses.
            (1, 2, LinkStatus.UNLINKED),
            # Two devices each written twice: a raw count of 4 would expect four
            # copies, and refuse a pair the app links.
            (2, 2, LinkStatus.LINKED),
        ],
        ids=["one-device-twice", "two-devices-twice"],
    )
    def test_devices_are_counted_by_distinct_id_as_the_app_counts_them(
        self, linked, tmp_path, devices, launches, linked_status
    ):
        """`fetchDevices` drops repeated device ids (#425) before matching."""
        graphs = {2: _graph("ttnn.matmul", *(["Matmul"] * launches), nested=False)}
        path = _write_profiler(tmp_path / "duplicated", graphs, devices=devices)
        connection = sqlite3.connect(Path(path) / "db.sqlite")
        try:
            connection.execute("INSERT INTO devices SELECT * FROM devices")
            connection.commit()
        finally:
            connection.close()
        registry, handle, _ = linked(profiler_path=path, rows=[_perf_row("Matmul", 7)])

        link = linking.operation_link(registry, handle)

        assert link.status is linked_status

    def test_a_multi_host_capture_links_at_rank_zero_only(self, linked, tmp_path):
        """Graphs, operations and devices are each read at rank 0.

        Rank 1 differs in all three, and the collapse needs rank 0's device count
        exactly, so a read that leaked rank 1 from any one of them would not link.
        """
        graphs = {
            2: _graph("ttnn.matmul", "Matmul", "Matmul", nested=False),
            3: _graph("ttnn.add", "Add", "Add", nested=False),
        }
        path = _write_ranked_profiler(tmp_path / "ranked", graphs, rank_zero_devices=2)
        rows = [_perf_row("Matmul", 7), _perf_row("Add", 8)]
        registry, handle, _ = linked(profiler_path=path, rows=rows)

        link = linking.operation_link(registry, handle)

        assert link.status is LinkStatus.LINKED
        assert link.rank == 0
        assert link.matched_on is MatchedOn.FUNCTION_START_COLLAPSED
        assert link.operation_by_perf_id == {"7": 2, "8": 3}

    @pytest.mark.parametrize("table", ["captured_graph", "devices"])
    def test_a_multi_host_table_without_rank_refuses_the_link(
        self, linked, tmp_path, table
    ):
        """The rank filter no-ops on that table, so its rows would span both ranks."""
        path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
        connection = sqlite3.connect(Path(path) / "db.sqlite")
        try:
            connection.execute(f"ALTER TABLE {table} DROP COLUMN rank")
            connection.commit()
        finally:
            connection.close()
        registry, handle, _ = linked(profiler_path=path)

        link = linking.operation_link(registry, handle)

        assert link.status is LinkStatus.UNAVAILABLE
        assert f"`{table}`" in (link.reason or "")
        assert not link.operation_by_perf_id

    def test_a_detail_whose_device_and_failure_rows_span_ranks_still_answers(
        self, linked, tmp_path
    ):
        """The link is refused, and each field it cannot attribute is withheld in one
        caveat, a sentence apiece."""
        path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
        connection = sqlite3.connect(Path(path) / "db.sqlite")
        try:
            connection.executescript("""
                ALTER TABLE devices DROP COLUMN rank;
                INSERT INTO buffers VALUES (2, 0, 100, 1024, 'L1', 0, 1);
                CREATE TABLE errors (
                    operation_id int, operation_name text, error_type text,
                    error_message text, stack_trace text, timestamp text
                );
                CREATE TABLE operation_arguments (
                    operation_id int, name text, value text
                );
                INSERT INTO errors
                VALUES (2, 'ttnn.matmul', 'TT_THROW', 'failed', '', '');
                INSERT INTO operation_arguments VALUES (2, 'memory_config', NULL);
                """)
            connection.commit()
        finally:
            connection.close()
        registry, handle, _ = linked(profiler_path=path)

        detail = linking.operation_detail(registry, handle, 2, rank=1)

        assert detail["operation_link"]["status"] == LinkStatus.UNAVAILABLE.value
        assert detail["l1_pressure"] is None
        caveat = detail["caveat"]
        assert operations.NO_L1_GEOMETRY_CAVEAT not in caveat
        withheld = re.findall(r"(\w+) is withheld: [^.]*\.", caveat)
        assert sorted(withheld) == ["dram_fallback", "error", "l1_pressure"]


class TestOperationDetailLink:
    def test_it_lists_the_rows_an_operation_launched(self, linked):
        registry, handle, _ = linked()

        result = linking.operation_detail(registry, handle, operation_id=3)

        assert result["perf_rows"] == [
            {
                "id": "5",
                "op_code": "BinaryNgDeviceOperation",
                "device_time": 9.0,
                "cores": None,
                "bound": None,
                "bound_analysis": None,
                "op_category": None,
                "overlap": None,
                "device_time_share_percent": 90.0,
            }
        ]
        assert result["perf_row_count"] == 1
        assert result["device_time_unit"] == tools.DEVICE_TIME_UNIT
        assert result["duration_unit"] == "host_seconds"
        # The rows and their shares come from the canonical report, merged per device.
        assert result["projection"] == tools.CANONICAL_PROJECTION

    def test_a_perf_row_cuts_its_op_code_as_every_tool_does(self, linked):
        code = "Matmul" + "x" * MAX_OP_CODE_CHARS
        graph = _graph("ttnn.matmul", code, nested=False)
        registry, handle, _ = linked(graphs={2: graph}, rows=[_perf_row(code, 0)])

        (row,) = linking.operation_detail(registry, handle, operation_id=2)["perf_rows"]

        assert row["op_code"] == code[:MAX_OP_CODE_CHARS]
        assert row["op_code_full_length"] == len(code)
        assert len(row["op_code_digest"]) == CUT_DIGEST_CHARS

    def test_perf_rows_are_capped_and_the_full_count_kept(self, linked):
        count = MAX_LIMIT + 5
        rows = [_perf_row("Matmul", index) for index in range(count)]
        graph = _graph("ttnn.matmul", *(["Matmul"] * count), nested=False)
        registry, handle, _ = linked(graphs={2: graph}, rows=rows)

        result = linking.operation_detail(registry, handle, operation_id=2)

        assert len(result["perf_rows"]) == MAX_LIMIT
        assert result["perf_row_count"] == count

    def test_a_share_leaves_out_host_ops_and_signposts(self, linked):
        """The host op and the signpost launch nothing, so their time is not counted."""
        registry, handle, _ = linked()

        result = linking.operation_detail(registry, handle, operation_id=3)

        assert result["report_device_time_total"] == 10.0
        assert result["perf_rows"][0]["device_time_share_percent"] == 90.0

    def test_a_row_past_the_profiler_capture_still_counts_toward_the_total(
        self, linked
    ):
        """It ran on the device, so it is the report's device time though no operation
        claims it -- counting only linked rows would raise every share."""
        rows = [
            *_CANONICAL_ROWS,
            {**_perf_row("TrailingDeviceOperation", 6), "device_time": "5.0"},
        ]
        registry, handle, _ = linked(rows=rows)

        result = linking.operation_detail(registry, handle, operation_id=3)

        assert result["operation_link"]["status"] == LinkStatus.LINKED.value
        assert result["report_device_time_total"] == 15.0
        assert result["perf_rows"][0]["device_time_share_percent"] == 60.0

    def test_it_sums_the_operations_rows_and_names_the_slowest(self, linked):
        graphs = {**_GRAPHS, 2: _graph("ttnn.matmul", "Alpha", "Beta", "Gamma")}
        rows = [
            {**_perf_row("Alpha", 10), "device_time": "30"},
            {**_perf_row("Beta", 11), "device_time": "50"},
            {**_perf_row("Gamma", 12), "device_time": "50"},
            {**_perf_row("BinaryNgDeviceOperation", 13), "device_time": "70"},
        ]
        registry, handle, _ = linked(graphs=graphs, rows=rows)

        result = linking.operation_detail(registry, handle, operation_id=2)

        assert [row["device_time_share_percent"] for row in result["perf_rows"]] == [
            15.0,
            25.0,
            25.0,
        ]
        assert result["device_time"] == 130.0
        assert result["device_time_share_percent"] == 65.0
        # A tie goes to the row that ran first.
        assert result["slowest_perf_id"] == "11"
        assert result["report_device_time_total"] == 200.0

    def test_a_sliver_of_the_report_keeps_a_non_zero_share(self, linked):
        rows = [
            {**_perf_row("MatmulDeviceOperation", 3), "device_time": "0.002"},
            {**_perf_row("BinaryNgDeviceOperation", 5), "device_time": "99999.998"},
        ]
        registry, handle, _ = linked(rows=rows)

        result = linking.operation_detail(registry, handle, operation_id=2)

        assert result["perf_rows"][0]["device_time_share_percent"] == 2e-06

    def test_a_blank_device_time_has_no_share_and_counts_for_nothing(self, linked):
        """tt-perf-report blanks a device time it judges invalid."""
        graphs = {**_GRAPHS, 2: _graph("ttnn.matmul", "Alpha", "Beta")}
        rows = [
            {**_perf_row("Alpha", 10), "device_time": ""},
            {**_perf_row("Beta", 11), "device_time": "4"},
            {**_perf_row("BinaryNgDeviceOperation", 12), "device_time": "6"},
        ]
        registry, handle, _ = linked(graphs=graphs, rows=rows)

        result = linking.operation_detail(registry, handle, operation_id=2)

        assert [row["device_time_share_percent"] for row in result["perf_rows"]] == [
            None,
            40.0,
        ]
        assert result["device_time"] == 4.0
        assert result["slowest_perf_id"] == "11"
        assert result["report_device_time_total"] == 10.0

    def test_an_operation_with_no_device_time_states_no_total(self, linked):
        rows = [
            {**row, "device_time": ""} if row["id"] == "3" else row
            for row in _CANONICAL_ROWS
        ]
        registry, handle, _ = linked(rows=rows)

        result = linking.operation_detail(registry, handle, operation_id=2)

        assert result["perf_rows"][0]["device_time_share_percent"] is None
        assert "device_time" not in result
        assert "device_time_share_percent" not in result
        assert "slowest_perf_id" not in result

    def test_the_summary_covers_rows_past_the_cap(self, linked):
        count = MAX_LIMIT + 5
        rows = [_perf_row("Matmul", index) for index in range(count)]
        rows[-1] = {**rows[-1], "device_time": "50"}
        graph = _graph("ttnn.matmul", *(["Matmul"] * count), nested=False)
        registry, handle, _ = linked(graphs={2: graph}, rows=rows)

        result = linking.operation_detail(registry, handle, operation_id=2)

        assert result["device_time"] == count - 1 + 50
        assert result["slowest_perf_id"] == str(count - 1)
        assert result["device_time_share_percent"] == 100.0

    def test_a_share_on_a_partitioned_run_carries_the_caveat(self, linked, tmp_path):
        """Shares divide by a total that assumes the sub-devices ran one after another."""
        path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
        rows = [
            {**row, "sub_device_id": str(index % 2)}
            for index, row in enumerate(_CANONICAL_ROWS)
        ]
        registry, handle, _ = linked(profiler_path=path, rows=rows)

        with_rows = linking.operation_detail(registry, handle, operation_id=3)
        without_rows = linking.operation_detail(registry, handle, operation_id=1)

        assert "rank 0" in with_rows["caveat"]
        assert "2 sub-devices" in with_rows["caveat"]
        assert "sub-devices" not in without_rows["caveat"]

    def test_an_operation_that_launched_nothing_has_no_rows(self, linked):
        registry, handle, _ = linked()

        result = linking.operation_detail(registry, handle, operation_id=1)

        assert result["perf_rows"] == []
        assert "report_device_time_total" not in result
        assert result["operation_link"]["status"] == LinkStatus.LINKED.value

    def test_a_profiler_only_handle_omits_perf_rows(self, linked):
        registry, handle, _ = linked(performance=False)

        result = linking.operation_detail(registry, handle, operation_id=2)

        assert "perf_rows" not in result
        assert "projection" not in result
        assert result["operation_link"]["status"] == LinkStatus.UNAVAILABLE.value

    def test_an_unreadable_performance_report_costs_only_the_perf_rows(
        self, linked, caplog
    ):
        registry, handle, generate = linked()
        generate.side_effect = ValueError("bad csv")

        result = linking.operation_detail(registry, handle, operation_id=2)

        assert result["name"] == "ttnn.matmul"
        assert "perf_rows" not in result
        assert "bad csv" in result["operation_link"]["reason"]
        # The broad catch also swallows our own bugs, so the traceback is kept.
        (record,) = [r for r in caplog.records if "bad csv" in r.getMessage()]
        assert record.exc_info is not None

    def test_another_ranks_operation_gets_no_perf_rows(self, linked, tmp_path):
        """Ids restart per rank, so rank 1's operation 2 is not rank 0's."""
        path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
        registry, handle, _ = linked(profiler_path=path)

        other = linking.operation_detail(registry, handle, operation_id=2, rank=1)
        linked_rank = linking.operation_detail(registry, handle, operation_id=2, rank=0)

        assert "perf_rows" not in other
        assert other["operation_link"]["status"] == LinkStatus.UNAVAILABLE.value
        assert "rank 0" in other["operation_link"]["reason"]
        assert "rank 1" in other["operation_link"]["reason"]
        assert [row["id"] for row in linked_rank["perf_rows"]] == ["3"]
        assert linked_rank["operation_link"]["rank"] == 0


class TestServerRouting:
    """Reverting either handler to its unlinked tool must fail something."""

    def _call(self, registry, name, arguments):
        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            server._tool_table(registry),
        )
        assert response is not None and not response["result"].get("isError")
        return json.loads(response["result"]["content"][0]["text"])

    def test_top_ops_carries_the_link(self, linked):
        registry, handle, _ = linked()

        result = self._call(registry, "top_ops", {"handle": handle})

        assert result["operation_link"]["status"] == LinkStatus.LINKED.value
        assert all("operation_id" in row for row in result["ops"])

    def test_operation_detail_links_to_the_operation_at_rank_0_only(
        self, linked, tmp_path, monkeypatch
    ):
        """The app reads rank 0, so rank 1's operation 2 would open rank 0's."""
        monkeypatch.delenv(app_links.APP_URL_ENV_VAR, raising=False)
        path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
        registry, handle, _ = linked(profiler_path=path)

        rank_zero = self._call(
            registry, "operation_detail", {"handle": handle, "operation_id": 2}
        )
        rank_one = self._call(
            registry,
            "operation_detail",
            {"handle": handle, "operation_id": 2, "rank": 1},
        )

        # The fixture's performance directory has no ops_perf_results CSV, so the app
        # could not open it and the link leaves it out.
        assert rank_zero["app_link"] == (
            f"{app_links.DEFAULT_APP_URL}/operations/2?profiler_path={path}"
        )
        assert "app_link" not in rank_one

    def test_top_ops_carries_a_template_at_the_rank_it_linked(
        self, linked, tmp_path, monkeypatch
    ):
        monkeypatch.delenv(app_links.APP_URL_ENV_VAR, raising=False)
        path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
        registry, handle, _ = linked(profiler_path=path)

        result = self._call(registry, "top_ops", {"handle": handle})

        assert result["operation_link"]["rank"] == 0
        assert result["app_link_template"].startswith(
            f"{app_links.DEFAULT_APP_URL}/operations/{{operation_id}}?"
        )

    def test_operation_detail_carries_the_link(self, linked):
        registry, handle, _ = linked()

        result = self._call(
            registry, "operation_detail", {"handle": handle, "operation_id": 2}
        )

        assert result["operation_link"]["status"] == LinkStatus.LINKED.value
        assert [row["id"] for row in result["perf_rows"]] == ["3"]


class TestLinkCache:
    def test_the_profiler_database_is_read_once_per_handle(self, linked):
        """The link reads every captured graph, so it is paid for once."""
        registry, handle, _ = linked()

        with patch.object(
            linking.operations,
            "profiler_db",
            wraps=linking.operations.profiler_db,
        ) as opened:
            linking.top_ops(registry, handle)
            linking.top_ops(registry, handle, by="op_to_op_gap")
            linking.operation_link(registry, handle)

        opened.assert_called_once()

    def test_a_link_refused_for_what_the_file_holds_is_cached(self, linked):
        """An unreadable graph stays unreadable, so it is reported once."""
        registry, handle, _ = linked(graphs={**_GRAPHS, 2: "{not json"})

        with patch.object(
            linking.operations,
            "profiler_db",
            wraps=linking.operations.profiler_db,
        ) as opened:
            first = linking.operation_link(registry, handle)
            second = linking.operation_link(registry, handle)

        assert first.status is LinkStatus.UNAVAILABLE
        assert second is first
        opened.assert_called_once()

    def test_a_performance_report_that_failed_once_is_read_again(self, linked):
        """As the canonical report is: a temp-file error in tt-perf-report can pass,
        and a cached failure would contradict a later `top_ops` that read it fine."""
        registry, handle, generate = linked()
        report = _report_for(_CANONICAL_ROWS)(None)
        generate.side_effect = [OSError("too many open files"), report]

        first = linking.operation_detail(registry, handle, operation_id=2)
        second = linking.top_ops(registry, handle)

        assert first["operation_link"]["status"] == LinkStatus.UNAVAILABLE.value
        assert second["operation_link"]["status"] == LinkStatus.LINKED.value
        assert {row["id"]: row["operation_id"] for row in second["ops"]}["3"] == 2

    def test_a_handle_loaded_before_its_csv_links_once_a_read_finds_one(
        self, linked, tmp_path
    ):
        """A link missed for want of the CSV is not kept as unavailable, and the read that
        links pins the CSV its operation ids were matched against. #2227"""
        registry, handle, generate = linked()
        csv_path = tmp_path / "perf" / "ops_perf_results.csv"
        report = _report_for(_CANONICAL_ROWS)

        def once_written(instance, **overrides):
            if not csv_path.exists():
                raise FileNotFoundError(csv_path)
            return report(instance, **overrides)

        generate.side_effect = once_written
        with pytest.raises(FileNotFoundError):
            linking.top_ops(registry, handle)
        missed = linking.operation_detail(registry, handle, operation_id=2)
        write_ops_perf(tmp_path / "perf", smoke_rows())

        result = linking.top_ops(registry, handle)

        assert missed["operation_link"]["status"] == LinkStatus.UNAVAILABLE.value
        assert result["operation_link"]["status"] == LinkStatus.LINKED.value
        by_id = {row["id"]: row["operation_id"] for row in result["ops"]}
        assert (by_id["3"], by_id["5"]) == (2, 3)
        write_ops_perf(tmp_path / "perf", smoke_rows()[:-1])
        with pytest.raises(ValueError, match="has changed since it was first read"):
            linking.top_ops(registry, handle, start_signpost="signpost-start")

    def test_a_profiler_database_that_failed_once_is_read_again(self, linked):
        """A locked database raises the same `sqlite3.Error` a corrupt one does."""
        registry, handle, _ = linked()
        real = linking.operations.profiler_db
        calls = []

        def locked_once(instance):
            calls.append(instance)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return real(instance)

        with patch.object(linking.operations, "profiler_db", side_effect=locked_once):
            first = linking.operation_link(registry, handle)
            second = linking.operation_link(registry, handle)

        assert first.status is LinkStatus.UNAVAILABLE
        assert "database is locked" in (first.reason or "")
        assert second.status is LinkStatus.LINKED

    def test_variants_of_one_handle_are_cached_apart(self, linked):
        registry, handle, _ = linked()
        built: List[CacheVariant] = []

        def build(variant):
            def _build(instance):
                built.append(variant)
                return variant.value

            return _build

        for _ in range(2):
            for variant in CacheVariant:
                assert (
                    registry.cached_report(handle, build(variant), variant=variant)
                    == variant.value
                )

        assert sorted(built) == sorted(CacheVariant)

        registry.clear()
        assert not registry._reports


class TestLinkBounds:
    def test_a_captured_graph_past_the_bound_is_not_read(self, linked):
        registry, handle, _ = linked()

        with patch.object(bounds, "MAX_CAPTURED_GRAPH_CHARS", 10):
            link = linking.operation_link(registry, handle)

        assert link.status is LinkStatus.UNAVAILABLE
        assert "past the 10" in (link.reason or "")

    def test_the_bound_counts_only_the_rank_the_link_reads(self, linked, tmp_path):
        """The graph read is rank-filtered in SQL, so other ranks are never held.

        A bound of exactly rank 0's size is exceeded by the two ranks together and
        met by the rank actually read.
        """
        path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
        connection = sqlite3.connect(Path(path) / "db.sqlite")
        try:
            (rank_zero_size,) = connection.execute(
                "SELECT SUM(LENGTH(captured_graph)) FROM captured_graph WHERE rank = 0"
            ).fetchone()
        finally:
            connection.close()
        registry, handle, _ = linked(profiler_path=path)

        with patch.object(bounds, "MAX_CAPTURED_GRAPH_CHARS", rank_zero_size):
            link = linking.operation_link(registry, handle)

        assert link.status is LinkStatus.LINKED
        assert link.rank == 0

    def test_the_bound_is_far_past_any_real_capture(self):
        """Pinned as a literal: lowering it is a policy change, not a refactor."""
        assert bounds.MAX_CAPTURED_GRAPH_CHARS == 1 << 30

    @pytest.mark.parametrize("directory", [tempfile.gettempdir(), "/tmp"])
    def test_a_reason_does_not_carry_the_temp_directory(
        self, linked, monkeypatch, directory
    ):
        """`/tmp` is Linux's, and prefixes the `tmpXXXX` names `tempfile` gives files."""
        monkeypatch.setattr(linking.tempfile, "gettempdir", lambda: directory)
        registry, handle, generate = linked()
        generate.side_effect = ValueError(
            f"cannot parse {directory}/tmpabc123.csv, nor /var{directory}/x"
        )

        reason = linking.operation_link(registry, handle).reason or ""

        assert "<tmp>/tmpabc123.csv" in reason
        assert f"/var{directory}/x" in reason


# Two operations launching one program: its second call is a repeat.
_SHARED_PROGRAM_GRAPHS = {
    1: _graph("ttnn.matmul", "MatmulDeviceOperation"),
    2: _graph("ttnn.matmul", "MatmulDeviceOperation"),
}
_SHARED_PROGRAM_ROWS = [
    {**_perf_row("MatmulDeviceOperation", 2), "hash": "p", "cache_hit": False},
    {**_perf_row("MatmulDeviceOperation", 3), "hash": "p", "cache_hit": False},
]


class TestPerfDetailLink:
    def test_operation_detail_adds_the_included_groups_to_its_rows(self, linked):
        rows = [
            *_CANONICAL_ROWS[:3],
            {**_CANONICAL_ROWS[3], "raw_math_fidelity": "HiFi2"},
        ]
        registry, handle, _ = linked(rows=rows)

        result = linking.operation_detail(
            registry, handle, operation_id=3, include=["config"]
        )

        assert result["perf_rows"][0]["math_fidelity"] == "HiFi2"
        assert result["included"] == ["config"]
        assert "math_fidelity" not in result["empty_in_report"]

    def test_operation_detail_caps_detailed_rows_lower(self, linked):
        count = MAX_LIMIT + 5
        rows = [_perf_row("Matmul", index) for index in range(count)]
        graph = _graph("ttnn.matmul", *(["Matmul"] * count), nested=False)
        registry, handle, _ = linked(graphs={2: graph}, rows=rows)

        result = linking.operation_detail(
            registry, handle, operation_id=2, include=["cache"]
        )

        assert len(result["perf_rows"]) == MAX_DETAILED_LIMIT
        assert result["perf_row_count"] == count

    def test_operation_detail_refuses_an_unknown_group_before_reading(self, linked):
        """Before the database too: one operation's lookup can take seconds (#2013)."""
        registry, handle, generate = linked()

        with patch.object(operations, "operation_detail") as read_operation:
            with pytest.raises(ValueError, match="unknown include group"):
                linking.operation_detail(
                    registry, handle, operation_id=3, include=["x"]
                )

        read_operation.assert_not_called()
        generate.assert_not_called()

    def test_a_first_repeat_miss_carries_the_operation_that_launched_it(self, linked):
        registry, handle, _ = linked(
            graphs=_SHARED_PROGRAM_GRAPHS, rows=_SHARED_PROGRAM_ROWS
        )

        result = linking.program_cache(registry, handle)

        entry = result["op_codes"][0]
        assert entry["first_repeat_miss_perf_id"] == "3"
        assert entry["first_repeat_miss_operation_id"] == 2
        assert result["operation_link"]["status"] == LinkStatus.LINKED.value
        assert result["operation_link"]["note"] == linking.PROGRAM_CACHE_LINK_NOTE

    def test_without_a_profiler_report_the_id_is_null_and_unexplained(self, linked):
        registry, handle, _ = linked(profiler=False, rows=_SHARED_PROGRAM_ROWS)

        result = linking.program_cache(registry, handle)

        assert result["op_codes"][0]["first_repeat_miss_operation_id"] is None
        assert "note" not in result["operation_link"]

    def test_a_profiler_that_does_not_link_keeps_the_note_and_names_no_operation(
        self, linked
    ):
        graphs = {
            operation_id: _graph("ttnn.matmul", "SomethingElse")
            for operation_id in _SHARED_PROGRAM_GRAPHS
        }
        registry, handle, _ = linked(graphs=graphs, rows=_SHARED_PROGRAM_ROWS)

        result = linking.program_cache(registry, handle)

        assert result["operation_link"]["status"] == LinkStatus.UNLINKED.value
        assert result["operation_link"]["note"] == linking.PROGRAM_CACHE_LINK_NOTE
        assert result["op_codes"][0]["first_repeat_miss_perf_id"] == "3"
        assert all(
            entry["first_repeat_miss_operation_id"] is None
            for entry in result["op_codes"]
        )

    def test_a_repeat_miss_past_the_profiler_capture_names_no_operation(self, linked):
        rows = [
            {**_perf_row("MatmulDeviceOperation", 2), "hash": "p", "cache_hit": False},
            {**_perf_row("MatmulDeviceOperation", 3), "hash": "q", "cache_hit": False},
            {**_perf_row("MatmulDeviceOperation", 4), "hash": "p", "cache_hit": False},
        ]
        registry, handle, _ = linked(graphs=_SHARED_PROGRAM_GRAPHS, rows=rows)

        result = linking.program_cache(registry, handle)

        (entry,) = result["op_codes"]
        assert entry["first_repeat_miss_perf_id"] == "4"
        assert entry["first_repeat_miss_operation_id"] is None
        assert result["operation_link"]["status"] == LinkStatus.LINKED.value

    @pytest.mark.parametrize("unlinked", ["profiler_only", "unlinked", "other_rank"])
    def test_operation_detail_without_linked_rows_adds_no_detail(
        self, linked, tmp_path, unlinked
    ):
        """No perf_rows, so nothing to describe and no report to read for it."""
        rank = None
        if unlinked == "profiler_only":
            registry, handle, _ = linked(performance=False)
        elif unlinked == "unlinked":
            registry, handle, _ = linked(
                graphs={**_GRAPHS, 3: _graph("ttnn.add", "SomethingElse")}
            )
        else:
            path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
            registry, handle, _ = linked(profiler_path=path)
            rank = 1

        with patch.object(
            perf_detail, "empty_fields", wraps=perf_detail.empty_fields
        ) as empty_fields:
            result = linking.operation_detail(
                registry, handle, operation_id=2, rank=rank, include=["config"]
            )
            with pytest.raises(ValueError, match="unknown include group"):
                linking.operation_detail(
                    registry, handle, operation_id=2, rank=rank, include=["x"]
                )

        assert result["operation_link"]["status"] != LinkStatus.LINKED.value
        assert not {"perf_rows", "included", "empty_in_report", "detail_note"} & set(
            result
        )
        empty_fields.assert_not_called()

    def test_operation_detail_with_no_rows_on_a_linked_pair_still_names_the_groups(
        self, linked
    ):
        """It reads the report's empty fields too, as a call with rows would."""
        registry, handle, _ = linked()

        with patch.object(
            perf_detail, "empty_fields", wraps=perf_detail.empty_fields
        ) as empty_fields:
            result = linking.operation_detail(
                registry, handle, operation_id=1, include=["config"]
            )

        assert result["perf_rows"] == []
        assert result["included"] == ["config"]
        assert "output_subblock_h" in result["empty_in_report"]
        empty_fields.assert_called_once()

    def test_operation_detail_and_top_ops_read_the_empty_fields_once(self, linked):
        registry, handle, _ = linked()

        with patch.object(
            perf_detail, "empty_fields", wraps=perf_detail.empty_fields
        ) as empty_fields:
            detail = linking.operation_detail(
                registry, handle, operation_id=3, include=["config"]
            )
            ranked = linking.top_ops(registry, handle, include=["config"])

        empty_fields.assert_called_once()
        assert detail["empty_in_report"] == ranked["empty_in_report"]


def _sequential_graph(name: str, *device_operations: str) -> str:
    """A captured graph whose operation launches `device_operations` one after another."""
    nodes: List[Dict[str, object]] = [
        {"node_type": "capture_start", "params": None},
        {"node_type": "function_start", "params": {"name": name}},
    ]
    for device_operation in device_operations:
        nodes.append(
            {"node_type": "function_start", "params": {"name": device_operation}}
        )
        nodes.append(
            {"node_type": "function_end", "params": {"name": device_operation}}
        )
    nodes.append({"node_type": "function_end", "params": {"name": name}})
    return json.dumps(nodes)


# Op 1 launches nothing, so it has no device time; op 2 launches two device operations.
# Summed, 1 -> 2 -> 3 costs 3 + 4 + 9 = 16 and beats 1 -> 4 at 15; weighed by op 2's
# slowest row, as the graph view weighs it, the path would be 1 -> 4 instead.
_PATH_OPERATIONS = [
    (1, "ttnn.from_torch"),
    (2, "ttnn.matmul"),
    (3, "ttnn.add"),
    (4, "ttnn.relu"),
    (5, "ttnn.deallocate"),
    (6, "ttnn.isolated"),
]
_PATH_GRAPHS = {
    1: _sequential_graph("ttnn.from_torch", "Tensor::to_device"),
    2: _sequential_graph(
        "ttnn.matmul", "MatmulDeviceOperation", "BinaryNgDeviceOperation"
    ),
    3: _sequential_graph("ttnn.add", "BinaryNgDeviceOperation"),
    4: _sequential_graph("ttnn.relu", "UnaryDeviceOperation"),
    5: _sequential_graph("ttnn.deallocate"),
    6: _sequential_graph("ttnn.isolated", "IsolatedDeviceOperation"),
}
_PATH_ROWS = [
    _perf_row("signpost-start", 2, "signpost"),
    {**_perf_row("MatmulDeviceOperation", 3), "device_time": "3.0"},
    {**_perf_row("BinaryNgDeviceOperation", 4), "device_time": "4.0"},
    {**_perf_row("BinaryNgDeviceOperation", 5), "device_time": "9.0"},
    {**_perf_row("UnaryDeviceOperation", 6), "device_time": "15.0"},
    # The heaviest operation, alone: the graph view drops it, so the path must too.
    {**_perf_row("IsolatedDeviceOperation", 7), "device_time": "100.0"},
]
# (producer, tensor, consumers): op 5 deallocates op 3's output.
_PATH_EDGES = [(1, 10, [2, 4]), (2, 11, [3]), (3, 12, [5])]


def _add_edges(profiler_path: str, edges=_PATH_EDGES) -> None:
    connection = sqlite3.connect(Path(profiler_path, "db.sqlite"))
    try:
        for producer, tensor_id, consumers in edges:
            connection.execute(
                "INSERT INTO tensors VALUES (?, 'Shape([1])', 'DataType.BFLOAT16', "
                "'Layout.TILE', '', 0, NULL, NULL)",
                (tensor_id,),
            )
            connection.execute(
                "INSERT INTO output_tensors VALUES (?, 0, ?)", (producer, tensor_id)
            )
            connection.executemany(
                "INSERT INTO input_tensors VALUES (?, 0, ?)",
                [(consumer, tensor_id) for consumer in consumers],
            )
        connection.commit()
    finally:
        connection.close()


def _add_ranked_edges(profiler_path: str, edges_by_rank) -> None:
    """`_add_edges` per rank, for `_write_ranked_profiler`'s ranked tensor tables."""
    connection = sqlite3.connect(Path(profiler_path, "db.sqlite"))
    try:
        for rank, edges in edges_by_rank.items():
            for producer, tensor_id, consumers in edges:
                connection.execute(
                    "INSERT INTO tensors VALUES (?, 'Shape([1])', 'DataType.BFLOAT16', "
                    "'Layout.TILE', '', 0, NULL, NULL, ?)",
                    (tensor_id, rank),
                )
                connection.execute(
                    "INSERT INTO output_tensors VALUES (?, 0, ?, ?)",
                    (producer, tensor_id, rank),
                )
                connection.executemany(
                    "INSERT INTO input_tensors VALUES (?, 0, ?, ?)",
                    [(consumer, tensor_id, rank) for consumer in consumers],
                )
        connection.commit()
    finally:
        connection.close()


@pytest.fixture
def path_report(linked, tmp_path):
    def _path_report(rows=_PATH_ROWS, edges=_PATH_EDGES):
        profiler_path = _write_profiler(
            tmp_path / "path-profiler", _PATH_GRAPHS, operations=_PATH_OPERATIONS
        )
        _add_edges(profiler_path, edges)
        registry, handle, _ = linked(profiler_path=profiler_path, rows=rows)
        return registry, handle

    return _path_report


class TestCriticalPath:
    def test_it_weighs_an_operation_by_every_row_it_launched(self, path_report):
        registry, handle = path_report()

        result = linking.critical_path(registry, handle)

        assert result["operation_link"]["status"] == "linked"
        assert [entry["operation_id"] for entry in result["operations"]] == [1, 2, 3]
        assert [entry["device_time"] for entry in result["operations"]] == [
            None,
            7.0,
            9.0,
        ]
        assert result["device_time"] == 16.0
        assert result["path_length"] == 3
        assert result["has_cycle"] is False
        report_total = sum(float(row["device_time"]) for row in _PATH_ROWS[1:])
        assert result["device_time_share_percent"] == tools.share_percent(
            16.0, report_total
        )
        assert result["report_device_time_total"] == round(report_total, 3)
        assert result["device_time_unit"] == tools.DEVICE_TIME_UNIT

    def test_it_states_the_projection_its_weights_were_read_through(self, path_report):
        registry, handle = path_report()

        result = linking.critical_path(registry, handle)

        assert result["projection"] == tools.projection(None)
        assert result["graph_projection"] == linking.CRITICAL_PATH_PROJECTION

    def test_a_cycle_is_flagged_and_caveated(self, path_report):
        # Op 3's output feeds op 2, which fed op 3, so neither is ever ordered.
        registry, handle = path_report(
            edges=[(1, 10, [2, 4]), (2, 11, [3]), (3, 12, [2])]
        )

        result = linking.critical_path(registry, handle)

        assert result["has_cycle"] is True
        assert "holds a cycle" in result["caveat"]
        assert [entry["operation_id"] for entry in result["operations"]] == [1, 4]
        assert result["device_time"] == 15.0

    def test_an_operation_reading_its_own_output_is_not_a_cycle(self, path_report):
        # Op 2 writes tensor 13 and reads it back; the graph view draws no such edge.
        registry, handle = path_report(edges=[*_PATH_EDGES, (2, 13, [2])])

        result = linking.critical_path(registry, handle)

        assert result["has_cycle"] is False
        assert [entry["operation_id"] for entry in result["operations"]] == [1, 2, 3]
        assert result["device_time"] == 16.0

    def test_a_partitioned_run_carries_its_caveat_beside_the_gap(self, path_report):
        with patch.object(
            tools, "partitioned_caveat", return_value="Partitioned run caveat."
        ):
            registry, handle = path_report()
            result = linking.critical_path(registry, handle)

        assert "1 of the path's 3 operations" in result["caveat"]
        assert result["caveat"].endswith("Partitioned run caveat.")

    def test_an_operation_with_no_row_is_crossed_and_counted(self, path_report):
        registry, handle = path_report()

        result = linking.critical_path(registry, handle)

        assert result["uncosted_operation_count"] == 1
        assert result["uncosted_operation_ids"] == [1]
        assert "1 of the path's 3 operations" in result["caveat"]

    def test_a_path_with_every_operation_costed_carries_no_gap_caveat(
        self, path_report
    ):
        # Op 1 launches a device operation of its own, so every op on the path is timed.
        graphs = {
            **_PATH_GRAPHS,
            1: _sequential_graph("ttnn.from_torch", "TilizeDeviceOperation"),
        }
        rows = [
            _PATH_ROWS[0],
            {**_perf_row("TilizeDeviceOperation", 8), "device_time": "2.0"},
            *_PATH_ROWS[1:],
        ]
        with patch.dict(_PATH_GRAPHS, graphs):
            registry, handle = path_report(rows=rows)
            result = linking.critical_path(registry, handle)

        assert result["uncosted_operation_count"] == 0
        assert result["device_time"] == 18.0
        assert "caveat" not in result

    def test_it_leaves_out_deallocate_and_isolated_operations(self, path_report):
        registry, handle = path_report()

        result = linking.critical_path(registry, handle)

        listed = {entry["operation_id"] for entry in result["operations"]}
        assert 5 not in listed and 6 not in listed

    def test_the_limit_caps_the_list_and_not_the_length(self, path_report):
        registry, handle = path_report()

        result = linking.critical_path(registry, handle, limit=1)

        assert [entry["operation_id"] for entry in result["operations"]] == [1]
        assert result["truncated"] is True
        assert result["path_length"] == 3
        assert result["device_time"] == 16.0

    def test_it_refuses_a_report_that_did_not_link(self, path_report):
        # Ops 4 and 6 lose their rows, so the device operation sequences disagree.
        registry, handle = path_report(rows=_PATH_ROWS[:-2])

        with pytest.raises(ValueError, match="linked to the memory report"):
            linking.critical_path(registry, handle)

    def test_it_refuses_a_rank_a_single_host_report_lacks(self, path_report):
        registry, handle = path_report()

        with pytest.raises(ValueError, match="holds rank 0 only"):
            linking.critical_path(registry, handle, rank=1)

    def test_a_graph_with_no_edges_is_an_empty_path_that_says_why(self, path_report):
        registry, handle = path_report(edges=[])

        result = linking.critical_path(registry, handle)

        assert result["path_length"] == 0
        assert result["operations"] == []
        assert result["device_time"] == 0.0
        assert result["has_cycle"] is False
        assert "no tensor edge between two operations" in result["caveat"]

    @pytest.mark.parametrize("rank", [None, 0])
    def test_a_multi_host_report_is_searched_at_the_linked_rank(
        self, linked, tmp_path, rank
    ):
        # Rank 1's edge from op 3 back to op 2 would close a cycle if it leaked.
        path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
        _add_ranked_edges(
            path,
            {0: [(1, 10, [2]), (2, 11, [3])], 1: [(1, 10, [3]), (3, 12, [2])]},
        )
        registry, handle, _ = linked(profiler_path=path)

        result = linking.critical_path(registry, handle, rank=rank)

        assert result["rank"] == 0
        assert [entry["operation_id"] for entry in result["operations"]] == [1, 2, 3]
        assert result["has_cycle"] is False
        assert "multi-host report read at rank 0" in result["caveat"]
        assert "1 of the path's 3 operations" in result["caveat"]

    def test_it_refuses_a_rank_other_than_the_linked_one(self, linked, tmp_path):
        """Rank 1's operation N is not the one rank 0's linked rows belong to."""
        path = _write_ranked_profiler(tmp_path / "ranked", _GRAPHS)
        registry, handle, _ = linked(profiler_path=path)

        assert linking.operation_link(registry, handle).status is LinkStatus.LINKED
        with pytest.raises(
            ValueError, match="linked to rank 0 only; the graph was read at rank 1"
        ):
            linking.critical_path(registry, handle, rank=1)

    def test_load_report_lists_it_only_with_both_reports(self, tmp_path):
        profiler_path = _write_profiler(
            tmp_path / "listed", _PATH_GRAPHS, operations=_PATH_OPERATIONS
        )
        performance = tmp_path / "performance"
        performance.mkdir()
        write_ops_perf(performance, smoke_rows())

        alone = load_report(ReportRegistry(), profiler_path=profiler_path)
        both = load_report(
            ReportRegistry(),
            profiler_path=profiler_path,
            performance_path=str(performance),
        )

        assert "critical_path" in alone["unanswerable"]
        assert "subgraph_between" in alone["answerable"]
        assert "critical_path" in both["answerable"]

    def test_load_report_withholds_it_without_captured_graphs(self, tmp_path):
        # The link aligns captured graphs, so without them nothing can be weighed.
        profiler_path = _write_profiler(
            tmp_path / "ungraphed", None, operations=_PATH_OPERATIONS
        )
        performance = tmp_path / "performance"
        performance.mkdir()
        write_ops_perf(performance, smoke_rows())

        loaded = load_report(
            ReportRegistry(),
            profiler_path=profiler_path,
            performance_path=str(performance),
        )

        assert "critical_path" in loaded["unanswerable"]
        assert "subgraph_between" in loaded["answerable"]

    def test_the_server_routes_it_with_a_link_template(self, path_report):
        registry, handle = path_report()

        result = server._tool_table(registry)["critical_path"]["handler"](
            {"handle": handle}
        )

        assert "{operation_id}" in result["app_link_template"]


# Op 2 tilizes op 1's output and op 3 untilizes it back, 3 + 4 = 7; op 4 shards that
# and op 5 unshards it, 2 + 20 = 22, so the second round trip ranks first.
_ROUND_TRIP_OPERATIONS = [
    (1, "ttnn.from_torch"),
    (2, "ttnn.to_layout"),
    (3, "ttnn.to_layout"),
    (4, "ttnn.interleaved_to_sharded"),
    (5, "ttnn.sharded_to_interleaved"),
]
_ROUND_TRIP_GRAPHS = {
    1: _sequential_graph("ttnn.from_torch", "Tensor::to_device"),
    2: _sequential_graph("ttnn.to_layout", "TilizeDeviceOperation"),
    3: _sequential_graph("ttnn.to_layout", "UntilizeDeviceOperation"),
    4: _sequential_graph(
        "ttnn.interleaved_to_sharded", "InterleavedToShardedDeviceOperation"
    ),
    5: _sequential_graph(
        "ttnn.sharded_to_interleaved", "ShardedToInterleavedDeviceOperation"
    ),
}
_ROUND_TRIP_ROWS = [
    _perf_row("signpost-start", 2, "signpost"),
    {**_perf_row("TilizeDeviceOperation", 3), "device_time": "3.0"},
    {**_perf_row("UntilizeDeviceOperation", 4), "device_time": "4.0"},
    {**_perf_row("InterleavedToShardedDeviceOperation", 5), "device_time": "2.0"},
    {**_perf_row("ShardedToInterleavedDeviceOperation", 6), "device_time": "20.0"},
]
_DRAM_CONFIG = (
    "MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,"
    "buffer_type=BufferType::DRAM,shard_spec=std::nullopt)"
)
_SHARDED_CONFIG = (
    "MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,"
    "buffer_type=BufferType::L1,shard_spec=std::nullopt)"
)
# (producer, tensor, consumers, layout, memory config)
_ROUND_TRIP_TENSORS = [
    (1, 10, [2], "Layout.ROW_MAJOR", _DRAM_CONFIG),
    (2, 11, [3], "Layout.TILE", _DRAM_CONFIG),
    (3, 12, [4], "Layout.ROW_MAJOR", _DRAM_CONFIG),
    (4, 13, [5], "Layout.ROW_MAJOR", _SHARDED_CONFIG),
    (5, 14, [], "Layout.ROW_MAJOR", _DRAM_CONFIG),
]


def _add_stored_tensors(profiler_path: str, tensors) -> None:
    """`_add_edges`, with each tensor's layout and memory config given."""
    connection = sqlite3.connect(Path(profiler_path, "db.sqlite"))
    try:
        for producer, tensor_id, consumers, layout, memory_config in tensors:
            connection.execute(
                "INSERT INTO tensors VALUES (?, 'Shape([1])', 'DataType.BFLOAT16', "
                "?, ?, 0, NULL, NULL)",
                (tensor_id, layout, memory_config),
            )
            connection.execute(
                "INSERT INTO output_tensors VALUES (?, 0, ?)", (producer, tensor_id)
            )
            connection.executemany(
                "INSERT INTO input_tensors VALUES (?, 0, ?)",
                [(consumer, tensor_id) for consumer in consumers],
            )
        connection.commit()
    finally:
        connection.close()


@pytest.fixture
def round_trip_report(linked, tmp_path):
    def _round_trip_report(
        rows=_ROUND_TRIP_ROWS,
        operations=_ROUND_TRIP_OPERATIONS,
        graphs=_ROUND_TRIP_GRAPHS,
        tensors=_ROUND_TRIP_TENSORS,
    ):
        profiler_path = _write_profiler(
            tmp_path / "round-trip-profiler", graphs, operations=operations
        )
        _add_stored_tensors(profiler_path, tensors)
        registry, handle, _ = linked(profiler_path=profiler_path, rows=rows)
        return registry, handle

    return _round_trip_report


class TestLayoutRoundTrips:
    def test_linked_it_ranks_round_trips_by_device_time(self, round_trip_report):
        registry, handle = round_trip_report()

        result = linking.layout_round_trips(registry, handle)

        assert result["operation_link"]["status"] == "linked"
        assert [
            [operation["operation_id"] for operation in trip["operations"]]
            for trip in result["round_trips"]
        ] == [[4, 5], [2, 3]]
        assert [trip["device_time"] for trip in result["round_trips"]] == [22.0, 7.0]
        assert result["round_trips"][0]["operations"][1]["device_time"] == 20.0
        assert result["device_time_total"] == 29.0
        assert result["device_time_share_percent"] == 100.0
        assert result["device_time_unit"] == "us"
        assert [trip["uncosted_operation_count"] for trip in result["round_trips"]] == [
            0,
            0,
        ]
        assert linking.ROUND_TRIPS_UNLINKED_CAVEAT not in result["caveat"]

    def test_an_operation_with_no_timed_row_counts_as_zero(self, round_trip_report):
        rows = [
            {**row, "device_time": ""} if row["id"] == "6" else row
            for row in _ROUND_TRIP_ROWS
        ]
        registry, handle = round_trip_report(rows=rows)

        result = linking.layout_round_trips(registry, handle)

        assert [trip["device_time"] for trip in result["round_trips"]] == [7.0, 2.0]
        assert result["round_trips"][1]["uncosted_operation_count"] == 1
        assert result["round_trips"][1]["operations"][1]["device_time"] is None
        assert "1 operation across the round trips" in result["caveat"]
        assert "may cost more than they show" in result["caveat"]

    @pytest.mark.parametrize("limit", [None, 1])
    def test_a_move_two_round_trips_share_counts_once_in_the_total(
        self, round_trip_report, limit
    ):
        # Op 2 tilizes tensor 10 into 11, which ops 3 and 4 each untilize back:
        # two round trips, [2, 4] at 3 + 5 = 8 and [2, 3] at 3 + 4 = 7, whose
        # total is 3 + 4 + 5 = 12, over every trip whether listed or not.
        registry, handle = round_trip_report(
            rows=[
                _perf_row("signpost-start", 2, "signpost"),
                {**_perf_row("TilizeDeviceOperation", 3), "device_time": "3.0"},
                {**_perf_row("UntilizeDeviceOperation", 4), "device_time": "4.0"},
                {**_perf_row("UntilizeDeviceOperation", 5), "device_time": "5.0"},
            ],
            operations=_ROUND_TRIP_OPERATIONS[:3] + [(4, "ttnn.to_layout")],
            graphs={
                **{key: _ROUND_TRIP_GRAPHS[key] for key in (1, 2, 3)},
                4: _sequential_graph("ttnn.to_layout", "UntilizeDeviceOperation"),
            },
            tensors=[
                (1, 10, [2], "Layout.ROW_MAJOR", _DRAM_CONFIG),
                (2, 11, [3, 4], "Layout.TILE", _DRAM_CONFIG),
                (3, 12, [], "Layout.ROW_MAJOR", _DRAM_CONFIG),
                (4, 13, [], "Layout.ROW_MAJOR", _DRAM_CONFIG),
            ],
        )

        result = linking.layout_round_trips(registry, handle, limit=limit)

        assert result["operation_link"]["status"] == "linked"
        assert result["round_trip_count"] == 2
        assert [trip["device_time"] for trip in result["round_trips"]] == [8.0, 7.0][
            : limit or 2
        ]
        assert result["device_time_total"] == 12.0

    def test_an_uncosted_operation_in_an_unlisted_trip_is_counted(
        self, round_trip_report
    ):
        # The fan above with op 3's row untimed: [2, 4] at 8 is listed first and
        # [2, 3] at 3 is left off the page, yet its untimed op 3 still counts.
        registry, handle = round_trip_report(
            rows=[
                _perf_row("signpost-start", 2, "signpost"),
                {**_perf_row("TilizeDeviceOperation", 3), "device_time": "3.0"},
                {**_perf_row("UntilizeDeviceOperation", 4), "device_time": ""},
                {**_perf_row("UntilizeDeviceOperation", 5), "device_time": "5.0"},
            ],
            operations=_ROUND_TRIP_OPERATIONS[:3] + [(4, "ttnn.to_layout")],
            graphs={
                **{key: _ROUND_TRIP_GRAPHS[key] for key in (1, 2, 3)},
                4: _sequential_graph("ttnn.to_layout", "UntilizeDeviceOperation"),
            },
            tensors=[
                (1, 10, [2], "Layout.ROW_MAJOR", _DRAM_CONFIG),
                (2, 11, [3, 4], "Layout.TILE", _DRAM_CONFIG),
                (3, 12, [], "Layout.ROW_MAJOR", _DRAM_CONFIG),
                (4, 13, [], "Layout.ROW_MAJOR", _DRAM_CONFIG),
            ],
        )

        result = linking.layout_round_trips(registry, handle, limit=1)

        assert [trip["device_time"] for trip in result["round_trips"]] == [8.0]
        assert result["round_trips"][0]["uncosted_operation_count"] == 0
        assert "1 operation across the round trips" in result["caveat"]

    def test_an_unlinked_report_is_answered_in_operation_order(self, round_trip_report):
        # Op 5 loses its row, so the device operation sequences disagree.
        registry, handle = round_trip_report(rows=_ROUND_TRIP_ROWS[:-1])

        result = linking.layout_round_trips(registry, handle)

        assert result["operation_link"]["status"] != "linked"
        assert [
            trip["operations"][0]["operation_id"] for trip in result["round_trips"]
        ] == [2, 4]
        assert linking.ROUND_TRIPS_UNLINKED_CAVEAT in result["caveat"]
