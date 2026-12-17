# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Removing hosted uploads nobody can reach any more, and those past their retention.

Under `SERVER_MODE` every saved upload stays on the upload volume until something here
removes it, and the volume's free-space floor (`hosted_uploads.py`) refuses new uploads
once they have filled it. Two things remove one:

- its session dropping it from the cookie's list, when no instance still reads it
  (`views._remove_unreachable_hosted_uploads`), and
- a sweep of every upload older than `HOSTED_UPLOAD_RETENTION_HOURS`, whoever holds it.

Only a hosted upload is ever removed. It is told apart by the name the server gave it
(`file_uploads.hosted_upload_time`), which also says when it was saved, and it must be
a real folder or file, never a link, directly in one of the upload folders under the
local data directory. Demo reports, the upload spool and anything an operator put
there keep other names, so they stay.
"""

import contextlib
import logging
import os
import stat
import time
from pathlib import Path
from typing import (
    Any,
    Callable,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
)

from ttnn_visualizer.file_locks import try_flock
from ttnn_visualizer.file_uploads import hosted_upload_time

logger = logging.getLogger(__name__)

# Under APP_DATA_DIRECTORY, which every worker shares. It is the sweep's lock, held for
# as long as one runs, and holds the time the next sweep's interval counts from: when
# the last one started, or earlier where it left uploads for a retry.
SWEEP_LOCK_FILE_NAME = "upload-retention.lock"

# Uploads are swept at most this often, in each worker and across them. An upload only
# becomes old enough by time passing, so a sweep finds what the last one left this long.
SWEEP_INTERVAL_SECONDS = 300
_last_sweep = -float("inf")

# The longest a sweep goes on listing and starting removals. It runs inside a request,
# and under gevent its file work holds every other request of its worker, which
# gunicorn kills once it has been silent for its timeout (60 seconds by default). What
# a sweep leaves, the first after a deploy above all, is taken up this soon after
# rather than a whole interval later.
SWEEP_BUDGET_SECONDS = 2
SWEEP_RETRY_SECONDS = 30
# The part of the budget listing may take, so removing always has the rest.
_LISTING_SHARE = 0.5

# A worker lists the upload folders a round at a time, going on from where its last
# sweep stopped, so a folder of any size is listed in bounded time per sweep and names
# past a long run of recent ones are reached. It holds at most this many aged uploads
# found and not yet tried, and yields to its other requests every
# `_LISTING_YIELD_EVERY` names and between removals.
SWEEP_BATCH = 1000
_LISTING_YIELD_EVERY = 500
# Long enough for the event loop to poll its sockets: `sleep(0)` only lets callbacks
# already queued run, so a request that arrives mid-sweep would wait the sweep out.
_YIELD_SECONDS = 0.001


class UploadFolder(NamedTuple):
    """One folder hosted uploads are saved in, and how one of its uploads is removed."""

    directory: Path
    # A report is a folder; an NPE trace, and the index built beside it, a file.
    is_folder: bool
    remove: Callable[[Path], None]
    # Never removed whatever they are named.
    demo_names: FrozenSet[str] = frozenset()


def removable_upload(folder: UploadFolder, root: Path, name: str) -> Optional[Path]:
    """The hosted upload `name` in `folder`, or None for anything that must stay.

    Everything is resolved first: the folder has to be inside `root`, the local data
    directory, and the upload a real entry directly in it, so no link or crafted name
    reaches anything else.
    """
    if hosted_upload_time(name) is None or name in folder.demo_names:
        return None
    if Path(name).name != name:
        return None
    try:
        directory = folder.directory.resolve(strict=True)
        if root.resolve(strict=True) not in directory.parents:
            return None
        upload = directory / name
        mode = upload.lstat().st_mode
        is_upload = stat.S_ISDIR(mode) if folder.is_folder else stat.S_ISREG(mode)
        if not is_upload or upload.resolve(strict=True) != upload:
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return upload


def remove_hosted_upload(folder: UploadFolder, root: Path, name: str) -> bool:
    """Remove the hosted upload `name` from `folder`; whether it went. Never raises.

    One that another worker is removing, or has removed, is not an error, and one that
    can't be removed now is left for the next sweep.
    """
    upload = removable_upload(folder, root, name)
    if upload is None:
        return False
    try:
        folder.remove(upload)
    except FileNotFoundError:
        return False
    except Exception:
        # Whatever went wrong with this one, the rest of a sweep still runs, and the
        # request it ran before is answered.
        logger.warning("Could not remove the hosted upload %s", upload, exc_info=True)
        return False
    return True


def sweep_aged_uploads(
    folders: Iterable[UploadFolder],
    root: Path,
    retention_seconds: float,
    lock_path: Path,
) -> int:
    """Remove hosted uploads saved more than `retention_seconds` ago, for at most
    `SWEEP_BUDGET_SECONDS`; how many went. At most once per `SWEEP_INTERVAL_SECONDS`,
    and by one worker at a time.

    Its age is counted from the second in its name, which nothing a visitor does can
    move, so reading a report never keeps it. An upload is named once its parts are
    scanned, so one being saved is younger than any retention the settings accept. One
    being read when it goes stays readable through the files that request has open; its
    next request is told the report is not found. Never raises: the request this runs
    before had nothing to do with it.
    """
    global _last_sweep
    if not sweep_is_due():
        return 0
    started = time.monotonic()
    _last_sweep = started
    try:
        with _sweep_turn(lock_path) as turn:
            if turn is None:
                # Another worker swept or is sweeping. Look again at its retry, rather
                # than a whole interval on, in case it leaves uploads for one.
                _last_sweep = _due_after_retry(started)
                return 0
            listing = _listing_for(tuple(folders), root)
            listing.list_aged(
                turn.now - retention_seconds,
                started + SWEEP_BUDGET_SECONDS * _LISTING_SHARE,
            )
            removed = listing.remove_within_budget(root, started)
            more = listing.has_more()
            if more:
                # Sooner than a whole interval, in this worker and the others.
                _last_sweep = _due_after_retry(time.monotonic())
                turn.record(_due_after_retry(time.time()))
            else:
                _end_listing()
    except OSError:
        logger.warning("Could not sweep hosted uploads", exc_info=True)
        return 0
    if removed:
        logger.info(
            "Removed %d hosted uploads past their retention%s",
            removed,
            "; more are left for the next sweep" if more else "",
        )
    return removed


def sweep_is_due() -> bool:
    """Whether this worker may try a sweep yet: cheap, so a request can ask before
    gathering what a sweep needs."""
    return time.monotonic() - _last_sweep >= SWEEP_INTERVAL_SECONDS


def sweep_lock_path(config: Mapping[str, Any]) -> Path:
    """The lock every worker of an app with `config` sweeps under."""
    return Path(config["APP_DATA_DIRECTORY"]) / SWEEP_LOCK_FILE_NAME


def _due_after_retry(now: float) -> float:
    """The time of a last sweep that makes the next one due `SWEEP_RETRY_SECONDS`
    after `now`."""
    return now - SWEEP_INTERVAL_SECONDS + SWEEP_RETRY_SECONDS


def _let_others_run() -> None:
    time.sleep(_YIELD_SECONDS)


_AgedUpload = Tuple[int, UploadFolder, str]


class _Listing:
    """A worker's round of listing the upload folders, kept from one of its sweeps to
    the next: where it has got to, and the aged uploads it has found and not yet tried.

    Only touched under the sweep's lock, which keeps a worker's own sweeps apart too.
    """

    def __init__(self, folders: Tuple[UploadFolder, ...], root: Path):
        self.folders = folders
        self.root = root
        self._names = _listed_names(folders, root)
        self._listed_all = False
        self._found: List[_AgedUpload] = []

    def list_aged(self, saved_before: float, deadline: float) -> None:
        """Go on listing, keeping the uploads saved before `saved_before` that a sweep
        could remove, until `deadline`, `SWEEP_BATCH` are held or the round ends.

        It gets through `_LISTING_YIELD_EVERY` names before it looks at the clock, so
        every sweep makes headway. What can never be removed, a demo report, a link or
        the wrong kind of entry, is left out here, so it never fills the batch.
        """
        listed = 0
        while not self._listed_all and len(self._found) < SWEEP_BATCH:
            try:
                folder, entry = next(self._names)
            except StopIteration:
                self._listed_all = True
                break
            saved = _aged_upload_time(folder, entry, saved_before)
            if saved is not None:
                self._found.append((saved, folder, entry.name))
            listed += 1
            if listed % _LISTING_YIELD_EVERY == 0:
                _let_others_run()
                if time.monotonic() >= deadline:
                    break

    def remove_within_budget(self, root: Path, started: float) -> int:
        """Try the uploads found, oldest first, until `SWEEP_BUDGET_SECONDS` have
        passed since `started`; how many went.

        One that can't be removed is not tried again this round, so it never holds up
        those behind it; the next round finds it again. The budget is checked between
        uploads: one is always tried, and none is left half removed for it.
        """
        self._found.sort(key=lambda upload: (upload[0], upload[2]), reverse=True)
        removed = 0
        tried = 0
        while self._found:
            if tried and time.monotonic() - started >= SWEEP_BUDGET_SECONDS:
                break
            _saved, folder, name = self._found.pop()
            removed += remove_hosted_upload(folder, root, name)
            tried += 1
            _let_others_run()
        return removed

    def has_more(self) -> bool:
        """Whether this round has uploads left to try or names left to list."""
        return bool(self._found) or not self._listed_all


_listing: Optional[_Listing] = None


def _listing_for(folders: Tuple[UploadFolder, ...], root: Path) -> _Listing:
    """This worker's round of listing `folders`, going on from its last sweep, or a new
    one where it has none or its folders have changed."""
    global _listing
    if _listing is None or _listing.folders != folders or _listing.root != root:
        _listing = _Listing(folders, root)
    return _listing


def _end_listing() -> None:
    """Have this worker's next sweep start a new round."""
    global _listing
    _listing = None


