# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""HTTP-contract tests for the #861 NPE windowed-loading routes.

Exercises ``GET /api/npe/summary`` and ``GET /api/npe/window`` through the Flask
``client`` fixture, locking down the status-code mapping the routes narrow to:
404 (missing file / out-of-range timestep), 422 (malformed report), and 400
(non-integer ``t``). Also checks that an uploaded report stays readable through them,
and through ``GET /api/npe``, after another report is selected or uploaded, and that
the hosted app refuses an NPE trace past its cap on upload and on both whole-file reads,
which otherwise pass the stored trace through unparsed, and a performance report's NPE
manifest past its own limit before parsing it.
"""

import json
import os
import sqlite3
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Sequence, Tuple

import orjson
import pytest
import zstd
from ttnn_visualizer import npe_index, views
from ttnn_visualizer.csv_queries import NPEQueries
from ttnn_visualizer.enums import ConnectionTestStates
from ttnn_visualizer.exceptions import NPEManifestTooLarge
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import Instance, InstanceTable, ReportLocation
from ttnn_visualizer.npe_index import (
    CACHED_INDEX_DIRECTORY_NAME,
    INDEX_SUFFIX,
    IndexUnavailable,
    TraceChanged,
    TraceRefused,
    get_cached_index_path,
    get_index_path,
)
from ttnn_visualizer.tests.npe_fixtures import padded_zst, unsized_frame
from ttnn_visualizer.utils import NPE_UPLOAD_EXTENSIONS, NPE_UPLOADS_SESSION_KEY

API = "/api"


@pytest.fixture(autouse=True)
def local_mode(app):
    # The windowed routes are @local_only, and the shared test app runs in
    # SERVER_MODE. Default every case in this module to local mode so the
    # functional contract is exercised; the 403 case re-enables SERVER_MODE.
    previous = app.config["SERVER_MODE"]
    app.config["SERVER_MODE"] = False
    yield
    app.config["SERVER_MODE"] = previous


def _make_npe_object(n_transfers: int = 3, n_timesteps: int = 4) -> dict:
    transfers = [
        {"id": i, "src": [0, 0, 0], "dst": [[0, 1, 1]], "total_bytes": 128, "route": []}
        for i in range(n_transfers)
    ]
    timesteps = []
    for t in range(n_timesteps):
        active = [] if t == 0 else list(range(n_transfers))
        timesteps.append(
            {
                "start_cycle": float(t * 10),
                "end_cycle": float(t * 10 + 9),
                "active_transfers": active,
                "link_demand": [[0, 0, 0, "NOC0_EAST", 224.8]] if active else [],
                "noc": {
                    "NOC0": {"avg_link_demand": 12.3, "avg_link_util": 7.8},
                    "NOC1": {"avg_link_demand": 0.0, "avg_link_util": 0.0},
                },
                "avg_link_demand": 12.3,
                "avg_link_util": 7.8,
                "mcast_write_link_util": 1.2,
            }
        )
    return {
        "common_info": {"version": "1.0.0", "arch": "wormhole_b0"},
        "chips": {"0": {}},
        "zones": [],
        "noc_transfers": transfers,
        "timestep_data": timesteps,
    }


@pytest.fixture
def make_npe_instance(app):
    """Register an instance pointing at an on-disk NPE file (or none).

    Returns the ``instance_id`` to pass as the ``instanceId`` query param.
    """
    counter = [0]

    def _make(npe_bytes: bytes | None, suffix: str = ".json") -> str:
        counter[0] += 1
        instance_id = f"pytest-npe-{counter[0]}"
        npe_path = None
        if npe_bytes is not None:
            path = (
                Path(app.config["APP_DATA_DIRECTORY"]) / f"trace-{counter[0]}{suffix}"
            )
            path.write_bytes(npe_bytes)
            npe_path = str(path)

        with app.app_context():
            db.session.add(
                InstanceTable(
                    instance_id=instance_id,
                    active_report={},
                    npe_path=npe_path,
                )
            )
            db.session.commit()
        return instance_id

    return _make


def test_summary_happy_path(client, make_npe_instance):
    instance_id = make_npe_instance(orjson.dumps(_make_npe_object(n_timesteps=4)))
    resp = client.get(f"{API}/npe/summary", query_string={"instanceId": instance_id})

    assert resp.status_code == 200
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    body = resp.get_json()
    assert body["n_timesteps"] == 4
    assert isinstance(body["timesteps"], dict)
    assert len(body["timesteps"]["active_count"]) == 4
    assert body["has_fabric_events"] is False


def test_summary_reports_fabric_events_for_a_fabric_trace(client, make_npe_instance):
    obj = _make_npe_object(n_timesteps=4)
    obj["noc_transfers"][-1]["fabric_event_type"] = True
    instance_id = make_npe_instance(orjson.dumps(obj))

    resp = client.get(f"{API}/npe/summary", query_string={"instanceId": instance_id})

    assert resp.status_code == 200
    assert resp.get_json()["has_fabric_events"] is True


def test_summary_rebuilds_an_index_written_before_the_fabric_flag(
    client, make_npe_instance
):
    # read_summary reads has_fabric_events strictly; that is only safe because an
    # index from INDEX_VERSION 5 is rebuilt before it is read. #2356
    obj = _make_npe_object(n_timesteps=4)
    obj["noc_transfers"][-1]["fabric_event_type"] = True
    instance_id = make_npe_instance(orjson.dumps(obj))
    query = {"instanceId": instance_id}
    assert client.get(f"{API}/npe/summary", query_string=query).status_code == 200

    with client.application.app_context():
        npe_path = InstanceTable.query.filter_by(instance_id=instance_id).one().npe_path
    conn = sqlite3.connect(get_index_path(npe_path))
    with conn:
        conn.execute("DELETE FROM meta WHERE key = 'has_fabric_events'")
        conn.execute("UPDATE meta SET value = '5' WHERE key = 'index_version'")
    conn.close()

    resp = client.get(f"{API}/npe/summary", query_string=query)

    assert resp.status_code == 200
    assert resp.get_json()["has_fabric_events"] is True


def test_window_happy_path(client, make_npe_instance):
    instance_id = make_npe_instance(orjson.dumps(_make_npe_object(n_timesteps=4)))
    resp = client.get(
        f"{API}/npe/window", query_string={"instanceId": instance_id, "t": 1}
    )

    assert resp.status_code == 200
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    body = resp.get_json()
    assert body["t"] == 1
    assert body["timestep"]["active_transfers"] == [0, 1, 2]
    assert len(body["transfers"]) == 3


def test_summary_missing_file_is_404(client, make_npe_instance):
    instance_id = make_npe_instance(None)
    resp = client.get(f"{API}/npe/summary", query_string={"instanceId": instance_id})
    assert resp.status_code == 404


def test_window_missing_file_is_404(client, make_npe_instance):
    instance_id = make_npe_instance(None)
    resp = client.get(
        f"{API}/npe/window", query_string={"instanceId": instance_id, "t": 0}
    )
    assert resp.status_code == 404


def test_window_out_of_range_timestep_is_404(client, make_npe_instance):
    instance_id = make_npe_instance(orjson.dumps(_make_npe_object(n_timesteps=2)))
    resp = client.get(
        f"{API}/npe/window", query_string={"instanceId": instance_id, "t": 99}
    )
    assert resp.status_code == 404


def test_window_non_integer_timestep_is_400(client, make_npe_instance):
    instance_id = make_npe_instance(orjson.dumps(_make_npe_object(n_timesteps=2)))
    resp = client.get(
        f"{API}/npe/window", query_string={"instanceId": instance_id, "t": "abc"}
    )
    assert resp.status_code == 400


def test_summary_malformed_report_is_422(client, make_npe_instance):
    instance_id = make_npe_instance(b"{not valid json")
    resp = client.get(f"{API}/npe/summary", query_string={"instanceId": instance_id})
    assert resp.status_code == 422


def test_summary_corrupt_zst_is_422(client, make_npe_instance):
    # .zst is the production format; a truncated/corrupt upload raises zstd.Error,
    # which is NOT a ValueError — without the explicit arm it fell through to 500.
    instance_id = make_npe_instance(b"not-a-valid-zstd-frame", suffix=".zst")
    resp = client.get(f"{API}/npe/summary", query_string={"instanceId": instance_id})
    assert resp.status_code == 422


def test_window_corrupt_zst_is_422(client, make_npe_instance):
    instance_id = make_npe_instance(b"not-a-valid-zstd-frame", suffix=".zst")
    resp = client.get(
        f"{API}/npe/window", query_string={"instanceId": instance_id, "t": 0}
    )
    assert resp.status_code == 422


def test_summary_missing_instance_id_is_400(client):
    resp = client.get(f"{API}/npe/summary")
    assert resp.status_code == 400


def test_summary_forbidden_under_server_mode(client, make_npe_instance, app):
    # @local_only: the windowed routes must refuse SERVER_MODE (the endpoint is
    # blueprint-registered unconditionally, so the client SERVER_MODE gate can't
    # protect it on a hosted deploy — see views.py comment).
    instance_id = make_npe_instance(orjson.dumps(_make_npe_object(n_timesteps=2)))
    app.config["SERVER_MODE"] = True
    resp = client.get(f"{API}/npe/summary", query_string={"instanceId": instance_id})
    assert resp.status_code == 403


def test_window_forbidden_under_server_mode(client, make_npe_instance, app):
    # Window shares the same @local_only decorator stack and is the other half of
    # the index-build DoS/disk surface, so it must 403 under SERVER_MODE too.
    instance_id = make_npe_instance(orjson.dumps(_make_npe_object(n_timesteps=2)))
    app.config["SERVER_MODE"] = True
    resp = client.get(
        f"{API}/npe/window", query_string={"instanceId": instance_id, "t": 1}
    )
    assert resp.status_code == 403


@pytest.fixture
def performance_trace(app, tmp_path, monkeypatch):
    """Register an instance whose performance report holds one NPE trace.

    Returns the instance id, the report's `npe_viz` folder and the app data directory
    the cached indexes go under, both inside `tmp_path`.
    """
    app_data = tmp_path / "app-data"
    monkeypatch.setitem(app.config, "APP_DATA_DIRECTORY", str(app_data))
    report = tmp_path / "perf-run"
    npe_viz = report / NPEQueries.NPE_FOLDER
    npe_viz.mkdir(parents=True)
    (npe_viz / "_ID7.npeviz.json").write_bytes(
        orjson.dumps(_make_npe_object(n_timesteps=4))
    )
    instance_id = f"pytest-npe-perf-{tmp_path.name}"
    with app.app_context():
        db.session.add(
            InstanceTable(
                instance_id=instance_id,
                active_report={},
                performance_path=str(report),
            )
        )
        db.session.commit()
    return instance_id, npe_viz, app_data


def _read_performance_trace_index(client, route: str, instance_id: str, **params):
    return client.get(
        f"{API}/npe/{route}", query_string={"instanceId": instance_id, **params}
    )


def test_both_index_routes_read_a_performance_report_trace_named_by_filename(
    client, performance_trace
):
    instance_id, _, _ = performance_trace

    summary = _read_performance_trace_index(
        client, "summary", instance_id, filename="_ID7.npeviz.json"
    )
    window = _read_performance_trace_index(
        client, "window", instance_id, filename="_ID7.npeviz.json", t=1
    )

    assert summary.status_code == 200
    assert summary.get_json()["n_timesteps"] == 4
    assert window.status_code == 200
    assert window.get_json()["timestep"]["active_transfers"] == [0, 1, 2]


def test_a_performance_report_trace_is_indexed_in_the_app_data_directory(
    client, performance_trace
):
    instance_id, npe_viz, app_data = performance_trace
    before = set(npe_viz.iterdir())

    _read_performance_trace_index(
        client, "summary", instance_id, filename="_ID7.npeviz.json"
    )

    assert set(npe_viz.iterdir()) == before
    index_folder = app_data / CACHED_INDEX_DIRECTORY_NAME
    assert len(list(index_folder.glob(f"*{INDEX_SUFFIX}"))) == 1


def test_the_app_data_indexes_are_bounded_by_the_configured_cap(
    client, performance_trace, app, monkeypatch
):
    instance_id, npe_viz, app_data = performance_trace
    (npe_viz / "_ID8.npeviz.json").write_bytes(
        orjson.dumps(_make_npe_object(n_timesteps=4))
    )
    # Room for one index only: opening a second trace evicts the first's, which no
    # longer counts as just used.
    monkeypatch.setitem(app.config, "NPE_INDEX_CACHE_MAX_BYTES", 1)
    monkeypatch.setattr(npe_index, "_RECENT_USE_SECONDS", 0)

    for name in ("_ID7.npeviz.json", "_ID8.npeviz.json"):
        response = _read_performance_trace_index(
            client, "summary", instance_id, filename=name
        )
        assert response.status_code == 200

    index_folder = app_data / CACHED_INDEX_DIRECTORY_NAME
    assert [path.name for path in index_folder.glob(f"*{INDEX_SUFFIX}")] == [
        get_cached_index_path(npe_viz / "_ID8.npeviz.json", index_folder).name
    ]


def test_the_cap_never_evicts_beside_uploaded_traces(
    client, make_npe_instance, app, monkeypatch
):
    """Two uploads indexed in one folder: a cap applied there would evict the first."""
    monkeypatch.setitem(app.config, "NPE_INDEX_CACHE_MAX_BYTES", 1)
    monkeypatch.setattr(npe_index, "_RECENT_USE_SECONDS", 0)
    first, second = (
        make_npe_instance(orjson.dumps(_make_npe_object(n_timesteps=2)))
        for _ in range(2)
    )

    for instance_id in (first, second):
        response = client.get(
            f"{API}/npe/summary", query_string={"instanceId": instance_id}
        )
        assert response.status_code == 200

    with app.app_context():
        npe_path = InstanceTable.query.filter_by(instance_id=first).one().npe_path
    assert get_index_path(npe_path).exists()


@pytest.mark.parametrize("route", ["summary", "window"])
def test_an_index_that_cannot_be_held_is_a_server_error(
    client, performance_trace, monkeypatch, route
):
    instance_id, _, _ = performance_trace

    def unavailable(*args, **kwargs):
        raise IndexUnavailable("evicted as soon as it was built")

    monkeypatch.setattr(views, "held_index", unavailable)

    response = _read_performance_trace_index(
        client, route, instance_id, filename="_ID7.npeviz.json", t=0
    )

    assert response.status_code == 500


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions that bind the caller",
)
def test_a_performance_report_trace_in_a_read_only_folder_is_indexed(
    client, performance_trace
):
    instance_id, npe_viz, _ = performance_trace
    npe_viz.chmod(0o555)
    try:
        response = _read_performance_trace_index(
            client, "summary", instance_id, filename="_ID7.npeviz.json"
        )
    finally:
        npe_viz.chmod(0o755)

    assert response.status_code == 200


@pytest.mark.parametrize("route", ["summary", "window"])
@pytest.mark.parametrize("filename", ["", ".", "..", "npe_viz/.."])
def test_the_index_routes_refuse_a_filename_that_names_no_trace(
    client, performance_trace, route, filename
):
    instance_id, _, _ = performance_trace

    response = _read_performance_trace_index(
        client, route, instance_id, filename=filename, t=0
    )

    assert response.status_code == 400


def test_the_index_routes_refuse_a_filename_that_names_a_folder(
    client, performance_trace
):
    instance_id, npe_viz, _ = performance_trace
    (npe_viz / "sub").mkdir()

    response = _read_performance_trace_index(
        client, "summary", instance_id, filename="sub"
    )

    assert response.status_code == 400


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_the_index_routes_refuse_a_link_in_npe_viz_to_a_file_elsewhere(
    client, performance_trace, tmp_path
):
    instance_id, npe_viz, _ = performance_trace
    outside = tmp_path / "outside.json"
    outside.write_bytes(orjson.dumps(_make_npe_object(n_timesteps=2)))
    (npe_viz / "linked.json").symlink_to(outside)

    response = _read_performance_trace_index(
        client, "summary", instance_id, filename="linked.json"
    )

    assert response.status_code == 400
    assert not get_index_path(str(outside)).exists()


@pytest.mark.parametrize("route", ["summary", "window"])
@pytest.mark.parametrize(
    "content",
    [b'[{"name": "_ID7.npeviz.json"}]', zstd.compress(b"[1, 2]")],
    ids=["json-array", "zst-array"],
)
def test_the_index_routes_answer_a_report_file_that_is_no_trace_with_422(
    client, performance_trace, route, content
):
    """Such as the report's own `manifest.json`, which is a JSON array."""
    instance_id, npe_viz, _ = performance_trace
    name = "manifest.json" if content.startswith(b"[") else "manifest.npeviz.zst"
    (npe_viz / name).write_bytes(content)

    response = _read_performance_trace_index(
        client, route, instance_id, filename=name, t=0
    )

    assert response.status_code == 422


