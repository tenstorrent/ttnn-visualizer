# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Room on the upload volume for hosted uploads, reserved before a body is read.

Under `SERVER_MODE` every uploaded file part spools to a folder on the volume uploads
are saved to, never to the worker's memory or the system's temporary directory, so all
the space an upload takes is on the one volume this module watches. An upload reserves
twice its size there before its body is read, since its spooled parts and its saved
copy both exist until the request ends, plus a block and an inode for every file and
folder it may make. A malware scanner's copy of a part waits in the spool and then
becomes the saved copy by rename, so it adds none. An upload is refused while what is
free, less every upload in flight, would fall below the volume's floor, and whenever
that can't be checked. Every worker shares the reservations through one small file,
replaced whole under a lock file's `flock`.
"""

import contextlib
import functools
import logging
import os
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import (
    IO,
    Any,
    Callable,
    Dict,
    Iterator,
    Mapping,
    NamedTuple,
    Optional,
    Set,
)

import flask
import orjson
from flask import current_app, g, request
from ttnn_visualizer.exceptions import response_insufficient_storage
from ttnn_visualizer.settings import get_min_hosted_free_bytes

try:
    import fcntl
except ImportError:  # Windows, which serves one local user and is never hosted.
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Under LOCAL_DATA_DIRECTORY, so it shares a filesystem with every upload folder and a
# scanned part moves into place by rename.
UPLOAD_SPOOL_DIRECTORY_NAME = ".upload-spool"

# Under APP_DATA_DIRECTORY, which every worker shares. Replaced whole on every change, so
# it is locked through a file of its own, whose inode never changes.
RESERVATIONS_FILE_NAME = "upload-reservations.json"

# The longest a hosted text field may be, against Werkzeug's 500 KB: each is held in
# memory, up to MAX_FORM_PARTS of them per request. Hosted routes read one, `folderName`,
# whose segments are at most 255 bytes.
HOSTED_MAX_FORM_MEMORY_SIZE = 64 * 1024

# The most parts a hosted upload may have when MAX_FORM_PARTS sets no limit: Flask's
# default. A reservation is counted per part, so the number has to be finite.
HOSTED_MAX_FORM_PARTS = 1000

# The most folders one hosted upload may make. Each takes a block and an inode that its
# reservation counts, so the number has to be finite; a report makes a few.
MAX_HOSTED_UPLOAD_FOLDERS = 128

# What an upload that declares no size may send when no MAX_CONTENT_LENGTH bounds it, the
# hosted default for that cap. It is reserved, and the body is cut off there.
UNBOUNDED_UPLOAD_RESERVATION_BYTES = 1 << 30

# Copies of an upload on the volume at once: its spooled parts and its saved copy. A
# malware scanner's copy of a part is moved into place by rename, the spool sharing the
# upload folders' filesystem, so it is the saved copy rather than a third.
UPLOAD_COPIES = 2

# Uploads are refused while fewer than this share of the volume's inodes would stay free.
MIN_FREE_INODES_DIVISOR = 20

# The reservations are held only to read and rewrite a few entries, so a wait past this is
# a stuck holder. The upload is then refused: the uploads in flight can't be counted.
RESERVATIONS_POLL_SECONDS = 0.01
MAX_RESERVATIONS_WAIT_SECONDS = 10

# A malware scanner's copy is named after the worker that made it, so a sweep can tell
# the copies of a worker that has gone from those of a scan still running.
SCANNER_COPY_PREFIX = "scan-"

# The `reason` of a refusal, for clients that branch on it.
UPLOAD_STORAGE_FULL = "upload_storage_full"
UPLOAD_STORAGE_FULL_MESSAGE = (
    "The hosted visualizer has no room for new uploads right now. Try again later, "
    "or open the report in a local install of TT-NN Visualizer."
)

# A refusal is logged at most this often per worker, so a run of them can't flood the log.
REFUSAL_WARNING_INTERVAL_SECONDS = 60
_last_refusal_warning = -float("inf")

# Where `release_upload_reservation` finds the request's reservation.
_RESERVATION_ATTRIBUTE = "hosted_upload_reservation"

# This worker's reservations whose requests are still running. One of its own that isn't
# here was never given back, so it stops counting.
_own_tokens: Set[str] = set()


class Volume(NamedTuple):
    """A filesystem's size and what an unprivileged writer may still use of it."""

    total_bytes: int
    free_bytes: int
    # Zero when the filesystem doesn't count inodes.
    total_inodes: int
    free_inodes: int
    # The unit it allocates in: every file and folder takes at least one.
    block_bytes: int


