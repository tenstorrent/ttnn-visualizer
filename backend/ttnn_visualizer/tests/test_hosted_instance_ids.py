# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Hosted requests may only name instance IDs of the shape the app itself makes.

Each new ID a hosted request names becomes a stored instance, so an ID the app could
never have made is refused before anything is stored. Local installs take any ID.
"""

import logging
import random
import re
import uuid
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote

import pytest
from socketio import packet
from ttnn_visualizer import sockets
from ttnn_visualizer.decorators import (
    INSTANCE_ID_MALFORMED,
    INVALID_HOSTED_INSTANCE_ID,
    MISSING_INSTANCE_ID,
)
from ttnn_visualizer.extensions import db, socketio
from ttnn_visualizer.instances import create_random_instance_id
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.utils import (
    MAX_HOSTED_INSTANCE_ID_LENGTH,
    is_valid_hosted_instance_id,
)

_MALFORMED_IDS = {
    "one too long": "a" * 65,
    "a dot": "tab.1",
    "a space": "tab 1",
    "a slash": "tab/1",
    "a newline": "tab\n1",
    "a trailing newline": "tab\n",
    "a percent sign": "tab%201",
    "a non-ASCII letter": "tabé",
    "a non-ASCII digit": "tab٣",
}

# Every kind of route that reads an ID: through `with_instance`, including the routes
# `local_only` refuses after it, and through `hosted_instance_owner_required`.
_ROUTES = {
    "a report read": ("GET", "/api/tensors"),
    "the instance": ("GET", "/api/instance"),
    "an instance update": ("PUT", "/api/instance"),
    "a local-only read": ("GET", "/api/npe/summary"),
    "a local-only delete": ("DELETE", "/api/profiler/report"),
    "an upload": ("POST", "/api/local/upload/npe"),
}

_UPLOAD_ROUTES = [
    "/api/local/upload/npe",
    "/api/local/upload/performance",
    "/api/local/upload/profiler",
]

_MALFORMED_ID_REFUSAL = {
    "error": INVALID_HOSTED_INSTANCE_ID,
    "reason": INSTANCE_ID_MALFORMED,
}


def _request(client, route, instance_id):
    method, path = _ROUTES[route]
    kwargs = {}
    if method == "PUT":
        kwargs["json"] = {"active_report": {}}
    if method == "POST":
        kwargs["data"] = {"files": [(BytesIO(b"{}"), "trace.json")]}
        kwargs["content_type"] = "multipart/form-data"
    return client.open(
        path, method=method, query_string={"instanceId": instance_id}, **kwargs
    )


def _stored(app, instance_id) -> bool:
    with app.app_context():
        return (
            db.session.query(InstanceTable).filter_by(instance_id=instance_id).first()
            is not None
        )


def _upload_files(route):
    """Files each upload route accepts, built fresh because a stream is read once."""
    if route.endswith("/profiler"):
        return [(BytesIO(b"sqlite-bytes"), "report/db.sqlite")]
    if route.endswith("/performance"):
        return [
            (BytesIO(b"device-log"), "report/profile_log_device.csv"),
            (BytesIO(b"ops"), "report/ops_perf_results_2026.csv"),
        ]
    return [(BytesIO(b"{}"), "trace.json")]


def _written_files(app):
    root = Path(app.config["LOCAL_DATA_DIRECTORY"])
    return sorted(path for path in root.rglob("*") if path.is_file())


@pytest.fixture
def tab_clients():
    """The module-global map of joined sockets, empty before and after the test."""
    sockets.tab_clients.clear()
    yield sockets.tab_clients
    sockets.tab_clients.clear()


def test_a_hosted_instance_id_may_be_up_to_64_characters():
    # A literal: the ID length bounds what each hosted request can store.
    assert MAX_HOSTED_INSTANCE_ID_LENGTH == 64


@pytest.mark.parametrize(
    "instance_id",
    [
        "f" * 48,
        "0123456789abcdefghijklmnopqrstuvwxyz0123456789abcdef",
        "z" * 52,
        "k3j",
        "pytest_instance-1",
        "A" * 64,
    ],
)
def test_every_id_the_app_makes_is_accepted(instance_id):
    assert is_valid_hosted_instance_id(instance_id)


def test_every_freshly_made_id_is_accepted():
    assert is_valid_hosted_instance_id(create_random_instance_id())
    assert is_valid_hosted_instance_id(str(uuid.uuid4()))


def test_a_server_made_id_is_45_lowercase_letters_and_digits():
    assert re.fullmatch(r"[a-z0-9]{45}", create_random_instance_id())


def test_a_server_made_id_does_not_repeat_when_random_is_reseeded():
    # Reseeding `random` alike repeats what it draws; `secrets` cannot be seeded.
    state = random.getstate()
    try:
        random.seed(0)
        first = create_random_instance_id()
        random.seed(0)
        second = create_random_instance_id()
    finally:
        random.setstate(state)

    assert first != second


@pytest.mark.parametrize("instance_id", ["", *_MALFORMED_IDS.values()])
def test_an_id_the_app_never_makes_is_not(instance_id):
    assert not is_valid_hosted_instance_id(instance_id)


@pytest.mark.parametrize("malformed", sorted(_MALFORMED_IDS))
@pytest.mark.parametrize("route", sorted(_ROUTES))
def test_a_hosted_route_refuses_a_malformed_id_and_stores_nothing(
    app, route, malformed
):
    instance_id = _MALFORMED_IDS[malformed]

    response = _request(app.test_client(), route, instance_id)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.get_data(
        as_text=True
    )
    assert response.get_json() == _MALFORMED_ID_REFUSAL
    assert not _stored(app, instance_id)


@pytest.mark.parametrize(
    "query_string, refusal",
    [
        ({"instanceId": ""}, _MALFORMED_ID_REFUSAL),
        ({}, {"error": MISSING_INSTANCE_ID}),
    ],
    ids=["an empty ID", "no ID"],
)
@pytest.mark.parametrize("route", _UPLOAD_ROUTES)
def test_a_hosted_upload_without_a_usable_id_is_refused_before_it_is_saved(
    app, route, query_string, refusal
):
    before = _written_files(app)

    response = app.test_client().post(
        route,
        query_string=query_string,
        data={"files": _upload_files(route)},
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.get_data(
        as_text=True
    )
    assert response.get_json() == refusal
    assert _written_files(app) == before
    assert not _stored(app, "")


@pytest.mark.parametrize("route", sorted(_ROUTES))
def test_a_hosted_route_takes_an_id_of_the_longest_shape(app, route):
    instance_id = "a" * MAX_HOSTED_INSTANCE_ID_LENGTH

    response = _request(app.test_client(), route, instance_id)

    assert response.status_code != HTTPStatus.BAD_REQUEST, response.get_data(
        as_text=True
    )
    assert _stored(app, instance_id)


@pytest.mark.parametrize("malformed", sorted(_MALFORMED_IDS))
def test_a_local_install_takes_any_id(app, malformed):
    app.config["SERVER_MODE"] = False
    instance_id = _MALFORMED_IDS[malformed]

    response = _request(app.test_client(), "the instance", instance_id)

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert _stored(app, instance_id)


def test_the_message_names_the_shape_an_id_must_have():
    assert INVALID_HOSTED_INSTANCE_ID == (
        "instanceId must be 1 to 64 letters, digits, hyphens or underscores."
    )


@pytest.mark.parametrize(
    "server_mode, instance_id, connected",
    [
        (True, "tab-1", True),
        (True, "tab.1", False),
        (True, "a" * 65, False),
        (True, "tab%0A1", False),
        (False, "tab.1", True),
    ],
    ids=[
        "hosted, made by the app",
        "hosted, a dot",
        "hosted, too long",
        "hosted, a newline",
        "local",
    ],
)
def test_a_socket_joins_only_with_an_id_the_app_could_make(
    app, tab_clients, caplog, server_mode, instance_id, connected
):
    caplog.set_level(logging.DEBUG)
    app.config["SERVER_MODE"] = server_mode
    http = app.test_client()
    # A hosted socket joins only its own session's instance, so this session has one.
    with http.session_transaction() as flask_session:
        flask_session["instance_owner"] = "socket-test-owner"
    sio = socketio.test_client(
        app,
        query_string=f"instanceId={instance_id}",
        flask_test_client=http,
    )
    try:
        assert sio.is_connected("/") is connected
        received = unquote(instance_id)
        assert (received in tab_clients) is connected
        if not connected:
            assert not [r for r in caplog.records if received in r.getMessage()]
    finally:
        if sio.is_connected("/"):
            sio.disconnect()


@pytest.mark.parametrize(
    "server_mode, query_string",
    [(True, "instanceId=tab.1"), (True, ""), (False, "")],
    ids=["hosted, a malformed ID", "hosted, no ID", "local, no ID"],
)
def test_a_refused_socket_is_never_told_it_connected(
    app, monkeypatch, server_mode, query_string
):
    app.config["SERVER_MODE"] = server_mode
    # The test client connects as it is made, so the handshake under test is a second one.
    sio = socketio.test_client(app, flask_test_client=app.test_client())
    replies = []
    send_packet = socketio.server._send_packet

    def _record(eio_sid, pkt):
        replies.append(pkt.packet_type)
        send_packet(eio_sid, pkt)

    monkeypatch.setattr(socketio.server, "_send_packet", _record)
    sio.connect(query_string=query_string)

    assert replies == [packet.CONNECT_ERROR]
