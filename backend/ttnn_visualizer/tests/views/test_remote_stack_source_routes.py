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
    """Ask a local install with a stored connection, and say whether it used SSH.

    A lookup that runs must be for the path asked for, less the whitespace validation
    trims, and no other.
    """
    _store_remote_connection(app, instance_id)
    app.config["SERVER_MODE"] = False

    with (
        patch("ttnn_visualizer.views.SSHClient") as ssh_client,
        patch(
            "ttnn_visualizer.views.read_stack_source_remote",
            return_value=("print('remote')\n", file_path.strip(), False),
        ) as read_remote,
        patch(
            "ttnn_visualizer.views.check_stack_source_remote_with_origin",
            return_value=False,
        ) as check_remote,
    ):
        response = client.get(
            f"/api/remote/stack-trace/{endpoint}",
            query_string={"instanceId": instance_id, "filePath": file_path},
        )
    for lookup in (read_remote, check_remote):
        for call in lookup.call_args_list:
            assert call.args[1].strip() == file_path.strip()
    return response, ssh_client.called


def _assert_not_looked_up(response, endpoint):
    """The answer a path the report does not name gets, from the gate and no other."""
    if endpoint == "read":
        assert response.status_code == HTTPStatus.FORBIDDEN
        assert response.get_json()["error"] == STACK_SOURCE_NOT_IN_REPORT
    else:
        assert response.status_code == HTTPStatus.OK
        assert response.get_json() == {"available": False, "source": None}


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

    _assert_not_looked_up(response, "read")
    assert not used_ssh


@pytest.mark.parametrize("file_path", UNREFERENCED_PATHS)
def test_stack_source_availability_does_not_probe_a_path_the_report_does_not_name(
    app, client, make_report, file_path
):
    response, used_ssh = _ask_locally(
        app, client, _report_naming_two_frames(make_report), "test", file_path
    )

    _assert_not_looked_up(response, "test")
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
    _assert_not_looked_up(response, endpoint)


def test_stack_source_read_serves_a_named_path_sent_with_whitespace(
    app, client, make_report
):
    padded = f"  {REFERENCED_PATHS[0]}  "

    response, used_ssh = _ask_locally(
        app, client, _report_naming_two_frames(make_report), "read", padded
    )

    assert response.status_code == HTTPStatus.OK
    assert used_ssh


# The caller's path is validated before the report is read, so an unsafe one is refused
# whatever the report names: a trace can name any path at all.
@pytest.mark.parametrize(
    "file_path", ["/proj/../etc/passwd", "/proj/a\x7fb.py", "relative/../secret.py"]
)
@pytest.mark.parametrize("endpoint", ["read", "test"])
def test_stack_source_lookup_refuses_an_unsafe_path_even_where_the_report_names_it(
    app, client, make_report, endpoint, file_path
):
    instance_id = _make_report_naming(make_report, file_path)

    response, used_ssh = _ask_locally(app, client, instance_id, endpoint, file_path)

    assert not used_ssh
    _assert_not_looked_up(response, endpoint)


def test_stack_source_lookup_refuses_an_unsafe_path_even_where_the_report_stores_it(
    app, client, make_report
):
    instance_id = make_report(
        schema_sql=SCHEMA_V2_1,
        inserts_sql="INSERT INTO source_files VALUES (1, '/proj/../etc/passwd', '');",
    )

    response, used_ssh = _ask_locally(
        app, client, instance_id, "read", "/proj/../etc/passwd"
    )

    assert not used_ssh
    _assert_not_looked_up(response, "read")


# A path the report holds is matched as validation would leave it: trimmed. The app
# sends a frame's file as the trace spells it, so a padded one must still be served.
@pytest.mark.parametrize("asked", ["/proj/pad.py", "  /proj/pad.py  "])
def test_stack_source_read_serves_a_frame_file_the_trace_pads(
    app, client, make_report, asked
):
    instance_id = _make_report_naming(make_report, "  /proj/pad.py  ")

    response, used_ssh = _ask_locally(app, client, instance_id, "read", asked)

    assert response.status_code == HTTPStatus.OK
    assert used_ssh


