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
from ttnn_visualizer.views import STACK_SOURCE_NOT_IN_REPORT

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


def _trace_naming(*file_paths):
    """A stack trace with one frame per path, innermost first, as the capture writes."""
    return "\n".join(
        f'  File "{file_path}", line {line}, in forward\n    x = ttnn.add(a, b)'
        for line, file_path in enumerate(file_paths, start=1)
    )


def _make_report_naming(make_report, *file_paths):
    """A report whose one stack trace names *file_paths*, and bundles none of them.

    Past the report's own copies, a path is looked up on this machine or over SSH only
    when the report names it, so a test of either lookup needs a report that does.
    """
    trace = _trace_naming(*file_paths).replace("'", "''")
    return make_report(inserts_sql=f"INSERT INTO stack_traces VALUES (1, '{trace}');")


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
    instance_id = _make_report_naming(make_report, "/any/path")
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
    instance_id = _make_report_naming(make_report, "/any/path")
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
    instance_id = _make_report_naming(make_report, "/any/path")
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
    instance_id = _make_report_naming(make_report, "/any/path")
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
    instance_id = _make_report_naming(make_report, "/any/path")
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
    instance_id = _make_report_naming(make_report, file_path)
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

# The first command gets no answer, so neither route reaches a file: `/read` has to
# answer these exactly as `/test` does, and one list keeps the two from drifting apart.
NO_ANSWER_CASES = [
    pytest.param(
        NoValidConnectionsError("SSH connection failed: Connection refused"),
        HTTPStatus.INTERNAL_SERVER_ERROR,
        UNREACHABLE,
        id="unreachable",
    ),
    pytest.param(
        NoValidConnectionsError("SSH connection failed: Connection timed out"),
        HTTPStatus.INTERNAL_SERVER_ERROR,
        UNREACHABLE,
        id="connect-timeout",
    ),
    pytest.param(
        ConnectionDroppedError("SSH connection lost: Broken pipe"),
        HTTPStatus.INTERNAL_SERVER_ERROR,
        DROPPED,
        id="dropped",
    ),
    pytest.param(
        AuthenticationException("Permission denied (publickey)"),
        HTTPStatus.UNPROCESSABLE_ENTITY,
        SSH_AUTH_FAILURE_MESSAGE,
        id="auth",
    ),
    pytest.param(
        HostKeyVerificationException("Host key verification failed."),
        HTTPStatus.UNPROCESSABLE_ENTITY,
        "Host key verification failed.",
        id="host-key",
    ),
    pytest.param(
        SSHException("SSH command timed out"),
        HTTPStatus.INTERNAL_SERVER_ERROR,
        f"SSH connection error to {HOST}: SSH command timed out",
        id="timeout",
    ),
]


# Clients keep an "unavailable" answer until the report is chosen again, so a host
# that gave no answer is an error, asked again on the next mount, not a missing file.
@pytest.mark.parametrize("endpoint", ["test", "read"])
@pytest.mark.parametrize("execute_command, status, message", NO_ANSWER_CASES)
def test_stack_source_routes_answer_an_error_when_the_remote_host_gives_no_answer(
    app, client, make_report, endpoint, execute_command, status, message
):
    response = _ask_over_ssh(
        app, client, make_report, endpoint, "/any/path", execute_command
    )

    assert response.status_code == status
    assert response.get_json()["error"].startswith(message)
    assert "detail" not in response.get_json()


# The literal path is missing, so both routes list the tt-metal roots to remap it.
# `/test` takes any failed `test -f` as missing; `/read` remaps only once `cat` says so.
CAT_MISSING = "cat: /x/tt-metal/a.py: No such file or directory"


@pytest.mark.parametrize(
    "endpoint, execute_command, message",
    [
        # The host goes while its tt-metal roots are listed
        pytest.param(
            "test",
            [RemoteCommandFailedError(""), NoValidConnectionsError("lost")],
            UNREACHABLE,
            id="lost-listing-roots-test",
        ),
        pytest.param(
            "read",
            [RemoteCommandFailedError(CAT_MISSING), NoValidConnectionsError("lost")],
            UNREACHABLE,
            id="lost-listing-roots-read",
        ),
        # A root was found, and the host goes while the remapped path is checked or read
        pytest.param(
            "test",
            [
                RemoteCommandFailedError(""),
                "/opt/tt-metal\n",
                NoValidConnectionsError("lost"),
            ],
            UNREACHABLE,
            id="lost-checking-remap-test",
        ),
        pytest.param(
            "read",
            [
                RemoteCommandFailedError(CAT_MISSING),
                "/opt/tt-metal\n",
                NoValidConnectionsError("lost"),
            ],
            UNREACHABLE,
            id="lost-reading-remap-read",
        ),
        # Listing the roots fails some other way, as a parse error would
        pytest.param(
            "test",
            [RemoteCommandFailedError(""), RuntimeError("roots listing broke")],
            "roots listing broke",
            id="other-listing-roots-test",
        ),
        pytest.param(
            "read",
            [
                RemoteCommandFailedError(CAT_MISSING),
                RuntimeError("roots listing broke"),
            ],
            "roots listing broke",
            id="other-listing-roots-read",
        ),
    ],
)
def test_stack_source_routes_answer_an_error_when_a_remap_fails(
    app, client, make_report, endpoint, execute_command, message
):
    response = _ask_over_ssh(
        app, client, make_report, endpoint, "/x/tt-metal/a.py", execute_command
    )

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.get_json()["error"].startswith(message)
    assert "detail" not in response.get_json()


