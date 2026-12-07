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
"""

import argparse
import contextlib
import dataclasses
import functools
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import orjson
from ttnn_visualizer.exceptions import (
    DataFormatError,
    InvalidSignpostRange,
    PerformanceReportBuildFailed,
)
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.perf_report_cache import (
    ReportFrame,
    compress_report,
    entry_key,
    read_entry,
    write_entry,
)

try:
    import fcntl
except ImportError:  # Windows, where a local install serves one user.
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# A CSV below this builds in the worker. A child spends ~1.4 s importing pandas,
# matplotlib and tt-perf-report before it starts, while 1-4 MB captures (1.7k-3k
# rows) built in 0.13-0.22 s inline: at this size an inline build blocks the loop
# for well under a second, less than a child would add to the request.
MAX_INLINE_REPORT_CSV_BYTES = 8 << 20

# Builds running in children at once, per worker: each holds a capture's frames in
# memory (a build peaks at ~4-7x the CSV), so uploads on a hosted server can't
# start one per request.
MAX_CONCURRENT_REPORT_BUILDS = 2

# A child still running past this is killed. The worker's loop never waits on it
# blocked, so this need not sit under GUNICORN_TIMEOUT; it only stops a hung build.
# Cold builds take 11-17 s at 50k rows, so this leaves room for several times that.
MAX_REPORT_BUILD_SECONDS = 300

# How often a request polls for another worker's build of the same key to end.
CROSS_WORKER_POLL_SECONDS = 0.1

# A holder builds for at most MAX_REPORT_BUILD_SECONDS, plus reading and storing.
MAX_LOCK_WAIT_SECONDS = MAX_REPORT_BUILD_SECONDS + 60

# Keys share this many lock files, picked by hash. A fixed set never grows with the
# views requested and is never removed, so every worker always locks the same
# inode; two keys in one stripe only build one after the other.
BUILD_LOCK_STRIPES = 64

# The tail of a failed child's stderr kept in the log.
MAX_LOGGED_CHILD_STDERR_CHARS = 4_000

_RESULT_FILE_NAME = "result.json"
_FRAME_FILE_NAME = "report.json.zst"

# A build's JSON, and whether it is healthy enough to store.
InlineBuild = Callable[[], Tuple[bytes, bool]]


class _Outcome:
    OK = "ok"
    INVALID_SIGNPOST_RANGE = "invalid_signpost_range"
    DATA_FORMAT = "data_format"
    OTHER_CODE = "other_code"


@dataclasses.dataclass
class _Flight:
    """One build of a key, which every request for that key waits on."""

    done: threading.Event
    report: Optional[ReportFrame] = None
    error: Optional[BaseException] = None


_flights_by_key: Dict[str, _Flight] = {}
_flights_lock = threading.Lock()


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
) -> ReportFrame:
    """The report as a zstd frame: the stored entry, or one built once for `key`.

    `options` is the report's options dataclass. `build_inline` builds it in this
    process, for a CSV too small to be worth a child. A degraded report is returned
    with no key and never stored; a failed build raises the same exception to every
    request waiting on it.
    """
    frame = read_entry(directory, key)
    if frame is not None:
        return ReportFrame(frame, key)

    with _flights_lock:
        flight = _flights_by_key.get(key)
        is_leader = flight is None
        if flight is None:
            flight = _flights_by_key[key] = _Flight(threading.Event())

    if not is_leader:
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        assert flight.report is not None
        return flight.report

    try:
        flight.report = _build_once_across_workers(
            source, options, directory, key, build_inline
        )
        return flight.report
    except BaseException as error:
        flight.error = error
        raise
    finally:
        with _flights_lock:
            del _flights_by_key[key]
        flight.done.set()


def start_prebuild(
    source: FileSource,
    options: Any,
    directory: Path,
    key: str,
    build_inline: InlineBuild,
) -> bool:
    """Build `key` in the background, so the first view of it is a hit.

    Only for a CSV a child would build: a smaller one builds on demand in about as
    long as a prebuild would take to start, and a prebuild in the worker would stall
    the loop unasked. Returns whether one was started. A failure is logged, never
    raised: the request that wanted it will build it again and report the error.
    """
    if source.size < MAX_INLINE_REPORT_CSV_BYTES:
        return False

    def _prebuild() -> None:
        try:
            report_frame(source, options, directory, key, build_inline)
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
) -> ReportFrame:
    if source.size < MAX_INLINE_REPORT_CSV_BYTES:
        with _cross_worker_lock(directory, key):
            # Another worker may have stored it while this one waited for the lock.
            frame = read_entry(directory, key)
            if frame is not None:
                return ReportFrame(frame, key)
            report_json, healthy = build_inline()
            if healthy:
                return ReportFrame(write_entry(directory, key, report_json), key)
            return ReportFrame(compress_report(report_json), None)

    # The slot is taken before the lock, so a worker holds the lock only while it
    # builds, never while it queues: how long the lock is held stays bounded.
    with _build_slots(), _cross_worker_lock(directory, key):
        frame = read_entry(directory, key)
        if frame is not None:
            return ReportFrame(frame, key)
        return _build_in_child(source, options, directory, key)


@contextlib.contextmanager
def _cross_worker_lock(directory: Path, key: str) -> Iterator[None]:
    """Hold `key` against other workers sharing `directory`.

    Polled with a non-blocking `flock` and a sleep, both cooperative under gevent: a
    blocking `flock` would stall the whole worker while another one builds. The
    holder only builds, and a child is killed at its deadline, so a lock held well
    past that is a stuck worker: this request fails rather than build beside it.
    Where the directory can't be written or there is no `fcntl`, it builds unlocked.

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

    deadline = time.monotonic() + MAX_LOCK_WAIT_SECONDS
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    logger.error("Another build of %s held its lock too long", key)
                    raise PerformanceReportBuildFailed(
                        f"waited longer than {MAX_LOCK_WAIT_SECONDS} s for "
                        "another build of it"
                    )
                time.sleep(CROSS_WORKER_POLL_SECONDS)
        yield
    finally:
        os.close(descriptor)


