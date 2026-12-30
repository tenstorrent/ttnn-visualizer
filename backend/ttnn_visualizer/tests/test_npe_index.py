# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Tests for the #861 NPE windowed-loading index.

Covers the SQLite index build/read helpers in ``npe_index``: columnar summary
shape, freshness/version invalidation, windowed reads, the chunked IN-list for
busy timesteps, and the single-flight build lock under concurrency. Also the
readers `noc_congestion` uses, which must never write beside the trace (#2156).
"""

import functools
import json
import logging
import os
import random
import sqlite3
import sys
import threading
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, Callable, List, Optional, Tuple

import orjson
import pytest
import zstd
from ttnn_visualizer import npe_index
from ttnn_visualizer.npe_index import (
    INDEX_READ_ERRORS,
    INDEX_VERSION,
    TRACE_HEAD_BYTES,
    ZSTD_MAGIC,
    IndexUnavailable,
    NotATrace,
    TraceChanged,
    TraceRefused,
    TraceSizeUnknown,
    TraceTooLarge,
    _as_int,
    _source_identity,
    _transfer_count,
    cached_index_paths,
    check_trace_size,
    ensure_index,
    fresh_index,
    get_cached_index_path,
    get_index_path,
    held_index,
    indexed_link_demand,
    looks_like_trace,
    read_summary,
    read_trace_json,
    read_window,
    remove_cached_indexes,
    streamed_link_demand,
    trace_link_demand,
    trace_size,
    trace_text,
    truncate,
)
from ttnn_visualizer.npe_link_demand import UNKNOWN_DEMAND
from ttnn_visualizer.tests.npe_fixtures import (
    execute,
    listing,
    padded_zst,
    unsized_frame,
)


def _make_npe_object(n_transfers: int = 3, n_timesteps: int = 4) -> dict:
    transfers = [
        {
            "id": i,
            "src": [0, 0, 0],
            "dst": [[0, 1, 1]],
            "total_bytes": 128,
            "route": [],
        }
        for i in range(n_transfers)
    ]
    timesteps = []
    for t in range(n_timesteps):
        # First step idle so the "first active step" auto-jump has something to find.
        active = [] if t == 0 else list(range(n_transfers))
        timesteps.append(
            {
                "start_cycle": float(t * 10),
                "end_cycle": float(t * 10 + 9),
                "active_transfers": active,
                # Real reports emit 5-tuples [chip, y, x, noc_id, demand], the demand
                # in bytes per cycle; the fabric-event scope (slot 5) is computed
                # client-side, not stored.
                "link_demand": (
                    [[0, 0, 0, "NOC0_EAST", 224.80001831054688]] if active else []
                ),
                "noc": {
                    "NOC0": {"avg_link_demand": 12.3456, "avg_link_util": 7.891},
                    "NOC1": {"avg_link_demand": 0.0, "avg_link_util": 0.0},
                },
                "avg_link_demand": 12.3456,
                "avg_link_util": 7.891,
                "mcast_write_link_util": 1.2345,
            }
        )
    return {
        "common_info": {"version": "1.0.0", "arch": "wormhole_b0"},
        "chips": {"0": {}},
        "zones": [],
        "noc_transfers": transfers,
        "timestep_data": timesteps,
    }


def _write_npe(tmp_path: Path, obj: dict, name: str = "trace.json") -> str:
    path = tmp_path / name
    path.write_bytes(orjson.dumps(obj))
    return str(path)


def _write_npe_zst(tmp_path: Path, obj: dict, name: str = "trace.npeviz.zst") -> str:
    path = tmp_path / name
    path.write_bytes(zstd.compress(orjson.dumps(obj)))
    return str(path)


@pytest.mark.parametrize(
    "name, compressed",
    [
        ("trace.npeviz.zst", True),
        ("trace.zst", True),
        (".zst", True),
        ("trace.json", False),
        ("trace.npeviz", False),
        ("trace.zst.json", False),
    ],
)
def test_is_zstd_trace_goes_by_the_name_ending(name, compressed):
    assert npe_index.is_zstd_trace(Path(name)) is compressed


def test_truncate_and_as_int_helpers():
    assert truncate(224.80001831054688) == pytest.approx(224.8)
    assert truncate(None) is None
    assert _as_int(5.0) == 5
    assert _as_int(None) is None


def test_read_summary_is_columnar(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=4))
    summary = read_summary(ensure_index(npe_path))

    assert summary["n_timesteps"] == 4
    assert summary["common_info"]["version"] == "1.0.0"
    # Columnar: parallel arrays, not one dict per step, and `t` is not sent.
    timesteps = summary["timesteps"]
    assert isinstance(timesteps, dict)
    assert "t" not in timesteps
    for key in ("start_cycle", "avg_link_demand", "max_link_demand", "active_count"):
        assert len(timesteps[key]) == 4
    # Idle step 0 vs active steps.
    assert timesteps["active_count"][0] == 0
    assert timesteps["active_count"][1] == 3
    # Floats are truncated to 3 dp at build time.
    assert timesteps["avg_link_demand"][1] == pytest.approx(12.345)


# Shape of a Quasar-32 emulation part: the case the override exists for, and the
# one that reaches the frontend through this index rather than the whole-file
# path, because uploads take the windowed route locally. #1776
SOC_DESCRIPTOR = {
    "arch_name": "QUASAR",
    "grid": {"x_size": 10, "y_size": 8},
    "functional_workers": ["2-2", "3-2", "4-2"],
    "dram": [["2-7"], ["4-0"]],
    "router_only": ["0-2"],
    "arc": [],
    "pcie": [],
    "eth": [],
    "worker_l1_size": 4194304,
}


def test_soc_descriptor_round_trips_through_the_index(tmp_path):
    """A report-supplied SoC descriptor must survive `ensure_index` unchanged.

    Frontend parser tests cannot reach this: the descriptor is JSON-encoded into a
    `meta` row and decoded back out, so a regression here would drop the field for
    every uploaded report while every frontend test still passed. #1776
    """
    obj = _make_npe_object()
    obj["soc_descriptor"] = SOC_DESCRIPTOR
    npe_path = _write_npe(tmp_path, obj)

    summary = read_summary(ensure_index(npe_path))

    assert summary["soc_descriptor"] == SOC_DESCRIPTOR


def test_soc_descriptor_round_trips_from_a_compressed_report(tmp_path):
    # The format uploads actually arrive in.
    obj = _make_npe_object()
    obj["soc_descriptor"] = SOC_DESCRIPTOR
    npe_path = _write_npe_zst(tmp_path, obj)

    summary = read_summary(ensure_index(npe_path))

    assert summary["soc_descriptor"]["grid"] == {"x_size": 10, "y_size": 8}
    assert summary["soc_descriptor"]["functional_workers"] == ["2-2", "3-2", "4-2"]


def test_summary_reports_no_soc_descriptor_when_the_report_has_none(tmp_path):
    # `None`, not a missing key: the frontend treats absent as "fall back to the
    # baked lookup", and a KeyError here would be a 500 for every legacy report.
    npe_path = _write_npe(tmp_path, _make_npe_object())

    summary = read_summary(ensure_index(npe_path))

    assert "soc_descriptor" in summary
    assert summary["soc_descriptor"] is None


def test_summary_reports_fabric_events_when_any_transfer_is_fabric(tmp_path):
    # The last transfer only: the flag covers the whole trace, which a windowed
    # client cannot see, not just the transfers of an early window. #2356
    obj = _make_npe_object(n_transfers=3)
    obj["noc_transfers"][-1]["fabric_event_type"] = True
    npe_path = _write_npe(tmp_path, obj)

    summary = read_summary(ensure_index(npe_path))

    assert summary["has_fabric_events"] is True


def test_summary_reports_fabric_events_from_a_transfer_with_no_id(tmp_path, caplog):
    # The build skips a transfer with no id, but the whole-file path still sees
    # it, so the flag must be decided before that skip.
    obj = _make_npe_object(n_transfers=3)
    obj["noc_transfers"][-1]["fabric_event_type"] = True
    del obj["noc_transfers"][-1]["id"]
    npe_path = _write_npe(tmp_path, obj)

    with caplog.at_level(logging.WARNING, logger="ttnn_visualizer.npe_index"):
        summary = read_summary(ensure_index(npe_path))

    # Guards the premise: the test means nothing if the build kept the transfer.
    assert "skipped 1 transfer(s) with no id" in caplog.text
    assert summary["has_fabric_events"] is True


def test_summary_reports_no_fabric_events_when_none_are_fabric(tmp_path):
    obj = _make_npe_object(n_transfers=3)
    obj["noc_transfers"][0]["fabric_event_type"] = False
    npe_path = _write_npe(tmp_path, obj)

    summary = read_summary(ensure_index(npe_path))

    assert summary["has_fabric_events"] is False


def test_summary_reports_no_fabric_events_for_an_empty_trace(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object(n_transfers=0, n_timesteps=0))

    summary = read_summary(ensure_index(npe_path))

    assert summary["has_fabric_events"] is False


def test_summary_max_link_demand_values(tmp_path):
    # Values, not just array lengths: idle step 0 has no link_demand and no source
    # scalar → derived None; active steps derive the worst-link scalar from
    # link_demand (source omits it) in percent, so the timeline heat-bar fallback
    # stays consistent with the per-link values the window serves. A broken
    # derivation would silently paint the fallback rows wrong.
    db_path = ensure_index(_write_npe(tmp_path, _make_npe_object(n_timesteps=4)))
    max_demand = read_summary(db_path)["timesteps"]["max_link_demand"]
    window = read_window(db_path, 1)

    assert max_demand[0] is None
    # 224.8 bytes per cycle of the 30 a Wormhole link carries.
    assert max_demand[1] == 749.333
    assert window is not None
    assert window["timestep"]["link_demand"] == [[0, 0, 0, "NOC0_EAST", 749.333]]


def test_an_index_of_unknown_bandwidth_serves_no_percentage(tmp_path):
    """Its rows left in bytes per cycle would be shown as a percentage. #2826"""
    obj = _make_npe_object(n_transfers=1, n_timesteps=2)
    obj["common_info"]["arch"] = "quasar"
    db_path = ensure_index(_write_npe(tmp_path, obj))
    window = read_window(db_path, 1)

    assert window is not None
    assert window["timestep"]["link_demand"] == [[0, 0, 0, "NOC0_EAST", UNKNOWN_DEMAND]]
    max_demand = read_summary(db_path)["timesteps"]["max_link_demand"]
    assert list(max_demand) == [None, UNKNOWN_DEMAND]


def test_the_summarys_worst_link_is_the_one_its_window_serves(tmp_path):
    """Cutting a value already rounded to three decimals can take a thousandth off it:
    int(1.001 * 1000) is 1000."""
    obj = _make_npe_object(n_transfers=1, n_timesteps=200)
    for t, step in enumerate(obj["timestep_data"]):
        busiest = 0.3 + t * 0.0003
        step["link_demand"] = [
            [0, 0, x, "NOC0_EAST", demand]
            for x, demand in enumerate((busiest / 2, busiest, busiest / 4))
        ]
    db_path = ensure_index(_write_npe(tmp_path, obj))

    served = [
        max(row[4] for row in window["timestep"]["link_demand"])
        for window in (read_window(db_path, t) for t in range(200))
        if window is not None
    ]

    assert served[1] == 1.001
    assert list(read_summary(db_path)["timesteps"]["max_link_demand"]) == served


def test_read_window_resolves_active_transfers(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object(n_transfers=3, n_timesteps=4))
    db_path = ensure_index(npe_path)

    window = read_window(db_path, 1)
    assert window is not None
    assert window["t"] == 1
    assert window["timestep"]["active_transfers"] == [0, 1, 2]
    assert len(window["transfers"]) == 3
    assert {tr["id"] for tr in window["transfers"]} == {0, 1, 2}
    # Idle step has no transfers.
    idle = read_window(db_path, 0)
    assert idle is not None
    assert idle["transfers"] == []


def test_read_summary_empty_trace(tmp_path):
    # A valid but empty trace: the columnar summary must round-trip to 7 empty
    # arrays + n_timesteps 0 (not raise), so the client can render an empty state.
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=0))
    summary = read_summary(ensure_index(npe_path))

    assert summary["n_timesteps"] == 0
    timesteps = summary["timesteps"]
    for key in (
        "start_cycle",
        "end_cycle",
        "avg_link_demand",
        "avg_link_util",
        "max_link_demand",
        "mcast_write_link_util",
        "active_count",
    ):
        assert len(timesteps[key]) == 0


