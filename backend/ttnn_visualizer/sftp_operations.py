# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import json
import logging
import os
import re
import subprocess
import time
from enum import Enum
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from threading import Thread
from typing import Callable, List, NamedTuple, NoReturn, Optional

from flask import current_app
from ttnn_visualizer.decorators import remote_exception_handler
from ttnn_visualizer.enums import (
    ConnectionTestStates,
    RemoteConnectionFailureReason,
    SyncMethod,
)
from ttnn_visualizer.exceptions import (
    AuthenticationException,
    HostKeyVerificationException,
    NoValidConnectionsError,
    RemoteConnectionException,
    SSHException,
)
from ttnn_visualizer.known_hosts import (
    has_undecodable_bytes,
    replace_undecodable_bytes,
)
from ttnn_visualizer.models import (
    RemoteConnection,
    RemoteReportFolder,
    folder_segment_from_remote_path,
    rank_from_remote_path,
    remote_folder_newest_first_key,
)
from ttnn_visualizer.read_only_sqlite import remove_stale_side_files
from ttnn_visualizer.remote_command import (
    SFTP_BATCH_ENCODING,
    RemoteCommand,
    remote_arg,
    remote_glob_arg,
    remote_scp_target,
    sftp_get_batch,
)
from ttnn_visualizer.sockets import FileProgress, FileStatus, emit_file_status
from ttnn_visualizer.ssh_client import (
    SSH_OUTPUT_ENCODING,
    SSH_OUTPUT_ERRORS,
    SSHClient,
    is_ssh_host_key_verification_error,
    raise_for_ssh_subprocess_error,
)
from ttnn_visualizer.utils import (
    PROFILER_CONFIG_BASENAME,
    ranked_profiler_config_basenames,
    update_last_synced,
)

logger = logging.getLogger(__name__)

# Hosts where the SFTP subsystem is unavailable but scp over SSH still works,
# keyed by (username, host, port). Process-global and never evicted: a single
# subsystem failure pins that endpoint to scp for the rest of the process
# lifetime (across users under SERVER_MODE). That's an intentional tradeoff —
# scp is a safe superset fallback, so a stale entry only costs an unnecessary
# scp where sftp might now work, never a failed sync. A restart clears it.
_sftp_subsystem_unavailable: set[tuple[str, str, int]] = set()

# What the report search exits with when its root is not there, so the caller can
# tell an absent path from one holding nothing. Kept clear of the codes the remote
# side produces on its own: `find` uses 1, a shell that cannot run the command uses
# 126 or 127, and ssh itself uses 255.
_MISSING_ROOT_EXIT_CODE = 87

# And when the root is there but is not a directory, which `find` would otherwise
# report as a root holding no reports.
_NOT_A_DIRECTORY_EXIT_CODE = 88


def _remote_transfer_key(remote_connection: RemoteConnection) -> tuple[str, str, int]:
    return (
        remote_connection.username,
        remote_connection.host,
        remote_connection.port,
    )


def _is_sftp_subsystem_unavailable(stderr: str) -> bool:
    return "subsystem request failed" in (stderr or "").lower()


def get_active_sync_method(remote_connection: RemoteConnection) -> SyncMethod:
    """Which transport this host is currently using (scp once SFTP has failed)."""
    if _remote_transfer_key(remote_connection) in _sftp_subsystem_unavailable:
        return SyncMethod.SCP
    return SyncMethod.SFTP


def _ssh_subprocess_timeout_seconds() -> int:
    """Timeout for SSH subprocess ops (find, stat, cat, list). Configurable via SSH_SUBPROCESS_TIMEOUT."""
    try:
        return int(current_app.config["SSH_SUBPROCESS_TIMEOUT"])
    except RuntimeError:
        return int(os.getenv("SSH_SUBPROCESS_TIMEOUT", "120"))


def _ssh_remote_check_timeout_seconds() -> int:
    """Timeout per quick SSH check (e.g. test -f per folder). Configurable via SSH_REMOTE_CHECK_TIMEOUT."""
    try:
        return int(current_app.config["SSH_REMOTE_CHECK_TIMEOUT"])
    except RuntimeError:
        return int(os.getenv("SSH_REMOTE_CHECK_TIMEOUT", "45"))


TEST_CONFIG_FILE = PROFILER_CONFIG_BASENAME
TEST_DB_FILE = "db.sqlite"
TEST_PROFILER_FILE = "profile_log_device.csv"

# `tt-run --tracy` gives each rank its own copy of the profiler output root, so a
# multihost report lives at <root>/rank<N>/reports/<report> rather than directly
# under the configured path. Requiring this relative subpath does two jobs: it
# keeps a root that is not the per-rank parent from matching (the single-host
# <root>/reports/<report> layout otherwise sits at a searchable depth of its
# own), and it skips each rank's `.logs`, which holds the raw
# profile_log_device.csv and would otherwise look like a report.
#
# Glob syntax cannot express "digits only", so this only narrows the candidates
# worth an SSH round trip; `rank_from_remote_path` is what decides whether a
# candidate is really a rank.
MULTIHOST_REPORT_PARENT_GLOB = "rank[0-9]*/reports"

# Spelled for humans rather than for `find`, since it reaches the connection-test UI.
MULTIHOST_REPORT_LAYOUT_HINT = "rank<N>/reports"

# Paths per batched `stat` call, so a rank-heavy tree cannot build a remote
# command line long enough to hit ARG_MAX.
_MTIME_BATCH_SIZE = 200
# Defines a remote shell function `mtime <path>` printing seconds since the epoch.
# GNU `stat -c %Y` and BSD/macOS `stat -f %m` reject each other's flags, so the
# flavour is probed once on `/` rather than chained per path: a GNU `stat -f`
# reached for an unreadable path prints filesystem details over several lines,
# which would misalign every time after it.
_PORTABLE_MTIME_FUNCTION = (
    "if stat -c %Y / >/dev/null 2>&1; "
    'then mtime() { stat -c %Y "$1"; }; '
    'else mtime() { stat -f %m "$1"; }; fi'
)


def _ssh_cmd_prefix(remote_connection: RemoteConnection) -> List[str]:
    """Build SSH command prefix (never prompts for password). Includes BatchMode=yes and optional identity file."""
    cmd = ["ssh"]
    identity = (getattr(remote_connection, "identityFile", None) or "").strip()
    if identity:
        cmd.extend(["-F", os.devnull])
    cmd.extend(["-o", "BatchMode=yes", "-o", "PasswordAuthentication=no"])
    if identity:
        cmd.extend(["-o", "IdentitiesOnly=yes", "-i", identity])
    if remote_connection.port != 22:
        cmd.extend(["-p", str(remote_connection.port)])
    cmd.append(f"{remote_connection.username}@{remote_connection.host}")
    return cmd


def _ssh_argv(remote_connection: RemoteConnection, command: RemoteCommand) -> List[str]:
    """Full ``ssh`` argv for one remote command.

    The only intended caller of ``_ssh_cmd_prefix``. Everything after ``user@host``
    is a single element because OpenSSH joins multiple remote arguments with spaces
    and hands the result to the remote login shell — passing a path as its own argv
    element looks safe locally but is not quoted remotely. Taking a ``RemoteCommand``
    rather than a ``str`` is what makes a naive f-string a type error here.
    """
    return _ssh_cmd_prefix(remote_connection) + [str(command)]


def _sftp_cmd_prefix(remote_connection: RemoteConnection) -> List[str]:
    """Build SFTP command prefix (never prompts for password). Includes BatchMode=yes and optional identity file."""
    cmd = ["sftp"]
    identity = (getattr(remote_connection, "identityFile", None) or "").strip()
    if identity:
        cmd.extend(["-F", os.devnull])
    cmd.extend(["-o", "BatchMode=yes", "-o", "PasswordAuthentication=no"])
    if identity:
        cmd.extend(["-o", "IdentitiesOnly=yes", "-i", identity])
    if remote_connection.port != 22:
        cmd.extend(["-P", str(remote_connection.port)])
    cmd.extend(["-b", "-", f"{remote_connection.username}@{remote_connection.host}"])
    return cmd


