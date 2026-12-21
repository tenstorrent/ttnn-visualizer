# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Performance reports kept on disk as zstd frames and gzip bodies, bounded by bytes.

The bound is `PERFORMANCE_REPORT_CACHE_MAX_BYTES`, passed to every write as
`max_bytes`; 0 stores nothing. A write is also skipped while it would leave less than
`MIN_FREE_BYTES_AFTER_WRITE` free on the cache's volume. #2647

A report costs seconds to build and its JSON is tens of megabytes, so an entry
outlives the worker that built it and is shared by every worker of the data
directory. Its key names everything the bytes depend on, so a rewritten CSV, an
upgraded tt-perf-report or visualizer, or another view never reads a stale entry.
Both encodings are sent to the browser as they are stored. #2333

Every entry's name starts with a hash of its report's folder, so deleting a report
finds and removes its entries without an index to keep in step. #2650
"""

import contextlib
import dataclasses
import functools
import gzip
import hashlib
import logging
import os
import shutil
import tempfile
import time
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
    Union,
)

import orjson
import zstd
from ttnn_visualizer.event_logging import get_application_version
from ttnn_visualizer.file_locks import can_flock, take_flock
from ttnn_visualizer.file_source import FileSource

logger = logging.getLogger(__name__)

# Under APP_DATA_DIRECTORY, which every worker and restart of one install shares.
PERFORMANCE_REPORT_CACHE_DIRECTORY_NAME = "performance-report-cache"


class ReportFrame(NamedTuple):
    """A report as a zstd frame, and the key it is stored under.

    `key` is None for a degraded report, which must not be stored or validated
    against.
    """

    frame: bytes
    key: Optional[str]


def performance_report_cache_directory(config: Mapping[str, Any]) -> Path:
    """Where an app with `config` keeps its performance reports."""
    return Path(config["APP_DATA_DIRECTORY"]) / PERFORMANCE_REPORT_CACHE_DIRECTORY_NAME


def performance_report_cache_max_bytes(config: Mapping[str, Any]) -> int:
    """The most bytes an app with `config` keeps there; 0 keeps none."""
    return config["PERFORMANCE_REPORT_CACHE_MAX_BYTES"]


# Bump by hand to drop every entry, for a change the code digest below can't see.
CACHE_FORMAT_VERSION = 1

# The cache shares its volume with the app's SQLite database, so a write that would
# leave less than this free evicts older entries to make room, and is skipped if
# they can't: the entry costs a rebuild later, while a database write that fails
# costs the request. Quoted in .env.sample's PERFORMANCE_REPORT_CACHE_MAX_BYTES text.
MIN_FREE_BYTES_AFTER_WRITE = 1 << 30

# A file's space is taken in whole blocks of its volume; this, where the volume's
# own block size can't be read.
_DEFAULT_BLOCK_BYTES = 4096

# Entries are written once per build and read on every hit, so a fast level: the
# ratio gained past it is a few percent for several times the build-path cost.
ENTRY_ZSTD_LEVEL = 3

# For a client that can't decode zstd: Safari and most scripts. On a 100k-row
# report (110 MB of JSON) level 6 took 0.5 s for 8.0 MB, against 0.2 s for 12.2 MB
# at level 1, beside a 17.7 s build.
GZIP_LEVEL = 6

ENTRY_SUFFIX = ".json.zst"
GZIP_SUFFIX = ".json.gz"
_TEMPORARY_SUFFIX = ".tmp"
# A failed child build's record, which other workers' requests waiting on that
# build read instead of building it again (#2651). Never an entry: not counted or
# evicted, though removed with its report's entries.
FAILURE_SUFFIX = ".failure.json"

# A worker killed mid-write (past GUNICORN_TIMEOUT) leaves its temporary file; one
# older than any write could take is swept with the evictions.
STALE_TEMPORARY_SECONDS = 60 * 60

# A failure record is read only by workers that were already waiting when it was
# written, and they read it as soon as the lock's holder changes. Longer than a
# build holds the lock (MAX_LOCK_WAIT_SECONDS, 360 s), so a waiter whose holder
# tag couldn't be written still finds it once it takes the lock itself.
FAILURE_RECORD_SECONDS = 10 * 60

# Records are swept by each worker at most this often, whenever it writes one, so
# a run of failures and no stored reports can't pile them up. #2651
FAILURE_SWEEP_INTERVAL_SECONDS = 60

# Unlinks one sweep makes at most, so a backlog after a burst is cleared over
# several sweeps rather than in one pass that stalls the worker's loop.
MAX_FAILURE_RECORDS_SWEPT = 256
_last_failure_sweep = -float("inf")

# The cache's total size, kept so a write needn't stat every entry (#2648): 89 ms
# at 30,000 entries. One file every writer shares, workers and the children that
# store large reports alike, read and rewritten under its `flock`. A `.lock` like
# the build locks, so the scan never counts or sweeps it.
SIZE_LEDGER_NAME = "cache-size.lock"

# Left by a write that scanned without the ledger because another writer held it
# too long: that write's bytes are missing from it, so its next holder rescans.
SIZE_LEDGER_STALE_NAME = "cache-size.stale"

# A full scan corrects the ledger at least this often, for bytes it can't see: a
# writer killed between its swap and its update, or entries removed by hand.
WRITES_BETWEEN_SCANS = 256

# A scan that has to evict leaves the cache at this share of its budget, not just
# under it: a full cache would otherwise pass its limit, and scan, on every write.
EVICTION_LOW_WATER_FRACTION = 0.9

# The ledger is held for one write and at most one scan, so a wait past this is a
# stuck holder: the write then scans unlocked, as it would without `fcntl`.
SIZE_LEDGER_POLL_SECONDS = 0.01
MAX_SIZE_LEDGER_WAIT_SECONDS = 10

# Its release decides the report rows and derived values, such as which
# `op_category` names exist.
_TT_PERF_REPORT_DISTRIBUTION = "tt-perf-report"


@functools.lru_cache(maxsize=None)
def tt_perf_report_version() -> Optional[str]:
    try:
        return distribution_version(_TT_PERF_REPORT_DISTRIBUTION)
    except PackageNotFoundError:
        return None


def _source_digest() -> Optional[str]:
    """SHA-256 over this package's Python source, tests aside.

    The release version moves only at release commits, while the report-building
    code moves between them, and every checkout, worktree and installed release of
    one version shares the data directory. The whole package rather than a list of
    report modules, so a new import can't be missed; 1.7 MB hashes in milliseconds.
    """
    package = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    try:
        for path in sorted(package.rglob("*.py")):
            relative = path.relative_to(package)
            if relative.parts[0] == "tests":
                continue
            digest.update(relative.as_posix().encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    except OSError:
        logger.warning("Could not read the visualizer's source to key reports")
        return None
    return digest.hexdigest()


# Read once, at import: the code that builds a report is the code this process
# loaded, not what an in-place upgrade has since put on disk.
_BUILDING_CODE = {
    "visualizer": get_application_version(),
    "tt_perf_report": tt_perf_report_version(),
    "source": _source_digest(),
}


# Hex characters of a report folder's hash that start each of its entries' names:
# 64 bits, so two folders sharing one is negligible.
REPORT_PREFIX_LENGTH = 16


def report_prefix(report_directory: Union[str, Path]) -> str:
    """What every entry of the report in `report_directory`, resolved, starts with.

    Not resolved here: a deleted report's folder is gone by the time its entries are.
    """
    return hashlib.sha256(str(report_directory).encode()).hexdigest()[
        :REPORT_PREFIX_LENGTH
    ]


def entry_key(source: FileSource, options: Any) -> str:
    """The entry name for a report of `source` built with `options`, a dataclass.

    Prefixed by the CSV's folder, the report's, so `remove_report_entries` can find
    every view of a deleted report. #2650
    """
    identity = {
        "format": CACHE_FORMAT_VERSION,
        "source": dataclasses.astuple(source),
        "code": _BUILDING_CODE,
        "options": dataclasses.asdict(options),
    }
    digest = hashlib.sha256(
        orjson.dumps(identity, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()
    return f"{report_prefix(Path(source.path).parent)}-{digest}"


def _entry_path(directory: Path, key: str) -> Path:
    return directory / f"{key}{ENTRY_SUFFIX}"


class FailureRecord(NamedTuple):
    """How a build of a key failed: the error's kind and message, and when."""

    kind: str
    message: str
    failed_ns: int


