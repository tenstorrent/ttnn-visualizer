# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
Tests for the SFTP file-listing parser used by remote sync.

These focus on the NUL-terminated ``find -printf`` parser introduced for
size-aware listings, plus its fallback path when the remote ``find`` lacks
``-printf`` support. Subprocess is mocked end-to-end so the tests do not
need network access or a real SSH server.
"""

import logging
import os
import shlex
import subprocess
import sys
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

import pytest
from ttnn_visualizer.enums import ConnectionTestStates, SyncMethod
from ttnn_visualizer.exceptions import (
    AuthenticationException,
    AuthenticationFailedException,
    ConnectionDroppedError,
    HostKeyVerificationException,
    HostKeyVerificationFailedException,
    NoValidConnectionsError,
    RemoteConnectionException,
    SSHException,
)
from ttnn_visualizer.models import RemoteConnection, RemoteReportFolder
from ttnn_visualizer.sftp_operations import (
    _MISSING_ROOT_EXIT_CODE,
    _NOT_A_DIRECTORY_EXIT_CODE,
    TEST_CONFIG_FILE,
    RemoteFolderSearch,
    RemoteSearchRootState,
    _get_remote_file_list_without_sizes,
    _remote_directory_mtimes,
    _remote_file_exists,
    _remote_transfer_key,
    _search_report_path,
    _sftp_subsystem_unavailable,
    check_remote_path_for_reports,
    download_single_file_scp,
    find_folders_by_files,
    get_remote_directory_list,
    get_remote_file_list,
    get_remote_profiler_folder_from_config_path,
    read_remote_report_last_modified,
    resolve_file_path,
    sync_files_and_directories,
)
from ttnn_visualizer.sockets import FileStatus
from ttnn_visualizer.ssh_client import SSHClient


@pytest.fixture
def connection() -> RemoteConnection:
    return RemoteConnection(
        name="test",
        username="user",
        host="example.test",
        port=22,
        profilerPath="/remote/profiler",
    )


def _completed(
    stdout: str, returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["ssh"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _remote_shell_command_from_run(mock_run) -> str:
    """Last argv element is the remote shell command passed to ssh."""
    return mock_run.call_args[0][0][-1]


class TestRemoteFindShellQuoting:
    """Regression: paths with single quotes must use shlex.quote, not naive '...'."""

    _APOSTROPHE_FOLDER = "/remote/o'brien/reports"

    def test_get_remote_file_list_quotes_path_with_single_quote(self, connection):
        with patch("subprocess.run", return_value=_completed("")) as run:
            get_remote_file_list(
                connection, self._APOSTROPHE_FOLDER, exclude_patterns=[]
            )

        remote_cmd = _remote_shell_command_from_run(run)
        assert shlex.quote(self._APOSTROPHE_FOLDER) in remote_cmd
        assert f"find '{self._APOSTROPHE_FOLDER}'" not in remote_cmd

    def test_get_remote_file_list_without_sizes_quotes_path_with_single_quote(
        self, connection
    ):
        with patch("subprocess.run", return_value=_completed("")) as run:
            _get_remote_file_list_without_sizes(
                connection, self._APOSTROPHE_FOLDER, exclude_patterns=[]
            )

        remote_cmd = _remote_shell_command_from_run(run)
        assert shlex.quote(self._APOSTROPHE_FOLDER) in remote_cmd
        assert f"find '{self._APOSTROPHE_FOLDER}'" not in remote_cmd

    def test_get_remote_directory_list_quotes_path_with_single_quote(self, connection):
        with patch("subprocess.run", return_value=_completed("")) as run:
            get_remote_directory_list(
                connection, self._APOSTROPHE_FOLDER, exclude_patterns=[]
            )

        remote_cmd = _remote_shell_command_from_run(run)
        assert shlex.quote(self._APOSTROPHE_FOLDER) in remote_cmd
        assert f"find '{self._APOSTROPHE_FOLDER}'" not in remote_cmd

    def test_find_folders_by_files_quotes_the_root_folder(self, connection):
        with patch("subprocess.run", return_value=_completed("")) as run:
            find_folders_by_files(connection, self._APOSTROPHE_FOLDER, ["config.json"])

        remote_cmd = _remote_shell_command_from_run(run)
        quoted = shlex.quote(self._APOSTROPHE_FOLDER)
        # Each of the three interpolations named, not just `quoted in remote_cmd`:
        # the root reaches the remote shell three times now, and one of them being
        # hand-rolled back to naive quoting would leave that assertion satisfied by
        # the other two while reopening the injection this class exists to catch.
        assert f"test -e {quoted} " in remote_cmd
        assert f"test -d {quoted} " in remote_cmd
        assert f"find -H {quoted} " in remote_cmd
        assert f"'{self._APOSTROPHE_FOLDER}'" not in remote_cmd

    def test_find_folders_by_files_quotes_each_probed_file_name(self, connection):
        # find substitutes {} on the remote side, so the directory is never interpolated
        # here — only the file names are, and they still have to survive the remote shell.
        file_name = "o'brien.json"
        with patch("subprocess.run", return_value=_completed("")) as run:
            find_folders_by_files(connection, "/remote/reports", [file_name])

        remote_cmd = _remote_shell_command_from_run(run)
        # Asserted after quote removal rather than on the spelling: whether the
        # `{}` sits inside or outside the quotes is arbitrary, but the argument
        # find ends up with is not, and an apostrophe must not close the quoting
        # early and split the probe into two arguments.
        assert f"{{}}/{file_name}" in shlex.split(remote_cmd)

    def test_remote_directory_mtimes_quotes_each_folder(self, connection):
        with patch("subprocess.run", return_value=_completed("1700000000")) as run:
            _remote_directory_mtimes(connection, [self._APOSTROPHE_FOLDER])

        # Wrapped in `sh -c` so a csh or fish login shell never parses the loop.
        program, flag, script = shlex.split(_remote_shell_command_from_run(run))
        assert (program, flag) == ("sh", "-c")
        assert shlex.quote(self._APOSTROPHE_FOLDER) in script
        assert f"stat -c %Y '{self._APOSTROPHE_FOLDER}'" not in script

    # These three ran the path as its own argv element after user@host, which looks
    # safe but is not: ssh joins everything after the target with spaces and hands the
    # result to the remote login shell. The paths come from `find` output rooted at the
    # connection's configured path, so a crafted report path reached a shell unquoted.
    _CONFIG_PATH = "/remote/reports/o'brien; touch /tmp/pwned/config.json"

    def _config_path_commands(self, connection) -> list:
        """Every remote command issued while describing one config path."""
        with patch("subprocess.run", return_value=_completed("")) as run:
            get_remote_profiler_folder_from_config_path(connection, self._CONFIG_PATH)

        return [call[0][0][-1] for call in run.call_args_list]

    def test_config_path_probe_passes_the_path_as_one_argument(self, connection):
        commands = self._config_path_commands(connection)

        assert commands, "expected at least one remote command"
        # `test -f` runs first; the payload must arrive as a single token rather than
        # as a command terminator followed by a second command.
        assert shlex.split(commands[0]) == ["test", "-f", self._CONFIG_PATH]

    def test_no_config_path_command_leaks_the_payload_unquoted(self, connection):
        for command in self._config_path_commands(connection):
            tokens = shlex.split(command)
            if tokens[:2] == ["sh", "-c"]:
                # The script `sh` runs is where the payload has to stay one word.
                tokens = shlex.split(tokens[2])
            # A leak splits the payload across argv — the path ends at `o'brien;`
            # and `touch` becomes a word of its own. Asserted on the tokens rather
            # than on the command text because some commands carry the config
            # path's parent folder instead of the path itself, so what has to hold
            # is that whichever of the two a token carries, it carries whole.
            assert "touch" not in tokens
            for token in tokens:
                if "touch" in token:
                    assert token.endswith("; touch /tmp/pwned/config.json") or (
                        token.endswith("; touch /tmp/pwned")
                    )

    def test_ranked_config_listing_wraps_the_folder_in_one_argument(self, connection):
        # The `bash -lc` script must reach the remote shell as a single argv element,
        # or the find expression inside it is split across arguments.
        def run_remote(cmd, *args, **kwargs):
            # The ranked listing is only reached once `test -f` reports the single
            # config absent, so that probe has to fail for this path to be exercised.
            if "test -f" in cmd[-1]:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=1, stdout="", stderr=""
                )
            return _completed("")

        with patch("subprocess.run", side_effect=run_remote) as run:
            get_remote_profiler_folder_from_config_path(
                connection, "/remote/o'brien/reports/config.json"
            )

        listing = [
            command
            for command in (call[0][0][-1] for call in run.call_args_list)
            if command.startswith("bash")
        ]
        assert listing, "expected a ranked-config listing command"
        program, flag, script = shlex.split(listing[0])
        assert (program, flag) == ("bash", "-lc")
        assert shlex.split(script)[:2] == ["find", "/remote/o'brien/reports"]

    def test_resolve_file_path_quotes_around_the_wildcard(self, connection):
        # The wildcard has to reach the remote shell unquoted for `ls` to expand it,
        # so this path can't just be handed to shlex.quote wholesale.
        pattern = "/remote/o'brien/*/config.json"
        with patch(
            "subprocess.run", return_value=_completed("/remote/resolved/config.json\n")
        ) as run:
            resolved = resolve_file_path(connection, pattern)

        remote_cmd = _remote_shell_command_from_run(run)
        assert resolved == "/remote/resolved/config.json"
        # Quote removal gives the pattern back verbatim, so the apostrophe can't end
        # the quoting early, while the wildcard is left outside quotes to expand.
        assert shlex.split(remote_cmd) == ["ls", "-1", pattern]
        assert "'*'" not in remote_cmd


class TestFindFoldersByFiles:
    """The scan is one remote `find`, not a listing plus a probe per directory."""

    def test_probes_every_candidate_over_a_single_ssh_connection(self, connection):
        listing = _completed("/remote/reports/a\n/remote/reports/b\n")
        with patch("subprocess.run", return_value=listing) as run:
            matched = find_folders_by_files(
                connection, "/remote/reports", ["config.json", "db.sqlite"]
            )

        # A connection per candidate directory is a full SSH handshake each, serially.
        assert run.call_count == 1
        assert matched.folders == ["/remote/reports/a", "/remote/reports/b"]

        remote_cmd = _remote_shell_command_from_run(run)
        # Either file qualifies a directory, and -print is explicit because find only
        # applies the default action when no other action is present.
        assert " -o " in remote_cmd
        assert remote_cmd.endswith("-print")
        # Quoted so the remote shell hands them to find instead of grouping/separating.
        assert "'('" in remote_cmd and "')'" in remote_cmd

    def test_blank_lines_in_the_listing_are_dropped(self, connection):
        with patch(
            "subprocess.run",
            return_value=_completed("/remote/reports/a\n\n   \n/remote/reports/b\n"),
        ):
            matched = find_folders_by_files(
                connection, "/remote/reports", ["config.json"]
            )

        assert matched.folders == ["/remote/reports/a", "/remote/reports/b"]

    def test_no_file_names_makes_no_connection(self, connection):
        # Without a probe the find would match every directory, which is the opposite
        # of "folders containing one of these files".
        with patch("subprocess.run") as run:
            assert (
                find_folders_by_files(connection, "/remote/reports", []).folders == []
            )

        assert run.call_count == 0

    def test_no_matches_returns_empty(self, connection):
        with patch("subprocess.run", return_value=_completed("")):
            matched = find_folders_by_files(
                connection, "/remote/reports", ["config.json"]
            )

        assert matched.folders == []
        # A root that was there and matched nothing is the case the connection
        # test reports as a warning, so it must not read as an absent path.
        assert matched.root_state is RemoteSearchRootState.PRESENT

    def test_the_sentinel_exit_code_is_reported_as_a_missing_root(self, connection):
        """`find` cannot tell an absent root from one holding nothing.

        The remote command exits with the sentinel from its own `test -e`, and
        that return code is the only thing carrying the distinction back.
        """
        with patch(
            "subprocess.run",
            return_value=_completed("", returncode=_MISSING_ROOT_EXIT_CODE),
        ):
            matched = find_folders_by_files(
                connection, "/remote/missing", ["config.json"]
            )

        assert matched.root_state is RemoteSearchRootState.MISSING
        assert matched.folders == []

    def test_the_not_a_directory_exit_code_is_reported_as_its_own_state(
        self, connection
    ):
        """A file at a folder path is neither absent nor a folder holding nothing."""
        with patch(
            "subprocess.run",
            return_value=_completed("", returncode=_NOT_A_DIRECTORY_EXIT_CODE),
        ):
            matched = find_folders_by_files(
                connection, "/remote/a-file", ["config.json"]
            )

        assert matched.root_state is RemoteSearchRootState.NOT_A_DIRECTORY
        assert matched.folders == []

    def test_a_timed_out_search_settles_nothing_about_its_root(self, connection):
        """No reply is a third answer, distinct from "there" and "not there".

        Returning `PRESENT` here would have the connection test warn that the
        path exists but holds no reports, asserting a reachable root the search
        never got to.
        """
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ssh", 1)):
            matched = find_folders_by_files(
                connection, "/remote/reports", ["config.json"]
            )

        assert matched.root_state is RemoteSearchRootState.UNKNOWN
        assert matched.folders == []

    def test_an_ssh_auth_failure_raises_the_family_the_decorator_converts(
        self, connection
    ):
        """The chain a rejected key really travels, which no mocked-in `*Failed*` test walks.

        This function is undecorated, so it raises the raw ``SSHException``
        family and ``@remote_exception_handler`` on the caller does the
        conversion. A test that injects ``AuthenticationFailedException``
        directly starts one frame too late to prove that.
        """
        rejected = _completed(
            "",
            returncode=255,
            stderr="user@example.test: Permission denied (publickey).",
        )
        with patch("subprocess.run", return_value=rejected):
            with pytest.raises(AuthenticationException):
                find_folders_by_files(connection, "/remote/reports", ["config.json"])

    def test_an_exhausted_shared_budget_settles_nothing_and_makes_no_connection(
        self, connection
    ):
        """Spawning ssh to kill it costs the same answer a moment later."""
        with patch("subprocess.run") as run:
            matched = find_folders_by_files(
                connection, "/remote/reports", ["config.json"], timeout_seconds=0
            )

        assert run.call_count == 0
        assert matched.root_state is RemoteSearchRootState.UNKNOWN
        assert matched.folders == []

    def test_the_search_is_held_to_the_budget_it_was_given(self, connection):
        with patch("subprocess.run", return_value=_completed("")) as run:
            find_folders_by_files(
                connection, "/remote/reports", ["config.json"], timeout_seconds=7.5
            )

        assert run.call_args.kwargs["timeout"] == 7.5


class TestSearchReportPath:
    """Which failures belong to one path, and which to the connection."""

    def test_a_completed_search_carries_its_state_and_count(self, connection):
        outcome = _search_report_path(
            connection,
            lambda: RemoteFolderSearch(
                folders=["/a", "/b"], root_state=RemoteSearchRootState.PRESENT
            ),
        )

        assert outcome.root_state is RemoteSearchRootState.PRESENT
        assert outcome.report_count == 2
        assert outcome.error_message is None

    def test_a_failure_about_this_path_is_carried_rather_than_raised(self, connection):
        """Raising here would abandon the other path's answer, which is the bug."""

        def unreadable() -> RemoteFolderSearch:
            raise RemoteConnectionException(
                message="Permission denied accessing '/remote/profiler'.",
                status=ConnectionTestStates.FAILED,
                detail="find: '/remote/profiler': Permission denied",
            )

        outcome = _search_report_path(connection, unreadable)

        assert (
            outcome.error_message == "Permission denied accessing '/remote/profiler'."
        )
        assert outcome.error_detail == "find: '/remote/profiler': Permission denied"
        # Nothing was settled about the root, so it must not read as reachable.
        assert outcome.root_state is RemoteSearchRootState.UNKNOWN

    @pytest.mark.parametrize(
        "verdict",
        [
            AuthenticationFailedException(message="SSH authentication failed"),
            HostKeyVerificationFailedException(message="Host key not trusted"),
        ],
        ids=["authentication", "host_key"],
    )
    def test_a_verdict_on_the_connection_still_raises(self, verdict, connection):
        """Both subclass the exception above, and neither is about one path.

        Carried back as a path outcome, either would name one path as the
        culprit for something wrong with the whole connection, and would take
        the 422 that says so down to a 200 with a status line.
        """

        def rejected() -> RemoteFolderSearch:
            raise verdict

        with pytest.raises(type(verdict)):
            _search_report_path(connection, rejected)