def test_read_window_strips_trailing_null_scope(tmp_path):
    # A report that carries an explicit null fabric-scope must reach the wire as a
    # 5-tuple, not [..., null] — the frontend reads slot 5 as unset only when it's
    # absent (undefined), and a null would mis-annotate the scope.
    obj = _make_npe_object(n_transfers=1, n_timesteps=2)
    obj["timestep_data"][1]["link_demand"] = [[0, 0, 0, "NOC0_EAST", 10.0, None]]
    db_path = ensure_index(_write_npe(tmp_path, obj))

    window = read_window(db_path, 1)
    assert window is not None
    row = window["timestep"]["link_demand"][0]
    assert len(row) == 5
    assert row == [0, 0, 0, "NOC0_EAST", 33.333]


def test_read_window_out_of_range_returns_none(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=2))
    db_path = ensure_index(npe_path)
    assert read_window(db_path, 99) is None
    assert read_window(db_path, -1) is None


def test_read_window_chunks_large_active_id_list(tmp_path):
    # More active transfers than SQLITE_MAX_VARIABLE_NUMBER would allow in a single
    # IN(...) — must be chunked, not raise OperationalError.
    n = 2500
    obj = _make_npe_object(n_transfers=n, n_timesteps=1)
    obj["timestep_data"][0]["active_transfers"] = list(range(n))
    obj["timestep_data"][0]["link_demand"] = [[0, 0, 0, "NOC0_EAST", 10.0]]
    db_path = ensure_index(_write_npe(tmp_path, obj))

    window = read_window(db_path, 0)
    assert window is not None
    assert len(window["transfers"]) == n


def test_zst_source_round_trips(tmp_path):
    # Production reports are zstd-compressed (.npeviz.zst); the .json fixtures skip
    # the zstd.uncompress branch of load_npe_object entirely, so cover it here.
    npe_path = _write_npe_zst(tmp_path, _make_npe_object(n_transfers=3, n_timesteps=4))
    db_path = ensure_index(npe_path)

    summary = read_summary(db_path)
    assert summary["n_timesteps"] == 4
    window = read_window(db_path, 1)
    assert window is not None
    assert len(window["transfers"]) == 3


def test_index_rebuilds_on_source_mtime_change(tmp_path):
    # The re-upload path: same filename, new contents. Freshness keys on the
    # source's identity, so a rewritten file must invalidate the cache even though
    # INDEX_VERSION is unchanged.
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=3))
    assert read_summary(ensure_index(npe_path))["n_timesteps"] == 3

    # Rewrite the same path with a different shape; force a strictly newer mtime so
    # the test doesn't flake when both writes land in the same filesystem tick.
    Path(npe_path).write_bytes(orjson.dumps(_make_npe_object(n_timesteps=7)))
    future = time.time() + 10
    os.utime(npe_path, (future, future))

    assert read_summary(ensure_index(npe_path))["n_timesteps"] == 7


def test_an_index_given_a_path_is_built_there_and_not_beside_the_trace(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=3))
    cached = tmp_path / "cache" / "nested" / "trace.npeidx.sqlite"

    assert ensure_index(npe_path, cached) == cached
    assert read_summary(cached)["n_timesteps"] == 3
    assert not get_index_path(npe_path).exists()


def test_an_index_given_a_path_is_reused_while_fresh_and_rebuilt_when_not(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=3))
    cached = tmp_path / "cache" / "trace.npeidx.sqlite"
    ensure_index(npe_path, cached)
    built_at = cached.stat().st_mtime_ns

    ensure_index(npe_path, cached)
    assert cached.stat().st_mtime_ns == built_at

    Path(npe_path).write_bytes(orjson.dumps(_make_npe_object(n_timesteps=7)))
    future = time.time() + 10
    os.utime(npe_path, (future, future))
    assert read_summary(ensure_index(npe_path, cached))["n_timesteps"] == 7


def test_a_cached_index_path_is_stable_and_differs_between_folders(tmp_path):
    cache = tmp_path / "cache"
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = Path(_write_npe(tmp_path / "a", _make_npe_object()))
    second = Path(_write_npe(tmp_path / "b", _make_npe_object()))

    assert get_cached_index_path(first, cache) == get_cached_index_path(first, cache)
    assert get_cached_index_path(first, cache) != get_cached_index_path(second, cache)
    assert get_cached_index_path(first, cache).parent == cache


def test_a_trace_replaced_with_its_mtime_kept_is_rebuilt(tmp_path):
    """As archive extraction, `cp -p` and `rsync -a` replace one: the mtime alone
    would serve the old trace's index."""
    folder = tmp_path / "npe_viz"
    folder.mkdir()
    cache = tmp_path / "cache"
    npe_path = Path(_write_npe(folder, _make_npe_object(n_timesteps=7)))
    cached = get_cached_index_path(npe_path, cache)
    assert read_summary(ensure_index(str(npe_path), cached))["n_timesteps"] == 7
    kept = npe_path.stat()

    npe_path.unlink()
    _write_npe(folder, _make_npe_object(n_timesteps=3))
    os.utime(npe_path, ns=(kept.st_atime_ns, kept.st_mtime_ns))
    assert npe_path.stat().st_mtime_ns == kept.st_mtime_ns

    assert read_summary(ensure_index(str(npe_path), cached))["n_timesteps"] == 3


def test_a_link_and_its_target_share_one_cached_index(tmp_path):
    folder = tmp_path / "npe_viz"
    folder.mkdir()
    target = Path(_write_npe(folder, _make_npe_object()))
    link = folder / "link.json"
    link.symlink_to(target.name)

    assert get_cached_index_path(link, tmp_path) == get_cached_index_path(
        target, tmp_path
    )


def test_traces_in_one_folder_get_distinct_full_length_index_names(tmp_path):
    first = Path(_write_npe(tmp_path, _make_npe_object(), "a.json"))
    second = Path(_write_npe(tmp_path, _make_npe_object(), "b.json"))
    names = {get_cached_index_path(p, tmp_path / "cache").name for p in (first, second)}

    assert len(names) == 2
    assert all(len(name) == 16 + len(npe_index.INDEX_SUFFIX) for name in names)


def test_cached_index_paths_names_each_trace_in_the_folder_once(tmp_path):
    folder = tmp_path / "npe_viz"
    folder.mkdir()
    cache = tmp_path / "cache"
    first = Path(_write_npe(folder, _make_npe_object(), "a.json"))
    second = Path(_write_npe(folder, _make_npe_object(), "b.json"))
    (folder / "to-a.json").symlink_to("a.json")
    outside = Path(_write_npe(tmp_path, _make_npe_object(), "outside.json"))
    (folder / "out.json").symlink_to(outside)
    (folder / "sub").mkdir()

    assert cached_index_paths(folder, cache) == sorted(
        [get_cached_index_path(first, cache), get_cached_index_path(second, cache)]
    )


def test_cached_index_paths_is_empty_for_a_missing_folder(tmp_path):
    assert cached_index_paths(tmp_path / "absent", tmp_path / "cache") == []


def test_remove_cached_indexes_removes_each_index_and_its_lock(tmp_path):
    cache = tmp_path / "cache"
    npe_path = Path(_write_npe(tmp_path, _make_npe_object()))
    built = ensure_index(str(npe_path), get_cached_index_path(npe_path, cache))
    Path(f"{built}.lock").touch()
    kept = cache / f"other{npe_index.INDEX_SUFFIX}"
    kept.touch()

    remove_cached_indexes([built, cache / f"never-built{npe_index.INDEX_SUFFIX}"])

    assert sorted(p.name for p in cache.iterdir()) == [kept.name]


def _cached_traces(tmp_path: Path, names: List[str]) -> Tuple[Path, List[Path]]:
    """Traces of one report's `npe_viz` folder, each indexed in the cache folder and
    last used minutes ago, least recently first. Returns the cache folder and the
    indexes."""
    folder = tmp_path / "npe_viz"
    folder.mkdir(exist_ok=True)
    cache = tmp_path / "cache"
    indexes = []
    for position, name in enumerate(names):
        trace = Path(_write_npe(folder, _make_npe_object(), name))
        built = ensure_index(str(trace), get_cached_index_path(trace, cache))
        _last_used(built, 100 * (len(names) - position) + 100)
        indexes.append(built)
    return cache, indexes


def _last_used(index: Path, seconds_ago: float) -> None:
    used = time.time() - seconds_ago
    os.utime(index, (used, used))


def _build_another(tmp_path: Path, cache: Path, max_bytes: int) -> Path:
    trace = Path(_write_npe(tmp_path / "npe_viz", _make_npe_object(), "new.json"))
    return ensure_index(str(trace), get_cached_index_path(trace, cache), max_bytes)


def _cache_names(cache: Path) -> List[str]:
    return sorted(path.name for path in cache.iterdir())


def _files_of(*indexes: Path) -> List[str]:
    return sorted(
        name for index in indexes for name in (index.name, f"{index.name}.lock")
    )


def _held_fd(fd: Optional[int]) -> int:
    assert fd is not None
    return fd


_needs_flock = pytest.mark.skipif(npe_index.fcntl is None, reason="needs flock")


def test_a_build_evicts_the_least_recently_used_indexes_to_the_cap(tmp_path):
    cache, (oldest, older, newest) = _cached_traces(tmp_path, ["a", "b", "c"])
    size = newest.stat().st_size

    # Room for two indexes of this size, so the oldest two make way for the fourth.
    built = _build_another(tmp_path, cache, max_bytes=int(size * 2.5))

    assert _cache_names(cache) == _files_of(newest, built)


def test_an_index_read_is_kept_over_one_used_longer_ago(tmp_path):
    cache, (oldest, newer) = _cached_traces(tmp_path, ["a", "b"])
    with held_index(str(tmp_path / "npe_viz" / "a"), oldest):
        pass

    built = _build_another(tmp_path, cache, max_bytes=oldest.stat().st_size * 2)

    assert _cache_names(cache) == _files_of(oldest, built)


def test_an_index_used_in_the_last_minute_is_not_evicted(tmp_path):
    """It may have just been built, for a request yet to take its read lock."""
    cache, (old, recent) = _cached_traces(tmp_path, ["a", "b"])
    _last_used(recent, npe_index._RECENT_USE_SECONDS / 2)

    built = _build_another(tmp_path, cache, max_bytes=1)

    assert _cache_names(cache) == _files_of(recent, built)