class Reservation(NamedTuple):
    """Room an upload in flight holds on the volume, and who holds it since when.

    `inodes` is also how many files and folders it may make, each of which may take a
    block beyond `bytes`.
    """

    bytes: int
    inodes: int
    pid: int
    created: float


class ReservationsUnavailable(Exception):
    """The shared reservations can't be read or written, so the uploads in flight can't
    be counted."""


def upload_spool_directory(config: Mapping[str, Any]) -> Path:
    """Where a hosted upload's parts wait while its request lasts."""
    return Path(config["LOCAL_DATA_DIRECTORY"]) / UPLOAD_SPOOL_DIRECTORY_NAME


def reservations_path(config: Mapping[str, Any]) -> Path:
    return Path(config["APP_DATA_DIRECTORY"]) / RESERVATIONS_FILE_NAME


def scanner_copy_prefix() -> str:
    """How this worker's malware scanner copies are named in the spool."""
    return f"{SCANNER_COPY_PREFIX}{os.getpid()}-"


def measure_volume(path: Path) -> Volume:
    """The volume holding `path`, as `statvfs` reports it to an unprivileged writer."""
    if not hasattr(os, "statvfs"):
        usage = shutil.disk_usage(path)
        return Volume(usage.total, usage.free, 0, 0, 4096)
    stat = os.statvfs(path)
    return Volume(
        total_bytes=stat.f_blocks * stat.f_frsize,
        free_bytes=stat.f_bavail * stat.f_frsize,
        total_inodes=stat.f_files,
        free_inodes=stat.f_favail,
        block_bytes=stat.f_frsize,
    )


def expected_upload_bytes(
    content_length: Optional[int], max_content_length: Optional[int]
) -> Optional[int]:
    """What an upload may write, from what it declares; None when it can write nothing.

    A body that declares no size may be read to the request cap, or to
    `UNBOUNDED_UPLOAD_RESERVATION_BYTES` without one. One declaring more than the cap is
    refused by Werkzeug with a 413 before any of it is read.
    """
    if content_length is None:
        if max_content_length is None:
            return UNBOUNDED_UPLOAD_RESERVATION_BYTES
        return max_content_length
    if max_content_length is not None and content_length > max_content_length:
        return None
    return content_length


def reserve(
    path: Path,
    need: Reservation,
    measure: Callable[[], Volume],
    configured_min_free_bytes: Optional[int],
) -> Optional[str]:
    """Reserve `need` and return its token, or None if the volume has no room for it.

    The volume is measured while the reservations are held, so two uploads can't both
    take the last of the room. None too when the reservations or the volume can't be
    read: the room can't be checked. Without `fcntl` there is no other worker to share
    with, and the upload is checked against the volume alone.
    """
    token = secrets.token_hex(8)
    try:
        with _held_reservations(path) as shared:
            reservations = (
                _live_reservations(_read_reservations(path)) if shared else {}
            )
            if not _has_room(measure, need, reservations, configured_min_free_bytes):
                if shared:
                    # Rewritten even on a refusal, which drops the stale ones it found.
                    _write_reservations(path, reservations)
                return None
            if need.pid == os.getpid():
                _own_tokens.add(token)
            reservations[token] = need
            if shared:
                _write_reservations(path, reservations)
            return token
    except (ReservationsUnavailable, OSError):
        _own_tokens.discard(token)
        logger.warning(
            "Refusing a hosted upload: its room on the upload volume can't be checked",
            exc_info=True,
        )
        return None


def release(path: Path, token: str) -> None:
    """Give back the reservation `token`. Never raises: the request it covered is over.

    If the reservations can't be rewritten now, the reservation stops counting when
    this worker next holds them, since its request has ended.
    """
    _own_tokens.discard(token)
    try:
        with _held_reservations(path) as shared:
            if not shared:
                return
            reservations = _read_reservations(path)
            if token in reservations:
                del reservations[token]
                _write_reservations(path, _live_reservations(reservations))
    except (ReservationsUnavailable, OSError):
        logger.warning("Could not release hosted upload reservation", exc_info=True)


