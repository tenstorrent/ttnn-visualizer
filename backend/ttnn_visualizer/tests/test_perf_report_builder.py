# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Performance reports built off the worker's loop, once per key. #2333"""

import contextlib
import dataclasses
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import orjson
import pytest
import zstd
from ttnn_visualizer import csv_queries, perf_report_builder, perf_report_cache
from ttnn_visualizer.csv_queries import (
    IGNORED_SIGNPOST_RANGE,
    LINKED_VIEW_OPTIONS,
    MAX_CHECKED_SIGNPOST_NAMES,
    OpsPerformanceReportQueries,
    build_report_json,
)
from ttnn_visualizer.exceptions import (
    DataFormatError,
    InvalidSignpostRange,
    PerformanceReportBuildFailed,
    PerformanceSourceChanged,
    PerfReportExit,
)
from ttnn_visualizer.extensions import db
from ttnn_visualizer.file_source import FileSource
from ttnn_visualizer.instances import update_instance
from ttnn_visualizer.models import Instance, InstanceTable
from ttnn_visualizer.tests.fixture_settings import CACHE_BYTES
from ttnn_visualizer.tests.smoke_capture import (
    host_time_reversed_rows,
    signpost,
    signposted_rows,
    smoke_rows,
    write_ops_perf,
    write_unterminated_ops_perf,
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


@pytest.fixture(autouse=True)
def _no_flight_left(monkeypatch):
    """Every test's builds have finished before the next test starts.

    Flights are module-global and tests reuse keys, so a background build still
    running would hand the next test its report or refuse its prebuild. Taking
    `monkeypatch` tears this down first, while the test's fakes are still in place.
    """
    perf_report_builder._build_slots.cache_clear()
    yield
    deadline = time.monotonic() + BACKGROUND_DEADLINE_SECONDS
    while perf_report_builder._flights_by_key and time.monotonic() < deadline:
        time.sleep(0.01)
    perf_report_builder._build_slots.cache_clear()
    assert perf_report_builder._flights_by_key == {}, "a build outlived its test"


@pytest.fixture
def in_child(monkeypatch, needs_real_cache_room):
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


def _never_in_the_worker(*args, **kwargs):
    raise AssertionError("the worker parsed a CSV that builds in a child")


def _never_built(source, options):
    raise AssertionError("the child built a report it had no need to")


@pytest.fixture
def children_only(in_child, monkeypatch):
    """The child builds started, by source: every CSV builds in a child, and only a
    child parses one."""
    monkeypatch.setattr(csv_queries, "read_signposts", _never_in_the_worker)
    started = []
    build_in_child = perf_report_builder._build_in_child

    def _build_in_child(source, *args):
        started.append(source)
        return build_in_child(source, *args)

    monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)
    return started


def _ranged(client, instance_id, *names, **query):
    """A report request per name, each a range starting there."""
    return [
        client.get(
            REPORT_ENDPOINT,
            query_string={"instanceId": instance_id, "start_signpost": name, **query},
        )
        for name in names
    ]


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

    @pytest.mark.parametrize("accept_encoding", ["zstd", "gzip"])
    def test_with_the_cache_off_the_child_stores_nothing(
        self, app, client, tmp_path, in_child, monkeypatch, accept_encoding
    ):
        """The cap reaches the child as `--cache-max-bytes`: with any other, a child
        would store the report it was told not to. #2647"""
        monkeypatch.setitem(app.config, "PERFORMANCE_REPORT_CACHE_MAX_BYTES", 0)
        write_ops_perf(tmp_path / "smoke", smoke_rows())
        instance_id = _mounted(app, tmp_path / "smoke")

        response = client.get(
            REPORT_ENDPOINT,
            query_string={"instanceId": instance_id},
            headers={"Accept-Encoding": accept_encoding},
        )

        assert response.status_code == 200
        assert response.headers["Content-Encoding"] == accept_encoding
        cache_directory = _cache_directory(app)
        assert _entries(cache_directory) == []
        assert not list(cache_directory.glob(f"*{perf_report_cache.GZIP_SUFFIX}"))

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

    def test_the_child_refuses_a_range_itself_and_stores_nothing(
        self, app, tmp_path, in_child
    ):
        """The route refuses one before building (#2620); a child still checks its own."""
        source = FileSource.at(
            write_ops_perf(tmp_path / "signposted", signposted_rows())
        )
        options = OpsPerformanceReportQueries._report_options(start_signpost="NO_SUCH")
        directory = _cache_directory(app)

        with pytest.raises(InvalidSignpostRange, match="NO_SUCH"):
            perf_report_builder.report_frame(
                source,
                options,
                directory,
                perf_report_cache.entry_key(source, options),
                lambda: build_report_json(source, options),
                max_bytes=CACHE_BYTES,
            )

        assert _entries(directory) == []

    def test_a_range_is_checked_against_the_signposts_a_child_handed_on(
        self, app, client, tmp_path, children_only
    ):
        """The worker never parses a CSV a child builds, yet once one child has read
        it an unknown name on it is refused with no build. #2620"""
        write_ops_perf(tmp_path / "signposted", signposted_rows())
        instance_id = _mounted(app, tmp_path / "signposted")

        whole = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})
        refused = _ranged(client, instance_id, "NO_SUCH", "PERF_STRAT")

        assert whole.status_code == 200
        assert [response.status_code for response in refused] == [400, 400]
        assert len(children_only) == 1

    def test_a_child_that_refuses_a_range_hands_on_the_signposts_too(
        self, app, client, tmp_path, children_only
    ):
        """Until the worker holds a CSV's signposts a range goes to its child, as it
        did before (#2695 tracks refusing it first); the child answers as the worker
        then does."""
        write_ops_perf(tmp_path / "signposted", signposted_rows())
        instance_id = _mounted(app, tmp_path / "signposted")

        by_child, by_worker, other = _ranged(
            client, instance_id, "NO_SUCH", "NO_SUCH", "PERF_STRAT"
        )

        assert by_child.status_code == by_worker.status_code == other.status_code == 400
        assert by_worker.get_json() == by_child.get_json()
        assert len(children_only) == 1

    def test_ranges_on_a_csv_without_signposts_share_one_child_build(
        self, app, client, tmp_path, children_only
    ):
        """Its names are all ignored, so each new one built the same report again."""
        write_ops_perf(tmp_path / "smoke", smoke_rows())
        instance_id = _mounted(app, tmp_path / "smoke")

        whole = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})
        ranged = _ranged(client, instance_id, "x0", "x1", "x2")

        assert whole.status_code == 200
        for response in ranged:
            assert response.status_code == 200
            assert response.get_json()["signpost_range_ignored"] is True
        # The whole report's, then the one every range shares: their flags differ.
        assert len(children_only) == 2
        assert len(_entries(_cache_directory(app))) == 2

    def test_a_first_range_on_a_csv_without_signposts_is_stored_under_the_shared_key(
        self, app, client, tmp_path, children_only
    ):
        """#2620's own case, with no whole report first: its child stored the report
        under `x0`, so `x1` built it again and a copy of `x0` stopped matching."""
        write_ops_perf(tmp_path / "smoke", smoke_rows())
        instance_id = _mounted(app, tmp_path / "smoke")

        first, second = _ranged(client, instance_id, "x0", "x1")
        again = client.get(
            REPORT_ENDPOINT,
            query_string={"instanceId": instance_id, "start_signpost": "x0"},
            headers={"If-None-Match": first.headers["ETag"]},
        )

        assert [first.status_code, second.status_code] == [200, 200]
        assert second.headers["ETag"] == first.headers["ETag"]
        assert again.status_code == 304
        assert len(children_only) == 1
        assert len(_entries(_cache_directory(app))) == 1

    def test_another_workers_first_range_finds_the_shared_report_stored(
        self, app, client, tmp_path, children_only
    ):
        """A worker that never read the CSV keys a range as asked; its child finds
        the report another worker's child stored, and doesn't build it again."""
        write_ops_perf(tmp_path / "smoke", smoke_rows())
        instance_id = _mounted(app, tmp_path / "smoke")
        [first] = _ranged(client, instance_id, "x0")
        [entry] = _entries(_cache_directory(app))
        stored = entry.stat().st_ino

        perf_report_builder.clear_child_signposts()
        [second] = _ranged(client, instance_id, "x1")

        assert second.status_code == 200
        assert second.headers["ETag"] == first.headers["ETag"]
        assert len(children_only) == 2
        # Storing it again would have swapped in a new file.
        assert entry.stat().st_ino == stored

    @pytest.mark.parametrize(
        "holds_it", [True, False], ids=["the shared report's tag", "another tag"]
    )
    def test_a_worker_without_the_signposts_revalidates_a_copy_of_the_shared_report(
        self, app, client, tmp_path, children_only, holds_it
    ):
        """It keys the range as asked, so the copy is matched against the key its
        child found the report under: a 304, not the whole report again."""
        write_ops_perf(tmp_path / "smoke", smoke_rows())
        instance_id = _mounted(app, tmp_path / "smoke")
        [first] = _ranged(client, instance_id, "x0")
        tag = first.headers["ETag"] if holds_it else 'W/"another-report"'

        perf_report_builder.clear_child_signposts()
        response = client.get(
            REPORT_ENDPOINT,
            query_string={"instanceId": instance_id, "start_signpost": "x1"},
            headers={"If-None-Match": tag},
        )

        assert response.status_code == (304 if holds_it else 200)
        assert response.data == (b"" if holds_it else first.data)
        assert response.headers["ETag"] == first.headers["ETag"]
        assert len(children_only) == 2

    @pytest.mark.parametrize(
        "worker_holds_signposts", [True, False], ids=["held", "not held"]
    )
    def test_a_damaged_shared_entry_is_rebuilt_under_the_shared_key(
        self, app, client, tmp_path, children_only, worker_holds_signposts
    ):
        """Whether the worker or its child found the damaged frame, the rebuild goes
        to the key all ignored ranges share, and nothing under either name's own."""
        write_ops_perf(tmp_path / "smoke", smoke_rows())
        instance_id = _mounted(app, tmp_path / "smoke")
        [first] = _ranged(client, instance_id, "x0")
        [entry] = _entries(_cache_directory(app))
        entry.write_bytes(b"not a zstd frame")

        if not worker_holds_signposts:
            perf_report_builder.clear_child_signposts()
        [second] = _ranged(client, instance_id, "x1")

        assert second.status_code == 200
        assert second.get_json() == first.get_json()
        assert _entries(_cache_directory(app)) == [entry]
        assert zstd.uncompress(entry.read_bytes()) == second.data
        # Then the rebuild's child, after the one that found the damage if any.
        assert len(children_only) == (2 if worker_holds_signposts else 3)

    def test_a_range_is_checked_in_the_tracing_mode_it_was_asked_in(
        self, app, client, tmp_path, children_only
    ):
        """PERF_END..PERF_START holds rows only by host time: in file order, as tracing
        mode reads, its end comes first."""
        write_ops_perf(tmp_path / "reversed", host_time_reversed_rows())
        instance_id = _mounted(app, tmp_path / "reversed")

        [traced] = _ranged(
            client, instance_id, "PERF_START", end_signpost="PERF_END", tracing_mode="1"
        )
        [refused] = _ranged(
            client, instance_id, "PERF_END", end_signpost="PERF_START", tracing_mode="1"
        )
        [untraced] = _ranged(client, instance_id, "PERF_END", end_signpost="PERF_START")

        assert traced.status_code == 200
        assert refused.status_code == 400
        assert "before start signpost" in refused.get_json()["error"]
        assert untraced.status_code == 200
        # The traced range's child, then the untraced one's: the refusal took none.
        assert len(children_only) == 2

    def test_a_name_kept_at_two_positions_still_bounds_both_ends(
        self, app, client, tmp_path, children_only
    ):
        """A child hands on each name's first two positions: enough for a range that
        starts and ends on one name, and to refuse one on a name that occurs once."""
        rows = smoke_rows()
        for position, name in ((2, "A"), (5, "X"), (8, "A"), (11, "A")):
            rows.insert(position, signpost(name, rows[position]))
        write_ops_perf(tmp_path / "repeated", rows)
        instance_id = _mounted(app, tmp_path / "repeated")

        whole = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})
        [honoured] = _ranged(client, instance_id, "A", end_signpost="A")
        [refused] = _ranged(client, instance_id, "X", end_signpost="X")

        assert [whole.status_code, honoured.status_code] == [200, 200]
        assert refused.status_code == 400
        assert "occurs once" in refused.get_json()["error"]
        # The whole report's, then the honoured range's: the refusal took none.
        assert len(children_only) == 2

    def test_a_csv_with_too_many_names_to_keep_leaves_each_range_to_a_child(
        self, app, client, tmp_path, children_only
    ):
        """No record to check against, so the build refuses it, as before #2620
        (#2695 tracks refusing it first)."""
        rows = smoke_rows()
        named = [
            signpost(f"S{index}", rows[0])
            for index in range(MAX_CHECKED_SIGNPOST_NAMES + 1)
        ]
        write_ops_perf(tmp_path / "many", named + rows)
        instance_id = _mounted(app, tmp_path / "many")

        whole = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})
        [refused] = _ranged(client, instance_id, "NO_SUCH")

        assert whole.status_code == 200
        assert refused.status_code == 400
        assert "no signpost named 'NO_SUCH'" in refused.get_json()["error"]
        assert len(children_only) == 2

    def test_signposts_handed_on_in_one_tracing_mode_check_no_range_in_the_other(
        self, app, client, tmp_path, children_only
    ):
        """Tracing mode decides the rows a bound resolves to, so each has its own."""
        write_ops_perf(tmp_path / "signposted", signposted_rows())
        instance_id = _mounted(app, tmp_path / "signposted")

        whole = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})
        traced = _ranged(client, instance_id, "NO_SUCH", "NO_SUCH", tracing_mode="true")

        assert whole.status_code == 200
        assert [response.status_code for response in traced] == [400, 400]
        # The first traced range's child handed on that mode's signposts.
        assert len(children_only) == 2

    def test_a_csv_a_child_cannot_read_is_refused_with_no_second_child(
        self, app, client, tmp_path, children_only
    ):
        """Its failure is kept as its signposts would be, so a range costs no child."""
        write_unterminated_ops_perf(tmp_path / "unterminated")
        instance_id = _mounted(app, tmp_path / "unterminated")

        by_child, by_worker = _ranged(client, instance_id, "A", "B")

        assert [by_child.status_code, by_worker.status_code] == [422, 422]
        assert by_worker.get_json() == by_child.get_json()
        assert len(children_only) == 1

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
            kwargs["stderr"].write(b"Traceback: boom")
            return subprocess.CompletedProcess(command, 1)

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

    def test_a_child_past_its_deadline_stops_itself_and_leaves_nothing(
        self, app, client, instance_id, monkeypatch, caplog
    ):
        # Shorter than the child's imports, so it is still running at its deadline.
        monkeypatch.setattr(perf_report_builder, "MAX_REPORT_BUILD_SECONDS", 0.3)
        monkeypatch.setattr(perf_report_builder, "CHILD_EXIT_GRACE_SECONDS", 60)
        started = time.monotonic()

        response = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})

        assert response.status_code == 500
        assert "longer than" in response.get_json()["error"]
        # It stopped itself: the parent would have waited a minute.
        assert time.monotonic() - started < 30
        _assert_no_build_left(_cache_directory(app))

    def test_a_child_that_ignores_its_deadline_is_killed(
        self, app, client, instance_id, monkeypatch
    ):
        monkeypatch.setattr(perf_report_builder, "MAX_REPORT_BUILD_SECONDS", 0.3)
        monkeypatch.setattr(perf_report_builder, "CHILD_EXIT_GRACE_SECONDS", 0)
        run = subprocess.run
        children = []

        def _run_without_its_own_deadline(command, **kwargs):
            command = list(command)
            command[command.index("--deadline-seconds") + 1] = "3600"
            children.append(command)
            return run(command, **kwargs)

        monkeypatch.setattr(
            perf_report_builder.subprocess, "run", _run_without_its_own_deadline
        )
        started = time.monotonic()

        response = client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})

        assert response.status_code == 500
        assert "longer than" in response.get_json()["error"]
        assert len(children) == 1
        assert time.monotonic() - started < 30
        _assert_no_build_left(_cache_directory(app))

    def test_a_child_that_warns_but_succeeds_is_logged(
        self, client, instance_id, monkeypatch, caplog
    ):
        def _run(command, **kwargs):
            workspace = Path(command[command.index("--workspace") + 1])
            (workspace / "report.json.zst").write_bytes(zstd.compress(b"{}"))
            _write_ok_result(workspace, command[command.index("--key") + 1])
            kwargs["stderr"].write(b"WARNING Could not store performance report")
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(perf_report_builder.subprocess, "run", _run)

        with caplog.at_level(logging.WARNING):
            response = client.get(
                REPORT_ENDPOINT, query_string={"instanceId": instance_id}
            )

        assert response.status_code == 200
        assert "Could not store performance report" in caplog.text

    def test_the_child_keeps_its_temporary_files_in_its_workspace(
        self, client, instance_id, monkeypatch
    ):
        environments = []

        def _run(command, **kwargs):
            environments.append((command, kwargs["env"]))
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        monkeypatch.setattr(perf_report_builder.subprocess, "run", _run)

        client.get(REPORT_ENDPOINT, query_string={"instanceId": instance_id})

        [(command, environment)] = environments
        workspace = command[command.index("--workspace") + 1]
        assert environment["TMPDIR"] == environment["TEMP"] == workspace


