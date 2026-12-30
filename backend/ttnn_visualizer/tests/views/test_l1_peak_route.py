# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
API tests for ``GET /api/l1-peak``, which serves the Peak composition tab the agent
port's replay so it need not download ``GET /api/operations``. #2460

That it answers as the app did from the full list is pinned by
``test_agent_failure_adapter_parity.py``. These pin the route's own edges: its shape,
the largest resident per top operation, an empty report, a missing devices row, an
unreadable graph, the rank, the graph guard and the answer kept between requests.
"""

import json
import os
import sqlite3
import time
from http import HTTPStatus
from typing import Dict, List

import pytest
from ttnn_visualizer.agent import failures
from ttnn_visualizer.agent.operations import rank_scope
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.queries import DatabaseQueries
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2_1
from ttnn_visualizer.tests.views.test_operation_summaries import (
    _RANKED_REPORT,
    _RANKED_SCHEMA,
)

_ROUTE = "/api/l1-peak"
_WORKER_L1_SIZE = 1499136


def _device(device_id: int = 0) -> str:
    # Every column but `worker_l1_size` and `l1_num_banks` is unread by the replay.
    columns = [device_id, 0, 0, 0, 0, _WORKER_L1_SIZE, 64] + [0] * 11
    return f"INSERT INTO devices VALUES ({', '.join(map(str, columns))});"


def _cb(address: int, size: int) -> Dict:
    return {
        "node_type": "circular_buffer_allocate",
        "params": {"address": str(address), "size": str(size)},
    }


def _l1_allocate(address: int, bytes_per_bank: int) -> Dict:
    return {
        "node_type": "buffer_allocate",
        "params": {
            "type": "L1",
            "address": str(address),
            "max_size_per_bank": str(bytes_per_bank),
        },
    }


def _graph(nodes: List[Dict]) -> str:
    return json.dumps(nodes)


# Operation 1 peaks with a circular buffer and a tensor; the tensor survives in the
# snapshot, so operation 2 holds it beside a smaller circular buffer.
_REPORT = (
    _device()
    + "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
    + "INSERT INTO operations VALUES (2, 'ttnn.matmul', 1.0);"
    + f"INSERT INTO captured_graph VALUES (1, '{_graph([_cb(1000, 4096), _l1_allocate(2000, 1024)])}');"
    + f"INSERT INTO captured_graph VALUES (2, '{_graph([_cb(1000, 512)])}');"
    + "INSERT INTO buffers VALUES (1, 0, 2000, 1024, 1, 0);"
    + "INSERT INTO buffers VALUES (2, 0, 2000, 1024, 1, 0);"
)


def _get(client, instance_id: str, **params: object):
    return client.get(_ROUTE, query_string={"instanceId": instance_id, **params})


@pytest.fixture(autouse=True)
def _no_kept_answers():
    # A temporary database can reuse a path an earlier test's answer was kept under.
    failures._l1_peak_answers.clear()
    yield
    failures._l1_peak_answers.clear()


def test_the_body_is_sent_in_the_app_s_field_names(client, make_report):
    """The keys `l1PeakResponse.ts` reads: a renamed one reads back as NaN there, which
    no other test here would catch. #2460"""
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    body = _get(client, instance_id).get_json()

    assert set(body) == {
        "operations",
        "top",
        "peak",
        "capacity_bytes",
        "exceeds_capacity",
        "reconciled_away_count",
        "unattributable_stale_address_count",
        "device_count",
    }
    totals = {
        "operation_id",
        "total_bytes",
        "circular_buffer_bytes",
        "intermediate_tensor_bytes",
        "persistent_tensor_bytes",
        "stale_tensor_bytes",
        "precision",
        "reconciled_away_count",
    }
    assert all(set(entry) == totals for entry in body["operations"])
    assert set(body["peak"]) == totals
    assert all(
        set(row) == totals | {"operation_name", "also_at", "largest_contributor"}
        for row in body["top"]
    )
    assert set(body["top"][0]["largest_contributor"]) == {
        "address",
        "bytes",
        "kind",
        "last_used_by_operation_id",
    }