def _has_room(
    measure: Callable[[], Volume],
    need: Reservation,
    reservations: Mapping[str, Reservation],
    configured_min_free_bytes: Optional[int],
) -> bool:
    try:
        volume = measure()
    except OSError:
        logger.warning(
            "Refusing a hosted upload: the upload volume can't be measured",
            exc_info=True,
        )
        return False

    def allocated(held: Reservation) -> int:
        return held.bytes + held.inodes * volume.block_bytes

    free_bytes = volume.free_bytes - sum(map(allocated, reservations.values()))
    min_free_bytes = get_min_hosted_free_bytes(
        configured_min_free_bytes, volume.total_bytes
    )
    if free_bytes - allocated(need) < min_free_bytes:
        _warn_refusal("bytes", free_bytes, allocated(need), min_free_bytes)
        return False

    if volume.total_inodes > 0:
        free_inodes = volume.free_inodes - sum(
            held.inodes for held in reservations.values()
        )
        min_free_inodes = volume.total_inodes // MIN_FREE_INODES_DIVISOR
        if free_inodes - need.inodes < min_free_inodes:
            _warn_refusal("inodes", free_inodes, need.inodes, min_free_inodes)
            return False

    return True


def _warn_refusal(unit: str, free: int, needed: int, floor: int) -> None:
    global _last_refusal_warning
    now = time.monotonic()
    if now - _last_refusal_warning < REFUSAL_WARNING_INTERVAL_SECONDS:
        return
    _last_refusal_warning = now
    logger.warning(
        "Refusing hosted uploads: %d %s free on the upload volume after those in "
        "flight, %d needed, and %d must stay free",
        free,
        unit,
        needed,
        floor,
    )


def _live_reservations(reservations: Dict[str, Reservation]) -> Dict[str, Reservation]:
    """The reservations of requests that may still be running.

    However long a request takes, its reservation counts until it ends: only one whose
    worker has gone, or one of this worker's own whose request has ended, is dropped.
    """
    own = os.getpid()
    return {
        token: held
        for token, held in reservations.items()
        if _is_running(held.pid) and (held.pid != own or token in _own_tokens)
    }


def _is_running(pid: int) -> bool:
    if pid <= 0:
        # Zero or a negative pid would signal a whole process group.
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # It exists but isn't ours to signal, or can't be checked: keep counting it.
        return True
    return True


