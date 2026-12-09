# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Aggregate usage counters from the local event log, exported over OTLP."""

import json
import logging
import os
import re
import subprocess
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Any, DefaultDict, Dict, Iterable, Optional, Tuple
from urllib.parse import urlsplit

from ttnn_visualizer.event_logging import (
    get_event_log_path,
    is_recording_enabled,
    parse_known_event_fields,
    parse_logfmt_line,
)
from ttnn_visualizer.usage_collection import (
    MACHINE_ID_LABEL,
    METRIC_PREFIX,
    UsageCollectionConfig,
    load_usage_collection_config,
    usage_file_lock,
)
from ttnn_visualizer.utils import is_loopback_host

logger = logging.getLogger(__name__)

OTLP_CONTENT_TYPE = "application/json"
SERVICE_NAME = "ttnn-visualizer"
SCOPE_NAME = "ttnn_visualizer.usage_metrics"
EXPORT_INTERVAL_SECONDS = 60.0
EXPORT_TIMEOUT_SECONDS = 10.0
CONNECT_TIMEOUT_SECONDS = 3.0
# Short, because the launcher waits on these before it exits.
STOP_JOIN_TIMEOUT_SECONDS = 2.0
FINAL_PUSH_TIMEOUT_SECONDS = 3.0
# Serialises pushes from every process sharing a home directory: the launcher and one
# MCP server per agent session all push the same cumulative series, and one stamped
# later with a value read earlier reads as a counter reset.
EXPORT_LOCK_NAME = ".export.lock"
# Beyond curl's own ``max-time``, so curl reports the timeout itself.
CURL_SUBPROCESS_MARGIN_SECONDS = 5.0
# Below this a waiting push sends nothing. curl works in whole milliseconds and reads a
# smaller ``max-time`` as none at all, and no request completes in less anyway.
MIN_REQUEST_SECONDS = 0.1
CURL_COMMAND = "curl"
# ``AGGREGATION_TEMPORALITY_CUMULATIVE`` in the OTLP metrics protocol.
_CUMULATIVE_TEMPORALITY = 2
_READ_CHUNK_BYTES = 64 * 1024
MAX_EVENT_LOG_LINE_BYTES = 4 * 1024
MetricLabels = Tuple[Tuple[str, str], ...]
# Keyed by event name rather than metric name, so the name is built in one place.
MetricKey = Tuple[str, MetricLabels]


@dataclass
class _MetricsState:
    path: Optional[Path] = None
    machine_id: Optional[str] = None
    device: Optional[int] = None
    inode: Optional[int] = None
    offset: int = 0
    pending: bytes = b""
    discarding_overlong_line: bool = False
    count_by_series: DefaultDict[MetricKey, int] = field(
        default_factory=lambda: defaultdict(int)
    )
    parse_errors: int = 0


_metrics_state = _MetricsState()
_metrics_lock = threading.Lock()


def _metric_name(suffix: str) -> str:
    return f"{METRIC_PREFIX}{suffix}"


def _aggregate_lines(
    lines: Iterable[str],
    machine_id: str,
) -> Tuple[Dict[MetricKey, int], int]:
    count_by_series: DefaultDict[MetricKey, int] = defaultdict(int)
    parse_errors = 0
    for line in lines:
        fields = parse_logfmt_line(line)
        parsed = parse_known_event_fields(fields) if fields is not None else None
        if parsed is None:
            parse_errors += 1
            continue
        event, labels, count = parsed
        labels[MACHINE_ID_LABEL] = machine_id
        count_by_series[(event.value, tuple(sorted(labels.items())))] += count
    return dict(count_by_series), parse_errors


def _reset_metrics_state(path: Path, machine_id: str) -> _MetricsState:
    global _metrics_state
    _metrics_state = _MetricsState(path=path, machine_id=machine_id)
    return _metrics_state


