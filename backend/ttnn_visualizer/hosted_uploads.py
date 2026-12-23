# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Room on the upload volume for hosted uploads, reserved as their body arrives.

Under `SERVER_MODE` every uploaded file part spools to a folder on the volume uploads
are saved to, never to the worker's memory or the system's temporary directory, so all
the space an upload takes is on the one volume this module watches. All of a request's
parts spool to one file, so an upload holds one open file however many parts it has,
and a worker holds at most a share of its open-file limit in them.

An upload is refused before its body is read if it couldn't fit even alone, at its full
declared size. Otherwise it reserves room in steps as its body arrives: up to twice the
sum of what it has received and one step, since its spooled parts and its saved copy both
exist until the request ends, and a block and an inode for every file and folder it may
make. So a request that stalls holds little more than it has written. A malware
scanner's copy of a part waits in the spool and then becomes the saved copy by rename,
so it adds none.

A step that would take the volume below its floor, less every upload in flight, ends
the upload; so does any step whose room can't be checked, and any part that can't be
spooled. Every worker shares the reservations through one small file, replaced whole
under a lock file's `flock`.
"""

import contextlib
import enum
import functools
import io
import logging
import math
import os
import secrets
import shutil
import tempfile
import threading
import time
import weakref
from pathlib import Path
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterator,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    TypeVar,
    cast,
)

import flask
import orjson
from flask import current_app, g, request
from ttnn_visualizer.exceptions import (
    UploadStorageFull,
    response_bad_request,
    response_insufficient_storage,
)
from ttnn_visualizer.file_locks import can_flock, replace_file, take_flock
from ttnn_visualizer.settings import get_min_hosted_free_bytes

try:
    import resource
except ImportError:  # Windows, which serves one local user and is never hosted.
    resource = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from _typeshed import ReadableBuffer, WriteableBuffer

logger = logging.getLogger(__name__)

# Under LOCAL_DATA_DIRECTORY, so it shares a filesystem with every upload folder and a
# scanned part moves into place by rename.
UPLOAD_SPOOL_DIRECTORY_NAME = ".upload-spool"

# Under APP_DATA_DIRECTORY, replaced whole and so locked through a file of its own. The
# workers sharing it must share one pid namespace too, since liveness is checked by pid.
RESERVATIONS_FILE_NAME = "upload-reservations.json"

# The longest a hosted text field may be. Werkzeug also holds its buffer plus each
# 64 KiB read to this, so a limit not well above one read can refuse large files too.
HOSTED_MAX_FORM_MEMORY_SIZE = 128 * 1024

# The most parts a hosted upload may have when MAX_FORM_PARTS sets no limit: Flask's
# default. A reservation is counted per part, so the number has to be finite.
HOSTED_MAX_FORM_PARTS = 1000

# The most folders one hosted upload may make. Each takes a block and an inode that its
# reservation counts from the start, so the number has to be finite; a report makes a few.
MAX_HOSTED_UPLOAD_FOLDERS = 128

# What an upload that declares no size may send when no MAX_CONTENT_LENGTH bounds it, the
# hosted default for that cap. The body is cut off there.
UNBOUNDED_UPLOAD_RESERVATION_BYTES = 1 << 30

# Copies of an upload on the volume at once: its spooled parts and its saved copy. A
# malware scanner's copy of a part is moved into place by rename, the spool sharing the
# upload folders' filesystem, so it is the saved copy rather than a third.
UPLOAD_COPIES = 2

# How far an upload's reservation runs ahead of what it has received, in body bytes and
# in parts. Each step takes the reservations' lock once, so a 1 GiB upload takes 256;
# a request that stalls holds no more than a step beyond what it has written.
UPLOAD_RESERVATION_STEP_BYTES = 4 << 20
UPLOAD_RESERVATION_STEP_PARTS = 50

# Uploads are refused while fewer than this share of the volume's inodes would stay free.
# An upload counts an inode for each part it saves, one for its spool file, and its
# folders.
MIN_FREE_INODES_DIVISOR = 20

# The reservations are held only to read and rewrite a few entries, so a wait past this is
# a stuck holder. The upload is then refused: the uploads in flight can't be counted.
RESERVATIONS_POLL_SECONDS = 0.01
MAX_RESERVATIONS_WAIT_SECONDS = 10


@functools.lru_cache(maxsize=None)
def _reservations_turn() -> threading.Lock:
    """The lock a worker's requests take turns at before the reservations' lock file, so
    only one of them at a time holds a descriptor on it and the rest wait holding none.

    Made on first use, not at import, so under gevent it is the patched, cooperative
    lock: a real one would stall the worker's whole loop while a request waits. Two
    threads making their first call at once may each get a lock of their own; `flock`
    still keeps them apart.
    """
    return threading.Lock()


# A malware scanner's copy is named after the worker that made it, so a sweep can tell
# the copies of a worker that has gone from those of a scan still running.
SCANNER_COPY_PREFIX = "scan-"

# The spool is swept for a dead worker's scanner copies at most this often per worker.
SPOOL_SWEEP_INTERVAL_SECONDS = 60
_last_spool_sweep = -float("inf")

# What an upload holds open while its body arrives: its connection, a database connection
# and its spool file. Saving a part opens one more, for as long as its copy takes.
DESCRIPTORS_PER_UPLOAD = 3

# The share of a worker's open-file limit its uploads may hold while their bodies arrive,
# which decides how many spool files it may have open; the rest is left for everything
# else. An upload past the budget is refused before its body is read, like one the volume
# has no room for.
UPLOADS_SHARE_OF_OPEN_FILES = 3 / 4

# The spool files this worker holds open. Reentrant: a spool dropped unclosed gives its
# slot back from a finalizer, which garbage collection may run while a slot is taken.
_open_spool_files = 0
_open_spool_files_lock = threading.RLock()

# The `reason` of a refusal, for clients that branch on it.
UPLOAD_STORAGE_FULL = "upload_storage_full"

# The one body a hosted upload may send: Werkzeug reads any other form body into memory
# whole, past every part this module spools and reserves for.
HOSTED_UPLOAD_MIMETYPE = "multipart/form-data"
NOT_MULTIPART_REFUSAL = "An upload must be sent as multipart/form-data."


class _LoggedKind(enum.Enum):
    """What a throttled log line is about: a refusal, a release or spool file close
    that failed, or an empty reservations file. Each kind is throttled on its own."""

    FULL = enum.auto()
    UNCHECKED = enum.auto()
    UNMEASURABLE = enum.auto()
    UNREADABLE = enum.auto()
    EMPTIED = enum.auto()
    SPOOL_UNMADE = enum.auto()
    UNSPOOLED = enum.auto()
    NOT_READ_BACK = enum.auto()
    AT_SPOOL_BUDGET = enum.auto()
    UNRELEASED = enum.auto()
    UNCLOSED = enum.auto()


# Each kind is logged at most this often per worker, so a run of them can't flood the
# log, and when it was last logged.
LOG_THROTTLE_INTERVAL_SECONDS = 60
_last_logged: Dict[_LoggedKind, float] = {}

_T = TypeVar("_T")

# Where the request's lease lives, for its spooled parts and `release_upload_reservation`.
_LEASE_ATTRIBUTE = "hosted_upload_lease"

# The attribute `hosted_upload_space_required` sets on its view. `functools.wraps` copies a
# function's `__dict__`, so it survives the decorators stacked above, as `local_only`'s does.
HOSTED_UPLOAD_SPACE_MARKER = "hosted_upload_space_required"

# The ranges a reservation read back must fall in: a signed 64-bit count, and a pid_t,
# which `os.kill` takes. Anything else in the file was damaged from outside.
_MAX_COUNT = 2**63 - 1
_MIN_PID, _MAX_PID = -(2**31), 2**31 - 1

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
    # Diagnostic, for an operator reading the file: nothing expires a reservation by age.
    created: float


class _ReservationsUnavailable(Exception):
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
    fits: Optional[Reservation] = None,
) -> Optional[str]:
    """Reserve `need` and return its token, or None if the volume has no room for it.

    The room checked is for `fits` when given, the most the upload may grow to, so one
    that couldn't fit even alone is refused before it holds anything. The volume is
    measured while the reservations are held, so two uploads can't both take the last
    of the room. None too when the reservations or the volume can't be read: the room
    can't be checked. Without `fcntl` there is no other worker to share with, and the
    upload is checked against the volume alone.
    """
    token = secrets.token_hex(8)

    def take(reservations: Dict[str, Reservation]) -> Optional[str]:
        if not _has_room(
            measure, fits or need, reservations, configured_min_free_bytes
        ):
            return None
        reservations[token] = need
        if need.pid == os.getpid():
            # Under the lock, so no other request of this worker finds it written but
            # not yet its own, and drops it as ended.
            _own_tokens.add(token)
        return token

    granted: Optional[str] = None
    try:
        granted = _change_reservations(path, take, refused=None)
    finally:
        # Whatever kept it from being written, it leaves no token behind.
        if granted is None:
            _own_tokens.discard(token)
    return granted


def grow(
    path: Path,
    token: str,
    total: Reservation,
    measure: Callable[[], Volume],
    configured_min_free_bytes: Optional[int],
) -> bool:
    """Grow the reservation `token` to `total`; False if the volume has no room for the
    difference, or it can't be checked."""

    def take(reservations: Dict[str, Reservation]) -> bool:
        held = reservations.get(token)
        difference = total._replace(
            bytes=total.bytes - (held.bytes if held else 0),
            inodes=total.inodes - (held.inodes if held else 0),
        )
        if not _has_room(measure, difference, reservations, configured_min_free_bytes):
            # Its upload ends now, and its release gives the reservation back.
            return False
        reservations[token] = total
        return True

    return _change_reservations(path, take, refused=False)