def test_a_read_refreshes_an_index_only_once_its_use_is_stale(tmp_path):
    cache, (index,) = _cached_traces(tmp_path, ["a"])
    trace = str(tmp_path / "npe_viz" / "a")
    with held_index(trace, index):
        pass
    refreshed = index.stat().st_mtime_ns
    _last_used(index, 1)
    recent = index.stat().st_mtime_ns

    with held_index(trace, index):
        pass

    assert refreshed > recent
    assert index.stat().st_mtime_ns == recent


def test_the_index_just_built_is_kept_even_past_the_cap(tmp_path):
    cache, _ = _cached_traces(tmp_path, ["a"])

    built = _build_another(tmp_path, cache, max_bytes=1)

    assert _cache_names(cache) == _files_of(built)


def test_a_build_without_a_cap_evicts_nothing(tmp_path):
    cache, indexes = _cached_traces(tmp_path, ["a", "b"])
    trace = Path(_write_npe(tmp_path / "npe_viz", _make_npe_object(), "new.json"))

    built = ensure_index(str(trace), get_cached_index_path(trace, cache))

    assert _cache_names(cache) == _files_of(*indexes, built)


def test_eviction_without_flock_still_evicts_least_recently_used(tmp_path, monkeypatch):
    cache, (oldest, older, newest) = _cached_traces(tmp_path, ["a", "b", "c"])
    monkeypatch.setattr(npe_index, "fcntl", None)

    built = _build_another(tmp_path, cache, max_bytes=int(newest.stat().st_size * 2.5))

    # A build without flock makes no lock file.
    assert _cache_names(cache) == sorted(_files_of(newest) + [built.name])


@_needs_flock
def test_an_index_being_read_is_not_evicted_and_the_excess_is_reported(
    tmp_path, caplog
):
    cache, (oldest, newer) = _cached_traces(tmp_path, ["a", "b"])
    trace = tmp_path / "npe_viz" / "a"
    _last_used(oldest, 600)

    with caplog.at_level(logging.WARNING, logger=npe_index.__name__):
        with held_index(str(trace), oldest) as held:
            _last_used(held, 600)
            built = _build_another(tmp_path, cache, max_bytes=1)
            assert read_summary(held)["n_timesteps"] == 4

    assert _cache_names(cache) == _files_of(oldest, built)
    assert f"{cache}" in caplog.text and "past 1" in caplog.text


@_needs_flock
def test_an_index_being_built_is_not_evicted_nor_its_temporary_file(tmp_path):
    """Another worker's build holds the index's lock and writes a temporary file."""
    cache, (building,) = _cached_traces(tmp_path, ["a"])
    temporary = cache / f"{building.name}.k3j2.tmp"
    temporary.write_bytes(b"half an index")
    fd = _held_fd(npe_index._take_lock(building, npe_index.fcntl.LOCK_EX, wait=False))
    try:
        built = _build_another(tmp_path, cache, max_bytes=1)
    finally:
        os.close(fd)

    assert _cache_names(cache) == sorted(_files_of(building, built) + [temporary.name])


@_needs_flock
def test_a_first_build_in_progress_keeps_its_temporary_file(tmp_path):
    """A first build holds the lock and writes a temporary file before any index
    exists, so the scan finds it as a leftover; its lock alone keeps it."""
    cache, _ = _cached_traces(tmp_path, ["a"])
    building = cache / f"{'0' * 16}{npe_index.INDEX_SUFFIX}"
    temporary = cache / f"{building.name}.k3j2.tmp"
    temporary.write_bytes(b"half an index")
    fd = _held_fd(npe_index._take_lock(building, npe_index.fcntl.LOCK_EX, wait=False))
    try:
        built = _build_another(tmp_path, cache, max_bytes=1)
    finally:
        os.close(fd)

    assert _cache_names(cache) == sorted(
        _files_of(built) + [f"{building.name}.lock", temporary.name]
    )


def test_an_evicted_index_takes_its_temporary_files_with_it(tmp_path):
    cache, (index,) = _cached_traces(tmp_path, ["a"])
    temporary = cache / f"{index.name}.k3j2.tmp"
    temporary.write_bytes(b"half a rebuild")

    built = _build_another(tmp_path, cache, max_bytes=1)

    assert _cache_names(cache) == _files_of(built)


def test_a_killed_builds_leftovers_are_removed_whatever_the_total(tmp_path):
    cache, (kept,) = _cached_traces(tmp_path, ["a"])
    orphan = cache / f"{'0' * 16}{npe_index.INDEX_SUFFIX}"
    Path(f"{orphan}.lock").touch()
    (cache / f"{orphan.name}.x1y2.tmp").write_bytes(b"half an index")
    unrelated = cache / "notes.txt"
    unrelated.touch()

    built = _build_another(tmp_path, cache, max_bytes=1 << 30)

    assert _cache_names(cache) == sorted(_files_of(kept, built) + [unrelated.name])


def test_an_index_that_cannot_be_removed_leaves_the_build_standing(
    tmp_path, monkeypatch
):
    cache, (stuck,) = _cached_traces(tmp_path, ["a"])
    unlink = Path.unlink

    def refuse_the_stuck_index(path, *args, **kwargs):
        if path == stuck:
            raise PermissionError(path)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_the_stuck_index)

    built = _build_another(tmp_path, cache, max_bytes=1)

    assert read_summary(built)["n_timesteps"] == 4
    assert _cache_names(cache) == _files_of(stuck, built)


def _after_the_scan(monkeypatch, change: Callable[[Path], None]) -> None:
    """Run `change` on each index as its eviction takes its lock, after the scan."""
    take_lock = npe_index._take_lock

    def changed_first(db_path, operation, wait):
        change(db_path)
        return take_lock(db_path, operation, wait)

    monkeypatch.setattr(npe_index, "_take_lock", changed_first)


@_needs_flock
def test_an_index_used_after_the_scan_is_not_evicted(tmp_path, monkeypatch):
    """Another worker read or rebuilt it between the scan and the eviction's lock."""
    cache, (index,) = _cached_traces(tmp_path, ["a"])
    scanned = index.stat().st_mtime
    # Used since the scan, though not within the last minute.
    seconds_ago = (time.time() - scanned) / 2
    assert seconds_ago > npe_index._RECENT_USE_SECONDS
    _after_the_scan(
        monkeypatch,
        lambda db_path: db_path == index and _last_used(db_path, seconds_ago),
    )

    built = _build_another(tmp_path, cache, max_bytes=1)

    assert _cache_names(cache) == _files_of(index, built)


@_needs_flock
def test_a_leftover_built_after_the_scan_is_not_removed(tmp_path, monkeypatch):
    cache, (kept,) = _cached_traces(tmp_path, ["a"])
    leftover = cache / f"{'0' * 16}{npe_index.INDEX_SUFFIX}"
    Path(f"{leftover}.lock").touch()

    def built_meanwhile(db_path: Path) -> None:
        if db_path == leftover:
            db_path.write_bytes(b"an index another worker just built")

    _after_the_scan(monkeypatch, built_meanwhile)

    built = _build_another(tmp_path, cache, max_bytes=1 << 30)

    assert _cache_names(cache) == _files_of(kept, built, leftover)


def test_without_flock_an_index_used_after_the_scan_is_not_evicted(
    tmp_path, monkeypatch
):
    """Without flock no lock is taken, so the change comes as the removal starts."""
    cache, (index,) = _cached_traces(tmp_path, ["a"])
    seconds_ago = (time.time() - index.stat().st_mtime) / 2
    assert seconds_ago > npe_index._RECENT_USE_SECONDS
    monkeypatch.setattr(npe_index, "fcntl", None)
    remove_index = npe_index._remove_index

    def used_first(db_path, **kwargs):
        if db_path == index:
            _last_used(db_path, seconds_ago)
        return remove_index(db_path, **kwargs)

    monkeypatch.setattr(npe_index, "_remove_index", used_first)

    built = _build_another(tmp_path, cache, max_bytes=1)

    # Indexed with flock, so the index has a lock file; the build without has none.
    assert _cache_names(cache) == sorted(_files_of(index) + [built.name])


def test_without_flock_the_index_just_built_is_kept_past_the_cap(tmp_path, monkeypatch):
    """With no lock and no recent-use window, only the build's own guard keeps it."""
    cache, _ = _cached_traces(tmp_path, ["a"])
    monkeypatch.setattr(npe_index, "fcntl", None)
    monkeypatch.setattr(npe_index, "_RECENT_USE_SECONDS", 0)

    built = _build_another(tmp_path, cache, max_bytes=1)

    assert _cache_names(cache) == [built.name]


def test_eviction_of_a_missing_folder_does_nothing(tmp_path):
    npe_index._evict_cached_indexes(
        tmp_path / "absent", 1, keep=tmp_path / "absent" / "x"
    )


@pytest.mark.parametrize(
    "name, index",
    [
        ("ab.npeidx.sqlite", "ab.npeidx.sqlite"),
        ("ab.npeidx.sqlite.lock", "ab.npeidx.sqlite"),
        ("ab.npeidx.sqlite.k3j2.tmp", "ab.npeidx.sqlite"),
        (
            "ab.npeidx.sqlite.cd.npeidx.sqlite.k3j2.tmp",
            "ab.npeidx.sqlite.cd.npeidx.sqlite",
        ),
        ("ab.npeidx.sqlite.k3.j2.tmp", None),
        ("ab.tmp", None),
        ("ab.lock", None),
        ("notes.txt", None),
    ],
)
def test_each_file_of_an_index_folder_is_named_for_its_index(name, index):
    assert npe_index.index_name_of(name) == index


def test_removing_a_deleted_reports_indexes_takes_their_temporary_files(tmp_path):
    cache, (index,) = _cached_traces(tmp_path, ["a"])
    (cache / f"{index.name}.k3j2.tmp").write_bytes(b"half a rebuild")

    remove_cached_indexes([index])

    assert _cache_names(cache) == []


@_needs_flock
def test_removing_an_index_in_use_leaves_its_lock_to_its_holder(tmp_path):
    """Only a lock's holder unlinks it, so a lock retaken at its path is the only one."""
    cache, (index,) = _cached_traces(tmp_path, ["a"])
    with held_index(str(tmp_path / "npe_viz" / "a"), index):
        remove_cached_indexes([index])
        assert _cache_names(cache) == [f"{index.name}.lock"]

    # Swept as a leftover once released.
    _build_another(tmp_path, cache, max_bytes=1 << 30)
    assert f"{index.name}.lock" not in _cache_names(cache)


@_needs_flock
def test_a_lock_unlinked_while_waited_on_is_taken_at_its_path_again(
    tmp_path, monkeypatch
):
    db_path = tmp_path / f"index{npe_index.INDEX_SUFFIX}"
    lock = Path(f"{db_path}.lock")
    holder = _held_fd(npe_index._take_lock(db_path, npe_index.fcntl.LOCK_EX, False))
    waiting = threading.Event()
    sleep = time.sleep
    monkeypatch.setattr(
        npe_index,
        "time",
        SimpleNamespace(
            time=time.time, sleep=lambda seconds: (waiting.set(), sleep(seconds))
        ),
    )
    checks: List[bool] = []
    is_at = npe_index._is_at
    monkeypatch.setattr(
        npe_index,
        "_is_at",
        lambda fd, path: checks.append(is_at(fd, path)) or checks[-1],
    )
    taken: List[Optional[int]] = []
    waiter = threading.Thread(
        target=lambda: taken.append(
            npe_index._take_lock(db_path, npe_index.fcntl.LOCK_SH, wait=True)
        )
    )
    waiter.start()
    assert waiting.wait(timeout=5)
    # As an eviction does: the lock file goes while still held.
    lock.unlink()
    os.close(holder)
    waiter.join(timeout=5)

    assert not waiter.is_alive()
    assert checks[0] is False and checks[-1] is True
    fd = _held_fd(taken[0])
    try:
        assert is_at(fd, lock)
    finally:
        os.close(fd)


