# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Performance report builds kept off the server's event loop. #2333

tt-perf-report, pandas and CSV parsing never yield, so under the default gevent
worker a build in the worker stalls every other request until it ends, and one
past `GUNICORN_TIMEOUT` kills the worker. A large CSV is built in a child process
instead: a fresh interpreter running this module, not `multiprocessing`, because
gevent patches `subprocess` to wait cooperatively, a fresh interpreter never
re-imports the server's `__main__`, and it behaves alike on every supported Python
and on Windows. The child stores the cache entry itself, so the report's JSON never
crosses a pipe.

One build runs per key at a time: concurrent requests for it, in this worker or
another sharing the cache directory, wait for its entry instead of building again.
With the cache off (`PERFORMANCE_REPORT_CACHE_MAX_BYTES` of 0) no entry ever comes, so
only requests in one worker share a build, and other workers build their own. #2647
A child build that fails fails them all with its error, through a record beside
the entry; an inline one fails fast enough that another worker's waiter builds it
again. A key whose request builds fail, or degrade and so are never stored, twice in
a row is answered alike by its worker for a while after, without building again.
"""

import argparse
import contextlib
import dataclasses
import functools
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import OrderedDict
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    NoReturn,
    Optional,
    Tuple,
    TypedDict,
)

import orjson
from ttnn_visualizer.exceptions import (
    DataFormatError,
    InvalidSignpostRange,
    PerformanceReportBuildFailed,
    PerformanceReportFilesNotFoundException,
)
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.perf_report_cache import (
    MIN_FREE_BYTES_AFTER_WRITE,
    ReportFrame,
    clear_failure,
    compress_report,
    entry_key,
    read_entry,
    read_failure,
    write_entry,
    write_failure,
)

try:
    import fcntl
except ImportError:  # Windows, where a local install serves one user.
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# A CSV below this builds in the worker, blocking its loop meanwhile. A child spends
# ~1.4 s importing pandas, matplotlib and tt-perf-report before it starts, but an
# inline build stalled the loop for 0.87 s at 4.4 MB and 1.56 s at 8.2 MB (review on
# #2600), and build time tracks rows more than bytes: at 2 MiB a stall stays well
# under half a second.
MAX_INLINE_REPORT_CSV_BYTES = 2 << 20

# Builds running in children at once, per worker. Measured peaks are 13-49x the CSV
# above the child's own ~130 MB of imports: 384-449 MB for 20 MB captures and up to
# 811 MB for an 18.8 MB one. One at a time keeps a worker's peak where it was when
# every build ran in the worker. A prebuild takes the slot only while it is free,
# and a request that needs it stops the prebuild's child.
MAX_CONCURRENT_REPORT_BUILDS = 1

# A child still running past this is killed. The worker's loop never waits on it
# blocked, so this need not sit under GUNICORN_TIMEOUT; it only stops a hung build.
# Cold builds take 11-17 s at 50k rows, so this leaves room for several times that.
MAX_REPORT_BUILD_SECONDS = 300

# How often a request polls for another worker's build of the same key to end.
CROSS_WORKER_POLL_SECONDS = 0.1

# The child exits itself at MAX_REPORT_BUILD_SECONDS, so it stops even when its
# worker has gone; the parent kills it this long after, if it hasn't.
CHILD_EXIT_GRACE_SECONDS = 10

# What the child exits with when it stops itself at its deadline.
_PAST_DEADLINE_EXIT_CODE = 124

# What a prebuild's child exits with when a request stopped it for its slot: the
# parent writes this file into its workspace, which the child checks this often.
_CANCELLED_EXIT_CODE = 125
_CANCEL_FILE_NAME = "cancel"
CANCEL_POLL_SECONDS = 0.1

# A child's workspace goes on the cache's disk only with this much free per CSV
# byte, plus the margin, for tt-perf-report's temporary CSVs and the frame, on top
# of the cache's free-space floor; with less, the system's temporary directory
# serves.
WORKSPACE_FREE_BYTES_PER_CSV_BYTE = 4
WORKSPACE_FREE_MARGIN_BYTES = 64 << 20

# A holder builds for at most MAX_REPORT_BUILD_SECONDS, plus reading and storing.
# Restarted whenever another build takes the lock file, so it measures one build.
MAX_LOCK_WAIT_SECONDS = MAX_REPORT_BUILD_SECONDS + 60

# Keys share this many lock files, picked by hash. A fixed set never grows with the
# views requested and is never removed, so every worker always locks the same
# inode. Two keys in one stripe build one after the other, and the one waiting
# holds no build slot meanwhile.
BUILD_LOCK_STRIPES = 64

# The tail of a child's stderr kept in the log, read from its file so no more than
# this is ever held in memory.
MAX_LOGGED_CHILD_STDERR_BYTES = 4_000

# Builds' workspaces, under the cache directory. One left by a worker that died
# mid-build is removed by the next build once it is older than any child could
# still be running.
WORKSPACE_DIRECTORY_NAME = "builds"

# CSVs whose signposts this worker's build children read and handed on, so a range on
# one the worker never parses itself is checked before building. #2620
MAX_KEPT_CHILD_SIGNPOSTS = 64

# A signposts record's bounds, whatever its CSV holds: past either of the first two it
# keeps no names, and a range needs no occurrence of a name past its second. #2620
MAX_CHECKED_SIGNPOST_NAMES = 1_000
MAX_CHECKED_SIGNPOST_NAME_CHARS = 64 * 1024
KEPT_POSITIONS_PER_NAME = 2

# A request build that fails or degrades, started within this long of the last one of
# its key doing so, is kept to answer that key with for this long, without building: a
# request repeated in a loop costs two builds, then none for this long, rather than one
# each. Not the first, so a failure of the moment (a full disk, a killed child) that
# the next build gets past is never repeated. A build past its deadline is kept like
# any other: it is the costliest to repeat. #2524
KEPT_OUTCOME_SECONDS = 60

# Outcomes a worker keeps at once, and the bytes of the degraded reports among them;
# a degraded report larger than that is served but not kept. Each is per gunicorn
# worker, so N workers hold up to N times as much and build a failing key up to 2N
# times a minute. Kept per key, these bound one request repeated, not requests cycling
# through more keys than are kept, which one CSV's view options alone allow: each of
# those builds, as before.
MAX_KEPT_OUTCOMES = 64
MAX_KEPT_DEGRADED_BYTES = 64 << 20

_RESULT_FILE_NAME = "result.json"
_FRAME_FILE_NAME = "report.json.zst"
_STDERR_FILE_NAME = "stderr.log"
_SIGNPOSTS_FILE_NAME = "signposts.json"

# A build's JSON, and whether it is healthy enough to store.
InlineBuild = Callable[[], Tuple[bytes, bool]]


class _Outcome:
    OK = "ok"
    INVALID_SIGNPOST_RANGE = "invalid_signpost_range"
    DATA_FORMAT = "data_format"
    OTHER_CODE = "other_code"
    # The CSV went before the child read it: a hosted upload's retention ended.
    NOT_FOUND = "not_found"


@dataclasses.dataclass
class _Flight:
    """One build of a key, which every request for that key waits on."""

    done: threading.Event
    # Only a prebuild wants it so far, so it gives way to requests.
    background: bool = False
    # Holding a build slot, and so stoppable while `background`.
    building: bool = False
    cancelled: bool = False
    workspace: Optional[Path] = None
    # The lock file it holds while building.
    lock_path: Optional[Path] = None
    report: Optional[ReportFrame] = None
    error: Optional[BaseException] = None


class _SharedFailure:
    """The kinds of failure a child build records for other workers' waiters (#2651).

    Shared only with workers already waiting on that build, whether or not another
    build would fail alike: a `DataFormatError` may wrap a passing `MemoryError` or
    full disk. A request that arrives later builds again, unless its own worker keeps
    the failure, as it does a second in a row (`_kept_outcome`).
    """

    BUILD_FAILED = "build_failed"
    DATA_FORMAT = "data_format"
    INVALID_SIGNPOST_RANGE = "invalid_signpost_range"


_SHARED_FAILURES = (PerformanceReportBuildFailed, DataFormatError, InvalidSignpostRange)


def _failure_kind(error: Exception) -> Tuple[str, str]:
    """A shared failure's kind and the message that raises it again."""
    if isinstance(error, PerformanceReportBuildFailed):
        # Its message is built from the reason, so the reason is what's kept.
        return _SharedFailure.BUILD_FAILED, error.reason
    if isinstance(error, InvalidSignpostRange):
        return _SharedFailure.INVALID_SIGNPOST_RANGE, str(error)
    # Its subclasses are shared as it: the route answers each with a 422 and its
    # message alike, as it does when a child reports one.
    return _SharedFailure.DATA_FORMAT, str(error)


