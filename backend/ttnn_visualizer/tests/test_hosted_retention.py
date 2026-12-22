# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Hosted uploads are removed once nobody can reach them, or past their retention.

Deleting a visitor's data is the risk here, so most of these pin what must stay: a
recent upload, a demo report, the spool, anything not named as a hosted upload, and
anything a link or a crafted name points at outside the upload folders.
"""

import dataclasses
import os
import shutil
import sqlite3
import threading
import time
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace

import orjson
import pytest
from sqlalchemy.exc import OperationalError
from ttnn_visualizer import (
    csv_queries,
    hosted_retention,
    hosted_uploads,
    npe_index,
    perf_report_builder,
    perf_report_cache,
    queries,
    report_removal,
    views,
)
from ttnn_visualizer.csv_queries import NPEQueries
from ttnn_visualizer.exceptions import (
    PerformanceReportFilesNotFoundException,
    PerformanceSourceChanged,
)
from ttnn_visualizer.extensions import db
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.file_uploads import _upload_prefix, hosted_upload_time
from ttnn_visualizer.hosted_retention import (
    SWEEP_INTERVAL_SECONDS,
    SWEEP_LOCK_FILE_NAME,
    SWEEP_RETRY_SECONDS,
    UploadFolder,
    removable_upload,
    remove_hosted_upload,
    sweep_aged_uploads,
)
from ttnn_visualizer.hosted_uploads import Volume, upload_spool_directory
from ttnn_visualizer.instances import any_instance_reads
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.npe_index import (
    cached_index_directory,
    get_cached_index_path,
    get_index_path,
)
from ttnn_visualizer.report_removal import remove_npe_upload
from ttnn_visualizer.tests.fixture_settings import CACHE_BYTES
from ttnn_visualizer.tests.test_device_log_columns import (
    MODERN_HEADER,
    MODERN_ROWS,
    write_device_log,
)
from ttnn_visualizer.views import _UPLOAD_KINDS

# Only a hosted deployment sweeps, and it runs where `flock` exists.
fcntl = pytest.importorskip("fcntl")

_HOUR = 3600
_RETENTION = 24 * _HOUR
_BOUNDARY = "hosted-retention-test"

_UPLOADS = {
    "profiler": [("report/db.sqlite", b"sqlite")],
    "performance": [
        ("perf/profile_log_device.csv", b"csv,bytes\n"),
        ("perf/ops_perf_results_2026.csv", b"op,perf\n"),
    ],
    "npe": [("trace.json", b"{}")],
}
_DIRECTORY_SETTINGS = {
    "profiler": "PROFILER_DIRECTORY_NAME",
    "performance": "PERFORMANCE_DIRECTORY_NAME",
    "npe": "NPE_DIRECTORY_NAME",
}


@pytest.fixture(autouse=True)
def _sweep_is_due(monkeypatch):
    """Each test starts as a worker that has never swept."""
    monkeypatch.setattr(hosted_retention, "_last_sweep", -float("inf"))
    monkeypatch.setattr(hosted_retention, "_listing", None)


@pytest.fixture
def hosted_app(app):
    app.config["SERVER_MODE"] = True
    return app


@pytest.fixture
def local_app(app):
    app.config["SERVER_MODE"] = False
    return app


def _named(age_seconds: float, name: str = "report") -> str:
    """A hosted upload's name, saved `age_seconds` ago."""
    return f"{int(time.time() - age_seconds)}_cafebabe_{name}"


def _make_report(directory: Path, name: str) -> Path:
    report = directory / name
    (report / "nested").mkdir(parents=True)
    (report / "db.sqlite").write_bytes(b"sqlite")
    (report / "nested" / "file").write_bytes(b"x")
    return report


class _Volume:
    """A local data directory with one folder of reports and one of trace files."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "local"
        self.reports = self.root / "profiler-reports"
        self.traces = self.root / "npe-reports"
        self.reports.mkdir(parents=True)
        self.traces.mkdir()
        self.lock = tmp_path / "app" / SWEEP_LOCK_FILE_NAME
        self.folders = [
            UploadFolder(self.reports, True, shutil.rmtree, frozenset({"DEMO"})),
            UploadFolder(self.traces, False, os.unlink),
        ]

    def sweep(self, folders=None) -> int:
        return sweep_aged_uploads(
            self.folders if folders is None else folders,
            self.root,
            _RETENTION,
            self.lock,
        )


@pytest.fixture
def volume(tmp_path):
    return _Volume(tmp_path)


def _recorded_time(volume) -> float:
    """The time the lock file says the next sweep's interval counts from."""
    return float(volume.lock.read_text())


def _listed_by_name(monkeypatch) -> None:
    """Have sweeps list each upload folder's names in order, so the oldest come first."""
    listed = hosted_retention._listed_names

    def by_name(folders, root):
        return iter(sorted(listed(folders, root), key=lambda found: found[1].name))

    monkeypatch.setattr(hosted_retention, "_listed_names", by_name)


