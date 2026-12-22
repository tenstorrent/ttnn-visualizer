# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import logging
import os
import subprocess
from http import HTTPStatus
from pathlib import Path
from typing import List, NoReturn, Optional, Union

from ttnn_visualizer.bounded_subprocess import OutputLimitExceeded, run_bounded
from ttnn_visualizer.enums import ConnectionTestStates, HostKeyIssue
from ttnn_visualizer.exceptions import (
    AuthenticationException,
    AuthenticationFailedException,
    ConnectionDroppedError,
    HostKeyVerificationException,
    HostKeyVerificationFailedException,
    NoValidConnectionsError,
    RemoteCommandFailedError,
    RemoteConnectionException,
    RemoteFileReadException,
    SSHException,
    UnreachableHostException,
)
from ttnn_visualizer.known_hosts import host_key_status
from ttnn_visualizer.models import HostKeyStatus, HostKeyTarget, RemoteConnection
from ttnn_visualizer.remote_command import (
    RemoteCommand,
    remote_arg,
    remote_scp_target,
)

logger = logging.getLogger(__name__)

# How `ssh` and `scp` output is decoded wherever it is captured as text. It need not be
# UTF-8: a ProxyCommand's stderr and the remote command's own stderr arrive byte for
# byte, as do remote names and file contents on stdout. So does a config value such as
# a `HostKeyAlias` that OpenSSH quotes in its errors, escaped only under the `C` locale,
# and the server's pre-auth banner under a non-UTF-8 locale such as Latin-1. Text
# mode would decode strictly, with the locale's encoding, and raise before the failure
# could be classified: a host-key failure answered 500 instead of offering the key.
# Replaced rather than escaped, so no lone surrogate reaches a message, log or
# response from these calls. The sync listing escapes instead, to keep remote names
# intact; the report search escapes too, to leave out names that are not UTF-8, and
# replaces its stderr before using it; the SFTP batch decodes with its own encoding.
SSH_OUTPUT_ENCODING = "utf-8"
SSH_OUTPUT_ERRORS = "replace"

# User-facing message for SSH auth failures (key-based auth required, no password).
SSH_AUTH_FAILURE_MESSAGE = (
    "SSH authentication failed. This application requires SSH key-based authentication. "
    "Add your public key to ~/.ssh/authorized_keys on the remote server. "
    "Password authentication is not supported. "
    "If your key has a passphrase, add it to ssh-agent once (e.g. ssh-add) so you are not prompted."
)


# The most one remote command's output may be before it is cut off. The remote host
# decides how much it writes, and the output is held in memory until the command ends.
# Far above what any caller reads (a source file, a listing, an MLIR conversion's
# graph), so reaching it means the output is not what was asked for.
MAX_REMOTE_COMMAND_OUTPUT_BYTES = 256 * 1024 * 1024


# stderr fragments (lowercase) that classify an SSH/SFTP subprocess failure.
_SSH_AUTH_ERROR_FRAGMENTS = (
    "permission denied",
    "authentication failed",
    "publickey",
    "password",
    "too many authentication failures",
)
_SSH_CONNECTION_ERROR_FRAGMENTS = (
    "connection refused",
    "network is unreachable",
    "no route to host",
    "name or service not known",
    "could not resolve hostname",
    "connection timed out",
    "nodename nor servname provided",
)
# stderr fragments (lowercase) for a connection that was up and then lost: the host
# went away mid-command, which says nothing about the command or the path it read.
_SSH_DROPPED_CONNECTION_FRAGMENTS = (
    "connection reset",
    "broken pipe",
)
# OpenSSH's prefix for a failure before the key exchange finished.
_SSH_HANDSHAKE_FRAGMENT = "kex_exchange_identification"


# stderr fragments (lowercase) that mean the key we already trust no longer matches.
# Checked before the unknown-key fragments because OpenSSH prints "Host key
# verification failed." for this case too, so matching that first would tell a user
# whose host key changed under them to accept it — advice for the opposite situation.
_SSH_HOST_KEY_CHANGED_FRAGMENTS = (
    "remote host identification has changed",
    "has changed and you have requested strict checking",
)