@_needs_flock
def test_a_rebuild_waits_for_a_reader(tmp_path):
    npe_path = Path(_write_npe(tmp_path, _make_npe_object(n_timesteps=3)))
    cached = tmp_path / "cache" / f"trace{npe_index.INDEX_SUFFIX}"
    builder = threading.Thread(target=ensure_index, args=(str(npe_path), cached))

    with held_index(str(npe_path), cached) as held:
        npe_path.write_bytes(orjson.dumps(_make_npe_object(n_timesteps=7)))
        future = time.time() + 10
        os.utime(npe_path, (future, future))
        builder.start()
        time.sleep(0.2)
        assert builder.is_alive()
        assert read_summary(held)["n_timesteps"] == 3
    builder.join(timeout=10)

    assert not builder.is_alive()
    assert read_summary(cached)["n_timesteps"] == 7


def _read_by_another_worker(db_path: Path) -> int:
    """A shared hold on the index's lock, as a reader in another worker takes it."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return _held_fd(npe_index._take_lock(db_path, npe_index.fcntl.LOCK_SH, False))


@_needs_flock
def test_a_build_waiter_returns_once_another_worker_has_built_the_index(tmp_path):
    """Readers' shared holds can overlap without end, so the waiter's exclusive lock
    never gets in; it looks for the index another worker built instead."""
    npe_path = Path(_write_npe(tmp_path, _make_npe_object(n_timesteps=3)))
    cached = tmp_path / "cache" / f"trace{npe_index.INDEX_SUFFIX}"
    reader = _read_by_another_worker(cached)
    waiter = threading.Thread(target=ensure_index, args=(str(npe_path), cached))
    try:
        waiter.start()
        time.sleep(0.1)
        assert waiter.is_alive()
        npe_index._build_index(
            npe_path, cached, npe_index._source_identity(npe_path.stat())
        )
        waiter.join(timeout=5)
        assert not waiter.is_alive()
    finally:
        os.close(reader)
        waiter.join(timeout=5)


@_needs_flock
def test_a_build_waiting_on_one_index_does_not_hold_up_another(tmp_path):
    folder = tmp_path / "npe_viz"
    folder.mkdir()
    waited_on = Path(_write_npe(folder, _make_npe_object(), "a.json"))
    other = Path(_write_npe(folder, _make_npe_object(n_timesteps=5), "b.json"))
    waited_on_index = tmp_path / "cache" / f"a{npe_index.INDEX_SUFFIX}"
    other_index = tmp_path / "cache" / f"b{npe_index.INDEX_SUFFIX}"
    reader = _read_by_another_worker(waited_on_index)
    waiter = threading.Thread(
        target=ensure_index, args=(str(waited_on), waited_on_index)
    )
    builder = threading.Thread(target=ensure_index, args=(str(other), other_index))
    try:
        waiter.start()
        time.sleep(0.1)
        assert waiter.is_alive()
        builder.start()
        builder.join(timeout=5)
        assert not builder.is_alive()
        assert read_summary(other_index)["n_timesteps"] == 5
    finally:
        os.close(reader)
        waiter.join(timeout=5)
        builder.join(timeout=5)
    assert not waiter.is_alive()


def test_an_eviction_pass_lists_the_folder_once(tmp_path, monkeypatch):
    """Each index's temporary files come from the scan, not a search per removal."""
    cache, indexes = _cached_traces(tmp_path, ["a", "b", "c"])
    for index in indexes:
        (cache / f"{index.name}.k3j2.tmp").write_bytes(b"half a rebuild")
    searched: List[str] = []
    path_glob = Path.glob

    def counted_glob(path, pattern, *args, **kwargs):
        searched.append(pattern)
        return path_glob(path, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", counted_glob)

    built = _build_another(tmp_path, cache, max_bytes=1)

    assert _cache_names(cache) == _files_of(built)
    # Only the build's own look for what killed builds of its index left.
    assert searched == [f"{built.name}.*.tmp"]


@pytest.mark.parametrize("flock", [True, False], ids=["flock", "without-flock"])
def test_a_rebuild_removes_what_a_killed_build_of_its_index_left(
    tmp_path, monkeypatch, flock
):
    _flock_or_not(monkeypatch, flock)
    cache, (index,) = _cached_traces(tmp_path, ["a"])
    killed = cache / f"{index.name}.k3j2.tmp"
    killed.write_bytes(b"half a rebuild")
    another_indexes = cache / f"{'0' * 16}{npe_index.INDEX_SUFFIX}.x1y2.tmp"
    another_indexes.write_bytes(b"half an index")
    trace = tmp_path / "npe_viz" / "a"
    trace.write_bytes(orjson.dumps(_make_npe_object(n_timesteps=7)))

    # No cap, so no eviction runs to sweep it.
    ensure_index(str(trace), index)

    assert read_summary(index)["n_timesteps"] == 7
    assert not killed.exists()
    assert another_indexes.exists()


def test_a_rebuild_beside_a_trace_named_with_glob_characters_keeps_its_neighbours(
    tmp_path,
):
    """An index beside an upload takes the trace's own name, which may hold `[`."""
    npe_path = Path(
        _write_npe(tmp_path, _make_npe_object(n_timesteps=3), "run[1].json")
    )
    ensure_index(str(npe_path))
    killed = tmp_path / f"run[1].json{npe_index.INDEX_SUFFIX}.k3j2.tmp"
    killed.write_bytes(b"half a rebuild")
    # Matched by the unescaped pattern `run[1].json…`, whose `[1]` is a character class.
    neighbours = tmp_path / f"run1.json{npe_index.INDEX_SUFFIX}.x1y2.tmp"
    neighbours.write_bytes(b"half an index")
    npe_path.write_bytes(orjson.dumps(_make_npe_object(n_timesteps=7)))

    assert read_summary(ensure_index(str(npe_path)))["n_timesteps"] == 7
    assert not killed.exists()
    assert neighbours.exists()


def test_a_rebuild_keeps_the_temporary_file_of_an_index_named_after_its_own(tmp_path):
    """An upload may be named after another's index, so its index's name starts with
    that index's: `a.json.npeidx.sqlite.b.json` beside `a.json`."""
    npe_path = Path(_write_npe(tmp_path, _make_npe_object(n_timesteps=3), "a.json"))
    ensure_index(str(npe_path))
    longer = f"a.json{npe_index.INDEX_SUFFIX}.b.json{npe_index.INDEX_SUFFIX}"
    building = tmp_path / f"{longer}.k3j2.tmp"
    building.write_bytes(b"half an index")
    npe_path.write_bytes(orjson.dumps(_make_npe_object(n_timesteps=7)))

    assert read_summary(ensure_index(str(npe_path)))["n_timesteps"] == 7
    assert building.exists()


@pytest.mark.parametrize("flock", [True, False], ids=["flock", "without-flock"])
def test_a_build_waiter_keeps_the_temporary_file_of_the_build_it_waits_on(
    tmp_path, monkeypatch, flock
):
    """Leftovers are removed only under the guard, never while another build of the
    index is writing its temporary file."""
    _flock_or_not(monkeypatch, flock)
    npe_path = Path(_write_npe(tmp_path, _make_npe_object(n_timesteps=3)))
    cached = tmp_path / "cache" / f"trace{npe_index.INDEX_SUFFIX}"
    cached.parent.mkdir()
    building = cached.parent / f"{cached.name}.k3j2.tmp"
    building.write_bytes(b"half an index")
    if flock:
        fd = _held_fd(npe_index._take_lock(cached, npe_index.fcntl.LOCK_EX, False))
        release: Callable[[], None] = functools.partial(os.close, fd)
    else:
        npe_index._BUILD_LOCK.acquire()
        release = npe_index._BUILD_LOCK.release
    waiter = threading.Thread(target=ensure_index, args=(str(npe_path), cached))
    try:
        waiter.start()
        time.sleep(0.2)
        assert waiter.is_alive()
        assert building.exists()
    finally:
        release()
        waiter.join(timeout=5)

    assert not waiter.is_alive()
    # The build it waited on never finished, so it built the index and swept the file.
    assert read_summary(cached)["n_timesteps"] == 3
    assert not building.exists()


def test_held_index_builds_a_missing_index_and_holds_it(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=3))
    cached = tmp_path / "cache" / f"trace{npe_index.INDEX_SUFFIX}"

    with held_index(npe_path, cached) as held:
        assert held == cached
        assert read_summary(held)["n_timesteps"] == 3


def test_held_index_gives_up_on_an_index_evicted_each_time_it_is_built(
    tmp_path, monkeypatch
):
    npe_path = _write_npe(tmp_path, _make_npe_object())
    builds = _counted_builds(monkeypatch)
    ensure = npe_index.ensure_index

    def evicted_at_once(npe_path, db_path=None, max_cache_bytes=None):
        built = ensure(npe_path, db_path, max_cache_bytes)
        built.unlink()
        return built

    monkeypatch.setattr(npe_index, "ensure_index", evicted_at_once)

    with pytest.raises(IndexUnavailable, match="evicted"):
        with held_index(npe_path):
            pass
    assert len(builds) == npe_index._HOLD_ATTEMPTS


def test_held_index_holds_an_index_that_survives_its_last_permitted_build(
    tmp_path, monkeypatch
):
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=3))
    builds = _counted_builds(monkeypatch)
    ensure = npe_index.ensure_index

    def evicted_until_the_last_build(npe_path, db_path=None, max_cache_bytes=None):
        built = ensure(npe_path, db_path, max_cache_bytes)
        if len(builds) < npe_index._HOLD_ATTEMPTS:
            built.unlink()
        return built

    monkeypatch.setattr(npe_index, "ensure_index", evicted_until_the_last_build)

    with held_index(npe_path) as held:
        assert read_summary(held)["n_timesteps"] == 3
    assert len(builds) == npe_index._HOLD_ATTEMPTS


def test_held_index_builds_once_for_a_trace_that_changes_while_indexed(
    tmp_path, monkeypatch
):
    npe_path = _write_npe(tmp_path, _make_npe_object())
    builds = _counted_builds(monkeypatch)
    ensure = npe_index.ensure_index

    def changed_meanwhile(npe_path, db_path=None, max_cache_bytes=None):
        built = ensure(npe_path, db_path, max_cache_bytes)
        future = time.time() + 10 * len(builds)
        os.utime(npe_path, (future, future))
        return built

    monkeypatch.setattr(npe_index, "ensure_index", changed_meanwhile)

    with pytest.raises(IndexUnavailable, match="changed"):
        with held_index(npe_path):
            pass
    assert len(builds) == 1


@pytest.mark.parametrize("top_level", [[], [1, 2], "text", 3])
def test_a_trace_that_is_no_json_object_is_refused(tmp_path, top_level):
    npe_path = tmp_path / "manifest.json"
    npe_path.write_bytes(orjson.dumps(top_level))

    with pytest.raises(NotATrace):
        ensure_index(str(npe_path), tmp_path / "cache" / "index.sqlite")


