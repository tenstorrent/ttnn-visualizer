# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import ipaddress
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Set, TypeVar, Union, overload
from urllib.parse import urlsplit

from dotenv import load_dotenv
from sqlalchemy.pool import NullPool
from ttnn_visualizer.event_logging import (
    describe_opt_in,
    describe_opt_out,
    is_recording_enabled,
)
from ttnn_visualizer.utils import (
    FALSE_VALUES,
    TRUE_VALUES,
    get_app_data_directory,
    get_report_data_directory,
    gunicorn_bind_address,
    is_loopback_host,
    is_running_in_container,
    parse_bool,
    parse_tcp_port,
    require_tcp_port,
)

load_dotenv()

logger = logging.getLogger(__name__)


def _build_allowed_origins(
    configured: Optional[str],
    app_port: str,
    dev_server_host: str,
    dev_server_port: str,
    flask_env: str,
) -> List[str]:
    """Resolve the CORS allowlist, defaulting to the narrowest set that still works.

    This governs which *other* pages may read us, not whether the app can reach itself:
    local-only endpoints hand out SSH host, user and path metadata, and with no
    authentication CORS is what stops a page served from a different localhost port
    reading it. Production serves the built SPA same-origin, while ``pnpm dev`` serves
    it from Vite's own origin, so only non-production adds the dev server.

    The default therefore doesn't have to name the origin the app is actually served
    on. A same-origin fetch is unaffected by a missing ``Access-Control-Allow-Origin``,
    so a binding this list doesn't mention still works. Sockets are the exception —
    engine.io refuses an unlisted ``Origin`` outright — which is why they go through
    :func:`build_socketio_origin_check` rather than taking this list verbatim.
    """
    if configured is None:
        configured = f"http://localhost:{app_port}"
        if flask_env.lower() != "production":
            configured += f",http://{dev_server_host}:{dev_server_port}"

    # Trimmed because an allowlist written the natural way ("a, b") would otherwise
    # carry a leading space that can never match an Origin header.
    origins = (origin.strip() for origin in configured.split(","))
    return [origin for origin in origins if origin]


def _hostname_of(host: str) -> str:
    """Hostname from a ``Host`` header or bind address, without port or IPv6 brackets."""
    hostname = host.strip().lower()
    if hostname.startswith("["):
        closing_bracket = hostname.find("]")
        return hostname[1:closing_bracket] if closing_bracket != -1 else hostname[1:]

    return hostname.split(":", 1)[0]


def _names_this_machine(host: str, bind_host: str) -> bool:
    """Whether a ``Host`` header can only be a name for the machine we're running on.

    A ``Host`` header is attacker-controlled, and self-derivation only ever matches a
    *same-origin* request, so the question is which same-origin claims can be forged.
    DNS rebinding forges one for a **name**: a page on ``attacker.example`` points that
    name at 127.0.0.1, and both its origin and the ``Host`` it sends become
    ``attacker.example`` — enough to pass a naive self-check and read instance-scoped
    socket traffic (SSH host, username, paths) from a local install.

    An **IP literal** cannot be forged that way, because no name is resolved: a page
    whose origin is ``http://10.0.0.5:8000`` was served from that address, so matching
    it means the request really is same-origin. That keeps server mode reachable by
    address without configuration, by ``--server`` or a container's ``SERVER_MODE``.
    ``localhost`` and the address passed to ``--host`` are accepted as names the
    operator chose for this machine; every other name — a proxy's, notably — has to go
    in ``ALLOWED_ORIGINS``.
    """
    return _hostname_names_this_machine(_hostname_of(host), bind_host)


def _hostname_names_this_machine(hostname: str, bind_host: str) -> bool:
    """:func:`_names_this_machine` for a hostname already taken from its header."""
    if not hostname:
        return False

    if hostname == _hostname_of(bind_host) or hostname == "localhost":
        return True

    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False

    return True


def _request_own_origins(environ: Mapping[str, Any], bind_host: str) -> Set[str]:
    """Origins naming the app itself, derived as engine.io does when unconfigured.

    Only the derivations whose host survives :func:`_names_this_machine` are returned,
    so an unrecognised name yields nothing to match against rather than trusting itself.
    """
    scheme = environ.get("wsgi.url_scheme")
    host = environ.get("HTTP_HOST")
    if not scheme or not host:
        return set()

    forwarded_scheme = (
        str(environ.get("HTTP_X_FORWARDED_PROTO", scheme)).split(",")[0].strip()
    )
    forwarded_host = (
        str(environ.get("HTTP_X_FORWARDED_HOST", host)).split(",")[0].strip()
    )

    return {
        f"{origin_scheme}://{origin_host}"
        for origin_scheme, origin_host in (
            (scheme, host),
            (forwarded_scheme, forwarded_host),
        )
        if _names_this_machine(origin_host, bind_host)
    }


def build_socketio_origin_check(
    allowed_origins: List[str],
    bind_host: str = "",
) -> Callable[[Optional[str], Mapping[str, Any]], bool]:
    """Accept the configured origins plus the origin the app is actually served on.

    ``flask_cors`` only withholds response headers for an unlisted origin, but engine.io
    refuses the handshake with a 400, and only its unconfigured branch derives the
    allowed origin from the request. Handing it the HTTP allowlist alone therefore
    breaks the app against itself wherever it is not reached as ``localhost``:
    ``--server`` binds and opens ``0.0.0.0``, and ``--host`` names a loopback address
    (or, with ``--server``, any interface). Those same-origin cases are allowed without
    configuration — the allowlist governs which *other* pages may talk to us.

    Self-derivation stops at hosts that can only mean this machine (see
    :func:`_names_this_machine`), so a hosted deployment behind a proxy, or anything
    else reached under a hostname we were not launched with, needs ``ALLOWED_ORIGINS``.

    A callable is also the only form engine.io always consults: an empty list means
    "skip the origin check entirely" there, so configuring ``ALLOWED_ORIGINS=""`` to
    trust nothing would otherwise widen the socket to every origin.
    """

    def is_allowed_origin(origin: Optional[str], environ: Mapping[str, Any]) -> bool:
        if origin in allowed_origins:
            return True

        return origin in _request_own_origins(environ, bind_host)

    return is_allowed_origin


