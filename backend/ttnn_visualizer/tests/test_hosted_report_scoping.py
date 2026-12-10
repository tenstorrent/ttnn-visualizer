# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A hosted session can only reach the reports it uploaded, plus the demos.

Under `SERVER_MODE` every visitor shares one upload directory, and a report an update
names gets its path computed from that name. So a stored name that differs from the
folder actually created, or a name a caller picks through `PUT /instance`, would point
the instance at whichever folder carries it, and the read endpoints would then serve
that folder to the caller. Reports an update or upload leaves out keep their paths.
"""

import json
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from ttnn_visualizer import file_uploads
from ttnn_visualizer.app import create_app
from ttnn_visualizer.enums import ConnectionTestStates
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.tests.fixture_settings import base_test_settings
from ttnn_visualizer.utils import UPLOAD_SESSION_KEYS
from ttnn_visualizer.views import _UPLOAD_KINDS

_SECRET = ["another session's operation history"]


@pytest.fixture
def hosted_app(app):
    app.config["SERVER_MODE"] = True
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    return app


def _upload_root(app, directory_key) -> Path:
    return Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config[directory_key]


def _profiler_root(app) -> Path:
    return _upload_root(app, "PROFILER_DIRECTORY_NAME")


def _upload_profiler(client, instance_id, parts, folder_name=None):
    data = {"files": [(BytesIO(body), name) for name, body in parts]}
    if folder_name is not None:
        data["folderName"] = folder_name
    return client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": instance_id},
        data=data,
        content_type="multipart/form-data",
    )


def _upload_performance(client, instance_id, folder):
    return client.post(
        "/api/local/upload/performance",
        query_string={"instanceId": instance_id},
        data={
            "files": [
                (BytesIO(b"csv,bytes\n"), f"{folder}/profile_log_device.csv"),
                (BytesIO(b"op,perf\n"), f"{folder}/ops_perf_results_2026.csv"),
            ]
        },
        content_type="multipart/form-data",
    )


def _upload_victim_report(app) -> str:
    """Upload a report from a separate session and return the folder it landed in."""
    victim = app.test_client()
    response = _upload_profiler(
        victim,
        "victim-instance",
        [
            ("victim/db.sqlite", b"sqlite"),
            ("victim/operation_history.json", json.dumps(_SECRET).encode()),
        ],
    )
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    return response.get_json()["path"]


def _stored_instance(app, instance_id) -> InstanceTable:
    with app.app_context():
        return InstanceTable.query.filter_by(instance_id=instance_id).first()


def _put_instance(client, caller_instance_id, active_report, **extra):
    return client.put(
        "/api/instance",
        query_string={"instanceId": caller_instance_id},
        json={"active_report": active_report, **extra},
    )


# ---- Uploads store the folder they created --------------------------------


def test_hosted_profiler_upload_stores_the_created_folder_name(hosted_app):
    client = hosted_app.test_client()

    response = _upload_profiler(client, "mine", [("report/db.sqlite", b"sqlite")])

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    folder = response.get_json()["path"]
    assert folder != "report" and folder.endswith("_report")
    stored = _stored_instance(hosted_app, "mine")
    assert stored.active_report["profiler_name"] == folder
    assert Path(stored.profiler_path) == _profiler_root(hosted_app) / folder / (
        "db.sqlite"
    )


def test_hosted_performance_upload_stores_the_created_folder_name(hosted_app):
    client = hosted_app.test_client()

    response = _upload_performance(client, "mine", "perf_run")

    assert response.get_json()["status"] == ConnectionTestStates.OK.value
    stored = _stored_instance(hosted_app, "mine")
    assert (
        stored.active_report["performance_name"] == Path(stored.performance_path).name
    )
    assert stored.active_report["performance_name"].endswith("_perf_run")


def test_a_later_upload_does_not_repoint_the_memory_report_at_another_session(
    hosted_app,
):
    """Upload under another session's folder name, then any upload that rebuilds paths.

    Before the fix the stored name was the client's, so the performance upload's
    instance update rebuilt `profiler_path` as `<profiler dir>/<victim folder>`.
    """
    victim_folder = _upload_victim_report(hosted_app)
    attacker = hosted_app.test_client()
    _upload_profiler(
        attacker, "attacker", [("db.sqlite", b"sqlite")], folder_name=victim_folder
    )
    profiler_path_before = _stored_instance(hosted_app, "attacker").profiler_path

    _upload_performance(attacker, "attacker", "perf_run")

    assert _stored_instance(hosted_app, "attacker").profiler_path == (
        profiler_path_before
    )
    response = attacker.get(
        "/api/operation-history", query_string={"instanceId": "attacker"}
    )
    assert response.get_json() != _SECRET


def test_hosted_profiler_upload_refuses_a_database_below_the_report_folder(
    hosted_app,
):
    """A nested `db.sqlite` would make its client-named sub-folder the listed report."""
    victim_folder = _upload_victim_report(hosted_app)
    attacker = hosted_app.test_client()

    response = _upload_profiler(
        attacker,
        "attacker",
        [(f"{victim_folder}/db.sqlite", b"sqlite")],
        folder_name="mine",
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert "db.sqlite must be at the top of its folder" in response.get_json()["error"]
    listing = attacker.get("/api/profiler", query_string={"instanceId": "attacker"})
    assert victim_folder not in [folder["path"] for folder in listing.get_json()]
    # The refused upload's folder is gone, not left behind empty.
    assert not list(_profiler_root(hosted_app).glob("*_mine"))


def test_local_refused_reupload_keeps_the_existing_reports_files(app):
    """A local re-upload writes into the existing folder; a refusal removes only its own parts."""
    app.config["SERVER_MODE"] = False
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    report = _profiler_root(app) / "report"
    report.mkdir(parents=True)
    (report / "db.sqlite").write_bytes(b"existing")
    (report / "config.json").write_bytes(b"{}")
    client = app.test_client()

    response = _upload_profiler(
        client, "mine", [("nested/db.sqlite", b"sqlite")], folder_name="report"
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert (report / "db.sqlite").read_bytes() == b"existing"
    assert (report / "config.json").exists()
    assert not (report / "nested").exists()


@pytest.mark.parametrize("malware_scanner", [None, "true"])
def test_hosted_upload_keeps_every_part_in_one_folder_as_the_clock_ticks(
    hosted_app, monkeypatch, malware_scanner
):
    """Each part used to take its own timestamp, so a second boundary split the report.

    With the scanner on, parts are scanned one by one, which makes crossing a boundary
    likely; `db.sqlite` then landed outside the first part's folder and the upload 422d.
    """
    hosted_app.config["MALWARE_SCANNER"] = malware_scanner
    ticks = iter(range(1_700_000_000, 1_700_001_000))
    monkeypatch.setattr(file_uploads, "time", SimpleNamespace(time=lambda: next(ticks)))
    client = hosted_app.test_client()

    response = _upload_profiler(
        client,
        "mine",
        [
            ("report/operation_history.json", b"[]"),
            ("report/db.sqlite", b"sqlite"),
        ],
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    folder = response.get_json()["path"]
    assert sorted(
        path.name for path in (_profiler_root(hosted_app) / folder).iterdir()
    ) == [
        "db.sqlite",
        "operation_history.json",
    ]


def test_same_second_hosted_uploads_of_one_name_get_their_own_folders(
    hosted_app, monkeypatch
):
    """The prefix used to be the second alone, so two sessions shared one folder.

    Each session's instance then pointed at a folder the other could overwrite.
    """
    monkeypatch.setattr(
        file_uploads, "time", SimpleNamespace(time=lambda: 1_700_000_000)
    )
    first, second = hosted_app.test_client(), hosted_app.test_client()

    first_folder = _upload_profiler(
        first, "first", [("report/db.sqlite", b"first")]
    ).get_json()["path"]
    second_folder = _upload_profiler(
        second, "second", [("report/db.sqlite", b"second")]
    ).get_json()["path"]

    assert first_folder != second_folder
    root = _profiler_root(hosted_app)
    assert (root / first_folder / "db.sqlite").read_bytes() == b"first"
    assert (root / second_folder / "db.sqlite").read_bytes() == b"second"
    assert _stored_instance(hosted_app, "first").profiler_path == str(
        root / first_folder / "db.sqlite"
    )


# ---- PUT /instance is confined to the session's own reports ----------------


def test_hosted_instance_update_selects_an_own_report(hosted_app):
    client = hosted_app.test_client()
    folder = _upload_profiler(
        client, "mine", [("report/db.sqlite", b"sqlite")]
    ).get_json()["path"]
    _put_instance(client, "mine", {"profiler_name": ""})

    response = _put_instance(
        client, "mine", {"profiler_name": folder, "profiler_location": "local"}
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert Path(_stored_instance(hosted_app, "mine").profiler_path) == (
        _profiler_root(hosted_app) / folder / "db.sqlite"
    )


def test_hosted_instance_update_clears_a_report(hosted_app):
    client = hosted_app.test_client()
    _upload_profiler(client, "mine", [("report/db.sqlite", b"sqlite")])

    response = _put_instance(client, "mine", {"profiler_name": ""})

    assert response.status_code == HTTPStatus.OK
    assert not _stored_instance(hosted_app, "mine").profiler_path


def test_hosted_instance_update_refuses_another_sessions_report(hosted_app):
    victim_folder = _upload_victim_report(hosted_app)
    attacker = hosted_app.test_client()

    response = _put_instance(
        attacker,
        "attacker",
        {"profiler_name": victim_folder, "profiler_location": "local"},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    history = attacker.get(
        "/api/operation-history", query_string={"instanceId": "attacker"}
    )
    assert history.get_json() != _SECRET


def test_hosted_instance_update_refuses_another_sessions_performance_report(
    hosted_app,
):
    victim = hosted_app.test_client()
    _upload_performance(victim, "victim-instance", "perf_run")
    victim_folder = _stored_instance(hosted_app, "victim-instance").active_report[
        "performance_name"
    ]
    attacker = hosted_app.test_client()

    response = _put_instance(
        attacker,
        "attacker",
        {"performance_name": victim_folder, "performance_location": "local"},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert not _stored_instance(hosted_app, "attacker").performance_path


def test_hosted_instance_update_refuses_a_name_that_extends_an_own_one(
    hosted_app, monkeypatch
):
    """Selection is exact membership: an own `<ts>_rep` grants nothing on `<ts>_report`."""
    monkeypatch.setattr(
        file_uploads, "time", SimpleNamespace(time=lambda: 1_700_000_000)
    )
    # Pinned so both uploads share a prefix, the case a prefix match would get wrong.
    monkeypatch.setattr(file_uploads.secrets, "token_hex", lambda nbytes: "cafebabe")
    victim_folder = _upload_victim_report(hosted_app)
    attacker = hosted_app.test_client()
    own_folder = _upload_profiler(
        attacker, "attacker", [("vic/db.sqlite", b"sqlite")]
    ).get_json()["path"]
    assert victim_folder.startswith(own_folder)

    response = _put_instance(
        attacker,
        "attacker",
        {"profiler_name": victim_folder, "profiler_location": "local"},
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_hosted_instance_update_selects_a_demo(hosted_app):
    demo = "WH_DEMO_n300-llama"
    (_profiler_root(hosted_app) / demo).mkdir(parents=True)
    client = hosted_app.test_client()

    response = _put_instance(
        client, "mine", {"profiler_name": demo, "profiler_location": "local"}
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)


def _upload_own_profiler(client, instance_id="mine"):
    return _upload_profiler(
        client, instance_id, [("report/db.sqlite", b"sqlite")]
    ).get_json()["path"]


def _upload_own_performance(client, instance_id="mine"):
    response = _upload_performance(client, instance_id, "perf_run")
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    # Its response carries no folder name; the instance stores the created one.
    stored = _stored_instance(client.application, instance_id)
    return stored.active_report["performance_name"]


_OWN_REPORT_KINDS = pytest.mark.parametrize(
    "upload, kind",
    [(_upload_own_profiler, "profiler"), (_upload_own_performance, "performance")],
    ids=["memory", "performance"],
)


@_OWN_REPORT_KINDS
def test_hosted_listing_shows_an_own_report(hosted_app, upload, kind):
    client = hosted_app.test_client()
    folder = upload(client)

    listing = client.get(f"/api/{kind}", query_string={"instanceId": "mine"})

    assert listing.status_code == HTTPStatus.OK, listing.get_data(as_text=True)
    assert folder in [report["path"] for report in listing.get_json()]


@_OWN_REPORT_KINDS
def test_hosted_instance_update_selects_an_own_report_of_each_kind(
    hosted_app, upload, kind
):
    client = hosted_app.test_client()
    folder = upload(client)
    _put_instance(client, "mine", {f"{kind}_name": ""})

    response = _put_instance(
        client, "mine", {f"{kind}_name": folder, f"{kind}_location": "local"}
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert _stored_instance(hosted_app, "mine").active_report[f"{kind}_name"] == folder


@_OWN_REPORT_KINDS
def test_hosted_instance_update_reselects_its_report_once_the_upload_entry_is_gone(
    hosted_app, upload, kind
):
    """The instance's current report stays selectable after the session's FIFO drops it."""
    client = hosted_app.test_client()
    folder = upload(client)
    with client.session_transaction() as flask_session:
        flask_session[f"{kind}_paths"] = []

    response = _put_instance(
        client, "mine", {f"{kind}_name": folder, f"{kind}_location": "local"}
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)


@pytest.mark.parametrize(
    "name_key", ["profiler_name", "performance_name", "npe_name", "mlir_name"]
)
@pytest.mark.parametrize("name", [0, False, [], {}, 7])
def test_hosted_instance_update_refuses_a_name_that_is_not_a_string(
    hosted_app, name_key, name
):
    client = hosted_app.test_client()

    response = _put_instance(client, "mine", {name_key: name})

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert client.get(
        "/api/instance", query_string={"instanceId": "mine"}
    ).status_code == (HTTPStatus.OK)


@pytest.mark.parametrize(
    "active_report",
    [
        {"profiler_name": "x", "profiler_location": "local", "profiler_path": "/etc"},
        {"performance_path": "/etc"},
        {"npe_path": "/etc/passwd"},
        {"mlir_path": "/etc/passwd"},
        {"npe_name": "anything"},
        {"mlir_name": "anything"},
        {"profiler_name": "../..", "profiler_location": "local"},
    ],
)
def test_hosted_instance_update_refuses_paths_and_unlisted_names(
    hosted_app, active_report
):
    client = hosted_app.test_client()

    response = _put_instance(client, "mine", active_report)

    assert response.status_code == HTTPStatus.FORBIDDEN
    stored = _stored_instance(hosted_app, "mine")
    assert not (stored and stored.profiler_path)


def test_hosted_instance_update_refuses_a_remote_location(hosted_app):
    client = hosted_app.test_client()
    folder = _upload_profiler(
        client, "mine", [("report/db.sqlite", b"sqlite")]
    ).get_json()["path"]

    response = _put_instance(
        client, "mine", {"profiler_name": folder, "profiler_location": "remote"}
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


def test_hosted_instance_update_refuses_another_instance(hosted_app):
    victim_folder = _upload_victim_report(hosted_app)
    attacker = hosted_app.test_client()

    response = _put_instance(
        attacker, "attacker", {"profiler_name": ""}, instance_id="victim-instance"
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert _stored_instance(hosted_app, "victim-instance").active_report[
        "profiler_name"
    ] == (victim_folder)


def test_local_instance_update_still_accepts_an_explicit_path(app, tmp_path):
    """The restriction is hosted-only: local API consumers may pin a path."""
    app.config["SERVER_MODE"] = False
    db_path = tmp_path / "report" / "db.sqlite"
    client = app.test_client()

    response = _put_instance(
        client,
        "mine",
        {
            "profiler_name": "report",
            "profiler_location": "local",
            "profiler_path": str(db_path),
        },
    )

    assert response.status_code == HTTPStatus.OK
    assert _stored_instance(app, "mine").profiler_path == str(db_path)


def test_hosted_instance_update_keeps_the_path_of_a_report_it_leaves_out(hosted_app):
    """A row saved before uploads stored the created folder holds the client's name.

    That name is never checked, so an update that leaves the memory report out must not
    rebuild its path from it: here the stored name is another session's folder.
    """
    victim_folder = _upload_victim_report(hosted_app)
    client = hosted_app.test_client()
    _upload_profiler(client, "mine", [("report/db.sqlite", b"sqlite")])
    with hosted_app.app_context():
        row = InstanceTable.query.filter_by(instance_id="mine").first()
        row.active_report = {**row.active_report, "profiler_name": victim_folder}
        db.session.commit()
    profiler_path_before = _stored_instance(hosted_app, "mine").profiler_path

    response = _put_instance(client, "mine", {"performance_name": ""})

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert _stored_instance(hosted_app, "mine").profiler_path == profiler_path_before
    history = client.get("/api/operation-history", query_string={"instanceId": "mine"})
    assert history.get_json() != _SECRET


# ---- An instance is reachable only from the session that created it ---------


def test_hosted_instance_refuses_another_session_naming_it_in_the_query(hosted_app):
    """Naming another session's instance used to enrol it, and its reports with it."""
    victim_folder = _upload_victim_report(hosted_app)
    attacker = hosted_app.test_client()

    update = _put_instance(attacker, "victim-instance", {"performance_name": ""})
    history = attacker.get(
        "/api/operation-history", query_string={"instanceId": "victim-instance"}
    )
    listing = attacker.get("/api/profiler", query_string={"instanceId": "attacker"})

    assert update.status_code == HTTPStatus.FORBIDDEN
    assert update.get_json()["reason"] == "instance_not_owned"
    assert history.status_code == HTTPStatus.FORBIDDEN
    assert victim_folder not in [folder["path"] for folder in listing.get_json()]
    assert _stored_instance(hosted_app, "victim-instance").active_report[
        "profiler_name"
    ] == (victim_folder)