def _scp_cmd_prefix(remote_connection: RemoteConnection) -> List[str]:
    """Build scp command prefix (never prompts for password). Mirrors ssh/sftp options.

    `-O` forces the legacy SCP/rcp transfer protocol. OpenSSH 9+ defaults scp to
    the SFTP subsystem, which is exactly the subsystem that's unavailable on the
    hosts this fallback targets; `-O` transfers over a plain remote exec instead.
    """
    cmd = ["scp", "-O"]
    identity = (getattr(remote_connection, "identityFile", None) or "").strip()
    if identity:
        cmd.extend(["-F", os.devnull])
    cmd.extend(["-o", "BatchMode=yes", "-o", "PasswordAuthentication=no"])
    if identity:
        cmd.extend(["-o", "IdentitiesOnly=yes", "-i", identity])
    if remote_connection.port != 22:
        cmd.extend(["-P", str(remote_connection.port)])
    return cmd


def handle_ssh_subprocess_error(
    e: subprocess.CalledProcessError, remote_connection: RemoteConnection
) -> NoReturn:
    """
    Convert subprocess SSH errors to appropriate exceptions with clear messages.

    Always raises (`NoReturn`); the type checker now treats every line after
    a call to this helper as unreachable, which keeps the call sites tidy
    and prevents accidental fall-through.
    """
    raw_error = (e.stderr or "").strip() or "No stderr output"
    logger.warning(
        f"SSH error for {remote_connection.username}@{remote_connection.host}: {raw_error}"
    )
    raise_for_ssh_subprocess_error(e, remote_connection)


def _raise_for_ssh_exit(
    result: subprocess.CompletedProcess,
    ssh_cmd: List[str],
    remote_connection: RemoteConnection,
) -> None:
    """Raise when ssh itself failed, for a command run without ``check=True``.

    ssh exits 255 for its own failures (refused, unreachable, authentication), so
    whatever the remote command printed before then is not an answer.
    """
    if result.returncode == 255:
        handle_ssh_subprocess_error(
            subprocess.CalledProcessError(
                result.returncode, ssh_cmd, result.stdout, result.stderr
            ),
            remote_connection,
        )


def start_background_task(task, *args):
    with current_app.app_context():
        if current_app.config["USE_WEBSOCKETS"]:
            with current_app.app_context():
                # Use SocketIO's background task mechanism if available
                from ttnn_visualizer.extensions import socketio

                socketio.start_background_task(task, *args)
        else:
            # Use a basic thread if WebSockets are not enabled
            thread = Thread(target=task, args=args)
            thread.start()


def resolve_file_path(remote_connection, file_path: str) -> str:
    """
    Resolve the file path if it contains a wildcard ('*') by using glob on the remote machine.

    :param remote_connection: A RemoteConnection object containing the remote connection information.
    :param file_path: The file path, which may include wildcards.
    :return: The resolved file path.
    :raises FileNotFoundError: If no files match the pattern.
    """
    if "*" in file_path:
        # Build SSH command to list files matching the pattern (never prompts for password)
        ssh_cmd = _ssh_argv(
            remote_connection,
            RemoteCommand.from_shell_fragment(f"ls -1 {remote_glob_arg(file_path)}"),
        )

        try:
            result = subprocess.run(
                ssh_cmd,
                capture_output=True,
                text=True,
                encoding=SSH_OUTPUT_ENCODING,
                errors=SSH_OUTPUT_ERRORS,
                check=True,
                timeout=_ssh_subprocess_timeout_seconds(),
            )

            files = result.stdout.strip().splitlines()

            if not files or (len(files) == 1 and files[0] == ""):
                raise FileNotFoundError(f"No files found matching pattern: {file_path}")

            # Return the first file found
            return files[0]

        except subprocess.CalledProcessError as e:
            logger.error(f"SSH command failed: {e}")
            logger.error(f"stderr: {e.stderr}")

            # Check if it's an SSH-specific error (authentication, connection, etc.)
            if e.returncode == 255:  # SSH returns 255 for SSH protocol errors
                handle_ssh_subprocess_error(e, remote_connection)
            else:
                # File not found or other command error
                raise FileNotFoundError(f"No files found matching pattern: {file_path}")
        except Exception as e:
            logger.error(f"Error resolving file path: {e}")
            raise FileNotFoundError(f"Error resolving file path: {file_path}")

    return file_path


def is_excluded(file_path, exclude_patterns):
    """Check if a file path should be excluded based on patterns."""
    for pattern in exclude_patterns:
        if pattern in file_path:
            return True
    return False


def _is_unsupported_printf_error(stderr: str) -> bool:
    """True when stderr looks like a find variant rejecting `-printf`.

    Covers the messages seen from BSD find (macOS, FreeBSD) and busybox
    find. We deliberately match the literal `-printf` token plus an
    "unknown"/"unrecognized" signal so that ordinary failures (permission
    denied, path not found, etc.) do not silently downgrade to the
    size-less fallback.
    """
    lowered = stderr.lower()
    if "-printf" not in lowered:
        return False
    return any(
        marker in lowered
        for marker in ("unknown", "unrecognized", "not supported", "illegal option")
    )


# A listing is the remote host's bytes, and the names in it are checked as characters
# before they reach sftp (`sftp_get_batch`). Decoded in this machine's locale, a
# Shift-JIS, Big5 or GBK one would turn a byte pair ending in a backslash into a single
# harmless-looking character. As UTF-8 a backslash byte is always a backslash. A name
# that is not UTF-8 comes through holding surrogates, to be refused on its own rather
# than failing the whole listing.
_LISTING_ENCODING = "utf-8"
_LISTING_ERRORS = "surrogateescape"


def _run_remote_listing(
    remote_connection: RemoteConnection,
    ssh_cmd: List[str],
    remote_folder: str,
    listing_name: str,
) -> Optional[subprocess.CompletedProcess]:
    """Run a sync's `find` listing, keeping its output whatever it exits with.

    Deliberately not `check=True`: `find` exits 1 for any subfolder it could not
    read, having already printed everything else, and one unreadable folder on a
    shared machine must not discard the rest (`_log_listing_exit` reports it).

    Raises for an SSH failure. ``None`` when the listing could not be run at all,
    with the reason logged.
    """
    try:
        result = subprocess.run(
            ssh_cmd,
            capture_output=True,
            text=True,
            encoding=_LISTING_ENCODING,
            errors=_LISTING_ERRORS,
            timeout=_ssh_subprocess_timeout_seconds(),
        )
    except subprocess.TimeoutExpired:
        logger.error("Timeout getting %s from: %s", listing_name, remote_folder)
        return None
    except Exception as e:
        logger.error("Error getting %s from %s: %s", listing_name, remote_folder, e)
        return None

    _raise_for_ssh_exit(result, ssh_cmd, remote_connection)
    return result


def _log_listing_exit(
    result: subprocess.CompletedProcess,
    remote_folder: str,
    listing_name: str,
    entries_printed: int,
) -> None:
    """Log a listing's non-zero exit: a warning if `find` printed entries, else an error."""
    if result.returncode == 0:
        return
    stderr = (result.stderr or "").strip() or "no stderr"
    if entries_printed:
        logger.warning(
            "%s of %s: find exited %d; kept %d entries: %s",
            listing_name,
            remote_folder,
            result.returncode,
            entries_printed,
            stderr,
        )
    else:
        logger.error(
            "Error getting %s from %s (exit %d): %s",
            listing_name,
            remote_folder,
            result.returncode,
            stderr,
        )


def _local_destination(
    remote_path: str, remote_folder: str, destination_dir: Path
) -> Path:
    """Where a path the remote host listed lands under ``destination_dir``.

    The listing is the remote host's word, and the names in it belong to whoever can
    write to the folder being synced, so each one is checked before it names a local
    file or reaches a transfer command. Raises ``ValueError`` for a path that is not
    under ``remote_folder``, that climbs with ``..`` (``relative_to`` is lexical, so
    ``/base/../../x`` counts as under ``/base``), that resolves outside
    ``destination_dir`` or cannot be resolved at all, or that an sftp batch cannot
    fetch (``sftp_get_batch``).
    """
    relative_path = PurePosixPath(remote_path).relative_to(remote_folder)
    if ".." in relative_path.parts:
        raise ValueError(f"'..' in a listed remote path: {remote_path!r}")
    local_path = destination_dir.joinpath(*relative_path.parts)
    # Called for its refusal: the download builds the same batch again from these.
    # Before the path is resolved, so an over-long one is refused, not looked up.
    sftp_get_batch(remote_path, local_path)
    try:
        stays_inside = local_path.resolve().is_relative_to(destination_dir.resolve())
    except (OSError, RuntimeError) as error:
        # Before Python 3.13 a symlink loop already in the destination raises
        # RuntimeError. Refused like any other path, so the rest still syncs.
        raise ValueError(
            f"listed remote path cannot be resolved locally: {remote_path!r}"
        ) from error
    if not stays_inside:
        raise ValueError(f"listed remote path leaves the destination: {remote_path!r}")
    return local_path


