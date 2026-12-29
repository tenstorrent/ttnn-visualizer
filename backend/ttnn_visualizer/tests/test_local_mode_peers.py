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
import functools
import logging
import shutil
import socket
import tempfile
import threading
import time
from contextlib import contextmanager
from http import HTTPStatus

import flask
import pytest
from gunicorn.config import Config as GunicornConfig
from gunicorn.http import RequestParser
from gunicorn.http.wsgi import create as gunicorn_wsgi_environ
from ttnn_visualizer.app import (
    OTHER_MACHINE_REFUSAL,
    OTHER_MACHINE_REMEDY,
    REFUSAL_CAP_NOTICE,
    REFUSAL_WARNING_WINDOW_SECONDS,
    REFUSAL_WARNINGS_PER_WINDOW,
    REFUSALS_HELD_BACK_NOTICE,
    REFUSED_PEER_KEY_CHARS,
    _RecentPeers,
    _RefusalLimiter,
    create_app,
)
from ttnn_visualizer.exceptions import error_payload
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.tests.fixture_settings import base_test_settings
from werkzeug.test import run_wsgi_app

OTHER_MACHINES = ["192.0.2.10", "2001:db8::1", "::ffff:192.0.2.10", ""]
THIS_MACHINE = ["127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"]
SOCKET_HANDSHAKE = {"EIO": "4", "transport": "polling"}


@pytest.fixture
def local_app(app):
    app.config["SERVER_MODE"] = False
    return app


@contextmanager
def _pure_wsgi_local_app(**settings):
    """Local mode without websockets, where ``create_app`` adds its own WSGI wrappers."""
    tmpdir = tempfile.mkdtemp()
    try:
        yield create_app(
            settings_override=base_test_settings(
                tmpdir, SERVER_MODE=False, USE_WEBSOCKETS=False, **settings
            )
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture
def proxied_local_app():
    """Local mode where ``ProxyFix`` rewrites ``remote_addr``."""
    with _pure_wsgi_local_app() as app:

        @app.route("/remote-addr")
        def remote_addr():
            return flask.request.remote_addr or ""

        yield app


@pytest.fixture
def debugger_local_app():
    """Local mode in debug, where ``create_app`` installs Werkzeug's debugger."""
    with _pure_wsgi_local_app(DEBUG=True) as app:
        yield app


class _ConnectionSocket:
    """Stands in for the socket gunicorn puts in the environ as ``gunicorn.socket``."""

    def __init__(self, peer):
        self.peer = peer

    def getpeername(self):
        if isinstance(self.peer, OSError):
            raise self.peer
        return self.peer


@contextmanager
def _loopback_pair():
    """The client and server ends of a real TCP connection from 127.0.0.1."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        with socket.create_connection(listener.getsockname()) as client_end:
            server_end, _ = listener.accept()
            with server_end:
                yield client_end, server_end


@pytest.fixture
def loopback_connection():
    """The server end of a real TCP connection from 127.0.0.1."""
    with _loopback_pair() as (_, server_end):
        yield server_end


@contextmanager
def _gunicorn_request(raw_request, **gunicorn_settings):
    """The environ gunicorn's own parser and ``wsgi.create`` build for *raw_request*.

    Sent over a real loopback connection, whose server end stays open for the app.
    """
    gunicorn_config = GunicornConfig()
    for name, value in gunicorn_settings.items():
        gunicorn_config.set(name, value)
    with _loopback_pair() as (client_end, server_end):
        client_end.sendall(raw_request)
        client_address = server_end.getpeername()
        request = next(RequestParser(gunicorn_config, server_end, client_address))
        _, environ = gunicorn_wsgi_environ(
            request,
            server_end,
            client_address,
            server_end.getsockname(),
            gunicorn_config,
        )
        yield environ, server_end


def _stored_instance(app, instance_id):
    with app.app_context():
        row = InstanceTable.query.filter_by(instance_id=instance_id).one()
        return row.profiler_path, dict(row.active_report)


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


def _app_records(caplog):
    """Each record from the guard's logger, as its level and message."""
    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "ttnn_visualizer.app"
    ]


def _notices(caplog, template):
    """Each of the guard's records logged from the format string *template*."""
    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "ttnn_visualizer.app" and record.msg == template
    ]


def _notice_levels(caplog, template):
    """The level of each of the guard's records logged from *template*."""
    return [level for level, _ in _notices(caplog, template)]


def _refusal_records(caplog):
    """Each refusal the guard logged, as its level and message."""
    return [
        (level, message)
        for level, message in _app_records(caplog)
        if OTHER_MACHINE_REFUSAL in message
    ]