def _failure_from_record(kind: str, message: str) -> Optional[Exception]:
    if kind == _SharedFailure.BUILD_FAILED:
        return PerformanceReportBuildFailed(message)
    if kind == _SharedFailure.INVALID_SIGNPOST_RANGE:
        return InvalidSignpostRange(message)
    if kind == _SharedFailure.DATA_FORMAT:
        return DataFormatError(message)
    return None


class _PrebuildYielded(Exception):
    """A prebuild that left the build slot to requests: never shown to anyone."""


class SignpostsRecord(TypedDict, total=False):
    """A CSV's signposts as a report range is checked against them, as JSON a build
    child hands its worker: `csv_queries.signposts_record` writes one. #2620

    Each name's first two positions and the order they are in; nothing, when there
    are too many names to keep; or `error`, why they can't be read.
    """

    positions_by_name: Dict[str, List[int]]
    sorted_by_host_time: bool
    error: str


@dataclasses.dataclass(frozen=True)
class _KeptOutcome:
    """A request's build of a key that the cache never stores, and when it ended: the
    degraded report it returned, or how it failed, as `_failure_kind` gives it. Neither
    for the first in a row, which only dates it.

    A `DataFormatError` subclass is answered as a plain one with its message, as the
    route answers both; `PerformanceSourceChanged` names a CSV since changed, whose key
    is not asked for again."""

    kept_at: float
    report: Optional[ReportFrame] = None
    failure: Optional[Tuple[str, str]] = None


_flights_by_key: Dict[str, _Flight] = {}
_flights_lock = threading.Lock()

_child_signposts: "OrderedDict[Tuple[FileSource, bool], SignpostsRecord]" = (
    OrderedDict()
)
_child_signposts_lock = threading.Lock()

# Oldest first, as every outcome is kept for as long.
_kept_outcomes: "OrderedDict[str, _KeptOutcome]" = OrderedDict()
_kept_outcomes_lock = threading.Lock()


