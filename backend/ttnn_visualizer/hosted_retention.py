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
from typing import Callable, FrozenSet, Iterable, Iterator, NamedTuple, Optional

from ttnn_visualizer.file_locks import try_flock
from ttnn_visualizer.file_uploads import hosted_upload_time

logger = logging.getLogger(__name__)

# Under APP_DATA_DIRECTORY, which every worker shares. It is the sweep's lock, held for
# as long as one runs, and holds the time the last one started.
SWEEP_LOCK_FILE_NAME = "upload-retention.lock"

# Uploads are swept at most this often, in each worker and across them. An upload only
# becomes old enough by time passing, so a sweep finds what the last one left this long.
SWEEP_INTERVAL_SECONDS = 300
_last_sweep = -float("inf")


class UploadFolder(NamedTuple):
    """One folder hosted uploads are saved in, and how one of its uploads is removed."""

    directory: Path
    # A report is a folder; an NPE trace, and the index built beside it, a file.
    holds_folders: bool
    remove: Callable[[Path], None]
    # Never removed whatever they are named: the demo reports.
    kept_names: FrozenSet[str] = frozenset()


def removable_upload(folder: UploadFolder, root: Path, name: str) -> Optional[Path]:
    """The hosted upload `name` in `folder`, or None for anything that must stay.

    Everything is resolved first: the folder has to be inside `root`, the local data
    directory, and the upload a real entry directly in it, so no link or crafted name
    reaches anything else.
    """
    if hosted_upload_time(name) is None or name in folder.kept_names:
        return None
    if Path(name).name != name:
        return None
    try:
        directory = folder.directory.resolve(strict=True)
        if root.resolve(strict=True) not in directory.parents:
            return None
        upload = directory / name
        mode = upload.lstat().st_mode
        is_upload = stat.S_ISDIR(mode) if folder.holds_folders else stat.S_ISREG(mode)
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
    """Remove every hosted upload saved more than `retention_seconds` ago; how many
    went. At most once per `SWEEP_INTERVAL_SECONDS`, and by one worker at a time.

    Its age is counted from the second in its name, which nothing a visitor does can
    move, so reading a report never keeps it. An upload being saved is younger than any
    retention the settings accept. One being read when it goes stays readable through
    the files that request has open; its next request is told the report is not found.
    Never raises: the request this runs before had nothing to do with it.
    """
    global _last_sweep
    started = time.monotonic()
    if started - _last_sweep < SWEEP_INTERVAL_SECONDS:
        return 0
    _last_sweep = started
    try:
        with _sweep_turn(lock_path) as now:
            if now is None:
                return 0
            removed = sum(
                _sweep_folder(folder, root, now - retention_seconds)
                for folder in folders
            )
    except OSError:
        logger.warning("Could not sweep hosted uploads", exc_info=True)
        return 0
    if removed:
        logger.info("Removed %d hosted uploads past their retention", removed)
    return removed


def _sweep_folder(folder: UploadFolder, root: Path, saved_before: float) -> int:
    try:
        with os.scandir(folder.directory) as entries:
            names = [entry.name for entry in entries]
    except FileNotFoundError:
        return 0  # Made by its first upload.
    removed = 0
    for name in names:
        saved = hosted_upload_time(name)
        if saved is not None and saved < saved_before:
            removed += remove_hosted_upload(folder, root, name)
    return removed


@contextlib.contextmanager
def _sweep_turn(lock_path: Path) -> Iterator[Optional[float]]:
    """Take this deployment's turn at sweeping: the time now, or None when another
    worker is sweeping or one swept within `SWEEP_INTERVAL_SECONDS`.

    The lock is held until the sweep ends, so two never remove the same upload.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if not try_flock(descriptor):
            yield None
            return
        now = time.time()
        last = _read_last_sweep(descriptor)
        # A time ahead of now is a clock that went back: sweep rather than wait for it.
        if last is not None and 0 <= now - last < SWEEP_INTERVAL_SECONDS:
            yield None
            return
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, repr(now).encode(), 0)
        yield now
    finally:
        os.close(descriptor)


def _read_last_sweep(descriptor: int) -> Optional[float]:
    try:
        return float(os.pread(descriptor, 64, 0))
    except ValueError:
        return None  # Never swept, or not a time: sweep.