class TestCheckRemotePathForReports:
    """Every configured path is answered, whatever the other one did.

    The endpoint tests cover the same ground through HTTP, where a status line
    stands in for the outcome. These pin it one layer down, on the function the
    short-circuit used to live in, so a regression names the function rather
    than a rendered message.
    """

    @pytest.fixture
    def both_paths(self) -> RemoteConnection:
        return RemoteConnection(
            name="test",
            username="user",
            host="example.test",
            port=22,
            profilerPath="/remote/profiler",
            performancePath="/remote/performance",
        )

    @staticmethod
    def _outcomes(app, connection, searches):
        with app.app_context():
            with patch(
                "ttnn_visualizer.sftp_operations.find_folders_by_files",
                side_effect=searches,
            ):
                return check_remote_path_for_reports(connection)

    def test_a_failing_memory_path_keeps_the_performance_answer(self, app, both_paths):
        results = self._outcomes(
            app,
            both_paths,
            [
                RemoteFolderSearch(
                    folders=[], root_state=RemoteSearchRootState.MISSING
                ),
                RemoteFolderSearch(
                    folders=["/remote/performance/a"],
                    root_state=RemoteSearchRootState.PRESENT,
                ),
            ],
        )

        assert results.profiler.root_state is RemoteSearchRootState.MISSING
        assert results.performance.root_state is RemoteSearchRootState.PRESENT
        assert results.performance.report_count == 1

    def test_a_failing_performance_path_keeps_the_memory_answer(self, app, both_paths):
        """The case the issue names: the memory count was computed, then discarded."""
        results = self._outcomes(
            app,
            both_paths,
            [
                RemoteFolderSearch(
                    folders=["/remote/profiler/a", "/remote/profiler/b"],
                    root_state=RemoteSearchRootState.PRESENT,
                ),
                RemoteFolderSearch(
                    folders=[], root_state=RemoteSearchRootState.MISSING
                ),
            ],
        )

        assert results.profiler.report_count == 2
        assert results.performance.root_state is RemoteSearchRootState.MISSING

    def test_both_paths_failing_are_both_answered(self, app, both_paths):
        results = self._outcomes(
            app,
            both_paths,
            [
                RemoteFolderSearch(
                    folders=[], root_state=RemoteSearchRootState.NOT_A_DIRECTORY
                ),
                RemoteFolderSearch(
                    folders=[], root_state=RemoteSearchRootState.MISSING
                ),
            ],
        )

        assert results.profiler.root_state is RemoteSearchRootState.NOT_A_DIRECTORY
        assert results.performance.root_state is RemoteSearchRootState.MISSING

    def test_a_path_that_raises_does_not_cost_the_other_its_answer(
        self, app, both_paths
    ):
        """The first search raising is the harder half: nothing returns to carry."""
        results = self._outcomes(
            app,
            both_paths,
            [
                RemoteConnectionException(
                    message="Permission denied accessing '/remote/profiler'.",
                    status=ConnectionTestStates.FAILED,
                ),
                RemoteFolderSearch(
                    folders=["/remote/performance/a"],
                    root_state=RemoteSearchRootState.PRESENT,
                ),
            ],
        )

        assert (
            results.profiler.error_message
            == "Permission denied accessing '/remote/profiler'."
        )
        assert results.performance.report_count == 1

    def test_a_transport_error_mid_search_does_not_cost_the_other_its_answer(
        self, app, both_paths
    ):
        """The narrow instance the per-function conversion used to miss.

        The searches raise the ``SSHException`` family, not
        ``RemoteConnectionException``, so converting once around the whole
        function let a reset connection on the second search discard the first
        path's already-computed count. It carries no HTTP status, so nothing
        downstream noticed either: the request answered 200 a line short.
        """
        results = self._outcomes(
            app,
            both_paths,
            [
                RemoteFolderSearch(
                    folders=["/remote/profiler/a", "/remote/profiler/b"],
                    root_state=RemoteSearchRootState.PRESENT,
                ),
                SSHException("SSH command failed: Connection reset by peer"),
            ],
        )

        assert results.profiler.report_count == 2
        assert results.performance.root_state is RemoteSearchRootState.UNKNOWN
        assert "Connection reset by peer" in results.performance.error_message

    def test_an_unconfigured_path_is_not_searched_and_has_no_outcome(self, app):
        """`None` rather than a failure: the user cannot correct a path they never gave."""
        memory_only = RemoteConnection(
            name="test",
            username="user",
            host="example.test",
            port=22,
            profilerPath="/remote/profiler",
        )

        with app.app_context():
            with patch(
                "ttnn_visualizer.sftp_operations.find_folders_by_files",
                return_value=RemoteFolderSearch(
                    folders=[], root_state=RemoteSearchRootState.PRESENT
                ),
            ) as search:
                results = check_remote_path_for_reports(memory_only)

        assert search.call_count == 1
        assert results.profiler is not None
        assert results.performance is None

    def test_a_connection_verdict_abandons_both_paths(self, app, both_paths):
        """Driven from the return code, so the decorator does the conversion.

        Nothing about either path is known once the credentials are refused, and
        the 422 saying so is worth more than two lines blaming the paths.
        """
        rejected = _completed(
            "",
            returncode=255,
            stderr="user@example.test: Permission denied (publickey).",
        )
        with app.app_context():
            with patch("subprocess.run", return_value=rejected):
                with pytest.raises(AuthenticationFailedException) as raised:
                    check_remote_path_for_reports(both_paths)

        assert raised.value.http_status == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_the_two_searches_share_one_timeout_budget(self, app, both_paths):
        """Otherwise a host where `find` hangs holds the request for twice the budget."""
        with app.app_context():
            budget = app.config["SSH_SUBPROCESS_TIMEOUT"]
            with patch("subprocess.run", return_value=_completed("")) as run:
                check_remote_path_for_reports(both_paths)

        timeouts = [call.kwargs["timeout"] for call in run.call_args_list]
        assert len(timeouts) == 2
        # Strict throughout: `<=` is satisfied by `[budget, budget]`, which is
        # precisely the unshared behaviour this test exists to rule out.
        assert timeouts[0] < budget
        # Whatever the first search spent is gone, so the second cannot ask for
        # the full budget again.
        assert timeouts[1] < timeouts[0]
        assert sum(timeouts) < 2 * budget