@pytest.mark.parametrize(
    "upload",
    [
        lambda client, instance_id: _upload_profiler(
            client, instance_id, [("mine/db.sqlite", b"sqlite")]
        ),
        lambda client, instance_id: _upload_performance(client, instance_id, "mine"),
        lambda client, instance_id: client.post(
            "/api/local/upload/npe",
            query_string={"instanceId": instance_id},
            data={"files": [(BytesIO(b"{}"), "trace.json")]},
            content_type="multipart/form-data",
        ),
    ],
    ids=["profiler", "performance", "npe"],
)
def test_hosted_upload_refuses_another_sessions_instance(hosted_app, upload):
    victim_folder = _upload_victim_report(hosted_app)
    attacker = hosted_app.test_client()

    response = upload(attacker, "victim-instance")

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert _stored_instance(hosted_app, "victim-instance").active_report[
        "profiler_name"
    ] == (victim_folder)


def test_hosted_session_keeps_using_its_own_instance(hosted_app):
    client = hosted_app.test_client()
    folder = _upload_profiler(
        client, "mine", [("report/db.sqlite", b"sqlite")]
    ).get_json()["path"]

    response = client.get("/api/instance", query_string={"instanceId": "mine"})

    assert response.status_code == HTTPStatus.OK
    assert response.get_json()["active_report"]["profiler_name"] == folder


