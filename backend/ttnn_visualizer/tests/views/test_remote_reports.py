# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import shlex
import sqlite3
import subprocess
from http import HTTPStatus
from pathlib import Path
from typing import Optional
from unittest.mock import patch
from urllib.parse import unquote

import pytest
from ttnn_visualizer.decorators import ACTIVE_MEMORY_REPORT_HEADER
from ttnn_visualizer.enums import (
    ConnectionTestStates,
    HostKeyIssue,
    RemoteConnectionFailureReason,
    SyncMethod,
)
from ttnn_visualizer.exceptions import (
    AuthenticationFailedException,
    HostKeyVerificationFailedException,
    RemoteConnectionException,
    SSHException,
)
from ttnn_visualizer.models import (
    Instance,
    RemoteConnection,
    RemoteReportFolder,
    folder_segment_from_remote_path,
    split_rank_suffix,
)
from ttnn_visualizer.report_fingerprint import (
    performance_run_fingerprint,
    profiler_run_fingerprint,
)
from ttnn_visualizer.sftp_operations import (
    _MISSING_ROOT_EXIT_CODE,
    _NOT_A_DIRECTORY_EXIT_CODE,
    MULTIHOST_REPORT_LAYOUT_HINT,
    MULTIHOST_REPORT_PARENT_GLOB,
    TEST_PROFILER_FILE,
    RemoteFolderSearch,
    RemoteReportPathOutcome,
    RemoteSearchRootState,
    _find_performance_report_folders,
    _report_search_command,
    check_remote_path_for_reports,
    find_folders_by_files,
    get_remote_performance_folders,
    get_remote_profiler_folders,
    read_remote_report_last_modified,
)
from ttnn_visualizer.ssh_client import raise_for_ssh_subprocess_error
from ttnn_visualizer.tests.test_ssh_host_key_errors import CHANGED_HOST_STDERR
from ttnn_visualizer.views import (
    _apply_requested_performance_name,
    _report_search_status,
    _safe_report_folder_name,
)


@pytest.fixture(autouse=True)
def _no_remote_mtime_refresh():
    """`/remote/sync` re-reads the synced report's remote time over SSH afterwards.

    Without this every sync test would spawn a real `ssh` to its fake host. Tests of
    the refresh itself patch it again, which takes precedence inside their block.
    """
    with patch(
        "ttnn_visualizer.views.read_remote_report_last_modified",
        side_effect=lambda _connection, folder, **_kwargs: folder.lastModified,
    ):
        yield


def _found(folders: list) -> RemoteFolderSearch:
    """A search that reached its root, which is the case unless a test says otherwise."""
    return RemoteFolderSearch(folders=folders, root_state=RemoteSearchRootState.PRESENT)


def _missing() -> RemoteFolderSearch:
    """A search whose root was not there, so it says nothing about reports."""
    return RemoteFolderSearch(folders=[], root_state=RemoteSearchRootState.MISSING)


def _unsettled() -> RemoteFolderSearch:
    """A search that never got an answer, so its root's state is still open."""
    return RemoteFolderSearch(folders=[], root_state=RemoteSearchRootState.UNKNOWN)


def _not_a_directory() -> RemoteFolderSearch:
    """A search whose root is there but cannot hold reports."""
    return RemoteFolderSearch(
        folders=[], root_state=RemoteSearchRootState.NOT_A_DIRECTORY
    )


def _counted(count: int) -> RemoteReportPathOutcome:
    """The outcome of a search that reached its root and matched ``count`` reports."""
    return RemoteReportPathOutcome(
        root_state=RemoteSearchRootState.PRESENT, report_count=count
    )


def _remote_connection_payload():
    return {
        "name": "test-remote",
        "username": "tester",
        "host": "remote.example.com",
        "port": 22,
        "profilerPath": "/remote/profiler/reports",
        "performancePath": "/remote/performance/reports",
    }


def _write_valid_performance_report(
    report_dir: Path, *, with_tracy: bool = True
) -> None:
    report_dir.mkdir(parents=True)
    (report_dir / "profile_log_device.csv").write_text("x")
    (report_dir / "ops_perf_results_0.csv").write_text("x")
    if with_tracy:
        (report_dir / "tracy_profile_log_host.tracy").write_bytes(b"x")


def test_remote_profiler_returns_204_when_no_reports(app, client):
    app.config["SERVER_MODE"] = False

    with patch("ttnn_visualizer.views.get_remote_profiler_folders", return_value=[]):
        response = client.post(
            "/api/remote/profiler-reports", json=_remote_connection_payload()
        )

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert response.data == b""


def test_remote_profiler_returns_json_when_reports_exist(app, client):
    app.config["SERVER_MODE"] = False
    app.config["REMOTE_DATA_DIRECTORY"] = Path(app.config["REMOTE_DATA_DIRECTORY"])

    folders = [
        RemoteReportFolder(
            reportName="resnet50",
            remotePath="/remote/profiler/reports/resnet50",
            lastModified=100,
            syncedName="resnet50",
        )
    ]
    expected_local_path = str(
        Path(app.config["REMOTE_DATA_DIRECTORY"])
        / "remote.example.com"
        / app.config["PROFILER_DIRECTORY_NAME"]
        / "resnet50"
    )

    with (
        patch(
            "ttnn_visualizer.views.get_remote_profiler_folders", return_value=folders
        ),
        patch(
            "ttnn_visualizer.views.read_last_synced_file", return_value=123
        ) as read_last_synced,
    ):
        response = client.post(
            "/api/remote/profiler-reports", json=_remote_connection_payload()
        )

    assert response.status_code == HTTPStatus.OK
    data = response.get_json()
    assert isinstance(data, list)
    assert len(data) == 1
    assert data[0]["reportName"] == "resnet50"
    assert data[0]["remotePath"] == "/remote/profiler/reports/resnet50"
    assert data[0]["lastModified"] == 100
    assert data[0]["lastSynced"] == 123
    read_last_synced.assert_called_once_with(expected_local_path)


def test_remote_performance_returns_204_when_no_reports(app, client):
    app.config["SERVER_MODE"] = False

    with patch("ttnn_visualizer.views.get_remote_performance_folders", return_value=[]):
        response = client.post(
            "/api/remote/performance-reports", json=_remote_connection_payload()
        )

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert response.data == b""


def test_remote_performance_returns_json_when_reports_exist(app, client):
    app.config["SERVER_MODE"] = False
    app.config["REMOTE_DATA_DIRECTORY"] = Path(app.config["REMOTE_DATA_DIRECTORY"])

    folders = [
        RemoteReportFolder(
            reportName="bert",
            remotePath="/remote/performance/reports/bert",
            lastModified=200,
            syncedName="bert",
        )
    ]
    expected_local_path = str(
        Path(app.config["REMOTE_DATA_DIRECTORY"])
        / "remote.example.com"
        / app.config["PERFORMANCE_DIRECTORY_NAME"]
        / "bert"
    )

    with (
        patch(
            "ttnn_visualizer.views.get_remote_performance_folders", return_value=folders
        ),
        patch(
            "ttnn_visualizer.views.read_last_synced_file", return_value=456
        ) as read_last_synced,
    ):
        response = client.post(
            "/api/remote/performance-reports", json=_remote_connection_payload()
        )

    assert response.status_code == HTTPStatus.OK
    data = response.get_json()
    assert isinstance(data, list)
    assert len(data) == 1
    assert data[0]["reportName"] == "bert"
    assert data[0]["remotePath"] == "/remote/performance/reports/bert"
    assert data[0]["lastModified"] == 200
    assert data[0]["lastSynced"] == 456
    read_last_synced.assert_called_once_with(expected_local_path)


def _write_readable_profiler_report(report_dir: Path) -> None:
    report_dir.mkdir(parents=True)
    connection = sqlite3.connect(report_dir / "db.sqlite")
    connection.execute("CREATE TABLE operations (operation_id int)")
    connection.close()


@pytest.mark.parametrize(
    ("endpoint", "lister", "directory_key", "write_report", "run_fingerprint"),
    [
        (
            "/api/remote/profiler-reports",
            "get_remote_profiler_folders",
            "PROFILER_DIRECTORY_NAME",
            _write_readable_profiler_report,
            profiler_run_fingerprint,
        ),
        (
            "/api/remote/performance-reports",
            "get_remote_performance_folders",
            "PERFORMANCE_DIRECTORY_NAME",
            _write_valid_performance_report,
            performance_run_fingerprint,
        ),
    ],
    ids=["profiler", "performance"],
)
def test_remote_listing_fingerprints_only_rows_synced_locally(
    app,
    client,
    tmp_path,
    endpoint,
    lister,
    directory_key,
    write_report,
    run_fingerprint,
):
    app.config["SERVER_MODE"] = False
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    synced_dir = tmp_path / "remote.example.com" / app.config[directory_key] / "synced"
    write_report(synced_dir)
    folders = [
        RemoteReportFolder(
            reportName=name,
            remotePath=f"/remote/reports/{name}",
            lastModified=200,
            syncedName=name,
        )
        for name in ("synced", "never-synced")
    ]

    with patch(f"ttnn_visualizer.views.{lister}", return_value=folders):
        response = client.post(endpoint, json=_remote_connection_payload())

    assert response.status_code == HTTPStatus.OK
    run_fingerprint_by_name = {
        folder["reportName"]: folder["runFingerprint"] for folder in response.get_json()
    }
    assert run_fingerprint_by_name == {
        "synced": run_fingerprint(synced_dir),
        "never-synced": None,
    }
    assert run_fingerprint_by_name["synced"] is not None