@pytest.mark.parametrize("route", ["summary", "window"])
def test_the_index_routes_refuse_a_filename_past_the_filesystems_limit(
    client, performance_trace, route
):
    instance_id, _, _ = performance_trace

    response = _read_performance_trace_index(
        client, route, instance_id, filename="a" * 4096, t=0
    )

    assert response.status_code == 400


def test_the_index_routes_answer_a_missing_performance_report_trace_with_404(
    client, performance_trace
):
    instance_id, _, _ = performance_trace

    response = _read_performance_trace_index(
        client, "summary", instance_id, filename="absent.json"
    )

    assert response.status_code == 404


def test_the_index_routes_answer_a_filename_without_a_performance_report_with_404(
    client, make_npe_instance
):
    instance_id = make_npe_instance(orjson.dumps(_make_npe_object(n_timesteps=2)))

    response = _read_performance_trace_index(
        client, "summary", instance_id, filename="_ID7.npeviz.json"
    )

    assert response.status_code == 404


def test_an_uploaded_trace_is_still_indexed_beside_it(client, make_npe_instance, app):
    instance_id = make_npe_instance(orjson.dumps(_make_npe_object(n_timesteps=2)))

    client.get(f"{API}/npe/summary", query_string={"instanceId": instance_id})

    with app.app_context():
        npe_path = InstanceTable.query.filter_by(instance_id=instance_id).one().npe_path
    assert get_index_path(npe_path).exists()