def _origin_hostname(origin: str) -> str:
    """Hostname of an ``ALLOWED_ORIGINS`` entry, or ``""`` where it names none."""
    try:
        return urlsplit(origin).hostname or ""
    except ValueError:
        # A bracketed authority that is not an IPv6 address raises.
        return ""


# The forms a browser writes a ``Host`` header in: a name or IPv4 address, or a bracketed
# IPv6 address, each with an optional port. ``_hostname_of`` reads the text before the
# first colon and ignores the rest, so it would take ``localhost:8000,x`` or
# ``localhost:8000@x`` for ``localhost``; a request's ``Host`` is read by this instead.
_HOST_HEADER = re.compile(
    r"(?:\[(?P<ipv6>[0-9A-Fa-f:.]+)\]|(?P<name>[A-Za-z0-9._-]+))(?::[0-9]{1,5})?"
)


def _parsed_host(host: str) -> Optional[str]:
    """The hostname of a ``Host`` header a browser could have written, lowercased and
    without port or brackets, or ``None`` for any other text."""
    match = _HOST_HEADER.fullmatch(host)
    if match is None:
        return None
    bracketed = match.group("ipv6")
    if bracketed is None:
        return match.group("name").lower()
    try:
        ipaddress.IPv6Address(bracketed)
    except ValueError:
        return None
    return bracketed.lower()


def host_names_this_app(
    host: Optional[str], allowed_origins: List[str], bind_host: str = ""
) -> bool:
    """Whether a request's ``Host`` header is one a local install answers to.

    DNS rebinding makes a page on ``attacker.example`` same-origin with a local install,
    so no origin check ever sees its reads; the ``Host`` it sends still says
    ``attacker.example``, which is the one thing left to refuse it by. Served are the
    hosts :func:`_names_this_machine` accepts and the hostname of each
    ``ALLOWED_ORIGINS`` entry, which the operator has already vouched for. The port is
    not compared: the name is what a rebinding page cannot choose.

    ``X-Forwarded-Host`` is deliberately not read. A same-origin page sets any header it
    likes on its own requests, so only the ``Host`` the browser itself writes counts.

    A missing or empty ``Host`` is served: every browser sends one, so only a
    non-browser client, which rebinding cannot drive, arrives without it. One that is
    not in a form a browser writes is refused whatever it starts with, so a relay that
    joins two ``Host`` headers, or passes a malformed one on, cannot lend an attacker's
    name this machine's.

    An ``ALLOWED_ORIGINS`` entry is trusted by name alone, so it is only as good as that
    name's resolution: one anybody on the network can answer for, as with mDNS, can be
    rebound like any other.
    """
    if not host:
        return True

    # Parsed once, here: the hostname every comparison below reads is the one the
    # strict parse found, never a laxer second reading of the same header.
    hostname = _parsed_host(host)
    if hostname is None:
        return False

    if _hostname_names_this_machine(hostname, bind_host):
        return True

    return any(hostname == _origin_hostname(origin) for origin in allowed_origins)


class _AllowedOrigins:
    """Resolve the CORS allowlist on read rather than at class-body import time.

    ``main()`` defaults ``FLASK_ENV`` to production and applies ``--port`` by mutating
    the environment *after* this module is imported. Today the serving process is a
    fresh gunicorn subprocess that inherits those values, so a value computed in the
    class body happens to be right there — but wrong in the launching process, which
    prints it in the startup environment dump, and wrong for anything that builds an
    app in-process. Reading through ``PORT`` on the owning config also picks up a
    ``--port`` override applied to the config object rather than the environment.
    """

    def __get__(self, instance: object, owner: type) -> List[str]:
        source = instance if instance is not None else owner

        return _build_allowed_origins(
            os.getenv("ALLOWED_ORIGINS"),
            app_port=str(getattr(source, "PORT")),
            dev_server_host=str(getattr(source, "DEV_SERVER_HOST")),
            dev_server_port=str(getattr(source, "DEV_SERVER_PORT")),
            flask_env=os.getenv("FLASK_ENV", "development"),
        )


class _EventLoggingActive:
    """Resolve whether event logging is active, on read rather than at import time.

    A descriptor so the override loop skips it (it tests for ``__get__``) — assigning a
    raw environment string would shadow the live check. Same reason ``ALLOWED_ORIGINS``
    is one. Reading on access also picks up a ``SERVER_MODE`` override applied after
    import, and delegates to :func:`event_logging.is_recording_enabled` so the ``PRINT_ENV``
    dump cannot claim recording is on while the posture or the marker file has switched
    it off.

    Named for the state rather than for any variable, and deliberately not
    ``USAGE_RECORDING_DISABLED``: the attribute answers "is recording on", which is what
    ``PRINT_ENV`` and ``to_dict`` publish, so borrowing the variable's name would
    publish a value that reads true when recording is off.
    """

    def __get__(self, instance: object, owner: type) -> bool:
        server_mode = (
            getattr(instance, "SERVER_MODE", False) if instance is not None else False
        )
        return is_recording_enabled(server_mode)


_DEFAULT_SSH_PORT = 22
_HOSTED_DEFAULT_MAX_CONTENT_LENGTH = 1 * 1024 * 1024 * 1024
DEFAULT_SECRET_KEY = "90909"
# Counts UTF-8 bytes, not entropy — a floor against an obviously-short key, not a
# strength check. Lowered to unblock deployments provisioned before the check existed.
# Stopgap, superseded by #2002; the rationale lives with the validator that applies it,
# in ``startup_requirements.py::_hosted_secret_key_failure``.
MIN_HOSTED_SECRET_KEY_BYTES = 8

# The address local mode binds when ``HOST`` names anything but this machine.
LOCAL_MODE_HOST = "localhost"


def _parse_max_content_length(env_value: str) -> Optional[int]:
    """Empty means no global request limit — the bare form ``.env.sample`` documents.

    Anything else unreadable raises, for the reason ``SERVER_MODE`` is strict: the
    value to fall back on is *no limit*, so guessing would drop an upload cap the
    operator asked for. The class-body call is unguarded, so this message is what
    they get in place of a bare ``int()`` traceback; the override loop catches it
    and keeps the declared limit instead.

    Zero and negatives are refused too: Werkzeug would reject every request with a
    body, while the SPA reads a non-positive limit as none at all and starts uploads
    the server can only refuse.
    """
    if not env_value:
        return None

    value: Optional[int]
    try:
        value = int(env_value)
    except ValueError:
        value = None

    if value is None or value <= 0:
        raise ValueError(
            f"MAX_CONTENT_LENGTH={env_value!r} is not a positive byte count. "
            "Set a whole number of bytes above zero, or leave it empty for no limit."
        )

    return value