def builds_inline(source: FileSource) -> bool:
    """Whether a report of `source` builds in the worker rather than in a child: the
    only CSVs the worker parses itself."""
    return source.size < MAX_INLINE_REPORT_CSV_BYTES


def child_signposts(
    source: FileSource, tracing_mode: bool
) -> Optional[SignpostsRecord]:
    """What a build child of this worker read of `source`'s signposts in
    `tracing_mode`, or None. #2620"""
    key = (source, tracing_mode)
    with _child_signposts_lock:
        record = _child_signposts.get(key)
        if record is not None:
            _child_signposts.move_to_end(key)
        return record


def clear_child_signposts() -> None:
    with _child_signposts_lock:
        _child_signposts.clear()


def _keep_child_signposts(
    source: FileSource, tracing_mode: bool, workspace: Path
) -> None:
    """Keep the signposts a child handed on, if it did, under the tracing mode this
    worker asked it for: one whose CSV changed hands on none, and the build says why.
    """
    try:
        record = orjson.loads((workspace / _SIGNPOSTS_FILE_NAME).read_bytes())
    except FileNotFoundError:
        return
    except (OSError, orjson.JSONDecodeError):
        logger.warning(
            "Could not read the signposts a build of %s handed on", source.path
        )
        return
    if not _is_signposts_record(record):
        # Kept, it would fail every range checked against it until evicted.
        logger.warning(
            "Ignoring malformed signposts a build of %s handed on", source.path
        )
        return
    key = (source, tracing_mode)
    with _child_signposts_lock:
        _child_signposts[key] = record
        _child_signposts.move_to_end(key)
        while len(_child_signposts) > MAX_KEPT_CHILD_SIGNPOSTS:
            _child_signposts.popitem(last=False)


def _is_signposts_record(record: Any) -> bool:
    """Whether `record` has a `SignpostsRecord`'s shape: what a range is checked
    against reads every name's first position."""
    if not isinstance(record, dict):
        return False
    if record.keys() <= {"error"}:
        return isinstance(record.get("error", ""), str)
    if record.keys() != {"positions_by_name", "sorted_by_host_time"}:
        return False
    positions_by_name = record["positions_by_name"]
    return (
        isinstance(record["sorted_by_host_time"], bool)
        and isinstance(positions_by_name, dict)
        and len(positions_by_name) <= MAX_CHECKED_SIGNPOST_NAMES
        and sum(map(len, positions_by_name)) <= MAX_CHECKED_SIGNPOST_NAME_CHARS
        and all(
            isinstance(positions, list)
            and 0 < len(positions) <= KEPT_POSITIONS_PER_NAME
            and all(type(position) is int for position in positions)
            for positions in positions_by_name.values()
        )
    )


@functools.lru_cache(maxsize=None)
def _build_slots() -> threading.BoundedSemaphore:
    # Made on first use, not at import, so under gevent it is the patched,
    # cooperative semaphore: a real one would block the whole loop while full.
    return threading.BoundedSemaphore(MAX_CONCURRENT_REPORT_BUILDS)


def report_frame(
    source: FileSource,
    options: Any,
    directory: Path,
    key: str,
    build_inline: InlineBuild,
    background: bool = False,
    *,
    max_bytes: int,
) -> ReportFrame:
    """The report as a zstd frame: the stored entry, or one built once for `key`.

    `options` is the report's options dataclass. `build_inline` builds it in this
    process, for a CSV too small to be worth a child. A degraded report is returned
    with no key and never stored; a failed build raises the same exception to every
    request waiting on it. The second of either in a row is then kept, unless only a
    prebuild wanted it (`_kept_outcome`). `background` is for a prebuild, which never
    waits on another build and gives way to requests (`_PrebuildYielded`).
    `max_bytes` is the cache's budget, and 0 stores nothing.
    """
    with _kept_outcomes_lock:
        _drop_outcomes_past_their_time()
    while True:
        frame = read_entry(directory, key)
        if frame is not None:
            return ReportFrame(frame, key)
        flight, is_leader = _join_flight(key, background)
        if is_leader:
            return _lead_flight(
                flight, source, options, directory, key, build_inline, max_bytes
            )
        report = _follow_flight(flight)
        if report is not None:
            return report
        # The prebuild it joined gave way to another request: build it here.


def _join_flight(key: str, background: bool) -> Tuple[_Flight, bool]:
    """The flight building `key`, and whether this caller leads it."""
    with _flights_lock:
        flight = _flights_by_key.get(key)
        if flight is None:
            flight = _flights_by_key[key] = _Flight(
                threading.Event(), background=background
            )
            return flight, True
        if background:
            raise _PrebuildYielded("it is already building")
        # Someone now waits on it, so it builds as a request's would.
        flight.background = False
        return flight, False


def _follow_flight(flight: _Flight) -> Optional[ReportFrame]:
    """The report its leader built, or None if that was a prebuild that gave way."""
    flight.done.wait()
    if isinstance(flight.error, _PrebuildYielded):
        return None
    if flight.error is not None:
        raise flight.error
    assert flight.report is not None
    return flight.report


