# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Performance reports built off the worker's loop, once per key. #2333"""

import os
import subprocess
import sys
import threading
import time

import orjson
import pytest
import zstd
from ttnn_visualizer import perf_report_builder, perf_report_cache
from ttnn_visualizer.csv_queries import (
    LINKED_VIEW_OPTIONS,
    OpsPerformanceReportQueries,
)
from ttnn_visualizer.exceptions import PerformanceReportBuildFailed
from ttnn_visualizer.extensions import db
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.instances import update_instance
from ttnn_visualizer.models import Instance, InstanceTable
from ttnn_visualizer.tests.smoke_capture import (
    signposted_rows,
    smoke_rows,
    write_ops_perf,
)

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

REPORT_ENDPOINT = "/api/performance/perf-results/report"
# Long enough for a waiter to reach its wait, short enough to keep the suite quick.
SETTLE_SECONDS = 0.2
# How long a test waits for a background build before failing.
BACKGROUND_DEADLINE_SECONDS = 30


@pytest.fixture
def in_child(monkeypatch):
    """Every CSV builds in a child process, however small."""
    monkeypatch.setattr(perf_report_builder, "MAX_INLINE_REPORT_CSV_BYTES", 0)


def _mounted(app, performance_path, instance_id="pytest-perf-builder"):
    with app.app_context():
        db.session.add(
            InstanceTable(
                instance_id=instance_id,
                active_report={},
                performance_path=str(performance_path),
            )
        )
        db.session.commit()
    return instance_id


def _cache_directory(app):
    return perf_report_cache.performance_report_cache_directory(app.config)


def _entries(directory):
    if not directory.exists():
        return []
    return list(directory.glob(f"*{perf_report_cache.ENTRY_SUFFIX}"))


class TestBuiltInAChild:
    def test_the_report_matches_an_inline_build_and_is_stored(
        self, app, client, tmp_path, in_child
    ):
        write_ops_perf(tmp_path / "smoke", smoke_rows())
        instance_id = _mounted(app, tmp_path / "smoke")

        response = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})

        assert response.status_code == 200
        inline = OpsPerformanceReportQueries.generate_report_json(
            Instance(instance_id="inline", performance_path=str(tmp_path / "smoke")),
            hide_host_ops=True,
            device_row_ids=True,
        )
        assert orjson.loads(response.data) == orjson.loads(inline)
        assert len(_entries(_cache_directory(app))) == 1

    def test_an_invalid_signpost_range_is_a_bad_request(
        self, app, client, tmp_path, in_child
    ):
        write_ops_perf(tmp_path / "signposted", signposted_rows())
        instance_id = _mounted(app, tmp_path / "signposted")

        response = client.get(
            REPORT_ENDPOINT,
            query_string={"instanceId": instance_id, "start_signpost": "NO_SUCH"},
        )

        assert response.status_code == 400
        assert "NO_SUCH" in response.get_json()["error"]
        assert _entries(_cache_directory(app)) == []

    def test_an_unreadable_csv_is_unprocessable(self, app, client, tmp_path, in_child):
        performance_path = tmp_path / "malformed"
        performance_path.mkdir()
        (performance_path / "ops_perf_results.csv").write_text(
            'OP TYPE,OP CODE\n"unterminated,Matmul\nx\n'
        )
        instance_id = _mounted(app, performance_path)

        response = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})

        assert response.status_code == 422
        assert _entries(_cache_directory(app)) == []


class TestFailedChild:
    @pytest.fixture
    def instance_id(self, app, tmp_path, in_child):
        write_ops_perf(tmp_path / "smoke", smoke_rows())
        return _mounted(app, tmp_path / "smoke")

    def test_a_build_past_its_deadline_is_a_server_error(
        self, client, instance_id, monkeypatch, caplog
    ):
        def _run(command, **kwargs):
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        monkeypatch.setattr(perf_report_builder.subprocess, "run", _run)

        response = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})

        assert response.status_code == 500
        assert "longer than" in response.get_json()["error"]
        assert "ran past" in caplog.text

    def test_a_crashed_child_is_a_server_error_that_names_no_path(
        self, client, instance_id, tmp_path, monkeypatch, caplog
    ):
        def _run(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, stderr=b"Traceback: boom")

        monkeypatch.setattr(perf_report_builder.subprocess, "run", _run)

        response = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})

        assert response.status_code == 500
        assert str(tmp_path) not in response.get_json()["error"]
        assert "boom" in caplog.text

    def test_a_child_on_upgraded_code_stores_nothing_under_the_old_key(
        self, app, client, instance_id, monkeypatch, caplog
    ):
        """An in-place upgrade between the server's start and the child's: the
        child's key names other code than the one it was handed."""
        run = subprocess.run

        def _run_with_another_key(command, **kwargs):
            command = list(command)
            command[command.index("--key") + 1] = "0" * 64
            return run(command, **kwargs)

        monkeypatch.setattr(
            perf_report_builder.subprocess, "run", _run_with_another_key
        )

        response = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})

        assert response.status_code == 500
        assert "upgraded" in response.get_json()["error"]
        assert "restart it" in caplog.text
        assert _entries(_cache_directory(app)) == []