def _failure_path(directory: Path, key: str) -> Path:
    return directory / f"{key}{FAILURE_SUFFIX}"


def write_failure(directory: Path, key: str, kind: str, message: str) -> None:
    """Record that a build of `key` failed. A directory that can't be written costs
    only the record: the build's own error is raised either way."""
    record = {"kind": kind, "message": message, "failed_ns": time.time_ns()}
    try:
        directory.mkdir(parents=True, exist_ok=True)
        _swap_in(directory, _failure_path(directory, key), orjson.dumps(record))
    except OSError:
        logger.warning("Could not record the failed build of %s", key, exc_info=True)
    _sweep_failures(directory)


def _sweep_failures(directory: Path) -> None:
    """Remove expired failure records, unless this worker did so lately."""
    global _last_failure_sweep
    now = time.monotonic()
    if now - _last_failure_sweep < FAILURE_SWEEP_INTERVAL_SECONDS:
        return
    _last_failure_sweep = now
    oldest = time.time() - FAILURE_RECORD_SECONDS
    swept = 0
    try:
        with os.scandir(directory) as paths:
            for path in paths:
                if swept >= MAX_FAILURE_RECORDS_SWEPT:
                    break
                if path.name.endswith(FAILURE_SUFFIX):
                    # Unlocked: a fresh record swapped in between the stat and the
                    # unlink is lost, and its waiters build again, as they did
                    # before records. Locking each record's stripe to close that
                    # microsecond gap would cost every sweep far more.
                    with contextlib.suppress(FileNotFoundError):
                        if path.stat().st_mtime < oldest:
                            os.unlink(path.path)
                            swept += 1
    except OSError:
        logger.warning("Could not sweep failure records", exc_info=True)


