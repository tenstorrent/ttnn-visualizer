# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""
Pytest fixtures for API tests.
"""

import os
import shutil
import sqlite3
import tempfile
from collections import OrderedDict
from pathlib import Path

import pytest
from ttnn_visualizer import (
    event_logging,
    hosted_uploads,
    perf_report_cache,
    usage_collection,
)
from ttnn_visualizer.app import create_app
from ttnn_visualizer.csv_queries import (
    OpsPerformanceReportQueries,
    clear_csv_read_caches,
)
from ttnn_visualizer.event_logging import (
    RECORDING_DISABLED_ENV_VAR,
    RUN_ID_ENV_VAR,
)
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.perf_report_builder import clear_kept_outcomes
from ttnn_visualizer.perf_report_cache import ReportFrame, compress_report
from ttnn_visualizer.tests.fixture_settings import (
    ROOMY_UPLOAD_VOLUME,
    base_test_settings,
)
from ttnn_visualizer.tests.report_schemas import SCHEMA_V2
from ttnn_visualizer.utils import PERFORMANCE_OPS_PERF_PREFIX


@pytest.fixture
def app():
    """Create a Flask app with test config and an isolated app SQLite file.

    Uses a file-backed database (not ``:memory:``) so Alembic's migration
    connection and the app's pool see the same on-disk database. The settings, and why
    several are pinned rather than inherited from the environment, live in
    :func:`ttnn_visualizer.tests.fixture_settings.base_test_settings`.
    """
    tmpdir = tempfile.mkdtemp()
    try:
        app = create_app(settings_override=base_test_settings(tmpdir))
        yield app
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture
def client(app):
    """Flask test client for API requests (GET, POST, etc.)."""
    return app.test_client()


@pytest.fixture
def make_page_shell_app(monkeypatch, tmp_path):
    """Builds a production app, the only kind ``catch_all`` serves the shell from.

    Takes ``base_test_settings`` overrides. The stand-in ``index.html`` holds only the
    placeholder ``catch_all`` replaces, so anything else in a page came from the config.
    """

    def _make(**overrides):
        monkeypatch.setenv("FLASK_ENV", "production")
        page_app = create_app(
            settings_override=base_test_settings(str(tmp_path), **overrides)
        )
        (tmp_path / "index.html").write_text("<script>/* SERVER_CONFIG */</script>")
        page_app.static_folder = str(tmp_path)
        return page_app

    return _make


# Matches HASHED_ASSET_PATTERN, so _cache_hashed_assets marks it immutable.
HASHED_ASSET = "assets/index-Da3np4qB.js"


@pytest.fixture
def write_hashed_asset():
    """Writes a hashed script into a static folder and returns its path under it."""

    def _write(folder):
        (folder / "assets").mkdir(exist_ok=True)
        (folder / HASHED_ASSET).write_text("export {};\n")
        return HASHED_ASSET

    return _write


@pytest.fixture
def captured_report_kwargs(monkeypatch):
    """What the report route passes on, captured rather than built from fixtures.

    The route's parsing is the contract under test; whether tt-perf-report then
    produces the right rows is ``test_perf_report.py``'s job.
    """
    captured = {}

    def _report_entry_key(instance, **kwargs):
        return "captured"

    def _generate_report_frame(instance, cache_directory, *, max_bytes, **kwargs):
        captured.update(kwargs)
        return ReportFrame(compress_report(b'{"report":[]}'), None)

    monkeypatch.setattr(
        OpsPerformanceReportQueries,
        "report_entry_key",
        staticmethod(_report_entry_key),
    )
    monkeypatch.setattr(
        OpsPerformanceReportQueries,
        "generate_report_frame",
        staticmethod(_generate_report_frame),
    )
    return captured


@pytest.fixture(autouse=True)
def csv_read_caches_cleared():
    """What a CSV holds is cached per process, so it would outlive its test: whether
    it ran with sum profiling, the signposts a report range is checked against, and
    what report builds that failed or degraded came to, by keys tests reuse."""
    clear_csv_read_caches()
    clear_kept_outcomes()
    yield
    clear_csv_read_caches()
    clear_kept_outcomes()


@pytest.fixture
def cp1252_locale(monkeypatch):
    """Every text open of a performance CSV that names no encoding decodes it as cp1252,
    as on a Windows host. Other files keep the host's: tt-perf-report's output, written
    and read back in the locale, cannot hold its `μs` headers under cp1252. #2473"""
    builtin_open = open
    path_open = Path.open

    def encoding_on_cp1252(file, mode, encoding):
        if (
            "b" not in mode
            and encoding in (None, "locale")
            and isinstance(file, (str, os.PathLike))
            and Path(file).name.startswith(PERFORMANCE_OPS_PERF_PREFIX)
        ):
            return "cp1252"
        return encoding

    def open_on_cp1252(file, mode="r", buffering=-1, encoding=None, *args, **kwargs):
        encoding = encoding_on_cp1252(file, mode, encoding)
        return builtin_open(file, mode, buffering, encoding, *args, **kwargs)

    def path_open_on_cp1252(
        path, mode="r", buffering=-1, encoding=None, *args, **kwargs
    ):
        encoding = encoding_on_cp1252(path, mode, encoding)
        return path_open(path, mode, buffering, encoding, *args, **kwargs)

    # `open` reads the C locale itself, not `locale.getpreferredencoding`, so a patch of
    # that would not reach it.
    monkeypatch.setattr("builtins.open", open_on_cp1252)
    monkeypatch.setattr("io.open", open_on_cp1252)
    # 3.10's `Path.open` calls the `io.open` its accessor bound at import.
    monkeypatch.setattr(Path, "open", path_open_on_cp1252)


