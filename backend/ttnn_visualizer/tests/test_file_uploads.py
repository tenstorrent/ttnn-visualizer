# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Regression tests for path-traversal hardening in file upload handling.

PR #1467 Copilot review (round 2) flagged that upload paths used
`file.filename` verbatim when constructing the destination path, allowing a
crafted multipart filename like `"../etc/passwd.json"` or `"/etc/passwd.json"`
to escape `target_directory`. These tests pin the hardening (`Path(...).name`
in `construct_dest_path` and `extract_uploaded_name`) so a future refactor can't
silently undo it.
"""

import logging
import os
import subprocess
import tempfile
import time
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from ttnn_visualizer import file_uploads
from ttnn_visualizer.enums import ConnectionTestStates
from ttnn_visualizer.exceptions import DataFormatError, UploadHoldsUnfinishedWrite
from ttnn_visualizer.file_uploads import (
    construct_dest_path,
    extract_uploaded_name,
    resolve_parent_folder_name,
    validate_files,
)
from ttnn_visualizer.models import InstanceTable


def _faux_file(filename):
    """Minimal stand-in for `werkzeug.datastructures.FileStorage`.

    Only the `.filename` attribute is read by `construct_dest_path`; using a
    `SimpleNamespace` avoids dragging the werkzeug import into a pure
    function test that doesn't need an HTTP request at all.
    """
    return SimpleNamespace(filename=filename)


# ---- construct_dest_path: single-file branch (NPE / MLIR shape) ----------


def test_construct_dest_path_strips_relative_traversal_segments(app, tmp_path):
    """`"../etc/passwd.json"` must land at `<target>/passwd.json`, not escape."""
    with app.app_context():
        dest = construct_dest_path(
            _faux_file("../etc/passwd.json"), tmp_path, folder_name=None
        )
        # Resolved destination must be a *child* of `tmp_path`.
        assert tmp_path.resolve() in dest.resolve().parents
        # And the basename must be the post-`.name` value (prefixed in
        # SERVER_MODE; bare in local mode). Either way it ends in `passwd.json`.
        assert dest.name.endswith("passwd.json")


def test_construct_dest_path_strips_absolute_filename(app, tmp_path):
    """`"/etc/passwd.json"` must NOT replace `target_directory` wholesale."""
    with app.app_context():
        dest = construct_dest_path(
            _faux_file("/etc/passwd.json"), tmp_path, folder_name=None
        )
        assert tmp_path.resolve() in dest.resolve().parents
        # Pre-fix, `Path(target) / "/etc/passwd.json"` collapsed to
        # `Path("/etc/passwd.json")` and we'd never reach this assertion
        # because the parent chain wouldn't include `tmp_path`.
        assert "/etc" not in str(dest.resolve())


def test_construct_dest_path_preserves_legitimate_filename(app, tmp_path):
    """Plain filenames must round-trip unchanged (modulo SERVER_MODE prefix)."""
    with app.app_context():
        dest = construct_dest_path(_faux_file("model.json"), tmp_path, folder_name=None)
        assert dest.name.endswith("model.json")
        assert tmp_path.resolve() in dest.resolve().parents


def test_construct_dest_path_preserves_unicode_filename(app, tmp_path):
    """Critically, `.name` must NOT mangle Unicode (unlike `secure_filename`)."""
    with app.app_context():
        dest = construct_dest_path(
            _faux_file("我的模型.json"), tmp_path, folder_name=None
        )
        # The exact byte sequence "我的模型.json" must survive intact.
        assert dest.name.endswith("我的模型.json")


# ---- construct_dest_path: folder-upload branch is intentionally unchanged --


def test_construct_dest_path_folder_branch_unchanged_for_subpaths(app, tmp_path):
    """Folder uploads legitimately carry sub-paths; hardening must not break them.

    `validate_files` / `os.utime` accounting rely on filenames like
    `subdir/file.csv` reaching `dest_path`. The folder branch's traversal
    hardening is a *resolved-path containment* check (see the dedicated
    `_rejects_*` tests below), which permits legitimate sub-paths and only
    rejects candidates whose resolved path escapes the per-report folder.
    """
    with app.app_context():
        dest = construct_dest_path(
            _faux_file("subdir/file.csv"), tmp_path, folder_name="my-report"
        )
        # The sub-path is preserved (this is the legitimate behaviour).
        assert dest.parts[-2:] == ("subdir", "file.csv")


def test_construct_dest_path_folder_branch_dedupes_leading_segment(app, tmp_path):
    """Chromium sends `<report>/db.sqlite`; we must not double-prefix the folder.

    Chromium-based browsers send each file's `webkitRelativePath` as the
    multipart filename, so the report folder name is already the first segment
    of `file.filename`. Without dedup, a `folder_name="my-report"` upload of
    `my-report/db.sqlite` would land at `my-report/my-report/db.sqlite`,
    creating a stray directory beside the real report.
    """
    with app.app_context():
        dest = construct_dest_path(
            _faux_file("my-report/db.sqlite"),
            tmp_path,
            folder_name="my-report",
        )
        # The basename is the final part. The folder segment may carry a
        # `<timestamp>_` prefix in SERVER_MODE so we match the suffix only.
        assert dest.name == "db.sqlite"
        assert dest.parent.name.endswith("my-report")
        assert dest.parent.parent == tmp_path
        # And critically: no double-prefix anywhere in the resolved path.
        assert "my-report/my-report" not in str(dest)


def test_construct_dest_path_folder_branch_safari_basename_only(app, tmp_path):
    """Safari sends just the basename plus a separate `folderName` form field.

    The dedup logic added for Chromium must not regress the Safari case where
    `file.filename` is already a bare basename.
    """
    with app.app_context():
        dest = construct_dest_path(
            _faux_file("db.sqlite"),
            tmp_path,
            folder_name="my-report",
        )
        assert dest.name == "db.sqlite"
        assert dest.parent.name.endswith("my-report")
        assert dest.parent.parent == tmp_path


def test_construct_dest_path_folder_branch_rejects_escape_via_dotdot(app, tmp_path):
    """Resolved-path containment: `../` after the leading folder must be rejected.

    Folder uploads legitimately carry sub-paths in `file.filename`, so we
    can't collapse to the basename the way the single-file branch does.
    `construct_dest_path` instead resolves the candidate path and requires
    it to stay inside the per-report directory; a `..` segment that lands
    beside the report folder (the pre-fix "documented gap") is now an error.
    """
    with app.app_context():
        with pytest.raises(DataFormatError):
            construct_dest_path(
                _faux_file("my-report/../escape"),
                tmp_path,
                folder_name="my-report",
            )


def test_construct_dest_path_folder_branch_rejects_deep_dotdot_escape(app, tmp_path):
    """Multi-segment `../../..` escapes (beyond `target_directory`) are rejected too."""
    with app.app_context():
        with pytest.raises(DataFormatError):
            construct_dest_path(
                _faux_file("my-report/../../../etc/passwd"),
                tmp_path,
                folder_name="my-report",
            )


def test_construct_dest_path_folder_branch_rejects_absolute_filename(app, tmp_path):
    """An absolute `file.filename` in the folder branch must not replace the root."""
    with app.app_context():
        with pytest.raises(DataFormatError):
            construct_dest_path(
                _faux_file("/etc/passwd"),
                tmp_path,
                folder_name="my-report",
            )


@pytest.mark.parametrize(
    "filename",
    [
        "my-report/subdir/../file.csv",
        "my-report/./file.csv",
        "my-report/subdir//file.csv",
        "my-report/subdir/",
    ],
)
def test_construct_dest_path_folder_branch_refuses_dot_and_empty_segments(
    app, tmp_path, filename
):
    """Only plain segments: `mkdir` and a failed upload's cleanup follow a detour."""
    with app.app_context():
        with pytest.raises(DataFormatError):
            construct_dest_path(_faux_file(filename), tmp_path, folder_name="my-report")