def test_remote_use_returns_404_when_profiler_not_synced_locally(app, client, tmp_path):
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    app.config["SERVER_MODE"] = False

    response = client.post(
        "/api/remote/use",
        json={
            "connection": _remote_connection_payload(),
            "profiler": {
                "reportName": "resnet50",
                "remotePath": "/remote/profiler/reports/resnet50",
                "lastModified": 1,
            },
        },
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert "not synced locally" in response.get_json()["error"]


def test_remote_use_returns_404_when_performance_not_synced_locally(
    app, client, tmp_path
):
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    app.config["SERVER_MODE"] = False

    response = client.post(
        "/api/remote/use",
        json={
            "connection": _remote_connection_payload(),
            "performance": {
                "reportName": "bert",
                "remotePath": "/remote/performance/reports/bert",
                "lastModified": 1,
            },
        },
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert "not synced locally" in response.get_json()["error"]


def test_remote_use_ok_when_profiler_synced_locally(app, client, tmp_path):
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    app.config["SERVER_MODE"] = False
    report_dir = (
        tmp_path
        / "remote.example.com"
        / app.config["PROFILER_DIRECTORY_NAME"]
        / "resnet50"
    )
    report_dir.mkdir(parents=True)
    (report_dir / "db.sqlite").write_text("x")

    response = client.post(
        "/api/remote/use",
        query_string={"instanceId": "pytest-remote-use"},
        json={
            "connection": _remote_connection_payload(),
            "profiler": {
                "reportName": "resnet50",
                "remotePath": "/remote/profiler/reports/resnet50",
                "lastModified": 1,
            },
        },
    )

    assert response.status_code == HTTPStatus.OK


def test_remote_use_prefers_remote_path_basename_over_display_report_name(
    app, client, tmp_path
):
    """Sync writes under Path(remotePath).name; config report_name is display-only."""
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    app.config["SERVER_MODE"] = False
    folder_basename = "2026_07_23_12_00_00"
    report_dir = (
        tmp_path
        / "remote.example.com"
        / app.config["PROFILER_DIRECTORY_NAME"]
        / folder_basename
    )
    report_dir.mkdir(parents=True)
    (report_dir / "db.sqlite").write_text("x")

    with patch("ttnn_visualizer.views.update_instance") as update_instance:
        response = client.post(
            "/api/remote/use",
            json={
                "connection": _remote_connection_payload(),
                "profiler": {
                    "reportName": "pretty-display-name",
                    "remotePath": f"/remote/profiler/reports/{folder_basename}",
                    "lastModified": 1,
                },
            },
        )

    assert response.status_code == HTTPStatus.OK
    update_instance.assert_called_once()
    assert update_instance.call_args.kwargs["profiler_name"] == folder_basename


def test_remote_use_ok_when_performance_synced_locally(app, client, tmp_path):
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    app.config["SERVER_MODE"] = False
    report_dir = (
        tmp_path
        / "remote.example.com"
        / app.config["PERFORMANCE_DIRECTORY_NAME"]
        / "bert"
    )
    _write_valid_performance_report(report_dir)

    with patch("ttnn_visualizer.views.update_instance") as update_instance:
        response = client.post(
            "/api/remote/use",
            json={
                "connection": _remote_connection_payload(),
                "performance": {
                    "reportName": "bert",
                    "remotePath": "/remote/performance/reports/bert",
                    "lastModified": 1,
                },
            },
        )

    assert response.status_code == HTTPStatus.OK
    update_instance.assert_called_once()
    assert update_instance.call_args.kwargs["performance_name"] == "bert"


def test_remote_use_ok_when_performance_synced_without_tracy(app, client, tmp_path):
    """TT-Metal may omit tracy_profile_log_host.tracy; mount must still succeed."""
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    app.config["SERVER_MODE"] = False
    report_dir = (
        tmp_path
        / "remote.example.com"
        / app.config["PERFORMANCE_DIRECTORY_NAME"]
        / "2026_07_23_19_22_39"
    )
    _write_valid_performance_report(report_dir, with_tracy=False)

    with patch("ttnn_visualizer.views.update_instance") as update_instance:
        response = client.post(
            "/api/remote/use",
            json={
                "connection": _remote_connection_payload(),
                "performance": {
                    "reportName": "2026_07_23_19_22_39",
                    "remotePath": "/remote/performance/reports/2026_07_23_19_22_39",
                    "lastModified": 1,
                },
            },
        )

    assert response.status_code == HTTPStatus.OK
    update_instance.assert_called_once()


def test_remote_use_sanitises_traversal_in_remote_path(app, client, tmp_path):
    """Traversal in remotePath must not escape the connection's report base."""
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    app.config["SERVER_MODE"] = False

    victim = (
        tmp_path / "other-host" / app.config["PERFORMANCE_DIRECTORY_NAME"] / "victim"
    )
    _write_valid_performance_report(victim)

    with patch("ttnn_visualizer.views.update_instance") as update_instance:
        response = client.post(
            "/api/remote/use",
            json={
                "connection": _remote_connection_payload(),
                "performance": {
                    "reportName": "bert",
                    "remotePath": "/remote/performance/reports/../../other-host/performance-reports/victim",
                    "lastModified": 1,
                },
            },
        )

    # Collapses to segment "victim" under remote.example.com — not the other host.
    assert response.status_code == HTTPStatus.NOT_FOUND
    assert "not synced locally" in response.get_json()["error"]
    update_instance.assert_not_called()


def test_remote_use_rejects_dotdot_remote_path_segment(app, client, tmp_path):
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    app.config["SERVER_MODE"] = False

    response = client.post(
        "/api/remote/use",
        json={
            "connection": _remote_connection_payload(),
            "performance": {
                "reportName": "bert",
                "remotePath": "/remote/performance/reports/..",
                "lastModified": 1,
            },
        },
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid report path" in response.get_json()["error"]


def test_remote_use_rejects_empty_remote_path_without_report_name_fallback(
    app, client, tmp_path
):
    """Explicit empty/root remotePath must not mount via display reportName."""
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    app.config["SERVER_MODE"] = False

    response = client.post(
        "/api/remote/use",
        json={
            "connection": _remote_connection_payload(),
            "performance": {
                "reportName": "bert",
                "remotePath": "/",
                "lastModified": 1,
            },
        },
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid report path" in response.get_json()["error"]


def test_folder_segment_parity_between_sync_and_mount():
    """Sync write segment and mount lookup must agree after sanitiser rewrites."""
    cases = [
        r"/remote/reports/foo\bar",
        "/remote/reports/ spaced ",
        "/remote/reports/café",
        "/remote/reports/normal_name",
        "/remote/ttrun/rank0/reports/2025_02_24_23_17_27",
        "/remote/ttrun/rank11/reports/ spaced ",
    ]
    # Qualification is opt-in, so the two sides have to agree under both settings.
    for qualify_rank in (False, True):
        for remote_path in cases:
            sync_segment = folder_segment_from_remote_path(
                remote_path, qualify_rank=qualify_rank
            )
            mount_segment = _safe_report_folder_name(
                report_name="display-only",
                remote_path=remote_path,
                qualify_rank=qualify_rank,
            )
            assert sync_segment is not None
            assert sync_segment == mount_segment


def test_remote_sync_rejects_dotdot_remote_path_segment(app, client, tmp_path):
    """Sync must refuse ``..`` before mkdir — same segment boundary as /remote/use."""
    app.config["SERVER_MODE"] = False
    app.config["REPORT_DATA_DIRECTORY"] = str(tmp_path)
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path / "remote")

    with patch(
        "ttnn_visualizer.sftp_operations.sync_files_and_directories"
    ) as sync_files:
        response = client.post(
            "/api/remote/sync",
            json={
                "connection": _remote_connection_payload(),
                "performance": {
                    "reportName": "bert",
                    "remotePath": "/remote/performance/reports/..",
                    "lastModified": 1,
                },
            },
        )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid report path" in response.get_json()["error"]
    sync_files.assert_not_called()

    host_root = tmp_path / "remote" / "remote.example.com"
    assert not host_root.exists()


def test_remote_use_forbidden_when_server_mode(app, client):
    """Mounting a locally synced remote report is @local_only under SERVER_MODE."""
    assert app.config["SERVER_MODE"] is True

    response = client.post(
        "/api/remote/use",
        json={
            "connection": _remote_connection_payload(),
            "performance": {
                "reportName": "bert",
                "remotePath": "/remote/performance/reports/bert",
                "lastModified": 1,
            },
        },
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_remote_profiler_reports_forbidden_when_server_mode(app, client):
    assert app.config["SERVER_MODE"] is True

    response = client.post(
        "/api/remote/profiler-reports", json=_remote_connection_payload()
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_remote_performance_reports_forbidden_when_server_mode(app, client):
    assert app.config["SERVER_MODE"] is True

    response = client.post(
        "/api/remote/performance-reports", json=_remote_connection_payload()
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_remote_test_forbidden_when_server_mode(app, client):
    assert app.config["SERVER_MODE"] is True

    response = client.post("/api/remote/test", json=_remote_connection_payload())

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_remote_test_refuses_a_username_in_the_host_field(app, client, monkeypatch):
    """A saved connection spelt `user@host` is refused, and nothing is run for it."""
    app.config["SERVER_MODE"] = False
    ran = []
    monkeypatch.setattr(
        "ttnn_visualizer.ssh_client.run_bounded",
        lambda argv, **kwargs: ran.append(argv),
    )

    response = client.post(
        "/api/remote/test",
        json=_remote_connection_payload() | {"host": "tester@remote.example.com"},
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert ran == []


def test_remote_sync_forbidden_when_server_mode(app, client):
    assert app.config["SERVER_MODE"] is True

    response = client.post(
        "/api/remote/sync",
        json={
            "connection": _remote_connection_payload(),
            "profiler": {
                "reportName": "resnet50",
                "remotePath": "/remote/profiler/reports/resnet50",
                "lastModified": 1,
            },
        },
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


_UNTRUSTED_SYNCED_NAMES = {
    "matching": {"syncedName": "bert"},
    "another_folder": {"syncedName": "other"},
    "outside_the_data_directory": {"syncedName": "../../../outside"},
    "absolute": {"syncedName": "/outside"},
    "omitted": {},
}


@pytest.mark.parametrize(
    "synced_name_field",
    _UNTRUSTED_SYNCED_NAMES.values(),
    ids=_UNTRUSTED_SYNCED_NAMES.keys(),
)
def test_remote_sync_returns_the_fingerprint_of_the_copy_it_wrote(
    app, client, tmp_path, synced_name_field
):
    app.config["SERVER_MODE"] = False
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path / "remote")
    performance_root = (
        tmp_path
        / "remote"
        / "remote.example.com"
        / app.config["PERFORMANCE_DIRECTORY_NAME"]
    )
    synced_dir = performance_root / "bert"
    # Decoys a client-supplied name could reach, each holding a different run.
    _write_valid_performance_report(performance_root / "other", with_tracy=False)
    (performance_root / "other" / "ops_perf_results_1.csv").write_text("older run")
    _write_valid_performance_report(tmp_path / "outside")

    def _sync(*_args, **_kwargs):
        _write_valid_performance_report(synced_dir)
        return SyncMethod.SFTP

    with patch(
        "ttnn_visualizer.views.sync_remote_performance_folders", side_effect=_sync
    ):
        response = client.post(
            "/api/remote/sync",
            json={
                "connection": _remote_connection_payload(),
                "performance": {
                    "reportName": "bert",
                    "remotePath": "/remote/performance/reports/bert",
                    "lastModified": 1,
                    **synced_name_field,
                },
            },
        )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    body = response.get_json()
    assert body["syncedName"] == "bert"
    assert body["runFingerprint"] == performance_run_fingerprint(synced_dir)
    assert body["runFingerprint"] is not None


def test_remote_sync_fingerprints_the_profiler_copy_it_wrote(app, client, tmp_path):
    app.config["SERVER_MODE"] = False
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    profiler_root = (
        tmp_path / "remote.example.com" / app.config["PROFILER_DIRECTORY_NAME"]
    )
    synced_dir = profiler_root / "bert"

    def _write_profiler_report(report_dir: Path, operation_count: int) -> None:
        report_dir.mkdir(parents=True)
        connection = sqlite3.connect(report_dir / "db.sqlite")
        connection.execute("CREATE TABLE operations (operation_id int)")
        connection.executemany(
            "INSERT INTO operations VALUES (?)",
            [(i,) for i in range(operation_count)],
        )
        connection.commit()
        connection.close()

    _write_profiler_report(profiler_root / "other", operation_count=2)

    def _sync(*_args, **_kwargs):
        _write_profiler_report(synced_dir, operation_count=1)
        return SyncMethod.SFTP

    with patch("ttnn_visualizer.views.sync_remote_profiler_folders", side_effect=_sync):
        response = client.post(
            "/api/remote/sync",
            json={
                "connection": _remote_connection_payload(),
                "profiler": {
                    "reportName": "bert",
                    "remotePath": "/remote/profiler/reports/bert",
                    "lastModified": 1,
                    "syncedName": "other",
                },
            },
        )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    body = response.get_json()
    assert body["syncedName"] == "bert"
    assert body["runFingerprint"] == profiler_run_fingerprint(synced_dir)
    assert body["runFingerprint"] != profiler_run_fingerprint(profiler_root / "other")


@pytest.mark.parametrize("multihost", [False, True], ids=["single-host", "multihost"])
def test_a_synced_remote_profiler_is_active_under_the_name_the_client_holds(
    app, client, tmp_path, multihost
):
    """The client throws away any memory-report answer that names another report than
    the folder's `syncedName` (#2375), so `/remote/use` must activate the profiler under
    that same name, or every read of it would be refused. Rank qualification is for
    performance reports only: a profiler keeps its plain name on a multihost connection,
    as its listing names it."""
    app.config["SERVER_MODE"] = False
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    instance = {"instanceId": "test-remote-profiler-name"}
    connection = {**_remote_connection_payload(), "multihostPerformance": multihost}
    # A trailing space the local folder name drops, so the name is not just the basename
    folder = {
        "reportName": "bert",
        "remotePath": "/remote/ttrun/rank1/reports/bert ",
        "lastModified": 1,
    }
    profiler_root = (
        tmp_path / "remote.example.com" / app.config["PROFILER_DIRECTORY_NAME"]
    )

    def _sync(*_args, **_kwargs):
        report_dir = profiler_root / "bert"
        report_dir.mkdir(parents=True)
        (report_dir / "db.sqlite").write_text("x")
        return SyncMethod.SFTP

    with patch("ttnn_visualizer.views.sync_remote_profiler_folders", side_effect=_sync):
        synced = client.post(
            "/api/remote/sync",
            query_string=instance,
            json={"connection": connection, "profiler": folder},
        )

    assert synced.status_code == HTTPStatus.OK, synced.get_data(as_text=True)
    synced_name = synced.get_json()["syncedName"]
    assert synced_name == "bert"
    assert synced_name == folder_segment_from_remote_path(folder["remotePath"])

    used = client.post(
        "/api/remote/use",
        query_string=instance,
        json={
            "connection": connection,
            "profiler": {**folder, "syncedName": synced_name},
        },
    )
    assert used.status_code == HTTPStatus.OK, used.get_data(as_text=True)

    response = client.get("/api/instance", query_string=instance)

    assert unquote(response.headers[ACTIVE_MEMORY_REPORT_HEADER]) == synced_name


def test_remote_sync_fingerprints_the_rank_folder_it_wrote(app, client, tmp_path):
    app.config["SERVER_MODE"] = False
    app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)
    synced_dir = (
        tmp_path
        / "remote.example.com"
        / app.config["PERFORMANCE_DIRECTORY_NAME"]
        / "bert_rank1"
    )

    def _sync(*_args, **_kwargs):
        _write_valid_performance_report(synced_dir)
        return SyncMethod.SFTP

    with patch(
        "ttnn_visualizer.views.sync_remote_performance_folders", side_effect=_sync
    ):
        response = client.post(
            "/api/remote/sync",
            json={
                "connection": {
                    **_remote_connection_payload(),
                    "multihostPerformance": True,
                },
                "performance": {
                    "reportName": "bert",
                    "remotePath": "/remote/ttrun/rank1/reports/bert",
                    "lastModified": 1,
                    # Stale from a listing made before multihost was switched on.
                    "syncedName": "bert",
                },
            },
        )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    body = response.get_json()
    assert body["syncedName"] == "bert_rank1"
    assert body["runFingerprint"] == performance_run_fingerprint(synced_dir)
    assert body["runFingerprint"] is not None


class TestMultihostPerformanceDiscovery:
    """`tt-run --tracy` nests each rank's reports one level below performancePath."""

    MULTIHOST_ROOT = "/remote/generated/profiler/ttrun"

    @staticmethod
    def _connection(multihost: bool) -> RemoteConnection:
        return RemoteConnection(
            name="test-remote",
            username="tester",
            host="remote.example.com",
            port=22,
            profilerPath="/remote/profiler/reports",
            performancePath="/remote/performance/reports",
            multihostPerformance=multihost,
        )

    @staticmethod
    def _find_command(mock_run) -> str:
        """Remote shell command of the first ssh call — the directory listing."""
        return mock_run.call_args_list[0][0][0][-1]

    @staticmethod
    def _expression(root: str) -> str:
        return _report_search_command(
            root, MULTIHOST_REPORT_PARENT_GLOB, [TEST_PROFILER_FILE]
        )

    @staticmethod
    def _completed(stdout: str) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args=["ssh"], returncode=0, stdout=stdout, stderr=""
        )

    def test_defaults_to_reports_directly_under_root(self):
        listing = f"{self.MULTIHOST_ROOT}/report_a\n{self.MULTIHOST_ROOT}/report_b\n"

        with patch("subprocess.run", return_value=self._completed(listing)) as run:
            matched = find_folders_by_files(
                self._connection(multihost=False),
                self.MULTIHOST_ROOT,
                [TEST_PROFILER_FILE],
            )

        find_command = self._find_command(run)
        assert "-mindepth 1 -maxdepth 1" in find_command
        assert "-path" not in find_command
        assert matched.folders == [
            f"{self.MULTIHOST_ROOT}/report_a",
            f"{self.MULTIHOST_ROOT}/report_b",
        ]

    def test_rank_glob_searches_each_ranks_reports_directory(self):
        listing = (
            f"{self.MULTIHOST_ROOT}/rank0/reports/report_a\n"
            f"{self.MULTIHOST_ROOT}/rank1/reports/report_b\n"
        )

        with patch("subprocess.run", return_value=self._completed(listing)) as run:
            matched = find_folders_by_files(
                self._connection(multihost=True),
                self.MULTIHOST_ROOT,
                [TEST_PROFILER_FILE],
                subdirectory_glob=MULTIHOST_REPORT_PARENT_GLOB,
            )

        find_command = self._find_command(run)
        # One level per glob segment plus the report directory itself.
        assert "-mindepth 3 -maxdepth 3" in find_command
        assert (
            f"-path '{self.MULTIHOST_ROOT}/{MULTIHOST_REPORT_PARENT_GLOB}/*'"
            in find_command
        )
        # mindepth already excludes the root, so the old -not -path guard is gone.
        assert "-not -path" not in find_command
        assert matched.folders == [
            f"{self.MULTIHOST_ROOT}/rank0/reports/report_a",
            f"{self.MULTIHOST_ROOT}/rank1/reports/report_b",
        ]

    def test_a_trailing_slash_in_the_root_is_normalised_away(self):
        """Only GNU `find` collapses it, and the search runs on the remote Linux host."""
        expression = self._expression(f"{self.MULTIHOST_ROOT}/")

        assert (
            f"-path '{self.MULTIHOST_ROOT}/{MULTIHOST_REPORT_PARENT_GLOB}/*'"
            in expression
        )
        assert f"find -H {self.MULTIHOST_ROOT} " in expression
        assert "//" not in expression

    def test_a_root_of_only_slashes_still_searches_the_filesystem_root(self):
        expression = self._expression("//")

        assert "find -H / -mindepth 3 -maxdepth 3" in expression
        assert f"-path '/{MULTIHOST_REPORT_PARENT_GLOB}/*'" in expression

    def test_the_report_file_test_runs_inside_find(self):
        """One round trip per search: no per-candidate `test -f` over its own SSH."""
        expression = self._expression(self.MULTIHOST_ROOT)

        assert (
            f"-exec test -f '{{}}/{TEST_PROFILER_FILE}' ';'" in expression
            or f"-exec test -f {{}}/{TEST_PROFILER_FILE} ';'" in expression
        )
        assert expression.rstrip().endswith("-print")

    def test_a_root_containing_a_quote_cannot_break_out_of_the_command(self):
        expression = self._expression("/remote/it's/ttrun")

        # `shlex.quote` escapes by closing, escaping and reopening the quoting.
        assert "/remote/it's/ttrun" not in expression
        assert shlex.quote("/remote/it's/ttrun") in expression

    def test_single_round_trip_regardless_of_candidate_count(self):
        listing = "".join(
            f"{self.MULTIHOST_ROOT}/rank{rank}/reports/report_a\n" for rank in range(40)
        )

        with patch("subprocess.run", return_value=self._completed(listing)) as run:
            matched = find_folders_by_files(
                self._connection(multihost=True),
                self.MULTIHOST_ROOT,
                [TEST_PROFILER_FILE],
                subdirectory_glob=MULTIHOST_REPORT_PARENT_GLOB,
            )

        assert len(matched.folders) == 40
        assert run.call_count == 1

    def test_reports_survive_an_unreadable_sibling_directory(self):
        """`find` exits nonzero for a subtree it cannot read, having printed the rest."""
        found = f"{self.MULTIHOST_ROOT}/rank0/reports/report_a"
        denied = subprocess.CompletedProcess(
            args=["ssh"],
            returncode=1,
            stdout=f"{found}\n",
            stderr=f"find: '{self.MULTIHOST_ROOT}/locked': Permission denied\n",
        )

        with patch("subprocess.run", return_value=denied):
            matched = find_folders_by_files(
                self._connection(multihost=True),
                self.MULTIHOST_ROOT,
                [TEST_PROFILER_FILE],
                subdirectory_glob=MULTIHOST_REPORT_PARENT_GLOB,
            )

        assert matched.folders == [found]

    def test_permission_errors_name_the_directory_that_was_unreadable(self):
        """Only raised when nothing matched, and never blamed on a readable root."""
        locked = f"{self.MULTIHOST_ROOT}/rank0"
        denied = subprocess.CompletedProcess(
            args=["ssh"],
            returncode=1,
            stdout="",
            stderr=f"find: '{locked}': Permission denied\n",
        )

        with (
            patch("subprocess.run", return_value=denied),
            pytest.raises(RemoteConnectionException) as excinfo,
        ):
            find_folders_by_files(
                self._connection(multihost=True),
                self.MULTIHOST_ROOT,
                [TEST_PROFILER_FILE],
                subdirectory_glob=MULTIHOST_REPORT_PARENT_GLOB,
            )

        assert locked in excinfo.value.message
        # The path's fault, which the connection test counts as `report_path_failed`.
        assert excinfo.value.reason == RemoteConnectionFailureReason.REPORT_PATH_FAILED

    def test_candidates_the_glob_admits_but_cannot_be_ranked_are_dropped(self, app):
        """Glob syntax cannot say "digits only", so the regex has the final word.

        A listed folder whose rank cannot be read back would sync to an
        unqualified segment and collide with the other ranks of the same launch,
        so it must never reach the picker.
        """
        listing = (
            f"{self.MULTIHOST_ROOT}/rank0/reports/report_a\n"
            f"{self.MULTIHOST_ROOT}/rank0beta/reports/report_a\n"
        )

        with (
            app.app_context(),
            patch("subprocess.run", return_value=self._completed(listing)) as run,
        ):
            matched = _find_performance_report_folders(self._connection(multihost=True))

        assert matched.folders == [f"{self.MULTIHOST_ROOT}/rank0/reports/report_a"]
        # The near miss cost nothing: discovery is a single remote command.
        assert run.call_count == 1

    def test_performance_listing_uses_rank_glob_when_flag_set(self, app):
        connection = self._connection(multihost=True)

        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.find_folders_by_files",
                return_value=_found([]),
            ) as find_folders,
        ):
            get_remote_performance_folders(connection)

        assert (
            find_folders.call_args.kwargs["subdirectory_glob"]
            == MULTIHOST_REPORT_PARENT_GLOB
        )

    def test_performance_listing_unchanged_when_flag_unset(self, app):
        connection = self._connection(multihost=False)

        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.find_folders_by_files",
                return_value=_found([]),
            ) as find_folders,
        ):
            get_remote_performance_folders(connection)

        assert "subdirectory_glob" not in find_folders.call_args.kwargs

    def test_connection_test_searches_deeper_for_performance_only(self, app):
        connection = self._connection(multihost=True)

        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.find_folders_by_files",
                return_value=_found(["/remote/match"]),
            ) as find_folders,
        ):
            assert check_remote_path_for_reports(connection) == (
                _counted(1),
                _counted(1),
            )

        profiler_call, performance_call = find_folders.call_args_list
        assert profiler_call.args[1] == connection.profilerPath
        assert "subdirectory_glob" not in profiler_call.kwargs
        assert performance_call.args[1] == connection.performancePath
        assert (
            performance_call.kwargs["subdirectory_glob"] == MULTIHOST_REPORT_PARENT_GLOB
        )

    def test_connection_test_warning_names_the_expected_multihost_layout(self):
        """Pointing at the parent of the per-rank folders must say so, not just warn."""
        status = _report_search_status(
            "performance", _counted(0), in_rank_subdirectories=True
        )

        assert status.status == ConnectionTestStates.WARNING.value
        assert f"{MULTIHOST_REPORT_LAYOUT_HINT}/<report>" in status.message
        # The glob is `find` syntax; users get the readable spelling.
        assert MULTIHOST_REPORT_PARENT_GLOB not in status.message

    def test_connection_test_warning_omits_the_hint_for_single_host(self):
        status = _report_search_status("performance", _counted(0))

        assert MULTIHOST_REPORT_LAYOUT_HINT not in status.message

    @pytest.mark.parametrize("label", ["memory", "performance"])
    @pytest.mark.parametrize(
        "root_state",
        [
            state
            for state in RemoteSearchRootState
            if state is not RemoteSearchRootState.PRESENT
        ],
        ids=lambda state: state.value,
    )
    def test_every_root_state_that_is_not_present_fails_the_path_by_name(
        self, label, root_state
    ):
        """The forcing function for the copy table: a new state has to be given copy.

        Parametrised over the enum rather than a list written out here, so adding
        a member fails this test instead of rendering as the "no reports found"
        warning that used to catch everything the guards missed.
        """
        status = _report_search_status(
            label,
            RemoteReportPathOutcome(root_state=root_state),
            in_rank_subdirectories=True,
        )

        assert status.status == ConnectionTestStates.FAILED.value
        assert status.message.startswith(label.capitalize())
        # The layout hint is advice for a directory that was searched and held
        # nothing; on a failure it would point at a path we never got into.
        assert MULTIHOST_REPORT_LAYOUT_HINT not in status.message

    def test_flag_reaches_discovery_and_rank_report_round_trips(self, app, client):
        """End to end: the flag deserializes and the rank qualifies the local folder."""
        app.config["SERVER_MODE"] = False

        folders = [
            RemoteReportFolder(
                reportName="bert",
                remotePath=f"{self.MULTIHOST_ROOT}/rank1/reports/bert_2026_01_01",
                lastModified=200,
                syncedName="bert_2026_01_01_rank1",
            )
        ]
        expected_local_path = str(
            Path(app.config["REMOTE_DATA_DIRECTORY"])
            / "remote.example.com"
            / app.config["PERFORMANCE_DIRECTORY_NAME"]
            / "bert_2026_01_01_rank1"
        )

        with (
            patch(
                "ttnn_visualizer.views.get_remote_performance_folders",
                return_value=folders,
            ) as list_folders,
            patch(
                "ttnn_visualizer.views.read_last_synced_file", return_value=456
            ) as read_last_synced,
        ):
            response = client.post(
                "/api/remote/performance-reports",
                json={
                    **_remote_connection_payload(),
                    "performancePath": self.MULTIHOST_ROOT,
                    "multihostPerformance": True,
                },
            )

        assert response.status_code == HTTPStatus.OK
        assert list_folders.call_args.args[0].multihostPerformance is True
        data = response.get_json()
        assert (
            data[0]["remotePath"]
            == f"{self.MULTIHOST_ROOT}/rank1/reports/bert_2026_01_01"
        )
        read_last_synced.assert_called_once_with(expected_local_path)

    def test_saved_connections_without_the_flag_stay_valid(self):
        """`remote_connection` is a JSON column, so the default keeps old payloads loading."""
        connection = RemoteConnection.model_validate(
            _remote_connection_payload(), strict=False
        )

        assert connection.multihostPerformance is False


