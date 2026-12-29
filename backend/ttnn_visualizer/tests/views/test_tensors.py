# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
API tests for tensor endpoints.
"""

from http import HTTPStatus
from operator import itemgetter

import pytest
from ttnn_visualizer.tests.report_schemas import (
    SCHEMA_V2,
    SCHEMA_V2_WITH_LIFETIME,
    SCHEMA_V3_5,
    TENSOR_LIFETIME_UNRANKED,
)

# ---------------------------------------------------------------------------
# Shared inserts
# ---------------------------------------------------------------------------

_BASE_INSERTS = """
INSERT INTO operations VALUES (1, 'op_a', 1.0);
INSERT INTO tensors VALUES (10, '(2, 4)', 'bfloat16', 'TILE', '{}', 0, 200, 0);
INSERT INTO tensors VALUES (20, '(1,)', 'float32', 'ROW_MAJOR', '{}', 0, 300, 0);
INSERT INTO output_tensors VALUES (1, 0, 10);
INSERT INTO input_tensors VALUES (1, 0, 20);
INSERT INTO buffers VALUES (1, 0, 200, 512, 0, NULL);
INSERT INTO buffers VALUES (1, 0, 300, 256, 0, NULL);
"""

# All lifetime fields populated for tensor 10.
_FULL_LIFETIME_INSERT = """
INSERT INTO tensor_lifetime VALUES (10, 1, 3, 5, 'model.py', 42, 'train.py', 99);
"""

# Only producer_operation_id set for tensor 20; every other field is NULL.
_PARTIAL_LIFETIME_INSERT = """
INSERT INTO tensor_lifetime VALUES (20, 1, NULL, NULL, NULL, NULL, NULL, NULL);
"""

# ---------------------------------------------------------------------------
# /api/tensors — list endpoint
# ---------------------------------------------------------------------------


def test_tensors_list_no_lifetime_table_returns_null_lifetime(client, make_report):
    """Older databases without tensor_lifetime should return lifetime: null."""
    instance_id = make_report(_BASE_INSERTS, SCHEMA_V2)

    response = client.get("/api/tensors", query_string={"instanceId": instance_id})
    assert response.status_code == HTTPStatus.OK

    data = response.get_json()
    assert isinstance(data, list)
    assert len(data) == 2

    for tensor in data:
        assert "lifetime" in tensor
        assert tensor["lifetime"] is None


def test_tensors_list_with_full_lifetime(client, make_report):
    """Tensors with a tensor_lifetime row should include a populated lifetime object."""
    instance_id = make_report(
        _BASE_INSERTS + _FULL_LIFETIME_INSERT, SCHEMA_V2_WITH_LIFETIME
    )

    response = client.get("/api/tensors", query_string={"instanceId": instance_id})
    assert response.status_code == HTTPStatus.OK

    data = response.get_json()
    tensor_map = {t["id"]: t for t in data}

    # Tensor 10 has a full lifetime row.
    t10 = tensor_map[10]
    assert t10["lifetime"] is not None
    assert t10["lifetime"]["producer_operation_id"] == 1
    assert t10["lifetime"]["last_use_operation_id"] == 3
    assert t10["lifetime"]["deallocate_operation_id"] == 5
    assert t10["lifetime"]["producer_source_file"] == "model.py"
    assert t10["lifetime"]["producer_source_line"] == 42
    assert t10["lifetime"]["last_use_source_file"] == "train.py"
    assert t10["lifetime"]["last_use_source_line"] == 99

    # tensor_id must not appear inside the nested lifetime object.
    assert "tensor_id" not in t10["lifetime"]

    # Tensor 20 has no lifetime row — lifetime must be null even though the
    # table exists, to avoid sending empty objects in large responses.
    t20 = tensor_map[20]
    assert t20["lifetime"] is None


def test_tensors_list_partial_lifetime_fields_are_nullable(client, make_report):
    """A tensor_lifetime row with some NULL fields is serialised with None values."""
    instance_id = make_report(
        _BASE_INSERTS + _PARTIAL_LIFETIME_INSERT, SCHEMA_V2_WITH_LIFETIME
    )

    response = client.get("/api/tensors", query_string={"instanceId": instance_id})
    assert response.status_code == HTTPStatus.OK

    data = response.get_json()
    tensor_map = {t["id"]: t for t in data}

    t20 = tensor_map[20]
    assert t20["lifetime"] is not None
    assert t20["lifetime"]["producer_operation_id"] == 1
    assert t20["lifetime"]["last_use_operation_id"] is None
    assert t20["lifetime"]["deallocate_operation_id"] is None
    assert t20["lifetime"]["producer_source_file"] is None
    assert t20["lifetime"]["producer_source_line"] is None
    assert t20["lifetime"]["last_use_source_file"] is None
    assert t20["lifetime"]["last_use_source_line"] is None

    # Tensor 10 has no lifetime row at all — lifetime must be null.
    t10 = tensor_map[10]
    assert t10["lifetime"] is None


# Tensors 1 and 2 exist on both ranks, where operation 1 reads tensor 1 and writes
# tensor 2. Only rank 0 recorded a lifetime for tensor 2.
_TWO_RANK_LIFETIME_INSERTS = """
INSERT INTO operations (operation_id, name, duration, rank)
VALUES (1, 'ttnn::relu', 1.0, 0), (1, 'ttnn::relu', 1.0, 1);
INSERT INTO tensors
    (tensor_id, shape, dtype, layout, memory_config, device_id, address, buffer_type, rank)