def test_hosted_instance_saved_before_owners_goes_to_the_first_session_using_it(
    hosted_app,
):
    with hosted_app.app_context():
        db.session.add(InstanceTable(instance_id="legacy", active_report={}))
        db.session.commit()
    first = hosted_app.test_client()

    claimed = first.get("/api/instance", query_string={"instanceId": "legacy"})
    again = first.get("/api/instance", query_string={"instanceId": "legacy"})
    stranger = hosted_app.test_client().get(
        "/api/instance", query_string={"instanceId": "legacy"}
    )

    assert claimed.status_code == HTTPStatus.OK
    assert again.status_code == HTTPStatus.OK
    assert stranger.status_code == HTTPStatus.FORBIDDEN


def test_local_instances_are_shared_across_clients(app):
    """Locally there is one user, so a second client reaches the same instance."""
    app.config["SERVER_MODE"] = False
    app.test_client().get("/api/instance", query_string={"instanceId": "mine"})

    response = app.test_client().get(
        "/api/instance", query_string={"instanceId": "mine"}
    )

    assert response.status_code == HTTPStatus.OK


def test_hosted_upload_keeps_the_path_of_a_report_it_leaves_out(hosted_app):
    """Uploads rebuilt every other report's path from its stored name, as updates did."""
    victim_folder = _upload_victim_report(hosted_app)
    client = hosted_app.test_client()
    _upload_profiler(client, "mine", [("report/db.sqlite", b"sqlite")])
    with hosted_app.app_context():
        row = InstanceTable.query.filter_by(instance_id="mine").first()
        row.active_report = {**row.active_report, "profiler_name": victim_folder}
        db.session.commit()
    profiler_path_before = _stored_instance(hosted_app, "mine").profiler_path

    response = _upload_performance(client, "mine", "perf_run")

    assert response.get_json()["status"] == ConnectionTestStates.OK.value
    assert _stored_instance(hosted_app, "mine").profiler_path == profiler_path_before
    history = client.get("/api/operation-history", query_string={"instanceId": "mine"})
    assert history.get_json() != _SECRET


