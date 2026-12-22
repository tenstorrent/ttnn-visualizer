# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A report opened by path keeps its path until the reader picks or uploads its kind (#2119).

`--memory-report-path` / `--performance-path`, `POST /api/instance/local-paths` and the
agent tools' links, which the app opens through that route, store each report's folder
name with no location. An update that left such a report out used to rebuild its path
from that name under the data directory: a report that isn't there, or a namesake read
in its place with no error.
"""

from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from typing import Optional, Tuple
from unittest.mock import patch

import pytest
from ttnn_visualizer.app import _create_preloaded_instance, parse_args
from ttnn_visualizer.models import ReportLocation
from ttnn_visualizer.tests.report_folders import local_mode  # noqa: F401
from ttnn_visualizer.tests.report_folders import (
    MEMORY_DATABASE,
    PERFORMANCE_FILES,
    PERFORMANCE_RUN,
    memory_report,
    performance_report,
)

MEMORY_NAME = "bge_m3"

LOCAL = ReportLocation.LOCAL.value

REMOTE_HOST = "remote.example.com"
REMOTE_CONNECTION = {
    "name": "remote",
    "username": "tester",
    "host": REMOTE_HOST,
    "port": 22,
    "profilerPath": "/remote/profiler",
    "performancePath": "/remote/performance",
}


def _upload_folder(app, kind_setting: str) -> Path:
    return Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config[kind_setting]


@pytest.fixture
def opened(tmp_path):
    """A memory and a performance report outside the data directory, where TT-Metal writes them."""
    generated = tmp_path / "tt-metal" / "generated"
    return (
        memory_report(generated / "ttnn" / "reports" / MEMORY_NAME),
        performance_report(generated / "profiler" / "reports" / PERFORMANCE_RUN),
    )


@pytest.fixture
def listed(app, local_mode):
    """A memory and a performance report in the data directory, as the pickers list them."""
    return (
        memory_report(_upload_folder(app, "PROFILER_DIRECTORY_NAME") / "listed_memory"),
        performance_report(
            _upload_folder(app, "PERFORMANCE_DIRECTORY_NAME") / "listed_performance"
        ),
    )


@pytest.fixture(params=[False, True], ids=["nothing-there", "namesake-there"])
def namesakes(request, app, local_mode):
    """Other reports under the opened reports' folder names in the data directory.

    Without them a rebuilt path finds no report; with them it reads the namesake instead,
    and nothing says it is another report.
    """
    if request.param:
        memory_report(_upload_folder(app, "PROFILER_DIRECTORY_NAME") / MEMORY_NAME)
        performance_report(
            _upload_folder(app, "PERFORMANCE_DIRECTORY_NAME") / PERFORMANCE_RUN
        )


def _open_by_local_paths(client, memory: Path, performance: Path) -> str:
    response = client.post(
        "/api/instance/local-paths",
        json={"profiler_path": str(memory), "performance_path": str(performance)},
    )
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    return response.get_json()["instance_id"]


def _open_by_cli_flags(app, memory: Path, performance: Path) -> str:
    args = parse_args(
        ["--memory-report-path", str(memory), "--performance-path", str(performance)]
    )
    with patch("ttnn_visualizer.app.create_app", return_value=app):
        instance_id = _create_preloaded_instance(args)
    assert instance_id is not None
    return instance_id


@pytest.fixture(params=["local-paths", "cli-flags"])
def open_by_path(request, app, client, local_mode):
    """Each way a report is opened by path; an agent tool's link opens through the first."""
    if request.param == "local-paths":
        return lambda memory, performance: _open_by_local_paths(
            client, memory, performance
        )
    return lambda memory, performance: _open_by_cli_flags(app, memory, performance)


def _resolved(path: Optional[str]) -> Optional[Path]:
    return Path(path).resolve() if path else None


def _paths(client, instance_id: str) -> Tuple[Optional[Path], Optional[Path]]:
    """The memory report's database and the performance report's folder the instance reads."""
    instance = client.get(
        "/api/instance", query_string={"instanceId": instance_id}
    ).get_json()
    return _resolved(instance["profiler_path"]), _resolved(instance["performance_path"])


def _pick(client, instance_id: str, **active_report) -> None:
    """What a report picker sends: one kind's name and location, nothing of the other."""
    response = client.put(
        "/api/instance",
        query_string={"instanceId": instance_id},
        json={"active_report": active_report},
    )
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)