def _listed_names(
    folders: Tuple[UploadFolder, ...], root: Path
) -> Iterator[Tuple[UploadFolder, "os.DirEntry[str]"]]:
    """Every entry of every upload folder, a folder at a time.

    A folder outside `root` is never listed, and is logged, as retention is then off
    for its whole kind. One that can't be listed is logged and the rest still listed.
    """
    for folder in folders:
        if not _inside(folder.directory, root):
            logger.warning(
                "Not sweeping %s: it is not inside the local data directory",
                folder.directory,
            )
            continue
        try:
            with os.scandir(folder.directory) as entries:
                for entry in entries:
                    yield folder, entry
        except FileNotFoundError:
            continue  # Made by its first upload.
        except OSError:
            logger.warning(
                "Could not list hosted uploads in %s", folder.directory, exc_info=True
            )


def _inside(directory: Path, root: Path) -> bool:
    try:
        return root.resolve(strict=True) in directory.resolve(strict=True).parents
    except FileNotFoundError:
        return True  # Not made yet: listed as empty.
    except (OSError, RuntimeError):
        return False


def _aged_upload_time(
    folder: UploadFolder, entry: "os.DirEntry[str]", saved_before: float
) -> Optional[int]:
    """When `entry` was saved, if it is an upload of `folder` saved before
    `saved_before` that a sweep could remove; None for anything else.

    Only a first look, from the listing: `removable_upload` decides.
    """
    saved = hosted_upload_time(entry.name)
    if saved is None or saved >= saved_before or entry.name in folder.demo_names:
        return None
    try:
        if folder.is_folder:
            is_upload = entry.is_dir(follow_symlinks=False)
        else:
            is_upload = entry.is_file(follow_symlinks=False)
    except OSError:
        return None
    return saved if is_upload else None