# ---- Session entries from before the checks are ignored ---------------------


def test_hosted_listing_ignores_an_enrolled_instance_another_session_owns(hosted_app):
    """Naming an instance used to enrol it in the session; the cookie keeps that entry."""
    victim_folder = _upload_victim_report(hosted_app)
    attacker = hosted_app.test_client()
    attacker.get("/api/instance", query_string={"instanceId": "attacker"})
    with attacker.session_transaction() as flask_session:
        flask_session["instances"] = ["victim-instance", "attacker"]

    listing = attacker.get("/api/profiler", query_string={"instanceId": "attacker"})
    update = _put_instance(
        attacker,
        "attacker",
        {"profiler_name": victim_folder, "profiler_location": "local"},
    )

    assert victim_folder not in [folder["path"] for folder in listing.get_json()]
    assert update.status_code == HTTPStatus.FORBIDDEN


def test_hosted_listing_ignores_a_stored_path_below_a_report_folder(hosted_app):
    """An upload with a nested `db.sqlite` used to store `<ts>_mine/<other>/db.sqlite`."""
    victim_folder = _upload_victim_report(hosted_app)
    attacker = hosted_app.test_client()
    nested = (
        _profiler_root(hosted_app) / "1700000000_mine" / victim_folder / "db.sqlite"
    )
    with attacker.session_transaction() as flask_session:
        flask_session["profiler_paths"] = [str(nested)]

    listing = attacker.get("/api/profiler", query_string={"instanceId": "attacker"})
    update = _put_instance(
        attacker,
        "attacker",
        {"profiler_name": victim_folder, "profiler_location": "local"},
    )

    assert victim_folder not in [folder["path"] for folder in listing.get_json()]
    assert update.status_code == HTTPStatus.FORBIDDEN