@remote_exception_handler
def sync_files_and_directories(
    remote_connection: RemoteConnection,
    remote_profiler_folder: str,
    destination_dir: Path,
    exclude_patterns=None,
    sid=None,
) -> SyncMethod:
    """Download files and directories using SFTP with progress reporting.

    Returns the transport actually used (``sftp``, or ``scp`` when the remote
    SFTP subsystem was unavailable and we fell back).
    """
    exclude_patterns = exclude_patterns or []

    # Ensure the destination directory exists
    destination_dir.mkdir(parents=True, exist_ok=True)

    logger.info(
        f"Starting SFTP sync from {remote_profiler_folder} to {destination_dir}"
    )

    # First, get list of all files and directories
    logger.info("Getting remote file and directory lists...")
    all_files = get_remote_file_list(
        remote_connection, remote_profiler_folder, exclude_patterns
    )
    all_dirs = get_remote_directory_list(
        remote_connection, remote_profiler_folder, exclude_patterns
    )

    # `find -type d` on an existing readable folder always returns at least
    # the folder itself, and `get_remote_directory_list` returns nothing when
    # it could not read the folder, so an empty dir list is the unambiguous
    # "listing failed" signal (permission denied on the folder, missing path,
    # timeout, etc.). The file listing says so with `None` instead, since a
    # folder can hold no files. An unreadable subfolder is neither: the
    # listings keep what `find` printed around it, unless that left no files
    # at all, when finishing would stamp an empty folder as synced. Surface
    # either as a real error rather than letting the loop fall through to a
    # misleading "0 files synced" FINISHED. The list helpers already log the
    # underlying stderr.
    if all_files is None or not all_dirs:
        if current_app.config["USE_WEBSOCKETS"]:
            # Emit FAILED before raising so the overlay closes even if a
            # caller swallows the exception; flush ordering matters because
            # `emit_file_status` treats FAILED as terminal and bypasses the
            # debounce.
            emit_file_status(
                FileProgress(
                    current_file_name="",
                    number_of_files=0,
                    percent_of_current=0,
                    finished_files=0,
                    status=FileStatus.FAILED,
                ),
                sid,
            )
        # 422, not 500: the remote path is user-supplied input that the
        # server *could* talk to over SSH but cannot read at the requested
        # location. Matches the precedent set by `AuthenticationFailedException`.
        raise RemoteConnectionException(
            message=(
                f"Could not list remote folder {remote_profiler_folder!r}. "
                "Check that the path exists and is readable by the SSH user."
            ),
            status=ConnectionTestStates.FAILED,
            http_status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
        )

    logger.info(f"Found {len(all_files)} files and {len(all_dirs)} directories to sync")

    # Create local directory structure
    logger.info("Creating local directory structure...")
    for remote_dir in all_dirs:
        try:
            local_dir = _local_destination(
                remote_dir, remote_profiler_folder, destination_dir
            )
        except ValueError as error:
            # %r: the name is the remote host's, and may hold a newline.
            logger.warning("Skipping unsafe remote directory %r: %s", remote_dir, error)
            continue
        try:
            local_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            # One folder this machine cannot make must not end the whole sync; the
            # files under it fail on their own and are counted.
            logger.warning("Could not create %s: %s", local_dir, error)

    # Refused before the totals are taken, so a name this sync will not fetch is not
    # counted as a file it failed to.
    files_to_download: List[tuple[str, int, Path]] = []
    for remote_file, remote_file_size in all_files:
        try:
            local_file = _local_destination(
                remote_file, remote_profiler_folder, destination_dir
            )
        except ValueError as error:
            logger.warning("Skipping unsafe remote file %r: %s", remote_file, error)
            continue
        files_to_download.append((remote_file, remote_file_size, local_file))

    # Files were listed and not one can be fetched: a backslash or an over-long path in
    # the folder the user chose refuses everything under it. Finishing here would stamp
    # an empty folder as synced, and the report would then fail to open with no reason.
    if all_files and not files_to_download:
        if current_app.config["USE_WEBSOCKETS"]:
            emit_file_status(
                FileProgress(
                    current_file_name="",
                    number_of_files=0,
                    percent_of_current=0,
                    finished_files=0,
                    status=FileStatus.FAILED,
                ),
                sid,
            )
        raise RemoteConnectionException(
            message=(
                f"Nothing was synced: none of the {len(all_files)} file(s) in "
                f"{remote_profiler_folder!r} has a path this sync can carry safely. "
                "A path may not hold a backslash or a control character, and may not "
                "be very long. The server log names each file and the reason."
            ),
            status=ConnectionTestStates.FAILED,
            http_status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
        )

    # Download files with progress reporting.
    #
    # NOTE: byte progress is file-granular, not streaming. SFTP gives us no
    # per-chunk callback, so `bytes_transferred` jumps up only after each
    # full file completes; the UI may look idle between updates while a
    # large file is in flight (compounded by the 500ms debounce in
    # emit_file_status). Acceptable for v1 — streaming byte progress would
    # require Paramiko or rsync.
    total_files = len(files_to_download)
    total_bytes = sum(size for _, size, _ in files_to_download)
    synced_this_run = {local_file for _, _, local_file in files_to_download}
    finished_files = 0
    failed_count = 0
    bytes_transferred = 0
    last_download_error: Optional[str] = None
    # Track the transport actually used this run rather than reading the
    # process-global fallback cache, so the reported method reflects *this*
    # sync (and this port), not a stale guess from a prior host.
    methods_used: set[SyncMethod] = set()

    logger.info(f"Starting download of {total_files} files...")

    # Skip all transfer-progress websocket emits when there's nothing to
    # download — STARTED is an *active* status on the client, so emitting it
    # for an empty folder would briefly open the overlay only to close it on
    # FINISHED below.
    should_emit_progress = current_app.config["USE_WEBSOCKETS"] and total_files > 0

    if should_emit_progress:
        emit_file_status(
            FileProgress(
                current_file_name="",
                number_of_files=total_files,
                percent_of_current=0,
                finished_files=0,
                bytes_transferred=0,
                bytes_total=total_bytes,
                current_file_size=0,
                status=FileStatus.STARTED,
            ),
            sid,
        )

    # One guard from STARTED to FINISHED: however the sync ends without FINISHED
    # (a fatal SSH error, failed downloads, the stamp failing, or a BaseException
    # such as a gevent timeout that `except Exception` lets past), it sends one
    # FAILED on the way out. Without a terminal status, a DOWNLOADING the debounce
    # has queued can land after the client has cleared the overlay on the failed
    # response and reopen it. Failures before STARTED send their own FAILED above.
    finished = False
    try:
        for remote_file, remote_file_size, local_file in files_to_download:
            relative_path = local_file.relative_to(destination_dir)
            try:
                if should_emit_progress:
                    emit_file_status(
                        FileProgress(
                            current_file_name=str(relative_path),
                            number_of_files=total_files,
                            percent_of_current=0,
                            finished_files=finished_files,
                            bytes_transferred=bytes_transferred,
                            bytes_total=total_bytes,
                            current_file_size=remote_file_size,
                            status=FileStatus.DOWNLOADING,
                        ),
                        sid,
                    )

                # Download the file using SFTP (or scp fallback)
                methods_used.add(
                    download_single_file_sftp(
                        remote_connection, remote_file, local_file
                    )
                )
                # A `-wal` or `-journal` an earlier sync left beside this file would be
                # read with the copy that has just replaced it.
                remove_stale_side_files(local_file, synced_this_run)

                finished_files += 1
                bytes_transferred += remote_file_size

                # Emit progress
                progress = FileProgress(
                    current_file_name=str(relative_path),
                    number_of_files=total_files,
                    percent_of_current=100,  # We don't get per-file progress with SFTP
                    finished_files=finished_files,
                    bytes_transferred=bytes_transferred,
                    bytes_total=total_bytes,
                    current_file_size=remote_file_size,
                    status=FileStatus.DOWNLOADING,
                )

                if should_emit_progress:
                    emit_file_status(progress, sid)

                if finished_files % 10 == 0:  # Log every 10 files
                    logger.info(f"Downloaded {finished_files}/{total_files} files")

            except (
                HostKeyVerificationException,
                AuthenticationException,
                NoValidConnectionsError,
                SSHException,
            ):
                # Fatal SSH errors must not be swallowed — the decorator maps host-key
                # and auth failures to actionable 422 responses; connectivity
                # (NoValidConnectionsError) surfaces as a 500. The guard below sends
                # FAILED on the way out.
                raise
            except Exception as e:
                last_download_error = f"{remote_file}: {e}"
                logger.error("Failed to download %s: %s", remote_file, e)
                failed_count += 1
                # Best-effort: try remaining files, but do not report success if any fail.
                continue

        # scp wins the label if any file needed the fallback; otherwise sftp.
        run_sync_method = (
            SyncMethod.SCP if SyncMethod.SCP in methods_used else SyncMethod.SFTP
        )

        sync_incomplete = total_files > 0 and finished_files < total_files
        if sync_incomplete:
            sync_method = run_sync_method
            logger.error(
                "%s sync incomplete: downloaded %s/%s files (%s failed). Last error: %s",
                sync_method.value,
                finished_files,
                total_files,
                failed_count,
                last_download_error or "unknown",
            )
            message = (
                f"Sync incomplete: downloaded {finished_files} of {total_files} "
                f"file(s) ({failed_count} failed) via {sync_method.value}."
            )
            if last_download_error:
                message = f"{message} Last error: {last_download_error}"
            raise RemoteConnectionException(
                message=message,
                status=ConnectionTestStates.FAILED,
                http_status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                detail=last_download_error,
                sync_method=sync_method.value,
            )

        # Only stamp success after every queued file downloaded.
        update_last_synced(destination_dir)

        final_progress = FileProgress(
            current_file_name="",
            number_of_files=total_files,
            percent_of_current=100,
            finished_files=finished_files,
            bytes_transferred=bytes_transferred,
            bytes_total=total_bytes,
            current_file_size=0,
            status=FileStatus.FINISHED,
        )

        if should_emit_progress:
            emit_file_status(final_progress, sid)
        finished = True
    finally:
        if should_emit_progress and not finished:
            emit_file_status(
                FileProgress(
                    current_file_name="",
                    number_of_files=total_files,
                    percent_of_current=0,
                    finished_files=finished_files,
                    bytes_transferred=bytes_transferred,
                    bytes_total=total_bytes,
                    current_file_size=0,
                    status=FileStatus.FAILED,
                ),
                sid,
            )

    logger.info(
        "%s sync completed. Downloaded %s/%s files.",
        run_sync_method.value,
        finished_files,
        total_files,
    )
    return run_sync_method