def test_build_skips_transfer_without_id(tmp_path):
    # A transfer missing 'id' must not KeyError the whole build — that failure is
    # cached and would 500 the report permanently on both routes, while the
    # whole-file path renders it. Skip the malformed transfer, keep the rest.
    obj = _make_npe_object(n_transfers=2, n_timesteps=2)
    obj["noc_transfers"].append(
        {"src": [0, 0, 0], "dst": [[0, 1, 1]], "total_bytes": 64, "route": []}
    )
    db_path = ensure_index(_write_npe(tmp_path, obj))  # must not raise

    assert read_summary(db_path)["n_timesteps"] == 2
    window = read_window(db_path, 1)
    assert window is not None
    assert {tr["id"] for tr in window["transfers"]} == {0, 1}


def test_index_rebuilds_on_version_bump(tmp_path, monkeypatch):
    npe_path = _write_npe(tmp_path, _make_npe_object())
    ensure_index(npe_path)

    calls = []
    real_build = npe_index._build_index

    def counting_build(*args, **kwargs):
        calls.append(1)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(npe_index, "_build_index", counting_build)

    # Same version → cache hit, no rebuild.
    ensure_index(npe_path)
    assert calls == []

    # Bumped version → stale cache, rebuild.
    monkeypatch.setattr(npe_index, "INDEX_VERSION", INDEX_VERSION + 1)
    ensure_index(npe_path)
    assert len(calls) == 1


def _flock_or_not(monkeypatch, flock: bool) -> None:
    """Run as with flock, or as a Windows install without it."""
    if flock and npe_index.fcntl is None:
        pytest.skip("needs flock")
    if not flock:
        monkeypatch.setattr(npe_index, "fcntl", None)


@pytest.mark.parametrize("flock", [True, False], ids=["flock", "without-flock"])
def test_concurrent_ensure_index_builds_once(tmp_path, monkeypatch, flock):
    _flock_or_not(monkeypatch, flock)
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=6))

    calls = []
    building = threading.Event()
    real_build = npe_index._build_index

    def counting_build(*args, **kwargs):
        calls.append(1)
        building.set()
        try:
            # Long enough for the waiters to look again while it runs.
            time.sleep(0.1)
            return real_build(*args, **kwargs)
        finally:
            building.clear()

    monkeypatch.setattr(npe_index, "_build_index", counting_build)
    # The guard's freshness checks made while the build runs: without flock a waiter's
    # would hold the old index open, which Windows refuses to let the build's swap
    # replace.
    checked_while_building: List[bool] = []
    build_guard = npe_index._build_guard

    def recorded_guard(db_path, is_fresh):
        def recorded_is_fresh():
            checked_while_building.append(building.is_set())
            return is_fresh()

        return build_guard(db_path, recorded_is_fresh)

    monkeypatch.setattr(npe_index, "_build_guard", recorded_guard)

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    results: list = []

    def worker():
        barrier.wait()  # release all threads onto the cold cache at once
        results.append(ensure_index(npe_path))

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Single-flight: exactly one build despite the concurrent cold-cache stampede.
    assert len(calls) == 1
    # Every worker got a usable, non-corrupt index.
    summary = read_summary(results[0])
    assert summary["n_timesteps"] == 6
    assert len(results) == n_threads
    if not flock:
        assert not any(checked_while_building)


@pytest.mark.parametrize("flock", [True, False], ids=["flock", "without-flock"])
def test_a_failed_build_releases_the_guard(tmp_path, monkeypatch, flock):
    _flock_or_not(monkeypatch, flock)
    npe_path = _write_npe(tmp_path, _make_npe_object(n_timesteps=3))
    cached = tmp_path / "cache" / f"trace{npe_index.INDEX_SUFFIX}"
    real_build = npe_index._build_index

    def failing_build(*args, **kwargs):
        raise RuntimeError("build failed")

    monkeypatch.setattr(npe_index, "_build_index", failing_build)
    with pytest.raises(RuntimeError):
        ensure_index(npe_path, cached)

    assert not npe_index._BUILD_LOCK.locked()
    if flock:
        fd = npe_index._take_lock(cached, npe_index.fcntl.LOCK_EX, wait=False)
        assert fd is not None
        os.close(fd)
    monkeypatch.setattr(npe_index, "_build_index", real_build)
    assert read_summary(ensure_index(npe_path, cached))["n_timesteps"] == 3