# ---- The page hands every request on it one owner token ----------------------


def test_requests_leaving_a_page_together_share_its_owner_token(monkeypatch, tmp_path):
    """A page's first requests leave before any of them returns a cookie.

    Each used to mint its own owner token, so all but the first were refused as
    another session's and the page reloaded. The page response now carries the token.
    """
    monkeypatch.setenv("FLASK_ENV", "production")
    page_app = create_app(settings_override=base_test_settings(str(tmp_path)))
    page_app.config["LOCAL_DATA_DIRECTORY"] = Path(
        page_app.config["LOCAL_DATA_DIRECTORY"]
    )
    (tmp_path / "index.html").write_text("<script>/* SERVER_CONFIG */</script>")
    page_app.static_folder = str(tmp_path)
    page_cookie = (
        page_app.test_client().get(page_app.config["BASE_PATH"]).headers["Set-Cookie"]
    )
    session_cookie = page_cookie.split(";", 1)[0].split("=", 1)[1]

    # Two requests sent before either response: each holds only the page's cookie.
    responses = []
    for path in ("/api/instance", "/api/profiler"):
        request_client = page_app.test_client()
        request_client.set_cookie("session", session_cookie)
        responses.append(
            request_client.get(path, query_string={"instanceId": "new-tab"})
        )

    assert [response.status_code for response in responses] == [
        HTTPStatus.OK,
        HTTPStatus.OK,
    ]


def test_hosted_instance_reports_no_server_paths(hosted_app):
    # The SPA keys off report names, never these paths, and in hosted mode they would
    # hand any visitor the server's directory layout (ITSEC-595).
    client = hosted_app.test_client()
    folder = _upload_profiler(
        client, "mine", [("report/db.sqlite", b"sqlite")]
    ).get_json()["path"]
    # Every kind set, so redacting only some of them cannot pass as their absence.
    # Hosted uploads reach all of them: performance and NPE through their own routes.
    with hosted_app.app_context():
        row = InstanceTable.query.filter_by(instance_id="mine").first()
        row.performance_path = "/srv/hosted/performance-reports/run"
        row.npe_path = "/srv/hosted/npe/trace.json"
        row.mlir_path = "/srv/hosted/mlir/graph.json"
        db.session.commit()

    payload = client.get(
        "/api/instance", query_string={"instanceId": "mine"}
    ).get_json()

    assert payload["active_report"]["profiler_name"] == folder
    for key in ("profiler_path", "performance_path", "npe_path", "mlir_path"):
        assert payload[key] is None, key
    assert str(_profiler_root(hosted_app)) not in json.dumps(payload)
    assert "/srv/hosted" not in json.dumps(payload)


def test_local_instance_still_reports_its_paths(hosted_app):
    # Borrowed for its Path-typed upload directory, then switched back to local.
    hosted_app.config["SERVER_MODE"] = False
    client = hosted_app.test_client()
    _upload_profiler(client, "mine", [("report/db.sqlite", b"sqlite")])

    payload = client.get(
        "/api/instance", query_string={"instanceId": "mine"}
    ).get_json()

    assert payload["profiler_path"].endswith("db.sqlite")


# ---- The session cookie names uploads, never server paths -------------------

# Uploads as v0.115.0 named them, recorded in its cookies by their server paths.
_V0_115_MEMORY_FOLDER = "1700000000_cafebabe_report"
_V0_115_PERFORMANCE_FOLDER = "1700000000_cafebabe_perf_run"
_V0_115_NPE_FILE = "1700000000_cafebabe_trace.json"
# The server path a v0.115.0 cookie recorded each kind's upload by: a memory report's
# `db.sqlite`, or the upload itself.
_V0_115_RECORDED_PATHS = {
    "profiler_paths": lambda upload: str(upload / "db.sqlite"),
    "performance_paths": str,
    "npe_paths": str,
}


def _upload_npe(client, instance_id, file_name="trace.json"):
    return client.post(
        "/api/local/upload/npe",
        query_string={"instanceId": instance_id},
        data={"files": [(BytesIO(b"{}"), file_name)]},
        content_type="multipart/form-data",
    )


def _session_sent(app, response) -> dict:
    """The session the response's cookie carries, decoded."""
    for header in response.headers.getlist("Set-Cookie"):
        name, _, value = header.partition("=")
        if name == app.config["SESSION_COOKIE_NAME"]:
            return app.session_interface.get_signing_serializer(app).loads(
                value.split(";", 1)[0]
            )
    raise AssertionError("The response sets no session cookie.")


