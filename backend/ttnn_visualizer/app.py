# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import argparse
import getpass
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections import OrderedDict
from contextlib import AbstractContextManager
from http import HTTPStatus
from os import environ
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

import flask
from dotenv import load_dotenv
from flask import Flask, abort, jsonify
from flask_cors import CORS
from ttnn_visualizer.database_migrations import run_alembic_migrations
from ttnn_visualizer.decorators import ensure_instance_owner
from ttnn_visualizer.event_logging import (
    RUN_ID_ENV_VAR,
    compact_if_needed,
    describe_opt_out,
    describe_unrecognised_recording_disabled_value,
    ensure_event_log_id,
    get_event_log_path,
    get_event_log_root,
    get_recording_disabled_reason,
    get_unrecognised_recording_disabled_value,
    is_recording_enabled,
    record_app_start,
    start_run,
)
from ttnn_visualizer.exceptions import (
    DatabaseFileNotFoundException,
    InstanceUpdateFailed,
    InvalidProfilerPath,
    InvalidReportPath,
    InvalidRequestPayload,
    ReportDatabaseNeedsRecovery,
    ReportNotLoadedException,
    UnreadableSshConfigValue,
    error_payload,
    response_forbidden,
    response_internal_server_error,
    response_unprocessable_entity,
)
from ttnn_visualizer.hosted_uploads import HostedUploadRequest
from ttnn_visualizer.instances import (
    create_instance_from_local_paths,
    prebuild_performance_report,
)
from ttnn_visualizer.perf_report_builder import cancel_prebuilds
from ttnn_visualizer.perf_report_cache import (
    performance_report_cache_directory,
    performance_report_cache_max_bytes,
)
from ttnn_visualizer.settings import (
    Config,
    DefaultConfig,
    build_socketio_origin_check,
    get_effective_max_content_length,
    host_names_this_app,
)
from ttnn_visualizer.startup_requirements import enforce
from ttnn_visualizer.startup_requirements import report as report_startup_requirements
from ttnn_visualizer.static_assets import register_static_asset_caching
from ttnn_visualizer.usage_collection import (
    UsageCollectionConfig,
    describe_usage_collection,
    prepare_usage_collection_config,
    secure_usage_collection_config,
)
from ttnn_visualizer.usage_metrics import (
    UsageMetricsExporter,
    start_usage_exporter,
)
from ttnn_visualizer.utils import (
    find_gunicorn_path,
    is_flag_enabled,
    is_loopback_peer,
    migrate_old_data_directory,
    str_to_bool,
)
from werkzeug.debug import DebuggedApplication
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

logger = logging.getLogger(__name__)
# Printed as redacted at startup. ``MALWARE_SCANNER`` is a command line, which can
# carry a credential for a scanning service.
SENSITIVE_CONFIG_KEYS = frozenset({"SECRET_KEY", "MALWARE_SCANNER"})
OTHER_MACHINE_REFUSAL = "Local mode serves this machine only"
OTHER_MACHINE_REMEDY = (
    "Set SERVER_MODE=true (--server on the ttnn-visualizer CLI) and SECRET_KEY "
    "to serve the network."
)
# Peers each worker remembers refusing; only a peer's first refusal logs a warning.
REFUSED_PEERS_REMEMBERED = 1024
# How much of each remembered peer is kept: an IPv6 address with its scope id fits,
# and a peer a server took from a header can't grow the memory past the bound.
REFUSED_PEER_KEY_CHARS = 64
# What each check's limiter counts, as its window notices name it: a refused Host comes
# from this machine, so calling it a peer would point the reader at the wrong thing.
REFUSED_PEERS_NOUN = "peers"
REFUSED_HOSTS_NOUN = "Host headers"
# First refusals each worker logs as warnings per window; the rest log at debug level.
REFUSAL_WARNINGS_PER_WINDOW = 20
REFUSAL_WARNING_WINDOW_SECONDS = 60
REFUSAL_CAP_NOTICE = (
    "Refused %d new %s within %g s; further refusals log at debug level until that "
    "window ends"
)
REFUSALS_HELD_BACK_NOTICE = (
    "Refused %d more new %s in a %g s window that ended %.1f s ago; those refusals "
    "logged at debug level"
)

# Methods a page could use to change something on a local install. A cross-site page
# can send a "simple" POST (form or multipart) without a CORS preflight, so the
# allowlist has to be enforced on the request itself, not just on what it may read.
STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
CROSS_SITE_WRITE_REFUSAL = "Cross-site request refused"
ALLOWED_ORIGINS_SETTING = "ALLOWED_ORIGINS"
# A local install reached under a forwarder's own hostname is refused too, so the
# refusal names the setting that lets it through.
CROSS_SITE_WRITE_REMEDY = (
    f"The page's origin is not this app's own; add it to {ALLOWED_ORIGINS_SETTING} "
    "if it should be allowed to write."
)
# A page whose name was rebound to this machine is same-origin with the app, so the
# Host header is the only thing that tells its reads from the app's own.
OTHER_HOST_REFUSAL = "Local mode answers only to this machine's own names"
OTHER_HOST_REMEDY = (
    "The request's Host header names neither this machine (localhost, an IP address "
    f"or the --host address) nor a host in {ALLOWED_ORIGINS_SETTING}; add the origin "
    f"the browser uses to {ALLOWED_ORIGINS_SETTING} if it should be served."
)
# Nothing needs to frame the app, and clicks in a framed local app pass the cross-site
# write check. server.headers in vite.config.ts must send the same values.
FRAME_REFUSAL_POLICY = "frame-ancestors 'none'"
FRAME_REFUSAL_OPTIONS = "DENY"

CONTENT_TYPE_OPTIONS_HEADER = "X-Content-Type-Options"
CONTENT_TYPE_OPTIONS = "nosniff"
# What an API response says when its route chose no caching policy itself.
API_CACHE_CONTROL = "no-store"
API_BLUEPRINT_NAME = "api"