def _assert_no_build_left(directory):
    assert _entries(directory) == []
    workspaces = directory / perf_report_builder.WORKSPACE_DIRECTORY_NAME
    assert not workspaces.exists() or list(workspaces.iterdir()) == []


class TestChildMain:
    def _main(
        self,
        tmp_path,
        options=LINKED_VIEW_OPTIONS,
        source=None,
        cache_max_bytes=CACHE_BYTES,
    ):
        """Run a child's `main`; a `cache_max_bytes` of None passes no cap, as a
        parent started before an in-place upgrade would."""
        source = source or _source(tmp_path)
        directory = tmp_path / "cache"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        key = perf_report_cache.entry_key(source, options)
        cap = (
            []
            if cache_max_bytes is None
            else ["--cache-max-bytes", str(cache_max_bytes)]
        )
        status = perf_report_builder.main(
            [
                "--source",
                orjson.dumps(dataclasses.asdict(source)).decode(),
                "--options",
                orjson.dumps(dataclasses.asdict(options)).decode(),
                "--cache-directory",
                str(directory),
                *cap,
                "--key",
                key,
                "--workspace",
                str(workspace),
            ]
        )
        return status, directory, workspace

    @pytest.fixture
    def built(self, monkeypatch):
        def _built(healthy):
            monkeypatch.setattr(
                "ttnn_visualizer.csv_queries.build_report_json",
                lambda source, options: (b'{"report":[]}', healthy),
            )

        return _built

    def test_a_healthy_build_is_stored(self, tmp_path, built):
        built(True)
        status, directory, workspace = self._main(tmp_path)

        assert status == 0
        assert len(_entries(directory)) == 1
        assert zstd.uncompress((workspace / "report.json.zst").read_bytes()) == (
            b'{"report":[]}'
        )

    @pytest.mark.parametrize("cache_max_bytes", [0, None])
    def test_a_child_with_the_cache_off_or_no_cap_stores_nothing(
        self, tmp_path, built, cache_max_bytes
    ):
        """It still names the key, which the response's tag is. #2647"""
        built(True)
        status, directory, workspace = self._main(
            tmp_path, cache_max_bytes=cache_max_bytes
        )

        assert status == 0
        assert _entries(directory) == []
        assert _result(workspace)["key"] is not None
        assert zstd.uncompress((workspace / "report.json.zst").read_bytes()) == (
            b'{"report":[]}'
        )

    def test_the_child_hands_on_the_signposts_it_read(self, tmp_path, built):
        built(True)
        status, _, workspace = self._main(tmp_path)

        assert status == 0
        handed_on = workspace / perf_report_builder._SIGNPOSTS_FILE_NAME
        assert orjson.loads(handed_on.read_bytes()) == {
            "positions_by_name": {},
            "sorted_by_host_time": False,
        }

    def test_the_child_reads_the_signposts_in_the_tracing_mode_it_builds_in(
        self, tmp_path, built
    ):
        """Its worker keeps the record under the mode it asked for, so the two must
        agree: by host time the reversed capture's first PERF_START is its second."""
        built(True)
        source = FileSource.at(
            write_ops_perf(tmp_path / "reversed", host_time_reversed_rows())
        )
        handed_on = {}
        for tracing_mode in (True, False):
            run = tmp_path / f"tracing-{tracing_mode}"
            run.mkdir()
            options = dataclasses.replace(
                LINKED_VIEW_OPTIONS, tracing_mode=tracing_mode
            )
            status, _, workspace = self._main(run, options, source)
            assert status == 0
            signposts = workspace / perf_report_builder._SIGNPOSTS_FILE_NAME
            handed_on[tracing_mode] = orjson.loads(signposts.read_bytes())

        assert handed_on[True]["sorted_by_host_time"] is False
        assert handed_on[False]["sorted_by_host_time"] is True
        assert handed_on[True]["positions_by_name"]["PERF_START"] == [4, 15]
        assert handed_on[False]["positions_by_name"]["PERF_START"] == [15, 4]

    def test_a_child_whose_csv_changed_hands_on_nothing_but_still_builds(
        self, tmp_path, built, monkeypatch
    ):
        """The build raises the change itself, as it did before. #2620"""
        built(True)

        def _changed(source, tracing_mode):
            raise PerformanceSourceChanged()

        monkeypatch.setattr("ttnn_visualizer.csv_queries.signposts_record", _changed)
        status, directory, workspace = self._main(tmp_path)

        assert status == 0
        assert not (workspace / perf_report_builder._SIGNPOSTS_FILE_NAME).exists()
        assert len(_entries(directory)) == 1

    def test_a_child_that_cannot_read_the_signposts_still_builds(
        self, tmp_path, built, monkeypatch, caplog
    ):
        """Handing them on only spares later builds, so its failure fails none."""
        built(True)

        def _broken(source, tracing_mode):
            raise TypeError("a bug in the read")

        monkeypatch.setattr("ttnn_visualizer.csv_queries.signposts_record", _broken)
        with caplog.at_level(logging.WARNING):
            status, directory, workspace = self._main(tmp_path)

        assert status == 0
        assert not (workspace / perf_report_builder._SIGNPOSTS_FILE_NAME).exists()
        assert len(_entries(directory)) == 1
        assert "a bug in the read" in caplog.text

    def test_a_range_the_csv_ignores_is_stored_under_the_key_all_share(
        self, tmp_path, built
    ):
        """Its worker held no signposts to key it by, so it asked for the name. #2620"""
        built(True)
        source = _source(tmp_path)
        options = OpsPerformanceReportQueries._report_options(start_signpost="x0")

        status, directory, workspace = self._main(tmp_path, options, source)

        shared = perf_report_cache.entry_key(source, _ignored(options))
        assert status == 0
        assert _result(workspace)["key"] == shared
        assert [entry.name for entry in _entries(directory)] == [
            shared + perf_report_cache.ENTRY_SUFFIX
        ]

    def test_a_report_stored_under_the_shared_key_is_not_built_again(
        self, tmp_path, monkeypatch
    ):
        source = _source(tmp_path)
        options = OpsPerformanceReportQueries._report_options(start_signpost="x0")
        shared = perf_report_cache.entry_key(source, _ignored(options))
        stored = perf_report_cache.write_entry(
            tmp_path / "cache", shared, b'{"report":[]}', max_bytes=CACHE_BYTES
        )
        monkeypatch.setattr(
            "ttnn_visualizer.csv_queries.build_report_json", _never_built
        )

        status, _, workspace = self._main(tmp_path, options, source)

        assert status == 0
        assert _result(workspace) == {"outcome": "ok", "key": shared}
        assert (workspace / "report.json.zst").read_bytes() == stored

    def test_a_report_stored_under_the_key_asked_for_is_not_built_again(
        self, tmp_path, monkeypatch
    ):
        """The child always looks before it builds, under its worker's own key too."""
        source = _source(tmp_path)
        key = perf_report_cache.entry_key(source, LINKED_VIEW_OPTIONS)
        stored = perf_report_cache.write_entry(
            tmp_path / "cache", key, b'{"report":[]}', max_bytes=CACHE_BYTES
        )
        monkeypatch.setattr(
            "ttnn_visualizer.csv_queries.build_report_json", _never_built
        )

        status, _, workspace = self._main(tmp_path, LINKED_VIEW_OPTIONS, source)

        assert status == 0
        assert _result(workspace) == {"outcome": "ok", "key": key}
        assert (workspace / "report.json.zst").read_bytes() == stored

    def test_the_child_refuses_a_range_from_the_signposts_it_hands_on(
        self, tmp_path, monkeypatch
    ):
        """As its worker will, and without reading them again to build."""
        source = FileSource.at(
            write_ops_perf(tmp_path / "signposted", signposted_rows())
        )
        options = OpsPerformanceReportQueries._report_options(start_signpost="NO_SUCH")
        monkeypatch.setattr(
            "ttnn_visualizer.csv_queries.build_report_json", _never_built
        )

        status, directory, workspace = self._main(tmp_path, options, source)

        result = _result(workspace)
        assert status == 0
        assert result["outcome"] == "invalid_signpost_range"
        assert "no signpost named 'NO_SUCH'" in result["message"]
        assert _entries(directory) == []

    def test_the_child_refuses_a_range_on_a_csv_it_cannot_read_without_building(
        self, tmp_path, monkeypatch
    ):
        """With the reason its worker will give from the record afterwards."""
        source = FileSource.at(write_unterminated_ops_perf(tmp_path / "unterminated"))
        options = OpsPerformanceReportQueries._report_options(start_signpost="A")
        monkeypatch.setattr(
            "ttnn_visualizer.csv_queries.build_report_json", _never_built
        )

        status, directory, workspace = self._main(tmp_path, options, source)

        result = _result(workspace)
        assert status == 0
        assert result["outcome"] == "data_format"
        assert "could not read the report's signposts" in result["message"]
        assert _entries(directory) == []

    @pytest.mark.parametrize(
        "options",
        [
            LINKED_VIEW_OPTIONS,
            OpsPerformanceReportQueries._report_options(start_signpost="x0"),
        ],
        ids=["whole", "a range the csv ignores"],
    )
    def test_a_degraded_build_is_returned_but_never_stored(
        self, tmp_path, built, options
    ):
        """Under the key it was asked for or the one a range moves to."""
        built(False)
        source = _source(tmp_path)
        status, directory, workspace = self._main(tmp_path, options, source)

        assert status == 0
        assert _entries(directory) == []
        report = perf_report_builder._child_report(
            source, perf_report_cache.entry_key(source, options), options, workspace, 0
        )
        assert report.key is None
        assert zstd.uncompress(report.frame) == b'{"report":[]}'


