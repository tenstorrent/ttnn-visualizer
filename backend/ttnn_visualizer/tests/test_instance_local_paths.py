# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""`POST /api/instance/local-paths`: how a link from the agent tools opens its report (#2047)."""

import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from ttnn_visualizer import app as app_module
from ttnn_visualizer.app import (
    _create_preloaded_instance,
    _prebuild_preloaded_report,
    parse_args,
)
from ttnn_visualizer.csv_queries import OpsPerformanceReportQueries, linked_view_options
from ttnn_visualizer.exceptions import InvalidProfilerPath, InvalidReportPath
from ttnn_visualizer.instances import (
    KEY_MLIR_NAME,
    KEY_NPE_NAME,
    KEY_PERFORMANCE_NAME,
    KEY_PROFILER_NAME,
    create_instance_from_local_paths,
)
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.perf_report_cache import performance_report_cache_directory
from ttnn_visualizer.settings import Config
from ttnn_visualizer.tests.fixture_settings import CACHE_BYTES

ENDPOINT = "/api/instance/local-paths"
PERFORMANCE_CSV_NAME = "ops_perf_results_2026_08_19_16_47_08.csv"


@pytest.fixture
def local_mode(app):
    """The test settings run hosted, and this endpoint is local-only."""
    previous = app.config["SERVER_MODE"]
    app.config["SERVER_MODE"] = False
    yield
    app.config["SERVER_MODE"] = previous


@pytest.fixture
def report_dirs(tmp_path):
    profiler = tmp_path / "bge_m3"
    profiler.mkdir()
    (profiler / "db.sqlite").touch()
    performance = tmp_path / "2026_08_19_16_47_08"
    performance.mkdir()
    (performance / "profile_log_device.csv").touch()
    (performance / PERFORMANCE_CSV_NAME).touch()
    return profiler, performance


@pytest.fixture
def prebuilds(monkeypatch):
    """The performance reports opening an instance started prebuilding (#2649).

    Recorded at `start_prebuild`, which holds the size check `report_dirs`'s empty
    CSVs would fail, so the CSV picked and the view's options are checked too.
    """
    calls = []

    def _record(source, options, directory, key, build_inline, max_bytes):
        calls.append((source.path, options, directory, max_bytes))
        return False

    monkeypatch.setattr("ttnn_visualizer.csv_queries.start_prebuild", _record)
    return calls


def _prebuilt(performance, cache_directory, max_bytes=CACHE_BYTES):
    """What `prebuilds` records for the linked view of the report in `performance`."""
    csv_path = str((performance / PERFORMANCE_CSV_NAME).resolve())
    return [
        (csv_path, linked_view_options(str(performance)), cache_directory, max_bytes)
    ]


def _a_file(tmp_path):
    path = tmp_path / "not_a_directory"
    path.touch()
    return path


def _instance_count(app):
    with app.app_context():
        return InstanceTable.query.count()


def _instance(client, instance_id):
    return client.get(
        "/api/instance", query_string={"instanceId": instance_id}
    ).get_json()