def _claimed_origin(headers: Mapping[str, str]) -> Optional[str]:
    """The origin a browser says the request came from, or ``None`` if it says none.

    ``Origin`` wins; ``Referer`` stands in where a browser omits it. A ``Referer`` that
    does not parse to a scheme and host yields an origin that can never be allowed, rather
    than ``None``, so a malformed header cannot pass for an absent one.
    """
    origin = headers.get("Origin")
    if origin:
        return origin

    referer = headers.get("Referer")
    if not referer:
        return None

    try:
        parts = urlsplit(referer)
    except ValueError:
        # A bracketed authority that is not an IPv6 address (``http://[``) raises.
        return "null"

    return (
        f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else "null"
    )


def _build_origin_check(
    app: flask.Flask,
) -> Callable[[Optional[str], Mapping[str, Any]], bool]:
    """The one origin check the socket handshake and HTTP writes both answer to.

    Built in one place so the two gates cannot drift: the docs promise a page refused
    at one is refused at the other.
    """
    return build_socketio_origin_check(
        app.config[ALLOWED_ORIGINS_SETTING],
        bind_host=app.config["HOST"],
    )


def _refuse_cross_site_writes(app: flask.Flask) -> None:
    """Refuse a state-changing request that a browser says came from another site.

    ``flask_cors`` only withholds response headers, so on its own it stops a foreign page
    *reading* the API but not *writing* to it: a multipart POST from any site the user
    visits would reach the uploads on their local install (ITSEC-595). The allowed set is
    the one the socket handshake uses — ``ALLOWED_ORIGINS`` plus the origin the app is
    served on — so the built SPA, ``--server`` and the Vite dev server keep working.

    A request carrying neither ``Origin`` nor ``Referer`` passes: browsers send one on
    every cross-site POST, and the CLI, the MCP server and the test client send neither.

    Local mode only. Hosted, the SPA is reached under a proxy's hostname, which
    self-derivation deliberately does not trust, so enforcing this there would refuse the
    app's own requests unless every deployment lists that hostname in ``ALLOWED_ORIGINS``.
    """

    @app.before_request
    def refuse_cross_site_write():
        if flask.request.method not in STATE_CHANGING_METHODS:
            return None

        if is_flag_enabled(app.config["SERVER_MODE"]):
            return None

        origin = _claimed_origin(flask.request.headers)
        if origin is None:
            return None

        # Built per request rather than at registration: the allowlist and host are
        # read from config, which tests change after the app is created.
        if _build_origin_check(app)(origin, flask.request.environ):
            return None

        # The raw headers rather than the derived origin, so a malformed Referer is
        # not logged as the "null" a sandboxed page sends.
        logger.warning(
            "Refused %s %s: Origin %r, Referer %r is not this app or in %s",
            flask.request.method,
            flask.request.path,
            flask.request.headers.get("Origin"),
            flask.request.headers.get("Referer"),
            ALLOWED_ORIGINS_SETTING,
        )
        return response_forbidden(
            CROSS_SITE_WRITE_REFUSAL, detail=CROSS_SITE_WRITE_REMEDY
        )


def _refuse_framing(app: flask.Flask) -> None:
    """Refuse framing on every response the Flask app serves, local and hosted alike.

    App-wide rather than in ``catch_all``: Flask's static view serves ``index.html`` too.
    """

    @app.after_request
    def refuse_framing(response: flask.Response) -> flask.Response:
        # A policy of its own beside any the route set, since browsers enforce every one,
        # and X-Frame-Options overwritten: neither is the route's to loosen.
        response.headers.add("Content-Security-Policy", FRAME_REFUSAL_POLICY)
        response.headers["X-Frame-Options"] = FRAME_REFUSAL_OPTIONS
        return response


def _harden_responses(app: flask.Flask) -> None:
    """Headers every response carries so a browser or cache cannot repurpose it.

    Reports are other people's bytes: an upload's names and cells come back in JSON, and
    a response a browser is willing to sniff as HTML is one a crafted report can script.
    """

    @app.after_request
    def harden_response(response: flask.Response) -> flask.Response:
        response.headers[CONTENT_TYPE_OPTIONS_HEADER] = CONTENT_TYPE_OPTIONS
        # An API answer belongs to the session that asked, while its URL names only the
        # instance: a cache keyed on the URL would hand it to whoever asks next. Only
        # where the route set no policy of its own, so the performance report keeps its
        # revalidated copy and downloads keep theirs.
        if flask.request.blueprint == API_BLUEPRINT_NAME and (
            "Cache-Control" not in response.headers
        ):
            response.headers["Cache-Control"] = API_CACHE_CONTROL
        return response


def _get_client_username(server_mode: bool) -> str | None:
    if server_mode:
        return None

    try:
        return getpass.getuser()
    except Exception as error:
        logger.warning(
            "Unable to determine local username for client config: %s", error
        )
        return None


def _build_spa_client_config(app: Flask) -> dict:
    """Shape of ``window.TTNN_VISUALIZER_CONFIG`` injected into the SPA shell."""
    server_mode = app.config["SERVER_MODE"]
    js_config = {
        "SERVER_MODE": server_mode,
        "BASE_PATH": app.config["BASE_PATH"],
        "MAX_CONTENT_LENGTH": app.config.get("MAX_CONTENT_LENGTH"),
        # Never the path, which shows where the server keeps its data: the SPA only needs
        # to know whether direct-report mode is on (#2624).
        "TT_METAL_HOME_SET": bool(app.config["TT_METAL_HOME"]),
        "USERNAME": _get_client_username(server_mode),
        # Recomputed rather than read from ``app.config``: ``from_object`` resolves the
        # ``_EventLoggingActive`` descriptor before ``settings_override`` is applied,
        # so the snapshot may check the wrong posture's root-level disabled marker.
        # Published under both postures, unlike the local-only metadata below — a missing
        # key would be indistinguishable from a disabled switch, and the client needs to
        # tell those apart to decide whether to post at all.
        "USAGE_RECORDING_ACTIVE": is_recording_enabled(server_mode),
    }

    # The report directory and SSH dialog defaults are local-dev convenience only. Never
    # publish operator-configured paths/ports under SERVER_MODE (same posture as
    # USERNAME): the page shell reaches every hosted visitor (ITSEC-595).
    if not server_mode:
        js_config["REPORT_DATA_DIRECTORY"] = str(app.config["REPORT_DATA_DIRECTORY"])
        js_config["SSH_DEFAULT_PORT"] = app.config["SSH_DEFAULT_PORT"]
        js_config["SSH_DEFAULT_MEMORY_REPORT_PATH"] = app.config[
            "SSH_DEFAULT_MEMORY_REPORT_PATH"
        ]
        js_config["SSH_DEFAULT_PERFORMANCE_PATH"] = app.config[
            "SSH_DEFAULT_PERFORMANCE_PATH"
        ]

    return js_config


