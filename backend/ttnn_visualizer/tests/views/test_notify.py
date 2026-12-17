# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""``POST /api/notify`` broadcasts to every connected socket, so it is refused under
``SERVER_MODE`` and holds its body to a small, typed shape on a local install."""

import logging
from http import HTTPStatus

import pytest
from ttnn_visualizer import views
from ttnn_visualizer.decorators import LOCAL_ONLY_REFUSAL

NOTIFY = "/api/notify"


@pytest.fixture
def emitted(monkeypatch):
    """The notices the route broadcast, captured instead of sent."""
    notices = []
    monkeypatch.setattr("ttnn_visualizer.sockets.emit_report_generated", notices.append)
    return notices


@pytest.fixture
def local_client(app, client):
    app.config["SERVER_MODE"] = False
    return client


def test_hosted_refuses_without_broadcasting(app, client, emitted):
    assert app.config["SERVER_MODE"]

    response = client.post(NOTIFY, json={"report_name": "resnet"})

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.get_json() == {"error": LOCAL_ONLY_REFUSAL}
    assert emitted == []


def test_local_broadcasts_the_notice(local_client, emitted):
    response = local_client.post(
        NOTIFY,
        json={
            "report_name": "resnet",
            "exit_status": "pass",
            "profiler_path": "/reports/resnet",
            "performance_path": None,
        },
    )

    assert response.status_code == HTTPStatus.OK
    assert response.get_json()["exit_status"] == "PASS"
    [notice] = emitted
    assert notice.report_name == "resnet"
    assert notice.profiler_path == "/reports/resnet"
    assert notice.performance_path is None


def test_local_refuses_a_body_over_the_limit(local_client, emitted):
    response = local_client.post(
        NOTIFY, json={"report_name": "a" * views.MAX_NOTIFY_REQUEST_BYTES}
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert emitted == []


@pytest.mark.parametrize(
    "body",
    [
        ["resnet"],
        "resnet",
        {},
        {"report_name": ""},
        {"report_name": {"nested": "object"}},
        {"report_name": ["resnet"]},
        {"report_name": "resnet", "exit_status": 1},
        {"report_name": "resnet", "exit_status": "unknown"},
        {"report_name": "resnet", "profiler_path": {"nested": "object"}},
        {"report_name": "resnet", "performance_path": ["a", "b"]},
    ],
)
def test_local_refuses_a_body_of_the_wrong_shape(local_client, emitted, body):
    response = local_client.post(NOTIFY, json=body)

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert emitted == []


def test_local_refuses_a_body_that_is_not_json(local_client, emitted):
    response = local_client.post(NOTIFY, data="report_name=resnet")

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert emitted == []


def test_a_report_name_cannot_forge_a_log_line(local_client, emitted, caplog):
    forged = "resnet\nERROR forged line"

    with caplog.at_level(logging.INFO):
        response = local_client.post(NOTIFY, json={"report_name": forged})

    assert response.status_code == HTTPStatus.OK
    assert caplog.messages
    assert all("\n" not in message for message in caplog.messages)
