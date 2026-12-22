# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import dataclasses
import logging
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import orjson
import pytest
import zstd
from ttnn_visualizer import file_locks, perf_report_cache
from ttnn_visualizer.csv_queries import (
    LINKED_VIEW_OPTIONS,
    REPORT_ROW_ID_OFFSET,
    DegradedPerformanceReport,
    OpsPerformanceReportQueries,
)
from ttnn_visualizer.exceptions import (
    DataFormatError,
    PerformanceSourceChanged,
    PerfReportExit,
)
from ttnn_visualizer.extensions import db
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.models import Instance, InstanceTable
from ttnn_visualizer.tests.fixture_settings import CACHE_BYTES

# Kernels before multigrain timestamps (Linux 6.13) stamp ctime from the coarse
# clock, which ticks every 1-4 ms; waiting past this guarantees a new ctime.
COARSE_CLOCK_MARGIN_NS = 10_000_000


def _performance_source(tmp_path: Path, folder: str = "report"):
    performance_path = tmp_path / folder
    performance_path.mkdir()
    source_path = performance_path / "ops_perf_results.csv"
    source_path.write_text("OP TYPE,OP CODE\ntt_dnn_device,Matmul\n")
    instance = Instance(
        instance_id=f"instance-{folder}", performance_path=str(performance_path)
    )
    return instance, source_path


@pytest.fixture
def cache_directory(tmp_path):
    return tmp_path / "report-cache"


def _report_json(cache_directory, instance, max_bytes=CACHE_BYTES, **options):
    """The report as the route builds and stores it, decoded as it is for a client
    that accepts neither zstd nor gzip (see `perf_report_response`)."""

    def _frame():
        return OpsPerformanceReportQueries.generate_report_frame(
            instance, cache_directory, max_bytes=max_bytes, **options
        )

    return perf_report_cache.decoded_report(_frame(), cache_directory, _frame)[1]


def _entries(cache_directory):
    if not cache_directory.exists():
        return []
    return sorted(cache_directory.glob(f"*{perf_report_cache.ENTRY_SUFFIX}"))


def _capture_uncached_generations(monkeypatch):
    calls = []

    def _fake_generate(cls, raw_csv, options):
        calls.append((raw_csv, options))
        return {
            "report": [{"op_code": options.group_by or "default"}],
            "stacked_report": [],
            "signposts": [],
        }

    monkeypatch.setattr(
        OpsPerformanceReportQueries,
        "_generate_report_uncached",
        classmethod(_fake_generate),
    )
    return calls


def test_identical_source_and_options_generate_once(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)

    first = _report_json(cache_directory, instance)
    second = _report_json(cache_directory, instance)

    assert first == second
    assert orjson.loads(first) == {
        "report": [{"op_code": "default"}],
        "stacked_report": [],
        "signposts": [],
    }
    assert len(calls) == 1
    assert len(_entries(cache_directory)) == 1


def test_the_dict_report_is_never_cached(tmp_path, monkeypatch):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)

    OpsPerformanceReportQueries.generate_report(instance)
    OpsPerformanceReportQueries.generate_report(instance)

    assert len(calls) == 2


def test_the_dict_report_does_not_fill_the_json_cache(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)

    OpsPerformanceReportQueries.generate_report(instance)
    _report_json(cache_directory, instance)
    _report_json(cache_directory, instance)

    assert len(calls) == 2


def test_explicit_defaults_share_the_omitted_defaults_entry(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)

    _report_json(cache_directory, instance)
    _report_json(
        cache_directory,
        instance,
        start_signpost=None,
        end_signpost=None,
        print_signposts=True,
        hide_host_ops=False,
        merge_devices=True,
        tracing_mode=False,
        group_by=None,
        no_stacked_report=False,
        detail_columns=False,
    )

    assert len(calls) == 1


@pytest.mark.parametrize(
    "option, value",
    [
        ("start_signpost", "start"),
        ("end_signpost", "end"),
        ("print_signposts", False),
        ("hide_host_ops", True),
        ("merge_devices", False),
        ("tracing_mode", True),
        ("group_by", "memory"),
        ("no_stacked_report", True),
        ("detail_columns", True),
    ],
)
def test_every_generation_option_participates_in_the_key(
    cache_directory, option, value, tmp_path, monkeypatch
):
    instance, source_path = _performance_source(tmp_path)
    # Named, so a range is honoured: one on a report without signposts is keyed alike.
    source_path.write_text(
        "OP TYPE,OP CODE\nsignpost,start\ntt_dnn_device,Matmul\nsignpost,end\n"
    )
    calls = _capture_uncached_generations(monkeypatch)

    _report_json(cache_directory, instance)
    _report_json(cache_directory, instance, **{option: value})

    assert len(calls) == 2
    assert getattr(calls[1][1], option) == value


def test_a_different_source_path_generates_again(
    cache_directory, tmp_path, monkeypatch
):
    first_instance, _ = _performance_source(tmp_path, "first")
    second_instance, _ = _performance_source(tmp_path, "second")
    calls = _capture_uncached_generations(monkeypatch)

    _report_json(cache_directory, first_instance)
    _report_json(cache_directory, second_instance)

    assert len(calls) == 2


def test_a_new_source_mtime_generates_again(cache_directory, tmp_path, monkeypatch):
    instance, source_path = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    original_stat = source_path.stat()

    _report_json(cache_directory, instance)
    newer_ns = original_stat.st_mtime_ns + 1_000_000_000
    os.utime(source_path, ns=(newer_ns, newer_ns))
    _report_json(cache_directory, instance)

    assert len(calls) == 2


def test_a_new_source_size_generates_again(cache_directory, tmp_path, monkeypatch):
    instance, source_path = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    original_stat = source_path.stat()

    _report_json(cache_directory, instance)
    source_path.write_text(source_path.read_text() + "tt_dnn_device,Add\n")
    os.utime(
        source_path,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )
    _report_json(cache_directory, instance)

    assert len(calls) == 2


class _StatWithOverride:
    def __init__(self, real, overrides):
        self._real = real
        self._overrides = overrides

    def __getattr__(self, name):
        return self._overrides.get(name, getattr(self._real, name))


@pytest.mark.parametrize("field", ["st_mtime_ns", "st_ctime_ns", "st_ino", "st_size"])
def test_each_source_stat_field_participates_in_the_key(
    cache_directory, field, tmp_path, monkeypatch
):
    instance, source_path = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    resolved_source = source_path.resolve()
    real_stat = Path.stat
    overrides = {}

    def _stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if path == resolved_source:
            return _StatWithOverride(result, overrides)
        return result

    real_fstat = os.fstat
    source_inode = real_stat(resolved_source).st_ino

    def _fstat(descriptor):
        # The build checks the open file is still `source`, so it sees the same.
        result = real_fstat(descriptor)
        if result.st_ino == source_inode:
            return _StatWithOverride(result, overrides)
        return result

    monkeypatch.setattr(Path, "stat", _stat)
    monkeypatch.setattr(os, "fstat", _fstat)

    _report_json(cache_directory, instance)
    overrides[field] = getattr(real_stat(resolved_source), field) + 1
    _report_json(cache_directory, instance)

    assert len(calls) == 2


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="st_ctime is the creation time on Windows, so a rewrite does not change it",
)
def test_same_size_rewrite_with_preserved_mtime_generates_again(
    cache_directory, tmp_path, monkeypatch
):
    instance, source_path = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    original_stat = source_path.stat()

    _report_json(cache_directory, instance)
    while time.time_ns() < original_stat.st_ctime_ns + COARSE_CLOCK_MARGIN_NS:
        time.sleep(0.001)
    source_path.write_text("OP TYPE,OP CODE\ntt_dnn_device,Conv2d\n")
    os.utime(
        source_path,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )
    _report_json(cache_directory, instance)

    rewritten_stat = source_path.stat()
    assert rewritten_stat.st_size == original_stat.st_size
    assert rewritten_stat.st_ctime_ns != original_stat.st_ctime_ns
    assert len(calls) == 2


