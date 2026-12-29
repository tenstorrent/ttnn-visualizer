# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Which entries of a report folder may be read as that report's files.

A report folder is untrusted input: it can arrive as an archive or a clone, and either
can carry a link. A reader that follows `profile_log_device.csv` to wherever it points
answers with another file's contents, and one that opens a FIFO or a link to a device
never returns. So a folder is checked whole, here, before anything in it is opened:
every reader of it then shares one rule, and a file a later reader adds is covered
without that reader knowing. Whole, not by name, because SQLite also opens the side
files beside a database, which no reader names.

A link may stand for another entry of the same folder and nothing else. One into a
folder below would pass a check of this folder and still take a reader out of it:
SQLite opens the side files beside the database a link resolves to, and those would
sit where nothing here looks.
"""

import os
import stat
from pathlib import Path
from typing import Iterable, List, NamedTuple, Optional

# How many entries a refusal names, and how much of each name: the names are the
# folder's own text, so they cannot be let fill the refusal.
MAX_NAMED_ENTRIES = 5
MAX_ENTRY_NAME_CHARS = 64
# A listing stops once it has found this many: one is enough to refuse a folder, and a
# folder made of nothing else would otherwise be resolved and held entry by entry.
MAX_FOUND_ENTRIES = 64

LINK_OUT = "a link to somewhere outside the folder"
LINK_BELOW = "a link into a folder below this one"
LINK_NAMED = "a link, where only the file itself is read"
LINK_UNRESOLVED = "a link that cannot be resolved"
NOT_REGULAR = "not a regular file"


class UncontainedEntry(NamedTuple):
    name: str
    reason: str


class ReportFolderRefused(ValueError):
    """A report folder holds an entry no reader may open."""


def _is_openable(mode: int) -> bool:
    """A regular file, or a directory, which no reader opens as a file."""
    return stat.S_ISREG(mode) or stat.S_ISDIR(mode)


def _link_problem(directory: Path, link: str) -> Optional[str]:
    try:
        target = Path(link).resolve(strict=True)
    except FileNotFoundError:
        # A link to nothing is no file, and reads as an absent one.
        return None
    except (OSError, RuntimeError):
        return LINK_UNRESOLVED
    if directory != target and directory not in target.parents:
        return LINK_OUT
    if directory not in (target, target.parent):
        return LINK_BELOW
    try:
        return None if _is_openable(target.stat().st_mode) else NOT_REGULAR
    except OSError:
        return LINK_UNRESOLVED


def _listed_problem(directory: Path, entry: "os.DirEntry[str]") -> Optional[str]:
    """As `_entry_problem`, of an entry a listing gave, whose kind the listing
    already holds: a regular file or a folder costs no further call."""
    if entry.is_symlink():
        return _link_problem(directory, entry.path)
    try:
        if entry.is_file(follow_symlinks=False) or entry.is_dir(follow_symlinks=False):
            return None
    except OSError:
        pass
    return _entry_problem(directory, entry.path, False)


def _entry_problem(directory: Path, path: str, is_link: bool) -> Optional[str]:
    if is_link:
        return _link_problem(directory, path)
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        # Absent, or gone since it was listed.
        return None
    return None if _is_openable(mode) else NOT_REGULAR


def uncontained_entries(directory: Path) -> List[UncontainedEntry]:
    """The entries directly in `directory`, itself resolved, that a reader must not
    open: a link that leaves the folder, and anything but a regular file or a directory.

    Not recursive: a report's files sit directly in its folder, and a link is let
    stand only for another entry directly in it, which is listed and checked itself.
    OSError if the folder cannot be listed. At most `MAX_FOUND_ENTRIES`, where the
    listing stops.
    """
    found: List[UncontainedEntry] = []
    with os.scandir(directory) as entries:
        for entry in entries:
            problem = _listed_problem(directory, entry)
            if problem is not None:
                found.append(UncontainedEntry(entry.name, problem))
                if len(found) >= MAX_FOUND_ENTRIES:
                    break
    return sorted(found)


def uncontained_named(
    directory: Path, names: Iterable[str], folders_said_elsewhere: Iterable[str] = ()
) -> List[UncontainedEntry]:
    """As `uncontained_entries`, of the entries of `directory` called `names` alone:
    for a file named on its own, whose folder is not a report's and may hold anything,
    and the files a reader opens beside it.

    Stricter on a link than a whole folder's check: every link is refused, since
    the entry it stands for, and the side files SQLite opens beside that, are not
    among `names` and so go unchecked; and one to nothing yet can be given a target
    after the check. A folder is refused too, since each name is a file a reader
    opens, except under one of `folders_said_elsewhere`, whose reader refuses a
    folder in words of its own."""
    told = set(folders_said_elsewhere)
    found: List[UncontainedEntry] = []
    for name in names:
        path = os.path.join(directory, name)
        is_link = os.path.islink(path)
        problem = _entry_problem(directory, path, is_link)
        if is_link and problem is None:
            problem = LINK_NAMED
        elif problem is None and name not in told and _is_a_folder(path):
            problem = NOT_REGULAR
        if problem is not None:
            found.append(UncontainedEntry(name, problem))
    return sorted(found)


def _is_a_folder(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _shown(name: str) -> str:
    if len(name) > MAX_ENTRY_NAME_CHARS:
        return f"{name[:MAX_ENTRY_NAME_CHARS]!r}... ({len(name)} characters)"
    return repr(name)


def refusal(label: str, entries: List[UncontainedEntry]) -> str:
    """Why the folder an argument `label` named is refused, naming at most
    `MAX_NAMED_ENTRIES` of `entries`, which must not be empty."""
    named = "; ".join(
        f"{_shown(entry.name)} is {entry.reason}"
        for entry in entries[:MAX_NAMED_ENTRIES]
    )
    more = len(entries) - MAX_NAMED_ENTRIES
    if more > 0:
        # A listing that stopped at its bound found no fewer than it holds.
        at_least = "at least " if len(entries) >= MAX_FOUND_ENTRIES else ""
        named += f"; and {at_least}{more} more"
    # No advice to copy what a link points to: that would bring into the folder the
    # very file the check keeps a reader from.
    return (
        f"{label} holds what is not a report's own file: {named}. Only regular files "
        "kept inside a report folder are read, and a report made to reach other "
        "files looks like this, so do not copy into the folder what a link points "
        "to. Tell the reader what was found; once they have removed it or replaced "
        "the report, call load_report again"
    )


__all__ = [
    "LINK_BELOW",
    "LINK_NAMED",
    "LINK_OUT",
    "LINK_UNRESOLVED",
    "MAX_FOUND_ENTRIES",
    "MAX_NAMED_ENTRIES",
    "NOT_REGULAR",
    "ReportFolderRefused",
    "UncontainedEntry",
    "refusal",
    "uncontained_entries",
    "uncontained_named",
]