def read_failure(directory: Path, key: str) -> Optional[FailureRecord]:
    """The record of a failed build of `key`, or None if there is none to read."""
    try:
        record = orjson.loads(_failure_path(directory, key).read_bytes())
        failure = FailureRecord(record["kind"], record["message"], record["failed_ns"])
    except (OSError, orjson.JSONDecodeError, KeyError, TypeError):
        return None
    if not (
        isinstance(failure.kind, str)
        and isinstance(failure.message, str)
        and isinstance(failure.failed_ns, int)
    ):
        return None
    return failure


def clear_failure(directory: Path, key: str) -> None:
    try:
        _failure_path(directory, key).unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove the failure record of %s", key, exc_info=True)


def read_entry(directory: Path, key: str) -> Optional[bytes]:
    """The stored zstd frame for `key`, or None.

    Not decoded here: entries are swapped in whole, so only disk damage could
    break one. The reader checks its structure (`frame_content_size`) or decodes it,
    and passes a bad one to `discard_entry`. Frames carry no checksum (python-zstd
    writes none), so damage inside the data that still decodes is served; that is
    left to the disk's own error correction.
    """
    path = _entry_path(directory, key)
    try:
        frame = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        logger.exception("Could not read performance report cache entry %s", path)
        return None

    try:
        # Eviction drops the least recently used first, by modification time.
        os.utime(path)
    except OSError:
        pass
    return frame


def compress_report(json_bytes: bytes) -> bytes:
    """A report's JSON as an entry's frame, also for one served but not stored."""
    return zstd.compress(json_bytes, ENTRY_ZSTD_LEVEL)


def gzip_report(json_bytes: bytes) -> bytes:
    """A report's JSON as a gzip body, for a client that can't decode zstd."""
    return gzip.compress(json_bytes, compresslevel=GZIP_LEVEL, mtime=0)