def test_an_abandoned_workspace_is_removed_and_a_live_one_kept(
    tmp_path, needs_real_cache_room
):
    directory = tmp_path / "cache"
    workspaces = directory / perf_report_builder.WORKSPACE_DIRECTORY_NAME
    abandoned = workspaces / "perf-report-build-abandoned"
    live = workspaces / "perf-report-build-live"
    for workspace in (abandoned, live):
        workspace.mkdir(parents=True)
        (workspace / "report.json.zst").write_bytes(b"frame")
    limit = perf_report_builder.MAX_REPORT_BUILD_SECONDS
    old = time.time() - 3 * (limit + perf_report_builder.CHILD_EXIT_GRACE_SECONDS)
    os.utime(abandoned, (old, old))
    # Older than any build may run, but not than a child that ignored its
    # deadline until the parent killed it.
    recent = time.time() - limit - 1
    os.utime(live, (recent, recent))

    fresh = perf_report_builder._new_workspace(directory, csv_bytes=0)

    assert sorted(path.name for path in workspaces.iterdir()) == sorted(
        [live.name, fresh.name]
    )


def test_a_workspace_is_made_elsewhere_when_builds_cannot_take_one(
    tmp_path, monkeypatch
):
    """A `builds` directory that exists but can't be written: read-only since, or on
    a full disk."""
    directory = tmp_path / "cache"
    (directory / perf_report_builder.WORKSPACE_DIRECTORY_NAME).mkdir(parents=True)
    make = tempfile.mkdtemp
    elsewhere = tmp_path / "system-temporary"
    elsewhere.mkdir()

    def _mkdtemp(prefix=None, dir=None):
        if dir is not None:
            raise OSError(28, "No space left on device")
        return make(prefix=prefix, dir=elsewhere)

    monkeypatch.setattr(perf_report_builder.tempfile, "mkdtemp", _mkdtemp)

    workspace = perf_report_builder._new_workspace(directory, csv_bytes=0)

    assert workspace.parent == elsewhere


def test_a_workspace_is_made_elsewhere_on_a_nearly_full_disk(tmp_path, monkeypatch):
    """A directory can still be made on a full disk, with no room for the child's
    files, which would then fail the build rather than only its entry."""
    directory = tmp_path / "cache"
    workspaces = directory / perf_report_builder.WORKSPACE_DIRECTORY_NAME
    csv_bytes = 10 << 20
    needed = (
        perf_report_builder.WORKSPACE_FREE_BYTES_PER_CSV_BYTE * csv_bytes
        + perf_report_builder.WORKSPACE_FREE_MARGIN_BYTES
        + perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE
    )
    free = {"bytes": needed - 1}
    monkeypatch.setattr(
        perf_report_builder.shutil,
        "disk_usage",
        lambda path: types.SimpleNamespace(free=free["bytes"]),
    )

    elsewhere = perf_report_builder._new_workspace(directory, csv_bytes)
    free["bytes"] = needed
    beside_the_cache = perf_report_builder._new_workspace(directory, csv_bytes)

    try:
        assert elsewhere.parent != workspaces
        assert beside_the_cache.parent == workspaces
    finally:
        shutil.rmtree(elsewhere, ignore_errors=True)