@contextlib.contextmanager
def _held_reservations(path: Path) -> Iterator[bool]:
    """Hold the reservations against every other worker; False without `fcntl`.

    Polled with a non-blocking `flock` and a sleep, both cooperative under gevent, as
    `perf_report_cache` holds its size ledger. Raises `ReservationsUnavailable` when
    they can't be held.
    """
    if fcntl is None:
        yield False
        return
    lock_path = path.with_name(f"{path.name}.lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as error:
        raise ReservationsUnavailable(f"can't open {lock_path}") from error
    try:
        if not _take(descriptor):
            raise ReservationsUnavailable("another worker held them too long")
        yield True
    finally:
        os.close(descriptor)


def _take(descriptor: int) -> bool:
    assert fcntl is not None
    deadline = time.monotonic() + MAX_RESERVATIONS_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() > deadline:
                return False
            time.sleep(RESERVATIONS_POLL_SECONDS)


def _read_reservations(path: Path) -> Dict[str, Reservation]:
    """Every reservation the file holds; none if there is no file yet.

    The file is only ever replaced whole, so one that can't be read was damaged from
    outside: it raises `ReservationsUnavailable` until someone removes it, rather than
    forget the uploads in flight.
    """
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise ReservationsUnavailable(f"can't read {path}") from error
    try:
        stored = orjson.loads(contents)
        return {
            str(token): Reservation(
                bytes=int(held[0]),
                inodes=int(held[1]),
                pid=int(held[2]),
                created=float(held[3]),
            )
            for token, held in stored.items()
        }
    except (orjson.JSONDecodeError, AttributeError, TypeError, ValueError, IndexError):
        logger.error(
            "Hosted upload reservations in %s can't be read; uploads are refused "
            "until the file is removed",
            path,
        )
        raise ReservationsUnavailable(f"{path} is unreadable")


def _write_reservations(path: Path, reservations: Dict[str, Reservation]) -> None:
    """Replace the file whole, so a worker killed mid-write leaves the last full one."""
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_bytes(
        orjson.dumps({token: list(held) for token, held in reservations.items()})
    )
    os.replace(temporary, path)


def _scanner_copy_worker(name: str) -> Optional[int]:
    """The worker whose malware scanner copy `name` is, or None for any other file."""
    if not name.startswith(SCANNER_COPY_PREFIX):
        return None
    worker, _, _ = name[len(SCANNER_COPY_PREFIX) :].partition("-")
    return int(worker) if worker.isdigit() else None


def _sweep_spool(directory: Path) -> None:
    """Remove the malware scanner copies of workers that have gone.

    Only a worker that died mid-scan leaves one behind; a scan still running keeps its
    copies however long it takes. Spooled parts have no name, so none is ever left.
    """
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                worker = _scanner_copy_worker(entry.name)
                if (
                    worker is not None
                    and not _is_running(worker)
                    and entry.is_file(follow_symlinks=False)
                ):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(entry.path)
    except OSError:
        logger.warning("Could not sweep the hosted upload spool", exc_info=True)


def _spool_file(directory: Path) -> IO[bytes]:
    """A file for one spooled part. Unnamed, so the space goes back when it closes,
    even if its worker dies first."""
    directory.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryFile(dir=directory)


class HostedUploadRequest(flask.Request):
    """Flask's request, keeping hosted upload parts out of the worker's memory.

    Under `SERVER_MODE` every file part spools to the upload volume, however small, no
    text field may hold more than `HOSTED_MAX_FORM_MEMORY_SIZE`, and the number of parts
    is always bounded. Elsewhere this is Werkzeug's own behaviour. Decided per request,
    like every other hosted rule.
    """

    @property
    def max_form_memory_size(self) -> Optional[int]:
        configured = super().max_form_memory_size
        if not current_app.config["SERVER_MODE"]:
            return configured
        if configured is None:
            return HOSTED_MAX_FORM_MEMORY_SIZE
        return min(configured, HOSTED_MAX_FORM_MEMORY_SIZE)

    @max_form_memory_size.setter
    def max_form_memory_size(self, value: Optional[int]) -> None:
        self._max_form_memory_size = value

    @property
    def max_form_parts(self) -> Optional[int]:
        configured = super().max_form_parts
        if configured is None and current_app.config["SERVER_MODE"]:
            return HOSTED_MAX_FORM_PARTS
        return configured

    @max_form_parts.setter
    def max_form_parts(self, value: Optional[int]) -> None:
        self._max_form_parts = value

    def _get_file_stream(
        self,
        total_content_length: Optional[int],
        content_type: Optional[str],
        filename: Optional[str] = None,
        content_length: Optional[int] = None,
    ) -> IO[bytes]:
        if not current_app.config["SERVER_MODE"]:
            return super()._get_file_stream(
                total_content_length, content_type, filename, content_length
            )
        return _spool_file(upload_spool_directory(current_app.config))


def hosted_upload_space_required(func: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse a hosted upload the upload volume has no room for, before its body is read.

    For every route that stores a hosted upload. The room it reserves is given back by
    `release_upload_reservation` when the request ends, however it ends.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if current_app.config["SERVER_MODE"]:
            refusal = _reserve_for_this_upload()
            if refusal is not None:
                return refusal
        return func(*args, **kwargs)

    return wrapper


def _refusal() -> Any:
    return response_insufficient_storage(
        UPLOAD_STORAGE_FULL_MESSAGE, reason=UPLOAD_STORAGE_FULL
    )


def _reserve_for_this_upload() -> Optional[Any]:
    config = current_app.config
    upload_bytes = expected_upload_bytes(
        request.content_length, request.max_content_length
    )
    if upload_bytes is None:
        return None
    if request.content_length is None:
        # Nothing else bounds a body that declares no size, so it ends where its
        # reservation does.
        request.max_content_length = upload_bytes

    parts = request.max_form_parts or HOSTED_MAX_FORM_PARTS
    need = Reservation(
        bytes=UPLOAD_COPIES * upload_bytes,
        inodes=UPLOAD_COPIES * parts + MAX_HOSTED_UPLOAD_FOLDERS,
        pid=os.getpid(),
        created=time.time(),
    )
    spool = upload_spool_directory(config)
    try:
        spool.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.warning(
            "Refusing a hosted upload: its spool can't be created", exc_info=True
        )
        return _refusal()
    _sweep_spool(spool)

    path = reservations_path(config)
    token = reserve(
        path, need, lambda: measure_volume(spool), config["MIN_HOSTED_FREE_BYTES"]
    )
    if token is None:
        return _refusal()
    setattr(g, _RESERVATION_ATTRIBUTE, (path, token))
    return None


def release_upload_reservation(_error: Optional[BaseException] = None) -> None:
    """Give back the room this request's upload reserved, whatever its outcome."""
    held = g.pop(_RESERVATION_ATTRIBUTE, None)
    if held is not None:
        release(*held)
