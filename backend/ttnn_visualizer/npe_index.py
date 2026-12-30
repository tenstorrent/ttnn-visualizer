# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Proof-of-concept on-demand index for large NPE reports (#861).

A single NPE report can decompress to ~900 MB of JSON, which the browser cannot
parse in one shot (V8 string limit) and which no one ever views in full — a seek
renders only the transfers active at one timestep (~tens of them). This builds a
timestep-keyed SQLite index once, so the frontend can fetch just the visible
window (~135 KB) instead of the whole payload.

The build parses the whole object in memory. The agent's `noc_congestion` reads a
trace a timestep at a time (`streamed_link_demand`); a build reading the same way would
bound its peak RSS on the multi-user hosted path, once its walk of the JSON is split
from the link-demand rules it applies. `trace_link_demand`, the same read of a parsed
trace, is the reference the tests hold the streamed read to.
"""

import contextlib
import glob
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import (
    Any,
    BinaryIO,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    NoReturn,
    Optional,
    Tuple,
    cast,
)

import orjson
import zstd
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.npe_link_demand import (
    LINK_DEMAND_INDEX,
    architecture_link_bandwidth,
    convert_link_demand,
    link_bandwidth,
    traced_link_bandwidth,
)
from ttnn_visualizer.read_only_sqlite import read_only_connection

try:
    import fcntl
except (
    ImportError
):  # Windows local installs lack fcntl; single-user, in-process lock suffices.
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _open_index(db_path: Path) -> sqlite3.Connection:
    """An index this app built, opened read-only. No deadline: its tables are the
    app's own, and reading every timestep of a large local trace may take SQLite
    longer than a report's read may."""
    return read_only_connection(db_path, deadline=False)


# Serialises index builds within a single process; the file lock below extends
# that across gunicorn worker processes.
_BUILD_LOCK = threading.Lock()

INDEX_SUFFIX = ".npeidx.sqlite"

# Bump when the schema or build logic changes so stale caches are rebuilt.
# 5: carries `soc_descriptor` in meta, so a report-supplied SoC descriptor
#    survives the windowed path as well as the whole-file one. #1776
# 6: carries `has_fabric_events` in meta, so the windowed event filter is decided
#    for the whole trace rather than per window. #2356
# 7: keyed by the trace's whole identity, not only its mtime, so another trace
#    copied to the same path with the same mtime is not read from the old index.
# 8: stores link demand in percent of a link's bandwidth, where it was in bytes per
#    cycle, and carries `link_bandwidth` in meta. #2826
INDEX_VERSION = 8

_TRANSFER_INSERT_BATCH = 5000

# Kept under SQLITE_MAX_VARIABLE_NUMBER (999 on sqlite < 3.32) so a busy timestep's
# active-transfer IN-list is chunked rather than overflowing the bind-var limit.
_TRANSFER_QUERY_CHUNK = 900

# Columnar summary column order (single source of truth for the SELECT and the
# positional dict in read_summary). MUST stay in lock-step with the frontend
# NPE_SUMMARY_COLUMN_KEYS (src/model/NPEModel.ts) — a reorder on either side
# silently mismaps the timeline heat bar. `t` is the array index, so it's omitted.
_SUMMARY_COLUMNS = (
    "start_cycle",
    "end_cycle",
    "avg_link_demand",
    "avg_link_util",
    "max_link_demand",
    "mcast_write_link_util",
    "active_count",
)

# Optional 6th slot of a link_demand row: the client-computed fabric-event scope. Real
# reports omit it (rows are 5-tuples); see _drop_null_scopes for why a trailing null is
# dropped.
_FABRIC_EVENT_SCOPE_INDEX = 5

# The UI never renders more than 3 fractional digits (formatPercentage(..., 3)),
# so store floats truncated to match — this trims the up-front summary payload by
# ~36% and each window's link_demand by ~34% (#861). Truncation is ~3x cheaper
# than round() at index-build scale and yields an identical short JSON repr. Link
# demand alone is rounded, as `convert_link_demand` explains.
_TRUNCATE_DECIMALS = 3
_TRUNCATE_SCALE = 10**_TRUNCATE_DECIMALS