class TestGetRemoteFileList:
    def test_parses_size_and_path_pairs(self, connection):
        stdout = "100\t/remote/a.txt\x00200\t/remote/b.txt\x00"
        with patch("subprocess.run", return_value=_completed(stdout)):
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result == [("/remote/a.txt", 100), ("/remote/b.txt", 200)]

    def test_path_containing_tabs_roundtrips(self, connection):
        # First tab is the size/path separator; subsequent tabs are part of
        # the filename and must be preserved. Regression for the original
        # `splitlines() + partition("\t")` bug that truncated such paths.
        stdout = "42\t/remote/has\ttabs\there.txt\x00"
        with patch("subprocess.run", return_value=_completed(stdout)):
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result == [("/remote/has\ttabs\there.txt", 42)]

    def test_path_containing_newlines_roundtrips(self, connection):
        # NUL separator means newlines in filenames must also round-trip.
        stdout = "7\t/remote/line\nbreak.txt\x00"
        with patch("subprocess.run", return_value=_completed(stdout)):
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result == [("/remote/line\nbreak.txt", 7)]

    def test_exclude_patterns_filter_results(self, connection):
        stdout = "100\t/remote/keep.txt\x00200\t/remote/tensors/skip.bin\x00"
        with patch("subprocess.run", return_value=_completed(stdout)):
            result = get_remote_file_list(
                connection, "/remote", exclude_patterns=["/tensors"]
            )
        assert result == [("/remote/keep.txt", 100)]

    def test_invalid_size_defaults_to_zero(self, connection):
        # A malformed size should not crash parsing — we degrade to size=0.
        stdout = "notanumber\t/remote/a.txt\x00500\t/remote/b.txt\x00"
        with patch("subprocess.run", return_value=_completed(stdout)):
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result == [("/remote/a.txt", 0), ("/remote/b.txt", 500)]

    def test_record_without_tab_separator_is_skipped(self, connection):
        # Defensive: a malformed record (no `\t`) shouldn't blow up parsing.
        stdout = "no-tab-here\x00100\t/remote/a.txt\x00"
        with patch("subprocess.run", return_value=_completed(stdout)):
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result == [("/remote/a.txt", 100)]

    def test_empty_output_returns_empty_list(self, connection):
        with patch("subprocess.run", return_value=_completed("")):
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result == []

    def test_falls_back_when_printf_unsupported(self, connection):
        # BSD find rejects -printf; we should retry via the size-less path.
        primary_error = _completed(
            "", returncode=1, stderr="find: -printf: unknown predicate"
        )
        fallback_output = _completed("/remote/a.txt\x00/remote/b.txt\x00")
        with patch("subprocess.run", side_effect=[primary_error, fallback_output]):
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result == [("/remote/a.txt", 0), ("/remote/b.txt", 0)]

    def test_falls_back_for_busybox_find(self, connection):
        # BusyBox find emits a slightly different message; still -printf.
        primary_error = _completed(
            "", returncode=1, stderr="find: unrecognized: -printf"
        )
        fallback_output = _completed("/remote/a.txt\x00")
        with patch("subprocess.run", side_effect=[primary_error, fallback_output]):
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result == [("/remote/a.txt", 0)]

    def test_permission_denied_does_not_fall_back(self, connection):
        # Regression: only `-printf` unsupported should trigger the second
        # SSH call. Permission/path errors must not trigger the fallback, which
        # would hide the real cause in the logs. Having printed nothing, this
        # listing failed.
        permission_error = _completed(
            "",
            returncode=1,
            stderr="find: '/remote/private': Permission denied",
        )
        with patch("subprocess.run", side_effect=[permission_error]) as run:
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result is None
        assert run.call_count == 1

    def test_a_partial_listing_naming_printf_does_not_fall_back(self, connection):
        """A folder's name in a partial listing's stderr is the remote's, not find's."""
        partial = _completed(
            "7\t/remote/reports/db.sqlite\x00",
            returncode=1,
            stderr="find: '/remote/reports/-printf unknown': Permission denied",
        )
        with patch("subprocess.run", side_effect=[partial]) as run:
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result == [("/remote/reports/db.sqlite", 7)]
        assert run.call_count == 1

    def test_missing_path_does_not_fall_back(self, connection):
        missing_error = _completed(
            "",
            returncode=1,
            stderr="find: '/remote/missing': No such file or directory",
        )
        with patch("subprocess.run", side_effect=[missing_error]) as run:
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result is None
        assert run.call_count == 1

    def test_ssh_protocol_auth_error_raises_authentication_exception(self, connection):
        # Exit 255 + auth-flavoured stderr → AuthenticationException, never a
        # silent empty-list fallback. Pinning the concrete type matters so a
        # regression that swallows or rewraps the error fails this test.
        auth_error = _completed(
            "", returncode=255, stderr="Permission denied (publickey)."
        )
        with patch("subprocess.run", return_value=auth_error):
            with pytest.raises(AuthenticationException):
                get_remote_file_list(connection, "/remote", exclude_patterns=[])

    def test_ssh_unknown_host_key_raises_host_key_exception(self, connection):
        host_key_error = _completed(
            "",
            returncode=255,
            stderr=(
                "No ED25519 host key is known for [example.test]:45985 and you have "
                "requested strict checking.\nHost key verification failed.\n"
            ),
        )
        with patch("subprocess.run", return_value=host_key_error):
            with pytest.raises(HostKeyVerificationException) as excinfo:
                get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert "known_hosts" in str(excinfo.value).lower()
        assert "example.test" in str(excinfo.value)

    def test_ssh_protocol_connection_error_raises_no_valid_connections(
        self, connection
    ):
        # Exit 255 + connection-flavoured stderr → NoValidConnectionsError.
        # Covers the second branch of handle_ssh_subprocess_error.
        conn_error = _completed(
            "",
            returncode=255,
            stderr="ssh: connect to host example.test port 22: Connection refused",
        )
        with patch("subprocess.run", return_value=conn_error):
            with pytest.raises(NoValidConnectionsError):
                get_remote_file_list(connection, "/remote", exclude_patterns=[])

    def test_timeout_fails_the_listing(self, connection):
        with patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=5),
        ):
            result = get_remote_file_list(connection, "/remote", exclude_patterns=[])
        assert result is None

    @pytest.mark.parametrize(
        "list_remote",
        [
            get_remote_file_list,
            get_remote_directory_list,
            lambda connection, folder: _get_remote_file_list_without_sizes(
                connection, folder, exclude_patterns=[]
            ),
        ],
        ids=["files", "directories", "files-without-sizes"],
    )
    def test_each_listing_runs_under_the_configured_timeout(
        self, connection, list_remote
    ):
        """Only the timeout stops a listing of a host that never answers."""
        with (
            patch(
                "ttnn_visualizer.sftp_operations._ssh_subprocess_timeout_seconds",
                return_value=7,
            ),
            patch("subprocess.run", return_value=_completed("")) as run,
        ):
            list_remote(connection, "/remote")

        assert run.call_args.kwargs["timeout"] == 7


class TestSyncFilesAndDirectoriesEmptyListing:
    """Regression tests for the failed-listing guard.

    `get_remote_directory_list` always returns at least the folder itself when
    listing succeeds, so an empty dir list is an unambiguous failure signal
    (permission denied, missing path, etc.). The sync must raise rather than
    silently FINISH with zero files — that previously masked real errors.
    """

    def test_raises_when_directory_listing_is_empty(self, app, tmp_path, connection):
        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list", return_value=[]
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=[],
            ),
        ):
            with pytest.raises(RemoteConnectionException) as excinfo:
                sync_files_and_directories(
                    connection,
                    "/remote/missing",
                    tmp_path,
                    exclude_patterns=[],
                )

        assert "/remote/missing" in excinfo.value.message
        # The path is user-supplied input that we *could* reach but cannot
        # read at the requested location — surface as 422, not 500, so
        # alerting and toast presentation key off the right bucket.
        assert excinfo.value.http_status == HTTPStatus.UNPROCESSABLE_ENTITY

    def test_empty_directory_listing_does_not_attempt_download(
        self, app, tmp_path, connection
    ):
        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list", return_value=[]
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=[],
            ),
            patch(
                "ttnn_visualizer.sftp_operations.download_single_file_sftp"
            ) as download,
        ):
            with pytest.raises(RemoteConnectionException):
                sync_files_and_directories(
                    connection,
                    "/remote/missing",
                    tmp_path,
                    exclude_patterns=[],
                )

        assert download.call_count == 0

    def test_raises_when_the_file_listing_failed(self, app, tmp_path, connection):
        """A file listing that failed is not a folder holding no files."""
        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list",
                return_value=None,
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=["/remote/reports"],
            ),
            patch("ttnn_visualizer.sftp_operations.update_last_synced") as last_synced,
        ):
            with pytest.raises(RemoteConnectionException) as excinfo:
                sync_files_and_directories(
                    connection, "/remote/reports", tmp_path, exclude_patterns=[]
                )

        assert excinfo.value.http_status == HTTPStatus.UNPROCESSABLE_ENTITY
        last_synced.assert_not_called()

    def test_successful_listing_with_zero_files_is_not_an_error(
        self, app, tmp_path, connection
    ):
        # Real empty folder: find returned the folder itself but no files.
        # That's legitimate and should complete without raising. The sync
        # must also skip transfer-progress emits entirely — STARTED is an
        # *active* status on the client, so emitting it for an empty folder
        # would briefly open the overlay only to close it again.
        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list", return_value=[]
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=["/remote/empty"],
            ),
            patch("ttnn_visualizer.sftp_operations.download_single_file_sftp"),
            patch("ttnn_visualizer.sftp_operations.update_last_synced") as last_synced,
            patch("ttnn_visualizer.sftp_operations.emit_file_status") as emit_status,
        ):
            sync_files_and_directories(
                connection,
                "/remote/empty",
                tmp_path,
                exclude_patterns=[],
            )

        # An empty folder is still a *successful* sync, so we stamp .last-synced
        # — that's the marker downstream consumers key off.
        last_synced.assert_called_once_with(tmp_path)
        emitted_statuses = [call.args[0].status for call in emit_status.call_args_list]
        assert FileStatus.STARTED not in emitted_statuses
        assert FileStatus.FINISHED not in emitted_statuses


