# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""No page may frame the app, local or hosted (#2120).

Clicks in a framed local app are its own same-origin requests, so the cross-site write
check passes them: a page could steer a reader through deleting a report unseen.
"""

from http import HTTPStatus

import flask
import pytest
from ttnn_visualizer.app import create_app
from ttnn_visualizer.tests.fixture_settings import base_test_settings

# Written out rather than read from the constant under test, so weakening either value
# fails here rather than changing the expectation with it.
EXPECTED_FRAME_REFUSAL = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}
POSTURES = pytest.mark.parametrize(
    "server_mode", [False, True], ids=["local", "hosted"]
)


def _production_app(monkeypatch, tmp_path, server_mode):
    """A production app, the only kind that serves the page shell, with a stand-in one."""
    monkeypatch.setenv("FLASK_ENV", "production")
    page_app = create_app(
        settings_override=base_test_settings(str(tmp_path), SERVER_MODE=server_mode)
    )
    (tmp_path / "index.html").write_text("<script>/* SERVER_CONFIG */</script>")
    page_app.static_folder = str(tmp_path)
    return page_app


def _assert_refuses_framing(response):
    for name, value in EXPECTED_FRAME_REFUSAL.items():
        assert response.headers.getlist(name) == [value], name


@POSTURES
# A client-side route takes catch_all's other rule.
@pytest.mark.parametrize("path", ["/", "/operations/12", "/api/up"])
def test_the_page_shell_and_the_api_refuse_framing(
    monkeypatch, tmp_path, server_mode, path
):
    page_app = _production_app(monkeypatch, tmp_path, server_mode)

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
    monkeypatch, tmp_path, server_mode, filename, expected_status
):
    page_app = _production_app(monkeypatch, tmp_path, server_mode)

    response = page_app.test_client().get(f"{page_app.static_url_path}/{filename}")

    assert response.status_code == expected_status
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
    assert response.headers.getlist("Content-Security-Policy") == [
        own_policy,
        EXPECTED_FRAME_REFUSAL["Content-Security-Policy"],
    ]
    assert response.headers.getlist("X-Frame-Options") == ["DENY"]