def _lead_flight(
    flight: _Flight,
    source: FileSource,
    options: Any,
    directory: Path,
    key: str,
    build_inline: InlineBuild,
    max_bytes: int,
) -> ReportFrame:
    try:
        flight.report = _kept_or_built(
            flight, source, options, directory, key, build_inline, max_bytes
        )
        return flight.report
    except BaseException as error:
        flight.error = error
        raise
    finally:
        with _flights_lock:
            del _flights_by_key[key]
        flight.done.set()


def _kept_or_built(
    flight: _Flight,
    source: FileSource,
    options: Any,
    directory: Path,
    key: str,
    build_inline: InlineBuild,
    max_bytes: int,
) -> ReportFrame:
    """What this worker kept for `key`, or a build of it, keeping what that comes to.

    Looked up only as the leader, once no other build of `key` runs here: one that
    ended after this request found no entry has kept its outcome by then. A failure
    another worker's build left for its waiters counts as this request's build too.
    """
    kept = _kept_outcome(key)
    if kept is not None and kept.failure is not None:
        # Made afresh, as one instance raised again gains a traceback each time.
        error = _failure_from_record(*kept.failure)
        if error is not None:
            logger.info("Not building %s again: it failed twice lately", key)
            raise error
    if kept is not None and kept.report is not None:
        return kept.report
    # Decided now, as the build may run past the dated outcome's time.
    in_a_row = kept is not None
    try:
        report = _build_once_across_workers(
            source, options, directory, key, build_inline, max_bytes
        )
    except _SHARED_FAILURES as error:
        if not flight.background:
            _keep_outcome(key, in_a_row, failure=_failure_kind(error))
        raise
    if report.key is not None:
        _forget_outcome(key)
    elif not flight.background:
        _keep_outcome(key, in_a_row, report=report)
    return report


def _kept_outcome(key: str) -> Optional[_KeptOutcome]:
    """What a request build of `key` that failed or degraded in the last
    `KEPT_OUTCOME_SECONDS` came to, kept to answer with or only dated; else None.
    #2524"""
    with _kept_outcomes_lock:
        _drop_outcomes_past_their_time()
        return _kept_outcomes.get(key)


def _keep_outcome(
    key: str,
    in_a_row: bool,
    report: Optional[ReportFrame] = None,
    failure: Optional[Tuple[str, str]] = None,
) -> None:
    """Date what a request's build of `key` came to, and keep it to answer with if it
    is `in_a_row` and fits. Past the count, the oldest go first; past the bytes, the
    oldest degraded reports, as a failure frees none."""
    fits = report is None or len(report.frame) <= MAX_KEPT_DEGRADED_BYTES
    with _kept_outcomes_lock:
        _kept_outcomes.pop(key, None)
        _kept_outcomes[key] = (
            _KeptOutcome(time.monotonic(), report, failure)
            if in_a_row and fits
            else _KeptOutcome(time.monotonic())
        )
        while len(_kept_outcomes) > MAX_KEPT_OUTCOMES:
            _kept_outcomes.popitem(last=False)
        degraded = [
            (kept_key, len(kept.report.frame))
            for kept_key, kept in _kept_outcomes.items()
            if kept.report is not None
        ]
        degraded_bytes = sum(frame_bytes for _, frame_bytes in degraded)
        for oldest_key, frame_bytes in degraded:
            if degraded_bytes <= MAX_KEPT_DEGRADED_BYTES:
                break
            del _kept_outcomes[oldest_key]
            degraded_bytes -= frame_bytes


def _drop_outcomes_past_their_time() -> None:
    """Called holding the lock, by every request that looks a report up, whatever its
    key and whether its report is stored, so an outcome isn't held past its time for
    want of its own key being asked for again. One answered 304 looks nothing up."""
    oldest_kept_at = time.monotonic() - KEPT_OUTCOME_SECONDS
    while _kept_outcomes:
        oldest_key, oldest = next(iter(_kept_outcomes.items()))
        if oldest.kept_at > oldest_kept_at:
            return
        del _kept_outcomes[oldest_key]


def _forget_outcome(key: str) -> None:
    """Forget what builds of `key` came to: one since has come out healthy."""
    with _kept_outcomes_lock:
        _kept_outcomes.pop(key, None)


def clear_kept_outcomes() -> None:
    """Forget every outcome this worker keeps, as a test needs between keys it reuses."""
    with _kept_outcomes_lock:
        _kept_outcomes.clear()


def start_prebuild(
    source: FileSource,
    options: Any,
    directory: Path,
    key: str,
    build_inline: InlineBuild,
    *,
    max_bytes: int,
) -> bool:
    """Build `key` in the background, so the first view of it is a hit.

    Only for a CSV a child would build: a smaller one builds on demand in about as
    long as a prebuild would take to start, and a prebuild in the worker would stall
    the loop unasked. Nor with the cache off (`max_bytes` of 0): nothing would keep
    the report for the view. Returns whether one was started. A failure is logged,
    never raised: the request that wanted it will build it again and report the error.
    """
    if max_bytes == 0 or builds_inline(source):
        return False

    def _prebuild() -> None:
        try:
            report_frame(
                source,
                options,
                directory,
                key,
                build_inline,
                background=True,
                max_bytes=max_bytes,
            )
        except _PrebuildYielded as reason:
            logger.info("Not prebuilding the report of %s: %s", source.path, reason)
        except Exception:
            logger.exception("Prebuilding the performance report of %s", source.path)

    # Under gevent `threading` is patched, so this is a greenlet.
    threading.Thread(target=_prebuild, name="perf-report-prebuild", daemon=True).start()
    return True


