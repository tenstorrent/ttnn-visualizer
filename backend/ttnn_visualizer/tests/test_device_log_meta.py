# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The device log's first line, as `/api/performance/device-log/meta` serves it. #2193

The route and the agent's heuristic flags read the device's core count through one
reader, `DeviceLogProfilerQueries.read_device_meta`. The route's answers here are the
ones it gave before the reader was shared, so moving the parse changed nothing it serves.
"""

import logging
from http import HTTPStatus

import pytest
from ttnn_visualizer.csv_queries import (
    MAX_CAPTURE_FIELD_CHARS,
    DeviceLogMeta,
    DeviceLogProfilerQueries,
    parse_device_meta,
)
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import Instance, InstanceTable

META_ENDPOINT = "/api/performance/device-log/meta"
_HEADER = b"PCIe slot, core_x, core_y, RISC processor type, timer_id\n"

# First lines as bytes, each with what the route answers for it.
CASES = [
    pytest.param(
        b"ARCH: blackhole, CHIP_FREQ[MHz]: 1350, Max Compute Cores: 130\n" + _HEADER,
        {"architecture": "blackhole", "frequency": 1350, "max_cores": 130},
        id="current",
    ),
    pytest.param(
        b"ARCH: wormhole_b0, CHIP_FREQ[MHz]: 1000\n" + _HEADER,
        {"architecture": "wormhole_b0", "frequency": 1000, "max_cores": None},
        id="no-core-count",
    ),
    pytest.param(
        b"\xef\xbb\xbfARCH: wormhole_b0, CHIP_FREQ[MHz]: 1000, Max Compute Cores: 64\n",
        {"architecture": "wormhole_b0", "frequency": 1000, "max_cores": 64},
        id="bom-before-arch",
    ),
    pytest.param(
        b"ARCH: wormhole_b0 Max Compute Cores: 56\n" + _HEADER,
        {"architecture": "wormhole_b0", "frequency": None, "max_cores": 56},
        id="no-comma",
    ),
    pytest.param(
        b"ARCH: blackhole, CHIP_FREQ[MHz]: 1350, Max Compute Cores: 120\n"
        b"PCIe slot, core_x \xff\n",
        {"architecture": "blackhole", "frequency": 1350, "max_cores": 120},
        id="non-utf-8-on-line-2",
    ),
    pytest.param(
        b"ARCH: black\xffhole, CHIP_FREQ[MHz]: 1350\n",
        {"architecture": "blackhole", "frequency": 1350, "max_cores": None},
        id="non-utf-8-on-line-1",
    ),
    pytest.param(
        _HEADER,
        {"architecture": None, "frequency": None, "max_cores": None},
        id="no-preamble",
    ),
    pytest.param(
        b"",
        {"architecture": None, "frequency": None, "max_cores": None},
        id="empty",
    ),
]


@pytest.fixture
def device_log(tmp_path):
    def _device_log(content: bytes):
        (tmp_path / DeviceLogProfilerQueries.DEVICE_LOG_FILE).write_bytes(content)
        return tmp_path

    return _device_log


@pytest.fixture
def mounted(app, tmp_path):
    """An instance whose performance report is `tmp_path`, for the route."""
    instance_id = "pytest-device-log-meta"
    with app.app_context():
        db.session.add(
            InstanceTable(
                instance_id=instance_id,
                active_report={},
                performance_path=str(tmp_path),
            )
        )
        db.session.commit()
    return instance_id


@pytest.mark.parametrize(("content", "expected"), CASES)
def test_the_route_serves_the_first_line_it_always_has(
    client, mounted, device_log, content, expected
):
    device_log(content)

    response = client.get(META_ENDPOINT, query_string={"instanceId": mounted})

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == expected


@pytest.mark.parametrize(("content", "expected"), CASES)
def test_the_shared_reader_reads_what_the_route_serves(device_log, content, expected):
    directory = device_log(content)

    meta = DeviceLogProfilerQueries.read_device_meta(
        Instance(instance_id="device-log-meta", performance_path=str(directory))
    )

    assert meta == DeviceLogMeta(**expected)
    assert all(
        type(value) is int for value in (meta.frequency, meta.max_cores) if value
    )


# Where the shared reader bounds what the route read before: a count too long to be one
# was an int of any length, or a 500 past 4,300 digits; a first line was read whole.
BOUNDED = [
    pytest.param(
        b"ARCH: blackhole, Max Compute Cores: 123456789\n",
        {"architecture": "blackhole", "frequency": None, "max_cores": 123456789},
        id="nine-digits",
    ),
    pytest.param(
        b"ARCH: blackhole, Max Compute Cores: 1234567890\n",
        {"architecture": "blackhole", "frequency": None, "max_cores": None},
        id="ten-digits",
    ),
    pytest.param(
        b"ARCH: blackhole, CHIP_FREQ[MHz]: "
        + b"9" * 5000
        + b", Max Compute Cores: "
        + b"9" * 5000
        + b"\n",
        {"architecture": "blackhole", "frequency": None, "max_cores": None},
        id="past-int-parsing",
    ),
    pytest.param(
        b"x" * 70_000 + b" ARCH: blackhole\n",
        {"architecture": None, "frequency": None, "max_cores": None},
        id="first-line-past-64-kib",
    ),
]


@pytest.mark.parametrize(("content", "expected"), BOUNDED)
def test_the_route_reads_a_bounded_first_line(
    client, mounted, device_log, content, expected
):
    """Rather than refuse, the route then answers the count as none, and the agent
    falls back to the architecture's default."""
    directory = device_log(content)

    response = client.get(META_ENDPOINT, query_string={"instanceId": mounted})
    meta = DeviceLogProfilerQueries.read_device_meta(
        Instance(instance_id="device-log-meta", performance_path=str(directory))
    )

    assert response.status_code == HTTPStatus.OK
    assert response.get_json() == expected
    assert meta == DeviceLogMeta(**expected)


