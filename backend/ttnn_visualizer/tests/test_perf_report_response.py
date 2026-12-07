# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Performance reports sent compressed as stored, and revalidated by key. #2333"""

import gzip
import os

import orjson
import pytest
import zstd
from ttnn_visualizer import csv_queries, perf_report_cache
from ttnn_visualizer.exceptions import DataFormatError
from ttnn_visualizer.extensions import db
from ttnn_visualizer.models import InstanceTable
from ttnn_visualizer.perf_report_response import REPORT_CACHE_CONTROL
from ttnn_visualizer.tests.smoke_capture import smoke_rows, write_ops_perf

REPORT_ENDPOINT = "/api/performance/perf-results/report"
# RFC 9659: a zstd Content-Encoding's window must not exceed 8 MiB, which browsers
# enforce.
MAX_BROWSER_ZSTD_WINDOW_LOG = 23


@pytest.fixture
def smoke_path(tmp_path):
    path = tmp_path / "smoke"
    write_ops_perf(path, smoke_rows())
    return path


@pytest.fixture
def instance_id(app, smoke_path):
    instance_id = "pytest-perf-response"
    with app.app_context():
        db.session.add(
            InstanceTable(
                instance_id=instance_id,
                active_report={},
                performance_path=str(smoke_path),
            )
        )
        db.session.commit()
    return instance_id


@pytest.fixture
def cache_directory(app):
    return perf_report_cache.performance_report_cache_directory(app.config)


@pytest.fixture
def builds(monkeypatch):
    """Every report build, counted, with what it returned."""
    calls = []
    build = csv_queries.build_report_json

    def _counted(source, options):
        calls.append(options)
        return build(source, options)

    monkeypatch.setattr(csv_queries, "build_report_json", _counted)
    return calls


def _get(client, instance_id, accept_encoding=None, **headers):
    if accept_encoding is not None:
        headers["Accept-Encoding"] = accept_encoding
    return client.get(
        REPORT_ENDPOINT, query_string={"instanceId": instance_id}, headers=headers
    )


def _only(directory, suffix):
    (path,) = directory.glob(f"*{suffix}")
    return path


class TestEncoding:
    def test_a_client_naming_neither_gets_json(self, client, instance_id):
        response = _get(client, instance_id)

        assert response.status_code == 200
        assert "Content-Encoding" not in response.headers
        assert orjson.loads(response.data)["report"]

    def test_zstd_is_the_stored_frame_as_is(self, client, instance_id, cache_directory):
        plain = _get(client, instance_id).data

        response = _get(client, instance_id, "gzip, deflate, br, zstd")

        assert response.headers["Content-Encoding"] == "zstd"
        frame = _only(cache_directory, perf_report_cache.ENTRY_SUFFIX).read_bytes()
        assert response.data == frame
        assert zstd.uncompress(response.data) == plain

    def test_gzip_is_the_stored_body_as_is(self, client, instance_id, cache_directory):
        plain = _get(client, instance_id).data

        response = _get(client, instance_id, "gzip, deflate")

        assert response.headers["Content-Encoding"] == "gzip"
        body = _only(cache_directory, perf_report_cache.GZIP_SUFFIX).read_bytes()
        assert response.data == body
        assert gzip.decompress(response.data) == plain

    @pytest.mark.parametrize(
        "accept_encoding, expected",
        [("zstd;q=0, gzip", "gzip"), ("gzip;q=0", None), ("identity", None)],
    )
    def test_a_refused_encoding_is_never_sent(
        self, client, instance_id, accept_encoding, expected
    ):
        response = _get(client, instance_id, accept_encoding)

        assert response.status_code == 200
        assert response.headers.get("Content-Encoding") == expected

    @pytest.mark.parametrize(
        "accept_encoding", ["gzip;q=0, zstd;q=0, identity;q=0", "*;q=0"]
    )
    def test_refusing_every_encoding_is_not_acceptable(
        self, client, instance_id, cache_directory, builds, accept_encoding
    ):
        response = _get(client, instance_id, accept_encoding)

        assert response.status_code == 406
        assert "Accept-Encoding" in response.get_json()["error"]
        assert builds == []

    def test_a_wildcard_refusal_still_allows_a_named_encoding(
        self, client, instance_id
    ):
        response = _get(client, instance_id, "*;q=0, gzip")

        assert response.status_code == 200
        assert response.headers["Content-Encoding"] == "gzip"

    def test_identity_ranked_above_both_encodings_is_sent(self, client, instance_id):
        response = _get(client, instance_id, "identity;q=1, gzip;q=0.1")

        assert response.status_code == 200
        assert "Content-Encoding" not in response.headers
        assert orjson.loads(response.data)["report"]

    def test_every_encoding_varies_and_is_revalidated(self, client, instance_id):
        for accept_encoding in (None, "gzip", "zstd"):
            response = _get(client, instance_id, accept_encoding)

            assert "Accept-Encoding" in response.vary
            assert response.headers["Cache-Control"] == REPORT_CACHE_CONTROL

    def test_a_large_frame_fits_the_window_browsers_decode(self):
        # Past the window a level-3 frame keeps, so the descriptor says which it is.
        report_json = orjson.dumps(
            {"report": [{"id": row, "op": f"Op{row % 97}"} for row in range(400_000)]}
        )
        assert len(report_json) > 8 << 20

        frame = perf_report_cache.compress_report(report_json)

        frame_header = frame[4]
        assert not frame_header & 0x20, "a single-segment frame's window is its size"
        assert 10 + (frame[5] >> 3) <= MAX_BROWSER_ZSTD_WINDOW_LOG