# `cat`'s own "Permission denied" is still a failed read, unlike the rejected key above;
# `test_ssh_client.py` maps the other exits.
def test_stack_source_read_is_a_failed_read_when_cat_exits_non_zero(
    app, client, make_report
):
    failed = RemoteCommandFailedError(
        "Command failed: cat: /any/path: Permission denied"
    )

    response = _ask_over_ssh(app, client, make_report, "read", "/any/path", failed)

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.get_json() == {
        "error": "Permission denied when reading remote file.",
        "detail": str(failed),
    }


# A caller names the file, so past the report's own copies only a path the report itself
# names is looked up: over SSH the read is `cat` on any absolute path, as the user who
# owns the keys.
def _ask_locally(app, client, instance_id, endpoint, file_path):
    """Ask a local install with a stored connection, and say whether it used SSH."""
    _store_remote_connection(app, instance_id)
    app.config["SERVER_MODE"] = False

    with (
        patch("ttnn_visualizer.views.SSHClient") as ssh_client,
        patch(
            "ttnn_visualizer.views.read_stack_source_remote",
            return_value=("print('remote')\n", file_path, False),
        ),
        patch(
            "ttnn_visualizer.views.check_stack_source_remote_with_origin",
            return_value=False,
        ),
    ):
        response = client.get(
            f"/api/remote/stack-trace/{endpoint}",
            query_string={"instanceId": instance_id, "filePath": file_path},
        )
    return response, ssh_client.called


UNREFERENCED_PATHS = [
    "/etc/passwd",
    "/home/tt/.ssh/id_ed25519",
    # Part of a path the report names, and a path that contains one.
    "/proj/tt-metal",
    "/proj/tt-metal/models/demo.py.bak",
    # Named in the trace's text, but as no frame's file.
    "/proj/notes.txt",
]
REFERENCED_PATHS = ["/proj/tt-metal/models/demo.py", "/proj/tt-metal/ttnn/run.py"]


def _report_naming_two_frames(make_report):
    trace = (
        _trace_naming(*REFERENCED_PATHS) + "\n    # see /proj/notes.txt\n"
    ).replace("'", "''")
    return make_report(inserts_sql=f"INSERT INTO stack_traces VALUES (1, '{trace}');")


@pytest.mark.parametrize("file_path", UNREFERENCED_PATHS)
def test_stack_source_read_refuses_a_path_the_report_does_not_name(
    app, client, make_report, file_path
):
    response, used_ssh = _ask_locally(
        app, client, _report_naming_two_frames(make_report), "read", file_path
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.get_json()["error"] == STACK_SOURCE_NOT_IN_REPORT
    assert not used_ssh


@pytest.mark.parametrize("file_path", UNREFERENCED_PATHS)
def test_stack_source_availability_does_not_probe_a_path_the_report_does_not_name(
    app, client, make_report, file_path
):
    response, used_ssh = _ask_locally(
        app, client, _report_naming_two_frames(make_report), "test", file_path
    )

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {"available": False, "source": None}
    assert not used_ssh


# Every frame's file, not only the call site's: the details panel links each frame.
@pytest.mark.parametrize("file_path", REFERENCED_PATHS)
def test_stack_source_read_serves_a_path_the_report_names(
    app, client, make_report, file_path
):
    response, used_ssh = _ask_locally(
        app, client, _report_naming_two_frames(make_report), "read", file_path
    )

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == {
        "content": "print('remote')\n",
        "resolved_path": file_path,
    }
    assert used_ssh


@pytest.mark.parametrize("file_path", REFERENCED_PATHS)
def test_stack_source_availability_probes_a_path_the_report_names(
    app, client, make_report, file_path
):
    response, used_ssh = _ask_locally(
        app, client, _report_naming_two_frames(make_report), "test", file_path
    )

    assert response.get_json() == {"available": True, "source": "path"}
    assert used_ssh


def test_stack_source_read_serves_a_stored_path_the_report_holds_no_contents_for(
    app, client, make_report
):
    # The report names the file even where it bundled none of it.
    instance_id = make_report(
        schema_sql=SCHEMA_V2_1,
        inserts_sql="INSERT INTO source_files VALUES (1, '/proj/model.py', '');",
    )

    response, used_ssh = _ask_locally(
        app, client, instance_id, "read", "/proj/model.py"
    )

    assert response.status_code == HTTPStatus.OK
    assert used_ssh


@pytest.mark.parametrize("endpoint", ["read", "test"])
def test_stack_source_local_lookup_refuses_a_path_the_report_does_not_name(
    app, client, make_report, endpoint
):
    # No stored connection: the lookup would be on this machine's tt-metal checkouts.
    instance_id = _report_naming_two_frames(make_report)
    app.config["SERVER_MODE"] = False

    with (
        patch("ttnn_visualizer.views.read_stack_source_local") as read_local,
        patch(
            "ttnn_visualizer.views.check_stack_source_local_with_origin"
        ) as check_local,
    ):
        response = client.get(
            f"/api/remote/stack-trace/{endpoint}",
            query_string={"instanceId": instance_id, "filePath": "/etc/passwd"},
        )

    read_local.assert_not_called()
    check_local.assert_not_called()
    if endpoint == "read":
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert response.get_json()["error"] == STACK_SOURCE_NOT_IN_REPORT
    else:
        assert response.get_json() == {"available": False, "source": None}