def get_remote_file_list(
    remote_connection: RemoteConnection, remote_folder: str, exclude_patterns=None
) -> Optional[List[tuple[str, int]]]:
    """Get a list of (path, size_bytes) for all files in the remote directory.

    Uses GNU find's -printf to fetch size and path in one SSH call; falls back
    to plain -type f (sizes = 0) if the remote find lacks -printf support.

    ``None`` when the folder could not be listed: the listing timed out, or
    `find` failed without printing a file. A folder holding no files is ``[]``.
    """
    exclude_patterns = exclude_patterns or []

    # GNU find: emit '<size>\t<path>\0' records. NUL terminator is illegal in
    # POSIX paths, so paths containing tabs/newlines round-trip safely; the
    # first '\t' in each record is the unambiguous separator between the
    # decimal size and the path. Falls back below if -printf is unsupported.
    quoted_folder = remote_arg(remote_folder)
    ssh_cmd = _ssh_argv(
        remote_connection,
        RemoteCommand.from_shell_fragment(
            f"find {quoted_folder} -type f -printf '%s\\t%p\\0'"
        ),
    )

    result = _run_remote_listing(remote_connection, ssh_cmd, remote_folder, "file list")
    if result is None:
        return None

    records = [record for record in result.stdout.split("\x00") if record]
    stderr = (result.stderr or "").strip()
    # Only fall back when stderr indicates the remote find lacks -printf support
    # (BSD/busybox find variants). Other failures (permission denied, missing
    # directory, etc.) must not trigger a second SSH call that would hide the
    # real cause. A `find` that rejects -printf does so while parsing its
    # arguments, before printing anything; once it has printed records, stderr
    # is a partial listing's, naming folders whose names the remote chose.
    if result.returncode != 0 and not records and _is_unsupported_printf_error(stderr):
        logger.warning(
            "find -printf unsupported on remote (%s); retrying without size information.",
            stderr or "no stderr",
        )
        return _get_remote_file_list_without_sizes(
            remote_connection, remote_folder, exclude_patterns
        )

    _log_listing_exit(result, remote_folder, "file list", len(records))
    if result.returncode != 0 and not records:
        return None

    entries: List[tuple[str, int]] = []
    for record in records:
        size_str, separator, path_str = record.partition("\t")
        if not separator or not path_str or is_excluded(path_str, exclude_patterns):
            continue
        try:
            size = int(size_str)
        except ValueError:
            size = 0
        entries.append((path_str, size))

    return entries


def _get_remote_file_list_without_sizes(
    remote_connection: RemoteConnection,
    remote_folder: str,
    exclude_patterns: List[str],
) -> Optional[List[tuple[str, int]]]:
    """Fallback when GNU find -printf is unavailable. Sizes default to 0.

    ``None`` when the folder could not be listed, as for `get_remote_file_list`.
    """
    # NUL-separated like the -printf records, so a name holding a newline stays
    # one path. BSD find, busybox and GNU find all have -print0.
    ssh_cmd = _ssh_argv(
        remote_connection,
        RemoteCommand.of("find", remote_folder, "-type", "f", "-print0"),
    )
    result = _run_remote_listing(remote_connection, ssh_cmd, remote_folder, "file list")
    if result is None:
        return None

    paths = [path for path in result.stdout.split("\x00") if path]
    _log_listing_exit(result, remote_folder, "file list", len(paths))
    if result.returncode != 0 and not paths:
        return None
    return [(path, 0) for path in paths if not is_excluded(path, exclude_patterns)]


def _names_a_path_inside(stderr: str, folder: str) -> bool:
    """Whether `find` reported on a path inside ``folder``, which it reached by reading it.

    Matched on the path, which `find` echoes as given. A trailing slash on
    ``folder`` is the folder itself when what follows ends its error's path:
    at most a space and one mark that closes a quote (', ’, “, », 」 and the
    like), then a colon. A name inside it, even one starting with a colon or a
    quote, continues with more of the name.
    """
    inside = (
        re.escape(folder.rstrip("/")) + r"/+" + r"(?!\s?[^\w\s/]?:(?:\s|$))" + r"(?=.)"
    )
    return re.search(inside, stderr, re.MULTILINE) is not None


def get_remote_directory_list(
    remote_connection: RemoteConnection, remote_folder: str, exclude_patterns=None
) -> List[str]:
    """Get a list of all directories in the remote directory recursively, applying exclusion patterns."""
    exclude_patterns = exclude_patterns or []

    # Build SSH command to find all directories recursively (never prompts for password)
    ssh_cmd = _ssh_argv(
        remote_connection,
        RemoteCommand.of("find", remote_folder, "-type", "d"),
    )

    result = _run_remote_listing(
        remote_connection, ssh_cmd, remote_folder, "directory list"
    )
    if result is None:
        return []

    all_dirs = [line.strip() for line in result.stdout.splitlines() if line.strip()]

    # The only directory `find` can print before failing to read the root is the
    # root itself (GNU prints it, BSD does not), and the sync reads an empty list
    # as "this folder could not be listed". Counted before the exclusions, since
    # an excluded subfolder still shows the root was read. So does an error about
    # a path inside the root, for a root whose only subfolder `find` could not
    # examine, which leaves the root alone in the listing.
    #
    # Neither reads the wording of stderr, which differs between GNU, BSD and bfs
    # and follows the remote locale, quotes included. Were one misread, the sync
    # would still fail: `find` prints no file from a root it could not read, and
    # the file listing returns ``None``.
    if (
        result.returncode != 0
        and len(all_dirs) <= 1
        and not _names_a_path_inside(result.stderr or "", remote_folder)
    ):
        _log_listing_exit(result, remote_folder, "directory list", 0)
        return []
    _log_listing_exit(result, remote_folder, "directory list", len(all_dirs))

    return [
        dir_path for dir_path in all_dirs if not is_excluded(dir_path, exclude_patterns)
    ]