@pytest.mark.parametrize(
    "handed_on",
    [
        pytest.param(None, id="no file"),
        pytest.param(b"not json", id="not json"),
        pytest.param({"tracing_mode": False}, id="no record's keys"),
        pytest.param([], id="not an object"),
        pytest.param({"error": 1}, id="error not text"),
        pytest.param({"positions_by_name": {}}, id="no order"),
        pytest.param(
            {"positions_by_name": {"A": []}, "sorted_by_host_time": True},
            id="a name with no position",
        ),
        pytest.param(
            {"positions_by_name": {"A": ["0"]}, "sorted_by_host_time": True},
            id="a position not a number",
        ),
        pytest.param(
            {"positions_by_name": {"A": [True]}, "sorted_by_host_time": True},
            id="a position that is a bool",
        ),
        pytest.param(
            {
                "error": "EOF inside string",
                "positions_by_name": {"A": [0]},
                "sorted_by_host_time": True,
            },
            id="an error beside names",
        ),
        pytest.param(
            {"positions_by_name": {"A": [0, 4, 8]}, "sorted_by_host_time": True},
            id="three positions",
        ),
        pytest.param(
            {
                "positions_by_name": {
                    f"S{index}": [index]
                    for index in range(
                        perf_report_builder.MAX_CHECKED_SIGNPOST_NAMES + 1
                    )
                },
                "sorted_by_host_time": True,
            },
            id="too many names",
        ),
        pytest.param(
            {
                "positions_by_name": {
                    "S" * (perf_report_builder.MAX_CHECKED_SIGNPOST_NAME_CHARS + 1): [0]
                },
                "sorted_by_host_time": True,
            },
            id="too long a name",
        ),
        pytest.param(
            {
                "tracing_mode": False,
                "record": {
                    "positions_by_name": {"A": [0]},
                    "sorted_by_host_time": True,
                },
            },
            id="an envelope around a record",
        ),
    ],
)
def test_signposts_a_child_could_not_hand_on_are_not_kept(tmp_path, handed_on, caplog):
    """No file is what a child whose CSV changed leaves, and the build's 422 follows,
    so it's not worth a warning. A record no range can be checked against, kept, would
    fail every one with a 500 until evicted."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if handed_on is not None:
        written = handed_on if isinstance(handed_on, bytes) else orjson.dumps(handed_on)
        (workspace / perf_report_builder._SIGNPOSTS_FILE_NAME).write_bytes(written)
    source = _source(tmp_path)

    with caplog.at_level(logging.WARNING, logger=perf_report_builder.__name__):
        perf_report_builder._keep_child_signposts(source, False, workspace)

    assert perf_report_builder.child_signposts(source, False) is None
    assert perf_report_builder.child_signposts(source, True) is None
    warned = [
        record.getMessage()
        for record in caplog.records
        if record.name == perf_report_builder.__name__
        and record.levelno == logging.WARNING
    ]
    assert len(warned) == (0 if handed_on is None else 1)
    assert all(
        "signposts a build of" in message and source.path in message
        for message in warned
    )


def _names_at_every_bound():
    names = [
        f"S{index}" for index in range(perf_report_builder.MAX_CHECKED_SIGNPOST_NAMES)
    ]
    names[0] += "x" * (
        perf_report_builder.MAX_CHECKED_SIGNPOST_NAME_CHARS - sum(map(len, names))
    )
    return {name: [index, index + 1] for index, name in enumerate(names)}


AT_EVERY_BOUND = _names_at_every_bound()


@pytest.mark.parametrize(
    "record",
    [
        {},
        {"error": "could not read the report's signposts: EOF inside string"},
        {"positions_by_name": {"A": [0, 4], "B": [2]}, "sorted_by_host_time": True},
        {"positions_by_name": AT_EVERY_BOUND, "sorted_by_host_time": False},
    ],
    ids=["too many names", "unreadable", "named", "at every bound"],
)
def test_each_kind_of_record_a_child_hands_on_is_kept_as_written(tmp_path, record):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / perf_report_builder._SIGNPOSTS_FILE_NAME).write_bytes(
        orjson.dumps(record)
    )
    source = _source(tmp_path)

    perf_report_builder._keep_child_signposts(source, True, workspace)

    # Under the tracing mode the worker asked for, the only one it was read in.
    assert perf_report_builder.child_signposts(source, True) == record
    assert perf_report_builder.child_signposts(source, False) is None


def test_the_signposts_children_hand_on_are_kept_for_a_bounded_number_of_csvs(
    tmp_path,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / perf_report_builder._SIGNPOSTS_FILE_NAME).write_bytes(
        orjson.dumps({"error": "unreadable"})
    )
    sources = [
        FileSource(str(tmp_path / f"{index}.csv"), 0, 0, index, 0)
        for index in range(perf_report_builder.MAX_KEPT_CHILD_SIGNPOSTS + 1)
    ]

    for source in sources[:-1]:
        perf_report_builder._keep_child_signposts(source, True, workspace)
    # Read since, so the least recently used is now the second.
    assert perf_report_builder.child_signposts(sources[0], True) == {
        "error": "unreadable"
    }
    perf_report_builder._keep_child_signposts(sources[-1], True, workspace)

    assert perf_report_builder.child_signposts(sources[1], True) is None
    assert perf_report_builder.child_signposts(sources[0], True) is not None
    assert perf_report_builder.child_signposts(sources[-1], True) is not None
    assert perf_report_builder.child_signposts(sources[-1], False) is None


RANGED_OPTIONS = OpsPerformanceReportQueries._report_options(start_signpost="x0")


@pytest.mark.parametrize(
    "options, named",
    [
        pytest.param(RANGED_OPTIONS, lambda source: "../../escaped", id="a path"),
        pytest.param(RANGED_OPTIONS, lambda source: 1, id="not text"),
        pytest.param(
            RANGED_OPTIONS,
            lambda source: perf_report_cache.entry_key(
                source,
                dataclasses.replace(
                    RANGED_OPTIONS, hide_host_ops=not RANGED_OPTIONS.hide_host_ops
                ),
            ),
            id="another report of its csv",
        ),
        pytest.param(
            RANGED_OPTIONS,
            lambda source: perf_report_cache.entry_key(
                source, _ignored(dataclasses.replace(RANGED_OPTIONS, tracing_mode=True))
            ),
            id="the shared key in the other tracing mode",
        ),
        pytest.param(
            LINKED_VIEW_OPTIONS,
            lambda source: perf_report_cache.entry_key(
                source, _ignored(LINKED_VIEW_OPTIONS)
            ),
            id="the shared key of a whole report",
        ),
    ],
)
def test_a_child_result_naming_another_key_is_a_failed_build(
    tmp_path, options, named, caplog
):
    """The key names cache files this worker reads, writes and removes, so only the
    one it asked for, or the one any range moves to on a CSV without signposts."""
    source = _source(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    record = {"positions_by_name": {}, "sorted_by_host_time": False}
    (workspace / perf_report_builder._SIGNPOSTS_FILE_NAME).write_bytes(
        orjson.dumps(record)
    )
    (workspace / "report.json.zst").write_bytes(zstd.compress(b"{}"))
    (workspace / "result.json").write_bytes(
        orjson.dumps({"outcome": "ok", "key": named(source)})
    )
    asked = perf_report_cache.entry_key(source, options)

    with pytest.raises(PerformanceReportBuildFailed, match="unexpected cache key"):
        perf_report_builder._child_report(source, asked, options, workspace, 0)

    assert "named an unexpected cache key" in caplog.text
    # Kept before the result is read, as a refusing child's are: only its key is bad.
    assert perf_report_builder.child_signposts(source, options.tracing_mode) == record


def test_only_the_tail_of_a_childs_stderr_is_read(tmp_path):
    limit = perf_report_builder.MAX_LOGGED_CHILD_STDERR_BYTES
    stderr = tmp_path / "stderr.log"
    stderr.write_bytes(b"a" * (10 * limit) + b"the end")

    tail = perf_report_builder._tail(stderr)

    assert len(tail) == limit
    assert tail.endswith("the end")


def _source(tmp_path):
    csv_path = tmp_path / "ops_perf_results.csv"
    csv_path.write_text("OP TYPE,OP CODE\ntt_dnn_device,Matmul\n")
    return FileSource.at(csv_path)


def _ignored(options):
    """`options` with the range any range on a report without signposts becomes."""
    start, end = IGNORED_SIGNPOST_RANGE
    return dataclasses.replace(options, start_signpost=start, end_signpost=end)


def _result(workspace):
    return orjson.loads((workspace / "result.json").read_bytes())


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
            results["report"] = target()
        except BaseException as error:
            results["error"] = error

    thread = threading.Thread(target=_run)
    thread.start()
    return thread, results


class TestOneBuildPerKey:
    def test_concurrent_requests_share_one_build(self, tmp_path, monkeypatch):
        source = _source(tmp_path)
        directory = tmp_path / "cache"
        release = threading.Event()
        calls = []
        build = _blocking_build(release, calls)
        following = threading.Event()
        follow_flight = perf_report_builder._follow_flight

        def _following(flight):
            following.set()
            return follow_flight(flight)

        monkeypatch.setattr(perf_report_builder, "_follow_flight", _following)

        def _request():
            return perf_report_builder.report_frame(
                source,
                LINKED_VIEW_OPTIONS,
                directory,
                "key",
                build,
                max_bytes=CACHE_BYTES,
            )

        first, first_results = _in_thread(_request)
        _until(lambda: calls)
        second, second_results = _in_thread(_request)
        assert following.wait(BACKGROUND_DEADLINE_SECONDS)
        release.set()
        first.join()
        second.join()

        assert len(calls) == 1
        # The follower is handed the leader's report, not a fresh read of the entry.
        assert second_results["report"] is first_results["report"]
        assert first_results["report"].key == "key"
        assert zstd.uncompress(first_results["report"].frame) == b'{"report":[]}'

    def test_a_failed_build_fails_every_request_waiting_on_it(self, tmp_path):
        source = _source(tmp_path)
        release = threading.Event()
        calls = []

        def _fail():
            raise PerformanceReportBuildFailed("exited with 1")

        build = _blocking_build(release, calls, outcome=_fail)

        def _request():
            return perf_report_builder.report_frame(
                source,
                LINKED_VIEW_OPTIONS,
                tmp_path / "cache",
                "key",
                build,
                max_bytes=CACHE_BYTES,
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
            max_bytes=CACHE_BYTES,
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
                max_bytes=CACHE_BYTES,
            )
        )
        time.sleep(SETTLE_SECONDS)
        perf_report_cache.write_entry(
            directory, "key", b'{"built":"elsewhere"}', max_bytes=CACHE_BYTES
        )
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
        waiter.join(BACKGROUND_DEADLINE_SECONDS)

        assert calls == []
        assert zstd.uncompress(results["report"].frame) == b'{"built":"elsewhere"}'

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
                    max_bytes=CACHE_BYTES,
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
            source,
            LINKED_VIEW_OPTIONS,
            directory,
            "key",
            lambda: (b"{}", False),
            max_bytes=CACHE_BYTES,
        )
        inode = perf_report_builder.build_lock_path(directory, "key").stat().st_ino

        perf_report_builder.report_frame(
            source,
            LINKED_VIEW_OPTIONS,
            directory,
            "key",
            lambda: (b"{}", False),
            max_bytes=CACHE_BYTES,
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
                max_bytes=CACHE_BYTES,
            )

        locks = list(directory.glob("build-*.lock"))
        assert 1 < len(locks) <= perf_report_builder.BUILD_LOCK_STRIPES

    @pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
    def test_a_worker_queued_for_a_build_slot_does_not_hold_the_lock(
        self, tmp_path, in_child, monkeypatch
    ):
        monkeypatch.setattr(perf_report_builder, "MAX_CONCURRENT_REPORT_BUILDS", 1)
        perf_report_builder._build_slots.cache_clear()
        built = []

        def _build_in_child(source, options, directory, key, max_bytes):
            built.append(key)
            return perf_report_cache.ReportFrame(
                perf_report_cache.write_entry(
                    directory, key, b"{}", max_bytes=CACHE_BYTES
                ),
                key,
            )

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)
        source = _source(tmp_path)
        directory = tmp_path / "cache"
        directory.mkdir()
        slots = perf_report_builder._build_slots()
        slots.acquire()
        try:
            queued, results = _in_thread(
                lambda: perf_report_builder.report_frame(
                    source,
                    LINKED_VIEW_OPTIONS,
                    directory,
                    "key",
                    lambda: (b"", True),
                    max_bytes=CACHE_BYTES,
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
        assert zstd.uncompress(results["report"].frame) == b"{}"


class TestPrebuild:
    @pytest.fixture
    def started(self, monkeypatch):
        calls = []

        def _start_prebuild(source, options, directory, key, build_inline, max_bytes):
            calls.append((source, options, directory))
            return True

        monkeypatch.setattr(
            "ttnn_visualizer.csv_queries.start_prebuild", _start_prebuild
        )
        return calls

    def test_opening_a_report_prebuilds_its_linked_view(self, app, tmp_path, started):
        write_ops_perf(tmp_path / "smoke", smoke_rows())

        with app.test_request_context():
            update_instance(
                instance_id="pytest-prebuild", performance_path=str(tmp_path / "smoke")
            )
            update_instance(
                instance_id="pytest-prebuild", performance_path=str(tmp_path / "smoke")
            )

        assert len(started) == 1
        source, options, directory = started[0]
        assert source.path.endswith("ops_perf_results.csv")
        assert options == LINKED_VIEW_OPTIONS
        assert directory == _cache_directory(app)

    def test_opening_a_report_prebuilds_with_the_app_s_cache_cap(
        self, app, tmp_path, monkeypatch
    ):
        caps = []
        monkeypatch.setitem(app.config, "PERFORMANCE_REPORT_CACHE_MAX_BYTES", 12345)
        monkeypatch.setattr(
            OpsPerformanceReportQueries,
            "prebuild_linked_view",
            lambda path, directory, max_bytes: caps.append(max_bytes),
        )
        write_ops_perf(tmp_path / "smoke", smoke_rows())

        with app.test_request_context():
            update_instance(
                instance_id="pytest-prebuild", performance_path=str(tmp_path / "smoke")
            )

        assert caps == [12345]

    def test_a_failed_prebuild_still_opens_the_report(
        self, app, tmp_path, monkeypatch, caplog
    ):
        def _fail(*args):
            raise OSError("disk gone")

        monkeypatch.setattr(OpsPerformanceReportQueries, "prebuild_linked_view", _fail)

        with app.test_request_context():
            update_instance(
                instance_id="pytest-prebuild", performance_path=str(tmp_path)
            )

        assert "Could not start prebuilding" in caplog.text

    def test_a_small_csv_is_not_prebuilt(self, tmp_path):
        assert not perf_report_builder.start_prebuild(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            tmp_path / "cache",
            "key",
            lambda: pytest.fail("built a small CSV ahead of time"),
            max_bytes=CACHE_BYTES,
        )

    def test_a_prebuild_returns_before_its_build_ends(
        self, tmp_path, in_child, child_builds
    ):
        events, release = child_builds
        directory = tmp_path / "cache"

        started = perf_report_builder.start_prebuild(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            directory,
            "key",
            lambda: (b"", True),
            max_bytes=CACHE_BYTES,
        )

        assert started
        assert ("end", "key") not in events
        release("key")
        deadline = time.monotonic() + BACKGROUND_DEADLINE_SECONDS
        while perf_report_cache.read_entry(directory, "key") is None:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    def test_a_large_csv_is_stored_in_the_background(
        self, tmp_path, in_child, monkeypatch
    ):
        def _build_in_child(source, options, directory, key, max_bytes):
            frame = perf_report_cache.write_entry(
                directory, key, b'{"prebuilt":true}', max_bytes=CACHE_BYTES
            )
            return perf_report_cache.ReportFrame(frame, key)

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)
        directory = tmp_path / "cache"

        assert perf_report_builder.start_prebuild(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            directory,
            "key",
            lambda: (b"", True),
            max_bytes=CACHE_BYTES,
        )

        deadline = time.monotonic() + BACKGROUND_DEADLINE_SECONDS
        while perf_report_cache.read_entry(directory, "key") is None:
            assert time.monotonic() < deadline
            time.sleep(0.01)


class TestCacheOff:
    """With `PERFORMANCE_REPORT_CACHE_MAX_BYTES` of 0, nothing waits on an entry that
    never comes. #2647"""

    def test_no_prebuild_starts(self, tmp_path, in_child, monkeypatch):
        monkeypatch.setattr(
            perf_report_builder,
            "report_frame",
            lambda *args, **kwargs: pytest.fail("prebuilt a report nothing keeps"),
        )

        assert not perf_report_builder.start_prebuild(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            tmp_path / "cache",
            "key",
            lambda: (b"", True),
            max_bytes=0,
        )

    @pytest.mark.parametrize("child", [True, False])
    def test_a_build_takes_no_cross_worker_lock(
        self, tmp_path, monkeypatch, child, request
    ):
        if child:
            request.getfixturevalue("in_child")
        monkeypatch.setattr(
            perf_report_builder,
            "_cross_worker_lock",
            lambda directory, key: pytest.fail("waited on another worker's build"),
        )
        monkeypatch.setattr(
            perf_report_builder,
            "_build_in_child",
            lambda source, options, directory, key, max_bytes: (
                perf_report_cache.ReportFrame(
                    perf_report_cache.compress_report(b'{"child":true}'), key
                )
            ),
        )

        report = perf_report_builder.report_frame(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            tmp_path / "cache",
            "key",
            lambda: (b'{"inline":true}', True),
            max_bytes=0,
        )

        assert zstd.uncompress(report.frame) == (
            b'{"child":true}' if child else b'{"inline":true}'
        )
        assert report.key == "key"
        assert _entries(tmp_path / "cache") == []

    def test_a_failed_child_build_records_no_failure(
        self, tmp_path, in_child, monkeypatch
    ):
        def _failing(source, options, directory, key, max_bytes):
            raise PerformanceReportBuildFailed("exited with 1")

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _failing)

        with pytest.raises(PerformanceReportBuildFailed):
            perf_report_builder._build_once_across_workers(
                _source(tmp_path),
                LINKED_VIEW_OPTIONS,
                tmp_path / "cache",
                "key",
                lambda: (b"", True),
                max_bytes=0,
            )

        assert perf_report_cache.read_failure(tmp_path / "cache", "key") is None

    @pytest.mark.parametrize(
        "error",
        [
            PerformanceReportBuildFailed("exited with 1"),
            DataFormatError("The performance report could not be read"),
            InvalidSignpostRange("No signpost named 'end'"),
        ],
    )
    def test_a_request_after_a_failed_build_builds_again(
        self, tmp_path, in_child, monkeypatch, error
    ):
        """A passing failure, or a CSV fixed in place, is recovered from on the
        next request, as with the cache on."""
        outcomes = [error, None]
        calls = []

        def _build_in_child(source, options, directory, key, max_bytes):
            calls.append(max_bytes)
            failure = outcomes.pop(0)
            if failure is not None:
                raise failure
            return perf_report_cache.ReportFrame(
                perf_report_cache.write_entry(directory, key, b"{}", max_bytes=0),
                key,
            )

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)

        def _request():
            return perf_report_builder.report_frame(
                _source(tmp_path),
                LINKED_VIEW_OPTIONS,
                tmp_path / "cache",
                "key",
                lambda: (b"", True),
                max_bytes=0,
            )

        with pytest.raises(type(error)):
            _request()
        report = _request()

        assert zstd.uncompress(report.frame) == b"{}"
        assert calls == [0, 0]
        assert _entries(tmp_path / "cache") == []

    def test_requests_in_one_worker_still_share_a_build(
        self, tmp_path, in_child, monkeypatch
    ):
        release = threading.Event()
        calls = []

        def _build_in_child(source, options, directory, key, max_bytes):
            calls.append(max_bytes)
            release.wait(BACKGROUND_DEADLINE_SECONDS)
            return perf_report_cache.ReportFrame(
                perf_report_cache.compress_report(b"{}"), key
            )

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)

        def _request():
            return perf_report_builder.report_frame(
                _source(tmp_path),
                LINKED_VIEW_OPTIONS,
                tmp_path / "cache",
                "key",
                lambda: (b"", True),
                max_bytes=0,
            )

        threads = [_in_thread(_request) for _ in range(2)]
        time.sleep(SETTLE_SECONDS)
        release.set()
        for thread, _ in threads:
            thread.join(BACKGROUND_DEADLINE_SECONDS)

        assert calls == [0]
        assert all(results["report"].key == "key" for _, results in threads)


def _keys_by_stripe(directory, count):
    """`count` keys sharing one lock file, and one key in another."""
    stripe = perf_report_builder.build_lock_path(directory, "key-0")
    sharing = [
        key
        for key in (f"key-{index}" for index in range(10_000))
        if perf_report_builder.build_lock_path(directory, key) == stripe
    ]
    other = next(
        f"other-{index}"
        for index in range(10_000)
        if perf_report_builder.build_lock_path(directory, f"other-{index}") != stripe
    )
    return sharing[:count], other


def _hold_lock(directory, holder):
    """Another worker's build of `holder` holding its lock file."""
    descriptor = os.open(
        perf_report_builder.build_lock_path(directory, holder), os.O_CREAT | os.O_RDWR
    )
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    _write_holder(descriptor, holder)
    return descriptor


def _write_holder(descriptor, holder):
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, perf_report_builder.holder_tag(holder), 0)


@pytest.fixture
def one_slot(in_child):
    """The default: one child build per worker, which these tests rely on."""
    perf_report_builder._build_slots.cache_clear()
    yield
    perf_report_builder._build_slots.cache_clear()


