# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Caching and compression of the SPA's content-hashed assets. #2333"""

import gzip
import os
from pathlib import Path

import flask
import pytest
import zstd
from ttnn_visualizer import static_assets
from ttnn_visualizer.static_assets import (
    IMMUTABLE_CACHE_CONTROL,
    clear_compressed_assets,
    is_hashed_asset,
    register_static_asset_caching,
)

_HASHED_SCRIPT = "assets/index-Da3np4qB.js"
_HASHED_IMAGE = "assets/logo-Da3np4qB.png"
_UNHASHED_SCRIPT = "assets/index.js"
_HASHED_NAME_OUTSIDE_ASSETS = "favicon/icon-Da3np4qB.js"
# Repetitive enough that every encoding shrinks it.
_SCRIPT_BODY = b"export const value = 'ttnn';\n" * 400


@pytest.fixture(autouse=True)
def _fresh_memo():
    clear_compressed_assets()
    yield
    clear_compressed_assets()


@pytest.fixture
def static_dir(app, tmp_path):
    folder = tmp_path / "static"
    for name in (
        _HASHED_SCRIPT,
        _HASHED_IMAGE,
        _UNHASHED_SCRIPT,
        _HASHED_NAME_OUTSIDE_ASSETS,
    ):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_SCRIPT_BODY)
    app.static_folder = str(folder)
    return folder


def _static_url(app, name):
    return f"{app.static_url_path}/{name}"


def _get(client, app, name, **headers):
    return client.get(_static_url(app, name), headers=headers)


@pytest.mark.parametrize(
    "filename",
    [
        "assets/index-Da3np4qB.js",
        "assets/style-BLddeB92.css",
        "assets/site-BTBrvHC5.webmanifest",
        "assets/opGraphLayoutWorker-nncaq0QY.js",
        "assets/name_with-dashes-a_b-C9d0.js",
    ],
)
def test_vite_bundle_names_are_hashed(filename):
    assert is_hashed_asset(filename)


@pytest.mark.parametrize(
    "filename",
    [
        "index.html",
        "assets/index.js",
        "assets/index-short.js",
        "assets/nested/index-Da3np4qB.js",
        "favicon/icon-Da3np4qB.js",
        "assets/index-Da3np4qB",
    ],
)
def test_other_static_names_are_not_hashed(filename):
    assert not is_hashed_asset(filename)


def test_a_hashed_asset_is_cached_as_immutable(client, app, static_dir):
    response = _get(client, app, _HASHED_SCRIPT)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == IMMUTABLE_CACHE_CONTROL
    assert "Accept-Encoding" in response.vary


@pytest.mark.parametrize("name", [_UNHASHED_SCRIPT, _HASHED_NAME_OUTSIDE_ASSETS])
def test_an_unhashed_asset_keeps_the_default_revalidation(
    client, app, static_dir, name
):
    response = _get(client, app, name, **{"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert "immutable" not in response.headers.get("Cache-Control", "")
    assert "Content-Encoding" not in response.headers
    assert response.data == _SCRIPT_BODY


def test_no_accept_encoding_gets_the_file_as_it_is(client, app, static_dir):
    response = _get(client, app, _HASHED_SCRIPT)

    assert "Content-Encoding" not in response.headers
    assert response.data == _SCRIPT_BODY


def test_a_gzip_only_client_gets_gzip(client, app, static_dir):
    response = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip"})

    assert response.headers["Content-Encoding"] == "gzip"
    assert int(response.headers["Content-Length"]) == len(response.data)
    assert len(response.data) < len(_SCRIPT_BODY)
    assert gzip.decompress(response.data) == _SCRIPT_BODY
    assert "Accept-Ranges" not in response.headers


def test_a_zstd_client_gets_zstd(client, app, static_dir):
    response = _get(
        client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip, deflate, br, zstd"}
    )

    assert response.headers["Content-Encoding"] == "zstd"
    assert zstd.decompress(response.data) == _SCRIPT_BODY


def test_a_refused_encoding_is_never_chosen(client, app, static_dir):
    response = _get(
        client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "zstd;q=0, gzip"}
    )

    assert response.headers["Content-Encoding"] == "gzip"


def test_an_encoding_nothing_serves_gets_the_file_as_it_is(client, app, static_dir):
    response = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "br"})

    assert "Content-Encoding" not in response.headers
    assert response.data == _SCRIPT_BODY


def test_an_image_is_immutable_but_not_recompressed(client, app, static_dir):
    response = _get(client, app, _HASHED_IMAGE, **{"Accept-Encoding": "gzip, zstd"})

    assert response.headers["Cache-Control"] == IMMUTABLE_CACHE_CONTROL
    assert "Content-Encoding" not in response.headers
    assert "Accept-Encoding" not in response.vary


def test_a_compressed_response_revalidates_by_its_weak_etag(client, app, static_dir):
    first = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip"})
    etag = first.headers["ETag"]
    assert etag.startswith('W/"')

    revalidated = _get(
        client,
        app,
        _HASHED_SCRIPT,
        **{"Accept-Encoding": "gzip", "If-None-Match": etag},
    )

    assert revalidated.status_code == 304
    assert revalidated.headers["Cache-Control"] == IMMUTABLE_CACHE_CONTROL
    assert "Content-Encoding" not in revalidated.headers


def test_a_range_request_is_not_encoded(client, app, static_dir):
    response = _get(
        client,
        app,
        _HASHED_SCRIPT,
        **{"Accept-Encoding": "gzip", "Range": "bytes=0-9"},
    )

    assert response.status_code == 206
    assert "Content-Encoding" not in response.headers
    assert response.data == _SCRIPT_BODY[:10]