def _serialize_spa_js_config(js_config: dict) -> str:
    """Embed client config in a ``<script>`` tag without ``</script>`` breakout."""
    payload = json.dumps(js_config).replace("<", "\\u003c")
    return f"window.TTNN_VISUALIZER_CONFIG = {payload};"


def _validate_startup_requirements(config: Mapping[str, Any]) -> None:
    """Apply every declared condition on operator-supplied configuration.

    The conditions themselves, and the convention for introducing a new one without
    breaking deployments provisioned before it existed, live in
    ``startup_requirements.py``. Keeping them out of here is the point: an inline check
    is invisible to review as anything other than an ordinary diff, and #2004 is what
    that costs.
    """
    enforce(config)


def _print_environment(config: DefaultConfig) -> None:
    print("\nENVIRONMENT:")
    for key, value in config.to_dict().items():
        rendered_value = value
        if key in SENSITIVE_CONFIG_KEYS:
            # A blank value configures nothing (an empty or whitespace-only scanner
            # leaves uploads unscanned), so it prints as unset rather than hidden.
            rendered_value = "***REDACTED***" if str(value or "").strip() else None
        print(f"{key}={rendered_value}")


def _is_dev_debug_requested() -> bool:
    """Whether the development knob ``pnpm flask:start-debug`` sets is on.

    What the bare ``DEBUG`` variable means, and why it is not ``FLASK_DEBUG``, is in
    CONVENTIONS.md under "``_ENV_ALIASES`` where the variable isn't named after the
    attribute" (#1922). No security posture rides on its parse, so an unrecognised value
    means off rather than warns.
    """
    return str_to_bool(os.environ.get("DEBUG", "false"))


def _connection_peer(environ: Mapping[str, Any]) -> Optional[str]:
    """The address the connection comes from, or ``None`` when it can't be read.

    gunicorn's ``--proxy-protocol`` sets ``REMOTE_ADDR`` from the client, so ask its
    socket; CONVENTIONS.md, "Where the guard reads the peer", has every server's source.
    """
    sock = environ.get("gunicorn.socket")
    if sock is None:
        # gevent_pywsgi stores gunicorn.sock instead and never applies --proxy-protocol.
        return environ.get("REMOTE_ADDR")
    try:
        name = sock.getpeername()
    except OSError:
        return None
    # A unix socket's peer is a path, often empty, never an address.
    return name[0] if isinstance(name, tuple) else None


class _RecentPeers:
    """The peers seen most recently, at most *size* of them, oldest forgotten first.

    Each is known by its first ``REFUSED_PEER_KEY_CHARS`` characters.
    """

    def __init__(self, size: int) -> None:
        self._size = size
        self._seen: "OrderedDict[Optional[str], None]" = OrderedDict()
        self._lock = threading.Lock()

    def is_new(self, peer: Optional[str]) -> bool:
        """Remember *peer*, and say whether it was forgotten or never seen."""
        key = None if peer is None else peer[:REFUSED_PEER_KEY_CHARS]
        with self._lock:
            if key in self._seen:
                self._seen.move_to_end(key)
                return False
            self._seen[key] = None
            if len(self._seen) > self._size:
                self._seen.popitem(last=False)
            return True


class _RefusalLimiter:
    """Limits how refusals are logged: a warning for a peer's first, within a cap.

    A sender that varies its address, as any IPv6 /64 can, makes every refusal a first.
    The key need not be a peer: the ``Host`` check remembers the refused ``Host`` in
    its place, and *what* is the plural the window notices call the things counted.

    *lock* guards the window and its count; it is a new ``threading.Lock`` unless given.
    """

    def __init__(
        self,
        peers_remembered: int,
        warnings_per_window: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        lock: Optional[AbstractContextManager[Any]] = None,
        what: str = REFUSED_PEERS_NOUN,
    ) -> None:
        self._what = what
        self._recent_peers = _RecentPeers(peers_remembered)
        self._warnings_per_window = warnings_per_window
        self._window_seconds = window_seconds
        self._clock = clock
        self._window_ends = float("-inf")
        self._first_refusals = 0
        self._lock: AbstractContextManager[Any] = (
            threading.Lock() if lock is None else lock
        )

    def note_refusal(self, peer: Optional[str]) -> int:
        """Remember *peer* and count it if new, logging any window notice due.

        Returns the level to log the refusal at: a warning for a new peer within the
        cap, debug otherwise.
        """
        if not self._recent_peers.is_new(peer):
            return logging.DEBUG
        with self._lock:
            now = self._clock()
            held_back, ended_ago = 0, 0.0
            if now >= self._window_ends:
                held_back = max(self._first_refusals - self._warnings_per_window, 0)
                ended_ago = now - self._window_ends
                self._window_ends = now + self._window_seconds
                self._first_refusals = 0
            self._first_refusals += 1
            past_cap = self._first_refusals - self._warnings_per_window
        if held_back:
            logger.warning(
                REFUSALS_HELD_BACK_NOTICE,
                held_back,
                self._what,
                self._window_seconds,
                ended_ago,
            )
        if past_cap == 1:
            logger.warning(
                REFUSAL_CAP_NOTICE,
                self._warnings_per_window,
                self._what,
                self._window_seconds,
            )
        return logging.WARNING if past_cap <= 0 else logging.DEBUG