def _update_metrics(
    path: Path, machine_id: str
) -> Tuple[Dict[MetricKey, int], int, int, int]:
    """Increment the cached aggregate from bytes appended since the previous push."""
    # The first call reads the whole log while holding this lock; every later call
    # reads only what was appended. That cold read is bounded by the log's size cap
    # (`MAX_LOG_BYTES`) and took about 0.3 s at the cap against 0.1 ms warm. It runs on
    # the exporter's own thread, in the launcher or an MCP server, so it never pauses a
    # request. Pushes call this under the cross-process export lock, so other
    # processes' periodic pushes skip while a cold read runs.
    with _metrics_lock:
        state = _metrics_state
        if state.path != path or state.machine_id != machine_id:
            state = _reset_metrics_state(path, machine_id)

        try:
            with path.open("rb") as log_file:
                stat_result = os.fstat(log_file.fileno())
                replaced = state.device is not None and (state.device, state.inode) != (
                    stat_result.st_dev,
                    stat_result.st_ino,
                )
                if replaced or stat_result.st_size < state.offset:
                    state = _reset_metrics_state(path, machine_id)

                state.device = stat_result.st_dev
                state.inode = stat_result.st_ino
                log_file.seek(state.offset)

                pending = state.pending
                discarding_overlong_line = state.discarding_overlong_line
                added_count_by_series: DefaultDict[MetricKey, int] = defaultdict(int)
                parse_errors = 0
                while appended := log_file.read(_READ_CHUNK_BYTES):
                    lines = []
                    segments = appended.split(b"\n")
                    for index, segment in enumerate(segments):
                        terminated = index < len(segments) - 1
                        if discarding_overlong_line:
                            if terminated:
                                discarding_overlong_line = False
                            continue
                        if len(pending) + len(segment) > MAX_EVENT_LOG_LINE_BYTES:
                            pending = b""
                            parse_errors += 1
                            discarding_overlong_line = not terminated
                            continue
                        pending += segment
                        if terminated:
                            if pending:
                                lines.append(pending.decode("utf-8", errors="replace"))
                            pending = b""
                    chunk_count_by_series, chunk_errors = _aggregate_lines(
                        lines, machine_id
                    )
                    for key, value in chunk_count_by_series.items():
                        added_count_by_series[key] += value
                    parse_errors += chunk_errors
                new_offset = log_file.tell()
        except FileNotFoundError:
            state = _reset_metrics_state(path, machine_id)
            return {}, 0, 0, 0
        except OSError as error:
            logger.warning("Unable to read usage event log for metrics: %s", error)
            return dict(state.count_by_series), state.parse_errors, 1, 1

        for key, value in added_count_by_series.items():
            state.count_by_series[key] += value
        state.parse_errors += parse_errors
        state.pending = pending
        state.discarding_overlong_line = discarding_overlong_line
        state.offset = new_offset

        return dict(state.count_by_series), state.parse_errors, 1, 0


@dataclass(frozen=True)
class UsageMetricsSnapshot:
    count_by_series: Dict[MetricKey, int]
    parse_errors: int
    files_found: int
    scan_errors: int


def collect_usage_metrics(
    config: Optional[UsageCollectionConfig] = None,
    *,
    log_path: Optional[Path] = None,
) -> Optional[UsageMetricsSnapshot]:
    """Current cumulative counters, or ``None`` when collection is disabled."""
    resolved_config = config or load_usage_collection_config()
    if not resolved_config.enabled or resolved_config.machine_id is None:
        return None

    path = log_path or get_event_log_path()
    return UsageMetricsSnapshot(*_update_metrics(path, resolved_config.machine_id))


def _attributes(labels: MetricLabels) -> list[Dict[str, Any]]:
    return [{"key": name, "value": {"stringValue": value}} for name, value in labels]


def _data_point(labels: MetricLabels, value: int, time_ns: int) -> Dict[str, Any]:
    # 64-bit integers are strings in OTLP JSON, as in every proto3 JSON mapping.
    #
    # No ``startTimeUnixNano``: the totals run from the start of a log that outlives
    # any launch, and that start is not recorded. A launch time would tell receivers
    # the counter reset at every launch, so they would count the history again.
    # Without one they take the start as unknown and treat each value as following
    # the last they saw.
    return {
        "attributes": _attributes(labels),
        "timeUnixNano": str(time_ns),
        "asInt": str(value),
    }


def _counter(
    name: str, description: str, data_points: list[Dict[str, Any]]
) -> Dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "sum": {
            "aggregationTemporality": _CUMULATIVE_TEMPORALITY,
            "isMonotonic": True,
            "dataPoints": data_points,
        },
    }


def _gauge(name: str, description: str, data_point: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "gauge": {"dataPoints": [data_point]},
    }