def _row_count(db_path: Path, table: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _set_meta(db_path: Path, key: str, value) -> None:
    execute(db_path, "UPDATE meta SET value = ? WHERE key = ?", value, key)


def _counted_builds(monkeypatch) -> list:
    builds: list = []
    real_build = npe_index._build_index

    def counting_build(*args, **kwargs):
        builds.append(1)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(npe_index, "_build_index", counting_build)
    return builds


_NOT_CURRENT = {
    "stale-version": lambda npe_path, db_path: _set_meta(
        db_path, "index_version", str(INDEX_VERSION - 1)
    ),
    # By number, so that a lost bump is noticed: version 7 holds link demand in bytes
    # per cycle, which would be shown as a percentage. #2826
    "version-7": lambda npe_path, db_path: _set_meta(db_path, "index_version", "7"),
    "other-source": lambda npe_path, db_path: _set_meta(
        db_path, "source_identity", _source_identity(Path(npe_path).stat()) + "0"
    ),
    "not-sqlite": lambda npe_path, db_path: db_path.write_bytes(b"not an index " * 64),
    "empty-file": lambda npe_path, db_path: db_path.write_bytes(b""),
    "text-version": lambda npe_path, db_path: _set_meta(
        db_path, "index_version", "abc"
    ),
    "null-version": lambda npe_path, db_path: _set_meta(db_path, "index_version", None),
    "text-source": lambda npe_path, db_path: _set_meta(
        db_path, "source_identity", "abc"
    ),
    "null-source": lambda npe_path, db_path: _set_meta(
        db_path, "source_identity", None
    ),
    "no-source-row": lambda npe_path, db_path: execute(
        db_path, "DELETE FROM meta WHERE key = 'source_identity'"
    ),
    "no-meta-table": lambda npe_path, db_path: execute(db_path, "DROP TABLE meta"),
    "trace-gone": lambda npe_path, db_path: Path(npe_path).unlink(),
}


def test_an_index_under_a_path_with_uri_characters_is_found_and_reused(
    tmp_path, monkeypatch
):
    """The read-only check opens the index by URI, so these must not make it stale."""
    directory = tmp_path / "a b#c?d%e"
    directory.mkdir()
    npe_path = _write_npe(directory, _make_npe_object())
    built = ensure_index(npe_path)
    builds = _counted_builds(monkeypatch)

    assert fresh_index(npe_path) == built
    assert ensure_index(npe_path) == built
    assert builds == []


def test_fresh_index_is_none_without_a_sidecar(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object())
    before = listing(tmp_path)

    assert fresh_index(npe_path) is None
    assert listing(tmp_path) == before


def test_fresh_index_is_none_for_a_missing_trace(tmp_path):
    assert fresh_index(str(tmp_path / "absent.json")) is None
    assert listing(tmp_path) == {}


@pytest.mark.parametrize("damage", list(_NOT_CURRENT.values()), ids=list(_NOT_CURRENT))
def test_fresh_index_is_none_for_an_index_that_is_not_current(tmp_path, damage):
    npe_path = _write_npe(tmp_path, _make_npe_object())
    damage(npe_path, ensure_index(npe_path))
    before = listing(tmp_path)

    assert fresh_index(npe_path) is None
    assert listing(tmp_path) == before


def test_fresh_index_names_a_current_index_without_touching_it(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object())
    db_path = ensure_index(npe_path)
    before = listing(tmp_path)

    assert fresh_index(npe_path) == db_path == get_index_path(npe_path)
    assert listing(tmp_path) == before


@pytest.mark.parametrize("value", ["abc", None], ids=["text", "null"])
@pytest.mark.parametrize("key", ["index_version", "source_identity"])
def test_ensure_index_rebuilds_over_damaged_meta(tmp_path, monkeypatch, key, value):
    # int() of a damaged row used to raise out of every request on the report.
    npe_path = _write_npe(tmp_path, _make_npe_object())
    db_path = ensure_index(npe_path)
    _set_meta(db_path, key, value)
    builds = _counted_builds(monkeypatch)

    assert ensure_index(npe_path) == db_path
    assert len(builds) == 1
    assert fresh_index(npe_path) == db_path


@pytest.mark.parametrize(
    "name, content",
    [
        ("trace.json", b'{"timestep_data": []}'),
        ("trace.npeviz", b' \n\t\r{"timestep_data": []}'),
        ("trace.npeviz.zst", zstd.compress(b'{"timestep_data": []}')),
    ],
    ids=["json", "json-after-whitespace", "zst"],
)
def test_a_trace_starts_as_a_json_object_or_a_zstd_frame(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content)

    assert looks_like_trace(path) is True


@pytest.mark.parametrize(
    "name, content",
    [
        ("trace.json", b'[{"timestep_data": []}]'),
        ("trace.json", b""),
        ("trace.json", b" \n "),
        ("trace.json", zstd.compress(b"{}")),
        ("trace.zst", b'{"timestep_data": []}'),
        ("trace.zst", ZSTD_MAGIC[:3]),
    ],
    ids=[
        "json-list",
        "empty",
        "whitespace",
        "zstd-named-json",
        "json-named-zst",
        "cut-magic",
    ],
)
def test_a_file_that_does_not_start_as_a_trace_is_not_one(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content)

    assert looks_like_trace(path) is False


@pytest.mark.parametrize("name", ["trace.json", "trace.zst"])
def test_a_sqlite_file_is_not_a_trace(tmp_path, name):
    path = tmp_path / name
    execute(path, "CREATE TABLE timestep_data (t INTEGER)")

    assert looks_like_trace(path) is False


def test_a_missing_file_or_a_directory_is_not_a_trace(tmp_path):
    (tmp_path / "trace.json").mkdir()

    assert looks_like_trace(tmp_path / "absent.json") is False
    assert looks_like_trace(tmp_path / "trace.json") is False


def _content(size: int) -> bytes:
    return (b'{"pad": "' + b"0123456789abcdef" * (size // 16 + 1))[:size]


def test_trace_size_of_json_is_the_file_size(tmp_path):
    path = Path(_write_npe(tmp_path, _make_npe_object()))

    assert trace_size(path) == path.stat().st_size


@pytest.mark.parametrize("level", [1, 19])
@pytest.mark.parametrize("size", [0, 200, 255, 256, 300, 65_791, 65_792, 70_000])
def test_trace_size_of_a_zst_is_its_frames_declared_size(tmp_path, size, level):
    path = tmp_path / "trace.npeviz.zst"
    path.write_bytes(zstd.compress(_content(size), level))

    assert trace_size(path) == size


@pytest.mark.parametrize(
    "level, single_segment", [(19, True), (1, False)], ids=["single", "windowed"]
)
def test_trace_size_reads_frames_with_and_without_a_window_descriptor(
    tmp_path, level, single_segment
):
    size = 1 << 20
    frame = zstd.compress(_content(size), level)
    # The library picks the layout; checked so both stay covered.
    assert bool(frame[4] & 0x20) is single_segment
    path = tmp_path / "trace.npeviz.zst"
    path.write_bytes(frame)

    assert trace_size(path) == size


# Frame_Header_Descriptor field sizes by flag value (RFC 8878, 3.1.1.1.1).
_DICTIONARY_ID_BYTES = (0, 1, 2, 4)
_CONTENT_SIZE_BYTES = (0, 2, 4, 8)
_DECLARED_BY_WIDTH = {0: 0, 1: 200, 2: 65_791, 4: 3 << 30, 8: 1 << 40}


def _frame_header(size_flag: int, single_segment: bool, dictionary_flag: int) -> bytes:
    width = _CONTENT_SIZE_BYTES[size_flag] or (1 if single_segment else 0)
    size = _DECLARED_BY_WIDTH[width]
    descriptor = size_flag << 6 | (0x20 if single_segment else 0) | dictionary_flag
    return (
        ZSTD_MAGIC
        + bytes([descriptor])
        + (b"" if single_segment else b"\x58")
        + b"\xab" * _DICTIONARY_ID_BYTES[dictionary_flag]
        + (size - 256 if width == 2 else size).to_bytes(width, "little")
    )


@pytest.mark.parametrize(
    "size_flag, single_segment, dictionary_flag",
    [
        (size_flag, single_segment, dictionary_flag)
        for size_flag in range(4)
        for single_segment in (True, False)
        for dictionary_flag in range(4)
        if size_flag or single_segment
    ],
)
def test_trace_size_reads_every_frame_header_layout(
    tmp_path, size_flag, single_segment, dictionary_flag
):
    path = tmp_path / "trace.zst"
    path.write_bytes(_frame_header(size_flag, single_segment, dictionary_flag))
    width = _CONTENT_SIZE_BYTES[size_flag] or 1

    assert trace_size(path) == _DECLARED_BY_WIDTH[width]


@pytest.mark.parametrize(
    "head",
    [
        *(_frame_header(0, False, dictionary_flag) for dictionary_flag in range(4)),
        _frame_header(3, False, 3)[:-1],
        ZSTD_MAGIC + b"\x20",
        b"\x50\x2a\x4d\x18" + b"\x08" * 14,
        b'{"timestep_data": []}',
    ],
    ids=[
        *(f"no-size-dictionary-{flag}" for flag in range(4)),
        "cut-header",
        "short",
        "skippable-frame",
        "json",
    ],
)
def test_trace_size_is_none_where_a_zst_declares_no_size(tmp_path, head):
    path = tmp_path / "trace.zst"
    path.write_bytes(head)

    assert trace_size(path) is None


_SKIPPABLE = [
    (magic).to_bytes(4, "little") + b"\x03\x00\x00\x00abc"
    for magic in (0x184D2A50, 0x184D2A5F)
]


def _block(content: bytes, last: bool, rle: bool = False) -> bytes:
    header = len(content) << 3 | (0x02 if rle else 0) | (0x01 if last else 0)
    return header.to_bytes(3, "little") + (content[:1] if rle else content)


def _hand_frame(blocks: list, checksum: bool) -> bytes:
    """A single-segment frame declaring its 4-byte size, as the blocks give it."""
    size = sum(len(content) for content, _ in blocks)
    descriptor = 2 << 6 | 0x20 | (0x04 if checksum else 0)
    body = b"".join(
        _block(content, index == len(blocks) - 1, rle)
        for index, (content, rle) in enumerate(blocks)
    )
    return (
        ZSTD_MAGIC
        + bytes([descriptor])
        + size.to_bytes(4, "little")
        + body
        + (b"\xde\xad\xbe\xef" if checksum else b"")
    )


def test_trace_size_sums_every_frame_as_the_library_decompresses_them(tmp_path):
    parts = [_content(200), _content(70_000), b" " * 3]
    path = tmp_path / "trace.npeviz.zst"
    path.write_bytes(b"".join(zstd.compress(part) for part in parts))

    assert trace_size(path) == sum(map(len, parts))
    assert trace_size(path) == len(zstd.uncompress(path.read_bytes()))


def test_trace_size_skips_skippable_frames_as_the_library_does(tmp_path):
    data = _content(70_000)
    path = tmp_path / "trace.npeviz.zst"
    path.write_bytes(_SKIPPABLE[0] + zstd.compress(data) + _SKIPPABLE[1])

    assert trace_size(path) == len(data) == len(zstd.uncompress(path.read_bytes()))


@pytest.mark.parametrize("checksum", [False, True])
def test_trace_size_walks_raw_and_rle_blocks_to_the_next_frame(tmp_path, checksum):
    blocks = [(b"a" * 100, False), (b"b" * 5000, True), (b"c" * 7, False)]
    path = tmp_path / "trace.zst"
    path.write_bytes(_hand_frame(blocks, checksum) + zstd.compress(_content(300)))

    assert trace_size(path) == 5107 + 300


@pytest.mark.parametrize(
    "tail",
    [
        _frame_header(0, False, 0) + _block(b"x" * 10, last=True),
        b"\x00\x01",
        b"junk-after-the-frames",
        _SKIPPABLE[0][:6],
        _frame_header(2, True, 0) + (0x07).to_bytes(3, "little"),
    ],
    ids=[
        "unsized-frame",
        "trailing-bytes",
        "trailing-text",
        "cut-skippable",
        "reserved",
    ],
)
def test_trace_size_is_none_where_any_frame_cannot_be_bounded(tmp_path, tail):
    path = tmp_path / "trace.zst"
    path.write_bytes(zstd.compress(_content(200)) + tail)

    assert trace_size(path) is None


def test_trace_size_gives_up_past_its_budget_of_frames_and_blocks(
    tmp_path, monkeypatch
):
    path = tmp_path / "trace.zst"
    path.write_bytes(_hand_frame([(b"a", False)] * 4, checksum=False))
    monkeypatch.setattr(npe_index, "_ZSTD_MAX_PARTS", 4)
    assert trace_size(path) is None

    monkeypatch.setattr(npe_index, "_ZSTD_MAX_PARTS", 5)
    assert trace_size(path) == 4


@pytest.mark.parametrize("name", ["absent.json", "absent.zst"])
def test_trace_size_of_a_missing_file_raises(tmp_path, name):
    # `noc_congestion` refuses on an OSError; a None would let it read the file.
    with pytest.raises(OSError):
        trace_size(tmp_path / name)


def _refusal(
    read: Callable[[Path, int], object], path: Path, max_bytes: int
) -> Optional[Tuple[type, tuple]]:
    try:
        read(path, max_bytes)
    except TraceRefused as refusal:
        if isinstance(refusal, TraceTooLarge):
            return TraceTooLarge, (refusal.size, refusal.max_bytes, refusal.compressed)
        return type(refusal), ()
    return None


_PAYLOAD = orjson.dumps(_make_npe_object())
_PACKED = zstd.compress(_PAYLOAD)
_PADDED = padded_zst(_PAYLOAD)
_JSON_PAST = (TraceTooLarge, (len(_PAYLOAD), len(_PAYLOAD) - 1, False))


@pytest.mark.parametrize(
    "name, stored, max_bytes, refused",
    [
        ("trace.json", _PAYLOAD, len(_PAYLOAD) - 1, _JSON_PAST),
        ("trace.json", _PAYLOAD, len(_PAYLOAD), None),
        ("trace.zst", _PACKED, len(_PAYLOAD) - 1, _JSON_PAST),
        ("trace.zst", _PACKED, len(_PAYLOAD), None),
        (
            "trace.zst",
            _PADDED,
            len(_PADDED) - 1,
            (TraceTooLarge, (len(_PADDED), len(_PADDED) - 1, True)),
        ),
        ("trace.zst", _PADDED, len(_PADDED), None),
        ("trace.zst", unsized_frame(_PAYLOAD), 1 << 20, (TraceSizeUnknown, ())),
        ("trace.zst", _PAYLOAD, 1 << 20, (TraceSizeUnknown, ())),
        ("trace.zst", b"", 1 << 20, (TraceSizeUnknown, ())),
    ],
    ids=[
        "json-past",
        "json-at",
        "zst-json-past",
        "zst-json-at",
        "zst-file-past",
        "zst-file-at",
        "zst-unsized",
        "zst-plain-json",
        "zst-empty",
    ],
)
def test_the_upload_check_refuses_what_the_bounded_read_refuses(
    tmp_path, name, stored, max_bytes, refused
):
    path = tmp_path / name
    path.write_bytes(stored)

    assert _refusal(read_trace_json, path, max_bytes) == refused
    assert _refusal(check_trace_size, path, max_bytes) == refused


class _CountedReads:
    """An open file that records the bytes each read asks for, -1 for all of them."""

    def __init__(self, source: BinaryIO, asked: List[int]) -> None:
        self._source = source
        self._asked = asked

    def __enter__(self) -> "_CountedReads":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._source.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)

    def read(self, size: int = -1) -> bytes:
        self._asked.append(size)
        return self._source.read(size)


@pytest.mark.parametrize(
    "name, stored",
    [("trace.json", _PAYLOAD), ("trace.zst", _PADDED)],
    ids=["json", "padded-zst"],
)
def test_a_trace_past_the_cap_is_refused_before_its_body_is_read(
    tmp_path, monkeypatch, name, stored
):
    """Refused by its stored size, so a read asks for no more than a trace's head."""
    path = tmp_path / name
    path.write_bytes(stored)
    assert len(stored) > TRACE_HEAD_BYTES
    asked: List[int] = []
    real_open = Path.open

    def counted_open(self, *args, **kwargs):
        return _CountedReads(real_open(self, *args, **kwargs), asked)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "open", counted_open)
        with pytest.raises(TraceTooLarge):
            read_trace_json(path, len(stored) - 1)

    assert all(size >= 0 for size in asked)
    assert sum(asked) <= TRACE_HEAD_BYTES


def test_a_zst_larger_on_disk_than_the_cap_is_refused_though_its_json_fits(tmp_path):
    """Its whole file is read before its frames are, so the file is bounded first."""
    path = tmp_path / "trace.npeviz.zst"
    path.write_bytes(padded_zst(_PAYLOAD))
    stored = path.stat().st_size
    assert trace_size(path) == len(_PAYLOAD) < stored - 1

    with pytest.raises(TraceTooLarge) as refused:
        read_trace_json(path, stored - 1)

    assert (refused.value.size, refused.value.compressed) == (stored, True)
    assert read_trace_json(path, stored) == _PAYLOAD
    assert read_trace_json(path, None) == _PAYLOAD


def test_an_unbounded_read_decompresses_a_zst_whose_frames_declare_no_size(tmp_path):
    path = tmp_path / "trace.npeviz.zst"
    path.write_bytes(unsized_frame(_PAYLOAD))

    assert read_trace_json(path, None) == _PAYLOAD
    with pytest.raises(TraceSizeUnknown):
        read_trace_json(path, 1 << 30)


def test_a_trace_that_grows_while_it_is_read_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "trace.json"
    path.write_bytes(_PAYLOAD)
    # As if the first 16 bytes were all of it when its size was read.
    monkeypatch.setattr(os, "fstat", lambda fd: SimpleNamespace(st_size=16))

    with pytest.raises(TraceChanged):
        read_trace_json(path, 1 << 20)
    assert read_trace_json(path, None) == _PAYLOAD


def test_transfer_count_counts_each_id_once():
    transfers = [
        {"id": 1},
        {"id": 1},
        {"id": 2},
        {"id": 2.0},
        {"id": None},
        {"src": [0, 0, 0]},
        "7",
        7,
        None,
        [1],
    ]

    assert _transfer_count(transfers) == 2


@pytest.mark.parametrize("transfers", [None, {}, {"id": 1}, "abc", 7])
def test_transfer_count_of_anything_but_a_list_is_zero(transfers):
    assert _transfer_count(transfers) == 0


def test_transfer_count_is_the_row_count_of_the_index_it_describes(tmp_path):
    obj = _make_npe_object(n_transfers=4)
    obj["noc_transfers"] += [
        {"id": 1, "total_bytes": 64},
        {"id": 3},
        {"id": 2.0},
        {"id": None},
        {"src": [0, 0, 0]},
    ]
    db_path = ensure_index(_write_npe(tmp_path, obj))

    assert _transfer_count(obj["noc_transfers"]) == _row_count(db_path, "transfer") == 4


@pytest.mark.parametrize("spelled", ["3", " 3 ", "+3", "03", "3.0", "3e0", 3.0])
def test_transfer_count_reads_a_numeric_string_id_as_the_index_stores_it(
    tmp_path, spelled
):
    # SQLite keys both, so however the integer is spelled they agree.
    obj = _make_npe_object(n_transfers=0)
    obj["noc_transfers"] = [{"id": 3}, {"id": spelled}]
    db_path = ensure_index(_write_npe(tmp_path, obj))

    assert _transfer_count(obj["noc_transfers"]) == 1
    assert _row_count(db_path, "transfer") == 1


@pytest.mark.parametrize(
    "transfers",
    [[7], [{"id": [1]}], [{"id": "abc"}], [{"id": 1.5}], [{"id": "1_000"}]],
    ids=["not-an-object", "list-id", "text-id", "fractional-id", "underscored-id"],
)
def test_a_transfer_the_index_cannot_store_fails_its_build(tmp_path, transfers):
    # Where `_transfer_count` and `_write_index` part ways, no index exists to disagree.
    obj = _make_npe_object(n_transfers=0)
    obj["noc_transfers"] = transfers

    with pytest.raises((AttributeError, sqlite3.Error)):
        ensure_index(_write_npe(tmp_path, obj))


@pytest.mark.parametrize(
    "trace",
    [{}, {"timestep_data": {}}, {"timestep_data": None}, [], [{"timestep_data": []}]],
    ids=["no-key", "dict", "null", "empty-list", "list"],
)
def test_trace_link_demand_refuses_what_holds_no_timestep_data_list(trace):
    with pytest.raises(ValueError, match="no timestep_data list"):
        trace_link_demand(trace)


def test_trace_link_demand_counts_timesteps_that_are_not_objects():
    steps = [{"start_cycle": 0, "end_cycle": 9, "link_demand": []}, 7, None, "x", []]

    rows = trace_link_demand({"timestep_data": steps})

    assert rows.unreadable_timesteps == 4
    assert list(rows.timesteps) == [(0, 9, []), *[(None, None, [])] * 4]


def test_trace_link_demand_reads_a_step_without_link_demand_as_idle():
    rows = trace_link_demand({"timestep_data": [{"start_cycle": 0, "end_cycle": 9}]})

    assert list(rows.timesteps) == [(0, 9, [])]
    assert rows.unreadable_timesteps == 0


def test_trace_link_demand_gives_demands_in_percent():
    trace = {
        "common_info": {"arch": "blackhole"},
        "noc_transfers": [{"id": 0}, {"id": 0}, {"id": 1}],
        "timestep_data": [{"link_demand": [[0, 0, 0, "NOC0_EAST", 30.45]]}],
    }

    rows = trace_link_demand(trace)

    assert rows.common_info == {"arch": "blackhole"}
    assert rows.transfer_count == 2
    assert rows.link_bandwidth == 60.9
    assert list(rows.timesteps) == [(None, None, [[0, 0, 0, "NOC0_EAST", 50.0]])]


@pytest.mark.parametrize("common_info", [None, [], "wormhole_b0"])
def test_trace_link_demand_reads_a_common_info_that_is_not_an_object_as_empty(
    common_info,
):
    rows = trace_link_demand({"common_info": common_info, "timestep_data": []})

    assert rows.common_info == {}


def test_indexed_link_demand_is_none_without_a_current_index(tmp_path):
    npe_path = _write_npe(tmp_path, _make_npe_object())
    before = listing(tmp_path)

    with indexed_link_demand(Path(npe_path)) as indexed:
        assert indexed is None
    assert listing(tmp_path) == before


def test_indexed_link_demand_gives_the_traces_rows_in_percent(tmp_path):
    obj = _make_npe_object(n_transfers=3, n_timesteps=3)
    obj["noc_transfers"].append({"id": 0})
    npe_path = _write_npe(tmp_path, obj)
    ensure_index(npe_path)

    with indexed_link_demand(Path(npe_path)) as indexed:
        assert indexed is not None
        rows = list(indexed.timesteps)

    assert indexed.common_info == obj["common_info"]
    assert indexed.transfer_count == 3
    assert indexed.link_bandwidth == 30.0
    assert indexed.unreadable_timesteps == 0
    assert rows == [
        (0, 9, []),
        (10, 19, [[0, 0, 0, "NOC0_EAST", 749.333]]),
        (20, 29, [[0, 0, 0, "NOC0_EAST", 749.333]]),
    ]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE meta SET value = 'not json' WHERE key = 'common_info'",
        "DELETE FROM meta WHERE key = 'common_info'",
        "DROP TABLE transfer",
        "DROP TABLE timestep",
        "UPDATE timestep SET link_demand = 'not json' WHERE t = 2",
    ],
    ids=[
        "common-info-not-json",
        "no-common-info",
        "no-transfer-table",
        "no-timestep-table",
        "link-demand-not-json",
    ],
)
def test_a_damaged_index_raises_an_index_read_error_while_read(tmp_path, statement):
    npe_path = _write_npe(tmp_path, _make_npe_object())
    execute(ensure_index(npe_path), statement)

    with pytest.raises(INDEX_READ_ERRORS):
        with indexed_link_demand(Path(npe_path)) as indexed:
            list(indexed.timesteps)