def build_lock_path(directory: Path, key: str) -> Path:
    """The lock file `key`'s builds take: one of a fixed set, picked by its hash."""
    stripe = zlib.crc32(key.encode()) % BUILD_LOCK_STRIPES
    return directory / f"build-{stripe:02d}.lock"


def _build_in_child(
    source: FileSource, options: Any, directory: Path, key: str
) -> ReportFrame:
    workspace = Path(tempfile.mkdtemp(prefix="perf-report-build-"))
    try:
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
            "--key",
            key,
            "--workspace",
            str(workspace),
        ]
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                # tt-perf-report prints; nothing on stdout is read.
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=MAX_REPORT_BUILD_SECONDS,
            )
        except subprocess.TimeoutExpired:
            logger.error(
                "Performance report build of %s ran past %d s",
                source.path,
                MAX_REPORT_BUILD_SECONDS,
            )
            raise PerformanceReportBuildFailed(
                f"took longer than {MAX_REPORT_BUILD_SECONDS} s"
            )

        if completed.returncode != 0:
            stderr = completed.stderr.decode(errors="replace")
            logger.error(
                "Performance report build of %s exited with %d: %s",
                source.path,
                completed.returncode,
                stderr[-MAX_LOGGED_CHILD_STDERR_CHARS:],
            )
            raise PerformanceReportBuildFailed(f"exited with {completed.returncode}")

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
        frame = (workspace / _FRAME_FILE_NAME).read_bytes()
        return ReportFrame(frame, key if result["healthy"] else None)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--options", required=True)
    parser.add_argument("--cache-directory", required=True, type=Path)
    parser.add_argument("--key", required=True)
    parser.add_argument("--workspace", required=True, type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    # Here, not at the top: `csv_queries` imports this module.
    from ttnn_visualizer.csv_queries import build_report_json, report_options

    source = FileSource(**orjson.loads(args.source))
    options = report_options(orjson.loads(args.options))
    result: Dict[str, Any]
    if entry_key(source, options) != args.key:
        # An in-place upgrade since the parent started: this interpreter loaded
        # other code, whose report must not be stored under the parent's key.
        result = {"outcome": _Outcome.OTHER_CODE}
        (args.workspace / _RESULT_FILE_NAME).write_bytes(orjson.dumps(result))
        return 0
    try:
        report_json, healthy = build_report_json(source, options)
    except InvalidSignpostRange as error:
        result = {"outcome": _Outcome.INVALID_SIGNPOST_RANGE, "message": str(error)}
    except DataFormatError as error:
        result = {"outcome": _Outcome.DATA_FORMAT, "message": str(error)}
    else:
        if healthy:
            frame = write_entry(args.cache_directory, args.key, report_json)
        else:
            frame = compress_report(report_json)
        (args.workspace / _FRAME_FILE_NAME).write_bytes(frame)
        result = {"outcome": _Outcome.OK, "healthy": healthy}

    (args.workspace / _RESULT_FILE_NAME).write_bytes(orjson.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