@pytest.mark.usefixtures("local_mode")
class TestLocalPaths:
    def test_it_makes_an_instance_on_the_directories(self, client, report_dirs):
        """As `ttnn-visualizer --memory-report-path` does, so the app reads them in place."""
        profiler, performance = report_dirs

        response = client.post(
            ENDPOINT,
            json={"profiler_path": str(profiler), "performance_path": str(performance)},
        )

        assert response.status_code == 200
        instance = _instance(client, response.get_json()["instance_id"])
        assert instance["profiler_path"] == f"{profiler}/db.sqlite"
        assert instance["performance_path"] == str(performance)
        assert instance["active_report"]["profiler_name"] == "bge_m3"
        assert instance["active_report"]["performance_name"] == "2026_08_19_16_47_08"

    def test_each_link_gets_its_own_instance(self, client, report_dirs):
        profiler, _ = report_dirs

        first = client.post(ENDPOINT, json={"profiler_path": str(profiler)})
        second = client.post(ENDPOINT, json={"profiler_path": str(profiler)})

        assert first.get_json()["instance_id"] != second.get_json()["instance_id"]

    def test_a_performance_report_opens_alone(self, client, report_dirs):
        _, performance = report_dirs

        response = client.post(ENDPOINT, json={"performance_path": str(performance)})

        assert response.status_code == 200
        instance = _instance(client, response.get_json()["instance_id"])
        assert instance["profiler_path"] is None
        assert instance["performance_path"] == str(performance)

    @pytest.mark.parametrize(
        ("payload", "reason"),
        [
            ({}, "One of profiler_path or performance_path is required."),
            (["/reports/bge_m3"], "Expected a JSON object."),
            ("/reports/bge_m3", "Expected a JSON object."),
            ({"profiler_path": "relative/report"}, "must be an absolute path"),
            ({"profiler_path": 7}, "must be an absolute path"),
            # Refused on its text, on every platform: only Windows would look the host
            # up, and by then it has offered that host the reader's credentials.
            ({"profiler_path": "//files.example.com/share/report"}, "network share"),
            ({"performance_path": "//files.example.com/share"}, "network share"),
            ({"performance_path": "/no/such/report"}, "No performance report"),
            ({"profiler_path": "", "performance_path": ""}, "One of profiler_path"),
        ],
    )
    def test_it_refuses_a_payload_it_cannot_open(self, client, payload, reason):
        response = client.post(ENDPOINT, json=payload)

        assert response.status_code == 400
        assert reason in response.get_json()["error"]

    def test_a_cross_site_text_plain_post_is_not_read(self, app, client, report_dirs):
        """Such a POST skips the CORS preflight; only the JSON content type keeps it out."""
        profiler, _ = report_dirs
        before = _instance_count(app)

        response = client.post(
            ENDPOINT,
            data=json.dumps({"profiler_path": str(profiler)}),
            content_type="text/plain",
        )

        assert response.status_code == 400
        assert _instance_count(app) == before

    @pytest.mark.parametrize("bad", ["profiler_path", "performance_path"])
    def test_one_bad_half_refuses_the_whole_link(
        self, app, client, report_dirs, tmp_path, bad
    ):
        profiler, performance = report_dirs
        payload = {"profiler_path": str(profiler), "performance_path": str(performance)}
        payload[bad] = str(tmp_path / "missing")
        before = _instance_count(app)

        response = client.post(ENDPOINT, json=payload)

        assert response.status_code == 400
        assert _instance_count(app) == before

    @pytest.mark.parametrize("key", ["profiler_path", "performance_path"])
    def test_it_opens_only_a_directory_holding_a_report(self, client, tmp_path, key):
        """Any page can send the reader here with a path of its choosing."""
        response = client.post(ENDPOINT, json={key: str(tmp_path)})

        assert response.status_code == 400
        assert response.get_json()["error"].endswith(f"at {tmp_path}.")

    def test_it_opens_the_resolved_directory(self, client, report_dirs):
        profiler, _ = report_dirs
        roundabout = profiler / ".." / profiler.name

        response = client.post(ENDPOINT, json={"profiler_path": str(roundabout)})

        instance = _instance(client, response.get_json()["instance_id"])
        assert instance["profiler_path"] == f"{profiler.resolve()}/db.sqlite"

    def test_it_prebuilds_the_resolved_performance_report(
        self, app, client, report_dirs, prebuilds
    ):
        _, performance = report_dirs
        roundabout = performance / ".." / performance.name

        response = client.post(ENDPOINT, json={"performance_path": str(roundabout)})

        assert response.status_code == 200
        assert prebuilds == _prebuilt(
            performance.resolve(), performance_report_cache_directory(app.config)
        )

    def test_a_failed_prebuild_still_opens_the_report(
        self, client, report_dirs, monkeypatch, caplog
    ):
        def _fail(*args):
            raise OSError("disk gone")

        monkeypatch.setattr(OpsPerformanceReportQueries, "prebuild_linked_view", _fail)
        _, performance = report_dirs

        response = client.post(ENDPOINT, json={"performance_path": str(performance)})

        assert response.status_code == 200
        assert response.get_json()["instance_id"]
        assert "Could not start prebuilding" in caplog.text

    @pytest.mark.skipif(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        reason="root reads a directory whatever its mode",
    )
    def test_an_unreadable_path_is_refused_rather_than_raised(self, client, tmp_path):
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0)
        try:
            response = client.post(
                ENDPOINT, json={"profiler_path": str(locked / "report")}
            )
        finally:
            locked.chmod(0o755)

        assert response.status_code == 400
        assert response.get_json()["error"].startswith("Cannot read")