class TestRankQualifiedLocalFolders:
    """Every rank of one `tt-run` launch can name its report the same thing."""

    SAME_TIMESTAMP = "2025_02_24_23_17_27"

    def _segment(self, rank: str) -> str:
        segment = folder_segment_from_remote_path(
            f"/remote/generated/profiler/ttrun/{rank}/reports/{self.SAME_TIMESTAMP}",
            qualify_rank=True,
        )
        assert segment is not None
        return segment

    def test_identical_timestamps_across_ranks_stay_distinct(self):
        """Regression: both ranks synced into one folder and overwrote each other."""
        assert self._segment("rank0") == f"{self.SAME_TIMESTAMP}_rank0"
        assert self._segment("rank1") == f"{self.SAME_TIMESTAMP}_rank1"
        assert self._segment("rank0") != self._segment("rank1")

    def test_segment_stays_a_single_path_component(self):
        """Callers join this straight onto the report directory and expect siblings."""
        segment = self._segment("rank0")

        assert "/" not in segment
        assert Path(segment).name == segment

    def test_single_host_paths_are_unchanged(self):
        """No churn for existing synced folders or stored instance paths."""
        assert (
            folder_segment_from_remote_path(
                f"/remote/generated/profiler/reports/{self.SAME_TIMESTAMP}",
                qualify_rank=True,
            )
            == self.SAME_TIMESTAMP
        )

    def test_rank_is_normalised_from_the_number_not_the_directory(self):
        """One rank gets one local folder, however the remote spells it."""
        assert self._segment("rank10") == f"{self.SAME_TIMESTAMP}_rank10"
        assert self._segment("RANK7") == f"{self.SAME_TIMESTAMP}_rank7"
        assert (
            self._segment("Rank0") == self._segment("rank0") == self._segment("rank00")
        )

    def test_a_normalised_name_reads_back_as_the_same_rank(self):
        """Sync writes the segment, the offline listing splits it: the two must agree."""
        segment = self._segment("RANK7")

        assert split_rank_suffix(segment) == (self.SAME_TIMESTAMP, 7)

    def test_folders_synced_before_normalisation_still_read_back(self):
        """`_RANK7` is on disk from earlier builds and must not become rank-less."""
        assert split_rank_suffix(f"{self.SAME_TIMESTAMP}_RANK7") == (
            self.SAME_TIMESTAMP,
            7,
        )

    def test_a_rank_directory_itself_is_not_doubled(self):
        """Guard the degenerate case where the report dir *is* the rank dir."""
        assert folder_segment_from_remote_path("/remote/ttrun/rank0") == "rank0"

    def test_a_doubled_separator_is_tolerated(self):
        """A hand-edited path can carry one, and `find` echoes what it is given."""
        assert (
            folder_segment_from_remote_path(
                f"/remote/ttrun//rank0/reports/{self.SAME_TIMESTAMP}",
                qualify_rank=True,
            )
            == f"{self.SAME_TIMESTAMP}_rank0"
        )

    def test_non_rank_directories_do_not_qualify(self):
        assert (
            folder_segment_from_remote_path(
                "/remote/ranked_reports/report_a", qualify_rank=True
            )
            == "report_a"
        )