def test_stack_source_read_serves_a_stored_path_the_report_pads(
    app, client, make_report
):
    instance_id = make_report(
        schema_sql=SCHEMA_V2_1,
        inserts_sql="INSERT INTO source_files VALUES (1, '  /proj/model.py  ', '');",
    )

    response, used_ssh = _ask_locally(
        app, client, instance_id, "read", "/proj/model.py"
    )

    assert response.status_code == HTTPStatus.OK
    assert used_ssh


# A stored `source_files.path` is matched exactly too, not folded, prefixed or found
# inside: the refused paths run against a report that also stores the paths it names.
@pytest.mark.parametrize(
    "file_path",
    UNREFERENCED_PATHS
    + [
        "/proj/Model.py",
        "/PROJ/MODEL.PY",
        "/proj/model",
        "/proj/model.py.orig",
        "/proj",
    ],
)
@pytest.mark.parametrize("endpoint", ["read", "test"])
def test_stack_source_lookup_refuses_a_near_miss_of_a_stored_path(
    app, client, make_report, endpoint, file_path
):
    trace = _trace_naming(*REFERENCED_PATHS).replace("'", "''")
    instance_id = make_report(
        schema_sql=SCHEMA_V2_1,
        inserts_sql=(
            "INSERT INTO source_files VALUES (1, '/proj/model.py', '');"
            "INSERT INTO source_files VALUES (2, '/proj/tt-metal/models/demo.py', '');"
            f"INSERT INTO stack_traces VALUES (1, '{trace}', NULL);"
        ),
    )

    response, used_ssh = _ask_locally(app, client, instance_id, endpoint, file_path)

    assert not used_ssh
    _assert_not_looked_up(response, endpoint)


def test_a_report_can_name_any_safe_path_for_lookup(app, client, make_report):
    """The gate narrows a caller to the report; it does not vouch for the report.

    A report whose trace names ``/etc/passwd`` has that path read over SSH, so a report
    from somewhere untrusted is not made safe to open by this check. Recorded here so a
    change to that is a decision.
    """
    instance_id = _make_report_naming(make_report, "/etc/passwd")

    response, used_ssh = _ask_locally(app, client, instance_id, "read", "/etc/passwd")

    assert response.status_code == HTTPStatus.OK
    assert used_ssh


# Reports from before the traces or the bundled sources name nothing, and must answer
# so rather than fail on a table or column they lack.
@pytest.mark.parametrize(
    "inserts_sql",
    [
        "",
        "DROP TABLE stack_traces;",
        "DROP TABLE stack_traces; CREATE TABLE stack_traces (operation_id int);",
        # A BLOB where text belongs holds the path's bytes and names no frame.
        """INSERT INTO stack_traces VALUES
            (1, CAST('  File "/any/path", line 1, in f' AS BLOB));""",
    ],
    ids=["no-traces", "no-table", "no-trace-column", "blob-trace"],
)
@pytest.mark.parametrize("endpoint", ["read", "test"])
def test_stack_source_lookup_on_a_report_that_names_nothing(
    app, client, make_report, endpoint, inserts_sql
):
    instance_id = make_report(inserts_sql=inserts_sql)

    response, used_ssh = _ask_locally(app, client, instance_id, endpoint, "/any/path")

    assert not used_ssh
    _assert_not_looked_up(response, endpoint)


@pytest.mark.parametrize("endpoint", ["read", "test"])
def test_hosted_mode_does_not_search_the_traces(client, make_report, endpoint):
    # The search reads the largest text in a report, and hosted looks nothing up.
    instance_id = _report_naming_two_frames(make_report)

    with patch("ttnn_visualizer.views.report_references_source_path") as references:
        client.get(
            f"/api/remote/stack-trace/{endpoint}",
            query_string={"instanceId": instance_id, "filePath": REFERENCED_PATHS[0]},
        )

    references.assert_not_called()