def download_single_file_scp(
    remote_connection: RemoteConnection, remote_file: str, local_file: Path
) -> SyncMethod:
    """Download a single file using scp (when the remote SFTP subsystem is disabled)."""
    local_file.parent.mkdir(parents=True, exist_ok=True)
    remote_spec = remote_scp_target(remote_connection, remote_file)
    scp_cmd = _scp_cmd_prefix(remote_connection) + [remote_spec, str(local_file)]
    try:
        subprocess.run(
            scp_cmd,
            capture_output=True,
            text=True,
            encoding=SSH_OUTPUT_ENCODING,
            errors=SSH_OUTPUT_ERRORS,
            check=True,
            timeout=300,
        )
        logger.debug("Downloaded via scp: %s -> %s", remote_file, local_file)
        return SyncMethod.SCP
    except subprocess.CalledProcessError as e:
        logger.error(
            "scp download failed for %s (rc=%s): %s",
            remote_file,
            e.returncode,
            (e.stderr or "").strip() or "no stderr",
        )
        # `scp` exits 1, not ssh's 255, when its ssh child fails, so a host-key
        # failure is recognised from stderr instead.
        if e.returncode == 255 or is_ssh_host_key_verification_error(e.stderr):
            handle_ssh_subprocess_error(e, remote_connection)  # always raises
        detail = (e.stderr or "").strip() or "no stderr"
        raise RuntimeError(f"Failed to download {remote_file}: {detail}")
    except subprocess.TimeoutExpired:
        logger.error("Timeout downloading file via scp: %s", remote_file)
        raise RuntimeError(f"Timeout downloading {remote_file}")


def download_single_file_sftp(
    remote_connection: RemoteConnection, remote_file: str, local_file: Path
) -> SyncMethod:
    """Download a single file using SFTP, falling back to scp when needed.

    Returns the transport actually used for this file.
    """
    transfer_key = _remote_transfer_key(remote_connection)
    if transfer_key in _sftp_subsystem_unavailable:
        return download_single_file_scp(remote_connection, remote_file, local_file)

    sftp_cmd = _sftp_cmd_prefix(remote_connection)
    # A batch that cannot be written safely raises ValueError here, before anything is
    # run or created.
    sftp_commands = sftp_get_batch(remote_file, local_file)
    local_file.parent.mkdir(parents=True, exist_ok=True)

    try:
        subprocess.run(
            sftp_cmd,
            input=sftp_commands,
            capture_output=True,
            text=True,
            # Not the locale's: sftp must read the bytes the batch rules checked.
            encoding=SFTP_BATCH_ENCODING,
            # For sftp's stderr, which may quote a name in any encoding.
            errors="replace",
            check=True,
            timeout=300,  # 5 minute timeout per file
        )
        logger.debug("Downloaded via sftp: %s -> %s", remote_file, local_file)
        return SyncMethod.SFTP

    except subprocess.CalledProcessError as e:
        stderr = e.stderr or ""
        if _is_sftp_subsystem_unavailable(stderr):
            logger.warning(
                "SFTP subsystem unavailable on %s@%s:%s; using scp for remaining files",
                remote_connection.username,
                remote_connection.host,
                remote_connection.port,
            )
            _sftp_subsystem_unavailable.add(transfer_key)
            return download_single_file_scp(remote_connection, remote_file, local_file)
        logger.error(
            "Error downloading file %s (rc=%s): %s",
            remote_file,
            e.returncode,
            stderr.strip() or "no stderr",
        )
        if e.returncode == 255:  # SSH protocol errors
            handle_ssh_subprocess_error(e, remote_connection)  # always raises
        detail = stderr.strip() or "no stderr"
        raise RuntimeError(f"Failed to download {remote_file}: {detail}")
    except subprocess.TimeoutExpired:
        logger.error("Timeout downloading file: %s", remote_file)
        raise RuntimeError(f"Timeout downloading {remote_file}")
    except Exception as e:
        logger.error(
            "Error downloading file %s: %s: %s",
            remote_file,
            type(e).__name__,
            e,
        )
        raise RuntimeError(f"Failed to download {remote_file}: {type(e).__name__}: {e}")


def _profiler_config_paths(
    remote_connection: RemoteConnection, config_path: str
) -> List[str]:
    """The config file(s) that describe a memory report, the one to read first.

    A single-host report has ``config_path`` itself; a multihost one has ranked
    ``config_*_of_*.json`` beside it instead. Empty when the report has neither.
    Raises ``CalledProcessError`` when the ranked listing fails.
    """
    if _remote_file_exists(remote_connection, config_path):
        return [config_path]

    folder_str = str(Path(config_path).parent).rstrip("/")
    # One argv after user@host: OpenSSH may wrap multi-arg remote commands in
    # `sh -c` on the server and break `for ...; do ...; done`. Pass a single
    # `bash -lc '<script>'` string instead. Use find so the script has no
    # shell loop syntax.
    inner = (
        f"find {remote_arg(folder_str)} -maxdepth 1 "
        "-name 'config_*_of_*.json' -print"
    )
    list_cmd = _ssh_argv(
        remote_connection,
        RemoteCommand.of("bash", "-lc", inner),
    )
    result = subprocess.run(
        list_cmd,
        capture_output=True,
        text=True,
        encoding=SSH_OUTPUT_ENCODING,
        errors=SSH_OUTPUT_ERRORS,
        check=True,
        timeout=_ssh_subprocess_timeout_seconds(),
    )
    lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
    by_base = {Path(l).name: l for l in lines}
    ordered = ranked_profiler_config_basenames(by_base.keys())
    return [by_base[n] for n in ordered]


def _remote_file_exists(remote_connection: RemoteConnection, path: str) -> bool:
    test_cmd = _ssh_argv(remote_connection, RemoteCommand.of("test", "-f", path))
    result = subprocess.run(
        test_cmd,
        capture_output=True,
        text=True,
        encoding=SSH_OUTPUT_ENCODING,
        errors=SSH_OUTPUT_ERRORS,
        timeout=_ssh_remote_check_timeout_seconds(),
    )
    return result.returncode == 0


def _latest_remote_mtime(
    remote_connection: RemoteConnection, paths: List[str]
) -> Optional[int]:
    """The newest readable time among ``paths``, or None when none can be read."""
    return max(
        (
            mtime
            for mtime in _remote_directory_mtimes(remote_connection, paths)
            if mtime is not None
        ),
        default=None,
    )


def get_remote_profiler_folder_from_config_path(
    remote_connection: RemoteConnection, config_path: str
) -> RemoteReportFolder:
    """Read a remote config file and return RemoteFolder object."""
    folder_path = Path(config_path).parent
    parent_folder_name = folder_path.name
    folder_str = str(folder_path).rstrip("/")

    try:
        config_paths = _profiler_config_paths(remote_connection, str(Path(config_path)))

        if not config_paths:
            return RemoteReportFolder(
                remotePath=folder_str,
                reportName=parent_folder_name,
                lastModified=int(time.time()),
            )

        # The batch reader never raises for an unreadable time, so a remote whose
        # `stat` cannot answer still gets its report name read below.
        last_modified = _latest_remote_mtime(remote_connection, config_paths)
        cat_cmd = _ssh_argv(remote_connection, RemoteCommand.of("cat", config_paths[0]))
        raw_json = subprocess.run(
            cat_cmd,
            capture_output=True,
            text=True,
            encoding=SSH_OUTPUT_ENCODING,
            errors=SSH_OUTPUT_ERRORS,
            check=True,
            timeout=_ssh_subprocess_timeout_seconds(),
        ).stdout
        data = json.loads(raw_json)
        report_name = data.get("report_name") if isinstance(data, dict) else None

        return RemoteReportFolder(
            remotePath=folder_str,
            reportName=report_name,
            lastModified=int(time.time()) if last_modified is None else last_modified,
        )

    except subprocess.CalledProcessError as e:
        logger.error(f"SSH command failed while reading config: {e}")
        logger.error(f"stderr: {e.stderr}")

        if e.returncode == 255:  # SSH returns 255 for SSH protocol errors
            handle_ssh_subprocess_error(e, remote_connection)
        # Fall back to current time if we can't get modification time.
        return RemoteReportFolder(
            remotePath=folder_str,
            reportName=parent_folder_name,
            lastModified=int(time.time()),
        )
    except (json.JSONDecodeError, ValueError) as e:
        logger.error(f"Error parsing config file {config_path}: {e}")
        # Fall back to current time and no report name
        return RemoteReportFolder(
            remotePath=folder_str,
            reportName=parent_folder_name,
            lastModified=int(time.time()),
        )


