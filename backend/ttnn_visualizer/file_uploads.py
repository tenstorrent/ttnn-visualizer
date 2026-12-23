# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import List, Optional

from flask import current_app
from ttnn_visualizer.exceptions import (
    DataFormatError,
    InvalidRequestPayload,
    UploadHoldsUnfinishedWrite,
)
from ttnn_visualizer.hosted_uploads import (
    MAX_HOSTED_UPLOAD_FOLDERS,
    scanner_copy_prefix,
    upload_spool_directory,
)
from ttnn_visualizer.read_only_sqlite import remove_stale_side_files
from ttnn_visualizer.utils import NPE_UPLOAD_NAME_SUFFIXES

logger = logging.getLogger(__name__)

# The longest name one path segment may have, in bytes as Linux filesystems such as ext4
# count them (NAME_MAX). APFS counts characters instead, so there the rule is stricter
# than it need be for a multi-byte name.
MAX_UPLOAD_NAME_BYTES = 255
# Per part. Generous, since a hosted upload may be up to 1 GiB, but bounded: a hung
# scanner would otherwise hold a gunicorn worker for as long as it hangs.
MALWARE_SCAN_TIMEOUT_SECONDS = 300

# What an upload may bring beside a database, of the files SQLite keeps there.
#
# `-journal`, the rollback journal, refuses the whole upload: one that names a
# super-journal makes a read-write open delete that file, wherever it is. Reports are
# opened read-only (`read_only_connection`), which refuses the rollback, so this is the
# second layer; a report holding one could not be read anyway, and the refusal says what
# to do about it (`UploadHoldsUnfinishedWrite`).
#
# `-shm`, the index over a `-wal`, is dropped and the rest of the upload kept: a folder
# copied while its run was writing in WAL mode has one, the browser sends every file in
# the folder, and SQLite builds its own index when there is none.
#
# `-wal` is let through on purpose. A report copied while its run was writing in WAL
# mode has rows there and nowhere else, and a `-wal` can only supply rows, which
# whoever uploads the report chooses already. A synced or local folder is not filtered
# at all: the read-only open is what covers those.
_SQLITE_JOURNAL_SUFFIX = "-journal"
_SQLITE_WAL_INDEX_SUFFIX = "-shm"

_UPLOAD_NAME_SUFFIX = re.compile(
    "(" + "|".join(re.escape(suffix) for suffix in NPE_UPLOAD_NAME_SUFFIXES) + ")$"
)


def _is_safe_folder_name(name):
    """Whether *name* can only ever be a single directory directly under its parent.

    The report folder name is client-controlled: either the ``folderName`` form field
    or the leading segment of the first file's multipart filename. Anything that is
    not one plain path segment lets an unauthenticated upload climb out of the upload
    directory and overwrite arbitrary files, the app database included (ITSEC-561).
    Backslashes are refused although POSIX treats them as ordinary characters, so the
    rule does not depend on which platform the server runs on.
    """
    if not name or name in (".", ".."):
        return False
    return not any(char in name for char in ("/", "\\", "\0"))


def validate_files(files, required_files, pattern=None, folder_name=None):
    """Validate uploaded files against required file names and an optional pattern."""
    report_folder_name = resolve_parent_folder_name(files, folder_name)
    if not _is_safe_folder_name(report_folder_name):
        logger.warning(
            "Refusing upload with an unsafe report folder name: %r",
            report_folder_name,
        )
        return False

    found_files = set()
    leading_segments = set()

    for file in files:
        file_path = Path(file.filename)
        raw_name = str(file.filename)

        # Track the per-file leading folder segment for the cross-file
        # consistency check below. Bare basenames (no `/`) carry no segment
        # to compare and are skipped — `parents != 2` already rejects bare
        # *required* files in the inferred-folder branch.
        if "/" in raw_name:
            leading_segments.add(raw_name.split("/", 1)[0])

        if file_path.name in required_files or (
            pattern and file_path.name.startswith(pattern)
        ):
            found_files.add(file_path.name)
            if not folder_name and len(file_path.parents) != 2:
                logger.warning(
                    f"File {file.filename} is not under a single parent folder."
                )
                return False

    # When the destination folder is inferred from the files themselves
    # (Chromium / Firefox preserve `webkitRelativePath` in the multipart
    # filename), every file with a leading segment must agree on what that
    # segment is. Otherwise `resolve_parent_folder_name` infers from
    # `files[0]` and the dedup in `construct_dest_path` keys on that single
    # name, silently nesting any disagreeing files under the inferred folder
    # (e.g. `reportA/db.sqlite` + `reportB/config.json` would land as
    # `reportA/db.sqlite` + `reportA/reportB/config.json`).
    if not folder_name and len(leading_segments) > 1:
        logger.warning(
            "Uploaded files span multiple parent folders: %s",
            sorted(leading_segments),
        )
        return False

    missing_files = required_files - found_files
    if pattern and not any(name.startswith(pattern) for name in found_files):
        missing_files.add(f"{pattern}*")

    if missing_files:
        logger.warning(f"Missing required files: {', '.join(missing_files)}")
        return False

    return True