_measure_upload_volume = hosted_uploads.measure_volume


@pytest.fixture(autouse=True)
def roomy_upload_volume(monkeypatch):
    """Hosted uploads measure a volume with room to spare, not the runner's disk, so a
    machine short of blocks or inodes can't turn a suite's uploads into 507s."""
    monkeypatch.setattr(
        hosted_uploads, "measure_volume", lambda path: ROOMY_UPLOAD_VOLUME
    )


@pytest.fixture
def real_upload_volume(roomy_upload_volume, monkeypatch):
    """`hosted_uploads.measure_volume` as shipped, for the tests of measuring itself."""
    monkeypatch.setattr(hosted_uploads, "measure_volume", _measure_upload_volume)


_measure_cache_volume = perf_report_cache._free_bytes

# Far past the free-space floor and anything a test stores.
ROOMY_CACHE_VOLUME_FREE_BYTES = 1 << 40


@pytest.fixture(autouse=True)
def roomy_cache_volume(monkeypatch):
    """Performance report cache writes in this process see a volume with room to
    spare, not the runner's disk, so a machine short of space still stores entries.

    A patch can't reach a real builder child, which stores against the runner's own
    free space: tests that run one take `needs_real_cache_room`.
    """
    monkeypatch.setattr(
        perf_report_cache,
        "_free_bytes",
        lambda directory: ROOMY_CACHE_VOLUME_FREE_BYTES,
    )


# Room past the floor for what a test's child or subprocess stores.
_REAL_CACHE_TEST_BYTES = 256 * 1024 * 1024


@pytest.fixture
def needs_real_cache_room(tmp_path):
    """Skip a test whose child or subprocess stores entries against the runner's own
    disk, which `roomy_cache_volume` can't reach, when that disk is too full for it
    to store any: a nearly full disk is no failure of the code under test."""
    free = shutil.disk_usage(tmp_path).free
    needed = perf_report_cache.MIN_FREE_BYTES_AFTER_WRITE + _REAL_CACHE_TEST_BYTES
    if free < needed:
        pytest.skip(
            f"{free} bytes free where the cache is; a real child stores nothing "
            f"under {needed}"
        )