def _refusals(caplog, peers):
    """Each refusal the guard logged, as its level and whichever of *peers* it names."""
    return [
        (level, *[peer for peer in peers if repr(peer) in message])
        for level, message in _refusal_records(caplog)
    ]


def _unreadable_peer():
    """What ``getpeername`` raises once the client has gone."""
    return OSError(errno.ENOTCONN, "not connected")


def _limiter_with_clock(warnings_per_window, window_seconds=60.0, lock=None):
    """A ``_RefusalLimiter`` on a fake clock, and the one-item list that sets it."""
    now = [0.0]
    limiter = _RefusalLimiter(
        peers_remembered=16,
        warnings_per_window=warnings_per_window,
        window_seconds=window_seconds,
        clock=lambda: now[0],
        lock=lock,
    )
    return limiter, now


@pytest.mark.parametrize("peer", OTHER_MACHINES)
def test_local_mode_refuses_another_machine(local_app, client, caplog, peer):
    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.app"):
        response = _get_from(client, peer, "/api/up")

    assert _is_refused(response)
    assert "SERVER_MODE=true" in response.get_json()["detail"]
    ((level, message),) = _refusal_records(caplog)
    assert level == logging.WARNING
    assert repr(peer) in message
    assert "SERVER_MODE=true" in message


def test_the_refusal_body_is_the_shared_error_payload(local_app, client):
    response = _get_from(client, "192.0.2.10", "/api/up")

    assert response.mimetype == "application/json"
    assert response.get_json() == error_payload(
        HTTPStatus.FORBIDDEN, OTHER_MACHINE_REFUSAL, OTHER_MACHINE_REMEDY
    )
    assert response.get_json() == {
        "error": OTHER_MACHINE_REFUSAL,
        "detail": OTHER_MACHINE_REMEDY,
    }


def test_every_refusal_sends_the_same_json_bytes(local_app, client):
    # The body is built once per guard; every refusal, a repeat too, sends all of it.
    bodies = []
    for peer in ["192.0.2.10", "192.0.2.11", "192.0.2.10"]:
        response = _get_from(client, peer, "/api/up")
        assert _is_refused(response)
        assert response.content_type == "application/json"
        bodies.append(response.get_data())

    assert bodies == [bodies[0]] * len(bodies)


def test_a_newline_in_the_path_cannot_forge_a_log_line(local_app, client, caplog):
    forged = "WARNING:ttnn_visualizer.app:forged"
    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.app"):
        response = _get_from(client, "192.0.2.10", f"/api/up%0A{forged}")

    ((_, message),) = _app_records(caplog)
    assert _is_refused(response)
    assert "\n" not in message
    assert f"/api/up\\n{forged}" in message


@pytest.mark.parametrize("peer", THIS_MACHINE)
def test_local_mode_serves_this_machine(local_app, client, caplog, peer):
    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        response = _get_from(client, peer, "/api/up")

    assert response.status_code == HTTPStatus.OK
    assert OTHER_MACHINE_REFUSAL not in caplog.text


def test_local_mode_refuses_another_machine_a_report_path(local_app, client):
    # ITSEC-595: PUT /api/instance opens whatever path it is given, as this user.
    query = {"instanceId": "victim"}
    update = {"active_report": {"profiler_name": "etc", "profiler_path": "/etc"}}
    opened = _get_from(client, "127.0.0.1", "/api/instance", query_string=query)
    assert opened.status_code == HTTPStatus.OK
    before = _stored_instance(local_app, "victim")

    def put_from(peer):
        return client.put(
            "/api/instance",
            query_string=query,
            json=update,
            environ_base={"REMOTE_ADDR": peer},
        )

    assert _is_refused(put_from("192.0.2.10"))
    assert _stored_instance(local_app, "victim") == before
    # The same request from this machine is applied, so the refusal is what kept it out.
    assert put_from("127.0.0.1").status_code == HTTPStatus.OK
    assert _stored_instance(local_app, "victim") != before


def test_local_mode_keeps_its_own_debugger_inside_the_guard(debugger_local_app):
    client = debugger_local_app.test_client()
    debugger_resource = {"__debugger__": "yes", "cmd": "resource", "f": "style.css"}

    refused = _get_from(client, "192.0.2.10", "/", query_string=debugger_resource)
    served = _get_from(client, "127.0.0.1", "/", query_string=debugger_resource)

    assert _is_refused(refused)
    assert served.status_code == HTTPStatus.OK
    assert served.mimetype == "text/css"


