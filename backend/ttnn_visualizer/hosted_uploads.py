# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Room on the upload volume for hosted uploads, reserved before a body is read.

Under `SERVER_MODE` every uploaded file part spools to a folder on the volume uploads
are saved to, never to the worker's memory or the system's temporary directory, so all
the space an upload takes is on the one volume this module watches. An upload reserves
twice its size there before its body is read, since its spooled parts and its saved
copy both exist until the request ends. A malware scanner's copy of a part waits in the
spool and then becomes the saved copy by rename, so it adds none. An upload is refused
while what is free, less every upload in flight, would fall below the volume's floor.
Every worker shares the reservations through one small file and its `flock`.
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
from typing import IO, Any, Callable, Dict, Iterator, Mapping, NamedTuple, Optional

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

# Under APP_DATA_DIRECTORY, which every worker shares.
RESERVATIONS_FILE_NAME = "upload-reservations.lock"

# The longest a hosted text field may be, against Werkzeug's 500 KB: each is held in
# memory, up to MAX_FORM_PARTS of them per request. Hosted routes read one, `folderName`,
# whose segments are at most 255 bytes.
HOSTED_MAX_FORM_MEMORY_SIZE = 64 * 1024

# Reserved for an upload that declares no size when no MAX_CONTENT_LENGTH bounds it,
# the hosted default for that cap.
UNBOUNDED_UPLOAD_RESERVATION_BYTES = 1 << 30

# Parts reserved an inode each when no MAX_FORM_PARTS bounds them: Flask's default.
UNBOUNDED_UPLOAD_RESERVATION_PARTS = 1000

# Copies of an upload on the volume at once: its spooled parts and its saved copy. A
# malware scanner's copy of a part is moved into place by rename, the spool sharing the
# upload folders' filesystem, so it is the saved copy rather than a third.
UPLOAD_COPIES = 2

# Uploads are refused while fewer than this share of the volume's inodes would stay free.
# Each part takes an inode when spooled and another when saved.
MIN_FREE_INODES_DIVISOR = 20

# A reservation stops counting once its worker has gone or after this long, for a request
# that never released it. The same age removes a scanner's copy left in the spool folder
# by a worker that died mid-scan; spooled parts have no name, so none is ever left.
MAX_RESERVATION_SECONDS = 60 * 60

# The reservations file is held only to read and rewrite a few entries, so a wait past
# this is a stuck holder: the upload is then checked against the volume alone.
RESERVATIONS_POLL_SECONDS = 0.01
MAX_RESERVATIONS_WAIT_SECONDS = 10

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


class Volume(NamedTuple):
    """A filesystem's size and what an unprivileged writer may still use of it."""

    total_bytes: int
    free_bytes: int
    # Zero when the filesystem doesn't count inodes.
    total_inodes: int
    free_inodes: int


class Reservation(NamedTuple):
    """Room an upload in flight holds on the volume, and who holds it since when."""

    bytes: int
    inodes: int
    pid: int
    created: float


def upload_spool_directory(config: Mapping[str, Any]) -> Path:
    """Where a hosted upload's parts wait while its request lasts."""
    return Path(config["LOCAL_DATA_DIRECTORY"]) / UPLOAD_SPOOL_DIRECTORY_NAME


def reservations_path(config: Mapping[str, Any]) -> Path:
    return Path(config["APP_DATA_DIRECTORY"]) / RESERVATIONS_FILE_NAME


def measure_volume(path: Path) -> Volume:
    """The volume holding `path`, as `statvfs` reports it to an unprivileged writer."""
    if not hasattr(os, "statvfs"):
        usage = shutil.disk_usage(path)
        return Volume(usage.total, usage.free, 0, 0)
    stat = os.statvfs(path)
    return Volume(
        total_bytes=stat.f_blocks * stat.f_frsize,
        free_bytes=stat.f_bavail * stat.f_frsize,
        total_inodes=stat.f_files,
        free_inodes=stat.f_favail,
    )


def expected_upload_bytes(
    content_length: Optional[int], max_content_length: Optional[int]
) -> Optional[int]:
    """What an upload may write, from what it declares; None when it can write nothing.

    A body that declares no size can still be read to the request cap. One declaring
    more than the cap is refused by Werkzeug with a 413 before any of it is read.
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

    The volume is measured while the reservations file is held, so two uploads can't
    both take the last of the room. Without the file (no `fcntl`, or a holder stuck past
    `MAX_RESERVATIONS_WAIT_SECONDS`) the upload is checked against the volume alone.
    """
    with _held_reservations(path) as descriptor:
        reservations = (
            _live_reservations(_read_reservations(descriptor), time.time())
            if descriptor is not None
            else {}
        )
        room = _has_room(measure, need, reservations, configured_min_free_bytes)
        token = secrets.token_hex(8) if room else None
        if token is not None:
            reservations[token] = need
        if descriptor is not None:
            # Rewritten even on a refusal, which drops the stale reservations it found.
            _write_reservations(descriptor, reservations)
        return token