def test_entries_are_evicted_by_bytes_least_recently_used_first(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance, group_by="group-0")
    (group_0_entry,) = _entries(cache_directory)
    # Room for two entries, each its frame and gzip body, not three.
    entry_bytes = _stored_bytes(cache_directory)
    budget = entry_bytes * 2 + entry_bytes // 2
    _age_entry(group_0_entry, seconds=20)
    _report_json(cache_directory, instance, group_by="group-1", max_bytes=budget)
    (group_1_entry,) = set(_entries(cache_directory)) - {group_0_entry}
    _age_entry(group_1_entry, seconds=10)
    # A hit makes group-0 the most recently used, so group-1 goes first.
    _report_json(cache_directory, instance, group_by="group-0", max_bytes=budget)
    _report_json(cache_directory, instance, group_by="group-2", max_bytes=budget)

    assert len(calls) == 3
    assert len(_entries(cache_directory)) == 2
    # Each gzip body went with its frame.
    assert {_gzip_body_of(entry) for entry in _entries(cache_directory)} == set(
        cache_directory.glob(f"*{perf_report_cache.GZIP_SUFFIX}")
    )
    _report_json(cache_directory, instance, group_by="group-0", max_bytes=budget)
    _report_json(cache_directory, instance, group_by="group-1", max_bytes=budget)
    assert [options.group_by for _, options in calls] == [
        "group-0",
        "group-1",
        "group-2",
        "group-1",
    ]


def _age(path, seconds):
    """Back-date `path`, since entries written within one clock tick would tie."""
    earlier = time.time() - seconds
    os.utime(path, (earlier, earlier))


def _age_entry(entry, seconds):
    """Back-date an entry's frame and the gzip body stored beside it."""
    _age(entry, seconds)
    _age(_gzip_body_of(entry), seconds)


def _gzip_body_of(entry):
    key = entry.name.removesuffix(perf_report_cache.ENTRY_SUFFIX)
    return entry.with_name(f"{key}{perf_report_cache.GZIP_SUFFIX}")


def _stored_bytes(cache_directory):
    """What the cache budget counts: entries' frames and gzip bodies, not locks."""
    return sum(
        path.stat().st_size
        for path in cache_directory.iterdir()
        if path.name.endswith(
            (perf_report_cache.ENTRY_SUFFIX, perf_report_cache.GZIP_SUFFIX)
        )
    )


def test_failed_generation_is_retried(cache_directory, tmp_path, monkeypatch):
    instance, _ = _performance_source(tmp_path)
    calls = []

    def _fail_once(cls, csv_file, options):
        calls.append(options)
        if len(calls) == 1:
            raise RuntimeError("generation failed")
        return {"report": [], "stacked_report": [], "signposts": []}

    monkeypatch.setattr(
        OpsPerformanceReportQueries,
        "_generate_report_uncached",
        classmethod(_fail_once),
    )

    with pytest.raises(RuntimeError, match="generation failed"):
        _report_json(cache_directory, instance)
    assert _entries(cache_directory) == []

    assert orjson.loads(_report_json(cache_directory, instance)) == {
        "report": [],
        "stacked_report": [],
        "signposts": [],
    }
    assert len(calls) == 2


def _swallow_one_generation_failure(monkeypatch):
    """The next generation succeeds with an error swallowed, so it is degraded.

    Returns the list tt-perf-report's calls are appended to, one per build."""
    builds = []
    failures = iter([OSError(24, "Too many open files")])
    real_read_raw_cells = OpsPerformanceReportQueries.read_raw_cells

    def _read_raw_cells_failing_once(csv_file, kept_indexes, columns_for):
        failure = next(failures, None)
        if failure is not None:
            raise failure
        return real_read_raw_cells(csv_file, kept_indexes, columns_for)

    def _write_one_row_perf_report(*args):
        # args[8] is the output CSV path tt-perf-report would fill. A row, so the
        # degraded report cannot match an empty one by accident.
        builds.append(args[8])
        Path(args[8]).write_text(f"ID,OP Code\n{REPORT_ROW_ID_OFFSET},Matmul\n")

    monkeypatch.setattr(
        OpsPerformanceReportQueries,
        "read_raw_cells",
        staticmethod(_read_raw_cells_failing_once),
    )
    monkeypatch.setattr(
        "ttnn_visualizer.csv_queries.perf_report.generate_perf_report",
        _write_one_row_perf_report,
    )
    return builds


def _as_degraded(healthy):
    """`healthy` as the degraded run reads it: the swallowed failure leaves no raw
    CSV rows, so nothing fills in each row's op type."""
    assert len(healthy["report"]) == 1
    return {
        **healthy,
        "report": [{**row, "op_type": None} for row in healthy["report"]],
    }