def test_a_peer_warns_once_then_logs_at_debug(local_app, client, caplog):
    # A scan of a wide-bound server would otherwise write a warning per request.
    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for peer in ["192.0.2.10", "192.0.2.10", "192.0.2.11"]:
            assert _is_refused(_get_from(client, peer, "/api/up"))

    assert _refusals(caplog, ["192.0.2.10", "192.0.2.11"]) == [
        (logging.WARNING, "192.0.2.10"),
        (logging.DEBUG, "192.0.2.10"),
        (logging.WARNING, "192.0.2.11"),
    ]


def test_a_flood_of_new_peers_warns_up_to_the_cap_then_says_so(
    local_app, client, caplog
):
    # Each address in an IPv6 /64 is a new peer; the requests take well under a window.
    cap = REFUSAL_WARNINGS_PER_WINDOW
    peers = [f"2001:db8::{n:x}" for n in range(1, cap + 3)]
    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for peer in peers:
            assert _is_refused(_get_from(client, peer, "/api/up"))

    assert _refusals(caplog, peers) == [
        (logging.WARNING, peer) for peer in peers[:cap]
    ] + [(logging.DEBUG, peer) for peer in peers[cap:]]
    assert _notice_levels(caplog, REFUSAL_CAP_NOTICE) == [logging.WARNING]


def test_the_log_helpers_count_only_the_guards_logger(caplog):
    other = logging.getLogger("other")
    with caplog.at_level(logging.DEBUG):
        other.warning(REFUSAL_CAP_NOTICE, 20, "peers", 60)
        other.warning("Refused 'GET' '/' from '192.0.2.10': %s", OTHER_MACHINE_REFUSAL)

    assert [record.name for record in caplog.records] == ["other", "other"]
    assert _notices(caplog, REFUSAL_CAP_NOTICE) == []
    assert _refusals(caplog, ["192.0.2.10"]) == []


def test_the_warning_cap_resets_each_window():
    limiter, now = _limiter_with_clock(warnings_per_window=2)

    first_window = [limiter.note_refusal(peer) for peer in ["a", "b", "c"]]
    now[0] = 59.9
    first_window.append(limiter.note_refusal("d"))
    now[0] = 60.0
    # A peer's repeat refusal doesn't count against the cap.
    second_window = [limiter.note_refusal(peer) for peer in ["e", "e", "f", "g"]]

    warning, debug = logging.WARNING, logging.DEBUG
    assert first_window == [warning, warning, debug, debug]
    assert second_window == [warning, debug, warning, debug]


def test_the_cap_warns_of_exactly_its_count_before_saying_so(caplog):
    limiter, _ = _limiter_with_clock(warnings_per_window=2)

    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        within_cap = [limiter.note_refusal(peer) for peer in ["a", "b"]]
        notices_within_cap = _notices(caplog, REFUSAL_CAP_NOTICE)
        past_cap = limiter.note_refusal("c")

    assert within_cap == [logging.WARNING, logging.WARNING]
    assert notices_within_cap == []
    assert past_cap == logging.DEBUG
    assert _notice_levels(caplog, REFUSAL_CAP_NOTICE) == [logging.WARNING]


class _LockThatYieldsOnRelease:
    """A lock that lets other threads run as it is released, as a preemption would."""

    def __init__(self):
        self._lock = threading.Lock()
        self.acquired = 0

    def __enter__(self):
        self._lock.acquire()
        self.acquired += 1

    def __exit__(self, *exc_info):
        self._lock.release()
        time.sleep(0.001)


def test_concurrent_first_refusals_pass_the_cap_once(caplog):
    # gthread workers refuse on several threads. Yielding on release lets another
    # thread count in between, so a count read after the lock would be wrong.
    thread_count = 32
    lock = _LockThatYieldsOnRelease()
    limiter, _ = _limiter_with_clock(warnings_per_window=1, lock=lock)
    barrier = threading.Barrier(thread_count)
    results = []

    def refuse(peer):
        barrier.wait(timeout=10)
        results.append(limiter.note_refusal(peer))

    threads = [
        threading.Thread(target=refuse, args=(f"peer-{n}",))
        for n in range(thread_count)
    ]
    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

    assert sorted(results) == [logging.DEBUG] * (thread_count - 1) + [logging.WARNING]
    assert _notice_levels(caplog, REFUSAL_CAP_NOTICE) == [logging.WARNING]
    assert lock.acquired == thread_count