@pytest.fixture
def real_cache_volume(roomy_cache_volume, monkeypatch):
    """`perf_report_cache._free_bytes` as shipped, for the tests of measuring itself."""
    monkeypatch.setattr(perf_report_cache, "_free_bytes", _measure_cache_volume)


@pytest.fixture(autouse=True)
def usage_collection_config_path(tmp_path, monkeypatch):
    """Keep every config reader away from the developer's real opt-in file."""
    path = tmp_path / "app" / usage_collection.COLLECTION_CONFIG_FILENAME
    monkeypatch.setattr(usage_collection, "COLLECTION_CONFIG_PATH", path)
    return path


@pytest.fixture(autouse=True)
def isolated_event_log_directory(tmp_path, monkeypatch):
    """Keep every test's event log inside ``tmp_path`` and reset per-process state.

    Autouse because a test that forgot to opt in did not fail: it appended to the
    developer's real ``~/.ttnn-visualizer/usage`` (#2278, #2279, #2288). The override
    replaces both posture roots, so ``/data/usage`` is out of reach too. Recording
    itself is left as the environment sets it; ask for :func:`event_log_directory` to
    turn it on and read what a test wrote.
    """
    directory = tmp_path / "event-log"
    monkeypatch.setattr(event_logging, "EVENT_LOG_DIRECTORY", directory)
    monkeypatch.setattr(event_logging, "_run_id", None)
    monkeypatch.setattr(
        event_logging, "_local_log_state", event_logging._EventLogState()
    )
    monkeypatch.setattr(event_logging, "_hosted_log_state_by_path", OrderedDict())
    monkeypatch.setattr(event_logging, "_hosted_quota_warning_logged", False)
    return directory


@pytest.fixture
def event_log_directory(isolated_event_log_directory, monkeypatch):
    """The isolated event log, with recording on whatever the environment says.

    For tests that assert on what was written, or on a recorder that is turned off.
    """
    monkeypatch.delenv(RUN_ID_ENV_VAR, raising=False)
    monkeypatch.delenv(RECORDING_DISABLED_ENV_VAR, raising=False)
    return isolated_event_log_directory


@pytest.fixture
def make_report(app):
    """Fixture that creates a temporary SQLite report database.

    Yields an inner function::

        instance_id = make_report(inserts_sql="", schema_sql=SCHEMA_V2)

    *inserts_sql* is an optional script with the ``INSERT`` statements for
    that test's data.  *schema_sql* defaults to ``SCHEMA_V2`` (the current
    baseline schema) and can be overridden to test backwards compatibility with
    older schema versions.  Both arguments are optional so a bare
    ``make_report()`` call produces an empty database with the default schema.

    The inner function registers the database as a profiler instance and
    returns the ``instance_id`` string to pass as the ``instanceId`` query parameter
    in API requests (e.g. ``query_string={"instanceId": instance_id}``).  All
    temporary files are removed automatically after the test.
    """
    paths = []
    counter = [0]

    def _make(inserts_sql="", schema_sql=SCHEMA_V2):
        counter[0] += 1
        instance_id = f"pytest-make-report-{counter[0]}"

        with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as f:
            path = f.name
        paths.append(path)

        conn = sqlite3.connect(path)
        conn.executescript(schema_sql)
        if inserts_sql:
            conn.executescript(inserts_sql)
        conn.commit()
        conn.close()

        with app.app_context():
            existing = InstanceTable.query.filter_by(instance_id=instance_id).first()
            if existing:
                db.session.delete(existing)
                db.session.commit()
            db.session.add(
                InstanceTable(
                    instance_id=instance_id,
                    active_report={},
                    profiler_path=path,
                )
            )
            db.session.commit()

        return instance_id

    yield _make

    for path in paths:
        Path(path).unlink(missing_ok=True)