def _assert_holds_no_server_path(app, sent_session):
    recorded = json.dumps({key: sent_session.get(key) for key in UPLOAD_SESSION_KEYS})
    # Not even a relative path: every recorded upload is a bare name.
    assert "/" not in recorded, recorded
    serialised = json.dumps(sent_session)
    assert Path(app.config["REPORT_DATA_DIRECTORY"]).name not in serialised, serialised


def _make_v0_115_uploads(app) -> dict:
    """Uploads as v0.115.0 left them, and the session lists its cookie recorded them in."""
    memory = _profiler_root(app) / _V0_115_MEMORY_FOLDER
    memory.mkdir(parents=True)
    (memory / "db.sqlite").write_bytes(b"sqlite")
    performance = (
        _upload_root(app, "PERFORMANCE_DIRECTORY_NAME") / _V0_115_PERFORMANCE_FOLDER
    )
    performance.mkdir(parents=True)
    (performance / "profile_log_device.csv").write_text("csv,bytes\n")
    (performance / "ops_perf_results_2026.csv").write_text("op,perf\n")
    return {
        "profiler_paths": [str(memory / "db.sqlite")],
        "performance_paths": [str(performance)],
        "npe_paths": [str(_upload_root(app, "NPE_DIRECTORY_NAME") / _V0_115_NPE_FILE)],
    }


def _carry_v0_115_cookie(client, recorded_lists):
    with client.session_transaction() as flask_session:
        flask_session.permanent = True
        flask_session.update(recorded_lists)


def test_hosted_session_cookie_names_uploads_without_server_paths(hosted_app):
    """The cookie is signed, not encrypted, and went back out with most responses."""
    client = hosted_app.test_client()

    responses = [
        _upload_profiler(client, "mine", [("report/db.sqlite", b"sqlite")]),
        _upload_performance(client, "mine", "perf_run"),
        _upload_npe(client, "mine"),
        client.get("/api/profiler", query_string={"instanceId": "mine"}),
    ]

    for response in responses:
        assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
        _assert_holds_no_server_path(hosted_app, _session_sent(hosted_app, response))
    sent = _session_sent(hosted_app, responses[-1])
    stored = _stored_instance(hosted_app, "mine")
    assert sent["profiler_paths"] == [Path(stored.profiler_path).parent.name]
    assert sent["performance_paths"] == [Path(stored.performance_path).name]
    assert sent["npe_paths"] == [Path(stored.npe_path).name]


def test_a_hosted_npe_upload_records_only_its_file_name(hosted_app):
    """The multipart filename may carry folders; the file and its record drop them."""
    client = hosted_app.test_client()

    response = _upload_npe(client, "mine", file_name="a/b/trace.json")

    assert response.get_json()["status"] == ConnectionTestStates.OK.value
    npe_root = _upload_root(hosted_app, "NPE_DIRECTORY_NAME")
    saved = Path(_stored_instance(hosted_app, "mine").npe_path)
    assert saved.parent == npe_root
    assert [path.name for path in npe_root.iterdir()] == [saved.name]
    assert saved.name.endswith("_trace.json")
    assert _session_sent(hosted_app, response)["npe_paths"] == [saved.name]


@_OWN_REPORT_KINDS
def test_hosted_sessions_each_list_only_their_own_uploads(hosted_app, upload, kind):
    clients = {"first": hosted_app.test_client(), "second": hosted_app.test_client()}
    folders = {
        instance_id: upload(client, instance_id)
        for instance_id, client in clients.items()
    }
    for instance_id, client in clients.items():
        # Cleared, so the listing has only the session's own record to go on.
        _put_instance(client, instance_id, {f"{kind}_name": ""})

    listed = {
        instance_id: [
            report["path"]
            for report in client.get(
                f"/api/{kind}", query_string={"instanceId": instance_id}
            ).get_json()
        ]
        for instance_id, client in clients.items()
    }

    assert listed == {instance_id: [folder] for instance_id, folder in folders.items()}


@_OWN_REPORT_KINDS
def test_hosted_sessions_each_select_only_their_own_uploads(hosted_app, upload, kind):
    clients = {"first": hosted_app.test_client(), "second": hosted_app.test_client()}
    folders = {
        instance_id: upload(client, instance_id)
        for instance_id, client in clients.items()
    }
    first = clients["first"]
    # Cleared, so selection has only the session's own record to go on.
    _put_instance(first, "first", {f"{kind}_name": ""})
    assert not getattr(_stored_instance(hosted_app, "first"), f"{kind}_path")

    others = _put_instance(
        first, "first", {f"{kind}_name": folders["second"], f"{kind}_location": "local"}
    )
    own = _put_instance(
        first, "first", {f"{kind}_name": folders["first"], f"{kind}_location": "local"}
    )

    assert others.status_code == HTTPStatus.FORBIDDEN
    assert own.status_code == HTTPStatus.OK, own.get_data(as_text=True)


def test_hosted_session_keeps_only_its_latest_uploads(hosted_app):
    hosted_app.config["SESSION_MAX_UPLOADED_REPORTS"] = 2
    client = hosted_app.test_client()

    responses = [
        _upload_profiler(client, "mine", [(f"report{index}/db.sqlite", b"sqlite")])
        for index in range(3)
    ]

    assert _session_sent(hosted_app, responses[-1])["profiler_paths"] == [
        response.get_json()["path"] for response in responses[1:]
    ]


def test_every_upload_kind_is_kept_in_bounds():
    """The upload cap and the event log's cookie trim go by `UPLOAD_SESSION_KEYS`."""
    assert tuple(uploads.session_key for uploads in _UPLOAD_KINDS) == (
        UPLOAD_SESSION_KEYS
    )