def build_otlp_payload(
    snapshot: UsageMetricsSnapshot,
    machine_id: str,
    *,
    time_ns: int,
) -> Dict[str, Any]:
    """An OTLP/HTTP JSON ``ExportMetricsServiceRequest`` for the snapshot.

    Counter names keep their ``_total`` suffix: Prometheus' OTLP translation removes
    and re-appends it, so the stored name is the same whether or not it adds suffixes.

    After a failed read only the gauges are sent. The counters would be this process's
    cached totals, which can trail what another process has already pushed from the
    same log, and a lower value reads as a counter reset that ``increase()`` counts
    again. They are cumulative, so the next good read carries everything.
    """
    metrics: list[Dict[str, Any]] = []
    send_counters = not snapshot.scan_errors
    for event_name, series in groupby(
        sorted(snapshot.count_by_series.items() if send_counters else ()),
        key=lambda item: item[0][0],
    ):
        metrics.append(
            _counter(
                _metric_name(f"{event_name}_total"),
                f"Cumulative {event_name} events in the local usage log.",
                [
                    _data_point(labels, value, time_ns)
                    for (_event_name, labels), value in series
                ],
            )
        )

    identity: MetricLabels = ((MACHINE_ID_LABEL, machine_id),)
    metrics.append(
        _gauge(
            _metric_name("usage_collector_files_found"),
            "Whether the local usage event log exists.",
            _data_point(identity, snapshot.files_found, time_ns),
        )
    )
    if send_counters:
        metrics.append(
            _counter(
                _metric_name("usage_collector_parse_errors_total"),
                "Cumulative malformed or unsupported lines in the local usage event log.",
                [_data_point(identity, snapshot.parse_errors, time_ns)],
            )
        )
    metrics.append(
        _gauge(
            _metric_name("usage_collector_scan_errors"),
            "Whether reading the local usage event log failed.",
            _data_point(identity, snapshot.scan_errors, time_ns),
        )
    )
    return {
        "resourceMetrics": [
            {
                "resource": {
                    "attributes": _attributes((("service.name", SERVICE_NAME),))
                },
                "scopeMetrics": [{"scope": {"name": SCOPE_NAME}, "metrics": metrics}],
            }
        ]
    }