def test_a_hosted_app_opens_no_report_by_path(client, report_dirs):
    """Any path on the server would otherwise be one request away."""
    profiler, _ = report_dirs

    response = client.post(ENDPOINT, json={"profiler_path": str(profiler)})

    assert response.status_code == 403


class TestCreateInstanceFromLocalPaths:
    """The instance `ttnn-visualizer --memory-report-path` and this endpoint both store.

    `tests/bootRestoredReportLoad.spec.tsx` restores the served form of this shape
    (`TestCliPreload.test_it_returns_the_instance_the_browser_opens_on`) to pin that a
    preloaded report records no load event. Its report selectors branch on the location
    keys, so a location added here would leave that case testing a shape the app no
    longer stores.

    The missing locations are also what keeps these paths when the reader picks or
    uploads another report (`test_reports_opened_by_path.py`, #2119), so the shape is a
    contract: a location added here would have to pin the paths some other way.
    """

    def test_it_names_the_folders_and_stores_no_location(self, app, report_dirs):
        profiler, performance = report_dirs

        with app.app_context():
            instance = create_instance_from_local_paths(
                profiler_path=str(profiler), performance_path=str(performance)
            )

            assert instance.active_report == {
                KEY_PROFILER_NAME: "bge_m3",
                KEY_PERFORMANCE_NAME: "2026_08_19_16_47_08",
                KEY_NPE_NAME: None,
                KEY_MLIR_NAME: None,
            }
            assert instance.profiler_path == f"{profiler}/db.sqlite"
            assert instance.performance_path == str(performance)
            assert instance.remote_connection is None
            assert instance.remote_profiler_folder is None
            assert instance.remote_performance_folder is None

    def test_a_missing_half_is_named_empty(self, app, report_dirs):
        _, performance = report_dirs

        with app.app_context():
            instance = create_instance_from_local_paths(
                profiler_path=None, performance_path=str(performance)
            )

            assert instance.active_report[KEY_PROFILER_NAME] == ""
            assert instance.profiler_path is None

    def test_it_prebuilds_the_performance_report(self, app, report_dirs, prebuilds):
        _, performance = report_dirs

        with app.app_context():
            create_instance_from_local_paths(
                profiler_path=None, performance_path=str(performance)
            )

        assert prebuilds == _prebuilt(
            performance, performance_report_cache_directory(app.config)
        )

    def test_without_prebuild_it_starts_none(self, app, report_dirs, prebuilds):
        _, performance = report_dirs

        with app.app_context():
            create_instance_from_local_paths(
                profiler_path=None, performance_path=str(performance), prebuild=False
            )

        assert prebuilds == []

    def test_without_a_performance_path_it_prebuilds_nothing(
        self, app, report_dirs, prebuilds
    ):
        profiler, _ = report_dirs

        with app.app_context():
            create_instance_from_local_paths(
                profiler_path=str(profiler), performance_path=None
            )

        assert prebuilds == []

    def test_a_failed_prebuild_still_creates_the_instance(
        self, app, report_dirs, monkeypatch, caplog
    ):
        def _fail(*args):
            raise OSError("disk gone")

        monkeypatch.setattr(OpsPerformanceReportQueries, "prebuild_linked_view", _fail)
        _, performance = report_dirs
        before = _instance_count(app)

        with app.app_context():
            instance = create_instance_from_local_paths(
                profiler_path=None, performance_path=str(performance)
            )

        assert instance is not None
        assert _instance_count(app) == before + 1
        assert "Could not start prebuilding" in caplog.text

    @pytest.mark.parametrize(
        "make_bad", [lambda tmp: tmp / "missing", _a_file], ids=["missing", "a_file"]
    )
    @pytest.mark.parametrize(
        ("key", "error"),
        [
            ("profiler_path", InvalidReportPath),
            ("performance_path", InvalidProfilerPath),
        ],
    )
    def test_it_refuses_a_path_that_is_not_a_directory(
        self, app, tmp_path, prebuilds, make_bad, key, error
    ):
        """`TestCliPreload` pins the exit message the CLI turns each of these into."""
        paths = {"profiler_path": None, "performance_path": None}
        paths[key] = str(make_bad(tmp_path))
        before = _instance_count(app)

        with app.app_context(), pytest.raises(error):
            create_instance_from_local_paths(**paths)

        assert _instance_count(app) == before
        assert prebuilds == []