def decoded_report(
    report: ReportFrame, directory: Path, rebuild: Callable[[], ReportFrame]
) -> Tuple[ReportFrame, bytes]:
    """`report`'s JSON. A stored frame that won't decode is removed and rebuilt.

    Entries are swapped in whole, so only disk damage breaks one; a frame that was
    never stored was compressed just now and decodes.
    """
    try:
        return report, zstd.uncompress(report.frame)
    except zstd.Error:
        if report.key is None:
            raise
        discard_entry(directory, report.key)
    rebuilt = rebuild()
    return rebuilt, zstd.uncompress(rebuilt.frame)


_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_GZIP_MAGIC = b"\x1f\x8b"
# Frame_Content_Size's width by its flag, the top two bits of the frame header
# descriptor (RFC 8878 3.1.1.1.1); flag 0 means 1 byte if single-segment, else none.
_FCS_BYTES = (0, 2, 4, 8)
# Set only in a damaged header: a decoder must reject the frame (RFC 8878 3.1.1.1.1.4).
_RESERVED_BIT = 0x08


def frame_content_size(frame: bytes) -> Optional[int]:
    """The JSON size a zstd frame declares, or None if it isn't a whole frame.

    A structural check, not a decode: it reads the header, then steps over each
    block by its 3-byte header to the last one, which must end the file. So it
    rejects an empty, zero-filled, cut-short or foreign file before it is sent, in
    well under a millisecond, but not a flipped bit inside a block. python-zstd
    always records the content size.
    """
    if len(frame) < 6 or frame[:4] != _ZSTD_MAGIC:
        return None
    descriptor = frame[4]
    if descriptor & _RESERVED_BIT:
        return None
    single_segment = bool(descriptor & 0x20)
    offset = 5 + (0 if single_segment else 1) + (0, 1, 2, 4)[descriptor & 0x03]
    width = _FCS_BYTES[descriptor >> 6] or (1 if single_segment else 0)
    if width == 0 or len(frame) < offset + width:
        return None
    size = int.from_bytes(frame[offset : offset + width], "little")
    checksum_bytes = 4 if descriptor & 0x04 else 0
    if not _blocks_end_frame(frame, offset + width, checksum_bytes):
        return None
    # A 2-byte field stores the size less 256.
    return size + 256 if width == 2 else size


def _blocks_end_frame(frame: bytes, position: int, checksum_bytes: int) -> bool:
    """Whether the blocks from `position` run to a last block that ends `frame`.

    Each block header (RFC 8878 3.1.1.2) is 3 little-endian bytes: bit 0 marks the
    last block, bits 1-2 its type, the rest its size. An RLE block holds one byte
    whatever its size; type 3 is reserved, so never valid.

    An all-zero header, an empty raw block that isn't the last, is refused too: the
    RFC allows one, but python-zstd never wrote one in 1,327 frames across levels,
    threads and sizes, and zeros read as a run of them. Walked 3 bytes at a time, an
    18 MB frame zero-filled after its header took 777 ms to reject, on the loop.
    """
    while position + 3 <= len(frame):
        header = int.from_bytes(frame[position : position + 3], "little")
        block_type = (header >> 1) & 0x03
        if block_type == 3 or header == 0:
            return False
        position += 3 + (1 if block_type == 1 else header >> 3)
        if header & 0x01:
            return position + checksum_bytes == len(frame)
    return False


def gzip_matches(body: bytes, content_size: int) -> bool:
    """Whether `body` is a gzip stream that ends declaring `content_size` bytes.

    Its trailer's ISIZE is the size modulo 2**32. Like `frame_content_size`, a
    header-and-trailer check: it rejects an empty or cut-short body, not a corrupt
    one, whose CRC the browser checks.
    """
    if len(body) < 18 or body[:2] != _GZIP_MAGIC:
        return False
    return int.from_bytes(body[-4:], "little") == content_size % (1 << 32)


def read_gzip(directory: Path, key: str) -> Optional[bytes]:
    """The stored gzip body for `key`, or None. Keeps its entry recently used.

    Checked only structurally before it is sent, against its frame (see
    `gzip_matches`): verifying its CRC would mean inflating tens of megabytes on
    the server's loop for every hit.
    """
    path = _gzip_path(directory, key)
    try:
        body = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        logger.exception("Could not read performance report cache entry %s", path)
        return None

    with contextlib.suppress(OSError):
        os.utime(_entry_path(directory, key))
    return body