def _describe_remote_report_folder(
    remote_connection: RemoteConnection,
    remote_path: str,
    *,
    last_modified: int,
    report_name: Optional[str] = None,
) -> RemoteReportFolder:
    """Build the wire type, including the local name this report syncs to."""
    qualify_rank = bool(remote_connection.multihostPerformance)

    return RemoteReportFolder(
        remotePath=remote_path,
        reportName=report_name or Path(remote_path).name,
        lastModified=last_modified,
        syncedName=folder_segment_from_remote_path(
            remote_path, qualify_rank=qualify_rank
        ),
        rank=rank_from_remote_path(remote_path) if qualify_rank else None,
    )


def get_remote_performance_folders_from_paths(
    remote_connection: RemoteConnection, profile_folders: List[str]
) -> List[RemoteReportFolder]:
    """Describe each performance report folder, reading all mtimes in one batch."""
    mtimes = _remote_directory_mtimes(remote_connection, profile_folders)
    now = int(time.time())
    folders = []

    for profile_folder, mtime in zip(profile_folders, mtimes):
        if mtime is None:
            logger.warning(
                f"Could not get modification time for {profile_folder}, using current time"
            )
        folders.append(
            _describe_remote_report_folder(
                remote_connection,
                profile_folder,
                last_modified=now if mtime is None else mtime,
            )
        )

    return folders


@remote_exception_handler
def read_remote_report_last_modified(
    remote_connection: RemoteConnection,
    folder: RemoteReportFolder,
    *,
    is_profiler: bool,
) -> int:
    """Re-read one report's ``lastModified`` the way its listing does.

    A memory report is timed by its config file(s), a performance report by its
    folder, so a refreshed row sorts exactly where a fresh listing would put it.
    An unreadable time keeps ``folder.lastModified``.
    """
    if is_profiler:
        # Only the times are wanted, so unlike the listing this never reads the
        # config itself: one round trip fewer, and no JSON to fail on.
        try:
            timed_paths = _profiler_config_paths(
                remote_connection, str(Path(folder.remotePath) / TEST_CONFIG_FILE)
            )
        except subprocess.CalledProcessError as e:
            if e.returncode == 255:
                handle_ssh_subprocess_error(e, remote_connection)
            return folder.lastModified
    else:
        timed_paths = [folder.remotePath]

    if not timed_paths:
        return folder.lastModified
    mtime = _latest_remote_mtime(remote_connection, timed_paths)
    return folder.lastModified if mtime is None else mtime


@remote_exception_handler
def read_remote_file(
    remote_connection,
    remote_path=None,
):
    """Read a remote file using SSH cat command."""
    if remote_path:
        path = Path(remote_path)
    else:
        path = Path(remote_connection.profilerPath)

    ssh_client = SSHClient(remote_connection)
    return ssh_client.read_file(path, timeout=30)


class RemoteSearchRootState(Enum):
    """What the search settled about its root before matching anything under it.

    ``UNKNOWN`` is the honest answer when no reply came back at all: a timeout
    has not established that the root is there, and calling it ``PRESENT``
    would report an absence of reports under a directory never reached.

    ``NOT_A_DIRECTORY`` is a root that is there and still cannot hold reports —
    a path pointing at a file. Neither "missing" nor "empty" describes it, and
    both are advice the user would act on wrongly.
    """

    PRESENT = "present"
    MISSING = "missing"
    NOT_A_DIRECTORY = "not_a_directory"
    UNKNOWN = "unknown"


class RemoteFolderSearch(NamedTuple):
    """Folders the search matched, and what it settled about its root.

    One remote command answers both, but what the root's state *means* belongs
    to the caller: the connection test reports anything other than ``PRESENT``
    as a failed path, while the listing flows treat them all the same as a path
    holding nothing.
    """

    folders: List[str]
    root_state: RemoteSearchRootState


def _find_performance_report_folders(
    remote_connection: RemoteConnection,
    timeout_seconds: Optional[float] = None,
) -> RemoteFolderSearch:
    """Remote performance report folders, honouring the connection's layout."""
    performance_path = remote_connection.performancePath
    if not performance_path:
        return RemoteFolderSearch(folders=[], root_state=RemoteSearchRootState.UNKNOWN)

    if not remote_connection.multihostPerformance:
        return find_folders_by_files(
            remote_connection,
            performance_path,
            [TEST_PROFILER_FILE],
            timeout_seconds=timeout_seconds,
        )

    return find_folders_by_files(
        remote_connection,
        performance_path,
        [TEST_PROFILER_FILE],
        subdirectory_glob=MULTIHOST_REPORT_PARENT_GLOB,
        # A candidate whose rank we cannot read back would sync to an unqualified
        # folder and collide with the other ranks of the same launch.
        directory_filter=lambda path: rank_from_remote_path(path) is not None,
        timeout_seconds=timeout_seconds,
    )


class RemoteReportPathOutcome(NamedTuple):
    """What one configured path's search settled, whether or not it succeeded.

    ``error_message`` set means the search raised against this path in
    particular — an unreadable root, say — and it is the outcome, ``root_state``
    standing at ``UNKNOWN`` only because nothing was settled. Read the two in
    that order rather than as independent fields.
    """

    # Not `count`: `NamedTuple` inherits `tuple.count` and a field cannot shadow it.
    root_state: RemoteSearchRootState
    report_count: int = 0
    error_message: Optional[str] = None
    error_detail: Optional[str] = None
    # The failure's class: ``REPORT_PATH_FAILED`` where the search knows the path is the
    # problem, or a connection reason such as a transport error mid-search. ``None`` for a
    # failure nobody classified, which the client counts as ``other``.
    error_reason: Optional[RemoteConnectionFailureReason] = None


class RemoteReportSearchResults(NamedTuple):
    """What each kind's path settled; ``None`` when that path is not configured.

    A path that fails carries its failure here rather than raising, so a bad
    path costs the other path's answer nothing.
    """

    profiler: Optional[RemoteReportPathOutcome]
    performance: Optional[RemoteReportPathOutcome]


@remote_exception_handler
def _converted_search(
    remote_connection: RemoteConnection, search: Callable[[], RemoteFolderSearch]
) -> RemoteFolderSearch:
    """Run one search with the ``SSHException`` family already converted.

    The searches raise that family rather than ``RemoteConnectionException``, so
    without this frame the conversion would only happen on the way out of
    ``check_remote_path_for_reports`` — above the per-path handling, which is
    exactly where one path's transient failure takes the other path's answer
    with it. Converting here instead lets ``_search_report_path`` apply the
    verdict test it already applies.
    """
    return search()


def _search_report_path(
    remote_connection: RemoteConnection,
    search: Callable[[], RemoteFolderSearch],
) -> RemoteReportPathOutcome:
    """Run one path's search, keeping a failure that is only about that path.

    A failure that is the connection's verdict (rejected credentials, an
    untrusted host key) is re-raised instead: reporting it as one path's line
    would name the wrong culprit and leave the other path looking unanswered.
    Anything else — including a transport error that happens to be transient —
    is this path's line, so the other path keeps whatever it already answered.
    A genuinely dead connection therefore says the same thing twice, which is
    honest and unreachable from a cold start: ``test_ssh_connection`` runs first
    and short-circuits the search entirely.
    """
    try:
        found = _converted_search(remote_connection, search)
    except RemoteConnectionException as err:
        if err.is_connection_verdict:
            raise
        logger.error(err.message)
        return RemoteReportPathOutcome(
            root_state=RemoteSearchRootState.UNKNOWN,
            error_message=err.message,
            error_detail=err.detail,
            error_reason=err.reason,
        )

    return RemoteReportPathOutcome(
        root_state=found.root_state, report_count=len(found.folders)
    )