def test_passing_the_cap_warns_once_per_window_and_counts_the_held_back_between(
    caplog,
):
    limiter, now = _limiter_with_clock(warnings_per_window=1)

    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for peer in ["a", "b", "c"]:
            limiter.note_refusal(peer)
        now[0] = 60.0
        for peer in ["d", "e", "f"]:
            limiter.note_refusal(peer)

    cap_notice = (
        "Refused 1 new peers within 60 s; further refusals log at debug level "
        "until that window ends"
    )
    # "d" opens the second window, so the held-back count comes before its cap notice.
    assert [
        (level, message)
        for level, message in _app_records(caplog)
        if level >= logging.WARNING
    ] == [
        (logging.WARNING, cap_notice),
        (
            logging.WARNING,
            "Refused 2 more new peers in a 60 s window that ended 0.0 s ago; those "
            "refusals logged at debug level",
        ),
        (logging.WARNING, cap_notice),
    ]


def test_the_next_window_counts_the_refusals_the_cap_held_back(caplog):
    limiter, now = _limiter_with_clock(warnings_per_window=1)

    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for peer in ["a", "b", "c"]:
            limiter.note_refusal(peer)
        now[0] = 60.0
        # Only a new peer rolls the window over, and the second window holds none back.
        limiter.note_refusal("b")
        now[0] = 75.0
        limiter.note_refusal("d")
        now[0] = 140.0
        limiter.note_refusal("e")

    assert _notices(caplog, REFUSALS_HELD_BACK_NOTICE) == [
        (
            logging.WARNING,
            "Refused 2 more new peers in a 60 s window that ended 15.0 s ago; those "
            "refusals logged at debug level",
        )
    ]


def test_the_guard_warns_of_the_held_back_before_the_next_windows_first_refusal(
    monkeypatch, caplog
):
    # create_app builds the guard's limiter itself, so the fake clock goes in before it.
    now = [0.0]
    monkeypatch.setattr(
        "ttnn_visualizer.app._RefusalLimiter",
        functools.partial(_RefusalLimiter, clock=lambda: now[0]),
    )
    flood = [f"2001:db8::{n:x}" for n in range(1, REFUSAL_WARNINGS_PER_WINDOW + 3)]
    next_peer = "192.0.2.10"

    with _pure_wsgi_local_app() as app:
        client = app.test_client()
        with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
            for peer in flood:
                assert _is_refused(_get_from(client, peer, "/api/up"))
            now[0] = REFUSAL_WARNING_WINDOW_SECONDS
            caplog.clear()
            assert _is_refused(_get_from(client, next_peer, "/api/up"))

    logged = _app_records(caplog)
    assert [level for level, _ in logged] == [logging.WARNING, logging.WARNING]
    held_back, refusal = [message for _, message in logged]
    assert held_back == REFUSALS_HELD_BACK_NOTICE % (
        2,
        "peers",
        REFUSAL_WARNING_WINDOW_SECONDS,
        0.0,
    )
    assert refusal.startswith(f"Refused 'GET' '/api/up' from {next_peer!r}:")


@pytest.mark.parametrize(
    "window_seconds, next_window_at, template, expected",
    [
        (
            0.5,
            0.5,
            REFUSAL_CAP_NOTICE,
            "Refused 1 new peers within 0.5 s; further refusals log at debug level "
            "until that window ends",
        ),
        (
            0.5,
            0.5,
            REFUSALS_HELD_BACK_NOTICE,
            "Refused 1 more new peers in a 0.5 s window that ended 0.0 s ago; those "
            "refusals logged at debug level",
        ),
        (
            60.0,
            60.3,
            REFUSALS_HELD_BACK_NOTICE,
            "Refused 1 more new peers in a 60 s window that ended 0.3 s ago; those "
            "refusals logged at debug level",
        ),
    ],
    ids=["fractional-window-cap", "fractional-window-held-back", "gap-to-a-tenth"],
)
def test_the_window_notices_log_their_times_as_given(
    caplog, window_seconds, next_window_at, template, expected
):
    limiter, now = _limiter_with_clock(
        warnings_per_window=1, window_seconds=window_seconds
    )

    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for peer in ["a", "b"]:
            limiter.note_refusal(peer)
        now[0] = next_window_at
        limiter.note_refusal("c")

    assert _notices(caplog, template) == [(logging.WARNING, expected)]


def test_a_peer_first_refused_past_the_cap_is_not_warned_of_later():
    limiter, now = _limiter_with_clock(warnings_per_window=1)

    first_window = [limiter.note_refusal(peer) for peer in ["a", "b"]]
    now[0] = 60.0
    # "b" was remembered when the cap held its warning back, so it stays a repeat.
    assert first_window == [logging.WARNING, logging.DEBUG]
    assert limiter.note_refusal("b") == logging.DEBUG


