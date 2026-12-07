# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Performance reports kept on disk as zstd frames, bounded by bytes. #2333

A report costs seconds to build and its JSON is tens of megabytes, so an entry
outlives the worker that built it and is shared by every worker of the data
directory. Its key names everything the bytes depend on, so a rewritten CSV, an
upgraded tt-perf-report or visualizer, or another view never reads a stale entry.
"""

import dataclasses
import functools
import hashlib
import logging
import os
import tempfile
import time
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Any, Mapping, Optional

import orjson
import zstd
from ttnn_visualizer.event_logging import get_application_version
from ttnn_visualizer.file_source import FileSource

logger = logging.getLogger(__name__)

# Under APP_DATA_DIRECTORY, which every worker and restart of one install shares.
PERFORMANCE_REPORT_CACHE_DIRECTORY_NAME = "performance-report-cache"


def performance_report_cache_directory(config: Mapping[str, Any]) -> Path:
    """Where an app with `config` keeps its performance reports."""
    return Path(config["APP_DATA_DIRECTORY"]) / PERFORMANCE_REPORT_CACHE_DIRECTORY_NAME


# Bump by hand to drop every entry, for a change the code digest below can't see.
CACHE_FORMAT_VERSION = 1

# An 80.8k-row report is 94 MB of JSON and about 7 MB as a zstd frame (it
# compresses ~13.8x), so this keeps roughly 150 large reports or far more small ones.
MAX_PERFORMANCE_REPORT_CACHE_BYTES = 1 << 30

# Entries are written once per build and read on every hit, so a fast level: the
# ratio gained past it is a few percent for several times the build-path cost.
ENTRY_ZSTD_LEVEL = 3

ENTRY_SUFFIX = ".json.zst"
_TEMPORARY_SUFFIX = ".tmp"
# Builders' cross-worker locks, which `perf_report_builder` keeps beside entries.
LOCK_SUFFIX = ".lock"

# A worker killed mid-write (past GUNICORN_TIMEOUT) leaves its temporary file; one
# older than any write could take is swept with the evictions, as is a build lock
# untouched for as long, since a holder touches it as it takes it.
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
    break one, and the reader that decodes it passes a bad one to `discard_entry`.
    Frames carry no checksum (python-zstd writes none), so damage that still
    decodes is served; that is left to the disk's own error correction.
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


def discard_entry(directory: Path, key: str) -> None:
    path = _entry_path(directory, key)
    logger.warning("Removing damaged performance report cache entry %s", path)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.exception("Could not remove performance report cache entry %s", path)


def write_entry(directory: Path, key: str, json_bytes: bytes) -> bytes:
    """Compress `json_bytes`, store it under `key` and return the frame.

    A directory that can't be written (read-only data directory, full disk) costs
    the entry, not the report.
    """
    frame = compress_report(json_bytes)
    path = _entry_path(directory, key)
    if len(frame) > MAX_PERFORMANCE_REPORT_CACHE_BYTES:
        # Storing it would evict every other entry and then the frame itself.
        logger.warning(
            "Not storing performance report cache entry %s: %d bytes is over the "
            "cache's %d",
            path,
            len(frame),
            MAX_PERFORMANCE_REPORT_CACHE_BYTES,
        )
        return frame
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # Room is made first, so a disk filled by stale temporary files or old
        # entries frees space before this write needs it.
        _evict_to_budget(directory, incoming_bytes=len(frame))
        # A unique temporary name per write and an atomic swap, so a reader never
        # sees half an entry and two workers writing one key cannot clobber each
        # other's file mid-write.
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f"{path.name}.", suffix=_TEMPORARY_SUFFIX, dir=directory
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as temporary_file:
                temporary_file.write(frame)
            temporary_path.replace(path)
        except BaseException:
            temporary_path.unlink(missing_ok=True)
            raise
    except OSError:
        logger.warning(
            "Could not store performance report cache entry %s", path, exc_info=True
        )
    return frame


def _evict_to_budget(directory: Path, incoming_bytes: int) -> None:
    entries = []
    now = time.time()
    for path in directory.iterdir():
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        if path.name.endswith(ENTRY_SUFFIX):
            entries.append((stat.st_mtime, stat.st_size, path))
        elif (
            path.name.endswith((_TEMPORARY_SUFFIX, LOCK_SUFFIX))
            and now - stat.st_mtime > STALE_TEMPORARY_SECONDS
        ):
            path.unlink(missing_ok=True)

    total = incoming_bytes + sum(size for _, size, _ in entries)
    for _, size, path in sorted(entries):
        if total <= MAX_PERFORMANCE_REPORT_CACHE_BYTES:
            break
        # Another worker may have evicted it first, which serves the same end.
        path.unlink(missing_ok=True)
        total -= size