@remote_exception_handler
def check_remote_path_for_reports(
    remote_connection: RemoteConnection,
) -> RemoteReportSearchResults:
    """Search each configured path for reports, one SSH round trip each.

    Every configured path is searched and answered, including when an earlier
    one failed: the searches are independent, so a path the user typed wrongly
    says nothing about the path they typed correctly.

    The searches share one timeout budget rather than taking the full one each.
    A host where ``find`` hangs would otherwise hold this request for twice the
    configured timeout, and a hang is a fact about the host, not about either
    path — so the second search inherits whatever the first left, and reports
    its own line either way.
    """
    deadline = time.monotonic() + _ssh_subprocess_timeout_seconds()

    def remaining_seconds() -> float:
        return max(0.0, deadline - time.monotonic())

    profiler: Optional[RemoteReportPathOutcome] = None
    if remote_connection.profilerPath:
        profiler = _search_report_path(
            remote_connection,
            lambda: find_folders_by_files(
                remote_connection,
                remote_connection.profilerPath,
                [TEST_DB_FILE],
                timeout_seconds=remaining_seconds(),
            ),
        )
    else:
        logger.info("No memory report path configured; skipping check")

    performance: Optional[RemoteReportPathOutcome] = None
    if remote_connection.performancePath:
        performance = _search_report_path(
            remote_connection,
            lambda: _find_performance_report_folders(
                remote_connection, timeout_seconds=remaining_seconds()
            ),
        )
    else:
        logger.info("No performance path configured; skipping check")

    return RemoteReportSearchResults(profiler=profiler, performance=performance)


def _report_search_command(
    root_folder: str, subdirectory_glob: Optional[str], file_names: List[str]
) -> str:
    """Remote command listing report directories in one round trip.

    Without ``subdirectory_glob``, candidates are the immediate children of
    ``root_folder``. With it, candidates sit directly below a matching relative
    subpath, so the search depth follows the number of glob segments. Only
    directories holding one of ``file_names`` are printed.

    The root's own existence is settled here rather than by a preceding
    ``test -e`` over its own SSH connection: ``find`` cannot distinguish "the
    path is not there" from "nothing under it matched", and the connection test
    has to tell a user those apart.
    """
    # A configured trailing slash is normalised out of both the root and the
    # pattern below. GNU and BSD `find` disagree on whether the root it echoes
    # keeps that slash, so a pattern built around either spelling matches
    # nothing on the other implementation.
    root = root_folder.rstrip("/")
    search_root = root or "/"

    if subdirectory_glob is None:
        depth = 1
        path_filter = ""
    else:
        # `*` matches `/` in a `-path` pattern, so pinning min and max depth to
        # the same value is what stops the glob spanning segments and matching a
        # deeper accidental layout.
        depth = 1 + len(subdirectory_glob.split("/"))
        # Fully quoted, not `remote_glob_arg`: this `*` is part of a `-path` pattern
        # that `find` itself matches, so the shell must not expand it.
        path_filter = f" -path {remote_arg(f'{root}/{subdirectory_glob}/*')}"

    # The report-file test runs inside `find` rather than as a follow-up command
    # per candidate: the multihost layout multiplies candidates by the rank
    # count, and `_ssh_cmd_prefix` sets up no connection sharing, so a round trip
    # each meant a full TCP and auth handshake per rank per report.
    # `{}` is find's own placeholder for the candidate directory, so this quotes a
    # pattern find expands rather than a path the shell should resolve.
    tests = " -o ".join(
        f"-exec test -f {remote_arg('{}/' + file_name)} ';'" for file_name in file_names
    )

    # `test -e` first, matching what the standalone path check used to run, so a
    # path whose parent is unreadable still reports as absent rather than as a
    # file. `test -d` then separates a path pointing at a file from a directory
    # holding nothing, which `find` alone reports identically.
    #
    # `-H` because both probes resolve symlinks and bare `find` does not: a root
    # symlinked to the real report directory passes `test -d`, then `find` refuses
    # to descend through it and prints nothing, so the reports sitting there are
    # reported as a path holding none. `-H` resolves the root only, leaving
    # symlinks *under* it unfollowed so the search cannot wander off the tree.
    return (
        f"test -e {remote_arg(search_root)} || exit {_MISSING_ROOT_EXIT_CODE}; "
        f"test -d {remote_arg(search_root)} || exit {_NOT_A_DIRECTORY_EXIT_CODE}; "
        f"find -H {remote_arg(search_root)} "
        f"-mindepth {depth} -maxdepth {depth} -type d{path_filter} "
        f"'(' {tests} ')' -print"
    )


def _permission_denied_path(stderr: str) -> Optional[str]:
    """The directory `find` could not read, so the error names it and not the root."""
    match = re.search(r"find: [‘'\"]?(.+?)[’'\"]?: Permission denied", stderr)
    return match.group(1) if match else None


def _remote_directory_mtimes(
    remote_connection: RemoteConnection, directories: List[str]
) -> List[Optional[int]]:
    """Modification times for ``directories`` (or files), batched into one round trip each.

    ``stat`` is invoked per path inside a single remote shell so that a path it
    cannot read yields a blank line, keeping the results aligned with the input.
    The ``stat`` flavour is picked once per shell (see ``_PORTABLE_MTIME_FUNCTION``).
    """
    mtimes: List[Optional[int]] = []

    for index in range(0, len(directories), _MTIME_BATCH_SIZE):
        batch = directories[index : index + _MTIME_BATCH_SIZE]
        quoted = " ".join(remote_arg(directory) for directory in batch)
        script = (
            f"{_PORTABLE_MTIME_FUNCTION} ; "
            # The space before `;` keeps it a separate shell token from the last
            # quoted path.
            f'for p in {quoted} ; do mtime "$p" 2>/dev/null || echo; done'
        )
        # Run through `sh` rather than the login shell, which may be csh, tcsh or
        # fish and reject this POSIX syntax.
        ssh_cmd = _ssh_argv(remote_connection, RemoteCommand.of("sh", "-c", script))

        try:
            result = subprocess.run(
                ssh_cmd,
                capture_output=True,
                text=True,
                encoding=SSH_OUTPUT_ENCODING,
                errors=SSH_OUTPUT_ERRORS,
                timeout=_ssh_subprocess_timeout_seconds(),
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "Timed out reading modification times for %d paths", len(batch)
            )
            mtimes.extend([None] * len(batch))
            continue

        _raise_for_ssh_exit(result, ssh_cmd, remote_connection)

        lines = result.stdout.splitlines() if result.stdout else []
        for offset in range(len(batch)):
            line = lines[offset].strip() if offset < len(lines) else ""
            try:
                mtimes.append(int(line))
            except ValueError:
                mtimes.append(None)

    return mtimes