class TestRevalidation:
    def test_a_matching_tag_is_not_modified_without_a_build(
        self, client, instance_id, cache_directory, builds
    ):
        etag = _get(client, instance_id, "zstd").headers["ETag"]
        assert etag.startswith('W/"')
        # Gone from the cache, yet the client's copy still matches its source.
        for path in cache_directory.iterdir():
            path.unlink()

        response = _get(client, instance_id, "gzip", **{"If-None-Match": etag})

        assert response.status_code == 304
        assert response.data == b""
        assert response.headers["ETag"] == etag
        assert len(builds) == 1

    def test_a_wildcard_is_not_modified_once_the_report_is_built(
        self, client, instance_id, builds
    ):
        response = _get(client, instance_id, "zstd", **{"If-None-Match": "*"})

        assert response.status_code == 304
        assert response.headers["ETag"].startswith('W/"')
        assert len(builds) == 1

    def test_a_wildcard_does_not_hide_a_failed_build(
        self, client, instance_id, monkeypatch
    ):
        def _unreadable(source, options):
            raise DataFormatError("The CSV could not be read")

        monkeypatch.setattr(csv_queries, "build_report_json", _unreadable)

        response = _get(client, instance_id, **{"If-None-Match": "*"})

        assert response.status_code == 422

    def test_a_rewritten_csv_is_sent_again(self, client, instance_id, smoke_path):
        etag = _get(client, instance_id).headers["ETag"]
        write_ops_perf(smoke_path, smoke_rows()[:-1])

        response = _get(client, instance_id, **{"If-None-Match": etag})

        assert response.status_code == 200
        assert response.headers["ETag"] != etag


class TestDegraded:
    @pytest.fixture(autouse=True)
    def degraded(self, monkeypatch):
        build = csv_queries.build_report_json

        def _degraded(source, options):
            return build(source, options)[0], False

        monkeypatch.setattr(csv_queries, "build_report_json", _degraded)

    @pytest.mark.parametrize("accept_encoding", [None, "gzip", "zstd"])
    def test_it_is_compressed_per_request_and_never_stored_or_tagged(
        self, client, instance_id, cache_directory, accept_encoding
    ):
        response = _get(client, instance_id, accept_encoding)

        assert response.status_code == 200
        assert response.headers.get("Content-Encoding") == accept_encoding
        assert "ETag" not in response.headers
        assert list(cache_directory.glob("*.json.*")) == []


class TestStoredEntries:
    def test_an_entry_stored_without_a_gzip_body_gains_one(
        self, client, instance_id, cache_directory, builds
    ):
        plain = _get(client, instance_id).data
        _only(cache_directory, perf_report_cache.GZIP_SUFFIX).unlink()

        response = _get(client, instance_id, "gzip")

        assert gzip.decompress(response.data) == plain
        body = _only(cache_directory, perf_report_cache.GZIP_SUFFIX).read_bytes()
        assert body == response.data
        assert len(builds) == 1

    def test_a_gzip_body_is_never_stored_without_its_frame(self, tmp_path):
        perf_report_cache.write_gzip(tmp_path, "key", gzip.compress(b"{}"))

        assert list(tmp_path.iterdir()) == []

    def test_a_gzip_body_is_not_stored_when_the_pair_is_over_budget(
        self, tmp_path, monkeypatch
    ):
        frame = perf_report_cache.write_entry(tmp_path, "key", b"{}")
        _only(tmp_path, perf_report_cache.GZIP_SUFFIX).unlink()
        monkeypatch.setattr(
            perf_report_cache, "MAX_PERFORMANCE_REPORT_CACHE_BYTES", len(frame) + 1
        )

        perf_report_cache.write_gzip(tmp_path, "key", gzip.compress(b"{}"))

        assert list(tmp_path.glob(f"*{perf_report_cache.GZIP_SUFFIX}")) == []
        assert _only(tmp_path, perf_report_cache.ENTRY_SUFFIX).read_bytes() == frame

    def test_adding_a_gzip_body_never_evicts_its_own_frame(self, tmp_path, monkeypatch):
        """Under budget pressure, room for the body comes from other entries."""
        older = perf_report_cache.write_entry(tmp_path, "older", b'{"a":1}')
        perf_report_cache.write_entry(tmp_path, "newer", b'{"b":2}')
        older_frame = tmp_path / f"older{perf_report_cache.ENTRY_SUFFIX}"
        (tmp_path / f"older{perf_report_cache.GZIP_SUFFIX}").unlink()
        earlier = older_frame.stat().st_mtime - 60
        os.utime(older_frame, (earlier, earlier))
        body = gzip.compress(b'{"a":1}')
        # Room for the older entry's pair alone.
        monkeypatch.setattr(
            perf_report_cache,
            "MAX_PERFORMANCE_REPORT_CACHE_BYTES",
            len(older) + len(body),
        )

        perf_report_cache.write_gzip(tmp_path, "older", body)

        assert older_frame.read_bytes() == older
        assert (tmp_path / f"older{perf_report_cache.GZIP_SUFFIX}").read_bytes() == body
        assert not (tmp_path / f"newer{perf_report_cache.ENTRY_SUFFIX}").exists()

    @pytest.mark.parametrize("accept_encoding", [None, "gzip"])
    def test_a_damaged_entry_is_rebuilt(
        self, client, instance_id, cache_directory, builds, accept_encoding
    ):
        plain = _get(client, instance_id).data
        _only(cache_directory, perf_report_cache.ENTRY_SUFFIX).write_bytes(b"junk")
        _only(cache_directory, perf_report_cache.GZIP_SUFFIX).unlink()

        response = _get(client, instance_id, accept_encoding)

        decoded = gzip.decompress(response.data) if accept_encoding else response.data
        assert decoded == plain
        assert len(builds) == 2
        frame = _only(cache_directory, perf_report_cache.ENTRY_SUFFIX).read_bytes()
        assert zstd.uncompress(frame) == plain