def test_the_answer_is_replayed_once_however_often_it_is_asked(
    client, make_report, monkeypatch
):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    replays = []
    replay = failures.report_l1_peak
    monkeypatch.setattr(
        "ttnn_visualizer.views.report_l1_peak",
        lambda *args, **kwargs: replays.append(1) or replay(*args, **kwargs),
    )

    first = _get(client, instance_id)
    second = _get(client, instance_id)

    assert first.status_code == second.status_code == HTTPStatus.OK
    assert second.get_json() == first.get_json()
    assert len(replays) == 1


def test_a_refusal_is_kept_too(client, make_report, monkeypatch):
    # Reaching one can cost as much as an answer.
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);", schema_sql=SCHEMA_V2_1
    )
    replays = []
    replay = failures.report_l1_peak
    monkeypatch.setattr(
        "ttnn_visualizer.views.report_l1_peak",
        lambda *args, **kwargs: replays.append(1) or replay(*args, **kwargs),
    )

    first = _get(client, instance_id)
    second = _get(client, instance_id)

    assert first.status_code == second.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert second.get_json() == first.get_json()
    assert len(replays) == 1


def _kept(path, rank, build):
    return failures.cached_l1_peak_answer(FileSource.at(path), rank, build)


def _answer(body: bytes):
    return lambda: failures.L1PeakAnswer(body=body, refusal=None)