class TestSyncedNameOnTheWire:
    """The server owns the synced folder name; the client reads it back."""

    MULTIHOST_ROOT = "/remote/generated/profiler/ttrun"
    TIMESTAMP = "2026_07_28_18_04_24"

    def _listing(self, app, *, multihost: bool, mtimes: Optional[list] = None) -> list:
        # Listed out of order so the tests can see the listing sort them.
        paths = [
            f"{self.MULTIHOST_ROOT}/rank1/reports/{self.TIMESTAMP}",
            f"{self.MULTIHOST_ROOT}/rank0/reports/{self.TIMESTAMP}",
        ]
        connection = RemoteConnection(
            name="test-remote",
            username="tester",
            host="remote.example.com",
            port=22,
            profilerPath="/remote/profiler/reports",
            performancePath=self.MULTIHOST_ROOT,
            multihostPerformance=multihost,
        )

        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations._find_performance_report_folders",
                return_value=_found(paths),
            ),
            patch(
                "ttnn_visualizer.sftp_operations._remote_directory_mtimes",
                return_value=mtimes if mtimes is not None else [10, 20],
            ),
        ):
            return get_remote_performance_folders(connection)

    def test_ranks_sharing_a_time_are_listed_in_path_order(self, app):
        """Remote times are whole seconds, so the ranks of one run routinely tie."""
        folders = self._listing(app, multihost=True, mtimes=[10, 10])

        assert [folder.rank for folder in folders] == [0, 1]

    def test_newer_folders_still_come_first(self, app):
        folders = self._listing(app, multihost=True, mtimes=[20, 10])

        assert [folder.rank for folder in folders] == [1, 0]

    def test_each_rank_carries_its_own_synced_name_and_rank(self, app):
        folders = {
            folder.remotePath: folder for folder in self._listing(app, multihost=True)
        }

        rank0 = folders[f"{self.MULTIHOST_ROOT}/rank0/reports/{self.TIMESTAMP}"]
        rank1 = folders[f"{self.MULTIHOST_ROOT}/rank1/reports/{self.TIMESTAMP}"]

        assert rank0.syncedName == f"{self.TIMESTAMP}_rank0"
        assert rank1.syncedName == f"{self.TIMESTAMP}_rank1"
        assert (rank0.rank, rank1.rank) == (0, 1)
        # The display name stays the report's own; only the local name is qualified.
        assert rank0.reportName == rank1.reportName == self.TIMESTAMP

    def test_single_host_listings_are_left_alone(self, app):
        for folder in self._listing(app, multihost=False):
            assert folder.syncedName == self.TIMESTAMP
            assert folder.rank is None

    def test_mtimes_are_read_in_one_batch(self, app):
        """A rank-heavy tree cannot be worth one SSH handshake per report."""
        folders = self._listing(app, multihost=True)

        assert sorted(folder.lastModified for folder in folders) == [10, 20]

    def test_the_wire_name_survives_a_json_round_trip(self, app):
        """`/remote/use` and the picker both read these off the response."""
        folder = self._listing(app, multihost=True)[0]

        payload = folder.model_dump()

        assert (
            payload["syncedName"]
            == RemoteReportFolder.model_validate(payload).syncedName
        )