@pytest.mark.parametrize("route", ["summary", "window"])
def test_a_performance_report_trace_is_still_refused_under_server_mode(
    client, performance_trace, app, route
):
    instance_id, _, app_data = performance_trace
    app.config["SERVER_MODE"] = True

    response = _read_performance_trace_index(
        client, route, instance_id, filename="_ID7.npeviz.json", t=0
    )

    assert response.status_code == 403
    assert not (app_data / CACHED_INDEX_DIRECTORY_NAME).exists()


def _post_npe(client, instance_id: str, files: Sequence[Tuple[bytes, str]]):
    """Post one NPE upload of `files`, each its stored bytes and its name."""
    return client.post(
        f"{API}/local/upload/npe",
        query_string={"instanceId": instance_id},
        data={"files": [(BytesIO(payload), name) for payload, name in files]},
        content_type="multipart/form-data",
    )


def _upload_npe(
    client, instance_id: str, payload: bytes, file_name: str = "trace.json"
) -> None:
    response = _post_npe(client, instance_id, [(payload, file_name)])
    assert response.get_json()["status"] == ConnectionTestStates.OK.value


def _stored_instance(client, instance_id: str) -> InstanceTable:
    with client.application.app_context():
        return InstanceTable.query.filter_by(instance_id=instance_id).one()