VALUES
    (1, '(1,)', 'float32', 'TILE', '{}', 0, 100, 0, 0),
    (2, '(1,)', 'float32', 'TILE', '{}', 0, 200, 0, 0),
    (1, '(1,)', 'float32', 'TILE', '{}', 0, 100, 0, 1),
    (2, '(1,)', 'float32', 'TILE', '{}', 0, 200, 0, 1);
INSERT INTO input_tensors (operation_id, input_index, tensor_id, rank)
VALUES (1, 0, 1, 0), (1, 0, 1, 1);
INSERT INTO output_tensors (operation_id, output_index, tensor_id, rank)
VALUES (1, 0, 2, 0), (1, 0, 2, 1);
INSERT INTO tensor_lifetime (
    tensor_id, producer_operation_id, last_use_operation_id, deallocate_operation_id,
    producer_source_file, producer_source_line, last_use_source_file,
    last_use_source_line, rank
)
VALUES
    (1, 1, 2, 3, 'rank0.py', 10, 'rank0.py', 11, 0),
    (2, 1, NULL, NULL, 'rank0.py', 10, NULL, NULL, 0),
    (1, 4, 5, 6, 'rank1.py', 20, 'rank1.py', 21, 1);
"""

_TWO_RANK_LIFETIME_OPERATIONS = {
    0: {1: (1, 2, 3), 2: (1, None, None)},
    1: {1: (4, 5, 6), 2: None},
}


def _lifetime_operations(tensor):
    """A tensor's (producer, last use, deallocate) lifetime operation ids, or None."""
    lifetime = tensor["lifetime"]
    if lifetime is None:
        return None
    return (
        lifetime["producer_operation_id"],
        lifetime["last_use_operation_id"],
        lifetime["deallocate_operation_id"],
    )


def _by_rank(client, path, instance_id, value):
    """`value` of each tensor `path` returns at ranks 0 and 1, by rank and id: the
    `/api/tensors` list, or an `/api/operations/<id>` operation's inputs and outputs."""
    by_rank = {}
    for rank in (0, 1):
        response = client.get(
            path, query_string={"instanceId": instance_id, "rank": rank}
        )
        assert response.status_code == HTTPStatus.OK
        tensors = response.get_json()
        if isinstance(tensors, dict):
            tensors = tensors["inputs"] + tensors["outputs"]
        by_rank[rank] = {t["id"]: value(t) for t in tensors}
    return by_rank


@pytest.fixture(params=[False, True], ids=["size-from-buffers", "size-on-tensors"])
def tensor_size_column_sql(request):
    """SQL adding a `size` column to `tensors`, or none. `query_tensors` skips the
    joins that find a size where `tensors` has one, so the two cover both its paths."""
    return "ALTER TABLE tensors ADD COLUMN size int;" if request.param else ""


def test_tensors_list_lifetime_comes_from_the_tensors_own_rank(
    client, make_report, tensor_size_column_sql
):
    """Tensor ids restart per rank, so a lifetime matched by id alone can be
    another rank's."""
    instance_id = make_report(
        _TWO_RANK_LIFETIME_INSERTS, SCHEMA_V3_5 + tensor_size_column_sql
    )

    lifetimes_by_rank = _by_rank(
        client, "/api/tensors", instance_id, _lifetime_operations
    )

    assert lifetimes_by_rank == _TWO_RANK_LIFETIME_OPERATIONS