def test_indexed_link_demand_never_recreates_a_sidecar_removed_after_its_check(
    tmp_path, monkeypatch
):
    npe_path = _write_npe(tmp_path, _make_npe_object())
    db_path = ensure_index(npe_path)
    checked = npe_index.fresh_index

    def removed_after_check(path):
        found = checked(path)
        db_path.unlink()
        return found

    monkeypatch.setattr(npe_index, "fresh_index", removed_after_check)

    with pytest.raises(INDEX_READ_ERRORS):
        with indexed_link_demand(Path(npe_path)):
            pass
    assert not db_path.exists()


def _read_through(rows):
    """Every field of a link-demand read, its timesteps read through first."""
    steps = list(rows.timesteps)
    return (
        steps,
        rows.common_info,
        rows.transfer_count,
        rows.unreadable_timesteps,
        rows.link_bandwidth,
    )


def _streamed(text: str):
    """The streamed read of a trace's JSON, given as the tool gives it: its bytes."""
    return streamed_link_demand(trace_text(text.encode("utf-8", "surrogatepass")))


def _telling(demand: float, percent: float) -> dict:
    """A timestep that gives its busiest link's demand in bytes per cycle and percent."""
    return {
        "link_demand": [[0, 0, 0, "NOC0_EAST", demand]],
        "noc": {"NOC0": {"max_link_demand": percent}},
    }


_STREAMED_TRACES = {
    "every-field": {
        "common_info": {"arch": "blackhole", "cycles_per_timestep": 128},
        "noc_transfers": [{"id": 0}, {"id": 0}, {"id": "1"}, {"id": 2.0}, 7, {}],
        "timestep_data": [
            {"start_cycle": 0, "end_cycle": 9, "link_demand": [[0, 0, 0, "E", 1.5]]},
            {"start_cycle": 9, "end_cycle": 18},
            7,
            None,
        ],
        "zones": [{"name": "z", "nested": [[1, 2], {"a": []}]}],
    },
    # The rows need the architecture, which only comes after them.
    "steps-first": {
        "timestep_data": [{"link_demand": [[0, 0, 0, "NOC0_EAST", 15.0]]}],
        "zones": [],
        "chips": {},
        "common_info": {"arch": "wormhole_b0"},
        "noc_transfers": [{"id": 3}],
    },
    "steps-between-two-architectures": {
        "common_info": {"arch": "blackhole"},
        "timestep_data": [{"link_demand": [[0, 0, 0, "NOC0_EAST", 15.0]]}],
        "zones": [],
    },
    "a-later-timestep-tells": {
        "common_info": {"arch": "wormhole_b0"},
        "timestep_data": [
            {"link_demand": [[0, 0, 0, "NOC0_IN", 15.0]], "noc": {"NOC0": {}}},
            _telling(45.0, 100.0),
            _telling(45.0, 50.0),
        ],
    },
    "nothing-tells": {
        "common_info": {"arch": "quasar"},
        "timestep_data": [{"link_demand": [[0, 0, 0, "NOC0_EAST", 15.0]]}],
    },
    "empty-lists": {"timestep_data": [], "noc_transfers": [], "zones": []},
    "common-info-not-an-object": {"common_info": [1], "timestep_data": []},
    "common-info-null": {"common_info": None, "timestep_data": []},
    "transfers-not-a-list": {"noc_transfers": {"id": 1}, "timestep_data": []},
    # orjson keeps the last of two members, as the read must.
    "repeated-members": {"common_info": {"arch": "a"}, "timestep_data": []},
    "unicode": {"common_info": {"name": "é€😀"}, "timestep_data": [{"x": " "}]},
}


@pytest.mark.parametrize(
    "text",
    [
        '{"noc_transfers": [{"id": 1}], "noc_transfers": null, "timestep_data": []}',
        '{"common_info": {"a": 1}, "common_info": [], "timestep_data": []}',
        '{"common_info": {"a": 1}, "common_info": 7, "timestep_data": []}',
    ],
)
def test_a_member_named_twice_reads_as_its_last(text):
    assert _read_through(_streamed(text)) == _read_through(
        trace_link_demand(orjson.loads(text))
    )


def _with_repeats(text: str) -> str:
    return text.replace(
        '"timestep_data"',
        '"noc_transfers":[{"id":9}],"common_info":{"arch":"b"},'
        '"noc_transfers":[{"id":1},{"id":2}],"timestep_data"',
        1,
    )


@pytest.mark.parametrize("indent", [None, orjson.OPT_INDENT_2])
@pytest.mark.parametrize("name", sorted(_STREAMED_TRACES))
def test_a_streamed_read_answers_as_the_whole_parse_does(name, indent):
    """#2275"""
    text = orjson.dumps(_STREAMED_TRACES[name], option=indent).decode()
    if name == "repeated-members":
        text = _with_repeats(text)
    if name == "steps-between-two-architectures":
        text = text.rstrip()[:-1] + ',"common_info":{"arch":"wormhole_b0"}}'

    assert _read_through(_streamed(text)) == _read_through(
        trace_link_demand(orjson.loads(text))
    )


@pytest.mark.parametrize(
    "text",
    [
        "{}",
        '{"timestep_data": {}}',
        '{"timestep_data": null}',
        '{"common_info": {}}',
        "[]",
        '[{"timestep_data": []}, [1]]',
        '"timestep_data"',
    ],
)
def test_a_streamed_read_refuses_what_holds_no_timestep_data_list(text):
    with pytest.raises(ValueError, match="no timestep_data list"):
        _read_through(_streamed(text))