def _refuse_other_machines(app: flask.Flask) -> None:
    """Refuse every request that reaches a local-mode app from another machine, or
    under a name that is not this machine's.

    The peer check covers servers ``main()`` did not start, which bind wherever they
    were told (``gunicorn -b 0.0.0.0:8000``, bare ``gunicorn`` with ``PORT`` set,
    ``flask run``). The ``Host`` check covers DNS rebinding, where the peer is the
    user's own browser and the page is same-origin, so nothing else tells its reads
    from the app's own.
    """
    wsgi_app = app.wsgi_app

    def new_limiter(what: str) -> _RefusalLimiter:
        return _RefusalLimiter(
            REFUSED_PEERS_REMEMBERED,
            REFUSAL_WARNINGS_PER_WINDOW,
            REFUSAL_WARNING_WINDOW_SECONDS,
            what=what,
        )

    # One per check: a refused Host arrives from loopback, so its limiter remembers
    # the Host in the peer's place, and neither check's refusals use up the other's cap.
    peer_refusals = new_limiter(REFUSED_PEERS_NOUN)
    host_refusals = new_limiter(REFUSED_HOSTS_NOUN)

    # jsonify, and so response_forbidden, needs an app context, which WSGI
    # middleware runs outside of.
    def refusal_body(refusal: str, remedy: str) -> bytes:
        return json.dumps(error_payload(HTTPStatus.FORBIDDEN, refusal, remedy)).encode()

    other_machine_body = refusal_body(OTHER_MACHINE_REFUSAL, OTHER_MACHINE_REMEDY)
    other_host_body = refusal_body(OTHER_HOST_REFUSAL, OTHER_HOST_REMEDY)

    def refuse(body: bytes, environ, start_response):
        # A Response holds per-request state, so only the body is shared.
        response = flask.Response(
            body, status=HTTPStatus.FORBIDDEN, mimetype="application/json"
        )
        return response(environ, start_response)

    def serve_this_machine_only(environ, start_response):
        # Read per request, like the cross-site check: tests flip it after creation.
        if is_flag_enabled(app.config["SERVER_MODE"]):
            return wsgi_app(environ, start_response)

        peer = _connection_peer(environ)
        if not is_loopback_peer(peer):
            # %r escapes control characters, so a crafted path can't forge a log line.
            logger.log(
                peer_refusals.note_refusal(peer),
                "Refused %r %r from %r: %s. %s",
                environ.get("REQUEST_METHOD"),
                environ.get("PATH_INFO"),
                peer,
                OTHER_MACHINE_REFUSAL,
                OTHER_MACHINE_REMEDY,
            )
            return refuse(other_machine_body, environ, start_response)

        # The header as the server received it: ProxyFix is inside this wrapper, and
        # X-Forwarded-Host is the sender's to write, so neither can stand in for it.
        host = environ.get("HTTP_HOST")
        if not host_names_this_app(
            host, app.config[ALLOWED_ORIGINS_SETTING], app.config["HOST"]
        ):
            logger.log(
                host_refusals.note_refusal(host),
                "Refused %r %r for Host %r: %s. %s",
                environ.get("REQUEST_METHOD"),
                environ.get("PATH_INFO"),
                host,
                OTHER_HOST_REFUSAL,
                OTHER_HOST_REMEDY,
            )
            return refuse(other_host_body, environ, start_response)

        return wsgi_app(environ, start_response)

    app.wsgi_app = serve_this_machine_only