def test_operation_detail_tensor_lifetimes_come_from_the_operations_own_rank(
    client, make_report
):
    """An operation's inputs and outputs carry their own rank's lifetimes too."""
    instance_id = make_report(_TWO_RANK_LIFETIME_INSERTS, SCHEMA_V3_5)

    lifetimes_by_rank = _by_rank(
        client, "/api/operations/1", instance_id, _lifetime_operations
    )

    assert lifetimes_by_rank == _TWO_RANK_LIFETIME_OPERATIONS


# Ranked tensors beside a `tensor_lifetime` without `rank`. No tt-metal release
# wrote the pair: tt-metal#42406 added `rank` to both tables at once.
_UNRANKED_LIFETIME_SCHEMA = (
    SCHEMA_V3_5 + "DROP TABLE tensor_lifetime;" + TENSOR_LIFETIME_UNRANKED
)


def test_tensors_list_unranked_lifetime_falls_back_to_tensor_id_alone(
    client, make_report, tensor_size_column_sql
):
    """With no `rank` to match, the one lifetime row joins tensor 1 on every rank,
    as the other joins do where a table has no `rank`."""
    instance_id = make_report(
        """
        INSERT INTO tensors
            (tensor_id, shape, dtype, layout, memory_config, device_id, address,
             buffer_type, rank)
        VALUES
            (1, '(1,)', 'float32', 'TILE', '{}', 0, 100, 0, 0),
            (1, '(1,)', 'float32', 'TILE', '{}', 0, 100, 0, 1);
        INSERT INTO tensor_lifetime
            (tensor_id, producer_operation_id, last_use_operation_id,
             deallocate_operation_id)
        VALUES (1, 1, 2, 3);
        """,
        _UNRANKED_LIFETIME_SCHEMA + tensor_size_column_sql,
    )

    lifetimes_by_rank = _by_rank(
        client, "/api/tensors", instance_id, _lifetime_operations
    )

    assert lifetimes_by_rank == {0: {1: (1, 2, 3)}, 1: {1: (1, 2, 3)}}


# Ranked lifetimes beside SCHEMA_V2's `tensors`, which has no `rank`. No tt-metal
# release wrote this pair either.
_UNRANKED_TENSORS_SCHEMA = SCHEMA_V3_5 + """
DROP TABLE tensors;
CREATE TABLE tensors (
    tensor_id int UNIQUE,
    shape text,
    dtype text,
    layout text,
    memory_config text,
    device_id int,
    address int,
    buffer_type int
);
"""


def test_tensors_list_unranked_tensors_match_ranked_lifetimes_by_tensor_id(
    client, make_report, tensor_size_column_sql
):
    """With no `t.rank` to match, tensor 1 joins its lifetime rows by id alone and
    gets one of them, rather than an error."""
    instance_id = make_report(
        """
        INSERT INTO tensors
            (tensor_id, shape, dtype, layout, memory_config, device_id, address,
             buffer_type)
        VALUES (1, '(1,)', 'float32', 'TILE', '{}', 0, 100, 0);
        INSERT INTO tensor_lifetime
            (tensor_id, producer_operation_id, last_use_operation_id,
             deallocate_operation_id, rank)
        VALUES (1, 1, 2, 3, 0), (1, 4, 5, 6, 1);
        """,
        _UNRANKED_TENSORS_SCHEMA + tensor_size_column_sql,
    )

    lifetimes_by_rank = _by_rank(
        client, "/api/tensors", instance_id, _lifetime_operations
    )

    assert lifetimes_by_rank[1].keys() == {1}
    assert lifetimes_by_rank[1][1] in {(1, 2, 3), (4, 5, 6)}


