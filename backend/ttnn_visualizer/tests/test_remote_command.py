# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Pins the quoting contract every remote command depends on.

Each remote command is run by a shell on the remote host, so these are the checks
that stand between a crafted report path and arbitrary remote execution.
"""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from ttnn_visualizer.models import RemoteConnection
from ttnn_visualizer.remote_command import (
    SFTP_BATCH_ENCODING,
    SFTP_BATCH_LINE_MAX_BYTES,
    RemoteCommand,
    remote_arg,
    remote_glob_arg,
    remote_scp_target,
    sftp_batch_arg,
    sftp_get_batch,
)

_APOSTROPHE_PATH = "/remote/o'brien/reports"
_INJECTION_PATH = "/remote/reports; touch /tmp/pwned"


def _connection() -> RemoteConnection:
    return RemoteConnection(
        name="lab",
        username="alice",
        host="work-gpu",
        port=22,
        profilerPath="/reports",
    )


class TestRemoteArg:
    def test_a_quoted_argument_round_trips_as_one_token(self):
        for path in (_APOSTROPHE_PATH, _INJECTION_PATH, "/a path/with spaces"):
            assert shlex.split(f"stat {remote_arg(path)}") == ["stat", path]

    def test_command_substitution_does_not_survive_quoting(self):
        quoted = remote_arg("/remote/$(touch /tmp/pwned)")

        assert quoted.startswith("'")
        assert shlex.split(f"stat {quoted}") == ["stat", "/remote/$(touch /tmp/pwned)"]

    def test_a_trailing_slash_is_preserved(self):
        # `_report_search_command` strips trailing slashes itself because GNU
        # and BSD `find` disagree on the root they echo; normalising here would take
        # that decision away from it.
        assert shlex.split(f"find {remote_arg('/reports/')}") == ["find", "/reports/"]
        assert shlex.split(f"find {remote_arg('//reports')}") == ["find", "//reports"]

    def test_a_path_is_accepted_and_not_normalised_further(self):
        assert shlex.split(f"cat {remote_arg(Path('/a b/c'))}") == ["cat", "/a b/c"]


class TestRemoteGlobArg:
    def test_the_wildcard_stays_expandable_while_the_path_is_quoted(self):
        pattern = "/remote/o'brien/*/config.json"
        quoted = remote_glob_arg(pattern)

        # Quote removal returns the pattern verbatim, so the apostrophe cannot close
        # the quoting early, yet the wildcard is left outside quotes for the shell.
        assert shlex.split(f"ls -1 {quoted}") == ["ls", "-1", pattern]
        assert "'*'" not in quoted

    def test_an_injection_attempt_around_a_wildcard_is_still_quoted(self):
        quoted = remote_glob_arg("/remote/*/; touch /tmp/pwned")

        assert shlex.split(f"ls -1 {quoted}") == [
            "ls",
            "-1",
            "/remote/*/; touch /tmp/pwned",
        ]


class TestRemoteScpTarget:
    def test_only_the_path_half_is_quoted(self):
        target = remote_scp_target(_connection(), _APOSTROPHE_PATH)

        # scp splits on the first colon locally, so user@host must stay bare while
        # the path is quoted for the shell that expands it under `-O`.
        assert target.startswith("alice@work-gpu:")
        path_half = target.split(":", 1)[1]
        assert shlex.split(path_half) == [_APOSTROPHE_PATH]

    def test_an_injection_attempt_in_the_path_is_quoted(self):
        target = remote_scp_target(_connection(), _INJECTION_PATH)

        assert shlex.split(target.split(":", 1)[1]) == [_INJECTION_PATH]


class TestRemoteCommand:
    def test_of_quotes_every_argument(self):
        command = RemoteCommand.of("stat", "-c", "%Y", _INJECTION_PATH)

        assert shlex.split(str(command)) == ["stat", "-c", "%Y", _INJECTION_PATH]

    def test_of_leaves_already_safe_tokens_unquoted(self):
        # Keeps commands readable in debug logs, and lets flags be passed positionally.
        assert str(RemoteCommand.of("stat", "-c", "%Y", "/reports")) == (
            "stat -c %Y /reports"
        )

    def test_of_supports_a_program_with_no_arguments(self):
        assert str(RemoteCommand.of("hostname")) == "hostname"

    def test_a_nested_script_is_quoted_as_a_single_argument(self):
        # `bash -lc <script>` is how multi-statement remote work is sent, and the
        # script has to arrive as one argv element.
        script = "find /reports -name 'config_*.json' -print"
        command = RemoteCommand.of("bash", "-lc", script)

        assert shlex.split(str(command)) == ["bash", "-lc", script]

    def test_from_shell_fragment_is_passed_through_verbatim(self):
        fragment = f"stat -c %Y {remote_arg(_INJECTION_PATH)} 2>/dev/null || echo"

        assert str(RemoteCommand.from_shell_fragment(fragment)) == fragment


# Where OpenSSH installs the server half: macOS, Debian and Ubuntu, Fedora and RHEL.
_SFTP_SERVER_PATHS = (
    "/usr/libexec/sftp-server",
    "/usr/lib/openssh/sftp-server",
    "/usr/libexec/openssh/sftp-server",
)
_SFTP_SERVER = next((path for path in _SFTP_SERVER_PATHS if Path(path).is_file()), None)
_SFTP_IS_MISSING = shutil.which("sftp") is None or _SFTP_SERVER is None
# sftp reads a batch line through a buffer of this size, one byte of it a terminator.
_SFTP_LINE_BUFFER_BYTES = 2048


def _run_sftp_batch(batch: str, working: Path) -> subprocess.CompletedProcess:
    """`sftp -D` talks to a local sftp-server over a pipe: no network, no host."""
    return subprocess.run(
        ["sftp", "-D", str(_SFTP_SERVER), "-b", "-"],
        input=batch,
        capture_output=True,
        text=True,
        encoding=SFTP_BATCH_ENCODING,
        errors="replace",
        cwd=working,
        timeout=30,
    )


# Each of these once reached an sftp batch quoted only for a shell.
_NAMES_A_BATCH_CANNOT_CARRY = (
    # A second batch line, which sftp runs in a local shell.
    "x\n!touch pwned",
    "x\r!touch pwned",
    "tab\there",
    # sftp unescapes a backslash-quote inside single quotes; a shell does not.
    "x\\'\" !touch pwned",
    "trailing\\",
)


class TestSftpBatchArg:
    @pytest.mark.parametrize("name", _NAMES_A_BATCH_CANNOT_CARRY)
    def test_a_name_sftp_would_misparse_is_refused(self, name):
        with pytest.raises(ValueError):
            sftp_batch_arg(f"/remote/reports/{name}")

    def test_a_name_that_is_not_utf8_is_refused(self):
        """How a listing decodes bytes that were not UTF-8 on the remote host."""
        with pytest.raises(ValueError, match="not UTF-8"):
            sftp_batch_arg("/remote/reports/\udc83x")

    def test_an_ordinary_name_is_quoted_as_one_token(self):
        for path in (_APOSTROPHE_PATH, _INJECTION_PATH, "/a path/with spaces"):
            assert shlex.split(f"get {sftp_batch_arg(path)}") == ["get", path]

    def test_a_path_object_is_accepted(self):
        assert sftp_batch_arg(Path("/local/report/db.sqlite")) == (
            "/local/report/db.sqlite"
        )


class TestSftpGetBatch:
    def test_the_batch_is_one_get_line_and_a_quit(self):
        batch = sftp_get_batch(
            "/remote/o'brien/db.sqlite", Path("/local/a b/db.sqlite")
        )

        get_line, quit_line = batch.splitlines()
        assert shlex.split(get_line) == [
            "get",
            "/remote/o'brien/db.sqlite",
            "/local/a b/db.sqlite",
        ]
        assert quit_line == "quit"
        assert batch.endswith("\n")

    @pytest.mark.parametrize("name", ["back\\slash", "a\\?", "\\x"])
    def test_any_backslash_in_the_remote_path_is_refused(self, name):
        """`get` globs its remote path with backslash as the escape."""
        with pytest.raises(ValueError, match="backslash"):
            sftp_get_batch(f"/remote/{name}", "/local/x")

    def test_a_backslash_in_the_local_path_is_carried(self):
        get_line = sftp_get_batch("/remote/x", "/local/back\\slash").splitlines()[0]

        assert shlex.split(get_line) == ["get", "/remote/x", "/local/back\\slash"]

    @pytest.mark.parametrize("name", _NAMES_A_BATCH_CANNOT_CARRY)
    def test_a_name_either_argument_cannot_carry_is_refused(self, name):
        with pytest.raises(ValueError):
            sftp_get_batch(f"/remote/{name}", "/local/x")
        with pytest.raises(ValueError):
            sftp_get_batch("/remote/x", f"/local/{name}")

    def test_a_line_at_the_limit_is_written_and_one_byte_over_is_refused(self):
        padding = SFTP_BATCH_LINE_MAX_BYTES - len("get /remote/ /local/x")

        at_the_limit = sftp_get_batch(f"/remote/{'a' * padding}", "/local/x")
        assert len(at_the_limit.splitlines()[0]) == SFTP_BATCH_LINE_MAX_BYTES
        with pytest.raises(ValueError, match="byte limit"):
            sftp_get_batch(f"/remote/{'a' * (padding + 1)}", "/local/x")

    def test_the_limit_counts_the_line_as_quoted_and_in_bytes(self):
        """Quoting turns each apostrophe into five bytes, and sftp counts bytes."""
        apostrophes = "'" * (SFTP_BATCH_LINE_MAX_BYTES // 5)
        assert len(f"get /remote/{apostrophes} /local/x") < SFTP_BATCH_LINE_MAX_BYTES
        with pytest.raises(ValueError, match="byte limit"):
            sftp_get_batch(f"/remote/{apostrophes}", "/local/x")

        three_byte_characters = "\u20ac" * (SFTP_BATCH_LINE_MAX_BYTES // 3)
        assert len(three_byte_characters) < SFTP_BATCH_LINE_MAX_BYTES
        with pytest.raises(ValueError, match="byte limit"):
            sftp_get_batch(f"/remote/{three_byte_characters}", "/local/x")

    # One character each in UTF-8; in the named codec, two bytes ending in a backslash.
    @pytest.mark.parametrize(
        ("character", "legacy_codec"),
        [("\u30bd", "shift_jis"), ("\u529f", "big5"), ("\u4e57", "gbk")],
    )
    def test_the_batch_as_sent_holds_no_backslash_byte_the_rules_did_not_see(
        self, character, legacy_codec
    ):
        """sftp parses bytes. Sent in a legacy locale's encoding, this name is `\\'`."""
        name = f"{character}'x\" /somewhere/else #"
        batch = sftp_get_batch(f"/remote/{name}", f"/local/{name}")

        assert b"\\" in batch.encode(legacy_codec)
        assert b"\\" not in batch.encode(SFTP_BATCH_ENCODING)


class TestSftpItself:
    """The rules are only as good as their reading of sftp's parser, so ask sftp."""

    @pytest.fixture(autouse=True)
    def sftp_is_installed(self):
        if not _SFTP_IS_MISSING:
            return
        reason = "needs the OpenSSH sftp client and sftp-server"
        if os.environ.get("CI"):
            # A skip here would leave the parser rules unchecked without anyone seeing.
            pytest.fail(f"{reason}; the backend CI job installs both")
        pytest.skip(reason)

    @pytest.fixture
    def folders(self, tmp_path):
        remote, local, working = (
            tmp_path / "remote",
            tmp_path / "local",
            tmp_path / "working",
        )
        for folder in (remote, local, working):
            folder.mkdir()
        return remote, local, working

    def test_sftp_itself_fetches_exactly_the_file_an_accepted_name_names(self, folders):
        remote, local, working = folders
        names = [
            "it's",
            "a b",
            'a"b',
            "'x",
            "x'",
            "a''b",
            "a'\"'b",
            "$(touch pwned)",
            "a `touch pwned` b",
            "a;touch pwned",
            "#x",
            "-x",
            "!touch pwned",
            # `get` globs its remote path; a quoted wildcard has to stay a name, with
            # the files it would match as a pattern sitting beside it.
            "a?",
            "a*",
            "[ab]b",
            "ab",
            "ac",
            "bb",
            # A backslash-quote in Shift-JIS; three ordinary bytes and a quote in UTF-8.
            "\u30bd'x\" y #",
        ]
        for index, name in enumerate(names):
            (remote / name).write_text(str(index))

        for index, name in enumerate(names):
            result = _run_sftp_batch(
                sftp_get_batch(remote / name, local / name), working
            )
            assert result.returncode == 0, result.stderr
            assert (local / name).read_text() == str(index)

        assert sorted(path.name for path in local.iterdir()) == sorted(names)
        # A local shell that ran anything would have left `pwned` here.
        assert list(working.iterdir()) == []

    def test_sftp_itself_fetches_a_file_whose_line_is_at_the_limit(self, folders):
        """Apostrophes are how a short name makes a long line: five bytes each, quoted."""
        remote, local, working = folders
        local_file = local / ("'" * 180)

        def line_for(name: str) -> str:
            return (
                f"get {shlex.quote(str(remote / name))} {shlex.quote(str(local_file))}"
            )

        name = ""
        for filler in ("'", "p"):
            while len(line_for(name + filler)) <= SFTP_BATCH_LINE_MAX_BYTES:
                name += filler
        (remote / name).write_text("at the limit")

        batch = sftp_get_batch(remote / name, local_file)
        assert len(batch.splitlines()[0]) == SFTP_BATCH_LINE_MAX_BYTES
        result = _run_sftp_batch(batch, working)

        assert result.returncode == 0, result.stderr
        assert local_file.read_text() == "at the limit"
        assert list(working.iterdir()) == []