def _change_reservations(
    path: Path, change: Callable[[Dict[str, Reservation]], _T], refused: _T
) -> _T:
    """What `change` makes of the reservations of requests that may still be running,
    while no other request, in this worker or another, can change them. They are
    written back if it changed them, or if any had ended.

    `refused` when they can't be held, read or written: the room can't be checked.
    Without `fcntl` there is no other worker to share with, so `change` starts from none
    and nothing is written.
    """
    try:
        with _held_reservations(path) as shared:
            stored = _read_reservations(path) if shared else {}
            reservations = _live_reservations(stored)
            outcome = change(reservations)
            # Unchanged by most refusals, so a run of them doesn't rewrite it each time.
            if shared and reservations != stored:
                _write_reservations(path, reservations)
            return outcome
    except (_ReservationsUnavailable, OSError):
        _warn_unchecked()
        return refused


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
    except (_ReservationsUnavailable, OSError):
        _log_throttled(
            _LoggedKind.UNRELEASED,
            logging.WARNING,
            "Could not release hosted upload reservation",
            exc_info=True,
        )


def _warn_unchecked() -> None:
    _log_throttled(
        _LoggedKind.UNCHECKED,
        logging.WARNING,
        "Refusing a hosted upload: its room on the upload volume can't be checked",
        exc_info=True,
    )


