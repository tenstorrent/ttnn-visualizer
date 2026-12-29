# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""`GET /api/performance/perf-results/raw`: the performance CSV as text, decoded as
every other read of it decodes it. #2473"""

import io
from http import HTTPStatus
from pathlib import Path

import pytest
from ttnn_visualizer.csv_queries import OpsPerformanceQueries
from ttnn_visualizer.models import Instance
from ttnn_visualizer.tests.smoke_capture import (
    BYTE_ORDER_MARK,
    MARKED_STARTS,
    after_mark,
    smoke_rows,
    write_marked_copy,
    write_ops_perf,
)
from ttnn_visualizer.tests.views.test_performance_counters_route import _mount

ROUTE = "/api/performance/perf-results/raw"


@pytest.mark.parametrize("start", MARKED_STARTS)
def test_the_raw_csv_is_served_without_a_byte_order_mark(app, client, tmp_path, start):
    """Decoded as every other read of the CSV decodes it. #2473"""
    plain = write_ops_perf(tmp_path / "plain", smoke_rows())
    marked = write_marked_copy(plain, tmp_path / "marked", start)

    responses = [
        client.get(ROUTE, query_string={"instanceId": _mount(app, path.parent)})
        for path in (plain, marked)
    ]

    assert [response.status_code for response in responses] == [HTTPStatus.OK] * 2
    assert not responses[1].data.startswith(BYTE_ORDER_MARK)
    assert responses[1].data == after_mark(start) + responses[0].data


def test_the_raw_csv_is_read_as_utf_8_whatever_the_locale(tmp_path, cp1252_locale):
    """`open` decodes in the locale's encoding unless given one, and a cp1252 locale
    would read a capture's UTF-8 `µ` as `Âµ`. #2473"""
    text = "OP CODE,DURATION [µs]\nMatmul,12.5\n"
    csv_path = tmp_path / "ops_perf_results.csv"
    csv_path.write_bytes(text.encode("utf-8"))
    instance = Instance(instance_id="cp1252", performance_path=str(tmp_path))

    for open_text in (open, io.open, Path.open):
        with open_text(csv_path) as misread:
            assert misread.read() == text.encode("utf-8").decode("cp1252")
    assert OpsPerformanceQueries.get_raw_csv(instance) == text