def test_recent_peers_forgets_the_least_recently_seen():
    peers = _RecentPeers(2)

    seen = [peers.is_new(peer) for peer in ["a", "b", "a", "c", "a", "b"]]

    # "c" pushes out "b", the peer seen least recently, so "b" is new again.
    assert seen == [True, True, False, True, False, True]


def test_recent_peers_know_a_peer_by_a_bounded_prefix():
    # A server that sets REMOTE_ADDR from a header can report a peer of any length, but
    # the widest address, scoped to a 15-character interface name, is kept whole.
    peers = _RecentPeers(4)
    widest_address = "ffff:ffff:ffff:ffff:ffff:ffff:255.255.255.255%" + "i" * 15
    padding = "x" * REFUSED_PEER_KEY_CHARS

    assert peers.is_new(widest_address) is True
    assert peers.is_new(widest_address[:-1] + "j") is True
    assert peers.is_new(padding + "a") is True
    assert peers.is_new(padding + "b") is False


def test_server_mode_serves_another_machine(app, client):
    assert app.config["SERVER_MODE"] is True

    assert _get_from(client, "192.0.2.10", "/api/up").status_code == HTTPStatus.OK


def test_server_mode_as_the_string_false_keeps_the_guard_on(app, client):
    # Overrides skip the settings parse, so the flag can arrive as a string.
    app.config["SERVER_MODE"] = "false"

    assert _is_refused(_get_from(client, "192.0.2.10", "/api/up"))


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
    # The log names the connection's peer, not the loopback address REMOTE_ADDR claims.
    assert _refusals(caplog, [connection_peer[0], "127.0.0.1"]) == [
        (logging.WARNING, connection_peer[0])
    ]


@pytest.mark.parametrize(
    "connection_peer",
    [("::1", 40000, 0, 0), ("::ffff:127.0.0.1", 40000, 0, 0)],
    ids=["ipv6", "ipv4-mapped"],
)
def test_an_ipv6_connection_from_this_machine_is_served(
    local_app, client, connection_peer
):
    # An AF_INET6 socket's peer is a 4-tuple; a dual-stack one maps an IPv4 client.
    response = _get_from(
        client, "192.0.2.10", "/api/up", connection=_ConnectionSocket(connection_peer)
    )

    assert response.status_code == HTTPStatus.OK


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
    [_unreadable_peer(), "", b""],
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


@pytest.mark.parametrize(
    "second_peer",
    [b"", _unreadable_peer()],
    ids=["unix-socket-bytes", "unreadable"],
)
def test_peers_that_are_not_addresses_share_one_warning(
    local_app, client, caplog, second_peer
):
    # Each reaches the limiter as None, so after one warning the rest log at debug level.
    with caplog.at_level(logging.DEBUG, logger="ttnn_visualizer.app"):
        for connection_peer in ["", second_peer]:
            connection = _ConnectionSocket(connection_peer)
            response = _get_from(client, "127.0.0.1", "/api/up", connection=connection)
            assert _is_refused(response)

    assert _refusals(caplog, [None]) == [
        (logging.WARNING, None),
        (logging.DEBUG, None),
    ]


@pytest.mark.parametrize(
    "peer, status",
    [("192.0.2.10", HTTPStatus.FORBIDDEN), ("127.0.0.1", HTTPStatus.OK)],
    ids=["another-machine", "this-machine"],
)
def test_the_gevent_pywsgi_worker_is_judged_by_remote_addr(
    local_app, client, peer, status
):
    # As gunicorn's PyWSGIHandler.get_environ builds it: no gunicorn.socket key.
    gevent_pywsgi_environ = {
        "gunicorn.sock": object(),
        "RAW_URI": "/api/up",
        "REMOTE_ADDR": peer,
        "REMOTE_PORT": "40000",
    }

    response = client.get("/api/up", environ_base=gevent_pywsgi_environ)

    assert response.status_code == status


def test_gunicorn_hands_the_app_the_connection_socket(local_app):
    # The guard relies on this; an upgrade that drops gunicorn.socket must fail here
    # rather than leave the guard on a REMOTE_ADDR that a PROXY line sets.
    proxy_line = b"PROXY TCP4 192.0.2.10 127.0.0.1 40000 8000\r\n"
    raw_request = proxy_line + b"GET /api/up HTTP/1.1\r\nHost: localhost\r\n\r\n"

    with _gunicorn_request(raw_request, proxy_protocol=True) as (environ, server_end):
        assert environ["gunicorn.socket"] is server_end
        assert environ["REMOTE_ADDR"] == "192.0.2.10"
        _, status, _ = run_wsgi_app(local_app, environ, buffered=True)

    # Judged by the socket's loopback peer, not the client the PROXY line names.
    assert status.startswith("200")