def _source(tmp_path):
    csv_path = tmp_path / "ops_perf_results.csv"
    csv_path.write_text("OP TYPE,OP CODE\ntt_dnn_device,Matmul\n")
    return FileSource.at(csv_path)


def _blocking_build(release, calls, outcome=lambda: (b'{"report":[]}', True)):
    def _build():
        calls.append(threading.current_thread().name)
        release.wait(BACKGROUND_DEADLINE_SECONDS)
        return outcome()

    return _build


def _in_thread(target):
    results = {}

    def _run():
        try:
            results["frame"] = target()
        except BaseException as error:
            results["error"] = error

    thread = threading.Thread(target=_run)
    thread.start()
    return thread, results


class TestOneBuildPerKey:
    def test_concurrent_requests_share_one_build(self, tmp_path):
        source = _source(tmp_path)
        directory = tmp_path / "cache"
        release = threading.Event()
        calls = []
        build = _blocking_build(release, calls)

        def _request():
            return perf_report_builder.report_frame(
                source, LINKED_VIEW_OPTIONS, directory, "key", build
            )

        first, first_results = _in_thread(_request)
        time.sleep(SETTLE_SECONDS)
        second, second_results = _in_thread(_request)
        time.sleep(SETTLE_SECONDS)
        release.set()
        first.join()
        second.join()

        assert len(calls) == 1
        assert first_results["frame"] == second_results["frame"]
        assert zstd.uncompress(first_results["frame"]) == b'{"report":[]}'

    def test_a_failed_build_fails_every_request_waiting_on_it(self, tmp_path):
        source = _source(tmp_path)
        release = threading.Event()
        calls = []

        def _fail():
            raise PerformanceReportBuildFailed("exited with 1")

        build = _blocking_build(release, calls, outcome=_fail)

        def _request():
            return perf_report_builder.report_frame(
                source, LINKED_VIEW_OPTIONS, tmp_path / "cache", "key", build
            )

        first, first_results = _in_thread(_request)
        time.sleep(SETTLE_SECONDS)
        second, second_results = _in_thread(_request)
        time.sleep(SETTLE_SECONDS)
        release.set()
        first.join()
        second.join()

        assert len(calls) == 1
        assert isinstance(first_results["error"], PerformanceReportBuildFailed)
        assert second_results["error"] is first_results["error"]
        # The next request builds afresh rather than reading the failure.
        release.set()
        perf_report_builder.report_frame(
            source,
            LINKED_VIEW_OPTIONS,
            tmp_path / "cache",
            "key",
            lambda: (b"{}", True),
        )

    @pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
    def test_a_request_reads_the_entry_another_worker_built(self, tmp_path):
        source = _source(tmp_path)
        directory = tmp_path / "cache"
        directory.mkdir()
        # Another worker's lock: a separate open file description, as flock sees it.
        descriptor = os.open(
            perf_report_builder.build_lock_path(directory, "key"),
            os.O_CREAT | os.O_RDWR,
        )
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        calls = []

        waiter, results = _in_thread(
            lambda: perf_report_builder.report_frame(
                source,
                LINKED_VIEW_OPTIONS,
                directory,
                "key",
                lambda: calls.append("built") or (b"{}", True),
            )
        )
        time.sleep(SETTLE_SECONDS)
        perf_report_cache.write_entry(directory, "key", b'{"built":"elsewhere"}')
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
        waiter.join(BACKGROUND_DEADLINE_SECONDS)

        assert calls == []
        assert zstd.uncompress(results["frame"]) == b'{"built":"elsewhere"}'

    @pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
    def test_a_lock_held_past_any_build_fails_the_request_without_a_build(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            perf_report_builder, "MAX_LOCK_WAIT_SECONDS", SETTLE_SECONDS
        )
        source = _source(tmp_path)
        directory = tmp_path / "cache"
        directory.mkdir()
        descriptor = os.open(
            perf_report_builder.build_lock_path(directory, "key"),
            os.O_CREAT | os.O_RDWR,
        )
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        calls = []
        try:
            with pytest.raises(PerformanceReportBuildFailed, match="waited longer"):
                perf_report_builder.report_frame(
                    source,
                    LINKED_VIEW_OPTIONS,
                    directory,
                    "key",
                    lambda: calls.append("built") or (b"{}", True),
                )
        finally:
            os.close(descriptor)

        assert calls == []

    @pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
    def test_every_build_locks_the_same_file(self, tmp_path):
        """An unlinked lock lets a newcomer lock a new inode beside a queued worker
        still holding the old one."""
        source = _source(tmp_path)
        directory = tmp_path / "cache"
        perf_report_builder.report_frame(
            source, LINKED_VIEW_OPTIONS, directory, "key", lambda: (b"{}", False)
        )
        inode = perf_report_builder.build_lock_path(directory, "key").stat().st_ino

        perf_report_builder.report_frame(
            source, LINKED_VIEW_OPTIONS, directory, "key", lambda: (b"{}", False)
        )

        assert (
            perf_report_builder.build_lock_path(directory, "key").stat().st_ino == inode
        )

    @pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
    def test_lock_files_stay_a_fixed_set_however_many_keys_build(self, tmp_path):
        source = _source(tmp_path)
        directory = tmp_path / "cache"
        for index in range(perf_report_builder.BUILD_LOCK_STRIPES * 3):
            perf_report_builder.report_frame(
                source,
                LINKED_VIEW_OPTIONS,
                directory,
                f"key-{index}",
                lambda: (b"{}", False),
            )

        locks = list(directory.glob("*.lock"))
        assert 1 < len(locks) <= perf_report_builder.BUILD_LOCK_STRIPES

    @pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
    def test_a_worker_queued_for_a_build_slot_does_not_hold_the_lock(
        self, tmp_path, in_child, monkeypatch
    ):
        monkeypatch.setattr(perf_report_builder, "MAX_CONCURRENT_REPORT_BUILDS", 1)
        perf_report_builder._build_slots.cache_clear()
        built = []

        def _build_in_child(source, options, directory, key):
            built.append(key)
            return perf_report_cache.write_entry(directory, key, b"{}")

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)
        source = _source(tmp_path)
        directory = tmp_path / "cache"
        directory.mkdir()
        slots = perf_report_builder._build_slots()
        slots.acquire()
        try:
            queued, results = _in_thread(
                lambda: perf_report_builder.report_frame(
                    source, LINKED_VIEW_OPTIONS, directory, "key", lambda: (b"", True)
                )
            )
            time.sleep(SETTLE_SECONDS)
            # Another worker can take the key's lock while this one queues.
            descriptor = os.open(
                perf_report_builder.build_lock_path(directory, "key"),
                os.O_CREAT | os.O_RDWR,
            )
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
        finally:
            slots.release()
            queued.join(BACKGROUND_DEADLINE_SECONDS)
            perf_report_builder._build_slots.cache_clear()

        assert built == ["key"]
        assert zstd.uncompress(results["frame"]) == b"{}"