# ---- extract_uploaded_name: feeds the DB; rebuilt into a read path later ---


def test_extract_uploaded_name_strips_traversal_from_db_name():
    """`get_npe_path` maps the stored name back to a file, so it must not hold `..`."""
    name = extract_uploaded_name([_faux_file("../etc/passwd.json")])
    assert name == "passwd"
    assert ".." not in name
    assert "/" not in name


def test_extract_uploaded_name_strips_absolute_path_from_db_name():
    name = extract_uploaded_name([_faux_file("/etc/passwd.json")])
    assert name == "passwd"
    assert "/" not in name


def test_extract_uploaded_name_preserves_legitimate_basename():
    """Plain filenames must produce the same DB name they always did."""
    assert extract_uploaded_name([_faux_file("my-model.json")]) == "my-model"
    assert extract_uploaded_name([_faux_file("my-trace.npeviz.zst")]) == "my-trace"


def test_extract_uploaded_name_handles_empty_input():
    assert extract_uploaded_name([]) is None


# ---- resolve_parent_folder_name: keeps both upload handlers aligned --------


def test_resolve_parent_folder_name_prefers_explicit_safari_form_field():
    """An explicit `folderName` form field always wins over filename inference.

    Safari sends the destination folder name as a separate form field because
    its multipart filename is just the basename. The helper must take the
    explicit value verbatim rather than fall back to the (basename-only)
    filename, which would otherwise produce nonsense like `db.sqlite`.
    """
    result = resolve_parent_folder_name(
        [_faux_file("db.sqlite")], folder_name="my-report"
    )
    assert result == "my-report"


def test_resolve_parent_folder_name_falls_back_to_filename_for_chromium():
    """Chromium sends `folderName=None`; infer from the relative filename."""
    result = resolve_parent_folder_name(
        [_faux_file("my-report/db.sqlite")], folder_name=None
    )
    assert result == "my-report"


def test_resolve_parent_folder_name_treats_empty_form_field_as_missing():
    """An empty `folderName` (vs missing) must still trigger the fallback.

    `request.form.get("folderName")` returns ``None`` when the field is
    missing, but a client that sends an empty string would otherwise short-
    circuit the inference and silently land files at the target root.
    """
    result = resolve_parent_folder_name(
        [_faux_file("my-report/db.sqlite")], folder_name=""
    )
    assert result == "my-report"


def test_resolve_parent_folder_name_handles_empty_files():
    """No files and no explicit folder → nothing to resolve."""
    assert resolve_parent_folder_name([], folder_name=None) is None


# ---- validate_files: cross-file leading-segment consistency ---------------


def test_validate_files_rejects_inferred_uploads_spanning_multiple_folders():
    """Mixed-folder Chromium upload must fail validation, not nest silently.

    When the destination folder is inferred from the files themselves,
    `resolve_parent_folder_name` reads `files[0]` only and the dedup in
    `construct_dest_path` keys on that single name. Without this guard, an
    upload like `reportA/db.sqlite` + `reportB/config.json` would silently
    land as `reportA/db.sqlite` + `reportA/reportB/config.json`. Reject it
    instead so the client can re-pick a single folder.
    """
    files = [
        _faux_file("reportA/db.sqlite"),
        _faux_file("reportB/config.json"),
    ]
    assert validate_files(files, {"db.sqlite"}, folder_name=None) is False


def test_validate_files_accepts_inferred_upload_with_consistent_folder():
    """Single-folder Chromium upload (the normal case) must still validate."""
    files = [
        _faux_file("my-report/db.sqlite"),
        _faux_file("my-report/config.json"),
        _faux_file("my-report/cluster_descriptor.yaml"),
    ]
    assert validate_files(files, {"db.sqlite"}, folder_name=None) is True


def test_validate_files_skips_consistency_check_when_folder_name_is_explicit():
    """Safari sends bare basenames + an explicit `folderName`; nothing to compare.

    The new cross-file check only fires when the destination folder is being
    inferred from the relative paths. With an explicit `folderName` the
    inference path is bypassed, so this guard must not interfere even with
    files carrying disagreeing sub-paths (those are sub-directories *inside*
    the report, not separate reports).
    """
    files = [
        _faux_file("db.sqlite"),
        _faux_file("subdir-a/file.csv"),
        _faux_file("subdir-b/other.csv"),
    ]
    assert validate_files(files, {"db.sqlite"}, folder_name="my-report") is True


# ---- End-to-end regression: profiler/performance uploads keep folder layout ---


def test_profiler_upload_rejects_a_body_over_the_configured_limit(
    app, client, make_report
):
    """A configured app-wide Flask cap rejects multipart uploads before writing."""
    assert app.config["SERVER_MODE"] is True
    app.config["MAX_CONTENT_LENGTH"] = 2

    response = client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": make_report()},
        data={"files": [(BytesIO(b"sqlite-bytes"), "limited-report/db.sqlite")]},
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert (
        response.get_json()["error"]
        == "Request exceeds the maximum request size of 2 bytes."
    )


