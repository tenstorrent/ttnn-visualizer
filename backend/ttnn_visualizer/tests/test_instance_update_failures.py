# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A report the app could not attach to an instance is never answered as attached.

`update_instance` used to return a Flask response tuple that every caller dropped, so
a refused database write was logged and the route still answered 200 (#2746).
"""

from http import HTTPStatus
from io import BytesIO
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from ttnn_visualizer import instances
from ttnn_visualizer.decorators import MISSING_INSTANCE_ID
from ttnn_visualizer.exceptions import InstanceUpdateFailed
from ttnn_visualizer.extensions import db
from ttnn_visualizer.instances import update_instance
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.utils import UPLOAD_SESSION_KEYS

# Each upload route, where it saves, and the smallest body it accepts.
_UPLOADS = {
    "/api/local/upload/profiler": (
        "PROFILER_DIRECTORY_NAME",
        [("report/db.sqlite", b"sqlite")],
    ),
    "/api/local/upload/performance": (
        "PERFORMANCE_DIRECTORY_NAME",
        [
            ("perf/profile_log_device.csv", b"device"),
            ("perf/ops_perf_results_2026.csv", b"ops"),
        ],
    ),
    "/api/local/upload/npe": ("NPE_DIRECTORY_NAME", [("trace.json", b"{}")]),
}


@pytest.fixture
def local_app(app, monkeypatch):
    monkeypatch.setitem(app.config, "SERVER_MODE", False)
    return app


def _upload_root(app, endpoint: str) -> Path:
    directory_setting, _ = _UPLOADS[endpoint]
    return Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config[directory_setting]


def _post_upload(app, endpoint: str, query_string: dict, client=None):
    _, parts = _UPLOADS[endpoint]
    return (client or app.test_client()).post(
        endpoint,
        query_string=query_string,
        data={"files": [(BytesIO(body), name) for name, body in parts]},
        content_type="multipart/form-data",
    )


def _refuse_commits(monkeypatch):
    def _commit(*args, **kwargs):
        raise OperationalError("UPDATE instances", {}, Exception("database is locked"))

    # Bound in `instances`, where `update_instance` calls it.
    monkeypatch.setattr(instances, "commit_and_log_session", _commit)


def test_a_refused_update_raises_and_rolls_the_session_back(local_app, monkeypatch):
    _refuse_commits(monkeypatch)

    with local_app.test_request_context():
        with pytest.raises(InstanceUpdateFailed):
            update_instance(instance_id="refused", profiler_path="/nowhere/db.sqlite")

        # Rolled back, so the session is usable and kept nothing of the update. The
        # bare row `get_or_create_instance` commits first stays, as it always has.
        stored = InstanceTable.query.filter_by(instance_id="refused").one()
        assert stored.profiler_path != "/nowhere/db.sqlite"


def test_an_update_naming_no_instance_raises(local_app):
    """`instances.instance_id` is NOT NULL, so the write itself is refused."""
    with local_app.test_request_context():
        with pytest.raises(InstanceUpdateFailed):
            update_instance(instance_id=None, profiler_path="/nowhere/db.sqlite")

        assert db.session.query(InstanceTable).count() == 0


@pytest.mark.parametrize(
    "query_string", [{}, {"instanceId": ""}], ids=["omitted", "empty"]
)
@pytest.mark.parametrize("endpoint", sorted(_UPLOADS))
def test_a_local_upload_naming_no_instance_is_refused_before_saving(
    local_app, endpoint, query_string
):
    response = _post_upload(local_app, endpoint, query_string)

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.get_json()["error"] == MISSING_INSTANCE_ID
    upload_root = _upload_root(local_app, endpoint)
    assert not upload_root.exists() or not any(upload_root.iterdir())


@pytest.mark.parametrize("endpoint", sorted(_UPLOADS))
def test_an_upload_whose_instance_update_fails_is_not_answered_as_attached(
    local_app, monkeypatch, endpoint
):
    _refuse_commits(monkeypatch)

    response = _post_upload(local_app, endpoint, {"instanceId": "pytest-attach"})

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.get_json() == {"error": InstanceUpdateFailed.DEFAULT_MESSAGE}


@pytest.fixture
def hosted_app(app, monkeypatch):
    monkeypatch.setitem(app.config, "SERVER_MODE", True)
    return app


def _saved_files(root: Path) -> list:
    return [path for path in root.rglob("*") if path.is_file()] if root.exists() else []


@pytest.mark.parametrize("endpoint", sorted(_UPLOADS))
def test_a_hosted_upload_whose_instance_update_fails_is_discarded(
    hosted_app, monkeypatch, endpoint
):
    """Nothing could reach it, as it isn't recorded in the session either, so it would
    only hold shared upload space, and a retry would save another copy."""
    client = hosted_app.test_client()
    # Owned by this session first, so the refusal comes from the attaching write.
    client.get("/api/instance", query_string={"instanceId": "pytest-hosted"})
    _refuse_commits(monkeypatch)

    response = _post_upload(
        hosted_app, endpoint, {"instanceId": "pytest-hosted"}, client=client
    )

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert _saved_files(_upload_root(hosted_app, endpoint)) == []
    with client.session_transaction() as flask_session:
        assert not any(flask_session.get(key) for key in UPLOAD_SESSION_KEYS)


def test_a_local_reupload_whose_instance_update_fails_keeps_the_folder(
    local_app, monkeypatch
):
    """Locally a re-upload overwrites the existing folder's files, so they stay."""
    endpoint = "/api/local/upload/profiler"
    report = _upload_root(local_app, endpoint) / "report"
    report.mkdir(parents=True)
    (report / "config.json").write_bytes(b"{}")
    _refuse_commits(monkeypatch)

    response = _post_upload(local_app, endpoint, {"instanceId": "pytest-local"})

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert (report / "db.sqlite").read_bytes() == b"sqlite"
    assert (report / "config.json").exists()


def test_a_refused_report_switch_is_an_error(local_app, client, monkeypatch):
    """`PUT /instance` answers its own 500, so the failure must reach it as raised."""
    instance_id = "pytest-switch"
    client.get("/api/instance", query_string={"instanceId": instance_id})
    _refuse_commits(monkeypatch)

    response = client.put(
        "/api/instance",
        query_string={"instanceId": instance_id},
        json={"active_report": {"profiler_name": ""}},
    )

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