@pytest.mark.parametrize(
    "text",
    [
        '{"timestep_data": [],}',
        '{"timestep_data": [1,]}',
        '{"timestep_data": [1}',
        '{"timestep_data": []',
        '{"timestep_data": []} x',
        '{"timestep_data": [NaN]}',
        '{"timestep_data": [{"a": 1e400}]}',
        '{"timestep_data": [{"a": "\\ud800"}]}',
        '{"timestep_data": [1 2]}',
        '{"timestep_data" []}',
        "{timestep_data: []}",
        # Not an object, so read through to be refused as the whole parse refuses it.
        "",
        "  ",
        "[1,",
        "[1] x",
        "[[1}]",
        '\ufeff{"timestep_data": []}',
    ],
)
def test_a_streamed_read_refuses_what_orjson_refuses(text):
    with pytest.raises(orjson.JSONDecodeError):
        orjson.loads(text)
    with pytest.raises(json.JSONDecodeError):
        _read_through(_streamed(text))


def test_a_streamed_read_refuses_timestep_data_named_twice():
    """orjson keeps the second, and the first has already been read."""
    with pytest.raises(ValueError, match="names timestep_data twice"):
        _read_through(_streamed('{"timestep_data": [], "timestep_data": []}'))


def test_a_streamed_read_holds_one_timestep_at_a_time():
    """A timestep is handed on before the next is read, so a bad second one is found
    only after the first has been. The first gives the link bandwidth, so the read looks
    no further ahead for it."""
    told = orjson.dumps(_telling(15.0, 50.0)).decode()
    rows = _streamed('{"timestep_data": [' + told + ", NaN]}")

    assert next(rows.timesteps) == (None, None, [[0, 0, 0, "NOC0_EAST", 50.0]])
    with pytest.raises(RuntimeError, match="read the timesteps through"):
        rows.unreadable_timesteps
    with pytest.raises(json.JSONDecodeError):
        next(rows.timesteps)


def test_a_refusal_is_placed_where_the_whole_parse_places_it():
    text = '{"common_info": {}, "timestep_data": [{"start_cycle": 0}, {"x": NaN}]}'
    with pytest.raises(orjson.JSONDecodeError) as whole:
        orjson.loads(text)

    with pytest.raises(json.JSONDecodeError) as streamed:
        _read_through(_streamed(text))

    assert (streamed.value.msg, streamed.value.pos) == (
        whole.value.msg,
        whole.value.pos,
    )


def test_a_traces_text_takes_a_byte_a_character():
    """Read as UTF-8, one character past Latin-1 would make the whole text two or four
    bytes a character, and every parity test would still pass. #2275"""
    body = orjson.dumps({"common_info": {"name": "é€😀"}, "timestep_data": []})
    body += b" " * 10_000

    assert sys.getsizeof(trace_text(body)) < len(body) + 200


def _many_timesteps(count: int, max_link_demand: Optional[float]) -> str:
    step = {
        "start_cycle": 0,
        "end_cycle": 9,
        "link_demand": [[0, 0, 0, "NOC0_EAST", 12.5], [0, 0, 1, "NOC1_WEST", 7.25]],
        "noc": {"NOC0": {"avg_link_demand": 1.5, "max_link_demand": max_link_demand}},
    }
    return trace_text(
        orjson.dumps({"common_info": {}, "timestep_data": [step] * count})
    )


@pytest.mark.parametrize("max_link_demand", [41.667, None], ids=["told", "never-told"])
def test_a_streamed_read_holds_a_fraction_of_its_text_at_its_peak(max_link_demand):
    """Bounded memory is what #2275 asks for: a read that kept the steps it handed on,
    or built the whole object, would hold several times the text. Nor may it keep those
    it looks through for the link bandwidth, which are all of them where none tells."""
    text = _many_timesteps(32_000, max_link_demand)
    assert len(text) > 4_000_000

    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        rows = streamed_link_demand(text)
        for _ in rows.timesteps:
            pass
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()

    assert peak < 0.5 * len(text)


def _random_json(chooser, depth):
    """A value of any JSON kind, nested at most `depth` deep."""
    kind = chooser.randrange(7 if depth else 4)
    if kind == 0:
        return chooser.choice([None, True, False])
    if kind == 1:
        return chooser.choice([0, -1, 7, 2**63, -(2**63), 1.5, -0.0, 1e300])
    if kind == 2:
        return chooser.choice(["", "x", "é", "😀", '"', "\\", "\n", "\u2028"])
    if kind == 3:
        return {"start_cycle": chooser.randrange(9), "link_demand": []}
    if kind in (4, 5):
        return [_random_json(chooser, depth - 1) for _ in range(chooser.randrange(4))]
    return {
        chooser.choice(["a", "id", "noc", "start_cycle", "end_cycle", "link_demand"]): (
            _random_json(chooser, depth - 1)
        )
        for _ in range(chooser.randrange(4))
    }


def _random_step(chooser):
    """A timestep with traffic, which gives its links' bandwidth or leaves it out."""
    demands = [chooser.choice([0, 15, 0.75, 60.9, 1e307]) for _ in range(2)]
    step = _telling(demands[0], chooser.choice([None, 0, 1.5, 100, 41.7]))
    step["link_demand"].append(
        [0, 1, 0, chooser.choice(["NOC1_WEST", "NOC1_OUT", 7]), demands[1]]
    )
    return step


def _random_trace_text(chooser):
    """A trace's text with its top-level members in any order, some repeated."""
    names = ["common_info", "noc_transfers", "zones", "chips", "other", "timestep_data"]
    architectures = ["wormhole_b0", "Blackhole", "quasar", 7]
    members = []
    for name in chooser.sample(names, chooser.randrange(1, len(names) + 1)):
        for _ in range(1 if name == "timestep_data" else chooser.randrange(1, 3)):
            value = [_random_json(chooser, 2) for _ in range(chooser.randrange(5))]
            if chooser.randrange(4) == 0 and name != "timestep_data":
                value = _random_json(chooser, 2)
            if name == "timestep_data":
                value += [_random_step(chooser) for _ in range(chooser.randrange(3))]
                chooser.shuffle(value)
            if name == "common_info" and chooser.randrange(2):
                value = {"arch": chooser.choice(architectures)}
            members.append(f"{json.dumps(name)}:{orjson.dumps(value).decode()}")
    space = chooser.choice(["", " ", "\n  "])
    return "{" + space + ("," + space).join(members) + space + "}"


@pytest.mark.parametrize("seed", range(40))
def test_a_streamed_read_answers_as_the_whole_parse_does_on_random_traces(seed):
    chooser = random.Random(seed)
    for _ in range(10):
        text = _random_trace_text(chooser)
        try:
            expected = _read_through(trace_link_demand(orjson.loads(text)))
        except ValueError as refusal:
            with pytest.raises(type(refusal)):
                _read_through(_streamed(text))
            continue
        assert _read_through(_streamed(text)) == expected, text


def test_a_streamed_read_answers_as_the_whole_parse_does_whatever_its_spacing():
    """Space before a colon, around commas, tabs, carriage returns, and before the
    trace's own object. #2275"""
    text = (
        '\r\n\t {"common_info" :\t{"arch" : "blackhole"} ,\r\n "noc_transfers"\n:\n'
        '[ {"id" : 1} ,\t{"id":2} ] , "timestep_data" : [ {"start_cycle" : 0 ,'
        ' "end_cycle" :9 , "link_demand" : [ [ 0 , 0 , 0 , "E" , 1.5 ] ,\r\n'
        '[0,0,1,"W",2] ] } \t,\r\n 7 , [ ] ] }\n'
    )

    assert _read_through(_streamed(text)) == _read_through(
        trace_link_demand(orjson.loads(text))
    )


# Bytes JSON gives a meaning to, and some it never allows.
_CORRUPTING_BYTES = b'{}[],:" \t\\-+.0123456789eEtfnu\x00\x7f\x80\xc3\xff'


@pytest.mark.parametrize("seed", range(40))
def test_a_trace_cut_or_with_a_byte_changed_is_read_as_the_whole_parse_reads_it(seed):
    """Both reads refuse it, or both answer it alike. #2275"""
    chooser = random.Random(seed)
    for _ in range(10):
        body = _random_trace_text(chooser).encode("utf-8", "surrogatepass")
        at = chooser.randrange(len(body))
        if chooser.randrange(2):
            body = body[:at]
        else:
            byte = bytes([chooser.choice(_CORRUPTING_BYTES)])
            body = body[:at] + byte + body[at + 1 :]
        try:
            expected = _read_through(trace_link_demand(orjson.loads(body)))
        except ValueError:
            with pytest.raises(ValueError):
                _read_through(streamed_link_demand(trace_text(body)))
            continue
        assert _read_through(streamed_link_demand(trace_text(body))) == expected, body


def test_orjson_reads_as_deep_as_the_streamed_read_does():
    """`MAX_JSON_DEPTH`, and the refusal past it, are orjson's own: an orjson that
    changed either would move the two reads apart. #2275"""
    depth = npe_index.MAX_JSON_DEPTH
    orjson.loads("[" * depth + "]" * depth)
    with pytest.raises(orjson.JSONDecodeError) as refused:
        orjson.loads("[" * (depth + 1) + "]" * (depth + 1))

    assert refused.value.msg in npe_index._ORJSON_TOO_DEEP


def _nested_in(where: str, depth: int) -> str:
    """A trace whose arrays and objects nest `depth` deep in all, deepest at `where`."""
    if where == "timestep":
        inner = "[" * (depth - 3) + "]" * (depth - 3)
        return '{"timestep_data": [{"start_cycle": 0, "deep": ' + inner + "}]}"
    inner = "[" * (depth - 2) + "]" * (depth - 2)
    if where == "element":
        return '{"timestep_data": [], "zones": [' + inner + "]}"
    # A member the read drops, so comparing reads does not recurse that deep itself.
    return '{"timestep_data": [], "other": {"deep": ' + inner + "}}"


def _from_frames_deep(frames: int, read):
    return read() if frames == 0 else _from_frames_deep(frames - 1, read)


@pytest.mark.parametrize("frames", [0, 700], ids=["shallow-caller", "deep-caller"])
@pytest.mark.parametrize("past", [0, 1], ids=["at-orjsons-depth", "one-deeper"])
@pytest.mark.parametrize("where", ["element", "member", "timestep"])
def test_a_streamed_read_refuses_the_depth_the_whole_parse_refuses(where, past, frames):
    """Whatever the caller's stack: before Python 3.12 the stdlib scanner that finds a
    value's end recursed against the caller's limit, and refused nesting ~1,000 deep
    that the whole parse reads. #2275"""
    text = _nested_in(where, npe_index.MAX_JSON_DEPTH + past)
    limit = sys.getrecursionlimit()

    def streamed():
        return _read_through(_streamed(text))

    if past:
        with pytest.raises(orjson.JSONDecodeError) as refused:
            orjson.loads(text)
        assert refused.value.msg in npe_index._ORJSON_TOO_DEEP
        with pytest.raises(npe_index.NestsTooDeep):
            _from_frames_deep(frames, streamed)
    else:
        expected = _read_through(trace_link_demand(orjson.loads(text)))
        assert _from_frames_deep(frames, streamed) == expected
    assert sys.getrecursionlimit() == limit


def test_a_streamed_read_refuses_nesting_far_past_any_parse():
    """Past even the stdlib scanner's reach, still refused as too deep. #2275"""
    text = '{"timestep_data": [' + "[" * 100_000 + "]" * 100_000 + "]}"
    limit = sys.getrecursionlimit()

    with pytest.raises(npe_index.NestsTooDeep, match="more than 1,024"):
        _read_through(_streamed(text))
    assert sys.getrecursionlimit() == limit