# Operation 1 reads tensor 3 and writes tensor 1 on both ranks, and tensor 2 on rank 0.
# On rank 1, operation 2 reads tensor 1 and writes tensor 2.
_TWO_RANK_PROGRAM_INSERTS = """
INSERT INTO operations (operation_id, name, duration, rank)
VALUES (1, 'ttnn::split', 1.0, 0), (1, 'ttnn::relu', 1.0, 1), (2, 'ttnn::exp', 1.0, 1);
INSERT INTO tensors
    (tensor_id, shape, dtype, layout, memory_config, device_id, address, buffer_type, rank)
VALUES
    (1, '(1,)', 'float32', 'TILE', '{}', 0, 100, 0, 0),
    (2, '(1,)', 'float32', 'TILE', '{}', 0, 200, 0, 0),
    (3, '(1,)', 'float32', 'TILE', '{}', 0, 300, 0, 0),
    (1, '(1,)', 'float32', 'TILE', '{}', 0, 100, 0, 1),
    (2, '(1,)', 'float32', 'TILE', '{}', 0, 200, 0, 1),
    (3, '(1,)', 'float32', 'TILE', '{}', 0, 300, 0, 1);
INSERT INTO input_tensors (operation_id, input_index, tensor_id, rank)
VALUES (1, 0, 3, 0), (1, 0, 3, 1), (2, 0, 1, 1);
INSERT INTO output_tensors (operation_id, output_index, tensor_id, rank)
VALUES (1, 0, 1, 0), (1, 1, 2, 0), (1, 0, 1, 1), (2, 0, 2, 1);
INSERT INTO buffers
    (operation_id, device_id, address, max_size_per_bank, buffer_type, buffer_layout,
     rank)
VALUES
    (1, 0, 100, 1024, 0, 0, 0),
    (1, 0, 200, 1024, 0, 0, 0),
    (1, 0, 300, 1024, 0, 0, 0),
    (1, 0, 100, 2048, 0, 0, 1),
    (1, 0, 300, 2048, 0, 0, 1),
    (2, 0, 100, 2048, 0, 0, 1),
    (2, 0, 200, 2048, 0, 0, 1);
INSERT INTO device_tensors (tensor_id, device_id, address, rank)
VALUES
    (1, 0, 100, 1), (1, 1, 100, 1),
    (2, 0, 200, 1), (2, 1, 200, 1),
    (3, 0, 300, 1), (3, 1, 300, 1);
"""


def test_tensors_list_producers_and_consumers_come_from_the_tensors_own_rank(
    client, make_report
):
    """Rank 1's operation 2 reads and writes ids that rank 0's tensors also have."""
    instance_id = make_report(_TWO_RANK_PROGRAM_INSERTS, SCHEMA_V3_5)

    operations_by_rank = _by_rank(
        client, "/api/tensors", instance_id, itemgetter("producers", "consumers")
    )

    assert operations_by_rank == {
        0: {1: ([1], []), 2: ([1], []), 3: ([], [1])},
        1: {1: ([1], [2]), 2: ([2], []), 3: ([], [1])},
    }


def test_tensors_list_size_comes_from_the_tensors_own_rank(client, make_report):
    """Every rank-0 buffer is 1024 a bank and every rank-1 buffer 2048, so a size
    found through another rank's inputs, outputs or buffers shows."""
    instance_id = make_report(_TWO_RANK_PROGRAM_INSERTS, SCHEMA_V3_5)

    sizes_by_rank = _by_rank(client, "/api/tensors", instance_id, itemgetter("size"))

    assert sizes_by_rank == {
        0: {1: 1024, 2: 1024, 3: 1024},
        1: {1: 2048, 2: 2048, 3: 2048},
    }


def test_tensors_list_device_addresses_come_from_the_tensors_own_rank(
    client, make_report
):
    """Only rank 1's tensors span two devices, so its addresses must not reach rank
    0's tensors of the same ids."""
    instance_id = make_report(_TWO_RANK_PROGRAM_INSERTS, SCHEMA_V3_5)

    addresses_by_rank = _by_rank(
        client, "/api/tensors", instance_id, itemgetter("device_addresses")
    )

    assert addresses_by_rank == {
        0: {1: [], 2: [], 3: []},
        1: {1: [100, 100], 2: [200, 200], 3: [300, 300]},
    }


def test_operation_detail_tensors_come_from_the_operations_own_rank(
    client, make_report
):
    """An operation's inputs and outputs take their producers, consumers, size and
    device addresses from its own rank too."""
    instance_id = make_report(_TWO_RANK_PROGRAM_INSERTS, SCHEMA_V3_5)

    tensors_by_rank = _by_rank(
        client,
        "/api/operations/1",
        instance_id,
        itemgetter("producers", "consumers", "size", "device_addresses"),
    )

    assert tensors_by_rank == {
        0: {
            1: ([1], [], 1024, []),
            2: ([1], [], 1024, []),
            3: ([], [1], 1024, []),
        },
        1: {
            1: ([1], [2], 2048, [100, 100]),
            3: ([], [1], 2048, [300, 300]),
        },
    }


