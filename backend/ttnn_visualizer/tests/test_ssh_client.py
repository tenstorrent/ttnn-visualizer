# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Pins the identity-file contract the SSH config host picker depends on.

An empty identity file must leave ``~/.ssh/config`` in play so a Host alias keeps
its ProxyJump, IdentityFile and friends; a set identity file must isolate the run.
"""

import os
import shlex
import subprocess
import sys
import time
from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError
from ttnn_visualizer.enums import HostKeyIssue
from ttnn_visualizer.exceptions import (
    AuthenticationException,
    AuthenticationFailedException,
    ConnectionDroppedError,
    HostKeyVerificationException,
    HostKeyVerificationFailedException,
    NoValidConnectionsError,
    RemoteCommandFailedError,
    RemoteFileReadException,
    SSHException,
)
from ttnn_visualizer.known_hosts import resolve_ssh_target
from ttnn_visualizer.models import (
    MAX_REMOTE_PATH_LENGTH,
    HostKeyTarget,
    MlirServerConnection,
    RemoteConnection,
)
from ttnn_visualizer.remote_command import RemoteCommand
from ttnn_visualizer.ssh_client import SSH_AUTH_FAILURE_MESSAGE, SSHClient
from ttnn_visualizer.tests.test_ssh_host_key_errors import (
    CHANGED_HOST_STDERR,
    UNKNOWN_HOST_STDERR,
)


def _connection(**overrides) -> RemoteConnection:
    fields = {
        "name": "lab",
        "username": "alice",
        "host": "work-gpu",
        "port": 22,
        "profilerPath": "/reports",
    }
    fields.update(overrides)
    return RemoteConnection(**fields)


def _mlir_connection(**overrides) -> MlirServerConnection:
    fields = {
        "name": "mlir",
        "username": "alice",
        "host": "work-gpu",
        "sshPort": 22,
        "port": 8080,
    }
    fields.update(overrides)
    return MlirServerConnection(**fields)


def test_the_base_command_honours_ssh_config_without_an_identity_file():
    cmd = SSHClient(_connection())._base_ssh_cmd

    assert "-F" not in cmd
    assert os.devnull not in cmd
    assert "IdentitiesOnly=yes" not in cmd
    assert "-i" not in cmd
    assert "BatchMode=yes" in cmd
    assert "alice@work-gpu" in cmd


def test_the_base_command_isolates_the_run_when_an_identity_file_is_set():
    cmd = SSHClient(_connection(identityFile="/tmp/id_ed25519"))._base_ssh_cmd

    assert cmd[cmd.index("-F") + 1] == os.devnull
    assert "IdentitiesOnly=yes" in cmd
    assert cmd[cmd.index("-i") + 1] == "/tmp/id_ed25519"


def test_the_base_command_omits_the_port_flag_for_the_default_port():
    assert "-p" not in SSHClient(_connection(port=22))._base_ssh_cmd


def test_the_base_command_passes_a_non_default_port():
    cmd = SSHClient(_connection(port=2222))._base_ssh_cmd

    assert cmd[cmd.index("-p") + 1] == "2222"


# The target lands in option position in every one of these argvs, so a username or
# host starting with "-" would be read as an option — "-oProxyCommand=…" is executed
# through a shell — rather than as the machine to connect to.
@pytest.mark.parametrize(
    "overrides",
    [
        {"username": "-oProxyCommand=touch /tmp/pwned"},
        # No slash: the host is collapsed to a basename first, which already defuses a
        # payload carrying a path separator but leaves a bare option intact.
        {"host": "-oProxyCommand=id"},
    ],
    ids=["username", "host"],
)
def test_connection_rejects_an_option_like_ssh_target(overrides):
    with pytest.raises(ValidationError, match="must not start with '-'"):
        _connection(**overrides)


# The host also names a `known_hosts` entry, where whitespace and commas separate names
# and a newline starts another entry, and it is handed to `ssh-keyscan` as written.
@pytest.mark.parametrize(
    "host",
    [
        "host other-host",
        "host,other-host",
        "host\nother-host ssh-ed25519 AAAA",
        "host\tother",
        "host\x00",
        "user@host",
        "host;id",
        "$(id)",
        "h\u00f6st",
        "[::1]",
        "a" * 254,
        ".host",
        "%eth0",
    ],
    ids=[
        "space",
        "comma",
        "newline",
        "tab",
        "nul",
        "second-username",
        "semicolon",
        "substitution",
        "non-ascii",
        "bracketed",
        "too-long",
        "leading-dot",
        "leading-zone",
    ],
)
def test_connection_rejects_a_host_that_is_not_shaped_like_one(host):
    with pytest.raises(ValidationError):
        _connection(host=host)
    with pytest.raises(ValidationError):
        _mlir_connection(host=host)


@pytest.mark.parametrize(
    "host",
    [
        "work-gpu",
        "my_box",
        "host.example.com",
        # A rooted name is still a name.
        "host.example.com.",
        "10.0.0.5",
        "::1",
        "2001:db8::1",
        "fe80::1%eth0",
        "a" * 253,
    ],
)
def test_connection_accepts_hostnames_aliases_and_ip_literals(host):
    assert _connection(host=host).host == host
    assert _mlir_connection(host=host).host == host


# Pydantic's lax mode coerces bytes and bytearray to str *after* our "before" validators
# run, so passing a non-string through to Pydantic would let a leading "-" survive.
@pytest.mark.parametrize(
    "overrides",
    [
        {"username": b"-oProxyCommand=id"},
        {"host": bytearray(b"-oProxyCommand=id")},
    ],
    ids=["username-bytes", "host-bytearray"],
)
def test_connection_rejects_a_non_string_ssh_target(overrides):
    with pytest.raises(ValidationError, match="must be a string"):
        _connection(**overrides)


# MlirServerConnection reaches ssh through to_remote_connection, so it runs the same
# username and host validators and has to refuse the same values.
@pytest.mark.parametrize(
    "overrides",
    [
        {"username": b"-oProxyCommand=id"},
        {"host": bytearray(b"-oProxyCommand=id")},
    ],
    ids=["username-bytes", "host-bytearray"],
)
def test_mlir_server_connection_rejects_a_non_string_ssh_target(overrides):
    with pytest.raises(ValidationError, match="must be a string"):
        _mlir_connection(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"username": "-oProxyCommand=touch /tmp/pwned"},
        {"host": "-oProxyCommand=id"},
    ],
    ids=["username", "host"],
)
def test_mlir_server_connection_rejects_an_option_like_ssh_target(overrides):
    with pytest.raises(ValidationError, match="must not start with '-'"):
        _mlir_connection(**overrides)


# Both models feed the same "user@host" argv token, so an empty username would reach
# ssh as the bare target "@host" rather than failing validation.
@pytest.mark.parametrize("username", ["", "   "], ids=["empty", "whitespace"])
def test_connection_rejects_an_empty_username(username):
    with pytest.raises(ValidationError, match="must not be empty"):
        _connection(username=username)


@pytest.mark.parametrize("username", ["", "   "], ids=["empty", "whitespace"])
def test_mlir_server_connection_rejects_an_empty_username(username):
    with pytest.raises(ValidationError, match="must not be empty"):
        _mlir_connection(username=username)


# The empty-username rule is enforced after stripping, so padding has to survive as a
# trimmed username rather than being rejected along with it.
def test_connection_accepts_a_padded_username():
    assert _connection(username="  alice  ").username == "alice"


def test_mlir_server_connection_accepts_a_padded_username():
    assert _mlir_connection(username="  alice  ").username == "alice"


# Report paths are interpolated into remote shell commands, so they carry a validator
# of their own rather than relying on call-site quoting as the only defence.
@pytest.mark.parametrize("field", ["profilerPath", "performancePath"])
@pytest.mark.parametrize(
    "path",
    [
        "reports",
        "tt-metal/generated/ttnn/reports",
        "~/tt-metal/generated/ttnn/reports",
        "./reports",
    ],
    ids=["bare", "relative", "tilde", "dot-relative"],
)
def test_connection_rejects_a_path_that_is_not_absolute(field, path):
    with pytest.raises(ValidationError, match="must be an absolute path"):
        _connection(**{field: path})


@pytest.mark.parametrize("field", ["profilerPath", "performancePath"])
@pytest.mark.parametrize(
    "path",
    ["/reports\nrm -rf /", "/reports\x00/etc", "/reports\treports", "/reports\x7f"],
    ids=["newline", "nul", "tab", "delete"],
)
def test_connection_rejects_a_path_with_control_characters(field, path):
    # A newline splits one remote command into two, and NUL reaches subprocess as
    # ValueError("embedded null byte") — a 500 rather than a validation message.
    with pytest.raises(ValidationError, match="must not contain control characters"):
        _connection(**{field: path})


@pytest.mark.parametrize("field", ["profilerPath", "performancePath"])
def test_connection_rejects_an_over_long_path(field):
    with pytest.raises(ValidationError, match="must be at most"):
        _connection(**{field: "/" + "a" * MAX_REMOTE_PATH_LENGTH})


@pytest.mark.parametrize("field", ["profilerPath", "performancePath"])
def test_connection_rejects_a_non_string_path(field):
    # Pydantic coerces bytes to str after "before" validators run, so a non-string has
    # to be refused here rather than left to the field type.
    with pytest.raises(ValidationError, match="must be a string"):
        _connection(**{field: b"/reports"})


@pytest.mark.parametrize("field", ["profilerPath", "performancePath"])
def test_connection_strips_padding_from_a_path(field):
    assert getattr(_connection(**{field: "  /reports  "}), field) == "/reports"


# An unconfigured path is a supported state, so emptiness must not be mistaken for a
# rejected value: report discovery skips a path it was not given.
@pytest.mark.parametrize("path", ["", "   "], ids=["empty", "whitespace"])
def test_connection_accepts_an_empty_profiler_path(path):
    assert _connection(profilerPath=path).profilerPath == ""


def test_connection_accepts_an_absent_performance_path():
    assert _connection(performancePath=None).performancePath is None


@pytest.mark.parametrize("path", ["", "   "], ids=["empty", "whitespace"])
def test_connection_accepts_an_empty_performance_path(path):
    assert _connection(performancePath=path).performancePath == ""


# A path that survives validation can still contain shell metacharacters, which is why
# quoting at the call site remains the primary defence.
@pytest.mark.parametrize(
    "path",
    ["/reports; touch /tmp/pwned", "/reports/$(id)", "/remote/o'brien/reports"],
    ids=["semicolon", "substitution", "apostrophe"],
)
def test_connection_accepts_an_absolute_path_containing_shell_metacharacters(path):
    assert _connection(profilerPath=path).profilerPath == path


# `scp -O` expands its remote path through a shell on the far side, so delivering the
# target as one argv element is not protection on its own — the path half needs quoting.
def test_upload_file_quotes_the_remote_path_in_the_scp_target(tmp_path):
    remote_path = "/remote/o'brien/reports/model.mlir"
    local_file = tmp_path / "model.mlir"
    local_file.write_text("x")
    client = SSHClient(_connection())

    with patch(
        "subprocess.run",
        return_value=subprocess.CompletedProcess(args=["scp"], returncode=0),
    ) as run:
        client.upload_file(str(local_file), remote_path)

    target = run.call_args[0][0][-1]
    assert target.startswith("alice@work-gpu:")
    assert shlex.split(target.split(":", 1)[1]) == [remote_path]


# MlirServerConnection has no report paths of its own but builds a RemoteConnection
# with an empty profiler path, so the validator must not break MLIR flows.
def test_mlir_server_connection_still_converts_to_a_remote_connection():
    remote = _mlir_connection().to_remote_connection()

    assert remote.profilerPath == ""
    assert remote.host == "work-gpu"


class TestHostKeyFailuresAreTheConnectionsVerdict:
    """The regression behind #1855.

    ``HostKeyVerificationException`` subclasses ``SSHException``, and
    ``test_connection`` had no arm for it, so a host-key failure on the SSH-test step —
    the step a brand-new host actually fails at — fell through to the generic branch. It
    became a ``RemoteConnectionException`` with no HTTP status, so ``/api/remote/test``
    answered 200, and the advice arrived wrapped in "Ensure SSH key-based authentication
    is properly configured": the wrong remedy, appended to the right one.
    """

    @staticmethod
    def _failing_client(stderr: str) -> SSHClient:
        """A client whose connection attempt fails on the host key.

        Only the connection itself is made to fail. The `ssh -G` that resolution runs is
        answered normally, because patching it away too would test a path where the
        resolver is broken rather than the one where the host key is.
        """
        client = SSHClient(_connection(port=45985))

        def run(argv, *args, **kwargs):
            if "-G" in argv:
                return subprocess.CompletedProcess(
                    args=argv,
                    returncode=0,
                    stdout="hostname work-gpu\nport 45985\n",
                    stderr="",
                )
            if argv and argv[0] == "ssh-keygen":
                # The changed-key path looks up the offending entry; "not found".
                return subprocess.CompletedProcess(
                    args=argv, returncode=1, stdout="", stderr=""
                )
            raise subprocess.CalledProcessError(255, argv, output="", stderr=stderr)

        patch("subprocess.run", side_effect=run).start()
        patch(
            "ttnn_visualizer.ssh_client.run_bounded",
            side_effect=lambda argv, **kwargs: run(argv),
        ).start()
        return client

    def test_an_unknown_host_key_carries_a_422_and_its_own_advice(self):
        client = self._failing_client(UNKNOWN_HOST_STDERR)

        try:
            with pytest.raises(HostKeyVerificationFailedException) as excinfo:
                client.test_connection()
        finally:
            patch.stopall()

        error = excinfo.value
        assert error.is_connection_verdict is True
        assert error.http_status == HTTPStatus.UNPROCESSABLE_ENTITY
        assert error.host_key is not None
        assert error.host_key.issue == HostKeyIssue.UNKNOWN.value
        # The two ways the old message was wrong: the wrong remedy, and the doubled
        # full stop where one message was appended to the other.
        assert "key-based authentication" not in error.message
        assert ".." not in error.message

    def test_a_changed_host_key_is_classified_as_changed(self):
        """Both stderrs used to produce a byte-identical "accept the host key" message."""
        client = self._failing_client(CHANGED_HOST_STDERR)

        try:
            with pytest.raises(HostKeyVerificationFailedException) as excinfo:
                client.test_connection()
        finally:
            patch.stopall()

        error = excinfo.value
        assert error.host_key is not None
        assert error.host_key.issue == HostKeyIssue.CHANGED.value
        assert "ssh-keygen -R" in error.message
        assert "accept" not in error.message.lower()

    def test_an_auth_failure_is_still_reported_as_one(self):
        """The new arm sits above the generic branch; it must not shadow auth failures."""
        client = self._failing_client("Permission denied (publickey).")

        try:
            with pytest.raises(AuthenticationFailedException):
                client.test_connection()
        finally:
            patch.stopall()

    def test_the_ssh_config_resolution_mirrors_the_identity_file_decision(self):
        """`resolve_ssh_target` must make the same `-F` choice the connection does.

        With an identity file the connection reads no config, so resolution has to stay
        literal — otherwise the key is recorded under a name it will never look up.
        """
        with_identity = resolve_ssh_target(
            HostKeyTarget(host="work-gpu", port=22, identityFile="/home/u/.ssh/id")
        )

        assert with_identity.scan_host == "work-gpu"
        assert with_identity.alias is None


def test_execute_command_tells_a_non_zero_remote_exit_apart_as_a_command_failure():
    client = SSHClient(_connection())
    error = subprocess.CalledProcessError(1, ["ssh"], output="", stderr="")

    with patch("ttnn_visualizer.ssh_client.run_bounded", side_effect=error):
        with pytest.raises(RemoteCommandFailedError):
            client.execute_command(RemoteCommand.of("test", "-f", "/src/a.py"))


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(
            255, ["ssh"], output="", stderr="ssh: connect to host h: Connection refused"
        ),
        subprocess.TimeoutExpired(["ssh"], 15),
    ],
)
def test_execute_command_keeps_a_failed_connection_apart_from_a_command_failure(
    error,
):
    client = SSHClient(_connection())

    with patch("ttnn_visualizer.ssh_client.run_bounded", side_effect=error):
        with pytest.raises(SSHException) as excinfo:
            client.execute_command(RemoteCommand.of("test", "-f", "/src/a.py"))

    assert not isinstance(excinfo.value, RemoteCommandFailedError)


@pytest.mark.parametrize(
    "stderr, status, message",
    [
        (
            "cat: /src/a.py: No such file or directory",
            HTTPStatus.NOT_FOUND,
            "File not found.",
        ),
        (
            "cat: /src/a.py: Permission denied",
            HTTPStatus.FORBIDDEN,
            "Permission denied when reading remote file.",
        ),
        (
            "cat: /src/a.py: Is a directory",
            HTTPStatus.BAD_GATEWAY,
            "Failed to read remote file.",
        ),
    ],
    ids=["missing", "unreadable", "other"],
)
def test_read_file_reports_a_non_zero_cat_exit_as_a_failed_read(
    stderr, status, message
):
    client = SSHClient(_connection())
    failed = RemoteCommandFailedError(f"Command failed: {stderr}")

    with patch.object(client, "execute_command", side_effect=failed):
        with pytest.raises(RemoteFileReadException) as excinfo:
            client.read_file("/src/a.py")

    assert excinfo.value.http_status == status
    assert excinfo.value.message == message


# Only `cat` exiting non-zero says anything about the file, so every other failure has to
# reach `remote_exception_handler` as the error it is.
@pytest.mark.parametrize(
    "error",
    [
        AuthenticationException(SSH_AUTH_FAILURE_MESSAGE),
        # Worded like `cat`'s "Permission denied" (a 403), yet a rejected key propagates
        AuthenticationException("Permission denied (publickey)"),
        HostKeyVerificationException("Host key verification failed."),
        NoValidConnectionsError("SSH connection failed: Connection refused"),
        NoValidConnectionsError("SSH connection failed: Connection timed out"),
        ConnectionDroppedError("SSH connection lost: Broken pipe"),
        SSHException("SSH command timed out: cat /src/a.py"),
    ],
    ids=[
        "rejected-key",
        "rejected-key-permission-text",
        "host-key",
        "refused",
        "connect-timeout",
        "dropped",
        "command-timeout",
    ],
)
def test_read_file_lets_a_connection_failure_through(error):
    client = SSHClient(_connection())

    with patch.object(client, "execute_command", side_effect=error):
        with pytest.raises(SSHException) as excinfo:
            client.read_file("/src/a.py")

    assert excinfo.value is error


class TestRemoteCommandOutputIsBounded:
    """The remote host decides how much a command writes; the app decides how much it keeps."""

    @staticmethod
    def _local_command(monkeypatch, script: str) -> SSHClient:
        """A client whose "ssh" is this interpreter running *script*, never a host."""
        client = SSHClient(_connection())
        monkeypatch.setattr(client, "_base_ssh_cmd", [sys.executable, "-c", script])
        return client

    def test_output_within_the_limit_is_returned_whole(self, monkeypatch):
        client = self._local_command(
            monkeypatch, "import sys; sys.stdout.write('x' * 1000)"
        )
        monkeypatch.setattr(
            "ttnn_visualizer.ssh_client.MAX_REMOTE_COMMAND_OUTPUT_BYTES", 1000
        )

        assert client.execute_command(RemoteCommand.of("true")) == "x" * 1000

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    def test_a_command_writing_without_end_is_stopped_at_the_limit(
        self, monkeypatch, stream
    ):
        client = self._local_command(
            monkeypatch,
            f"import sys\nwhile True: sys.{stream}.write('x' * 65536)",
        )
        monkeypatch.setattr(
            "ttnn_visualizer.ssh_client.MAX_REMOTE_COMMAND_OUTPUT_BYTES", 1024 * 1024
        )

        started = time.monotonic()
        with pytest.raises(SSHException, match="more than 1 MiB of output") as excinfo:
            client.execute_command(RemoteCommand.of("true"), timeout=30)

        # Stopped by the limit, well before the timeout would have.
        assert time.monotonic() - started < 15
        assert not isinstance(excinfo.value, RemoteCommandFailedError)

    def test_a_non_zero_exit_still_carries_its_stderr(self, monkeypatch):
        client = self._local_command(
            monkeypatch,
            "import sys; sys.stderr.write('cat: /x: No such file or directory'); sys.exit(1)",
        )

        with pytest.raises(RemoteCommandFailedError, match="No such file"):
            client.execute_command(RemoteCommand.of("true"))

    def test_the_caller_s_timeout_and_the_limit_reach_the_bounded_run(
        self, monkeypatch
    ):
        client = SSHClient(_connection())
        bounded = MagicMock(
            return_value=subprocess.CompletedProcess([], 0, stdout="out", stderr="")
        )
        monkeypatch.setattr("ttnn_visualizer.ssh_client.run_bounded", bounded)

        assert client.execute_command(RemoteCommand.of("true"), timeout=7) == "out"

        assert bounded.call_args.kwargs == {
            "timeout": 7,
            "max_output_bytes": 256 * 1024 * 1024,
        }

    def test_a_silent_command_still_times_out(self, monkeypatch):
        client = self._local_command(monkeypatch, "import time; time.sleep(30)")

        with pytest.raises(SSHException, match="timed out"):
            client.execute_command(RemoteCommand.of("true"), timeout=1)