def _build_once_across_workers(
    source: FileSource,
    options: Any,
    directory: Path,
    key: str,
    build_inline: InlineBuild,
    max_bytes: int,
) -> ReportFrame:
    if max_bytes == 0:
        # No entry will come of another worker's build, so waiting on its lock
        # would only put this build after it, and nobody waits to read a failure.
        if builds_inline(source):
            return _stored_or_built(directory, key, build_inline, max_bytes)
        return _in_build_slot(
            key, lambda: _build_in_child(source, options, directory, key, max_bytes)
        )

    if builds_inline(source):
        with _cross_worker_lock(directory, key):
            # Another worker may have stored it while this one waited for the lock.
            return _stored_or_built(directory, key, build_inline, max_bytes)

    # A worker holds a slot only with the lock, and the lock only while it builds:
    # it waits for each holding neither, so waiting on another key's build in the
    # same stripe never takes a slot from this worker's other reports.
    while True:
        with _cross_worker_lock(directory, key):
            frame = read_entry(directory, key)
            if frame is not None:
                return ReportFrame(frame, key)
            report = _built_if_slot_free(
                key,
                lambda: _build_sharing_failure(
                    source, options, directory, key, max_bytes
                ),
                lock_path=build_lock_path(directory, key),
            )
        if report is not None:
            return report
        _wait_for_build_slot(key)


def _in_build_slot(key: str, build: Callable[[], ReportFrame]) -> ReportFrame:
    """`build`'s report, once this worker has a build slot for it."""
    while True:
        report = _built_if_slot_free(key, build, lock_path=None)
        if report is not None:
            return report
        _wait_for_build_slot(key)


def _built_if_slot_free(
    key: str, build: Callable[[], ReportFrame], lock_path: Optional[Path]
) -> Optional[ReportFrame]:
    """`build`'s report if one of this worker's build slots is free, else None."""
    flight = _flights_by_key.get(key)
    slots = _build_slots()
    if not slots.acquire(blocking=False):
        return None
    if flight is not None:
        flight.lock_path = lock_path
        flight.building = True
    try:
        return build()
    finally:
        if flight is not None:
            flight.building = False
        slots.release()


def _wait_for_build_slot(key: str) -> None:
    """Wait for one of this worker's build slots to be free.

    A request stops any prebuild holding one, then waits for one. So does a
    prebuild, as the report a session moved to is the one it will view next; but it
    doesn't queue behind a request.
    """
    flight = _flights_by_key.get(key)
    stopped = _cancel_prebuilds()
    if flight is not None and flight.background and not stopped:
        raise _PrebuildYielded("this worker's build slot is busy")
    with _build_slots():
        pass


def _stored_or_built(
    directory: Path, key: str, build: InlineBuild, max_bytes: int
) -> ReportFrame:
    """`key`'s stored report, or one `build` makes now: stored if healthy and the
    cache has room, else returned with no key and never stored. For a build in the
    worker or a child."""
    frame = read_entry(directory, key)
    if frame is not None:
        return ReportFrame(frame, key)
    report_json, healthy = build()
    if healthy:
        return ReportFrame(
            write_entry(directory, key, report_json, max_bytes=max_bytes), key
        )
    return ReportFrame(compress_report(report_json), None)


def _build_sharing_failure(
    source: FileSource, options: Any, directory: Path, key: str, max_bytes: int
) -> ReportFrame:
    """A child build of `key` whose failure is recorded for other workers' waiters.

    Only a child build's: an inline one fails in milliseconds, cheaper to repeat
    than to keep on disk, and a worker runs one child at a time, which bounds how
    fast records are written. Called holding the lock, so a waiter reads a record
    only once it is whole. Only a success clears one, so a request that takes the
    lock and leaves without building keeps it for those still waiting.
    """
    try:
        report = _build_in_child(source, options, directory, key, max_bytes)
    except _SHARED_FAILURES as error:
        if fcntl is not None:
            write_failure(directory, key, *_failure_kind(error))
        raise
    clear_failure(directory, key)
    return report


def _cancel_prebuilds(lock_path: Optional[Path] = None) -> bool:
    """Stop this worker's prebuilds that hold a build slot, for a request or a newer
    prebuild to take; only those holding `lock_path`, if given. Returns whether it
    stopped any."""
    with _flights_lock:
        prebuilds = [
            flight
            for flight in _flights_by_key.values()
            if flight.building
            and flight.background
            and not flight.cancelled
            and (lock_path is None or flight.lock_path == lock_path)
        ]
    for flight in prebuilds:
        flight.cancelled = True
        if flight.workspace is not None:
            _write_cancel_file(flight.workspace)
    return bool(prebuilds)


def cancel_prebuilds() -> None:
    """Stop this process's prebuilds, for a launcher about to exit (#2649): a child
    stops itself only at its deadline, so it would otherwise outlive it."""
    _cancel_prebuilds()


def _write_cancel_file(workspace: Path) -> None:
    try:
        (workspace / _CANCEL_FILE_NAME).touch()
    except OSError:
        pass  # Its workspace has gone: the child has ended.