# ---------------------------------------------------------------------------
# /api/tensors — buffer_type filter
# ---------------------------------------------------------------------------

# Tensors covering multiple buffer_type values across two devices so the filter
# semantics and its composition with device_id can both be exercised.
# buffer_type values: 0=DRAM, 1=L1, 3=L1_Small (matches BufferType enum).
_MIXED_BUFFER_TYPE_INSERTS = """
INSERT INTO operations VALUES (1, 'op_a', 1.0);
INSERT INTO tensors VALUES (10, '(2, 4)', 'bfloat16',  'TILE',      '{}', 0, 200, 0);
INSERT INTO tensors VALUES (20, '(1,)',   'float32',   'ROW_MAJOR', '{}', 0, 300, 1);
INSERT INTO tensors VALUES (30, '(1,)',   'uint16',    'ROW_MAJOR', '{}', 0, 400, 3);
INSERT INTO tensors VALUES (40, '(1,)',   'uint16',    'ROW_MAJOR', '{}', 1, 500, 3);
"""


def test_tensors_list_buffer_type_filter(client, make_report):
    """?buffer_type=N restricts results to tensors with that buffer_type."""
    instance_id = make_report(_MIXED_BUFFER_TYPE_INSERTS, SCHEMA_V2)

    response = client.get(
        "/api/tensors",
        query_string={"instanceId": instance_id, "buffer_type": 3},
    )
    assert response.status_code == HTTPStatus.OK

    data = response.get_json()
    ids = sorted(t["id"] for t in data)
    assert ids == [30, 40]


def test_tensors_list_buffer_type_filter_composes_with_device_id(client, make_report):
    """buffer_type and device_id filters compose with AND semantics."""
    instance_id = make_report(_MIXED_BUFFER_TYPE_INSERTS, SCHEMA_V2)

    response = client.get(
        "/api/tensors",
        query_string={
            "instanceId": instance_id,
            "buffer_type": 3,
            "device_id": 0,
        },
    )
    assert response.status_code == HTTPStatus.OK

    data = response.get_json()
    ids = sorted(t["id"] for t in data)
    assert ids == [30]


def test_tensors_list_omitted_buffer_type_returns_all_types(client, make_report):
    """Omitting buffer_type leaves the list unfiltered by type."""
    instance_id = make_report(_MIXED_BUFFER_TYPE_INSERTS, SCHEMA_V2)

    response = client.get("/api/tensors", query_string={"instanceId": instance_id})
    assert response.status_code == HTTPStatus.OK

    data = response.get_json()
    ids = sorted(t["id"] for t in data)
    assert ids == [10, 20, 30, 40]


def test_tensors_list_non_numeric_buffer_type_is_ignored(client, make_report):
    """A non-numeric buffer_type query value is silently ignored (no filter applied)."""
    instance_id = make_report(_MIXED_BUFFER_TYPE_INSERTS, SCHEMA_V2)

    response = client.get(
        "/api/tensors",
        query_string={"instanceId": instance_id, "buffer_type": "abc"},
    )
    assert response.status_code == HTTPStatus.OK

    data = response.get_json()
    ids = sorted(t["id"] for t in data)
    assert ids == [10, 20, 30, 40]


# tt-metal stores `buffer_type` as 0 (DRAM) for every tensor without an address.
# 50 is addressed, and its column wins over a memory config that disagrees; 60
# is unaddressed and declares L1; 70 is a host tensor that declares nothing.
_UNADDRESSED_BUFFER_TYPE_INSERTS = """
INSERT INTO operations VALUES (1, 'op_a', 1.0);
INSERT INTO tensors VALUES (50, '(1,)', 'bfloat16', 'TILE',
    'MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,buffer_type=BufferType::L1,shard_spec=std::nullopt)',
    0, 100, 0);
INSERT INTO tensors VALUES (60, '(1,)', 'uint16', 'ROW_MAJOR',
    'MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,buffer_type=BufferType::L1,shard_spec=std::nullopt)',
    0, NULL, 0);
INSERT INTO tensors VALUES (70, '(1,)', 'uint32', 'ROW_MAJOR', NULL, 0, NULL, 0);
"""