def discard_entry(directory: Path, key: str) -> None:
    path = _entry_path(directory, key)
    logger.warning("Removing damaged performance report cache entry %s", path)
    for damaged in (path, _gzip_path(directory, key)):
        try:
            damaged.unlink(missing_ok=True)
        except OSError:
            logger.exception(
                "Could not remove performance report cache entry %s", damaged
            )


def write_entry(
    directory: Path, key: str, json_bytes: bytes, *, max_bytes: int
) -> bytes:
    """Compress `json_bytes`, store it under `key` and return the frame.

    The gzip body is stored beside it, so serving a client without zstd never
    compresses on the server's loop. A directory that can't be written (read-only
    data directory, full disk) costs the entry, not the report. With a `max_bytes`
    of 0 nothing is stored, so the gzip body isn't made either.
    """
    frame = compress_report(json_bytes)
    if max_bytes == 0:
        return frame
    # The gzip body first: a reader that finds the frame then finds it too.
    _store(
        directory,
        key,
        [
            (_gzip_path(directory, key), gzip_report(json_bytes)),
            (_entry_path(directory, key), frame),
        ],
        max_bytes=max_bytes,
    )
    return frame


def write_gzip(directory: Path, key: str, body: bytes, *, max_bytes: int) -> None:
    """Store the gzip body of an entry whose own could not be stored or was damaged.

    Only beside its frame, and only if the pair fits the budget: a body alone is
    never read, since a request finds its report by the frame. A frame stored before
    the cache was turned off is still served, but gets no body.
    """
    if max_bytes == 0:
        return
    try:
        frame_bytes = _entry_path(directory, key).stat().st_size
    except OSError:
        return
    if frame_bytes + len(body) > max_bytes:
        return
    _store(directory, key, [(_gzip_path(directory, key), body)], max_bytes=max_bytes)
    if not _entry_path(directory, key).exists():
        # Another worker evicted the frame meanwhile; the body would be an orphan.
        with contextlib.suppress(OSError):
            _gzip_path(directory, key).unlink()


def remove_report_entries(directory: Path, report_directory: Path) -> None:
    """Remove every entry of the report that was in `report_directory`, resolved.

    Called as the report is removed, before its folder goes: its entries can never be
    served again, since every key covers its CSV, so they would only hold space until
    evicted. Its failure records go too, as they name its signposts (#2651). Never
    raises: an entry left behind only holds space, and must not stop the report going. Temporary files are left to the
    stale sweep, as a write may still be swapping one in. #2650
    """
    prefix = report_prefix(report_directory)
    removed_files = 0
    try:
        if not directory.is_dir():
            return
        with _size_ledger(directory) as ledger:
            try:
                removed_files, removed_bytes = _remove_report_files(directory, prefix)
            except OSError:
                # Some may be gone and some not: the next write scans.
                if ledger is not None:
                    _write_ledger(ledger, b"")
                raise
            if ledger is not None and removed_files:
                counted = _read_ledger(ledger)
                if counted is not None:
                    total, writes = counted
                    _write_ledger(
                        ledger, f"{max(0, total - removed_bytes)} {writes}".encode()
                    )
    except OSError:
        logger.warning(
            "Could not remove the performance report cache entries of %s",
            report_directory,
            exc_info=True,
        )
        return
    if removed_files:
        logger.info(
            "Removed %d performance report cache files of %s",
            removed_files,
            report_directory,
        )


def _remove_report_files(directory: Path, prefix: str) -> Tuple[int, int]:
    """Unlink the entries and failure records whose names start with `prefix`.

    Returns how many files went and the entries' bytes, which the ledger counts and
    records are not. Raises `OSError` partway, having removed some.
    """
    removed_files = removed_bytes = 0
    for path in directory.glob(f"{prefix}-*"):
        if _key_of(path.name) is not None:
            removed_bytes += _size_of(path)
        elif not path.name.endswith(FAILURE_SUFFIX):
            continue
        path.unlink(missing_ok=True)
        removed_files += 1
    return removed_files, removed_bytes