@contextlib.contextmanager
def _cross_worker_lock(directory: Path, key: str) -> Iterator[None]:
    """Hold `key` against other workers sharing `directory`.

    Polled with a non-blocking `flock` and a sleep, both cooperative under gevent: a
    blocking `flock` would stall the whole worker while another one builds. The
    holder only builds, and a child stops at its deadline, so one build holding it
    well past that is a stuck worker: this request fails rather than build beside
    it. The holder writes its `holder_tag` into the file, and the wait restarts
    whenever that changes, so builds one after another, of other keys in the same
    stripe or retries of this one, never fail it. A child build that fails records
    its error beside the cache entry, where the stripe's next holder can't
    overwrite it, and a worker that was already waiting for `key` raises it without
    building (see `_raise_shared_failure`). Where the directory can't be written or
    there is no `fcntl`, it builds unlocked.

    The lock is one of `BUILD_LOCK_STRIPES` files, never removed.
    """
    if fcntl is None:
        yield
        return

    lock_path = build_lock_path(directory, key)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        yield
        return

    waiting_since_ns = time.time_ns()
    try:
        _wait_for_lock(descriptor, lock_path, key, waiting_since_ns)
        _raise_shared_failure(directory, key, waiting_since_ns)
        _write_lock_file(descriptor, holder_tag(key))
        yield
    finally:
        os.close(descriptor)


def _wait_for_lock(
    descriptor: int, lock_path: Path, key: str, waiting_since_ns: int
) -> None:
    """Take the lock file, restarting the wait whenever its holder changes.

    A request doesn't wait for this worker's own prebuild of a report sharing the
    lock file, which may be minutes from its deadline: it stops it, as it would one
    holding its build slot. Nor does it wait through another report's build after
    the build of `key` it waited on failed: a holder change is when that build
    ended, so it raises the failure then (#2651).
    """
    flight = _flights_by_key.get(key)
    is_request = flight is None or not flight.background
    assert fcntl is not None
    holder = None
    deadline = 0.0
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            current = _lock_holder(descriptor)
            if holder is None or current != holder:
                _raise_shared_failure(lock_path.parent, key, waiting_since_ns)
                holder = current
                deadline = time.monotonic() + MAX_LOCK_WAIT_SECONDS
                if is_request:
                    _cancel_prebuilds(lock_path)
            elif time.monotonic() > deadline:
                raise _held_too_long(key, holder)
            time.sleep(CROSS_WORKER_POLL_SECONDS)


def _write_lock_file(descriptor: int, contents: bytes) -> None:
    # Only waiters read it, for their deadline and messages; a full disk mustn't
    # fail the build that holds the lock.
    try:
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, contents, 0)
    except OSError:
        pass


def _raise_shared_failure(directory: Path, key: str, waiting_since_ns: int) -> None:
    """Raise the error a build of `key` failed with while this worker waited for it.

    Workers waiting on that build would each build it again, each waiting through
    the others' retries: with N workers a hung report took N times its deadline to
    fail, and a large CSV that can't be read was read N times. They fail with a
    child build's error at once instead; an inline build records none. A request
    that arrives after the failure builds afresh, so a transient one isn't repeated,
    unless its own worker keeps the failure, as it does a second in a row
    (`_kept_outcome`).
    """
    record = read_failure(directory, key)
    if record is None:
        return
    # One dated later than now is from before the wall clock stepped back: it
    # would otherwise fail every request for `key` until the clock caught up.
    if not waiting_since_ns <= record.failed_ns <= time.time_ns():
        return
    error = _failure_from_record(record.kind, record.message)
    if error is not None:
        logger.error("Not building %s again: it failed while this worker waited", key)
        raise error


def holder_tag(key: str) -> bytes:
    """What a build writes into the lock file it holds: its key, then which build.

    The process and time tell apart two builds of one key in a row, such as another
    worker's retry after a failed build, so a waiter's deadline restarts for it.
    """
    return f"{key} {os.getpid()} {time.time_ns()}".encode()


def _lock_holder(descriptor: int) -> str:
    """The tag of the build holding a lock file, as it wrote it; "" if none."""
    try:
        return os.pread(descriptor, 1024, 0).decode(errors="replace")
    except OSError:
        return ""


def _held_too_long(key: str, holder: str) -> PerformanceReportBuildFailed:
    holder = holder.partition(" ")[0]
    if holder == key:
        logger.error("Another build of %s held its lock too long", key)
        waited_for = "another build of it"
    else:
        logger.error(
            "A build of %s held the lock %s shares too long", holder or "a report", key
        )
        waited_for = "a build of another report sharing its lock"
    return PerformanceReportBuildFailed(
        f"waited longer than {MAX_LOCK_WAIT_SECONDS} s for {waited_for}"
    )


def build_lock_path(directory: Path, key: str) -> Path:
    """The lock file `key`'s builds take: one of a fixed set, picked by its hash."""
    stripe = zlib.crc32(key.encode()) % BUILD_LOCK_STRIPES
    return directory / f"build-{stripe:02d}.lock"