def test_tensors_list_unaddressed_buffer_type_comes_from_memory_config(
    client, make_report
):
    """The stored 0 would otherwise report an L1 tensor, and a host tensor, as DRAM."""
    instance_id = make_report(_UNADDRESSED_BUFFER_TYPE_INSERTS, SCHEMA_V2)

    response = client.get("/api/tensors", query_string={"instanceId": instance_id})
    assert response.status_code == HTTPStatus.OK

    buffer_types = {t["id"]: t["buffer_type"] for t in response.get_json()}
    assert buffer_types == {50: 0, 60: 1, 70: None}


def test_tensors_list_buffer_type_filter_uses_the_corrected_buffer_type(
    client, make_report
):
    """The filter agrees with the buffer type each tensor is reported with."""
    instance_id = make_report(_UNADDRESSED_BUFFER_TYPE_INSERTS, SCHEMA_V2)

    ids_by_filter = {}
    for buffer_type in (0, 1):
        response = client.get(
            "/api/tensors",
            query_string={"instanceId": instance_id, "buffer_type": buffer_type},
        )
        assert response.status_code == HTTPStatus.OK
        ids_by_filter[buffer_type] = sorted(t["id"] for t in response.get_json())

    assert ids_by_filter == {0: [50], 1: [60]}


def test_tensors_list_text_buffer_type_is_serialised_as_its_value(client, make_report):
    """Newer reports store the name; addressed and unaddressed tensors alike
    are serialised as the enum's value, never a mix of names and numbers."""
    instance_id = make_report(
        """
        INSERT INTO operations VALUES (1, 'op_a', 1.0);
        INSERT INTO tensors VALUES (80, '(1,)', 'bfloat16', 'TILE', NULL, 0, 100, 'L1_SMALL');
        INSERT INTO tensors VALUES (90, '(1,)', 'uint16', 'ROW_MAJOR',
            'MemoryConfig(memory_layout=TensorMemoryLayout::INTERLEAVED,buffer_type=BufferType::L1,shard_spec=std::nullopt)',
            0, NULL, 'DRAM');
        """,
        SCHEMA_V2,
    )

    response = client.get(
        "/api/tensors", query_string={"instanceId": instance_id, "buffer_type": 3}
    )
    assert response.status_code == HTTPStatus.OK
    assert [(t["id"], t["buffer_type"]) for t in response.get_json()] == [(80, 3)]

    response = client.get("/api/tensors", query_string={"instanceId": instance_id})
    buffer_types = {t["id"]: t["buffer_type"] for t in response.get_json()}
    assert buffer_types == {80: 3, 90: 1}


# ---------------------------------------------------------------------------
# /api/tensors/<tensor_id> — detail endpoint
# ---------------------------------------------------------------------------


def test_tensor_detail_no_lifetime_table(client, make_report):
    """Detail endpoint returns lifetime: null when table is absent."""
    instance_id = make_report(_BASE_INSERTS, SCHEMA_V2)

    response = client.get("/api/tensors/10", query_string={"instanceId": instance_id})
    assert response.status_code == HTTPStatus.OK

    data = response.get_json()
    assert data["tensor_id"] == 10
    assert "lifetime" in data
    assert data["lifetime"] is None


def test_tensor_detail_with_lifetime(client, make_report):
    """Detail endpoint includes a populated lifetime object when the table exists."""
    instance_id = make_report(
        _BASE_INSERTS + _FULL_LIFETIME_INSERT, SCHEMA_V2_WITH_LIFETIME
    )

    response = client.get("/api/tensors/10", query_string={"instanceId": instance_id})
    assert response.status_code == HTTPStatus.OK

    data = response.get_json()
    assert data["tensor_id"] == 10
    lifetime = data["lifetime"]
    assert lifetime is not None
    assert lifetime["producer_operation_id"] == 1
    assert lifetime["last_use_operation_id"] == 3
    assert lifetime["deallocate_operation_id"] == 5
    assert lifetime["producer_source_file"] == "model.py"
    assert lifetime["producer_source_line"] == 42
    assert lifetime["last_use_source_file"] == "train.py"
    assert lifetime["last_use_source_line"] == 99
    assert "tensor_id" not in lifetime


def test_tensor_detail_not_found(client, make_report):
    """Requesting a non-existent tensor returns 404."""
    instance_id = make_report(_BASE_INSERTS)

    response = client.get("/api/tensors/9999", query_string={"instanceId": instance_id})
    assert response.status_code == HTTPStatus.NOT_FOUND
