# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import dataclasses
import functools
import json
import logging
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib
import urllib.request
from enum import Enum
from http import HTTPStatus
from pathlib import Path
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
    Tuple,
    TypeGuard,
)

import orjson
import yaml
import zstd
from flask import Blueprint, Response, abort, current_app, jsonify, request, session
from pydantic import ValidationError
from ttnn_visualizer import descriptor_yaml, hardware_counters, pipeline_stalls
from ttnn_visualizer.agent.bounds import GraphTooLargeError
from ttnn_visualizer.agent.failures import (
    L1_PEAK_TOP_OPERATION_COUNT,
    L1PeakAnswer,
    NoDevicesError,
    UnreadableCapturedGraphError,
    cached_l1_peak_answer,
    l1_peak_response,
    report_allocation_failures,
    report_circular_buffer_allocations,
    report_dram_fallbacks,
    report_l1_peak,
)
from ttnn_visualizer.agent.l1_peak import ReplayDeadlineError, ReplayTooCostlyError
from ttnn_visualizer.agent.operations import RankScope, rank_scope, scoped
from ttnn_visualizer.csv_queries import (
    REPORT_ROW_ID_OFFSET,
    DeviceLogProfilerQueries,
    NPEQueries,
    OpsPerformanceQueries,
    OpsPerformanceReportQueries,
)
from ttnn_visualizer.csv_rows import open_perf_csv
from ttnn_visualizer.decorators import (
    hosted_instance_owner_required,
    local_only,
    refuse_in_direct_report_mode,
    remote_exception_handler,
    with_instance,
)
from ttnn_visualizer.descriptor_yaml import load_descriptor, load_descriptor_documents
from ttnn_visualizer.enums import (
    ConnectionTestStates,
    HostKeyIssue,
    RemoteConnectionFailureReason,
    StackedGroupBy,
    StackSourceOrigin,
)
from ttnn_visualizer.event_logging import (
    MAX_EVENT_LOG_BATCH_EVENTS,
    EventLogEvent,
    EventLogEventRejected,
    admit_event_log_batch,
    ensure_event_log_id,
    is_recording_enabled,
    record_events,
    validate_client_event,
)
from ttnn_visualizer.exceptions import (
    DataFormatError,
    DescriptorTooLarge,
    InstanceUpdateFailed,
    InvalidProfilerPath,
    InvalidReportPath,
    InvalidRequestPayload,
    InvalidSignpostRange,
    NPEManifestTooLarge,
    PerformanceReportBuildFailed,
    PerformanceReportFilesNotFoundException,
    PerformanceReportNotLoadedException,
    RemoteConnectionException,
    RemoteFileReadException,
    ReportDatabaseRefused,
    ReportQueryDeadlineExceeded,
    UploadHoldsUnfinishedWrite,
    UploadStorageFull,
    error_response,
    response_bad_request,
    response_forbidden,
    response_internal_server_error,
    response_not_found,
    response_unprocessable_entity,
)
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.file_uploads import (
    discard_uploaded_files,
    extract_uploaded_name,
    resolve_parent_folder_name,
    save_uploaded_files,
    validate_files,
)
from ttnn_visualizer.hosted_retention import (
    UploadFolder,
    removable_upload,
    remove_hosted_upload,
    sweep_aged_uploads,
    sweep_is_due,
    sweep_lock_path,
)
from ttnn_visualizer.hosted_uploads import (
    hosted_upload_space_required,
    release_upload_reservation,
    upload_storage_full_response,
)
from ttnn_visualizer.instances import (
    any_instance_reads,
    create_instance_from_local_paths,
    get_instances,
    update_instance,
)
from ttnn_visualizer.known_hosts import (
    append_host_keys,
    rekey_host_line,
    resolve_ssh_target,
    scan_host_keys,
    search_known_hosts,
)
from ttnn_visualizer.local_remote_reports import (
    list_local_synced_performance_folders,
    list_local_synced_profiler_folders,
    local_synced_report_path,
)
from ttnn_visualizer.mlir import (
    dumps_graph_bundle,
    relabel_graph_ids,
    test_mlir_server_connection,
    upload_and_convert_mlir,
)
from ttnn_visualizer.models import (
    BufferType,
    ErrorRecord,
    HostKeyOfferResponse,
    HostKeyTarget,
    HostKeyTrustRequest,
    Instance,
    MlirServerConnection,
    Operation,
    RemoteConnection,
    RemoteReportFolder,
    ReportLocation,
    StatusMessage,
    connection_status,
    connection_status_from_exception,
    folder_segment_from_remote_path,
    sanitise_path_segment,
    sanitise_remote_host_segment,
)
from ttnn_visualizer.npe_index import (
    NotATrace,
    TraceChanged,
    TraceRefused,
    TraceSizeUnknown,
    TraceTooLarge,
    cached_index_directory,
    check_trace_size,
    get_cached_index_path,
    held_index,
    looks_like_trace,
    read_summary,
    read_trace_json,
    read_window,
)
from ttnn_visualizer.operation_summaries import (
    MAX_GRAPH_LENGTH,
    GraphSummary,
    call_site,
    summarise_graph,
)
from ttnn_visualizer.perf_report_cache import (
    ReportFrame,
    performance_report_cache_directory,
    performance_report_cache_max_bytes,
)
from ttnn_visualizer.perf_report_response import (
    not_acceptable,
    not_modified,
    report_response,
)
from ttnn_visualizer.queries import DatabaseQueries, GraphExtent
from ttnn_visualizer.read_only_sqlite import (
    read_only_connection,
    refuse_a_damaged_database,
    remove_stale_side_files,
)
from ttnn_visualizer.report_fingerprint import (
    performance_run_fingerprint,
    profiler_run_fingerprint,
)
from ttnn_visualizer.report_removal import (
    remove_memory_report,
    remove_npe_upload,
    remove_performance_report,
)
from ttnn_visualizer.report_source_file import (
    list_report_source_files,
    read_report_source_file,
    report_references_source_path,
    report_source_file_available,
)
from ttnn_visualizer.serializers import (
    TraceSummary,
    UnreadableOperationGraphError,
    select_error_for_operation,
    serialize_buffer,
    serialize_buffer_chunks,
    serialize_devices,
    serialize_error_records,
    serialize_operation,
    serialize_operation_buffers,
    serialize_operation_records,
    serialize_operation_summaries,
    serialize_operations,
    serialize_operations_buffers,
    serialize_tensors,
)
from ttnn_visualizer.sftp_operations import (
    MULTIHOST_REPORT_LAYOUT_HINT,
    RemoteReportPathOutcome,
    RemoteSearchRootState,
    check_remote_path_for_reports,
    get_active_sync_method,
    get_remote_performance_folders,
    get_remote_profiler_folders,
    read_remote_report_last_modified,
    sync_remote_performance_folders,
    sync_remote_profiler_folders,
)
from ttnn_visualizer.ssh_client import SSHClient
from ttnn_visualizer.ssh_config import load_ssh_config_hosts
from ttnn_visualizer.stack_trace_source import (
    check_stack_source_local_with_origin,
    check_stack_source_remote_with_origin,
    read_stack_source_local,
    read_stack_source_remote,
    stack_source_response,
)
from ttnn_visualizer.utils import (
    INSTANCES_SESSION_KEY,
    NPE_UPLOAD_EXTENSIONS,
    NPE_UPLOADS_SESSION_KEY,
    PERFORMANCE_OPS_PERF_PREFIX,
    PERFORMANCE_REPORT_REQUIRED_FILES,
    PERFORMANCE_UPLOADS_SESSION_KEY,
    PROFILER_UPLOADS_SESSION_KEY,
    SESSION_REPORT_LIST_KEYS,
    append_capped,
    create_path_resolver,
    get_mlir_path,
    get_performance_path,
    get_profiler_path,
    is_flag_enabled,
    is_valid_performance_report_dir,
    is_valid_profiler_report_dir,
    pick_cluster_descriptor_path,
    pick_mesh_descriptor_path,
    pick_profiler_config_paths,
    read_last_synced_file,
    read_profiler_config_api_payload,
    read_profiler_report_name,
    str_to_bool,
    stringify_chip_unique_ids,
    timer,
)


def test_ssh_connection(connection) -> bool:
    """Test SSH connection by running a simple command."""
    ssh_client = SSHClient(connection)
    return ssh_client.test_connection()


logger = logging.getLogger(__name__)

api = Blueprint("api", __name__)

# Whatever ends a hosted upload's request, the room `hosted_upload_space_required`
# reserved for it goes back. An upload whose room runs out as its body arrives gets the
# same refusal as one refused before.
api.teardown_request(release_upload_reservation)
api.register_error_handler(UploadStorageFull, upload_storage_full_response)


# What `read_only_connection` refuses, whichever route's read met it. On the blueprint:
# every route that reads a report's database is one of its routes. 409, as for
# `ReportDatabaseNeedsRecovery`: the frontend reads a 422 from the report metadata
# route as a legacy report that still opens.
@api.errorhandler(ReportDatabaseRefused)
def report_database_refused_response(error: ReportDatabaseRefused):
    return error_response(HTTPStatus.CONFLICT, str(error))


# 503: the same read may fit on a quieter machine, and nothing about the request was
# wrong. The worker is free again, which is the point of the deadline.
@api.errorhandler(ReportQueryDeadlineExceeded)
def report_query_deadline_response(error: ReportQueryDeadlineExceeded):
    logger.warning("Stopped a memory report read at its deadline")
    return error_response(HTTPStatus.SERVICE_UNAVAILABLE, str(error))


# Every response is already `nosniff` (`_harden_responses`, `app.py`). Stated again on
# the responses that send a report's raw bytes or strings as JSON, so the guarantee
# is visible at the route to a reader, or a scanner, that sees only this module.
_NOSNIFF_HEADERS = {"X-Content-Type-Options": "nosniff"}


# What one permitted page may write into a privacy-reviewed artefact in a single request.
# Not inherited: hosted `MAX_CONTENT_LENGTH` defaults to a report-sized cap, while local
# installs may leave it unlimited, so event logging sets a much tighter per-request limit. It
# has to stay consistent with `MAX_EVENT_LOG_BATCH_EVENTS`, which lives in `event_logging.py`
# beside the write-atomicity guarantee it bounds — a full batch of the largest permitted event
# must still fit inside this.
MAX_EVENT_LOG_REQUEST_BYTES = 16 * 1024

# A report name and two paths. Not inherited either, for the reason above.
MAX_NOTIFY_REQUEST_BYTES = 16 * 1024

# Module-private, unlike the cap above: that is part of the contract the tests pin, this
# is just the envelope's field name. The shape of an event *inside* the envelope belongs
# to `event_logging.py`, which validates it.
_EVENT_LOG_EVENTS_FIELD = "events"


# Hosted installs pre-install the bundled demo reports from `demo-reports/` beside session
# uploads, and every hosted session sees them. Only these exact folders qualify, so no
# other folder name can be listed to every session. Keep them in step with the archives;
# `test_demo_report_archives.py` checks that they match.
DEMO_PROFILER_DIRECTORY_NAMES = frozenset(
    {
        "BH_DEMO_bge_m3_oct19_1625",
        "BH_DEMO_sentence_bert_oct19_1634",
        "BH_DEMO_vgg_unet_oct19_1646",
        "WH_DEMO_n300-llama",
        "WH_DEMO_segformer_decoder_3119846618735255520",
        "WH_DEMO_segformer_encoder_11911356357027855134",
    }
)
DEMO_PERFORMANCE_DIRECTORY_NAMES = frozenset(
    {
        "BH_DEMO_SENTENCE_BERT",
        "BH_DEMO_VGG_UNET",
        "BH_DEMO_bge_m3",
        "WH_DEMO_N300-LLAMA",
        "WH_DEMO_SEG_DECODER_2025_02_16_18_07_01",
        "WH_DEMO_SEG_ENCODER_2025_02_16_18_11_10",
    }
)


def _list_demo_directory_names(path: Path, demo_names: frozenset[str]) -> List[str]:
    """Names of the bundled demo report folders present directly under ``path``.

    Matches directory entries exactly rather than probing ``path / name``, which a
    case-insensitive filesystem would resolve for a differently cased folder. A missing
    ``path`` has no demos; hosted installs create the report directory lazily.
    """
    if not path.is_dir():
        return []
    return [
        entry.name
        for entry in path.iterdir()
        if entry.name in demo_names and entry.is_dir()
    ]


def _stack_source_request_params():
    """
    Parse ``?filePath=`` and optional ``?sourceFileId=`` for stack-trace GET requests.

    Returns ``(file_path, source_file_id, None)`` or ``(None, None, error_response)``.
    """
    file_path = request.args.get("filePath")
    if file_path is not None and not isinstance(file_path, str):
        return None, None, response_bad_request("Invalid filePath")

    source_file_id: Optional[int] = None
    raw_source_file_id = request.args.get("sourceFileId")
    if raw_source_file_id is not None and raw_source_file_id != "":
        try:
            source_file_id = int(raw_source_file_id)
        except (TypeError, ValueError):
            return (
                None,
                None,
                response_bad_request(
                    "Invalid query parameter 'sourceFileId': expected an integer."
                ),
            )

    if source_file_id is None and (not file_path or not file_path.strip()):
        return (
            None,
            None,
            response_bad_request(
                "Missing or invalid query: provide filePath and/or sourceFileId."
            ),
        )

    return file_path, source_file_id, None


# A single zone matches 200k+ rows on a real capture (~76 MB of JSON), and none of
# the device-log routes are `@local_only`, so an unbounded response is reachable by
# anyone under SERVER_MODE. This caps the two query routes; `/device-log/raw` still
# reads the whole file into memory, so the exposure is reduced rather than closed.
# Imported by the route tests, so it stays public.
DEVICE_LOG_ROW_LIMIT = 100

_DEFAULT_RANK = 0
# `int()` is arbitrary-precision, so an unbounded parse lets a value too large for
# SQLite's int64 binding reach the driver, where it raises OverflowError as an
# unhandled 500. These routes aren't `@local_only`, so that is reachable by anyone
# under SERVER_MODE. A world size never approaches this, and rejecting negatives
# here also matches the 400 the file-backed routes already return for them.
_MAX_RANK = 2**31 - 1
_INVALID_RANK_MSG = (
    f"Invalid query parameter 'rank': expected an integer "
    f"between {_DEFAULT_RANK} and {_MAX_RANK}."
)


def _rank_query_param() -> int:
    """
    Parse ``?rank=`` for multi-host report DBs, defaulting to rank 0.

    An absent rank must mean rank 0, never "every rank". The report writer
    restarts ``operation_id`` and ``tensor_id`` at 1 for each rank and
    re-normalises ``device_id`` per rank, so an unfiltered read unions the
    ranks and collides on all three. File-backed routes (cluster/mesh
    descriptor, memory report config) already defaulted to 0; DB-backed routes
    passed None and returned the union. #1842
    """
    raw = request.args.get("rank")
    if raw is None or raw == "":
        return _DEFAULT_RANK

    try:
        rank: Optional[int] = int(raw)
    except (TypeError, ValueError):
        rank = None

    if rank is None or not _DEFAULT_RANK <= rank <= _MAX_RANK:
        abort(400, description=_INVALID_RANK_MSG)
        # Unreachable: Flask annotates `abort` as `NoReturn`, but
        # `follow_imports = "skip"` under `[tool.mypy]` stops mypy from reading
        # that annotation, so it still requires a terminating return here.
        return _DEFAULT_RANK

    return rank


_NONZERO_RANK_UNSUPPORTED_MSG = (
    "This report database does not store per-rank data. "
    "Omit the rank query parameter or use rank=0 only."
)


def _query_error_records(
    db: DatabaseQueries, filters: Optional[Dict[str, Any]], rank: int
) -> List[ErrorRecord]:
    # Reports written before the errors table existed have no errors to show
    if not db._check_table_exists("errors"):
        return []
    return list(db.query_error_records(db.merge_rank_filter("errors", filters, rank)))


def _reject_nonzero_rank_on_legacy_db(db: DatabaseQueries, rank: int):
    """
    Legacy reports only represent rank 0. If the client asks for a different rank
    but the schema has no ``rank`` column, return 422 instead of returning all rows
    (which would misleadingly appear as rank 0 in the API).
    """
    if rank == _DEFAULT_RANK:
        return None
    if db.report_has_rank_column():
        return None
    return response_unprocessable_entity(_NONZERO_RANK_UNSUPPORTED_MSG)


def _stack_source_availability_response(
    is_available: bool, source: Optional[StackSourceOrigin] = None
) -> Response:
    # Match stack_source_response: same filePath can resolve differently after
    # re-syncing remote reports, so don't let caches serve a stale answer.
    payload = {
        "available": is_available,
        "source": source.value if is_available and source is not None else None,
    }
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "no-store"

    return resp


@remote_exception_handler
def _check_remote_stack_source(
    remote_connection: RemoteConnection, file_path: str
) -> Optional[bool]:
    return check_stack_source_remote_with_origin(
        SSHClient(remote_connection), file_path
    )


@remote_exception_handler
def _read_remote_stack_source(
    remote_connection: RemoteConnection, file_path: str
) -> Tuple[str, str, bool]:
    return read_stack_source_remote(SSHClient(remote_connection), file_path)


STACK_SOURCE_NOT_IN_REPORT = "The loaded report does not reference this file path."


def _may_look_up_stack_source(db: DatabaseQueries, file_path: Optional[str]) -> bool:
    """Whether ``?filePath=`` may be looked up outside the report, on this machine or
    over the instance's SSH connection.

    Only a path the report itself names. The remote read runs ``cat`` on whatever
    absolute path it is given, as the user who owns the SSH keys, so a caller that
    reached this route could otherwise read any file on the remote host; the local read
    is held to the tt-metal checkouts, and to the same rule. Never under ``SERVER_MODE``,
    where neither lookup runs and the traces need not be searched.
    """
    if not file_path or current_app.config.get("SERVER_MODE"):
        return False
    return report_references_source_path(db, file_path)