class TestSyncFilesAndDirectoriesPartialFailure:
    """Regression: partial download must not emit FINISHED or stamp .last-synced."""

    def test_raises_and_emits_failed_when_any_download_fails(
        self, app, tmp_path, connection
    ):
        files = [("/remote/reports/a.txt", 10), ("/remote/reports/b.txt", 20)]

        def download_side_effect(_conn, remote_file, _local_file):
            if remote_file.endswith("b.txt"):
                raise RuntimeError("SFTP transient failure")

        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list",
                return_value=files,
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=["/remote/reports"],
            ),
            patch(
                "ttnn_visualizer.sftp_operations.download_single_file_sftp",
                side_effect=download_side_effect,
            ),
            patch("ttnn_visualizer.sftp_operations.update_last_synced") as last_synced,
            patch("ttnn_visualizer.sftp_operations.emit_file_status") as emit_status,
        ):
            with pytest.raises(RemoteConnectionException) as excinfo:
                sync_files_and_directories(
                    connection,
                    "/remote/reports",
                    tmp_path,
                    exclude_patterns=[],
                )

        assert "1 of 2" in excinfo.value.message
        assert excinfo.value.http_status == HTTPStatus.UNPROCESSABLE_ENTITY
        last_synced.assert_not_called()
        terminal = emit_status.call_args_list[-1][0][0]
        assert terminal.status == FileStatus.FAILED
        assert terminal.finished_files == 1
        assert terminal.number_of_files == 2

    @pytest.mark.parametrize(
        "fatal",
        [
            AuthenticationException("Permission denied (publickey)"),
            HostKeyVerificationException("Host key verification failed."),
            NoValidConnectionsError("SSH connection failed: Connection refused"),
            # The usual way a sync dies partway: the connection drops mid-transfer.
            ConnectionDroppedError("SSH connection lost: Connection reset by peer"),
            SSHException("SSH command failed: Connection reset by peer"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_a_fatal_ssh_error_mid_sync_emits_failed_before_it_propagates(
        self, app, tmp_path, connection, fatal
    ):
        """FINISHED never comes when the connection dies mid-sync, so only FAILED
        stops a queued DOWNLOADING reopening the overlay the client has cleared."""
        files = [("/remote/reports/a.txt", 10), ("/remote/reports/b.txt", 20)]

        def download_side_effect(_conn, remote_file, _local_file):
            if remote_file.endswith("b.txt"):
                raise fatal

        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list",
                return_value=files,
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=["/remote/reports"],
            ),
            patch(
                "ttnn_visualizer.sftp_operations.download_single_file_sftp",
                side_effect=download_side_effect,
            ),
            patch("ttnn_visualizer.sftp_operations.update_last_synced") as last_synced,
            patch("ttnn_visualizer.sftp_operations.emit_file_status") as emit_status,
        ):
            # Undecorated, so the error itself must come out: a swallowed one would
            # reach the incomplete-sync path, which also emits FAILED and raises.
            with pytest.raises(type(fatal)) as excinfo:
                sync_files_and_directories.__wrapped__(
                    connection,
                    "/remote/reports",
                    tmp_path,
                    exclude_patterns=[],
                    sid="tab-1",
                )

        assert excinfo.value is fatal
        last_synced.assert_not_called()
        terminal, sid = emit_status.call_args_list[-1].args
        assert sid == "tab-1"
        assert terminal.status == FileStatus.FAILED
        assert terminal.finished_files == 1
        assert terminal.number_of_files == 2
        assert terminal.bytes_transferred == 10

    def test_all_files_succeed_stamps_last_synced(self, app, tmp_path, connection):
        files = [("/remote/reports/a.txt", 10)]

        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list",
                return_value=files,
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=["/remote/reports"],
            ),
            patch("ttnn_visualizer.sftp_operations.download_single_file_sftp"),
            patch("ttnn_visualizer.sftp_operations.update_last_synced") as last_synced,
            patch("ttnn_visualizer.sftp_operations.emit_file_status") as emit_status,
        ):
            sync_files_and_directories(
                connection,
                "/remote/reports",
                tmp_path,
                exclude_patterns=[],
            )

        last_synced.assert_called_once_with(tmp_path)
        terminal = emit_status.call_args_list[-1][0][0]
        assert terminal.status == FileStatus.FINISHED

    def test_a_failed_last_synced_stamp_emits_failed_before_it_propagates(
        self, app, tmp_path, connection
    ):
        """Every file downloaded but the stamp could not be written: the sync has
        failed, so FINISHED must not go out, and FAILED must, or a DOWNLOADING
        the debounce queued can reopen the overlay the client has cleared."""
        files = [("/remote/reports/a.txt", 10), ("/remote/reports/b.txt", 20)]
        stamp_error = OSError(28, "No space left on device")

        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list",
                return_value=files,
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=["/remote/reports"],
            ),
            patch("ttnn_visualizer.sftp_operations.download_single_file_sftp"),
            patch(
                "ttnn_visualizer.sftp_operations.update_last_synced",
                side_effect=stamp_error,
            ),
            patch("ttnn_visualizer.sftp_operations.emit_file_status") as emit_status,
        ):
            # Undecorated, so the stamp's own error must come out unchanged.
            with pytest.raises(OSError) as excinfo:
                sync_files_and_directories.__wrapped__(
                    connection,
                    "/remote/reports",
                    tmp_path,
                    exclude_patterns=[],
                    sid="tab-1",
                )

        assert excinfo.value is stamp_error
        statuses = [call.args[0].status for call in emit_status.call_args_list]
        assert FileStatus.FINISHED not in statuses
        terminal, sid = emit_status.call_args_list[-1].args
        assert sid == "tab-1"
        assert terminal.status == FileStatus.FAILED
        assert terminal.finished_files == 2
        assert terminal.number_of_files == 2
        assert terminal.bytes_transferred == 30


class _Interrupted(BaseException):
    """Stands in for what `except Exception` lets past: a gevent `Timeout`, a
    `GreenletExit` or `KeyboardInterrupt` ending the request mid-download."""


def _second_download_raises(error):
    def download(_conn, remote_file, _local_file):
        if remote_file.endswith("b.txt"):
            raise error

    return download


@pytest.mark.parametrize(
    "download, stamp, raised",
    [
        (_second_download_raises(SSHException("reset")), None, SSHException),
        (_second_download_raises(RuntimeError("io")), None, RemoteConnectionException),
        (None, OSError(28, "No space left on device"), OSError),
        (_second_download_raises(_Interrupted()), None, _Interrupted),
    ],
    ids=["fatal SSH error", "a download failed", "stamp failed", "interrupted"],
)
def test_every_failed_sync_after_started_ends_with_exactly_one_failed(
    app, tmp_path, connection, download, stamp, raised
):
    """Once STARTED has opened the overlay, however the sync ends without FINISHED
    it must send one FAILED, last, or a DOWNLOADING the debounce queued can land
    after the client has cleared the overlay and reopen it."""
    files = [("/remote/reports/a.txt", 10), ("/remote/reports/b.txt", 20)]

    with (
        app.app_context(),
        patch(
            "ttnn_visualizer.sftp_operations.get_remote_file_list",
            return_value=files,
        ),
        patch(
            "ttnn_visualizer.sftp_operations.get_remote_directory_list",
            return_value=["/remote/reports"],
        ),
        patch(
            "ttnn_visualizer.sftp_operations.download_single_file_sftp",
            side_effect=download,
        ),
        patch("ttnn_visualizer.sftp_operations.update_last_synced", side_effect=stamp),
        patch("ttnn_visualizer.sftp_operations.emit_file_status") as emit_status,
    ):
        with pytest.raises(raised):
            sync_files_and_directories.__wrapped__(
                connection,
                "/remote/reports",
                tmp_path,
                exclude_patterns=[],
                sid="tab-1",
            )

    statuses = [call.args[0].status for call in emit_status.call_args_list]
    assert statuses[0] == FileStatus.STARTED
    assert statuses.count(FileStatus.FAILED) == 1
    assert FileStatus.FINISHED not in statuses
    terminal, sid = emit_status.call_args_list[-1].args
    assert (terminal.status, sid) == (FileStatus.FAILED, "tab-1")


def _find_exits(stdout: bytes, stderr: str = "", exit_code: int = 0) -> list[str]:
    """An argv standing in for ssh running `find`: it prints, may complain, and exits.

    A real process rather than a mocked `subprocess.run`, which returns whatever it is
    given whether or not the caller passed `check=True`, so these tests exercise how
    the listings read a real exit code, stdout and stderr.
    """
    script = (
        "import sys; "
        f"sys.stdout.buffer.write(bytes.fromhex({stdout.hex()!r})); "
        f"sys.stderr.write({stderr!r}); "
        f"sys.exit({exit_code})"
    )
    return [sys.executable, "-c", script]


class TestRemoteListingsAreReadAsUtf8:
    """Names are checked as characters, so a backslash byte must decode as a backslash.

    0x83 0x5C is one harmless-looking character in Shift-JIS, and in UTF-8 an invalid
    byte followed by a backslash.
    """

    _SHIFT_JIS_SO = b"\x83\x5c"

    def test_the_file_listing_keeps_a_backslash_byte_and_survives_a_bad_name(
        self, connection
    ):
        raw = (
            b"5\t/remote/reports/" + self._SHIFT_JIS_SO + b"'x\x00"
            b"7\t/remote/reports/db.sqlite\x00"
        )
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv", return_value=_find_exits(raw)
        ):
            entries = get_remote_file_list(connection, "/remote/reports")

        assert entries == [
            ("/remote/reports/\udc83\\'x", 5),
            ("/remote/reports/db.sqlite", 7),
        ]

    def test_the_directory_listing_keeps_a_backslash_byte(self, connection):
        raw = b"/remote/reports\n/remote/reports/" + self._SHIFT_JIS_SO + b"\n"
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv", return_value=_find_exits(raw)
        ):
            directories = get_remote_directory_list(connection, "/remote/reports")

        assert directories == ["/remote/reports", "/remote/reports/\udc83\\"]

    @pytest.mark.parametrize(
        "list_remote",
        [
            get_remote_file_list,
            _get_remote_file_list_without_sizes,
            get_remote_directory_list,
        ],
    )
    def test_no_listing_is_decoded_in_the_locale_encoding(
        self, connection, list_remote
    ):
        completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch(
            "ttnn_visualizer.sftp_operations.subprocess.run", return_value=completed
        ) as run:
            list_remote(connection, "/remote/reports", [])

        assert run.call_args.kwargs["encoding"] == "utf-8"
        assert run.call_args.kwargs["errors"] == "surrogateescape"