def _due_again(monkeypatch) -> None:
    """Every sweep due at once, in this worker and across them."""
    monkeypatch.setattr(hosted_retention, "SWEEP_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(hosted_retention, "SWEEP_RETRY_SECONDS", 0)


# --- What a hosted upload's name says ---


def test_a_hosted_upload_name_gives_the_second_it_was_saved(hosted_app):
    with hosted_app.app_context():
        before = int(time.time())
        saved = hosted_upload_time(f"{_upload_prefix()}my report")

    assert saved is not None and before <= saved <= int(time.time())


def test_a_local_upload_has_no_hosted_name(local_app):
    with local_app.app_context():
        assert hosted_upload_time(f"{_upload_prefix()}report") is None


@pytest.mark.parametrize(
    "name",
    [
        "report",
        ".upload-spool",
        "scan-123-abcdef",
        "1700000000_report",
        "2024_deadbeef_run",
        "170000000_cafebabe_report",
        "17000000000_cafebabe_report",
        "1700000000_CAFEBABE_report",
        "1700000000_cafebab_report",
        "1700000000_cafebabe_",
        "x1700000000_cafebabe_report",
        "-1_cafebabe_report",
        *sorted(views.DEMO_PROFILER_DIRECTORY_NAMES),
        *sorted(views.DEMO_PERFORMANCE_DIRECTORY_NAMES),
    ],
)
def test_no_other_name_reads_as_a_hosted_upload(name):
    assert hosted_upload_time(name) is None


# --- The sweep ---


def test_the_sweep_removes_only_hosted_uploads_past_their_retention(volume):
    aged_report = _make_report(volume.reports, _named(_RETENTION + 60))
    aged_trace = volume.traces / _named(_RETENTION + 60, "trace.json")
    aged_trace.write_bytes(b"{}")
    aged_index = get_index_path(str(aged_trace))
    aged_index.write_bytes(b"index")

    recent_report = _make_report(volume.reports, _named(_RETENTION - 60))
    recent_trace = volume.traces / _named(_RETENTION - 60, "trace.json")
    recent_trace.write_bytes(b"{}")
    ahead_of_the_clock = _make_report(volume.reports, _named(-_HOUR))
    demo = _make_report(volume.reports, "BH_DEMO_bge_m3_oct19_1625")
    operators_own = _make_report(volume.reports, "report")
    spool = upload_spool_directory({"LOCAL_DATA_DIRECTORY": volume.root})
    spool.mkdir()
    scanner_copy = spool / _named(_RETENTION + 60, "scan")
    scanner_copy.write_bytes(b"part")
    beside_the_folders = _make_report(volume.root, _named(_RETENTION + 60))

    # The report and the trace; the index goes with its trace or as a file of its own,
    # whichever the folder lists first.
    assert volume.sweep() in (2, 3)

    assert not aged_report.exists()
    assert not aged_trace.exists()
    assert not aged_index.exists()
    for kept in (
        recent_report / "nested" / "file",
        recent_trace,
        ahead_of_the_clock,
        demo / "db.sqlite",
        operators_own / "db.sqlite",
        scanner_copy,
        beside_the_folders / "db.sqlite",
    ):
        assert kept.exists(), kept


def test_the_sweep_keeps_a_demo_report_even_under_a_hosted_name(volume):
    name = _named(_RETENTION + 60)
    report = _make_report(volume.reports, name)
    folders = [UploadFolder(volume.reports, True, shutil.rmtree, frozenset({name}))]

    assert volume.sweep(folders) == 0
    assert report.exists()


def test_the_sweep_keeps_what_is_not_the_kind_of_thing_its_folder_holds(volume):
    file_among_reports = volume.reports / _named(_RETENTION + 60)
    file_among_reports.write_bytes(b"x")
    folder_among_traces = _make_report(volume.traces, _named(_RETENTION + 60))

    assert volume.sweep() == 0
    assert file_among_reports.exists()
    assert folder_among_traces.exists()


def test_the_sweep_removes_nothing_outside_the_local_data_directory(volume, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    report = _make_report(elsewhere, _named(_RETENTION + 60))
    folders = [UploadFolder(elsewhere, True, shutil.rmtree)]

    assert volume.sweep(folders) == 0
    assert (report / "db.sqlite").exists()


def test_the_sweep_does_not_treat_the_local_data_directory_as_an_upload_folder(volume):
    report = _make_report(volume.root, _named(_RETENTION + 60))
    folders = [UploadFolder(volume.root, True, shutil.rmtree)]

    assert volume.sweep(folders) == 0
    assert report.exists()


def test_a_link_named_as_an_aged_upload_removes_nothing_it_points_at(volume, tmp_path):
    outside = _make_report(tmp_path, "outside")
    outside_file = tmp_path / "outside.json"
    outside_file.write_bytes(b"{}")
    (volume.reports / _named(_RETENTION + 60)).symlink_to(outside)
    (volume.traces / _named(_RETENTION + 60, "trace.json")).symlink_to(outside_file)

    assert volume.sweep() == 0
    assert (outside / "nested" / "file").exists()
    assert outside_file.exists()


def test_a_link_inside_an_aged_upload_goes_without_what_it_points_at(volume, tmp_path):
    outside = _make_report(tmp_path, "outside")
    report = _make_report(volume.reports, _named(_RETENTION + 60))
    (report / "link").symlink_to(outside)

    assert volume.sweep() == 1
    assert not report.exists()
    assert (outside / "nested" / "file").exists()


def test_an_upload_folder_linked_out_of_the_local_data_directory_is_not_swept(
    volume, tmp_path
):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    report = _make_report(elsewhere, _named(_RETENTION + 60))
    linked = volume.root / "performance-reports"
    linked.symlink_to(elsewhere)

    assert volume.sweep([UploadFolder(linked, True, shutil.rmtree)]) == 0
    assert report.exists()


@pytest.mark.parametrize(
    "name",
    [
        "../{aged}",
        "{aged}/..",
        "{aged}/nested",
        "sub/{aged}",
        "{aged}\0",
        "..",
        ".",
        "",
    ],
)
def test_a_crafted_name_names_no_removable_upload(volume, name):
    aged = _named(_RETENTION + 60)
    _make_report(volume.reports, aged)
    _make_report(volume.root, aged)
    (volume.reports / "sub").mkdir()
    _make_report(volume.reports / "sub", aged)
    folder = volume.folders[0]
    crafted = name.format(aged=aged)

    assert removable_upload(folder, volume.root, crafted) is None
    assert not remove_hosted_upload(folder, volume.root, crafted)
    assert (volume.reports / aged / "db.sqlite").exists()
    assert (volume.root / aged / "db.sqlite").exists()
    assert (volume.reports / "sub" / aged / "db.sqlite").exists()


def test_a_worker_sweeps_at_most_once_an_interval(volume):
    assert volume.sweep() == 0
    _make_report(volume.reports, _named(_RETENTION + 60))

    assert volume.sweep() == 0
    assert len(list(volume.reports.iterdir())) == 1


def test_a_sweep_waits_out_the_interval_since_another_workers(volume, monkeypatch):
    assert volume.sweep() == 0
    report = _make_report(volume.reports, _named(_RETENTION + 60))

    # As another worker, which has not swept itself.
    monkeypatch.setattr(hosted_retention, "_last_sweep", -float("inf"))
    assert volume.sweep() == 0
    assert report.exists()

    monkeypatch.setattr(hosted_retention, "_last_sweep", -float("inf"))
    volume.lock.write_text(repr(time.time() - SWEEP_INTERVAL_SECONDS - 1))
    assert volume.sweep() == 1
    assert not report.exists()


@pytest.mark.parametrize(
    "stored", ["", "not a time", repr(time.time() + 86400)], ids=repr
)
def test_a_sweep_runs_when_the_last_ones_time_cannot_be_used(volume, stored):
    volume.lock.parent.mkdir(parents=True)
    volume.lock.write_text(stored)
    report = _make_report(volume.reports, _named(_RETENTION + 60))

    assert volume.sweep() == 1
    assert not report.exists()


def test_a_sweep_stands_aside_while_another_worker_sweeps(volume):
    report = _make_report(volume.reports, _named(_RETENTION + 60))
    volume.lock.parent.mkdir(parents=True)
    other_worker = os.open(volume.lock, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(other_worker, fcntl.LOCK_EX)

        assert volume.sweep() == 0
        assert report.exists()
    finally:
        os.close(other_worker)


def test_two_workers_removing_the_same_uploads_do_not_error(volume):
    """The lock keeps two sweeps apart; this is a sweep meeting a session's trim, or
    the lock failing to."""
    names = [_named(_RETENTION + 60, f"report{index}") for index in range(20)]
    for name in names:
        report = _make_report(volume.reports, name)
        for index in range(50):
            (report / f"file{index}").write_bytes(b"x")
    folder = volume.folders[0]
    start = threading.Barrier(4)
    errors = []

    def remove_all():
        try:
            start.wait()
            for name in names:
                remove_hosted_upload(folder, volume.root, name)
        except BaseException as error:  # noqa: BLE001 - reported by the assertion below
            errors.append(error)

    workers = [threading.Thread(target=remove_all) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert errors == []
    # Two removals of one folder may each stop at what the other took, leaving part of
    # it for the next sweep; a pass alone finishes the job.
    for name in names:
        remove_hosted_upload(folder, volume.root, name)
    assert list(volume.reports.iterdir()) == []


@pytest.mark.parametrize("error", [PermissionError, RecursionError, ValueError])
def test_a_sweep_that_cannot_remove_an_upload_carries_on(volume, caplog, error):
    stuck = _make_report(volume.reports, _named(_RETENTION + 120, "stuck"))
    other = _make_report(volume.reports, _named(_RETENTION + 60, "other"))

    def remove(path):
        if path.name == stuck.name:
            raise error("held")
        shutil.rmtree(path)

    assert volume.sweep([UploadFolder(volume.reports, True, remove)]) == 1
    assert stuck.exists()
    assert not other.exists()
    assert "Could not remove the hosted upload" in caplog.text


def test_a_sweep_stops_at_its_budget_and_the_next_comes_sooner(volume, monkeypatch):
    """Oldest first, so a backlog goes in the order it was saved."""
    monkeypatch.setattr(hosted_retention, "SWEEP_BUDGET_SECONDS", 0)
    oldest = _make_report(volume.reports, _named(_RETENTION + 300, "c"))
    older = volume.traces / _named(_RETENTION + 200, "a.json")
    older.write_bytes(b"{}")
    old = _make_report(volume.reports, _named(_RETENTION + 100, "b"))

    assert volume.sweep() == 1
    assert not oldest.exists() and older.exists() and old.exists()

    # Not due at once, in this worker or another...
    assert volume.sweep() == 0
    monkeypatch.setattr(hosted_retention, "_last_sweep", -float("inf"))
    assert volume.sweep() == 0
    due_in = _recorded_time(volume) + SWEEP_INTERVAL_SECONDS - time.time()
    assert SWEEP_RETRY_SECONDS - 5 < due_in <= SWEEP_RETRY_SECONDS

    # ...but once the retry has passed, not a whole interval.
    volume.lock.write_text(repr(time.time() - SWEEP_INTERVAL_SECONDS))
    monkeypatch.setattr(hosted_retention, "_last_sweep", -float("inf"))
    assert volume.sweep() == 1
    assert not older.exists() and old.exists()


def test_the_worker_whose_sweep_was_cut_short_sweeps_again_at_the_retry(
    volume, monkeypatch
):
    monkeypatch.setattr(hosted_retention, "SWEEP_BUDGET_SECONDS", 0)
    first = _make_report(volume.reports, _named(_RETENTION + 200, "a"))
    second = _make_report(volume.reports, _named(_RETENTION + 100, "b"))
    assert volume.sweep() == 1
    assert not first.exists() and second.exists()
    started = time.monotonic()

    # Its own clock, not reset: due at the retry, not a whole interval on.
    monkeypatch.setattr(
        hosted_retention,
        "time",
        SimpleNamespace(
            time=lambda: time.time() + SWEEP_RETRY_SECONDS + 1,
            monotonic=lambda: started + SWEEP_RETRY_SECONDS + 1,
            sleep=time.sleep,
        ),
    )
    assert volume.sweep() == 1
    assert not second.exists()


def test_a_worker_that_stood_aside_looks_again_at_the_retry(volume):
    volume.lock.parent.mkdir(parents=True)
    other_worker = os.open(volume.lock, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(other_worker, fcntl.LOCK_EX)
        assert volume.sweep() == 0
    finally:
        os.close(other_worker)

    due_in = hosted_retention._last_sweep + SWEEP_INTERVAL_SECONDS - time.monotonic()
    assert SWEEP_RETRY_SECONDS - 5 < due_in <= SWEEP_RETRY_SECONDS


def test_a_sweep_whose_listing_runs_out_of_budget_comes_back_at_the_retry(
    volume, monkeypatch
):
    monkeypatch.setattr(hosted_retention, "SWEEP_BUDGET_SECONDS", 0)
    monkeypatch.setattr(hosted_retention, "_LISTING_YIELD_EVERY", 1)
    for age in (100, 200):
        _make_report(volume.reports, _named(_RETENTION + age, f"r{age}"))

    # One name listed, so at most one removed.
    assert volume.sweep() == 1
    assert len(list(volume.reports.iterdir())) == 1
    due_in = _recorded_time(volume) + SWEEP_INTERVAL_SECONDS - time.time()
    assert SWEEP_RETRY_SECONDS - 5 < due_in <= SWEEP_RETRY_SECONDS


def test_listings_cut_short_go_on_where_they_stopped_past_recent_names(
    volume, monkeypatch
):
    """Each sweep lists a single name; restarting from the first would never get past
    the recent ones, to the second folder above all."""
    monkeypatch.setattr(hosted_retention, "SWEEP_BUDGET_SECONDS", 0)
    monkeypatch.setattr(hosted_retention, "_LISTING_YIELD_EVERY", 1)
    _due_again(monkeypatch)
    recent = [_make_report(volume.reports, _named(60, f"r{n}")) for n in range(5)]
    aged_report = _make_report(volume.reports, _named(_RETENTION + 60, "old"))
    aged_trace = volume.traces / _named(_RETENTION + 60, "trace.json")
    aged_trace.write_bytes(b"{}")

    for _ in range(len(recent) + 2):
        volume.sweep()
        hosted_retention._last_sweep = -float("inf")

    assert not aged_report.exists() and not aged_trace.exists()
    assert all(report.exists() for report in recent)


def test_a_sweep_holds_at_most_a_batch_and_leaves_the_rest_for_the_retry(
    volume, monkeypatch
):
    monkeypatch.setattr(hosted_retention, "SWEEP_BATCH", 2)
    reports = [
        _make_report(volume.reports, _named(_RETENTION + age, f"r{age}"))
        for age in (100, 500, 300, 200, 400)
    ]

    assert volume.sweep() == 2
    assert sum(report.exists() for report in reports) == 3
    due_in = _recorded_time(volume) + SWEEP_INTERVAL_SECONDS - time.time()
    assert SWEEP_RETRY_SECONDS - 5 < due_in <= SWEEP_RETRY_SECONDS

    _due_again(monkeypatch)
    hosted_retention._last_sweep = -float("inf")
    assert volume.sweep() + volume.sweep() == 3
    assert not any(report.exists() for report in reports)


def test_what_a_sweep_could_never_remove_does_not_fill_its_batch(volume, monkeypatch):
    """A batch of one, and older than the upload behind them all."""
    monkeypatch.setattr(hosted_retention, "SWEEP_BATCH", 1)
    _listed_by_name(monkeypatch)
    demo = _make_report(volume.reports, _named(_RETENTION + 500, "demo"))
    (volume.reports / _named(_RETENTION + 400, "a-file")).write_bytes(b"x")
    elsewhere = _make_report(volume.root.parent, "elsewhere")
    (volume.reports / _named(_RETENTION + 300, "a-link")).symlink_to(elsewhere)
    report = _make_report(volume.reports, _named(_RETENTION + 100))
    folders = [
        volume.folders[0]._replace(demo_names=frozenset({demo.name})),
        volume.folders[1],
    ]

    assert volume.sweep(folders) == 1
    assert not report.exists()
    assert demo.exists() and elsewhere.exists()


def test_an_upload_that_cannot_be_removed_does_not_hold_up_those_behind_it(
    volume, monkeypatch
):
    monkeypatch.setattr(hosted_retention, "SWEEP_BATCH", 1)
    _listed_by_name(monkeypatch)
    _due_again(monkeypatch)
    stuck = _make_report(volume.reports, _named(_RETENTION + 200, "stuck"))
    other = _make_report(volume.reports, _named(_RETENTION + 100, "other"))

    def remove(path):
        if path.name == stuck.name:
            raise PermissionError("held")
        shutil.rmtree(path)

    folders = [UploadFolder(volume.reports, True, remove)]
    for _ in range(2):
        volume.sweep(folders)
        hosted_retention._last_sweep = -float("inf")

    assert stuck.exists()
    assert not other.exists()


def test_a_sweep_that_finishes_within_its_budget_waits_the_whole_interval(volume):
    _make_report(volume.reports, _named(_RETENTION + 60))

    assert volume.sweep() == 1

    since = time.time() - _recorded_time(volume)
    assert 0 <= since < 5


def test_the_sweeps_budget_is_seconds_not_a_whole_worker_timeout():
    # Literals: gunicorn kills a worker silent for its timeout, 60 seconds by default,
    # and a sweep holds a gevent worker for as long as it runs.
    assert hosted_retention.SWEEP_BUDGET_SECONDS == 2
    assert SWEEP_RETRY_SECONDS == 30
    assert SWEEP_INTERVAL_SECONDS == 300
    # Under gevent, `sleep(0)` lets no waiting request in.
    assert hosted_retention._YIELD_SECONDS > 0


def test_an_upload_folder_that_cannot_be_listed_leaves_the_others_swept(volume, caplog):
    not_a_folder = volume.root / "performance-reports"
    not_a_folder.write_bytes(b"x")
    report = _make_report(volume.reports, _named(_RETENTION + 60))
    folders = [UploadFolder(not_a_folder, True, shutil.rmtree), *volume.folders]

    assert volume.sweep(folders) == 1
    assert not report.exists()
    assert "Could not list hosted uploads" in caplog.text


@pytest.mark.parametrize("index_first", [True, False])
def test_a_swept_trace_and_its_index_go_in_either_order(volume, index_first):
    trace = volume.traces / _named(_RETENTION + 60, "trace.json")
    trace.write_bytes(b"{}")
    index = get_index_path(str(trace))
    index.write_bytes(b"index")
    folder = UploadFolder(volume.traces, False, remove_npe_upload)
    names = [index.name, trace.name] if index_first else [trace.name, index.name]

    for name in names:
        remove_hosted_upload(folder, volume.root, name)

    assert list(volume.traces.iterdir()) == []


def test_a_swept_trace_goes_with_its_index(volume):
    trace = volume.traces / _named(_RETENTION + 60, "trace.json")
    trace.write_bytes(b"{}")
    get_index_path(str(trace)).write_bytes(b"index")

    removed = volume.sweep([UploadFolder(volume.traces, False, remove_npe_upload)])

    assert removed in (1, 2)
    assert list(volume.traces.iterdir()) == []


def test_an_index_left_without_its_trace_goes_and_its_held_lock_waits_for_its_holder(
    volume,
):
    trace = volume.traces / _named(_RETENTION + 60, "trace.json")
    trace.write_bytes(b"{}")
    index = get_index_path(str(trace))
    index.write_bytes(b"index")
    lock = Path(f"{index}.lock")
    folders = [UploadFolder(volume.traces, False, remove_npe_upload)]
    # Read as a request reads it.
    reader = npe_index._take_lock(index, fcntl.LOCK_SH, wait=False)
    try:
        trace.unlink()

        volume.sweep(folders)

        # Only the lock's holder unlinks it.
        assert [path.name for path in volume.traces.iterdir()] == [lock.name]
    finally:
        os.close(reader)

    hosted_retention._last_sweep = -float("inf")
    volume.lock.write_text(repr(time.time() - SWEEP_INTERVAL_SECONDS - 1))
    volume.sweep(folders)
    assert list(volume.traces.iterdir()) == []


def test_a_reports_derived_data_goes_before_its_folder(tmp_path, monkeypatch):
    """A removal cut short after the folder would leave what nothing leads back to."""
    report = _make_report(tmp_path, "report")
    order = []
    monkeypatch.setattr(
        report_removal, "remove_report_entries", lambda *args: order.append("cache")
    )
    monkeypatch.setattr(
        report_removal, "remove_cached_indexes", lambda paths: order.append("indexes")
    )
    monkeypatch.setattr(
        report_removal.shutil, "rmtree", lambda path: order.append("folder")
    )

    report_removal.remove_performance_report(report, {"APP_DATA_DIRECTORY": tmp_path})

    assert order == ["cache", "indexes", "folder"]


def test_a_sweep_whose_lock_cannot_be_opened_removes_nothing_and_does_not_raise(
    volume, tmp_path
):
    report = _make_report(volume.reports, _named(_RETENTION + 60))
    (tmp_path / "app").write_bytes(b"a file where the lock's folder should be")

    assert volume.sweep() == 0
    assert report.exists()


# --- Through the app ---


def _multipart(parts) -> bytes:
    chunks = [
        (
            f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
            f'filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + body
        + b"\r\n"
        for filename, body in parts
    ]
    chunks.append(f"--{_BOUNDARY}--\r\n".encode())
    return b"".join(chunks)


def _upload(client, kind, instance_id="tab"):
    response = client.post(
        f"/api/local/upload/{kind}",
        query_string={"instanceId": instance_id},
        data=_multipart(_UPLOADS[kind]),
        content_type=f"multipart/form-data; boundary={_BOUNDARY}",
    )
    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    return response


def _upload_directory(app, kind) -> Path:
    return (
        Path(app.config["LOCAL_DATA_DIRECTORY"]) / app.config[_DIRECTORY_SETTINGS[kind]]
    )


def _saved(app, kind) -> list:
    directory = _upload_directory(app, kind)
    return sorted(directory.iterdir()) if directory.exists() else []


def _upload_in_turn(client, app, kind, instance_id="tab") -> Path:
    """Upload once and return what it saved. Names carry the second they were saved,
    so the order of two uploads is read from the folder, not from their names."""
    before = set(_saved(app, kind))
    _upload(client, kind, instance_id)
    (saved,) = set(_saved(app, kind)) - before
    return saved


@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_an_upload_that_falls_off_the_sessions_list_is_removed(hosted_app, kind):
    hosted_app.config["SESSION_MAX_UPLOADED_REPORTS"] = 2
    client = hosted_app.test_client()

    first = _upload_in_turn(client, hosted_app, kind)
    index_beside = get_index_path(str(first))
    if kind == "npe":
        index_beside.write_bytes(b"index")
    second = _upload_in_turn(client, hosted_app, kind)
    assert first.exists(), "still on the list"
    third = _upload_in_turn(client, hosted_app, kind)

    assert not first.exists()
    assert not index_beside.exists()
    assert second.exists() and third.exists()


@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_an_upload_another_tab_still_has_open_is_kept(hosted_app, kind):
    hosted_app.config["SESSION_MAX_UPLOADED_REPORTS"] = 1
    client = hosted_app.test_client()

    open_elsewhere = _upload_in_turn(client, hosted_app, kind, instance_id="one")
    _upload_in_turn(client, hosted_app, kind, instance_id="two")

    assert open_elsewhere.exists()


def test_another_sessions_upload_is_not_removed_by_a_trim(hosted_app):
    hosted_app.config["SESSION_MAX_UPLOADED_REPORTS"] = 1
    theirs = _upload_in_turn(hosted_app.test_client(), hosted_app, "profiler", "theirs")
    client = hosted_app.test_client()

    _upload_in_turn(client, hosted_app, "profiler")
    _upload_in_turn(client, hosted_app, "profiler")

    assert theirs.exists()
    assert len(_saved(hosted_app, "profiler")) == 2


def test_a_list_over_the_cap_is_trimmed_and_its_dropped_uploads_removed(hosted_app):
    client = hosted_app.test_client()
    first = _upload_in_turn(client, hosted_app, "performance", "one")
    second = _upload_in_turn(client, hosted_app, "performance", "one")
    demo = _make_report(
        _upload_directory(hosted_app, "performance"), "BH_DEMO_SENTENCE_BERT"
    )
    plain = _make_report(_upload_directory(hosted_app, "performance"), "report")
    with client.session_transaction() as flask_session:
        flask_session["performance_paths"] = [
            demo.name,
            plain.name,
            "../profiler-reports",
            first.name,
            second.name,
        ]
    hosted_app.config["SESSION_MAX_UPLOADED_REPORTS"] = 1

    response = client.get("/api/performance", query_string={"instanceId": "one"})

    assert response.status_code == HTTPStatus.OK
    assert not first.exists()
    assert second.exists()
    assert demo.exists() and plain.exists()
    assert _upload_directory(hosted_app, "profiler").parent.exists()


@pytest.mark.parametrize(
    "error", [OperationalError("select", {}, Exception("locked")), OSError("gone")]
)
def test_an_upload_is_kept_when_the_instances_cannot_be_read(
    hosted_app, monkeypatch, error
):
    hosted_app.config["SESSION_MAX_UPLOADED_REPORTS"] = 1
    client = hosted_app.test_client()
    first = _upload_in_turn(client, hosted_app, "profiler")
    real_query = db.session.query
    asked = []

    def query(*entities):
        # Only the question retention asks; the upload's own queries go through.
        if entities == (InstanceTable.id,):
            asked.append(entities)
            raise error
        return real_query(*entities)

    monkeypatch.setattr(db.session, "query", query)

    second = _upload_in_turn(client, hosted_app, "profiler")

    assert asked and first.exists()
    listing = client.get("/api/profiler", query_string={"instanceId": "tab"})
    assert [row["path"] for row in listing.get_json()] == [second.name]


@pytest.mark.parametrize(
    "stored, reads",
    [
        pytest.param("{upload}", True, id="the-upload-itself"),
        pytest.param("{upload}/db.sqlite", True, id="a-file-in-it"),
        pytest.param("{upload}/nested/db.sqlite", True, id="a-file-below-it"),
        pytest.param("{resolved}/db.sqlite", True, id="by-its-resolved-path"),
        pytest.param("{upload}2/db.sqlite", False, id="a-longer-name"),
        pytest.param("{upload}_x", False, id="a-name-it-begins"),
        pytest.param("{parent}/db.sqlite", False, id="its-folder"),
        pytest.param("", False, id="nothing"),
    ],
)
def test_an_instance_reads_an_upload_it_stores_a_path_in(
    hosted_app, tmp_path, stored, reads
):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "linked").symlink_to(real)
    upload = tmp_path / "linked" / "1700000000_cafebabe_100%_report"
    upload.mkdir()
    path = stored.format(upload=upload, resolved=upload.resolve(), parent=upload.parent)
    with hosted_app.app_context():
        db.session.add(
            InstanceTable(instance_id="tab", active_report={}, profiler_path=path)
        )
        db.session.commit()

        assert any_instance_reads("profiler_path", upload) is reads
        assert any_instance_reads("performance_path", upload) is False


def test_a_session_entry_no_filesystem_could_hold_removes_nothing_and_is_answered(
    hosted_app,
):
    """The trim runs before every hosted request, so a slip here fails every page."""
    hosted_app.config["SESSION_MAX_UPLOADED_REPORTS"] = 1
    client = hosted_app.test_client()
    kept = _upload_in_turn(client, hosted_app, "profiler")
    with client.session_transaction() as flask_session:
        flask_session["profiler_paths"] = [
            "1700000000_cafebabe_a\0b",
            "/srv/1700000000_cafebabe_report",
            7,
            kept.name,
        ]

    response = client.get("/api/profiler", query_string={"instanceId": "tab"})

    assert response.status_code == HTTPStatus.OK, response.get_data(as_text=True)
    assert kept.exists()


def test_a_path_with_a_nul_in_it_counts_as_read(hosted_app, tmp_path):
    with hosted_app.app_context():
        assert any_instance_reads("profiler_path", tmp_path / "a\0b") is True


@pytest.mark.parametrize("kind", sorted(_UPLOADS))
def test_a_local_install_removes_nothing(local_app, kind):
    app = local_app
    app.config["SESSION_MAX_UPLOADED_REPORTS"] = 1
    app.config["HOSTED_UPLOAD_RETENTION_HOURS"] = 1
    client = app.test_client()
    directory = _upload_directory(app, kind)
    directory.mkdir(parents=True)
    aged = directory / _named(48 * _HOUR, "trace.json")
    if kind == "npe":
        aged.write_bytes(b"{}")
    else:
        _make_report(directory, aged.name)
    with client.session_transaction() as flask_session:
        for uploads in _UPLOAD_KINDS:
            flask_session[uploads.session_key] = [aged.name, "other"]

    _upload(client, kind)
    response = client.get("/api/profiler", query_string={"instanceId": "tab"})

    assert response.status_code == HTTPStatus.OK
    assert aged.exists()
    assert len(_saved(app, kind)) == 2


def test_a_local_delete_removes_a_memory_report(local_app):
    directory = _upload_directory(local_app, "profiler")
    report = _make_report(directory, "my-report")

    response = local_app.test_client().delete(
        "/api/profiler/my-report", query_string={"instanceId": "tab"}
    )

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert not report.exists()


def test_a_local_delete_removes_a_performance_report_and_what_was_derived_from_it(
    local_app,
):
    """Through the route, so the cache and index folders are the ones the app uses."""
    report = _upload_directory(local_app, "performance") / "my-report"
    traces = report / NPEQueries.NPE_FOLDER
    traces.mkdir(parents=True)
    (report / "ops_perf_results_2026.csv").write_text("op,perf\n", encoding="utf-8")
    trace = traces / "trace.json"
    trace.write_text("{}", encoding="utf-8")
    index = get_cached_index_path(trace, cached_index_directory(local_app.config))
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_bytes(b"index")
    cache = perf_report_cache.performance_report_cache_directory(local_app.config)
    key = f"{perf_report_cache.report_prefix(report.resolve())}-{'0' * 64}"
    perf_report_cache.write_entry(cache, key, b"{}", max_bytes=CACHE_BYTES)
    assert list(cache.glob(f"{key}*"))

    response = local_app.test_client().delete(
        "/api/performance/my-report", query_string={"instanceId": "tab"}
    )

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert not report.exists()
    assert not index.exists()
    assert list(cache.glob(f"{key}*")) == []


def _set_the_sweeps_clock(monkeypatch, now: float) -> None:
    """Have the next request sweep as if it were `now`, as a worker that has not swept
    and a deployment whose last sweep was long before. Only the sweep's clock moves."""
    monkeypatch.setattr(
        hosted_retention,
        "time",
        SimpleNamespace(time=lambda: now, monotonic=time.monotonic, sleep=time.sleep),
    )
    monkeypatch.setattr(hosted_retention, "_last_sweep", -float("inf"))
    monkeypatch.setattr(hosted_retention, "_read_last_sweep", lambda descriptor: None)


def _age_every_upload(monkeypatch, app) -> None:
    """Move the clock past the retention of everything saved so far, and sweep."""
    _set_the_sweeps_clock(
        monkeypatch,
        time.time() + app.config["HOSTED_UPLOAD_RETENTION_HOURS"] * _HOUR + 60,
    )


def test_a_hosted_request_sweeps_uploads_past_their_retention(hosted_app):
    hosted_app.config["HOSTED_UPLOAD_RETENTION_HOURS"] = 2
    directory = _upload_directory(hosted_app, "profiler")
    directory.mkdir(parents=True)
    aged = _make_report(directory, _named(2 * _HOUR + 60))
    recent = _make_report(directory, _named(2 * _HOUR - 60))
    demo = _make_report(directory, "WH_DEMO_n300-llama")
    spool = upload_spool_directory(hosted_app.config)
    spool.mkdir(parents=True, exist_ok=True)

    response = hosted_app.test_client().get(
        "/api/profiler", query_string={"instanceId": "tab"}
    )

    assert response.status_code == HTTPStatus.OK
    assert not aged.exists()
    assert recent.exists() and demo.exists() and spool.exists()
    assert [row["path"] for row in response.get_json()] == [demo.name]


def test_the_shipped_retention_keeps_an_upload_for_a_week(hosted_app, monkeypatch):
    hosted_app.config["HOSTED_UPLOAD_RETENTION_HOURS"] = 168
    client = hosted_app.test_client()
    saved = _upload_in_turn(client, hosted_app, "profiler")
    now = time.time()

    _set_the_sweeps_clock(monkeypatch, now + 7 * 86400 - 60)
    client.get("/api/profiler", query_string={"instanceId": "tab"})
    assert saved.exists()

    _set_the_sweeps_clock(monkeypatch, now + 7 * 86400 + 60)
    client.get("/api/profiler", query_string={"instanceId": "tab"})
    assert not saved.exists()


def test_a_swept_performance_report_takes_its_cached_reports_with_it(
    hosted_app, monkeypatch
):
    hosted_app.config["HOSTED_UPLOAD_RETENTION_HOURS"] = 1
    client = hosted_app.test_client()
    saved = _upload_in_turn(client, hosted_app, "performance")
    removed = []
    monkeypatch.setattr(
        "ttnn_visualizer.report_removal.remove_report_entries",
        lambda directory, report: removed.append(report),
    )
    _age_every_upload(monkeypatch, hosted_app)

    client.get("/api/performance", query_string={"instanceId": "tab"})

    assert not saved.exists()
    assert removed == [saved.resolve()]


def _instance_routes(app) -> list:
    """Every GET route that takes no more than an instance: what a tab left open on a
    swept upload goes on asking."""
    return sorted(
        rule.rule
        for rule in app.url_map.iter_rules()
        if "GET" in rule.methods
        and rule.rule.startswith("/api/")
        and not rule.arguments
    )


def test_a_tab_left_open_on_a_swept_upload_is_never_answered_with_a_500(
    hosted_app, monkeypatch
):
    hosted_app.config["HOSTED_UPLOAD_RETENTION_HOURS"] = 1
    client = hosted_app.test_client()
    for kind in _UPLOADS:
        _upload(client, kind)
    _age_every_upload(monkeypatch, hosted_app)

    listing = client.get("/api/profiler", query_string={"instanceId": "tab"})

    assert listing.get_json() == []
    assert [_saved(hosted_app, kind) for kind in _UPLOADS] == [[], [], []]
    statuses = {
        route: client.get(route, query_string={"instanceId": "tab"}).status_code
        for route in _instance_routes(hosted_app)
    }
    assert {
        route: status
        for route, status in statuses.items()
        if status >= HTTPStatus.INTERNAL_SERVER_ERROR
    } == {}
    # The reports' own routes say what happened.
    for route in (
        "/api/operations",
        "/api/tensors",
        "/api/performance/device-log",
        "/api/performance/device-log/raw",
        "/api/performance/perf-results",
        "/api/performance/perf-results/raw",
        "/api/performance/perf-results/report",
        "/api/npe",
    ):
        assert statuses[route] == HTTPStatus.NOT_FOUND, route
    gone = client.get(
        "/api/performance/perf-results", query_string={"instanceId": "tab"}
    )
    assert gone.get_json() == {"error": "Performance report not found."}


def test_a_visitor_whose_upload_was_swept_can_upload_again(hosted_app, monkeypatch):
    hosted_app.config["HOSTED_UPLOAD_RETENTION_HOURS"] = 1
    client = hosted_app.test_client()
    swept = _upload_in_turn(client, hosted_app, "profiler")
    _age_every_upload(monkeypatch, hosted_app)
    client.get("/api/profiler", query_string={"instanceId": "tab"})
    assert not swept.exists()

    again = _upload_in_turn(client, hosted_app, "profiler")

    listing = client.get("/api/profiler", query_string={"instanceId": "tab"})
    assert [row["path"] for row in listing.get_json()] == [again.name]


def test_an_upload_is_admitted_against_the_room_the_sweep_gives_back(
    hosted_app, monkeypatch
):
    """The sweep runs before the request, so before the upload's room is measured."""
    hosted_app.config["HOSTED_UPLOAD_RETENTION_HOURS"] = 1
    hosted_app.config["MIN_HOSTED_FREE_BYTES"] = 1 << 30
    directory = _upload_directory(hosted_app, "profiler")
    aged = _make_report(directory, _named(_HOUR + 60))

    def measure(path):
        # Full for as long as the aged upload is there.
        free_bytes = 0 if aged.exists() else 1 << 39
        return Volume(1 << 40, free_bytes, 10**9, 10**9, 4096)

    monkeypatch.setattr(hosted_uploads, "measure_volume", measure)

    saved = _upload_in_turn(hosted_app.test_client(), hosted_app, "profiler")

    assert not aged.exists()
    assert saved.exists()


def test_every_upload_kind_is_swept(hosted_app):
    """A kind added to `_UPLOAD_KINDS` is swept without more wiring; this holds the
    three there are to the folders their uploads land in."""
    with hosted_app.test_request_context():
        folders = [views._upload_folder(uploads) for uploads in _UPLOAD_KINDS]

    assert [folder.directory for folder in folders] == [
        _upload_directory(hosted_app, kind)
        for kind in ("profiler", "performance", "npe")
    ]
    assert [folder.is_folder for folder in folders] == [True, True, False]
    assert folders[0].demo_names == views.DEMO_PROFILER_DIRECTORY_NAMES
    assert folders[1].demo_names == views.DEMO_PERFORMANCE_DIRECTORY_NAMES


# --- A report that goes while a request is reading it ---


@pytest.fixture
def performance_report(hosted_app, tmp_path):
    """A performance report with both its files, open in the instance "tab"."""
    report = tmp_path / "perf"
    report.mkdir()
    write_device_log(report, MODERN_HEADER, MODERN_ROWS)
    (report / "ops_perf_results_2026.csv").write_text("op,perf\n", encoding="utf-8")
    with hosted_app.app_context():
        db.session.add(
            InstanceTable(
                instance_id="tab", active_report={}, performance_path=str(report)
            )
        )
        db.session.commit()
    return report


def _sweep_after(monkeypatch, owner, name: str, report: Path) -> None:
    """Have the report deleted, as a sweep in another worker would, as soon as
    `owner.name` has returned."""
    original = getattr(owner, name)

    def then_delete(*args, **kwargs):
        result = original(*args, **kwargs)
        shutil.rmtree(report, ignore_errors=True)
        return result

    monkeypatch.setattr(owner, name, then_delete)


_NOT_FOUND = {"error": "Performance report not found."}


@pytest.mark.parametrize(
    "route",
    [
        "/api/performance/perf-results",
        "/api/performance/perf-results/raw",
        "/api/performance/perf-results/report",
    ],
)
def test_a_results_file_swept_between_being_found_and_read_is_not_found(
    hosted_app, performance_report, monkeypatch, route
):
    _sweep_after(
        monkeypatch,
        csv_queries,
        "newest_ops_perf_file",
        performance_report,
    )

    response = hosted_app.test_client().get(route, query_string={"instanceId": "tab"})

    assert response.status_code == HTTPStatus.NOT_FOUND, response.get_data(as_text=True)
    assert response.get_json() == _NOT_FOUND


def test_a_results_file_swept_while_the_folder_is_listed_is_not_found(
    hosted_app, performance_report, monkeypatch
):
    def gone(path):
        raise FileNotFoundError(path)

    # What `max(..., key=os.path.getctime)` raises for a file listed and then removed.
    monkeypatch.setattr(csv_queries, "newest_ops_perf_file", gone)

    response = hosted_app.test_client().get(
        "/api/performance/perf-results", query_string={"instanceId": "tab"}
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.get_data(as_text=True)
    assert response.get_json() == _NOT_FOUND


def test_a_device_log_swept_between_its_two_reads_is_not_found(
    hosted_app, performance_report, monkeypatch
):
    """The zone route reads the header, then opens the log again for its rows."""
    _sweep_after(
        monkeypatch, csv_queries.LocalCSVQueryRunner, "__enter__", performance_report
    )

    response = hosted_app.test_client().get(
        "/api/performance/device-log/zone/BRISC-FW", query_string={"instanceId": "tab"}
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.get_data(as_text=True)
    assert response.get_json() == _NOT_FOUND


def test_a_device_log_swept_before_a_pass_over_its_zones_is_not_found(
    hosted_app, performance_report
):
    with hosted_app.app_context():
        instance = InstanceTable.query.filter_by(instance_id="tab").one().to_pydantic()
    with csv_queries.DeviceLogProfilerQueries(instance, stream=True) as log:
        shutil.rmtree(performance_report)

        with pytest.raises(PerformanceReportFilesNotFoundException):
            list(log._zone_chunks(["zone name"]))


def test_a_device_log_swept_before_its_first_line_is_read_is_not_found(
    hosted_app, performance_report, monkeypatch
):
    found = csv_queries.DeviceLogProfilerQueries.device_log_in

    def then_delete(performance_path):
        path = found(performance_path)
        shutil.rmtree(performance_report)
        return path

    monkeypatch.setattr(
        csv_queries.DeviceLogProfilerQueries,
        "device_log_in",
        staticmethod(then_delete),
    )

    response = hosted_app.test_client().get(
        "/api/performance/device-log/meta", query_string={"instanceId": "tab"}
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.get_data(as_text=True)
    assert response.get_json() == _NOT_FOUND


def test_a_results_file_swept_once_its_report_is_asked_for_is_not_found(
    hosted_app, performance_report, monkeypatch
):
    """After `report_source` has found and stat'ed it. The route as a whole; the
    build's own opens, here and in a child, are held to it below."""
    found = csv_queries.OpsPerformanceReportQueries.report_source

    def then_delete(instance):
        source = found(instance)
        shutil.rmtree(performance_report)
        return source

    monkeypatch.setattr(
        csv_queries.OpsPerformanceReportQueries,
        "report_source",
        staticmethod(then_delete),
    )

    response = hosted_app.test_client().get(
        "/api/performance/perf-results/report", query_string={"instanceId": "tab"}
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.get_data(as_text=True)
    assert response.get_json() == _NOT_FOUND


@pytest.mark.parametrize(
    "read",
    [
        lambda source: csv_queries._generate_performance_report(
            source, csv_queries.LINKED_VIEW_OPTIONS
        ),
        lambda source: csv_queries.signposts_record(source, tracing_mode=False),
    ],
    ids=["report", "signposts"],
)
def test_a_results_file_gone_before_it_is_opened_is_not_found(tmp_path, read):
    csv = tmp_path / "ops_perf_results_2026.csv"
    csv.write_text("op,perf\n", encoding="utf-8")
    source = FileSource.at(csv)
    csv.unlink()

    with pytest.raises(PerformanceReportFilesNotFoundException):
        read(source)


def test_a_results_file_swept_while_its_report_is_built_is_not_found(
    tmp_path, monkeypatch
):
    """Removed with the file open, it first reads as changed, which is a 422."""
    csv = tmp_path / "ops_perf_results_2026.csv"
    csv.write_text("op,perf\n", encoding="utf-8")
    source = FileSource.at(csv)

    def swept_mid_read(csv_file, options):
        csv.unlink()
        return {}

    monkeypatch.setattr(
        csv_queries.OpsPerformanceReportQueries,
        "_generate_report_uncached",
        staticmethod(swept_mid_read),
    )

    with pytest.raises(PerformanceReportFilesNotFoundException):
        csv_queries._generate_performance_report(
            source, csv_queries.LINKED_VIEW_OPTIONS
        )


def test_a_results_file_rewritten_while_its_report_is_built_still_says_so(
    tmp_path, monkeypatch
):
    csv = tmp_path / "ops_perf_results_2026.csv"
    csv.write_text("op,perf\n", encoding="utf-8")
    source = FileSource.at(csv)

    def rewritten_mid_read(csv_file, options):
        csv.write_text("op,perf,more\n", encoding="utf-8")
        return {}

    monkeypatch.setattr(
        csv_queries.OpsPerformanceReportQueries,
        "_generate_report_uncached",
        staticmethod(rewritten_mid_read),
    )

    with pytest.raises(PerformanceSourceChanged):
        csv_queries._generate_performance_report(
            source, csv_queries.LINKED_VIEW_OPTIONS
        )


def test_a_build_child_whose_results_file_went_answers_not_found(tmp_path):
    csv = tmp_path / "ops_perf_results_2026.csv"
    csv.write_text("op,perf\n", encoding="utf-8")
    source = FileSource.at(csv)
    csv.unlink()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    options = csv_queries.linked_view_options(str(tmp_path))
    key = perf_report_cache.entry_key(source, options)
    args = SimpleNamespace(
        source=orjson.dumps(dataclasses.asdict(source)),
        options=orjson.dumps(dataclasses.asdict(options)),
        cache_directory=tmp_path / "cache",
        cache_max_bytes=CACHE_BYTES,
        key=key,
        workspace=workspace,
    )

    assert perf_report_builder._build(args) == 0
    with pytest.raises(PerformanceReportFilesNotFoundException):
        perf_report_builder._child_report(source, key, options, workspace, 0)


def test_a_memory_report_swept_before_its_database_is_opened_is_not_found(
    hosted_app, tmp_path, monkeypatch
):
    report = tmp_path / "memory"
    report.mkdir()
    database = report / "db.sqlite"
    sqlite3.connect(database).close()
    with hosted_app.app_context():
        db.session.add(
            InstanceTable(
                instance_id="tab", active_report={}, profiler_path=str(database)
            )
        )
        db.session.commit()
    real_open = queries.read_only_connection

    def swept_then_opened(path, **kwargs):
        shutil.rmtree(report)
        return real_open(path, **kwargs)

    monkeypatch.setattr(queries, "read_only_connection", swept_then_opened)

    response = hosted_app.test_client().get(
        "/api/operations", query_string={"instanceId": "tab"}
    )

    assert response.status_code == HTTPStatus.NOT_FOUND, response.get_data(as_text=True)
    assert "Memory report database not found." in response.get_data(as_text=True)