class TestPrebuild:
    @pytest.fixture
    def started(self, monkeypatch):
        calls = []

        def _start_prebuild(source, options, directory, key, build_inline):
            calls.append((source, options, directory))
            return True

        monkeypatch.setattr(
            "ttnn_visualizer.csv_queries.start_prebuild", _start_prebuild
        )
        return calls

    def test_opening_a_report_prebuilds_its_linked_view(self, app, tmp_path, started):
        write_ops_perf(tmp_path / "smoke", smoke_rows())

        with app.test_request_context():
            _, status = update_instance(
                instance_id="pytest-prebuild", performance_path=str(tmp_path / "smoke")
            )
            update_instance(
                instance_id="pytest-prebuild", performance_path=str(tmp_path / "smoke")
            )

        assert status == 200
        assert len(started) == 1
        source, options, directory = started[0]
        assert source.path.endswith("ops_perf_results.csv")
        assert options == LINKED_VIEW_OPTIONS
        assert directory == _cache_directory(app)

    def test_a_failed_prebuild_still_opens_the_report(
        self, app, tmp_path, monkeypatch, caplog
    ):
        def _fail(*args):
            raise OSError("disk gone")

        monkeypatch.setattr(OpsPerformanceReportQueries, "prebuild_linked_view", _fail)

        with app.test_request_context():
            _, status = update_instance(
                instance_id="pytest-prebuild", performance_path=str(tmp_path)
            )

        assert status == 200
        assert "Could not start prebuilding" in caplog.text

    def test_a_small_csv_is_not_prebuilt(self, tmp_path):
        assert not perf_report_builder.start_prebuild(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            tmp_path / "cache",
            "key",
            lambda: pytest.fail("built a small CSV ahead of time"),
        )

    def test_a_large_csv_is_stored_in_the_background(
        self, tmp_path, in_child, monkeypatch
    ):
        def _build_in_child(source, options, directory, key):
            return perf_report_cache.write_entry(directory, key, b'{"prebuilt":true}')

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)
        directory = tmp_path / "cache"

        assert perf_report_builder.start_prebuild(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            directory,
            "key",
            lambda: (b"", True),
        )

        deadline = time.monotonic() + BACKGROUND_DEADLINE_SECONDS
        while perf_report_cache.read_entry(directory, "key") is None:
            assert time.monotonic() < deadline
            time.sleep(0.01)