class TestReportSearchLeavesOutNonUtf8Names:
    """A report folder whose name is not UTF-8 is left out of the listing.

    Replaced, it would list as the newest report on every refresh, two folders differing
    only in those bytes would list as one name, and syncing it would fetch whatever
    folder really bears the replaced name.
    """

    def test_a_latin1_name_is_left_out_and_its_siblings_listed(
        self, connection, caplog
    ):
        listed = b"/remote/reports/b\xfcro\n/remote/reports/good\n"
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(listed),
        ):
            search = find_folders_by_files(connection, "/remote/reports", ["db.sqlite"])

        assert search.folders == ["/remote/reports/good"]
        assert search.root_state is RemoteSearchRootState.PRESENT
        assert "Left out 1 folder(s) under /remote/reports" in caplog.text
        assert "\ufffd" not in caplog.text

    def test_a_name_really_holding_the_replacement_character_is_not_doubled(
        self, connection
    ):
        """Valid UTF-8 naming U+FFFD is listed once, not again for its Latin-1 twin."""
        listed = b"/remote/reports/b\xfcro\n" + "/remote/reports/b\ufffdro\n".encode()
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(listed),
        ):
            search = find_folders_by_files(connection, "/remote/reports", ["db.sqlite"])

        assert search.folders == ["/remote/reports/b\ufffdro"]

    def test_only_non_utf8_names_list_nothing_rather_than_failing(self, connection):
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(b"/remote/reports/b\xfcro\n"),
        ):
            search = find_folders_by_files(connection, "/remote/reports", ["db.sqlite"])

        assert search.folders == []
        assert search.root_state is RemoteSearchRootState.PRESENT


# Under the 255 bytes one name may be, and far over an sftp batch line once quoted.
_APOSTROPHES = "'" * 250


class TestRemoteListingsKeepWhatFindPrinted:
    """`find` exits 1 for any subfolder it cannot read, after printing the rest.

    Discarding the whole listing for that made a single unreadable folder on a shared
    machine fail the sync of everything readable beside it.
    """

    _DENIED = "find: '/remote/reports/private': Permission denied\n"

    def test_the_file_listing_keeps_the_files_it_printed(self, connection, caplog):
        listed = b"7\t/remote/reports/db.sqlite\x0012\t/remote/reports/config.json\x00"
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(listed, self._DENIED, 1),
        ):
            with caplog.at_level(logging.WARNING):
                entries = get_remote_file_list(connection, "/remote/reports")

        assert entries == [
            ("/remote/reports/db.sqlite", 7),
            ("/remote/reports/config.json", 12),
        ]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("Permission denied" in r.getMessage() for r in warnings)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_the_size_less_file_listing_keeps_the_files_it_printed(
        self, connection, caplog
    ):
        listed = b"/remote/reports/db.sqlite\x00/remote/reports/config.json\x00"
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(listed, self._DENIED, 1),
        ):
            with caplog.at_level(logging.WARNING):
                entries = _get_remote_file_list_without_sizes(
                    connection, "/remote/reports", exclude_patterns=[]
                )

        assert entries == [
            ("/remote/reports/db.sqlite", 0),
            ("/remote/reports/config.json", 0),
        ]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("Permission denied" in r.getMessage() for r in warnings)
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_the_directory_listing_keeps_the_directories_it_printed(
        self, connection, caplog
    ):
        # GNU `find` prints an unreadable folder before failing to read inside it.
        listed = b"/remote/reports\n/remote/reports/a\n/remote/reports/private\n"
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(listed, self._DENIED, 1),
        ):
            with caplog.at_level(logging.WARNING):
                directories = get_remote_directory_list(connection, "/remote/reports")

        assert directories == [
            "/remote/reports",
            "/remote/reports/a",
            "/remote/reports/private",
        ]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("Permission denied" in r.getMessage() for r in warnings)

    def test_the_directory_listing_keeps_a_root_whose_only_subfolder_is_unreadable(
        self, connection, caplog
    ):
        """The fewest directories a readable root with an unreadable folder can print."""
        listed = b"/remote/reports\n/remote/reports/private\n"
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(listed, self._DENIED, 1),
        ):
            with caplog.at_level(logging.WARNING):
                directories = get_remote_directory_list(connection, "/remote/reports")

        assert directories == ["/remote/reports", "/remote/reports/private"]
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.parametrize("root", ["/remote/reports", "/remote/reports/"])
    @pytest.mark.parametrize(
        "denied",
        [
            "find: '/remote/reports/private': Permission denied\n",
            # Names inside the root may start with what closes the root's own
            # error elsewhere.
            "find: /remote/reports/:private: Permission denied\n",
            "find: /remote/reports/'private: Permission denied\n",
            "find: '/remote/reports/\\'private': Permission denied\n",
        ],
        ids=["gnu", "leading-colon", "leading-quote", "gnu-escaped-quote"],
    )
    def test_the_directory_listing_keeps_a_root_whose_only_subfolder_was_skipped(
        self, connection, root, denied
    ):
        """`find` printed the root alone, but an error inside it shows it was read."""
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(f"{root}\n".encode(), denied, 1),
        ):
            directories = get_remote_directory_list(connection, root)

        assert directories == [root]

    @pytest.mark.parametrize(
        "denied",
        [
            "find: '/remote/reports/': Permission denied\n",
            "find: /remote/reports/: Permission denied\n",
            "bfs: error: /remote/reports/: Permission denied.\n",
            "find: „/remote/reports/“: Keine Berechtigung\n",
            "find: « /remote/reports/ »: Permission non accordée\n",
            "find: 「/remote/reports/」: 許可がありません\n",
        ],
        ids=["gnu", "bsd", "bfs", "german", "french", "japanese"],
    )
    def test_a_trailing_slash_does_not_make_the_root_its_own_subfolder(
        self, connection, denied
    ):
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(b"/remote/reports/\n", denied, 1),
        ):
            directories = get_remote_directory_list(connection, "/remote/reports/")

        assert directories == []

    def test_the_directory_listing_keeps_a_root_with_no_subfolders(self, connection):
        """Only a failed run printing the root alone means the root was not read."""
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(b"/remote/reports\n"),
        ):
            directories = get_remote_directory_list(connection, "/remote/reports")

        assert directories == ["/remote/reports"]

    def test_an_excluded_subfolder_still_shows_the_root_was_read(self, connection):
        listed = b"/remote/reports\n/remote/reports/tensors\n"
        # Naming no path, so the count alone keeps the root.
        failed = "find: fts_read: Input/output error\n"
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(listed, failed, 1),
        ):
            directories = get_remote_directory_list(
                connection, "/remote/reports", exclude_patterns=["/tensors"]
            )

        assert directories == ["/remote/reports"]

    @pytest.mark.parametrize(
        "listed, stderr",
        [
            # GNU `find` prints the root it then cannot read.
            (b"/remote/reports\n", "find: '/remote/reports': Permission denied\n"),
            # BSD `find` does not.
            (b"", "find: /remote/reports: Permission denied\n"),
            (b"", "find: '/remote/reports': No such file or directory\n"),
        ],
    )
    def test_the_directory_listing_still_fails_when_the_root_cannot_be_listed(
        self, connection, caplog, listed, stderr
    ):
        """An empty directory list is how the sync knows the folder could not be read."""
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(listed, stderr, 1),
        ):
            with caplog.at_level(logging.WARNING):
                directories = get_remote_directory_list(connection, "/remote/reports")

        assert directories == []
        assert any(
            r.levelno == logging.ERROR and stderr.strip() in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.parametrize(
        "list_remote",
        [
            get_remote_file_list,
            get_remote_directory_list,
            lambda connection, folder: _get_remote_file_list_without_sizes(
                connection, folder, exclude_patterns=[]
            ),
        ],
    )
    def test_an_ssh_failure_is_still_an_error(self, connection, list_remote):
        """Exit 255 is ssh's own, so nothing printed before it is a listing."""
        with patch(
            "ttnn_visualizer.sftp_operations._ssh_argv",
            return_value=_find_exits(
                b"/remote/reports\n",
                "ssh: connect to host example.test port 22: Connection refused\n",
                255,
            ),
        ):
            with pytest.raises(NoValidConnectionsError):
                list_remote(connection, "/remote/reports")

    def test_a_sync_fetches_the_readable_files_beside_an_unreadable_folder(
        self, app, connection, tmp_path
    ):
        def listing(_connection, command):
            if "-type d" in str(command):
                return _find_exits(
                    b"/remote/reports\n/remote/reports/private\n", self._DENIED, 1
                )
            return _find_exits(b"7\t/remote/reports/db.sqlite\x00", self._DENIED, 1)

        with (
            app.app_context(),
            patch("ttnn_visualizer.sftp_operations._ssh_argv", side_effect=listing),
            patch(
                "ttnn_visualizer.sftp_operations.download_single_file_sftp"
            ) as download,
            patch("ttnn_visualizer.sftp_operations.update_last_synced") as last_synced,
            patch("ttnn_visualizer.sftp_operations.emit_file_status") as emit_status,
        ):
            sync_files_and_directories(
                connection, "/remote/reports", tmp_path, exclude_patterns=[]
            )

        assert [call.args[1] for call in download.call_args_list] == [
            "/remote/reports/db.sqlite"
        ]
        assert (tmp_path / "private").is_dir()
        last_synced.assert_called_once_with(tmp_path)
        assert emit_status.call_args_list[-1][0][0].status == FileStatus.FINISHED


class TestSyncFailsWhenNoFileCouldBeListed:
    """Every file under folders `find` could not read: dev's 422, not an empty sync."""

    _DENIED = TestRemoteListingsKeepWhatFindPrinted._DENIED

    def test_a_readable_root_holding_only_an_unreadable_folder_fails_the_sync(
        self, app, connection, tmp_path
    ):
        def listing(_connection, command):
            if "-type d" in str(command):
                return _find_exits(
                    b"/remote/reports\n/remote/reports/private\n", self._DENIED, 1
                )
            return _find_exits(b"", self._DENIED, 1)

        with (
            app.app_context(),
            patch("ttnn_visualizer.sftp_operations._ssh_argv", side_effect=listing),
            patch("ttnn_visualizer.sftp_operations.update_last_synced") as last_synced,
            patch("ttnn_visualizer.sftp_operations.emit_file_status"),
        ):
            with pytest.raises(RemoteConnectionException) as excinfo:
                sync_files_and_directories(
                    connection, "/remote/reports", tmp_path, exclude_patterns=[]
                )

        assert excinfo.value.http_status == HTTPStatus.UNPROCESSABLE_ENTITY
        last_synced.assert_not_called()
        assert not (tmp_path / "private").exists()


class TestSyncRefusesUnsafeListedPaths:
    """The listing is the remote host's word; whoever can write there picks the names."""

    def _sync(self, app, destination, connection, files, directories):
        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list",
                return_value=files,
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=directories,
            ),
            patch(
                "ttnn_visualizer.sftp_operations.download_single_file_sftp"
            ) as download,
            patch("ttnn_visualizer.sftp_operations.update_last_synced") as last_synced,
            patch("ttnn_visualizer.sftp_operations.emit_file_status") as emit_status,
        ):
            # Kept for a test whose sync raises, and so returns nothing.
            self.last_synced = last_synced
            self.emit_status = emit_status
            sync_files_and_directories(
                connection, "/remote/reports", destination, exclude_patterns=[]
            )
        return download, emit_status

    @pytest.mark.parametrize(
        "unsafe_file",
        [
            # `relative_to` is lexical, so this one counts as under the base.
            "/remote/reports/../../../outside/planted",
            "/remote/elsewhere/planted",
            # A second sftp batch line, run in a local shell.
            "/remote/reports/x\n!touch pwned",
            # sftp reads the backslash as escaping the quote; a shell does not.
            "/remote/reports/x\\'\" !touch pwned",
            "/remote/reports/back\\slash",
            # Quoted, each apostrophe is five bytes: a line sftp would read in pieces.
            f"/remote/reports/{_APOSTROPHES}",
            # Stays inside the folder, so only the `..` rule refuses it.
            "/remote/reports/a/../b",
            # Not UTF-8 on the remote host: the listing decodes the byte to a surrogate.
            "/remote/reports/\udc83x",
        ],
    )
    def test_an_unsafe_listed_file_is_skipped_and_the_rest_still_sync(
        self, app, tmp_path, connection, unsafe_file
    ):
        destination = tmp_path / "destination"
        safe_file = "/remote/reports/sub/db.sqlite"

        download, emit_status = self._sync(
            app,
            destination,
            connection,
            [(unsafe_file, 10), (safe_file, 20)],
            ["/remote/reports"],
        )

        download.assert_called_once_with(
            connection, safe_file, destination / "sub" / "db.sqlite"
        )
        # Not counted as a file the sync failed to fetch.
        terminal = emit_status.call_args_list[-1][0][0]
        assert terminal.status == FileStatus.FINISHED
        assert terminal.number_of_files == 1
        assert terminal.bytes_total == 20

    @pytest.mark.parametrize(
        "unsafe_directory",
        [
            "/remote/reports/../../outside",
            "/remote/elsewhere",
            "/remote/reports/x\n!touch pwned",
            "/remote/reports/back\\slash",
            f"/remote/reports/{_APOSTROPHES}",
            "/remote/reports/a/../b",
            "/remote/reports/\udc83x",
        ],
    )
    def test_an_unsafe_listed_directory_is_not_created(
        self, app, tmp_path, connection, unsafe_directory
    ):
        destination = tmp_path / "destination"

        self._sync(
            app,
            destination,
            connection,
            [],
            ["/remote/reports", "/remote/reports/kept", unsafe_directory],
        )

        assert (destination / "kept").is_dir()
        assert sorted(path.name for path in tmp_path.iterdir()) == ["destination"]
        assert sorted(path.name for path in destination.iterdir()) == ["kept"]

    def test_a_listed_path_through_a_local_symlink_loop_is_skipped(
        self, app, tmp_path, connection
    ):
        """Before Python 3.13 `resolve` raises RuntimeError on a loop, not ValueError."""
        destination = tmp_path / "destination"
        destination.mkdir()
        (destination / "loop").symlink_to(destination / "loop")
        safe_file = "/remote/reports/db.sqlite"

        download, _ = self._sync(
            app,
            destination,
            connection,
            [("/remote/reports/loop/planted", 10), (safe_file, 20)],
            ["/remote/reports", "/remote/reports/loop/sub"],
        )

        download.assert_called_once_with(
            connection, safe_file, destination / "db.sqlite"
        )

    def test_a_listed_directory_under_a_local_symlink_is_not_created(
        self, app, tmp_path, connection
    ):
        destination = tmp_path / "destination"
        destination.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (destination / "link").symlink_to(outside)

        self._sync(
            app,
            destination,
            connection,
            [],
            ["/remote/reports", "/remote/reports/link/planted"],
        )

        assert list(outside.iterdir()) == []

    def test_a_folder_this_machine_cannot_create_does_not_end_the_sync(
        self, app, tmp_path, connection, caplog
    ):
        destination = tmp_path / "destination"
        destination.mkdir()
        (destination / "taken").write_text("a file where the folder would go")
        safe_file = "/remote/reports/sub/db.sqlite"

        with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.sftp_operations"):
            download, _ = self._sync(
                app,
                destination,
                connection,
                [(safe_file, 20)],
                ["/remote/reports", "/remote/reports/taken", "/remote/reports/sub"],
            )

        download.assert_called_once_with(
            connection, safe_file, destination / "sub" / "db.sqlite"
        )
        assert "Could not create" in caplog.text

    def test_a_sync_whose_every_file_is_refused_fails_and_is_not_stamped_as_synced(
        self, app, tmp_path, connection
    ):
        """A backslash in the folder the user chose refuses everything under it."""
        with pytest.raises(RemoteConnectionException) as raised:
            self._sync(
                app,
                tmp_path / "destination",
                connection,
                [("/remote/reports/x\n!touch pwned", 10), ("/remote/elsewhere/y", 20)],
                ["/remote/reports"],
            )

        assert raised.value.http_status == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "none of the 2 file(s)" in raised.value.message
        self.last_synced.assert_not_called()
        statuses = [call[0][0].status for call in self.emit_status.call_args_list]
        assert statuses == [FileStatus.FAILED]

    def test_a_folder_with_no_files_at_all_still_syncs(self, app, tmp_path, connection):
        """Empty is not refused: only files that were listed and all turned away fail."""
        download, _ = self._sync(
            app, tmp_path / "destination", connection, [], ["/remote/reports"]
        )

        download.assert_not_called()
        self.last_synced.assert_called_once()

    def test_a_skip_is_logged_once_with_its_reason_and_the_name_escaped(
        self, app, tmp_path, connection, caplog
    ):
        with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.sftp_operations"):
            self._sync(
                app,
                tmp_path / "destination",
                connection,
                [
                    ("/remote/reports/x\n!touch pwned", 10),
                    ("/remote/reports/db.sqlite", 20),
                ],
                ["/remote/reports", "/remote/reports/back\\slash"],
            )

        skips = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("Skipping unsafe")
        ]
        assert len(skips) == 2
        directory_skip, file_skip = skips
        assert "backslash in a remote sftp path" in directory_skip
        assert "control character" in file_skip
        # A raw newline in a log line would let a remote name forge a log entry.
        assert "\n" not in file_skip
        assert "\\n" in file_skip

    def test_a_listed_file_under_a_local_symlink_out_of_the_destination_is_skipped(
        self, app, tmp_path, connection
    ):
        destination = tmp_path / "destination"
        destination.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (destination / "link").symlink_to(outside)

        download, _ = self._sync(
            app,
            destination,
            connection,
            [("/remote/reports/link/planted", 10), ("/remote/reports/db.sqlite", 20)],
            ["/remote/reports"],
        )

        download.assert_called_once_with(
            connection, "/remote/reports/db.sqlite", destination / "db.sqlite"
        )
        assert list(outside.iterdir()) == []