def _remote_stack_source_path_availability(
    instance: Instance,
    file_path: Optional[str],
    source_file_id: Optional[int] = None,
):
    """Whether stack source is readable (report DB, then local or SSH tt-metal)."""
    with DatabaseQueries(instance) as db:
        if report_source_file_available(
            db, source_file_id=source_file_id, file_path=file_path
        ):
            return _stack_source_availability_response(
                True, source=StackSourceOrigin.DATABASE
            )
        may_look_up = _may_look_up_stack_source(db, file_path)

    remote_connection = instance.remote_connection

    # A path the report names nowhere is not probed, or the answer would say which
    # files exist on this machine or the remote host.
    if not file_path or not may_look_up:
        return _stack_source_availability_response(False)

    # `remapped` is None when the file is unavailable, False on a literal-path hit,
    # and True when resolved via a /tt-metal/ remap. The /test endpoint surfaces this
    # distinction so clients can warn only about approximate (remapped) matches.
    # SERVER_MODE gates the SSH branch as well as the local one; see the note in
    # _remote_stack_source_read for why a stored connection can't be trusted here.
    remapped: Optional[bool] = None
    is_server_mode = bool(current_app.config.get("SERVER_MODE"))
    if remote_connection and not is_server_mode:
        # Not "unavailable": clients cache that answer, and an unreached host gave none.
        try:
            remapped = _check_remote_stack_source(remote_connection, file_path)
        except RemoteConnectionException as e:
            return error_response(e.http_status, e.message)
    elif not remote_connection and not is_server_mode:
        remapped = check_stack_source_local_with_origin(file_path)

    if remapped is None:
        return _stack_source_availability_response(False)
    return _stack_source_availability_response(
        True,
        source=StackSourceOrigin.REMAPPED if remapped else StackSourceOrigin.PATH,
    )


def _remote_stack_source_read(
    instance: Instance,
    file_path: Optional[str],
    source_file_id: Optional[int] = None,
):
    """Return JSON stack source (content + resolved_path) from report DB, then local or SSH tt-metal."""
    with DatabaseQueries(instance) as db:
        report_result = read_report_source_file(
            db, source_file_id=source_file_id, file_path=file_path
        )
        if report_result is not None:
            content, resolved_path = report_result
            return stack_source_response(content, resolved_path)
        may_look_up = _may_look_up_stack_source(db, file_path)

    remote_connection = instance.remote_connection

    if not file_path:
        return response_not_found("Source file not found.")

    # Both branches are gated, not just the local one. The endpoints that store a
    # connection on an instance are @local_only, so a hosted instance should never carry
    # one — but nothing revalidates that at read time, and a database carried over from a
    # local install would otherwise make the hosted server open outbound SSH connections
    # on an unauthenticated request, with the file it read coming back in the response.
    if current_app.config.get("SERVER_MODE"):
        return response_forbidden(
            "Stack source reads are not available in server mode.",
        )

    if not may_look_up:
        return response_forbidden(STACK_SOURCE_NOT_IN_REPORT)

    if remote_connection:
        try:
            content, resolved, _remapped = _read_remote_stack_source(
                remote_connection, file_path
            )
            return stack_source_response(content, resolved)
        except RemoteConnectionException as e:
            return error_response(e.http_status, e.message)
        except RemoteFileReadException as e:
            return error_response(e.http_status, str(e), e.detail)

    try:
        content, resolved, _remapped = read_stack_source_local(file_path)
        return stack_source_response(content, resolved)
    except ValueError as e:
        return response_bad_request(str(e))
    except FileNotFoundError as e:
        return response_not_found(str(e) or "File not found.")
    except PermissionError as e:
        return response_forbidden(str(e))


@api.before_request
def _trim_session_report_lists():
    """Keep session cookie under size limits by capping report lists (FIFO), and
    delete the hosted uploads the cap drops that no instance still reads."""
    if not current_app.config.get("SERVER_MODE"):
        return
    max_reports = current_app.config["SESSION_MAX_UPLOADED_REPORTS"]
    for key in SESSION_REPORT_LIST_KEYS:
        lst = session.get(key, [])
        if len(lst) > max_reports:
            session[key] = lst[-max_reports:]
            uploads = _UPLOAD_KINDS_BY_SESSION_KEY.get(key)
            if uploads is not None:
                _remove_unreachable_hosted_uploads(uploads, lst[:-max_reports])


@api.before_request
def _sweep_aged_hosted_uploads():
    """Remove hosted uploads past their retention, before the request is handled: an
    upload is then admitted against the room the sweep has just given back."""
    # Due first: most requests are not, and need not gather the folders.
    if not current_app.config.get("SERVER_MODE") or not sweep_is_due():
        return
    config = current_app.config
    sweep_aged_uploads(
        [_upload_folder(uploads) for uploads in _UPLOAD_KINDS],
        _local_data_directory(),
        config["HOSTED_UPLOAD_RETENTION_HOURS"] * 3600,
        sweep_lock_path(config),
    )


@api.route("/system-capabilities", methods=["GET"])
def get_system_capabilities():
    """Return host/backend capabilities so the frontend can adapt (e.g. disable remote sync in hosted mode)."""
    capabilities = {
        "os": platform.system(),
        "processor": platform.machine(),
        "remote_sync_methods": {
            "sftp": shutil.which("sftp") is not None,
            "rsync": shutil.which("rsync") is not None,
        },
    }

    return Response(
        orjson.dumps(capabilities),
        mimetype="application/json",
    )


# The most captured graph one hosted request reads, in bytes of text: more than twice
# the 55.6 MB the largest real report holds. No one graph past the summaries'
# `MAX_GRAPH_LENGTH` is read either, its bytes being at least its characters. A request
# at the cap still takes several times the cap: the reads that hold every graph at once
# hold Python strings, at up to 4 bytes a character past U+FFFF, and parsing takes about
# 32 bytes a byte. Measured at 8 graphs of 16 MiB, a request peaked near 1 GiB, the L1
# replay and the circular buffers the most. Local installs keep the bounds they had.
MAX_HOSTED_CAPTURED_GRAPH_BYTES = 128 * 1024 * 1024
# The most captured graph rows one hosted request reads: about 6.6 times the 9,940 of
# the largest real capture measured (#2721). A read holds every row whatever its graph,
# at about 275 bytes a row in Python against 12 on disk for a row with no graph,
# measured over 2,000,000 such rows (#2725), so a report of empty graphs passes the
# byte bound and still costs memory in step with its rows. Local installs have no row
# bound.
MAX_HOSTED_CAPTURED_GRAPH_ROWS = 65_536
_UNMEASURABLE_GRAPHS = (
    "The memory report's captured graphs are too large for this server to measure. "
    "Open it in a local install of TT-NN Visualizer instead."
)


def _captured_graph_refusal(extent: GraphExtent) -> Optional[str]:
    """Why a hosted read of `extent` is refused; else None."""
    if extent.total > MAX_HOSTED_CAPTURED_GRAPH_BYTES:
        refused = (
            f"The memory report holds more than {MAX_HOSTED_CAPTURED_GRAPH_BYTES:,} "
            "bytes of captured graph"
        )
        to_open = "it"
    elif extent.rows > MAX_HOSTED_CAPTURED_GRAPH_ROWS:
        refused = (
            f"The memory report holds more than {MAX_HOSTED_CAPTURED_GRAPH_ROWS:,} "
            "captured graph rows"
        )
        to_open = "it"
    elif extent.largest > MAX_GRAPH_LENGTH:
        refused = (
            "One of the memory report's captured graphs holds more than "
            f"{MAX_GRAPH_LENGTH:,} bytes"
        )
        to_open = "the memory report"
    else:
        return None
    logger.warning(
        "Refused %s bytes of captured graph in %s rows, %s in the largest graph",
        f"{extent.total:,}",
        f"{extent.rows:,}",
        f"{extent.largest:,}",
    )
    return _too_large_to_open_here_message(refused, to_open)


def _hosted_graph_refusal_message(
    db: DatabaseQueries, filters: Dict[str, Any]
) -> Optional[str]:
    """Under `SERVER_MODE`, why a read of more captured graph, or more of its rows, than
    this server reads is refused, measured with the `filters` the read uses before it
    reads any; else None.
    """
    if not current_app.config["SERVER_MODE"]:
        return None
    return _captured_graph_refusal(db.query_captured_graph_extent(filters))


def _hosted_graph_refusal(
    db: DatabaseQueries, filters: Dict[str, Any]
) -> Optional[Tuple[Response, HTTPStatus]]:
    """`_hosted_graph_refusal_message`'s refusal, as the 413 that answers it."""
    message = _hosted_graph_refusal_message(db, filters)
    if message is None:
        return None
    return error_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, message)


def _uploaded_graph_refusal(
    profiler_path: Path, uploaded: Collection[Path]
) -> Optional[Tuple[Response, HTTPStatus]]:
    """The refusal of an uploaded memory report that a hosted read of its largest rank
    would refuse, the largest by each bound, as the rank with the most rows need not
    hold the most graph. Opened read-only and immutable, so nothing is written beside
    the upload, unless a WAL came with it: its rows are read then, as the reads will,
    and the index SQLite makes beside it is removed. A database that cannot be opened
    or read is left for the reads, as before; a graph too large to load for measuring,
    as SQLite before 3.43 must, is refused.

    Before any of that, the refusal of one whose pages are damaged, or which
    `read_only_connection` refuses: an upload is the one moment the whole file can be
    checked, and every hosted report arrives as one. On the measure's connection, so
    the check and the measure share one deadline: two would leave the worker no time
    to answer inside its own timeout."""
    with_wal = profiler_path.with_name(f"{profiler_path.name}-wal") in uploaded
    try:
        connection = read_only_connection(
            # The page check runs on another thread under gevent.
            profiler_path,
            immutable=not with_wal,
            check_same_thread=False,
        )
        with DatabaseQueries(connection=connection) as db:
            refuse_a_damaged_database(connection)
            extent = db.query_largest_rank_graph_extent()
    except MemoryError:
        logger.warning("Refused captured graphs too large to measure")
        return error_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, _UNMEASURABLE_GRAPHS)
    # A database every read would refuse, or stop at its deadline, is not kept.
    except (ReportDatabaseRefused, ReportQueryDeadlineExceeded) as error:
        return error_response(HTTPStatus.UNPROCESSABLE_ENTITY, str(error))
    except sqlite3.Error:
        return None
    finally:
        if with_wal:
            remove_stale_side_files(profiler_path, uploaded)
    message = _captured_graph_refusal(extent)
    if message is None:
        return None
    return error_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, message)


@api.route("/operations", methods=["GET"])
@with_instance
@timer
def operation_list(instance: Instance):
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        graph_filters = db.merge_rank_filter("captured_graph", None, rank)
        refused = _hosted_graph_refusal(db, graph_filters)
        if refused is not None:
            return refused
        operations = list(
            db.query_operations(db.merge_rank_filter("operations", None, rank))
        )
        operations.sort(key=lambda o: o.operation_id)
        operation_arguments = list(
            db.query_operation_arguments(
                db.merge_rank_filter("operation_arguments", None, rank)
            )
        )
        device_operations = list(db.query_device_operations(graph_filters))
        stack_traces = list(
            db.query_stack_traces(db.merge_rank_filter("stack_traces", None, rank))
        )
        outputs = list(
            db.query_output_tensors(db.merge_rank_filter("output_tensors", None, rank))
        )
        tensors = list(db.query_tensors(db.merge_rank_filter("tensors", None, rank)))
        inputs = list(
            db.query_input_tensors(db.merge_rank_filter("input_tensors", None, rank))
        )
        devices = list(db.query_devices(db.merge_rank_filter("devices", None, rank)))
        producers_consumers = list(db.query_producers_consumers(rank=rank))

        error_records = _query_error_records(db, None, rank)

        serialized_operations = serialize_operations(
            inputs,
            operation_arguments,
            operations,
            outputs,
            stack_traces,
            tensors,
            devices,
            producers_consumers,
            device_operations,
            error_records,
        )
        return Response(
            orjson.dumps(serialized_operations),
            mimetype="application/json",
        )


def _operation_row_keys(operations: List[Operation]) -> Set[Tuple[int, int]]:
    """The `(operation_id, rank)` keys the operations can read a graph or trace at:
    their own rank, or else rank 0. A row at no such key is never parsed."""
    return {
        key
        for operation in operations
        for key in (
            (operation.operation_id, operation.rank),
            (operation.operation_id, 0),
        )
    }


def _trace_summaries_by_key(
    db: DatabaseQueries, wanted_keys: Set[Tuple[int, int]], rank: int
) -> Dict[Tuple[int, int], TraceSummary]:
    """Each wanted trace's call site and source file id, streamed row by row so one
    trace's text is held at a time. Keyed and overwritten in table order, so a repeated
    key keeps its last row, as `serialize_operations`' dicts do."""
    return {
        key: (call_site(trace.stack_trace), trace.source_file_id)
        for trace in db.iter_stack_traces(
            db.merge_rank_filter("stack_traces", None, rank)
        )
        if (key := (trace.operation_id, trace.rank)) in wanted_keys
    }


@api.route("/operation-summaries", methods=["GET"])
@with_instance
@timer
def operation_summaries(instance: Instance):
    """Every operation's id, name, call site, device operations and error flag. #2460

    What the app shell needs of each operation, without the captured graph and stack
    trace text that make up most of `GET /operations`. Graphs and traces are streamed
    and reduced row by row, so the route holds one of each at a time.
    """
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        graph_filters = db.merge_rank_filter("captured_graph", None, rank)
        refused = _hosted_graph_refusal(db, graph_filters)
        if refused is not None:
            return refused
        operations = list(
            db.query_operations(db.merge_rank_filter("operations", None, rank))
        )
        operations.sort(key=lambda o: o.operation_id)

        wanted_keys = _operation_row_keys(operations)
        graph_summaries_by_key: Dict[Tuple[int, int], Optional[GraphSummary]] = {
            key: summarise_graph(device_operation.captured_graph)
            for device_operation in db.iter_device_operations(graph_filters)
            if (key := (device_operation.operation_id, device_operation.rank))
            in wanted_keys
        }
        trace_summaries_by_key = _trace_summaries_by_key(db, wanted_keys, rank)

        error_records = _query_error_records(db, None, rank)

        try:
            summaries = serialize_operation_summaries(
                operations,
                graph_summaries_by_key,
                trace_summaries_by_key,
                error_records,
            )
        except UnreadableOperationGraphError as error:
            return response_unprocessable_entity(str(error))
        return Response(orjson.dumps(summaries), mimetype="application/json")


@api.route("/operation-records", methods=["GET"])
@with_instance
@timer
def operation_records(instance: Instance):
    """Every operation as `GET /operations` sends it, without its captured graph and
    stack trace text: the call site stands in for the trace. #2460

    For the views that show an operation's tensors, arguments and error but draw no
    graph. No captured graph is read, and traces are streamed and reduced row by row.
    `GET /operations` is unchanged, for the views that draw graphs and for older
    clients.
    """
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        operations = list(
            db.query_operations(db.merge_rank_filter("operations", None, rank))
        )
        operations.sort(key=lambda o: o.operation_id)
        operation_arguments = list(
            db.query_operation_arguments(
                db.merge_rank_filter("operation_arguments", None, rank)
            )
        )
        outputs = list(
            db.query_output_tensors(db.merge_rank_filter("output_tensors", None, rank))
        )
        tensors = list(db.query_tensors(db.merge_rank_filter("tensors", None, rank)))
        inputs = list(
            db.query_input_tensors(db.merge_rank_filter("input_tensors", None, rank))
        )
        producers_consumers = list(db.query_producers_consumers(rank=rank))
        trace_summaries_by_key = _trace_summaries_by_key(
            db, _operation_row_keys(operations), rank
        )
        error_records = _query_error_records(db, None, rank)

        records = serialize_operation_records(
            inputs,
            operation_arguments,
            operations,
            outputs,
            tensors,
            producers_consumers,
            trace_summaries_by_key,
            error_records,
        )
        return Response(orjson.dumps(records), mimetype="application/json")


def _agent_rank_scope(
    db: DatabaseQueries, rank: int
) -> Tuple[Optional[RankScope], Any]:
    """The agent's scope for `rank`, for a route that serves an agent port's answer,
    else the response refusing it: 422 for a nonzero rank on a report with no rank
    column, as the other routes answer, and 400 for a rank the report does not hold,
    which `rank_scope` refuses where the others answer empty. A request naming no rank
    reads rank 0 unrefused, so an empty report, or one without rank 0, answers empty as
    the neighbouring routes do."""
    rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
    if rejected is not None:
        return None, rejected
    named = request.args.get("rank") not in (None, "")
    try:
        return rank_scope(db, rank if named else None), None
    except ValueError as error:
        return None, response_bad_request(str(error))


@api.route("/allocation-failures", methods=["GET"])
@with_instance
@timer
def allocation_failures_list(instance: Instance):
    """Every allocation failure in the memory report, with the device operations whose
    launch it stopped. #2460

    The answer is `report_allocation_failures`, the agent's port of the app's
    `getAllocationFailureDetail`, uncapped. It lets the performance view and the
    operations list show failures without downloading every operation's captured graph
    from `GET /operations`.
    """
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        scope, rejected = _agent_rank_scope(db, rank)
        if scope is None:
            return rejected
        refused = _hosted_graph_refusal(db, scoped(db, "captured_graph", scope))
        if refused is not None:
            return refused
        try:
            failures = report_allocation_failures(db, scope)
        except GraphTooLargeError as error:
            return response_unprocessable_entity(str(error))
        return Response(orjson.dumps(failures), mimetype="application/json")


@api.route("/circular-buffer-allocations", methods=["GET"])
@with_instance
@timer
def circular_buffer_allocations_list(instance: Instance):
    """Every circular buffer the Buffers view's allocation-size histogram counts, as
    `{operation_id, address, size}` in operation id order. #2460

    The answer is `report_circular_buffer_allocations`, the agent's port of the app's
    `getCircularBufferAllocations`. It lets the Allocation sizes tab count circular
    buffers without downloading every operation's captured graph from `GET /operations`.
    A captured graph that is not a JSON list, which the app threw on, is refused with a
    422 rather than counted as none. Under `SERVER_MODE`, graphs past what the hosted
    app reads are refused with a 413 before any is read.
    """
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        scope, rejected = _agent_rank_scope(db, rank)
        if scope is None:
            return rejected
        refused = _hosted_graph_refusal(db, scoped(db, "captured_graph", scope))
        if refused is not None:
            return refused
        try:
            allocations = report_circular_buffer_allocations(db, scope)
        except (GraphTooLargeError, UnreadableCapturedGraphError) as error:
            return response_unprocessable_entity(str(error))
        return Response(orjson.dumps(allocations), mimetype="application/json")


@api.route("/dram-fallbacks", methods=["GET"])
@with_instance
@timer
def dram_fallbacks_list(instance: Instance):
    """Every likely L1-to-DRAM fallback in the memory report, in operation id order. #2460

    The answer is `report_dram_fallbacks`, the agent's port of the app's
    `getDramFallbacks`, uncapped, with the allocation failures it reads folded in on
    the server. It reads every operation's arguments and tensors, but no captured graph.
    """
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        scope, rejected = _agent_rank_scope(db, rank)
        if scope is None:
            return rejected
        report = report_dram_fallbacks(db, scope)
        fallbacks = [
            report.by_operation_id[operation_id]
            for operation_id in sorted(report.by_operation_id)
        ]
        return Response(orjson.dumps(fallbacks), mimetype="application/json")


