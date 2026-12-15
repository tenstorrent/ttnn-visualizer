# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Hosted requests may only name instance IDs of the shape the app itself makes.

Each new ID a hosted request names becomes a stored instance, so an ID the app could
never have made is refused before anything is stored. Local installs take any ID.
"""

import uuid
from http import HTTPStatus
from io import BytesIO

import pytest
from ttnn_visualizer.decorators import INVALID_HOSTED_INSTANCE_ID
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


def test_a_hosted_instance_id_may_be_up_to_64_characters():
    # A literal: the ID length bounds what each hosted request can store.
    assert MAX_HOSTED_INSTANCE_ID_LENGTH == 64


@pytest.mark.parametrize(
    "instance_id",
    [
        # The SPA joins four `Math.random().toString(36).substring(2, 15)`: up to 52
        # base-36 digits.
        "0123456789abcdefghijklmnopqrstuvwxyz0123456789abcdef",
        "z" * 52,
        "k3j",
        create_random_instance_id(),
        str(uuid.uuid4()),
        "pytest_instance-1",
        "A" * 64,
    ],
)
def test_every_id_the_app_makes_is_accepted(instance_id):
    assert is_valid_hosted_instance_id(instance_id)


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
    assert response.get_json() == {"error": INVALID_HOSTED_INSTANCE_ID}
    assert not _stored(app, instance_id)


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
        (False, "tab.1", True),
    ],
    ids=["hosted, made by the app", "hosted, a dot", "hosted, too long", "local"],
)
def test_a_socket_joins_only_with_an_id_the_app_could_make(
    app, server_mode, instance_id, connected
):
    app.config["SERVER_MODE"] = server_mode
    sio = socketio.test_client(
        app,
        query_string=f"instanceId={instance_id}",
        flask_test_client=app.test_client(),
    )
    try:
        assert sio.is_connected("/") is connected
    finally:
        if sio.is_connected("/"):
            sio.disconnect()