@pytest.mark.parametrize("name", ["..", "link"])
def test_hosted_listing_ignores_a_recorded_name_not_resolving_into_its_folder(
    hosted_app, name
):
    """Only the server writes the signed cookie, but a name is vetted all the same."""
    data_directory = hosted_app.config["LOCAL_DATA_DIRECTORY"]
    elsewhere = data_directory / "elsewhere"
    elsewhere.mkdir(parents=True)
    # A memory report wherever each name leads: up a level, or through the link.
    (elsewhere / "db.sqlite").write_bytes(b"sqlite")
    (data_directory / "db.sqlite").write_bytes(b"sqlite")
    root = _profiler_root(hosted_app)
    root.mkdir(parents=True)
    (root / "link").symlink_to(elsewhere, target_is_directory=True)
    client = hosted_app.test_client()
    with client.session_transaction() as flask_session:
        flask_session["profiler_paths"] = [name]

    listing = client.get("/api/profiler", query_string={"instanceId": "mine"})
    update = _put_instance(
        client, "mine", {"profiler_name": name, "profiler_location": "local"}
    )

    assert listing.status_code == HTTPStatus.OK, listing.get_data(as_text=True)
    assert name not in [report["path"] for report in listing.get_json()]
    assert update.status_code == HTTPStatus.FORBIDDEN


def test_hosted_listing_ignores_a_recorded_name_it_cannot_resolve(
    hosted_app, monkeypatch
):
    """A recorded name `resolve` raises on is neither listed nor selectable.

    Before Python 3.13 a symlink loop raises RuntimeError, but a link is refused before
    `resolve` runs, so the error is injected for a plain folder holding a memory report.
    """
    upload = _profiler_root(hosted_app) / "report"
    upload.mkdir(parents=True)
    (upload / "db.sqlite").write_bytes(b"sqlite")
    resolve = Path.resolve

    def _resolve_failing_on_the_upload(path, *args, **kwargs):
        if path == upload:
            raise RuntimeError(f"Symlink loop from {str(path)!r}")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _resolve_failing_on_the_upload)
    client = hosted_app.test_client()
    with client.session_transaction() as flask_session:
        flask_session["profiler_paths"] = ["report"]

    listing = client.get("/api/profiler", query_string={"instanceId": "mine"})
    update = _put_instance(
        client, "mine", {"profiler_name": "report", "profiler_location": "local"}
    )

    assert listing.status_code == HTTPStatus.OK, listing.get_data(as_text=True)
    assert "report" not in [report["path"] for report in listing.get_json()]
    assert update.status_code == HTTPStatus.FORBIDDEN


def test_hosted_listing_ignores_a_recorded_link_to_another_upload(hosted_app):
    """A link inside the upload folder would alias a report another session owns."""
    root = _profiler_root(hosted_app)
    (root / "victim").mkdir(parents=True)
    (root / "victim" / "db.sqlite").write_bytes(b"sqlite")
    (root / "alias").symlink_to(root / "victim", target_is_directory=True)
    client = hosted_app.test_client()
    with client.session_transaction() as flask_session:
        flask_session["profiler_paths"] = ["alias"]

    listing = client.get("/api/profiler", query_string={"instanceId": "mine"})
    update = _put_instance(
        client, "mine", {"profiler_name": "alias", "profiler_location": "local"}
    )

    assert listing.status_code == HTTPStatus.OK, listing.get_data(as_text=True)
    listed = [report["path"] for report in listing.get_json()]
    assert "alias" not in listed
    assert "victim" not in listed
    assert update.status_code == HTTPStatus.FORBIDDEN


def test_a_v0_115_session_cookie_keeps_its_uploads_without_their_paths(hosted_app):
    """v0.115.0 cookies, which record uploads by server path, outlive the deploy."""
    recorded_lists = _make_v0_115_uploads(hosted_app)
    # Outside every upload folder, so it can't be one of this session's uploads.
    recorded_lists["profiler_paths"].append("/srv/elsewhere/report/db.sqlite")
    client = hosted_app.test_client()
    _carry_v0_115_cookie(client, recorded_lists)

    memory = client.get("/api/profiler", query_string={"instanceId": "mine"})
    performance = client.get("/api/performance", query_string={"instanceId": "mine"})

    assert memory.status_code == HTTPStatus.OK, memory.get_data(as_text=True)
    assert performance.status_code == HTTPStatus.OK, performance.get_data(as_text=True)
    assert [report["path"] for report in memory.get_json()] == [_V0_115_MEMORY_FOLDER]
    assert [report["path"] for report in performance.get_json()] == [
        _V0_115_PERFORMANCE_FOLDER
    ]
    sent = _session_sent(hosted_app, memory)
    _assert_holds_no_server_path(hosted_app, sent)
    assert sent["profiler_paths"] == [_V0_115_MEMORY_FOLDER]
    assert sent["performance_paths"] == [_V0_115_PERFORMANCE_FOLDER]
    assert sent["npe_paths"] == [_V0_115_NPE_FILE]


def test_a_v0_115_session_cookie_still_opens_its_uploads(hosted_app):
    """The new instance stores no path, so selection has only the cookie to go on."""
    client = hosted_app.test_client()
    _carry_v0_115_cookie(client, _make_v0_115_uploads(hosted_app))

    memory = _put_instance(
        client,
        "mine",
        {"profiler_name": _V0_115_MEMORY_FOLDER, "profiler_location": "local"},
    )
    performance = _put_instance(
        client,
        "mine",
        {
            "performance_name": _V0_115_PERFORMANCE_FOLDER,
            "performance_location": "local",
        },
    )

    assert memory.status_code == HTTPStatus.OK, memory.get_data(as_text=True)
    assert performance.status_code == HTTPStatus.OK, performance.get_data(as_text=True)