class TestSyncReplacesAnEarlierCopysSideFiles:
    """A re-sync overwrites what the remote lists and never removed the rest, so a
    `-journal` or `-wal` from the first sync outlived the database it belonged to."""

    def _sync(self, app, destination, connection, files):
        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list",
                return_value=files,
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=["/remote/reports"],
            ),
            patch(
                "ttnn_visualizer.sftp_operations.download_single_file_sftp",
                return_value=SyncMethod.SFTP,
            ),
            patch("ttnn_visualizer.sftp_operations.update_last_synced"),
            patch("ttnn_visualizer.sftp_operations.emit_file_status"),
        ):
            sync_files_and_directories(
                connection, "/remote/reports", destination, exclude_patterns=[]
            )

    @pytest.fixture
    def earlier_sync(self, tmp_path):
        destination = tmp_path / "destination"
        destination.mkdir()
        for name in (
            "db.sqlite",
            "db.sqlite-journal",
            "db.sqlite-wal",
            "db.sqlite-shm",
        ):
            (destination / name).write_bytes(b"from the first sync")
        return destination

    def test_side_files_the_remote_no_longer_lists_are_removed(
        self, app, connection, earlier_sync
    ):
        self._sync(app, earlier_sync, connection, [("/remote/reports/db.sqlite", 10)])

        assert [path.name for path in earlier_sync.iterdir()] == ["db.sqlite"]

    def test_a_side_file_the_remote_still_lists_is_kept(
        self, app, connection, earlier_sync
    ):
        self._sync(
            app,
            earlier_sync,
            connection,
            [
                ("/remote/reports/db.sqlite", 10),
                ("/remote/reports/db.sqlite-wal", 10),
            ],
        )

        assert sorted(path.name for path in earlier_sync.iterdir()) == [
            "db.sqlite",
            "db.sqlite-wal",
        ]

    def test_nothing_is_removed_beside_a_file_that_failed_to_download(
        self, app, connection, earlier_sync
    ):
        """The earlier copy is still the one on disk, and its side files are its own."""
        with (
            app.app_context(),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list",
                return_value=[("/remote/reports/db.sqlite", 10)],
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=["/remote/reports"],
            ),
            patch(
                "ttnn_visualizer.sftp_operations.download_single_file_sftp",
                side_effect=RuntimeError("connection dropped"),
            ),
            patch("ttnn_visualizer.sftp_operations.update_last_synced"),
            patch("ttnn_visualizer.sftp_operations.emit_file_status"),
            pytest.raises(RemoteConnectionException),
        ):
            sync_files_and_directories(
                connection, "/remote/reports", earlier_sync, exclude_patterns=[]
            )

        assert len(list(earlier_sync.iterdir())) == 4