@pytest.fixture
def child_builds(monkeypatch):
    """Child builds that wait on a per-key event, recording starts and ends."""
    events = []
    releases = {}

    def _build_in_child(source, options, directory, key, max_bytes):
        events.append(("start", key))
        releases.setdefault(key, threading.Event()).wait(BACKGROUND_DEADLINE_SECONDS)
        events.append(("end", key))
        return perf_report_cache.ReportFrame(
            perf_report_cache.write_entry(directory, key, b"{}", max_bytes=max_bytes),
            key,
        )

    monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)

    def _release(key):
        releases.setdefault(key, threading.Event()).set()

    return events, _release


def _request(source, directory, key, max_bytes=CACHE_BYTES):
    return _in_thread(
        lambda: perf_report_builder.report_frame(
            source,
            LINKED_VIEW_OPTIONS,
            directory,
            key,
            lambda: (b"", True),
            max_bytes=max_bytes,
        )
    )


class TestBuildSlots:
    def test_with_one_slot_a_second_report_builds_only_after_the_first(
        self, tmp_path, one_slot, child_builds
    ):
        events, release = child_builds
        directory = tmp_path / "cache"
        source = _source(tmp_path)
        (first, *_), second = _keys_by_stripe(directory, 1)

        first_thread, _ = _request(source, directory, first)
        time.sleep(SETTLE_SECONDS)
        second_thread, _ = _request(source, directory, second)
        time.sleep(SETTLE_SECONDS)

        assert events == [("start", first)]
        release(first)
        release(second)
        first_thread.join(BACKGROUND_DEADLINE_SECONDS)
        second_thread.join(BACKGROUND_DEADLINE_SECONDS)
        assert events == [
            ("start", first),
            ("end", first),
            ("start", second),
            ("end", second),
        ]

    def test_with_the_cache_off_a_second_report_still_waits_for_the_slot(
        self, tmp_path, one_slot, child_builds
    ):
        """No cross-worker lock with the cache off, but still one child at a time."""
        events, release = child_builds
        directory = tmp_path / "cache"
        source = _source(tmp_path)

        first_thread, first = _request(source, directory, "first", max_bytes=0)
        time.sleep(SETTLE_SECONDS)
        second_thread, second = _request(source, directory, "second", max_bytes=0)
        time.sleep(SETTLE_SECONDS)

        assert events == [("start", "first")]
        release("first")
        release("second")
        first_thread.join(BACKGROUND_DEADLINE_SECONDS)
        second_thread.join(BACKGROUND_DEADLINE_SECONDS)
        assert events == [
            ("start", "first"),
            ("end", "first"),
            ("start", "second"),
            ("end", "second"),
        ]
        assert zstd.uncompress(first["report"].frame) == b"{}"
        assert zstd.uncompress(second["report"].frame) == b"{}"
        assert not list(directory.glob(f"*{perf_report_cache.ENTRY_SUFFIX}"))

    def test_the_inline_threshold_sends_large_csvs_to_a_child(
        self, tmp_path, monkeypatch
    ):
        built = []
        monkeypatch.setattr(
            perf_report_builder,
            "_build_in_child",
            lambda source, options, directory, key, max_bytes: built.append("child")
            or perf_report_cache.ReportFrame(b"", key),
        )
        source = _source(tmp_path)

        for size in (1 << 20, 4 << 20):
            perf_report_builder.report_frame(
                dataclasses.replace(source, size=size),
                LINKED_VIEW_OPTIONS,
                tmp_path / "cache",
                f"key-{size}",
                lambda: built.append("inline") or (b"{}", False),
                max_bytes=CACHE_BYTES,
            )

        # A 1 MiB CSV stalls the loop for a fraction of a second; 4 MiB, ~0.9 s.
        assert built == ["inline", "child"]


@pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
class TestSharedLockFile:
    def test_a_report_waiting_on_another_in_its_stripe_holds_no_slot(
        self, tmp_path, one_slot, child_builds
    ):
        events, release = child_builds
        directory = tmp_path / "cache"
        directory.mkdir()
        source = _source(tmp_path)
        (holder, waiting), elsewhere = _keys_by_stripe(directory, 2)
        descriptor = _hold_lock(directory, holder)
        try:
            waiter, _ = _request(source, directory, waiting)
            time.sleep(SETTLE_SECONDS)
            release(elsewhere)
            other, results = _request(source, directory, elsewhere)
            other.join(BACKGROUND_DEADLINE_SECONDS)

            assert zstd.uncompress(results["report"].frame) == b"{}"
        finally:
            release(waiting)
            os.close(descriptor)
            waiter.join(BACKGROUND_DEADLINE_SECONDS)
        assert ("end", waiting) in events

    def test_the_wait_restarts_when_another_build_takes_the_lock(
        self, tmp_path, monkeypatch, one_slot, child_builds
    ):
        monkeypatch.setattr(
            perf_report_builder, "MAX_LOCK_WAIT_SECONDS", 2 * SETTLE_SECONDS
        )
        _, release = child_builds
        directory = tmp_path / "cache"
        directory.mkdir()
        source = _source(tmp_path)
        (first, second, waiting), _ = _keys_by_stripe(directory, 3)
        release(waiting)
        descriptor = _hold_lock(directory, first)
        try:
            waiter, results = _request(source, directory, waiting)
            time.sleep(1.5 * SETTLE_SECONDS)
            _write_holder(descriptor, second)
            time.sleep(1.5 * SETTLE_SECONDS)
        finally:
            os.close(descriptor)
            waiter.join(BACKGROUND_DEADLINE_SECONDS)

        # Waited 3 settles in all, past the 2 a single build may hold it.
        assert "error" not in results
        assert zstd.uncompress(results["report"].frame) == b"{}"

    def test_the_wait_restarts_when_another_build_of_the_same_report_takes_it(
        self, tmp_path, monkeypatch, one_slot, child_builds
    ):
        """Another worker's retry after a failed build is a new holder, though its
        key is the one the waiter wants."""
        monkeypatch.setattr(
            perf_report_builder, "MAX_LOCK_WAIT_SECONDS", 2 * SETTLE_SECONDS
        )
        _, release = child_builds
        directory = tmp_path / "cache"
        directory.mkdir()
        source = _source(tmp_path)
        release("key")
        descriptor = _hold_lock(directory, "key")
        try:
            waiter, results = _request(source, directory, "key")
            time.sleep(1.5 * SETTLE_SECONDS)
            _write_holder(descriptor, "key")
            time.sleep(1.5 * SETTLE_SECONDS)
        finally:
            os.close(descriptor)
            waiter.join(BACKGROUND_DEADLINE_SECONDS)

        assert "error" not in results
        assert zstd.uncompress(results["report"].frame) == b"{}"

    def test_a_wait_on_another_report_says_so(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(
            perf_report_builder, "MAX_LOCK_WAIT_SECONDS", SETTLE_SECONDS
        )
        directory = tmp_path / "cache"
        directory.mkdir()
        (holder, waiting), _ = _keys_by_stripe(directory, 2)
        descriptor = _hold_lock(directory, holder)
        try:
            with pytest.raises(
                PerformanceReportBuildFailed, match="another report sharing its lock"
            ):
                perf_report_builder.report_frame(
                    _source(tmp_path),
                    LINKED_VIEW_OPTIONS,
                    directory,
                    waiting,
                    lambda: (b"{}", True),
                    max_bytes=CACHE_BYTES,
                )
        finally:
            os.close(descriptor)
        assert f"A build of {holder}" in caplog.text

    def test_a_wait_on_another_build_of_the_same_report_says_so(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setattr(
            perf_report_builder, "MAX_LOCK_WAIT_SECONDS", SETTLE_SECONDS
        )
        directory = tmp_path / "cache"
        directory.mkdir()
        descriptor = _hold_lock(directory, "key")
        try:
            with pytest.raises(
                PerformanceReportBuildFailed, match="another build of it"
            ):
                perf_report_builder.report_frame(
                    _source(tmp_path),
                    LINKED_VIEW_OPTIONS,
                    directory,
                    "key",
                    lambda: (b"{}", True),
                    max_bytes=CACHE_BYTES,
                )
        finally:
            os.close(descriptor)
        assert "Another build of key held its lock too long" in caplog.text

    def test_holders_one_after_another_restart_the_wait_by_their_own_tags(
        self, tmp_path, monkeypatch
    ):
        """Real holders, not a test's tag: each build writes its own."""
        monkeypatch.setattr(
            perf_report_builder, "MAX_LOCK_WAIT_SECONDS", 2 * SETTLE_SECONDS
        )
        # Often enough to see the second tag in time, seldom enough that the waiter
        # rarely lands in the moment between the two holders.
        monkeypatch.setattr(perf_report_builder, "CROSS_WORKER_POLL_SECONDS", 0.05)
        directory = tmp_path / "cache"
        directory.mkdir()
        (first, second, waiting), _ = _keys_by_stripe(directory, 3)
        held = threading.Event()

        def _one_build_after_another():
            with perf_report_builder._cross_worker_lock(directory, first):
                held.set()
                time.sleep(1.5 * SETTLE_SECONDS)
            with perf_report_builder._cross_worker_lock(directory, second):
                time.sleep(1.5 * SETTLE_SECONDS)

        holders = threading.Thread(target=_one_build_after_another)
        holders.start()
        held.wait(BACKGROUND_DEADLINE_SECONDS)

        def _wait():
            with perf_report_builder._cross_worker_lock(directory, waiting):
                return "held"

        waiter, results = _in_thread(_wait)
        holders.join(BACKGROUND_DEADLINE_SECONDS)
        waiter.join(BACKGROUND_DEADLINE_SECONDS)

        # 3 settles of builds in all, past the 2 one build may hold it.
        assert results == {"report": "held"}

    def test_a_lock_file_that_cannot_be_written_still_builds(
        self, tmp_path, monkeypatch
    ):
        """A full disk costs a waiter its holder's tag, never the build."""

        def _full(*args):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(perf_report_builder.os, "pwrite", _full)

        report = perf_report_builder.report_frame(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            tmp_path / "cache",
            "key",
            lambda: (b"{}", False),
            max_bytes=CACHE_BYTES,
        )

        assert zstd.uncompress(report.frame) == b"{}"


@pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
class TestSharedFailure:
    @pytest.fixture
    def failing_builds(self, monkeypatch, in_child):
        calls = []

        def _build_in_child(source, options, directory, key, max_bytes):
            calls.append(key)
            time.sleep(2 * SETTLE_SECONDS)
            raise PerformanceReportBuildFailed("exited with 1")

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)
        return calls

    @staticmethod
    def _worker(tmp_path, key="key"):
        """One worker's build of `key`: each its own, past this process's flight."""
        return lambda: perf_report_builder._build_once_across_workers(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            tmp_path / "cache",
            key,
            lambda: (b"", True),
            max_bytes=CACHE_BYTES,
        )

    @staticmethod
    def _builds_failing(monkeypatch, failing):
        """Builds by key: the `failing` key's fails after a while, others build."""
        calls = []

        def _build_in_child(source, options, directory, key, max_bytes):
            calls.append(key)
            if key != failing:
                return perf_report_cache.ReportFrame(zstd.compress(b"{}"), key)
            time.sleep(2 * SETTLE_SECONDS)
            raise PerformanceReportBuildFailed("exited with 1")

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)
        return calls

    def test_a_worker_waiting_on_another_report_s_failure_still_builds(
        self, tmp_path, monkeypatch, in_child
    ):
        """Only the failed report's waiters share its error, not its lock file's."""
        (failing, sharing), _ = _keys_by_stripe(tmp_path / "cache", 2)
        calls = self._builds_failing(monkeypatch, failing)

        first, first_results = _in_thread(self._worker(tmp_path, failing))
        time.sleep(SETTLE_SECONDS)
        second, second_results = _in_thread(self._worker(tmp_path, sharing))
        first.join(BACKGROUND_DEADLINE_SECONDS)
        second.join(BACKGROUND_DEADLINE_SECONDS)

        assert isinstance(first_results["error"], PerformanceReportBuildFailed)
        assert zstd.uncompress(second_results["report"].frame) == b"{}"
        assert calls == [failing, sharing]

    def test_a_failure_dated_in_the_future_is_not_shared(
        self, tmp_path, monkeypatch, in_child
    ):
        """One left before the wall clock stepped back would fail every request."""
        calls = self._builds_failing(monkeypatch, failing=None)
        directory = tmp_path / "cache"
        perf_report_cache.write_failure(directory, "key", "build_failed", "hung")
        future_ns = time.time_ns() + 120 * 1_000_000_000
        _date_failure(directory, "key", future_ns)

        report = self._worker(tmp_path)()

        assert zstd.uncompress(report.frame) == b"{}"
        assert calls == ["key"]

    def test_a_worker_waiting_on_a_failed_build_fails_with_it(
        self, tmp_path, failing_builds
    ):
        first, first_results = _in_thread(self._worker(tmp_path))
        time.sleep(SETTLE_SECONDS)
        second, second_results = _in_thread(self._worker(tmp_path))
        first.join(BACKGROUND_DEADLINE_SECONDS)
        second.join(BACKGROUND_DEADLINE_SECONDS)

        assert failing_builds == ["key"]
        assert isinstance(second_results["error"], PerformanceReportBuildFailed)
        assert str(second_results["error"]) == str(first_results["error"])

    def test_a_request_after_a_failure_builds_again(self, tmp_path, failing_builds):
        """A transient failure isn't repeated to someone who asks again."""
        for _ in range(2):
            with pytest.raises(PerformanceReportBuildFailed):
                self._worker(tmp_path)()

        assert failing_builds == ["key", "key"]

    @pytest.mark.parametrize(
        "error",
        [
            DataFormatError("The performance report could not be read"),
            InvalidSignpostRange("No signpost named 'end'"),
        ],
    )
    def test_workers_waiting_on_a_build_share_its_error_whatever_its_kind(
        self, tmp_path, monkeypatch, in_child, error
    ):
        """An unreadable CSV or a bad range is read once, not once per worker. #2651"""
        calls = []

        def _build_in_child(source, options, directory, key, max_bytes):
            calls.append(key)
            time.sleep(2 * SETTLE_SECONDS)
            raise error

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)

        first, first_results = _in_thread(self._worker(tmp_path))
        time.sleep(SETTLE_SECONDS)
        waiters = [_in_thread(self._worker(tmp_path)) for _ in range(2)]
        first.join(BACKGROUND_DEADLINE_SECONDS)
        for thread, _ in waiters:
            thread.join(BACKGROUND_DEADLINE_SECONDS)

        assert calls == ["key"]
        assert first_results["error"] is error
        for _, results in waiters:
            assert type(results["error"]) is type(error)
            assert str(results["error"]) == str(error)

    @pytest.mark.parametrize(
        "error",
        [
            DataFormatError("The performance report could not be read"),
            InvalidSignpostRange("No signpost named 'end'"),
        ],
    )
    def test_a_request_after_a_shared_error_builds_again(
        self, tmp_path, monkeypatch, in_child, error
    ):
        """A recorded error is never sticky: a CSV fixed in place, or a build that
        failed for a passing reason, is built again on the next request."""
        outcomes = [error, None]
        calls = []

        def _build_in_child(source, options, directory, key, max_bytes):
            calls.append(key)
            failure = outcomes.pop(0)
            if failure is not None:
                raise failure
            return perf_report_cache.ReportFrame(
                perf_report_cache.write_entry(
                    directory, key, b"{}", max_bytes=CACHE_BYTES
                ),
                key,
            )

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _build_in_child)

        with pytest.raises(type(error)):
            self._worker(tmp_path)()
        report = self._worker(tmp_path)()

        assert zstd.uncompress(report.frame) == b"{}"
        assert calls == ["key", "key"]
        assert perf_report_cache.read_failure(tmp_path / "cache", "key") is None

    def test_a_waiter_does_not_wait_through_another_report_after_a_failure(
        self, tmp_path, monkeypatch, in_child
    ):
        """Its build ended when the holder changed: it fails then, not after the
        next report's build, or with that build's lock timeout. #2651"""
        directory = tmp_path / "cache"
        (failing, sharing), _ = _keys_by_stripe(directory, 2)
        calls = self._builds_failing(monkeypatch, failing=None)
        directory.mkdir()
        # Another worker's build of `failing` holds the stripe.
        descriptor = _hold_lock(directory, failing)
        try:
            waiter, results = _in_thread(self._worker(tmp_path, failing))
            time.sleep(SETTLE_SECONDS)
            # It fails, and a build of `sharing` takes the stripe and keeps it.
            perf_report_cache.write_failure(
                directory, failing, "build_failed", "took longer than 300 s"
            )
            _write_holder(descriptor, sharing)
            waiter.join(BACKGROUND_DEADLINE_SECONDS)

            assert not waiter.is_alive()
        finally:
            os.close(descriptor)
        assert isinstance(results["error"], PerformanceReportBuildFailed)
        assert "took longer than 300 s" in str(results["error"])
        assert calls == []

    def test_a_failure_outlives_another_report_taking_the_lock(
        self, tmp_path, monkeypatch, in_child
    ):
        """The next holder of a lock file shared by another report doesn't erase the
        record a waiter for the failed one still needs. #2651"""
        directory = tmp_path / "cache"
        (failing, sharing), _ = _keys_by_stripe(directory, 2)
        self._builds_failing(monkeypatch, failing)
        waiting_since_ns = time.time_ns()
        with pytest.raises(PerformanceReportBuildFailed):
            self._worker(tmp_path, failing)()
        # Another worker's build of `sharing` takes the lock file next.
        with perf_report_builder._cross_worker_lock(directory, sharing):
            pass

        with pytest.raises(PerformanceReportBuildFailed) as error:
            perf_report_builder._raise_shared_failure(
                directory, failing, waiting_since_ns
            )
        assert str(error.value) == (
            "The performance report could not be built: it exited with 1"
        )

    def test_a_request_that_leaves_without_building_keeps_the_record(
        self, tmp_path, monkeypatch, in_child
    ):
        """One that takes the lock but not a build slot, busy in its worker, mustn't
        clear the failure that workers still waiting are owed."""
        directory = tmp_path / "cache"
        self._builds_failing(monkeypatch, "key")
        waiting_since_ns = time.time_ns()
        with pytest.raises(PerformanceReportBuildFailed):
            self._worker(tmp_path)()

        with perf_report_builder._cross_worker_lock(directory, "key"):
            pass

        with pytest.raises(PerformanceReportBuildFailed, match="exited with 1"):
            perf_report_builder._raise_shared_failure(
                directory, "key", waiting_since_ns
            )

    def test_an_inline_build_s_failure_is_not_recorded(self, tmp_path):
        """It fails in milliseconds, so a record would cost more than a repeat, and
        requests could write them as fast as they are refused."""

        def _unreadable():
            raise DataFormatError("The performance report could not be read")

        with pytest.raises(DataFormatError):
            perf_report_builder._build_once_across_workers(
                _source(tmp_path),
                LINKED_VIEW_OPTIONS,
                tmp_path / "cache",
                "key",
                _unreadable,
                max_bytes=CACHE_BYTES,
            )

        assert perf_report_cache.read_failure(tmp_path / "cache", "key") is None

    def test_a_successful_build_leaves_no_failure_record(
        self, tmp_path, monkeypatch, in_child
    ):
        directory = tmp_path / "cache"
        calls = self._builds_failing(monkeypatch, failing=None)
        perf_report_cache.write_failure(directory, "key", "build_failed", "hung")
        _date_failure(directory, "key", time.time_ns() - 1_000_000_000)

        self._worker(tmp_path)()

        assert calls == ["key"]
        assert perf_report_cache.read_failure(directory, "key") is None

    def test_a_prebuild_that_gives_way_records_no_failure(self, tmp_path, monkeypatch):
        def _yielded(source, options, directory, key, max_bytes):
            raise perf_report_builder._PrebuildYielded("a request needed it")

        monkeypatch.setattr(perf_report_builder, "_build_in_child", _yielded)
        directory = tmp_path / "cache"
        with pytest.raises(perf_report_builder._PrebuildYielded):
            perf_report_builder._build_sharing_failure(
                _source(tmp_path), LINKED_VIEW_OPTIONS, directory, "key", CACHE_BYTES
            )

        assert perf_report_cache.read_failure(directory, "key") is None

    def test_a_record_outlasts_any_build_s_hold_on_the_lock(self):
        """A waiter whose holder tag couldn't be written reads it only once it takes
        the lock itself, after up to one more build."""
        assert (
            perf_report_cache.FAILURE_RECORD_SECONDS
            > perf_report_builder.MAX_LOCK_WAIT_SECONDS
        )

    def test_an_unknown_kind_of_failure_is_not_shared(self, tmp_path):
        """A record from another version's vocabulary builds rather than fails."""
        directory = tmp_path / "cache"
        waiting_since_ns = time.time_ns()
        perf_report_cache.write_failure(directory, "key", "from_the_future", "?")

        perf_report_builder._raise_shared_failure(directory, "key", waiting_since_ns)