def test_a_directory_named_as_the_device_log_is_no_device_log(
    client, mounted, tmp_path
):
    """One `device_log_path` for the route, the agent and `load_report`: the route gave
    a 500 for it before, and now gives the 404 it gives for no log."""
    (tmp_path / DeviceLogProfilerQueries.DEVICE_LOG_FILE).mkdir()
    instance = Instance(instance_id="device-log-meta", performance_path=str(tmp_path))

    response = client.get(META_ENDPOINT, query_string={"instanceId": mounted})

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert DeviceLogProfilerQueries.device_log_path(instance) is None
    assert DeviceLogProfilerQueries.read_device_meta(instance) is None


def test_a_value_is_found_anywhere_on_the_line():
    assert parse_device_meta(
        "RUN_ID: x, Max Compute Cores: 72 cores, ARCH:wormhole_b0 (n300)"
    ) == DeviceLogMeta("wormhole_b0", None, 72)


@pytest.mark.parametrize("extra, kept", [(0, True), (1, False)])
def test_an_architecture_is_read_up_to_the_bound_and_as_none_past_it(extra, kept):
    """A longer one is the capture's text, not tt-metal's. #2256"""
    architecture = "a" * (MAX_CAPTURE_FIELD_CHARS + extra)

    meta = parse_device_meta(f"ARCH: {architecture}, CHIP_FREQ[MHz]: 1000")

    assert meta == DeviceLogMeta(architecture if kept else None, 1000, None)


def test_the_route_still_refuses_a_report_without_a_device_log(client, mounted):
    response = client.get(META_ENDPOINT, query_string={"instanceId": mounted})

    assert response.status_code == HTTPStatus.NOT_FOUND


def test_a_failed_read_does_not_quote_the_device_logs_path(
    client, mounted, tmp_path, monkeypatch, caplog
):
    # An OS error names the file it failed on: the server's absolute report path, which
    # this route answers to hosted callers too (ITSEC-595).
    def _fail(instance):
        raise PermissionError(13, "Permission denied", str(tmp_path / "log.csv"))

    monkeypatch.setattr(DeviceLogProfilerQueries, "read_device_meta", _fail)

    with caplog.at_level(logging.ERROR, logger="ttnn_visualizer.views"):
        response = client.get(META_ENDPOINT, query_string={"instanceId": mounted})

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.get_json()["error"] == "Failed to read the device log metadata."
    assert str(tmp_path) not in response.get_data(as_text=True)
    assert str(tmp_path / "log.csv") in caplog.text