class TestCliPreload:
    """`ttnn-visualizer --memory-report-path` / `--performance-path` before serving."""

    @pytest.fixture(autouse=True)
    def create_app(self, app):
        with patch("ttnn_visualizer.app.create_app", return_value=app) as create_app:
            yield create_app

    def test_without_either_flag_it_makes_no_instance(self, app, create_app):
        """Nor builds an app: that runs migrations, delaying every plain launch."""
        before = _instance_count(app)

        assert _create_preloaded_instance(parse_args([])) is None
        assert _instance_count(app) == before
        create_app.assert_not_called()

    def test_it_returns_the_instance_the_browser_opens_on(self, client, report_dirs):
        profiler, performance = report_dirs
        args = parse_args(
            [
                "--memory-report-path",
                str(profiler),
                "--performance-path",
                str(performance),
            ]
        )

        instance_id = _create_preloaded_instance(args)

        # The whole served shape, as `makeOpenedByPathInstance` in
        # tests/bootRestoredReportLoad.spec.tsx restores it: every location is null.
        assert _instance(client, instance_id)["active_report"] == {
            "profiler_name": "bge_m3",
            "profiler_location": None,
            "performance_name": "2026_08_19_16_47_08",
            "performance_location": None,
            "npe_name": None,
            "npe_location": None,
            "mlir_name": None,
            "mlir_location": None,
        }

    @pytest.mark.parametrize(
        ("flag", "message"),
        [
            ("--memory-report-path", "Invalid memory report path"),
            ("--performance-path", "Invalid performance path"),
        ],
    )
    def test_a_bad_path_exits_naming_its_own_flag(self, app, tmp_path, flag, message):
        """The two exception names read swapped, so swapping the handlers is easy."""
        missing = tmp_path / "missing"
        before = _instance_count(app)

        with pytest.raises(SystemExit) as exit_info:
            _create_preloaded_instance(parse_args([flag, str(missing)]))

        assert str(exit_info.value.code) == f"❌ {message}: {missing}"
        assert _instance_count(app) == before

    def test_it_leaves_the_prebuild_to_main(self, report_dirs, prebuilds):
        """A launch can still exit after this, at the port check (#2649)."""
        _, performance = report_dirs

        _create_preloaded_instance(parse_args(["--performance-path", str(performance)]))

        assert prebuilds == []


_LAUNCHER_CACHE_BYTES = 12345


class TestPrebuildPreloadedReport:
    """`main()` prebuilds the `--performance-path` report once past its early exits,
    or the first Performance page waits on a cold build (#2649)."""

    @pytest.fixture
    def config(self, tmp_path):
        return SimpleNamespace(
            to_dict=lambda: {
                "APP_DATA_DIRECTORY": str(tmp_path),
                "PERFORMANCE_REPORT_CACHE_MAX_BYTES": _LAUNCHER_CACHE_BYTES,
            }
        )

    def test_a_performance_path_is_prebuilt(self, report_dirs, prebuilds, config):
        _, performance = report_dirs

        _prebuild_preloaded_report(
            parse_args(["--performance-path", str(performance)]), config
        )

        # The launcher's own cap, not the default: it builds outside any app.
        assert prebuilds == _prebuilt(
            performance,
            performance_report_cache_directory(config.to_dict()),
            _LAUNCHER_CACHE_BYTES,
        )

    def test_a_daemon_launch_prebuilds_nothing(self, report_dirs, prebuilds, config):
        """The launcher exits at once, dropping the lock its build's child runs on."""
        _, performance = report_dirs

        _prebuild_preloaded_report(
            parse_args(["--performance-path", str(performance), "--daemon"]), config
        )

        assert prebuilds == []

    def test_a_memory_report_alone_prebuilds_nothing(
        self, report_dirs, prebuilds, config
    ):
        profiler, _ = report_dirs

        _prebuild_preloaded_report(
            parse_args(["--memory-report-path", str(profiler)]), config
        )

        assert prebuilds == []