class TestPerformanceNameSwap:
    """`?name=` carries the synced folder name the listing handed the client."""

    TIMESTAMP = "2026_07_28_18_04_24"

    def _reports_directory(self, tmp_path: Path, *names: str) -> Path:
        reports = tmp_path / "performance-reports"
        for name in names:
            (reports / name).mkdir(parents=True)
        return reports

    def _swap(self, app, active_path: Path, name: Optional[str]) -> Optional[str]:
        instance = Instance(
            instance_id="test-instance", performance_path=str(active_path)
        )
        query = f"?name={name}" if name is not None else ""

        with app.test_request_context(f"/api/performance/device-log/meta{query}"):
            app.config["SERVER_MODE"] = False
            _apply_requested_performance_name(instance)

        return instance.performance_path

    def test_a_rank_qualified_name_resolves_to_that_rank(self, app):
        """The client sends the synced name, so no rank has to be guessed at."""
        reports = self._reports_directory(
            Path(app.config["REMOTE_DATA_DIRECTORY"]),
            f"{self.TIMESTAMP}_rank0",
            f"{self.TIMESTAMP}_rank1",
        )

        resolved = self._swap(
            app, reports / f"{self.TIMESTAMP}_rank0", f"{self.TIMESTAMP}_rank1"
        )

        assert resolved == str(reports / f"{self.TIMESTAMP}_rank1")

    def test_a_bare_name_is_never_answered_with_a_rank(self, app):
        """Regression: falling back to the active rank could serve other numbers.

        A stale caller sending the unqualified name gets the usual not-found
        rather than whichever rank happens to be loaded.
        """
        reports = self._reports_directory(
            Path(app.config["REMOTE_DATA_DIRECTORY"]), f"{self.TIMESTAMP}_rank1"
        )

        resolved = self._swap(app, reports / f"{self.TIMESTAMP}_rank1", self.TIMESTAMP)

        assert resolved == str(reports / self.TIMESTAMP)

    def test_single_host_swaps_are_unchanged(self, app):
        other = "2026_07_28_19_00_00"
        reports = self._reports_directory(
            Path(app.config["REMOTE_DATA_DIRECTORY"]), self.TIMESTAMP, other
        )

        resolved = self._swap(app, reports / self.TIMESTAMP, other)

        assert resolved == str(reports / other)

    def test_a_traversing_name_stays_inside_the_reports_directory(self, app):
        """The only choke point for `?name=`, so it collapses the value itself."""
        reports = self._reports_directory(
            Path(app.config["REMOTE_DATA_DIRECTORY"]), self.TIMESTAMP
        )

        resolved = self._swap(app, reports / self.TIMESTAMP, f"../../{self.TIMESTAMP}")

        assert resolved == str(reports / self.TIMESTAMP)

    def test_a_degenerate_name_leaves_the_active_report_alone(self, app):
        reports = self._reports_directory(
            Path(app.config["REMOTE_DATA_DIRECTORY"]), self.TIMESTAMP
        )
        active = reports / self.TIMESTAMP

        assert self._swap(app, active, "..") == str(active)

    def test_no_name_leaves_the_active_report_alone(self, app):
        reports = self._reports_directory(
            Path(app.config["REMOTE_DATA_DIRECTORY"]), self.TIMESTAMP
        )
        active = reports / self.TIMESTAMP

        assert self._swap(app, active, None) == str(active)

    def test_server_mode_ignores_the_swap_entirely(self, app):
        """Hosted instances serve only what was uploaded for the instance."""
        reports = self._reports_directory(
            Path(app.config["REMOTE_DATA_DIRECTORY"]), self.TIMESTAMP, "other"
        )
        active = reports / self.TIMESTAMP
        instance = Instance(instance_id="test-instance", performance_path=str(active))

        with app.test_request_context("/api/performance/device-log/meta?name=other"):
            app.config["SERVER_MODE"] = True
            _apply_requested_performance_name(instance)

        assert instance.performance_path == str(active)