def create_app(settings_override=None):
    from ttnn_visualizer.views import api

    """
    Create a Flask application using the app factory pattern.

    :param settings_override: Override settings
    :return: Flask app
    """

    dotenv_path = Path(__file__).parent.parent.joinpath(".env")
    if dotenv_path.exists():
        load_dotenv(str(dotenv_path))

    debug_logging = _is_dev_debug_requested()
    log_level = logging.DEBUG if debug_logging else logging.INFO
    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)
    for handler in root_logger.handlers:
        handler.setLevel(log_level)
    if not root_logger.handlers:
        logging.basicConfig(level=log_level)

    flask_env = environ.get("FLASK_ENV", "development")

    config = Config()

    app = Flask(
        __name__,
        static_folder=config.STATIC_ASSETS_DIR,
        static_url_path=f"{config.BASE_PATH}static",
    )

    app.config.from_object(config)

    if settings_override:
        app.config.update(settings_override)

    # Reapply the settings-owned derivation after test/programmatic overrides, which
    # intentionally bypass Config.recompute_derived_settings().
    app.config["MAX_CONTENT_LENGTH"] = get_effective_max_content_length(
        is_flag_enabled(app.config["SERVER_MODE"]),
        app.config["MAX_CONTENT_LENGTH"],
        is_configured="MAX_CONTENT_LENGTH" in os.environ
        or "MAX_CONTENT_LENGTH" in (settings_override or {}),
    )

    # Hosted session IDs identify the event log, so browsers must never send them over
    # an unencrypted connection. ``settings_override`` bypasses Config's recomputation.
    app.config["SESSION_COOKIE_SECURE"] = is_flag_enabled(app.config["SERVER_MODE"])

    # Werkzeug's own behaviour outside SERVER_MODE, which it checks on each request.
    app.request_class = HostedUploadRequest

    _validate_startup_requirements(app.config)
    middleware(app)
    # Only production serves the built SPA, so only it has bundles worth warming.
    register_static_asset_caching(app, warm=flask_env == "production")

    app.register_blueprint(api, url_prefix=f"{app.config['BASE_PATH']}api")

    extensions(app)
    # Outermost, so socket.io is covered and a server's REMOTE_ADDR is read before
    # ProxyFix rewrites it from X-Forwarded-For.
    _refuse_other_machines(app)

    if flask_env == "production":

        @app.route(f"{app.config['BASE_PATH']}robots.txt")
        def robots_txt():
            """Serve a permissive robots.txt so analyzers don't get SPA HTML."""
            body = "User-agent: *\nAllow: /\n"
            return flask.Response(
                body,
                mimetype="text/plain",
                headers={"Cache-Control": "public, max-age=86400"},
            )

        @app.route(f"{app.config['BASE_PATH']}", defaults={"path": ""})
        @app.route(f"{app.config['BASE_PATH']}<path:path>")
        def catch_all(path):
            if path.startswith("static/"):
                abort(404)  # Pass control to Flask's static view

            if is_flag_enabled(app.config["SERVER_MODE"]):
                ensure_instance_owner()
                if is_recording_enabled(server_mode=True):
                    ensure_event_log_id()

            js = _serialize_spa_js_config(_build_spa_client_config(app))

            with open(os.path.join(app.static_folder, "index.html")) as f:
                html = f.read()

                html_with_config = html.replace(
                    "/* SERVER_CONFIG */",
                    js,
                )

            return flask.Response(
                html_with_config,
                mimetype="text/html",
                headers={
                    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )

    return app


def extensions(app: flask.Flask):
    from ttnn_visualizer.extensions import db, flask_static_digest, socketio
    from ttnn_visualizer.sockets import register_handlers

    """
    Register 0 or more extensions (mutates the app passed in).

    :param app: Flask application instance
    :return: None
    """
    flask_static_digest.init_app(app)
    if app.config["USE_WEBSOCKETS"]:
        socketio.init_app(
            app,
            cors_allowed_origins=_build_origin_check(app),
        )

    # Create app data and report directories
    Path(app.config["APP_DATA_DIRECTORY"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["LOCAL_DATA_DIRECTORY"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["REMOTE_DATA_DIRECTORY"]).mkdir(parents=True, exist_ok=True)
    db.init_app(app)

    if app.config["USE_WEBSOCKETS"]:
        register_handlers(socketio)

    with app.app_context():
        run_alembic_migrations(app.config["SQLALCHEMY_DATABASE_URI"])

    return None


def middleware(app: flask.Flask):
    """
    Register 0 or more middleware (mutates the app passed in).

    :param app: Flask application instance
    :return: None
    """
    _refuse_cross_site_writes(app)
    _refuse_framing(app)
    _harden_responses(app)

    @app.errorhandler(DatabaseFileNotFoundException)
    @app.errorhandler(ReportNotLoadedException)
    def handle_report_not_available(error):
        response = jsonify({"error": str(error)})
        response.status_code = HTTPStatus.NOT_FOUND
        return response

    # 409, not 422: the frontend reads a 422 from the report metadata route as a
    # legacy report that still opens.
    @app.errorhandler(ReportDatabaseNeedsRecovery)
    def handle_report_database_needs_recovery(error: ReportDatabaseNeedsRecovery):
        return jsonify({"error": str(error)}), HTTPStatus.CONFLICT

    # Its own handler so the JSON error body holds in debug mode too, where the
    # catch-all below is not registered.
    @app.errorhandler(InstanceUpdateFailed)
    def handle_instance_update_failed(error: InstanceUpdateFailed):
        return response_internal_server_error(str(error))

    @app.errorhandler(InvalidRequestPayload)
    def handle_invalid_request_payload(error: InvalidRequestPayload):
        return jsonify({"error": str(error)}), HTTPStatus.BAD_REQUEST

    # Both host-key routes resolve the target, so one handler gives them the same
    # answer, and in debug mode too, where the catch-all below is not registered.
    @app.errorhandler(UnreadableSshConfigValue)
    def handle_unreadable_ssh_config_value(error: UnreadableSshConfigValue):
        return response_unprocessable_entity(str(error))

    @app.errorhandler(HTTPException)
    def handle_http_error(error: HTTPException):
        if error.code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
            # Werkzeug also raises 413 for too many form parts or an oversized form
            # field, where quoting the byte limit would name one the request never hit.
            max_content_length = flask.request.max_content_length
            content_length = flask.request.content_length
            if (
                max_content_length is not None
                and content_length is not None
                and content_length > max_content_length
            ):
                return (
                    jsonify(
                        {
                            "error": (
                                "Request exceeds the maximum request size of "
                                f"{max_content_length} bytes."
                            )
                        }
                    ),
                    error.code,
                )

        message = error.description or error.name or "Request failed"
        return (
            jsonify({"error": message}),
            error.code or HTTPStatus.INTERNAL_SERVER_ERROR,
        )

    # Preserve the interactive traceback in debug mode.
    if not app.debug:

        @app.errorhandler(Exception)
        def handle_unexpected_error(error: Exception):
            logger.exception("Unhandled server error", exc_info=error)
            return (
                jsonify({"error": "Internal server error"}),
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    # Only use the middleware if running in pure WSGI (HTTP requests)
    if not app.config.get("USE_WEBSOCKETS"):
        # Enable the Flask interactive debugger in the browser for development. The
        # console evaluates arbitrary Python for whoever reaches it, so it is gated on
        # the posture as well as on debug mode: the config layer already refuses that
        # combination, but ``settings_override`` reaches this point without passing
        # through it.
        if app.debug and not app.config.get("SERVER_MODE"):
            app.wsgi_app = DebuggedApplication(app.wsgi_app, evalex=True)

        # Set the real IP address into request.remote_addr when behind a proxy.
        app.wsgi_app = ProxyFix(app.wsgi_app)

    # CORS configuration
    origins = app.config[ALLOWED_ORIGINS_SETTING]

    CORS(app, origins=origins)

    return None


def open_browser(host, port, instance_id=None):
    url = f"http://{host}:{port}"
    if instance_id:
        url = f"{url}?instanceId={instance_id}"

    max_attempts = 10
    attempt = 0
    app_ready = False

    print(f"Waiting for application to be ready at {url}...")
    while attempt < max_attempts and not app_ready:
        try:
            urlopen(url, timeout=1)
            app_ready = True
        except (URLError, ConnectionError, OSError):
            attempt += 1
            logger.warning(f"Retrying {url}...")
            time.sleep(0.5)

    if not app_ready:
        print(
            f"❌ Application not ready after {max_attempts} attempts - is the front end running?"
        )
    else:
        print(f"Launching browser with url: {url}")

        try:
            if (
                os.name == "posix" and "DISPLAY" in os.environ
            ):  # Checks for non-headless
                subprocess.run(["xdg-open", url], check=True)
            else:
                webbrowser.open(url)
        except webbrowser.Error as e:
            print(f"Could not open the default browser: {e}")


def check_socket_bind(host: str, port) -> tuple[bool, str | None]:
    """
    Try to bind to (host, port). Returns (True, None) if bind succeeds,
    (False, error_message) if it fails (e.g. address already in use).
    The socket is closed before returning so the port can be used by gunicorn.
    """
    port_int = int(port)
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port_int))
        sock.close()
        return True, None
    except OSError as e:
        return False, str(e)


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="A tool for visualizing the Tenstorrent Neural Network model (TT-NN)"
    )
    parser.add_argument(
        "--memory-report-path",
        type=str,
        help="Specify a memory report path",
        default=None,
    )
    parser.add_argument(
        "--profiler-path",
        type=str,
        help="Deprecated: use --memory-report-path",
        default=None,
    )
    parser.add_argument(
        "--performance-path", help="Specify a performance path", default=None
    )
    parser.add_argument(
        "--tt-metal-home", help="Specify a TT-Metal home path", default=None
    )
    parser.add_argument(
        "--host",
        type=str,
        help=(
            "Host to bind to (default: localhost). Without --server, a host other than "
            "localhost or a loopback address is replaced with localhost"
        ),
        default=None,
    )
    parser.add_argument(
        "--port",
        type=str,
        help="Port to bind to (default: 8000)",
        default=None,
    )
    parser.add_argument(
        "--server",
        action="store_true",
        help="Bind to all network interfaces (0.0.0.0) and enable server mode. Useful for servers and VMs",
    )
    parser.add_argument(
        "-d",
        "--daemon",
        action="store_true",
        help="Run the server as a daemon process",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help=(
            "Check this environment against this release's startup requirements and "
            "exit, without starting the server. Exit 0 means it would start. Combine "
            "with --server to check the hosted posture"
        ),
    )
    args = parser.parse_args(argv)
    _resolve_renamed_path(parser, args)
    return args


def _resolve_renamed_path(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """Fold the deprecated ``--profiler-path`` into ``--memory-report-path``.

    Both spellings are accepted together only when they agree, so a wrapper that
    passes both cannot load a different report than the one it meant.
    """
    former = args.profiler_path
    del args.profiler_path
    if former is None:
        return
    if args.memory_report_path is not None and args.memory_report_path != former:
        parser.error(
            "--memory-report-path and --profiler-path name different paths; "
            "pass only --memory-report-path"
        )
    logger.warning("--profiler-path is deprecated; use --memory-report-path instead.")
    args.memory_report_path = former


def run_preflight(args: argparse.Namespace) -> int:
    """Answer "would this release start here?" without starting or stopping anything.

    The gap this closes: a deploy replaces the service and restarts it, and the first
    thing to evaluate whether the new release can run in that environment is the
    service itself, in production, after the old one is gone. Run this against the
    target environment *before* the swap and an unsatisfiable requirement is a failed
    preflight rather than a restart loop (#2004).

    It has to build the config the way ``main`` does — same CLI overrides, same
    singleton, same override loop — or it would be checking a different environment
    than the one that boots. A value the loop cannot read raises ``ValueError`` there,
    which is a failed preflight for the same reason an unmet requirement is: the
    server would not have started either.

    Settings parsed in the ``DefaultConfig`` class body (``MAX_CONTENT_LENGTH``) fail
    earlier still, when this module imports ``settings``, so they never reach this
    function. That is not a hole in the contract — the process exits non-zero with the
    message on stderr, which is what a deploy gate reads.
    """
    try:
        config = _config_after_cli_env(args)
    except ValueError as error:
        print(f"❌ {error}", file=sys.stderr)
        print(
            "This release will NOT start in this environment: a setting could not be "
            "read.",
            file=sys.stderr,
        )
        return 1

    return report_startup_requirements(config.to_dict())


def display_mode_info_without_db(config):
    """Display mode information using only config, without initializing database."""
    # Determine if we're in TT-Metal mode
    tt_metal_home = config.TT_METAL_HOME
    is_tt_metal_mode = tt_metal_home is not None

    if is_tt_metal_mode:
        print("🚀 TT-METAL MODE: Working directly with tt-metal generated directory")
        print(f"   TT_METAL_HOME: {tt_metal_home}")

        profiler_base = Path(tt_metal_home) / "generated" / "ttnn" / "reports"
        performance_base = Path(tt_metal_home) / "generated" / "profiler" / "reports"

        print(f"   Memory reports: {profiler_base}")
        print(f"   Performance reports: {performance_base}")

        # Validate setup
        if not Path(tt_metal_home).exists():
            print(
                f"   ⚠️  Warning: TT_METAL_HOME directory does not exist: {tt_metal_home}"
            )
        elif not (Path(tt_metal_home) / "generated").exists():
            print(f"   ⚠️  Warning: TT-Metal generated directory not found")
        elif not profiler_base.exists():
            print(
                f"   ⚠️  Warning: Memory reports directory not found: {profiler_base}"
            )
        elif not performance_base.exists():
            print(
                f"   ⚠️  Warning: Performance reports directory not found: {performance_base}"
            )
        else:
            print(f"   ✓ TT-Metal setup is valid")
    else:
        print(
            "📁 UPLOAD/SYNC MODE: Using local data directory for uploaded/synced reports"
        )
        print(f"   Local directory: {config.LOCAL_DATA_DIRECTORY}")
        print(f"   Remote directory: {config.REMOTE_DATA_DIRECTORY}")


def _serve(gunicorn_args: list[str], exporter: Optional[UsageMetricsExporter]) -> None:
    """Run gunicorn to completion, stopping the exporter and any prebuild however it
    ends.

    Split out of ``main()`` so the stop on a failed or interrupted server is testable.
    Under ``--daemon`` gunicorn detaches and this returns at once, so the exporter's
    final push happens at launch too. A prebuild this launcher started (#2649) is
    stopped too, as when gunicorn fails to boot; its child would run on otherwise.
    """
    try:
        result = subprocess.run(gunicorn_args)
        if result.returncode != 0:
            sys.exit(result.returncode)
    except KeyboardInterrupt:
        print("\nServer stopped by user (Ctrl+C)")
    finally:
        cancel_prebuilds()
        if exporter is not None:
            exporter.stop()


def _record_launch(config) -> Optional[UsageCollectionConfig]:
    """Record a local launch or report hosted recording status.

    Returns the prepared collection config for a local launch, or ``None`` when nothing
    may be exported: a hosted launch, or one under a recording opt-out.

    Split out of ``main()`` because ``main()`` binds a socket and spawns gunicorn and
    so cannot be called from a test, which would leave the wiring — the part that
    fails open — unpinned.
    """
    # Exported unconditionally so every gunicorn worker this launch spawns shares one
    # identifier, even if recording is switched on part-way through the session.
    os.environ[RUN_ID_ENV_VAR] = start_run()

    server_mode = is_flag_enabled(config.SERVER_MODE)
    disabled_reason = get_recording_disabled_reason(server_mode)
    collection_config: Optional[UsageCollectionConfig] = None
    if not server_mode:
        # Unprepared under an opt-out, as the MCP server does nothing then: the banner
        # still needs the config, but nothing should write an identity or take the
        # preparation lock for a session that cannot export. The file is still kept
        # at 0600, as every launch did before.
        collection_config = (
            prepare_usage_collection_config()
            if disabled_reason is None
            else secure_usage_collection_config()
        )
        print(
            describe_usage_collection(
                collection_config, recording_disabled=disabled_reason is not None
            )
        )

    if disabled_reason is not None:
        unrecognised_value = get_unrecognised_recording_disabled_value()
        if unrecognised_value is not None:
            print(
                f"⚠️  {describe_unrecognised_recording_disabled_value(unrecognised_value)}"
            )

        print(f"📊 Event logging is DISABLED: {disabled_reason}.")
        # No exporter while opted out, matching the banner. Lifting the opt-out
        # mid-session does not start one; that takes the next launch.
        return None

    if server_mode:
        print(
            f"📊 Recording hosted events by browser session under "
            f"{get_event_log_root(server_mode=True)}.\n"
            f"   Session identifiers remain in file paths and are not exported.\n"
            f"   {describe_opt_out(server_mode=True)}"
        )
        return collection_config

    compact_if_needed()
    record_app_start(config, server_mode=server_mode)

    # `print` rather than `logger.info`: nothing has configured logging at this point
    # in `main()` — `create_app()` does that — and the last-resort handler drops
    # anything below WARNING, so an info line here would never be seen.
    print(
        f"📊 Recording events locally to {get_event_log_path()}.\n"
        f"   The application itself does not transmit raw events.\n"
        f"   {describe_opt_out()}"
    )
    return collection_config


def _apply_cli_env_overrides(args: argparse.Namespace) -> None:
    """Write ``--host`` / ``--server`` / ``--port`` into the environment.

    Must run before ``Config()`` so ``override_with_env_variables`` sees the values.
    Workers inherit the mutated environment as a fresh import; the launching process
    relies on the override loop reaching inherited settings.
    """
    # Set independently of ``--host``: ``--server`` is documented as enabling server
    # mode, and the two flags together are the shape that matters — naming an interface
    # explicitly still binds a reachable socket, so letting ``--host`` suppress this
    # would leave every ``@local_only`` endpoint open on it.
    if args.server:
        os.environ["SERVER_MODE"] = "true"
        print("🖥️  Server mode enabled")

    if args.host:
        os.environ["HOST"] = args.host
        print(f"🌐 Binding to host: {args.host} (from --host flag)")
    elif args.server:
        os.environ["HOST"] = "0.0.0.0"
        print("🌐 Binding to all interfaces (0.0.0.0) via --server flag")

    if args.port:
        os.environ["PORT"] = args.port
        print(f"🔌 Binding to port: {args.port}")


def _config_after_cli_env(args: argparse.Namespace) -> DefaultConfig:
    """Apply CLI env mutations and return the config singleton.

    Split out of ``main()`` so ``--server`` / ``--host`` / ``--port`` can be asserted
    without binding a socket or spawning gunicorn. Relies on the override loop — no
    hand-patches of ``HOST`` / ``SERVER_MODE`` / ``PORT``.

    That only works while this is the first construction: ``Config`` is a singleton, so
    an instance built during import would make the writes above silently ineffective and
    ``--server`` would yield ``SERVER_MODE=False`` with no error. The assert makes a
    future import-time ``Config()`` fail loudly instead, which is the guarantee the
    hand-patches used to paper over.
    """
    assert Config._instance is None, (
        "Config was constructed before the CLI flags were applied; "
        "--server / --host / --port would be ignored."
    )

    _apply_cli_env_overrides(args)
    return Config()


def _create_preloaded_instance(args: argparse.Namespace) -> Optional[str]:
    """The instance ``--memory-report-path`` / ``--performance-path`` open the browser on.

    Split out of ``main()`` so the exit message for each bad path can be asserted without
    a launch. ``create_instance_from_local_paths`` raises ``InvalidReportPath`` for the
    memory report and ``InvalidProfilerPath`` for the performance report, names easy to
    swap. Returns ``None`` when neither flag is given.
    """
    if not (args.memory_report_path or args.performance_path):
        return None

    # This needs DB access, so a temporary app is created; workers will create their own.
    app = create_app()
    with app.app_context():
        try:
            session = create_instance_from_local_paths(
                profiler_path=args.memory_report_path,
                performance_path=args.performance_path,
                prebuild=False,
            )
        except InvalidReportPath:
            sys.exit(f"❌ Invalid memory report path: {args.memory_report_path}")
        except InvalidProfilerPath:
            sys.exit(f"❌ Invalid performance path: {args.performance_path}")

        return session.instance_id


def _prebuild_preloaded_report(args: argparse.Namespace, config) -> None:
    """Start building the `--performance-path` report's first view (#2649).

    Called past the port check and migrations, so a launch refused there starts no
    build, and `_serve` stops it however gunicorn ends. The build runs in this
    launcher, whose thread lives while gunicorn runs; its stripe lock makes a worker's
    request wait for the entry rather than build it again. Under `--daemon` this
    launcher exits at once, dropping that lock while its build's child runs on, so
    there it is left to the first request. A worker can't stop this build for its
    slot, as it can its own prebuilds; nor does anything stop it if this launcher alone
    is killed, as by a SIGTERM to it rather than its process group.
    """
    if not args.performance_path or args.daemon:
        return
    config_values = config.to_dict()
    prebuild_performance_report(
        args.performance_path,
        performance_report_cache_directory(config_values),
        performance_report_cache_max_bytes(config_values),
    )


def main():

    run_command = sys.argv[0].split("/")
    if run_command[-1] == "ttnn-visualizer":
        os.environ.setdefault("FLASK_ENV", "production")

    args = parse_args()

    # Before anything that touches the filesystem, migrates data or binds a socket:
    # --check-config is a question about the environment, and must not be answerable
    # only as a side effect of a partial start.
    if args.check_config:
        sys.exit(run_preflight(args))

    # Priority: CLI args > env vars > auto-detection (in settings.py)
    config = _config_after_cli_env(args)
    _validate_startup_requirements(config.to_dict())

    # Display mode information first (using config only, no DB needed)
    if args.tt_metal_home:
        os.environ["TT_METAL_HOME"] = args.tt_metal_home
        config.TT_METAL_HOME = args.tt_metal_home
        # The whole path tree hangs off this root, so rebuild it in one place rather
        # than open-coding the cascade here — the hand-rolled version reached
        # ``APP_DATA_DIRECTORY`` and the DB URI but left ``REPORT_DATA_DIRECTORY`` and
        # the local/remote directories on the value derived at import.
        config.recompute_derived_settings()

    # Check for and migrate old data from site-packages if needed
    # Only migrate if environment variables are not explicitly set
    if not os.getenv("APP_DATA_DIRECTORY") and not os.getenv("REPORT_DATA_DIRECTORY"):
        # Calculate what the old directories would have been (in site-packages)
        old_app_data_dir = config.APPLICATION_DIR
        old_report_data_dir = str(
            Path(config.APPLICATION_DIR).joinpath("ttnn_visualizer", "data")
        )

        # Get new directories (already calculated in config)
        new_app_data_dir = config.APP_DATA_DIRECTORY
        new_report_data_dir = config.REPORT_DATA_DIRECTORY

        # Only migrate if we're not in TT-Metal mode (migration doesn't apply there)
        if not config.TT_METAL_HOME:
            migrate_old_data_directory(
                old_app_data_dir,
                old_report_data_dir,
                new_app_data_dir,
                new_report_data_dir,
                config.DB_VERSION,
            )

    display_mode_info_without_db(config)

    instance_id = _create_preloaded_instance(args)

    reload_requested = _is_dev_debug_requested()
    if config.PRINT_ENV:
        _print_environment(config)

    # Warn if there's a gunicorn config file in current directory
    if Path("gunicorn.conf.py").exists():
        logger.warning(
            "Found gunicorn.conf.py in current directory - this may override environment settings"
        )

    gunicorn_cmd, gunicorn_warning = find_gunicorn_path()

    if gunicorn_warning:
        print(gunicorn_warning)

    gunicorn_args = [
        gunicorn_cmd,
        "-t",
        config.GUNICORN_TIMEOUT,
        "-k",
        config.GUNICORN_WORKER_CLASS,
        "-w",
        config.GUNICORN_WORKERS,
        "-b",
        config.GUNICORN_BIND,
        config.GUNICORN_APP_MODULE,
    ]

    if reload_requested:
        gunicorn_args.insert(1, "--reload")

    if args.daemon:
        gunicorn_args.insert(1, "--daemon")

    # When not daemon, check that we can bind before starting gunicorn (and possibly
    # the browser). If we can't bind, exit with a clear message and do not open browser.
    if not args.daemon:
        can_bind, bind_error = check_socket_bind(config.HOST, config.PORT)
        if not can_bind:
            print(
                "Could not bind to the requested address. The port may already be in use.\n"
                "Try a different port with --port or a different host with --host (e.g. "
                "--port 8001 or --host 127.0.0.1)."
            )
            if bind_error:
                print(f"Details: {bind_error}")
            sys.exit(1)

    if config.LAUNCH_BROWSER_ON_START and not args.daemon:
        flask_env = os.getenv("FLASK_ENV", "development")
        port = config.PORT if flask_env == "production" else config.DEV_SERVER_PORT
        host = config.HOST if flask_env == "production" else config.DEV_SERVER_HOST
        threading.Thread(target=open_browser, args=[host, port, instance_id]).start()

    # Upgrade the app database before binding workers (idempotent; workers also
    # upgrade via create_app when using multi-worker mode).
    run_alembic_migrations(config.SQLALCHEMY_DATABASE_URI)

    _prebuild_preloaded_report(args, config)

    # Deliberately last: every exit above (an invalid report path, a port already in
    # use) ends a launch that never served a request, and counting those would
    # inflate the figure with exactly the sessions where nobody used the tool.
    exporter = start_usage_exporter(_record_launch(config))
    _serve(gunicorn_args, exporter)


if __name__ == "__main__":
    main()