def test_a_changed_database_is_replayed_again(tmp_path):
    database = tmp_path / "db.sqlite"
    database.write_bytes(b"first")
    answers = iter(
        [
            failures.L1PeakAnswer(body=b"1", refusal=None),
            failures.L1PeakAnswer(body=b"2", refusal=None),
        ]
    )

    def build():
        return next(answers)

    assert _kept(database, None, build).body == b"1"
    assert _kept(database, None, build).body == b"1"
    database.write_bytes(b"second run")
    stat = database.stat()
    os.utime(database, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    assert _kept(database, None, build).body == b"2"


@pytest.mark.parametrize("in_place", [True, False], ids=["rewritten", "replaced"])
def test_a_database_swapped_keeping_its_size_and_mtime_is_replayed_again(
    tmp_path, in_place
):
    database = tmp_path / "db.sqlite"
    database.write_bytes(b"first")
    kept_mtime = database.stat().st_mtime_ns
    answers = iter(
        [
            failures.L1PeakAnswer(body=b"1", refusal=None),
            failures.L1PeakAnswer(body=b"2", refusal=None),
        ]
    )

    def build():
        return next(answers)

    assert _kept(database, None, build).body == b"1"
    kept_ctime = database.stat().st_ctime_ns
    if in_place:
        database.write_bytes(b"other")
    else:
        copy = tmp_path / "copy.sqlite"
        copy.write_bytes(b"other")
        os.replace(copy, database)
    os.utime(database, ns=(kept_mtime, kept_mtime))
    # Written in place, only ctime tells the two apart, and a kernel may stamp it only
    # once a tick: wait for it to move on.
    deadline = time.monotonic() + 2
    while database.stat().st_ctime_ns == kept_ctime and time.monotonic() < deadline:
        time.sleep(0.001)
        os.utime(database, ns=(kept_mtime, kept_mtime))
    assert database.stat().st_mtime_ns == kept_mtime
    assert database.stat().st_ctime_ns != kept_ctime

    assert _kept(database, None, build).body == b"2"


def test_each_rank_keeps_its_own_answer(tmp_path):
    database = tmp_path / "db.sqlite"
    database.write_bytes(b"report")

    def answer(body: bytes):
        return lambda: failures.L1PeakAnswer(body=body, refusal=None)

    _kept(database, 0, answer(b"rank 0"))
    kept = _kept(database, 1, answer(b"rank 1"))

    assert kept.body == b"rank 1"
    assert _kept(database, 0, answer(b"x")).body == (b"rank 0")


def test_the_kept_answers_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(failures, "_L1_PEAK_ANSWER_CACHE_SIZE", 2)
    paths = []
    for index in range(3):
        database = tmp_path / f"db{index}.sqlite"
        database.write_bytes(b"report")
        paths.append(str(database))
        _kept(paths[-1], None, lambda: failures.L1PeakAnswer(b"body", None))

    assert len(failures._l1_peak_answers) == 2
    rebuilt = []
    _kept(
        paths[0],
        None,
        lambda: rebuilt.append(1) or failures.L1PeakAnswer(b"body", None),
    )
    assert rebuilt == [1]


def test_a_database_replaced_while_it_replays_keeps_no_answer(tmp_path):
    # SQLite reads the file it opened, so the answer is the old file's.
    database = tmp_path / "db.sqlite"
    database.write_bytes(b"old")
    source = FileSource.at(database)

    def build():
        replacement = tmp_path / "new.sqlite"
        replacement.write_bytes(b"new")
        os.replace(replacement, database)
        return failures.L1PeakAnswer(body=b"old answer", refusal=None)

    assert failures.cached_l1_peak_answer(source, None, build).body == b"old answer"
    assert not failures._l1_peak_answers
    assert _kept(database, None, _answer(b"new answer")).body == b"new answer"


def test_an_answer_past_the_byte_bound_is_not_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(failures, "_L1_PEAK_ANSWER_CACHE_BYTES", 10)
    database = tmp_path / "db.sqlite"
    database.write_bytes(b"report")
    _kept(database, 0, _answer(b"kept"))

    _kept(database, 1, _answer(b"x" * 11))
    _kept(database, 2, lambda: failures.L1PeakAnswer(body=None, refusal="y" * 11))

    # Nor does it push out the answers already kept.
    assert [key[1] for key in failures._l1_peak_answers] == [0]


def test_the_kept_answers_stay_within_the_byte_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(failures, "_L1_PEAK_ANSWER_CACHE_BYTES", 10)
    database = tmp_path / "db.sqlite"
    database.write_bytes(b"report")

    for rank in range(3):
        _kept(database, rank, _answer(b"x" * 4))

    assert [key[1] for key in failures._l1_peak_answers] == [1, 2]
    _kept(database, 3, lambda: failures.L1PeakAnswer(body=b"", refusal="y" * 4))
    assert [key[1] for key in failures._l1_peak_answers] == [2, 3]


def test_a_kept_answer_asked_for_again_is_evicted_last(tmp_path, monkeypatch):
    monkeypatch.setattr(failures, "_L1_PEAK_ANSWER_CACHE_SIZE", 2)
    database = tmp_path / "db.sqlite"
    database.write_bytes(b"report")

    _kept(database, 0, _answer(b"0"))
    _kept(database, 1, _answer(b"1"))
    _kept(database, 0, _answer(b"rebuilt"))
    _kept(database, 2, _answer(b"2"))

    assert [key[1] for key in failures._l1_peak_answers] == [0, 2]


def test_every_operation_is_listed_by_id_without_its_residents(client, make_report):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    response = _get(client, instance_id)

    assert response.status_code == HTTPStatus.OK
    body = response.get_json()
    assert [entry["operation_id"] for entry in body["operations"]] == [1, 2]
    assert [entry["total_bytes"] for entry in body["operations"]] == [5120, 1536]
    assert all("contributors" not in entry for entry in body["operations"])
    assert body["peak"]["operation_id"] == 1
    assert body["peak"]["total_bytes"] == 5120
    assert "contributors" not in body["peak"]
    assert body["capacity_bytes"] == _WORKER_L1_SIZE
    assert body["exceeds_capacity"] is False
    assert body["device_count"] == 1
    assert body["reconciled_away_count"] == 0
    assert body["unattributable_stale_address_count"] == 0


def _tensor(tensor_id: int, address: int) -> str:
    return (
        f"INSERT INTO tensors VALUES ({tensor_id}, '[1]', 'BFLOAT16', 'TILE', '', 0, "
        f"{address}, 1);"
    )


# Operation 1's circular buffer is past the device's L1; it allocates three tensors and
# the snapshot keeps one, so two are reconciled away. Tensors 1 and 2 both sit at 2000
# and each has a real consumer, so that address's last use has no one answer.
_FLAGGED_REPORT = (
    _device()
    + "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
    + "INSERT INTO operations VALUES (2, 'ttnn.matmul', 1.0);"
    + "INSERT INTO operations VALUES (3, 'ttnn.relu', 1.0);"
    + "INSERT INTO captured_graph VALUES (1, '"
    + _graph(
        [
            _cb(1000, 2_000_000),
            _l1_allocate(2000, 1024),
            _l1_allocate(5000, 64),
            _l1_allocate(6000, 64),
        ]
    )
    + "');"
    + "".join(
        f"INSERT INTO buffers VALUES ({operation_id}, 0, 2000, 1024, 1, 0);"
        for operation_id in (1, 2, 3)
    )
    + _tensor(1, 2000)
    + _tensor(2, 2000)
    + "INSERT INTO output_tensors VALUES (1, 0, 1);"
    + "INSERT INTO input_tensors VALUES (2, 0, 1);"
    + "INSERT INTO output_tensors VALUES (2, 0, 2);"
    + "INSERT INTO input_tensors VALUES (3, 0, 2);"
)


def test_the_report_flags_are_sent_as_the_replay_sets_them(client, make_report):
    instance_id = make_report(_FLAGGED_REPORT, schema_sql=SCHEMA_V2_1)

    body = _get(client, instance_id).get_json()

    assert body["peak"]["total_bytes"] > _WORKER_L1_SIZE
    assert body["exceeds_capacity"] is True
    assert body["reconciled_away_count"] == 2
    assert body["unattributable_stale_address_count"] == 1


def test_each_top_operation_names_its_largest_resident(client, make_report):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    top = _get(client, instance_id).get_json()["top"]

    assert [row["operation_id"] for row in top] == [1, 2]
    assert [row["operation_name"] for row in top] == ["ttnn.add", "ttnn.matmul"]
    assert top[0]["also_at"] == []
    assert top[0]["largest_contributor"] == {
        "address": 1000,
        "bytes": 4096,
        "kind": "circular-buffer",
        "last_used_by_operation_id": None,
    }
    # Not the peak, so only `keep_largest_contributor_of_top` keeps this one.
    assert top[1]["largest_contributor"]["address"] == 2000
    assert top[1]["largest_contributor"]["bytes"] == 1024


def test_at_most_ten_operations_are_top(client, make_report):
    operations = "".join(
        f"INSERT INTO operations VALUES ({operation_id}, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES ({operation_id}, "
        f"'{_graph([_cb(1000, 1024 * operation_id)])}');"
        for operation_id in range(1, 13)
    )
    instance_id = make_report(_device() + operations, schema_sql=SCHEMA_V2_1)

    body = _get(client, instance_id).get_json()

    assert len(body["operations"]) == 12
    assert [row["operation_id"] for row in body["top"]] == list(range(12, 2, -1))


def test_identical_compositions_are_one_top_row(client, make_report):
    operations = "".join(
        f"INSERT INTO operations VALUES ({operation_id}, 'ttnn.add', 1.0);"
        f"INSERT INTO captured_graph VALUES ({operation_id}, "
        f"'{_graph([_cb(1000, 2048)])}');"
        for operation_id in (1, 2, 3)
    )
    instance_id = make_report(_device() + operations, schema_sql=SCHEMA_V2_1)

    [row] = _get(client, instance_id).get_json()["top"]

    assert row["operation_id"] == 1
    assert row["also_at"] == [2, 3]


def test_a_report_with_no_l1_activity_has_no_peak(client, make_report):
    instance_id = make_report(
        _device() + "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);",
        schema_sql=SCHEMA_V2_1,
    )

    body = _get(client, instance_id).get_json()

    assert body["peak"] is None
    assert body["operations"][0]["total_bytes"] == 0
    # Ranked as `getTopL1PeakOperations` ranks it; the tab shows no table without a peak.
    [row] = body["top"]
    assert row == {
        **body["operations"][0],
        "operation_name": "ttnn.add",
        "also_at": [],
        "largest_contributor": None,
    }


def test_a_non_finite_figure_is_null_and_ranks_last(client, make_report):
    # Two survivors of opposite infinite size carry into operation 4, which opens on
    # their NaN sum. A NaN instant never beats another, so only a carried-in one lands.
    instance_id = make_report(
        _REPORT
        + "INSERT INTO operations VALUES (3, 'ttnn.relu', 1.0);"
        + "INSERT INTO operations VALUES (4, 'ttnn.exp', 1.0);"
        + "INSERT INTO captured_graph VALUES (3, '[]');"
        + "INSERT INTO captured_graph VALUES (4, '[]');"
        + "INSERT INTO buffers VALUES (3, 0, 3000, 9e999, 1, 0);"
        + "INSERT INTO buffers VALUES (3, 0, 4000, -9e999, 1, 0);",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    # Strict JSON: a NaN literal would fail to parse here.
    body = json.loads(response.get_data(as_text=True), parse_constant=_refuse)
    [nan_entry] = [e for e in body["operations"] if e["operation_id"] == 4]
    assert nan_entry["total_bytes"] is None
    assert body["top"][-1]["operation_id"] == 4
    assert body["top"][-1]["total_bytes"] is None


def _refuse(constant: str):
    raise AssertionError(f"non-strict JSON constant {constant}")


def test_a_report_without_a_devices_row_is_unprocessable(client, make_report):
    instance_id = make_report(
        "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);", schema_sql=SCHEMA_V2_1
    )

    response = _get(client, instance_id)

    assert response.status_code == 422
    assert "no devices row" in response.get_json()["error"]


def test_more_than_one_device_is_counted(client, make_report):
    instance_id = make_report(_REPORT + _device(1), schema_sql=SCHEMA_V2_1)

    assert _get(client, instance_id).get_json()["device_count"] == 2


def test_a_run_on_one_chip_counts_one_device_beside_its_mesh(client, make_report):
    """The tab warns past one device. #2225"""
    instance_id = make_report(
        _REPORT
        + _device(1)
        + "INSERT INTO operation_executions VALUES (1, 0), (2, 0);",
        schema_sql=SCHEMA_V2_1
        + "CREATE TABLE operation_executions (operation_id int, physical_device_id int);",
    )

    assert _get(client, instance_id).get_json()["device_count"] == 1


@pytest.mark.parametrize("rank", ["abc", "-1"])
def test_an_invalid_rank_is_refused(client, make_report, rank):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    assert _get(client, instance_id, rank=rank).status_code == 400


def test_a_nonzero_rank_on_a_report_without_ranks_is_unprocessable(client, make_report):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    assert _get(client, instance_id, rank="1").status_code == 422


def test_a_rank_the_report_does_not_hold_is_refused(client, make_report):
    instance_id = make_report(_RANKED_REPORT + _device(), schema_sql=_RANKED_SCHEMA)

    response = _get(client, instance_id, rank="5")

    assert response.status_code == 400
    assert "no rank 5" in response.get_json()["error"]


def test_a_held_rank_is_read(client, make_report):
    instance_id = make_report(_RANKED_REPORT + _device(), schema_sql=_RANKED_SCHEMA)

    response = _get(client, instance_id, rank="1")

    assert response.status_code == HTTPStatus.OK
    body = response.get_json()
    assert [entry["operation_id"] for entry in body["operations"]] == [1]
    assert body["device_count"] == 1
    assert body["capacity_bytes"] == _WORKER_L1_SIZE


def test_a_graph_past_the_guard_is_unprocessable(client, make_report, monkeypatch):
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)
    monkeypatch.setattr("ttnn_visualizer.agent.bounds.MAX_CAPTURED_GRAPH_BYTES", 1)

    response = _get(client, instance_id)

    assert response.status_code == 422
    assert "replay" in response.get_json()["error"]


_UNREADABLE_GRAPHS = {"malformed-json": "[{not json", "not-a-list": '{"nodes": []}'}


@pytest.mark.parametrize("graph", _UNREADABLE_GRAPHS.values(), ids=_UNREADABLE_GRAPHS)
def test_an_unreadable_graph_is_unprocessable(client, make_report, graph):
    # The app's replay threw on one; reading it as empty would leave out what operation
    # 3 allocated and still draw the rest as a measurement.
    instance_id = make_report(
        _REPORT
        + "INSERT INTO operations VALUES (3, 'ttnn.relu', 1.0);"
        + f"INSERT INTO captured_graph VALUES (3, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == 422
    assert "operation 3's captured graph is unreadable" in response.get_json()["error"]


@pytest.mark.parametrize("graph", _UNREADABLE_GRAPHS.values(), ids=_UNREADABLE_GRAPHS)
def test_the_tool_still_reads_an_unreadable_graph_as_empty(graph):
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        SCHEMA_V2_1
        + _REPORT
        + "INSERT INTO operations VALUES (3, 'ttnn.relu', 1.0);"
        + f"INSERT INTO captured_graph VALUES (3, '{graph}');"
    )
    queries = DatabaseQueries(connection=connection)

    report = failures.report_l1_peak(queries, rank_scope(queries, None))

    # Operation 3 holds only the tensor that survives into it.
    assert report.result.by_operation_id[3].total_bytes == 1024


def test_an_unexpected_error_is_not_passed_off_as_unprocessable(
    client, make_report, monkeypatch
):
    # Only the refusals named above are the report's fault; a bug in the replay is not.
    instance_id = make_report(_REPORT, schema_sql=SCHEMA_V2_1)

    def _broken(*_args, **_kwargs):
        raise ValueError("a bug in the replay")

    monkeypatch.setattr("ttnn_visualizer.views.report_l1_peak", _broken)

    assert _get(client, instance_id).status_code == HTTPStatus.INTERNAL_SERVER_ERROR


def test_a_replay_past_its_work_limit_is_unprocessable(
    client, make_report, monkeypatch
):
    # Each reallocation ties the tightest instant within rounding, so is summed afresh.
    nodes = [_l1_allocate(address, 3) for address in range(1000, 1020)]
    for _ in range(20):
        nodes.append(
            {
                "node_type": "buffer_deallocate",
                "params": {"type": "L1", "address": "1000"},
            }
        )
        nodes.append(_l1_allocate(1000, 3))
    graph = _graph(nodes).replace(
        '"max_size_per_bank": "3"', '"max_size_per_bank": "1.5"'
    )
    instance_id = make_report(
        _device()
        + "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        + f"INSERT INTO captured_graph VALUES (1, '{graph}');",
        schema_sql=SCHEMA_V2_1,
    )
    monkeypatch.setattr("ttnn_visualizer.agent.l1_peak._FRESH_WORK_FLOOR", 0)
    monkeypatch.setattr("ttnn_visualizer.agent.l1_peak._FRESH_WORK_RATIO", 1)

    response = _get(client, instance_id)

    assert response.status_code == 422
    assert "within rounding" in response.get_json()["error"]


def test_a_replay_past_its_deadline_is_unprocessable(client, make_report, monkeypatch):
    readings = iter([0.0, 11.0])
    monkeypatch.setattr(
        "ttnn_visualizer.agent.l1_peak._clock", lambda: next(readings, 11.0)
    )
    instance_id = make_report(
        _device()
        + "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        + f"INSERT INTO captured_graph VALUES (1, '{_graph([_l1_allocate(1000, 3)])}');",
        schema_sql=SCHEMA_V2_1,
    )

    response = _get(client, instance_id)

    assert response.status_code == 422
    assert "more than 10 s" in response.get_json()["error"]


def test_a_refusal_at_the_deadline_is_not_kept(client, make_report, monkeypatch):
    # The deadline depends on how busy the machine was, not on the report alone.
    readings = iter([0.0, 11.0])
    monkeypatch.setattr(
        "ttnn_visualizer.agent.l1_peak._clock", lambda: next(readings, 0.0)
    )
    instance_id = make_report(
        _device()
        + "INSERT INTO operations VALUES (1, 'ttnn.add', 1.0);"
        + f"INSERT INTO captured_graph VALUES (1, '{_graph([_l1_allocate(1000, 3)])}');",
        schema_sql=SCHEMA_V2_1,
    )

    refused = _get(client, instance_id)
    answered = _get(client, instance_id)
    kept = _get(client, instance_id)

    assert refused.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert answered.status_code == kept.status_code == HTTPStatus.OK
    assert kept.get_json() == answered.get_json()