def get_effective_max_content_length(
    server_mode: bool, configured_value: Optional[int], is_configured: bool
) -> Optional[int]:
    """Supply the hosted default without replacing an operator-provided value.

    ``None`` means both "never configured" and "explicitly no limit", so the caller
    says which it has rather than this function re-deriving it from the environment —
    that is what lets ``settings_override`` pin a hosted app to no limit.
    """
    if server_mode and configured_value is None and not is_configured:
        return _HOSTED_DEFAULT_MAX_CONTENT_LENGTH

    return configured_value


def _parse_ssh_port(env_value: Optional[str]) -> int:
    """Range-check an SSH port, falling back to the default for anything unusable.

    The class body has nothing else to keep, so substituting the default is the only
    option here. The override loop uses :func:`require_tcp_port` instead, which reports
    a bad value rather than changing the port silently — an out-of-range one is
    published to the browser through ``_build_spa_client_config``.
    """
    return parse_tcp_port(env_value, default=_DEFAULT_SSH_PORT)


_T = TypeVar("_T")
_D = TypeVar("_D")


def _require_whole_number_at_least(env_value: str, minimum: int, unit: str) -> int:
    """A whole number of `unit` no less than `minimum`, else ``ValueError``: the strict
    half's check for a count, which the override loop reports before keeping the
    declared value."""
    number = int(env_value, 10)
    if number < minimum:
        raise ValueError(f"{number} {unit} is below the least allowed, {minimum}")

    return number


def _parse_or_default(
    env_value: Optional[str], require: Callable[[str], _T], default: _D
) -> Union[_T, _D]:
    """The lenient half of a setting, for the class body: `require`'s reading of
    `env_value`, or `default` when it is unset, blank or unusable.

    For settings whose default is the safe guess, since the class body has no declared
    value to keep. The override loop calls `require` alone, so a bad value is still
    reported there.
    """
    if env_value is None or not env_value.strip():
        return default

    try:
        return require(env_value)
    except ValueError:
        return default


_MIN_SESSION_MAX_UPLOADED_REPORTS = 1
_DEFAULT_SESSION_MAX_UPLOADED_REPORTS = 10


def _require_session_max_uploaded_reports(env_value: str) -> int:
    """Range-check the session report cap, raising ``ValueError`` for anything unusable.

    ``0`` is the value worth refusing rather than accepting. It reads as "store nothing",
    but every call site spells the bound ``lst[-cap:]`` and ``[-0:]`` returns the *whole*
    list, so a zero turns the cap into no cap at all — the opposite of what the setting
    exists for, and the signed session cookie then grows without limit as uploads
    accumulate. A negative value inverts the slice in its own surprising way.

    The strict half, for the override loop, which has a declared value to keep and would
    rather report a bad one than substitute silently. Same split as
    :func:`require_tcp_port` against :func:`_parse_ssh_port`.
    """
    return _require_whole_number_at_least(
        env_value, _MIN_SESSION_MAX_UPLOADED_REPORTS, "reports"
    )


def _parse_session_max_uploaded_reports(env_value: Optional[str]) -> int:
    """Lenient half, for the class body, which has no declared value to fall back on.

    Substituting the default is safe here in a way it is not for ``MAX_CONTENT_LENGTH``:
    the fallback is a *tighter* bound than the unusable value asked for, so guessing
    cannot drop a protection the operator wanted. The override loop still reports the bad
    value, so nobody is left guessing why their setting was ignored.
    """
    return _parse_or_default(
        env_value,
        _require_session_max_uploaded_reports,
        _DEFAULT_SESSION_MAX_UPLOADED_REPORTS,
    )


# Hosted serves a trace whole and the browser parses it as one string: Chromium stops
# near 512 MiB, while Firefox and Safari take more, so raise this to serve those.
_DEFAULT_MAX_NPE_TRACE_BYTES = 512 * 1024 * 1024


def _require_positive_byte_count(env_value: str) -> int:
    """Strict half of a byte count, a cap or a floor, for the override loop: a whole
    number of bytes above zero, else ``ValueError``, which the loop reports before
    keeping the declared value.
    """
    return _require_whole_number_at_least(env_value, 1, "bytes")


@overload
def _parse_byte_count(env_value: Optional[str], default: int) -> int: ...


@overload
def _parse_byte_count(
    env_value: Optional[str], default: None = None
) -> Optional[int]: ...


def _parse_byte_count(
    env_value: Optional[str], default: Optional[int] = None
) -> Optional[int]:
    """Lenient half of a byte count, for the class body: anything unusable is `default`,
    so a typo can't remove the cap or floor it sets. A None default is one the caller
    derives instead, such as the hosted floor from its volume's size."""
    return _parse_or_default(env_value, _require_positive_byte_count, default)


# Most bytes of NPE trace indexes kept under the app data directory, for the traces of
# performance reports (#2461). An index is about the size of its trace's JSON, so this
# keeps several of the largest traces: an 845 MiB trace's index is about 0.9 GB.
# Quoted in .env.sample's MIN_HOSTED_FREE_BYTES text and in CONVENTIONS.md, "Hosted
# uploads reserve room as their body arrives".
_DEFAULT_NPE_INDEX_CACHE_MAX_BYTES = 4 * 1024 * 1024 * 1024


# Most bytes of performance reports kept under the app data directory (#2647). An
# 80.8k-row report is 94 MB of JSON and about 7 MB as a zstd frame (it compresses
# ~13.8x), with a gzip body of similar size beside it, so this keeps roughly 75 large
# reports or far more small ones.
# Quoted in .env.sample's PERFORMANCE_REPORT_CACHE_MAX_BYTES text, and summed into the
# 5 GiB of its MIN_HOSTED_FREE_BYTES text and of CONVENTIONS.md, "Hosted uploads
# reserve room as their body arrives".
_DEFAULT_PERFORMANCE_REPORT_CACHE_MAX_BYTES = 1024 * 1024 * 1024