def truncate(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return int(value * _TRUNCATE_SCALE) / _TRUNCATE_SCALE


def _as_int(value: Optional[float]) -> Optional[int]:
    # Cycle counts are integers stored as `X.0` floats; drop the redundant ".0".
    return int(value) if value is not None else None


def _drop_null_scopes(link_demand: list) -> None:
    # Mutates in place — the parsed object is discarded after the build.
    for entry in link_demand:
        # Drop an absent fabric scope rather than ship a trailing null: the
        # frontend reads slot 5 as "unset" only when it's `undefined` (a 5-tuple),
        # so a serialized `null` would wrongly count as a present scope and
        # mis-annotate FABRIC/LOCAL/BOTH. Real reports are 5-tuples; this guards
        # one that carries an explicit null.
        if (
            len(entry) > _FABRIC_EVENT_SCOPE_INDEX
            and entry[_FABRIC_EVENT_SCOPE_INDEX] is None
        ):
            del entry[_FABRIC_EVENT_SCOPE_INDEX:]


def _truncate_noc(noc: dict) -> dict:
    for noc_data in noc.values():
        for key, value in noc_data.items():
            if type(value) is float:
                noc_data[key] = truncate(value)
    return noc


def get_index_path(npe_path: str) -> Path:
    return Path(f"{npe_path}{INDEX_SUFFIX}")


# Folder under the app data directory holding the indexes of traces the app does not
# own: a performance report's `npe_viz` traces live in the report's folder, which may
# be the user's own TT-Metal tree or read-only, so their index is not written beside them.
CACHED_INDEX_DIRECTORY_NAME = "npe-indexes"

# Hex digits of the resolved trace path's SHA-256 that name its cached index: 64 bits,
# so two traces sharing one is negligible.
_CACHED_INDEX_NAME_LENGTH = 16


def cached_index_directory(config: Mapping[str, Any]) -> Path:
    """Where an app with `config` keeps the indexes of performance reports' traces."""
    return Path(config["APP_DATA_DIRECTORY"]) / CACHED_INDEX_DIRECTORY_NAME


def get_cached_index_path(npe_path: Path, cache_directory: Path) -> Path:
    """Where the index of `npe_path` goes when it is not written beside the trace.

    Named by the resolved path, so a trace keeps one index however it is reached. A
    trace rewritten or replaced in place is still caught by the index's stored identity.
    """
    digest = hashlib.sha256(str(npe_path.resolve()).encode()).hexdigest()
    return cache_directory / f"{digest[:_CACHED_INDEX_NAME_LENGTH]}{INDEX_SUFFIX}"


def cached_index_paths(trace_folder: Path, cache_directory: Path) -> List[Path]:
    """The cached index of every trace in `trace_folder`, whether built or not.

    Worked out while the folder exists, since an index is named by its trace's resolved
    path. A link out of the folder is left out: the routes refuse it, so it has no index.
    """
    try:
        folder = trace_folder.resolve()
        entries = list(folder.iterdir()) if folder.is_dir() else []
    except OSError:
        return []
    paths = set()
    for entry in entries:
        try:
            if entry.resolve().parent == folder and entry.is_file():
                paths.add(get_cached_index_path(entry, cache_directory))
        except OSError:
            continue
    return sorted(paths)


def remove_cached_indexes(db_paths: Iterable[Path]) -> None:
    """Remove these cached indexes with their build locks and temporary files. Never
    raises: called as the report they belong to is removed, before it goes, and a file
    left behind only holds space.

    One still being read or built goes too, as its trace is going, though its lock stays
    for an eviction to sweep once released (see `_unlink_index_files`). A build still
    running for one of them fails to swap its index in.
    """
    for db_path in db_paths:
        _remove_index(db_path)


_TEMPORARY_SUFFIX = ".tmp"
_LOCK_SUFFIX = ".lock"

# A build's temporary file as `_build_index`'s `mkstemp` names it: the index's name, a
# random part without dots, the suffix. The index is the longest name that fits, so
# another index whose name starts with this one's keeps its own temporary files, as
# with uploads `a.json` and `a.json.npeidx.sqlite.b.json` side by side.
_TEMPORARY_NAME = re.compile(
    rf"(?P<index>.*{re.escape(INDEX_SUFFIX)})\.[^.]+{re.escape(_TEMPORARY_SUFFIX)}"
)

# An index used this recently is never evicted: it may have just been built, for a
# request about to take its read lock. Also how stale its mtime may grow before a read
# refreshes it, so a burst of seeks doesn't write its inode on each one.
_RECENT_USE_SECONDS = 60


def _lock_path(db_path: Path) -> Path:
    return Path(f"{db_path}{_LOCK_SUFFIX}")


def index_name_of(name: str) -> Optional[str]:
    """The name of the index a file of an index folder belongs to: the index itself,
    its lock, or a build's temporary file. None for any other file."""
    if name.endswith(INDEX_SUFFIX):
        return name
    if name.endswith(f"{INDEX_SUFFIX}{_LOCK_SUFFIX}"):
        return name[: -len(_LOCK_SUFFIX)]
    return _temporary_index_name(name)


def _temporary_index_name(name: str) -> Optional[str]:
    """The name of the index whose build's temporary file this is, None for any
    other file."""
    found = _TEMPORARY_NAME.fullmatch(name)
    return found["index"] if found else None


class _IndexFiles(NamedTuple):
    """An index's files in a scan: when it was last used, their bytes, whether the
    index itself is among them, and its builds' temporary files."""

    used: float
    size: int
    built: bool
    temporary: Tuple[Path, ...] = ()


def _evict_cached_indexes(directory: Path, max_bytes: int, keep: Path) -> None:
    """Bring the indexes in `directory` within `max_bytes`, least recently used first.

    An index's lock and any temporary file of a build go with it; such files left
    without an index, by a killed or failed build, go whatever the total. One being
    built or read, or used in the last `_RECENT_USE_SECONDS`, is skipped, as is `keep`,
    so the folder passes `max_bytes` only by those. Run after each build, the only time
    it grows, so a scan, which reads only the folder's listing, never runs for a read.
    Never raises: the build it follows has succeeded whatever happens here.
    """
    files_by_index_name: Dict[str, _IndexFiles] = {}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = index_name_of(entry.name)
                if name is None:
                    continue
                try:
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                files = files_by_index_name.get(name, _IndexFiles(0.0, 0, False))
                if entry.name == name:
                    files = files._replace(used=stat.st_mtime, built=True)
                elif entry.name.endswith(_TEMPORARY_SUFFIX):
                    files = files._replace(
                        temporary=(*files.temporary, directory / entry.name)
                    )
                files_by_index_name[name] = files._replace(
                    size=files.size + stat.st_size
                )
    except OSError:
        logger.warning(f"Could not scan cached NPE indexes in {directory}")
        return

    total = sum(files.size for files in files_by_index_name.values())
    recent = time.time() - _RECENT_USE_SECONDS
    # Leftovers without an index first, then the least recently used.
    for name, files in sorted(
        files_by_index_name.items(), key=lambda item: (item[1].built, item[1].used)
    ):
        if files.built and (total <= max_bytes or files.used > recent):
            # Sorted by use, so every index after this one is as recent.
            break
        if name != keep.name and _remove_index(directory / name, unless_changed=files):
            total -= files.size
    if total > max_bytes:
        logger.warning(
            f"Cached NPE indexes in {directory} hold {total:,} bytes, past "
            f"{max_bytes:,}: the rest are in use or were used in the last "
            f"{_RECENT_USE_SECONDS} s"
        )


def _remove_index(
    db_path: Path, *, unless_changed: Optional[_IndexFiles] = None
) -> bool:
    """Remove the index at `db_path` with its lock and temporary files; whether its
    files went.

    Given `unless_changed`, as an eviction's scan found it, none go while it is being
    built or read, nor once it has been built or used since that scan: another worker
    may have rebuilt or read it between the scan and this lock.
    """
    evicting = unless_changed is not None
    # An eviction removes the temporary files its scan found, so a pass over the folder
    # lists it once; another removal looks for them.
    temporary = unless_changed.temporary if unless_changed is not None else None
    if fcntl is None:
        # Windows refuses to remove a file that is open, so one in use stays.
        if evicting and _changed_since(db_path, cast(_IndexFiles, unless_changed)):
            return False
        return _unlink_index_files(db_path, holding_lock=True, temporary=temporary)
    try:
        fd = _take_lock(db_path, fcntl.LOCK_EX, wait=False)
    except OSError:
        fd = None
    if evicting and fd is None:
        return False
    try:
        if evicting and _changed_since(db_path, cast(_IndexFiles, unless_changed)):
            return False
        return _unlink_index_files(
            db_path, holding_lock=fd is not None, temporary=temporary
        )
    finally:
        if fd is not None:
            os.close(fd)


def _changed_since(db_path: Path, scanned: _IndexFiles) -> bool:
    """Whether the index has been built or used since a scan found it as `scanned`."""
    try:
        used = db_path.stat().st_mtime
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return not scanned.built or used > scanned.used


def _unlink_index_files(
    db_path: Path, *, holding_lock: bool, temporary: Optional[Iterable[Path]] = None
) -> bool:
    """Unlink an index, its temporary files and, if `holding_lock`, its lock.

    The temporary files are `temporary` where given, else looked for in the folder.
    Only the lock's holder unlinks it: a lock taken on an unlinked file is retaken at
    the path (see `_take_lock`), which holds only while nobody else can be holding the
    one unlinked. The lock goes last, so whoever opens it meanwhile waits on this hold.
    """
    if temporary is None:
        temporary = _temporary_files(db_path)
    paths = [db_path, *temporary]
    if holding_lock:
        paths.append(_lock_path(db_path))
    try:
        for path in paths:
            path.unlink(missing_ok=True)
    except OSError:
        logger.warning(f"Could not remove cached NPE index {db_path}")
        return False
    logger.info(f"Removed cached NPE index {db_path}")
    return True


def _temporary_files(db_path: Path) -> List[Path]:
    """The temporary files of the index's builds, as `_build_index` names them."""
    return [
        path
        for path in db_path.parent.glob(
            f"{glob.escape(db_path.name)}.*{_TEMPORARY_SUFFIX}"
        )
        if _temporary_index_name(path.name) == db_path.name
    ]


def _remove_temporary_files(db_path: Path) -> None:
    """Remove what earlier builds of the index left. Run under its build guard, so no
    other build of it is running: only a killed one can have left them, and they would
    otherwise stay beside the index, counted against the cache's cap, until it goes."""
    for path in _temporary_files(db_path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # Windows refuses while another process holds it open; swept by a later build.
            logger.warning(f"Could not remove NPE index temporary file {path}")
        else:
            logger.info(f"Removed NPE index temporary file {path} of a killed build")


# Polled rather than blocking: under the default gevent worker a blocking `flock`
# stalls the whole worker, the greenlet holding the lock included. Backed off, so the
# requests waiting out a build of minutes wake a few times a second, not a hundred.
_LOCK_POLL_SECONDS = 0.01
_MAX_LOCK_POLL_SECONDS = 0.25

# Times `held_index` builds an index that is evicted again before it can hold it.
_HOLD_ATTEMPTS = 3


class IndexUnavailable(RuntimeError):
    """An index `held_index` could not hold: evicted as soon as built each time, or its
    trace changed while it was built."""


def _take_lock(db_path: Path, operation: int, wait: bool) -> Optional[int]:
    """A descriptor holding `db_path`'s lock file with `operation` (`fcntl.LOCK_SH` or
    `LOCK_EX`), or None where `wait` is false and another holds it. Closing it releases
    the lock.

    An eviction unlinks the lock file under its own exclusive lock, so a lock taken on a
    file that is no longer at the path guards nothing: the file is opened again.
    """
    assert fcntl is not None
    lock_path = _lock_path(db_path)
    while True:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            delay = _LOCK_POLL_SECONDS
            while True:
                try:
                    fcntl.flock(fd, operation | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not wait:
                        os.close(fd)
                        return None
                    time.sleep(delay)
                    delay = min(delay * 2, _MAX_LOCK_POLL_SECONDS)
            if _is_at(fd, lock_path):
                return fd
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)


def _is_at(fd: int, path: Path) -> bool:
    """Whether the file open as `fd` is still the one at `path`."""
    try:
        found = path.stat()
    except FileNotFoundError:
        return False
    held = os.fstat(fd)
    return (held.st_dev, held.st_ino) == (found.st_dev, found.st_ino)


@contextlib.contextmanager
def _build_guard(db_path: Path, is_fresh: Callable[[], bool]) -> Iterator[bool]:
    """Hold `db_path` for a build, yielding whether it still needs one: false once
    `is_fresh`, whether found so under the guard or while waiting for it.

    gunicorn runs multiple worker processes, so a threading lock alone can't serialise
    cold-cache builds — two workers would each parse the whole report (~5 GB transient
    RSS apiece) and race on the output file. An advisory file lock (POSIX flock) is
    layered on the in-process lock. Exclusive, so no read (`held_index`) or eviction of
    the index runs beside the build. On platforms without fcntl (Windows local installs,
    single-user) the threading lock is enough.

    Without fcntl the threading lock is waited on, not polled: no other worker's lock
    can starve the waiter, and a waiter checking freshness would hold the old index
    open, which Windows refuses to let the build's swap replace.

    With it, both locks are polled, and neither is held between polls: an exclusive
    lock never gets in while readers' shared holds overlap, and holding the in-process
    lock meanwhile would stall every other build of the worker. A waiter stops once
    another worker has built the index: the readers it waits behind are reading it.
    """
    if fcntl is None:
        with _BUILD_LOCK:
            yield not is_fresh()
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    delay = _LOCK_POLL_SECONDS
    while True:
        if _BUILD_LOCK.acquire(blocking=False):
            try:
                fd = _take_lock(db_path, fcntl.LOCK_EX, wait=False)
                if fd is not None:
                    try:
                        yield not is_fresh()
                    finally:
                        os.close(fd)
                    return
            finally:
                _BUILD_LOCK.release()
        if is_fresh():
            yield False
            return
        time.sleep(delay)
        delay = min(delay * 2, _MAX_LOCK_POLL_SECONDS)


@contextlib.contextmanager
def _read_guard(db_path: Path) -> Iterator[None]:
    """Hold `db_path` against an eviction, and a build replacing it, while it is read.

    Shared, so reads of one index run side by side. Where the lock file can't be
    opened, such as beside a read-only upload or before the first build has made the
    app data directory's folder, the read goes unguarded: there is nothing there an
    eviction removes.
    """
    if fcntl is None:
        yield
        return
    try:
        fd = _take_lock(db_path, fcntl.LOCK_SH, wait=True)
    except OSError:
        yield
        return
    try:
        yield
    finally:
        os.close(cast(int, fd))


# The one ending read as zstd frames; every other trace, whatever its name, as JSON.
ZSTD_TRACE_SUFFIX = ".zst"


def is_zstd_trace(npe_path: Path) -> bool:
    """Whether a trace file is read as zstd frames, by how its name ends, or as JSON.

    By the name, not `Path.suffix`: a file named `.zst` has no suffix, but the upload
    accepts it as compressed.
    """
    return npe_path.name.endswith(ZSTD_TRACE_SUFFIX)


def load_npe_object(npe_path: Path) -> dict:
    return parse_trace(npe_path.read_bytes(), is_zstd_trace(npe_path))


def parse_trace(data: bytes, compressed: bool) -> dict:
    """A trace's bytes as `load_npe_object` reads them: zstd frames, or JSON."""
    if compressed:
        # Rebound, so the compressed bytes are freed before the parse; from Python 3.11
        # only, as 3.10 keeps the caller's reference to them until the call returns.
        data = zstd.uncompress(data)
    return orjson.loads(data)


ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
# Any magic from 0x184D2A50 to 0x184D2A5F; the frame decompresses to nothing.
_ZSTD_SKIPPABLE_MAGIC = 0x184D2A50
# Frame_Header_Descriptor's field sizes, by flag (RFC 8878, 3.1.1.1.1).
_ZSTD_DICTIONARY_ID_SIZES = (0, 1, 2, 4)
_ZSTD_CONTENT_SIZE_SIZES = (0, 2, 4, 8)
_ZSTD_RLE_BLOCK, _ZSTD_RESERVED_BLOCK = 1, 3
# Frames and blocks walked before giving up: 1 GiB of JSON is 8,192 full blocks.
_ZSTD_MAX_PARTS = 1 << 20


# Enough of a trace's start to tell it from another file, leading whitespace and all.
TRACE_HEAD_BYTES = 64


def starts_as_trace(head: bytes, compressed: bool) -> bool:
    """Whether bytes start as `parse_trace` will read them: a zstd frame when
    compressed, else a JSON object."""
    if compressed:
        return head.startswith(ZSTD_MAGIC)
    return head.lstrip()[:1] == b"{"


def looks_like_trace(npe_path: Path) -> bool:
    """Whether the file starts as `load_npe_object` will read it."""
    try:
        with npe_path.open("rb") as source:
            head = source.read(TRACE_HEAD_BYTES)
    except OSError:
        return False
    return starts_as_trace(head, is_zstd_trace(npe_path))


def _declared_frame_size(source: BinaryIO) -> Tuple[Optional[int], bool]:
    """After a frame's magic, its declared content size, None where it declares
    none, and whether a checksum follows its last block."""
    head = source.read(1)
    if not head:
        return None, False
    descriptor = head[0]
    single_segment = bool(descriptor & 0x20)
    skipped = (0 if single_segment else 1) + _ZSTD_DICTIONARY_ID_SIZES[
        descriptor & 0x03
    ]
    width = _ZSTD_CONTENT_SIZE_SIZES[descriptor >> 6] or (1 if single_segment else 0)
    field = source.read(skipped + width)[skipped:]
    if not width or len(field) < width:
        return None, False
    size = int.from_bytes(field, "little")
    return (size + 256 if width == 2 else size), bool(descriptor & 0x04)


def _skip_blocks(source: BinaryIO, budget: int) -> Optional[int]:
    """Seek past a frame's blocks: how many there were, None where one is reserved
    or there are more than `budget`. A file cut short ends the walk."""
    blocks = 0
    while blocks < budget:
        header = source.read(3)
        if len(header) < 3:
            return blocks
        blocks += 1
        value = int.from_bytes(header, "little")
        kind = (value >> 1) & 0x03
        if kind == _ZSTD_RESERVED_BLOCK:
            return None
        source.seek(1 if kind == _ZSTD_RLE_BLOCK else value >> 3, os.SEEK_CUR)
        if value & 0x01:
            return blocks
    return None


def trace_size(npe_path: Path) -> Optional[int]:
    """The JSON bytes `load_npe_object` will parse, before reading them: the file's
    size, or the sum of a `.zst`'s declared frame sizes, None where any frame
    declares none or the file is not zstd frames."""
    with npe_path.open("rb") as source:
        if not is_zstd_trace(npe_path):
            return os.fstat(source.fileno()).st_size
        return declared_content_size(source)


def declared_content_size(source: BinaryIO) -> Optional[int]:
    """The sum of zstd frames' declared content sizes, from the source's position on,
    None where any frame declares none or the source is not zstd frames."""
    total: Optional[int] = None
    parts = 0
    while magic := source.read(4):
        parts += 1
        if len(magic) < 4 or parts > _ZSTD_MAX_PARTS:
            return None
        if int.from_bytes(magic, "little") & ~0x0F == _ZSTD_SKIPPABLE_MAGIC:
            length = source.read(4)
            if len(length) < 4:
                return None
            source.seek(int.from_bytes(length, "little"), os.SEEK_CUR)
            continue
        if magic != ZSTD_MAGIC:
            return None
        size, checksum = _declared_frame_size(source)
        blocks = None if size is None else _skip_blocks(source, _ZSTD_MAX_PARTS - parts)
        if size is None or blocks is None:
            return None
        parts += blocks
        total = (total or 0) + size
        if checksum:
            source.seek(4, os.SEEK_CUR)
    return total


class TraceRefused(ValueError):
    """Why `read_trace_json` won't read a trace under the bound it was given."""


class TraceTooLarge(TraceRefused):
    """A trace past `max_bytes`: `size` bytes of JSON or, where `compressed`, the size
    of a `.zst`'s file, which is bounded too because the whole file is read."""

    def __init__(self, size: int, max_bytes: int, *, compressed: bool = False) -> None:
        held = "compressed" if compressed else "of JSON"
        super().__init__(f"{size:,} bytes {held}, past {max_bytes:,}")
        self.size = size
        self.max_bytes = max_bytes
        self.compressed = compressed


class TraceSizeUnknown(TraceRefused):
    """A `.zst` trace that is not zstd frames each declaring their size, so the memory
    decompressing it takes can't be bounded beforehand."""

    REQUIRED = "zstd frames that each declare their size"


class TraceChanged(TraceRefused):
    """A trace that grew while it was read, so the bytes read are not all of it."""


class NotATrace(ValueError):
    """A file that parses but whose top level is not a JSON object, so is no trace."""


def _refuse_stored_past(stored: int, max_bytes: int, *, compressed: bool) -> None:
    if stored > max_bytes:
        raise TraceTooLarge(stored, max_bytes, compressed=compressed)


def _refuse_json_past(size: Optional[int], max_bytes: int) -> None:
    if size is None:
        raise TraceSizeUnknown(f"not {TraceSizeUnknown.REQUIRED}")
    if size > max_bytes:
        raise TraceTooLarge(size, max_bytes)


def check_trace_size(npe_path: Path, max_bytes: int) -> None:
    """Refuse, without decompressing it, a trace `read_trace_json` would refuse."""
    if is_zstd_trace(npe_path):
        _refuse_stored_past(npe_path.stat().st_size, max_bytes, compressed=True)
    _refuse_json_past(trace_size(npe_path), max_bytes)


def read_trace_json(npe_path: Path, max_bytes: Optional[int] = None) -> bytes:
    """The trace's JSON as `parse_trace` reads it, refused past `max_bytes`.

    Bounded by the bytes read rather than an earlier look at the file. A `.zst` is
    bounded by its declared sizes, which are all zstd allocates for decompressing it.
    """
    compressed = is_zstd_trace(npe_path)
    with npe_path.open("rb") as source:
        if max_bytes is None:
            data = source.read()
        else:
            stored = os.fstat(source.fileno()).st_size
            _refuse_stored_past(stored, max_bytes, compressed=compressed)
            # Exactly that many: a read asking for more allocates all of it up front.
            data = source.read(stored)
            if source.read(1):
                raise TraceChanged("it grew while it was read")
    if compressed:
        if max_bytes is not None:
            _refuse_json_past(declared_content_size(io.BytesIO(data)), max_bytes)
        # Rebound, so the compressed bytes are gone before the caller makes the text.
        data = zstd.uncompress(data)
    return data


def _source_identity(found: os.stat_result) -> str:
    """What an index stores of the trace it was built from: its mtime, ctime, inode and
    size, as `FileSource` pins a file. The mtime alone misses a trace replaced by one
    whose mtime was kept, as archive extraction, `cp -p` and `rsync -a` do."""
    source = FileSource.of("", found)
    return f"{source.modified_ns}:{source.changed_ns}:{source.inode}:{source.size}"


def _is_index_fresh(db_path: Path, source_identity: str) -> bool:
    if not db_path.exists():
        return False
    try:
        conn = _open_index(db_path)
        try:
            version = conn.execute(
                "SELECT value FROM meta WHERE key = 'index_version'"
            ).fetchone()
            identity = conn.execute(
                "SELECT value FROM meta WHERE key = 'source_identity'"
            ).fetchone()
        finally:
            conn.close()
        if not version or not identity:
            return False
        return int(version[0]) == INDEX_VERSION and identity[0] == source_identity
    # A damaged meta row is a stale index, not a failed request.
    except (sqlite3.Error, TypeError, ValueError):
        return False


def _build_index(npe_path: Path, db_path: Path, source_identity: str) -> None:
    logger.info(f"Building NPE index for {npe_path} -> {db_path}")
    obj = load_npe_object(npe_path)
    if not isinstance(obj, dict):
        raise NotATrace(f"{npe_path} holds a JSON {type(obj).__name__}, not an object")

    transfers = obj.get("noc_transfers", [])
    timesteps = obj.get("timestep_data", [])

    # Unique tmp path per build so a concurrent build can never unlink or clobber
    # ours (the build lock should prevent concurrency, but this stays correct even
    # if the lock is bypassed). Swapped into place atomically once complete.
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f"{db_path.name}.", suffix=_TEMPORARY_SUFFIX, dir=db_path.parent
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

    try:
        conn = sqlite3.connect(tmp_path)
        _write_index(conn, obj, transfers, timesteps, source_identity)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    # Atomic swap so a crashed build never leaves a half-written cache in place.
    tmp_path.replace(db_path)
    logger.info(
        f"NPE index built: {len(transfers)} transfers, {len(timesteps)} timesteps"
    )


def _transfer_id(transfer: dict) -> object:
    """The id `_write_index` stores a transfer under, None for one without. SQLite
    turns it into the row's integer key, or refuses it; see `_transfer_count`."""
    return transfer.get("id")


def _step_cells(step: dict, bandwidth: Optional[float]) -> Tuple[Any, Any, Any]:
    """A step's start_cycle, end_cycle and link_demand, as `_write_index` reads them: the
    demand converted, in place, to percent of the trace's `link_bandwidth`."""
    link_demand = step.get("link_demand", [])
    convert_link_demand(link_demand, bandwidth)
    return step.get("start_cycle"), step.get("end_cycle"), link_demand


def _write_index(
    conn: sqlite3.Connection,
    obj: dict,
    transfers: list,
    timesteps: list,
    source_identity: str,
) -> None:
    try:
        # PoC build-time pragmas: durability is irrelevant for a derived cache.
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value BLOB);
            CREATE TABLE transfer (id INTEGER PRIMARY KEY, blob BLOB NOT NULL);
            CREATE TABLE timestep (
                t INTEGER PRIMARY KEY,
                start_cycle INTEGER,
                end_cycle INTEGER,
                avg_link_demand REAL,
                avg_link_util REAL,
                max_link_demand REAL,
                mcast_write_link_util REAL,
                active_count INTEGER,
                noc BLOB,
                active_ids BLOB,
                link_demand BLOB
            );
            """)

        bandwidth = link_bandwidth(obj.get("common_info"), timesteps)
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [
                ("index_version", str(INDEX_VERSION)),
                ("source_identity", source_identity),
                ("n_timesteps", str(len(timesteps))),
                ("common_info", orjson.dumps(obj.get("common_info", {}))),
                # Optional; `null` when the report supplies none. Stored rather than
                # derived because the windowed path never re-reads the source JSON.
                ("soc_descriptor", orjson.dumps(obj.get("soc_descriptor"))),
                ("chips", orjson.dumps(obj.get("chips", {}))),
                ("zones", orjson.dumps(obj.get("zones", []))),
                # `null` when nothing says it, and no demand is then in percent.
                ("link_bandwidth", orjson.dumps(bandwidth)),
            ],
        )

        batch = []
        skipped_no_id = 0
        has_fabric_events = False
        for transfer in transfers:
            # A truthy `fabric_event_type`, the rule the frontend's whole-file check
            # also applies. Checked before the no-id skip so the flag describes the
            # trace the whole-file path sees.
            if transfer.get("fabric_event_type"):
                has_fabric_events = True
            tid = _transfer_id(transfer)
            if tid is None:
                # A transfer with no id can't be resolved (active_transfers are id
                # lists) and id is the table PK — skip it rather than KeyError the
                # whole build, which would cache a permanent 500 for the report.
                # The whole-file path renders such reports, so we match that.
                skipped_no_id += 1
                continue
            batch.append((tid, orjson.dumps(transfer)))
            if len(batch) >= _TRANSFER_INSERT_BATCH:
                conn.executemany(
                    "INSERT OR REPLACE INTO transfer (id, blob) VALUES (?, ?)", batch
                )
                batch.clear()
        if batch:
            conn.executemany(
                "INSERT OR REPLACE INTO transfer (id, blob) VALUES (?, ?)", batch
            )
        if skipped_no_id:
            logger.warning(f"NPE index: skipped {skipped_no_id} transfer(s) with no id")
        # Stored rather than derived on read: a windowed client only ever holds
        # one window's transfers, so it cannot tell for itself. #2356
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            ("has_fabric_events", orjson.dumps(has_fabric_events)),
        )

        timestep_rows = []
        for t, step in enumerate(timesteps):
            start_cycle, end_cycle, link_demand = _step_cells(step, bandwidth)
            active_ids = step.get("active_transfers", [])
            _drop_null_scopes(link_demand)
            noc = _truncate_noc(step.get("noc", {}))
            max_link_demand = truncate(step.get("max_link_demand"))
            if max_link_demand is None and link_demand:
                # One of the per-link values the window serves, so not truncated
                # again: that can take a thousandth off a rounded value.
                max_link_demand = max(
                    (
                        entry[LINK_DEMAND_INDEX]
                        for entry in link_demand
                        if len(entry) > LINK_DEMAND_INDEX
                    ),
                    default=None,
                )
            timestep_rows.append(
                (
                    t,
                    _as_int(start_cycle),
                    _as_int(end_cycle),
                    truncate(step.get("avg_link_demand")),
                    truncate(step.get("avg_link_util")),
                    max_link_demand,
                    truncate(step.get("mcast_write_link_util")),
                    len(active_ids),
                    orjson.dumps(noc),
                    orjson.dumps(active_ids),
                    orjson.dumps(link_demand),
                )
            )
            if len(timestep_rows) >= _TRANSFER_INSERT_BATCH:
                conn.executemany(
                    "INSERT INTO timestep VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    timestep_rows,
                )
                timestep_rows.clear()
        if timestep_rows:
            conn.executemany(
                "INSERT INTO timestep VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                timestep_rows,
            )

        conn.commit()
    finally:
        conn.close()


def fresh_index(npe_path: str) -> Optional[Path]:
    """The trace's index when one is built and current, or None. Never builds one, for
    a reader that must not write beside the trace."""
    db_path = get_index_path(npe_path)
    try:
        source_identity = _source_identity(Path(npe_path).stat())
    except OSError:
        return None
    return db_path if _is_index_fresh(db_path, source_identity) else None


# What an index replaced or damaged after `fresh_index` checked it raises while read.
INDEX_READ_ERRORS = (
    sqlite3.Error,
    orjson.JSONDecodeError,
    KeyError,
    TypeError,
    ValueError,
)


class LinkDemand(NamedTuple):
    """A trace's per-timestep link demand, from its current index or the trace."""

    common_info: dict
    transfer_count: int
    # What a link carries, in bytes per cycle; None where nothing says, and then no
    # demand is in percent.
    link_bandwidth: Optional[float]
    # (start_cycle, end_cycle, link_demand) per timestep, in order, the demand in
    # percent of `link_bandwidth`.
    timesteps: Iterable[Tuple[object, object, object]]
    # Timesteps that are not an object, which an index build cannot store.
    unreadable_timesteps: int = 0


def _transfer_count(transfers: object) -> int:
    """Transfers as `_write_index` stores them: one row per id, none without one."""
    if not isinstance(transfers, (list, _Elements)):
        return 0
    ids = set()
    spelled: List[object] = []
    for transfer in transfers:
        if isinstance(transfer, dict):
            tid = _transfer_id(transfer)
            if isinstance(tid, int):
                ids.add(tid)
            elif isinstance(tid, (float, str)):
                spelled.append(tid)
    return len(ids.union(_integer_keys(spelled)))


def _integer_keys(values: List[object]) -> List[int]:
    """The integer keys SQLite stores these as in `_write_index`'s transfer table, by
    asking it: "3.0", "3e0" and " 3" are all 3, and "1_000" and 3.5 are refused."""
    if not values:
        return []
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE transfer (id INTEGER PRIMARY KEY)")
        for value in values:
            # A value it refuses fails `_write_index`'s build, so no index disagrees.
            with contextlib.suppress(sqlite3.Error):
                conn.execute("INSERT OR IGNORE INTO transfer (id) VALUES (?)", (value,))
        return [key for (key,) in conn.execute("SELECT id FROM transfer")]
    finally:
        conn.close()


@contextlib.contextmanager
def indexed_link_demand(npe_path: Path) -> Iterator[Optional[LinkDemand]]:
    """The trace's link demand from its index when that is current, else None. Read
    only; a damaged index raises one of `INDEX_READ_ERRORS` while it is read."""
    db_path = fresh_index(str(npe_path))
    if db_path is None:
        yield None
        return
    conn = _open_index(db_path)
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        common_info = orjson.loads(meta["common_info"])
        (transfers,) = conn.execute("SELECT count(*) FROM transfer").fetchone()
        yield LinkDemand(
            _common_info_of(common_info),
            transfers,
            orjson.loads(meta["link_bandwidth"]),
            (
                (start, end, orjson.loads(link_demand))
                for start, end, link_demand in conn.execute(
                    "SELECT start_cycle, end_cycle, link_demand FROM timestep ORDER BY t"
                )
            ),
        )
    finally:
        conn.close()


_NOT_A_TRACE = "it holds no timestep_data list, so it is not a tt-npe trace"


def _common_info_of(value: object) -> dict:
    """A trace's `common_info` as every read keeps it: an object, else empty."""
    return value if isinstance(value, dict) else {}


def _step_row(step: object, bandwidth: Optional[float]) -> Tuple[Any, Any, Any]:
    """A timestep as a read of the trace hands it on: empty where it is not an object."""
    return _step_cells(step, bandwidth) if isinstance(step, dict) else (None, None, [])


def trace_link_demand(trace: object) -> LinkDemand:
    """A parsed trace's link demand, read as `_write_index` would store it: the
    reference `StreamedLinkDemand` is tested against."""
    if not isinstance(trace, dict) or not isinstance(trace.get("timestep_data"), list):
        raise ValueError(_NOT_A_TRACE)
    steps = trace["timestep_data"]
    bandwidth = link_bandwidth(trace.get("common_info"), steps)
    return LinkDemand(
        _common_info_of(trace.get("common_info")),
        _transfer_count(trace.get("noc_transfers")),
        bandwidth,
        (_step_row(step, bandwidth) for step in steps),
        unreadable_timesteps=sum(1 for step in steps if not isinstance(step, dict)),
    )


def trace_text(data: bytes) -> str:
    """A trace's JSON, one character a byte, for `streamed_link_demand` to scan: a
    character past Latin-1 anywhere would make the whole text two or four bytes a
    character, and orjson checks the UTF-8 itself."""
    return data.decode("latin-1")


_JSON_SPACE = re.compile(r"[ \t\n\r]*")
# Finds where a value ends; orjson then reads it, so each value reads as `parse_trace`
# would read it, and a refusal falls where its refusal would.
_VALUE_END = json.JSONDecoder()
# orjson reads arrays and objects nested this deep and refuses deeper; so does the
# streamed read, whatever its caller's stack, so every read of a trace agrees.
MAX_JSON_DEPTH = 1024
# Before Python 3.12 the stdlib scanner's recursion counts against the interpreter's
# limit, part of which the caller's own frames have used.
RECURSION_HEADROOM = MAX_JSON_DEPTH + 64
# orjson 3.13 and later, then the locked 3.11 and earlier.
_ORJSON_TOO_DEEP = ("depth limit exceeded", "array and object recursion depth exceeded")


class NestsTooDeep(ValueError):
    """Arrays and objects nested past `MAX_JSON_DEPTH`, which the whole parse refuses."""

    def __init__(self) -> None:
        super().__init__(
            f"it nests more than {MAX_JSON_DEPTH:,} arrays and objects deep"
        )


class StreamedLinkDemand:
    """`trace_link_demand` of a trace's text, read a timestep at a time rather than
    parsed whole, so the read never holds the parsed trace. #2275"""

    def __init__(self, text: str) -> None:
        self._common_info: dict = {}
        self._transfer_count = 0
        self._link_bandwidth: Optional[float] = None
        self._unreadable_timesteps = 0
        self._read_through = False
        self.timesteps: Iterator[Tuple[Any, Any, Any]] = self._walk(text)

    @property
    def common_info(self) -> dict:
        return self._final(self._common_info)

    @property
    def transfer_count(self) -> int:
        return self._final(self._transfer_count)

    @property
    def link_bandwidth(self) -> Optional[float]:
        return self._final(self._link_bandwidth)

    @property
    def unreadable_timesteps(self) -> int:
        return self._final(self._unreadable_timesteps)

    def _final(self, field: Any) -> Any:
        # Read before the timesteps, a field would be its default, not the trace's.
        if not self._read_through:
            raise RuntimeError("read the timesteps through before the other fields")
        return field

    def _walk(self, text: str) -> Iterator[Tuple[Any, Any, Any]]:
        at = _space(text, 0)
        if not text.startswith("{", at):
            # Read through first: what the whole parse cannot read is refused as such.
            _at_end(text, _past_value(text, at, 0))
            raise ValueError(_NOT_A_TRACE)
        at = _space(text, at + 1)
        steps_read = False
        while not text.startswith("}", at):
            key, at = _key(text, at)
            if key == "timestep_data" and steps_read:
                # orjson keeps the last of two, and the first has already been read.
                raise ValueError("it names timestep_data twice")
            if text.startswith("[", at):
                values = _Elements(text, at, 1)
                if key == "timestep_data":
                    steps_read = True
                    self._link_bandwidth = self._bandwidth_ahead(text, at)
                yield from self._array(key, values)
                at = values.end
            else:
                value, at = _value(text, at, 1)
                self._take(key, value)
            at = _after_member(text, at, "}")
        _at_end(text, at + 1)
        if not steps_read:
            raise ValueError(_NOT_A_TRACE)
        self._read_through = True

    def _bandwidth_ahead(self, text: str, at: int) -> Optional[float]:
        """The trace's `link_bandwidth`, read ahead of the timesteps at `at`, whose rows
        need it. One of the first timesteps with traffic gives it; where none does, the
        architecture does, and its `common_info` may come after them."""
        steps = _Elements(text, at, 1)
        bandwidth = traced_link_bandwidth(steps)
        if bandwidth is not None:
            return bandwidth
        common_info: object = self._common_info
        at = _after_member(text, steps.end, "}")
        while not text.startswith("}", at):
            key, at = _key(text, at)
            if key == "common_info":
                common_info, at = _value(text, at, 1)
            else:
                at = _past_value(text, at, 1)
            at = _after_member(text, at, "}")
        return architecture_link_bandwidth(common_info)

    def _array(self, key: str, values: "_Elements") -> Iterator[Tuple[Any, Any, Any]]:
        """A member whose value is an array, its elements read one at a time."""
        if key == "noc_transfers":
            self._transfer_count = _transfer_count(values)
            return
        if key == "common_info":
            # The last of two is the one kept, as orjson keeps it.
            self._common_info = {}
        for value in values:
            if key != "timestep_data":
                continue
            if not isinstance(value, dict):
                self._unreadable_timesteps += 1
            yield _step_row(value, self._link_bandwidth)

    def _take(self, key: str, value: object) -> None:
        """A member whose value is not an array."""
        if key == "common_info":
            self._common_info = _common_info_of(value)
        elif key == "noc_transfers":
            self._transfer_count = _transfer_count(value)


class _Elements:
    """Each element of the array at `at`, inside `depth` arrays and objects, read by
    orjson; `end` is past it once read."""

    def __init__(self, text: str, at: int, depth: int) -> None:
        self.text, self.at, self.end, self.depth = text, at, at, depth

    def __iter__(self) -> Iterator[object]:
        text = self.text
        at = _space(text, self.at + 1)
        if text.startswith("]", at):
            self.end = at + 1
            return
        while True:
            value, at = _value(text, at, self.depth + 1)
            yield value
            at = _after_member(text, at, "]")
            if text.startswith("]", at):
                self.end = at + 1
                return


def _space(text: str, at: int) -> int:
    return cast(re.Match, _JSON_SPACE.match(text, at)).end()


def _value(text: str, at: int, depth: int) -> Tuple[object, int]:
    """orjson's read of the value at `at`, inside `depth` arrays and objects, and where
    it ends."""
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(limit + RECURSION_HEADROOM)
    try:
        # Only the end: the scanner's object is let go before orjson builds its own.
        end = _VALUE_END.raw_decode(text, at)[1]
    except RecursionError:
        raise NestsTooDeep() from None
    finally:
        sys.setrecursionlimit(limit)
    # Wrapped as deep as it sits, so orjson's depth limit is the whole parse's.
    wrapped = b"[" * depth + text[at:end].encode("latin-1") + b"]" * depth
    try:
        value = orjson.loads(wrapped)
    except orjson.JSONDecodeError as error:
        if error.msg in _ORJSON_TOO_DEEP:
            raise NestsTooDeep() from None
        # Where in the trace, as the whole parse would say, not where in the value.
        raise json.JSONDecodeError(error.msg, text, at + error.pos - depth) from None
    for _ in range(depth):
        value = cast(list, value)[0]
    return value, end


def _past_value(text: str, at: int, depth: int) -> int:
    """Past the value at `at`, read as `_value` reads it, an array an element at a time."""
    if text.startswith("[", at):
        values = _Elements(text, at, depth)
        for _ in values:
            pass
        return values.end
    return _value(text, at, depth)[1]


def _at_end(text: str, at: int) -> None:
    """Refuse anything but whitespace from `at` on, as the whole parse does."""
    end = _space(text, at)
    if end < len(text):
        _refuse(text, end, "Extra data")


def _key(text: str, at: int) -> Tuple[str, int]:
    """The member name at `at` as orjson reads it, and where its value starts."""
    if not text.startswith('"', at):
        _refuse(text, at, "Expecting property name enclosed in double quotes")
    key, at = _value(text, at, 1)
    at = _space(text, at)
    if not text.startswith(":", at):
        _refuse(text, at, "Expecting ':' delimiter")
    return cast(str, key), _space(text, at + 1)


def _after_member(text: str, at: int, close: str) -> int:
    """Past the comma after a member, or at the bracket that closes its container."""
    at = _space(text, at)
    if text.startswith(",", at):
        at = _space(text, at + 1)
        if text.startswith(close, at):
            _refuse(text, at, "Expecting a value after ','")
        return at
    if not text.startswith(close, at):
        _refuse(text, at, f"Expecting ',' or '{close}'")
    return at


def _refuse(text: str, at: int, reason: str) -> NoReturn:
    """A refusal of the JSON at `at`, where the whole parse would refuse it."""
    raise json.JSONDecodeError(reason, text, at)


def streamed_link_demand(text: str) -> StreamedLinkDemand:
    """The link demand of a trace's text, read a timestep at a time."""
    return StreamedLinkDemand(text)


def ensure_index(
    npe_path: str, db_path: Optional[Path] = None, max_cache_bytes: Optional[int] = None
) -> Path:
    """The path of a current index of `npe_path`, building it first if need be.

    The index goes at `db_path`, or beside the trace when it is not given. Given
    `max_cache_bytes`, a build then evicts `db_path`'s folder to that many bytes: for
    the app data directory's folder, never one beside an upload. Read the index under
    `held_index`, which an eviction skips.
    """
    source = Path(npe_path)
    if not source.exists():
        raise FileNotFoundError(npe_path)

    if db_path is None:
        db_path = get_index_path(npe_path)
    source_identity = _source_identity(source.stat())
    if _is_index_fresh(db_path, source_identity):
        return db_path

    # A cached index's folder may not exist yet, and without fcntl nothing else makes it.
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Single-flight the expensive build. NpeWindowedView fires summary + window(0)
    # on mount, so two workers hit a cold cache concurrently; without this guard
    # both parse the whole report and race on the output file.
    # Re-checked under the guard, and while waiting for it: another worker may have
    # built it meanwhile.
    with _build_guard(
        db_path, lambda: _is_index_fresh(db_path, source_identity)
    ) as needs_build:
        if needs_build:
            _remove_temporary_files(db_path)
            _build_index(source, db_path, source_identity)
            if max_cache_bytes is not None:
                _evict_cached_indexes(db_path.parent, max_cache_bytes, keep=db_path)
    return db_path


@contextlib.contextmanager
def held_index(
    npe_path: str, db_path: Optional[Path] = None, max_cache_bytes: Optional[int] = None
) -> Iterator[Path]:
    """A current index of `npe_path`, as `ensure_index` gives it, held for the block
    against an eviction or a rebuild replacing it. Its use refreshes it for eviction."""
    source = Path(npe_path)
    if db_path is None:
        db_path = get_index_path(npe_path)
    ensured = False
    # One look more than builds, so the last build is looked at too.
    for attempt in range(_HOLD_ATTEMPTS + 1):
        with _read_guard(db_path):
            if _is_index_fresh(db_path, _source_identity(source.stat())):
                _mark_used(db_path)
                yield db_path
                return
            if ensured and db_path.exists():
                # Built for a trace that has changed since: building again would
                # only race the next change.
                raise IndexUnavailable(f"{npe_path} changed while it was indexed")
        if attempt == _HOLD_ATTEMPTS:
            break
        ensure_index(npe_path, db_path, max_cache_bytes)
        ensured = True
    raise IndexUnavailable(f"NPE index {db_path} was evicted as soon as it was built")


def _mark_used(db_path: Path) -> None:
    """Refresh the index's mtime, which eviction orders by, unless it is recent."""
    with contextlib.suppress(OSError):
        if db_path.stat().st_mtime < time.time() - _RECENT_USE_SECONDS / 2:
            os.utime(db_path)


def read_summary(db_path: Path) -> dict:
    # Read-only, so an index removed since it was found fails, not reappears empty.
    conn = _open_index(db_path)
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        # _SUMMARY_COLUMNS are hardcoded constants, not user input — safe to inline.
        rows = conn.execute(
            f"SELECT {', '.join(_SUMMARY_COLUMNS)} FROM timestep ORDER BY t"
        ).fetchall()
    finally:
        conn.close()

    # Columnar wire format: one array per column instead of a dict-per-step, so the
    # ~54k-step summary drops from ~9 MB to ~2.6 MB (repeated JSON keys were the
    # bulk). `t` is the array index (timesteps are contiguous 0..n-1), so it isn't
    # sent. SELECT + dict share _SUMMARY_COLUMNS so their order can't drift apart.
    columns = list(zip(*rows)) if rows else [()] * len(_SUMMARY_COLUMNS)
    timesteps = {col: columns[i] for i, col in enumerate(_SUMMARY_COLUMNS)}

    return {
        "common_info": orjson.loads(meta["common_info"]),
        "soc_descriptor": orjson.loads(meta["soc_descriptor"]),
        "chips": orjson.loads(meta["chips"]),
        "zones": orjson.loads(meta["zones"]),
        # Read strictly, like every meta key here: an index written before a key
        # existed has an older INDEX_VERSION, so it is rebuilt before it is read.
        "has_fabric_events": orjson.loads(meta["has_fabric_events"]),
        "n_timesteps": int(meta["n_timesteps"]),
        "timesteps": timesteps,
    }


def read_window(db_path: Path, t: int) -> Optional[dict]:
    # Read-only, so an index removed since it was found fails, not reappears empty.
    conn = _open_index(db_path)
    try:
        row = conn.execute(
            "SELECT avg_link_demand, avg_link_util, max_link_demand, "
            "mcast_write_link_util, noc, active_ids, link_demand "
            "FROM timestep WHERE t = ?",
            (t,),
        ).fetchone()
        if row is None:
            return None

        active_ids = orjson.loads(row[5])
        transfers: list = []
        # Chunk the IN-list: a busy timestep can have more active transfers than
        # SQLITE_MAX_VARIABLE_NUMBER (999 on sqlite < 3.32), which would otherwise
        # raise OperationalError and make that window permanently un-viewable.
        for start in range(0, len(active_ids), _TRANSFER_QUERY_CHUNK):
            chunk = active_ids[start : start + _TRANSFER_QUERY_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            transfers.extend(
                orjson.loads(blob)
                for (blob,) in conn.execute(
                    f"SELECT blob FROM transfer WHERE id IN ({placeholders})",
                    chunk,
                )
            )
    finally:
        conn.close()

    return {
        "t": t,
        "timestep": {
            "active_transfers": active_ids,
            "avg_link_demand": row[0],
            "avg_link_util": row[1],
            "max_link_demand": row[2],
            "mcast_write_link_util": row[3],
            "noc": orjson.loads(row[4]),
            "link_demand": orjson.loads(row[6]),
        },
        "transfers": transfers,
    }
