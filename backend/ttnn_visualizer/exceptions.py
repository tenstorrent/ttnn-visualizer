# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import sqlite3
from http import HTTPStatus
from typing import TYPE_CHECKING, Optional

from flask import jsonify
from ttnn_visualizer.enums import (
    ConnectionTestStates,
    HostKeyIssue,
    RemoteConnectionFailureReason,
)
from werkzeug.exceptions import HTTPException

if TYPE_CHECKING:
    # Only for the annotation: importing models at runtime would make every module
    # that raises an SSH error pull in SQLAlchemy and the Flask extensions.
    from ttnn_visualizer.models import HostKeyStatus


def error_payload(
    status: HTTPStatus,
    message: Optional[str] = None,
    detail: Optional[str] = None,
    sync_method: Optional[str] = None,
    reason: Optional[str] = None,
) -> dict[str, str]:
    """The body ``error_response`` sends, shared with callers without ``jsonify``."""
    payload = {"error": message or status.phrase}
    if detail:
        payload["detail"] = detail
    if sync_method:
        payload["syncMethod"] = sync_method
    if reason:
        # A stable code the frontend can match, where `error` is for people.
        payload["reason"] = reason
    return payload


def error_response(
    status: HTTPStatus,
    message: Optional[str] = None,
    detail: Optional[str] = None,
    sync_method: Optional[str] = None,
    reason: Optional[str] = None,
):
    return jsonify(error_payload(status, message, detail, sync_method, reason)), status


def response_bad_request(
    message: Optional[str] = None,
    detail: Optional[str] = None,
    reason: Optional[str] = None,
):
    return error_response(HTTPStatus.BAD_REQUEST, message, detail, reason=reason)


def response_not_found(message: Optional[str] = None, detail: Optional[str] = None):
    return error_response(HTTPStatus.NOT_FOUND, message, detail)


def response_unprocessable_entity(
    message: Optional[str] = None, detail: Optional[str] = None
):
    return error_response(HTTPStatus.UNPROCESSABLE_ENTITY, message, detail)


def response_not_acceptable(
    message: Optional[str] = None, detail: Optional[str] = None
):
    return error_response(HTTPStatus.NOT_ACCEPTABLE, message, detail)


def response_internal_server_error(
    message: Optional[str] = None, detail: Optional[str] = None
):
    return error_response(HTTPStatus.INTERNAL_SERVER_ERROR, message, detail)


def response_forbidden(
    message: Optional[str] = None,
    detail: Optional[str] = None,
    reason: Optional[str] = None,
):
    return error_response(HTTPStatus.FORBIDDEN, message, detail, reason=reason)


def response_insufficient_storage(
    message: Optional[str] = None,
    detail: Optional[str] = None,
    reason: Optional[str] = None,
):
    return error_response(
        HTTPStatus.INSUFFICIENT_STORAGE, message, detail, reason=reason
    )


class RemoteConnectionException(Exception):
    def __init__(
        self,
        message,
        status: ConnectionTestStates,
        http_status_code: Optional[HTTPStatus] = None,
        detail: Optional[str] = None,
        sync_method: Optional[str] = None,
        reason: Optional[RemoteConnectionFailureReason] = None,
    ):
        super().__init__(message)
        self.message = message
        self.status = status
        self.detail = detail
        self._http_status_code = http_status_code
        # The failure's class for a connection test's status line, so a reader never
        # has to parse ``message``. ``None`` when it fits no class.
        self.reason = reason
        # Transport actually used for the failed run, when known (sftp/scp).
        # Lets callers report the real method instead of re-reading the
        # process-global fallback cache, which can be stale for this run.
        self.sync_method = sync_method

    @property
    def is_connection_verdict(self) -> bool:
        """Whether this failure is about the connection, not about one thing checked.

        Carrying an explicit HTTP status is what distinguishes the two: a
        subclass sets one precisely because the whole request has an answer
        (untrusted host key, rejected credentials) rather than one item in a list
        of checks having failed. Callers that collect a status line per item use
        this to decide whether to answer with ``http_status`` instead of adding
        another line — asking the exception rather than enumerating its subclasses,
        so a new one carrying a status is honoured without editing every caller.
        """
        return self._http_status_code is not None

    @property
    def http_status(self):
        # Use custom HTTP status code if provided
        if self._http_status_code is not None:
            return self._http_status_code

        # Default behavior
        if self.status == ConnectionTestStates.FAILED:
            return HTTPStatus.INTERNAL_SERVER_ERROR
        if self.status == ConnectionTestStates.WARNING:
            return HTTPStatus.OK
        if self.status == ConnectionTestStates.OK:
            return HTTPStatus.OK