@api.route("/l1-peak", methods=["GET"])
@with_instance
@timer
def l1_peak_decomposition(instance: Instance):
    """The memory report's L1 peak per bank, decomposed per operation. #2460

    The answer is `report_l1_peak`, the agent's port of the app's
    `buildL1PeakDecomposition`, with each operation's largest resident kept for the
    top operations. It lets the Peak composition tab draw without downloading every
    operation's captured graph from `GET /operations`. A report without a devices row
    has no bank count or L1 size to replay against, and is refused with a 422, as is
    one with a captured graph that is not a JSON list, which the app's replay threw on
    and the tool reads as empty. Since the replay runs inside the request, so is one in
    which ties within rounding, between fractional sizes or whole sizes past 2^53,
    would make the work superlinear, or one still replaying its graphs after about
    10 s. A replay that finishes past then is answered: its work is already done.
    Under `SERVER_MODE`, graphs past what the hosted app reads are refused with a 413
    before any is read.

    The answer, or the refusal, is kept per database file (its path, mtime, ctime,
    inode and size) and rank (`cached_l1_peak_answer`), so the replay, and the hosted
    measure before it, run once however often it is asked, and again once the file is
    rewritten or replaced. A refusal at the deadline is not kept: it depends on how
    busy the machine was.
    """
    rank = _rank_query_param()
    # Before the database opens: SQLite keeps reading the file it opened. A report
    # not loaded, or not found, is refused by `DatabaseQueries` as on every route.
    try:
        source = (
            FileSource.at(instance.profiler_path) if instance.profiler_path else None
        )
    except OSError:
        source = None
    with DatabaseQueries(instance) as db:
        scope, rejected = _agent_rank_scope(db, rank)
        if scope is None:
            return rejected

        def replay() -> L1PeakAnswer:
            refused = _hosted_graph_refusal_message(
                db, scoped(db, "captured_graph", scope)
            )
            if refused is not None:
                return L1PeakAnswer(
                    body=None,
                    refusal=refused,
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
            try:
                report = report_l1_peak(
                    db,
                    scope,
                    keep_largest_contributor_of_top=L1_PEAK_TOP_OPERATION_COUNT,
                    refuse_unreadable_graphs=True,
                    bound_replay_work=True,
                )
            except ReplayDeadlineError as error:
                return L1PeakAnswer(body=None, refusal=str(error), keep=False)
            except (
                GraphTooLargeError,
                NoDevicesError,
                ReplayTooCostlyError,
                UnreadableCapturedGraphError,
            ) as error:
                return L1PeakAnswer(body=None, refusal=str(error))
            return L1PeakAnswer(
                body=orjson.dumps(l1_peak_response(report)), refusal=None
            )

        answer = (
            replay()
            if source is None
            else cached_l1_peak_answer(source, scope.rank, replay)
        )
    if answer.refusal is not None:
        return error_response(answer.status, answer.refusal)
    return Response(answer.body, mimetype="application/json")


@api.route("/operations/<operation_id>", methods=["GET"])
@with_instance
@timer
def operation_detail(operation_id, instance: Instance):
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected

        device_id = request.args.get("device_id", None)
        operations = list(
            db.query_operations(
                db.merge_rank_filter(
                    "operations",
                    {"operation_id": operation_id},
                    rank,
                )
            )
        )

        if not operations:
            return response_not_found()

        operation = operations[0]

        graph_filters = db.merge_rank_filter(
            "captured_graph", {"operation_id": operation_id}, rank
        )
        refused = _hosted_graph_refusal(db, graph_filters)
        if refused is not None:
            return refused

        buffers = list(
            db.query_buffers(
                db.merge_rank_filter(
                    "buffers",
                    {"operation_id": operation_id, "device_id": device_id},
                    rank,
                )
            )
        )
        operation_arguments = list(
            db.query_operation_arguments(
                db.merge_rank_filter(
                    "operation_arguments",
                    {"operation_id": operation_id},
                    rank,
                )
            )
        )
        stack_traces = list(
            db.query_stack_traces(
                db.merge_rank_filter(
                    "stack_traces",
                    {"operation_id": operation_id},
                    rank,
                )
            )
        )

        stack_trace = None
        for st in stack_traces:
            if st.rank == operation.rank:
                stack_trace = st
                break
        if stack_trace is None and stack_traces:
            stack_trace = stack_traces[0]

        inputs = list(
            db.query_input_tensors(
                db.merge_rank_filter(
                    "input_tensors",
                    {"operation_id": operation_id},
                    rank,
                )
            )
        )
        outputs = list(
            db.query_output_tensors(
                db.merge_rank_filter(
                    "output_tensors",
                    {"operation_id": operation_id},
                    rank,
                )
            )
        )

        input_tensor_ids = [i.tensor_id for i in inputs]
        output_tensor_ids = [o.tensor_id for o in outputs]
        tensor_ids = input_tensor_ids + output_tensor_ids
        # Empty tensor_ids: query_tensors skips empty IN lists and would return all tensors.
        if not tensor_ids:
            tensors = []
            local_comparisons = []
            global_comparisons = []
        else:
            tensors = list(
                db.query_tensors(
                    db.merge_rank_filter(
                        "tensors",
                        {"tensor_id": tensor_ids},
                        rank,
                    )
                )
            )
            local_comparisons = list(
                db.query_tensor_comparisons(filters={"tensor_id": tensor_ids})
            )
            global_comparisons = list(
                db.query_tensor_comparisons(
                    local=False, filters={"tensor_id": tensor_ids}
                )
            )

        device_operations = db.query_device_operations(graph_filters)

        producers_consumers = list(
            filter(
                lambda pc: pc.tensor_id in tensor_ids,
                db.query_producers_consumers(rank=rank),
            )
        )

        devices = list(db.query_devices(db.merge_rank_filter("devices", None, rank)))

        error_record = select_error_for_operation(
            _query_error_records(db, {"operation_id": operation_id}, rank), operation
        )

        serialized_operation = serialize_operation(
            buffers,
            inputs,
            operation,
            operation_arguments,
            outputs,
            stack_trace,
            tensors,
            global_comparisons,
            local_comparisons,
            devices,
            producers_consumers,
            device_operations,
            error_record,
        )

        return Response(
            orjson.dumps(serialized_operation),
            mimetype="application/json",
        )


@api.route("/operation-history", methods=["GET"])
@with_instance
@timer
def operation_history(instance: Instance):
    # `Path("None").parent` is the working directory, so without a report loaded this
    # would serve whatever `operation_history.json` the process was started beside.
    if not instance.profiler_path:
        return Response(orjson.dumps([]), mimetype="application/json")

    operation_history_filename = "operation_history.json"
    operation_history_file = (
        Path(str(instance.profiler_path)).parent / operation_history_filename
    )
    if not operation_history_file.exists():
        return jsonify([])
    with open(operation_history_file, "r") as file:
        return Response(
            orjson.dumps(json.load(file)),
            mimetype="application/json",
        )


@api.route("/errors", methods=["GET"])
@with_instance
@timer
def errors_list(instance: Instance):
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        error_records = _query_error_records(db, None, rank)
        if not error_records:
            return Response(orjson.dumps([]), mimetype="application/json")

        operations = list(
            db.query_operations_with_errors(
                db.merge_rank_filter("operations", None, rank)
            )
        )
        serialized_errors = serialize_error_records(error_records, operations)

        return Response(
            orjson.dumps(serialized_errors),
            mimetype="application/json",
        )


@api.route("/report-metadata", methods=["GET"])
@with_instance
@timer
def report_metadata(instance: Instance):
    with DatabaseQueries(instance) as db:
        if not db._check_table_exists("report_metadata"):
            return response_unprocessable_entity(
                message="Report metadata table does not exist in this report database."
            )
        rows = db.query_report_metadata()
        payload = {row[0]: row[1] for row in rows}
        return Response(
            orjson.dumps(payload),
            mimetype="application/json",
        )


@api.route("/source-files", methods=["GET"])
@with_instance
@timer
def source_files_list(instance: Instance):
    """The report's own source files, by id and path, without their contents.

    Not ``@local_only``: ``/remote/stack-trace/read`` already serves these files'
    contents under ``SERVER_MODE``, and this names only their paths and the raw
    trace paths their traces name them by, which ``/operations`` already serves.
    """
    with DatabaseQueries(instance) as db:
        return Response(
            orjson.dumps(list_report_source_files(db)),
            mimetype="application/json",
        )


@api.route("/report-fingerprints", methods=["GET"])
@with_instance
@timer
def report_fingerprints(instance: Instance):
    """Which runs this instance's active reports hold, for recording report links.

    Each run comes with the active folder name it was read from. The client caches a
    run under the report it asked about, and a later pick can land on the instance
    before this request is handled, so it checks the name before caching the run.
    """
    active_report = instance.active_report
    profiler_fingerprint = (
        profiler_run_fingerprint(Path(instance.profiler_path).parent)
        if instance.profiler_path
        else None
    )
    performance_fingerprint = (
        performance_run_fingerprint(Path(instance.performance_path))
        if instance.performance_path
        else None
    )
    return Response(
        orjson.dumps(
            {
                "profiler": {
                    "folder": active_report.profiler_name if active_report else None,
                    "run": profiler_fingerprint,
                },
                "performance": {
                    "folder": (
                        active_report.performance_name if active_report else None
                    ),
                    "run": performance_fingerprint,
                },
            }
        ),
        mimetype="application/json",
    )


@api.route("/config", methods=["GET"])
@with_instance
@timer
def get_config(instance: Instance):
    """
    Return the memory report's ``config.json`` object for this report.

    For multi-host ranked configs (``config_<n>_of_<world>.json``), the response
    is the same shape as a single config file: one JSON object. Default is
    logical rank 0 (``config_1_of_<world>.json``). Pass ``?rank=<logical_rank>``
    to read another host's file (debugging).
    """
    # As `operation_history`: no report must not mean the working directory's config.
    if not instance.profiler_path:
        return {}

    report_dir = Path(str(instance.profiler_path)).parent
    logical_rank = _rank_query_param()

    payload, err = read_profiler_config_api_payload(report_dir, logical_rank)
    if err == "rank_out_of_range":
        return response_bad_request(
            f"Invalid rank for this report: {logical_rank}. "
            "Rank must be within the world size for this report's config files."
        )
    if err == "missing_rank_file":
        return response_not_found(
            f"No memory report config file for rank {logical_rank}."
        )
    if err == "parse_error":
        return {}
    if payload is None:
        return {}
    return Response(
        orjson.dumps(payload),
        mimetype="application/json",
    )


@api.route("/tensors", methods=["GET"])
@with_instance
@timer
def tensors_list(instance: Instance):
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        device_id = request.args.get("device_id", None)
        buffer_type_param = request.args.get("buffer_type", None)
        tensor_filters: dict = {}
        if device_id is not None:
            tensor_filters["device_id"] = device_id
        tensors = list(
            db.query_tensors(db.merge_rank_filter("tensors", tensor_filters, rank))
        )
        # Filtered here rather than in SQL: the `buffer_type` column is wrong for
        # unaddressed tensors, which `Tensor` corrects from the memory config.
        if buffer_type_param is not None and str.isdigit(buffer_type_param):
            wanted_buffer_type = int(buffer_type_param)
            tensors = [
                tensor
                for tensor in tensors
                if isinstance(tensor.buffer_type, BufferType)
                and tensor.buffer_type.value == wanted_buffer_type
            ]
        local_comparisons = list(db.query_tensor_comparisons(rank=rank))
        global_comparisons = list(db.query_tensor_comparisons(local=False, rank=rank))
        producers_consumers = list(db.query_producers_consumers(rank=rank))
        serialized_tensors = serialize_tensors(
            tensors, producers_consumers, local_comparisons, global_comparisons
        )
        return Response(
            orjson.dumps(serialized_tensors),
            mimetype="application/json",
        )


@api.route("/buffer", methods=["GET"])
@with_instance
@timer
def buffer_detail(instance: Instance):
    address = request.args.get("address")
    operation_id = request.args.get("operation_id")

    if not address or not operation_id:
        return response_bad_request()

    if operation_id and str.isdigit(operation_id):
        operation_id = int(operation_id)
    else:
        return response_bad_request()

    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        buffer = db.query_next_buffer(operation_id, address, rank=rank)
        if not buffer:
            return response_not_found()
        return Response(
            orjson.dumps(dataclasses.asdict(buffer)),
            mimetype="application/json",
        )


@api.route("/buffer-pages", methods=["GET"])
@with_instance
@timer
def buffer_pages(instance: Instance):
    address = request.args.get("address")
    operation_id = request.args.get("operation_id")
    buffer_type = request.args.get("buffer_type", "")
    device_id = request.args.get("device_id", None)

    if address:
        addresses = [addr.strip() for addr in address.split(",")]
    else:
        addresses = None

    if buffer_type and str.isdigit(buffer_type):
        buffer_type = int(buffer_type)
    else:
        buffer_type = None

    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected

        source_table = db.buffer_chunks_source_table()
        chunk_filters = {
            "operation_id": operation_id,
            "device_id": device_id,
            "address": addresses,
            "buffer_type": buffer_type,
        }
        if source_table is not None:
            chunk_filters = db.merge_rank_filter(source_table, chunk_filters, rank)
        chunks = list(db.query_buffer_chunks(chunk_filters))
        return Response(
            orjson.dumps(serialize_buffer_chunks(chunks)),
            mimetype="application/json",
        )


@api.route("/tensors/<tensor_id>", methods=["GET"])
@with_instance
@timer
def tensor_detail(tensor_id, instance: Instance):
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        tensors = list(
            db.query_tensors(
                db.merge_rank_filter("tensors", {"tensor_id": tensor_id}, rank)
            )
        )
        if not tensors:
            return response_not_found()

        return Response(
            orjson.dumps(dataclasses.asdict(tensors[0])),
            mimetype="application/json",
        )


@api.route("/buffers", methods=["GET"])
@with_instance
def get_all_buffers(instance: Instance):
    buffer_type = request.args.get("buffer_type", "")
    device_id = request.args.get("device_id", None)
    if buffer_type and str.isdigit(buffer_type):
        buffer_type = int(buffer_type)
    else:
        buffer_type = None

    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        buffers = list(
            db.query_buffers(
                db.merge_rank_filter(
                    "buffers",
                    {"buffer_type": buffer_type, "device_id": device_id},
                    rank,
                )
            )
        )
        serialized = [serialize_buffer(b) for b in buffers]
        return Response(orjson.dumps(serialized), mimetype="application/json")


@api.route("/operation-buffers", methods=["GET"])
@with_instance
def get_operations_buffers(instance: Instance):
    buffer_type = request.args.get("buffer_type", "")
    device_id = request.args.get("device_id", None)

    if buffer_type and str.isdigit(buffer_type):
        buffer_type = int(buffer_type)
    else:
        buffer_type = None

    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        buffers = list(
            db.query_buffers(
                db.merge_rank_filter(
                    "buffers",
                    {"buffer_type": buffer_type, "device_id": device_id},
                    rank,
                )
            )
        )
        operations = list(
            db.query_operations(db.merge_rank_filter("operations", None, rank))
        )
        return Response(
            orjson.dumps(serialize_operations_buffers(operations, buffers)),
            mimetype="application/json",
        )


@api.route("/operation-buffers/<operation_id>", methods=["GET"])
@with_instance
def get_operation_buffers(operation_id, instance: Instance):
    buffer_type = request.args.get("buffer_type", "")
    device_id = request.args.get("device_id", None)
    if buffer_type and str.isdigit(buffer_type):
        buffer_type = int(buffer_type)
    else:
        buffer_type = None

    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        operations = list(
            db.query_operations(
                db.merge_rank_filter(
                    "operations",
                    {"operation_id": operation_id},
                    rank,
                )
            )
        )
        if not operations:
            return response_not_found()
        operation = operations[0]
        buffers = list(
            db.query_buffers(
                db.merge_rank_filter(
                    "buffers",
                    {
                        "operation_id": operation_id,
                        "buffer_type": buffer_type,
                        "device_id": device_id,
                    },
                    rank,
                )
            )
        )
        if not operation:
            return response_not_found()

        return Response(
            orjson.dumps(serialize_operation_buffers(operation, buffers)),
            mimetype="application/json",
        )


@dataclasses.dataclass(frozen=True)
class _UploadKind:
    """One kind of upload: its folder, and the hosted session list that records it.

    The list holds each upload's name in that folder, never a path: the session cookie
    is signed but not encrypted, so any visitor can read it (#2623).
    """

    session_key: str
    directory_setting: str
    # The upload a stored path names: memory paths name the `db.sqlite` inside the
    # report folder, the others the upload itself. Instances store paths, and so did
    # session cookies issued before #2623.
    upload_named_by: Callable[[Path], Path]
    # The instance column that stores the path of the upload a tab has open.
    instance_path_attr: str
    # This and the two fields below also reach hosted retention, through
    # `_upload_folder`, the one place they are handed over.
    # Removes one upload with what the app derived from it (`report_removal.py`).
    remove: Callable[[Path], None]
    # A report is a folder; an NPE trace is a file.
    is_folder: bool = True
    # The bundled demo reports that sit beside hosted uploads of this kind.
    demo_names: frozenset[str] = frozenset()


_PROFILER_UPLOADS = _UploadKind(
    session_key=PROFILER_UPLOADS_SESSION_KEY,
    directory_setting="PROFILER_DIRECTORY_NAME",
    upload_named_by=lambda stored_path: stored_path.parent,
    instance_path_attr="profiler_path",
    remove=remove_memory_report,
    demo_names=DEMO_PROFILER_DIRECTORY_NAMES,
)
_PERFORMANCE_UPLOADS = _UploadKind(
    session_key=PERFORMANCE_UPLOADS_SESSION_KEY,
    directory_setting="PERFORMANCE_DIRECTORY_NAME",
    upload_named_by=lambda stored_path: stored_path,
    instance_path_attr="performance_path",
    remove=lambda report: remove_performance_report(report, current_app.config),
    demo_names=DEMO_PERFORMANCE_DIRECTORY_NAMES,
)
_NPE_UPLOADS = _UploadKind(
    session_key=NPE_UPLOADS_SESSION_KEY,
    directory_setting="NPE_DIRECTORY_NAME",
    upload_named_by=lambda stored_path: stored_path,
    instance_path_attr="npe_path",
    remove=remove_npe_upload,
    is_folder=False,
)
# The upload cap and the cookie trim go by `UPLOAD_SESSION_KEYS`, so a kind added here
# needs its key there too; a test holds the two together.
_UPLOAD_KINDS = (_PROFILER_UPLOADS, _PERFORMANCE_UPLOADS, _NPE_UPLOADS)
_UPLOAD_KINDS_BY_SESSION_KEY = {
    uploads.session_key: uploads for uploads in _UPLOAD_KINDS
}


def _refused_upload_response(error: DataFormatError):
    """The 422 for an upload `save_uploaded_files` refused.

    Most refusals quote a file name the client sent, so the body stays generic. A
    message this app fixed is returned, as it tells the user what to do.
    """
    if isinstance(error, UploadHoldsUnfinishedWrite):
        return response_unprocessable_entity(str(error))
    return response_unprocessable_entity()


def _upload_directory(uploads: _UploadKind) -> Path:
    """Where uploads of this kind are saved, and where their recorded names resolve.

    Must match `PathResolver.get_base_report_path`: the hosted listing and selection
    drop a recorded upload whose folder differs from it.
    """
    return _local_data_directory() / current_app.config[uploads.directory_setting]


def _local_data_directory() -> Path:
    """Where uploads are saved, one folder per kind, and the root hosted retention
    keeps every removal inside."""
    return Path(current_app.config["LOCAL_DATA_DIRECTORY"])


def _is_bare_upload_name(entry: object) -> TypeGuard[str]:
    """Whether a session list entry is one plain name, never `.` or `..`."""
    return (
        isinstance(entry, str)
        and entry not in ("", ".", "..")
        and Path(entry).name == entry
    )


def _attach_upload(
    paths: List[Path], report_dir: Optional[Path], **instance_update
) -> None:
    """Attach a saved upload to the request's instance, or discard it if that fails.

    Hosted, an upload the instance can't reference is reachable by nothing: it isn't
    recorded in the session either, so it only holds shared upload space, and a retry
    saves another copy. Every hosted upload is a new, timestamped folder, so removing
    its files loses nothing. Locally a re-upload under the same name overwrites the
    existing folder's files, so they are kept. #2746
    """
    try:
        update_instance(instance_id=request.args.get("instanceId"), **instance_update)
    except InstanceUpdateFailed:
        if current_app.config["SERVER_MODE"]:
            discard_uploaded_files(paths, report_dir)
        raise


def _record_hosted_upload(uploads: _UploadKind, upload: Path) -> None:
    """Record *upload*, which sits directly in its kind's upload folder, by name.

    The list keeps its newest `SESSION_MAX_UPLOADED_REPORTS`; an upload that falls off
    it is removed, unless a tab still has it open. The whole list it had is handed on:
    what it still holds is skipped there.
    """
    recorded = session.get(uploads.session_key, [])
    append_capped(
        session,
        uploads.session_key,
        upload.name,
        current_app.config["SESSION_MAX_UPLOADED_REPORTS"],
    )
    session.permanent = True
    _remove_unreachable_hosted_uploads(uploads, recorded)


def _upload_folder(uploads: _UploadKind) -> UploadFolder:
    """Where hosted retention finds uploads of this kind, and what it must leave."""
    return UploadFolder(
        directory=_upload_directory(uploads),
        is_folder=uploads.is_folder,
        remove=uploads.remove,
        demo_names=uploads.demo_names,
    )


def _remove_unreachable_hosted_uploads(
    uploads: _UploadKind, dropped: Iterable[object]
) -> None:
    """Remove each upload in *dropped* that this hosted session's list no longer holds.

    The list was the only way to an upload that no tab has open: no other session ever
    held its name, and the listing and selection go by the list and by the session's
    instances. One an instance still reads stays for the retention sweep, so a tab
    left open on it keeps working.
    """
    kept = session.get(uploads.session_key, [])
    folder = _upload_folder(uploads)
    root = _local_data_directory()
    # Only a bare name is an upload's: nothing else is looked up or resolved.
    for name in dict.fromkeys(
        entry for entry in dropped if _is_bare_upload_name(entry)
    ):
        if name in kept or removable_upload(folder, root, name) is None:
            continue
        # After the name and the folder: they answer most entries without the database.
        if any_instance_reads(uploads.instance_path_attr, folder.directory / name):
            continue
        remove_hosted_upload(folder, root, name)


def _hosted_recorded_uploads(uploads: _UploadKind) -> List[Path]:
    """The uploads this hosted session recorded, each directly in its kind's folder.

    Only a bare name counts, and only while it resolves directly into that folder, so
    none reaches outside it. A link never counts, even to another upload in the folder,
    since it would alias a report another session owns.
    """
    directory = _upload_directory(uploads)
    resolved_directory = directory.resolve()
    recorded = []
    for name in session.get(uploads.session_key, []):
        if not _is_bare_upload_name(name):
            continue
        upload = directory / name
        try:
            inside = (
                not upload.is_symlink()
                and upload.resolve().parent == resolved_directory
            )
        except (OSError, RuntimeError, ValueError):
            continue
        if inside:
            recorded.append(upload)
    return recorded


def _hosted_upload_name(uploads: _UploadKind, entry: object) -> Optional[str]:
    """The name a session list entry records its upload by, or None for no upload.

    Cookies issued before #2623 recorded uploads by server path. A path naming an
    upload directly in its kind's folder becomes that upload's name; the listings
    ignored any other, so it is dropped.
    """
    if not isinstance(entry, str):
        return None
    if _is_bare_upload_name(entry):
        return entry
    upload = uploads.upload_named_by(Path(entry))
    if upload.parent != _upload_directory(uploads):
        return None
    return upload.name if _is_bare_upload_name(upload.name) else None


# Exists only for the cookies v0.115.0 issued: remove once they have expired (#2637).
@api.before_app_request
def _drop_server_paths_from_hosted_session():
    """Rewrite the upload lists a cookie from before #2623 holds as server paths.

    Those cookies are still in browsers after the deploy, and a permanent session goes
    back out with every response, so this runs before every request, not just the
    API's. Static files are skipped: they reissue the cookie only for a session that
    changed, and a rewrite there would send it with a file caches keep for a year
    (`static_assets`).
    """
    if not current_app.config.get("SERVER_MODE") or request.endpoint == "static":
        return
    for uploads in _UPLOAD_KINDS:
        if uploads.session_key not in session:
            continue
        stored = session[uploads.session_key]
        entries = stored if isinstance(stored, list) else []
        names = [_hosted_upload_name(uploads, entry) for entry in entries]
        kept = [name for name in names if name]
        if kept != stored:
            session[uploads.session_key] = kept


def _hosted_own_directory_names(kind: _UploadKind, base_path: Path) -> Set[str]:
    """Report folders this hosted session uploaded or has open, by name.

    `_hosted_recorded_uploads` vets the session's upload names; only its instances'
    paths are filtered here. Entries from before the checks that now guard them
    remain: the session may list instances it doesn't own, enrolled when naming an
    instance was enough, and an instance may store a path below a report folder
    rather than directly under *base_path*, as an upload with a nested `db.sqlite`
    could.
    """
    owner = session.get("instance_owner")
    instance_paths = (
        [
            getattr(instance, kind.instance_path_attr)
            for instance in get_instances(session.get(INSTANCES_SESSION_KEY, []))
            if instance.owner == owner
        ]
        if owner
        else []
    )
    report_directories = [
        kind.upload_named_by(Path(stored_path))
        for stored_path in instance_paths
        if stored_path
    ] + _hosted_recorded_uploads(kind)
    return {
        directory.name
        for directory in report_directories
        if directory.parent == base_path
    }


def _hosted_directory_names(
    kind: _UploadKind, base_path: Path
) -> Tuple[List[str], List[str]]:
    """Report folders this hosted session may list, and the demo ones among them."""
    demo_directory_names = _list_demo_directory_names(base_path, kind.demo_names)
    own_directory_names = _hosted_own_directory_names(kind, base_path)
    return list(own_directory_names | set(demo_directory_names)), demo_directory_names


def _hosted_report_selectable(kind: _UploadKind, base_path: Path, name: str) -> bool:
    """Whether a hosted session may select *name*: exactly what the listing shows it.

    The session's own names come first so a selection doesn't scan the shared folder.
    A demo name is matched exactly before the probe, so a case-insensitive filesystem
    can't stretch it to another folder.
    """
    if name in _hosted_own_directory_names(kind, base_path):
        return True
    return name in kind.demo_names and (base_path / name).is_dir()


@api.route("/profiler", methods=["GET"])
@with_instance
def get_profiler_data_list(instance: Instance):
    # Use PathResolver to get the base path for memory reports
    resolver = create_path_resolver(current_app)

    # Note: "profiler" in app terminology maps to tt-metal's ttnn/reports
    path = resolver.get_base_report_path("profiler")

    if not path.exists():
        if resolver.is_direct_report_mode:
            logger.warning(f"TT-Metal memory reports not found: {path}")
            return []
        else:
            path.mkdir(parents=True, exist_ok=True)

    valid_dirs = []

    demo_directory_names: List[str] = []

    if current_app.config["SERVER_MODE"]:
        directory_names, demo_directory_names = _hosted_directory_names(
            _PROFILER_UPLOADS, path
        )
    else:
        directory_names = [
            directory.name for directory in path.iterdir() if directory.is_dir()
        ]

    # Most recent first; equal times fall back to the name so ties have one order,
    # which under SERVER_MODE would otherwise come from hashing a set.
    def get_modified_time(dir_name):
        dir_path = Path(path) / dir_name
        if dir_path.exists():
            return dir_path.stat().st_mtime
        return 0

    directory_names.sort(key=lambda name: (-get_modified_time(name), name))

    for dir_name in directory_names:
        dir_path = Path(path) / dir_name
        if not dir_path.is_dir() or not is_valid_profiler_report_dir(dir_path):
            continue
        if pick_profiler_config_paths(dir_path):
            report_name = read_profiler_report_name(dir_path)
        else:
            report_name = dir_path.name

        valid_dirs.append(
            {
                "path": dir_path.name,
                "reportName": report_name,
                "isDemo": dir_name in demo_directory_names,
                "runFingerprint": profiler_run_fingerprint(dir_path),
            }
        )

    return Response(orjson.dumps(valid_dirs), mimetype="application/json")


def _report_directory_to_delete(uploads: _UploadKind, report_name: str) -> Path:
    """Resolve a delete request to one report directory under the local data directory.

    ``refuse_in_direct_report_mode`` rejects the request before this runs, so the listings
    these deletes are paired with (``GET /profiler``, ``GET /performance``) only ever read
    the local data directory, making that the only tree a delete may reach — and only one
    report inside it, since anything wider removes reports the client never listed.
    """
    return _upload_directory(uploads) / sanitise_path_segment(report_name)


@api.route("/profiler/<profiler_name>", methods=["DELETE"])
@with_instance
@local_only
@refuse_in_direct_report_mode
def delete_profiler_report(profiler_name, instance: Instance):
    if not profiler_name:
        return response_bad_request("Report name is required.")

    try:
        path = _report_directory_to_delete(_PROFILER_UPLOADS, profiler_name)
    except (TypeError, ValueError):
        return response_bad_request(f"Invalid report name: {profiler_name}")

    if instance.active_report and instance.active_report.profiler_name == profiler_name:
        instance_id = request.args.get("instanceId")
        update_instance(instance_id=instance_id, profiler_name="")

    if path.exists() and path.is_dir():
        remove_memory_report(path)
    else:
        return response_not_found(f"Report does not exist: {path}")

    return Response(
        status=HTTPStatus.NO_CONTENT, response=f"Report deleted successfully: {path}"
    )


def _performance_report_rows(
    path: Path, directory_names: List[str], demo_directory_names: List[str]
) -> List[dict]:
    """The listing rows for the valid performance reports among ``directory_names``."""
    valid_dirs = []

    # Most recent first; equal times fall back to the name so ties have one order,
    # which under SERVER_MODE would otherwise come from hashing a set.
    def get_modified_time(dir_name):
        try:
            return (Path(path) / dir_name).stat().st_mtime
        except OSError:
            return 0

    directory_names.sort(key=lambda name: (-get_modified_time(name), name))

    for dir_name in directory_names:
        dir_path = Path(path) / dir_name
        # Before Python 3.14, `Path.is_file()` raises on a folder the user cannot read
        # rather than answering False, and one such folder must not sink the listing.
        try:
            if not dir_path.is_dir() or not is_valid_performance_report_dir(dir_path):
                continue
            run_fingerprint = performance_run_fingerprint(dir_path)
        except OSError:
            logger.warning("Skipping unreadable performance report folder %s", dir_path)
            continue

        valid_dirs.append(
            {
                "path": dir_path.name,
                "reportName": dir_path.name,
                "isDemo": dir_name in demo_directory_names,
                "runFingerprint": run_fingerprint,
            }
        )

    return valid_dirs


def _is_addressable_by_name(folder_name: str) -> bool:
    """Whether ``?name=folder_name`` resolves back to this same folder.

    `sanitise_path_segment` trims whitespace and treats a backslash as a separator,
    so a folder named `` run `` or ``a\\b`` would be read as a different one.
    """
    try:
        return sanitise_path_segment(folder_name) == folder_name
    except ValueError:
        return False


@api.route("/performance", methods=["GET"])
@with_instance
def get_performance_data_list(instance: Instance):
    # Use PathResolver to get the base path for performance reports
    resolver = create_path_resolver(current_app)

    # Note: "performance" in app terminology maps to tt-metal's profiler/reports
    path = resolver.get_base_report_path("performance")

    if not path.exists():
        if resolver.is_direct_report_mode:
            logger.warning(f"TT-Metal performance reports not found: {path}")
            return jsonify([])

    demo_directory_names: List[str] = []

    if current_app.config["SERVER_MODE"]:
        directory_names, demo_directory_names = _hosted_directory_names(
            _PERFORMANCE_UPLOADS, path
        )
    else:
        # PathResolver already handles remote vs local logic
        directory_names = (
            [directory.name for directory in path.iterdir() if directory.is_dir()]
            if path.exists()
            else []
        )

    return Response(
        orjson.dumps(
            _performance_report_rows(path, directory_names, demo_directory_names)
        ),
        mimetype="application/json",
    )


@api.route("/performance/comparison-candidates", methods=["GET"])
@with_instance
@local_only
def get_performance_comparison_candidates(instance: Instance):
    """The performance reports a comparison can name with ``?name=``.

    Listed from the active report's own directory rather than the local data
    directory: a remote report's siblings are the other reports synced from its
    host, and a report opened by path has whatever sits beside it.

    ``directory`` names that directory, so the client can tell picks made against
    one listing from another listing whose reports happen to share their names.
    ``reports`` is null when the directory cannot be listed: that says nothing
    about which reports it holds, but ``directory`` still settles whether picks
    made elsewhere are read from here.
    """
    if not instance.performance_path:
        raise PerformanceReportNotLoadedException()

    # The same parent `_apply_requested_performance_name` resolves `?name=` against.
    # The two must stay in step, or a listed report is read from somewhere else.
    parent = Path(instance.performance_path).parent

    listing: Dict[str, Any] = {"directory": str(parent), "reports": None}

    try:
        # `os.path.isdir` answers False for a sibling it cannot stat, such as a
        # symlink into an unreadable directory, where `Path.is_dir()` would raise.
        directory_names = [
            entry.name
            for entry in parent.iterdir()
            if os.path.isdir(entry)
            and not entry.name.startswith(".")
            and _is_addressable_by_name(entry.name)
        ]
    except OSError:
        # A synced host directory can go away underneath an open report, and a
        # parent can be searchable but unreadable, so `?name=` may still read
        # from it. An empty list would read as "no siblings" and clear every pick.
        logger.warning("Unable to list performance reports beside %s", parent)
    else:
        listing["reports"] = _performance_report_rows(parent, directory_names, [])

    return Response(orjson.dumps(listing), mimetype="application/json")


@api.route("/performance/device-log", methods=["GET"])
@with_instance
def get_performance_data(instance: Instance):
    try:
        # Only ever the first N rows, so the parse can stop there too.
        with DeviceLogProfilerQueries(instance, max_rows=DEVICE_LOG_ROW_LIMIT) as csv:
            result = csv.get_all_entries(as_dict=True, limit=DEVICE_LOG_ROW_LIMIT)
    except DataFormatError as error:
        return response_unprocessable_entity(str(error))

    return Response(orjson.dumps(result), mimetype="application/json")


@api.route("/performance/perf-results", methods=["GET"])
@with_instance
def get_profiler_performance_data(instance: Instance):
    with OpsPerformanceQueries(instance) as csv:
        # result = csv.query_by_op_code(op_code="(torch) contiguous", as_dict=True)
        result = csv.get_all_entries(as_dict=True, limit=100)
        return Response(orjson.dumps(result), mimetype="application/json")


@api.route("/performance/<performance_name>", methods=["DELETE"])
@with_instance
@local_only
@refuse_in_direct_report_mode
def delete_performance_report(performance_name, instance: Instance):
    if not performance_name:
        return response_bad_request("Report name is required.")

    try:
        path = _report_directory_to_delete(_PERFORMANCE_UPLOADS, performance_name)
    except (TypeError, ValueError):
        return response_bad_request(f"Invalid report name: {performance_name}")

    if (
        instance.active_report
        and instance.active_report.performance_name == performance_name
    ):
        instance_id = request.args.get("instanceId")
        update_instance(instance_id=instance_id, performance_name="")

    if path.exists() and path.is_dir():
        remove_performance_report(path, current_app.config)
    else:
        return response_not_found(f"Report does not exist: {path}")

    return Response(
        status=HTTPStatus.NO_CONTENT, response=f"Report deleted successfully: {path}"
    )


def _apply_requested_performance_name(instance: Instance) -> None:
    """Point the instance at the ``?name=`` report for the duration of the request.

    Lets the comparison selector read a sibling report without re-mounting. The
    name is the synced folder name the listing handed the client — including any
    ``_rank<N>`` qualifier — so it is resolved as given rather than guessed at: a
    rank fallback here could answer with a different rank's numbers.

    Every route that honours ``?name=`` comes through here, so the query value is
    collapsed to a single segment once rather than trusted at each caller.
    ``get_performance_comparison_candidates`` lists the same parent directory, so
    the names the selector offers are the ones resolved here.
    """
    name = request.args.get("name", None)
    if not name or current_app.config["SERVER_MODE"]:
        return
    if not instance.performance_path:
        raise PerformanceReportNotLoadedException()

    try:
        requested_name = sanitise_path_segment(name)
    except (TypeError, ValueError):
        logger.warning("Ignoring unusable performance report name: %r", name)
        return

    instance.performance_path = str(
        Path(instance.performance_path).parent / requested_name
    )
    logger.info(f"Performance path set to {instance.performance_path}")


@api.route("/performance/perf-results/raw", methods=["GET"])
@with_instance
def get_performance_results_data_raw(instance: Instance):
    content = OpsPerformanceQueries.get_raw_csv(instance)
    return Response(
        content,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=op_perf_results.csv"},
    )


@api.route("/performance/perf-results/report", methods=["GET"])
@with_instance
def get_performance_results_report(instance: Instance):
    start_signpost = request.args.get("start_signpost", None)
    end_signpost = request.args.get("end_signpost", None)
    print_signposts = str_to_bool(request.args.get("print_signposts", "true"))
    hide_host_ops = str_to_bool(request.args.get("hide_host_ops", "true"))
    merge_devices = str_to_bool(request.args.get("merge_devices", "true"))
    tracing_mode = str_to_bool(request.args.get("tracing_mode", "false"))
    group_by = request.args.get("group_by", None)
    # Each value is its own cache key, so an unchecked one costs a build and an
    # entry in the shared cache per request (#2333).
    if group_by is not None and group_by not in {g.value for g in StackedGroupBy}:
        return response_bad_request(
            "group_by must be one of: " + ", ".join(g.value for g in StackedGroupBy)
        )

    if not instance.performance_path:
        raise PerformanceReportNotLoadedException()

    _apply_requested_performance_name(instance)

    cache_directory = performance_report_cache_directory(current_app.config)
    max_bytes = performance_report_cache_max_bytes(current_app.config)
    options = dict(
        start_signpost=start_signpost,
        print_signposts=print_signposts,
        end_signpost=end_signpost,
        hide_host_ops=hide_host_ops,
        merge_devices=merge_devices,
        tracing_mode=tracing_mode,
        group_by=group_by,
        # What the frontend links every device's row of an operation through
        # while devices are unmerged (#2177); only a merged report can carry it.
        device_row_ids=merge_devices,
        # Read once, for the key a cached copy is checked against and the build alike.
        log_architecture=DeviceLogProfilerQueries.perf_report_architecture(instance),
    )

    def _report() -> ReportFrame:
        return OpsPerformanceReportQueries.generate_report_frame(
            instance, cache_directory, max_bytes=max_bytes, **options
        )

    refused = not_acceptable()
    if refused is not None:
        return refused

    try:
        unchanged = not_modified(
            OpsPerformanceReportQueries.report_entry_key(instance, **options)
        )
        if unchanged is not None:
            return unchanged
        return report_response(_report(), cache_directory, _report, max_bytes=max_bytes)
    except InvalidSignpostRange as error:
        return response_bad_request(str(error))
    except DataFormatError as error:
        return response_unprocessable_entity(str(error))
    except PerformanceReportBuildFailed as error:
        return response_internal_server_error(str(error))


@api.route("/performance/counters/<perf_id>", methods=["GET"])
@with_instance
@timer
def get_performance_counters(perf_id, instance: Instance):
    """One performance row's hardware counters, every label, with the model's FPU
    figure beside them; the table's rows carry only a headline subset (#2330). Its
    stalls per thread come with them, beside its CB waits (#2372)."""
    if not instance.performance_path:
        raise PerformanceReportNotLoadedException()

    _apply_requested_performance_name(instance)

    try:
        row_id = int(perf_id)
    except ValueError:
        return response_bad_request("Invalid performance row id.")
    position = row_id - REPORT_ROW_ID_OFFSET

    try:
        path = OpsPerformanceQueries.get_local_ops_perf_file_path(instance)
        with open_perf_csv(path) as csv_file:
            header, row = hardware_counters.read_row(csv_file, position)
    except FileNotFoundError:
        return response_not_found("No performance results file found.")
    except DataFormatError as error:
        return response_unprocessable_entity(str(error))

    if row is None:
        return response_not_found(f"No performance row {row_id}.")

    counter_header = hardware_counters.discover(header)
    counters = hardware_counters.operation_counters(
        row,
        counter_header,
        DeviceLogProfilerQueries.architecture(instance),
    )
    stalls = pipeline_stalls.operation_stalls(
        row,
        counter_header.row_reader(row),
        counter_header,
        lambda: OpsPerformanceReportQueries.sum_profiled_or_false_if_unreadable(path),
    )
    return Response(
        orjson.dumps({"perf_id": row_id, **counters, "stalls": stalls}),
        mimetype="application/json",
    )


# this is no longer used atm. keeping for now until confirmed "not needed"
@api.route("/performance/device-log/raw", methods=["GET"])
@with_instance
def get_performance_data_raw(instance: Instance):
    if not instance.performance_path:
        raise PerformanceReportNotLoadedException()

    _apply_requested_performance_name(instance)

    content = DeviceLogProfilerQueries.get_raw_csv(instance)

    return Response(
        content,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=profile_log_device.csv"},
    )


@api.route("/performance/device-log/meta", methods=["GET"])
@with_instance
def get_performance_device_meta(instance: Instance):
    if not instance.performance_path:
        raise PerformanceReportNotLoadedException()

    _apply_requested_performance_name(instance)

    try:
        meta = DeviceLogProfilerQueries.read_device_meta(instance)
    except PerformanceReportFilesNotFoundException:
        # Deleted since the report was loaded: the same 404 as the other routes.
        raise
    except Exception:
        # Logged, not returned: an OS error names the device log's absolute path.
        logger.exception("Failed to parse device meta")
        return response_internal_server_error("Failed to read the device log metadata.")

    if meta is None:
        return response_not_found()
    return jsonify(meta._asdict())


# Most a performance report's NPE manifest may hold under SERVER_MODE, which parses it
# whole: tt-npe writes 75 to 160 bytes per traced op, so this holds over 26,000 ops.
MAX_HOSTED_NPE_MANIFEST_BYTES = 4 * 1024 * 1024


def _hosted_npe_trace_cap() -> Optional[int]:
    """The most JSON an NPE trace may hold here, or None where traces aren't capped."""
    if not current_app.config["SERVER_MODE"]:
        return None
    return current_app.config["MAX_NPE_TRACE_BYTES"]


def _hosted_npe_manifest_cap() -> Optional[int]:
    """The most an NPE manifest may hold here, or None where manifests aren't capped."""
    if not current_app.config["SERVER_MODE"]:
        return None
    return MAX_HOSTED_NPE_MANIFEST_BYTES


def _too_large_to_open_here_message(refused: str, to_open: str) -> str:
    return (
        f"{refused}, the most this server opens. Open {to_open} in a local install of "
        "TT-NN Visualizer instead."
    )


def _too_large_to_open_here(refused: str, to_open: str) -> Tuple[Response, HTTPStatus]:
    return error_response(
        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        _too_large_to_open_here_message(refused, to_open),
    )


def _refused_npe_trace(refusal: TraceRefused) -> Tuple[Response, HTTPStatus]:
    logger.warning("Refused an NPE trace: %s", refusal)
    if isinstance(refusal, TraceTooLarge):
        held = (
            f"is a compressed file of more than {refusal.max_bytes:,} bytes"
            if refusal.compressed
            else f"holds more than {refusal.max_bytes:,} bytes of JSON"
        )
        return _too_large_to_open_here(f"The NPE trace {held}", "it")
    if isinstance(refusal, TraceChanged):
        return response_unprocessable_entity(
            "The NPE trace changed while it was read. Open it again."
        )
    if isinstance(refusal, TraceSizeUnknown):
        return response_unprocessable_entity(
            "The NPE trace can't be opened: a .zst trace must be "
            f"{TraceSizeUnknown.REQUIRED}, and this one either isn't zstd-compressed "
            "or has a frame that doesn't."
        )
    return response_unprocessable_entity("The NPE trace can't be opened.")


@api.route("/performance/npe/manifest", methods=["GET"])
@with_instance
def get_npe_manifest(instance: Instance):
    try:
        content = NPEQueries.get_npe_manifest(instance, _hosted_npe_manifest_cap())
    except FileNotFoundError:
        return jsonify([])
    except NPEManifestTooLarge as refusal:
        logger.warning("Refused an NPE manifest: %s", refusal)
        return _too_large_to_open_here(
            f"The NPE manifest is larger than {refusal.max_bytes:,} bytes",
            "the report",
        )

    return Response(orjson.dumps(content), mimetype="application/json")


_NPE_TRACE_FILENAME_REFUSAL = "The filename must name an NPE trace file."


@api.route("/performance/npe/timeline", methods=["GET"])
@with_instance
def get_npe_timeline(instance: Instance):
    filename = request.args.get("filename", default=None)

    if not filename:
        return Response(orjson.dumps({}), mimetype="application/json")

    filename = Path(filename).name
    if filename in ("", ".."):
        return response_bad_request(_NPE_TRACE_FILENAME_REFUSAL)

    try:
        content = NPEQueries.get_npe_timeline(
            instance, filename=filename, max_bytes=_hosted_npe_trace_cap()
        )
    except FileNotFoundError:
        return Response(orjson.dumps({}), mimetype="application/json")
    except IsADirectoryError:
        return response_bad_request(_NPE_TRACE_FILENAME_REFUSAL)
    except TraceRefused as refusal:
        return _refused_npe_trace(refusal)
    except zstd.Error as error:
        logger.error("Error reading NPE file: %s", error)
        return response_unprocessable_entity()

    return Response(content, mimetype="application/json", headers=_NOSNIFF_HEADERS)


@api.route("/performance/device-log/zone/<zone>", methods=["GET"])
@with_instance
def get_zone_statistics(zone, instance: Instance):
    try:
        # `stream`, not `max_rows`: the filter has to see every row to know
        # what matched, but it walks them in chunks instead of holding the
        # whole ~288 MB capture to answer with 100 rows.
        with DeviceLogProfilerQueries(instance, stream=True) as csv:
            # One past the cap, so a truncated answer can be told from a whole one.
            rows = csv.query_zone_statistics(
                zone_name=zone, as_dict=True, limit=DEVICE_LOG_ROW_LIMIT + 1
            )
    except DataFormatError as error:
        return response_unprocessable_entity(str(error))

    truncated = len(rows) > DEVICE_LOG_ROW_LIMIT
    payload = {
        "zone": zone,
        "rows": rows[:DEVICE_LOG_ROW_LIMIT],
        "truncated": truncated,
    }
    return Response(orjson.dumps(payload), mimetype="application/json")


@api.route("/devices", methods=["GET"])
@with_instance
def get_devices(instance: Instance):
    rank = _rank_query_param()
    with DatabaseQueries(instance) as db:
        rejected = _reject_nonzero_rank_on_legacy_db(db, rank)
        if rejected is not None:
            return rejected
        devices = list(db.query_devices(db.merge_rank_filter("devices", None, rank)))
        return Response(
            orjson.dumps(serialize_devices(devices)),
            mimetype="application/json",
        )


def _created_report_root(paths: List[Path], target_directory: Path) -> Path:
    """The report folder a folder upload created under *target_directory*.

    Taken from the destination `construct_dest_path` chose, never from the payload:
    under `SERVER_MODE` it carries the timestamp prefix the client's name lacks.
    """
    return target_directory / paths[0].relative_to(target_directory).parts[0]


@api.route("/local/upload/profiler", methods=["POST"])
@hosted_instance_owner_required
@hosted_upload_space_required
def create_profiler_files():
    files = request.files.getlist("files")
    folder_name = request.form.get(
        "folderName"
    )  # Optional folder name - Used for Safari compatibility
    profiler_directory = _upload_directory(_PROFILER_UPLOADS)

    if not validate_files(files, {"db.sqlite"}, folder_name=folder_name):
        return StatusMessage(
            status=ConnectionTestStates.FAILED,
            message="Invalid project directory.",
        ).model_dump()

    if not profiler_directory.exists():
        profiler_directory.mkdir(parents=True, exist_ok=True)

    parent_folder_name = resolve_parent_folder_name(files, folder_name)

    logger.info(f"Writing report files to {profiler_directory}/{parent_folder_name}")

    try:
        paths = save_uploaded_files(files, profiler_directory, parent_folder_name)
    except DataFormatError as error:
        return _refused_upload_response(error)

    report_dir = _created_report_root(paths, profiler_directory)
    # Only the database at the top of the report folder counts. With an explicit
    # `folderName` the depth check in `validate_files` is skipped, so a part named
    # `<anything>/db.sqlite` would otherwise make that sub-folder's name, which the
    # client chose, the one the hosted listing derives from `profiler_paths`.
    profiler_path = report_dir / "db.sqlite"
    if profiler_path not in paths:
        discard_uploaded_files(paths, report_dir)
        return response_unprocessable_entity(
            "The memory report's db.sqlite must be at the top of its folder."
        )

    if current_app.config["SERVER_MODE"]:
        refused = _uploaded_graph_refusal(profiler_path, paths)
        if refused is not None:
            discard_uploaded_files(paths, report_dir)
            return refused

    # The stored name must be the folder actually created, timestamp prefix and
    # all: a local update that leaves this report out rebuilds `profiler_path` from
    # it, and the hosted listing and `PUT /instance` check names, not paths.
    _attach_upload(
        paths,
        report_dir,
        profiler_name=report_dir.name,
        profiler_location=ReportLocation.LOCAL.value,
        clear_remote=True,
        profiler_path=str(profiler_path),
    )

    if pick_profiler_config_paths(report_dir):
        report_name = read_profiler_report_name(report_dir)
    else:
        report_name = report_dir.name

    if current_app.config["SERVER_MODE"]:
        _record_hosted_upload(_PROFILER_UPLOADS, report_dir)

    return {
        "path": report_dir.name,
        "reportName": report_name,
    }


@api.route("/local/upload/performance", methods=["POST"])
@hosted_instance_owner_required
@hosted_upload_space_required
def create_performance_files():
    files = request.files.getlist("files")
    folder_name = request.form.get("folderName")  # Optional folder name

    if not validate_files(
        files,
        PERFORMANCE_REPORT_REQUIRED_FILES,
        pattern=PERFORMANCE_OPS_PERF_PREFIX,
        folder_name=folder_name,
    ):
        return StatusMessage(
            status=ConnectionTestStates.FAILED,
            message="Invalid project directory.",
        ).model_dump()

    target_directory = _upload_directory(_PERFORMANCE_UPLOADS)

    if not target_directory.exists():
        target_directory.mkdir(parents=True, exist_ok=True)

    parent_folder_name = resolve_parent_folder_name(files, folder_name)

    logger.info(f"Saving performance report files {parent_folder_name}")

    try:
        paths = save_uploaded_files(
            files,
            target_directory,
            parent_folder_name,
        )
    except DataFormatError as error:
        return _refused_upload_response(error)

    # Take the report root from the destination we chose, not from anything in
    # the payload. Two things make a payload scan wrong here:
    #
    # - `save_uploaded_files` returns paths in multipart order and
    #   `construct_dest_path` preserves sub-paths for folder uploads, so
    #   `paths[0].parent` binds to `npe_viz/` whenever one of its files leads
    #   the body, and browser `FileList` ordering is not specified.
    # - Scanning for the device log instead is no safer: `validate_files` skips
    #   its depth check when `folderName` is supplied, so a part named
    #   `<anything>/profile_log_device.csv` lands the log a level deeper and
    #   makes the final segment caller-chosen. That segment is the hosted
    #   session scoping key in `get_performance_data_list`, so it must stay
    #   server-derived.
    #
    # The stored name is that folder's, timestamp prefix and all, so it agrees
    # with `performance_path`: a local update that leaves this report out
    # rebuilds the path from the name.
    report_root = _created_report_root(paths, target_directory)
    performance_path = str(report_root)

    _attach_upload(
        paths,
        report_root,
        performance_name=report_root.name,
        performance_location=ReportLocation.LOCAL.value,
        clear_remote=True,
        performance_path=performance_path,
    )

    if current_app.config["SERVER_MODE"]:
        _record_hosted_upload(_PERFORMANCE_UPLOADS, report_root)

    return StatusMessage(
        status=ConnectionTestStates.OK, message="Success."
    ).model_dump()


@api.route("/local/upload/npe", methods=["POST"])
@hosted_instance_owner_required
@hosted_upload_space_required
def create_npe_files():
    files = request.files.getlist("files")

    for file in files:
        if not file.filename.endswith(NPE_UPLOAD_EXTENSIONS):
            return StatusMessage(
                status=ConnectionTestStates.FAILED,
                message=(
                    "NPE requires a valid "
                    f"{', '.join(NPE_UPLOAD_EXTENSIONS[:-1])} or "
                    f"{NPE_UPLOAD_EXTENSIONS[-1]} file"
                ),
            ).model_dump()

    npe_name = extract_uploaded_name(files)
    target_directory = _upload_directory(_NPE_UPLOADS)
    target_directory.mkdir(parents=True, exist_ok=True)

    try:
        paths = save_uploaded_files(files, target_directory)
    except DataFormatError as error:
        return _refused_upload_response(error)

    max_trace_bytes = _hosted_npe_trace_cap()
    if max_trace_bytes is not None:
        try:
            for path in paths:
                check_trace_size(path, max_trace_bytes)
        except TraceRefused as refusal:
            discard_uploaded_files(paths)
            return _refused_npe_trace(refusal)

    npe_path = str(paths[0])
    # A single trace in the shared NPE folder: no report folder of its own to remove.
    _attach_upload(
        paths,
        None,
        npe_name=npe_name,
        npe_location=ReportLocation.LOCAL.value,
        clear_remote=True,
        npe_path=npe_path,
    )

    if current_app.config["SERVER_MODE"]:
        # No hosted NPE listing or selection reads this yet, so it scopes nothing.
        _record_hosted_upload(_NPE_UPLOADS, paths[0])

    return StatusMessage(status=ConnectionTestStates.OK, message="Success").model_dump()


@api.route("/remote/profiler-reports", methods=["POST"])
@local_only
def list_remote_reports_profiler():
    return _respond_remote_report_list(
        get_remote_profiler_folders, "PROFILER_DIRECTORY_NAME"
    )


@api.route("/remote/performance-reports", methods=["POST"])
@local_only
def list_remote_reports_performance():
    return _respond_remote_report_list(
        get_remote_performance_folders, "PERFORMANCE_DIRECTORY_NAME"
    )


@api.route("/remote/local-profiler-reports", methods=["POST"])
@local_only
def list_local_remote_reports_profiler():
    """List memory reports already synced under REMOTE_DATA_DIRECTORY/<host>/ (no SSH)."""
    return _respond_local_synced_folders(
        list_local_synced_profiler_folders,
        "PROFILER_DIRECTORY_NAME",
    )


@api.route("/remote/local-performance-reports", methods=["POST"])
@local_only
def list_local_remote_reports_performance():
    """List performance reports already synced under REMOTE_DATA_DIRECTORY/<host>/ (no SSH)."""
    return _respond_local_synced_folders(
        list_local_synced_performance_folders,
        "PERFORMANCE_DIRECTORY_NAME",
    )


_RUN_FINGERPRINT_BY_DIRECTORY_KEY: Dict[str, Callable[[Path], Optional[str]]] = {
    "PROFILER_DIRECTORY_NAME": profiler_run_fingerprint,
    "PERFORMANCE_DIRECTORY_NAME": performance_run_fingerprint,
}


def _synced_report_path(
    folder: RemoteReportFolder, host: str, directory_config_key: str
) -> Optional[Path]:
    # The listing already carries the segment sync writes. Re-deriving it here
    # would let a rank's row describe whichever rank was downloaded into that folder.
    if not folder.syncedName:
        return None
    return local_synced_report_path(
        Path(current_app.config["REMOTE_DATA_DIRECTORY"]),
        host,
        current_app.config[directory_config_key],
        folder.syncedName,
    )


def _annotate_run_fingerprint(
    folder: RemoteReportFolder, host: str, directory_config_key: str
) -> None:
    """Fingerprint the local synced copy, the run a picker row would open."""
    local_path = _synced_report_path(folder, host, directory_config_key)
    folder.runFingerprint = (
        _RUN_FINGERPRINT_BY_DIRECTORY_KEY[directory_config_key](local_path)
        if local_path is not None and local_path.is_dir()
        else None
    )


def _annotate_synced_copy(
    folder: RemoteReportFolder,
    connection: RemoteConnection,
    directory_config_key: str,
    *,
    qualify_rank: bool = False,
) -> None:
    """Describe the copy a sync just wrote. The payload's ``syncedName`` is not
    trusted, as in ``_safe_report_folder_name``: it is recomputed from the remote
    path the way the sync derived its destination, so it names that folder."""
    folder.syncedName = folder_segment_from_remote_path(
        folder.remotePath, qualify_rank=qualify_rank
    )
    _annotate_run_fingerprint(folder, connection.host, directory_config_key)


def _annotate_last_synced(
    folders: List[RemoteReportFolder], host: str, directory_config_key: str
) -> None:
    for rf in folders:
        local_path = _synced_report_path(rf, host, directory_config_key)
        if local_path is None:
            continue
        logger.debug("Checking last synced for %s", rf.syncedName)
        rf.lastSynced = read_last_synced_file(str(local_path))
        if not rf.lastSynced:
            logger.debug("%s not yet synced", rf.syncedName)
        _annotate_run_fingerprint(rf, host, directory_config_key)


def _validated_remote_connection(connection_data: Any) -> RemoteConnection:
    """Parse a request body's connection, refusing an unusable one as a 400.

    A rejected host, username or report path is user input, not a server fault,
    and the value can arrive from the client's own stored connections, so every
    ``/api/remote`` route needs the same answer rather than a 500.
    """
    try:
        return RemoteConnection.model_validate(connection_data, strict=False)
    except ValidationError as validation_error:
        raise InvalidRequestPayload("Invalid connection data") from validation_error


def _validated_remote_report_folder(folder_data: Any) -> RemoteReportFolder:
    """As ``_validated_remote_connection``, for a report folder in a request body."""
    try:
        return RemoteReportFolder.model_validate(folder_data, strict=False)
    except ValidationError as validation_error:
        raise InvalidRequestPayload("Invalid report data") from validation_error


def _respond_remote_report_list(fetch_fn, directory_config_key: str):
    connection_data = request.get_json()

    if not connection_data:
        return response_bad_request("Missing connection data")

    connection = _validated_remote_connection(connection_data)

    try:
        remote_folders: List[RemoteReportFolder] = fetch_fn(connection)
        if not remote_folders:
            return Response(status=HTTPStatus.NO_CONTENT)

        _annotate_last_synced(remote_folders, connection.host, directory_config_key)

        return Response(
            orjson.dumps([folder.model_dump() for folder in remote_folders]),
            mimetype="application/json",
        )
    except RemoteConnectionException as e:
        return error_response(e.http_status, e.message)


def _respond_local_synced_folders(list_fn, directory_config_key: str):
    connection_data = request.get_json()

    if not connection_data:
        return response_bad_request("Missing connection data")

    connection = _validated_remote_connection(connection_data)

    folders = list_fn(
        connection,
        Path(current_app.config["REMOTE_DATA_DIRECTORY"]),
        current_app.config[directory_config_key],
    )
    if not folders:
        return Response(status=HTTPStatus.NO_CONTENT)

    return Response(
        orjson.dumps([folder.model_dump() for folder in folders]),
        mimetype="application/json",
    )


def _hosted_descriptor_cap() -> Optional[int]:
    """The most a cluster or mesh descriptor may hold here, or None where it isn't
    capped."""
    if not current_app.config["SERVER_MODE"]:
        return None
    return descriptor_yaml.MAX_HOSTED_DESCRIPTOR_BYTES


def _descriptor_too_large(
    kind: str, path: Path, refusal: DescriptorTooLarge
) -> Tuple[Response, HTTPStatus]:
    logger.warning("Refused %s descriptor %s: %s", kind, path, refusal)
    return _too_large_to_open_here(
        f"The {kind} descriptor is larger than {refusal.max_bytes:,} bytes",
        "the report",
    )


@api.route("/cluster-descriptor", methods=["GET"])
@with_instance
def get_cluster_descriptor(instance: Instance):
    if not instance.profiler_path:
        return response_not_found("cluster_descriptor.yaml not found")

    report_dir = Path(instance.profiler_path).parent
    logical_rank = _rank_query_param()

    path, err = pick_cluster_descriptor_path(report_dir, logical_rank)
    if err == "rank_out_of_range":
        return response_bad_request(
            f"Invalid rank for this report: {logical_rank}. "
            "Rank must be within the world size for this report's cluster descriptor files."
        )
    if err == "missing_rank_file":
        return response_not_found(
            f"No cluster descriptor file for rank {logical_rank}."
        )
    if path is None:
        return response_not_found("cluster_descriptor.yaml not found")

    try:
        cluster_desc = load_descriptor(path, _hosted_descriptor_cap())
        # Chip unique ids are 64-bit; the browser would round them on parse. #1950
        return jsonify(stringify_chip_unique_ids(cluster_desc)), HTTPStatus.OK

    # A YAML error's mark and an OS error both quote the file's absolute path, so the
    # detail stays in the log rather than reaching a hosted caller (ITSEC-595).
    except yaml.YAMLError:
        logger.warning("Failed to parse cluster descriptor %s", path, exc_info=True)
        return response_bad_request("Failed to parse the cluster descriptor.")

    except DescriptorTooLarge as refusal:
        return _descriptor_too_large("cluster", path, refusal)

    except Exception:
        logger.exception("Failed to read cluster descriptor %s", path)
        return response_internal_server_error("Failed to read the cluster descriptor.")


@api.route("/mesh-descriptor", methods=["GET"])
@with_instance
def get_mesh_descriptor(instance: Instance):
    if not instance.profiler_path:
        return response_not_found(
            "physical_chip_mesh_coordinate_mapping.yaml not found"
        )

    report_dir = Path(instance.profiler_path).parent
    logical_rank = _rank_query_param()

    path, err = pick_mesh_descriptor_path(report_dir, logical_rank)
    if err == "rank_out_of_range":
        return response_bad_request(
            f"Invalid rank for this report: {logical_rank}. "
            "Rank must be within the world size for this report's mesh descriptor files."
        )
    if err == "missing_rank_file":
        return response_not_found(f"No mesh descriptor file for rank {logical_rank}.")
    if path is None:
        return response_not_found(
            "physical_chip_mesh_coordinate_mapping.yaml not found"
        )

    try:
        # Mesh-descriptor files in some multi-host reports are emitted as a
        # multi-document YAML stream (one ``chips:`` block per rank). The
        # legacy single-doc shape is still common, so preserve it; expose
        # multi-doc files under a ``docs`` envelope so the FE can pick the
        # block that matches the requested rank.
        docs = [
            doc
            for doc in load_descriptor_documents(path, _hosted_descriptor_cap())
            if isinstance(doc, dict)
        ]
        if not docs:
            # Keep the single-doc contract stable so the FE doesn't have to
            # special-case an empty-payload shape.
            return jsonify({"chips": {}})
        if len(docs) == 1:
            return jsonify(docs[0])
        return jsonify({"docs": docs})
    # The YAML error's mark quotes the file's absolute path; see the cluster descriptor.
    except yaml.YAMLError:
        logger.warning("Failed to parse mesh descriptor %s", path, exc_info=True)
        return response_bad_request("Failed to parse the mesh descriptor.")
    except DescriptorTooLarge as refusal:
        return _descriptor_too_large("mesh", path, refusal)


# Why a table rather than a guard per state: this is the only place that reads
# `RemoteSearchRootState`, so a state added without copy has nothing forcing the
# second edit. Looking the copy up means that omission raises here, where the
# state arrived, instead of falling through to the "no reports found" warning —
# which is the exact mis-description `NOT_A_DIRECTORY` was added to stop.
_FAILURE_COPY_BY_ROOT_STATE = {
    RemoteSearchRootState.MISSING: (
        "{subject} directory does not exist or cannot be accessed"
    ),
    RemoteSearchRootState.NOT_A_DIRECTORY: "{subject} path is not a directory",
    RemoteSearchRootState.UNKNOWN: (
        "{subject} directory could not be checked because the search did not complete"
    ),
}


def _report_search_status(
    label: str,
    outcome: RemoteReportPathOutcome,
    *,
    in_rank_subdirectories: bool = False,
) -> StatusMessage:
    """The one connection-test line a configured report path earns.

    The path check and the report search answer halves of the same question, so
    they report as a single result per report kind — including when that result
    is a failure, which is why the copy for all four outcomes lives here rather
    than half of it being raised from the search.

    ``label`` is lower case for the count line ("Found 3 memory reports") and
    capitalised for the rest, so a user reading a failure sees the same noun as
    the form field they have to correct.
    """
    subject = label.capitalize()

    if outcome.error_message:
        return connection_status(
            ConnectionTestStates.FAILED.value,
            outcome.error_message,
            outcome.error_detail,
            reason=outcome.error_reason,
        )

    if outcome.root_state is not RemoteSearchRootState.PRESENT:
        return connection_status(
            ConnectionTestStates.FAILED.value,
            _FAILURE_COPY_BY_ROOT_STATE[outcome.root_state].format(subject=subject),
            # Only a root the search settled is the path's fault; one that never
            # settled says nothing about it, so it is left unclassified.
            reason=(
                None
                if outcome.root_state is RemoteSearchRootState.UNKNOWN
                else RemoteConnectionFailureReason.REPORT_PATH_FAILED
            ),
        )

    count = outcome.report_count
    if count:
        plural = "report" if count == 1 else "reports"
        location = " in per-rank subdirectories" if in_rank_subdirectories else ""
        return StatusMessage(
            status=ConnectionTestStates.OK.value,
            message=f"Found {count} {label} {plural}{location}",
        )

    # Naming the expected layout turns the most likely misconfiguration
    # (pointing at the parent of the per-rank folders) into a self-diagnosing
    # warning.
    hint = (
        f" (multihost is enabled, so reports are expected at "
        f"{MULTIHOST_REPORT_LAYOUT_HINT}/<report> under this path)"
        if in_rank_subdirectories
        else ""
    )
    return StatusMessage(
        status=ConnectionTestStates.WARNING.value,
        message=f"{subject} path exists but no reports found{hint}",
    )


@api.route("/remote/ssh-config-hosts", methods=["GET"])
@local_only
def list_remote_ssh_config_hosts():
    """List concrete Host aliases from the local user's ~/.ssh/config."""
    return jsonify(load_ssh_config_hosts().model_dump(exclude_none=True))


def _validated_host_key_target(payload) -> HostKeyTarget:
    """Validate a host-key request body, or answer 400 through the app handler.

    Deliberately not ``RemoteConnection``: that requires ``profilerPath``, which a
    connection configured with only a performance path leaves empty, and no report
    path bears on a host key.
    """
    try:
        return HostKeyTarget.model_validate(payload)
    except ValidationError as validation_error:
        raise InvalidRequestPayload(
            "A host key request requires a host and a port in range"
        ) from validation_error


@api.route("/remote/host-key", methods=["POST"])
@local_only
def read_remote_host_key():
    """Report what ``~/.ssh/known_hosts`` knows about a host, and what it offers.

    ``@local_only`` because the paired trust endpoint writes to the server's own
    ``known_hosts``; exposing either under ``SERVER_MODE`` would let an
    unauthenticated caller pin arbitrary keys and poison every other user of that
    machine. This half only reads, but it names local SSH config and so is gated with
    it. POST rather than GET because the body carries ``identityFile``, a local key
    path that has no business in a query string.

    An SSH config value naming the target that is not UTF-8, or a known-hosts list
    that cannot be split into its files, answers 422, through the app's
    ``UnreadableSshConfigValue`` handler.
    """
    if not request.json:
        return response_bad_request("Missing host key target")

    target = _validated_host_key_target(request.json)
    resolved = resolve_ssh_target(target)
    existing = search_known_hosts(resolved.entry_name, resolved.known_hosts_files)

    def offer_response(issue, offers=(), known_hosts_entry=None, scan_failed=False):
        return jsonify(
            HostKeyOfferResponse(
                **resolved.wire_fields,
                issue=issue,
                knownHostsEntry=known_hosts_entry,
                scanFailed=scan_failed,
                offers=list(offers),
            ).model_dump()
        )

    # Scanned before the branch below so a key already recorded can be recognised by
    # its material rather than by the mere presence of an entry — a host that has
    # rotated to an additional key type is known, not changed.
    offers = (
        []
        if resolved.is_proxied
        else scan_host_keys(resolved.scan_host, resolved.scan_port)
    )
    offered_lines = [offer.line for offer in offers]

    # Answered before the branch below because a revoked key is neither of the cases it
    # knows about: it must never be offered for trust, and calling it CHANGED would hand
    # the user `ssh-keygen -R`, which deletes the very revocation protecting them.
    if existing.revokes_any(offered_lines):
        return offer_response(
            HostKeyIssue.REVOKED, known_hosts_entry=existing.revoked_location
        )

    if existing:
        if not offers:
            # An unreachable host, a DNS failure and a timeout all scan as zero keys, so
            # calling this CHANGED would report a possible interception every time a
            # known host happens to be down — crying wolf on the one warning that has to
            # be believed, down the same code path a real one takes.
            return offer_response(None, scan_failed=True)
        if existing.matches_any(offered_lines):
            # Already trusted, so whatever the caller saw fail was not the host key.
            return offer_response(None)
        return offer_response(HostKeyIssue.CHANGED, known_hosts_entry=existing.location)

    return offer_response(
        HostKeyIssue.UNKNOWN,
        offers=offers,
        scan_failed=not resolved.is_proxied and not offers,
    )


@api.route("/remote/host-key/trust", methods=["POST"])
@local_only
def trust_remote_host_key():
    """Append a host's currently-offered keys to ``~/.ssh/known_hosts``.

    This is trust on first use and nothing stronger: the key is fetched over the same
    unauthenticated network path as the connection itself, so what makes the decision
    meaningful is that the user made it with the fingerprint in front of them — not
    that we verified anything. Hence the two refusals below, which are the difference
    between reproducing OpenSSH's prompt and quietly disabling verification.

    An SSH config value naming the target that is not UTF-8, or a known-hosts list
    that cannot be split into its files, answers 422, as the offer does, so nothing is
    scanned or written for a host or file the config never names.
    """
    if not request.json:
        return response_bad_request("Missing host key trust request")

    try:
        trust_request = HostKeyTrustRequest.model_validate(request.json)
    except ValidationError as validation_error:
        raise InvalidRequestPayload(
            "A trust request requires a host key target and the fingerprints shown"
        ) from validation_error

    resolved = resolve_ssh_target(trust_request.target)
    if resolved.is_proxied:
        return response_unprocessable_entity(
            f"{resolved.scan_host} is reached through a jump host, so its key cannot "
            "be fetched. Connect from a terminal to review and verify the key there."
        )

    existing = search_known_hosts(resolved.entry_name, resolved.known_hosts_files)
    if existing:
        # Refused rather than replaced: an entry that differs is the changed-key case,
        # which only the user can resolve, and one that matches needs nothing.
        return response_unprocessable_entity(
            f"A host key is already recorded for {resolved.entry_name}. Remove it "
            "yourself with ssh-keygen -R if you are sure it should change.",
            detail=existing.location,
        )

    offers = scan_host_keys(resolved.scan_host, resolved.scan_port)
    if not offers:
        return response_unprocessable_entity(
            f"No host key could be fetched from {resolved.scan_host} on port "
            f"{resolved.scan_port}."
        )

    # A revocation is the one refusal that cannot be talked round: OpenSSH would reject
    # the key even once appended, so recording it would produce a host the app claims to
    # have trusted and the connection still cannot reach.
    if existing.revokes_any([offer.line for offer in offers]):
        logger.warning(
            "Host key for %s is revoked in known_hosts; refusing to trust it",
            resolved.entry_name,
        )
        return response_unprocessable_entity(
            f"The key offered by {resolved.scan_host} is marked @revoked for "
            f"{resolved.entry_name}, so OpenSSH will refuse it however it is recorded. "
            "Get a new key from whoever runs the host.",
            detail=existing.revoked_location,
        )

    # Re-scanned and compared against what the user was shown, so a key substituted
    # between the preview and the click is refused instead of silently trusted.
    offered_fingerprints = {offer.fingerprint for offer in offers}
    if offered_fingerprints != set(trust_request.fingerprints):
        logger.warning(
            "Host key for %s changed between offer and trust; refusing",
            resolved.entry_name,
        )
        return response_unprocessable_entity(
            f"The keys offered by {resolved.scan_host} changed since they were shown. "
            "Run the test again and re-check the fingerprint before trusting it."
        )

    # Re-addressed to the name OpenSSH will look up, and written to the file it will
    # read: with a HostKeyAlias or a custom UserKnownHostsFile the scanned line and the
    # default path are both wrong, and the append would silently record nothing usable.
    append_host_keys(
        [rekey_host_line(offer.line, resolved.entry_name) for offer in offers],
        resolved.write_target,
    )

    return jsonify(
        StatusMessage(
            status=ConnectionTestStates.OK,
            message=f"Trusted {len(offers)} host key(s) for {resolved.entry_name}",
        ).model_dump()
    )


@api.route("/remote/test", methods=["POST"])
@local_only
def test_remote_folder():
    connection_data = request.json

    if not connection_data:
        return response_bad_request("Missing connection data")

    connection = _validated_remote_connection(connection_data)

    logger.debug(
        "test_remote_folder request identityFile=%r, connection.identityFile=%r",
        connection_data.get("identityFile"),
        getattr(connection, "identityFile", None),
    )
    statuses = []

    def add_status(status, message, detail=None, host_key=None):
        statuses.append(connection_status(status, message, detail, host_key))

    def has_failures():
        return any(
            status.status == ConnectionTestStates.FAILED.value for status in statuses
        )

    # Test SSH Connection
    try:
        test_ssh_connection(connection)
        add_status(ConnectionTestStates.OK.value, "SSH connection established")
    except RemoteConnectionException as e:
        statuses.append(connection_status_from_exception(e))
        # A verdict on the connection answers the whole request, so it keeps its
        # own status code (422 for rejected credentials or an untrusted host key)
        # rather than being reported as one more line in a 200.
        if e.is_connection_verdict:
            return jsonify([status.model_dump() for status in statuses]), e.http_status

    # Both configured paths are checked and searched here, one SSH round trip
    # each: the search settles whether its root exists as part of the same
    # command, and every configured path earns exactly one line below whatever
    # the other path did, so the dialog can resolve the placeholder it seeded.
    if not has_failures():
        try:
            searches = check_remote_path_for_reports(connection)
        except RemoteConnectionException as e:
            # Only the connection's own verdict reaches this: a failure about a
            # single path — including a transport error raised mid-search — is
            # converted and carried back as that path's outcome instead.
            statuses.append(connection_status_from_exception(e))
            if e.is_connection_verdict:
                return (
                    jsonify([status.model_dump() for status in statuses]),
                    e.http_status,
                )
        else:
            if searches.profiler is not None:
                statuses.append(_report_search_status("memory", searches.profiler))
            if searches.performance is not None:
                statuses.append(
                    _report_search_status(
                        "performance",
                        searches.performance,
                        in_rank_subdirectories=connection.multihostPerformance,
                    )
                )

    return Response(
        orjson.dumps([status.model_dump() for status in statuses]),
        mimetype="application/json",
    )


@api.route("/remote/mlir/test", methods=["POST"])
@local_only
def test_mlir_server():
    connection_data = request.json

    if not connection_data:
        return response_bad_request("Missing connection data")

    try:
        mlir_connection = MlirServerConnection.model_validate(connection_data)
    except ValidationError:
        return response_bad_request(
            "MLIR server requires a host, username, port, and SSH port"
        )

    statuses = test_mlir_server_connection(mlir_connection)

    return Response(
        orjson.dumps([status.model_dump() for status in statuses]),
        mimetype="application/json",
    )


def _unique_mlir_name(base: str, used: set[str]) -> str:
    """Disambiguate a stored MLIR report name within a single upload batch.

    Two uploaded files can share a stem (e.g. ``model.mlir`` and ``model.pb``
    both reduce to ``model``); without this the second would silently clobber
    the first on disk and in the results list. Names collide only within a
    batch — a later upload of the same name intentionally replaces the earlier
    file so re-uploading a model refreshes it.
    """
    name = base or "model"
    counter = 2
    while name in used:
        name = f"{base} ({counter})"
        counter += 1
    return name


@api.route("/remote/mlir/upload", methods=["POST"])
@local_only
def upload_mlir_server():
    files = request.files.getlist("files")

    if not files:
        return response_bad_request("No files provided")

    try:
        mlir_connection = MlirServerConnection.model_validate(
            {
                "name": request.form.get("name", ""),
                "username": request.form.get("username", ""),
                "host": request.form.get("host", ""),
                "sshPort": request.form.get("sshPort", type=int) or 22,
                "port": request.form.get("port", type=int),
                "identityFile": request.form.get("identityFile") or None,
            }
        )
    except ValidationError:
        return response_bad_request(
            "MLIR server requires a host, username, and MLIR port"
        )

    try:
        safe_host = sanitise_remote_host_segment(mlir_connection.host)
    except ValueError:
        return response_bad_request("Invalid host")

    data_directory = current_app.config["REMOTE_DATA_DIRECTORY"]
    target_directory = (
        data_directory / safe_host / current_app.config["MLIR_DIRECTORY_NAME"]
    )
    target_directory.mkdir(parents=True, exist_ok=True)

    # Convert every uploaded file independently. One file failing to convert
    # must not abort the others, so per-file outcomes are collected and
    # returned as a list; the caller surfaces them in the results overlay and
    # picks which converted graph to make active. The active MLIR is set
    # separately via `/mlir/active` so nothing is activated until the user
    # chooses.
    existing_names = {path.stem for path in target_directory.glob("*.json")}
    used_names: set[str] = set()
    results = []
    for file in files:
        filename = file.filename or "model"
        result = upload_and_convert_mlir(mlir_connection, file.read(), filename)

        entry = {
            **result.status.model_dump(),
            "filename": Path(filename).name,
            "host": safe_host,
            "name": None,
            "graph": None,
        }

        if (
            result.status.status == ConnectionTestStates.OK.value
            and result.graphs is not None
        ):
            base_name = Path(Path(filename).name).stem
            unavailable_names = existing_names | used_names
            # Preserve intentional refresh semantics for the first upload using
            # the base name while still avoiding clobbering previously-created
            # disambiguated files (for example `model (2).json`).
            if base_name not in used_names:
                unavailable_names.discard(base_name)
            mlir_name = _unique_mlir_name(base_name, unavailable_names)
            used_names.add(mlir_name)
            # Model Explorer labels graphs with the temp remote upload path;
            # rewrite to the stored report stem before the single serialise.
            relabel_graph_ids(result.graphs, mlir_name)
            labelled_graph_json = dumps_graph_bundle(result.graphs)
            mlir_path = target_directory / f"{mlir_name}.json"
            mlir_path.write_text(labelled_graph_json, encoding="utf-8")

            entry["name"] = mlir_name
            # Embed the labelled JSON verbatim rather than re-serialising —
            # the caller renders it without a follow-up `/mlir` fetch.
            entry["graph"] = orjson.Fragment(labelled_graph_json.encode("utf-8"))

        results.append(entry)

    return Response(
        orjson.dumps({"results": results}),
        mimetype="application/json",
    )


@api.route("/mlir/active", methods=["POST"])
@with_instance
@local_only
def set_active_mlir(instance: Instance):
    """Make a previously-uploaded MLIR report the active one for this instance.

    Multi-file uploads store each converted graph as ``<name>.json`` but leave
    the instance untouched; this records the user's choice so `/mlir` serves it
    and a reload restores the same selection.
    """
    data = request.get_json(silent=True) or {}
    name = data.get("name")
    host = data.get("host")
    if not isinstance(name, str) or not name.strip():
        return response_bad_request("Missing required field: name")
    if host is not None and (not isinstance(host, str) or not host.strip()):
        return response_bad_request("Invalid host")

    # Strip any directory components — the stored report lives in the MLIR
    # directory and the name is only ever a file stem. Accepting `.json`
    # input from callers is fine: normalise to the stem before lookup.
    safe_name = Path(name.strip()).stem
    if host is None:
        mlir_path = get_mlir_path(
            safe_name,
            current_app,
            remote_connection=instance.remote_connection,
        )
    else:
        try:
            safe_host = sanitise_remote_host_segment(host)
        except ValueError:
            return response_bad_request("Invalid host")
        mlir_path = str(
            Path(current_app.config["REMOTE_DATA_DIRECTORY"])
            / safe_host
            / current_app.config["MLIR_DIRECTORY_NAME"]
            / f"{safe_name}.json"
        )

    if not mlir_path or not Path(mlir_path).exists():
        return response_not_found()

    update_instance(
        instance_id=instance.instance_id,
        mlir_name=safe_name,
        mlir_location=ReportLocation.REMOTE.value,
        mlir_path=mlir_path,
    )

    return Response(
        orjson.dumps({"name": safe_name, "host": host}),
        mimetype="application/json",
    )


@api.route("/remote/stack-trace/test", methods=["GET"])
@with_instance
def remote_stack_trace_test(instance: Instance):
    file_path, source_file_id, err = _stack_source_request_params()
    if err is not None:
        return err
    return _remote_stack_source_path_availability(instance, file_path, source_file_id)


@api.route("/remote/stack-trace/read", methods=["GET"])
@with_instance
def remote_stack_trace_read(instance: Instance):
    file_path, source_file_id, err = _stack_source_request_params()
    if err is not None:
        return err
    return _remote_stack_source_read(instance, file_path, source_file_id)


def _finalise_synced_folder(
    folder: RemoteReportFolder,
    connection: RemoteConnection,
    directory_config_key: str,
    *,
    is_profiler: bool,
    qualify_rank: bool = False,
) -> None:
    """Describe a folder a sync just wrote, for the client to put back in its list.

    ``lastModified`` is re-read because the client sent it from an older listing and
    orders its rows by it. That happens before ``lastSynced`` is stamped, so the
    refreshed time cannot be later and mark the copy outdated. A sync that
    succeeded must not fail because this follow-up read did, so a failure keeps
    the time the client sent.
    """
    try:
        folder.lastModified = read_remote_report_last_modified(
            connection, folder, is_profiler=is_profiler
        )
    except (RemoteConnectionException, subprocess.TimeoutExpired):
        logger.warning(
            "Could not re-read the modification time of %s after syncing it",
            folder.remotePath,
            exc_info=True,
        )

    folder.lastSynced = int(time.time())
    _annotate_synced_copy(
        folder, connection, directory_config_key, qualify_rank=qualify_rank
    )


@api.route("/remote/sync", methods=["POST"])
@local_only
def sync_remote_folder():
    remote_dir = current_app.config["REMOTE_DATA_DIRECTORY"]
    request_body = request.get_json()

    # Check if request_body is None or not a dictionary
    if not request_body or not isinstance(request_body, dict):
        return response_bad_request("Invalid or missing JSON data")

    profiler = request_body.get("profiler")
    performance = request_body.get("performance", None)
    instance_id = request.args.get("instanceId", None)
    connection = _validated_remote_connection(request_body.get("connection"))

    if performance:
        performance_folder = _validated_remote_report_folder(performance)
        try:
            sync_method = sync_remote_performance_folders(
                connection,
                remote_dir,
                performance=performance_folder,
                exclude_patterns=[r"/tensors(/|$)"],
                sid=instance_id,
            )

            _finalise_synced_folder(
                performance_folder,
                connection,
                "PERFORMANCE_DIRECTORY_NAME",
                is_profiler=False,
                qualify_rank=bool(connection.multihostPerformance),
            )

            response_body = performance_folder.model_dump()
            response_body["syncMethod"] = sync_method.value
            return response_body

        except RemoteConnectionException as e:
            return error_response(
                e.http_status,
                e.message,
                detail=e.detail,
                sync_method=e.sync_method or get_active_sync_method(connection).value,
            )

    remote_profiler_folder = _validated_remote_report_folder(profiler)

    try:
        sync_method = sync_remote_profiler_folders(
            connection,
            remote_profiler_folder.remotePath,
            remote_dir,
            exclude_patterns=[r"/tensors(/|$)"],
            sid=instance_id,
        )

        _finalise_synced_folder(
            remote_profiler_folder,
            connection,
            "PROFILER_DIRECTORY_NAME",
            is_profiler=True,
        )

        response_body = remote_profiler_folder.model_dump()
        response_body["syncMethod"] = sync_method.value

        return Response(
            orjson.dumps(response_body),
            mimetype="application/json",
        )

    except RemoteConnectionException as e:
        return error_response(
            e.http_status,
            e.message,
            detail=e.detail,
            sync_method=e.sync_method or get_active_sync_method(connection).value,
        )


_REPORT_NOT_SYNCED_LOCALLY = (
    "Report is not synced locally. Use Sync to download it first."
)


def _safe_report_folder_name(
    *,
    report_name: Optional[str] = None,
    remote_path: Optional[str] = None,
    qualify_rank: bool = False,
) -> Optional[str]:
    """Local folder segment under REMOTE_DATA_DIRECTORY — must match sync destinations.

    Prefer ``remote_path`` (same segment sync writes). ``reportName`` is
    display-only and is only used when ``remote_path`` is omitted. The payload's
    own ``syncedName`` is deliberately not trusted: the segment is recomputed
    here from the path and the connection, so a client cannot name the directory
    it mounts.
    """
    if remote_path is not None:
        # Explicit remotePath — never fall back to reportName (avoids mounting an
        # unrelated folder when the basename is empty / ``.`` / ``..``).
        return folder_segment_from_remote_path(remote_path, qualify_rank=qualify_rank)
    if not report_name:
        return None
    try:
        return sanitise_path_segment(report_name)
    except (TypeError, ValueError):
        return None


@api.route("/remote/use", methods=["POST"])
@local_only
def use_remote_folder():
    data = request.get_json(force=True)
    connection_data = data.get("connection")
    profiler = data.get("profiler")
    performance = data.get("performance")

    if not connection_data or not (profiler or performance):
        return response_bad_request("Missing connection or report data")

    connection = _validated_remote_connection(connection_data)

    kwargs = {
        "instance_id": request.args.get("instanceId"),
        "remote_connection": connection,
    }

    if profiler:
        remote_profiler_folder = _validated_remote_report_folder(profiler)
        profiler_name = _safe_report_folder_name(
            report_name=remote_profiler_folder.reportName,
            remote_path=remote_profiler_folder.remotePath,
        )
        if not profiler_name:
            return response_bad_request("Invalid report path")
        local_db_path = Path(get_profiler_path(profiler_name, current_app, connection))
        if not is_valid_profiler_report_dir(local_db_path.parent):
            return response_not_found(_REPORT_NOT_SYNCED_LOCALLY)
        kwargs["remote_profiler_folder"] = remote_profiler_folder
        kwargs["profiler_name"] = profiler_name
        kwargs["profiler_location"] = ReportLocation.REMOTE.value

    if performance:
        remote_performance_folder = _validated_remote_report_folder(performance)
        performance_name = _safe_report_folder_name(
            report_name=remote_performance_folder.reportName,
            remote_path=remote_performance_folder.remotePath,
            qualify_rank=bool(connection.multihostPerformance),
        )
        if not performance_name:
            return response_bad_request("Invalid report path")
        local_perf_path = Path(
            get_performance_path(performance_name, current_app, connection)
        )
        if not is_valid_performance_report_dir(local_perf_path):
            return response_not_found(_REPORT_NOT_SYNCED_LOCALLY)
        kwargs["remote_performance_folder"] = remote_performance_folder
        kwargs["performance_name"] = performance_name
        kwargs["performance_location"] = ReportLocation.REMOTE.value

    update_instance(**kwargs)

    return Response(status=HTTPStatus.OK)


@api.route("/up", methods=["GET", "HEAD"])
def health_check():
    return Response(status=HTTPStatus.OK)


_INSTANCE_PATH_KEYS = ("profiler_path", "performance_path", "npe_path", "mlir_path")


@api.route("/instance", methods=["GET"])
@with_instance
def get_instance(instance: Instance):
    # Used to gate UI functions if no report is active
    payload = instance.model_dump()
    if current_app.config["SERVER_MODE"]:
        # The SPA keys everything off the report names and locations, never these, and
        # in hosted mode they would hand any visitor the server's layout (ITSEC-595).
        payload.update(dict.fromkeys(_INSTANCE_PATH_KEYS))
    return Response(
        orjson.dumps(payload),
        mimetype="application/json",
    )


def _hosted_instance_update_refusal(
    update_data: dict, instance: Instance
) -> Optional[str]:
    """Why a hosted `PUT /instance` must be refused, or None when it may go ahead.

    The hosted UI only ever selects or clears one of the session's own local memory or
    performance reports by folder name. Anything wider lets a caller point an instance
    at another visitor's report, or at any file the server can read, and the read
    endpoints then serve it: a named report's path is computed from its name and never
    re-checked against the session. Reports the update leaves out keep their paths
    (`instances.update_existing_instance`).
    """
    if update_data.get("instance_id") not in (None, instance.instance_id):
        return "Another instance can't be updated."

    active_report = update_data.get("active_report")
    if not isinstance(active_report, dict):
        return None  # Left to the handler's own error path.

    if any(key in active_report for key in _INSTANCE_PATH_KEYS):
        return "Report paths can't be set directly."

    for name_key in ("npe_name", "mlir_name"):
        # Any value but omitted or cleared, falsy non-strings included: stored, those
        # would fail validation on every later read of the instance.
        if active_report.get(name_key) not in (None, ""):
            return f"{name_key} can't be set directly."

    base_paths = create_path_resolver(current_app)
    for name_key, location_key, resolver_kind, report_kind in (
        ("profiler_name", "profiler_location", "profiler", _PROFILER_UPLOADS),
        (
            "performance_name",
            "performance_location",
            "performance",
            _PERFORMANCE_UPLOADS,
        ),
    ):
        name = active_report.get(name_key)
        if name is None or name == "":
            continue  # Omitted, or clearing the report.
        if not isinstance(name, str):
            # Stored, it would fail validation on every later read of the instance.
            return f"{name_key} must be a string."
        if active_report.get(location_key) != ReportLocation.LOCAL.value:
            return f"{location_key} must be local."
        if not _hosted_report_selectable(
            report_kind, base_paths.get_base_report_path(resolver_kind), name
        ):
            return f"Report {name!r} isn't available to this session."

    return None


@api.route("/instance", methods=["PUT"])
@with_instance
def update_current_instance(instance: Instance):
    try:
        update_data = request.get_json()

        if not update_data:
            return response_bad_request("No data provided.")

        if current_app.config["SERVER_MODE"]:
            refusal = _hosted_instance_update_refusal(update_data, instance)
            if refusal is not None:
                logger.warning("Refusing hosted instance update: %s", refusal)
                return response_forbidden(refusal)

        # Use current instance unless a different one is specified
        instance_id = update_data.get("instance_id") or instance.instance_id

        active_report = update_data["active_report"]
        update_kwargs = {
            "instance_id": instance_id,
            "profiler_name": active_report.get("profiler_name"),
            "profiler_location": active_report.get("profiler_location"),
            "performance_name": active_report.get("performance_name"),
            "performance_location": active_report.get("performance_location"),
            "npe_name": active_report.get("npe_name"),
            # NPE is always local right now
            "npe_location": ReportLocation.LOCAL.value,
            "mlir_name": active_report.get("mlir_name"),
            # MLIR is always remote right now
            "mlir_location": ReportLocation.REMOTE.value,
            # Doesn't handle remote at the moment
            "remote_connection": None,
            "remote_profiler_folder": None,
            "remote_performance_folder": None,
        }

        # Pass explicit `*_path` values through only when the payload supplies
        # them, so `update_instance`'s sentinel default stays in effect for
        # callers that omit them: `next_path` in `update_existing_instance` keeps
        # the path or rebuilds it from the report's name. API consumers can
        # pin an exact path while preserving the current frontend behaviour
        # (which sends names but not paths).
        for path_key in _INSTANCE_PATH_KEYS:
            if path_key in active_report:
                update_kwargs[path_key] = active_report[path_key]

        update_instance(**update_kwargs)

        return Response(status=HTTPStatus.OK)
    except Exception as e:
        logger.error(f"Error updating instance: {str(e)}")

        return response_internal_server_error(
            "An error occurred while updating the instance.",
        )


def _is_network_share_path(path: str) -> bool:
    """Whether *path* names a share by host (`\\\\host\\share`, `//host/share`).

    Looking at one makes Windows sign in to whichever host it names, and the path here
    is a link's choice, not the reader's: checked on the text, before anything resolves
    or stats it. A share mounted at a drive letter or a directory is an ordinary path.
    """
    return len(path) >= 2 and path[0] in "\\/" and path[1] in "\\/"


@api.route("/instance/local-paths", methods=["POST"])
@local_only
def open_local_report_paths():
    """A new instance on report directories named by path, as `--memory-report-path` makes.

    How a link from the agent tools opens the report the agent read (#2047). Any page
    can send the reader here with paths of its choosing, so only a directory holding a
    report the app could load is opened, and it is opened resolved.
    """
    # Never `force=True`: a cross-site `text/plain` POST skips the CORS preflight, and
    # only requiring a JSON content type keeps such a request from being read.
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return response_bad_request("Expected a JSON object.")

    report_kinds = {
        "profiler_path": (is_valid_profiler_report_dir, "memory report (db.sqlite)"),
        "performance_path": (
            is_valid_performance_report_dir,
            "performance report (profile_log_device.csv and ops_perf_results*.csv)",
        ),
    }
    resolved: Dict[str, Optional[str]] = {}
    for key, (is_valid, kind) in report_kinds.items():
        path = payload.get(key) or None
        resolved[key] = None
        if path is None:
            continue
        if not isinstance(path, str) or not Path(path).is_absolute():
            return response_bad_request(f"{key} must be an absolute path.")
        if _is_network_share_path(path):
            return response_bad_request(f"{key} must not be a network share.")
        try:
            directory = Path(path).resolve()
            is_report = is_valid(directory)
        except (OSError, RuntimeError) as error:
            reason = getattr(error, "strerror", None) or error
            return response_bad_request(f"Cannot read {path}: {reason}.")
        if not is_report:
            return response_bad_request(f"No {kind} at {path}.")
        resolved[key] = str(directory)

    if not any(resolved.values()):
        return response_bad_request(
            "One of profiler_path or performance_path is required."
        )

    try:
        instance = create_instance_from_local_paths(
            resolved["profiler_path"], resolved["performance_path"]
        )
    except (InvalidReportPath, InvalidProfilerPath):
        return response_bad_request(
            "A report directory went away or became unreadable while opening it."
        )

    return jsonify({"instance_id": instance.instance_id})


@api.route("/npe", methods=["GET"])
@with_instance
@timer
def get_npe_data(instance: Instance):
    if not instance.npe_path:
        logger.error("NPE path is not set in the instance.")
        return response_not_found()

    npe_path = Path(instance.npe_path)
    if not npe_path.exists():
        logger.error(f"NPE file does not exist: {npe_path}")
        return response_not_found()

    try:
        # The rule `npe_index` reads the same file by, so /npe and the index agree.
        npe_data = read_trace_json(npe_path, _hosted_npe_trace_cap())
    except TraceRefused as refusal:
        return _refused_npe_trace(refusal)
    except Exception as e:
        logger.error(f"Error reading NPE file: {e}")
        return response_unprocessable_entity()

    return Response(npe_data, mimetype="application/json", headers=_NOSNIFF_HEADERS)


def _npe_index_json_response(payload: dict) -> Response:
    return Response(
        orjson.dumps(payload),
        mimetype="application/json",
        headers=_NOSNIFF_HEADERS,
    )


def _windowed_npe_trace(
    instance: Instance,
) -> tuple[Optional[Path], Optional[Path], Any]:
    """The trace an NPE index route reads and where its index goes, or no trace and
    the refusal to answer with.

    Without `filename` it is the uploaded NPE report, indexed beside the upload. With
    one, it is that trace in the performance report's `npe_viz` folder, indexed under
    the app data directory: that folder may be the user's own TT-Metal tree, or
    read-only. Presence of the parameter decides, so an empty one is refused rather
    than falling back to the upload.
    """
    if "filename" not in request.args:
        if not instance.npe_path or not Path(instance.npe_path).exists():
            logger.error("NPE path is not set or file missing.")
            return None, None, response_not_found()
        return Path(instance.npe_path), None, None

    filename = Path(request.args["filename"]).name
    if filename in ("", ".."):
        return None, None, response_bad_request(_NPE_TRACE_FILENAME_REFUSAL)

    if not instance.performance_path:
        return None, None, response_not_found()

    trace_folder = Path(instance.performance_path, NPEQueries.NPE_FOLDER)
    trace = trace_folder / filename
    try:
        if not trace.exists():
            return None, None, response_not_found()
        # A link in `npe_viz` must not point the build at a file elsewhere.
        if trace.resolve().parent != trace_folder.resolve() or not trace.is_file():
            return None, None, response_bad_request(_NPE_TRACE_FILENAME_REFUSAL)
    except OSError:
        # A name the filesystem refuses outright, such as one past its length limit.
        return None, None, response_bad_request(_NPE_TRACE_FILENAME_REFUSAL)
    # Another file of the report, such as its `manifest.json`, as the upload refuses it.
    if not looks_like_trace(trace):
        return None, None, response_unprocessable_entity()

    return (
        trace,
        get_cached_index_path(trace, cached_index_directory(current_app.config)),
        None,
    )


def _resolve_npe_index(
    instance: Instance, reader: Callable[[Path], Optional[dict]]
) -> tuple[Optional[dict], Optional[Response]]:
    """Shared path-check + index build + error mapping for the NPE index routes.

    Returns (payload, None) on success or (None, error_response). Keeping
    held_index() and the read under one except map means /summary and /window
    can't drift on status handling (they already diverged once on zstd.Error).
    """
    trace, index_path, refusal = _windowed_npe_trace(instance)
    if trace is None:
        return None, refusal

    try:
        max_cache_bytes = (
            None
            if index_path is None
            else current_app.config["NPE_INDEX_CACHE_MAX_BYTES"]
        )
        with held_index(str(trace), index_path, max_cache_bytes) as db_path:
            return reader(db_path), None
    except FileNotFoundError:
        return None, response_not_found()
    except (orjson.JSONDecodeError, zstd.Error, NotATrace):
        # A corrupt/truncated upload — bad JSON, an undecodable .zst or JSON that is
        # no object — is a malformed report (422), not a server fault. zstd.Error is NOT a
        # ValueError, so it must be named or it falls through to the 500 arm.
        logger.exception("Malformed NPE report while building index")
        return None, response_unprocessable_entity()
    except Exception:
        logger.exception("Unexpected error building/reading NPE index")
        return None, response_internal_server_error()


# @local_only: held_index() parses the whole report and writes a large sidecar
# DB — beside an uploaded report, or under the app data directory for a performance
# report's trace named by `filename`, where it also evicts older indexes past
# NPE_INDEX_CACHE_MAX_BYTES. The SPA calls these routes from any local
# (non-SERVER_MODE) build — dev and local prod — behind the same SERVER_MODE gate,
# but the blueprint registers them unconditionally, so on a hosted (SERVER_MODE)
# deploy an untrusted caller could still reach held_index() directly — a DoS + disk-growth vector. The gate
# returns 403 under SERVER_MODE, matching the feature's local-only scope; hosted
# promotion (build/RSS/disk quotas) is tracked in #1802.
@api.route("/npe/summary", methods=["GET"])
@with_instance
@local_only
@timer
def get_npe_summary(instance: Instance):
    summary, error = _resolve_npe_index(instance, read_summary)
    if error is not None:
        return error
    if summary is None:
        return response_not_found()
    return _npe_index_json_response(summary)


@api.route("/npe/window", methods=["GET"])
@with_instance
@local_only
@timer
def get_npe_window(instance: Instance):
    try:
        timestep = int(request.args.get("t", ""))
    except ValueError:
        return response_bad_request("Query param 't' must be an integer timestep.")

    window, error = _resolve_npe_index(
        instance, lambda db_path: read_window(db_path, timestep)
    )
    if error is not None:
        return error
    if window is None:
        return response_not_found()
    return _npe_index_json_response(window)


@api.route("/mlir", methods=["GET"])
@with_instance
@local_only
@timer
def get_mlir_json(instance: Instance):
    if not instance.mlir_path:
        logger.error("MLIR path is not set in the instance.")
        return response_not_found()

    mlir_path = Path(instance.mlir_path)
    if not mlir_path.exists():
        logger.error(f"MLIR file does not exist: {mlir_path}")
        return response_not_found()

    try:
        with open(mlir_path, "r") as file:
            mlir_data = file.read()
    except Exception as e:
        logger.error(f"Error reading MLIR file: {e}")
        return response_unprocessable_entity()

    return Response(mlir_data, mimetype="application/json")


@api.route("/notify", methods=["POST"])
@local_only
def notify_report_update():
    """Broadcast a "report generated" notice from a local test run to this install's tabs.

    ``@local_only``: the notice goes to every connected socket, and its only sender is
    the pytest plugin posting to the user's own install. Hosted, anyone could have
    broadcast to every visitor.
    """
    from ttnn_visualizer.sockets import (
        ExitStatus,
        ReportGenerated,
        emit_report_generated,
    )

    # Before anything reads the stream, and outside the ``try`` below, which would turn
    # the 413 into a 500. See ``MAX_EVENT_LOG_REQUEST_BYTES`` for why it is set here.
    request.max_content_length = MAX_NOTIFY_REQUEST_BYTES
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return response_bad_request("Expected a JSON object")

    report_name = data.get("report_name")
    exit_status_str = data.get("exit_status")

    if not isinstance(report_name, str) or not report_name:
        return response_bad_request("report_name is required")

    # The body is broadcast as it came, so each field is held to the type the client reads.
    for optional_text in ("exit_status", "profiler_path", "performance_path"):
        if not isinstance(data.get(optional_text), (str, type(None))):
            return response_bad_request(f"{optional_text} must be a string")

    try:
        # Validate status
        try:
            exit_status = (
                ExitStatus(exit_status_str.upper()) if exit_status_str else None
            )
        except ValueError:
            return response_bad_request("Invalid exit_status.")

        # Create and emit the report update
        report_generated = ReportGenerated(
            report_name=report_name,
            exit_status=exit_status,
            profiler_path=data.get("profiler_path"),
            performance_path=data.get("performance_path"),
        )
        emit_report_generated(report_generated)

        # %r escapes control characters, so a crafted name can't forge a log line.
        logger.info("Report generated notification processed: %r", report_name)

        return Response(
            orjson.dumps(
                {
                    "report_name": report_name,
                    "profiler_path": report_generated.profiler_path,
                    "performance_path": report_generated.performance_path,
                    "exit_status": exit_status.value if exit_status else None,
                    "timestamp": report_generated.timestamp,
                }
            ),
            mimetype="application/json",
        )

    except Exception as e:
        logger.error(f"Error processing report update notification: {str(e)}")
        return response_internal_server_error("Internal server error")


# One PyPI answer serves every caller for this long. The route is anonymous and hosted,
# so fetching per request would let any visitor drive outbound requests from the server.
LATEST_VERSION_CACHE_SECONDS = 15 * 60
# Shorter, so a blip is retried soon, but long enough that failing fetches (each waits
# out the timeout) cannot be driven back to back either.
LATEST_VERSION_FAILURE_CACHE_SECONDS = 60
# The feed is a few kilobytes; anything approaching this is not the feed.
_MAX_RELEASES_FEED_BYTES = 1024 * 1024
_RELEASES_FEED_URL = "https://pypi.org/rss/project/ttnn-visualizer/releases.xml"


@dataclasses.dataclass(frozen=True)
class _LatestVersionAnswer:
    expires_at: float
    fetched: bool
    version: Optional[str]


# Per worker: with several workers each fetches once per window, which is still a
# fixed ceiling on outbound requests whatever the request rate.
_latest_version_answer: Optional[_LatestVersionAnswer] = None


@functools.lru_cache(maxsize=None)
def _latest_version_lock() -> threading.Lock:
    """Held across the fetch, so requests arriving together wait for one answer rather
    than each starting their own.

    Made on first use, not at import, so under gevent it is the patched, cooperative
    lock: a real one would stall the worker's whole loop for as long as the fetch takes.
    """
    return threading.Lock()


def _fetch_latest_version() -> Optional[str]:
    releases_request = urllib.request.Request(
        _RELEASES_FEED_URL,
        headers={"Content-Type": "application/xml"},
        method="GET",
    )

    with urllib.request.urlopen(releases_request, timeout=2) as url_response:
        response = url_response.read(_MAX_RELEASES_FEED_BYTES).decode("utf-8")

    match = re.search(r"<title>(\d+\.\d+\.\d+)</title>", response)
    return match.group(1) if match else None


def _latest_version() -> _LatestVersionAnswer:
    global _latest_version_answer

    with _latest_version_lock():
        previous = _latest_version_answer
        if previous is not None and time.monotonic() < previous.expires_at:
            return previous

        try:
            answer = _LatestVersionAnswer(
                expires_at=time.monotonic() + LATEST_VERSION_CACHE_SECONDS,
                fetched=True,
                version=_fetch_latest_version(),
            )
        except Exception:
            logger.exception("Error fetching releases XML")
            # A version already known outlives a failed refresh: the feed being
            # unreachable for a moment says nothing about what the latest release is.
            answer = _LatestVersionAnswer(
                expires_at=time.monotonic() + LATEST_VERSION_FAILURE_CACHE_SECONDS,
                fetched=previous is not None and previous.fetched,
                version=previous.version if previous is not None else None,
            )

        _latest_version_answer = answer
        return answer


@api.route("/latest-version", methods=["GET"])
def get_latest_version():
    answer = _latest_version()
    if not answer.fetched:
        return response_internal_server_error("Failed to fetch releases")

    return Response(
        orjson.dumps(answer.version),
        mimetype="application/json",
    )


@api.route("/event-log/events", methods=["POST"])
def ingest_event_log_events():
    """Append a batch of frontend events to the deployment's event log.

    Recording happens frontend-side because backend API counts are misleading — React
    Query caching, prefetching and retries inflate them, and the interactions worth
    measuring (chart views, table toggles, filters, playback) never reach the API at
    all. So the client needs somewhere local to post, and this is it.

    **No ``@with_instance``, deliberately.** Event logging is deployment/session-scoped rather
    than report-scoped, so this route takes no ``instanceId`` — an exception to the
    convention every report-backed route follows, not an omission to be tidied up.

    **No ``@timer`` either**: it logs a line per call, and this endpoint is called often
    by design.

    Nothing here is authenticated and ``ALLOWED_ORIGINS`` only governs browsers, so the
    handler validates its body against a closed schema rather than trusting it. Hosted
    log selection comes only from a server-minted event log ID in the signed Flask
    session.
    """
    # Before anything reads the stream. Werkzeug enforces this both against a declared
    # `Content-Length` and while reading a stream the server has terminated, which a
    # manual `request.content_length` check would miss for chunked bodies. The resulting
    # `RequestEntityTooLarge` renders as a 413 through the app's `HTTPException` handler.
    # Assigning it per request needs Flask >= 3.1 — the attribute is read-only before
    # that, so relaxing the pin in `pyproject.toml` turns every request here into a 500
    # rather than a quietly uncapped body.
    request.max_content_length = MAX_EVENT_LOG_REQUEST_BYTES

    # Checked here as well as in the writer so a user who switched recording off does not
    # pay a 16 KB parse and a 50-event validation on every flush for the rest of the
    # session. The answer is the same 204 either way, so the client never learns which
    # branch it took and never backs off.
    if not is_recording_enabled(current_app.config["SERVER_MODE"]):
        return Response(status=HTTPStatus.NO_CONTENT)

    # Not `force=True`: requiring `application/json` is load-bearing rather than
    # pedantic. It makes this a non-simple request, so a hostile origin cannot post to it
    # without a preflight `ALLOWED_ORIGINS` refuses, whereas a `text/plain` body would
    # sail through. The client's `sendBeacon` flush must therefore send a typed Blob —
    # `new Blob([body], { type: 'application/json' })` — since a bare string beacon is
    # sent as `text/plain` and would be refused here.
    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return response_bad_request("Expected a JSON object")

    events = payload.get(_EVENT_LOG_EVENTS_FIELD)

    if not isinstance(events, list) or not events:
        return response_bad_request(
            f"Expected a non-empty {_EVENT_LOG_EVENTS_FIELD} list"
        )

    if len(events) > MAX_EVENT_LOG_BATCH_EVENTS:
        return response_bad_request(
            f"A batch may carry at most {MAX_EVENT_LOG_BATCH_EVENTS} events"
        )

    validated: List[Tuple[EventLogEvent, Dict[str, Enum]]] = []
    server_mode = is_flag_enabled(current_app.config["SERVER_MODE"])

    # Every event is validated before any is written, so a batch carrying one bad event
    # appends nothing. Partial acceptance would leave a reader unable to tell a truncated
    # batch from a complete one.
    for entry in events:
        try:
            validated.append(validate_client_event(entry, server_mode=server_mode))
        except EventLogEventRejected as rejection:
            # `EventLogEventRejected` messages describe the schema rather than echoing what
            # arrived, so passing one through cannot leak client-supplied text.
            return response_unprocessable_entity(str(rejection))

    event_log_id = ensure_event_log_id() if server_mode else None
    if not admit_event_log_batch(server_mode, event_log_id):
        return Response(status=HTTPStatus.NO_CONTENT)

    # Deliberately the same answer whether or not the write happened. Recording being
    # switched off for this deployment is not the client's problem, and whether a log
    # exists on this machine is not something a page needs told.
    record_events(
        validated,
        server_mode=server_mode,
        event_log_id=event_log_id,
        admission_checked=True,
    )

    return Response(status=HTTPStatus.NO_CONTENT)