def _extract_folder_name_from_files(files):
    """Extract the report name from the first file's relative path.

    Module-private: the only call site is `resolve_parent_folder_name`, which
    is the public entry point for views to use. Folder-style upload handlers
    should always go through `resolve_parent_folder_name` so that the
    explicit-vs-inferred precedence stays consistent across endpoints.
    """
    if not files:
        return None
    unsplit_name = str(files[0].filename)
    return unsplit_name.split("/")[0]


def resolve_parent_folder_name(files, folder_name):
    """Pick the destination folder name for a folder-style upload.

    The frontend sends the report folder name in one of two ways:

    * As an explicit ``folderName`` form field (Safari, where the multipart
      filename is just the basename and the relative path is lost), or
    * Implicitly, as the leading segment of each file's relative path
      (Chromium / Firefox preserve `webkitRelativePath` in the multipart
      filename).

    Centralising this resolution keeps the two upload handlers aligned and
    avoids the easy mistake of passing the raw ``folder_name`` form field
    (which is ``None`` for non-Safari clients) straight through to
    `save_uploaded_files`, leaving files to land at the root of the target
    directory instead of under their report folder.
    """
    if folder_name:
        return folder_name
    return _extract_folder_name_from_files(files)


def extract_uploaded_name(files):
    if not files:
        return None

    # Strip directory components before stripping the extension so a crafted
    # multipart filename like `"../etc/passwd.json"` becomes `"passwd"`, not
    # `"../etc/passwd"`. The name is stored as the report's, and `get_npe_path`
    # maps only a plain file name back to its upload.
    return _UPLOAD_NAME_SUFFIX.sub("", Path(files[0].filename).name)


def save_uploaded_files(
    files,
    base_directory,
    parent_folder_name=None,
):
    """
    Save uploaded files to the target directory.

    Every destination is checked before anything is written, so a refused part leaves
    nothing behind, and a write that fails part-way removes what this upload wrote.

    :param files: List of files to be saved.
    :param base_directory: The base directory for saving the files.
    :param parent_folder_name: The name to use for the directory.
    """
    # Dropped, where a journal is refused: nothing needs the uploader's WAL index.
    wal_indexes = [
        file for file in files if _upload_name_ends_with(file, _SQLITE_WAL_INDEX_SUFFIX)
    ]
    if wal_indexes:
        logger.info(
            "Leaving %s SQLite -shm part(s) out of the upload", len(wal_indexes)
        )
        files = [file for file in files if file not in wal_indexes]
    prefix = _upload_prefix()
    dest_paths, report_root, created_folders = _destinations(
        files, base_directory, parent_folder_name, prefix
    )
    # A hosted upload's reservation counts a block and an inode for each folder it may
    # make, so their number has to be bounded.
    if (
        current_app.config["SERVER_MODE"]
        and len(created_folders) > MAX_HOSTED_UPLOAD_FOLDERS
    ):
        logger.warning(
            "Refusing a hosted upload that would make %d folders", len(created_folders)
        )
        raise InvalidRequestPayload(
            f"An upload may make at most {MAX_HOSTED_UPLOAD_FOLDERS} folders."
        )

    saved_paths = []
    try:
        scanner = malware_scanner_command()
        if scanner is not None:
            temp_paths = scan_uploaded_files(files, scanner)
            try:
                if prefix:
                    # Named again once the scan is done: retention reads a hosted
                    # upload's age from its name, and a slow scan would otherwise
                    # leave it that much nearer removal before anyone has opened it.
                    prefix = _upload_prefix()
                    dest_paths, report_root, created_folders = _destinations(
                        files, base_directory, parent_folder_name, prefix
                    )
                for temp_path, dest_path in zip(temp_paths, dest_paths):
                    logger.info(f"Saving uploaded file (clean): {dest_path}")
                    _write_into_place(
                        dest_path,
                        lambda staging, source=temp_path: shutil.move(source, staging),
                    )
                    saved_paths.append(dest_path)
            finally:
                # Those already moved are gone; the rest would otherwise stay in the
                # spool until this worker has gone, or locally in the temp dir for good.
                for temp_path in temp_paths:
                    Path(temp_path).unlink(missing_ok=True)
        else:
            for file, dest_path in zip(files, dest_paths):
                logger.info(f"Saving uploaded file: {dest_path}")
                _write_into_place(dest_path, file.save)
                saved_paths.append(dest_path)
    except BaseException:
        for saved_path in saved_paths:
            saved_path.unlink(missing_ok=True)
        _remove_folders(created_folders)
        raise

    # Once every part is in place: a local re-upload lands in the folder of the earlier
    # one, and that one's `-wal` would be read with this one's database.
    arrived = set(dest_paths)
    for saved_path in saved_paths:
        remove_stale_side_files(saved_path, arrived)

    for saved_path in saved_paths:
        # Update the modified time of the parent directory (for sorting purposes)
        os.utime(saved_path.parent, None)

    # Update the modified time of the uploaded directory
    uploaded_dir = report_root or Path(base_directory)
    if uploaded_dir.exists():
        os.utime(uploaded_dir, None)

    return saved_paths