class TestMainStartsThePrebuild:
    """Where `main()` starts the CLI prebuild: past the port check and migrations,
    just before serving, so a launch refused at the port check builds nothing (#2649).

    Every collaborator that binds, migrates, records or serves is stubbed, so only
    `main()`'s own order runs.
    """

    @pytest.fixture
    def steps(self, monkeypatch, tmp_path, report_dirs):
        steps = []
        _, performance = report_dirs
        # A fresh `Config`, built from this environment; the variables `main()` and
        # its CLI overrides write are set here so monkeypatch restores them.
        monkeypatch.setattr(Config, "_instance", None)
        for name, value in {
            "FLASK_ENV": "production",
            "SERVER_MODE": "false",
            "HOST": "localhost",
            "PORT": "8000",
            "APP_DATA_DIRECTORY": str(tmp_path / "app"),
            "REPORT_DATA_DIRECTORY": str(tmp_path / "reports"),
            "LAUNCH_BROWSER_ON_START": "false",
        }.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(
            sys, "argv", ["ttnn-visualizer", "--performance-path", str(performance)]
        )

        def _step(name):
            return lambda *args, **kwargs: steps.append(name)

        monkeypatch.setattr(
            app_module, "_create_preloaded_instance", lambda args: "instance"
        )
        monkeypatch.setattr(app_module, "check_socket_bind", lambda *a: (True, None))
        monkeypatch.setattr(app_module, "run_alembic_migrations", _step("migrate"))
        monkeypatch.setattr(app_module, "_prebuild_preloaded_report", _step("prebuild"))
        monkeypatch.setattr(app_module, "_record_launch", lambda config: None)
        monkeypatch.setattr(app_module, "_serve", _step("serve"))
        return steps

    def test_a_serving_launch_prebuilds_after_migrating(self, steps):
        app_module.main()

        assert steps == ["migrate", "prebuild", "serve"]

    def test_a_launch_refused_at_the_port_check_prebuilds_nothing(
        self, steps, monkeypatch
    ):
        monkeypatch.setattr(
            app_module, "check_socket_bind", lambda *a: (False, "in use")
        )

        with pytest.raises(SystemExit) as exit_info:
            app_module.main()

        assert exit_info.value.code == 1
        assert steps == []


class TestServeStopsPrebuilds:
    """A build the launcher started would outlive it: its child stops itself only at
    its deadline (#2649)."""

    @pytest.fixture
    def cancelled(self, monkeypatch):
        calls = []
        monkeypatch.setattr(app_module, "cancel_prebuilds", lambda: calls.append(1))
        return calls

    def test_when_gunicorn_ends(self, cancelled):
        app_module._serve([sys.executable, "-c", "pass"], None)

        assert cancelled == [1]

    def test_when_gunicorn_fails_to_boot(self, cancelled):
        with pytest.raises(SystemExit):
            app_module._serve([sys.executable, "-c", "raise SystemExit(3)"], None)

        assert cancelled == [1]


@pytest.mark.parametrize(
    "path, is_share",
    [
        ("//host/share/report", True),
        ("\\\\host\\share\\report", True),
        ("\\/host/share", True),
        ("/home/user/report", False),
        ("C:\\reports\\run", False),
        ("/", False),
        ("", False),
    ],
)
def test_a_share_named_by_host_is_told_apart_from_a_local_path(path, is_share):
    from ttnn_visualizer.views import _is_network_share_path

    assert _is_network_share_path(path) is is_share


@pytest.mark.usefixtures("local_mode")
def test_a_network_share_is_refused_before_it_is_looked_at(client, monkeypatch):
    def fail(self, *args, **kwargs):
        raise AssertionError(f"{self} must not be resolved")

    monkeypatch.setattr("pathlib.Path.resolve", fail)

    response = client.post(
        ENDPOINT, json={"profiler_path": "//files.example.com/share/report"}
    )

    assert response.status_code == 400
    assert "network share" in response.get_json()["error"]