def release(path: Path, token: str) -> None:
    """Give back the reservation `token`. Never raises: the request it covered is over."""
    try:
        with _held_reservations(path) as descriptor:
            if descriptor is None:
                return
            reservations = _read_reservations(descriptor)
            if reservations.pop(token, None) is not None:
                _write_reservations(descriptor, reservations)
    except OSError:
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
        # The upload's own save fails cleanly on a volume this can't measure, so this
        # check is no reason to refuse it.
        logger.warning("Could not measure the hosted upload volume", exc_info=True)
        return True

    free_bytes = volume.free_bytes - sum(held.bytes for held in reservations.values())
    min_free_bytes = get_min_hosted_free_bytes(
        configured_min_free_bytes, volume.total_bytes
    )
    if free_bytes - need.bytes < min_free_bytes:
        _warn_refusal("bytes", free_bytes, need.bytes, min_free_bytes)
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


def _live_reservations(
    reservations: Dict[str, Reservation], now: float
) -> Dict[str, Reservation]:
    """The reservations of requests that may still be running."""
    return {
        token: held
        for token, held in reservations.items()
        if abs(now - held.created) <= MAX_RESERVATION_SECONDS and _is_running(held.pid)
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
def _held_reservations(path: Path) -> Iterator[Optional[int]]:
    """The reservations file's descriptor, held against every other worker; else None.

    Polled with a non-blocking `flock` and a sleep, both cooperative under gevent, as
    `perf_report_cache` holds its size ledger.
    """
    if fcntl is None:
        yield None
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        logger.warning("Could not open hosted upload reservations", exc_info=True)
        yield None
        return
    try:
        yield descriptor if _take(descriptor) else None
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
                logger.warning(
                    "Another worker held the hosted upload reservations too long; "
                    "checking the volume alone"
                )
                return False
            time.sleep(RESERVATIONS_POLL_SECONDS)


def _read_reservations(descriptor: int) -> Dict[str, Reservation]:
    """Every reservation the file holds; none if it is empty or unreadable.

    A worker killed mid-rewrite can leave it cut short. Its reservations are then
    forgotten, which only lets uploads in flight count for less until they finish.
    """
    contents = os.pread(descriptor, os.fstat(descriptor).st_size, 0)
    if not contents:
        return {}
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
        logger.warning("Ignoring unreadable hosted upload reservations")
        return {}


def _write_reservations(descriptor: int, reservations: Dict[str, Reservation]) -> None:
    contents = orjson.dumps({token: list(held) for token, held in reservations.items()})
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, contents, 0)


def _sweep_spool(directory: Path, now: float) -> None:
    """Remove files older than `MAX_RESERVATION_SECONDS` from the spool folder.

    Only a malware scanner's copies have names there, and only a worker that died
    mid-scan leaves one behind.
    """
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                with contextlib.suppress(FileNotFoundError):
                    stat = entry.stat(follow_symlinks=False)
                    if (
                        entry.is_file(follow_symlinks=False)
                        and now - stat.st_mtime > MAX_RESERVATION_SECONDS
                    ):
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

    Under `SERVER_MODE` every file part spools to the upload volume, however small, and
    no text field may hold more than `HOSTED_MAX_FORM_MEMORY_SIZE`. Elsewhere this is
    Werkzeug's own behaviour. Decided per request, like every other hosted rule.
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


def _reserve_for_this_upload() -> Optional[Any]:
    config = current_app.config
    upload_bytes = expected_upload_bytes(
        request.content_length, request.max_content_length
    )
    if upload_bytes is None:
        return None

    parts = request.max_form_parts or UNBOUNDED_UPLOAD_RESERVATION_PARTS
    need = Reservation(
        bytes=UPLOAD_COPIES * upload_bytes,
        inodes=UPLOAD_COPIES * parts,
        pid=os.getpid(),
        created=time.time(),
    )
    spool = upload_spool_directory(config)
    try:
        spool.mkdir(parents=True, exist_ok=True)
    except OSError:
        # The save will fail on its own, and say why, if this folder can't be made.
        logger.warning("Could not create the hosted upload spool", exc_info=True)
        return None
    _sweep_spool(spool, need.created)

    path = reservations_path(config)
    token = reserve(
        path, need, lambda: measure_volume(spool), config["MIN_HOSTED_FREE_BYTES"]
    )
    if token is None:
        return response_insufficient_storage(
            UPLOAD_STORAGE_FULL_MESSAGE, reason=UPLOAD_STORAGE_FULL
        )
    setattr(g, _RESERVATION_ATTRIBUTE, (path, token))
    return None


def release_upload_reservation(_error: Optional[BaseException] = None) -> None:
    """Give back the room this request's upload reserved, whatever its outcome."""
    held = g.pop(_RESERVATION_ATTRIBUTE, None)
    if held is not None:
        release(*held)