def _upload_memory_report(client, instance_id: str) -> str:
    """Upload a memory report and return the name its listing shows."""
    response = client.post(
        f"{API}/local/upload/profiler",
        query_string={"instanceId": instance_id},
        data={
            "files": [(BytesIO(b"not opened by the upload"), "memory-run/db.sqlite")]
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    # Success carries the folder's `path`; a refused upload is a 200 with a status.
    assert "path" in response.get_json(), response.get_data(as_text=True)
    return Path(_stored_instance(client, instance_id).profiler_path).parent.name


def _upload_performance_report(
    client, instance_id: str, extra_files: Sequence[Tuple[BytesIO, str]] = ()
) -> str:
    """Upload a performance report and return the name its listing shows."""
    response = client.post(
        f"{API}/local/upload/performance",
        query_string={"instanceId": instance_id},
        data={
            "files": [
                (BytesIO(b"csv,bytes\n"), "perf-run/profile_log_device.csv"),
                (BytesIO(b"op,perf\n"), "perf-run/ops_perf_results_2026.csv"),
                *extra_files,
            ]
        },
        content_type="multipart/form-data",
    )
    assert response.get_json()["status"] == ConnectionTestStates.OK.value
    return Path(_stored_instance(client, instance_id).performance_path).name


def _put_active_report(client, instance_id: str, active_report: dict):
    return client.put(
        f"{API}/instance",
        query_string={"instanceId": instance_id},
        json={"active_report": active_report},
    )


def _select(client, instance_id: str, kind: str, name: str) -> None:
    """Select a report the way the report pickers do, naming no NPE report."""
    response = _put_active_report(
        client,
        instance_id,
        {f"{kind}_name": name, f"{kind}_location": ReportLocation.LOCAL.value},
    )
    assert response.status_code == 200, response.get_data(as_text=True)


def _select_memory_report(client, instance_id, upload_npe):
    name = _upload_memory_report(client, instance_id)
    upload_npe()
    _select(client, instance_id, "profiler", name)


def _upload_a_memory_report(client, instance_id, upload_npe):
    upload_npe()
    _upload_memory_report(client, instance_id)


def _select_performance_report(client, instance_id, upload_npe):
    name = _upload_performance_report(client, instance_id)
    upload_npe()
    _select(client, instance_id, "performance", name)


def _upload_a_performance_report(client, instance_id, upload_npe):
    upload_npe()
    _upload_performance_report(client, instance_id)


@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "server-mode"])
@pytest.mark.parametrize(
    "then_change_another_report",
    [
        pytest.param(_select_memory_report, id="select-memory-report"),
        pytest.param(_upload_a_memory_report, id="upload-memory-report"),
        pytest.param(_select_performance_report, id="select-performance-report"),
        pytest.param(_upload_a_performance_report, id="upload-performance-report"),
    ],
)
def test_an_uploaded_npe_report_stays_readable_when_another_report_changes(
    app, client, server_mode, then_change_another_report
):
    """#2381: each of these updates repointed the NPE report at its upload folder."""
    app.config["SERVER_MODE"] = server_mode
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    instance_id = "pytest-npe-and-another-report"
    payload = orjson.dumps(_make_npe_object(n_timesteps=3))

    then_change_another_report(
        client, instance_id, lambda: _upload_npe(client, instance_id, payload)
    )

    assert Path(_stored_instance(client, instance_id).npe_path).read_bytes() == payload
    query = {"instanceId": instance_id}
    response = client.get(f"{API}/npe", query_string=query)
    assert response.status_code == 200
    assert response.get_data() == payload
    if not server_mode:
        summary = client.get(f"{API}/npe/summary", query_string=query)
        assert summary.status_code == 200
        assert summary.get_json()["n_timesteps"] == 3
        window = client.get(f"{API}/npe/window", query_string={**query, "t": 1})
        assert window.status_code == 200


def test_an_explicit_npe_path_wins_over_the_npe_name(app, client):
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    instance_id = "pytest-npe-explicit-path"
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    _upload_npe(client, instance_id, payload)
    first = _stored_instance(client, instance_id).npe_path
    other = orjson.dumps(_make_npe_object(n_timesteps=3))
    _upload_npe(client, instance_id, other, file_name="other.json")

    response = _put_active_report(
        client, instance_id, {"npe_name": "other", "npe_path": first}
    )

    assert response.status_code == 200
    assert _stored_instance(client, instance_id).npe_path == first
    npe = client.get(f"{API}/npe", query_string={"instanceId": instance_id})
    assert npe.status_code == 200
    assert npe.get_data() == payload