def _date_failure(directory, key, failed_ns):
    """Re-date `key`'s failure record, keeping its kind and message."""
    path = directory / f"{key}{perf_report_cache.FAILURE_SUFFIX}"
    record = orjson.loads(path.read_bytes())
    path.write_bytes(orjson.dumps({**record, "failed_ns": failed_ns}))


def _builds(*outcomes):
    """A build per call, each the next of `outcomes`: a report's JSON and whether it
    is healthy, or an error it raises. Returns the build and the outcomes it reached."""
    reached = []

    def _build():
        outcome = outcomes[len(reached)]
        reached.append(outcome)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return _build, reached


def _not_built():
    raise AssertionError("a request built a report it had no need to")


class _Clock:
    """The `time` module as `perf_report_builder` reads it, its monotonic clock still
    until a test moves it on. From zero, so whole seconds add up exactly: from a real
    reading such as 255.66, 59 s then 1 s can come to a hair under 60."""

    def __init__(self):
        self.now = 0.0

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


DEGRADED_BUILD = (b'{"report":[]}', False)
HEALTHY_BUILD = (b"{}", True)


def _failed_build():
    """A new one each time: an instance raised again gains a traceback each time."""
    return PerformanceReportBuildFailed("exited with 1")


def _degraded_build():
    return DEGRADED_BUILD