# A pebibyte: past any volume the cache could fill, and far inside what its float
# arithmetic (`EVICTION_LOW_WATER_FRACTION`) can hold.
_MAX_PERFORMANCE_REPORT_CACHE_MAX_BYTES = 1 << 50


def _require_byte_count_or_zero(env_value: str) -> int:
    """Strict half of a cache cap that `0` turns off, for the override loop: a whole
    number of bytes, from zero to `_MAX_PERFORMANCE_REPORT_CACHE_MAX_BYTES`, else
    ``ValueError``, which the loop reports before keeping the declared value."""
    max_bytes = _require_whole_number_at_least(env_value, 0, "bytes")
    if max_bytes > _MAX_PERFORMANCE_REPORT_CACHE_MAX_BYTES:
        raise ValueError(
            f"{max_bytes} bytes is above the most allowed, "
            f"{_MAX_PERFORMANCE_REPORT_CACHE_MAX_BYTES}"
        )
    return max_bytes


# What a hosted upload must leave free on its volume, unless configured: a tenth of the
# volume, and never less than this, so the report cache, its build workspaces, the app
# database and logs keep room however the volume is sized. Uploads are refused somewhat
# early: what one in flight has already written counts once in the volume's free space
# and again in its reservation.
_DEFAULT_MIN_HOSTED_FREE_BYTES = 5 * 1024 * 1024 * 1024
_DEFAULT_MIN_HOSTED_FREE_DIVISOR = 10


def get_min_hosted_free_bytes(configured: Optional[int], volume_bytes: int) -> int:
    """The free space hosted uploads must leave on a volume of `volume_bytes`."""
    if configured is not None:
        return configured
    return max(
        _DEFAULT_MIN_HOSTED_FREE_BYTES, volume_bytes // _DEFAULT_MIN_HOSTED_FREE_DIVISOR
    )


# How long a SERVER_MODE upload is kept, counted from when it was saved. A week: long
# enough to come back to a report over a working week and its weekend, short enough
# that a volume someone filled on purpose has room again within days. Never less than
# an hour: an upload's folder is named when its save starts, once its body has arrived,
# and a save takes far less, so none is swept while it is still being written.
_DEFAULT_HOSTED_UPLOAD_RETENTION_HOURS = 7 * 24
_MIN_HOSTED_UPLOAD_RETENTION_HOURS = 1
# Over a century: past anything a deployment would keep, and far inside what the
# sweep's arithmetic on the clock can hold.
_MAX_HOSTED_UPLOAD_RETENTION_HOURS = 1_000_000


def _require_hosted_upload_retention_hours(env_value: str) -> int:
    """Strict half, for the override loop: a whole number of hours, at least one and at
    most `_MAX_HOSTED_UPLOAD_RETENTION_HOURS`, else ``ValueError``, which the loop
    reports before keeping the declared retention."""
    hours = _require_whole_number_at_least(
        env_value, _MIN_HOSTED_UPLOAD_RETENTION_HOURS, "hours"
    )
    if hours > _MAX_HOSTED_UPLOAD_RETENTION_HOURS:
        raise ValueError(
            f"{hours} hours is above the most allowed, "
            f"{_MAX_HOSTED_UPLOAD_RETENTION_HOURS}"
        )
    return hours


def _parse_hosted_upload_retention_hours(env_value: Optional[str]) -> int:
    """Lenient half, for the class body: anything unusable is the default, which still
    removes uploads, so a typo can't keep them for good or remove them at once."""
    return _parse_or_default(
        env_value,
        _require_hosted_upload_retention_hours,
        _DEFAULT_HOSTED_UPLOAD_RETENTION_HOURS,
    )


# Settings whose class body parses more richly than their type. Keyed by name because
# the rule belongs to the setting: dispatching on ``int`` alone would drop the SSH port
# range check, and ``MAX_CONTENT_LENGTH`` is an ``int`` whose empty value is not one.
_ENV_PARSERS: Mapping[str, Callable[[str], Any]] = {
    "SSH_DEFAULT_PORT": require_tcp_port,
    "MAX_CONTENT_LENGTH": _parse_max_content_length,
    "SESSION_MAX_UPLOADED_REPORTS": _require_session_max_uploaded_reports,
    "MAX_NPE_TRACE_BYTES": _require_positive_byte_count,
    "NPE_INDEX_CACHE_MAX_BYTES": _require_positive_byte_count,
    "PERFORMANCE_REPORT_CACHE_MAX_BYTES": _require_byte_count_or_zero,
    "MIN_HOSTED_FREE_BYTES": _require_positive_byte_count,
    "HOSTED_UPLOAD_RETENTION_HOURS": _require_hosted_upload_retention_hours,
}

# Booleans an unreadable value must stop the app over rather than warn about. Registered
# per setting rather than passed at the call site, so the class body and the override
# loop can't disagree about which spellings are fatal: the loop has no call site to pass
# it at, and ``create_app``'s ``load_dotenv`` can introduce a value the class body never
# saw. ``SERVER_MODE`` is the one whose fallback is itself a posture — keeping the
# default means *local*, which un-gates every ``@local_only`` endpoint.
_STRICT_BOOLEANS = frozenset({"SERVER_MODE"})

# Config attributes whose environment variable is spelled differently. ``DEBUG`` is the
# only one: a bare ``DEBUG`` variable is the development knob ``pnpm flask:start-debug``
# sets, read by ``_is_dev_debug_requested()`` in ``app.py`` (#1922), so reading the
# attribute name would let it turn on Flask's debug mode — and suppress the catch-all
# error handler — for anyone who only wanted verbose logs.
_ENV_ALIASES: Mapping[str, str] = {"DEBUG": "FLASK_DEBUG"}


def _event_logging_remedy(env_value: str) -> str:
    """What to tell an operator who set ``USAGE_RECORDING_ACTIVE``.

    Value-dependent because the two directions need opposite advice, and each names a
    *value* rather than a bare variable — the polarity is inverted, so "set
    ``USAGE_RECORDING_DISABLED`` instead" reads as a rename and lands the operator on a
    silent no-op. Both sentences come from ``event_logging`` so the marker path is written
    once. Full argument: CONVENTIONS.md, "The loop walks the MRO and skips derived
    settings".
    """
    # Only a recognised *true* is read as asking to record. Recording is already the
    # default, so nobody sets this variable to get it — an unrecognised value is far
    # likelier to be a botched opt-out than a botched opt-in, and that is the same
    # reading ``_is_recording_disabled_by_environment`` gives its own typos.
    server_mode = parse_bool(os.getenv("SERVER_MODE", "")) is True
    if parse_bool(env_value) is True:
        # Must name the inverse *value*, and must assert nothing about the current
        # state. The posture is readable here, but the marker file is not consulted and
        # a ``settings_override`` posture never reaches the environment, so a sentence
        # that describes the state would be wrong for somebody — see the docstring on
        # ``describe_opt_in``, which has been wrong twice for exactly that reason.
        return describe_opt_in(server_mode)

    return describe_opt_out(server_mode)