def test_a_413_from_the_form_part_limit_does_not_quote_the_byte_limit(
    app, client, make_report
):
    """Werkzeug raises the same 413 for ``MAX_FORM_PARTS`` as for the byte cap.

    A body far under the cap must not be told it exceeded it.
    """
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024 * 1024
    part_count = app.config["MAX_FORM_PARTS"] + 1

    response = client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": make_report()},
        data={
            "files": [
                (BytesIO(b"x"), f"many-parts/{index}.txt")
                for index in range(part_count)
            ]
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert "maximum request size" not in response.get_json()["error"]


def test_profiler_upload_chromium_style_lands_under_report_folder(
    app, client, make_report
):
    """Chromium sends `<report>/db.sqlite`; uploads must land under that folder.

    Regression for the bug where `create_profiler_files` passed the raw
    `folderName` form field (None for non-Safari browsers) to
    `save_uploaded_files` instead of the resolved report name, causing every
    file to be written directly into `profiler-reports/` and clobbering / mixing
    with sibling reports.
    """
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = False

    profiler_root = (
        Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config["PROFILER_DIRECTORY_NAME"]
    ).resolve()

    response = client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": instance_id},
        data={
            "files": [
                (BytesIO(b"sqlite-bytes"), "unique_name2/db.sqlite"),
                (BytesIO(b"{}"), "unique_name2/config.json"),
            ],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    body = response.get_json()
    assert body["path"] == "unique_name2"

    report_dir = profiler_root / "unique_name2"
    assert (report_dir / "db.sqlite").is_file()
    assert (report_dir / "config.json").is_file()
    # Critical: nothing was written at the root of `profiler-reports/`.
    assert not (profiler_root / "db.sqlite").exists()
    assert not (profiler_root / "config.json").exists()
    # Critical: no double-prefix directory like `unique_name2/unique_name2/`.
    assert not (report_dir / "unique_name2").exists()


def test_profiler_upload_safari_style_lands_under_report_folder(
    app, client, make_report
):
    """Safari sends bare basenames plus a separate `folderName` form field.

    Both Safari and Chromium uploads must land at the same destination layout.
    """
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = False

    profiler_root = (
        Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config["PROFILER_DIRECTORY_NAME"]
    ).resolve()

    response = client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": instance_id},
        data={
            "files": [
                (BytesIO(b"sqlite-bytes"), "db.sqlite"),
                (BytesIO(b"{}"), "config.json"),
            ],
            "folderName": "safari_report",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    body = response.get_json()
    assert body["path"] == "safari_report"

    report_dir = profiler_root / "safari_report"
    assert (report_dir / "db.sqlite").is_file()
    assert (report_dir / "config.json").is_file()
    assert not (profiler_root / "db.sqlite").exists()


def test_profiler_upload_rejects_files_from_multiple_folders(app, client, make_report):
    """Mixed-folder Chromium uploads must be rejected, not silently nested.

    Pre-fix, an upload combining files from two different report folders
    inferred the destination from `files[0]` and the disagreeing file ended
    up nested as `<inferred>/<other-folder>/<file>`. The handler now returns
    the standard `FAILED` status and writes nothing.
    """
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = False

    profiler_root = (
        Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config["PROFILER_DIRECTORY_NAME"]
    ).resolve()

    response = client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": instance_id},
        data={
            "files": [
                (BytesIO(b"sqlite-bytes"), "reportA/db.sqlite"),
                (BytesIO(b"{}"), "reportB/config.json"),
            ],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    body = response.get_json()
    # The handler returns a `StatusMessage` with the int-valued
    # `ConnectionTestStates` enum; FAILED is `2` after JSON serialisation.
    assert body["status"] == ConnectionTestStates.FAILED.value

    # Nothing should have been written under either folder.
    assert not (profiler_root / "reportA").exists()
    assert not (profiler_root / "reportB").exists()
    # And especially: no surprise nesting like `reportA/reportB/config.json`.
    if profiler_root.exists():
        for path in profiler_root.rglob("*"):
            if path.is_file():
                raise AssertionError(
                    f"Mixed-folder upload should have been rejected, found: {path}"
                )


def test_performance_upload_chromium_style_lands_under_report_folder(
    app, client, make_report
):
    """Same Chromium regression for `/api/local/upload/performance`."""
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = False

    perf_root = (
        Path(app.config["LOCAL_DATA_DIRECTORY"])
        / app.config["PERFORMANCE_DIRECTORY_NAME"]
    ).resolve()

    response = client.post(
        "/api/local/upload/performance",
        query_string={"instanceId": instance_id},
        data={
            "files": [
                (BytesIO(b"csv,bytes\n"), "perf_run/profile_log_device.csv"),
                (BytesIO(b"tracy"), "perf_run/tracy_profile_log_host.tracy"),
                (BytesIO(b"op,perf\n"), "perf_run/ops_perf_results_2026.csv"),
            ],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)

    report_dir = perf_root / "perf_run"
    assert (report_dir / "profile_log_device.csv").is_file()
    assert (report_dir / "tracy_profile_log_host.tracy").is_file()
    assert any(p.name.startswith("ops_perf_results") for p in report_dir.iterdir())
    assert not (perf_root / "profile_log_device.csv").exists()
    assert not (report_dir / "perf_run").exists()


def test_performance_upload_without_tracy_succeeds(app, client, make_report):
    """Tracy is optional — device log + ops_perf is enough for upload."""
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = False

    perf_root = (
        Path(app.config["LOCAL_DATA_DIRECTORY"])
        / app.config["PERFORMANCE_DIRECTORY_NAME"]
    ).resolve()

    response = client.post(
        "/api/local/upload/performance",
        query_string={"instanceId": instance_id},
        data={
            "files": [
                (BytesIO(b"csv,bytes\n"), "perf_run/profile_log_device.csv"),
                (BytesIO(b"op,perf\n"), "perf_run/ops_perf_results_2026.csv"),
            ],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)

    report_dir = perf_root / "perf_run"
    assert (report_dir / "profile_log_device.csv").is_file()
    assert any(p.name.startswith("ops_perf_results") for p in report_dir.iterdir())
    assert not (report_dir / "tracy_profile_log_host.tracy").exists()


def test_performance_upload_binds_report_root_when_subdirectory_arrives_first(
    app, client, make_report
):
    """`performance_path` is the destination folder, not the leading part's parent (#1859).

    A performance report legitimately carries an `npe_viz/` subdirectory, and
    browser `FileList` ordering is unspecified, so one of its files can lead the
    multipart body. Deriving the report root from `paths[0].parent` would bind
    the instance to `npe_viz/`, after which every performance endpoint 404s or
    500s.
    """
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = False

    perf_root = (
        Path(app.config["LOCAL_DATA_DIRECTORY"])
        / app.config["PERFORMANCE_DIRECTORY_NAME"]
    ).resolve()

    response = client.post(
        "/api/local/upload/performance",
        query_string={"instanceId": instance_id},
        data={
            "files": [
                (BytesIO(b"[]"), "perf_run/npe_viz/manifest.json"),
                (BytesIO(b"csv,bytes\n"), "perf_run/profile_log_device.csv"),
                (BytesIO(b"op,perf\n"), "perf_run/ops_perf_results_2026.csv"),
            ],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)

    report_dir = perf_root / "perf_run"
    assert (report_dir / "npe_viz" / "manifest.json").is_file()
    assert (report_dir / "profile_log_device.csv").is_file()

    with app.app_context():
        instance = InstanceTable.query.filter_by(instance_id=instance_id).first()
        assert Path(instance.performance_path).resolve() == report_dir


def test_performance_upload_report_root_is_not_caller_chosen(app, client, make_report):
    """A nested device log must not move the report root (#1866 review).

    `validate_files` skips its depth check whenever `folderName` is supplied, so
    a part named `<anything>/profile_log_device.csv` lands the log one level
    below the destination folder. Deriving the root by scanning the payload for
    the device log would make its final segment fully caller-chosen — and that
    segment is what `get_performance_data_list` uses to scope hosted sessions,
    so it would become an existence oracle over other sessions' reports.
    """
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = False

    perf_root = (
        Path(app.config["LOCAL_DATA_DIRECTORY"])
        / app.config["PERFORMANCE_DIRECTORY_NAME"]
    ).resolve()

    response = client.post(
        "/api/local/upload/performance",
        query_string={"instanceId": instance_id},
        data={
            "folderName": "mine",
            "files": [
                (
                    BytesIO(b"csv,bytes\n"),
                    "1770000000_victimreport/profile_log_device.csv",
                ),
                (BytesIO(b"op,perf\n"), "1770000000_victimreport/ops_perf_results.csv"),
            ],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)

    with app.app_context():
        instance = InstanceTable.query.filter_by(instance_id=instance_id).first()
        stored = Path(instance.performance_path).resolve()

    assert stored == perf_root / "mine"
    assert stored.name != "1770000000_victimreport"


def test_profiler_upload_rejects_traversal_within_folder(app, client, make_report):
    """Folder upload with a `../`-bearing filename must 422 and stay contained.

    End-to-end counterpart to the `construct_dest_path` unit tests: confirms
    the handler propagates `DataFormatError` from the upload pipeline as the
    expected 422 status, that no file from the batch escapes the profiler
    directory, and that the traversal-bearing `escape.json` is never written.
    Every destination is checked before anything is written, so the legitimate
    first part must not land either.
    """
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = False

    profiler_root = (
        Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config["PROFILER_DIRECTORY_NAME"]
    ).resolve()

    response = client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": instance_id},
        data={
            "files": [
                (BytesIO(b"sqlite-bytes"), "evil_report/db.sqlite"),
                (BytesIO(b"{}"), "evil_report/../escape.json"),
            ],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY, response.get_data(
        as_text=True
    )

    assert not (profiler_root / "evil_report").exists()

    # Nothing must have *escaped* the profiler directory either — the whole
    # point of the containment check.
    local_root = Path(app.config["LOCAL_DATA_DIRECTORY"]).resolve()
    for path in local_root.rglob("*"):
        if not path.is_file():
            continue
        resolved = path.resolve()
        assert (
            profiler_root in resolved.parents or resolved == profiler_root
        ), f"File escaped profiler directory: {resolved}"
        # And specifically: no `escape.json` landed *anywhere*.
        assert (
            path.name != "escape.json"
        ), f"`../escape.json` should have been rejected, found {resolved}"


# ---- Report folder name: client-controlled, must stay one path segment -----
#
# ITSEC-561: an unauthenticated `folderName` of `../..` put the report root
# outside the upload directory, and the filename containment check, being
# relative to that root, let the upload overwrite the app database.


@pytest.mark.parametrize(
    "folder_name",
    ["..", ".", "../..", "../app", "x/../../app", "nested/report", "..\\app"],
)
def test_validate_files_rejects_an_unsafe_explicit_folder_name(folder_name):
    files = [_faux_file("db.sqlite"), _faux_file("config.json")]
    assert validate_files(files, {"db.sqlite"}, folder_name=folder_name) is False


def test_validate_files_rejects_an_unsafe_inferred_folder_name():
    """A bare `..` first file must not become the inferred report folder.

    The leading-segment consistency check skips bare names, so without this the
    folder inferred from `files[0]` would be `..` while `db.sqlite` sits under
    an ordinary-looking `x/`.
    """
    files = [_faux_file(".."), _faux_file("x/db.sqlite")]
    assert validate_files(files, {"db.sqlite"}, folder_name=None) is False


def test_validate_files_rejects_a_dotdot_leading_segment_and_logs_it(caplog):
    """The Chromium / Firefox shape: no `folderName`, every part named `../<file>`.

    Each part sits one level below `..`, so the depth and consistency checks pass
    and `..` would become the report folder. The warning must name what was
    refused, which is inferred here, not the absent form field.
    """
    files = [_faux_file("../db.sqlite"), _faux_file("../config.json")]

    with caplog.at_level("WARNING", logger="ttnn_visualizer.file_uploads"):
        assert validate_files(files, {"db.sqlite"}, folder_name=None) is False

    assert "unsafe report folder name: '..'" in caplog.text


@pytest.mark.parametrize("server_mode", [False, True])
@pytest.mark.parametrize("folder_name", ["..", "../..", "x/../..", "a/b"])
def test_construct_dest_path_rejects_an_unsafe_folder_name(
    app, tmp_path, server_mode, folder_name
):
    """Defence in depth for callers that skip `validate_files`."""
    app.config["SERVER_MODE"] = server_mode
    with app.app_context():
        with pytest.raises(DataFormatError):
            construct_dest_path(
                _faux_file("db.sqlite"), tmp_path / "uploads", folder_name
            )


@pytest.mark.parametrize("server_mode", [False, True])
def test_construct_dest_path_rejects_a_report_folder_that_links_outside(
    app, tmp_path, monkeypatch, server_mode
):
    """A safe name whose folder is a symlink out of the upload directory is refused.

    Only the resolved-root check can catch this: the name passes
    `_is_safe_folder_name`, and the file stays inside the (resolved) report folder.
    Under `SERVER_MODE` the folder carries a `<unix seconds>_<random>_` prefix, so the
    clock and the random part are pinned to know which name to plant the link under.
    """
    monkeypatch.setattr(file_uploads.time, "time", lambda: 1700000000)
    monkeypatch.setattr(file_uploads.secrets, "token_hex", lambda nbytes: "cafebabe")
    app.config["SERVER_MODE"] = server_mode
    uploads = tmp_path / "uploads"
    outside = tmp_path / "outside"
    uploads.mkdir()
    outside.mkdir()
    link_name = "1700000000_cafebabe_report" if server_mode else "report"
    (uploads / link_name).symlink_to(outside, target_is_directory=True)

    with app.app_context():
        with pytest.raises(DataFormatError, match="escapes upload directory"):
            construct_dest_path(_faux_file("db.sqlite"), uploads, "report")


_TRAVERSAL_UPLOADS = {
    "/api/local/upload/profiler": ("PROFILER_DIRECTORY_NAME", ["db.sqlite"]),
    "/api/local/upload/performance": (
        "PERFORMANCE_DIRECTORY_NAME",
        ["profile_log_device.csv", "ops_perf_results_2026.csv"],
    ),
}


@pytest.mark.parametrize("server_mode", [False, True])
@pytest.mark.parametrize("endpoint", sorted(_TRAVERSAL_UPLOADS))
def test_folder_upload_cannot_overwrite_the_app_database(
    app, client, make_report, endpoint, server_mode
):
    """The ITSEC-561 reproduction: `folderName` climbing to the app DB's directory.

    In `SERVER_MODE` the `<timestamp>_` prefix absorbs the first segment, so the
    payload leads with a throwaway `x/` to climb the same distance.
    """
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = server_mode
    # Hosted, a session's first request claims the ownerless `make_report` row, which
    # writes to the app DB. Claim it before the snapshot so only the upload is compared.
    client.get("/api/instance", query_string={"instanceId": instance_id})

    app_db = Path(app.config["SQLALCHEMY_DATABASE_URI"].removeprefix("sqlite:///"))
    original_db = app_db.read_bytes()
    directory_setting, required_files = _TRAVERSAL_UPLOADS[endpoint]
    upload_root = (
        app.config["LOCAL_DATA_DIRECTORY"] / app.config[directory_setting]
    ).resolve()
    # `local/<upload dir>` is two levels below the directory holding the app DB,
    # which is what `folder_name` below climbs.
    assert upload_root.parent.parent == app_db.parent.resolve()
    folder_name = "x/../../.." if server_mode else "../.."

    response = client.post(
        endpoint,
        query_string={"instanceId": instance_id},
        data={
            "folderName": folder_name,
            "files": [(BytesIO(b"payload"), name) for name in required_files]
            + [(BytesIO(b"PWNED"), app_db.name)],
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert response.get_json()["status"] == ConnectionTestStates.FAILED.value
    assert app_db.read_bytes() == original_db
    for name in required_files:
        assert not (app_db.parent / name).exists()


@pytest.mark.parametrize("server_mode", [False, True])
@pytest.mark.parametrize("endpoint", sorted(_TRAVERSAL_UPLOADS))
def test_folder_upload_cannot_climb_through_an_inferred_folder_name(
    app, client, make_report, endpoint, server_mode
):
    """Without `folderName` the report folder comes from the parts' leading segment.

    Parts named `../<file>` made that segment `..`; the duplicate-segment strip in
    `construct_dest_path` then wrote each file one level above the upload directory.
    """
    instance_id = make_report()
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = server_mode
    directory_setting, required_files = _TRAVERSAL_UPLOADS[endpoint]
    upload_root = (
        app.config["LOCAL_DATA_DIRECTORY"] / app.config[directory_setting]
    ).resolve()

    response = client.post(
        endpoint,
        query_string={"instanceId": instance_id},
        data={
            "files": [(BytesIO(b"payload"), f"../{name}") for name in required_files]
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert response.get_json()["status"] == ConnectionTestStates.FAILED.value
    for name in required_files:
        assert not (upload_root.parent / name).exists()


# ---- ITSEC-595: a refused or failed upload leaves nothing behind ----------


def _upload_folder(client, instance_id, parts):
    return client.post(
        "/api/local/upload/profiler",
        query_string={"instanceId": instance_id},
        data={"files": [(BytesIO(body), name) for name, body in parts]},
        content_type="multipart/form-data",
    )


def _profiler_upload_root(app) -> Path:
    return (
        Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config["PROFILER_DIRECTORY_NAME"]
    )


@pytest.fixture
def upload_app(app, tmp_path, monkeypatch):
    """Local mode, with the system temp directory moved where a test can watch it."""
    app.config["LOCAL_DATA_DIRECTORY"] = Path(app.config["LOCAL_DATA_DIRECTORY"])
    app.config["SERVER_MODE"] = False
    temp_dir = tmp_path / "system-temp"
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))
    app.config["TEST_TEMP_DIR"] = temp_dir
    return app


def _temp_files(app) -> set:
    # `make_report` keeps its own database here too, so compare before and after.
    return set(app.config["TEST_TEMP_DIR"].iterdir())


# Flags any part containing the marker, so a batch can mix clean and flagged parts.
_FLAGGING_SCANNER = "sh -c '! grep -q FLAGGED \"$0\"'"


def test_a_flagged_part_leaves_no_temp_files_and_no_report(upload_app, make_report):
    upload_app.config["MALWARE_SCANNER"] = _FLAGGING_SCANNER
    client = upload_app.test_client()

    instance_id = make_report()
    temp_before = _temp_files(upload_app)

    response = _upload_folder(
        client,
        instance_id,
        [
            ("report/operation_history.json", b"[]"),
            ("report/db.sqlite", b"FLAGGED"),
        ],
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    # The clean part was scanned first; its temporary copy used to stay behind.
    assert _temp_files(upload_app) == temp_before
    assert not (_profiler_upload_root(upload_app) / "report").exists()


def test_a_clean_scanned_upload_leaves_no_temp_files(upload_app, make_report):
    upload_app.config["MALWARE_SCANNER"] = _FLAGGING_SCANNER
    client = upload_app.test_client()

    instance_id = make_report()
    temp_before = _temp_files(upload_app)

    response = _upload_folder(
        client,
        instance_id,
        [("report/operation_history.json", b"[]"), ("report/db.sqlite", b"sqlite")],
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert _temp_files(upload_app) == temp_before
    assert (
        _profiler_upload_root(upload_app) / "report" / "db.sqlite"
    ).read_bytes() == (b"sqlite")


def test_a_missing_scanner_refuses_the_upload_cleanly(upload_app, make_report):
    # Used to surface as a 500; an upload nobody could scan is refused, not failed.
    upload_app.config["MALWARE_SCANNER"] = "/nonexistent/malware-scanner"
    client = upload_app.test_client()

    instance_id = make_report()
    temp_before = _temp_files(upload_app)

    response = _upload_folder(client, instance_id, [("report/db.sqlite", b"sqlite")])

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert _temp_files(upload_app) == temp_before
    assert not (_profiler_upload_root(upload_app) / "report").exists()


@pytest.mark.parametrize("malware_scanner", ["", "   ", "\t\n"])
def test_a_blank_scanner_counts_as_unset(upload_app, make_report, malware_scanner):
    """Split, a blank value is no command at all, so the copy's path appended after it
    became the program to run and every upload was refused."""
    upload_app.config["MALWARE_SCANNER"] = malware_scanner
    client = upload_app.test_client()

    instance_id = make_report()
    temp_before = _temp_files(upload_app)

    response = _upload_folder(client, instance_id, [("report/db.sqlite", b"sqlite")])

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert _temp_files(upload_app) == temp_before
    assert (
        _profiler_upload_root(upload_app) / "report" / "db.sqlite"
    ).read_bytes() == b"sqlite"


def test_an_unparsable_scanner_refuses_the_upload_without_logging_it(
    upload_app, make_report, caplog
):
    """An unbalanced quote used to surface as a 500 with a bare traceback."""
    upload_app.config["MALWARE_SCANNER"] = (
        "scan --api-key 'a-key-that-must-not-be-logged"
    )
    client = upload_app.test_client()

    instance_id = make_report()
    temp_before = _temp_files(upload_app)

    with caplog.at_level(logging.ERROR, logger="ttnn_visualizer.file_uploads"):
        response = _upload_folder(
            client, instance_id, [("report/db.sqlite", b"sqlite")]
        )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert _temp_files(upload_app) == temp_before
    assert not (_profiler_upload_root(upload_app) / "report").exists()
    assert "not a valid command line" in caplog.text
    assert "a-key-that-must-not-be-logged" not in caplog.text


def test_a_hung_scanner_times_out_and_refuses_the_upload(
    upload_app, make_report, monkeypatch, tmp_path
):
    """A real wrapper that leaves a child running: the timeout must end both."""
    pid_file = tmp_path / "scanner-child.pid"
    upload_app.config["MALWARE_SCANNER"] = (
        f"sh -c 'sleep 60 & echo $! > {pid_file}; wait'"
    )
    monkeypatch.setattr(file_uploads, "MALWARE_SCAN_TIMEOUT_SECONDS", 1)
    client = upload_app.test_client()

    instance_id = make_report()
    temp_before = _temp_files(upload_app)

    started = time.monotonic()
    response = _upload_folder(client, instance_id, [("report/db.sqlite", b"sqlite")])
    elapsed = time.monotonic() - started

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert elapsed < 10
    assert _temp_files(upload_app) == temp_before
    assert not (_profiler_upload_root(upload_app) / "report").exists()
    assert not _is_running(int(pid_file.read_text()))


def _is_running(pid, wait_seconds=5.0):
    """Whether *pid* is still alive after a short grace for the kernel to reap it."""
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        time.sleep(0.05)
    return True


def test_the_scanner_closes_every_descriptor_it_opens(
    upload_app, make_report, monkeypatch
):
    opened = []
    real_mkstemp = tempfile.mkstemp

    def _recording_mkstemp(*args, **kwargs):
        descriptor, name = real_mkstemp(*args, **kwargs)
        opened.append(descriptor)
        return descriptor, name

    closed = []
    real_close = os.close

    def _recording_close(descriptor):
        closed.append(descriptor)
        real_close(descriptor)

    monkeypatch.setattr(file_uploads.tempfile, "mkstemp", _recording_mkstemp)
    monkeypatch.setattr(file_uploads.os, "close", _recording_close)
    upload_app.config["MALWARE_SCANNER"] = "true"
    client = upload_app.test_client()

    instance_id = make_report()

    response = _upload_folder(
        client,
        instance_id,
        [("report/operation_history.json", b"[]"), ("report/db.sqlite", b"sqlite")],
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert len(opened) == 2
    assert set(opened) <= set(closed)


@pytest.mark.parametrize("malware_scanner", [None, "true"])
def test_a_write_that_fails_part_way_removes_what_it_wrote(
    upload_app, make_report, monkeypatch, malware_scanner
):
    upload_app.config["MALWARE_SCANNER"] = malware_scanner
    writes = {"count": 0}

    if malware_scanner:
        real_move = file_uploads.shutil.move

        def _failing_move(src, dst):
            writes["count"] += 1
            if writes["count"] == 2:
                # A cross-filesystem move copies before it fails.
                Path(dst).write_bytes(b"partial")
                raise OSError(28, "No space left on device")
            return real_move(src, dst)

        monkeypatch.setattr(file_uploads.shutil, "move", _failing_move)
    else:
        from werkzeug.datastructures import FileStorage

        real_save = FileStorage.save

        def _failing_save(self, dst, *args, **kwargs):
            writes["count"] += 1
            if writes["count"] == 2:
                # Bytes on disk before the failure, as a full disk leaves them.
                Path(dst).write_bytes(b"partial")
                raise OSError(28, "No space left on device")
            return real_save(self, dst, *args, **kwargs)

        monkeypatch.setattr(FileStorage, "save", _failing_save)

    client = upload_app.test_client()

    instance_id = make_report()
    temp_before = _temp_files(upload_app)

    response = _upload_folder(
        client,
        instance_id,
        [
            ("report/operation_history.json", b"[]"),
            ("report/nested/buffers.json", b"[]"),
            ("report/db.sqlite", b"sqlite"),
        ],
    )

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    # The partly written part included: it never reached the list of saved paths.
    assert not (_profiler_upload_root(upload_app) / "report").exists()
    assert _temp_files(upload_app) == temp_before


@pytest.mark.parametrize("server_mode", [False, True])
@pytest.mark.parametrize(
    "parts",
    [
        [(f"{'r' * 300}/db.sqlite", b"sqlite")],
        [("report/db.sqlite", b"sqlite"), (f"report/{'x' * 300}.json", b"[]")],
    ],
    ids=["folder", "file"],
)
def test_an_over_long_name_is_a_clean_400(upload_app, make_report, server_mode, parts):
    upload_app.config["SERVER_MODE"] = server_mode
    client = upload_app.test_client()

    response = _upload_folder(client, make_report(), parts)

    assert response.status_code == HTTPStatus.BAD_REQUEST, response.get_data(
        as_text=True
    )
    assert response.get_json()["error"] == (
        "A file or folder name in the upload is too long."
    )
    root = _profiler_upload_root(upload_app)
    assert not root.exists() or list(root.iterdir()) == []


@pytest.mark.parametrize("malware_scanner", [None, "true"])
@pytest.mark.parametrize(
    "parts",
    [
        [(f"{'r' * 255}/db.sqlite", b"sqlite")],
        [("report/db.sqlite", b"sqlite"), (f"report/{'x' * 250}.json", b"[]")],
    ],
    ids=["folder", "file"],
)
def test_a_name_at_the_limit_is_accepted(
    upload_app, make_report, malware_scanner, parts
):
    # The limit is the filesystem's, in bytes, so a 255-byte name must still save.
    upload_app.config["MALWARE_SCANNER"] = malware_scanner
    client = upload_app.test_client()

    response = _upload_folder(client, make_report(), parts)

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    for name, _ in parts:
        assert (_profiler_upload_root(upload_app) / name).exists()


# A hosted folder carries a 20-byte prefix (`<10-digit second>_<8 hex>_`), so its name
# may have 235 bytes of its own. The euro sign is three bytes in UTF-8.
@pytest.mark.parametrize(
    ("folder_name", "expected_status"),
    [
        ("r" * 235, HTTPStatus.OK),
        ("r" * 236, HTTPStatus.BAD_REQUEST),
        ("\u20ac" * 78 + "a", HTTPStatus.OK),
        ("\u20ac" * 78 + "ab", HTTPStatus.BAD_REQUEST),
    ],
    ids=["235", "236", "multi-byte-235", "multi-byte-236"],
)
def test_a_hosted_folder_name_leaves_room_for_the_prefix(
    upload_app, make_report, folder_name, expected_status
):
    upload_app.config["SERVER_MODE"] = True
    client = upload_app.test_client()

    response = _upload_folder(
        client, make_report(), [(f"{folder_name}/db.sqlite", b"sqlite")]
    )

    assert response.status_code == expected_status, response.get_data(as_text=True)
    if expected_status == HTTPStatus.OK:
        (saved,) = _profiler_upload_root(upload_app).iterdir()
        assert len(os.fsencode(saved.name)) == 255


@pytest.mark.parametrize(
    ("server_mode", "stem_length", "expected_status"),
    [
        (False, 250, HTTPStatus.OK),
        (False, 251, HTTPStatus.BAD_REQUEST),
        (True, 230, HTTPStatus.OK),
        (True, 231, HTTPStatus.BAD_REQUEST),
    ],
)
def test_an_npe_file_name_is_held_to_the_limit(
    upload_app, make_report, server_mode, stem_length, expected_status
):
    upload_app.config["SERVER_MODE"] = server_mode
    client = upload_app.test_client()

    response = client.post(
        "/api/local/upload/npe",
        query_string={"instanceId": make_report()},
        data={"files": [(BytesIO(b"{}"), f"{'x' * stem_length}.json")]},
        content_type="multipart/form-data",
    )

    assert response.status_code == expected_status, response.get_data(as_text=True)


@pytest.mark.parametrize("malware_scanner", [None, "true"])
def test_a_failed_reupload_part_keeps_the_existing_file_intact(
    upload_app, make_report, monkeypatch, malware_scanner
):
    """A part that fails after writing bytes must not replace the file already there.

    A local re-upload writes into the existing report folder, so a half-written
    `db.sqlite` would otherwise overwrite a good one and then be discarded with it.
    """
    upload_app.config["MALWARE_SCANNER"] = malware_scanner
    existing = _profiler_upload_root(upload_app) / "report" / "db.sqlite"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"the good copy")

    def _fail_after_writing(dst):
        Path(dst).write_bytes(b"partial")
        raise OSError(28, "No space left on device")

    if malware_scanner:
        monkeypatch.setattr(
            file_uploads.shutil, "move", lambda src, dst: _fail_after_writing(dst)
        )
    else:
        from werkzeug.datastructures import FileStorage

        monkeypatch.setattr(
            FileStorage, "save", lambda self, dst, *a, **k: _fail_after_writing(dst)
        )

    client = upload_app.test_client()
    instance_id = make_report()

    response = _upload_folder(client, instance_id, [("report/db.sqlite", b"new")])

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert existing.read_bytes() == b"the good copy"
    assert [path.name for path in existing.parent.iterdir()] == ["db.sqlite"]


@pytest.mark.parametrize("malware_scanner", [None, "true"])
@pytest.mark.parametrize(
    ("refused_part", "expected_status"),
    [
        ((f"report/{'x' * 300}.json", b"[]"), HTTPStatus.BAD_REQUEST),
        (("report/../../escape.json", b"[]"), HTTPStatus.UNPROCESSABLE_ENTITY),
    ],
    ids=["over-long", "unsafe"],
)
def test_a_reupload_with_a_refused_later_part_keeps_every_existing_file(
    upload_app, make_report, malware_scanner, refused_part, expected_status
):
    upload_app.config["MALWARE_SCANNER"] = malware_scanner
    report = _profiler_upload_root(upload_app) / "report"
    existing = {
        report / "db.sqlite": b"the good database",
        report / "nested" / "buffers.json": b"the good buffers",
    }
    for path, body in existing.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    client = upload_app.test_client()

    response = _upload_folder(
        client,
        make_report(),
        [
            ("report/db.sqlite", b"new database"),
            ("report/nested/buffers.json", b"new buffers"),
            refused_part,
        ],
    )

    assert response.status_code == expected_status, response.get_data(as_text=True)
    assert {path: path.read_bytes() for path in existing} == existing
    assert sorted(path for path in report.rglob("*") if path.is_file()) == sorted(
        existing
    )


@pytest.mark.parametrize("malware_scanner", [None, "true"])
def test_a_detour_out_of_the_report_folder_touches_nothing_outside_it(
    upload_app, make_report, tmp_path, malware_scanner
):
    """A sub-path that leaves the report folder and returns is refused outright.

    Otherwise its `mkdir` creates folders wherever the detour passes, and a failed
    upload's cleanup removes empty ones there, both outside the data directory.
    """
    upload_app.config["MALWARE_SCANNER"] = malware_scanner
    report_root = _profiler_upload_root(upload_app) / "report"
    victim = tmp_path / "victim"
    victim.mkdir()
    detour = (
        f"{os.path.relpath(victim, report_root)}/new-folder/../.."
        f"/{os.path.relpath(report_root, tmp_path)}/x.json"
    )
    client = upload_app.test_client()

    response = _upload_folder(
        client,
        make_report(),
        [
            ("report/db.sqlite", b"sqlite"),
            (f"report/{detour}", b"[]"),
            ("report/clash", b"a file"),
            ("report/clash/inner.json", b"[]"),
        ],
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert victim.is_dir()
    assert list(victim.iterdir()) == []
    assert not report_root.exists()


# ---- SQLite rollback journals and WAL indexes are refused -----------------


@pytest.mark.parametrize(
    "name",
    [
        "report/db.sqlite-journal",
        # A case-insensitive filesystem finds this one for `db.sqlite` too.
        "report/db.sqlite-JOURNAL",
        "report/rank1/db.sqlite-journal",
        # Nothing needs the uploader's WAL index: SQLite builds its own.
        "report/db.sqlite-shm",
        "report/db.sqlite-SHM",
    ],
)
def test_construct_dest_path_refuses_a_sqlite_journal_or_wal_index(app, tmp_path, name):
    with app.app_context(), pytest.raises(DataFormatError):
        construct_dest_path(_faux_file(name), tmp_path, folder_name="report")


def test_a_refused_sqlite_journal_carries_a_message_a_route_can_return(app, tmp_path):
    """Fixed text: unlike other refusals it quotes nothing the client sent."""
    with app.app_context(), pytest.raises(UploadHoldsUnfinishedWrite) as refused:
        construct_dest_path(
            _faux_file("report/<script>-journal"), tmp_path, folder_name="report"
        )

    assert str(refused.value) == UploadHoldsUnfinishedWrite.DEFAULT_MESSAGE


def test_construct_dest_path_refuses_a_single_file_sqlite_journal(app, tmp_path):
    with app.app_context(), pytest.raises(DataFormatError):
        construct_dest_path(_faux_file("x.sqlite-journal"), tmp_path, folder_name=None)


def test_profiler_upload_with_a_sqlite_journal_writes_nothing(upload_app, make_report):
    """A journal beside `db.sqlite` is what makes SQLite delete the file it names."""
    response = _upload_folder(
        upload_app.test_client(),
        make_report(),
        [
            ("report/db.sqlite", b"sqlite"),
            ("report/db.sqlite-journal", b"journal"),
        ],
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert not (_profiler_upload_root(upload_app) / "report").exists()


@pytest.mark.parametrize(
    ("route", "parts"),
    [
        (
            "/api/local/upload/profiler",
            [("report/db.sqlite", b"sqlite"), ("report/db.sqlite-journal", b"journal")],
        ),
        (
            "/api/local/upload/performance",
            [
                ("report/profile_log_device.csv", b"csv,bytes\n"),
                ("report/ops_perf_results_2026.csv", b"op,perf\n"),
                ("report/db.sqlite-journal", b"journal"),
            ],
        ),
    ],
)
def test_an_upload_with_a_sqlite_journal_is_told_what_to_do(
    upload_app, make_report, route, parts
):
    """Not the bare status phrase the other refusals get: each route returns the text."""
    response = upload_app.test_client().post(
        route,
        query_string={"instanceId": make_report()},
        data={"files": [(BytesIO(body), name) for name, body in parts]},
        content_type="multipart/form-data",
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.get_json() == {"error": UploadHoldsUnfinishedWrite.DEFAULT_MESSAGE}


def test_profiler_upload_leaves_out_a_wal_index_and_keeps_the_report(
    upload_app, make_report
):
    """The browser sends every file in the folder, and nothing needs this one."""
    response = _upload_folder(
        upload_app.test_client(),
        make_report(),
        [
            ("report/db.sqlite", b"sqlite"),
            ("report/db.sqlite-wal", b"wal"),
            ("report/db.sqlite-shm", b"shm"),
            ("report/db.sqlite-SHM", b"shm"),
        ],
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    report = _profiler_upload_root(upload_app) / "report"
    assert sorted(path.name for path in report.iterdir()) == [
        "db.sqlite",
        "db.sqlite-wal",
    ]


def test_a_reupload_removes_the_side_files_the_earlier_copy_left(
    upload_app, make_report
):
    """Read-only opens never clear them, so a stale `-wal` would be read as this copy's."""
    client = upload_app.test_client()
    instance_id = make_report()
    report = _profiler_upload_root(upload_app) / "report"
    _upload_folder(
        client,
        instance_id,
        [("report/db.sqlite", b"mid-run"), ("report/db.sqlite-wal", b"wal")],
    )
    # What SQLite, or an earlier sync into this folder, may have left as well.
    (report / "db.sqlite-shm").write_bytes(b"shm")
    (report / "db.sqlite-journal").write_bytes(b"journal")

    response = _upload_folder(client, instance_id, [("report/db.sqlite", b"finished")])

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert [path.name for path in report.iterdir()] == ["db.sqlite"]
    assert (report / "db.sqlite").read_bytes() == b"finished"


def test_profiler_upload_keeps_a_wal_beside_its_database(upload_app, make_report):
    """A report copied mid-run in WAL mode has rows in its `-wal` and nowhere else."""
    response = _upload_folder(
        upload_app.test_client(),
        make_report(),
        [
            ("report/db.sqlite", b"sqlite"),
            ("report/db.sqlite-wal", b"wal"),
        ],
    )

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    report = _profiler_upload_root(upload_app) / "report"
    assert (report / "db.sqlite-wal").read_bytes() == b"wal"
