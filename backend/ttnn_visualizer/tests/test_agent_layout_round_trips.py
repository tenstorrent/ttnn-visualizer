# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Chains of layout and memory moves that undo themselves: `layout_round_trips`. #2174

The search over pure inputs first, then the tool over a memory report database. The
linked answer, with device time, is in `test_agent_linking.py`.
"""

import pytest
from ttnn_visualizer.agent import linking, operations, server
from ttnn_visualizer.agent.layout_round_trips import (
    MAX_ROUND_TRIP_MOVES,
    TensorState,
    enum_suffix,
    find_round_trips,
    identity_move_ids,
    in_place_writers,
    is_layout_move,
    move_operation_ids,
    readers_of_moved_tensors,
    tensor_state,
)
from ttnn_visualizer.queries import DatabaseQueries
from ttnn_visualizer.tests.memory_report_db import load_memory_report

_DRAM = TensorState("ROW_MAJOR", "DRAM", "INTERLEAVED")
_TILED = TensorState("TILE", "DRAM", "INTERLEAVED")
_SHARDED = TensorState("TILE", "L1", "HEIGHT_SHARDED")
_TILED_L1 = TensorState("TILE", "L1", "INTERLEAVED")


def _chain(states, moves=None):
    """Moves 1..n in a line, move i reading tensor 10+i-1 and writing 10+i."""
    count = len(states) - 1
    operation_ids = list(moves or range(1, count + 1))
    inputs = {
        operation_id: [9 + index] for index, operation_id in enumerate(operation_ids, 1)
    }
    outputs = {
        operation_id: [10 + index]
        for index, operation_id in enumerate(operation_ids, 1)
    }
    state_by_tensor = {9 + index: state for index, state in enumerate(states, 1)}
    return operation_ids, inputs, outputs, state_by_tensor


def _at(*buffers):
    """A storage location: a (device, address, buffer type) per device holding it."""
    return frozenset(buffers)


def _trips(states):
    return [trip.operation_ids for trip in find_round_trips(*_chain(states))]


class TestNames:
    @pytest.mark.parametrize(
        "name",
        ["ttnn.to_layout", "ttnn::tilize", "TTNN.UNTILIZE", "ttnn.reshard", "move"],
    )
    def test_a_move_is_recognised_with_or_without_its_prefix(self, name):
        assert is_layout_move(name)

    @pytest.mark.parametrize(
        "name", ["ttnn.typecast", "ttnn.to_dtype", "ttnn.matmul", "ttnn.moved", None]
    )
    def test_anything_else_is_not_a_move(self, name):
        assert not is_layout_move(name)

    @pytest.mark.parametrize("value", ["Layout.TILE", "Layout::TILE", "TILE", "tile"])
    def test_each_spelling_of_a_layout_reads_the_same(self, value):
        assert enum_suffix(value) == "TILE"

    def test_the_memory_layout_comes_from_the_parsed_memory_config(self):
        state = tensor_state(
            "Layout.TILE",
            "L1",
            {"memory_layout": "TensorMemoryLayout::HEIGHT_SHARDED", "shard_spec": {}},
        )

        assert state == _SHARDED

    def test_an_unparsed_memory_config_leaves_the_memory_layout_unknown(self):
        assert tensor_state("Layout.TILE", None, None) == TensorState(
            "TILE", None, None
        )


class TestFindRoundTrips:
    def test_a_tilize_undone_by_an_untilize_is_one(self):
        assert _trips([_DRAM, _TILED, _DRAM]) == [[1, 2]]

    @pytest.mark.parametrize(
        "through",
        [
            TensorState("TILE", "DRAM", "INTERLEAVED"),
            TensorState("ROW_MAJOR", "L1", "INTERLEAVED"),
            TensorState("ROW_MAJOR", "DRAM", "HEIGHT_SHARDED"),
        ],
        ids=["layout", "buffer_type", "memory_layout"],
    )
    def test_each_field_alone_is_an_excursion(self, through):
        assert _trips([_DRAM, through, _DRAM]) == [[1, 2]]

    def test_a_shard_and_unshard_is_one(self):
        assert _trips([_TILED, _SHARDED, _TILED]) == [[1, 2]]

    def test_three_moves_through_l1_are_one(self):
        assert _trips([_DRAM, _TILED, _TILED_L1, _DRAM]) == [[1, 2, 3]]

    def test_a_chain_that_does_not_return_is_none(self):
        assert _trips([_DRAM, _TILED, _SHARDED]) == []

    def test_moves_that_change_nothing_seen_are_not_a_round_trip(self):
        # Two reshards whose shard specs the state cannot see.
        assert _trips([_SHARDED, _SHARDED, _SHARDED]) == []

    def test_a_move_that_changes_nothing_seen_does_not_start_the_trip_after_it(self):
        # A to_memory_config whose shard spec change the state cannot see, then a
        # tilize and an untilize: the round trip is the last two.
        assert _trips([_DRAM, _DRAM, _TILED, _DRAM]) == [[2, 3]]

    def test_a_field_one_side_lacks_is_no_excursion(self):
        # Only the memory layout differs in between, and the ends have none.
        unparsed = TensorState("TILE", "DRAM", None)

        assert _trips([unparsed, _TILED, unparsed]) == []

    def test_a_known_field_that_differs_is_an_excursion_beside_missing_ones(self):
        # A host tensor has no buffer type or memory layout, but its layout is known.
        host_rows = TensorState("ROW_MAJOR", None, None)
        host_tiles = TensorState("TILE", None, None)

        assert _trips([host_rows, host_tiles, host_rows]) == [[1, 2]]

    def test_a_round_trip_is_the_shortest_chain_that_returns(self):
        # Tilize, untilize, tilize: one round trip and a move left over, which
        # starts nothing because its output never comes back.
        assert _trips([_DRAM, _TILED, _DRAM, _TILED]) == [[1, 2]]

    def test_back_to_back_round_trips_are_both_listed(self):
        assert _trips([_DRAM, _TILED, _DRAM, _SHARDED, _DRAM]) == [[1, 2], [3, 4]]

    def test_a_trip_is_not_listed_again_from_its_second_move(self):
        # From move 2, TILED -> DRAM -> TILED would be a round trip of its own.
        assert _trips([_DRAM, _TILED, _DRAM, _TILED, _DRAM]) == [[1, 2], [3, 4]]

    def test_a_chain_longer_than_the_bound_is_not_found(self):
        states = [_DRAM] + [_TILED] * MAX_ROUND_TRIP_MOVES + [_DRAM]

        assert _trips(states) == []

    def test_a_chain_at_the_bound_is_found(self):
        states = [_DRAM] + [_TILED] * (MAX_ROUND_TRIP_MOVES - 1) + [_DRAM]

        assert _trips(states) == [list(range(1, MAX_ROUND_TRIP_MOVES + 1))]

    def test_each_branch_of_a_fan_is_searched(self):
        # Move 1 tilizes tensor 10 into 11, which moves 2 and 3 both read: 2
        # untilizes it back, 3 shards it and never returns.
        inputs = {1: [10], 2: [11], 3: [11]}
        outputs = {1: [11], 2: [12], 3: [13]}
        states = {10: _DRAM, 11: _TILED, 12: _DRAM, 13: _SHARDED}

        trips = find_round_trips([1, 2, 3], inputs, outputs, states)

        assert [trip.operation_ids for trip in trips] == [[1, 2]]
        assert trips[0].tensor_ids == [10, 11, 12]
        assert trips[0].states == [_DRAM, _TILED, _DRAM]

    def test_a_tensor_written_in_place_between_two_moves_ends_the_chain(self):
        # Move 1 tilizes 10 into 11, op 2 is an in-place softmax on 11, and move 3
        # untilizes 11 into 12: the tensor that comes back is not the one that left.
        inputs = {1: [10], 2: [11], 3: [11]}
        outputs = {1: [11], 2: [11], 3: [12]}
        states = {10: _DRAM, 11: _TILED, 12: _DRAM}

        assert find_round_trips([1, 3], inputs, outputs, states) == []

    def test_a_layout_call_handing_back_its_input_is_no_write(self):
        # Move 1 tilizes 10 into 11, op 2 is a `to_layout` already in that layout
        # that hands 11 back, and move 3 untilizes 11 into 12.
        names = {1: "ttnn.tilize", 2: "ttnn.to_layout", 3: "ttnn.untilize"}
        inputs = {1: [10], 2: [11], 3: [11]}
        outputs = {1: [11], 2: [11], 3: [12]}
        states = {10: _DRAM, 11: _TILED, 12: _DRAM}
        identity = identity_move_ids(names, inputs, outputs)

        trips = find_round_trips([1, 3], inputs, outputs, states, None, identity)

        assert identity == {2}
        assert [trip.operation_ids for trip in trips] == [[1, 3]]

    def test_only_a_layout_move_handing_back_its_input_is_an_identity(self):
        # Op 2 is an in-place softmax writing 11 and op 3 a tilize to a new tensor.
        names = {2: "ttnn.softmax_in_place", 3: "ttnn.tilize"}
        inputs = {2: [11], 3: [11]}
        outputs = {2: [11], 3: [12]}

        assert identity_move_ids(names, inputs, outputs) == set()

    def test_a_write_after_the_tensor_is_read_on_does_not(self):
        # The in-place op 3 runs after move 2 has untilized 11, so it changes
        # nothing the round trip carried.
        inputs = {1: [10], 2: [11], 3: [11]}
        outputs = {1: [11], 2: [12], 3: [11]}
        states = {10: _DRAM, 11: _TILED, 12: _DRAM}

        trips = find_round_trips([1, 2], inputs, outputs, states)

        assert [trip.operation_ids for trip in trips] == [[1, 2]]

    def test_a_new_tensor_written_into_a_moved_one_ends_the_chain(self):
        # Op 2 is `multiply_` reading 11 and writing 21 into 11's buffer, and move 3
        # untilizes 11 after it: no operation lists 11 as an output.
        inputs = {1: [10], 2: [11, 30], 3: [11]}
        outputs = {1: [11], 2: [21], 3: [12]}
        states = {10: _DRAM, 11: _TILED, 12: _DRAM}
        locations = {
            11: _at((0, 4096, "DRAM")),
            21: _at((0, 4096, "DRAM")),
            30: _at((0, 8192, "DRAM")),
        }

        writers = in_place_writers(
            readers_of_moved_tensors([1, 3], inputs, outputs), outputs, locations
        )

        assert writers == {11: [2]}
        assert find_round_trips([1, 3], inputs, outputs, states, writers) == []

    @pytest.mark.parametrize(
        "output_location",
        [(0, 8192, "DRAM"), (1, 4096, "DRAM"), (0, 4096, "L1"), None],
        ids=["another_address", "another_device", "another_buffer_type", "no_address"],
    )
    def test_a_reader_writing_elsewhere_writes_nothing_in_place(self, output_location):
        outputs = {1: [11], 2: [21], 3: [12]}
        locations = {11: _at((0, 4096, "DRAM"))}
        if output_location is not None:
            locations[21] = _at(output_location)

        assert in_place_writers({11: [2]}, outputs, locations) == {}

    def test_a_moved_tensor_with_no_address_has_no_in_place_writer(self):
        outputs = {2: [21]}

        assert in_place_writers({11: [2]}, outputs, {21: _at((0, 4096, "DRAM"))}) == {}

    def test_sharing_one_device_buffer_of_a_mesh_tensor_is_a_write(self):
        outputs = {2: [21]}
        locations = {
            11: _at((0, 4096, "DRAM"), (1, 4096, "DRAM")),
            21: _at((1, 4096, "DRAM"), (2, 4096, "DRAM")),
        }

        assert in_place_writers({11: [2]}, outputs, locations) == {11: [2]}

    def test_mesh_tensors_on_other_buffers_share_nothing(self):
        outputs = {2: [21]}
        locations = {
            11: _at((0, 4096, "DRAM"), (1, 4096, "DRAM")),
            21: _at((0, 8192, "DRAM"), (1, 8192, "DRAM")),
        }

        assert in_place_writers({11: [2]}, outputs, locations) == {}

    def test_a_device_tensor_with_no_address_counts_every_reader_writing(self):
        # Op 2 writes 21 from 11; op 3 hands 11 back, as `to_layout` does for a
        # tensor already in the layout asked for.
        outputs = {2: [21], 3: [11]}

        writers = in_place_writers({11: [2, 3]}, outputs, {}, unlocated={11})

        assert writers == {11: [2]}

    def test_only_operations_other_than_moves_are_readers(self):
        # Move 2 and op 3 both read move 1's output 11; op 3 also reads 40, which
        # no move wrote.
        inputs = {1: [10], 2: [11], 3: [11, 40]}
        outputs = {1: [11], 2: [12], 3: [13]}

        assert readers_of_moved_tensors([1, 2], inputs, outputs) == {11: [3]}

    def test_a_tensor_with_no_state_ends_the_chain(self):
        operation_ids, inputs, outputs, states = _chain([_DRAM, _TILED, _DRAM])
        del states[11]

        assert find_round_trips(operation_ids, inputs, outputs, states) == []


class TestDiffersFrom:
    def test_a_known_field_read_differently_differs(self):
        assert _TILED.differs_from(_DRAM)

    def test_a_field_either_side_lacks_does_not(self):
        assert not TensorState("TILE", "DRAM", None).differs_from(_TILED)
        assert not _TILED.differs_from(TensorState(None, None, None))

    def test_the_same_state_does_not(self):
        assert not _TILED.differs_from(_TILED)


class TestMoveOperationIds:
    def test_only_single_tensor_moves_to_a_new_tensor_are_moves(self):
        names = {
            1: "ttnn.to_layout",
            2: "ttnn.to_memory_config",
            3: "ttnn.to_layout",
            4: "ttnn.matmul",
            5: "ttnn::deallocate",
            6: "ttnn.untilize",
        }
        inputs = {1: [10], 2: [11], 3: [12, 13], 4: [14], 6: [16]}
        outputs = {1: [20], 2: [11], 3: [22], 4: [24], 6: [26]}

        # 2 hands back its input, 3 reads two tensors, 4 is no move, 5 is a
        # deallocate.
        assert move_operation_ids(names, names.keys(), inputs, outputs) == [1, 6]


_SCHEMA = """
CREATE TABLE operations (operation_id int UNIQUE, name text, duration float);
CREATE TABLE tensors (
    tensor_id int UNIQUE, shape text, dtype text, layout text, memory_config text,
    device_id int, address int, buffer_type text
);
CREATE TABLE input_tensors (operation_id int, input_index int, tensor_id int);
CREATE TABLE output_tensors (operation_id int, output_index int, tensor_id int);
"""

_INTERLEAVED_DRAM = (
    "MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,"
    "buffer_type=BufferType::DRAM,shard_spec=std::nullopt)"
)
_HEIGHT_SHARDED_L1 = (
    "MemoryConfig(memory_layout=TensorMemoryLayout::HEIGHT_SHARDED,"
    "buffer_type=BufferType::L1,shard_spec=std::nullopt)"
)


def _tensor(tensor_id, layout, memory_config):
    return (
        "tensors",
        (tensor_id, "Shape([1, 32])", "DataType.BFLOAT16", layout, memory_config, 0)
        + (None, None),
    )


_RANKED_SCHEMA = """
CREATE TABLE operations (
    operation_id int, name text, duration float, rank int NOT NULL DEFAULT 0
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


def _stored_tensor(tensor_id, layout, address):
    """A DRAM tensor with a buffer at `address` on device 0."""
    return (
        "tensors",
        (tensor_id, "Shape([1, 32])", "DataType.BFLOAT16", layout, _INTERLEAVED_DRAM)
        + (0, address, "BufferType.DRAM"),
    )


_MESH_SCHEMA = _SCHEMA + """
CREATE TABLE device_tensors (tensor_id int, device_id int, address int);
"""


def _mesh_tensor(tensor_id, layout, *device_addresses):
    """A DRAM tensor `tensors` gives no address, with one `device_tensors` row per
    (device, address), as on a non-owned MeshBuffer."""
    return [_tensor(tensor_id, layout, _INTERLEAVED_DRAM)] + [
        ("device_tensors", (tensor_id, device_id, address))
        for device_id, address in device_addresses
    ]


def _ranked_tensor(tensor_id, layout, rank):
    table, values = _tensor(tensor_id, layout, _INTERLEAVED_DRAM)
    return table, values + (rank,)


# Tensor 10 is handed to the model: nothing produces it, so no edge reaches op 1.
# Op 1 tilizes it, op 2 untilizes it back; op 3 shards that, op 4 adds, and op 5
# unshards the sum, which is not a round trip because op 4 sits between.
_ROUND_TRIP_ROWS = [
    ("operations", (1, "ttnn.to_layout", 0.1)),
    ("operations", (2, "ttnn::to_layout", 0.1)),
    ("operations", (3, "ttnn.interleaved_to_sharded", 0.1)),
    ("operations", (4, "ttnn.add", 0.1)),
    ("operations", (5, "ttnn.sharded_to_interleaved", 0.1)),
    _tensor(10, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
    _tensor(11, "Layout::TILE", _INTERLEAVED_DRAM),
    _tensor(12, "ROW_MAJOR", _INTERLEAVED_DRAM),
    _tensor(13, "Layout.ROW_MAJOR", _HEIGHT_SHARDED_L1),
    _tensor(14, "Layout.ROW_MAJOR", _HEIGHT_SHARDED_L1),
    _tensor(15, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
    ("input_tensors", (1, 0, 10)),
    ("output_tensors", (1, 0, 11)),
    ("input_tensors", (2, 0, 11)),
    ("output_tensors", (2, 0, 12)),
    ("input_tensors", (3, 0, 12)),
    ("output_tensors", (3, 0, 13)),
    ("input_tensors", (4, 0, 13)),
    ("output_tensors", (4, 0, 14)),
    ("input_tensors", (5, 0, 14)),
    ("output_tensors", (5, 0, 15)),
]


@pytest.fixture
def round_trip_report(tmp_path):
    return load_memory_report(tmp_path, _SCHEMA, _ROUND_TRIP_ROWS)


class TestLayoutRoundTripsTool:
    def test_it_finds_a_round_trip_from_a_tensor_nothing_produced(
        self, round_trip_report
    ):
        registry, handle = round_trip_report

        result = linking.layout_round_trips(registry, handle)

        assert result["round_trip_count"] == 1
        assert result["move_operation_count"] == 4
        (trip,) = result["round_trips"]
        assert [operation["operation_id"] for operation in trip["operations"]] == [1, 2]
        assert trip["tensor_ids"] == [10, 11, 12]
        assert trip["from_state"] == {
            "layout": "ROW_MAJOR",
            "buffer_type": "DRAM",
            "memory_layout": "INTERLEAVED",
        }
        assert trip["through_states"] == [
            {"layout": "TILE", "buffer_type": "DRAM", "memory_layout": "INTERLEAVED"}
        ]

    def test_unlinked_it_gives_no_time_and_says_why(self, round_trip_report):
        registry, handle = round_trip_report

        result = linking.layout_round_trips(registry, handle)

        assert "device_time_total" not in result
        assert "device_time" not in result["round_trips"][0]
        assert "device_time" not in result["round_trips"][0]["operations"][0]
        assert linking.ROUND_TRIPS_UNLINKED_CAVEAT in result["caveat"]
        assert linking.ROUND_TRIP_SHARD_SPEC_CAVEAT in result["caveat"]
        assert result["operation_link"]["status"] != "linked"

    @pytest.fixture
    def two_trip_report(self, tmp_path):
        rows = list(_ROUND_TRIP_ROWS)
        # A second round trip: op 6 tilizes op 5's output and op 7 untilizes it.
        rows += [
            ("operations", (6, "ttnn.tilize", 0.1)),
            ("operations", (7, "ttnn.untilize", 0.1)),
            _tensor(16, "Layout.TILE", _INTERLEAVED_DRAM),
            _tensor(17, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            ("input_tensors", (6, 0, 15)),
            ("output_tensors", (6, 0, 16)),
            ("input_tensors", (7, 0, 16)),
            ("output_tensors", (7, 0, 17)),
        ]
        return load_memory_report(tmp_path, _SCHEMA, rows)

    def test_the_limit_caps_the_page_but_not_the_count(self, two_trip_report):
        registry, handle = two_trip_report

        result = linking.layout_round_trips(registry, handle, limit=1)

        assert result["round_trip_count"] == 2
        assert result["offset"] == 0
        assert result["returned"] == 1
        assert result["next_offset"] == 1
        assert result["round_trips"][0]["operations"][0]["operation_id"] == 1

    def test_the_next_offset_reaches_the_later_trips(self, two_trip_report):
        registry, handle = two_trip_report

        result = linking.layout_round_trips(registry, handle, limit=1, offset=1)

        assert result["offset"] == 1
        assert result["returned"] == 1
        assert result["next_offset"] is None
        assert result["round_trips"][0]["operations"][0]["operation_id"] == 6

    @pytest.mark.parametrize(
        "arguments", [{"limit": "abc"}, {"offset": -1}, {"offset": 1.5}]
    )
    def test_a_bad_page_is_refused_before_anything_is_read(
        self, round_trip_report, monkeypatch, arguments
    ):
        registry, handle = round_trip_report

        def unread(*_args, **_kwargs):
            raise AssertionError("read before the arguments were checked")

        monkeypatch.setattr(operations, "profiler_db", unread)

        with pytest.raises(ValueError):
            linking.layout_round_trips(registry, handle, **arguments)

    def test_a_move_with_no_edge_is_counted(self, tmp_path):
        rows = list(_ROUND_TRIP_ROWS)
        # Op 6 tilizes a tensor nothing produced into one nothing reads.
        rows += [
            ("operations", (6, "ttnn.tilize", 0.1)),
            _tensor(16, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            _tensor(17, "Layout.TILE", _INTERLEAVED_DRAM),
            ("input_tensors", (6, 0, 16)),
            ("output_tensors", (6, 0, 17)),
        ]
        registry, handle = load_memory_report(tmp_path, _SCHEMA, rows)

        result = linking.layout_round_trips(registry, handle)

        assert result["move_operation_count"] == 5
        assert result["round_trip_count"] == 1

    def test_an_in_place_operation_between_two_moves_ends_the_trip(self, tmp_path):
        # An in-place softmax, which is no move, rewrites tensor 11 between the
        # tilize and the untilize: the search has to see every operation's writes.
        rows = [
            ("operations", (1, "ttnn.tilize", 0.1)),
            ("operations", (2, "ttnn.softmax_in_place", 0.1)),
            ("operations", (3, "ttnn.untilize", 0.1)),
            _tensor(10, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            _tensor(11, "Layout.TILE", _INTERLEAVED_DRAM),
            _tensor(12, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            ("input_tensors", (1, 0, 10)),
            ("output_tensors", (1, 0, 11)),
            ("input_tensors", (2, 0, 11)),
            ("output_tensors", (2, 0, 11)),
            ("input_tensors", (3, 0, 11)),
            ("output_tensors", (3, 0, 12)),
        ]
        registry, handle = load_memory_report(tmp_path, _SCHEMA, rows)

        result = linking.layout_round_trips(registry, handle)

        assert result["move_operation_count"] == 2
        assert result["round_trip_count"] == 0

    def test_a_layout_call_handing_back_its_input_keeps_the_trip(self, tmp_path):
        rows = [
            ("operations", (1, "ttnn.tilize", 0.1)),
            ("operations", (2, "ttnn.to_layout", 0.1)),
            ("operations", (3, "ttnn.untilize", 0.1)),
            _tensor(10, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            _tensor(11, "Layout.TILE", _INTERLEAVED_DRAM),
            _tensor(12, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            ("input_tensors", (1, 0, 10)),
            ("output_tensors", (1, 0, 11)),
            ("input_tensors", (2, 0, 11)),
            ("output_tensors", (2, 0, 11)),
            ("input_tensors", (3, 0, 11)),
            ("output_tensors", (3, 0, 12)),
        ]
        registry, handle = load_memory_report(tmp_path, _SCHEMA, rows)

        result = linking.layout_round_trips(registry, handle)

        assert result["move_operation_count"] == 2
        assert result["round_trip_count"] == 1
        assert [
            operation["operation_id"]
            for operation in result["round_trips"][0]["operations"]
        ] == [1, 3]

    def test_a_new_tensor_written_at_a_moved_ones_address_ends_the_trip(self, tmp_path):
        # As a MoE capture records `ttnn.multiply_(a, b)`: op 2 reads 11 and 20 and
        # writes 21 at 11's address, and the untilize then reads 11 again.
        rows = [
            ("operations", (1, "ttnn.tilize", 0.1)),
            ("operations", (2, "ttnn.multiply_", 0.1)),
            ("operations", (3, "ttnn.untilize", 0.1)),
            _tensor(10, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            _stored_tensor(11, "Layout.TILE", 4096),
            _stored_tensor(20, "Layout.TILE", 8192),
            _stored_tensor(21, "Layout.TILE", 4096),
            _tensor(12, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            ("input_tensors", (1, 0, 10)),
            ("output_tensors", (1, 0, 11)),
            ("input_tensors", (2, 0, 11)),
            ("input_tensors", (2, 1, 20)),
            ("output_tensors", (2, 0, 21)),
            ("input_tensors", (3, 0, 11)),
            ("output_tensors", (3, 0, 12)),
        ]
        registry, handle = load_memory_report(tmp_path, _SCHEMA, rows)

        result = linking.layout_round_trips(registry, handle)

        assert result["move_operation_count"] == 2
        assert result["round_trip_count"] == 0

    def test_a_reader_writing_a_new_buffer_keeps_the_trip(self, tmp_path):
        # The same, but op 2 writes 21 at its own address, so 11 is unchanged.
        rows = [
            ("operations", (1, "ttnn.tilize", 0.1)),
            ("operations", (2, "ttnn.multiply", 0.1)),
            ("operations", (3, "ttnn.untilize", 0.1)),
            _tensor(10, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            _stored_tensor(11, "Layout.TILE", 4096),
            _stored_tensor(21, "Layout.TILE", 12288),
            _tensor(12, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            ("input_tensors", (1, 0, 10)),
            ("output_tensors", (1, 0, 11)),
            ("input_tensors", (2, 0, 11)),
            ("output_tensors", (2, 0, 21)),
            ("input_tensors", (3, 0, 11)),
            ("output_tensors", (3, 0, 12)),
        ]
        registry, handle = load_memory_report(tmp_path, _SCHEMA, rows)

        result = linking.layout_round_trips(registry, handle)

        assert result["round_trip_count"] == 1

    def _multiply_between_moves(self, tensor_rows):
        """Tilize 10 into 11, `multiply_` reading 11 and writing 21, then untilize 11:
        the rows naming 11 and 21 come from `tensor_rows`."""
        return [
            ("operations", (1, "ttnn.tilize", 0.1)),
            ("operations", (2, "ttnn.multiply_", 0.1)),
            ("operations", (3, "ttnn.untilize", 0.1)),
            _tensor(10, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            *tensor_rows,
            _tensor(12, "Layout.ROW_MAJOR", _INTERLEAVED_DRAM),
            ("input_tensors", (1, 0, 10)),
            ("output_tensors", (1, 0, 11)),
            ("input_tensors", (2, 0, 11)),
            ("output_tensors", (2, 0, 21)),
            ("input_tensors", (3, 0, 11)),
            ("output_tensors", (3, 0, 12)),
        ]

    def test_a_mesh_tensor_written_in_place_on_its_devices_ends_the_trip(
        self, tmp_path
    ):
        rows = self._multiply_between_moves(
            _mesh_tensor(11, "Layout.TILE", (0, 4096), (1, 4096))
            + _mesh_tensor(21, "Layout.TILE", (0, 4096), (1, 4096))
        )
        registry, handle = load_memory_report(tmp_path, _MESH_SCHEMA, rows)

        result = linking.layout_round_trips(registry, handle)

        assert result["move_operation_count"] == 2
        assert result["round_trip_count"] == 0

    def test_a_mesh_tensor_written_to_other_buffers_keeps_the_trip(self, tmp_path):
        rows = self._multiply_between_moves(
            _mesh_tensor(11, "Layout.TILE", (0, 4096), (1, 4096))
            + _mesh_tensor(21, "Layout.TILE", (0, 8192), (1, 8192))
        )
        registry, handle = load_memory_report(tmp_path, _MESH_SCHEMA, rows)

        result = linking.layout_round_trips(registry, handle)

        assert result["round_trip_count"] == 1

    def test_a_device_tensor_with_no_address_anywhere_ends_the_trip(self, tmp_path):
        # Neither `tensors` nor `device_tensors` places 11, so whether `multiply_`
        # wrote into it can't be told.
        rows = self._multiply_between_moves(
            [
                _tensor(11, "Layout.TILE", _INTERLEAVED_DRAM),
                _tensor(21, "Layout.TILE", _INTERLEAVED_DRAM),
            ]
        )
        registry, handle = load_memory_report(tmp_path, _MESH_SCHEMA, rows)

        result = linking.layout_round_trips(registry, handle)

        assert result["round_trip_count"] == 0

    def test_device_tensors_is_read_only_when_a_tensor_has_no_address(
        self, tmp_path, monkeypatch
    ):
        passes = []
        read = DatabaseQueries.iter_device_tensor_locations

        def recorded(queries, filters=None):
            passes.append(filters)
            return read(queries, filters)

        monkeypatch.setattr(DatabaseQueries, "iter_device_tensor_locations", recorded)
        rows = [
            ("operations", (1, "ttnn.tilize", 0.1)),
            ("operations", (2, "ttnn.untilize", 0.1)),
            _stored_tensor(10, "Layout.ROW_MAJOR", 4096),
            _stored_tensor(11, "Layout.TILE", 8192),
            _stored_tensor(12, "Layout.ROW_MAJOR", 12288),
            ("input_tensors", (1, 0, 10)),
            ("output_tensors", (1, 0, 11)),
            ("input_tensors", (2, 0, 11)),
            ("output_tensors", (2, 0, 12)),
        ]
        registry, handle = load_memory_report(tmp_path, _MESH_SCHEMA, rows)

        assert linking.layout_round_trips(registry, handle)["round_trip_count"] == 1
        assert passes == []

    def test_a_mesh_is_read_in_one_pass_over_device_tensors(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(operations, "IDS_PER_READ", 1)
        passes = []
        read = DatabaseQueries.iter_device_tensor_locations

        def recorded(queries, filters=None):
            passes.append(filters)
            return read(queries, filters)

        monkeypatch.setattr(DatabaseQueries, "iter_device_tensor_locations", recorded)
        rows = self._multiply_between_moves(
            _mesh_tensor(11, "Layout.TILE", (0, 4096), (1, 4096))
            + _mesh_tensor(21, "Layout.TILE", (0, 4096), (1, 4096))
        )
        registry, handle = load_memory_report(tmp_path, _MESH_SCHEMA, rows)

        assert linking.layout_round_trips(registry, handle)["round_trip_count"] == 0
        assert passes == [{}]

    @pytest.fixture
    def tensor_reads(self, monkeypatch):
        """The ids each read of the moves' tensors binds."""
        reads = []
        read = DatabaseQueries.query_tensor_storage

        def recorded(queries, filters=None):
            reads.append(list(filters["tensor_id"]))
            return read(queries, filters)

        monkeypatch.setattr(DatabaseQueries, "query_tensor_storage", recorded)
        return reads

    def test_tensor_states_are_read_in_batches(
        self, round_trip_report, monkeypatch, tensor_reads
    ):
        monkeypatch.setattr(operations, "IDS_PER_READ", 1)
        registry, handle = round_trip_report

        result = linking.layout_round_trips(registry, handle)

        assert result["round_trip_count"] == 1
        assert result["round_trips"][0]["tensor_ids"] == [10, 11, 12]
        # Moves 1, 2, 3 and 5 read and write these, one id a read.
        assert tensor_reads == [[10], [11], [12], [13], [14], [15]]

    def test_the_round_trips_are_found_once_per_handle(
        self, round_trip_report, tensor_reads
    ):
        registry, handle = round_trip_report

        first = linking.layout_round_trips(registry, handle)
        reads = len(tensor_reads)
        second = linking.layout_round_trips(registry, handle, limit=1)

        assert reads == 1
        assert len(tensor_reads) == reads
        assert second["round_trips"] == first["round_trips"]

    def test_each_rank_is_searched_and_kept_on_its_own(self, tmp_path):
        # Both ranks tilize tensor 10 into 11 and untilize it into 12, but only
        # rank 0's tensor 11 is tiled, so only rank 0 holds a round trip. A read
        # that leaked one rank's tensors into the other, or a search kept for the
        # handle alone, would answer both ranks alike.
        rows = []
        for rank, middle_layout in ((0, "Layout.TILE"), (1, "Layout.ROW_MAJOR")):
            rows += [
                ("operations", (1, "ttnn.tilize", 0.1, rank)),
                ("operations", (2, "ttnn.untilize", 0.1, rank)),
                _ranked_tensor(10, "Layout.ROW_MAJOR", rank),
                _ranked_tensor(11, middle_layout, rank),
                _ranked_tensor(12, "Layout.ROW_MAJOR", rank),
                ("input_tensors", (1, 0, 10, rank)),
                ("output_tensors", (1, 0, 11, rank)),
                ("input_tensors", (2, 0, 11, rank)),
                ("output_tensors", (2, 0, 12, rank)),
            ]
        registry, handle = load_memory_report(tmp_path, _RANKED_SCHEMA, rows)

        counts = [
            linking.layout_round_trips(registry, handle, rank=rank)["round_trip_count"]
            for rank in (0, 1, 0)
        ]

        assert counts == [1, 0, 1]

    def test_a_report_with_no_edges_says_so(self, tmp_path):
        registry, handle = load_memory_report(
            tmp_path, _SCHEMA, [("operations", (1, "ttnn.to_layout", 0.1))]
        )

        result = linking.layout_round_trips(registry, handle)

        assert result["round_trip_count"] == 0
        assert "no tensor edge" in result["caveat"]

    def test_it_is_served_with_an_operation_link_template(self, round_trip_report):
        registry, handle = round_trip_report
        tool = server._tool_table(registry)["layout_round_trips"]

        result = tool["handler"]({"handle": handle})

        assert "{operation_id}" in result["app_link_template"]