class AuthenticationFailedException(RemoteConnectionException):
    """Exception for SSH authentication failures that should return HTTP 422"""

    def __init__(
        self,
        message,
        status: ConnectionTestStates = ConnectionTestStates.FAILED,
        detail: Optional[str] = None,
    ):
        super().__init__(
            message=message,
            status=status,
            http_status_code=HTTPStatus.UNPROCESSABLE_ENTITY,  # 422
            detail=detail,
            reason=RemoteConnectionFailureReason.AUTH_FAILED,
        )


class HostKeyVerificationFailedException(RemoteConnectionException):
    """Exception for untrusted SSH host keys that should return HTTP 422.

    Carries the ``host_key`` verdict so the route can tell the client whether the key
    is merely unknown — which the user may choose to trust — or has changed, which
    they have to resolve themselves. Without it the two are one 422 the UI cannot
    tell apart.
    """

    def __init__(
        self,
        message,
        status: ConnectionTestStates = ConnectionTestStates.FAILED,
        detail: Optional[str] = None,
        host_key: Optional["HostKeyStatus"] = None,
    ):
        super().__init__(
            message=message,
            status=status,
            http_status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
            detail=detail,
            reason=RemoteConnectionFailureReason.HOST_KEY_REJECTED,
        )
        self.host_key = host_key


class UnreachableHostException(RemoteConnectionException):
    """The host could not be reached: refused, unresolvable or timed out, or a connection
    that was established and then lost.

    A class of its own so every place that raises it carries ``UNREACHABLE``; passed by
    hand at each raise site, a new one could leave it out and the test would read
    ``other``.
    """

    def __init__(
        self,
        message,
        status: ConnectionTestStates = ConnectionTestStates.FAILED,
        detail: Optional[str] = None,
    ):
        super().__init__(
            message=message,
            status=status,
            detail=detail,
            reason=RemoteConnectionFailureReason.UNREACHABLE,
        )

    @classmethod
    def for_host(
        cls, host: str, detail: Optional[str] = None
    ) -> "UnreachableHostException":
        """The advice for a host that refused every connection attempt."""
        return cls(
            message=(
                f"Unable to establish SSH connection to {host}. "
                "Please check the hostname, port, and network connectivity. "
                "Ensure SSH key-based authentication is properly configured."
            ),
            detail=detail,
        )

    @classmethod
    def for_dropped_connection(
        cls, host: str, detail: Optional[str] = None
    ) -> "UnreachableHostException":
        """The advice for a connection that was established and then lost."""
        return cls(
            message=(
                f"The SSH connection to {host} was lost. "
                "Please check network connectivity and try again."
            ),
            detail=detail,
        )


class InvalidRequestPayload(Exception):
    """A request body failed model validation.

    Raised so a rejected payload renders as a 400 the client can display. Model
    validators tighten over time, and a value a previous release stored is still
    user input on the way back in — a stored connection whose report path is no
    longer accepted must not surface as a 500 the user cannot act on.
    """


class DatabaseFileNotFoundException(Exception):
    pass


# What to do about a journal an interrupted run left. It names no command: the one that
# clears a journal is a read-write open, which is what a crafted journal waits for, and
# neither the app nor always the reader knows where a report's folder came from. The
# command is in docs/src/troubleshooting.md, behind the condition that makes it safe.
_AFTER_AN_INTERRUPTED_RUN = (
    "If that run was interrupted, run it again, or finish the write on the machine "
    "that made the report (see 'A report was left part-way through a write' on the "
    "documentation's troubleshooting page)."
)


class ReportDatabaseNeedsRecovery(Exception):
    """A report's database that could only be read by writing to it first.

    Reports are opened read-only (``read_only_connection``), so SQLite refuses to
    roll back a ``-journal`` file left beside one. That is the state a crafted upload
    relies on, and also the state of a report copied while the run was still writing
    it or after the run was killed, so the answer says what to do rather than only
    that it failed. Carries no path: hosted error bodies reach untrusted callers.
    """

    DEFAULT_MESSAGE = (
        "The memory report's database cannot be read as it is: a -journal file beside "
        "it means it was left part-way through a write, or its folder is read-only. "
        "If the run that produced it is still going, copy or sync the report again "
        f"once it has finished. {_AFTER_AN_INTERRUPTED_RUN}"
    )

    def __init__(self, message: Optional[str] = None) -> None:
        super().__init__(message or self.DEFAULT_MESSAGE)


