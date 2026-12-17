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
# as long as one runs, and holds the time the next sweep's interval counts from (when
# the last one started, or earlier where it left uploads for a retry) and where the
# next sweep's listing starts.
SWEEP_LOCK_FILE_NAME = "upload-retention.lock"

# Uploads are swept at most this often, in each worker and across them. An upload only
# becomes old enough by time passing, so a sweep finds what the last one left this long.
SWEEP_INTERVAL_SECONDS = 300
_last_sweep = -float("inf")

# The longest a sweep goes on starting removals. It runs inside a request, and under
# gevent its file work holds every other request of its worker, which gunicorn kills
# once it has been silent for its timeout (60 seconds by default). What a sweep leaves,
# the first after a deploy above all, is taken up this soon after rather than a whole
# interval later.
SWEEP_BUDGET_SECONDS = 2
SWEEP_RETRY_SECONDS = 30

# Listing the folders counts against the same budget. It yields to the worker's other
# requests every `_LISTING_YIELD_EVERY` names, and keeps only the oldest `SWEEP_BATCH`
# it finds, so a backlog of any size costs a sweep bounded time and memory: the rest
# are found by the sweeps after. A listing cut short is taken up where it stopped, by
# whichever worker sweeps next, so names past a long run of recent ones are reached.
SWEEP_BATCH = 1000
_LISTING_YIELD_EVERY = 500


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
    """Remove hosted uploads saved more than `retention_seconds` ago, oldest first, for
    at most `SWEEP_BUDGET_SECONDS`; how many went. At most once per
    `SWEEP_INTERVAL_SECONDS`, and by one worker at a time.

    Its age is counted from the second in its name, which nothing a visitor does can
    move, so reading a report never keeps it. An upload being saved is younger than any
    retention the settings accept. One being read when it goes stays readable through
    the files that request has open; its next request is told the report is not found.
    Never raises: the request this runs before had nothing to do with it.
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
            aged, more, stopped = _aged_uploads(
                folders, turn.now - retention_seconds, started, turn.resume
            )
            removed, left = _remove_within_budget(aged, root, started)
            more = more or stopped is not None
            resume = stopped or _LISTING_START
            if left or more:
                # Sooner than a whole interval, in this worker and the others.
                _last_sweep = _due_after_retry(time.monotonic())
                turn.record(_due_after_retry(time.time()), resume)
            else:
                turn.record(turn.now, resume)
    except OSError:
        logger.warning("Could not sweep hosted uploads", exc_info=True)
        return 0
    if removed:
        logger.info(
            "Removed %d hosted uploads past their retention; %s left for the next sweep",
            removed,
            f"{left} or more" if more else left,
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


_AgedUpload = Tuple[int, UploadFolder, str]


class _ListingPlace(NamedTuple):
    """Where a sweep's listing starts: a folder, by its place among the folders, and
    how many of its names to pass over first."""

    folder: int
    skip: int


_LISTING_START = _ListingPlace(0, 0)


def _aged_uploads(
    folders: Iterable[UploadFolder],
    saved_before: float,
    started: float,
    start: _ListingPlace = _LISTING_START,
) -> Tuple[List[_AgedUpload], bool, Optional[_ListingPlace]]:
    """The oldest `SWEEP_BATCH` names saved before `saved_before`, oldest first, with
    their folders; whether there are more beyond the batch; and where the listing
    stopped, if `SWEEP_BUDGET_SECONDS` since `started` ran out first.

    Listed from `start`, round to the folder before it, so a listing cut short goes on
    where it stopped. A name passed over there is listed again only by the next whole
    round: one removed meanwhile can shift the rest, which only delays them. Each
    listing gets through `_LISTING_YIELD_EVERY` names before it looks at the budget, so
    every one makes headway. A folder that can't be listed is left out and the rest
    still swept.
    """
    folders = list(folders)
    if start.folder >= len(folders):
        start = _LISTING_START
    aged: List[_AgedUpload] = []
    more = False
    listed = 0
    for step in range(len(folders)):
        index = (start.folder + step) % len(folders)
        folder = folders[index]
        skip = start.skip if step == 0 else 0
        position = 0
        try:
            with os.scandir(folder.directory) as entries:
                for entry in entries:
                    position += 1
                    if position <= skip:
                        if position % _LISTING_YIELD_EVERY == 0:
                            time.sleep(0)
                        continue
                    saved = hosted_upload_time(entry.name)
                    if saved is not None and saved < saved_before:
                        aged.append((saved, folder, entry.name))
                        if len(aged) >= 2 * SWEEP_BATCH:
                            aged, more = _oldest(aged), True
                    listed += 1
                    if listed % _LISTING_YIELD_EVERY == 0:
                        time.sleep(0)
                        if time.monotonic() - started >= SWEEP_BUDGET_SECONDS:
                            return _oldest(aged), more, _ListingPlace(index, position)
        except FileNotFoundError:
            continue  # Made by its first upload.
        except OSError:
            logger.warning(
                "Could not list hosted uploads in %s", folder.directory, exc_info=True
            )
            continue
    more = more or len(aged) > SWEEP_BATCH
    return _oldest(aged), more, None


def _oldest(aged: List[_AgedUpload]) -> List[_AgedUpload]:
    """The first `SWEEP_BATCH` of `aged`, oldest first."""
    return sorted(aged, key=lambda upload: (upload[0], upload[2]))[:SWEEP_BATCH]


def _remove_within_budget(
    aged: List[_AgedUpload], root: Path, started: float
) -> Tuple[int, int]:
    """Remove `aged` in order until `SWEEP_BUDGET_SECONDS` have passed since `started`;
    how many went, and how many were not reached.

    A removal is file work that holds a gevent worker's whole loop, so the worker's
    other requests get a turn between uploads, and a backlog is spread over sweeps
    rather than outlasting the worker's timeout. The budget is checked between
    uploads: one upload is always tried, and is never left half removed for it.
    """
    removed = 0
    for index, (_saved, folder, name) in enumerate(aged):
        if index and time.monotonic() - started >= SWEEP_BUDGET_SECONDS:
            return removed, len(aged) - index
        removed += remove_hosted_upload(folder, root, name)
        time.sleep(0)
    return removed, 0


class _SweepTurn(NamedTuple):
    """A worker's turn at sweeping: the time it began, the lock file it holds, and
    where its listing starts."""

    now: float
    descriptor: int
    resume: _ListingPlace = _LISTING_START

    def record(self, last_sweep: float, resume: _ListingPlace) -> None:
        """Store `last_sweep` as the time the next sweep's interval counts from, and
        `resume` as where its listing starts."""
        os.ftruncate(self.descriptor, 0)
        contents = f"{last_sweep!r} {resume.folder} {resume.skip}"
        os.pwrite(self.descriptor, contents.encode(), 0)


@contextlib.contextmanager
def _sweep_turn(lock_path: Path) -> Iterator[Optional[_SweepTurn]]:
    """Take this deployment's turn at sweeping, or None when another worker is
    sweeping or one swept within `SWEEP_INTERVAL_SECONDS`.

    The lock is held until the sweep ends, so two never remove the same upload. The
    time is stored before anything is removed: a sweep whose worker dies is not tried
    again at once by the next request.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if not try_flock(descriptor):
            yield None
            return
        turn = _SweepTurn(time.time(), descriptor, _read_listing_place(descriptor))
        last = _read_last_sweep(descriptor)
        # A time ahead of now is a clock that went back: sweep rather than wait for it.
        if last is not None and 0 <= turn.now - last < SWEEP_INTERVAL_SECONDS:
            yield None
            return
        turn.record(turn.now, turn.resume)
        yield turn
    finally:
        os.close(descriptor)


def _read_lock_file(descriptor: int) -> List[str]:
    return os.pread(descriptor, 128, 0).decode("ascii", "replace").split()


def _read_last_sweep(descriptor: int) -> Optional[float]:
    try:
        return float(_read_lock_file(descriptor)[0])
    except (IndexError, ValueError):
        return None  # Never swept, or not a time: sweep.


def _read_listing_place(descriptor: int) -> _ListingPlace:
    try:
        folder, skip = (int(field) for field in _read_lock_file(descriptor)[1:3])
    except ValueError:
        return _LISTING_START  # Written before listings resumed, or not a place.
    if folder < 0 or skip < 0:
        return _LISTING_START
    return _ListingPlace(folder, skip)