def _quote_curl_config(value: str) -> str:
    # curl's config is line-based, so a line break would end the option and start
    # another. The config validators already refuse these; this is the backstop.
    if any(character in value for character in "\r\n"):
        raise ValueError("curl config values must not contain line breaks")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _post_with_curl(
    endpoint: str, body: str, auth_token: Optional[str], timeout_seconds: float
) -> None:
    """POST through the system ``curl``, which trusts the OS certificate store.

    Every option, including the token and the body, goes in a config read from stdin,
    so neither appears in the process list. ``-q`` must come first: it stops curl
    reading ``~/.curlrc``, where ``location-trusted`` or ``insecure`` would undo the
    options below. Redirects are refused, so the token is never resent to another
    host, and anything but a 2xx is an error.
    """
    options = {
        "url": endpoint,
        "request": "POST",
        "header": f"Content-Type: {OTLP_CONTENT_TYPE}",
        "data-binary": body,
        "output": os.devnull,
        "write-out": "%{http_code}",
        # Fixed decimals: ``str`` can give ``5e-05``, and curl reads below a
        # millisecond as no limit.
        "connect-timeout": f"{min(CONNECT_TIMEOUT_SECONDS, timeout_seconds):.3f}",
        "max-time": f"{timeout_seconds:.3f}",
        "max-redirs": "0",
        "proto": "=http,https",
    }
    # curl applies ``http_proxy`` and ``ALL_PROXY`` to loopback hosts too, and the
    # only plain-HTTP endpoints allowed are loopback ones, so without this the token
    # would cross the proxy in clear. Remote endpoints still use a configured proxy.
    if is_loopback_host(urlsplit(endpoint).hostname):
        options["noproxy"] = "*"
    lines = [f"{name} = {_quote_curl_config(value)}" for name, value in options.items()]
    if auth_token:
        lines.append(
            f"header = {_quote_curl_config(f'Authorization: Bearer {auth_token}')}"
        )
    # ``globoff`` so ``{}`` and ``[]`` in the endpoint are sent literally rather than
    # expanded into several authenticated requests.
    lines.extend(["globoff", "silent", "show-error"])

    try:
        result = subprocess.run(
            [CURL_COMMAND, "-q", "--config", "-"],
            input="\n".join(lines) + "\n",
            capture_output=True,
            text=True,
            timeout=timeout_seconds + CURL_SUBPROCESS_MARGIN_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise TimeoutError("curl did not finish") from error
    if result.returncode != 0:
        # Only the first line: under ``show-error`` that is curl's one-line reason, and
        # nothing later can carry request headers into the log.
        reason = next(iter(result.stderr.strip().splitlines()), "")
        raise OSError(f"curl exited with {result.returncode}: {reason}")
    # Exact, so codes from more than one transfer run together cannot pass as a 2xx.
    status = result.stdout.strip()
    if not re.fullmatch(r"2\d\d", status):
        hint = (
            "; the endpoint must accept OTLP/HTTP JSON metrics"
            if status.startswith("4")
            else ""
        )
        raise OSError(f"endpoint answered HTTP {status}{hint}")


def _exportable_config() -> Optional[Tuple[UsageCollectionConfig, str, str]]:
    """The config with its endpoint and identity when a push may send, else ``None``."""
    if not is_recording_enabled():
        return None
    config = load_usage_collection_config()
    # ``can_export`` decides; the locals only narrow the types for mypy.
    endpoint, machine_id = config.remote_write_endpoint, config.machine_id
    if not config.can_export or endpoint is None or machine_id is None:
        return None
    return config, endpoint, machine_id


def push_usage_metrics(
    *,
    log_path: Optional[Path] = None,
    timeout_seconds: float = EXPORT_TIMEOUT_SECONDS,
    wait_for_lock: bool = False,
) -> bool:
    """Send the current counters to the configured endpoint.

    Returns whether anything was sent. Rereads the opt-outs and the config on every
    call, so switching either off stops the next push without a restart. Raises
    ``OSError`` when the request fails, including on a non-2xx response or when
    ``curl`` is not installed.

    Reading the log, stamping the payload and posting it happen under one lock shared
    by every process, so samples reach the receiver in the order they were read. By
    default a push that finds the lock held sends nothing: every process reads the same
    log, so the holder or the next push carries these counts, and waiters would only
    queue behind a slow endpoint. ``wait_for_lock`` waits instead, within
    ``timeout_seconds``, which then bounds the whole push rather than curl alone: one
    deadline covers the wait, the log read and the request.
    """
    # Checked before the lock too, so an opted-out process never creates it.
    if _exportable_config() is None:
        return False

    deadline = time.monotonic() + timeout_seconds
    with usage_file_lock(
        EXPORT_LOCK_NAME, timeout_seconds=timeout_seconds if wait_for_lock else 0
    ) as locked:
        if not locked:
            return False
        # Again after waiting: an opt-out or a disabled config that arrived while this
        # push waited for another process's must still stop it.
        exportable = _exportable_config()
        if exportable is None:
            return False
        config, endpoint, machine_id = exportable
        snapshot = collect_usage_metrics(config, log_path=log_path)
        if snapshot is None:
            return False

        payload = build_otlp_payload(
            snapshot,
            machine_id,
            time_ns=time.time_ns(),
        )
        if wait_for_lock:
            timeout_seconds = deadline - time.monotonic()
            if timeout_seconds < MIN_REQUEST_SECONDS:
                return False
        _post_with_curl(
            endpoint,
            json.dumps(payload),
            config.remote_write_auth_token,
            timeout_seconds,
        )
    return True


class UsageMetricsExporter:
    """Pushes the counters once at start, then every interval, then once on stop.

    Runs in the launcher process rather than in gunicorn, so one exporter serves
    however many workers there are, and in each MCP server process. The launcher stops
    it when gunicorn returns, so under ``--daemon``, where gunicorn detaches at once,
    both pushes happen at launch and a daemon session's usage is only sent by the next
    launch. Exporters in several processes take turns through ``EXPORT_LOCK_NAME``.
    """

    def __init__(self, interval_seconds: float = EXPORT_INTERVAL_SECONDS) -> None:
        self._interval_seconds = interval_seconds
        self._stopping = threading.Event()
        self._failing = False
        self._thread = threading.Thread(
            target=self._run, name="usage-metrics-exporter", daemon=True
        )

    def start(self) -> "UsageMetricsExporter":
        self._thread.start()
        return self

    def stop(self) -> None:
        """Make the final push, bounded so a slow endpoint cannot hold up exit."""
        self._stopping.set()
        self._thread.join(timeout=STOP_JOIN_TIMEOUT_SECONDS)
        # A push still in flight carries the counters already, and a second alongside
        # it would only race it, so the final push is skipped rather than overlapped.
        if self._thread.is_alive():
            return
        # Final push, so a session shorter than one interval is still counted. It waits
        # for another process's push, since none may follow it, but within the same
        # budget as the request, so the lock does not lengthen exit.
        self._push(timeout_seconds=FINAL_PUSH_TIMEOUT_SECONDS, wait_for_lock=True)

    def _run(self) -> None:
        self._push()
        while not self._stopping.wait(self._interval_seconds):
            self._push()

    def _push(
        self,
        timeout_seconds: float = EXPORT_TIMEOUT_SECONDS,
        wait_for_lock: bool = False,
    ) -> None:
        try:
            sent = push_usage_metrics(
                timeout_seconds=timeout_seconds, wait_for_lock=wait_for_lock
            )
        except (OSError, ValueError) as error:
            # Logged once per run of failures rather than every interval.
            if not self._failing:
                logger.warning("Unable to export usage metrics: %s", error)
            self._failing = True
        else:
            # Only a push that sent ends the run. One skipped because another process
            # held the lock says nothing about the endpoint, and resetting on it would
            # log the same outage again after every skip.
            if sent:
                self._failing = False


def start_usage_exporter(
    collection_config: Optional[UsageCollectionConfig],
) -> Optional[UsageMetricsExporter]:
    """Start pushing when a prepared config has an endpoint and an identity.

    Shared by the launcher and the MCP server so both start on the same ``can_export``
    test their banner reports. Each caller still decides on its own whether a launch may
    export at all (hosted, or under a recording opt-out) and passes ``None`` when not.
    """
    if collection_config is None or not collection_config.can_export:
        return None
    return UsageMetricsExporter().start()