def _build_in_child(
    source: FileSource, options: Any, directory: Path, key: str, max_bytes: int
) -> ReportFrame:
    workspace = _new_workspace(directory, source.size)
    flight = _flights_by_key.get(key)
    try:
        if flight is not None:
            flight.workspace = workspace
            if flight.cancelled:
                raise _PrebuildYielded("another build needed its build slot")
        command = [
            sys.executable,
            "-m",
            __name__,
            "--source",
            orjson.dumps(dataclasses.asdict(source)).decode(),
            "--options",
            orjson.dumps(dataclasses.asdict(options)).decode(),
            "--cache-directory",
            str(directory),
            "--cache-max-bytes",
            str(max_bytes),
            "--key",
            key,
            "--workspace",
            str(workspace),
            "--deadline-seconds",
            str(MAX_REPORT_BUILD_SECONDS),
        ]
        # The child's temporary files (tt-perf-report's CSVs) go in its workspace,
        # so they are removed with it even when the child is killed.
        environment = {**os.environ, "TMPDIR": str(workspace)}
        environment.update(TEMP=str(workspace), TMP=str(workspace))
        stderr_path = workspace / _STDERR_FILE_NAME
        try:
            with stderr_path.open("wb") as stderr:
                completed = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    # tt-perf-report prints; nothing on stdout is read.
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                    env=environment,
                    timeout=MAX_REPORT_BUILD_SECONDS + CHILD_EXIT_GRACE_SECONDS,
                )
        except subprocess.TimeoutExpired:
            _past_deadline(source, stderr_path)
        if completed.returncode == -signal.SIGINT and flight and flight.background:
            # Ctrl+C reached the child with the launcher that prebuilt it (#2649):
            # a shutdown, not a failure worth a traceback or a failure record.
            raise _PrebuildYielded("interrupted")
        return _child_report(source, key, options, workspace, completed.returncode)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _child_report(
    source: FileSource, key: str, options: Any, workspace: Path, returncode: int
) -> ReportFrame:
    """The report a child asked to build `key` with `options` left in `workspace`,
    having exited with `returncode`."""
    stderr_path = workspace / _STDERR_FILE_NAME
    if returncode == _PAST_DEADLINE_EXIT_CODE:
        _past_deadline(source, stderr_path)
    if returncode == _CANCELLED_EXIT_CODE:
        raise _PrebuildYielded("another build needed its build slot")
    stderr_tail = _tail(stderr_path)
    if returncode != 0:
        logger.error(
            "Performance report build of %s exited with %d: %s",
            source.path,
            returncode,
            stderr_tail,
        )
        raise PerformanceReportBuildFailed(f"exited with {returncode}")
    if stderr_tail:
        # A build that succeeds can still warn: a cache entry it couldn't
        # store, or a degraded report.
        logger.warning(
            "Performance report build of %s warned: %s", source.path, stderr_tail
        )

    # Kept whatever the outcome, as a child that refuses a range reads them first too.
    _keep_child_signposts(source, options.tracing_mode, workspace)
    result = orjson.loads((workspace / _RESULT_FILE_NAME).read_bytes())
    outcome = result["outcome"]
    if outcome == _Outcome.INVALID_SIGNPOST_RANGE:
        raise InvalidSignpostRange(result["message"])
    if outcome == _Outcome.OTHER_CODE:
        logger.error(
            "Performance report build of %s ran on code upgraded since this "
            "server started; restart it",
            source.path,
        )
        raise PerformanceReportBuildFailed(
            "ran on code upgraded since the server started"
        )
    if outcome == _Outcome.DATA_FORMAT:
        # The subclass stays in the child; every one is a 422 with its message.
        raise DataFormatError(result["message"])
    if outcome == _Outcome.NOT_FOUND:
        logger.info("Performance report %s was removed during its build", source.path)
        raise PerformanceReportFilesNotFoundException()
    # Not always the key asked for: a range the CSV ignores is under the one all
    # share, and a degraded report, never stored, has none. It names cache files.
    stored_under = result["key"]
    if stored_under not in (None, key) and stored_under != _ignored_range_key(
        source, options
    ):
        logger.error(
            "Performance report build of %s named an unexpected cache key: %r",
            source.path,
            stored_under,
        )
        raise PerformanceReportBuildFailed("returned an unexpected cache key")
    return ReportFrame((workspace / _FRAME_FILE_NAME).read_bytes(), stored_under)


def _ignored_range_key(source: FileSource, options: Any) -> Optional[str]:
    from ttnn_visualizer.csv_queries import ignored_range_key  # As in `_build`.

    return ignored_range_key(source, options)


def _past_deadline(source: FileSource, stderr_path: Path) -> NoReturn:
    logger.error(
        "Performance report build of %s ran past %d s: %s",
        source.path,
        MAX_REPORT_BUILD_SECONDS,
        _tail(stderr_path),
    )
    raise PerformanceReportBuildFailed(f"took longer than {MAX_REPORT_BUILD_SECONDS} s")


def _tail(path: Path) -> str:
    """The end of a child's stderr, never more than `MAX_LOGGED_CHILD_STDERR_BYTES`."""
    try:
        with path.open("rb") as stderr:
            stderr.seek(0, os.SEEK_END)
            stderr.seek(max(0, stderr.tell() - MAX_LOGGED_CHILD_STDERR_BYTES))
            return stderr.read().decode(errors="replace").strip()
    except OSError:
        return ""