def _gzip_path(directory: Path, key: str) -> Path:
    return directory / f"{key}{GZIP_SUFFIX}"


def _store(
    directory: Path, key: str, files: List[Tuple[Path, bytes]], *, max_bytes: int
) -> None:
    """Write each of `key`'s `files` in turn, stopping at the first that fails.

    `key`'s own files are never evicted to make room for them. Nothing is written
    with a `max_bytes` of 0, nor while the write would leave less than
    `MIN_FREE_BYTES_AFTER_WRITE` free on the volume.
    """
    if max_bytes == 0:
        return
    incoming_bytes = sum(len(data) for _, data in files)
    path = files[-1][0]
    if incoming_bytes > max_bytes:
        # Storing it would evict every other entry and then this one itself.
        logger.warning(
            "Not storing performance report cache entry %s: %d bytes is over the "
            "cache's %d",
            path,
            incoming_bytes,
            max_bytes,
        )
        return
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with _size_ledger(directory) as ledger:
            # A file this write replaces is already counted, so only what it adds
            # needs room. Measured under the ledger, so a writer replacing the
            # same file meanwhile can't make the ledger count its bytes twice.
            added_bytes = incoming_bytes - sum(_size_of(path) for path, _ in files)
            # Under the ledger too, so two cache writers can't both take the last of
            # the room; without it, each writer racing for the last of it may pass
            # the floor by its entry.
            if not _has_room_after(
                directory, key, _peak_bytes(directory, files), ledger, path
            ):
                return
            if ledger is None:
                _evict_to_budget(
                    directory,
                    incoming_bytes=added_bytes,
                    keep=key,
                    max_bytes=max_bytes,
                    target_bytes=max_bytes,
                )
                for path, data in files:
                    _swap_in(directory, path, data)
            else:
                _store_counted(directory, key, files, added_bytes, ledger, max_bytes)
    except OSError:
        logger.warning(
            "Could not store performance report cache entry %s", path, exc_info=True
        )


def _has_room_after(
    directory: Path, key: str, peak_bytes: int, ledger: Optional[int], path: Path
) -> bool:
    """Whether the volume keeps `MIN_FREE_BYTES_AFTER_WRITE` free while a write
    taking up to `peak_bytes` lands, evicting the least recently used entries but
    `key`'s to make it so.

    Without that eviction, a full cache on a volume near the floor would refuse
    every write, and so never evict, staying on its old entries for good. Nothing
    is evicted when evicting every other entry still wouldn't make room: that would
    empty the cache and store nothing. Raises `OSError` if the volume can't be
    measured, which `_store` takes as no room.
    """
    shortfall = MIN_FREE_BYTES_AFTER_WRITE - (_free_bytes(directory) - peak_bytes)
    if shortfall > 0 and _evict_for_room(directory, key, shortfall):
        if ledger is not None:
            # Its count no longer matches the entries: the write's scan corrects it.
            _write_ledger(ledger, b"")
        shortfall = MIN_FREE_BYTES_AFTER_WRITE - (_free_bytes(directory) - peak_bytes)
    if shortfall <= 0:
        return True
    logger.warning(
        "Not storing performance report cache entry %s: it would leave less than %d "
        "bytes free on its volume, %d short",
        path,
        MIN_FREE_BYTES_AFTER_WRITE,
        shortfall,
    )
    return False