def test_a_swallowed_generation_failure_is_not_cached(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    builds = _swallow_one_generation_failure(monkeypatch)

    first = _report_json(cache_directory, instance)
    assert _entries(cache_directory) == []
    second = _report_json(cache_directory, instance)
    third = _report_json(cache_directory, instance)

    assert len(builds) == 2
    assert first != second
    assert second == third
    healthy = orjson.loads(second)
    assert healthy["report"][0]["op_type"] == "tt_dnn_device"
    assert orjson.loads(first) == _as_degraded(healthy)


def test_a_degraded_dict_report_is_returned_rather_than_raised(tmp_path, monkeypatch):
    instance, _ = _performance_source(tmp_path)
    _swallow_one_generation_failure(monkeypatch)

    degraded = OpsPerformanceReportQueries.generate_report(instance)
    healthy = OpsPerformanceReportQueries.generate_report(instance)

    assert healthy["report"][0]["op_type"] == "tt_dnn_device"
    assert degraded == _as_degraded(healthy)


def _rewrite_in_place_during_build(monkeypatch, source_path, outcome):
    """A build that sees the CSV rewritten in place, as a profiler rerun does."""

    def _build(cls, csv_file, options):
        source_path.write_text("OP TYPE,OP CODE\ntt_dnn_device,Conv2d,extra\n")
        return outcome()

    monkeypatch.setattr(
        OpsPerformanceReportQueries, "_generate_report_uncached", classmethod(_build)
    )


def _healthy():
    return {"report": [], "stacked_report": [], "signposts": []}


def _degraded():
    raise DegradedPerformanceReport(_healthy())


def _unreadable():
    """What a read meeting the rewrite part-way can make of it."""
    raise DataFormatError("the performance CSV could not be read: line contains NUL")


def _exited():
    """What tt-perf-report can make of it."""
    raise PerfReportExit(1)


@pytest.mark.parametrize("outcome", [_healthy, _degraded, _unreadable, _exited])
def test_a_csv_rewritten_during_the_build_is_refused(
    cache_directory, outcome, tmp_path, monkeypatch
):
    instance, source_path = _performance_source(tmp_path)
    _rewrite_in_place_during_build(monkeypatch, source_path, outcome)

    with pytest.raises(PerformanceSourceChanged, match="ops_perf_results.csv"):
        _report_json(cache_directory, instance)
    assert _entries(cache_directory) == []


def test_a_csv_rewritten_between_its_stat_and_open_is_refused(
    cache_directory, tmp_path, monkeypatch
):
    instance, source_path = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    source = OpsPerformanceReportQueries.report_source(instance)
    source_path.write_text("OP TYPE,OP CODE\ntt_dnn_device,Conv2d,extra\n")
    monkeypatch.setattr(
        OpsPerformanceReportQueries, "report_source", staticmethod(lambda _: source)
    )

    with pytest.raises(PerformanceSourceChanged):
        _report_json(cache_directory, instance)
    assert calls == []
    assert _entries(cache_directory) == []


PINNED_BUILDS = {
    "strict": lambda cache_directory, instance, source: (
        OpsPerformanceReportQueries.generate_report_strict(instance, source=source)
    ),
    "json": lambda cache_directory, instance, source: (
        OpsPerformanceReportQueries.generate_report_json(instance, source=source)
    ),
    "frame": lambda cache_directory, instance, source: _report_json(
        cache_directory, instance, source=source
    ),
}


@pytest.mark.parametrize("build", PINNED_BUILDS)
def test_a_pinned_csv_rewritten_since_is_refused(
    build, cache_directory, tmp_path, monkeypatch
):
    instance, source_path = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    pinned = OpsPerformanceReportQueries.report_source(instance)
    source_path.write_text("OP TYPE,OP CODE\ntt_dnn_device,Conv2d,extra\n")

    with pytest.raises(PerformanceSourceChanged):
        PINNED_BUILDS[build](cache_directory, instance, pinned)
    assert calls == []
    assert _entries(cache_directory) == []


def test_a_strict_report_of_no_pin_or_an_unchanged_one_is_the_report(
    tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    unchanged = OpsPerformanceReportQueries.report_source(instance)

    report = OpsPerformanceReportQueries.generate_report(instance)
    unpinned = OpsPerformanceReportQueries.generate_report_strict(instance, source=None)
    pinned = OpsPerformanceReportQueries.generate_report_strict(
        instance, source=unchanged
    )

    assert unpinned == report
    assert pinned == report
    assert len({options for _, options in calls}) == 1


def test_an_entry_key_is_of_the_pinned_csv(tmp_path):
    instance, source_path = _performance_source(tmp_path)
    pinned = OpsPerformanceReportQueries.report_source(instance)
    key = OpsPerformanceReportQueries.report_entry_key(instance)
    source_path.write_text("OP TYPE,OP CODE\ntt_dnn_device,Conv2d,extra\n")

    assert OpsPerformanceReportQueries.report_entry_key(instance, source=pinned) == key
    assert OpsPerformanceReportQueries.report_entry_key(instance) != key


def test_an_entry_outlives_the_process_that_wrote_it(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    written = _report_json(cache_directory, instance)

    # A restarted worker holds no state of its own, only the directory.
    assert _report_json(cache_directory, instance) == written
    assert len(calls) == 1


@pytest.mark.parametrize("code", ["visualizer", "tt_perf_report", "source"])
def test_other_code_reads_no_older_entry(code, cache_directory, tmp_path, monkeypatch):
    """Another release, or another checkout of the same one."""
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance)

    monkeypatch.setitem(perf_report_cache._BUILDING_CODE, code, "other")
    _report_json(cache_directory, instance)

    assert len(calls) == 2


def test_a_new_format_version_reads_no_older_entry(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance)

    monkeypatch.setattr(
        perf_report_cache,
        "CACHE_FORMAT_VERSION",
        perf_report_cache.CACHE_FORMAT_VERSION + 1,
    )
    _report_json(cache_directory, instance)

    assert len(calls) == 2


def test_an_upgrade_on_disk_does_not_rename_the_running_code(
    cache_directory, tmp_path, monkeypatch
):
    """`pip install -U` under a running server must not let its old code write
    entries the upgraded server would then read."""
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance)

    monkeypatch.setattr(perf_report_cache, "get_application_version", lambda: "999.0.0")
    monkeypatch.setattr(perf_report_cache, "distribution_version", lambda _: "9.9.9")
    perf_report_cache.tt_perf_report_version.cache_clear()
    try:
        _report_json(cache_directory, instance)
    finally:
        perf_report_cache.tt_perf_report_version.cache_clear()

    assert len(calls) == 1


def test_the_source_digest_is_the_one_read_at_import():
    digest = perf_report_cache._source_digest()

    assert digest is not None
    assert digest == perf_report_cache._BUILDING_CODE["source"]


def test_a_damaged_entry_is_rebuilt_and_replaced(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    written = _report_json(cache_directory, instance)
    (entry,) = _entries(cache_directory)
    entry.write_bytes(b"not a zstd frame")

    assert _report_json(cache_directory, instance) == written
    assert len(calls) == 2
    assert zstd.uncompress(entry.read_bytes()) == written


def test_an_unwritable_cache_directory_still_serves_the_report(
    tmp_path, monkeypatch, caplog
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    # A file where the directory should be, so it can never be created.
    blocked = tmp_path / "blocked"
    blocked.write_text("")

    first = _report_json(blocked, instance)
    second = _report_json(blocked, instance)

    assert first == second
    assert orjson.loads(first)["report"] == [{"op_code": "default"}]
    assert len(calls) == 2
    assert "Could not store performance report cache entry" in caplog.text


def test_generate_report_json_never_caches(tmp_path, monkeypatch):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)

    OpsPerformanceReportQueries.generate_report_json(instance)
    OpsPerformanceReportQueries.generate_report_json(instance)

    assert len(calls) == 2


def test_a_stale_temporary_file_is_swept_with_evictions(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    cache_directory.mkdir()
    stale = cache_directory / "left-by-a-killed-worker.json.zst.abc.tmp"
    fresh = cache_directory / "being-written.json.zst.def.tmp"
    stale.write_bytes(b"partial")
    fresh.write_bytes(b"partial")
    _age(stale, seconds=perf_report_cache.STALE_TEMPORARY_SECONDS + 60)

    _report_json(cache_directory, instance)

    assert not stale.exists()
    assert fresh.exists()


def test_a_stale_failure_record_is_swept_and_a_fresh_one_kept(
    cache_directory, tmp_path, monkeypatch
):
    """Nothing still waits on a build that failed an hour ago. #2651"""
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    perf_report_cache.write_failure(cache_directory, "stale", "build_failed", "hung")
    perf_report_cache.write_failure(cache_directory, "fresh", "build_failed", "hung")
    _age(
        cache_directory / f"stale{perf_report_cache.FAILURE_SUFFIX}",
        seconds=perf_report_cache.FAILURE_RECORD_SECONDS + 60,
    )

    _report_json(cache_directory, instance)

    assert perf_report_cache.read_failure(cache_directory, "stale") is None
    assert perf_report_cache.read_failure(cache_directory, "fresh") is not None


def test_writing_a_failure_sweeps_expired_records_at_most_once_an_interval(
    cache_directory, monkeypatch
):
    """Failures alone, with no report ever stored, can't pile records up. #2651"""
    monkeypatch.setattr(perf_report_cache, "_last_failure_sweep", -float("inf"))

    _expired_failure(cache_directory, "first")
    perf_report_cache.write_failure(cache_directory, "second", "data_format", "bad")
    assert perf_report_cache.read_failure(cache_directory, "first") is not None

    monkeypatch.setattr(perf_report_cache, "_last_failure_sweep", -float("inf"))
    perf_report_cache.write_failure(cache_directory, "third", "data_format", "bad")
    assert perf_report_cache.read_failure(cache_directory, "first") is None
    assert perf_report_cache.read_failure(cache_directory, "second") is not None

    # Within the interval, a new expired record waits for the next sweep.
    _expired_failure(cache_directory, "fourth")
    perf_report_cache.write_failure(cache_directory, "fifth", "data_format", "bad")
    assert perf_report_cache.read_failure(cache_directory, "fourth") is not None


def test_a_failure_sweep_removes_only_expired_records(cache_directory, monkeypatch):
    """Not entries, gzip bodies, build locks or the size ledger, however old: a lock
    file removed lets another worker lock a new inode at the same path."""
    monkeypatch.setattr(perf_report_cache, "_last_failure_sweep", 0.0)
    _expired_failure(cache_directory, "expired")
    kept = [
        cache_directory / f"old{perf_report_cache.ENTRY_SUFFIX}",
        cache_directory / f"old{perf_report_cache.GZIP_SUFFIX}",
        cache_directory / "build-00.lock",
        cache_directory / perf_report_cache.SIZE_LEDGER_NAME,
    ]
    for path in kept:
        path.write_bytes(b"x")
        _age(path, seconds=perf_report_cache.STALE_TEMPORARY_SECONDS + 60)

    monkeypatch.setattr(perf_report_cache, "_last_failure_sweep", -float("inf"))
    perf_report_cache.write_failure(cache_directory, "new", "data_format", "bad")

    assert perf_report_cache.read_failure(cache_directory, "expired") is None
    assert perf_report_cache.read_failure(cache_directory, "new") is not None
    assert all(path.exists() for path in kept)


def test_a_failure_sweep_removes_at_most_its_cap(cache_directory, monkeypatch):
    """A backlog goes over several sweeps, never in one long pass, and the cap
    counts only the records removed: live ones, more than the cap, never hide the
    expired ones from a sweep."""
    monkeypatch.setattr(perf_report_cache, "_last_failure_sweep", 0.0)
    monkeypatch.setattr(perf_report_cache, "MAX_FAILURE_RECORDS_SWEPT", 2)
    expired = [f"expired-{index}" for index in range(5)]
    live = [f"live-{index}" for index in range(6)]
    for key in expired:
        _expired_failure(cache_directory, key)
    for key in live:
        perf_report_cache.write_failure(cache_directory, key, "data_format", "bad")

    def _remaining(keys):
        return [
            key
            for key in keys
            if perf_report_cache.read_failure(cache_directory, key) is not None
        ]

    left = []
    for _ in range(3):
        monkeypatch.setattr(perf_report_cache, "_last_failure_sweep", -float("inf"))
        perf_report_cache.write_failure(cache_directory, "new", "data_format", "bad")
        left.append(len(_remaining(expired)))

    assert left == [3, 1, 0]
    assert _remaining(live) == live


def _expired_failure(cache_directory, key):
    perf_report_cache.write_failure(cache_directory, key, "data_format", "bad")
    _age(
        cache_directory / f"{key}{perf_report_cache.FAILURE_SUFFIX}",
        seconds=perf_report_cache.FAILURE_RECORD_SECONDS + 60,
    )


def test_a_failure_record_round_trips(cache_directory):
    before_ns = time.time_ns()
    perf_report_cache.write_failure(cache_directory, "key", "data_format", "bad CSV")

    record = perf_report_cache.read_failure(cache_directory, "key")

    assert (record.kind, record.message) == ("data_format", "bad CSV")
    assert before_ns <= record.failed_ns <= time.time_ns()
    perf_report_cache.clear_failure(cache_directory, "key")
    assert perf_report_cache.read_failure(cache_directory, "key") is None


@pytest.mark.parametrize(
    "contents",
    [
        b"not json",
        b'{"kind": "data_format", "message": "bad CSV"}',
        b'{"kind": "data_format", "message": 1, "failed_ns": 1}',
        b"[]",
    ],
)
def test_an_unreadable_failure_record_is_none(cache_directory, contents):
    cache_directory.mkdir()
    (cache_directory / f"key{perf_report_cache.FAILURE_SUFFIX}").write_bytes(contents)

    assert perf_report_cache.read_failure(cache_directory, "key") is None


def test_a_failure_record_that_cannot_be_written_is_logged(
    cache_directory, monkeypatch, caplog
):
    def _disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(perf_report_cache.tempfile, "mkstemp", _disk_full)
    perf_report_cache.write_failure(cache_directory, "key", "build_failed", "hung")

    assert perf_report_cache.read_failure(cache_directory, "key") is None
    assert "Could not record the failed build of key" in caplog.text


def test_a_build_lock_is_never_swept(cache_directory, tmp_path, monkeypatch):
    """Removing one a worker is about to lock would let another lock a new inode
    at the same path."""
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    cache_directory.mkdir()
    idle = cache_directory / "build-00.lock"
    idle.touch()
    _age(idle, seconds=perf_report_cache.STALE_TEMPORARY_SECONDS + 60)

    _report_json(cache_directory, instance)

    assert idle.exists()


def test_a_stale_temporary_file_is_swept_even_when_the_write_fails(
    cache_directory, tmp_path, monkeypatch
):
    """A killed worker's temporary file that filled the disk must not block every
    later write, and so its own removal."""
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    cache_directory.mkdir()
    stale = cache_directory / "left-by-a-killed-worker.json.zst.abc.tmp"
    stale.write_bytes(b"partial")
    _age(stale, seconds=perf_report_cache.STALE_TEMPORARY_SECONDS + 60)

    def _disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(perf_report_cache.tempfile, "mkstemp", _disk_full)
    _report_json(cache_directory, instance)

    assert not stale.exists()


def test_a_failed_swap_leaves_no_entry_and_no_temporary_file(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)

    def _failed_swap(self, target):
        raise OSError("swap failed")

    monkeypatch.setattr(Path, "replace", _failed_swap)
    report = _report_json(cache_directory, instance)

    assert orjson.loads(report)["report"] == [{"op_code": "default"}]
    # At most the build's lock, which stays for the next build (none without fcntl).
    assert {path.suffix for path in cache_directory.iterdir()} <= {".lock"}


def test_a_frame_over_the_whole_budget_is_served_but_never_stored(
    cache_directory, tmp_path, monkeypatch, caplog
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance, group_by="small")
    (kept,) = _entries(cache_directory)
    budget = kept.stat().st_size

    _report_json(
        cache_directory, instance, group_by="a much larger report", max_bytes=budget
    )

    assert _entries(cache_directory) == [kept]
    assert "Not storing performance report cache entry" in caplog.text
    _report_json(cache_directory, instance, group_by="small", max_bytes=budget)
    assert len(calls) == 2


_needs_fcntl = pytest.mark.skipif(
    not file_locks.can_flock(), reason="no size ledger without fcntl"
)


def _count_scans(monkeypatch, cache_directory):
    """Record each listing of the cache directory, as a full scan makes."""
    scans = []
    iterdir = Path.iterdir

    def _iterdir(self):
        if self == cache_directory:
            scans.append(self)
        return iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _iterdir)
    return scans


def _ledger(cache_directory):
    total, writes = (
        (cache_directory / perf_report_cache.SIZE_LEDGER_NAME).read_text().split()
    )
    return int(total), int(writes)


@_needs_fcntl
def test_a_write_under_the_limit_does_not_scan_the_directory(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance, group_by="first")
    scans = _count_scans(monkeypatch, cache_directory)

    _report_json(cache_directory, instance, group_by="second")

    assert scans == []
    assert len(_entries(cache_directory)) == 2


@_needs_fcntl
def test_the_ledger_matches_the_stored_bytes(cache_directory, tmp_path, monkeypatch):
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    for group in ("a", "b", "c"):
        _report_json(cache_directory, instance, group_by=group)
    key = _entries(cache_directory)[0].name.removesuffix(perf_report_cache.ENTRY_SUFFIX)
    # Replacing a gzip body counts only the bytes it adds.
    perf_report_cache.write_gzip(
        cache_directory,
        key,
        perf_report_cache.gzip_report(b'{"report": [], "a longer body": true}'),
        max_bytes=CACHE_BYTES,
    )

    assert _ledger(cache_directory) == (_stored_bytes(cache_directory), 4)


@_needs_fcntl
def test_a_write_that_would_pass_the_limit_scans_and_evicts_to_the_low_water_mark(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance, group_by="group-0")
    entry_bytes = _stored_bytes(cache_directory)
    # Two entries fit, but are over the low-water mark, so a third leaves one.
    budget = entry_bytes * 2 + entry_bytes // 20
    _report_json(cache_directory, instance, group_by="group-1", max_bytes=budget)
    scans = _count_scans(monkeypatch, cache_directory)

    _report_json(cache_directory, instance, group_by="group-2", max_bytes=budget)

    assert len(scans) == 1
    (kept,) = _entries(cache_directory)
    assert kept.stat().st_size + _gzip_body_of(kept).stat().st_size == (
        _ledger(cache_directory)[0]
    )
    assert (
        _stored_bytes(cache_directory)
        <= budget * perf_report_cache.EVICTION_LOW_WATER_FRACTION
    )


@_needs_fcntl
def test_every_writes_between_scans_writes_scans(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    monkeypatch.setattr(perf_report_cache, "WRITES_BETWEEN_SCANS", 2)
    scans = _count_scans(monkeypatch, cache_directory)

    for index in range(5):
        _report_json(cache_directory, instance, group_by=f"group-{index}")

    # The first, with no ledger yet, then every second write after it.
    assert len(scans) == 3


@_needs_fcntl
def test_a_damaged_ledger_is_rebuilt_from_a_scan(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance, group_by="a")
    (cache_directory / perf_report_cache.SIZE_LEDGER_NAME).write_bytes(b"not sizes")
    scans = _count_scans(monkeypatch, cache_directory)

    _report_json(cache_directory, instance, group_by="b")

    assert len(scans) == 1
    assert _ledger(cache_directory) == (_stored_bytes(cache_directory), 1)


@_needs_fcntl
def test_a_failed_write_makes_the_next_write_scan(
    cache_directory, tmp_path, monkeypatch
):
    """A disk filled by a killed worker's temporary file frees itself even when the
    ledger would otherwise skip the scan."""
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance, group_by="first")
    stale = cache_directory / "left-by-a-killed-worker.json.zst.abc.tmp"
    stale.write_bytes(b"partial")
    _age(stale, seconds=perf_report_cache.STALE_TEMPORARY_SECONDS + 60)
    mkstemp = perf_report_cache.tempfile.mkstemp
    failures = [OSError(28, "No space left on device")]

    def _disk_full_once(*args, **kwargs):
        if failures:
            raise failures.pop()
        return mkstemp(*args, **kwargs)

    monkeypatch.setattr(perf_report_cache.tempfile, "mkstemp", _disk_full_once)
    _report_json(cache_directory, instance, group_by="second")
    assert stale.exists()

    _report_json(cache_directory, instance, group_by="third")

    assert not stale.exists()
    assert _ledger(cache_directory) == (_stored_bytes(cache_directory), 1)


@_needs_fcntl
def test_a_ledger_held_too_long_falls_back_to_a_scan(
    cache_directory, tmp_path, monkeypatch, caplog
):
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    _report_json(cache_directory, instance, group_by="first")
    monkeypatch.setattr(perf_report_cache, "MAX_SIZE_LEDGER_WAIT_SECONDS", 0)
    ledger = cache_directory / perf_report_cache.SIZE_LEDGER_NAME
    counted = _ledger(cache_directory)
    holder = os.open(ledger, os.O_RDWR)
    try:
        file_locks.fcntl.flock(holder, file_locks.fcntl.LOCK_EX)
        scans = _count_scans(monkeypatch, cache_directory)

        _report_json(cache_directory, instance, group_by="second")
    finally:
        os.close(holder)

    assert len(scans) == 1
    assert len(_entries(cache_directory)) == 2
    assert _ledger(cache_directory) == counted
    assert "held the performance report cache size ledger too long" in caplog.text
    stale_mark = cache_directory / perf_report_cache.SIZE_LEDGER_STALE_NAME
    assert stale_mark.exists()

    # The ledger misses that write's bytes, so its next holder rescans.
    _report_json(cache_directory, instance, group_by="third")

    assert len(scans) == 2
    assert not stale_mark.exists()
    assert _ledger(cache_directory) == (_stored_bytes(cache_directory), 1)


@_needs_fcntl
def test_a_replacement_is_measured_under_the_ledger(cache_directory, monkeypatch):
    """Two writers repairing one gzip body count it once, whichever lands first."""
    perf_report_cache.write_entry(
        cache_directory, "key", b'{"report": []}', max_bytes=CACHE_BYTES
    )
    body_path = cache_directory / f"key{perf_report_cache.GZIP_SUFFIX}"
    body = body_path.read_bytes()
    body_path.unlink()
    # Still counted: a body removed outside the cache waits for the next scan.
    counted_bytes = _ledger(cache_directory)[0]
    take_ledger = perf_report_cache._take_ledger
    other_writers = [
        lambda: perf_report_cache.write_gzip(
            cache_directory, "key", body, max_bytes=CACHE_BYTES
        )
    ]

    def _another_writer_lands_first(descriptor):
        if other_writers:
            other_writers.pop()()
        return take_ledger(descriptor)

    monkeypatch.setattr(perf_report_cache, "_take_ledger", _another_writer_lands_first)

    perf_report_cache.write_gzip(cache_directory, "key", body, max_bytes=CACHE_BYTES)

    assert _ledger(cache_directory)[0] == counted_bytes + len(body)


def test_without_fcntl_every_write_scans(cache_directory, tmp_path, monkeypatch):
    instance, _ = _performance_source(tmp_path)
    _capture_uncached_generations(monkeypatch)
    monkeypatch.setattr(perf_report_cache, "can_flock", lambda: False)
    scans = _count_scans(monkeypatch, cache_directory)

    _report_json(cache_directory, instance, group_by="first")
    _report_json(cache_directory, instance, group_by="second")

    assert len(scans) == 2
    assert not (cache_directory / perf_report_cache.SIZE_LEDGER_NAME).exists()


_ALIKE_REPORT = b'{"report": []}'


def _write_alike(cache_directory, *keys, max_bytes=CACHE_BYTES):
    """Store entries whose files are byte for byte the same size."""
    for key in keys:
        perf_report_cache.write_entry(
            cache_directory, key, _ALIKE_REPORT, max_bytes=max_bytes
        )


def _entry_of(cache_directory, key):
    return cache_directory / f"{key}{perf_report_cache.ENTRY_SUFFIX}"


def _hold_ledger(cache_directory, monkeypatch):
    """Hold the size ledger as a stuck writer would; the caller closes it."""
    monkeypatch.setattr(perf_report_cache, "MAX_SIZE_LEDGER_WAIT_SECONDS", 0)
    holder = os.open(cache_directory / perf_report_cache.SIZE_LEDGER_NAME, os.O_RDWR)
    file_locks.fcntl.flock(holder, file_locks.fcntl.LOCK_EX)
    return holder


@_needs_fcntl
@pytest.mark.parametrize("over_by", [0, 1])
def test_a_write_scans_once_it_passes_the_limit_by_a_byte(
    cache_directory, monkeypatch, over_by
):
    _write_alike(cache_directory, "a", "b")
    entry_bytes = _stored_bytes(cache_directory) // 2
    _age_entry(_entry_of(cache_directory, "a"), seconds=10)
    budget = entry_bytes * 3 - over_by
    scans = _count_scans(monkeypatch, cache_directory)

    _write_alike(cache_directory, "c", max_bytes=budget)

    assert len(scans) == over_by
    kept = {"b", "c"} if over_by else {"a", "b", "c"}
    assert _entries(cache_directory) == sorted(
        _entry_of(cache_directory, key) for key in kept
    )


@_needs_fcntl
def test_a_scan_under_the_budget_evicts_nothing(cache_directory):
    """So the ledger's over-count of a discarded entry never costs another."""
    _write_alike(cache_directory, "a", "b", "c")
    stored = _stored_bytes(cache_directory)
    # Past the low-water mark, within the budget.
    budget = int(stored / 0.95)
    (cache_directory / perf_report_cache.SIZE_LEDGER_NAME).write_bytes(b"")
    body = _gzip_body_of(_entry_of(cache_directory, "a")).read_bytes()

    perf_report_cache.write_gzip(cache_directory, "a", body, max_bytes=budget)

    assert len(_entries(cache_directory)) == 3
    assert _ledger(cache_directory) == (stored, 1)


def test_without_fcntl_a_write_evicts_only_to_the_budget(cache_directory, monkeypatch):
    monkeypatch.setattr(perf_report_cache, "can_flock", lambda: False)
    _write_alike(cache_directory, "a", "b")
    entry_bytes = _stored_bytes(cache_directory) // 2
    _age_entry(_entry_of(cache_directory, "a"), seconds=10)
    budget = entry_bytes * 3 - 1

    _write_alike(cache_directory, "c", max_bytes=budget)

    assert _entries(cache_directory) == [
        _entry_of(cache_directory, "b"),
        _entry_of(cache_directory, "c"),
    ]


@_needs_fcntl
def test_an_unopenable_ledger_still_stores_the_entry(cache_directory, monkeypatch):
    (cache_directory / perf_report_cache.SIZE_LEDGER_NAME).mkdir(parents=True)
    scans = _count_scans(monkeypatch, cache_directory)

    _write_alike(cache_directory, "a")

    assert len(scans) == 1
    assert _entries(cache_directory) == [_entry_of(cache_directory, "a")]


@_needs_fcntl
def test_a_negative_ledger_is_treated_as_unset(cache_directory, monkeypatch):
    _write_alike(cache_directory, "a")
    (cache_directory / perf_report_cache.SIZE_LEDGER_NAME).write_bytes(b"-100 1")
    scans = _count_scans(monkeypatch, cache_directory)

    _write_alike(cache_directory, "b")

    assert len(scans) == 1
    assert _ledger(cache_directory) == (_stored_bytes(cache_directory), 1)


@_needs_fcntl
def test_the_stale_mark_is_left_once_the_fallback_write_lands(
    cache_directory, monkeypatch
):
    """A mark left first could be taken by a scan that misses the files after it."""
    _write_alike(cache_directory, "a")
    landed_when_marked = []
    touch = Path.touch

    def _touch(self, *args, **kwargs):
        if self.name == perf_report_cache.SIZE_LEDGER_STALE_NAME:
            landed_when_marked.append(_entry_of(cache_directory, "b").exists())
        return touch(self, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", _touch)
    holder = _hold_ledger(cache_directory, monkeypatch)
    try:
        _write_alike(cache_directory, "b")
    finally:
        os.close(holder)

    assert landed_when_marked == [True]


@_needs_fcntl
def test_a_fallback_write_that_fails_part_way_leaves_the_stale_mark(
    cache_directory, monkeypatch
):
    """Its gzip body landed, uncounted, though its frame did not."""
    _write_alike(cache_directory, "a")
    swap_in = perf_report_cache._swap_in

    def _frame_fails(directory, path, data):
        if path.name.endswith(perf_report_cache.ENTRY_SUFFIX):
            raise OSError(28, "No space left on device")
        swap_in(directory, path, data)

    monkeypatch.setattr(perf_report_cache, "_swap_in", _frame_fails)
    holder = _hold_ledger(cache_directory, monkeypatch)
    try:
        _write_alike(cache_directory, "b")
    finally:
        os.close(holder)

    assert (cache_directory / perf_report_cache.SIZE_LEDGER_STALE_NAME).exists()


@_needs_fcntl
def test_a_stale_mark_left_during_a_scan_outlives_it(cache_directory, monkeypatch):
    """The holder takes the mark before its scan, so a fallback write landing after
    the scan listed the directory leaves a mark for the next holder."""
    _write_alike(cache_directory, "a")
    stale_mark = cache_directory / perf_report_cache.SIZE_LEDGER_STALE_NAME
    stale_mark.touch()
    evict = perf_report_cache._evict_to_budget

    def _a_fallback_write_lands_meanwhile(*args, **kwargs):
        total = evict(*args, **kwargs)
        stale_mark.touch()
        return total

    monkeypatch.setattr(
        perf_report_cache, "_evict_to_budget", _a_fallback_write_lands_meanwhile
    )

    _write_alike(cache_directory, "b")

    assert stale_mark.exists()


_CONCURRENT_WRITER = """
import sys
import time
from pathlib import Path

from ttnn_visualizer import perf_report_cache

directory, name, writes, start = sys.argv[1:]
# No periodic scan, which would correct an unlocked writer's drift.
perf_report_cache.WRITES_BETWEEN_SCANS = 1 << 30
while not Path(start).exists():
    time.sleep(0.001)
for index in range(int(writes)):
    perf_report_cache.write_entry(
        Path(directory),
        f"{name}-{index}",
        b'{"report": [%d]}' % index,
        max_bytes=1 << 30,
    )
"""


@_needs_fcntl
def test_concurrent_writers_keep_the_ledger_level_with_the_stored_bytes(
    cache_directory, tmp_path, needs_real_cache_room
):
    """The ledger's flock serialises every writer's read, write and update."""
    _write_alike(cache_directory, "seed")
    start = tmp_path / "start"
    writers = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                _CONCURRENT_WRITER,
                str(cache_directory),
                f"writer-{index}",
                "150",
                str(start),
            ]
        )
        for index in range(4)
    ]
    start.touch()
    for writer in writers:
        assert writer.wait(timeout=120) == 0

    assert len(_entries(cache_directory)) == 4 * 150 + 1
    assert _ledger(cache_directory)[0] == _stored_bytes(cache_directory)