class TestKeptOutcomes:
    """A key whose request builds fail or degrade twice in a row is answered as the
    second did, without building, for `KEPT_OUTCOME_SECONDS`: a request repeated in a
    loop otherwise built the report again each time. #2524"""

    @staticmethod
    def _request(tmp_path, build, key="key", background=False):
        return perf_report_builder.report_frame(
            _source(tmp_path),
            LINKED_VIEW_OPTIONS,
            tmp_path / "cache",
            key,
            build,
            background=background,
            max_bytes=CACHE_BYTES,
        )

    @pytest.fixture(autouse=True)
    def clock(self, monkeypatch):
        """Outcomes age only as a test says, however long a runner takes between
        two lines."""
        clock = _Clock()
        monkeypatch.setattr(perf_report_builder, "time", clock)
        return clock

    def _requests(self, tmp_path, build, count, key="key"):
        """What `count` requests in turn got: each report, or each error."""
        answers = []
        for _ in range(count):
            try:
                answers.append(self._request(tmp_path, build, key=key))
            except Exception as error:
                answers.append(error)
        return answers

    @pytest.mark.parametrize(
        "first", [_failed_build, _degraded_build], ids=["failed", "degraded"]
    )
    def test_one_failure_of_the_moment_is_built_again_at_once(self, tmp_path, first):
        """As before: a full disk or a killed child, gone by the next build."""
        build, reached = _builds(first(), HEALTHY_BUILD)

        *_, report = self._requests(tmp_path, build, 2)

        assert report.key == "key"
        assert len(reached) == 2

    @pytest.mark.parametrize(
        "error, answered_as",
        [
            (_failed_build(), PerformanceReportBuildFailed),
            (DataFormatError("the performance CSV could not be read"), DataFormatError),
            (InvalidSignpostRange("no signpost named 'x'"), InvalidSignpostRange),
            # A subclass is answered as the route answers it: a 422 with its message.
            (PerfReportExit(1, "ops_perf_results.csv"), DataFormatError),
        ],
    )
    def test_a_second_failure_in_a_row_is_answered_without_building(
        self, tmp_path, error, answered_as
    ):
        build, reached = _builds(error, error)

        answers = self._requests(tmp_path, build, 4)

        assert answers[:2] == [error, error]
        for again in answers[2:]:
            assert type(again) is answered_as
            assert str(again) == str(error)
        # Made afresh: one instance raised again gains a traceback each time.
        assert len({id(answer) for answer in answers}) == 3
        assert len(reached) == 2

    def test_a_second_degraded_report_in_a_row_is_served_without_building(
        self, tmp_path
    ):
        build, reached = _builds(DEGRADED_BUILD, DEGRADED_BUILD)

        answers = self._requests(tmp_path, build, 4)

        assert {answer.key for answer in answers} == {None}
        assert {zstd.uncompress(answer.frame) for answer in answers} == {
            DEGRADED_BUILD[0]
        }
        assert answers[3] is answers[2] is answers[1]
        assert len(reached) == 2
        assert _entries(tmp_path / "cache") == []

    def test_a_failure_then_a_degraded_report_is_two_in_a_row(self, tmp_path):
        failed = _failed_build()
        build, reached = _builds(failed, DEGRADED_BUILD)

        answers = self._requests(tmp_path, build, 3)

        assert answers[0] is failed
        assert answers[2] is answers[1]
        assert len(reached) == 2

    @pytest.mark.parametrize(
        "second", [_failed_build, _degraded_build], ids=["failed", "degraded"]
    )
    def test_once_its_time_has_passed_the_report_is_built_again(
        self, tmp_path, clock, second
    ):
        build, reached = _builds(_failed_build(), second(), HEALTHY_BUILD)
        self._requests(tmp_path, build, 2)
        clock.advance(perf_report_builder.KEPT_OUTCOME_SECONDS - 1)
        self._requests(tmp_path, build, 1)
        assert len(reached) == 2

        clock.advance(1)
        (report,) = self._requests(tmp_path, build, 1)

        assert report.key == "key"
        assert len(reached) == 3

    def test_failures_further_apart_than_its_time_are_not_in_a_row(
        self, tmp_path, clock
    ):
        build, reached = _builds(_failed_build(), _failed_build(), HEALTHY_BUILD)
        self._requests(tmp_path, build, 1)
        clock.advance(perf_report_builder.KEPT_OUTCOME_SECONDS)

        *_, report = self._requests(tmp_path, build, 2)

        assert report.key == "key"
        assert len(reached) == 3

    def test_a_failure_in_a_build_started_in_time_is_in_a_row_however_long_it_ran(
        self, tmp_path, clock
    ):
        """A hung build fails minutes after it starts, and is the costliest to
        repeat."""
        calls = []

        def _hung():
            calls.append(len(calls))
            if len(calls) == 2:
                # It runs past the first failure's time, while another request drops
                # whatever is past its time, before failing too.
                clock.advance(perf_report_builder.KEPT_OUTCOME_SECONDS + 1)
                perf_report_builder._kept_outcome("another key")
            raise PerformanceReportBuildFailed("took longer than 300 s")

        answers = self._requests(tmp_path, _hung, 3)

        assert all(
            isinstance(answer, PerformanceReportBuildFailed) for answer in answers
        )
        assert len(calls) == 2

    def test_an_outcome_is_looked_up_only_within_its_time(self, clock):
        failure = perf_report_builder._failure_kind(_failed_build())
        perf_report_builder._keep_outcome("key", False, failure=failure)
        clock.advance(perf_report_builder.KEPT_OUTCOME_SECONDS - 1)
        assert perf_report_builder._kept_outcome("key") is not None

        clock.advance(1)

        assert perf_report_builder._kept_outcome("key") is None

    def test_a_healthy_build_between_two_failures_leaves_them_apart(self, tmp_path):
        """Each of them a failure of the moment, as far as the next build can tell."""
        directory = tmp_path / "cache"
        build, reached = _builds(
            _failed_build(), HEALTHY_BUILD, _failed_build(), HEALTHY_BUILD
        )
        self._requests(tmp_path, build, 2)
        perf_report_cache.discard_entry(directory, "key")

        *_, report = self._requests(tmp_path, build, 2)

        assert report.key == "key"
        assert len(reached) == 4

    def test_a_request_takes_what_a_build_ended_since_it_looked_kept(
        self, tmp_path, monkeypatch
    ):
        """One that found no entry while the second failure's build ran, and leads a
        build only after that one ended, answers with what it kept."""
        build, reached = _builds(_failed_build(), _failed_build())
        self._requests(tmp_path, build, 1)
        join_flight = perf_report_builder._join_flight

        def _join_once_the_second_failure_is_kept(key, background):
            monkeypatch.setattr(perf_report_builder, "_join_flight", join_flight)
            # The second failure's request: it builds, ends and keeps its outcome.
            self._requests(tmp_path, build, 1)
            return join_flight(key, background)

        monkeypatch.setattr(
            perf_report_builder, "_join_flight", _join_once_the_second_failure_is_kept
        )
        (answer,) = self._requests(tmp_path, build, 1)

        assert isinstance(answer, PerformanceReportBuildFailed)
        assert len(reached) == 2

    def test_an_outcome_past_its_time_when_looked_up_is_not_answered(
        self, tmp_path, clock, monkeypatch
    ):
        """However long the request took to look: following a prebuild that then gave
        way can take minutes."""
        build, reached = _builds(_failed_build(), _failed_build(), HEALTHY_BUILD)
        self._requests(tmp_path, build, 2)
        join_flight = perf_report_builder._join_flight

        def _join_a_minute_later(key, background):
            clock.advance(perf_report_builder.KEPT_OUTCOME_SECONDS)
            return join_flight(key, background)

        monkeypatch.setattr(perf_report_builder, "_join_flight", _join_a_minute_later)
        (report,) = self._requests(tmp_path, build, 1)

        assert report.key == "key"
        assert len(reached) == 3

    def test_a_report_stored_since_is_served_over_a_kept_failure(self, tmp_path):
        """Another worker may have built it once the failure passed."""
        build, reached = _builds(_failed_build(), _failed_build())
        self._requests(tmp_path, build, 2)
        perf_report_cache.write_entry(
            tmp_path / "cache", "key", b"{}", max_bytes=CACHE_BYTES
        )

        (report,) = self._requests(tmp_path, build, 1)

        assert report.key == "key"
        assert zstd.uncompress(report.frame) == b"{}"
        assert len(reached) == 2

    @pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
    def test_another_workers_failure_waited_on_counts_as_this_requests_build(
        self, tmp_path, monkeypatch
    ):
        """The record a failed child build leaves for the workers waiting on it is the
        key's build failing, whichever worker ran it: dated as this worker's own, so
        its next failure here is the second in a row."""
        directory = tmp_path / "cache"
        directory.mkdir()
        build, reached = _builds(_failed_build())
        waits = threading.Event()
        wait_for_lock = perf_report_builder._wait_for_lock

        def _waiting_for_lock(*args):
            waits.set()
            return wait_for_lock(*args)

        monkeypatch.setattr(perf_report_builder, "_wait_for_lock", _waiting_for_lock)
        # Another worker's build of the key holds its lock file.
        descriptor = _hold_lock(directory, "key")
        try:
            waiting, waiting_results = _in_thread(
                lambda: self._request(tmp_path, build)
            )
            # Dated after the wait begins, as only such a record is shared with it.
            assert waits.wait(BACKGROUND_DEADLINE_SECONDS)
            # Its child fails, recording why, and another build takes the lock file.
            perf_report_cache.write_failure(
                directory, "key", "build_failed", "exited with 1"
            )
            _write_holder(descriptor, "another key")
            waiting.join(BACKGROUND_DEADLINE_SECONDS)
        finally:
            os.close(descriptor)
        dated = perf_report_builder._kept_outcomes["key"]

        answers = self._requests(tmp_path, build, 2)

        assert isinstance(waiting_results["error"], PerformanceReportBuildFailed)
        assert dated.failure is None and dated.report is None
        assert all(
            isinstance(answer, PerformanceReportBuildFailed) for answer in answers
        )
        assert len(reached) == 1

    @pytest.mark.parametrize(
        "first", [_failed_build, _degraded_build], ids=["failed", "degraded"]
    )
    def test_a_prebuild_nobody_waited_on_is_none_of_a_row(self, tmp_path, first):
        """Its failure is only logged: the request that wants the report builds it and
        reports its own error."""
        build, reached = _builds(first(), _failed_build(), HEALTHY_BUILD)
        with contextlib.suppress(PerformanceReportBuildFailed):
            self._request(tmp_path, build, background=True)
        assert "key" not in perf_report_builder._kept_outcomes

        *_, report = self._requests(tmp_path, build, 2)

        assert report.key == "key"
        assert len(reached) == 3

    def test_a_failing_prebuild_between_two_request_failures_dates_nothing(
        self, tmp_path, clock
    ):
        """The requests' failures are still two in a row, dated from the first."""
        build, reached = _builds(_failed_build(), _failed_build(), _failed_build())
        self._requests(tmp_path, build, 1)
        dated = perf_report_builder._kept_outcomes["key"]
        clock.advance(1)
        with pytest.raises(PerformanceReportBuildFailed):
            self._request(tmp_path, build, background=True)
        assert perf_report_builder._kept_outcomes["key"] is dated

        answers = self._requests(tmp_path, build, 2)

        assert all(
            isinstance(answer, PerformanceReportBuildFailed) for answer in answers
        )
        assert perf_report_builder._kept_outcomes["key"].failure is not None
        assert len(reached) == 3

    def test_a_prebuild_after_two_failures_takes_the_kept_one_without_building(
        self, tmp_path
    ):
        """Nor does it date the failure again, so its time runs from the request's."""
        build, reached = _builds(_failed_build(), _failed_build())
        self._requests(tmp_path, build, 2)
        kept = perf_report_builder._kept_outcomes["key"]

        with pytest.raises(PerformanceReportBuildFailed):
            self._request(tmp_path, _not_built, background=True)

        assert perf_report_builder._kept_outcomes["key"] is kept
        assert len(reached) == 2

    def test_a_prebuild_a_request_waited_on_counts_as_its_build(self, tmp_path):
        release = threading.Event()
        calls = []

        def _fail():
            raise PerformanceReportBuildFailed("exited with 1")

        build = _blocking_build(release, calls, outcome=_fail)
        prebuild, _ = _in_thread(
            lambda: self._request(tmp_path, build, background=True)
        )
        _until(lambda: calls)
        waiting, waiting_results = _in_thread(lambda: self._request(tmp_path, build))
        flight = perf_report_builder._flights_by_key["key"]
        _until(lambda: not flight.background)
        release.set()
        prebuild.join(BACKGROUND_DEADLINE_SECONDS)
        waiting.join(BACKGROUND_DEADLINE_SECONDS)

        answers = self._requests(tmp_path, build, 2)

        assert isinstance(waiting_results["error"], PerformanceReportBuildFailed)
        assert all(
            isinstance(answer, PerformanceReportBuildFailed) for answer in answers
        )
        assert len(calls) == 2

    def test_an_error_of_no_shared_kind_is_never_kept(self, tmp_path):
        """One the route has no answer for, such as a file gone mid-build."""
        gone = FileNotFoundError("gone")
        build, reached = _builds(gone, gone, HEALTHY_BUILD)

        *_, report = self._requests(tmp_path, build, 3)

        assert report.key == "key"
        assert len(reached) == 3

    def test_the_oldest_outcome_goes_first_past_the_count_kept(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(perf_report_builder, "MAX_KEPT_OUTCOMES", 2)
        for key in ("a", "b", "c"):
            build, _ = _builds(_failed_build(), _failed_build())
            self._requests(tmp_path, build, 2, key=key)

        assert list(perf_report_builder._kept_outcomes) == ["b", "c"]

    def test_requests_cycling_through_more_keys_than_are_kept_each_build(
        self, tmp_path
    ):
        """The bound's limit, as its comment says: each key's first failure is pushed
        out before its second, so none is two in a row."""
        keys = [
            f"key-{index}" for index in range(perf_report_builder.MAX_KEPT_OUTCOMES + 1)
        ]
        builds = {key: _builds(_failed_build(), _failed_build()) for key in keys}

        for _ in range(2):
            for key in keys:
                self._requests(tmp_path, builds[key][0], 1, key=key)

        assert {len(reached) for _, reached in builds.values()} == {2}
        assert all(
            kept.failure is None for kept in perf_report_builder._kept_outcomes.values()
        )

    def test_degraded_reports_are_kept_up_to_their_bytes(self, tmp_path, monkeypatch):
        frame_bytes = len(perf_report_cache.compress_report(DEGRADED_BUILD[0]))
        monkeypatch.setattr(
            perf_report_builder, "MAX_KEPT_DEGRADED_BYTES", 2 * frame_bytes
        )
        for key in ("a", "b", "c"):
            build, _ = _builds(DEGRADED_BUILD, DEGRADED_BUILD)
            self._requests(tmp_path, build, 2, key=key)

        assert list(perf_report_builder._kept_outcomes) == ["b", "c"]

    def test_a_kept_failure_outlasts_degraded_reports_past_the_bytes(
        self, tmp_path, monkeypatch
    ):
        """It holds no bytes, so pushing it out would free none."""
        frame_bytes = len(perf_report_cache.compress_report(DEGRADED_BUILD[0]))
        monkeypatch.setattr(
            perf_report_builder, "MAX_KEPT_DEGRADED_BYTES", 2 * frame_bytes
        )
        build, _ = _builds(_failed_build(), _failed_build())
        self._requests(tmp_path, build, 2, key="failed")
        for key in ("a", "b", "c"):
            build, _ = _builds(DEGRADED_BUILD, DEGRADED_BUILD)
            self._requests(tmp_path, build, 2, key=key)

        assert list(perf_report_builder._kept_outcomes) == ["failed", "b", "c"]
        assert perf_report_builder._kept_outcomes["failed"].failure is not None

    def test_a_degraded_report_past_the_bytes_kept_is_served_but_not_kept(
        self, tmp_path, monkeypatch
    ):
        """Nor does it push out what is kept for other keys, degraded reports that fit
        included."""
        large = (orjson.dumps({"report": [str(index) for index in range(4000)]}), False)
        monkeypatch.setattr(
            perf_report_builder,
            "MAX_KEPT_DEGRADED_BYTES",
            len(perf_report_cache.compress_report(large[0])) - 1,
        )
        build, _ = _builds(_failed_build(), _failed_build())
        self._requests(tmp_path, build, 2, key="failed")
        build, _ = _builds(DEGRADED_BUILD, DEGRADED_BUILD)
        self._requests(tmp_path, build, 2, key="degraded")
        build, reached = _builds(large, large, large)

        answers = self._requests(tmp_path, build, 3)

        assert {zstd.uncompress(answer.frame) for answer in answers} == {large[0]}
        assert len(reached) == 3
        assert perf_report_builder._kept_outcomes["failed"].failure is not None
        assert perf_report_builder._kept_outcomes["degraded"].report is not None

    @pytest.mark.parametrize("stored", [False, True], ids=["built", "stored"])
    def test_outcomes_past_their_time_go_at_a_request_for_any_key(
        self, tmp_path, clock, stored
    ):
        """Not held until their own key is asked for again, which may be never, even
        by a worker serving only reports already stored."""
        build, _ = _builds(DEGRADED_BUILD, DEGRADED_BUILD)
        self._requests(tmp_path, build, 2, key="old")
        clock.advance(perf_report_builder.KEPT_OUTCOME_SECONDS)
        if stored:
            perf_report_cache.write_entry(
                tmp_path / "cache", "new", b"{}", max_bytes=CACHE_BYTES
            )

        self._requests(
            tmp_path, _not_built if stored else lambda: HEALTHY_BUILD, 1, "new"
        )

        assert "old" not in perf_report_builder._kept_outcomes

    def test_the_bounds_are_a_minute_and_64_outcomes_or_64_mib(self):
        """What a worker holds for reports it couldn't store, and how long a failure is
        answered for once it has come twice."""
        assert perf_report_builder.KEPT_OUTCOME_SECONDS == 60
        assert perf_report_builder.MAX_KEPT_OUTCOMES == 64
        assert perf_report_builder.MAX_KEPT_DEGRADED_BYTES == 64 * 1024 * 1024


def _write_ok_result(workspace, key):
    """A healthy child's result: its report stored under `key`."""
    result = {"outcome": "ok", "key": key}
    (workspace / "result.json").write_bytes(orjson.dumps(result))


def _fake_children(monkeypatch, behaviours):
    """Children faked by key: each behaviour gets the workspace and returns the exit
    code; a key with none, or 0, builds a healthy report."""
    runs = []

    def _run(command, **kwargs):
        key = command[command.index("--key") + 1]
        workspace = Path(command[command.index("--workspace") + 1])
        runs.append(key)
        code = behaviours.get(key, lambda workspace: 0)(workspace)
        if code == 0:
            (workspace / "report.json.zst").write_bytes(zstd.compress(b"{}"))
            _write_ok_result(workspace, key)
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(perf_report_builder.subprocess, "run", _run)
    return runs


def _until(condition):
    deadline = time.monotonic() + BACKGROUND_DEADLINE_SECONDS
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _until_cancelled(workspace):
    """A child that builds until its parent cancels it."""
    deadline = time.monotonic() + BACKGROUND_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        if (workspace / "cancel").exists():
            return 125
        time.sleep(0.01)
    return 0


class TestPrebuildsGiveWay:
    def _prebuild(self, source, directory, key):
        return perf_report_builder.start_prebuild(
            source,
            LINKED_VIEW_OPTIONS,
            directory,
            key,
            lambda: (b"", True),
            max_bytes=CACHE_BYTES,
        )

    def test_a_request_stops_a_prebuild_holding_the_slot(
        self, tmp_path, monkeypatch, one_slot, caplog
    ):
        directory = tmp_path / "cache"
        source = _source(tmp_path)
        (prebuilt, *_), requested = _keys_by_stripe(directory, 1)
        runs = _fake_children(monkeypatch, {prebuilt: _until_cancelled})

        with caplog.at_level(logging.INFO):
            assert self._prebuild(source, directory, prebuilt)
            _until(lambda: runs == [prebuilt])
            report = perf_report_builder.report_frame(
                source,
                LINKED_VIEW_OPTIONS,
                directory,
                requested,
                lambda: (b"", True),
                max_bytes=CACHE_BYTES,
            )
            _until(lambda: "Not prebuilding" in caplog.text)

        assert zstd.uncompress(report.frame) == b"{}"
        assert runs == [prebuilt, requested]
        assert "another build needed its build slot" in caplog.text

    def test_an_interrupted_prebuild_is_no_error(
        self, tmp_path, monkeypatch, one_slot, caplog
    ):
        """Ctrl+C reaches a launcher's prebuild child too (#2649): a shutdown, logged
        as one, with no failure record for another worker to share."""
        directory = tmp_path / "cache"
        _fake_children(monkeypatch, {"key": lambda workspace: -signal.SIGINT})

        with caplog.at_level(logging.INFO):
            assert self._prebuild(_source(tmp_path), directory, "key")
            _until(lambda: "Not prebuilding" in caplog.text)

        assert "interrupted" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not (directory / f"key{perf_report_cache.FAILURE_SUFFIX}").exists()

    def test_an_interrupted_request_build_is_still_an_error(
        self, tmp_path, monkeypatch, one_slot
    ):
        """Only a prebuild is quiet: a request's child stopped by a signal failed."""
        _fake_children(monkeypatch, {"key": lambda workspace: -signal.SIGINT})

        with pytest.raises(PerformanceReportBuildFailed):
            perf_report_builder.report_frame(
                _source(tmp_path),
                LINKED_VIEW_OPTIONS,
                tmp_path / "cache",
                "key",
                lambda: (b"", True),
                max_bytes=CACHE_BYTES,
            )

    def test_cancel_prebuilds_stops_a_running_prebuild(
        self, tmp_path, monkeypatch, one_slot, caplog
    ):
        """What a launcher does as it exits (#2649)."""
        runs = _fake_children(monkeypatch, {"key": _until_cancelled})

        with caplog.at_level(logging.INFO):
            assert self._prebuild(_source(tmp_path), tmp_path / "cache", "key")
            _until(lambda: runs == ["key"])
            perf_report_builder.cancel_prebuilds()
            _until(lambda: "Not prebuilding" in caplog.text)

        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_a_prebuild_does_not_queue_for_a_busy_slot(
        self, tmp_path, monkeypatch, one_slot, caplog
    ):
        runs = _fake_children(monkeypatch, {})
        slots = perf_report_builder._build_slots()
        slots.acquire()
        try:
            with caplog.at_level(logging.INFO):
                assert self._prebuild(_source(tmp_path), tmp_path / "cache", "key")
                _until(lambda: "slot is busy" in caplog.text)
        finally:
            slots.release()
        time.sleep(SETTLE_SECONDS)

        assert runs == []
        assert perf_report_builder._flights_by_key == {}

    def test_a_prebuild_someone_waits_on_is_not_stopped(
        self, tmp_path, monkeypatch, one_slot
    ):
        directory = tmp_path / "cache"
        source = _source(tmp_path)
        (opened, *_), other = _keys_by_stripe(directory, 1)
        release = threading.Event()

        def _until_released(workspace):
            release.wait(BACKGROUND_DEADLINE_SECONDS)
            return 125 if (workspace / "cancel").exists() else 0

        runs = _fake_children(monkeypatch, {opened: _until_released})
        assert self._prebuild(source, directory, opened)
        _until(lambda: runs == [opened])
        waiting, waiting_results = _request(source, directory, opened)
        time.sleep(SETTLE_SECONDS)
        queued, queued_results = _request(source, directory, other)
        time.sleep(SETTLE_SECONDS)

        assert runs == [opened]
        release.set()
        waiting.join(BACKGROUND_DEADLINE_SECONDS)
        queued.join(BACKGROUND_DEADLINE_SECONDS)
        assert zstd.uncompress(waiting_results["report"].frame) == b"{}"
        assert zstd.uncompress(queued_results["report"].frame) == b"{}"
        assert runs == [opened, other]

    def test_a_request_joining_a_stopped_prebuild_builds_it_itself(
        self, tmp_path, monkeypatch, one_slot
    ):
        """A prebuild another request stopped gives way; one that joined it while it
        was stopping builds the report rather than fail with that."""
        directory = tmp_path / "cache"
        source = _source(tmp_path)
        (opened, *_), other = _keys_by_stripe(directory, 1)
        joined = threading.Event()
        opened_runs = []

        def _stopped_once(workspace):
            opened_runs.append(workspace)
            if len(opened_runs) > 1:
                return 0
            _until_cancelled(workspace)
            joined.wait(BACKGROUND_DEADLINE_SECONDS)
            return 125

        runs = _fake_children(monkeypatch, {opened: _stopped_once})
        assert self._prebuild(source, directory, opened)
        _until(lambda: runs == [opened])
        stopping, stopping_results = _request(source, directory, other)
        flight = perf_report_builder._flights_by_key[opened]
        _until(lambda: flight.cancelled)
        joining, joining_results = _request(source, directory, opened)
        _until(lambda: not flight.background)
        joined.set()
        stopping.join(BACKGROUND_DEADLINE_SECONDS)
        joining.join(BACKGROUND_DEADLINE_SECONDS)

        assert zstd.uncompress(stopping_results["report"].frame) == b"{}"
        assert zstd.uncompress(joining_results["report"].frame) == b"{}"
        assert sorted(runs) == sorted([opened, opened, other])

    @pytest.mark.skipif(fcntl is None, reason="no cross-worker lock without fcntl")
    def test_a_request_stops_a_prebuild_holding_its_lock_file(
        self, tmp_path, monkeypatch, one_slot
    ):
        """An inline report in a running prebuild's lock file doesn't wait it out."""
        directory = tmp_path / "cache"
        (prebuilt, requested), _ = _keys_by_stripe(directory, 2)
        small = _source(tmp_path)
        large_csv = tmp_path / "large" / "ops_perf_results.csv"
        large_csv.parent.mkdir()
        large_csv.write_text("OP TYPE,OP CODE\n" + "tt_dnn_device,Matmul\n" * 20)
        large = FileSource.at(large_csv)
        monkeypatch.setattr(
            perf_report_builder, "MAX_INLINE_REPORT_CSV_BYTES", large.size
        )
        runs = _fake_children(monkeypatch, {prebuilt: _until_cancelled})

        assert self._prebuild(large, directory, prebuilt)
        _until(lambda: runs == [prebuilt])
        started = time.monotonic()
        report = perf_report_builder.report_frame(
            small,
            LINKED_VIEW_OPTIONS,
            directory,
            requested,
            lambda: (b"{}", True),
            max_bytes=CACHE_BYTES,
        )

        assert time.monotonic() - started < BACKGROUND_DEADLINE_SECONDS / 3
        assert zstd.uncompress(report.frame) == b"{}"
        assert runs == [prebuilt]

    def test_a_newer_prebuild_replaces_one_nobody_waits_on(
        self, tmp_path, monkeypatch, one_slot, caplog
    ):
        """A session that moves on wants the report it moved to prebuilt."""
        directory = tmp_path / "cache"
        source = _source(tmp_path)
        (left, *_), moved_to = _keys_by_stripe(directory, 1)
        runs = _fake_children(monkeypatch, {left: _until_cancelled})

        with caplog.at_level(logging.INFO):
            assert self._prebuild(source, directory, left)
            _until(lambda: runs == [left])
            assert self._prebuild(source, directory, moved_to)
            _until(lambda: perf_report_builder._flights_by_key == {})

        assert runs == [left, moved_to]
        assert "another build needed its build slot" in caplog.text


def test_a_child_exits_once_its_parent_cancels_it(tmp_path):
    source = _source(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "cancel").touch()

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            perf_report_builder.__name__,
            "--source",
            orjson.dumps(dataclasses.asdict(source)).decode(),
            "--options",
            orjson.dumps(dataclasses.asdict(LINKED_VIEW_OPTIONS)).decode(),
            "--cache-directory",
            str(tmp_path / "cache"),
            "--cache-max-bytes",
            str(CACHE_BYTES),
            "--key",
            perf_report_cache.entry_key(source, LINKED_VIEW_OPTIONS),
            "--workspace",
            str(workspace),
            "--deadline-seconds",
            "60",
        ],
        capture_output=True,
        timeout=BACKGROUND_DEADLINE_SECONDS,
        check=False,
    )

    assert completed.returncode == 125, completed.stderr.decode()[-4000:]
    assert not (workspace / "result.json").exists()


def test_the_linked_view_is_what_the_route_parses_from_the_spa(
    client, app, tmp_path, captured_report_kwargs
):
    """The query the SPA sends with no filter touched, as axios serialises it."""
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

    assert OpsPerformanceReportQueries._report_options(**captured_report_kwargs) == (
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
first = FileSource.at(write_ops_perf(root / "first", smoke_rows()))
second = FileSource.at(write_ops_perf(root / "second", smoke_rows()[:-1]))


def request(source):
    return perf_report_builder.report_frame(
        source,
        LINKED_VIEW_OPTIONS,
        root / "cache",
        entry_key(source, LINKED_VIEW_OPTIONS),
        lambda: build_report_json(source, LINKED_VIEW_OPTIONS),
        max_bytes=1 << 30,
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


def test_the_gevent_loop_keeps_running_while_children_build(
    tmp_path, needs_real_cache_room
):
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