def _store_counted(
    directory: Path,
    key: str,
    files: List[Tuple[Path, bytes]],
    added_bytes: int,
    ledger: int,
    max_bytes: int,
) -> None:
    """`_store`'s write while it holds the size ledger, scanning only when needed.

    The files are swapped in under the ledger too, so another writer's eviction
    can't land between this total and this write.
    """
    try:
        counted = _read_ledger(ledger)
        stale = _consume_stale_mark(directory)
        if (
            counted is None
            or stale
            or counted[1] >= WRITES_BETWEEN_SCANS
            or counted[0] + added_bytes > max_bytes
        ):
            # Room is made, and stale temporary files swept, before this write
            # needs the space they hold.
            total = _evict_to_budget(
                directory,
                incoming_bytes=added_bytes,
                keep=key,
                max_bytes=max_bytes,
                target_bytes=int(max_bytes * EVICTION_LOW_WATER_FRACTION),
            )
            writes = 0
        else:
            total, writes = counted[0] + added_bytes, counted[1]
        for path, data in files:
            _swap_in(directory, path, data)
        _write_ledger(ledger, f"{total} {writes + 1}".encode())
    except OSError:
        # Part of the write may have landed, and a full disk may be full of stale
        # temporary files: the next write scans.
        _write_ledger(ledger, b"")
        raise


@contextlib.contextmanager
def _size_ledger(directory: Path) -> Iterator[Optional[int]]:
    """The size ledger's descriptor, held against every other writer; else None.

    None without `fcntl`, when the ledger can't be opened, or when another writer
    holds it past `MAX_SIZE_LEDGER_WAIT_SECONDS`. Polled with a non-blocking `flock`
    and a sleep, both cooperative under gevent. A writer storing a built report
    already holds its build lock, and nothing holding the ledger takes one, so the
    two can't deadlock.
    """
    if not can_flock():
        # Windows, where every write scans the cache as before #2648.
        yield None
        return
    try:
        descriptor = os.open(
            directory / SIZE_LEDGER_NAME, os.O_CREAT | os.O_RDWR, 0o644
        )
    except OSError:
        yield None
        return
    try:
        if _take_ledger(descriptor):
            yield descriptor
            return
        try:
            yield None
        finally:
            # Marked once the write has landed, so the scan the mark asks for
            # counts it.
            with contextlib.suppress(OSError):
                (directory / SIZE_LEDGER_STALE_NAME).touch()
    finally:
        os.close(descriptor)


def _consume_stale_mark(directory: Path) -> bool:
    """Whether a write since the ledger was last held left it short. Removed before
    the scan it calls for, so a mark left during that scan asks for another."""
    try:
        (directory / SIZE_LEDGER_STALE_NAME).unlink()
    except FileNotFoundError:
        return False
    return True


def _take_ledger(descriptor: int) -> bool:
    if take_flock(descriptor, MAX_SIZE_LEDGER_WAIT_SECONDS, SIZE_LEDGER_POLL_SECONDS):
        return True
    logger.warning(
        "Another writer held the performance report cache size ledger too long; "
        "scanning the cache instead"
    )
    return False


def _read_ledger(descriptor: int) -> Optional[Tuple[int, int]]:
    """The cache's counted bytes and writes since its last scan, or None if unset."""
    try:
        total, writes = os.pread(descriptor, 64, 0).split()
        counted = int(total), int(writes)
    except ValueError:
        return None
    return counted if min(counted) >= 0 else None


def _write_ledger(descriptor: int, contents: bytes) -> None:
    # In place, not through `file_locks.replace_file`: the ledger is the file its lock
    # is held on, which a rename would swap from under the other writers. A ledger cut
    # short by a killed writer reads as unset, and costs one scan.
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, contents, 0)


def _free_bytes(directory: Path) -> int:
    """Bytes free on `directory`'s volume to an unprivileged writer, as `statvfs`'s
    `f_bavail`: the room this app can use. Raises `OSError` if it can't be measured,
    which `_store` takes as no room."""
    return shutil.disk_usage(directory).free


def _peak_bytes(directory: Path, files: List[Tuple[Path, bytes]]) -> int:
    """The most of the volume a write of `files` takes at once: each file whole, in
    whole blocks, since `_swap_in` writes its temporary copy beside the file it
    replaces before that one goes. A file it replaces only gives space back, so
    their sum bounds every step. Plus a block for the size ledger, which a write
    may find new or emptied and fill again. Raises `OSError` if the volume can't be
    measured."""
    block = _block_bytes(directory)
    return block + sum(_in_blocks(len(data), block) for _, data in files)


