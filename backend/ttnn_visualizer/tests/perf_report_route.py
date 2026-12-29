# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The performance report route as its tests reach it: its URL, a capture mounted as
an instance's report, and a count of the builds requests make."""

from pathlib import Path
from typing import Dict, List
from unittest import mock

from ttnn_visualizer import csv_queries
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.tests.smoke_capture import write_ops_perf

REPORT_ENDPOINT = "/api/performance/perf-results/report"


def mount_capture(
    app, directory: Path, rows: List[Dict[str, str]], instance_id: str
) -> str:
    """`rows` written as `directory`'s capture, mounted as `instance_id`'s
    performance report."""
    write_ops_perf(directory, rows)
    with app.app_context():
        db.session.add(
            InstanceTable(
                instance_id=instance_id,
                active_report={},
                performance_path=str(directory),
            )
        )
        db.session.commit()
    return instance_id


def counted_builds():
    """`build_report_json` watched as the route calls it, to count its builds."""
    return mock.patch(
        "ttnn_visualizer.csv_queries.build_report_json",
        wraps=csv_queries.build_report_json,
    )