def classify_ssh_host_key_error(stderr: str) -> Optional[HostKeyIssue]:
    """Which host-key failure this stderr describes, or ``None`` if it isn't one.

    Under ``BatchMode`` an unknown host produces only ``Host key verification
    failed.`` — the "No ED25519 host key is known …" line needs
    ``StrictHostKeyChecking=yes``, which we never pass, so it appears only when the
    user's own config asks for it.
    """
    lowered = (stderr or "").lower()
    if any(fragment in lowered for fragment in _SSH_HOST_KEY_CHANGED_FRAGMENTS):
        return HostKeyIssue.CHANGED
    if "host key verification failed" in lowered:
        return HostKeyIssue.UNKNOWN
    # e.g. "No ED25519 host key is known for [host]:port and you have requested strict checking."
    if "host key is known" in lowered and "strict checking" in lowered:
        return HostKeyIssue.UNKNOWN
    return None


def is_scp_host_key_failure(stderr: Optional[str]) -> bool:
    """True when ``scp``'s ssh child, not the remote side, refused the host key.

    ``scp`` exits 1 both when its ssh child fails, rather than ssh's 255, and for a
    remote error, so its exit code cannot say which. ssh ends a refusal with its own
    ``Host key verification failed.`` line, and nothing from the remote side arrives
    before the key is accepted: any ``scp: `` line, which may quote a remote file
    name, means the key was fine. So neither a remote name nor the login's own output
    holding one of the phrases reads as a host-key verdict.
    """
    lines = [line.strip() for line in (stderr or "").splitlines()]
    return "Host key verification failed." in lines and not any(
        line.startswith("scp: ") for line in lines
    )


def is_ssh_host_key_verification_error(stderr: str) -> bool:
    """True when OpenSSH rejected a host key, whether unknown or changed."""
    return classify_ssh_host_key_error(stderr) is not None


def ssh_host_key_unknown_message(
    connection: RemoteConnection, host_key: HostKeyStatus
) -> str:
    """Advice for a host we have no key for, quoting the resolved target.

    Both commands come off ``host_key`` rather than being rebuilt here: they were once
    derived independently from the typed host while the UI derived them from the
    resolved one, so a config alias produced two different commands on screen at once.
    """
    return (
        f"SSH host key for {host_key.host} (port {host_key.port}) is not in "
        "known_hosts. Remote sync cannot prompt to accept new keys. "
        "Review the key's fingerprint and trust the host to continue, or run "
        f"{host_key.terminalCommand} once in a terminal and accept it there."
    )


def ssh_host_key_changed_message(
    connection: RemoteConnection, host_key: HostKeyStatus
) -> str:
    """Advice for a key that no longer matches the one already trusted.

    Deliberately offers no way to accept the new key: this is either a rebuilt host or
    a machine-in-the-middle, and only the user can tell which.
    """
    return (
        f"The SSH host key for {host_key.host} (port {host_key.port}) has changed "
        "since it was added to known_hosts. This can mean the host was "
        "rebuilt, or that something is intercepting the connection. Confirm the new "
        "fingerprint with whoever runs the host, then remove the old entry with "
        f"{host_key.removalCommand} and test again."
    )


def raise_for_ssh_subprocess_error(
    e: subprocess.CalledProcessError, connection: RemoteConnection
) -> NoReturn:
    """Classify an SSH/SFTP subprocess failure and raise the matching exception.

    Shared by both the SFTP/scp subprocess path and ``SSHClient`` so the two
    stay in lockstep. Always raises (``NoReturn``).
    """
    stderr = (e.stderr or "").lower()
    host_key_issue = classify_ssh_host_key_error(stderr)
    if host_key_issue is not None:
        # Resolved once, here, so the message and the status the UI renders describe the
        # same target and quote the same commands.
        status = host_key_status(
            HostKeyTarget.from_connection(connection), host_key_issue
        )
        message = (
            ssh_host_key_changed_message(connection, status)
            if host_key_issue is HostKeyIssue.CHANGED
            else ssh_host_key_unknown_message(connection, status)
        )
        raise HostKeyVerificationException(
            message, issue=host_key_issue, host_key=status
        )
    if any(auth_err in stderr for auth_err in _SSH_AUTH_ERROR_FRAGMENTS):
        raise AuthenticationException(SSH_AUTH_FAILURE_MESSAGE)
    if any(conn_err in stderr for conn_err in _SSH_CONNECTION_ERROR_FRAGMENTS):
        raise NoValidConnectionsError(f"SSH connection failed: {e.stderr}")
    if any(dropped in stderr for dropped in _SSH_DROPPED_CONNECTION_FRAGMENTS):
        # A reset during the key exchange is a connection that never came up, so it keeps
        # the refused-every-attempt advice: the hostname or port is the usual cause.
        if _SSH_HANDSHAKE_FRAGMENT in stderr:
            raise NoValidConnectionsError(f"SSH connection failed: {e.stderr}")
        raise ConnectionDroppedError(f"SSH connection lost: {e.stderr}")
    if "ssh:" in stderr or "protocol" in stderr:
        raise SSHException(f"SSH protocol error: {e.stderr}")
    raise SSHException(f"SSH command failed: {e.stderr}")


