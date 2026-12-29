# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Headers every response carries, whichever route or error handler wrote it.

A report's names and cells come back in API responses, so none may be sniffed as HTML,
and an answer scoped to one session may not be kept by a cache keyed on its URL.
"""

from http import HTTPStatus

import flask
import pytest
from ttnn_visualizer.perf_report_response import REPORT_CACHE_CONTROL
from ttnn_visualizer.static_assets import IMMUTABLE_CACHE_CONTROL

# Written out rather than read from the constants under test, so weakening either value
# fails here rather than changing the expectation with it.
EXPECTED_CONTENT_TYPE_OPTIONS = "nosniff"
EXPECTED_API_CACHE_CONTROL = "no-store"
POSTURES = pytest.mark.parametrize(
    "server_mode", [False, True], ids=["local", "hosted"]
)


def _assert_refuses_sniffing(response):
    assert response.headers.getlist("X-Content-Type-Options") == [
        EXPECTED_CONTENT_TYPE_OPTIONS
    ]


@POSTURES
@pytest.mark.parametrize(
    "path, expected_status",
    [
        ("/", HTTPStatus.OK),
        ("/operations/12", HTTPStatus.OK),
        ("/api/up", HTTPStatus.OK),
        # No instanceId: answered by `abort`, through the error handler.
        ("/api/operations", HTTPStatus.BAD_REQUEST),
    ],
)
def test_no_response_may_be_sniffed(
    make_page_shell_app, server_mode, path, expected_status
):
    page_app = make_page_shell_app(SERVER_MODE=server_mode)

    response = page_app.test_client().get(path)

    assert response.status_code == expected_status
    _assert_refuses_sniffing(response)


@POSTURES
def test_a_hashed_asset_may_not_be_sniffed_and_keeps_its_cache_header(
    make_page_shell_app, write_hashed_asset, tmp_path, server_mode
):
    page_app = make_page_shell_app(SERVER_MODE=server_mode)
    asset = write_hashed_asset(tmp_path)

    response = page_app.test_client().get(f"{page_app.static_url_path}/{asset}")

    assert response.status_code == HTTPStatus.OK
    _assert_refuses_sniffing(response)
    assert response.headers["Cache-Control"] == IMMUTABLE_CACHE_CONTROL


def test_an_unhandled_error_may_not_be_sniffed(app, client):
    def _fail():
        raise RuntimeError("unexpected")

    app.add_url_rule("/fails", "fails", _fail)

    response = client.get("/fails")

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    _assert_refuses_sniffing(response)


@POSTURES
@pytest.mark.parametrize(
    "path, expected_status",
    [
        ("/api/up", HTTPStatus.OK),
        ("/api/instance", HTTPStatus.OK),
        ("/api/operations", HTTPStatus.BAD_REQUEST),
    ],
)
def test_an_api_response_is_not_stored(app, client, server_mode, path, expected_status):
    app.config["SERVER_MODE"] = server_mode
    query = {"instanceId": "abc123"} if expected_status == HTTPStatus.OK else {}

    response = client.get(path, query_string=query)

    assert response.status_code == expected_status
    assert response.headers["Cache-Control"] == EXPECTED_API_CACHE_CONTROL


def test_an_api_route_keeps_the_cache_policy_it_set(app, client):
    """The performance report is revalidated by ETag, which `no-store` would defeat."""
    app.add_url_rule(
        "/api/own-policy",
        # Named as a view of the `api` blueprint, which is what the hook reads.
        "api.own_policy",
        lambda: flask.Response("{}", headers={"Cache-Control": REPORT_CACHE_CONTROL}),
    )

    response = client.get("/api/own-policy")

    assert response.headers["Cache-Control"] == REPORT_CACHE_CONTROL
    _assert_refuses_sniffing(response)


def test_the_page_shell_keeps_its_own_cache_policy(make_page_shell_app):
    page_app = make_page_shell_app(SERVER_MODE=True)

    response = page_app.test_client().get("/")

    assert response.headers["Cache-Control"] != EXPECTED_API_CACHE_CONTROL
    assert "no-store" in response.headers["Cache-Control"]