def test_the_route_stores_reports_under_the_app_data_directory(
    app, client, tmp_path, monkeypatch
):
    _, source_path = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)
    with app.app_context():
        db.session.add(
            InstanceTable(
                instance_id="pytest-perf-cache",
                active_report={},
                performance_path=str(source_path.parent),
            )
        )
        db.session.commit()

    for _ in range(2):
        response = client.get(
            "/api/performance/perf-results/report",
            query_string={"instanceId": "pytest-perf-cache"},
        )
        assert response.status_code == 200

    cache_directory = (
        Path(app.config["APP_DATA_DIRECTORY"])
        / perf_report_cache.PERFORMANCE_REPORT_CACHE_DIRECTORY_NAME
    )
    assert len(_entries(cache_directory)) == 1
    assert len(calls) == 1


# Every Frame_Content_Size width with and without a window descriptor: 1 byte
# single-segment, 2 bytes (stored less 256), 4 bytes, and from about 5 MiB of
# compressible JSON, a window descriptor before the 4-byte field.
@pytest.mark.parametrize("size", [0, 1, 255, 256, 65791, 65792, 70_000, (5 << 20) + 3])
def test_the_header_check_passes_a_sound_pair_at_every_size(size):
    report_json = (b'{"op_code":"matmul"},' * (size // 21 + 1))[:size]
    frame = perf_report_cache.compress_report(report_json)
    body = perf_report_cache.gzip_report(report_json)

    assert perf_report_cache.frame_content_size(frame) == size
    assert perf_report_cache.gzip_matches(body, size)
    assert not perf_report_cache.gzip_matches(body, size + 1)


@pytest.mark.parametrize("size", [300, 70_000, (5 << 20) + 3])
def test_the_header_check_rejects_a_cut_short_frame(size):
    frame = perf_report_cache.compress_report(os.urandom(size))

    for damaged in (frame[: len(frame) // 2], frame[:-1], frame + b"\0"):
        assert perf_report_cache.frame_content_size(damaged) is None


def test_the_header_check_rejects_a_frame_with_its_reserved_bit_set():
    frame = bytearray(perf_report_cache.compress_report(b'{"op_code":"matmul"}'))
    assert perf_report_cache.frame_content_size(bytes(frame)) is not None

    frame[4] |= 0x08

    assert perf_report_cache.frame_content_size(bytes(frame)) is None


def test_the_header_check_rejects_a_frame_with_its_tail_zeroed():
    # Blocks hold at most 128 KiB, so zeros over the second half reach a block
    # header. Zeros inside one block's data aren't caught: no checksum is written.
    frame = perf_report_cache.compress_report(os.urandom(1 << 20))
    half = len(frame) // 2

    zeroed = frame[:half] + bytes(len(frame) - half)

    assert perf_report_cache.frame_content_size(zeroed) is None


def test_the_header_check_rejects_an_all_zero_block_header_at_once():
    """Zeros read as empty raw blocks that aren't the last, so a frame zero-filled
    after its header would be walked 3 bytes at a time. Here one is followed by
    the frame's own sound blocks, which a walk past it would accept."""
    frame = perf_report_cache.compress_report(b'{"op_code":"matmul"}')
    descriptor = frame[4]
    # Single segment, a 1-byte content size and no dictionary: blocks start at 6.
    assert descriptor & 0x20 and descriptor >> 6 == 0 and descriptor & 0x03 == 0
    blocks = 6

    padded = frame[:blocks] + bytes(3) + frame[blocks:]

    assert perf_report_cache.frame_content_size(padded) is None


# Removing a deleted report's entries (#2650).


def _report_key(report_directory: Path, group_by=None) -> str:
    source = FileSource(str(report_directory / "ops_perf_results.csv"), 1, 1, 1, 1)
    return perf_report_cache.entry_key(
        source, dataclasses.replace(LINKED_VIEW_OPTIONS, group_by=group_by)
    )


def _cached_files(cache_directory):
    return sorted(
        path.name
        for path in cache_directory.iterdir()
        if perf_report_cache._key_of(path.name) is not None
    )


def test_entry_keys_are_prefixed_by_the_report_folder(tmp_path):
    first = _report_key(tmp_path / "a")
    other_view = _report_key(tmp_path / "a", group_by="second")
    other_report = _report_key(tmp_path / "b")

    prefix = perf_report_cache.report_prefix(tmp_path / "a")
    assert first.startswith(f"{prefix}-")
    assert other_view.startswith(f"{prefix}-")
    assert first != other_view
    assert not other_report.startswith(f"{prefix}-")


def test_removing_a_report_removes_both_encodings_and_only_its_entries(
    cache_directory, tmp_path
):
    deleted, kept = tmp_path / "deleted", tmp_path / "kept"
    for key in (_report_key(deleted), _report_key(deleted, "second")):
        perf_report_cache.write_entry(
            cache_directory, key, b'{"report": []}', max_bytes=CACHE_BYTES
        )
    kept_key = _report_key(kept)
    perf_report_cache.write_entry(
        cache_directory, kept_key, b'{"report": []}', max_bytes=CACHE_BYTES
    )

    perf_report_cache.remove_report_entries(cache_directory, deleted)

    assert _cached_files(cache_directory) == [
        f"{kept_key}{perf_report_cache.GZIP_SUFFIX}",
        f"{kept_key}{perf_report_cache.ENTRY_SUFFIX}",
    ]


@_needs_fcntl
def test_removing_a_report_keeps_the_ledger_matching_the_stored_bytes(
    cache_directory, tmp_path
):
    deleted, kept = tmp_path / "deleted", tmp_path / "kept"
    perf_report_cache.write_entry(
        cache_directory, _report_key(deleted), b"{}" * 500, max_bytes=CACHE_BYTES
    )
    perf_report_cache.write_entry(
        cache_directory, _report_key(kept), b'{"a": 1}', max_bytes=CACHE_BYTES
    )

    perf_report_cache.remove_report_entries(cache_directory, deleted)

    assert _ledger(cache_directory) == (_stored_bytes(cache_directory), 2)


def test_removing_a_report_removes_its_failure_records_outside_the_ledger(
    cache_directory, tmp_path
):
    """They name its signposts, and no request for it can read them again. #2651"""
    deleted, kept = tmp_path / "deleted", tmp_path / "kept"
    perf_report_cache.write_entry(
        cache_directory, _report_key(kept), b'{"a": 1}', max_bytes=CACHE_BYTES
    )
    deleted_key, kept_key = _report_key(deleted), _report_key(kept, "second")
    for key in (deleted_key, kept_key):
        perf_report_cache.write_failure(
            cache_directory, key, "invalid_signpost_range", "x"
        )
    has_ledger = file_locks.can_flock()
    ledger_before = _ledger(cache_directory) if has_ledger else None

    perf_report_cache.remove_report_entries(cache_directory, deleted)

    assert perf_report_cache.read_failure(cache_directory, deleted_key) is None
    assert perf_report_cache.read_failure(cache_directory, kept_key) is not None
    if has_ledger:
        assert _ledger(cache_directory) == ledger_before


def test_removing_a_report_leaves_temporary_files_to_the_sweep(
    cache_directory, tmp_path
):
    key = _report_key(tmp_path / "deleted")
    perf_report_cache.write_entry(cache_directory, key, b"{}", max_bytes=CACHE_BYTES)
    temporary = cache_directory / f"{key}{perf_report_cache.ENTRY_SUFFIX}.abc.tmp"
    temporary.write_bytes(b"partial")

    perf_report_cache.remove_report_entries(cache_directory, tmp_path / "deleted")

    assert _cached_files(cache_directory) == []
    assert temporary.exists()


@_needs_fcntl
def test_a_failed_removal_logs_and_leaves_the_ledger_to_be_rebuilt(
    cache_directory, tmp_path, monkeypatch, caplog
):
    deleted = tmp_path / "deleted"
    perf_report_cache.write_entry(
        cache_directory, _report_key(deleted), b"{}", max_bytes=CACHE_BYTES
    )

    def _refuse(self, missing_ok=False):
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "unlink", _refuse)

    perf_report_cache.remove_report_entries(cache_directory, deleted)

    assert "Could not remove the performance report cache entries" in caplog.text
    assert (cache_directory / perf_report_cache.SIZE_LEDGER_NAME).read_bytes() == b""


def test_removing_from_a_missing_cache_directory_is_a_no_op(tmp_path):
    perf_report_cache.remove_report_entries(tmp_path / "absent", tmp_path / "report")

    assert not (tmp_path / "absent").exists()


# The cache's budget and the free space it leaves. #2647


def test_a_cap_of_zero_stores_nothing_and_returns_the_frame(cache_directory, caplog):
    with caplog.at_level(logging.WARNING):
        frame = perf_report_cache.write_entry(
            cache_directory, "key", b'{"report": []}', max_bytes=0
        )

    assert zstd.uncompress(frame) == b'{"report": []}'
    assert not cache_directory.exists()
    assert caplog.text == ""


def test_a_cap_of_zero_never_gzips(cache_directory, monkeypatch):
    def _refuse(json_bytes):
        raise AssertionError("gzipped a body that is never stored")

    monkeypatch.setattr(perf_report_cache, "gzip_report", _refuse)

    perf_report_cache.write_entry(cache_directory, "key", b"{}", max_bytes=0)


def test_a_cap_of_zero_stores_no_gzip_body_beside_an_older_entry(cache_directory):
    """An entry kept before the cache was turned off is still served, without one."""
    perf_report_cache.write_entry(cache_directory, "key", b"{}", max_bytes=CACHE_BYTES)
    body_path = cache_directory / f"key{perf_report_cache.GZIP_SUFFIX}"
    body = body_path.read_bytes()
    body_path.unlink()

    perf_report_cache.write_gzip(cache_directory, "key", body, max_bytes=0)

    assert not body_path.exists()
    assert perf_report_cache.read_entry(cache_directory, "key") is not None


def test_reports_are_built_every_time_with_the_cache_off(
    cache_directory, tmp_path, monkeypatch
):
    instance, _ = _performance_source(tmp_path)
    calls = _capture_uncached_generations(monkeypatch)

    first = _report_json(cache_directory, instance, max_bytes=0, group_by="a")
    second = _report_json(cache_directory, instance, max_bytes=0, group_by="a")

    assert first == second
    assert len(calls) == 2
    assert _entries(cache_directory) == []


def test_the_free_space_floor_is_1_gib():
    # A literal, not the constant: how much of the database's volume the cache leaves
    # free is a policy decision, and a change to it should fail here.
    assert perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE == 1_073_741_824


def _byte_blocks(monkeypatch, block=1):
    """A volume allocating `block` bytes at a time; byte by byte by default, so the
    floor's arithmetic is the files'."""
    monkeypatch.setattr(perf_report_cache, "_block_bytes", lambda directory: block)


def _free_space(monkeypatch, free_bytes):
    _byte_blocks(monkeypatch)
    monkeypatch.setattr(perf_report_cache, "_free_bytes", lambda directory: free_bytes)


def _entry_bytes(json_bytes):
    """What `write_entry` stores for `json_bytes`: its frame and gzip body."""
    return len(perf_report_cache.compress_report(json_bytes)) + len(
        perf_report_cache.gzip_report(json_bytes)
    )


def _peak_bytes(json_bytes):
    """What a write of `json_bytes` needs free on a byte-by-byte volume: its frame,
    its gzip body and a block (a byte) for the size ledger."""
    return _entry_bytes(json_bytes) + 1


def _volume_of(monkeypatch, cache_directory, room, block=1):
    """A volume with `room` bytes for the cache, allocating `block` bytes at a time:
    what entries hold comes off it, so evicting one gives its blocks back."""
    _byte_blocks(monkeypatch, block)

    def _free_bytes(directory):
        held = sum(
            -(-path.stat().st_size // block) * block
            for path in cache_directory.iterdir()
            if path.name.endswith(
                (perf_report_cache.ENTRY_SUFFIX, perf_report_cache.GZIP_SUFFIX)
            )
        )
        return room - held

    monkeypatch.setattr(perf_report_cache, "_free_bytes", _free_bytes)


@_needs_fcntl
def test_the_floor_is_measured_under_the_size_ledger(cache_directory, monkeypatch):
    """Or two writers could each see the last of the room, and both take it."""
    import fcntl

    held = []

    def _free_bytes(directory):
        descriptor = os.open(
            directory / perf_report_cache.SIZE_LEDGER_NAME, os.O_CREAT | os.O_RDWR
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held.append(True)
        else:
            held.append(False)
        finally:
            os.close(descriptor)
        return 1 << 40

    monkeypatch.setattr(perf_report_cache, "_free_bytes", _free_bytes)

    _write_alike(cache_directory, "a")
    body_path = _gzip_body_of(_entry_of(cache_directory, "a"))
    body = body_path.read_bytes()
    body_path.unlink()
    perf_report_cache.write_gzip(cache_directory, "a", body, max_bytes=CACHE_BYTES)

    assert held == [True, True]


def test_a_write_that_leaves_exactly_the_floor_is_stored(cache_directory, monkeypatch):
    _free_space(
        monkeypatch,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + _peak_bytes(_ALIKE_REPORT),
    )

    _write_alike(cache_directory, "a")

    assert _entries(cache_directory) == [_entry_of(cache_directory, "a")]


def test_a_write_that_would_leave_less_than_the_floor_is_skipped_with_a_warning(
    cache_directory, monkeypatch, caplog
):
    _volume_of(
        monkeypatch,
        cache_directory,
        # Room for the entry, but not for the block a new size ledger takes.
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + _peak_bytes(_ALIKE_REPORT) - 1,
    )

    with caplog.at_level(logging.WARNING):
        frame = perf_report_cache.write_entry(
            cache_directory, "a", _ALIKE_REPORT, max_bytes=CACHE_BYTES
        )

    assert zstd.uncompress(frame) == _ALIKE_REPORT
    assert _entries(cache_directory) == []
    assert not list(cache_directory.glob(f"*{perf_report_cache.GZIP_SUFFIX}"))
    assert (
        f"less than {perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE} bytes free"
        in caplog.text
    )


def test_older_entries_are_evicted_to_keep_the_floor(cache_directory, monkeypatch):
    """A cache on a volume at the floor still takes new reports, in place of old."""
    entry_bytes = _entry_bytes(_ALIKE_REPORT)
    _write_alike(cache_directory, "a")
    _volume_of(
        monkeypatch,
        cache_directory,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + 2 * entry_bytes - 1,
    )

    _write_alike(cache_directory, "b")

    assert _entries(cache_directory) == [_entry_of(cache_directory, "b")]
    assert _stored_bytes(cache_directory) == entry_bytes


@_needs_fcntl
def test_floor_eviction_leaves_the_ledger_counting_what_is_left(
    cache_directory, monkeypatch
):
    """Or the next writes' budget would count the evicted entry, and evict early."""
    entry_bytes = _entry_bytes(_ALIKE_REPORT)
    _write_alike(cache_directory, "a")
    _volume_of(
        monkeypatch,
        cache_directory,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + 2 * entry_bytes - 1,
    )

    _write_alike(cache_directory, "b")

    assert _ledger(cache_directory)[0] == _stored_bytes(cache_directory) == entry_bytes


def test_floor_eviction_takes_the_oldest_first_and_stops_at_the_shortfall(
    cache_directory, monkeypatch
):
    entry_bytes = _entry_bytes(_ALIKE_REPORT)
    _write_alike(cache_directory, "a", "b", "c")
    for key, seconds in (("a", 30), ("b", 20), ("c", 10)):
        _age_entry(_entry_of(cache_directory, key), seconds)
    _volume_of(
        monkeypatch,
        cache_directory,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + 4 * entry_bytes - 1,
    )

    _write_alike(cache_directory, "d")

    assert _entries(cache_directory) == [
        _entry_of(cache_directory, key) for key in ("b", "c", "d")
    ]


def test_a_gzip_body_at_the_floor_evicts_others_never_its_own_frame(
    cache_directory, monkeypatch
):
    _write_alike(cache_directory, "a", "b")
    frame = _entry_of(cache_directory, "a")
    body_path = _gzip_body_of(frame)
    body = body_path.read_bytes()
    body_path.unlink()
    _age(frame, 30)
    _age_entry(_entry_of(cache_directory, "b"), 10)
    _volume_of(
        monkeypatch,
        cache_directory,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE
        + _stored_bytes(cache_directory)
        + len(body)
        - 1,
    )

    perf_report_cache.write_gzip(cache_directory, "a", body, max_bytes=CACHE_BYTES)

    assert _entries(cache_directory) == [frame]
    assert body_path.read_bytes() == body


def test_without_fcntl_floor_eviction_still_makes_room(cache_directory, monkeypatch):
    monkeypatch.setattr(perf_report_cache, "can_flock", lambda: False)
    entry_bytes = _entry_bytes(_ALIKE_REPORT)
    _write_alike(cache_directory, "a")
    _volume_of(
        monkeypatch,
        cache_directory,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + 2 * entry_bytes - 1,
    )

    _write_alike(cache_directory, "b")

    assert _entries(cache_directory) == [_entry_of(cache_directory, "b")]
    assert not (cache_directory / perf_report_cache.SIZE_LEDGER_NAME).exists()


@_needs_fcntl
def test_nothing_is_evicted_when_evicting_everything_would_not_make_room(
    cache_directory, monkeypatch, caplog
):
    entry_bytes = _entry_bytes(_ALIKE_REPORT)
    _write_alike(cache_directory, "a")
    ledger_before = (cache_directory / perf_report_cache.SIZE_LEDGER_NAME).read_bytes()
    _volume_of(
        monkeypatch,
        cache_directory,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + entry_bytes - 1,
    )

    with caplog.at_level(logging.WARNING):
        _write_alike(cache_directory, "b")

    assert _entries(cache_directory) == [_entry_of(cache_directory, "a")]
    assert not list(cache_directory.glob(f"b*{perf_report_cache.GZIP_SUFFIX}"))
    assert (
        cache_directory / perf_report_cache.SIZE_LEDGER_NAME
    ).read_bytes() == ledger_before
    assert "Not storing performance report cache entry" in caplog.text


@pytest.mark.parametrize("room", [-1, 0])
def test_a_replacement_needs_room_for_its_new_copy_beside_the_old(
    cache_directory, monkeypatch, room
):
    """A replacement's temporary files land whole before the files they replace go,
    so one adding nothing still needs room for all of it at its peak."""
    _write_alike(cache_directory, "a")
    entry = _entry_of(cache_directory, "a")
    entry.write_bytes(b"x" * entry.stat().st_size)
    _free_space(
        monkeypatch,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE
        + _peak_bytes(_ALIKE_REPORT)
        + room,
    )

    _write_alike(cache_directory, "a")

    replaced = entry.read_bytes() != b"x" * len(entry.read_bytes())
    assert replaced == (room == 0)


@pytest.mark.parametrize("room", [-1, 0])
def test_a_write_after_floor_eviction_still_needs_the_ledgers_block(
    cache_directory, monkeypatch, room
):
    """Floor eviction empties the size ledger, which the write then fills again."""
    entry_bytes = _entry_bytes(_ALIKE_REPORT)
    _write_alike(cache_directory, "a")
    _volume_of(
        monkeypatch,
        cache_directory,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE
        + _peak_bytes(_ALIKE_REPORT)
        + room,
    )

    _write_alike(cache_directory, "b")

    # Short by `room`: evicting `a` would not make room, so it is kept.
    assert _entries(cache_directory) == [
        _entry_of(cache_directory, "a" if room else "b")
    ]
    assert _stored_bytes(cache_directory) == entry_bytes


def test_floor_eviction_counts_the_blocks_an_entry_holds(cache_directory, monkeypatch):
    """A small entry frees whole blocks, far past its bytes: counted as bytes, an
    older one evicted for room would look too small to make any."""
    block = 1 << 12
    _write_alike(cache_directory, "a")
    peak = 3 * block  # `b`'s frame and gzip body, and the size ledger.
    held = 2 * block  # `a`'s frame and gzip body.
    _volume_of(
        monkeypatch,
        cache_directory,
        perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + peak - block + held,
        block,
    )

    _write_alike(cache_directory, "b")

    assert _entries(cache_directory) == [_entry_of(cache_directory, "b")]


def test_the_floor_counts_whole_blocks(cache_directory, monkeypatch):
    """A file takes its volume's space in whole blocks, past its own bytes."""
    block = 1 << 16
    monkeypatch.setattr(perf_report_cache, "_block_bytes", lambda directory: block)
    # A small report's frame and gzip body, a block each, and the size ledger's.
    peak = 3 * block
    free = {"bytes": perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + peak - 1}
    monkeypatch.setattr(
        perf_report_cache, "_free_bytes", lambda directory: free["bytes"]
    )

    _write_alike(cache_directory, "a")
    free["bytes"] += 1
    _write_alike(cache_directory, "b")

    assert _entries(cache_directory) == [_entry_of(cache_directory, "b")]


def test_an_unmeasurable_volume_skips_the_write(cache_directory, monkeypatch, caplog):
    def _unmeasurable(directory):
        raise OSError("statvfs failed")

    monkeypatch.setattr(perf_report_cache, "_free_bytes", _unmeasurable)

    with caplog.at_level(logging.WARNING):
        _write_alike(cache_directory, "a")

    assert _entries(cache_directory) == []
    assert "Could not store performance report cache entry" in caplog.text


def test_without_fcntl_the_floor_still_applies(cache_directory, monkeypatch):
    monkeypatch.setattr(perf_report_cache, "can_flock", lambda: False)
    _free_space(monkeypatch, perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE)

    _write_alike(cache_directory, "a")

    assert _entries(cache_directory) == []


def test_a_gzip_body_is_not_stored_below_the_floor(cache_directory, monkeypatch):
    _write_alike(cache_directory, "a")
    body_path = _gzip_body_of(_entry_of(cache_directory, "a"))
    body = body_path.read_bytes()
    body_path.unlink()
    _free_space(monkeypatch, perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE)

    perf_report_cache.write_gzip(cache_directory, "a", body, max_bytes=CACHE_BYTES)

    assert not body_path.exists()


@pytest.mark.parametrize("short", [True, False])
def test_the_floor_reads_the_volumes_free_space(
    cache_directory, monkeypatch, real_cache_volume, short
):
    """Its free space, not its size or anything else `disk_usage` reports."""
    floor = perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE
    free = floor if short else 1 << 40
    monkeypatch.setattr(
        perf_report_cache.shutil,
        "disk_usage",
        lambda path: types.SimpleNamespace(total=1 << 41, used=1 << 41, free=free),
    )

    _write_alike(cache_directory, "a")

    assert _entries(cache_directory) == (
        [] if short else [_entry_of(cache_directory, "a")]
    )


def test_the_volume_is_measured_where_the_cache_is(
    cache_directory, monkeypatch, real_cache_volume
):
    measured = []
    disk_usage = perf_report_cache.shutil.disk_usage

    def _disk_usage(path):
        measured.append(Path(path))
        return disk_usage(path)

    monkeypatch.setattr(perf_report_cache.shutil, "disk_usage", _disk_usage)

    perf_report_cache.write_entry(cache_directory, "key", b"{}", max_bytes=CACHE_BYTES)

    assert measured == [cache_directory]
