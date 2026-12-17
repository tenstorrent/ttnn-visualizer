# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A local-mode app answers only to this machine's own names.

DNS rebinding points a page's own hostname at 127.0.0.1. The page is then same-origin
with the app, so CORS never applies to what it reads and the peer is the user's own
browser. The ``Host`` header still carries the page's name, and the app refuses by it.
The test client sends ``base_url``'s authority as ``Host``, as a browser does.
"""

import logging
from http import HTTPStatus

import pytest
from ttnn_visualizer.app import (
    OTHER_HOST_REFUSAL,
    OTHER_HOST_REMEDY,
    OTHER_MACHINE_REFUSAL,
    REFUSAL_CAP_NOTICE,
    REFUSAL_WARNINGS_PER_WINDOW,
    REFUSED_HOSTS_NOUN,
    create_app,
)
from ttnn_visualizer.exceptions import error_payload
from ttnn_visualizer.ssh_config import load_ssh_config_hosts
from ttnn_visualizer.tests.fixture_settings import base_test_settings
from werkzeug.test import EnvironBuilder, run_wsgi_app
from werkzeug.wrappers import Response

REBOUND_HOSTS = [
    "attacker.example:8000",
    "attacker.example",
    # Names that only look like this machine's.
    "localhost.attacker.example:8000",
    "127.0.0.1.attacker.example:8000",
    "localhost.:8000",
    "notlocalhost:8000",
]
THIS_MACHINE_HOSTS = [
    "localhost",
    "localhost:8000",
    "LOCALHOST:8000",
    "127.0.0.1",
    "127.0.0.1:8000",
    "[::1]",
    "[::1]:8000",
    # An address is not resolved, so rebinding cannot make a browser send one.
    "192.0.2.10:8000",
]
SOCKET_HANDSHAKE = {"EIO": "4", "transport": "polling"}
SSH_CONFIG_HOSTS = "/api/remote/ssh-config-hosts"
API_READ = "/api/system-capabilities"
READS = [API_READ, SSH_CONFIG_HOSTS, "/api/up", "/socket.io/"]


@pytest.fixture
def local_app(app, monkeypatch, tmp_path):
    app.config["SERVER_MODE"] = False
    # Never the developer's own ~/.ssh/config.
    monkeypatch.setattr(
        "ttnn_visualizer.views.load_ssh_config_hosts",
        lambda: load_ssh_config_hosts(tmp_path / "no-ssh-config"),
    )
    return app


@pytest.fixture
def local_page_shell_app(make_page_shell_app, tmp_path):
    """Local mode serving the page shell and one static asset."""
    page_app = make_page_shell_app(SERVER_MODE=False)
    (tmp_path / "app.js").write_text("console.log('app');")
    return page_app


def _get_as(client, host, path, **kwargs):
    query = SOCKET_HANDSHAKE if path.startswith("/socket.io") else None
    return client.get(path, base_url=f"http://{host}", query_string=query, **kwargs)


def _loopback_environ(path):
    """A WSGI environ from this machine, for the cases the test client cannot send."""
    return EnvironBuilder(
        path=path, environ_base={"REMOTE_ADDR": "127.0.0.1"}
    ).get_environ()


def _ask_raw(app, environ):
    """A response to *environ* as given, for a ``Host`` the test client cannot send."""
    body, status, headers = run_wsgi_app(app.wsgi_app, environ)
    return Response(b"".join(body), status=status, headers=headers)


def _is_refused(response):
    body = response.get_json(silent=True) or {}
    return (
        response.status_code == HTTPStatus.FORBIDDEN
        and body.get("error") == OTHER_HOST_REFUSAL
    )


def _host_refusals(caplog):
    """Each refusal the guard logged for a ``Host``, as its level and message."""
    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "ttnn_visualizer.app"
        and OTHER_HOST_REFUSAL in record.getMessage()
    ]


@pytest.mark.parametrize("path", READS)
@pytest.mark.parametrize("host", REBOUND_HOSTS)
def test_local_mode_refuses_a_read_under_another_name(local_app, client, host, path):
    assert _is_refused(_get_as(client, host, path))


@pytest.mark.parametrize("path", ["/", "/operations", "/static/app.js"])
@pytest.mark.parametrize("host", REBOUND_HOSTS)
def test_local_mode_refuses_the_page_shell_and_assets_under_another_name(
    local_page_shell_app, host, path
):
    response = _get_as(local_page_shell_app.test_client(), host, path)

    assert _is_refused(response)
    assert "TTNN_VISUALIZER_CONFIG" not in response.get_data(as_text=True)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_local_mode_refuses_every_method_under_another_name(local_app, client, method):
    # No Origin, so the cross-site write check would have passed it.
    response = client.open(
        "/api/instance", method=method, base_url="http://attacker.example:8000"
    )

    assert _is_refused(response)


def test_the_refusal_body_is_the_shared_error_payload(local_app, client):
    response = _get_as(client, "attacker.example:8000", API_READ)

    assert response.mimetype == "application/json"
    assert response.get_json() == error_payload(
        HTTPStatus.FORBIDDEN, OTHER_HOST_REFUSAL, OTHER_HOST_REMEDY
    )
    assert "ALLOWED_ORIGINS" in response.get_json()["detail"]


@pytest.mark.parametrize("path", READS)
@pytest.mark.parametrize("host", THIS_MACHINE_HOSTS)
def test_local_mode_serves_this_machines_own_names(local_app, client, host, path):
    response = _get_as(client, host, path)

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)


@pytest.mark.parametrize("path", ["/", "/static/app.js"])
@pytest.mark.parametrize("host", THIS_MACHINE_HOSTS)
def test_local_mode_serves_the_page_shell_and_assets_under_its_own_names(
    local_page_shell_app, host, path
):
    response = _get_as(local_page_shell_app.test_client(), host, path)

    assert response.status_code == HTTPStatus.OK


def test_local_mode_serves_a_request_with_no_host(local_app):
    # Every browser sends one, so a request without it is not a rebound page's.
    environ = _loopback_environ(API_READ)
    del environ["HTTP_HOST"]

    assert _ask_raw(local_app, environ).status_code == HTTPStatus.OK


@pytest.mark.parametrize(
    "host",
    ["viz.lan", "viz.lan:8000", "VIZ.LAN:8000", "viz.lan:9999"],
)
def test_local_mode_serves_a_host_listed_in_allowed_origins(local_app, client, host):
    local_app.config["ALLOWED_ORIGINS"] = ["https://other.example", "http://viz.lan"]

    assert _get_as(client, host, API_READ).status_code == HTTPStatus.OK
    assert _get_as(client, host, SSH_CONFIG_HOSTS).status_code == HTTPStatus.OK


@pytest.mark.parametrize(
    "allowed_origins",
    [
        [],
        ["http://localhost:8000"],
        # Another name's entry, a wildcard and an entry with no hostname list nothing.
        ["http://viz.lan.example"],
        ["*"],
        ["viz.lan"],
        ["http://[viz.lan"],
    ],
)
def test_local_mode_refuses_a_host_allowed_origins_does_not_list(
    local_app, client, allowed_origins
):
    local_app.config["ALLOWED_ORIGINS"] = allowed_origins

    assert _is_refused(_get_as(client, "viz.lan:8000", API_READ))


@pytest.mark.parametrize("path", READS)
def test_a_forwarded_host_cannot_stand_in_for_the_host(local_app, client, path):
    """A same-origin page writes its own headers, ``X-Forwarded-Host`` included."""
    response = _get_as(
        client,
        "attacker.example:8000",
        path,
        headers={"X-Forwarded-Host": "localhost:8000", "Forwarded": "host=localhost"},
    )

    assert _is_refused(response)


def test_a_forwarded_host_cannot_stand_in_for_the_host_behind_proxy_fix(tmp_path):
    """Without websockets ``create_app`` installs ``ProxyFix``, inside the guard."""
    app = create_app(
        settings_override=base_test_settings(
            str(tmp_path), SERVER_MODE=False, USE_WEBSOCKETS=False
        )
    )
    response = _get_as(
        app.test_client(),
        "attacker.example:8000",
        API_READ,
        headers={"X-Forwarded-Host": "localhost:8000"},
    )

    assert _is_refused(response)


@pytest.mark.parametrize("path", [API_READ, "/api/up", "/socket.io/"])
@pytest.mark.parametrize("host", REBOUND_HOSTS)
def test_hosted_mode_serves_any_host(client, host, path):
    # Hosted, the app is reached under a proxy's hostname, which it cannot know.
    response = _get_as(client, host, path)

    assert response.status_code == HTTPStatus.OK


def test_hosted_mode_serves_the_page_shell_under_any_host(make_page_shell_app):
    page_app = make_page_shell_app(SERVER_MODE=True)

    response = _get_as(page_app.test_client(), "visualizer.example.com", "/")

    assert response.status_code == HTTPStatus.OK
    assert "TTNN_VISUALIZER_CONFIG" in response.get_data(as_text=True)


def test_a_refused_host_is_logged_once_as_a_warning(local_app, client, caplog):
    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for _ in range(3):
            assert _is_refused(_get_as(client, "attacker.example:8000", API_READ))

    levels = [level for level, _ in _host_refusals(caplog)]
    assert levels == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    _, message = _host_refusals(caplog)[0]
    assert repr("attacker.example:8000") in message
    assert "ALLOWED_ORIGINS" in message


def test_a_newline_in_the_host_cannot_forge_a_log_line(local_app, caplog):
    forged = "WARNING:ttnn_visualizer.app:forged"
    environ = _loopback_environ(API_READ)
    environ["HTTP_HOST"] = f"attacker.example\n{forged}"

    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.app"):
        response = _ask_raw(local_app, environ)

    assert _is_refused(response)
    ((_, message),) = _host_refusals(caplog)
    assert "\n" not in message


@pytest.mark.parametrize(
    "host",
    [
        # What a server builds from two Host headers, which no browser sends.
        "localhost:8000,attacker.example",
        "localhost:8000@attacker.example",
        "[::1].attacker.example",
    ],
)
def test_local_mode_refuses_a_host_no_browser_writes(local_app, host):
    environ = _loopback_environ(API_READ)
    environ["HTTP_HOST"] = host

    assert _is_refused(_ask_raw(local_app, environ))


def test_another_machine_is_refused_as_one_whatever_host_it_names(local_app, client):
    response = client.get(
        API_READ,
        base_url="http://attacker.example:8000",
        environ_base={"REMOTE_ADDR": "192.0.2.10"},
    )

    assert response.get_json()["error"] == OTHER_MACHINE_REFUSAL


def test_local_mode_serves_the_name_it_was_bound_to(local_app, client):
    local_app.config["HOST"] = "bound.lan"

    assert _get_as(client, "bound.lan:8000", API_READ).status_code == HTTPStatus.OK
    assert _is_refused(_get_as(client, "other.lan:8000", API_READ))


def test_a_wildcard_bind_names_no_host(local_app, client):
    # Refused under any HOST today; here so that reading a wildcard bind as "any name"
    # fails a test.
    local_app.config["HOST"] = "0.0.0.0"

    assert _is_refused(_get_as(client, "attacker.example:8000", API_READ))


def test_each_refused_host_is_warned_of_once(local_app, client, caplog):
    # Every one arrives from loopback, so the peer could not tell them apart.
    hosts = ["a.attacker.example", "b.attacker.example", "a.attacker.example"]

    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for host in hosts:
            assert _is_refused(_get_as(client, host, API_READ))

    levels = [level for level, _ in _host_refusals(caplog)]
    assert levels == [logging.WARNING, logging.WARNING, logging.DEBUG]


def test_refused_peers_do_not_use_up_the_warnings_for_refused_hosts(
    local_app, client, caplog
):
    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for index in range(REFUSAL_WARNINGS_PER_WINDOW + 1):
            client.get(API_READ, environ_base={"REMOTE_ADDR": f"192.0.2.{index + 1}"})
        assert _is_refused(_get_as(client, "attacker.example:8000", API_READ))

    assert [level for level, _ in _host_refusals(caplog)] == [logging.WARNING]


def test_a_websocket_upgrade_under_another_name_is_refused(local_app):
    # The transport a rebound page would read an instance's socket traffic over.
    environ = EnvironBuilder(
        path="/socket.io/",
        query_string={"EIO": "4", "transport": "websocket"},
        base_url="http://attacker.example:8000",
        headers={"Upgrade": "websocket", "Connection": "Upgrade"},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    ).get_environ()

    assert _is_refused(_ask_raw(local_app, environ))


def test_the_cap_on_host_warnings_says_what_it_counted(local_app, client, caplog):
    # A page that varies its subdomain makes every refusal a first, all from loopback.
    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.app"):
        for index in range(REFUSAL_WARNINGS_PER_WINDOW + 1):
            _get_as(client, f"h{index}.attacker.example", API_READ)

    (notice,) = [
        record.getMessage()
        for record in caplog.records
        if record.name == "ttnn_visualizer.app" and record.msg == REFUSAL_CAP_NOTICE
    ]
    assert f"new {REFUSED_HOSTS_NOUN}" in notice
    assert "peers" not in notice
