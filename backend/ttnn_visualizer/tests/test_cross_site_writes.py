# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A page on another site must not be able to write through the local app (ITSEC-595).

A multipart POST is a CORS "simple" request: the browser sends it without a preflight,
and ``flask_cors`` only withholds the response headers afterwards. These tests pin the
request-side refusal, and that the app's own origins, and clients that send no origin at
all, still get through.
"""

import re
from http import HTTPStatus
from io import BytesIO
from pathlib import Path

import pytest
from ttnn_visualizer.app import (
    CROSS_SITE_WRITE_REFUSAL,
    OTHER_HOST_REFUSAL,
    STATE_CHANGING_METHODS,
)
from ttnn_visualizer.enums import ConnectionTestStates

# Written out rather than read from the constant under test, so dropping a method from
# the hook fails here rather than shrinking the sweep with it.
EXPECTED_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

FOREIGN_ORIGIN = "https://evil.example"
OWN_ORIGIN = "http://localhost:8000"


def _upload_files(route):
    """Files each upload route accepts, built fresh because a stream is read once."""
    if route.endswith("/profiler"):
        return [
            (BytesIO(b"sqlite-bytes"), "report/db.sqlite"),
            (BytesIO(b"{}"), "report/config.json"),
        ]
    if route.endswith("/performance"):
        return [
            (BytesIO(b"device-log"), "report/profile_log_device.csv"),
            (BytesIO(b"ops"), "report/ops_perf_results_2026.csv"),
        ]
    return [(BytesIO(b"{}"), "trace.json")]


UPLOAD_ROUTES = [
    "/api/local/upload/npe",
    "/api/local/upload/performance",
    "/api/local/upload/profiler",
]


@pytest.fixture
def local_app(app):
    app.config["SERVER_MODE"] = False
    # The shared fixture stores it as a string, which the profiler and NPE handlers
    # join with `/` and would fail on with a 500 that a refusal check cannot tell from
    # success. `test_file_uploads.py` converts it the same way.
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    return app


def _post_upload(client, route, headers=None, **kwargs):
    return client.post(
        route,
        # Named, as the SPA's requests are: an upload naming no instance is refused.
        query_string={"instanceId": "pytest-cross-site"},
        data={"files": _upload_files(route)},
        content_type="multipart/form-data",
        headers=headers or {},
        **kwargs,
    )


def _is_refused(response):
    body = response.get_json(silent=True) or {}
    return (
        response.status_code == HTTPStatus.FORBIDDEN
        and body.get("error") == CROSS_SITE_WRITE_REFUSAL
    )


def _is_refused_for_its_host(response):
    body = response.get_json(silent=True) or {}
    return (
        response.status_code == HTTPStatus.FORBIDDEN
        and body.get("error") == OTHER_HOST_REFUSAL
    )


def _assert_uploaded(response, app):
    """The upload ran to completion, not merely got past the origin check."""
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    # A refused upload is still a 200, with a failed status; success has no common
    # shape (the profiler route answers with the report's `path`), so the files on
    # disk are the proof it ran.
    assert response.get_json().get("status") != ConnectionTestStates.FAILED.value
    assert _written_files(app)


def _written_files(app):
    root = Path(app.config["LOCAL_DATA_DIRECTORY"])
    return sorted(path for path in root.rglob("*") if path.is_file())


@pytest.mark.parametrize("route", UPLOAD_ROUTES)
def test_a_foreign_origin_cannot_upload(local_app, client, route):
    before = _written_files(local_app)

    response = _post_upload(client, route, headers={"Origin": FOREIGN_ORIGIN})

    assert _is_refused(response), response.get_data(as_text=True)
    assert _written_files(local_app) == before


@pytest.mark.parametrize("route", UPLOAD_ROUTES)
def test_a_foreign_referer_cannot_upload_when_origin_is_absent(
    local_app, client, route
):
    response = _post_upload(
        client, route, headers={"Referer": f"{FOREIGN_ORIGIN}/page.html"}
    )

    assert _is_refused(response)


@pytest.mark.parametrize(
    "headers",
    [
        # Sandboxed frames and file:// pages send a literal "null".
        {"Origin": "null"},
        {"Referer": "not a url"},
        {"Referer": "http://["},
        {"Referer": "http://[invalid]/page"},
    ],
    ids=[
        "null-origin",
        "unparseable-referer",
        "unclosed-bracket-referer",
        "invalid-bracket-referer",
    ],
)
def test_an_origin_that_names_no_site_is_refused(local_app, client, headers):
    response = _post_upload(client, "/api/local/upload/performance", headers=headers)

    assert _is_refused(response)


def test_dns_rebinding_cannot_pass_for_same_origin(local_app, client):
    """The attacker's name resolves here, so its Origin and Host agree.

    The ``Host`` check refuses it before the write check is asked; its reads are pinned
    in ``test_local_mode_hosts.py``.
    """
    response = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={"Origin": "http://attacker.example:8000"},
        base_url="http://attacker.example:8000",
    )

    assert _is_refused_for_its_host(response)


def test_a_rebound_page_cannot_write_by_claiming_a_forwarded_host(local_app, client):
    """A same-origin page writes its own headers, ``X-Forwarded-Host`` included."""
    response = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={
            "Origin": "http://attacker.example:8000",
            "X-Forwarded-Host": "localhost:8000",
        },
        base_url="http://attacker.example:8000",
    )

    assert _is_refused_for_its_host(response)


@pytest.mark.parametrize(
    "headers",
    [
        # The CLI, the MCP server and the test client send neither header.
        {},
        # The built app, served by Flask itself.
        {"Origin": OWN_ORIGIN},
    ],
    ids=["no-origin", "own-origin"],
)
@pytest.mark.parametrize("route", UPLOAD_ROUTES)
def test_an_allowed_request_uploads(local_app, client, route, headers):
    response = _post_upload(client, route, headers=headers)

    _assert_uploaded(response, local_app)


def test_the_app_writes_to_itself_with_an_empty_allowlist(local_app, client):
    """``ALLOWED_ORIGINS=""`` trusts no other page; the app must still reach itself.

    The default allowlist lists ``http://localhost:<PORT>``, so without emptying it a
    same-origin request passes through the list and self-derivation goes untested.
    """
    local_app.config["ALLOWED_ORIGINS"] = []

    own = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={"Origin": OWN_ORIGIN},
        base_url=OWN_ORIGIN,
    )
    foreign = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={"Origin": FOREIGN_ORIGIN},
        base_url=OWN_ORIGIN,
    )

    _assert_uploaded(own, local_app)
    assert _is_refused(foreign)


@pytest.mark.parametrize("listed", [True, False])
def test_listing_a_hostname_lets_it_write(local_app, client, listed):
    """The remedy the refusal names, against the input DNS rebinding also produces.

    Origin and Host agree on a name either way, so only the allowlist entry can make
    the difference.
    """
    origin = "http://viz.lan:8000"
    local_app.config["ALLOWED_ORIGINS"] = [origin] if listed else []

    response = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={"Origin": origin},
        base_url=origin,
    )

    if listed:
        _assert_uploaded(response, local_app)
    else:
        assert _is_refused_for_its_host(response)


def test_every_configured_origin_may_write(local_app, client):
    """Covers the Vite dev server, which ``ALLOWED_ORIGINS`` lists outside production."""
    for origin in local_app.config["ALLOWED_ORIGINS"]:
        response = _post_upload(
            client, "/api/local/upload/performance", headers={"Origin": origin}
        )

        assert not _is_refused(response), origin


@pytest.mark.parametrize(
    "base_url",
    [
        # Vite's proxy keeps the browser's Host, so the dev server reached by address
        # rather than as localhost is matched by self-derivation.
        "http://127.0.0.1:5173",
        # Local mode listens on loopback, IPv6 included.
        "http://[::1]:8000",
    ],
)
def test_the_app_reached_by_address_may_write_to_itself(local_app, client, base_url):
    response = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={"Origin": base_url},
        base_url=base_url,
    )

    assert not _is_refused(response)


@pytest.mark.parametrize(
    "origin, base_url",
    [
        # Another server on the same machine is a different origin, and the page on it
        # is exactly what the allowlist exists to keep out.
        ("http://localhost:3000", "http://localhost:8000"),
        ("http://127.0.0.1:3000", "http://127.0.0.1:8000"),
        ("http://[::1]:3000", "http://[::1]:8000"),
        # An address is trusted only as the one the request was actually sent to.
        ("http://192.168.1.20:8000", "http://127.0.0.1:8000"),
        ("http://127.0.0.1:8000", "http://[::1]:8000"),
    ],
)
def test_another_local_origin_cannot_write(local_app, client, origin, base_url):
    response = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={"Origin": origin},
        base_url=base_url,
    )

    assert _is_refused(response), origin


def test_origin_wins_over_an_allowed_referer(local_app, client):
    response = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={"Origin": FOREIGN_ORIGIN, "Referer": f"{OWN_ORIGIN}/performance"},
    )

    assert _is_refused(response)


def test_origin_wins_over_a_foreign_referer(local_app, client):
    response = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={"Origin": OWN_ORIGIN, "Referer": f"{FOREIGN_ORIGIN}/page.html"},
    )

    assert not _is_refused(response)


def test_the_refusal_names_the_setting_that_allows_an_origin(local_app, client):
    response = _post_upload(
        client, "/api/local/upload/performance", headers={"Origin": FOREIGN_ORIGIN}
    )

    assert "ALLOWED_ORIGINS" in response.get_json()["detail"]


def test_an_allowed_referer_may_write_when_origin_is_absent(local_app, client):
    response = _post_upload(
        client,
        "/api/local/upload/performance",
        headers={"Referer": f"{OWN_ORIGIN}/performance"},
    )

    assert not _is_refused(response)


def test_reads_are_not_refused(local_app, client):
    """CORS already keeps a foreign page from reading the response."""
    response = client.get("/api/profiler", headers={"Origin": FOREIGN_ORIGIN})

    assert not _is_refused(response)


def test_a_preflight_is_not_refused(local_app, client):
    response = client.options(
        "/api/local/upload/performance",
        headers={
            "Origin": FOREIGN_ORIGIN,
            "Access-Control-Request-Method": "POST",
        },
    )

    assert not _is_refused(response)


def test_hosted_mode_is_left_to_its_own_gates(app, client):
    """Hosted, the app's own origin is a proxy hostname the check would not recognise."""
    app.config["SERVER_MODE"] = True

    response = _post_upload(
        client, "/api/local/upload/performance", headers={"Origin": FOREIGN_ORIGIN}
    )

    assert not _is_refused(response)


def test_the_hook_covers_every_state_changing_method():
    assert STATE_CHANGING_METHODS == EXPECTED_STATE_CHANGING_METHODS


def _state_changing_routes(app):
    for rule in app.url_map.iter_rules():
        for method in sorted(rule.methods & EXPECTED_STATE_CHANGING_METHODS):
            path = re.sub(r"<(?:[^:>]+:)?[^>]+>", "placeholder", rule.rule)
            yield method, path


def test_every_state_changing_route_refuses_a_foreign_origin(local_app, client):
    """The check is app-wide, so a route added later is covered without opting in."""
    routes = list(_state_changing_routes(local_app))
    assert routes

    for method, path in routes:
        response = client.open(path, method=method, headers={"Origin": FOREIGN_ORIGIN})

        assert _is_refused(response), f"{method} {path}"
