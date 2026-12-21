# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import logging
import re
import secrets
from functools import wraps
from typing import Any, Callable, Optional, Tuple
from urllib.parse import quote

from flask import Response, abort, after_this_request, request, session
from flask.typing import ResponseReturnValue
from ttnn_visualizer.enums import ConnectionTestStates
from ttnn_visualizer.exceptions import (
    AuthenticationException,
    AuthenticationFailedException,
    ConnectionDroppedError,
    HostKeyVerificationException,
    HostKeyVerificationFailedException,
    NoValidConnectionsError,
    RemoteConnectionException,
    RemoteFileReadException,
    SSHException,
    UnreachableHostException,
    response_bad_request,
    response_forbidden,
)
from ttnn_visualizer.extensions import db
from ttnn_visualizer.instances import get_or_create_instance
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.ssh_client import SSH_AUTH_FAILURE_MESSAGE
from ttnn_visualizer.utils import (
    INSTANCES_SESSION_KEY,
    MAX_HOSTED_INSTANCE_ID_LENGTH,
    append_capped,
    is_valid_hosted_instance_id,
)

logger = logging.getLogger(__name__)

# Mirrored by ACTIVE_MEMORY_REPORT_HEADER in src/definitions/ReportHeaders.ts;
# tests/test_report_headers_frontend_parity.py pins the two together.
ACTIVE_MEMORY_REPORT_HEADER = "X-Active-Memory-Report"


# The `reason` a hosted request gets when its instance belongs to another session. The
# frontend matches it to start the tab afresh on a new instance ID.
INSTANCE_NOT_OWNED = "instance_not_owned"

# What a hosted request naming an instance ID the app could not have made is told, and
# the `reason` the frontend matches to start the tab afresh on a new instance ID.
INVALID_HOSTED_INSTANCE_ID = (
    f"instanceId must be 1 to {MAX_HOSTED_INSTANCE_ID_LENGTH} letters, digits, "
    "hyphens or underscores."
)
INSTANCE_ID_MALFORMED = "instance_id_malformed"

MISSING_INSTANCE_ID = "Missing required query parameter: instanceId"


def ensure_instance_owner() -> str:
    """This hosted session's owner token, made on first use.

    The page itself mints it (`app.catch_all`): a page load's first API requests leave
    together, and if each minted its own, all but one would be refused as another
    session's. Minting here as well covers clients that never load the page.
    """
    owner = session.get("instance_owner")
    if not owner:
        owner = secrets.token_urlsafe(16)
        session["instance_owner"] = owner
    return owner


def _hosted_instance_for_session(instance_id: str) -> Optional[InstanceTable]:
    """The instance *instance_id* names, or None when this hosted session doesn't own it.

    A new ID becomes this session's instance. An existing one is this session's only if
    it was created here: instance IDs travel in every query string, so holding one
    proves nothing. A row with no owner goes to the first session that uses it; hosted
    rows always have one, since `DB_VERSION` moved with migration 002 and rows from
    before it stay in the old database file.
    """
    owner = ensure_instance_owner()
    instance_data = get_or_create_instance(instance_id=instance_id, owner=owner)
    if instance_data is None:
        abort(500)
    if instance_data.owner == owner:
        return instance_data
    if instance_data.owner is None:
        instance_data.owner = owner
        db.session.commit()
        return instance_data
    return None


def _instance_not_owned_response():
    return response_forbidden(
        "This instance belongs to another session.", reason=INSTANCE_NOT_OWNED
    )


def _owned_hosted_instance(
    instance_id: str,
) -> Tuple[Optional[InstanceTable], Optional[ResponseReturnValue]]:
    """This hosted session's instance *instance_id*, or else the response refusing it.

    An ID the app could not have made is refused before anything is stored.
    """
    if not is_valid_hosted_instance_id(instance_id):
        return None, response_bad_request(
            INVALID_HOSTED_INSTANCE_ID, reason=INSTANCE_ID_MALFORMED
        )
    instance = _hosted_instance_for_session(instance_id)
    if instance is None:
        logger.warning("Refusing a hosted request for another session's instance")
        return None, _instance_not_owned_response()
    return instance, None


