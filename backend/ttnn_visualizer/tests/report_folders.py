# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Report folders laid out as TT-Metal writes them, with empty files, for the tests that
open reports by path or link to them; and the local mode that opening by path needs."""

from pathlib import Path

import pytest

MEMORY_DATABASE = "db.sqlite"
# TT-Metal names a performance report's folder and its ops CSV after the run.
PERFORMANCE_RUN = "2026_08_19_16_47_08"
OPS_PERF_CSV = f"ops_perf_results_{PERFORMANCE_RUN}.csv"
PERFORMANCE_FILES = ("profile_log_device.csv", OPS_PERF_CSV)


def memory_report(directory: Path) -> Path:
    """`directory`, made a memory report with an empty database."""
    directory.mkdir(parents=True)
    (directory / MEMORY_DATABASE).touch()
    return directory


def performance_report(directory: Path) -> Path:
    """`directory`, made a performance report with an empty device log and ops CSV."""
    directory.mkdir(parents=True)
    for name in PERFORMANCE_FILES:
        (directory / name).touch()
    return directory


@pytest.fixture
def local_mode(app, monkeypatch):
    """The test settings run hosted, and opening by path is local-only. Production
    makes the data directory a Path."""
    monkeypatch.setitem(app.config, "SERVER_MODE", False)
    monkeypatch.setitem(
        app.config, "LOCAL_DATA_DIRECTORY", Path(app.config["LOCAL_DATA_DIRECTORY"])
    )