def _in_blocks(size: int, block: int) -> int:
    """The space `size` bytes take on a volume allocating `block` bytes at a time."""
    return -(-size // block) * block


def _block_bytes(directory: Path) -> int:
    """The unit `directory`'s volume allocates in, as `statvfs`'s `f_frsize`."""
    statvfs = getattr(os, "statvfs", None)
    if statvfs is None:  # Windows
        return _DEFAULT_BLOCK_BYTES
    return statvfs(directory).f_frsize or _DEFAULT_BLOCK_BYTES


def _size_of(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _swap_in(directory: Path, path: Path, data: bytes) -> None:
    # A unique temporary name per write and an atomic swap, so a reader never sees
    # half an entry and two workers writing one key cannot clobber each other's
    # file mid-write.
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=_TEMPORARY_SUFFIX, dir=directory
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as temporary_file:
            temporary_file.write(data)
        temporary_path.replace(path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def _evict_to_budget(
    directory: Path, incoming_bytes: int, keep: str, max_bytes: int, target_bytes: int
) -> int:
    """Scan the cache and, if it would pass `max_bytes`, evict to `target_bytes`.

    Returns its size once the incoming write lands. An entry's frame and gzip body
    are counted and evicted together, as recently used as the later of the two.
    Stale temporary files are swept on the way.
    """
    entries = _scan_entries(directory)
    total = incoming_bytes + sum(size for _, size, _ in entries.values())
    if total <= max_bytes:
        return total
    for _, size, paths in _least_recently_used(entries, keep):
        if total <= target_bytes:
            break
        # Another worker may have evicted it first, which serves the same end.
        for path in paths:
            path.unlink(missing_ok=True)
        total -= size
    return total


def _evict_for_room(directory: Path, keep: str, shortfall: int) -> bool:
    """Evict the least recently used entries but `keep`'s until `shortfall` bytes
    of the volume are free again, unless all of them together hold less; returns
    whether it did. Counted in whole blocks, as `_peak_bytes` counts the write:
    a small entry frees far more of the volume than its bytes."""
    block = _block_bytes(directory)
    evictable = [
        (sum(_in_blocks(_size_of(path), block) for path in paths), paths)
        for _, _, paths in _least_recently_used(_scan_entries(directory), keep)
    ]
    if sum(held for held, _ in evictable) < shortfall:
        return False
    freed = 0
    for held, paths in evictable:
        if freed >= shortfall:
            break
        for path in paths:
            path.unlink(missing_ok=True)
        freed += held
    return True


def _least_recently_used(
    entries: Dict[str, Tuple[float, int, List[Path]]], keep: str
) -> List[Tuple[float, int, List[Path]]]:
    return sorted(
        (entry for key, entry in entries.items() if key != keep),
        key=lambda entry: entry[0],
    )


def _scan_entries(directory: Path) -> Dict[str, Tuple[float, int, List[Path]]]:
    """Each entry's last use, bytes and files, by key; stale temporary files and
    expired failure records are swept on the way."""
    entries: Dict[str, Tuple[float, int, List[Path]]] = {}
    now = time.time()
    for path in directory.iterdir():
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        key = _key_of(path.name)
        if key is not None:
            used, size, paths = entries.get(key, (0.0, 0, []))
            entries[key] = (max(used, stat.st_mtime), size + stat.st_size, paths)
            paths.append(path)
        elif now - stat.st_mtime > _sweep_age(path.name):
            # A failure record replaced since the stat goes too: see
            # `_sweep_failures`.
            path.unlink(missing_ok=True)
    return entries


def _sweep_age(name: str) -> float:
    """How old a file that isn't an entry gets before a scan removes it; never, for
    one such as a build lock or the size ledger."""
    if name.endswith(_TEMPORARY_SUFFIX):
        return STALE_TEMPORARY_SECONDS
    if name.endswith(FAILURE_SUFFIX):
        return FAILURE_RECORD_SECONDS
    return float("inf")


def _key_of(name: str) -> Optional[str]:
    for suffix in (ENTRY_SUFFIX, GZIP_SUFFIX):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return None