def find_folders_by_files(
    remote_connection: RemoteConnection,
    root_folder: str,
    file_names: List[str],
    subdirectory_glob: Optional[str] = None,
    directory_filter: Optional[Callable[[str], bool]] = None,
    timeout_seconds: Optional[float] = None,
) -> RemoteFolderSearch:
    """Search for remote folders containing any of ``file_names``.

    By default these are report folders directly under ``root_folder``. Pass
    ``subdirectory_glob`` to look one level deeper instead, through intervening
    directories whose names match the glob, and ``directory_filter`` to drop
    candidates the glob cannot exclude before they cost an SSH round trip.

    ``timeout_seconds`` overrides the configured budget for this one search, so
    a caller running several of them can hold them to one shared deadline rather
    than to the full budget each.
    """
    if not root_folder or not file_names:
        # Nothing was asked of the remote host, so nothing is known about the root.
        return RemoteFolderSearch(folders=[], root_state=RemoteSearchRootState.UNKNOWN)

    if timeout_seconds is None:
        timeout_seconds = _ssh_subprocess_timeout_seconds()
    elif timeout_seconds <= 0:
        # A shared deadline already spent. Spawning ssh only to kill it would
        # report the same UNKNOWN a second later, having held the request longer.
        logger.error(f"No time left to search for folders in: {root_folder}")
        return RemoteFolderSearch(folders=[], root_state=RemoteSearchRootState.UNKNOWN)

    ssh_cmd = _ssh_argv(
        remote_connection,
        RemoteCommand.from_shell_fragment(
            _report_search_command(root_folder, subdirectory_glob, file_names)
        ),
    )

    try:
        result = subprocess.run(
            ssh_cmd,
            capture_output=True,
            text=True,
            # Escaped, not replaced, so a name that is not UTF-8 can be told apart and
            # left out below. Stderr is replaced straight after, before it is read.
            encoding=_LISTING_ENCODING,
            errors=_LISTING_ERRORS,
            # The probes run inside this call, so it inherits the longer budget.
            # Deliberately not `check=True`: `find` exits nonzero for an unreadable
            # subtree after printing everything it did match, and those matches are
            # still reports. The return code is inspected below instead.
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        logger.error(f"Timeout finding folders in: {root_folder}")
        return RemoteFolderSearch(folders=[], root_state=RemoteSearchRootState.UNKNOWN)

    listed = result.stdout or ""
    # Only the names need the escape: anything else read from here, stderr in a
    # message or log above all, is replaced so no lone surrogate reaches it.
    result.stdout = replace_undecodable_bytes(listed)
    result.stderr = replace_undecodable_bytes(result.stderr or "")

    if result.returncode == _MISSING_ROOT_EXIT_CODE:
        logger.info("Search root does not exist or cannot be accessed: %s", root_folder)
        return RemoteFolderSearch(folders=[], root_state=RemoteSearchRootState.MISSING)

    if result.returncode == _NOT_A_DIRECTORY_EXIT_CODE:
        logger.info("Search root is not a directory: %s", root_folder)
        return RemoteFolderSearch(
            folders=[], root_state=RemoteSearchRootState.NOT_A_DIRECTORY
        )

    matched_folders = [
        directory.strip() for directory in listed.splitlines() if directory.strip()
    ]
    # A folder whose name is not UTF-8 cannot be shown or synced faithfully: replaced,
    # it would sort as the newest report, collide with a sibling differing only in
    # those bytes, and sync whatever folder really bears the replaced name.
    readable_folders = [d for d in matched_folders if not has_undecodable_bytes(d)]
    if len(readable_folders) < len(matched_folders):
        logger.warning(
            "Left out %d folder(s) under %s whose names are not UTF-8",
            len(matched_folders) - len(readable_folders),
            root_folder,
        )
    matched_folders = readable_folders
    if directory_filter is not None:
        matched_folders = [
            directory for directory in matched_folders if directory_filter(directory)
        ]

    if result.returncode != 0:
        _raise_for_ssh_exit(result, ssh_cmd, remote_connection)
        stderr = result.stderr or ""
        # `find` exits nonzero for any subtree it could not read, having already
        # printed everything it did match. Reports it found are still reports.
        if matched_folders:
            logger.warning(
                "Search under %s reported errors but matched %d directories: %s",
                root_folder,
                len(matched_folders),
                stderr.strip(),
            )
        elif "permission denied" in stderr.lower():
            unreadable = _permission_denied_path(stderr) or root_folder
            error_msg = (
                f"Permission denied accessing '{unreadable}'. "
                f"The user '{remote_connection.username}' does not have read access to this directory. "
                "Please check directory permissions on the remote server or choose a different path."
            )
            logger.error(f"Error finding folders: {stderr}")
            raise RemoteConnectionException(
                message=error_msg,
                status=ConnectionTestStates.FAILED,
                detail=stderr.strip() or None,
                reason=RemoteConnectionFailureReason.REPORT_PATH_FAILED,
            )
        else:
            logger.error(f"Error finding folders: {stderr}")

    return RemoteFolderSearch(
        folders=matched_folders, root_state=RemoteSearchRootState.PRESENT
    )


@remote_exception_handler
def get_remote_performance_folders(
    remote_connection: RemoteConnection,
) -> List[RemoteReportFolder]:
    """Return a list of remote folders containing a profile_log_device file."""
    performance_paths = []

    if remote_connection.performancePath:
        performance_paths = _find_performance_report_folders(remote_connection).folders
    else:
        logger.info("No performance path configured for this connection")
        return []

    if not performance_paths:
        logger.info(
            "No performance reports found under path: %s (searching %s)",
            remote_connection.performancePath,
            (
                f"{MULTIHOST_REPORT_LAYOUT_HINT}/<report> subdirectories"
                if remote_connection.multihostPerformance
                else "immediate subdirectories"
            ),
        )
        return []

    remote_folder_data = get_remote_performance_folders_from_paths(
        remote_connection, performance_paths
    )

    return sorted(remote_folder_data, key=remote_folder_newest_first_key)


@remote_exception_handler
def get_remote_profiler_folders(
    remote_connection: RemoteConnection,
) -> List[RemoteReportFolder]:
    """Return a list of remote folders containing a db.sqlite file."""
    profiler_paths = []

    if remote_connection.profilerPath:
        profiler_paths = find_folders_by_files(
            remote_connection, remote_connection.profilerPath, [TEST_DB_FILE]
        ).folders
    else:
        logger.info("No memory report path configured for this connection")
        return []

    if not profiler_paths:
        logger.info(
            "No memory reports found under path: %s",
            remote_connection.profilerPath,
        )
        return []

    remote_folder_data = []
    for path in profiler_paths:
        remote_folder = get_remote_profiler_folder_from_config_path(
            remote_connection, str(Path(path).joinpath(TEST_CONFIG_FILE))
        )
        remote_folder.syncedName = folder_segment_from_remote_path(
            remote_folder.remotePath
        )
        remote_folder_data.append(remote_folder)

    return sorted(remote_folder_data, key=remote_folder_newest_first_key)


def _safe_sync_destination_segment(
    remote_folder_path: str, *, qualify_rank: bool = False
) -> str:
    """Collapse remotePath to a single local folder segment; reject ``.`` / ``..`` / empty."""
    segment = folder_segment_from_remote_path(
        remote_folder_path, qualify_rank=qualify_rank
    )
    if not segment:
        raise RemoteConnectionException(
            message="Invalid report path",
            status=ConnectionTestStates.FAILED,
            http_status_code=HTTPStatus.BAD_REQUEST,
        )
    return segment


@remote_exception_handler
def sync_remote_profiler_folders(
    remote_connection: RemoteConnection,
    remote_folder_path: str,
    path_prefix: str,
    exclude_patterns: Optional[List[str]] = None,
    sid=None,
) -> SyncMethod:
    """Main function to sync test folders, handles both compressed and individual syncs."""
    profiler_folder = _safe_sync_destination_segment(remote_folder_path)
    destination_dir = Path(
        current_app.config["REPORT_DATA_DIRECTORY"],
        path_prefix,
        remote_connection.host,
        current_app.config["PROFILER_DIRECTORY_NAME"],
        profiler_folder,
    )
    destination_dir.mkdir(parents=True, exist_ok=True)

    return sync_files_and_directories(
        remote_connection, remote_folder_path, destination_dir, exclude_patterns, sid
    )


@remote_exception_handler
def sync_remote_performance_folders(
    remote_connection: RemoteConnection,
    path_prefix: str,
    performance: RemoteReportFolder,
    exclude_patterns: Optional[List[str]] = None,
    sid=None,
) -> SyncMethod:
    remote_folder_path = performance.remotePath
    profile_folder = _safe_sync_destination_segment(
        remote_folder_path,
        qualify_rank=bool(remote_connection.multihostPerformance),
    )
    destination_dir = Path(
        current_app.config["REPORT_DATA_DIRECTORY"],
        path_prefix,
        remote_connection.host,
        current_app.config["PERFORMANCE_DIRECTORY_NAME"],
        profile_folder,
    )
    destination_dir.mkdir(parents=True, exist_ok=True)
    return sync_files_and_directories(
        remote_connection, remote_folder_path, destination_dir, exclude_patterns, sid
    )