class ReportDatabaseRefused(sqlite3.DatabaseError):
    """A report's database that holds something other than tables and indexes, or
    whose pages are damaged.

    Why each is refused is with ``read_only_connection``, which raises it before the
    database's first read, and ``refuse_a_damaged_database``. A
    ``sqlite3`` error, so a caller that treats an unreadable database as absent treats
    this one the same. Names nothing from the database: hosted error bodies reach
    untrusted callers.
    """

    DEFAULT_MESSAGE = (
        "The memory report's database cannot be read: it holds a view, trigger, "
        "virtual table or generated column, and a report written by TT-NN holds only "
        "tables and indexes."
    )
    DAMAGED_MESSAGE = (
        "The memory report's database cannot be read: it is damaged. Copy or sync "
        "the report again, or run it again."
    )

    def __init__(self, message: Optional[str] = None) -> None:
        super().__init__(message or self.DEFAULT_MESSAGE)


class ReportQueryDeadlineExceeded(sqlite3.OperationalError):
    """One connection's reads of a report took SQLite longer than they may.

    ``read_only_connection`` interrupts the read, so a database crafted to be slow
    cannot hold a worker. A ``sqlite3`` error, as ``ReportDatabaseRefused`` is.
    """

    DEFAULT_MESSAGE = (
        "Reading the memory report's database took longer than a request may, so "
        "the read was stopped."
    )

    def __init__(self, message: Optional[str] = None) -> None:
        super().__init__(message or self.DEFAULT_MESSAGE)


class ReportNotLoadedException(Exception):
    """Instance exists but the requested report kind is not loaded.

    Used as a uniform 404 signal across profiler and performance routes so
    the global error handler can render a single response shape. Subclass
    per report kind and override ``DEFAULT_MESSAGE`` so call sites read as
    ``raise ProfilerReportNotLoadedException()`` without having to repeat
    the body string.
    """

    DEFAULT_MESSAGE = "Report is not loaded for this instance"

    def __init__(self, message: Optional[str] = None) -> None:
        super().__init__(message or self.DEFAULT_MESSAGE)


class ProfilerReportNotLoadedException(ReportNotLoadedException):
    """Instance has no memory report database path configured."""

    DEFAULT_MESSAGE = "No memory report loaded for this instance"


class PerformanceReportNotLoadedException(ReportNotLoadedException):
    """Instance has no performance report directory configured."""

    DEFAULT_MESSAGE = "No performance report loaded for this instance"


class PerformanceReportFilesNotFoundException(
    ReportNotLoadedException, FileNotFoundError
):
    """The instance's performance report is set but its files are not on disk.

    A hosted upload goes when its retention ends (`hosted_retention.py`), and a tab may
    still be open on it. Answered with the same 404 as a report that was never loaded;
    also a `FileNotFoundError`, which callers of the lookups already catch. Carries no
    path: hosted error bodies reach untrusted callers.
    """

    DEFAULT_MESSAGE = "Performance report not found."


class DataFormatError(Exception):
    pass


class UploadHoldsUnfinishedWrite(DataFormatError):
    """An upload that brought a SQLite rollback journal with its database.

    Unlike other upload refusals, its message is fixed and quotes nothing the client
    sent, so a route can return it.
    """

    DEFAULT_MESSAGE = (
        "This report cannot be uploaded as it is: a -journal file beside its database "
        "means it was left part-way through a write. If the run that produced it is "
        "still going, upload the report again once it has finished. "
        f"{_AFTER_AN_INTERRUPTED_RUN}"
    )

    def __init__(self, message: Optional[str] = None) -> None:
        super().__init__(message or self.DEFAULT_MESSAGE)


class UploadStorageFull(HTTPException):
    """A hosted upload whose room ran out, or couldn't be checked, as its body arrived,
    one of whose parts couldn't be spooled, or that would take its worker past its
    budget of spool files."""

    DEFAULT_MESSAGE = (
        "The hosted visualizer has no room for new uploads right now. Try again later, "
        "or open the report in a local install of TT-NN Visualizer."
    )
    code = HTTPStatus.INSUFFICIENT_STORAGE
    description = DEFAULT_MESSAGE


class PerfReportExit(DataFormatError):
    """tt-perf-report exited on input it could not parse.

    The exit code rides on the exception, so a caller that knows the CSV can name it
    in a new message instead of parsing this one. #2183
    """

    def __init__(
        self, exit_code: Optional[int] = None, subject: str = "performance report"
    ):
        self.exit_code = exit_code
        suffix = f" (exit code {exit_code})" if exit_code is not None else ""
        super().__init__(f"{subject} could not be parsed{suffix}")