@pytest.mark.parametrize(
    "file_name", ["trace.json", "trace.npeviz.zst", "trace.zst", "trace.npeviz"]
)
def test_naming_an_npe_upload_finds_the_file_it_saved(app, client, file_name):
    """The folder and name the upload writes are the ones `get_npe_path` reads."""
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    instance_id = "pytest-npe-named"
    _upload_npe(client, instance_id, b"{}", file_name=file_name)
    uploaded = _stored_instance(client, instance_id)
    assert Path(uploaded.npe_path).name == file_name

    response = _put_active_report(
        client, instance_id, {"npe_name": uploaded.active_report["npe_name"]}
    )

    assert response.status_code == 200
    assert _stored_instance(client, instance_id).npe_path == uploaded.npe_path


@pytest.mark.parametrize("extension", NPE_UPLOAD_EXTENSIONS)
def test_every_accepted_npe_extension_uploads_names_and_serves(app, client, extension):
    """#2406: the upload check, `get_npe_path` and `GET /npe` each list the NPE
    formats; an extension added to the upload list alone fails here."""
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    instance_id = "pytest-npe-every-extension"
    file_name = f"trace{extension}"
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    # Its own literal, not `is_zstd_trace`: the predicate is what is under test.
    stored = zstd.compress(payload) if extension == ".zst" else payload
    _upload_npe(client, instance_id, stored, file_name=file_name)
    uploaded = _stored_instance(client, instance_id)

    response = _put_active_report(
        client, instance_id, {"npe_name": uploaded.active_report["npe_name"]}
    )

    assert response.status_code == 200
    assert _stored_instance(client, instance_id).npe_path == uploaded.npe_path
    npe = client.get(f"{API}/npe", query_string={"instanceId": instance_id})
    assert npe.status_code == 200
    assert npe.get_data() == payload


def test_an_npe_upload_named_only_by_its_extension_is_read_compressed(app, client):
    """A file named `.zst` passes the upload check but has no `Path.suffix`; it is
    still read as zstd frames."""
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    instance_id = "pytest-npe-bare-zst"
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    _upload_npe(client, instance_id, zstd.compress(payload), file_name=".zst")
    uploaded = _stored_instance(client, instance_id)

    response = _put_active_report(
        client, instance_id, {"npe_name": uploaded.active_report["npe_name"]}
    )

    assert response.status_code == 200
    npe = client.get(f"{API}/npe", query_string={"instanceId": instance_id})
    assert npe.status_code == 200
    assert npe.get_data() == payload


@pytest.mark.parametrize(
    "file_name, compressed",
    [("trace.npeviz.zst", True), (".zst", True), ("trace.json", False)],
)
def test_the_performance_npe_timeline_reads_each_trace_format(
    app, client, file_name, compressed
):
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    instance_id = "pytest-npe-timeline"
    _upload_performance_report(client, instance_id)
    npe_folder = Path(_stored_instance(client, instance_id).performance_path, "npe_viz")
    npe_folder.mkdir(exist_ok=True)
    timeline = _make_npe_object(n_timesteps=2)
    payload = orjson.dumps(timeline)
    (npe_folder / file_name).write_bytes(
        zstd.compress(payload) if compressed else payload
    )

    response = client.get(
        f"{API}/performance/npe/timeline",
        query_string={"instanceId": instance_id, "filename": file_name},
    )

    assert response.status_code == 200
    assert response.get_json() == timeline


def test_a_refused_npe_upload_names_every_accepted_extension(client):
    response = client.post(
        f"{API}/local/upload/npe",
        query_string={"instanceId": "pytest-npe-refused"},
        data={"files": [(BytesIO(b"{}"), "trace.txt")]},
        content_type="multipart/form-data",
    )

    body = response.get_json()
    assert body["status"] == ConnectionTestStates.FAILED.value
    for extension in NPE_UPLOAD_EXTENSIONS:
        assert extension in body["message"]


def test_npe_reads_a_file_of_another_extension_as_json(app, client, tmp_path):
    """A local `PUT /instance` may store any path; `/npe` reads it as the index
    routes do, as JSON unless it ends in `.zst`."""
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    instance_id = "pytest-npe-other-extension"
    _upload_npe(client, instance_id, b"{}")
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    other = tmp_path / "trace.txt"
    other.write_bytes(payload)

    response = _put_active_report(client, instance_id, {"npe_path": str(other)})

    assert response.status_code == 200
    npe = client.get(f"{API}/npe", query_string={"instanceId": instance_id})
    assert npe.status_code == 200
    assert npe.get_data() == payload


@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "server-mode"])
def test_an_empty_npe_name_clears_the_npe_report(app, client, server_mode):
    app.config["SERVER_MODE"] = server_mode
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    instance_id = "pytest-npe-cleared"
    _upload_npe(client, instance_id, orjson.dumps(_make_npe_object(n_timesteps=2)))

    response = _put_active_report(client, instance_id, {"npe_name": ""})

    assert response.status_code == 200
    instance = _stored_instance(client, instance_id)
    assert instance.npe_path is None
    assert "npe_name" not in instance.active_report
    npe = client.get(f"{API}/npe", query_string={"instanceId": instance_id})
    assert npe.status_code == 404


def _stored_as(file_name: str, payload: bytes) -> bytes:
    return zstd.compress(payload) if file_name.endswith(".zst") else payload


def _serve_hosted(app, max_trace_bytes: int) -> None:
    app.config["SERVER_MODE"] = True
    app.config["MAX_NPE_TRACE_BYTES"] = max_trace_bytes
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])


def _npe_upload_folder(app) -> Path:
    return Path(app.config["LOCAL_DATA_DIRECTORY"], app.config["NPE_DIRECTORY_NAME"])


def _upload_both_traces(client, instance_id: str, stored: bytes, file_name: str):
    """Upload `stored` as the NPE report, and in a performance report's `npe_viz`."""
    _upload_npe(client, instance_id, stored, file_name)
    _upload_performance_report(
        client, instance_id, [(BytesIO(stored), f"perf-run/npe_viz/{file_name}")]
    )


def _read_both_traces(client, instance_id: str, file_name: str) -> list:
    return [
        client.get(f"{API}/npe", query_string={"instanceId": instance_id}),
        client.get(
            f"{API}/performance/npe/timeline",
            query_string={"instanceId": instance_id, "filename": file_name},
        ),
    ]