# Descriptor-backed settings whose own name reaches nothing, mapped to the advice for
# an operator who set one (#1921). ``ALLOWED_ORIGINS`` is the other descriptor and is
# deliberately absent: it reads ``os.getenv("ALLOWED_ORIGINS")`` itself, so its silence
# is correct. Values are callables because a bare variable name cannot carry the
# polarity — see :func:`_event_logging_remedy`. Why any of this: CONVENTIONS.md,
# "The loop walks the MRO and skips derived settings".
_ENV_NAME_UNREAD: Mapping[str, Callable[[str], str]] = {
    "USAGE_RECORDING_ACTIVE": _event_logging_remedy,
}

# The override loop leaves three different kinds of attribute alone, and they have
# three different lifetimes — a maintainer adding a setting needs to know which rule
# applies, so they are named separately and unioned at the point of use rather than
# flattened into one set.

# Computed from other settings or from the filesystem, and rebuilt as a group by
# :meth:`DefaultConfig.recompute_derived_settings`. The loop must not assign these
# individually: a string-typed one (``GUNICORN_BIND``, ``SQLALCHEMY_DATABASE_URI``,
# ``APPLICATION_DIR``) would accept an env value and diverge from its parents, and the
# ``Path`` ones are declined by ``_coerce_env_value`` anyway. ``APP_DATA_DIRECTORY`` /
# ``REPORT_DATA_DIRECTORY`` are here rather than overridable because setting either one
# alone would leave the ``Path`` children and the DB URI on the import-time tree — the
# recompute still honours their variables (:data:`_RECOMPUTE_HONOURS`), it just rebuilds
# everything below them at the same time.
_ENV_OVERRIDE_DERIVED = frozenset(
    {
        "APPLICATION_DIR",
        "APP_DATA_DIRECTORY",
        "REPORT_DATA_DIRECTORY",
        "LOCAL_DATA_DIRECTORY",
        "REMOTE_DATA_DIRECTORY",
        "SQLALCHEMY_DATABASE_URI",
        "STATIC_ASSETS_DIR",
        "GUNICORN_BIND",
        "SESSION_COOKIE_SECURE",
    }
)

# Structural constants: the app is built around these values, so there is no variable to
# offer. Changing one is a code change.
_ENV_OVERRIDE_CONSTANTS = frozenset(
    {
        "DB_VERSION",
        "PROFILER_DIRECTORY_NAME",
        "PERFORMANCE_DIRECTORY_NAME",
        "NPE_DIRECTORY_NAME",
        "MLIR_DIRECTORY_NAME",
        "TEST_CONFIG_FILE",
        "SQLITE_DB_PATH",
        "SQLALCHEMY_ENGINE_OPTIONS",
        "SQLALCHEMY_TRACK_MODIFICATIONS",
        "SEND_FILE_MAX_AGE_DEFAULT",
    }
)

# Settings nobody has made configurable *yet* — deployment knobs whose answer today is
# "no", not "never".
_ENV_OVERRIDE_UNCONFIGURED = frozenset(
    {
        "SESSION_COOKIE_SAMESITE",
        "PRINT_ENV",
    }
)

# When adding a new constant or derived string attribute, list it in the matching set
# above — type decline only catches ``Path`` / ``dict``, and
# ``test_the_settings_inventory_is_pinned`` will fail until it is classified.
_ENV_OVERRIDE_SKIP = (
    _ENV_OVERRIDE_DERIVED | _ENV_OVERRIDE_CONSTANTS | _ENV_OVERRIDE_UNCONFIGURED
)

# Skipped names whose variable is still honoured, by the recompute rather than the loop.
# Setting one of these is not a mistake, so it must not draw the warning the rest do.
_RECOMPUTE_HONOURS = frozenset({"APP_DATA_DIRECTORY", "REPORT_DATA_DIRECTORY"})


def _env_name_for(key: str) -> str:
    """The variable a setting reads, so every registry can be keyed by attribute name.

    Both parse paths take the attribute and resolve the variable here, which keeps the
    aliased spelling written once and lets warnings still name what the operator set.
    """
    return _ENV_ALIASES.get(key, key)


def _keep_declared(key: str, declared: Any, env_value: str, expected: str) -> Any:
    logger.warning(
        "Ignoring %s=%r: expected %s. Keeping %r.",
        _env_name_for(key),
        env_value,
        expected,
        declared,
    )
    return declared


def _coerce_bool(key: str, declared: bool, env_value: str) -> bool:
    """Parse a boolean setting, refusing a value we don't recognise where it matters.

    Shared by the class body and the override loop so a spelling can't be fatal at
    import and tolerated afterwards. Everything outside :data:`_STRICT_BOOLEANS` is a
    feature flag and keeps its default with a warning, which doesn't warrant refusing
    to boot.
    """
    parsed = parse_bool(env_value)
    if parsed is not None:
        return parsed

    if key in _STRICT_BOOLEANS:
        recognised = ", ".join(sorted(TRUE_VALUES | FALSE_VALUES))
        raise ValueError(
            f"{_env_name_for(key)}={env_value!r} is not a recognised boolean. "
            f"Use one of: {recognised}."
        )

    return bool(_keep_declared(key, declared, env_value, "a boolean"))


def _parse_env_bool(key: str, default: bool) -> bool:
    """Read a boolean setting in the class body, reporting a value we don't recognise.

    Shared with the override loop via :func:`_coerce_bool`, so a spelling can't be fatal
    at import and tolerated afterwards. A strict setting raises from here, which lands
    on ``stderr`` before ``create_app`` configures logging; that is the point, since a
    warning at this stage goes nowhere.
    """
    env_value = os.getenv(_env_name_for(key))
    if env_value is None:
        return default

    return _coerce_bool(key, default, env_value)


