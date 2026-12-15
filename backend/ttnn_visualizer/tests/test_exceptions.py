# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The shared JSON error body `error_payload` builds and `error_response` sends."""

from http import HTTPStatus

from ttnn_visualizer.exceptions import error_payload, error_response


def test_error_response_sends_every_field_of_the_shared_payload(app):
    arguments = (HTTPStatus.CONFLICT, "m", "d", "rsync", "r")
    expected = {"error": "m", "detail": "d", "syncMethod": "rsync", "reason": "r"}

    with app.app_context():
        response, status = error_response(*arguments)

    assert error_payload(*arguments) == expected
    assert response.get_json() == expected
    assert status == HTTPStatus.CONFLICT