def _assert_npe_upload_not_kept(app, client, instance_id: str) -> None:
    """A refused upload left no file, no NPE report and no session record."""
    assert list(_npe_upload_folder(app).iterdir()) == []
    assert _stored_instance(client, instance_id).npe_path is None
    with client.session_transaction() as hosted_session:
        assert NPE_UPLOADS_SESSION_KEY not in hosted_session


@pytest.mark.parametrize("file_name", ["trace.json", "trace.npeviz.zst"])
def test_a_hosted_npe_upload_past_the_trace_cap_is_refused_and_not_kept(
    app, client, file_name
):
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    _serve_hosted(app, max_trace_bytes=len(payload) - 1)
    instance_id = "pytest-npe-past-cap"
    stored = _stored_as(file_name, payload)

    response = _post_npe(client, instance_id, [(stored, file_name)])

    assert response.status_code == 413
    assert f"{len(payload) - 1:,} bytes" in response.get_json()["error"]
    _assert_npe_upload_not_kept(app, client, instance_id)


def test_a_hosted_zst_upload_whose_frames_declare_no_size_is_refused_and_not_kept(
    app, client
):
    _serve_hosted(app, max_trace_bytes=1 << 20)
    instance_id = "pytest-npe-unsized"
    unsized = unsized_frame(orjson.dumps(_make_npe_object(n_timesteps=2)))

    response = _post_npe(client, instance_id, [(unsized, "trace.npeviz.zst")])

    assert response.status_code == 422
    assert "declare" in response.get_json()["error"]
    _assert_npe_upload_not_kept(app, client, instance_id)


@pytest.mark.parametrize(
    "stored",
    [orjson.dumps(_make_npe_object(n_timesteps=2)), b""],
    ids=["plain-json", "empty"],
)
def test_a_hosted_zst_upload_that_is_not_zstd_is_refused_and_not_kept(
    app, client, stored
):
    """Its size can't be read from frames it doesn't have, and the message says it
    may not be zstd at all rather than only that a frame lacks its size."""
    _serve_hosted(app, max_trace_bytes=1 << 20)
    instance_id = "pytest-npe-not-zstd"

    response = _post_npe(client, instance_id, [(stored, "trace.npeviz.zst")])

    assert response.status_code == 422
    assert "isn't zstd-compressed" in response.get_json()["error"]
    _assert_npe_upload_not_kept(app, client, instance_id)


def test_a_refused_hosted_npe_upload_leaves_the_earlier_one_served(app, client):
    """Each hosted upload gets its own folder prefix, so the refusal removes only the
    file it saved, even under the same name."""
    first = orjson.dumps(_make_npe_object(n_timesteps=2))
    _serve_hosted(app, max_trace_bytes=len(first))
    instance_id = "pytest-npe-refused-after-valid"
    _upload_npe(client, instance_id, first)
    served = _stored_instance(client, instance_id).npe_path

    over_cap = orjson.dumps(_make_npe_object(n_timesteps=3))
    response = _post_npe(client, instance_id, [(over_cap, "trace.json")])

    assert response.status_code == 413
    assert _stored_instance(client, instance_id).npe_path == served
    assert list(_npe_upload_folder(app).iterdir()) == [Path(served)]
    with client.session_transaction() as hosted_session:
        assert hosted_session[NPE_UPLOADS_SESSION_KEY] == [Path(served).name]
    npe = client.get(f"{API}/npe", query_string={"instanceId": instance_id})
    assert npe.status_code == 200
    assert npe.get_data() == first


def test_a_hosted_npe_upload_with_one_trace_past_the_cap_keeps_neither(app, client):
    small = orjson.dumps(_make_npe_object(n_timesteps=2))
    big = orjson.dumps(_make_npe_object(n_timesteps=3))
    _serve_hosted(app, max_trace_bytes=len(small))
    instance_id = "pytest-npe-mixed-upload"

    response = _post_npe(
        client, instance_id, [(small, "small.json"), (big, "big.json")]
    )

    assert response.status_code == 413
    _assert_npe_upload_not_kept(app, client, instance_id)


def test_a_hosted_zst_larger_on_disk_than_the_cap_is_refused_by_its_file_size(
    app, client
):
    """Its JSON fits, so the refusal names the file's size rather than the JSON's."""
    stored = padded_zst(orjson.dumps(_make_npe_object(n_timesteps=2)))
    _serve_hosted(app, max_trace_bytes=len(stored) - 1)
    instance_id = "pytest-npe-zst-file-past-cap"

    response = _post_npe(client, instance_id, [(stored, "trace.npeviz.zst")])

    assert response.status_code == 413
    error = response.get_json()["error"]
    assert f"compressed file of more than {len(stored) - 1:,} bytes" in error
    assert "of JSON" not in error
    _assert_npe_upload_not_kept(app, client, instance_id)


@pytest.mark.parametrize("file_name", ["trace.json", "trace.npeviz.zst"])
def test_a_stored_trace_past_the_hosted_cap_is_refused_by_both_reads(
    app, client, file_name
):
    """A trace that reached disk before the cap, or in a performance report, which the
    upload doesn't size, is refused when it is opened."""
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    _serve_hosted(app, max_trace_bytes=len(payload))
    instance_id = "pytest-npe-stored-past-cap"
    _upload_both_traces(client, instance_id, _stored_as(file_name, payload), file_name)
    app.config["MAX_NPE_TRACE_BYTES"] = len(payload) - 1

    for response in _read_both_traces(client, instance_id, file_name):
        assert response.status_code == 413
        assert f"{len(payload) - 1:,} bytes" in response.get_json()["error"]


def test_a_stored_zst_larger_on_disk_than_the_cap_is_refused_by_both_reads(app, client):
    """Its JSON fits, so both reads name the compressed file's size."""
    stored = padded_zst(orjson.dumps(_make_npe_object(n_timesteps=2)))
    _serve_hosted(app, max_trace_bytes=len(stored))
    instance_id = "pytest-npe-stored-zst-file-past-cap"
    file_name = "trace.npeviz.zst"
    _upload_both_traces(client, instance_id, stored, file_name)
    app.config["MAX_NPE_TRACE_BYTES"] = len(stored) - 1

    for response in _read_both_traces(client, instance_id, file_name):
        assert response.status_code == 413
        error = response.get_json()["error"]
        assert f"compressed file of more than {len(stored) - 1:,} bytes" in error