def _upload(client, instance_id: str, kind: str, folder: str, *file_names: str) -> None:
    response = client.post(
        f"/api/local/upload/{kind}",
        query_string={"instanceId": instance_id},
        data={
            "files": [(BytesIO(b"bytes"), f"{folder}/{name}") for name in file_names]
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)


def _synced_copy(app, kind_setting: str, name: str) -> Path:
    """Where `/api/remote/use` reads a report synced from REMOTE_HOST."""
    return (
        Path(app.config["REMOTE_DATA_DIRECTORY"])
        / REMOTE_HOST
        / app.config[kind_setting]
        / name
    )


def _mount(client, instance_id: str, kind: str, name: str) -> None:
    """What a remote picker sends for a synced report: `kind` is profiler or performance."""
    response = client.post(
        "/api/remote/use",
        query_string={"instanceId": instance_id},
        json={
            "connection": REMOTE_CONNECTION,
            kind: {
                "reportName": name,
                "remotePath": f"/remote/{kind}/{name}",
                "lastModified": 1,
            },
        },
    )
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)


def _upload_npe_trace(app, client, instance_id: str) -> None:
    response = client.post(
        "/api/local/upload/npe",
        query_string={"instanceId": instance_id},
        data={"files": [(BytesIO(b"{}"), "trace.json")]},
        content_type="multipart/form-data",
    )
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)


def _pick_mlir_graph(app, client, instance_id: str) -> None:
    graph = _synced_copy(app, "MLIR_DIRECTORY_NAME", "graph.json")
    graph.parent.mkdir(parents=True)
    graph.write_text("{}")
    response = client.post(
        "/api/mlir/active",
        query_string={"instanceId": instance_id},
        json={"name": "graph", "host": REMOTE_HOST},
    )
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)


@pytest.mark.usefixtures("namesakes")
class TestPickingTheOtherReport:
    def test_a_performance_pick_keeps_the_memory_report(
        self, client, open_by_path, opened, listed
    ):
        memory, performance = opened
        _, listed_performance = listed
        instance_id = open_by_path(memory, performance)

        _pick(
            client,
            instance_id,
            performance_name=listed_performance.name,
            performance_location=LOCAL,
        )

        assert _paths(client, instance_id) == (
            (memory / MEMORY_DATABASE).resolve(),
            listed_performance.resolve(),
        )

    def test_a_memory_pick_keeps_the_performance_report(
        self, client, open_by_path, opened, listed
    ):
        memory, performance = opened
        listed_memory, _ = listed
        instance_id = open_by_path(memory, performance)

        _pick(
            client,
            instance_id,
            profiler_name=listed_memory.name,
            profiler_location=LOCAL,
        )

        assert _paths(client, instance_id) == (
            (listed_memory / MEMORY_DATABASE).resolve(),
            performance.resolve(),
        )


@pytest.mark.usefixtures("namesakes")
class TestUploadingTheOtherReport:
    def test_a_memory_upload_keeps_the_performance_report(
        self, app, client, open_by_path, opened
    ):
        memory, performance = opened
        instance_id = open_by_path(memory, performance)

        _upload(client, instance_id, "profiler", "uploaded_memory", MEMORY_DATABASE)

        assert _paths(client, instance_id) == (
            (
                _upload_folder(app, "PROFILER_DIRECTORY_NAME")
                / "uploaded_memory"
                / MEMORY_DATABASE
            ).resolve(),
            performance.resolve(),
        )

    def test_a_performance_upload_keeps_the_memory_report(
        self, app, client, open_by_path, opened
    ):
        memory, performance = opened
        instance_id = open_by_path(memory, performance)

        _upload(
            client,
            instance_id,
            "performance",
            "uploaded_performance",
            *PERFORMANCE_FILES,
        )

        assert _paths(client, instance_id) == (
            (memory / MEMORY_DATABASE).resolve(),
            (
                _upload_folder(app, "PERFORMANCE_DIRECTORY_NAME")
                / "uploaded_performance"
            ).resolve(),
        )