class TestSyncFilesAndDirectoriesSyncMethod:
    """The reported sync method must reflect *this* run's transport, not the
    process-global fallback cache (which is keyed by user@host:port and can hold
    a stale entry from a prior run against the same endpoint).
    """

    @pytest.fixture(autouse=True)
    def clear_sftp_subsystem_cache(self):
        _sftp_subsystem_unavailable.clear()
        yield
        _sftp_subsystem_unavailable.clear()

    @staticmethod
    def _patches(connection, files, download_side_effect=None, download_return=None):
        download_kwargs = {}
        if download_side_effect is not None:
            download_kwargs["side_effect"] = download_side_effect
        else:
            download_kwargs["return_value"] = download_return
        return (
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_file_list",
                return_value=files,
            ),
            patch(
                "ttnn_visualizer.sftp_operations.get_remote_directory_list",
                return_value=["/remote/reports"],
            ),
            patch(
                "ttnn_visualizer.sftp_operations.download_single_file_sftp",
                **download_kwargs,
            ),
            patch("ttnn_visualizer.sftp_operations.update_last_synced"),
            patch("ttnn_visualizer.sftp_operations.emit_file_status"),
        )

    def test_returns_sftp_despite_stale_global_scp_entry_for_other_host(
        self, app, tmp_path, connection
    ):
        # A different host fell back to scp earlier in the process lifetime.
        _sftp_subsystem_unavailable.add(("user", "other.test", 45985))
        files = [("/remote/reports/a.txt", 10)]
        list_patch, dir_patch, dl_patch, _, _ = self._patches(
            connection, files, download_return=SyncMethod.SFTP
        )
        with app.app_context(), list_patch, dir_patch, dl_patch:
            result = sync_files_and_directories(
                connection, "/remote/reports", tmp_path, exclude_patterns=[]
            )
        assert result == SyncMethod.SFTP

    def test_returns_scp_when_any_file_used_fallback(self, app, tmp_path, connection):
        files = [("/remote/reports/a.txt", 10), ("/remote/reports/b.txt", 20)]

        def download_side_effect(_conn, remote_file, _local_file):
            # First file goes over sftp, second triggers the scp fallback.
            return SyncMethod.SCP if remote_file.endswith("b.txt") else SyncMethod.SFTP

        list_patch, dir_patch, dl_patch, _, _ = self._patches(
            connection, files, download_side_effect=download_side_effect
        )
        with app.app_context(), list_patch, dir_patch, dl_patch:
            result = sync_files_and_directories(
                connection, "/remote/reports", tmp_path, exclude_patterns=[]
            )
        assert result == SyncMethod.SCP

    def test_incomplete_sync_message_uses_run_method_not_global_cache(
        self, app, tmp_path, connection
    ):
        # Poison the global cache for *this* host so the regression (reading the
        # global instead of the per-run method) would report "via scp".
        _sftp_subsystem_unavailable.add(_remote_transfer_key(connection))
        files = [("/remote/reports/a.txt", 10), ("/remote/reports/b.txt", 20)]

        def download_side_effect(_conn, remote_file, _local_file):
            if remote_file.endswith("b.txt"):
                raise RuntimeError("SFTP transient failure")
            return SyncMethod.SFTP

        list_patch, dir_patch, dl_patch, _, _ = self._patches(
            connection, files, download_side_effect=download_side_effect
        )
        with app.app_context(), list_patch, dir_patch, dl_patch:
            with pytest.raises(RemoteConnectionException) as excinfo:
                sync_files_and_directories(
                    connection, "/remote/reports", tmp_path, exclude_patterns=[]
                )
        assert "via sftp" in excinfo.value.message
        assert "via scp" not in excinfo.value.message
        # The exception carries the per-run method so callers don't have to
        # re-read the (poisoned) global cache.
        assert excinfo.value.sync_method == SyncMethod.SFTP.value


class TestGetRemoteFileListWithoutSizes:
    def test_returns_paths_with_zero_size(self, connection):
        stdout = "/remote/a.txt\x00/remote/b.txt\x00"
        with patch("subprocess.run", return_value=_completed(stdout)):
            result = _get_remote_file_list_without_sizes(
                connection, "/remote", exclude_patterns=[]
            )
        assert result == [("/remote/a.txt", 0), ("/remote/b.txt", 0)]

    def test_applies_exclude_patterns(self, connection):
        stdout = "/remote/keep.txt\x00/remote/tensors/skip.bin\x00"
        with patch("subprocess.run", return_value=_completed(stdout)):
            result = _get_remote_file_list_without_sizes(
                connection, "/remote", exclude_patterns=["/tensors"]
            )
        assert result == [("/remote/keep.txt", 0)]

    def test_a_name_holding_a_newline_stays_one_path(self, connection):
        stdout = "/remote/line\nbreak.txt\x00/remote/b.txt\x00"
        with patch("subprocess.run", return_value=_completed(stdout)) as run:
            result = _get_remote_file_list_without_sizes(
                connection, "/remote", exclude_patterns=[]
            )
        assert result == [("/remote/line\nbreak.txt", 0), ("/remote/b.txt", 0)]
        assert _remote_shell_command_from_run(run).endswith("-print0")

    def test_timeout_fails_the_listing(self, connection):
        with patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=5),
        ):
            result = _get_remote_file_list_without_sizes(
                connection, "/remote", exclude_patterns=[]
            )
        assert result is None

    def test_a_failure_printing_no_file_fails_the_listing(self, connection):
        """Not a folder holding no files, which would sync as an empty folder."""
        denied = _completed(
            "", returncode=1, stderr="find: /remote/private: Permission denied"
        )
        with patch("subprocess.run", return_value=denied):
            result = _get_remote_file_list_without_sizes(
                connection, "/remote", exclude_patterns=[]
            )
        assert result is None


class TestPortableRemoteMtimes:
    """Remote times are read with whichever `stat` the remote has.

    GNU `stat -c %Y` and BSD/macOS `stat -f %m` reject each other's flags. Without
    the fallback, a non-GNU remote gives every report the same time.
    """

    _real_run = staticmethod(subprocess.run)

    # Stand-ins for each flavour, so both branches run on any OS. The GNU one
    # answers `-f` as GNU does, over several lines, so a command that reached it
    # for an unreadable path would shift every time after that path.
    _GNU_STAT = """#!/bin/sh
if [ "$1" != "-c" ]; then printf '  File: "%s"\\n    ID: 0\\n' "$3"; exit 0; fi
case "$3" in /) echo 1 ;; */older) echo 1000 ;; */newer) echo 2000 ;; *) exit 1 ;; esac
"""
    _BSD_STAT = """#!/bin/sh
if [ "$1" != "-f" ]; then echo "stat: illegal option -- c" >&2; exit 1; fi
case "$3" in */older) echo 1000 ;; */newer) echo 2000 ;; *) exit 1 ;; esac
"""

    def _run_locally(self, cmd, *args, env=None, cwd=None, **kwargs):
        """Run the remote command through this machine's shell and `stat`, which is
        GNU on CI and BSD on a Mac."""
        return self._real_run(
            ["sh", "-c", cmd[-1]], capture_output=True, text=True, env=env, cwd=cwd
        )

    def _mtimes_with_stat(self, connection, tmp_path, script: str) -> list:
        shim_dir = tmp_path / "bin"
        shim_dir.mkdir()
        shim = shim_dir / "stat"
        shim.write_text(script)
        shim.chmod(0o755)
        env = {**os.environ, "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}"}

        with patch(
            "subprocess.run",
            side_effect=lambda cmd, *a, **k: self._run_locally(cmd, env=env),
        ):
            return _remote_directory_mtimes(
                connection, ["/r/older", "/r/missing", "/r/newer"]
            )

    def test_times_come_back_aligned_with_the_paths(self, connection, tmp_path):
        older = tmp_path / "older"
        newer = tmp_path / "o'brien; touch pwned"
        newest = tmp_path / "$(touch substituted)"
        for path, mtime in ((older, 1_000), (newer, 2_000), (newest, 3_000)):
            path.mkdir()
            os.utime(path, (mtime, mtime))

        # Run in `tmp_path`, where an injected relative `touch` would land.
        with patch(
            "subprocess.run",
            side_effect=lambda cmd, *a, **k: self._run_locally(cmd, cwd=tmp_path),
        ):
            mtimes = _remote_directory_mtimes(
                connection,
                [str(older), str(tmp_path / "missing"), str(newer), str(newest)],
            )

        # A path `stat` cannot read is a blank line, not a shifted result.
        assert mtimes == [1_000, None, 2_000, 3_000]
        assert not (tmp_path / "pwned").exists()
        assert not (tmp_path / "substituted").exists()

    @pytest.mark.parametrize(
        "script", [_GNU_STAT, _BSD_STAT], ids=["gnu-stat", "bsd-stat"]
    )
    def test_each_stat_flavour_answers_aligned_with_the_paths(
        self, connection, tmp_path, script
    ):
        assert self._mtimes_with_stat(connection, tmp_path, script) == [
            1_000,
            None,
            2_000,
        ]

    @pytest.mark.parametrize(
        "stderr, raised",
        [
            (
                "ssh: connect to host example.test port 22: Connection refused",
                NoValidConnectionsError,
            ),
            (
                "user@example.test: Permission denied (publickey).",
                AuthenticationException,
            ),
        ],
        ids=["refused", "authentication"],
    )
    def test_an_ssh_failure_raises_rather_than_reading_no_times(
        self, connection, stderr, raised
    ):
        """Every path reading as unknown would hide that the host never answered."""
        with patch(
            "subprocess.run",
            return_value=_completed("", returncode=255, stderr=stderr),
        ):
            with pytest.raises(raised):
                _remote_directory_mtimes(connection, ["/remote/reports/a"])


class TestProfilerFolderWithoutReadableTime:
    """A profiler config whose time cannot be read still has its name read."""

    _CONFIG_PATH = "/remote/profiler/bert/config.json"

    def _describe(self, connection):
        def run_remote(cmd, *args, **_kwargs):
            remote_cmd = cmd[-1]
            if remote_cmd.startswith("cat"):
                return _completed('{"report_name": "BERT large"}')
            # `test -f` succeeds; the mtime batch prints the blank line of a
            # `stat` that could not answer.
            return _completed("\n")

        with patch("subprocess.run", side_effect=run_remote):
            return get_remote_profiler_folder_from_config_path(
                connection, self._CONFIG_PATH
            )

    def test_the_report_name_still_comes_from_the_config(self, connection):
        folder = self._describe(connection)

        assert folder.reportName == "BERT large"
        assert folder.remotePath == str(Path(self._CONFIG_PATH).parent)

    def test_an_unreadable_time_falls_back_to_now(self, connection):
        with patch("ttnn_visualizer.sftp_operations.time.time", return_value=123.4):
            folder = self._describe(connection)

        assert folder.lastModified == 123