class SSHClient:
    """
    Centralized SSH client that handles SSH and scp operations with consistent
    error handling and logging.
    """

    def __init__(self, connection: RemoteConnection):
        self.connection = connection
        identity = getattr(connection, "identityFile", None)
        logger.debug(
            "SSHClient connection.identityFile=%r (will use only this key if set)",
            identity,
        )
        self._base_ssh_cmd = self._build_base_ssh_cmd()

    def _build_base_ssh_cmd(self) -> List[str]:
        """Build the base SSH command with common options. Never prompts for password."""
        cmd = ["ssh"]
        identity = (getattr(self.connection, "identityFile", None) or "").strip()
        if identity:
            # Use empty config so only our -i key is tried (ignore ~/.ssh/config IdentityFile).
            cmd.extend(["-F", os.devnull])
        cmd.extend(["-o", "BatchMode=yes", "-o", "PasswordAuthentication=no"])
        if identity:
            cmd.extend(["-o", "IdentitiesOnly=yes", "-i", identity])
        if self.connection.port != 22:
            cmd.extend(["-p", str(self.connection.port)])
        cmd.append(f"{self.connection.username}@{self.connection.host}")
        return cmd

    def _handle_subprocess_error(self, e: subprocess.CalledProcessError) -> NoReturn:
        """
        Convert subprocess SSH errors to appropriate SSH exceptions.

        :param e: The subprocess.CalledProcessError
        :raises: SSHException, AuthenticationException, or NoValidConnectionsError
        """
        raw_error = e.stderr.strip() if e.stderr else "No stderr output"

        # Log the raw SSH error for debugging
        logger.warning(
            f"SSH error for {self.connection.username}@{self.connection.host}: {raw_error}"
        )

        # Store raw error for exceptions that need it
        self._last_raw_error = raw_error

        raise_for_ssh_subprocess_error(e, self.connection)

    def execute_command(self, command: RemoteCommand, timeout: int = 30) -> str:
        """
        Execute a command on the remote server via SSH.

        Takes a ``RemoteCommand`` rather than a ``str`` because the argument is run
        by a shell on the remote host: only ``remote_command`` can build one, so a
        path interpolated without quoting fails type checking instead of shipping.

        :param command: The command to execute
        :param timeout: Timeout in seconds
        :return: Command output (stdout)
        :raises: AuthenticationException, NoValidConnectionsError,
            RemoteCommandFailedError, SSHException
        """
        ssh_cmd = self._base_ssh_cmd + [str(command)]

        logger.debug(f"Executing SSH command on {self.connection.host}: {command}")

        try:
            result = run_bounded(
                ssh_cmd,
                timeout=timeout,
                max_output_bytes=MAX_REMOTE_COMMAND_OUTPUT_BYTES,
            )
            return result.stdout
        except OutputLimitExceeded:
            logger.warning(
                f"SSH command output exceeded the limit for {self.connection.username}@{self.connection.host}: {command}"
            )
            raise SSHException(
                "SSH command wrote more than "
                f"{MAX_REMOTE_COMMAND_OUTPUT_BYTES // (1024 * 1024)} MiB of output: {command}"
            )
        except subprocess.CalledProcessError as e:
            if e.returncode == 255:  # SSH protocol errors
                self._handle_subprocess_error(e)
            else:
                raise RemoteCommandFailedError(f"Command failed: {e.stderr}")
        except subprocess.TimeoutExpired:
            logger.warning(
                f"SSH command timed out for {self.connection.username}@{self.connection.host}: {command}"
            )
            raise SSHException(f"SSH command timed out: {command}")

    def test_connection(self) -> bool:
        """
        Test SSH connection by running a simple command.

        :return: True if connection successful
        :raises: AuthenticationFailedException, RemoteConnectionException
        """
        try:
            log_message = f"Testing SSH connection to {self.connection.username}@{self.connection.host}"
            if self.connection.port != 22:
                log_message += f" on port {self.connection.port}"
            logger.info(log_message)

            self.execute_command(
                RemoteCommand.from_shell_fragment("echo 'SSH connection test'"),
                timeout=10,
            )
            return True
        except HostKeyVerificationException as host_key_err:
            # Ahead of the generic SSHException arm below, which this subclasses. Left
            # to fall through, the advice would be rewrapped as "SSH connection error
            # … Ensure SSH key-based authentication is properly configured" and lose
            # the HTTP status the dialog reads to tell a host key from a bad password.
            logger.info(
                "SSH host key %s for %s@%s:%s",
                host_key_err.issue.value,
                self.connection.username,
                self.connection.host,
                self.connection.port,
            )
            raise HostKeyVerificationFailedException(
                message=str(host_key_err),
                status=ConnectionTestStates.FAILED,
                detail=getattr(self, "_last_raw_error", None),
                # Already resolved when the error was classified; re-resolving would
                # spawn a second `ssh -G` and could disagree with the message above.
                host_key=host_key_err.host_key,
            )
        except AuthenticationException as e:
            # Convert to AuthenticationFailedException for proper HTTP 422 response
            logger.info(
                f"SSH authentication failed for {self.connection.username}@{self.connection.host}"
            )
            raw_error = getattr(self, "_last_raw_error", None)
            raise AuthenticationFailedException(
                message=SSH_AUTH_FAILURE_MESSAGE, detail=raw_error
            )
        except ConnectionDroppedError:
            # Ahead of its parent below: the host answered and then went away, so the
            # refused-every-attempt advice would send the user to check the hostname.
            raise UnreachableHostException.for_dropped_connection(
                self.connection.host, detail=getattr(self, "_last_raw_error", None)
            )
        except NoValidConnectionsError as ssh_err:
            # Get the raw error details from the last SSH operation
            raise UnreachableHostException.for_host(
                self.connection.host, detail=getattr(self, "_last_raw_error", None)
            )
        except SSHException as ssh_err:
            # Add debug logging to understand what we're getting
            logger.debug(f"SSHException caught in test_connection: '{str(ssh_err)}'")

            # Check if this is a timeout - should match original "SSH connection test timed out" message
            ssh_err_str = str(ssh_err).lower()
            if "timed out" in ssh_err_str or "timeout" in ssh_err_str:
                timeout_message = "SSH connection test timed out"
                logger.warning(
                    f"SSH timeout for {self.connection.username}@{self.connection.host}: {timeout_message}"
                )
                # Store timeout as raw error
                raw_error = str(ssh_err)
                raise UnreachableHostException(timeout_message, detail=raw_error)
            else:
                # This should match the original SSHException handling:
                # "SSH connection error to {host}: {str(ssh_err)}. Ensure SSH key-based authentication is properly configured."
                user_message = f"SSH connection error to {self.connection.host}: {str(ssh_err)}. Ensure SSH key-based authentication is properly configured."
                logger.warning(
                    f"SSH error for {self.connection.username}@{self.connection.host}: {user_message}"
                )
                raw_error = getattr(self, "_last_raw_error", str(ssh_err))
                raise RemoteConnectionException(
                    message=user_message,
                    status=ConnectionTestStates.FAILED,
                    detail=raw_error,
                )

    def read_file(self, remote_path: str, timeout: int = 30) -> Optional[bytes]:
        """
        Read a remote file using SSH cat command.

        Only ``cat`` exiting non-zero is a failure to read the file. Any other
        ``SSHException`` is a connection that gave no answer, so it propagates to be
        reported as one rather than as an unreadable file.

        :param remote_path: Path to the remote file
        :param timeout: Timeout in seconds
        :return: File contents as bytes
        :raises: RemoteFileReadException, SSHException
        """
        path = Path(remote_path)
        logger.info(f"Reading remote file {path}")

        try:
            result = self.execute_command(
                RemoteCommand.of("cat", remote_path), timeout=timeout
            )
            return result.encode("utf-8")
        except RemoteCommandFailedError as e:
            msg = str(e).lower()
            # Map only clear "not found" errors to 404.
            if "no such file" in msg or "not found" in msg:
                raise RemoteFileReadException(
                    message="File not found.",
                    http_status_code=HTTPStatus.NOT_FOUND,
                    detail=str(e),
                )
            if "permission denied" in msg or "access denied" in msg:
                raise RemoteFileReadException(
                    message="Permission denied when reading remote file.",
                    http_status_code=HTTPStatus.FORBIDDEN,
                    detail=str(e),
                )
            raise RemoteFileReadException(
                message="Failed to read remote file.",
                http_status_code=HTTPStatus.BAD_GATEWAY,
                detail=str(e),
            )

    def upload_file(
        self,
        local_path: Union[str, Path],
        remote_path: Union[str, Path],
        timeout: int = 120,
    ) -> None:
        """Upload a local file to the remote host via scp (``-O`` legacy protocol).

        Mirrors the scp options used in ``sftp_operations`` so hosts without an
        SFTP subsystem still accept uploads.
        """
        local_path = Path(local_path)
        remote_path = Path(remote_path)
        scp_cmd = ["scp", "-O"]
        identity = (getattr(self.connection, "identityFile", None) or "").strip()
        if identity:
            scp_cmd.extend(["-F", os.devnull])
        scp_cmd.extend(["-o", "BatchMode=yes", "-o", "PasswordAuthentication=no"])
        if identity:
            scp_cmd.extend(["-o", "IdentitiesOnly=yes", "-i", identity])
        if self.connection.port != 22:
            scp_cmd.extend(["-P", str(self.connection.port)])
        scp_cmd.extend(
            [
                str(local_path),
                remote_scp_target(self.connection, remote_path),
            ]
        )

        logger.debug("Uploading via scp: %s -> %s", local_path, remote_path)

        try:
            subprocess.run(
                scp_cmd,
                capture_output=True,
                text=True,
                encoding=SSH_OUTPUT_ENCODING,
                errors=SSH_OUTPUT_ERRORS,
                check=True,
                timeout=timeout,
            )
        except subprocess.CalledProcessError as e:
            # `scp` exits 1, not ssh's 255, when its ssh child fails, so a host-key
            # failure is recognised from ssh's own line on stderr instead.
            if e.returncode == 255 or is_scp_host_key_failure(e.stderr):
                self._handle_subprocess_error(e)
            logger.error(
                "scp upload failed for %s@%s:%s (rc=%s): %s",
                self.connection.username,
                self.connection.host,
                remote_path,
                e.returncode,
                e.stderr,
            )
            raise SSHException(f"Failed to upload {local_path.name}")
        except subprocess.TimeoutExpired:
            logger.error(
                "scp upload timed out for %s@%s:%s",
                self.connection.username,
                self.connection.host,
                remote_path,
            )
            raise SSHException(f"Timeout uploading {local_path.name}")

    def get_file_stat(
        self, remote_path: Union[str, Path], timeout: int = 10
    ) -> Optional[dict]:
        """
        Get file statistics for a remote path.

        :param remote_path: Remote file path
        :param timeout: Timeout in seconds
        :return: Dict with file stats or None if file doesn't exist
        """
        path = Path(remote_path)

        try:
            # Use stat command to get file information
            result = self.execute_command(
                RemoteCommand.from_shell_fragment(
                    f"stat -c '%s %Y %F' {remote_arg(path)} "
                    "2>/dev/null || echo 'NOT_FOUND'"
                ),
                timeout=timeout,
            )

            if result.strip() == "NOT_FOUND":
                return None

            parts = result.strip().split(" ", 2)
            if len(parts) >= 3:
                return {"size": int(parts[0]), "mtime": int(parts[1]), "type": parts[2]}
        except (SSHException, ValueError):
            return None

        return None

    def list_directory(
        self, remote_path: Union[str, Path], timeout: int = 30
    ) -> List[str]:
        """
        List contents of a remote directory.

        :param remote_path: Remote directory path
        :param timeout: Timeout in seconds
        :return: List of file/directory names
        """
        path = Path(remote_path)

        try:
            result = self.execute_command(
                RemoteCommand.from_shell_fragment(
                    f"ls -1 {remote_arg(path)} 2>/dev/null"
                ),
                timeout=timeout,
            )
            return [line.strip() for line in result.split("\n") if line.strip()]
        except SSHException:
            return []