@pytest.mark.usefixtures("namesakes")
class TestMountingTheOtherReport:
    def test_a_remote_memory_report_keeps_the_performance_report(
        self, app, client, open_by_path, opened
    ):
        memory, performance = opened
        synced = memory_report(
            _synced_copy(app, "PROFILER_DIRECTORY_NAME", "remote_memory")
        )
        instance_id = open_by_path(memory, performance)

        _mount(client, instance_id, "profiler", synced.name)

        assert _paths(client, instance_id) == (
            (synced / MEMORY_DATABASE).resolve(),
            performance.resolve(),
        )

    def test_a_remote_performance_report_keeps_the_memory_report(
        self, app, client, open_by_path, opened
    ):
        memory, performance = opened
        synced = performance_report(
            _synced_copy(app, "PERFORMANCE_DIRECTORY_NAME", "remote_performance")
        )
        instance_id = open_by_path(memory, performance)

        _mount(client, instance_id, "performance", synced.name)

        assert _paths(client, instance_id) == (
            (memory / MEMORY_DATABASE).resolve(),
            synced.resolve(),
        )


@pytest.mark.parametrize(
    "choose", [_upload_npe_trace, _pick_mlir_graph], ids=["npe-upload", "mlir-pick"]
)
def test_an_npe_trace_or_mlir_graph_keeps_both_reports(
    app, client, open_by_path, opened, choose
):
    """Each names neither a memory nor a performance report, so both are left out."""
    memory, performance = opened
    instance_id = open_by_path(memory, performance)

    choose(app, client, instance_id)

    assert _paths(client, instance_id) == (
        (memory / MEMORY_DATABASE).resolve(),
        performance.resolve(),
    )


def test_picking_the_namesake_from_the_list_replaces_the_opened_report(
    app, client, open_by_path, opened
):
    """The listed report of the same name is another report, and picking it opens that one."""
    memory, performance = opened
    namesake = memory_report(
        _upload_folder(app, "PROFILER_DIRECTORY_NAME") / MEMORY_NAME
    )
    instance_id = open_by_path(memory, performance)

    _pick(client, instance_id, profiler_name=MEMORY_NAME, profiler_location=LOCAL)

    assert _paths(client, instance_id) == (
        (namesake / MEMORY_DATABASE).resolve(),
        performance.resolve(),
    )


def test_each_report_keeps_its_path_until_its_own_kind_is_replaced(
    app, client, open_by_path, opened, listed
):
    """Picking or uploading a report replaces its kind's path; the other keeps its own."""
    memory, performance = opened
    listed_memory, listed_performance = listed
    uploaded_memory = _upload_folder(app, "PROFILER_DIRECTORY_NAME") / "uploaded_memory"
    instance_id = open_by_path(memory, performance)

    _pick(
        client, instance_id, profiler_name=listed_memory.name, profiler_location=LOCAL
    )
    assert _paths(client, instance_id) == (
        (listed_memory / MEMORY_DATABASE).resolve(),
        performance.resolve(),
    )

    _upload(client, instance_id, "profiler", uploaded_memory.name, MEMORY_DATABASE)
    assert _paths(client, instance_id) == (
        (uploaded_memory / MEMORY_DATABASE).resolve(),
        performance.resolve(),
    )

    _pick(
        client,
        instance_id,
        performance_name=listed_performance.name,
        performance_location=LOCAL,
    )
    assert _paths(client, instance_id) == (
        (uploaded_memory / MEMORY_DATABASE).resolve(),
        listed_performance.resolve(),
    )


def test_a_report_opened_by_path_can_still_be_closed(client, open_by_path, opened):
    """Clearing names the report, as "", so its path goes with it; the other stays."""
    memory, performance = opened
    instance_id = open_by_path(memory, performance)

    _pick(client, instance_id, profiler_name="")

    assert _paths(client, instance_id) == (None, performance.resolve())


@pytest.mark.parametrize(
    "name_key", ["profiler_name", "performance_name"], ids=["memory", "performance"]
)
def test_a_name_sent_without_its_location_leaves_both_reports(
    client, open_by_path, opened, name_key
):
    """A name sent without its location isn't stored, so it moves no path either."""
    memory, performance = opened
    instance_id = open_by_path(memory, performance)

    _pick(client, instance_id, **{name_key: "other"})

    assert _paths(client, instance_id) == (
        (memory / MEMORY_DATABASE).resolve(),
        performance.resolve(),
    )