def _destinations(files, base_directory, parent_folder_name, prefix):
    """Where an upload's parts go, its report folder, and the folders it would make.

    One prefix for the whole upload: computed per file, a part saved after the clock
    ticks over would land in a sibling folder, splitting the report. The folders are
    recorded before any is made: on failure only those are removed, so a local
    re-upload's existing folders survive even when emptied.
    """
    dest_paths = [
        construct_dest_path(file, base_directory, parent_folder_name, prefix=prefix)
        for file in files
    ]
    report_root = (
        Path(base_directory) / f"{prefix}{parent_folder_name}"
        if parent_folder_name
        else None
    )
    created_folders = {
        folder
        for dest_path in dest_paths
        for folder in (dest_path.parent, *dest_path.parent.parents)
        if not folder.exists()
    }
    return dest_paths, report_root, created_folders


def _write_into_place(dest_path, write):
    """Have *write* fill a staging file beside *dest_path*, then rename it into place.

    A write can put bytes on disk and still raise (a full disk, a cross-filesystem
    move failing part-way), and the destination would then hold a partial file that
    the caller never learnt it wrote. Staging in the same folder keeps the final rename
    atomic, and a failed part leaves any file already at *dest_path* (a local
    re-upload's earlier copy) untouched. The staging name is short and fixed-length so
    a destination name at the filesystem's limit still has room for it.
    """
    dest_path.parent.mkdir(exist_ok=True, parents=True)
    staging = dest_path.parent / f".upload-{secrets.token_hex(8)}.partial"
    try:
        write(staging)
        os.replace(staging, dest_path)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


def discard_uploaded_files(paths, report_dir=None):
    """Remove the files an upload wrote, then any folders under *report_dir* left empty.

    Only this upload's own files: the folder may predate it, as a local re-upload under
    the same name writes into the existing one. Without *report_dir* (a single-file
    upload into a shared directory) no folder is removed.
    """
    for path in paths:
        path.unlink(missing_ok=True)
    if report_dir is None:
        return
    _remove_folders(
        {
            parent
            for path in paths
            for parent in path.parents
            if parent.is_relative_to(report_dir)
        }
    )