def test_a_v0_115_session_cookie_over_the_cap_keeps_its_latest_uploads(hosted_app):
    """Paths become names before the cap applies, so one naming no upload takes no
    upload's place."""
    hosted_app.config["SESSION_MAX_UPLOADED_REPORTS"] = 2
    folders = [f"1700000000_cafebabe_report{index}" for index in range(3)]
    recorded = [
        str(_profiler_root(hosted_app) / name / "db.sqlite") for name in folders
    ]
    recorded.insert(2, "/srv/elsewhere/report/db.sqlite")
    client = hosted_app.test_client()
    _carry_v0_115_cookie(client, {"profiler_paths": recorded})

    response = client.get("/api/profiler", query_string={"instanceId": "mine"})

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert _session_sent(hosted_app, response)["profiler_paths"] == folders[1:]


@pytest.mark.parametrize(
    "uploads", _UPLOAD_KINDS, ids=lambda uploads: uploads.session_key
)
@pytest.mark.parametrize(
    "recorded, kept",
    [
        pytest.param(lambda root, as_recorded: "x", [], id="not-a-list"),
        pytest.param(lambda root, as_recorded: [None, 7, {}], [], id="not-names"),
        pytest.param(
            lambda root, as_recorded: ["", ".", "..", as_recorded(root / "..")],
            [],
            id="dot-names",
        ),
        pytest.param(
            lambda root, as_recorded: [
                "kept",
                as_recorded(root / "old"),
                as_recorded(Path("/srv/x/run")),
            ],
            ["kept", "old"],
            id="names-and-paths",
        ),
    ],
)
def test_a_hosted_session_list_keeps_only_what_names_an_upload(
    hosted_app, uploads, recorded, kept
):
    """The rewrite runs before every hosted request, so a slip on any one entry would
    fail every page."""
    root = _upload_root(hosted_app, uploads.directory_setting)
    client = hosted_app.test_client()
    with client.session_transaction() as flask_session:
        flask_session[uploads.session_key] = recorded(
            root, _V0_115_RECORDED_PATHS[uploads.session_key]
        )

    response = client.get("/api/profiler", query_string={"instanceId": "mine"})

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert _session_sent(hosted_app, response)[uploads.session_key] == kept


def test_a_local_session_cookie_keeps_its_paths(app):
    """The rewrite is hosted-only: a local install's cookie stays on its own machine."""
    app.config["SERVER_MODE"] = False
    recorded = [str(_profiler_root(app) / "report" / "db.sqlite")]
    client = app.test_client()
    with client.session_transaction() as flask_session:
        flask_session["profiler_paths"] = recorded

    response = client.get("/api/profiler", query_string={"instanceId": "mine"})

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    with client.session_transaction() as flask_session:
        assert flask_session["profiler_paths"] == recorded


def test_the_page_sends_a_v0_115_session_cookie_back_without_its_paths(
    monkeypatch, tmp_path
):
    """Opening the app is the first request most such cookies meet after a deploy.

    A static file is left alone: it reissues the cookie only for a changed session.
    """
    monkeypatch.setenv("FLASK_ENV", "production")
    page_app = create_app(settings_override=base_test_settings(str(tmp_path)))
    (tmp_path / "index.html").write_text("<script>/* SERVER_CONFIG */</script>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "index-Da3np4qB.js").write_text("export {};\n")
    page_app.static_folder = str(tmp_path)
    client = page_app.test_client()
    _carry_v0_115_cookie(client, _make_v0_115_uploads(page_app))

    asset = client.get(f"{page_app.static_url_path}/assets/index-Da3np4qB.js")
    page = client.get(page_app.config["BASE_PATH"])

    assert asset.status_code == page.status_code == HTTPStatus.OK
    assert "Set-Cookie" not in asset.headers
    sent = _session_sent(page_app, page)
    _assert_holds_no_server_path(page_app, sent)
    assert sent["profiler_paths"] == [_V0_115_MEMORY_FOLDER]


def test_a_static_file_sends_no_cookie_for_a_session_of_names(hosted_app, tmp_path):
    hosted_app.static_folder = str(tmp_path)
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "index-Da3np4qB.js").write_text("export {};\n")
    client = hosted_app.test_client()
    _upload_own_profiler(client)

    asset = client.get(f"{hosted_app.static_url_path}/assets/index-Da3np4qB.js")

    assert asset.status_code == HTTPStatus.OK
    assert "Set-Cookie" not in asset.headers


def test_a_request_leaves_a_session_of_names_unchanged(hosted_app):
    """Names need no rewrite, so the session goes back out only as Flask resends it.

    Flask resends a permanent session with every API response
    (`SESSION_REFRESH_EACH_REQUEST`). With that off, a response carries the cookie
    only when its request changed the session.
    """
    hosted_app.config["SESSION_REFRESH_EACH_REQUEST"] = False
    client = hosted_app.test_client()
    _upload_own_profiler(client)
    _upload_own_performance(client)
    _upload_npe(client, "mine")
    # Enrols the instance in the session, which changes it.
    client.get("/api/instance", query_string={"instanceId": "mine"})

    responses = [
        client.get("/api/profiler", query_string={"instanceId": "mine"}),
        client.get("/api/performance", query_string={"instanceId": "mine"}),
    ]

    for response in responses:
        assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
        assert "Set-Cookie" not in response.headers
