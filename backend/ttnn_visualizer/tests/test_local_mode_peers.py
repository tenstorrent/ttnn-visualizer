# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A local-mode app serves this machine only, whichever server started it (#2621).

``main()`` rebinds a wide ``HOST`` to loopback, but ``gunicorn`` run directly and
``flask run`` listen wherever they are told, so the app refuses the peer instead. The
test client calls the app the way ``flask run`` does, with ``REMOTE_ADDR`` as the peer
and no socket in the environ; ``gunicorn.socket`` is added where gunicorn's is meant.
"""

import errno
import logging
import shutil
import socket
import tempfile
from http import HTTPStatus

import flask
import pytest
from ttnn_visualizer.app import OTHER_MACHINE_REFUSAL, _RecentPeers, create_app
from ttnn_visualizer.tests.fixture_settings import base_test_settings

OTHER_MACHINES = ["192.0.2.10", "2001:db8::1", "::ffff:192.0.2.10", ""]
THIS_MACHINE = ["127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"]
SOCKET_HANDSHAKE = {"EIO": "4", "transport": "polling"}


@pytest.fixture
def local_app(app):
    app.config["SERVER_MODE"] = False
    return app


@pytest.fixture
def proxied_local_app():
    """Local mode without websockets, where ``ProxyFix`` rewrites ``remote_addr``."""
    tmpdir = tempfile.mkdtemp()
    try:
        app = create_app(
            settings_override=base_test_settings(
                tmpdir, SERVER_MODE=False, USE_WEBSOCKETS=False
            )
        )

        @app.route("/remote-addr")
        def remote_addr():
            return flask.request.remote_addr or ""

        yield app
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


class _ConnectionSocket:
    """Stands in for the socket gunicorn puts in the environ as ``gunicorn.socket``."""

    def __init__(self, peer):
        self.peer = peer

    def getpeername(self):
        if isinstance(self.peer, OSError):
            raise self.peer
        return self.peer


@pytest.fixture
def loopback_connection():
    """The server end of a real TCP connection from 127.0.0.1."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        with socket.create_connection(listener.getsockname()):
            server_end, _ = listener.accept()
            with server_end:
                yield server_end


def _get_from(client, peer, path, connection=None, **kwargs):
    environ = {"REMOTE_ADDR": peer}
    if connection is not None:
        environ["gunicorn.socket"] = connection
    return client.get(path, environ_base=environ, **kwargs)


def _is_refused(response):
    body = response.get_json(silent=True) or {}
    return (
        response.status_code == HTTPStatus.FORBIDDEN
        and body.get("error") == OTHER_MACHINE_REFUSAL
    )


@pytest.mark.parametrize("peer", OTHER_MACHINES)
def test_local_mode_refuses_another_machine(local_app, client, caplog, peer):
    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.app"):
        response = _get_from(client, peer, "/api/up")

    assert _is_refused(response)
    assert "SERVER_MODE=true" in response.get_json()["detail"]
    assert "SERVER_MODE=true" in caplog.text


def test_a_newline_in_the_path_cannot_forge_a_log_line(local_app, client, caplog):
    forged = "WARNING:ttnn_visualizer.app:forged"
    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.app"):
        response = _get_from(client, "192.0.2.10", f"/api/up%0A{forged}")

    (record,) = [r for r in caplog.records if r.name == "ttnn_visualizer.app"]
    assert _is_refused(response)
    assert "\n" not in record.getMessage()
    assert f"/api/up\\n{forged}" in record.getMessage()


@pytest.mark.parametrize("peer", THIS_MACHINE)
def test_local_mode_serves_this_machine(local_app, client, peer):
    assert _get_from(client, peer, "/api/up").status_code == HTTPStatus.OK


def test_a_peer_warns_once_then_logs_at_debug(local_app, client, caplog):
    # A scan of a wide-bound server would otherwise write a warning per request.
    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for peer in ["192.0.2.10", "192.0.2.10", "192.0.2.11"]:
            assert _is_refused(_get_from(client, peer, "/api/up"))

    refusals = [
        (record.levelno, record.args[2])
        for record in caplog.records
        if OTHER_MACHINE_REFUSAL in record.getMessage()
    ]
    assert refusals == [
        (logging.WARNING, "192.0.2.10"),
        (logging.DEBUG, "192.0.2.10"),
        (logging.WARNING, "192.0.2.11"),
    ]


def test_recent_peers_forgets_the_least_recently_seen():
    peers = _RecentPeers(2)

    seen = [peers.is_new(peer) for peer in ["a", "b", "a", "c", "a", "b"]]

    # "c" pushes out "b", the peer seen least recently, so "b" is new again.
    assert seen == [True, True, False, True, False, True]


def test_server_mode_serves_another_machine(app, client):
    assert app.config["SERVER_MODE"] is True

    assert _get_from(client, "192.0.2.10", "/api/up").status_code == HTTPStatus.OK


def test_local_mode_refuses_the_socket_handshake_to_another_machine(local_app, client):
    # socket.io's middleware answers before Flask, out of a before_request hook's reach.
    refused = _get_from(
        client, "192.0.2.10", "/socket.io/", query_string=SOCKET_HANDSHAKE
    )
    opened = _get_from(
        client, "127.0.0.1", "/socket.io/", query_string=SOCKET_HANDSHAKE
    )

    assert _is_refused(refused)
    assert opened.status_code == HTTPStatus.OK


def test_a_forwarded_header_cannot_pass_another_machine_off_as_this_one(
    proxied_local_app,
):
    client = proxied_local_app.test_client()
    forwarded = _get_from(
        client,
        "127.0.0.1",
        "/remote-addr",
        headers={"X-Forwarded-For": "192.0.2.10"},
    )
    spoofed = _get_from(
        client,
        "192.0.2.10",
        "/remote-addr",
        headers={"X-Forwarded-For": "127.0.0.1"},
    )

    # ProxyFix is in the chain, so the route sees the header rather than the peer.
    assert forwarded.get_data(as_text=True) == "192.0.2.10"
    assert _is_refused(spoofed)


@pytest.mark.parametrize(
    "connection_peer",
    [("192.0.2.10", 40000), ("2001:db8::1", 40000, 0, 0)],
    ids=["ipv4", "ipv6"],
)
def test_a_proxy_header_cannot_pass_another_machine_off_as_this_one(
    local_app, client, caplog, connection_peer
):
    # gunicorn --proxy-protocol sets REMOTE_ADDR from the PROXY line the client sends.
    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.app"):
        response = _get_from(
            client,
            "127.0.0.1",
            "/api/up",
            connection=_ConnectionSocket(connection_peer),
        )

    assert _is_refused(response)
    assert repr(connection_peer[0]) in caplog.text


def test_a_connection_from_this_machine_is_served_whatever_remote_addr_says(
    local_app, client, loopback_connection
):
    # A relay on this machine is the last hop, even when its PROXY line names a client.
    response = _get_from(
        client, "192.0.2.10", "/api/up", connection=loopback_connection
    )

    assert response.status_code == HTTPStatus.OK


@pytest.mark.parametrize(
    "connection_peer",
    [OSError(errno.ENOTCONN, "not connected"), "", b""],
    ids=["unreadable", "unix-socket", "unix-socket-bytes"],
)
def test_a_connection_peer_that_is_not_an_address_is_refused(
    local_app, client, connection_peer
):
    # A dropped connection can't be read, and a unix socket's peer is a path.
    response = _get_from(
        client, "127.0.0.1", "/api/up", connection=_ConnectionSocket(connection_peer)
    )

    assert _is_refused(response)