def _new_workspace(directory: Path, csv_bytes: int) -> Path:
    """A fresh workspace for a child building a `csv_bytes` CSV, after removing any
    a dead worker left.

    Under the cache directory, where a worker that died mid-build left its child's
    frame. In the system's temporary directory if that can't be written, including
    a `builds` directory made while it could and since made read-only, or if its
    disk is nearly full: a directory can be made there with no room for the child's
    files, which would fail the build rather than only its entry.
    """
    parent = directory / WORKSPACE_DIRECTORY_NAME
    # Past the floor too: the cache's disk may be the app's database's.
    needed = (
        WORKSPACE_FREE_BYTES_PER_CSV_BYTE * csv_bytes
        + WORKSPACE_FREE_MARGIN_BYTES
        + MIN_FREE_BYTES_AFTER_WRITE
    )
    try:
        parent.mkdir(parents=True, exist_ok=True)
        _remove_abandoned_workspaces(parent)
        if shutil.disk_usage(parent).free >= needed:
            return Path(tempfile.mkdtemp(prefix="perf-report-build-", dir=parent))
    except OSError:
        pass
    return Path(tempfile.mkdtemp(prefix="perf-report-build-"))


def _remove_abandoned_workspaces(parent: Path) -> None:
    # A child stops itself at its deadline, and its workspace is last changed no
    # earlier than it was made, so one unchanged for longer belongs to no child.
    oldest = time.time() - 2 * (MAX_REPORT_BUILD_SECONDS + CHILD_EXIT_GRACE_SECONDS)
    for workspace in parent.iterdir():
        try:
            abandoned = workspace.stat().st_mtime < oldest
        except FileNotFoundError:
            continue
        if abandoned:
            shutil.rmtree(workspace, ignore_errors=True)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--options", required=True)
    parser.add_argument("--cache-directory", required=True, type=Path)
    # Optional, and storing nothing when absent: a child an older parent started
    # since an in-place upgrade gets none, and answers `OTHER_CODE` before storing.
    parser.add_argument("--cache-max-bytes", type=int, default=0)
    parser.add_argument("--key", required=True)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--deadline-seconds", type=float)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    # Its own deadline, from before its slow imports, so it stops even if its worker
    # has gone: a graceful restart doesn't wait for a prebuild's child.
    deadline = None
    if args.deadline_seconds is not None:
        deadline = threading.Timer(
            args.deadline_seconds, os._exit, args=(_PAST_DEADLINE_EXIT_CODE,)
        )
        deadline.daemon = True
        deadline.start()
    finished = threading.Event()
    watcher = threading.Thread(
        target=_exit_when_cancelled, args=(args.workspace, finished), daemon=True
    )
    watcher.start()
    try:
        return _build(args)
    finally:
        finished.set()
        if deadline is not None:
            deadline.cancel()


def _exit_when_cancelled(workspace: Path, finished: threading.Event) -> None:
    """Exit as soon as the parent cancels this build, until it has finished."""
    while not finished.wait(CANCEL_POLL_SECONDS):
        if (workspace / _CANCEL_FILE_NAME).exists():
            os._exit(_CANCELLED_EXIT_CODE)


def _build(args: argparse.Namespace) -> int:
    # Here, not at the top: `csv_queries` imports this module.
    from ttnn_visualizer.csv_queries import (
        build_report_json,
        range_checked_against,
        report_options,
    )

    source = FileSource(**orjson.loads(args.source))
    options = report_options(orjson.loads(args.options))
    result: Dict[str, Any]
    if entry_key(source, options) != args.key:
        # An in-place upgrade since the parent started: this interpreter loaded
        # other code, whose report must not be stored under the parent's key.
        result = {"outcome": _Outcome.OTHER_CODE}
        (args.workspace / _RESULT_FILE_NAME).write_bytes(orjson.dumps(result))
        return 0
    record = _hand_on_signposts(args.workspace, source, options.tracing_mode)
    try:
        if record is not None:
            # As the worker checks a range once it holds `record`, so both answer
            # alike and a range the CSV ignores is stored under the key all share.
            options = range_checked_against(record, options)
        # Always read first: a cheap miss under the key its worker just found empty,
        # but a range moved to the shared key may find the report already there.
        report = _stored_or_built(
            args.cache_directory,
            entry_key(source, options),
            lambda: build_report_json(source, options),
            args.cache_max_bytes,
        )
    except InvalidSignpostRange as error:
        result = {"outcome": _Outcome.INVALID_SIGNPOST_RANGE, "message": str(error)}
    except DataFormatError as error:
        result = {"outcome": _Outcome.DATA_FORMAT, "message": str(error)}
    except PerformanceReportFilesNotFoundException:
        result = {"outcome": _Outcome.NOT_FOUND}
    else:
        (args.workspace / _FRAME_FILE_NAME).write_bytes(report.frame)
        result = {"outcome": _Outcome.OK, "key": report.key}

    (args.workspace / _RESULT_FILE_NAME).write_bytes(orjson.dumps(result))
    return 0


def _hand_on_signposts(
    workspace: Path, source: FileSource, tracing_mode: bool
) -> Optional[SignpostsRecord]:
    """`source`'s signposts, written for the worker to keep, or None if they can't be
    read: only an optimisation, so the build goes on and reports any reason."""
    from ttnn_visualizer.csv_queries import signposts_record  # As in `_build`.

    try:
        record = signposts_record(source, tracing_mode)
        (workspace / _SIGNPOSTS_FILE_NAME).write_bytes(orjson.dumps(record))
    except (DataFormatError, OSError) as error:
        logger.warning("Not handing on the signposts of %s: %s", source.path, error)
        return None
    except Exception:
        logger.exception("Could not read the signposts of %s", source.path)
        return None
    return record


if __name__ == "__main__":
    sys.exit(main())