def test_a_stored_zst_whose_frames_declare_no_size_is_refused_by_both_hosted_reads(
    app, client
):
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    _serve_hosted(app, max_trace_bytes=1 << 20)
    instance_id = "pytest-npe-stored-unsized"
    file_name = "trace.npeviz.zst"
    _upload_both_traces(client, instance_id, zstd.compress(payload), file_name)
    instance = _stored_instance(client, instance_id)
    for stored in (
        Path(instance.npe_path),
        Path(instance.performance_path, "npe_viz", file_name),
    ):
        stored.write_bytes(unsized_frame(payload))

    for response in _read_both_traces(client, instance_id, file_name):
        assert response.status_code == 422
        assert "declare" in response.get_json()["error"]


def test_a_trace_that_grows_while_it_is_read_is_refused_by_both_hosted_reads(
    app, client, monkeypatch
):
    """How both reads answer the reader's refusal; `test_npe_index` grows a real file."""
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    _serve_hosted(app, max_trace_bytes=1 << 20)
    instance_id = "pytest-npe-grew"
    _upload_both_traces(client, instance_id, payload, "trace.json")

    def grown(npe_path, max_bytes=None):
        raise TraceChanged("it grew while it was read")

    monkeypatch.setattr("ttnn_visualizer.views.read_trace_json", grown)
    monkeypatch.setattr("ttnn_visualizer.csv_queries.read_trace_json", grown)

    for response in _read_both_traces(client, instance_id, "trace.json"):
        assert response.status_code == 422
        assert "changed while it was read" in response.get_json()["error"]


def test_a_refusal_the_routes_do_not_name_gets_a_generic_422_from_both_reads(
    app, client, monkeypatch
):
    """A reason the routes don't know is not reported as one they do."""
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    _serve_hosted(app, max_trace_bytes=1 << 20)
    instance_id = "pytest-npe-other-refusal"
    _upload_both_traces(client, instance_id, payload, "trace.json")

    def refused(npe_path, max_bytes=None):
        raise TraceRefused("a reason the routes don't name")

    monkeypatch.setattr("ttnn_visualizer.views.read_trace_json", refused)
    monkeypatch.setattr("ttnn_visualizer.csv_queries.read_trace_json", refused)

    for response in _read_both_traces(client, instance_id, "trace.json"):
        assert response.status_code == 422
        assert response.get_json()["error"] == "The NPE trace can't be opened."


@pytest.mark.parametrize("file_name", ["trace.json", "trace.npeviz.zst"])
def test_a_trace_at_the_hosted_cap_is_served_byte_for_byte_by_both_reads(
    app, client, file_name
):
    # Indented, so a parse and re-dump on either read would compact it and fail here.
    payload = json.dumps(_make_npe_object(n_timesteps=3), indent=2).encode()
    _serve_hosted(app, max_trace_bytes=len(payload))
    instance_id = "pytest-npe-at-cap"
    _upload_both_traces(client, instance_id, _stored_as(file_name, payload), file_name)

    for response in _read_both_traces(client, instance_id, file_name):
        assert response.status_code == 200
        assert response.mimetype == "application/json"
        assert response.get_data() == payload


@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "hosted"])
@pytest.mark.parametrize(
    "stored",
    [b'{"timestep_data": [{"start_cycle": 0', b'{"timestep_data": [], "x": NaN}'],
    ids=["cut-off", "nan"],
)
def test_both_reads_pass_a_trace_through_without_parsing_it(
    app, client, server_mode, stored
):
    """The client parses the trace and reports JSON it can't read, as it does for a
    trace from `GET /npe`, which never parsed it."""
    _serve_hosted(app, max_trace_bytes=1 << 20)
    app.config["SERVER_MODE"] = server_mode
    instance_id = "pytest-npe-unparsed"
    _upload_both_traces(client, instance_id, stored, "trace.json")

    for response in _read_both_traces(client, instance_id, "trace.json"):
        assert response.status_code == 200
        assert response.mimetype == "application/json"
        assert response.get_data() == stored


@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "hosted"])
def test_the_timeline_answers_an_absent_trace_with_an_empty_object(
    app, client, server_mode
):
    _serve_hosted(app, max_trace_bytes=1 << 20)
    app.config["SERVER_MODE"] = server_mode
    instance_id = "pytest-npe-timeline-absent"
    _upload_both_traces(client, instance_id, b"{}", "trace.json")

    response = client.get(
        f"{API}/performance/npe/timeline",
        query_string={"instanceId": instance_id, "filename": "absent.json"},
    )

    assert response.status_code == 200
    assert response.get_json() == {}


@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "hosted"])
@pytest.mark.parametrize("filename", [".", "..", "npe_viz/.."])
def test_the_timeline_refuses_a_filename_that_names_no_file(
    app, client, server_mode, filename
):
    """Each names a folder once only its last part is kept."""
    _serve_hosted(app, max_trace_bytes=1 << 20)
    app.config["SERVER_MODE"] = server_mode
    instance_id = "pytest-npe-timeline-folder"
    _upload_both_traces(client, instance_id, b"{}", "trace.json")

    response = client.get(
        f"{API}/performance/npe/timeline",
        query_string={"instanceId": instance_id, "filename": filename},
    )

    assert response.status_code == 400


@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "hosted"])
def test_the_timeline_refuses_a_filename_that_names_a_folder_inside_npe_viz(
    app, client, server_mode
):
    _serve_hosted(app, max_trace_bytes=1 << 20)
    app.config["SERVER_MODE"] = server_mode
    instance_id = "pytest-npe-timeline-subfolder"
    _upload_both_traces(client, instance_id, b"{}", "trace.json")
    performance_path = _stored_instance(client, instance_id).performance_path
    Path(performance_path, "npe_viz", "sub").mkdir()

    response = client.get(
        f"{API}/performance/npe/timeline",
        query_string={"instanceId": instance_id, "filename": "sub"},
    )

    assert response.status_code == 400