def session_owns_hosted_instance(instance_id: str) -> bool:
    """Whether this hosted session may join the socket room *instance_id* names.

    The same decision a request gets, so a tab's room is its own session's. A
    handshake cannot set a cookie, so an owner token minted here would be lost and the
    instance left with an owner no request can match: a session that has none yet
    owns nothing. The page mints one before its socket connects (`app.catch_all`).
    """
    # The shape first, as for a request: looking an instance up can store one.
    if not is_valid_hosted_instance_id(instance_id):
        return False
    if not session.get("instance_owner"):
        return False
    return _hosted_instance_for_session(instance_id) is not None


def hosted_instance_owner_required(func):
    """Refuse a request naming no instance, or, hosted, one this session may not use.

    For routes that read `instanceId` themselves, only once their upload is saved.
    Locally there is one user, so every instance is theirs, but one must still be
    named: otherwise the upload is saved and attached to nothing (#2746).
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        from flask import current_app

        instance_id = request.args.get("instanceId")
        if current_app.config["SERVER_MODE"]:
            if instance_id is None:
                abort(400, description=MISSING_INSTANCE_ID)
            _, refusal = _owned_hosted_instance(instance_id)
            if refusal is not None:
                return refusal
        elif not instance_id:
            abort(400, description=MISSING_INSTANCE_ID)

        return func(*args, **kwargs)

    return wrapper


def with_instance(func):
    """Resolves the request's instance and passes it to the view as ``instance``.

    Every response names the memory report the view read in the
    ``X-Active-Memory-Report`` header, percent-encoded because folder names need not
    be Latin-1. A later pick can make another report active before an earlier
    request is handled, and the client caches each answer under the report it asked
    about, so it discards an answer for another report rather than caching it
    (#2375). The name comes from the same snapshot the view reads, and the header is
    set through ``after_this_request`` so error-handler responses carry it too.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        from flask import current_app

        instance_id = request.args.get("instanceId")

        if not instance_id:
            current_app.logger.error("No instanceId present on request, returning 400")
            abort(400, description=MISSING_INSTANCE_ID)

        if current_app.config["SERVER_MODE"]:
            instance_query_data, refusal = _owned_hosted_instance(instance_id)
            if refusal is not None:
                return refusal
        else:
            instance_query_data = get_or_create_instance(instance_id=instance_id)

        # Handle case where get_or_create_instance returns None due to database error
        if instance_query_data is None:
            current_app.logger.error(
                f"Failed to get or create instance with ID: {instance_id}"
            )
            abort(500)

        instance = instance_query_data.to_pydantic()

        kwargs["instance"] = instance

        active_memory_report = (
            instance.active_report.profiler_name if instance.active_report else None
        ) or ""

        @after_this_request
        def _name_active_memory_report(response: Response) -> Response:
            response.headers[ACTIVE_MEMORY_REPORT_HEADER] = quote(
                active_memory_report, safe=""
            )
            return response

        if INSTANCES_SESSION_KEY not in session:
            session[INSTANCES_SESSION_KEY] = []

        if instance.instance_id not in session[INSTANCES_SESSION_KEY]:
            append_capped(
                session,
                INSTANCES_SESSION_KEY,
                instance.instance_id,
                current_app.config["SESSION_MAX_UPLOADED_REPORTS"],
            )

        return func(*args, **kwargs)

    return wrapper


def remote_exception_handler(func):
    from flask import current_app

    @wraps(func)
    def remote_handler(*args, **kwargs):
        if kwargs.get("connection", None):
            connection = kwargs["connection"]
        elif kwargs.get("remote_connection", None):
            connection = kwargs["remote_connection"]
        else:
            connection = args[0]
        try:
            return func(*args, **kwargs)
        except HostKeyVerificationException as err:
            current_app.logger.warning(
                "SSH host key not trusted for %s@%s:%s",
                connection.username,
                connection.host,
                connection.port,
            )
            raise HostKeyVerificationFailedException(
                message=str(err),
                status=ConnectionTestStates.FAILED,
            )
        except AuthenticationException as err:
            current_app.logger.warning(
                f"SSH authentication failed for {connection.username}@{connection.host}: SSH key authentication required"
            )
            raise AuthenticationFailedException(
                message=SSH_AUTH_FAILURE_MESSAGE,
                status=ConnectionTestStates.FAILED,
            )
        except FileNotFoundError as err:
            current_app.logger.error(f"File not found: {str(err)}")
            raise RemoteConnectionException(
                status=ConnectionTestStates.FAILED,
                message=f"Unable to open path: {str(err)}",
            )
        except ConnectionDroppedError as err:
            # Ahead of its parent below: the host answered and then went away, so the
            # refused-every-attempt advice would send the user to check the hostname.
            current_app.logger.warning(
                f"SSH connection lost for {connection.username}@{connection.host}: {str(err)}"
            )
            raise UnreachableHostException.for_dropped_connection(
                connection.host, detail=str(err)
            )
        except NoValidConnectionsError as err:
            current_app.logger.warning(
                f"SSH connection failed for {connection.username}@{connection.host}: {str(err)}"
            )

            raise UnreachableHostException.for_host(connection.host)

        except IOError as err:
            message = f"Error opening remote folder: {str(err)}"
            if "Name or service not known" in str(err):
                message = f"Unable to connect to {connection.host} - check hostname"
            raise RemoteConnectionException(
                status=ConnectionTestStates.FAILED,
                message=message,
            )
        except SSHException as err:
            if str(err) == "No existing session":
                message = "SSH authentication failed. Please ensure SSH keys are configured and ssh-agent is running."
            else:
                err_message = re.sub(r"\[.*?]", "", str(err)).strip()
                message = f"SSH connection error to {connection.host}: {err_message}. Ensure SSH key-based authentication is properly configured."

            raise RemoteConnectionException(
                status=ConnectionTestStates.FAILED, message=message
            )
        except RemoteFileReadException:
            raise
        except RemoteConnectionException:
            # Already a domain-shaped error with its own http_status / detail;
            # rewrapping it via the catch-all below would silently drop any
            # custom http_status_code (e.g. 422 for "path unreadable") and
            # downgrade it to the default 500.
            raise
        except Exception as err:
            # Catch any other unhandled exceptions
            current_app.logger.exception(
                f"Unexpected error during remote operation for {connection}: {str(err)}"
            )
            raise RemoteConnectionException(
                status=ConnectionTestStates.FAILED,
                message=str(err),
            )

    return remote_handler


# The attribute ``local_only`` sets on the view it returns. ``functools.wraps``
# copies a function's ``__dict__`` onto its wrapper, so the marker survives every
# decorator stacked above that uses it (``@with_instance`` included) and is readable
# on the view function Flask registers, which is what lets the gated set be read
# from ``app.url_map`` and ``app.view_functions``. Tooling outside this repository
# reads the attribute by this literal name, so ``test_decorators.py`` pins it too.
_LOCAL_ONLY_MARKER = "local_only"

# The 403 description ``local_only`` refuses with. A route can also answer 403 for
# other reasons (``with_instance`` refuses an instance another session owns), so
# anything asserting the gate held checks for this text, not the status alone.
LOCAL_ONLY_REFUSAL = "Endpoint not accessible"


def local_only(f: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse the route with 403 under ``SERVER_MODE``, and mark it as gated."""
    from flask import current_app

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if current_app.config["SERVER_MODE"]:
            abort(403, description=LOCAL_ONLY_REFUSAL)

        return f(*args, **kwargs)

    setattr(decorated_function, _LOCAL_ONLY_MARKER, True)
    return decorated_function


def is_local_only(view: Callable[..., Any]) -> bool:
    """Whether ``view`` went through ``@local_only``."""
    return bool(getattr(view, _LOCAL_ONLY_MARKER, False))


DIRECT_REPORT_MODE_DELETE_REFUSAL = (
    "Reports read from TT_METAL_HOME are not managed by TT-NN Visualizer "
    "and cannot be deleted."
)


def refuse_in_direct_report_mode(f: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse a report delete when the paired listing reads the TT-Metal tree.

    In direct-report mode ``GET /profiler`` and ``GET /performance`` list
    ``$TT_METAL_HOME/generated/...``, which the app neither created nor manages. Saying so
    is more honest than a 404 against a local data directory the client never saw listed.

    Returns the refusal rather than calling ``abort`` so the body carries the reason as
    ``{"error": ...}``, which is the shape the SPA's ``getResponseError`` reads.
    """
    from flask import current_app
    from ttnn_visualizer.utils import create_path_resolver

    @wraps(f)
    def decorated_function(*args: Any, **kwargs: Any) -> Any:
        if create_path_resolver(current_app).is_direct_report_mode:
            return response_forbidden(DIRECT_REPORT_MODE_DELETE_REFUSAL)

        return f(*args, **kwargs)

    return decorated_function
