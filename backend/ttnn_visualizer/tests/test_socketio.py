# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
Regression tests for Flask-SocketIO integration.

A full connect must run Flask-SocketIO's request-context + managed-session
setup. Flask 3.1+ made ``RequestContext.session`` read-only; older
Flask-SocketIO expected to assign to ``ctx.session``, which raised
``AttributeError: can't set attribute 'session'`` on every connection.
"""

from http import HTTPStatus

import pytest
from ttnn_visualizer.extensions import db, socketio
from ttnn_visualizer.models import InstanceTable


def test_socketio_connect_runs_handler(app):
    """A Socket.IO connect should complete without error (session + handler).

    The production connect handler in ``sockets`` requires ``instanceId``; without
    it the handler refuses the connection. We pass ``instanceId`` so the
    connection stays up and the handler body runs, while still exercising the
    same connect path that previously broke under Flask 3.1.
    """
    http = app.test_client()
    # The shared app is hosted, where a socket joins only its own session's instance.
    with http.session_transaction() as flask_session:
        flask_session["instance_owner"] = "pytest-socketio-owner"
    sio = socketio.test_client(
        app,
        query_string="instanceId=pytest-socketio",
        flask_test_client=http,
    )
    try:
        assert sio.is_connected(
            "/"
        ), "Socket.IO client should be connected on the default namespace"
    finally:
        if sio.is_connected("/"):
            sio.disconnect()


@pytest.mark.parametrize("server_mode", [True, False], ids=["hosted", "local"])
def test_socketio_connect_without_an_instance_id_is_refused(app, server_mode):
    app.config["SERVER_MODE"] = server_mode
    sio = socketio.test_client(app, flask_test_client=app.test_client())
    try:
        assert sio.is_connected("/") is False
    finally:
        if sio.is_connected("/"):
            sio.disconnect()


def _connects(app, http, instance_id) -> bool:
    sio = socketio.test_client(
        app, query_string=f"instanceId={instance_id}", flask_test_client=http
    )
    try:
        return sio.is_connected("/")
    finally:
        if sio.is_connected("/"):
            sio.disconnect()


def _hosted_session(app):
    """A client whose session has made a request, so it holds an owner token."""
    http = app.test_client()
    with http.session_transaction() as flask_session:
        flask_session["instance_owner"] = f"owner-{id(http)}"
    return http


def test_hosted_socket_joins_the_sessions_own_instance(app):
    app.config["SERVER_MODE"] = True
    http = _hosted_session(app)
    assert (
        http.get("/api/instance", query_string={"instanceId": "mine"}).status_code
        == HTTPStatus.OK
    )

    assert _connects(app, http, "mine") is True


def test_hosted_socket_refuses_another_sessions_instance(app):
    """An instance ID travels in every query string, so holding one proves nothing."""
    app.config["SERVER_MODE"] = True
    victim = _hosted_session(app)
    victim.get("/api/instance", query_string={"instanceId": "theirs"})

    assert _connects(app, _hosted_session(app), "theirs") is False
    assert _connects(app, victim, "theirs") is True


def test_hosted_socket_joined_first_claims_the_instance_for_its_session(app):
    """A room joined before its instance exists must not be left open to its owner's events."""
    app.config["SERVER_MODE"] = True
    early = _hosted_session(app)

    assert _connects(app, early, "fresh") is True

    later = _hosted_session(app).get(
        "/api/instance", query_string={"instanceId": "fresh"}
    )
    assert later.status_code == HTTPStatus.FORBIDDEN
    assert (
        early.get("/api/instance", query_string={"instanceId": "fresh"}).status_code
        == HTTPStatus.OK
    )


def test_hosted_socket_without_an_owner_token_is_refused_and_stores_nothing(app):
    """A handshake cannot set a cookie, so an owner minted there would strand the instance."""
    app.config["SERVER_MODE"] = True

    assert _connects(app, app.test_client(), "unclaimed") is False

    with app.app_context():
        assert (
            db.session.query(InstanceTable).filter_by(instance_id="unclaimed").first()
            is None
        )


def test_local_socket_joins_any_instance(app):
    """Locally there is one user, so every instance is theirs."""
    app.config["SERVER_MODE"] = False
    app.test_client().get("/api/instance", query_string={"instanceId": "shared"})

    assert _connects(app, app.test_client(), "shared") is True


def test_a_hosted_page_load_is_what_lets_its_socket_join(make_page_shell_app):
    """The socket test clients above are handed an owner token; a browser gets its
    one from the page. If the page stopped minting it, every hosted socket would be
    refused with nothing here failing."""
    page_app = make_page_shell_app(SERVER_MODE=True)
    loaded = page_app.test_client()
    assert loaded.get(page_app.config["BASE_PATH"]).status_code == HTTPStatus.OK

    assert _connects(page_app, loaded, "new-tab") is True
    # A client that never loaded the page holds no token, and one that did is not
    # this instance's owner.
    assert _connects(page_app, page_app.test_client(), "new-tab") is False
    other_page = page_app.test_client()
    other_page.get(page_app.config["BASE_PATH"])
    assert _connects(page_app, other_page, "new-tab") is False


def _sid(sio) -> str:
    return socketio.server.manager.sid_from_eio_sid(sio.eio_sid, "/")


@pytest.mark.parametrize("disconnecting", ["first", "second"])
def test_disconnecting_one_of_two_sockets_on_an_instance_keeps_the_other(
    app, disconnecting
):
    """Two tabs on one instance: closing either leaves the other joined and tracked."""
    from ttnn_visualizer import sockets

    app.config["SERVER_MODE"] = True
    http = _hosted_session(app)
    first, second = (
        socketio.test_client(
            app, query_string="instanceId=shared", flask_test_client=http
        )
        for _ in range(2)
    )
    leaving, staying = (first, second) if disconnecting == "first" else (second, first)
    try:
        assert first.is_connected("/") and second.is_connected("/")
        assert sockets.tab_clients["shared"] == {_sid(first), _sid(second)}
        staying_sid = _sid(staying)

        leaving.disconnect()

        assert sockets.tab_clients["shared"] == {staying_sid}
        staying.get_received()
        socketio.emit("probe", {"ok": True}, to="shared")
        assert [event["name"] for event in staying.get_received()] == ["probe"]

        staying.disconnect()
        assert "shared" not in sockets.tab_clients
    finally:
        for sio in (first, second):
            if sio.is_connected("/"):
                sio.disconnect()
        sockets.tab_clients.pop("shared", None)