class PerformanceSourceChanged(DataFormatError):
    """The CSV changed while a report was built from it.

    The build reads it in several passes, so a rewrite in place between two would
    join one capture's rows to another's cells. #2333
    """

    def __init__(self, subject: str = "performance report"):
        super().__init__(f"{subject} changed while it was read; load it again")


class PerformanceReportBuildFailed(Exception):
    """A performance report's build process failed or ran past its deadline. #2333

    The message is safe to show: it names no path, since hosted error bodies reach
    users.
    """

    def __init__(self, reason: str):
        super().__init__(f"The performance report could not be built: it {reason}")
        # What another worker's waiter repeats, through its failure record. #2651
        self.reason = reason


class FileTooLarge(Exception):
    """A file past the size the caller allowed, refused before it is parsed
    (``read_capped``)."""

    def __init__(self, size: int, max_bytes: int) -> None:
        super().__init__(f"{size:,} bytes, past {max_bytes:,}")
        self.size = size
        self.max_bytes = max_bytes


class NPEManifestTooLarge(FileTooLarge):
    """An NPE manifest past the size the caller allowed."""


class DescriptorTooLarge(FileTooLarge):
    """A cluster or mesh descriptor past the size the caller allowed."""


class InvalidSignpostRange(ValueError):
    """A signpost range the performance report cannot honour as asked."""


class InstanceUpdateFailed(Exception):
    """An instance's report selection could not be stored.

    Raised rather than returned so a route can't carry on and answer as if the
    report were attached: the session has already been rolled back. Carries no
    database detail, since hosted error bodies reach untrusted callers. #2746
    """

    DEFAULT_MESSAGE = "Failed to update tab instance"

    def __init__(self, message: Optional[str] = None) -> None:
        super().__init__(message or self.DEFAULT_MESSAGE)


class InvalidReportPath(Exception):
    pass


class InvalidProfilerPath(Exception):
    pass


class UnreadableSshConfigValue(Exception):
    """An ``ssh -G`` value that names a host or file the app cannot read faithfully.

    Not valid UTF-8, by default: OpenSSH reads config bytes as they are, so once the
    stray bytes are replaced the value names a host, ``known_hosts`` entry or file that
    ``ssh`` never uses. ``reason`` says why otherwise. The value is left out of the
    message: it may be mangled, and may be a local path.
    """

    def __init__(
        self, host: str, keyword: str, reason: str = "is not valid UTF-8"
    ) -> None:
        super().__init__(
            f"The SSH config's {keyword} for {host} {reason}, so its host key cannot "
            "be reviewed from the app. Connect from a terminal to review and verify "
            "the key there."
        )
        self.host = host
        self.keyword = keyword


class SSHException(Exception):
    """Base SSH exception for subprocess SSH operations"""

    pass


class AuthenticationException(SSHException):
    """Raised when SSH authentication fails"""

    pass


class HostKeyVerificationException(SSHException):
    """Raised when SSH rejects a host key (BatchMode cannot prompt).

    ``issue`` distinguishes a first connection from a key that changed under the user.
    Defaults to ``UNKNOWN`` because that is the case a caller that does not classify
    is describing, and it is the conservative default for a *message* — the trust
    action reads the classification from the offer endpoint, never from here.
    """

    def __init__(
        self,
        message: str,
        issue: HostKeyIssue = HostKeyIssue.UNKNOWN,
        host_key: Optional["HostKeyStatus"] = None,
    ) -> None:
        super().__init__(message)
        self.issue = issue
        # Resolved at classification time and carried rather than recomputed, so every
        # consumer describes the same target the message quotes.
        self.host_key = host_key


class NoValidConnectionsError(SSHException):
    """Raised when SSH connection cannot be established"""

    pass


class ConnectionDroppedError(NoValidConnectionsError):
    """Raised when an established SSH connection is lost partway through a command.

    A subclass so every handler that treats an unreachable host as such still does;
    one of its own so the advice can say the connection dropped rather than that the
    host refused every attempt.
    """

    pass


class RemoteCommandFailedError(SSHException):
    """Raised when a command ran on the remote host and exited non-zero.

    A subclass so every ``SSHException`` handler still catches it; one of its own so a
    check can tell the host's answer apart from a connection that never gave one.
    """

    pass


class RemoteFileReadException(Exception):
    """Raised when a remote file cannot be read"""

    def __init__(
        self,
        message: str,
        http_status_code: HTTPStatus = HTTPStatus.INTERNAL_SERVER_ERROR,
        detail: Optional[str] = None,
    ):
        super().__init__(message)
        self.message = message
        self._http_status_code = http_status_code
        self.detail = detail

    @property
    def http_status(self):
        return self._http_status_code
