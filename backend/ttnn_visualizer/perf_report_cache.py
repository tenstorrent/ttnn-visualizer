# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Performance reports kept on disk as zstd frames and gzip bodies, bounded by bytes.

A report costs seconds to build and its JSON is tens of megabytes, so an entry
outlives the worker that built it and is shared by every worker of the data
directory. Its key names everything the bytes depend on, so a rewritten CSV, an
upgraded tt-perf-report or visualizer, or another view never reads a stale entry.
Both encodings are sent to the browser as they are stored. #2333
"""

import contextlib
import dataclasses
import functools
import gzip
import hashlib
import logging
import os
import tempfile
import time
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

import orjson
import zstd
from ttnn_visualizer.event_logging import get_application_version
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


# Bump by hand to drop every entry, for a change the code digest below can't see.
CACHE_FORMAT_VERSION = 1

# An 80.8k-row report is 94 MB of JSON and about 7 MB as a zstd frame (it
# compresses ~13.8x), with a gzip body of similar size beside it, so this keeps
# roughly 75 large reports or far more small ones.
MAX_PERFORMANCE_REPORT_CACHE_BYTES = 1 << 30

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

# A worker killed mid-write (past GUNICORN_TIMEOUT) leaves its temporary file; one
# older than any write could take is swept with the evictions.
STALE_TEMPORARY_SECONDS = 60 * 60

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


def entry_key(source: FileSource, options: Any) -> str:
    """The entry name for a report of `source` built with `options`, a dataclass."""
    identity = {
        "format": CACHE_FORMAT_VERSION,
        "source": dataclasses.astuple(source),
        "code": _BUILDING_CODE,
        "options": dataclasses.asdict(options),
    }
    return hashlib.sha256(
        orjson.dumps(identity, option=orjson.OPT_SORT_KEYS)
    ).hexdigest()


def _entry_path(directory: Path, key: str) -> Path:
    return directory / f"{key}{ENTRY_SUFFIX}"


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


def write_entry(directory: Path, key: str, json_bytes: bytes) -> bytes:
    """Compress `json_bytes`, store it under `key` and return the frame.

    The gzip body is stored beside it, so serving a client without zstd never
    compresses on the server's loop. A directory that can't be written (read-only
    data directory, full disk) costs the entry, not the report.
    """
    frame = compress_report(json_bytes)
    # The gzip body first: a reader that finds the frame then finds it too.
    _store(
        directory,
        key,
        [
            (_gzip_path(directory, key), gzip_report(json_bytes)),
            (_entry_path(directory, key), frame),
        ],
    )
    return frame


def write_gzip(directory: Path, key: str, body: bytes) -> None:
    """Store the gzip body of an entry whose own could not be stored or was damaged.

    Only beside its frame, and only if the pair fits the budget: a body alone is
    never read, since a request finds its report by the frame.
    """
    try:
        frame_bytes = _entry_path(directory, key).stat().st_size
    except OSError:
        return
    if frame_bytes + len(body) > MAX_PERFORMANCE_REPORT_CACHE_BYTES:
        return
    _store(directory, key, [(_gzip_path(directory, key), body)])
    if not _entry_path(directory, key).exists():
        # Another worker evicted the frame meanwhile; the body would be an orphan.
        with contextlib.suppress(OSError):
            _gzip_path(directory, key).unlink()


def _gzip_path(directory: Path, key: str) -> Path:
    return directory / f"{key}{GZIP_SUFFIX}"


def _store(directory: Path, key: str, files: List[Tuple[Path, bytes]]) -> None:
    """Write each of `key`'s `files` in turn, stopping at the first that fails.

    `key`'s own files are never evicted to make room for them.
    """
    incoming_bytes = sum(len(data) for _, data in files)
    path = files[-1][0]
    if incoming_bytes > MAX_PERFORMANCE_REPORT_CACHE_BYTES:
        # Storing it would evict every other entry and then this one itself.
        logger.warning(
            "Not storing performance report cache entry %s: %d bytes is over the "
            "cache's %d",
            path,
            incoming_bytes,
            MAX_PERFORMANCE_REPORT_CACHE_BYTES,
        )
        return
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # Room is made first, so a disk filled by stale temporary files or old
        # entries frees space before this write needs it. A file this write
        # replaces is already counted, so only what it adds needs room.
        added_bytes = incoming_bytes - sum(_size_of(path) for path, _ in files)
        _evict_to_budget(directory, incoming_bytes=added_bytes, keep=key)
        for path, data in files:
            _swap_in(directory, path, data)
    except OSError:
        logger.warning(
            "Could not store performance report cache entry %s", path, exc_info=True
        )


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


def _evict_to_budget(directory: Path, incoming_bytes: int, keep: str) -> None:
    # An entry's frame and gzip body are counted and evicted together, as recently
    # used as the later of the two.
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
        elif (
            path.name.endswith(_TEMPORARY_SUFFIX)
            and now - stat.st_mtime > STALE_TEMPORARY_SECONDS
        ):
            path.unlink(missing_ok=True)

    total = incoming_bytes + sum(size for _, size, _ in entries.values())
    evictable = [entry for key, entry in entries.items() if key != keep]
    for _, size, paths in sorted(evictable, key=lambda entry: entry[0]):
        if total <= MAX_PERFORMANCE_REPORT_CACHE_BYTES:
            break
        # Another worker may have evicted it first, which serves the same end.
        for path in paths:
            path.unlink(missing_ok=True)
        total -= size


def _key_of(name: str) -> Optional[str]:
    for suffix in (ENTRY_SUFFIX, GZIP_SUFFIX):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return None