def _log_throttled(
    kind: _LoggedKind, level: int, message: str, *args: Any, exc_info: bool = False
) -> None:
    """Log what `kind` names, unless one of the same `kind` was logged in this worker
    within `LOG_THROTTLE_INTERVAL_SECONDS`."""
    now = time.monotonic()
    if now - _last_logged.get(kind, -math.inf) < LOG_THROTTLE_INTERVAL_SECONDS:
        return
    _last_logged[kind] = now
    logger.log(level, message, *args, exc_info=exc_info)


def _has_room(
    measure: Callable[[], Volume],
    need: Reservation,
    reservations: Mapping[str, Reservation],
    configured_min_free_bytes: Optional[int],
) -> bool:
    """Whether the volume can take `need` beside every reservation and keep its floor.

    What an upload in flight has already written is counted twice, once in what the
    volume reports free and once in its reservation, so uploads are refused that much
    early: the floor errs towards keeping room.
    """
    try:
        volume = measure()
    except OSError:
        _log_throttled(
            _LoggedKind.UNMEASURABLE,
            logging.WARNING,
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
    _log_throttled(
        _LoggedKind.FULL,
        logging.WARNING,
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
    """Hold the reservations against every other request, in this worker and the others;
    False without `fcntl`.

    A request first takes its turn in this worker, then the lock file's `flock`, both
    within one `MAX_RESERVATIONS_WAIT_SECONDS`. Raises `_ReservationsUnavailable` when
    they can't be held.
    """
    if not can_flock():
        yield False
        return
    deadline = time.monotonic() + MAX_RESERVATIONS_WAIT_SECONDS
    turn = _reservations_turn()
    if not turn.acquire(timeout=MAX_RESERVATIONS_WAIT_SECONDS):
        raise _ReservationsUnavailable("another request held them too long")
    try:
        lock_path = path.with_name(f"{path.name}.lock")
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        except OSError as error:
            raise _ReservationsUnavailable(f"can't open {lock_path}") from error
        try:
            if not take_flock(
                descriptor,
                max(0.0, deadline - time.monotonic()),
                RESERVATIONS_POLL_SECONDS,
            ):
                raise _ReservationsUnavailable("another worker held them too long")
            yield True
        finally:
            os.close(descriptor)
    finally:
        turn.release()


def _read_reservations(path: Path) -> Dict[str, Reservation]:
    """Every reservation the file holds; none if there is no file yet, or an empty one,
    which is logged.

    The file is only ever replaced whole, so one that can't be read was damaged, from
    outside or by a crash: it raises `_ReservationsUnavailable` until someone removes
    it, rather than forget the uploads in flight.
    """
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise _ReservationsUnavailable(f"can't read {path}") from error
    if not contents:
        # Unsynced, so a host crash can empty it, ending every worker it names; one
        # emptied from outside while they run is read the same, rather than refused.
        _log_throttled(
            _LoggedKind.EMPTIED,
            logging.WARNING,
            "Hosted upload reservations in %s were empty, and are read as holding none",
            path,
        )
        return {}
    # Any other unparsable file, NUL-filled by a crash too, deliberately fails closed.
    try:
        stored = orjson.loads(contents)
        if not isinstance(stored, dict):
            raise ValueError("not a JSON object")
        return {token: _stored_reservation(held) for token, held in stored.items()}
    except ValueError:
        _log_throttled(
            _LoggedKind.UNREADABLE,
            logging.ERROR,
            "Hosted upload reservations in %s can't be read; uploads are refused "
            "until the file is removed",
            path,
        )
        raise _ReservationsUnavailable(f"{path} is unreadable")


def _stored_reservation(held: Any) -> Reservation:
    """One reservation as `_write_reservations` stores it; `ValueError` for anything
    else, including a number out of the range it could have written."""
    if not isinstance(held, list) or len(held) != len(Reservation._fields):
        raise ValueError("not a reservation")
    bytes_, inodes, pid, created = held
    if not (
        all(
            type(count) is int and 0 <= count <= _MAX_COUNT
            for count in (bytes_, inodes)
        )
        and type(pid) is int
        and _is_pid_t(pid)
        and type(created) in (int, float)
    ):
        raise ValueError("a reservation out of range")
    return Reservation(bytes=bytes_, inodes=inodes, pid=pid, created=float(created))


def _is_pid_t(number: int) -> bool:
    """Whether `number` fits a pid_t, as `os.kill` needs it to."""
    return _MIN_PID <= number <= _MAX_PID


def _write_reservations(path: Path, reservations: Dict[str, Reservation]) -> None:
    replace_file(
        path, orjson.dumps({token: list(held) for token, held in reservations.items()})
    )


def _scanner_copy_worker(name: str) -> Optional[int]:
    """The worker whose malware scanner copy `name` is, or None for any other file."""
    if not name.startswith(SCANNER_COPY_PREFIX):
        return None
    worker, _, _ = name[len(SCANNER_COPY_PREFIX) :].partition("-")
    # ASCII digits only: `isdigit` also passes "²", which `int` refuses.
    if not (worker.isascii() and worker.isdigit()):
        return None
    pid = int(worker)
    return pid if _is_pid_t(pid) else None


def _sweep_spool(directory: Path) -> None:
    """Remove the malware scanner copies of workers that have gone, at most once per
    `SPOOL_SWEEP_INTERVAL_SECONDS` in each worker.

    Only a worker that died mid-scan leaves one behind; a scan still running keeps its
    copies however long it takes. Spooled parts have no name, so none is ever left.
    """
    global _last_spool_sweep
    now = time.monotonic()
    if now - _last_spool_sweep < SPOOL_SWEEP_INTERVAL_SECONDS:
        return
    _last_spool_sweep = now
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


def _spool_file_budget() -> Optional[int]:
    """How many hosted uploads this worker may spool at once; None when nothing limits
    the files it may open."""
    if resource is None:
        return None
    soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft_limit == resource.RLIM_INFINITY:
        return None
    share = int(soft_limit * UPLOADS_SHARE_OF_OPEN_FILES) // DESCRIPTORS_PER_UPLOAD
    # At least one: a limit too small for its share to hold an upload still takes
    # uploads one at a time, rather than refusing every one.
    return max(1, share)


def _take_spool_slot() -> None:
    """Count one more spool file open in this worker, or refuse the upload at its budget."""
    global _open_spool_files
    budget = _spool_file_budget()
    with _open_spool_files_lock:
        full = budget is not None and _open_spool_files >= budget
        if not full:
            _open_spool_files += 1
    if full:
        _warn_spool_budget(budget)
        raise UploadStorageFull()


def _give_back_spool_slot() -> None:
    global _open_spool_files
    with _open_spool_files_lock:
        _open_spool_files -= 1


def _warn_spool_budget(budget: Optional[int]) -> None:
    _log_throttled(
        _LoggedKind.AT_SPOOL_BUDGET,
        logging.WARNING,
        "Refusing hosted uploads: this worker has %s upload spool files open, the "
        "budget its soft open-file limit (RLIMIT_NOFILE) allows",
        budget,
    )


def _close_spool(file: IO[bytes]) -> None:
    try:
        file.close()
    except OSError:
        # Its request is over, so a file that fails to close must not replace its
        # response. After a part's flush fails, its buffered bytes fail the close too.
        _log_throttled(
            _LoggedKind.UNCLOSED,
            logging.WARNING,
            "Could not close a hosted upload spool file",
            exc_info=True,
        )
    finally:
        _give_back_spool_slot()


def _spool_file(directory: Path) -> IO[bytes]:
    """The file a request's parts spool to. Unnamed, so the space goes back when it
    closes, even if its worker dies first."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryFile(dir=directory)
    except OSError as error:
        raise _spool_refusal(
            _LoggedKind.SPOOL_UNMADE,
            "Refusing a hosted upload: its spool can't be created",
        ) from error


def _spool_refusal(kind: _LoggedKind, message: str) -> UploadStorageFull:
    """Log `message` as `kind` with the `OSError` being handled, and return the 507
    that ends the upload, for the handler to raise from that error."""
    _log_throttled(kind, logging.WARNING, message, exc_info=True)
    return UploadStorageFull()


def _step_ahead(received: int, step: int, limit: int) -> int:
    """How much a reservation covers once `received` has arrived, in bytes or in parts
    (counting the one just started): a step more, but never past what may arrive."""
    return min(limit, received + step)


class _UploadSpool:
    """The one file all of a hosted request's parts spool to, each after the last.

    Only ever appended to; each part reads back its own stretch. A write or read that
    fails ends the upload with the 507. It holds one of the worker's spool slots until
    it is closed, or dropped unclosed.
    """

    def __init__(self, directory: Path) -> None:
        _take_spool_slot()
        try:
            self._file = _spool_file(directory)
        except BaseException:
            _give_back_spool_slot()
            raise
        self.size = 0
        self._finalizer = weakref.finalize(self, _close_spool, self._file)

    @property
    def closed(self) -> bool:
        return self._file.closed

    def append(self, data: "ReadableBuffer") -> None:
        # Flushed at once, so a write that fails does so here, for the part it belongs
        # to, rather than at whichever seek or read comes next.
        try:
            self._file.seek(self.size)
            self._file.write(data)
            self._file.flush()
        except OSError as error:
            raise _spool_refusal(
                _LoggedKind.UNSPOOLED,
                "Refusing a hosted upload: a part can't be spooled",
            ) from error
        self.size += memoryview(data).nbytes

    def read_at(self, offset: int, size: int) -> bytes:
        try:
            self._file.seek(offset)
            return self._file.read(size)
        except OSError as error:
            raise _spool_refusal(
                _LoggedKind.NOT_READ_BACK,
                "Refusing a hosted upload: a part can't be read back from its spool",
            ) from error

    def close(self) -> None:
        self._finalizer()


class _UploadLease:
    """The room one hosted upload holds, grown as its parts and bytes arrive."""

    def __init__(
        self,
        path: Path,
        spool: Path,
        configured_min_free_bytes: Optional[int],
        body_limit: int,
        parts_limit: int,
    ) -> None:
        self.path = path
        self.spool = spool
        self.configured_min_free_bytes = configured_min_free_bytes
        self.body_limit = body_limit
        self.parts_limit = parts_limit
        self.created = time.time()
        self.token: Optional[str] = None
        self.received_bytes = 0
        self.received_parts = 0
        self.covered_bytes = _step_ahead(0, UPLOAD_RESERVATION_STEP_BYTES, body_limit)
        self.covered_parts = _step_ahead(0, UPLOAD_RESERVATION_STEP_PARTS, parts_limit)

    def reservation(self, covered_bytes: int, covered_parts: int) -> Reservation:
        return Reservation(
            bytes=UPLOAD_COPIES * covered_bytes,
            # The file each part is saved to, the one spool file they all share, and
            # the folders the upload may make.
            inodes=covered_parts + 1 + MAX_HOSTED_UPLOAD_FOLDERS,
            pid=os.getpid(),
            created=self.created,
        )

    def measure(self) -> Volume:
        return measure_volume(self.spool)

    def part_started(self) -> None:
        self.received_parts += 1
        if self.received_parts > self.covered_parts:
            self._grow(
                self.covered_bytes,
                _step_ahead(
                    self.received_parts, UPLOAD_RESERVATION_STEP_PARTS, self.parts_limit
                ),
            )

    def received(self, size: int) -> None:
        self.received_bytes += size
        if self.received_bytes > self.covered_bytes:
            self._grow(
                _step_ahead(
                    self.received_bytes, UPLOAD_RESERVATION_STEP_BYTES, self.body_limit
                ),
                self.covered_parts,
            )

    def _grow(self, covered_bytes: int, covered_parts: int) -> None:
        assert self.token is not None
        if not grow(
            self.path,
            self.token,
            self.reservation(covered_bytes, covered_parts),
            self.measure,
            self.configured_min_free_bytes,
        ):
            raise UploadStorageFull()
        self.covered_bytes, self.covered_parts = covered_bytes, covered_parts


class _SpooledPart(io.RawIOBase):
    """One part of a hosted upload: its stretch of the request's spool file, read back
    as a file of its own.

    Werkzeug writes each part to its end before it starts the next, so a part is one
    stretch, and grows only while it is the newest. Each write grows the upload's
    reservation first. It lends out no descriptor: the spool's would read every part.
    Read it from its request's thread, in blocks as `save` does: the parts share one file
    position, and as a raw stream it reads lines a byte at a time.
    """

    # Optional for tests alone: an upload's parts are always made with its lease.
    def __init__(self, spool: _UploadSpool, lease: Optional[_UploadLease]) -> None:
        super().__init__()
        self._spool = spool
        self._lease = lease
        self._start = spool.size
        self._length = 0
        self._position = 0

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def write(self, data: "ReadableBuffer") -> int:
        self._check_open()
        if (
            self._position != self._length
            or self._start + self._length != self._spool.size
        ):
            # Not `io.UnsupportedOperation`: as a ValueError, Werkzeug's parser would
            # swallow it into an empty form, and as an OSError it would read as a
            # failing disk. A part out of order is a logic error and must fail loudly.
            raise RuntimeError(
                "A spooled part only grows at its end, before the next part starts"
            )
        size = memoryview(data).nbytes
        if self._lease is not None:
            self._lease.received(size)
        self._spool.append(data)
        self._length += size
        self._position += size
        return size

    def read(self, size: Optional[int] = -1) -> bytes:
        self._check_open()
        remaining = max(0, self._length - self._position)
        if size is None or size < 0 or size > remaining:
            size = remaining
        if size == 0:
            return b""
        data = self._spool.read_at(self._start + self._position, size)
        self._position += len(data)
        return data

    def readinto(self, buffer: "WriteableBuffer") -> int:
        with memoryview(buffer) as view, view.cast("B") as target:
            data = self.read(target.nbytes)
            target[: len(data)] = data
        return len(data)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self._check_open()
        if whence == io.SEEK_SET:
            position = offset
        elif whence == io.SEEK_CUR:
            position = self._position + offset
        elif whence == io.SEEK_END:
            position = self._length + offset
        else:
            raise ValueError(f"invalid whence ({whence!r})")
        if position < 0:
            raise ValueError(f"negative seek position {position!r}")
        self._position = position
        return position

    def tell(self) -> int:
        self._check_open()
        return self._position

    def _check_open(self) -> None:
        if self.closed:
            raise ValueError("I/O operation on closed file.")


class HostedUploadRequest(flask.Request):
    """Flask's request, keeping hosted upload parts out of the worker's memory.

    Under `SERVER_MODE` every file part spools to the upload volume, however small, and
    grows its upload's reservation as it arrives; reading one with no reservation to
    grow raises. All of a request's parts share one spool file, opened when its upload
    is admitted and closed with the request. No text field may hold more than
    `HOSTED_MAX_FORM_MEMORY_SIZE`, and the number of parts is always bounded. Elsewhere
    this is Werkzeug's own behaviour. Decided per request, like every other hosted rule.
    """

    _upload_spool: Optional[_UploadSpool] = None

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
        lease = g.get(_LEASE_ATTRIBUTE)
        if lease is None:
            # Its parts would take room nothing reserved: a route missing the decorator.
            raise RuntimeError(
                "A hosted upload was read without @hosted_upload_space_required"
            )
        lease.part_started()
        return cast(IO[bytes], _SpooledPart(self.open_upload_spool(), lease))

    def open_upload_spool(self) -> _UploadSpool:
        """This request's spool, opened on first use, which takes one of its worker's
        spool slots."""
        if self._upload_spool is None:
            self._upload_spool = _UploadSpool(
                upload_spool_directory(current_app.config)
            )
        return self._upload_spool

    def close(self) -> None:
        # Flask calls this only once every teardown has returned; if one raises, the
        # spool's finalizer is what gives its slot back.
        try:
            super().close()
        finally:
            if self._upload_spool is not None:
                self._upload_spool.close()


def hosted_upload_space_required(func: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse a hosted upload the upload volume has no room for, or its worker no spool
    file, and reserve its room as its body arrives.

    For every route that stores a hosted upload. A body that isn't multipart is refused
    with a 400 before anything reads it or opens a spool file for it. The room it
    reserves is given back by `release_upload_reservation` when the request ends,
    however it ends, and its spool file is closed with the request.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if current_app.config["SERVER_MODE"]:
            if request.mimetype != HOSTED_UPLOAD_MIMETYPE:
                return response_bad_request(NOT_MULTIPART_REFUSAL)
            refusal = _reserve_for_this_upload()
            if refusal is not None:
                return refusal
        return func(*args, **kwargs)

    setattr(wrapper, HOSTED_UPLOAD_SPACE_MARKER, True)
    return wrapper


def upload_storage_full_response(_error: Optional[BaseException] = None) -> Any:
    return response_insufficient_storage(
        UploadStorageFull.DEFAULT_MESSAGE, reason=UPLOAD_STORAGE_FULL
    )


def _reserve_for_this_upload() -> Optional[Any]:
    config = current_app.config
    body_limit = expected_upload_bytes(
        request.content_length, request.max_content_length
    )
    if body_limit is None:
        return None
    if request.content_length is None:
        # Nothing else bounds a body that declares no size, so it ends where its
        # reservation could at most grow to.
        request.max_content_length = body_limit

    # `HostedUploadRequest.max_form_parts` is never None under SERVER_MODE.
    parts_limit = cast(int, request.max_form_parts)

    spool = upload_spool_directory(config)
    # Before the reservation, which takes a lock every worker shares: a worker at its
    # budget refuses without it. From here the upload holds its slot until its request
    # ends, even while none of its body has arrived.
    try:
        cast(HostedUploadRequest, request).open_upload_spool()
    except UploadStorageFull:
        return upload_storage_full_response()
    _sweep_spool(spool)

    lease = _UploadLease(
        path=reservations_path(config),
        spool=spool,
        configured_min_free_bytes=config["MIN_HOSTED_FREE_BYTES"],
        body_limit=body_limit,
        parts_limit=parts_limit,
    )
    lease.token = reserve(
        lease.path,
        lease.reservation(lease.covered_bytes, lease.covered_parts),
        lease.measure,
        lease.configured_min_free_bytes,
        fits=lease.reservation(lease.body_limit, lease.parts_limit),
    )
    if lease.token is None:
        return upload_storage_full_response()
    setattr(g, _LEASE_ATTRIBUTE, lease)
    return None


def release_upload_reservation(_error: Optional[BaseException] = None) -> None:
    """Give back the room this request's upload reserved, whatever its outcome."""
    lease = g.pop(_LEASE_ATTRIBUTE, None)
    if lease is not None and lease.token is not None:
        release(lease.path, lease.token)