class TestReadRemoteReportLastModified:
    """The time `/remote/sync` hands back must be the one a fresh listing would show."""

    _FOLDER = RemoteReportFolder(
        reportName="bert", remotePath="/remote/reports/bert", lastModified=50
    )

    def _read(self, connection, *, is_profiler, mtimes, config_paths=None):
        with (
            patch(
                "ttnn_visualizer.sftp_operations._remote_directory_mtimes",
                return_value=mtimes,
            ) as read_mtimes,
            patch(
                "ttnn_visualizer.sftp_operations._profiler_config_paths",
                **(
                    {"side_effect": config_paths}
                    if isinstance(config_paths, BaseException)
                    else {"return_value": config_paths}
                ),
            ) as find_configs,
            # Everything remote goes through the two helpers above; a config read
            # (`cat`) or any other round trip would land here.
            patch("subprocess.run", side_effect=AssertionError("unexpected SSH")),
        ):
            value = read_remote_report_last_modified(
                connection, self._FOLDER, is_profiler=is_profiler
            )
        return value, read_mtimes, find_configs

    def test_a_performance_report_is_timed_by_its_folder(self, connection):
        value, read_mtimes, _ = self._read(connection, is_profiler=False, mtimes=[77])

        assert value == 77
        read_mtimes.assert_called_once_with(connection, [self._FOLDER.remotePath])

    def test_an_unreadable_performance_time_keeps_the_sent_one(self, connection):
        value, _, _ = self._read(connection, is_profiler=False, mtimes=[None])

        assert value == self._FOLDER.lastModified

    def test_a_profiler_report_is_timed_by_its_newest_config(self, connection):
        ranked = [
            "/remote/reports/bert/config_0_of_2.json",
            "/remote/reports/bert/config_1_of_2.json",
        ]
        value, read_mtimes, find_configs = self._read(
            connection, is_profiler=True, mtimes=[5, 9], config_paths=ranked
        )

        assert value == 9
        find_configs.assert_called_once_with(
            connection, f"{self._FOLDER.remotePath}/{TEST_CONFIG_FILE}"
        )
        read_mtimes.assert_called_once_with(connection, ranked)

    @pytest.mark.parametrize(
        "config_paths",
        [[], subprocess.CalledProcessError(1, ["ssh"])],
        ids=["no-config", "listing-failed"],
    )
    def test_a_profiler_report_without_a_readable_config_keeps_the_sent_time(
        self, connection, config_paths
    ):
        value, read_mtimes, _ = self._read(
            connection, is_profiler=True, mtimes=[], config_paths=config_paths
        )

        assert value == self._FOLDER.lastModified
        read_mtimes.assert_not_called()


# OpenSSH quotes a config value such as a `HostKeyAlias` on stderr byte for byte,
# escaping it only under the `C` locale. Latin-1 here, as `ssh` writes it for a config
# saved that way.
_NON_UTF8_HOST_KEY_STDERR = (
    b"No ED25519 host key is known for b\xfcro and you have requested strict "
    b"checking.\r\nHost key verification failed.\r\n"
)


def _run_raw_children(monkeypatch, answer):
    """Answer every command from a real child writing the bytes ``answer`` picks.

    ``answer(argv)`` returns ``(stdout, stderr, returncode)``. The real
    `subprocess.run` does the decoding, so each call's own `encoding` and `errors` are
    what is tested: a stub returning `str` would pass whatever they are. Patched
    globally, so `host_key_status`'s own `ssh -G` is answered too, with an empty
    success, leaving the verdict to the failure under test. Returns each call's stderr
    as decoded, so a test can check how it was read whatever the locale.
    """
    real_run = subprocess.run
    decoded_stderr: list = []

    def run(argv, *args, **kwargs):
        stdout, stderr, returncode = (b"", b"", 0) if "-G" in argv else answer(argv)
        child = (
            f"import sys; sys.stdout.buffer.write({stdout!r}); "
            f"sys.stderr.buffer.write({stderr!r}); sys.exit({returncode})"
        )
        try:
            result = real_run([sys.executable, "-c", child], *args, **kwargs)
        except subprocess.CalledProcessError as error:
            decoded_stderr.append(error.stderr)
            raise
        decoded_stderr.append(result.stderr)
        return result

    monkeypatch.setattr(subprocess, "run", run)
    return decoded_stderr


# How the remote listing reads `b\xfcro`: escaped, so a name that is not UTF-8 can be
# left out, then replaced before stderr is used.
_ESCAPED = "b\udcfcro"
# How every other site reads it.
_REPLACED = "b\ufffdro"


def _assert_read_as_replaced(
    decoded_stderr: list, error: BaseException, read_as: str = _REPLACED
) -> None:
    """The byte was read as ``read_as``, and no lone surrogate reaches the message.

    Holds under any locale, unlike "nothing raised": Latin-1 decodes every byte, so a
    locale-dependent decode would pass the other assertions there. ``read_as`` pins
    each site's mode: replaced by default, escaped where the listing needs the names.
    """
    # Every call that read stderr as text, not just one: a site that ran after another
    # on the same stderr could otherwise escape it unnoticed. `known_hosts` reads bytes.
    read_as_text = [
        stderr for stderr in decoded_stderr if isinstance(stderr, str) and stderr
    ]
    assert read_as_text
    assert all(read_as in stderr for stderr in read_as_text)
    assert not any("\udc80" <= character <= "\udcff" for character in str(error))


class TestNonUtf8SshStderr:
    """A host-key failure whose stderr is not UTF-8 still reaches the host-key verdict.

    Each of these captured `ssh` or `scp` output with a strict decode, so the
    `UnicodeDecodeError` escaped before the failure was classified: a 500, or a
    misleading `FileNotFoundError`, instead of the dialog that offers the key.
    """

    @pytest.mark.parametrize(
        ("call", "returncode", "read_as"),
        [
            pytest.param(
                lambda connection, tmp_path: resolve_file_path(
                    connection, "/remote/*.csv"
                ),
                255,
                _REPLACED,
                id="resolve_file_path",
            ),
            pytest.param(
                lambda connection, tmp_path: download_single_file_scp(
                    connection, "/remote/file.csv", tmp_path / "file.csv"
                ),
                # Real `scp` exits 1, not ssh's 255, when its ssh child fails.
                1,
                _REPLACED,
                id="download_single_file_scp",
            ),
            pytest.param(
                lambda connection, tmp_path: (
                    get_remote_profiler_folder_from_config_path(
                        connection, "/remote/report/config_1_of_1.json"
                    )
                ),
                255,
                _REPLACED,
                id="profiler_config_paths",
            ),
            pytest.param(
                lambda connection, tmp_path: _remote_directory_mtimes(
                    connection, ["/remote/report"]
                ),
                255,
                _REPLACED,
                id="_remote_directory_mtimes",
            ),
            pytest.param(
                lambda connection, tmp_path: find_folders_by_files(
                    connection, "/remote", ["db.sqlite"]
                ),
                255,
                _ESCAPED,
                id="find_folders_by_files",
            ),
            pytest.param(
                lambda connection, tmp_path: SSHClient(connection).upload_file(
                    _local_file(tmp_path), "/remote/model.mlir"
                ),
                1,
                _REPLACED,
                id="SSHClient.upload_file",
            ),
        ],
    )
    def test_the_host_key_failure_is_classified(
        self, monkeypatch, connection, tmp_path, call, returncode, read_as
    ):
        decoded_stderr = _run_raw_children(
            monkeypatch, lambda argv: (b"", _NON_UTF8_HOST_KEY_STDERR, returncode)
        )

        with pytest.raises(HostKeyVerificationException) as raised:
            call(connection, tmp_path)

        _assert_read_as_replaced(decoded_stderr, raised.value, read_as)

    def test_reading_the_config_after_it_is_found_is_classified(
        self, monkeypatch, connection
    ):
        """The config exists (`test -f` succeeds), so only the `cat` that reads it fails."""
        config = "/remote/report/config_1_of_1.json"

        def answer(argv):
            if argv[-1].startswith("cat"):
                return b"", _NON_UTF8_HOST_KEY_STDERR, 255
            return b"", b"", 0

        decoded_stderr = _run_raw_children(monkeypatch, answer)

        with pytest.raises(HostKeyVerificationException) as raised:
            get_remote_profiler_folder_from_config_path(connection, config)

        _assert_read_as_replaced(decoded_stderr, raised.value)

    def test_a_message_quoting_stderr_holds_no_surrogate(self, monkeypatch, connection):
        """The other cases' messages never quote stderr, so only this one can show it."""
        decoded_stderr = _run_raw_children(
            monkeypatch,
            lambda argv: (b"", b"Connection closed by b\xfcro port 22\r\n", 255),
        )

        with pytest.raises(SSHException, match="SSH command failed") as raised:
            find_folders_by_files(connection, "/remote", ["db.sqlite"])

        assert _REPLACED in str(raised.value)
        _assert_read_as_replaced(decoded_stderr, raised.value, _ESCAPED)

    def test_an_existence_check_answers_no_rather_than_raising(
        self, monkeypatch, connection
    ):
        _run_raw_children(
            monkeypatch, lambda argv: (b"", _NON_UTF8_HOST_KEY_STDERR, 255)
        )

        assert _remote_file_exists(connection, "/remote/file.csv") is False

    def test_an_scp_failure_other_than_ssh_is_an_upload_error(
        self, monkeypatch, connection, tmp_path
    ):
        """Exit 1 is scp's own failure, logged from the same stderr before raising."""
        decoded_stderr = _run_raw_children(
            monkeypatch, lambda argv: (b"", b"scp: /remote/b\xfcro: No such file\n", 1)
        )

        with pytest.raises(SSHException) as raised:
            SSHClient(connection).upload_file(
                _local_file(tmp_path), "/remote/model.mlir"
            )

        _assert_read_as_replaced(decoded_stderr, raised.value)

    @pytest.mark.parametrize(
        ("call", "expected"),
        [
            pytest.param(
                lambda connection, tmp_path: download_single_file_scp(
                    connection, "/remote/file.csv", tmp_path / "file.csv"
                ),
                RuntimeError,
                id="download_single_file_scp",
            ),
            pytest.param(
                lambda connection, tmp_path: SSHClient(connection).upload_file(
                    _local_file(tmp_path), "/remote/model.mlir"
                ),
                SSHException,
                id="SSHClient.upload_file",
            ),
        ],
    )
    def test_a_remote_name_quoting_the_phrase_is_not_a_host_key_failure(
        self, monkeypatch, connection, tmp_path, call, expected
    ):
        """A remote error is scp's own, even when the name it quotes reads like ssh's.

        Classified as a host-key failure, it would tell the user to remove a pin that is
        still valid.
        """
        _run_raw_children(
            monkeypatch,
            lambda argv: (
                b"",
                b"scp: /remote/Host key verification failed.: Permission denied\n",
                1,
            ),
        )

        with pytest.raises(expected) as raised:
            call(connection, tmp_path)

        assert not isinstance(raised.value, HostKeyVerificationException)


def _local_file(tmp_path: Path) -> str:
    local = tmp_path / "model.mlir"
    local.write_text("x")
    return str(local)