def _remove_folders(folders):
    """Remove each of *folders* that is empty, deepest first."""
    for folder in sorted(folders, key=lambda folder: len(folder.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            pass  # Not empty: it holds files this upload didn't write.


def malware_scanner_command() -> Optional[List[str]]:
    """The configured malware scanner's arguments, or None when none is configured.

    A value of only whitespace counts as unset, as an empty one does: split, it gives
    no arguments at all, which would leave the copy's path as the program to run.

    A value that isn't a valid command line, such as one with an unbalanced quote,
    refuses the upload as a scanner that can't run does. The log names the problem
    but not the value, which can carry a credential.
    """
    configured = current_app.config.get("MALWARE_SCANNER")
    if not configured or not configured.strip():
        return None
    try:
        return shlex.split(configured)
    except ValueError as error:
        logger.error("MALWARE_SCANNER is not a valid command line: %s", error)
        raise DataFormatError("The upload could not be scanned.") from error


def scan_uploaded_files(files, scanner: List[str]):
    """Write each file to a temporary path and run the malware scanner over it.

    Returns the temporary paths in the order of *files*. Any refusal or failure removes
    every temporary file written so far, the already-scanned ones included, before it
    propagates: a scanner that cannot run refuses the upload rather than failing it.
    """
    temp_paths = []
    scan_directory = _scan_directory()
    try:
        for file in files:
            # Closed at once: ``file.save`` opens the path itself, and the descriptor
            # ``mkstemp`` returns would otherwise leak one per scanned part.
            descriptor, temp_path = tempfile.mkstemp(
                prefix=scanner_copy_prefix() if scan_directory else None,
                dir=scan_directory,
            )
            os.close(descriptor)
            temp_paths.append(temp_path)
            file.save(temp_path)

            returncode = _run_scanner([*scanner, temp_path], file.filename)
            if returncode != 0:
                logger.warning(f"Malware scanner flagged file: {file.filename}")
                raise DataFormatError()
    except BaseException:
        for temp_path in temp_paths:
            Path(temp_path).unlink(missing_ok=True)
        raise

    return temp_paths


def _scan_directory():
    """Where a part waits for the scanner: under SERVER_MODE, in the upload's spool on
    the upload volume, whose room the upload reserved; locally, the system's temporary
    directory."""
    if not current_app.config["SERVER_MODE"]:
        return None
    directory = upload_spool_directory(current_app.config)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _run_scanner(cmd_list, file_name):
    """Run the scanner over one file and return its exit status.

    In a session of its own, so a timeout can kill the scanner and everything it
    started: killing only the direct child leaves a wrapper's own children running, and
    any of them still holding an output pipe would keep the request waiting on it.
    Nothing reads the output, so none is captured.
    """
    try:
        process = subprocess.Popen(
            cmd_list,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        logger.error("Malware scanner could not scan %s: %s", file_name, error)
        raise DataFormatError("The upload could not be scanned.") from error

    try:
        return process.wait(timeout=MALWARE_SCAN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as error:
        logger.error("Malware scanner timed out scanning %s", file_name)
        _kill_process_group(process)
        raise DataFormatError("The upload could not be scanned.") from error
    except BaseException:
        _kill_process_group(process)
        raise


def _kill_process_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # Already gone, with every process it started.
    process.wait()


def _upload_prefix():
    """The hosted upload folder prefix; empty locally.

    The second orders uploads; the random part keeps two same-name uploads in the same
    second, from different sessions, out of one shared folder. `hosted_upload_time`
    reads it back, so the two change together.
    """
    if not current_app.config["SERVER_MODE"]:
        return ""
    return f"{int(time.time())}_{secrets.token_hex(4)}_"


# A name `_upload_prefix` began: the second it was saved, eight hex digits, then the
# name the client chose. Only the prefix is the server's, so nothing after it is read.
# Ten digits, as every second from 2001 to 2286 has, so a folder an operator named
# `2024_deadbeef_run` is not taken for an upload from 1970.
_HOSTED_UPLOAD_NAME = re.compile(r"(?P<saved>[0-9]{10})_[0-9a-f]{8}_.+", re.DOTALL)


def hosted_upload_time(name):
    """The second the hosted upload *name* was saved, or None for any other name.

    How hosted retention tells an upload from everything else in an upload folder, a
    demo report among them, and how old it is. A folder's times on disk are not used:
    they move when anything is written in it.
    """
    found = _HOSTED_UPLOAD_NAME.fullmatch(name)
    return int(found["saved"]) if found else None


def _refuse_an_over_long_name(relative_path):
    """Refuse a destination with a segment the filesystem cannot name.

    Checked before anything touches the disk, where an over-long segment raises
    ``ENAMETOOLONG`` as a 500. Bytes, not characters, as the filesystem counts them.
    """
    for segment in relative_path.parts:
        if len(os.fsencode(segment)) > MAX_UPLOAD_NAME_BYTES:
            logger.warning("Refusing upload with an over-long name: %r", segment)
            raise InvalidRequestPayload(
                "A file or folder name in the upload is too long."
            )


def _upload_name_ends_with(file, suffix):
    """Lower-cased: a case-insensitive filesystem finds `db.sqlite-JOURNAL` too."""
    return Path(str(file.filename)).name.lower().endswith(suffix)


def _refuse_a_sqlite_side_file(file):
    """Refuse a part SQLite would take for a database's rollback journal or WAL index.

    `save_uploaded_files` drops a WAL index before it gets here; this is what keeps one
    from being written by any other caller.
    """
    if _upload_name_ends_with(file, _SQLITE_JOURNAL_SUFFIX):
        logger.warning("Refusing upload of a SQLite journal: %r", str(file.filename))
        raise UploadHoldsUnfinishedWrite()
    if _upload_name_ends_with(file, _SQLITE_WAL_INDEX_SUFFIX):
        raise DataFormatError(f"Unsafe upload filename {file.filename!r}")


def construct_dest_path(file, target_directory, folder_name, prefix=None):
    if prefix is None:
        prefix = _upload_prefix()

    _refuse_a_sqlite_side_file(file)

    if folder_name:
        if not _is_safe_folder_name(folder_name):
            raise DataFormatError(f"Unsafe report folder name {folder_name!r}")
        # Folder uploads legitimately carry sub-paths in `file.filename`
        # (e.g. `subdir/file.csv`) and `validate_files` / `os.utime` accounting
        # depend on that, so we can't just collapse to the basename the way
        # the single-file branch does. Instead, build the candidate path and
        # then assert a resolved-path containment check below.
        prefixed_folder_name = f"{prefix}{folder_name}"
        # Chromium-based browsers send each file's relative path as the
        # multipart filename (e.g. `report/db.sqlite`), while Safari sends just
        # the basename and the destination folder name as a separate form
        # field. Strip a duplicate leading segment so we land at
        # `target/report/db.sqlite` rather than `target/report/report/db.sqlite`.
        relative_filename = str(file.filename)
        head, sep, tail = relative_filename.partition("/")
        if sep and head == folder_name:
            relative_filename = tail
        # Only plain segments: a `..` that leaves the report folder and comes back
        # passes the resolved-path check below, yet `mkdir` and the cleanup of a
        # failed upload follow the detour, creating or removing folders anywhere
        # the server user can. Browsers never send `.`, `..` or empty segments.
        if any(
            segment in ("", ".", "..") or "\0" in segment
            for segment in relative_filename.split("/")
        ):
            logger.warning("Refusing upload filename %r", str(file.filename))
            raise DataFormatError(f"Unsafe upload filename {file.filename!r}")
        _refuse_an_over_long_name(Path(prefixed_folder_name) / relative_filename)
        report_root = Path(target_directory) / prefixed_folder_name
        dest_path = report_root / relative_filename

        # Defense against `../` (or absolute-path) traversal in the
        # client-supplied filename. The single-file branch hardens this by
        # collapsing to `Path(...).name`, which we can't do here because legit
        # folder uploads need their sub-paths preserved. Instead, resolve both
        # paths and require the destination to stay within the per-report
        # directory. `resolve(strict=False)` normalises `..` segments and (on
        # macOS) walks shared symlinks like `/tmp` -> `/private/tmp`, so the
        # comparison is symlink-stable.
        #
        # `report_root` is itself built from client input, so containment within
        # it proves nothing on its own: the root must also sit directly under the
        # server-chosen `target_directory`.
        resolved_dest = dest_path.resolve(strict=False)
        resolved_root = report_root.resolve(strict=False)
        if resolved_root.parent != Path(target_directory).resolve(strict=False):
            logger.warning(
                "Report folder %r escapes upload directory %s",
                folder_name,
                target_directory,
            )
            raise DataFormatError(
                f"Report folder {folder_name!r} escapes upload directory"
            )
        if not (
            resolved_dest == resolved_root
            or resolved_dest.is_relative_to(resolved_root)
        ):
            logger.warning(
                "Upload filename %r escapes report directory %s",
                str(file.filename),
                resolved_root,
            )
            raise DataFormatError(
                f"Upload filename {file.filename!r} escapes report directory"
            )
    else:
        # Single-file branch (NPE, MLIR): collapse the client-supplied
        # filename to its basename so `"../etc/passwd.json"` / `"/etc/x.json"`
        # can't escape `target_directory`. `Path(...).name` returns just the
        # last path component, mirroring what `werkzeug.utils.secure_filename`
        # does *without* mangling Unicode / spaces in legitimate filenames.
        prefixed_filename = f"{prefix}{Path(file.filename).name}"
        _refuse_an_over_long_name(Path(prefixed_filename))
        dest_path = Path(target_directory) / prefixed_filename

    return dest_path