class _SweepTurn(NamedTuple):
    """A worker's turn at sweeping: the time it began, and the lock file it holds."""

    now: float
    descriptor: int

    def record(self, last_sweep: float) -> None:
        """Store `last_sweep` as the time the next sweep's interval counts from."""
        os.ftruncate(self.descriptor, 0)
        os.pwrite(self.descriptor, repr(last_sweep).encode(), 0)


@contextlib.contextmanager
def _sweep_turn(lock_path: Path) -> Iterator[Optional[_SweepTurn]]:
    """Take this deployment's turn at sweeping, or None when another worker is
    sweeping or one swept within `SWEEP_INTERVAL_SECONDS`.

    The lock is held until the sweep ends, so two sweeps never remove the same upload;
    a session's trim takes no lock, and meeting a sweep on one upload is harmless. The
    time is stored before anything is removed: a sweep whose worker dies is not tried
    again at once by the next request.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if not try_flock(descriptor):
            yield None
            return
        turn = _SweepTurn(time.time(), descriptor)
        last = _read_last_sweep(descriptor)
        # A time ahead of now is a clock that went back: sweep rather than wait for it.
        if last is not None and 0 <= turn.now - last < SWEEP_INTERVAL_SECONDS:
            yield None
            return
        turn.record(turn.now)
        yield turn
    finally:
        os.close(descriptor)


def _read_last_sweep(descriptor: int) -> Optional[float]:
    try:
        return float(os.pread(descriptor, 64, 0))
    except ValueError:
        return None  # Never swept, or not a time: sweep.