class TestConnectionTestReportStatuses:
    """A path that exists says nothing about reports being found there.

    Each configured path earns exactly one line, reporting what the search
    found rather than that the directory was reachable.
    """

    @staticmethod
    def _messages(response) -> list[str]:
        return [status["message"] for status in response.get_json()]

    # The dialog calls this endpoint before saving, so a value the validators reject has
    # to come back as a message the form can render rather than as a 500.
    @pytest.mark.parametrize(
        "payload_override",
        [
            {"profilerPath": "tt-metal/generated/ttnn/reports"},
            {"performancePath": "reports"},
            {"profilerPath": "/reports\nrm -rf /"},
            {"host": ".."},
        ],
        ids=["relative-profiler", "relative-performance", "newline", "bad-host"],
    )
    def test_invalid_connection_data_is_a_bad_request(
        self, app, client, payload_override
    ):
        app.config["SERVER_MODE"] = False

        response = client.post(
            "/api/remote/test",
            json={**_remote_connection_payload(), **payload_override},
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.get_json()["error"] == "Invalid connection data"

    def _run_connection_test_with_searches(self, client, payload, *, searches):
        with (
            patch("ttnn_visualizer.views.test_ssh_connection", return_value=True),
            patch(
                "ttnn_visualizer.sftp_operations.find_folders_by_files",
                side_effect=searches,
            ),
        ):
            return client.post("/api/remote/test", json=payload)

    def _run_connection_test(self, client, payload, *, folders_per_path):
        # No separate path check to stub: the search settles whether its root
        # exists, so a stubbed search is a root that was there.
        return self._run_connection_test_with_searches(
            client,
            payload,
            searches=[_found(folders) for folders in folders_per_path],
        )

    def test_a_path_that_is_not_there_fails_rather_than_counting_zero(
        self, app, client
    ):
        """A search that never reached its root has nothing to say about reports."""
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test_with_searches(
            client,
            _remote_connection_payload(),
            searches=[_missing(), _found(["/x"])],
        )

        statuses = response.get_json()
        # "Memory", matching the count and warning lines and the form field,
        # rather than the "profiler" the backend calls this path internally.
        assert self._messages(response) == [
            "SSH connection established",
            "Memory directory does not exist or cannot be accessed",
            "Found 1 performance report",
        ]
        assert statuses[1]["status"] == ConnectionTestStates.FAILED.value

    def test_a_missing_performance_path_names_performance_not_the_profiler(
        self, app, client
    ):
        """Each path fails under its own name, so the user knows which to fix."""
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test_with_searches(
            client,
            _remote_connection_payload(),
            searches=[_found(["/a"]), _missing()],
        )

        statuses = response.get_json()
        # The memory count survives the failure beside it: the two searches are
        # independent, so the path the user typed correctly is still answered.
        assert self._messages(response) == [
            "SSH connection established",
            "Found 1 memory report",
            "Performance directory does not exist or cannot be accessed",
        ]
        assert statuses[-1]["status"] == ConnectionTestStates.FAILED.value

    def test_a_transport_error_mid_search_still_answers_every_path(self, app, client):
        """Three lines against the three placeholders the dialog seeded.

        A reset connection on the second search carries no HTTP status, so it
        never triggered the verdict return — it just took the memory count with
        it and answered 200 one line short of what the dialog was waiting on.
        """
        app.config["SERVER_MODE"] = False

        # Through the shared classifier, as the real search's subprocess error is.
        with pytest.raises(SSHException) as reset_mid_search:
            raise_for_ssh_subprocess_error(
                subprocess.CalledProcessError(
                    255, ["ssh"], output="", stderr="Connection reset by peer\r\n"
                ),
                RemoteConnection(**_remote_connection_payload()),
            )

        response = self._run_connection_test_with_searches(
            client,
            _remote_connection_payload(),
            searches=[_found(["/a"]), reset_mid_search.value],
        )

        assert response.status_code == HTTPStatus.OK
        messages = self._messages(response)
        assert len(messages) == 3
        assert messages[:2] == ["SSH connection established", "Found 1 memory report"]
        assert "connection to remote.example.com was lost" in messages[2]
        line = response.get_json()[-1]
        assert line["status"] == ConnectionTestStates.FAILED.value
        # The connection's failure, not the path's: without a reason the line would
        # count as ``other``, losing the class.
        assert line["reason"] == RemoteConnectionFailureReason.UNREACHABLE.value

    def test_both_paths_failing_are_both_reported(self, app, client):
        """Fixing one path and re-testing to find the other broken is two round trips."""
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test_with_searches(
            client,
            _remote_connection_payload(),
            searches=[_missing(), _unsettled()],
        )

        statuses = response.get_json()
        assert self._messages(response) == [
            "SSH connection established",
            "Memory directory does not exist or cannot be accessed",
            "Performance directory could not be checked because the search did not complete",
        ]
        assert all(
            status["status"] == ConnectionTestStates.FAILED.value
            for status in statuses[1:]
        )

    def test_a_path_pointing_at_a_file_is_not_reported_as_empty(self, app, client):
        """A file is neither missing nor an empty folder, and the copy says so."""
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test_with_searches(
            client,
            _remote_connection_payload(),
            searches=[_not_a_directory(), _found([])],
        )

        statuses = response.get_json()
        assert self._messages(response) == [
            "SSH connection established",
            "Memory path is not a directory",
            "Performance path exists but no reports found",
        ]
        assert statuses[1]["status"] == ConnectionTestStates.FAILED.value

    def test_a_search_that_never_answered_is_not_reported_as_an_empty_path(
        self, app, client
    ):
        """A timeout is a third answer, not the "exists but empty" warning.

        Reporting it as empty asserts the root was reachable, which is the one
        thing a search that never came back cannot establish.
        """
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test_with_searches(
            client,
            _remote_connection_payload(),
            searches=[_unsettled(), _found(["/x"])],
        )

        statuses = response.get_json()
        assert self._messages(response) == [
            "SSH connection established",
            "Memory directory could not be checked because the search did not complete",
            "Found 1 performance report",
        ]
        assert statuses[1]["status"] == ConnectionTestStates.FAILED.value

    def test_an_unreadable_root_fails_under_the_path_it_could_not_read(
        self, app, client
    ):
        """A readable parent takes this down the raising path, not the sentinel.

        `test -e` succeeds on a root whose own contents are unreadable, so the
        failure comes from `find` rather than from the missing-root exit code —
        a separate code path reaching the same kind of status line, and the one
        that raises rather than returning a root state.
        """
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test_with_searches(
            client,
            _remote_connection_payload(),
            searches=[
                RemoteConnectionException(
                    message="Permission denied accessing '/remote/profiler/reports'.",
                    status=ConnectionTestStates.FAILED,
                    detail="find: '/remote/profiler/reports': Permission denied",
                ),
                _found(["/x"]),
            ],
        )

        statuses = response.get_json()
        assert statuses[1]["status"] == ConnectionTestStates.FAILED.value
        assert "/remote/profiler/reports" in statuses[1]["message"]
        assert (
            statuses[1]["detail"]
            == "find: '/remote/profiler/reports': Permission denied"
        )
        # The path that raised must not take the other path's answer with it.
        assert statuses[-1]["message"] == "Found 1 performance report"

    def test_an_authentication_failure_is_the_connections_verdict_not_a_paths(
        self, app, client
    ):
        """Auth failures subclass the exception a path failure raises, and are not one.

        Reported as a path line they would lose the HTTP status the dialog reads
        to tell a rejected key from a bad path.
        """
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test_with_searches(
            client,
            _remote_connection_payload(),
            searches=[
                AuthenticationFailedException(
                    message="SSH authentication failed",
                    status=ConnectionTestStates.FAILED,
                ),
                # A second search to consume: a regression that swallowed the
                # verdict and carried on should fail on the contract below, not
                # on `StopIteration` surfacing as a 500.
                _found(["/x"]),
            ],
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert self._messages(response) == [
            "SSH connection established",
            "SSH authentication failed",
        ]

    def test_an_untrusted_host_key_is_the_connections_verdict_too(self, app, client):
        """The other verdict carrying its own 422, which nothing used to honour.

        `test_remote_folder` special-cased the auth subclass by name, so this one
        fell through to the generic handler and its status was answered 200. The
        decision reads `is_connection_verdict` now, so both are covered by the
        same branch rather than by an enumeration a third subclass would miss.
        """
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test_with_searches(
            client,
            _remote_connection_payload(),
            searches=[
                HostKeyVerificationFailedException(
                    message="Host key verification failed for user@host",
                    status=ConnectionTestStates.FAILED,
                ),
                _found(["/x"]),
            ],
        )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert self._messages(response) == [
            "SSH connection established",
            "Host key verification failed for user@host",
        ]

    def test_a_real_unknown_host_key_answers_422_with_its_verdict(self, app, client):
        """The SSH-test step, exercised through the real `SSHClient.test_connection`.

        The sibling test above injects at the *path search* stage with
        `test_ssh_connection` stubbed to succeed, so it never covered the step a
        brand-new host actually fails at. That step used to answer 200, because
        `HostKeyVerificationException` subclasses `SSHException` and fell into the
        generic branch, losing the HTTP status the dialog reads.
        """
        app.config["SERVER_MODE"] = False

        def run(argv, *args, **kwargs):
            if "-G" in argv:
                return subprocess.CompletedProcess(
                    args=argv,
                    returncode=0,
                    stdout="hostname remote.example.com\nport 22\n",
                    stderr="",
                )
            if argv and argv[0] == "ssh-keygen":
                return subprocess.CompletedProcess(
                    args=argv, returncode=1, stdout="", stderr=""
                )
            raise subprocess.CalledProcessError(
                255, argv, output="", stderr="Host key verification failed.\r\n"
            )

        with (
            patch("subprocess.run", side_effect=run),
            patch(
                "ttnn_visualizer.ssh_client.run_bounded",
                side_effect=lambda argv, **kwargs: run(argv),
            ),
        ):
            response = client.post(
                "/api/remote/test", json=_remote_connection_payload()
            )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

        verdict = response.get_json()[0]
        assert verdict["status"] == ConnectionTestStates.FAILED.value
        assert verdict["hostKey"]["issue"] == HostKeyIssue.UNKNOWN.value
        assert verdict["hostKey"]["host"] == "remote.example.com"
        assert verdict["hostKey"]["port"] == 22
        # The remedy that used to be appended to the host-key advice.
        assert "key-based authentication" not in verdict["message"]

    def test_a_real_changed_host_key_offers_no_trust(self, app, client):
        """A changed key must arrive distinguishable, so the UI can withhold the action."""
        app.config["SERVER_MODE"] = False

        def run(argv, *args, **kwargs):
            if "-G" in argv:
                return subprocess.CompletedProcess(
                    args=argv, returncode=0, stdout="hostname h\nport 22\n", stderr=""
                )
            if argv and argv[0] == "ssh-keygen":
                return subprocess.CompletedProcess(
                    args=argv, returncode=1, stdout="", stderr=""
                )
            raise subprocess.CalledProcessError(
                255, argv, output="", stderr=CHANGED_HOST_STDERR
            )

        with (
            patch("subprocess.run", side_effect=run),
            patch(
                "ttnn_visualizer.ssh_client.run_bounded",
                side_effect=lambda argv, **kwargs: run(argv),
            ),
        ):
            response = client.post(
                "/api/remote/test", json=_remote_connection_payload()
            )

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

        verdict = response.get_json()[0]
        assert verdict["hostKey"]["issue"] == HostKeyIssue.CHANGED.value
        assert "ssh-keygen -R" in verdict["message"]

    def test_a_path_status_line_carries_no_host_key_field(self, app, client):
        """`StatusMessage` must not have grown a `hostKey`.

        It is also the NPE upload response and is spread into every MLIR upload entry,
        so widening it there would change two responses this feature never touches.
        """
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test(
            client, _remote_connection_payload(), folders_per_path=[["/a"], ["/b"]]
        )

        assert response.status_code == HTTPStatus.OK
        assert all("hostKey" not in status for status in response.get_json())

    def test_reports_found_counts_are_confirmed(self, app, client):
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test(
            client,
            _remote_connection_payload(),
            folders_per_path=[["/a", "/b", "/c"], ["/x", "/y"]],
        )

        assert response.status_code == HTTPStatus.OK
        # A reachable directory no longer earns a line of its own.
        assert self._messages(response) == [
            "SSH connection established",
            "Found 3 memory reports",
            "Found 2 performance reports",
        ]

    def test_a_path_that_exists_but_holds_nothing_warns(self, app, client):
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test(
            client,
            _remote_connection_payload(),
            folders_per_path=[[], []],
        )

        statuses = response.get_json()[1:]
        assert [status["message"] for status in statuses] == [
            "Memory path exists but no reports found",
            "Performance path exists but no reports found",
        ]
        assert all(
            status["status"] == ConnectionTestStates.WARNING.value
            for status in statuses
        )

    def test_an_empty_path_does_not_suppress_the_other_count(self, app, client):
        """Each kind is judged against the path it searched, not the pair."""
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test(
            client,
            _remote_connection_payload(),
            folders_per_path=[["/a"], []],
        )

        assert self._messages(response) == [
            "SSH connection established",
            "Found 1 memory report",
            "Performance path exists but no reports found",
        ]

    def test_multihost_confirms_the_per_rank_search(self, app, client):
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test(
            client,
            {
                **_remote_connection_payload(),
                "performancePath": "/remote/generated/profiler/ttrun",
                "multihostPerformance": True,
            },
            folders_per_path=[["/a"], ["/ttrun/rank0/report", "/ttrun/rank1/report"]],
        )

        messages = self._messages(response)
        assert "Found 2 performance reports in per-rank subdirectories" in messages

    def test_multihost_empty_path_warns_with_the_expected_layout(self, app, client):
        """The layout hint has to survive the zero-count path, not just the found one.

        Pointing at the parent of the per-rank folders is the misconfiguration
        that produces this warning, so it is the case that most needs the hint.
        """
        app.config["SERVER_MODE"] = False

        response = self._run_connection_test(
            client,
            {
                **_remote_connection_payload(),
                "performancePath": "/remote/generated/profiler/ttrun",
                "multihostPerformance": True,
            },
            folders_per_path=[["/a"], []],
        )

        performance = response.get_json()[-1]
        assert performance["status"] == ConnectionTestStates.WARNING.value
        assert f"{MULTIHOST_REPORT_LAYOUT_HINT}/<report>" in performance["message"]

    def test_unconfigured_performance_path_is_not_reported(self, app, client):
        app.config["SERVER_MODE"] = False
        payload = _remote_connection_payload()
        del payload["performancePath"]

        response = self._run_connection_test(client, payload, folders_per_path=[["/a"]])

        messages = self._messages(response)
        assert "Found 1 memory report" in messages
        assert not any("performance" in message.lower() for message in messages)

    def test_single_report_is_not_pluralised(self):
        assert (
            _report_search_status("performance", _counted(1)).message
            == "Found 1 performance report"
        )
        assert (
            _report_search_status(
                "performance", _counted(1), in_rank_subdirectories=True
            ).message
            == "Found 1 performance report in per-rank subdirectories"
        )


class TestRejectedPayloadsAreBadRequests:
    """Every ``/api/remote`` route answers a rejected payload the same way.

    The validators tightened after these values were storable, so the offending
    connection can arrive from the client's own saved list rather than from a
    hand-crafted request. A 500 gives the user nothing to act on.
    """

    _PROFILER_FOLDER = {
        "reportName": "resnet50",
        "remotePath": "/remote/profiler/reports/resnet50",
        "lastModified": 1,
    }

    def _post(self, client, endpoint: str, *, connection: dict, profiler: dict):
        if endpoint == "/api/remote/test":
            return client.post(endpoint, json=connection)
        return client.post(
            endpoint, json={"connection": connection, "profiler": profiler}
        )

    @pytest.mark.parametrize(
        "endpoint",
        ["/api/remote/test", "/api/remote/sync", "/api/remote/use"],
        ids=["test", "sync", "use"],
    )
    def test_a_rejected_connection_path_is_a_bad_request(self, app, client, endpoint):
        app.config["SERVER_MODE"] = False

        response = self._post(
            client,
            endpoint,
            connection={**_remote_connection_payload(), "profilerPath": "reports"},
            profiler=self._PROFILER_FOLDER,
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.get_json()["error"] == "Invalid connection data"

    @pytest.mark.parametrize(
        "remote_path",
        ["/remote/reports\nrm -rf /", "relative/reports"],
        ids=["newline", "relative"],
    )
    @pytest.mark.parametrize(
        "endpoint", ["/api/remote/sync", "/api/remote/use"], ids=["sync", "use"]
    )
    def test_a_rejected_report_path_is_a_bad_request(
        self, app, client, endpoint, remote_path
    ):
        app.config["SERVER_MODE"] = False

        response = self._post(
            client,
            endpoint,
            connection=_remote_connection_payload(),
            profiler={**self._PROFILER_FOLDER, "remotePath": remote_path},
        )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.get_json()["error"] == "Invalid report data"


class TestReportSearchAgainstRealFind:
    """Run the emitted expression through a local ``find``.

    Discovery filtering happens remotely, so mocked-subprocess tests can only
    pin the command text. These exercise the real ``find`` semantics — the
    ``-mindepth``/``-maxdepth``/``-path`` combination is where the interesting
    behaviour lives, and both GNU and BSD ``find`` support all three.
    """

    @staticmethod
    def _profiler_tree(tmp_path: Path) -> Path:
        """A tt-metal profiler directory holding both single-host and multihost output.

        ``tt-run --tracy`` gives each rank a copy of the profiler root, so every
        rank has its own ``.logs`` holding the raw profile_log_device.csv beside
        the processed ``reports/<report>``. Both contain that CSV, which is why
        discovery cannot match on the CSV alone.
        """
        profiler = tmp_path / "generated" / "profiler"
        for report_dir in (
            profiler / "reports" / "single_host_report",
            profiler / ".logs",
            profiler / "ttrun" / "rank0" / "reports" / "report_a",
            profiler / "ttrun" / "rank0" / ".logs",
            profiler / "ttrun" / "rank1" / "reports" / "report_b",
            profiler / "ttrun" / "rank1" / ".logs",
        ):
            report_dir.mkdir(parents=True)
            (report_dir / TEST_PROFILER_FILE).write_text("x")
        return profiler

    @staticmethod
    def _expression(root: str, subdirectory_glob: Optional[str]) -> str:
        return _report_search_command(root, subdirectory_glob, [TEST_PROFILER_FILE])

    @staticmethod
    def _run_find(expression: str) -> list[str]:
        result = subprocess.run(
            expression, shell=True, capture_output=True, text=True, check=True
        )
        return sorted(line for line in result.stdout.splitlines() if line)

    def test_multihost_search_finds_every_rank_report(self, tmp_path):
        profiler = self._profiler_tree(tmp_path)
        ttrun = profiler / "ttrun"

        found = self._run_find(
            self._expression(str(ttrun), MULTIHOST_REPORT_PARENT_GLOB)
        )

        assert found == [
            str(ttrun / "rank0" / "reports" / "report_a"),
            str(ttrun / "rank1" / "reports" / "report_b"),
        ]

    def test_multihost_search_ignores_each_ranks_raw_logs(self, tmp_path):
        """Regression: `.logs` holds the raw CSV and was listed as a report."""
        profiler = self._profiler_tree(tmp_path)
        ttrun = profiler / "ttrun"

        found = self._run_find(
            self._expression(str(ttrun), MULTIHOST_REPORT_PARENT_GLOB)
        )

        assert not any(".logs" in path for path in found)

    def test_multihost_search_ignores_reports_under_a_non_rank_sibling(self, tmp_path):
        """Regression: pointing above ttrun used to list single-host reports instead.

        ``generated/profiler/reports/<report>`` sits at the same depth as
        ``generated/profiler/ttrun/rank0``, so depth alone matched it and the
        picker silently showed single-host reports.
        """
        profiler = self._profiler_tree(tmp_path)

        found = self._run_find(
            self._expression(str(profiler), MULTIHOST_REPORT_PARENT_GLOB)
        )

        assert found == []

    def test_trailing_slash_root_still_matches_rank_reports(self, tmp_path):
        """A configured trailing slash must not silently stop matching.

        GNU and BSD ``find`` disagree on whether the echoed root keeps the
        slash, so the root and the pattern are normalised together rather than
        the pattern being written for one implementation's output.
        """
        profiler = self._profiler_tree(tmp_path)
        ttrun = profiler / "ttrun"

        found = self._run_find(
            self._expression(f"{ttrun}/", MULTIHOST_REPORT_PARENT_GLOB)
        )

        assert f"{ttrun}/rank0/reports/report_a" in found
        assert not any("//" in directory for directory in found)

    def test_single_host_search_lists_immediate_children_only(self, tmp_path):
        profiler = self._profiler_tree(tmp_path)
        reports = profiler / "reports"

        found = self._run_find(self._expression(str(reports), None))

        assert found == [str(reports / "single_host_report")]

    def test_single_host_search_does_not_reach_rank_reports(self, tmp_path):
        """With the flag off, ttrun's rank directories hold no report CSV of their own."""
        profiler = self._profiler_tree(tmp_path)
        ttrun = profiler / "ttrun"

        found = self._run_find(self._expression(str(ttrun), None))

        assert found == []

    def test_multihost_search_ignores_the_single_host_reports_directory(self, tmp_path):
        """`<root>/reports/<report>` must not match when root is not the rank parent."""
        profiler = self._profiler_tree(tmp_path)

        found = self._run_find(
            self._expression(str(profiler), MULTIHOST_REPORT_PARENT_GLOB)
        )

        assert found == []

    def test_a_missing_root_exits_with_the_sentinel_and_prints_nothing(self, tmp_path):
        """The signal the connection test reads to fail the path rather than count zero."""
        result = subprocess.run(
            self._expression(str(tmp_path / "not-there"), None),
            shell=True,
            capture_output=True,
            text=True,
        )

        assert result.returncode == _MISSING_ROOT_EXIT_CODE
        assert result.stdout == ""

    def test_a_root_that_is_a_file_exits_with_its_own_sentinel(self, tmp_path):
        """A file passes `test -e`, so only the `-d` test separates it from a folder.

        Without it `find` prints nothing and exits cleanly, which the connection
        test would report as a directory holding no reports.
        """
        report_file = tmp_path / "reports"
        report_file.write_text("x")

        result = subprocess.run(
            self._expression(str(report_file), None),
            shell=True,
            capture_output=True,
            text=True,
        )

        assert result.returncode == _NOT_A_DIRECTORY_EXIT_CODE
        assert result.stdout == ""

    def test_a_root_that_exists_but_holds_nothing_succeeds_empty(self, tmp_path):
        """Distinct from the above: `find` ran, and found nothing to report."""
        empty = tmp_path / "reports"
        empty.mkdir()

        result = subprocess.run(
            self._expression(str(empty), None),
            shell=True,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        assert result.stdout == ""

    def test_a_root_symlinked_to_the_report_directory_still_finds_its_reports(
        self, tmp_path
    ):
        """The third thing `test -d` accepts, and the one `find` alone disagrees about.

        Both probes resolve symlinks, so a symlinked root reaches `find` having
        passed as a directory. Without `-H`, `find` refuses to descend through it
        and prints nothing — reported as a path holding no reports, with the
        reports sitting right there.
        """
        profiler = self._profiler_tree(tmp_path)
        link = tmp_path / "reports-link"
        link.symlink_to(profiler / "reports")

        found = self._run_find(self._expression(str(link), None))

        assert found == [str(link / "single_host_report")]

    def test_a_symlink_under_the_root_is_still_not_followed(self, tmp_path):
        """`-H` resolves the root only, so the search cannot wander off the tree.

        The link points at a directory that *does* hold the report CSV, so `-L`
        would list it as a report living under this root. Only the root was
        vouched for, so anything reached by following a link below it is not.
        """
        profiler = self._profiler_tree(tmp_path)
        reports = profiler / "reports"
        (reports / "elsewhere").symlink_to(profiler / "ttrun" / "rank0" / ".logs")

        found = self._run_find(self._expression(str(reports), None))

        assert found == [str(reports / "single_host_report")]


def test_remote_profiler_listing_breaks_equal_times_by_path(app):
    connection = RemoteConnection.model_validate(_remote_connection_payload())
    paths = [f"/remote/profiler/reports/{name}" for name in ("b", "c", "a")]

    def _describe(_connection, config_path, **_kwargs):
        return RemoteReportFolder(
            remotePath=str(Path(config_path).parent),
            reportName=Path(config_path).parent.name,
            lastModified=10,
        )

    with (
        app.app_context(),
        patch(
            "ttnn_visualizer.sftp_operations.find_folders_by_files",
            return_value=_found(paths),
        ),
        patch(
            "ttnn_visualizer.sftp_operations.get_remote_profiler_folder_from_config_path",
            side_effect=_describe,
        ),
    ):
        folders = get_remote_profiler_folders(connection)

    assert [folder.reportName for folder in folders] == ["a", "b", "c"]


class TestSyncRefreshesLastModified:
    """A synced row must move to where a fresh listing would put it.

    The client re-sorts on the `lastModified` this route returns, which would
    otherwise be its own value from an older listing.
    """

    def _sync(self, client, kind: str, *, refresh, sync=None):
        sync_target = (
            "ttnn_visualizer.views.sync_remote_profiler_folders"
            if kind == "profiler"
            else "ttnn_visualizer.views.sync_remote_performance_folders"
        )
        with (
            patch(sync_target, **(sync or {"return_value": SyncMethod.SFTP})),
            patch(
                "ttnn_visualizer.views.read_remote_report_last_modified", **refresh
            ) as read_time,
        ):
            response = client.post(
                "/api/remote/sync",
                json={
                    "connection": _remote_connection_payload(),
                    kind: {
                        "reportName": "bert",
                        "remotePath": f"/remote/{kind}/reports/bert",
                        "lastModified": 1,
                    },
                },
            )
        return response, read_time

    @pytest.fixture(autouse=True)
    def _local_install(self, app, tmp_path):
        app.config["SERVER_MODE"] = False
        app.config["REMOTE_DATA_DIRECTORY"] = str(tmp_path)

    @pytest.mark.parametrize("kind", ["profiler", "performance"])
    def test_the_response_carries_the_remote_time_read_after_the_sync(
        self, client, kind
    ):
        response, read_time = self._sync(client, kind, refresh={"return_value": 99})

        assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
        assert response.get_json()["lastModified"] == 99
        (_, folder), kwargs = read_time.call_args
        assert folder.remotePath == f"/remote/{kind}/reports/bert"
        assert kwargs == {"is_profiler": kind == "profiler"}

    @pytest.mark.parametrize("kind", ["profiler", "performance"])
    def test_the_time_is_re_read_before_the_sync_is_stamped(self, client, kind):
        """Stamped first, a remote time read a moment later could pass `lastSynced`
        and mark the copy the user just synced as outdated."""
        stamped_at_refresh = []

        def _read(_connection, folder, **_kwargs):
            stamped_at_refresh.append(folder.lastSynced)
            return 99

        response, _ = self._sync(client, kind, refresh={"side_effect": _read})

        assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
        assert stamped_at_refresh == [None]
        assert response.get_json()["lastSynced"] is not None

    @pytest.mark.parametrize("kind", ["profiler", "performance"])
    def test_a_failed_sync_reads_no_time(self, client, kind):
        response, read_time = self._sync(
            client,
            kind,
            refresh={"return_value": 99},
            sync={
                "side_effect": RemoteConnectionException(
                    message="lost", status=ConnectionTestStates.FAILED
                )
            },
        )

        assert response.status_code != HTTPStatus.OK
        read_time.assert_not_called()

    @pytest.mark.parametrize("kind", ["profiler", "performance"])
    @pytest.mark.parametrize(
        "error",
        [
            RemoteConnectionException(
                message="lost", status=ConnectionTestStates.FAILED
            ),
            subprocess.TimeoutExpired(cmd="ssh", timeout=1),
        ],
        ids=["connection", "timeout"],
    )
    def test_a_failed_refresh_keeps_the_sync_and_the_sent_time(
        self, client, kind, error
    ):
        response, _ = self._sync(client, kind, refresh={"side_effect": error})

        assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
        body = response.get_json()
        assert body["lastModified"] == 1
        assert body["lastSynced"] is not None

    @pytest.mark.parametrize("kind", ["profiler", "performance"])
    @pytest.mark.parametrize(
        "stderr",
        [
            "ssh: connect to host h port 22: Connection refused",
            "Permission denied (publickey).",
        ],
        ids=["unreachable", "auth"],
    )
    def test_ssh_failing_during_the_refresh_keeps_the_sync_and_the_sent_time(
        self, client, kind, stderr
    ):
        """Drives the real refresh, whose SSH errors are not `RemoteConnectionException`
        until its decorator converts them."""
        lost = subprocess.CompletedProcess(args=["ssh"], returncode=255, stderr=stderr)
        with patch(
            "ttnn_visualizer.sftp_operations.subprocess.run", return_value=lost
        ) as run:
            response, _ = self._sync(
                client,
                kind,
                refresh={"side_effect": read_remote_report_last_modified},
            )

        run.assert_called()
        assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
        body = response.get_json()
        assert body["lastModified"] == 1
        assert body["lastSynced"] is not None