def _coerce_env_value(key: str, declared: Any, env_value: str) -> Any:
    """Parse an environment string into the value the class body would have produced.

    Assigning the raw string would discard that parse, and ``"false"`` is truthy — so
    an explicitly disabled boolean setting would come back enabled.

    Keyed by *attribute*, like every registry here, so an aliased setting reaches its
    parser; warnings name the variable through :func:`_env_name_for`.

    Settings with an entry in :data:`_ENV_PARSERS` reuse it; the rest dispatch on the
    declared type, not on how the value looks, since ``PORT`` and the ``GUNICORN_*``
    settings are strings because ``main()`` passes them to gunicorn as arguments. A
    value the declared type can't represent is reported and discarded rather than
    applied, so a typo can't quietly reconfigure the app.
    """
    parser = _ENV_PARSERS.get(key)
    if parser is not None:
        try:
            return parser(env_value)
        except ValueError:
            return _keep_declared(key, declared, env_value, "a parseable value")

    # bool before int: ``isinstance(True, int)`` is True.
    if isinstance(declared, bool):
        return _coerce_bool(key, declared, env_value)

    if isinstance(declared, int):
        try:
            return int(env_value)
        except ValueError:
            return _keep_declared(key, declared, env_value, "an integer")

    # A setting declared ``None`` (``MALWARE_SCANNER``, ``TT_METAL_HOME``) is an
    # optional string, so the raw value is already what the class body would hold.
    if declared is None or isinstance(declared, str):
        return env_value

    # Everything else is derived rather than configured — the ``Path`` directories, the
    # engine options dict — and handing the app a raw string where it expects a parsed
    # value is worse than declining. The override loop also lists these in
    # :data:`_ENV_OVERRIDE_SKIP`; this is the backstop for any future non-skipped type.
    return _keep_declared(
        key,
        declared,
        env_value,
        f"a coercible type, not {type(declared).__name__}",
    )