def test_a_rewritten_asset_is_compressed_again(client, app, static_dir):
    _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip"})
    path = static_dir / _HASHED_SCRIPT
    rewritten = _SCRIPT_BODY + b"export const more = 1;\n"
    path.write_bytes(rewritten)
    found = path.stat()
    os.utime(path, ns=(found.st_atime_ns, found.st_mtime_ns + 1_000_000_000))

    response = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip"})

    assert gzip.decompress(response.data) == rewritten


def test_an_api_response_is_left_alone(client):
    response = client.get("/api/up", headers={"Accept-Encoding": "gzip"})

    assert "Content-Encoding" not in response.headers
    assert "immutable" not in response.headers.get("Cache-Control", "")


@pytest.fixture
def compressions(monkeypatch):
    """How many times each encoding ran, with the real compressors behind it."""
    calls = {encoding: 0 for encoding in static_assets.SUPPORTED_ENCODINGS}
    for encoding, compress in list(static_assets._COMPRESSOR_BY_ENCODING.items()):

        def _counted(raw, encoding=encoding, compress=compress):
            calls[encoding] += 1
            return compress(raw)

        monkeypatch.setitem(static_assets._COMPRESSOR_BY_ENCODING, encoding, _counted)
    return calls


def test_a_missing_hashed_asset_is_not_cached_as_immutable(client, app, static_dir):
    response = _get(client, app, "assets/missing-Da3np4qB.js")

    assert response.status_code == 404
    assert "immutable" not in response.headers.get("Cache-Control", "")


def test_a_static_file_never_reissues_the_session_cookie(client, app, static_dir):
    with client.session_transaction() as session:
        session.permanent = True
        session["instance_owner"] = "owner"

    asset = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip"})
    api = client.get("/api/up")

    assert asset.headers["Cache-Control"] == IMMUTABLE_CACHE_CONTROL
    assert "Set-Cookie" not in asset.headers
    # The same session is refreshed on any other response, so the asset's lack of
    # a cookie is the static rule, not a session that had nothing to send.
    assert "Set-Cookie" in api.headers


def test_a_compressed_asset_is_compressed_once(client, app, static_dir, compressions):
    first = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip"})
    second = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip"})

    assert compressions["gzip"] == 1
    assert gzip.decompress(first.data) == gzip.decompress(second.data) == _SCRIPT_BODY


def test_each_encoding_is_memoised_apart(client, app, static_dir, compressions):
    for accepted, decode in (
        ("gzip", gzip.decompress),
        ("zstd", zstd.decompress),
        ("gzip", gzip.decompress),
    ):
        response = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": accepted})
        assert response.headers["Content-Encoding"] == accepted
        assert decode(response.data) == _SCRIPT_BODY

    assert compressions == {"zstd": 1, "gzip": 1}


def test_the_memo_evicts_the_least_recently_served(
    client, app, static_dir, compressions, monkeypatch
):
    other = "assets/other-Ab12Cd34.js"
    (static_dir / other).write_bytes(_SCRIPT_BODY)
    one_entry = len(gzip.compress(_SCRIPT_BODY, compresslevel=static_assets.GZIP_LEVEL))
    monkeypatch.setattr(static_assets, "MAX_MEMOISED_COMPRESSED_BYTES", one_entry)

    for name in (_HASHED_SCRIPT, other, other, _HASHED_SCRIPT):
        response = _get(client, app, name, **{"Accept-Encoding": "gzip"})
        assert gzip.decompress(response.data) == _SCRIPT_BODY

    # The second `other` was a hit; the last script had been evicted by `other`.
    assert compressions["gzip"] == 3


def test_an_unreadable_asset_is_served_as_it_is(client, app, static_dir, monkeypatch):
    def _unreadable(self):
        raise OSError("gone")

    monkeypatch.setattr(Path, "read_bytes", _unreadable)

    response = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip"})

    assert "Content-Encoding" not in response.headers
    assert response.data == _SCRIPT_BODY
    assert response.headers["Cache-Control"] == IMMUTABLE_CACHE_CONTROL


def test_an_identity_etag_revalidates_a_compressed_request(client, app, static_dir):
    identity = _get(client, app, _HASHED_SCRIPT)

    revalidated = _get(
        client,
        app,
        _HASHED_SCRIPT,
        **{"Accept-Encoding": "gzip", "If-None-Match": identity.headers["ETag"]},
    )

    assert revalidated.status_code == 304


def test_a_head_request_reports_the_encoded_length(client, app, static_dir):
    body = _get(client, app, _HASHED_SCRIPT, **{"Accept-Encoding": "gzip"}).data

    response = client.head(
        _static_url(app, _HASHED_SCRIPT), headers={"Accept-Encoding": "gzip"}
    )

    assert response.headers["Content-Encoding"] == "gzip"
    assert int(response.headers["Content-Length"]) == len(body)
    assert response.data == b""


def test_warming_compresses_every_bundle_before_any_request(static_dir, compressions):
    warmed = flask.Flask(__name__, static_folder=str(static_dir))

    register_static_asset_caching(warmed, warm=True)
    with warmed.test_client() as client:
        response = client.get(
            f"/static/{_HASHED_SCRIPT}", headers={"Accept-Encoding": "zstd"}
        )

    assert response.headers["Content-Encoding"] == "zstd"
    # The script alone: the image is not compressible and the rest are unhashed.
    assert compressions == {"zstd": 1, "gzip": 1}