def test_the_linked_view_is_what_the_route_parses_from_the_spa(
    client, app, tmp_path, monkeypatch
):
    """The query the SPA sends with no filter touched, as axios serialises it."""
    captured = {}

    def _capture(instance, cache_directory=None, **kwargs):
        captured.update(kwargs)
        return b"{}"

    monkeypatch.setattr(
        OpsPerformanceReportQueries, "generate_report_json", staticmethod(_capture)
    )
    instance_id = _mounted(app, tmp_path)

    client.get(
        REPORT_ENDPOINT,
        query_string={
            "instanceId": instance_id,
            "group_by": "operation",
            "hide_host_ops": "true",
            "merge_devices": "true",
            "tracing_mode": "false",
        },
    )

    assert OpsPerformanceReportQueries._report_options(**captured) == (
        LINKED_VIEW_OPTIONS
    )


# Run in a fresh interpreter, patched as gunicorn's gevent worker patches it before
# importing the app. Two requests for one key and one for another, with one build
# slot, so it covers a child build, a same-key wait and a wait for a slot.
_UNDER_GEVENT = """
from gevent import monkey

monkey.patch_all()

import json
import sys
import time
from pathlib import Path

import gevent
from ttnn_visualizer import perf_report_builder
from ttnn_visualizer.csv_queries import LINKED_VIEW_OPTIONS, build_report_json
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.perf_report_cache import entry_key
from ttnn_visualizer.tests.smoke_capture import smoke_rows, write_ops_perf

root = Path(sys.argv[1])
perf_report_builder.MAX_INLINE_REPORT_CSV_BYTES = 0
perf_report_builder.MAX_CONCURRENT_REPORT_BUILDS = 1
first = FileSource.at(write_ops_perf(root / "first", smoke_rows()))
second = FileSource.at(write_ops_perf(root / "second", smoke_rows()[:-1]))


def request(source):
    return perf_report_builder.report_frame(
        source,
        LINKED_VIEW_OPTIONS,
        root / "cache",
        entry_key(source, LINKED_VIEW_OPTIONS),
        lambda: build_report_json(source, LINKED_VIEW_OPTIONS),
    )


gaps = []
running = True


def heartbeat():
    last = time.monotonic()
    while running:
        gevent.sleep(0.01)
        now = time.monotonic()
        gaps.append(now - last)
        last = now


beating = gevent.spawn(heartbeat)
started = time.monotonic()
requests = [gevent.spawn(request, source) for source in (first, first, second)]
gevent.joinall(requests, raise_error=True)
elapsed = time.monotonic() - started
running = False
beating.join()
print(json.dumps({
    "elapsed": elapsed,
    "longest_gap": max(gaps),
    "same_key_shared": requests[0].value is requests[1].value,
    "entries": len(list((root / "cache").glob("*.json.zst"))),
}))
"""

# A child takes over a second to start, so a loop blocked by one would stall for
# far longer than this.
MAX_LOOP_STALL_SECONDS = 0.25


def test_the_gevent_loop_keeps_running_while_children_build(tmp_path):
    completed = subprocess.run(
        [sys.executable, "-c", _UNDER_GEVENT, str(tmp_path)],
        capture_output=True,
        timeout=BACKGROUND_DEADLINE_SECONDS * 4,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode()[-4000:]
    outcome = orjson.loads(completed.stdout.splitlines()[-1])

    # Two builds, one after the other for the one slot, so the loop was watched
    # for the length of both.
    assert outcome["entries"] == 2
    assert outcome["same_key_shared"]
    assert outcome["elapsed"] > 2 * MAX_LOOP_STALL_SECONDS
    assert outcome["longest_gap"] < MAX_LOOP_STALL_SECONDS