class DefaultConfig(object):
    # General Settings
    SECRET_KEY = os.getenv("SECRET_KEY", DEFAULT_SECRET_KEY)
    DEBUG = _parse_env_bool("DEBUG", False)
    TESTING = False
    PRINT_ENV = True
    SERVER_MODE = _parse_env_bool("SERVER_MODE", False)
    # Event logging is on by default; ``USAGE_RECORDING_DISABLED=true`` is the
    # opt-out. The backend stores events locally and never forwards them.
    # See backend/ttnn_visualizer/event_logging.py.
    USAGE_RECORDING_ACTIVE = _EventLoggingActive()
    MALWARE_SCANNER = os.getenv("MALWARE_SCANNER")
    BASE_PATH = os.getenv("BASE_PATH", "/")
    MAX_CONTENT_LENGTH = _parse_max_content_length(os.getenv("MAX_CONTENT_LENGTH", ""))
    # Most JSON an NPE trace may hold under SERVER_MODE; local installs aren't capped.
    MAX_NPE_TRACE_BYTES = _parse_byte_count(
        os.getenv("MAX_NPE_TRACE_BYTES"), _DEFAULT_MAX_NPE_TRACE_BYTES
    )
    # Most bytes the app data directory's NPE trace indexes may hold before the least
    # recently used are removed. #2461
    NPE_INDEX_CACHE_MAX_BYTES = _parse_byte_count(
        os.getenv("NPE_INDEX_CACHE_MAX_BYTES"), _DEFAULT_NPE_INDEX_CACHE_MAX_BYTES
    )
    # Most bytes the performance report cache may hold before the least recently used
    # are removed; 0 stores none, so every report is built for its request. #2647
    PERFORMANCE_REPORT_CACHE_MAX_BYTES = _parse_or_default(
        os.getenv("PERFORMANCE_REPORT_CACHE_MAX_BYTES"),
        _require_byte_count_or_zero,
        _DEFAULT_PERFORMANCE_REPORT_CACHE_MAX_BYTES,
    )
    # Free space SERVER_MODE uploads must leave on their volume; None, the default for an
    # unusable value too, derives it from the volume's size (`get_min_hosted_free_bytes`).
    MIN_HOSTED_FREE_BYTES = _parse_byte_count(os.getenv("MIN_HOSTED_FREE_BYTES"))
    # Hours a SERVER_MODE upload is kept before the retention sweep removes it
    # (`hosted_retention.py`); local installs keep theirs until the user deletes them.
    HOSTED_UPLOAD_RETENTION_HOURS = _parse_hosted_upload_retention_hours(
        os.getenv("HOSTED_UPLOAD_RETENTION_HOURS")
    )

    # Path Settings
    DB_VERSION = "0.113.0"  # App version when DB schema last changed
    APPLICATION_DIR = os.path.abspath(os.path.join(__file__, "..", os.pardir))
    TT_METAL_HOME = os.getenv("TT_METAL_HOME", None)
    APP_DATA_DIRECTORY = os.getenv(
        "APP_DATA_DIRECTORY",
        get_app_data_directory(TT_METAL_HOME, APPLICATION_DIR),
    )
    REPORT_DATA_DIRECTORY = os.getenv(
        "REPORT_DATA_DIRECTORY",
        get_report_data_directory(TT_METAL_HOME, APPLICATION_DIR),
    )
    LOCAL_DATA_DIRECTORY = Path(REPORT_DATA_DIRECTORY).joinpath("local")
    REMOTE_DATA_DIRECTORY = Path(REPORT_DATA_DIRECTORY).joinpath("remote")
    PROFILER_DIRECTORY_NAME = "profiler-reports"
    PERFORMANCE_DIRECTORY_NAME = "performance-reports"
    NPE_DIRECTORY_NAME = "npe-reports"
    MLIR_DIRECTORY_NAME = "mlir-reports"

    STATIC_ASSETS_DIR = Path(APPLICATION_DIR).joinpath("ttnn_visualizer", "static")
    SEND_FILE_MAX_AGE_DEFAULT = 0

    LAUNCH_BROWSER_ON_START = _parse_env_bool("LAUNCH_BROWSER_ON_START", True)

    # Remote SSH connection dialog defaults (local install only — suppressed under SERVER_MODE).
    SSH_DEFAULT_PORT = _parse_ssh_port(os.getenv("SSH_DEFAULT_PORT"))
    SSH_DEFAULT_MEMORY_REPORT_PATH = os.getenv("SSH_DEFAULT_MEMORY_REPORT_PATH", "")
    SSH_DEFAULT_PERFORMANCE_PATH = os.getenv("SSH_DEFAULT_PERFORMANCE_PATH", "")
    # Remote SSH subprocess timeouts (seconds).
    SSH_SUBPROCESS_TIMEOUT = int(os.getenv("SSH_SUBPROCESS_TIMEOUT", "120"))
    SSH_REMOTE_CHECK_TIMEOUT = int(os.getenv("SSH_REMOTE_CHECK_TIMEOUT", "45"))

    # File Name Configs
    TEST_CONFIG_FILE = "config.json"
    SQLITE_DB_PATH = "db.sqlite"

    # For development you may want to disable sockets
    USE_WEBSOCKETS = _parse_env_bool("USE_WEBSOCKETS", True)

    # SQL Alchemy Settings
    # Build database path - use absolute path to avoid any ambiguity
    _db_file_path = str(Path(APP_DATA_DIRECTORY) / f"ttnn_{DB_VERSION}.db")
    SQLALCHEMY_DATABASE_URI = f"sqlite:///{_db_file_path}"
    SQLALCHEMY_ENGINE_OPTIONS = {
        # SQLite-specific settings for multi-process/worker environments
        # NullPool: Each worker gets its own connection, avoiding file locking issues
        # This is critical for gunicorn's multi-worker mode with SQLite
        "poolclass": NullPool,
        "connect_args": {
            "check_same_thread": False,  # Allow SQLite to be used across threads in gevent
        },
    }
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Gunicorn settings
    GUNICORN_WORKER_CLASS = os.getenv("GUNICORN_WORKER_CLASS", "gevent")
    GUNICORN_WORKERS = os.getenv("GUNICORN_WORKERS", "1")
    GUNICORN_TIMEOUT = os.getenv("GUNICORN_TIMEOUT", "60")
    PORT = os.getenv("PORT", "8000")
    # The wildcard in a container is for ``SERVER_MODE`` set by environment alone, which
    # must still reach a published port; in local mode ``_keep_local_mode_on_loopback``
    # replaces it with loopback, as it does any other wider bind.
    HOST = os.getenv(
        "HOST", "0.0.0.0" if is_running_in_container() else LOCAL_MODE_HOST
    )
    # Read from the environment because ``.env.sample`` documents both, and an operator
    # running Vite on a non-default port needs the dev CORS allowlist and ``main()``'s
    # browser-open target to follow. Plain strings, like ``HOST`` / ``PORT``.
    DEV_SERVER_PORT = os.getenv("DEV_SERVER_PORT", "5173")
    DEV_SERVER_HOST = os.getenv("DEV_SERVER_HOST", "localhost")

    ALLOWED_ORIGINS = _AllowedOrigins()

    GUNICORN_BIND = gunicorn_bind_address(HOST, PORT)
    GUNICORN_APP_MODULE = os.getenv(
        "GUNICORN_APP_MODULE", "ttnn_visualizer.app:create_app()"
    )

    # Session Settings
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = False  # Recomputed for hosted mode below.
    # Max uploaded report names / instance IDs stored in session cookie (FIFO); avoids cookie size limits (e.g. 4KB)
    SESSION_MAX_UPLOADED_REPORTS = _parse_session_max_uploaded_reports(
        os.getenv("SESSION_MAX_UPLOADED_REPORTS")
    )

    def override_with_env_variables(self):
        """Override config values with environment variables.

        Walks the MRO so inherited settings on ``DefaultConfig`` are reachable when the
        concrete class is a subclass. Subclass declarations win because later
        ``setattr`` calls overwrite earlier ones. Values are coerced to what the class
        body would have produced; see :func:`_coerce_env_value`. Attributes read a
        differently named variable where :data:`_ENV_ALIASES` says so.

        Derived and constant attributes in :data:`_ENV_OVERRIDE_SKIP` are left alone;
        :meth:`recompute_derived_settings` rebuilds everything computed from them
        afterwards, so a late ``TT_METAL_HOME``, ``HOST`` or ``PORT`` cannot leave a
        child on the import-time value.
        """
        for cls in reversed(type(self).__mro__):
            for key, value in cls.__dict__.items():
                if key.startswith("_"):
                    continue

                # Descriptors (and methods) resolve their own value on read; assigning
                # the raw environment string over one would shadow it with an unparsed
                # value. Reported first for the one whose name configures nothing.
                if hasattr(value, "__get__"):
                    self._report_unread_name(key)
                    continue

                env_value = os.getenv(_env_name_for(key))
                if env_value is None:
                    continue

                if key in _ENV_OVERRIDE_SKIP:
                    self._report_ignored_skip(key, env_value)
                    continue

                setattr(self, key, _coerce_env_value(key, value, env_value))

        self._keep_local_mode_on_loopback()
        self.recompute_derived_settings()
        self._refuse_debug_under_server_mode()

    @staticmethod
    def _report_ignored_skip(key: str, env_value: str) -> None:
        """Say so when a variable names a setting the loop will not apply.

        Declining a value warns (:func:`_keep_declared`), so an operator who sets an
        uncoercible one hears about it. Dropping a skipped one silently is the same
        outcome with no signal, and for a hand-maintained list that is where feedback
        matters most: an inert variable is indistinguishable from a typo in its name.
        Names the recompute honours are excluded — those are applied, just not here.
        """
        if key in _RECOMPUTE_HONOURS:
            return

        logger.warning(
            "Ignoring %s=%r: it is derived from other settings or fixed in code, so it "
            "is not configurable. Keeping the value the application computed.",
            _env_name_for(key),
            env_value,
        )

    @staticmethod
    def _report_unread_name(key: str) -> None:
        """Say so when a variable names a setting whose own name configures nothing.

        The counterpart to :meth:`_report_ignored_skip` for the descriptors the loop
        skips before it reads the environment at all. The mistake it catches is a
        reasonable one: ``PRINT_ENV`` prints these attributes in the same ``KEY=value``
        form as the settings that really are variables, so the operator copies a line
        out of the dump. Its own message rather than the skip one, which says the value
        is derived or fixed in code — untrue here, and it would leave them no way
        forward.

        Looks the key up before touching the environment, so the descriptors that read
        their own variable (``ALLOWED_ORIGINS``) and the plain methods the loop also
        skips cost nothing and stay silent.
        """
        remedy = _ENV_NAME_UNREAD.get(key)
        if remedy is None:
            return

        # The attribute name, not :func:`_env_name_for` — a setting here has no alias
        # by definition, and ``test_every_registry_is_keyed_the_way_it_is_looked_up``
        # pins that.
        env_value = os.getenv(key)
        if env_value is None:
            return

        logger.warning(
            "Ignoring %s=%r: it is the name of a published setting, not a variable the "
            "application reads. %s",
            key,
            env_value,
            remedy(env_value),
        )

    def recompute_derived_settings(self) -> None:
        """Rebuild values derived from operator-controlled settings.

        The whole path tree hangs off ``TT_METAL_HOME``, which the class body reads at
        import and the override loop can read again later — this module's ``load_dotenv``
        takes the nearest ``.env`` searching upwards from here (the working directory
        under a REPL or debugger), while ``create_app``'s always targets ``backend/.env``,
        so the two reads genuinely can differ. Rebuilding the group as a unit
        is what stops a new root from serving reports out of ``$TT_METAL_HOME/generated``
        while the database and upload directories stay on the import-time tree.

        Called after the override loop and from ``main()``'s ``--tt_metal_home``
        handling, so both paths derive these values once, here, rather than each
        open-coding a partial cascade.

        ``APP_DATA_DIRECTORY`` / ``REPORT_DATA_DIRECTORY`` keep the precedence the class
        body gives them: an explicit variable wins over the derivation, and their
        children follow whichever value won.

        The hosted request limit follows the same rule: an explicit value wins, while
        an absent value derives the hosted default from ``SERVER_MODE``.
        """
        self.APP_DATA_DIRECTORY = os.getenv(
            "APP_DATA_DIRECTORY",
            get_app_data_directory(self.TT_METAL_HOME, self.APPLICATION_DIR),
        )
        self.REPORT_DATA_DIRECTORY = os.getenv(
            "REPORT_DATA_DIRECTORY",
            get_report_data_directory(self.TT_METAL_HOME, self.APPLICATION_DIR),
        )
        self.LOCAL_DATA_DIRECTORY = Path(self.REPORT_DATA_DIRECTORY).joinpath("local")
        self.REMOTE_DATA_DIRECTORY = Path(self.REPORT_DATA_DIRECTORY).joinpath("remote")

        db_file_path = str(Path(self.APP_DATA_DIRECTORY) / f"ttnn_{self.DB_VERSION}.db")
        self.SQLALCHEMY_DATABASE_URI = f"sqlite:///{db_file_path}"

        self.GUNICORN_BIND = gunicorn_bind_address(self.HOST, self.PORT)
        self.SESSION_COOKIE_SECURE = self.SERVER_MODE
        self.MAX_CONTENT_LENGTH = get_effective_max_content_length(
            self.SERVER_MODE,
            self.MAX_CONTENT_LENGTH,
            is_configured="MAX_CONTENT_LENGTH" in os.environ,
        )

    def _keep_local_mode_on_loopback(self) -> None:
        """Local mode listens on this machine only, whatever ``HOST`` asks for.

        Local mode has no authentication and takes filesystem paths from the caller
        (``PUT /api/instance`` opens whatever report path it is given), so on a reachable
        interface anyone on the network can read files as this user (ITSEC-595). Serving
        the network is what ``SERVER_MODE`` is for. Rebinding rather than refusing to
        start keeps every existing deployment booting: refusing is the #2004 restart loop,
        and implying ``SERVER_MODE`` would trip its ``SECRET_KEY`` requirement and set
        Secure session cookies that plain HTTP never sends back. Applied before
        :meth:`recompute_derived_settings` so ``GUNICORN_BIND`` follows the rebind.
        """
        if self.SERVER_MODE or is_loopback_host(self.HOST):
            return

        logger.warning(
            "Binding %s instead of %s: local mode serves this machine's files without "
            "authentication, so it never listens beyond this machine. Pass --server "
            "(and set SECRET_KEY) to serve the network.",
            LOCAL_MODE_HOST,
            self.HOST,
        )
        self.HOST = LOCAL_MODE_HOST

    def _refuse_debug_under_server_mode(self) -> None:
        """Hosted mode wins over debug mode, because ``DEBUG`` is not just verbosity.

        A truthy ``Flask.debug`` suppresses the catch-all error handler, so an unhandled
        exception answers an untrusted caller with a traceback, and without websockets
        it mounts Werkzeug's interactive console. Neither survives a multi-user
        deployment, so the two settings can't both be honoured and the restrictive one
        has to win. Applied after the loop so it covers the class body and the override
        alike.
        """
        if not (self.SERVER_MODE and self.DEBUG):
            return

        logger.warning(
            "Ignoring FLASK_DEBUG under SERVER_MODE: debug mode would return tracebacks "
            "to untrusted callers. Keeping debug mode off."
        )
        self.DEBUG = False

    def to_dict(self):
        """Return all config values as a dictionary, including inherited attributes."""
        return {
            key: getattr(self, key)
            for key in dir(self)
            if not key.startswith("_") and not callable(getattr(self, key))
        }


class DevelopmentConfig(DefaultConfig):
    pass


class TestingConfig(DefaultConfig):
    DEBUG = _parse_env_bool("DEBUG", True)
    TESTING = True


class ProductionConfig(DefaultConfig):
    DEBUG = False
    TESTING = False


class _ConfigFactory:
    """Callable singleton that exposes the selected configuration value.

    ``Config`` is an instance rather than a configuration class so its return
    type can be the environment-specific subclass while remaining compatible
    with mypy's inference.
    """

    def __init__(self) -> None:
        self._instance: Optional[DefaultConfig] = None

    def __call__(self) -> DefaultConfig:
        if self._instance is None:
            self._instance = self._determine_config()
            self._instance.override_with_env_variables()
        return self._instance

    @staticmethod
    def _determine_config() -> DefaultConfig:
        flask_env = os.getenv("FLASK_ENV", "development").lower()

        if flask_env == "production":
            return ProductionConfig()
        elif flask_env == "testing":
            return TestingConfig()
        else:
            return DevelopmentConfig()


Config = _ConfigFactory()
