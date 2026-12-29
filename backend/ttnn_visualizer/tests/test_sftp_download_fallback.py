# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Tests for scp fallback when the remote SFTP subsystem is unavailable."""

import shlex
import subprocess
from unittest.mock import patch

import pytest
from ttnn_visualizer.enums import SyncMethod
from ttnn_visualizer.models import RemoteConnection
from ttnn_visualizer.sftp_operations import (
    _sftp_subsystem_unavailable,
    download_single_file_scp,
    download_single_file_sftp,
    get_active_sync_method,
)


@pytest.fixture(autouse=True)
def clear_sftp_subsystem_cache():
    _sftp_subsystem_unavailable.clear()
    yield
    _sftp_subsystem_unavailable.clear()


@pytest.fixture
def connection() -> RemoteConnection:
    return RemoteConnection(
        name="test",
        username="user",
        host="example.test",
        port=45985,
        profilerPath="/remote/profiler",
    )


def _scp_success() -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["scp"], returncode=0, stdout="", stderr="")


def test_sftp_subsystem_failure_falls_back_to_scp(connection, tmp_path):
    local_file = tmp_path / "config.json"
    sftp_error = subprocess.CalledProcessError(
        returncode=255,
        cmd=["sftp"],
        output="",
        stderr="subsystem request failed on channel 0\nConnection closed\n",
    )

    with (
        patch(
            "subprocess.run",
            side_effect=[sftp_error, _scp_success()],
        ),
        patch(
            "ttnn_visualizer.sftp_operations.download_single_file_scp"
        ) as scp_download,
    ):
        download_single_file_sftp(
            connection,
            "/remote/config.json",
            local_file,
        )

    scp_download.assert_called_once_with(connection, "/remote/config.json", local_file)


def test_subsequent_downloads_skip_sftp_after_subsystem_failure(connection, tmp_path):
    sftp_error = subprocess.CalledProcessError(
        returncode=255,
        cmd=["sftp"],
        output="",
        stderr="subsystem request failed on channel 0\n",
    )

    with patch(
        "subprocess.run",
        side_effect=[sftp_error, _scp_success(), _scp_success()],
    ) as run:
        download_single_file_sftp(connection, "/remote/a.txt", tmp_path / "a.txt")
        download_single_file_sftp(connection, "/remote/b.txt", tmp_path / "b.txt")

    assert run.call_args_list[0][0][0][0] == "sftp"
    assert run.call_args_list[1][0][0][0] == "scp"
    assert run.call_args_list[2][0][0][0] == "scp"
    # `-O` forces legacy SCP protocol so scp does not reuse the disabled SFTP subsystem.
    assert run.call_args_list[1][0][0][1] == "-O"
    assert run.call_args_list[2][0][0][1] == "-O"


# The quoting contract itself lives in test_remote_command.py; this checks the download
# path actually routes its target through it, since `-O` has the remote side expand the
# path through a shell.
def test_scp_download_quotes_the_remote_path_in_its_target(connection, tmp_path):
    remote_file = "/remote/o'brien/reports/config.json"

    with patch("subprocess.run", return_value=_scp_success()) as run:
        download_single_file_scp(connection, remote_file, tmp_path / "config.json")

    target = run.call_args[0][0][-2]
    assert target.startswith(f"{connection.username}@{connection.host}:")
    assert shlex.split(target.split(":", 1)[1]) == [remote_file]


def test_active_sync_method_reflects_fallback_state(connection, tmp_path):
    assert get_active_sync_method(connection) == SyncMethod.SFTP
    sftp_error = subprocess.CalledProcessError(
        returncode=255,
        cmd=["sftp"],
        output="",
        stderr="subsystem request failed on channel 0\n",
    )
    with patch(
        "subprocess.run",
        side_effect=[sftp_error, _scp_success()],
    ):
        download_single_file_sftp(connection, "/remote/a.txt", tmp_path / "a.txt")
    assert get_active_sync_method(connection) == SyncMethod.SCP


# The parser rule lives in test_remote_command.py; this checks the download routes both
# of its paths through it, and that a refusal comes before anything is run.
@pytest.mark.parametrize(
    "remote_file",
    [
        "/remote/x\n!touch pwned",
        "/remote/x\\'\" !touch pwned",
        "/remote/back\\slash",
        # Over an sftp batch line once quoted, which sftp would read in pieces.
        "/remote/" + "'" * 450,
    ],
    ids=["newline", "backslash-quote", "backslash", "over-long"],
)
def test_sftp_download_refuses_a_name_its_batch_cannot_carry(
    connection, tmp_path, remote_file
):
    with patch("subprocess.run") as run, pytest.raises(ValueError):
        download_single_file_sftp(connection, remote_file, tmp_path / "new" / "x")

    run.assert_not_called()
    assert not (tmp_path / "new").exists()


def test_sftp_download_quotes_both_paths_in_its_batch(connection, tmp_path):
    remote_file = "/remote/o'brien/reports/config.json"
    local_file = tmp_path / "o'brien" / "config.json"

    with patch("subprocess.run", return_value=_scp_success()) as run:
        download_single_file_sftp(connection, remote_file, local_file)

    get_line, quit_line = run.call_args.kwargs["input"].splitlines()
    assert shlex.split(get_line) == ["get", remote_file, str(local_file)]
    assert quit_line == "quit"


def test_sftp_download_sends_its_batch_as_utf8_and_not_in_the_locale_encoding(
    connection, tmp_path
):
    """The batch rules check characters and sftp parses bytes; only UTF-8 keeps them one."""
    with patch("subprocess.run", return_value=_scp_success()) as run:
        download_single_file_sftp(connection, "/remote/\u30bd'x", tmp_path / "x")

    assert run.call_args.kwargs["encoding"] == "utf-8"
    assert b"\\" not in run.call_args.kwargs["input"].encode("utf-8")
