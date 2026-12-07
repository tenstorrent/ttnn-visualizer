# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

from http import HTTPStatus
from unittest.mock import patch

import pytest
from ttnn_visualizer.exceptions import (
    AuthenticationException,
    ConnectionDroppedError,
    HostKeyVerificationException,
    NoValidConnectionsError,
    RemoteCommandFailedError,
    SSHException,
    UnreachableHostException,
)
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.ssh_client import SSH_AUTH_FAILURE_MESSAGE
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2_1

HOST = "worker-01.internal"
STORED_CONNECTION = {
    "name": "lab",
    "username": "tt",
    "host": HOST,
    "port": 22,
    "profilerPath": "/remote/reports",
}


def _store_remote_connection(app, instance_id):
    """Attach a saved SSH connection to an existing instance.

    Only ``@local_only`` endpoints write this column, so a hosted deployment should never
    produce one — but a database carried over from a local install would, and nothing
    revalidates it at read time.
    """
    with app.app_context():
        instance = InstanceTable.query.filter_by(instance_id=instance_id).first()
        instance.remote_connection = STORED_CONNECTION
        db.session.commit()


def test_stack_source_availability_requires_instance(client):
    response = client.get(
        "/api/remote/stack-trace/test", query_string={"filePath": "/some/path"}
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_stack_source_availability_rejects_missing_file_path(client, make_report):
    instance_id = make_report()
    response = client.get(
        "/api/remote/stack-trace/test",
        query_string={"instanceId": instance_id},
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_stack_source_availability_server_mode_without_remote_reports_unavailable(
    client, make_report
):
    instance_id = make_report()
    response = client.get(
        "/api/remote/stack-trace/test",
        query_string={"instanceId": instance_id, "filePath": "/any/path"},
    )
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {"available": False, "source": None}
    assert response.headers.get("Cache-Control") == "no-store"


def test_stack_source_content_forbidden_in_server_mode_without_remote(
    client, make_report
):
    instance_id = make_report()
    response = client.get(
        "/api/remote/stack-trace/read",
        query_string={"instanceId": instance_id, "filePath": "/any/path"},
    )
    assert response.status_code == HTTPStatus.FORBIDDEN


# These two are the fail-open case: neither endpoint is @local_only, and both used to
# reach the SSH branch on a stored connection before consulting SERVER_MODE. That let an
# unauthenticated request to the hosted deployment make the server open an outbound SSH
# connection to an internal host and hand back whatever it read.
def test_stack_source_availability_does_not_ssh_in_server_mode(
    app, client, make_report
):
    instance_id = make_report()
    _store_remote_connection(app, instance_id)

    with patch("ttnn_visualizer.views.SSHClient") as ssh_client:
        response = client.get(
            "/api/remote/stack-trace/test",
            query_string={"instanceId": instance_id, "filePath": "/any/path"},
        )

    ssh_client.assert_not_called()
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {"available": False, "source": None}


def test_stack_source_read_does_not_ssh_in_server_mode(app, client, make_report):
    instance_id = make_report()
    _store_remote_connection(app, instance_id)

    with patch("ttnn_visualizer.views.SSHClient") as ssh_client:
        response = client.get(
            "/api/remote/stack-trace/read",
            query_string={"instanceId": instance_id, "filePath": "/any/path"},
        )

    ssh_client.assert_not_called()
    assert response.status_code == HTTPStatus.FORBIDDEN


def test_stack_source_read_still_uses_a_stored_connection_locally(
    app, client, make_report
):
    # The gate is SERVER_MODE, not the stored connection: a local install must still read
    # the file over SSH, or gating the hosted case would have removed the feature.
    instance_id = make_report()
    _store_remote_connection(app, instance_id)
    app.config["SERVER_MODE"] = False

    with (
        patch("ttnn_visualizer.views.SSHClient"),
        patch(
            "ttnn_visualizer.views.read_stack_source_remote",
            return_value=("print('remote')\n", "/remote/resolved.py", False),
        ) as read_remote,
    ):
        response = client.get(
            "/api/remote/stack-trace/read",
            query_string={"instanceId": instance_id, "filePath": "/any/path"},
        )

    read_remote.assert_called_once()
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {
        "content": "print('remote')\n",
        "resolved_path": "/remote/resolved.py",
    }


def test_stack_source_read_from_report_db_wins_over_a_stored_connection(
    app, client, make_report
):
    # The report DB is consulted before either branch, so an uploaded report still serves
    # its own bundled sources under SERVER_MODE — the gate above must not shadow that.
    instance_id = make_report(
        schema_sql=SCHEMA_V2_1,
        inserts_sql="""
        INSERT INTO source_files VALUES (1, '/proj/model.py', 'print(1)\n');
        """,
    )
    _store_remote_connection(app, instance_id)

    with patch("ttnn_visualizer.views.SSHClient") as ssh_client:
        response = client.get(
            "/api/remote/stack-trace/read",
            query_string={"instanceId": instance_id, "filePath": "/proj/model.py"},
        )

    ssh_client.assert_not_called()
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {
        "content": "print(1)\n",
        "resolved_path": "/proj/model.py",
    }


def test_stack_source_content_local_read_sets_no_store(app, client, make_report):
    instance_id = make_report()
    app.config["SERVER_MODE"] = False
    # read_stack_source_local still returns (content, resolved, remapped); remap is
    # reported on /stack-trace/test's JSON `source` field, not on /read's JSON body.
    with patch(
        "ttnn_visualizer.views.read_stack_source_local",
        return_value=("print('hi')\n", "/abs/resolved.py", False),
    ):
        response = client.get(
            "/api/remote/stack-trace/read",
            query_string={"instanceId": instance_id, "filePath": "/any/path"},
        )
    assert response.status_code == HTTPStatus.OK
    assert response.headers.get("Cache-Control") == "no-store"
    assert response.get_json() == {
        "content": "print('hi')\n",
        "resolved_path": "/abs/resolved.py",
    }


def test_stack_source_content_requires_instance(client):
    response = client.get(
        "/api/remote/stack-trace/read", query_string={"filePath": "/some/path"}
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST


def test_stack_source_content_rejects_missing_file_path(client, make_report):
    instance_id = make_report()
    response = client.get(
        "/api/remote/stack-trace/read",
        query_string={"instanceId": instance_id},
    )
    assert response.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.parametrize(
    "extra_query",
    [
        pytest.param({"filePath": "/proj/model.py"}, id="path-only"),
        pytest.param({"sourceFileId": 1}, id="source-file-id-only"),
        pytest.param({"sourceFileId": 1, "filePath": "/proj/model.py"}, id="both"),
    ],
)
def test_stack_source_availability_from_report_db_in_server_mode(
    client, make_report, extra_query
):
    instance_id = make_report(
        schema_sql=SCHEMA_V2_1,
        inserts_sql="""
        INSERT INTO source_files VALUES (1, '/proj/model.py', 'print(1)');
        """,
    )
    response = client.get(
        "/api/remote/stack-trace/test",
        query_string={"instanceId": instance_id, **extra_query},
    )
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {"available": True, "source": "database"}


def test_stack_source_read_from_report_db_by_path_only_in_server_mode(
    client, make_report
):
    instance_id = make_report(
        schema_sql=SCHEMA_V2_1,
        inserts_sql="""
        INSERT INTO source_files VALUES (3, '/proj/other.py', 'print(2)\n');
        """,
    )
    response = client.get(
        "/api/remote/stack-trace/read",
        query_string={"instanceId": instance_id, "filePath": "/proj/other.py"},
    )
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {
        "content": "print(2)\n",
        "resolved_path": "/proj/other.py",
    }


def test_stack_source_read_from_report_db_in_server_mode(client, make_report):
    instance_id = make_report(
        schema_sql=SCHEMA_V2_1,
        inserts_sql="""
        INSERT INTO source_files VALUES (1, '/proj/model.py', 'print(1)\n');
        """,
    )
    response = client.get(
        "/api/remote/stack-trace/read",
        query_string={"instanceId": instance_id, "sourceFileId": 1},
    )
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {
        "content": "print(1)\n",
        "resolved_path": "/proj/model.py",
    }


def test_stack_source_availability_reports_path_origin_on_literal_match(
    app, client, make_report
):
    instance_id = make_report()
    app.config["SERVER_MODE"] = False
    # Returning False from *_with_origin means the file resolved at the literal path
    # (no /tt-metal/ remap), which the API surfaces as source="path".
    with patch(
        "ttnn_visualizer.views.check_stack_source_local_with_origin",
        return_value=False,
    ):
        response = client.get(
            "/api/remote/stack-trace/test",
            query_string={"instanceId": instance_id, "filePath": "/any/path"},
        )
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {"available": True, "source": "path"}


def test_stack_source_availability_reports_remapped_origin(app, client, make_report):
    instance_id = make_report()
    app.config["SERVER_MODE"] = False
    with patch(
        "ttnn_visualizer.views.check_stack_source_local_with_origin",
        return_value=True,
    ):
        response = client.get(
            "/api/remote/stack-trace/test",
            query_string={"instanceId": instance_id, "filePath": "/any/path"},
        )
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {"available": True, "source": "remapped"}


def test_stack_source_availability_reports_unavailable_when_origin_none(
    app, client, make_report
):
    instance_id = make_report()
    app.config["SERVER_MODE"] = False
    with patch(
        "ttnn_visualizer.views.check_stack_source_local_with_origin",
        return_value=None,
    ):
        response = client.get(
            "/api/remote/stack-trace/test",
            query_string={"instanceId": instance_id, "filePath": "/any/path"},
        )
    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {"available": False, "source": None}


def _ask_over_ssh(app, client, make_report, endpoint, file_path, execute_command):
    instance_id = make_report()
    _store_remote_connection(app, instance_id)
    app.config["SERVER_MODE"] = False

    with patch(
        "ttnn_visualizer.views.SSHClient.execute_command", side_effect=execute_command
    ):
        return client.get(
            f"/api/remote/stack-trace/{endpoint}",
            query_string={"instanceId": instance_id, "filePath": file_path},
        )


def test_stack_source_availability_over_ssh_reports_a_missing_file_unavailable(
    app, client, make_report
):
    missing = RemoteCommandFailedError("Command failed: ")

    response = _ask_over_ssh(app, client, make_report, "test", "/any/path", missing)

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {"available": False, "source": None}


@pytest.mark.parametrize(
    "file_path, execute_command, source",
    [
        ("/any/path", [""], "path"),
        (
            "/x/tt-metal/a.py",
            [RemoteCommandFailedError(""), "/opt/tt-metal\n", ""],
            "remapped",
        ),
    ],
    ids=["literal", "remapped"],
)
def test_stack_source_availability_over_ssh_reports_a_found_file(
    app, client, make_report, file_path, execute_command, source
):
    response = _ask_over_ssh(
        app, client, make_report, "test", file_path, execute_command
    )

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {"available": True, "source": source}


@pytest.mark.parametrize(
    "file_path, execute_command, resolved_path",
    [
        ("/any/path", ["print(1)\n"], "/any/path"),
        (
            "/x/tt-metal/a.py",
            [
                RemoteCommandFailedError(
                    "cat: /x/tt-metal/a.py: No such file or directory"
                ),
                "/opt/tt-metal\n",
                "print(1)\n",
            ],
            "/opt/tt-metal/a.py",
        ),
    ],
    ids=["literal", "remapped"],
)
def test_stack_source_read_over_ssh_returns_a_found_file(
    app, client, make_report, file_path, execute_command, resolved_path
):
    response = _ask_over_ssh(
        app, client, make_report, "read", file_path, execute_command
    )

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {
        "content": "print(1)\n",
        "resolved_path": resolved_path,
    }


UNREACHABLE = UnreachableHostException.for_host(HOST).message
DROPPED = UnreachableHostException.for_dropped_connection(HOST).message


# Clients keep an "unavailable" answer until the report is chosen again, so a host
# that gave no answer is an error, asked again on the next mount, not a missing file.
@pytest.mark.parametrize(
    "file_path, execute_command, status, message",
    [
        (
            "/any/path",
            NoValidConnectionsError("SSH connection failed: Connection refused"),
            HTTPStatus.INTERNAL_SERVER_ERROR,
            UNREACHABLE,
        ),
        (
            "/any/path",
            ConnectionDroppedError("SSH connection lost: Broken pipe"),
            HTTPStatus.INTERNAL_SERVER_ERROR,
            DROPPED,
        ),
        (
            "/any/path",
            AuthenticationException("Permission denied (publickey)"),
            HTTPStatus.UNPROCESSABLE_ENTITY,
            SSH_AUTH_FAILURE_MESSAGE,
        ),
        (
            "/any/path",
            HostKeyVerificationException("Host key verification failed."),
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "Host key verification failed.",
        ),
        (
            "/any/path",
            SSHException("SSH command timed out: test -f /any/path"),
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "SSH connection error to worker-01.internal: SSH command timed out",
        ),
        # The literal path is missing, and the host goes while its tt-metal roots are listed
        (
            "/x/tt-metal/a.py",
            [RemoteCommandFailedError(""), NoValidConnectionsError("lost")],
            HTTPStatus.INTERNAL_SERVER_ERROR,
            UNREACHABLE,
        ),
        # A root was found, and the host goes while the remapped path is checked
        (
            "/x/tt-metal/a.py",
            [
                RemoteCommandFailedError(""),
                "/opt/tt-metal\n",
                NoValidConnectionsError("lost"),
            ],
            HTTPStatus.INTERNAL_SERVER_ERROR,
            UNREACHABLE,
        ),
        # Listing the roots fails some other way, as a parse error would
        (
            "/x/tt-metal/a.py",
            [RemoteCommandFailedError(""), RuntimeError("roots listing broke")],
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "roots listing broke",
        ),
    ],
    ids=[
        "unreachable",
        "dropped",
        "auth",
        "host-key",
        "timeout",
        "lost-listing-roots",
        "lost-checking-remap",
        "other-listing-roots",
    ],
)
def test_stack_source_availability_is_an_error_when_the_remote_host_gives_no_answer(
    app, client, make_report, file_path, execute_command, status, message
):
    response = _ask_over_ssh(
        app, client, make_report, "test", file_path, execute_command
    )

    assert response.status_code == status
    assert response.get_json()["error"].startswith(message)
    assert "detail" not in response.get_json()


def test_stack_source_read_is_an_error_when_the_host_goes_while_roots_are_listed(
    app, client, make_report
):
    execute_command = [
        RemoteCommandFailedError("cat: /x/tt-metal/a.py: No such file or directory"),
        NoValidConnectionsError("lost"),
    ]

    response = _ask_over_ssh(
        app, client, make_report, "read", "/x/tt-metal/a.py", execute_command
    )

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.get_json()["error"].startswith(UNREACHABLE)


# A host that gives no answer is not a failed read, so `/read` answers as `/test` above
# does, with no raw SSH error in `detail`.
@pytest.mark.parametrize(
    "file_path, execute_command, status, message",
    [
        (
            "/any/path",
            NoValidConnectionsError("SSH connection failed: Connection refused"),
            HTTPStatus.INTERNAL_SERVER_ERROR,
            UNREACHABLE,
        ),
        (
            "/any/path",
            NoValidConnectionsError("SSH connection failed: Connection timed out"),
            HTTPStatus.INTERNAL_SERVER_ERROR,
            UNREACHABLE,
        ),
        (
            "/any/path",
            ConnectionDroppedError("SSH connection lost: Broken pipe"),
            HTTPStatus.INTERNAL_SERVER_ERROR,
            DROPPED,
        ),
        (
            "/any/path",
            AuthenticationException("Permission denied (publickey)"),
            HTTPStatus.UNPROCESSABLE_ENTITY,
            SSH_AUTH_FAILURE_MESSAGE,
        ),
        (
            "/any/path",
            HostKeyVerificationException("Host key verification failed."),
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "Host key verification failed.",
        ),
        (
            "/any/path",
            SSHException("SSH command timed out: cat /any/path"),
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "SSH connection error to worker-01.internal: SSH command timed out",
        ),
        # The literal path is missing, and the host goes while the remapped path is read
        (
            "/x/tt-metal/a.py",
            [
                RemoteCommandFailedError(
                    "cat: /x/tt-metal/a.py: No such file or directory"
                ),
                "/opt/tt-metal\n",
                NoValidConnectionsError("lost"),
            ],
            HTTPStatus.INTERNAL_SERVER_ERROR,
            UNREACHABLE,
        ),
    ],
    ids=[
        "unreachable",
        "connect-timeout",
        "dropped",
        "auth",
        "host-key",
        "timeout",
        "lost-reading-remap",
    ],
)
def test_stack_source_read_is_an_error_when_the_remote_host_gives_no_answer(
    app, client, make_report, file_path, execute_command, status, message
):
    response = _ask_over_ssh(
        app, client, make_report, "read", file_path, execute_command
    )

    assert response.status_code == status
    assert response.get_json()["error"].startswith(message)
    assert "detail" not in response.get_json()


# `cat` exiting non-zero is the host's answer about the file, so it is still a failed read.
@pytest.mark.parametrize(
    "stderr, status, message",
    [
        (
            "cat: /any/path: No such file or directory",
            HTTPStatus.NOT_FOUND,
            "File not found.",
        ),
        (
            "cat: /any/path: Permission denied",
            HTTPStatus.FORBIDDEN,
            "Permission denied when reading remote file.",
        ),
        (
            "cat: /any/path: Is a directory",
            HTTPStatus.BAD_GATEWAY,
            "Failed to read remote file.",
        ),
    ],
    ids=["missing", "unreadable", "other"],
)
def test_stack_source_read_is_a_failed_read_when_cat_exits_non_zero(
    app, client, make_report, stderr, status, message
):
    failed = RemoteCommandFailedError(f"Command failed: {stderr}")

    response = _ask_over_ssh(app, client, make_report, "read", "/any/path", failed)

    assert response.status_code == status
    assert response.get_json() == {"error": message, "detail": str(failed)}