@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "hosted"])
def test_both_reads_refuse_a_zst_that_does_not_decompress_with_a_422(
    app, client, server_mode
):
    """Cut short, so its frame still declares its size and only decompressing fails."""
    payload = orjson.dumps(_make_npe_object(n_timesteps=3))
    _serve_hosted(app, max_trace_bytes=1 << 20)
    app.config["SERVER_MODE"] = server_mode
    instance_id = "pytest-npe-corrupt-zst"
    file_name = "trace.npeviz.zst"
    _upload_both_traces(client, instance_id, zstd.compress(payload)[:-8], file_name)

    for response in _read_both_traces(client, instance_id, file_name):
        assert response.status_code == 422


@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "hosted"])
def test_both_reads_send_the_stored_trace_with_nosniff(app, client, server_mode):
    """Neither read checks that the stored bytes are JSON, so the browser is told not
    to guess another type for them."""
    _serve_hosted(app, max_trace_bytes=1 << 20)
    app.config["SERVER_MODE"] = server_mode
    instance_id = "pytest-npe-nosniff"
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    _upload_both_traces(client, instance_id, payload, "trace.json")

    for response in _read_both_traces(client, instance_id, "trace.json"):
        assert response.status_code == 200
        assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize("file_name", ["trace.json", "trace.npeviz.zst"])
def test_local_mode_does_not_cap_npe_traces(app, client, file_name):
    app.config["MAX_NPE_TRACE_BYTES"] = 1
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    payload = orjson.dumps(_make_npe_object(n_timesteps=2))
    instance_id = "pytest-npe-local-uncapped"

    _upload_both_traces(client, instance_id, _stored_as(file_name, payload), file_name)

    for response in _read_both_traces(client, instance_id, file_name):
        assert response.status_code == 200
        assert response.get_data() == payload


# One entry as tt-npe writes its manifest, indented two spaces.
_NPE_MANIFEST = json.dumps(
    [{"global_call_count": 2049, "file": "_ID2049.npeviz.zst"}], indent=2
).encode()


def _upload_npe_manifest(client, instance_id: str, manifest: bytes) -> None:
    _upload_performance_report(
        client, instance_id, [(BytesIO(manifest), "perf-run/npe_viz/manifest.json")]
    )


def _read_npe_manifest(client, instance_id: str):
    return client.get(
        f"{API}/performance/npe/manifest", query_string={"instanceId": instance_id}
    )


def test_a_hosted_npe_manifest_past_its_limit_is_refused_unparsed(
    app, client, monkeypatch
):
    # Not JSON, so parsing it before the size check would fail rather than refuse it.
    manifest = b"[" + b" " * len(_NPE_MANIFEST)
    _serve_hosted(app, max_trace_bytes=1 << 20)
    limit = len(manifest) - 1
    monkeypatch.setattr("ttnn_visualizer.views.MAX_HOSTED_NPE_MANIFEST_BYTES", limit)
    instance_id = "pytest-npe-manifest-past-limit"
    _upload_npe_manifest(client, instance_id, manifest)

    response = _read_npe_manifest(client, instance_id)

    assert response.status_code == 413
    error = response.get_json()["error"]
    assert f"NPE manifest is larger than {limit:,} bytes" in error


def test_a_manifest_that_grew_past_the_limit_after_its_size_was_read_is_refused(
    tmp_path, monkeypatch
):
    """The limit holds on the bytes read, not only on the size first seen."""
    manifest = tmp_path / NPEQueries.NPE_FOLDER / NPEQueries.MANIFEST_FILE
    manifest.parent.mkdir()
    manifest.write_bytes(_NPE_MANIFEST)
    instance = Instance(
        instance_id="pytest-npe-manifest-grew", performance_path=str(tmp_path)
    )

    with monkeypatch.context() as patched:
        # As if the first 16 bytes were all of it when its size was read.
        patched.setattr(os, "fstat", lambda fd: SimpleNamespace(st_size=16))
        with pytest.raises(NPEManifestTooLarge):
            NPEQueries.get_npe_manifest(instance, len(_NPE_MANIFEST) - 1)
        manifest_read = NPEQueries.get_npe_manifest(instance, len(_NPE_MANIFEST))

    assert manifest_read == json.loads(_NPE_MANIFEST)


def test_a_hosted_npe_manifest_at_its_limit_is_served(app, client, monkeypatch):
    _serve_hosted(app, max_trace_bytes=1 << 20)
    monkeypatch.setattr(
        "ttnn_visualizer.views.MAX_HOSTED_NPE_MANIFEST_BYTES", len(_NPE_MANIFEST)
    )
    instance_id = "pytest-npe-manifest-at-limit"
    _upload_npe_manifest(client, instance_id, _NPE_MANIFEST)

    response = _read_npe_manifest(client, instance_id)

    assert response.status_code == 200
    assert response.mimetype == "application/json"
    assert response.get_json() == json.loads(_NPE_MANIFEST)


def test_local_mode_does_not_limit_the_npe_manifest(app, client, monkeypatch):
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    monkeypatch.setattr("ttnn_visualizer.views.MAX_HOSTED_NPE_MANIFEST_BYTES", 1)
    instance_id = "pytest-npe-manifest-local"
    _upload_npe_manifest(client, instance_id, _NPE_MANIFEST)

    response = _read_npe_manifest(client, instance_id)

    assert response.status_code == 200
    assert response.get_json() == json.loads(_NPE_MANIFEST)


@pytest.mark.parametrize("server_mode", [False, True], ids=["local", "hosted"])
def test_a_missing_npe_manifest_is_still_an_empty_list(
    app, client, monkeypatch, server_mode
):
    _serve_hosted(app, max_trace_bytes=1 << 20)
    app.config["SERVER_MODE"] = server_mode
    monkeypatch.setattr("ttnn_visualizer.views.MAX_HOSTED_NPE_MANIFEST_BYTES", 1)
    instance_id = "pytest-npe-manifest-missing"
    _upload_performance_report(client, instance_id)

    response = _read_npe_manifest(client, instance_id)

    assert response.status_code == 200
    assert response.get_json() == []
