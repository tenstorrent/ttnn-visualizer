# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""No page may frame the app, local or hosted (#2120).

Clicks in a framed local app are its own same-origin requests, so the cross-site write
check passes them: a page could steer a reader through deleting a report unseen.
"""

import re
from http import HTTPStatus
from pathlib import Path

import flask
import pytest
from ttnn_visualizer.app import (
    CROSS_SITE_WRITE_REFUSAL,
    FRAME_REFUSAL_OPTIONS,
    FRAME_REFUSAL_POLICY,
)
from ttnn_visualizer.static_assets import IMMUTABLE_CACHE_CONTROL

# Written out rather than read from the constant under test, so weakening either value
# fails here rather than changing the expectation with it.
EXPECTED_FRAME_REFUSAL = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}
POSTURES = pytest.mark.parametrize(
    "server_mode", [False, True], ids=["local", "hosted"]
)
_VITE_CONFIG = Path(__file__).resolve().parents[3] / "vite.config.ts"


def _assert_refuses_framing(response):
    for name, value in EXPECTED_FRAME_REFUSAL.items():
        assert response.headers.getlist(name) == [value], name


@POSTURES
# A client-side route takes catch_all's other rule.
@pytest.mark.parametrize("path", ["/", "/operations/12", "/api/up"])
def test_the_page_shell_and_the_api_refuse_framing(
    make_page_shell_app, server_mode, path
):
    page_app = make_page_shell_app(SERVER_MODE=server_mode)

    response = page_app.test_client().get(path)

    assert response.status_code == HTTPStatus.OK
    _assert_refuses_framing(response)


@POSTURES
@pytest.mark.parametrize(
    "filename, expected_status",
    [
        # Flask's static view serves the shell too, outside catch_all.
        ("index.html", HTTPStatus.OK),
        ("missing.js", HTTPStatus.NOT_FOUND),
    ],
)
def test_static_responses_refuse_framing(
    make_page_shell_app, server_mode, filename, expected_status
):
    page_app = make_page_shell_app(SERVER_MODE=server_mode)

    response = page_app.test_client().get(f"{page_app.static_url_path}/{filename}")

    assert response.status_code == expected_status
    _assert_refuses_framing(response)


@POSTURES
def test_a_hashed_asset_refuses_framing_and_keeps_its_cache_header(
    make_page_shell_app, write_hashed_asset, tmp_path, server_mode
):
    page_app = make_page_shell_app(SERVER_MODE=server_mode)
    asset = write_hashed_asset(tmp_path)

    response = page_app.test_client().get(f"{page_app.static_url_path}/{asset}")

    assert response.status_code == HTTPStatus.OK
    _assert_refuses_framing(response)
    # Both after_request hooks change the same response; neither undoes the other.
    assert response.headers["Cache-Control"] == IMMUTABLE_CACHE_CONTROL


def test_a_refused_cross_site_write_still_refuses_framing(make_page_shell_app):
    page_app = make_page_shell_app(SERVER_MODE=False)

    response = page_app.test_client().post(
        "/api/local/upload/npe", headers={"Origin": "http://localhost:9999"}
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.get_json()["error"] == CROSS_SITE_WRITE_REFUSAL
    _assert_refuses_framing(response)


def test_an_unhandled_error_still_refuses_framing(app, client):
    def _fail():
        raise RuntimeError("unexpected")

    # With debug off, as in the shared app, the catch-all handler answers inside Flask.
    app.add_url_rule("/fails", "fails", _fail)

    response = client.get("/fails")

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    _assert_refuses_framing(response)


@pytest.mark.parametrize(
    "own_policy",
    ["default-src 'self'", "frame-ancestors https://example.com"],
    ids=["other-directives", "looser-frame-ancestors"],
)
def test_a_response_with_its_own_headers_is_still_refused_framing(
    app, client, own_policy
):
    app.add_url_rule(
        "/own-headers",
        "own_headers",
        lambda: flask.Response(
            "ok",
            headers={
                "Content-Security-Policy": own_policy,
                "X-Frame-Options": "SAMEORIGIN",
            },
        ),
    )

    response = client.get("/own-headers")

    # Browsers enforce every policy a response carries, so the route's can't loosen ours.
    assert sorted(response.headers.getlist("Content-Security-Policy")) == sorted(
        [own_policy, EXPECTED_FRAME_REFUSAL["Content-Security-Policy"]]
    )
    assert response.headers.getlist("X-Frame-Options") == [
        EXPECTED_FRAME_REFUSAL["X-Frame-Options"]
    ]


def test_the_vite_dev_server_sends_the_same_headers_as_flask():
    # The dev server serves the page shell itself, so its values mustn't drift from these.
    source = _VITE_CONFIG.read_text(encoding="utf-8")
    server_blocks = source.count("server: {")
    assert server_blocks == 1, f"{server_blocks} server blocks in {_VITE_CONFIG.name}"

    declared = re.search(r"server: \{.*?headers: \{([^}]*)\}", source, re.DOTALL)
    assert declared is not None, f"No server.headers in {_VITE_CONFIG.name}"
    pairs = re.findall(r"'([^']+)': (?:\"([^\"]*)\"|'([^']*)')", declared.group(1))
    vite_headers = {name: double or single for name, double, single in pairs}
    assert vite_headers == EXPECTED_FRAME_REFUSAL
    assert vite_headers == {
        "Content-Security-Policy": FRAME_REFUSAL_POLICY,
        "X-Frame-Options": FRAME_REFUSAL_OPTIONS,
    }
