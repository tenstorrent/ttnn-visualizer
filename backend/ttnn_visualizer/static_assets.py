# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Long-lived caching and compression for the SPA's content-hashed assets. #2333

Vite names every bundle it emits `assets/<name>-<hash>.<ext>`, so a changed file is a
new URL and the browser never needs to revalidate one. Everything else under the
static folder keeps `SEND_FILE_MAX_AGE_DEFAULT`, and `index.html`, which names the
current bundles, stays `no-store` in `catch_all`: cached, an open tab would keep
loading the old bundles after an upgrade.

Nothing in front of the hosted deployment compresses (its load balancer passed a
2.2 MB bundle through as is when checked on 2026-12-01), so the app does.
"""

import gzip
import logging
import mimetypes
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import flask
import zstd
from flask.sessions import SecureCookieSessionInterface, SessionMixin
from werkzeug.security import safe_join

logger = logging.getLogger(__name__)

# Rolldown's default `[hash]`: eight characters of URL-safe base64.
HASHED_ASSET_PATTERN = re.compile(r"assets/[^/]+-[A-Za-z0-9_-]{8}\.[A-Za-z0-9]+")
# A year is the longest max-age caches honour; `immutable` stops reload revalidation.
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
# Only a response that is the file, or a part or revalidation of it, may be kept for
# a year: a 404 for a bundle a newer worker serves would outlive the deploy.
IMMUTABLE_STATUSES = frozenset({200, 206, 304})

# Every bundle at these levels took 0.12 s (zstd) and 0.17 s (gzip) in all, where
# zstd 19 took 0.83 s for plotly alone for 8% less. zstd's window never outgrows the
# file it compresses, so a bundle under the 8 MiB window browsers accept decodes
# everywhere; the largest, plotly, is 4.7 MB.
ZSTD_LEVEL = 10
GZIP_LEVEL = 6
# In preference order: zstd decodes faster at a similar ratio. Safari and most
# scripts accept only gzip, and a client naming neither gets the file as it is.
_COMPRESSOR_BY_ENCODING: Dict[str, Callable[[bytes], bytes]] = {
    "zstd": lambda raw: zstd.compress(raw, ZSTD_LEVEL),
    "gzip": lambda raw: gzip.compress(raw, compresslevel=GZIP_LEVEL, mtime=0),
}
SUPPORTED_ENCODINGS = tuple(_COMPRESSOR_BY_ENCODING)
# Images and fonts in `assets/` are already compressed.
COMPRESSIBLE_MIMETYPES = frozenset(
    {"text/css", "text/javascript", "application/javascript", "image/svg+xml"}
)
# Room for every bundle in both encodings several times over (about 2.5 MB per
# encoding today). Past it the least recently served go, which only a process that
# outlives many rebuilds of `static/` reaches.
MAX_MEMOISED_COMPRESSED_BYTES = 64 * 1024 * 1024

_CompressedKey = Tuple[str, int, int, str]
_compressed_by_key: "OrderedDict[_CompressedKey, bytes]" = OrderedDict()
_memoised_bytes = 0
_memo_lock = threading.Lock()


class _StaticKeepsSessionCookieInterface(SecureCookieSessionInterface):
    """Never re-issue the session cookie on a static file.

    A permanent session (hosted) is re-sent on every response, and its cookie carries
    `instance_owner`. On a response marked `public` for a year, any shared cache put
    in front later could replay one visitor's session to the next.
    """

    def should_set_cookie(self, app: flask.Flask, session: SessionMixin) -> bool:
        if flask.request.endpoint == "static" and not session.modified:
            return False
        return super().should_set_cookie(app, session)


def is_hashed_asset(filename: str) -> bool:
    return HASHED_ASSET_PATTERN.fullmatch(filename) is not None


def register_static_asset_caching(app: flask.Flask, warm: bool = False) -> None:
    """Install the caching hook. With `warm`, compress every bundle now.

    Warming runs before the worker accepts a connection, so no request holds the
    gevent loop while a bundle is compressed.
    """
    app.session_interface = _StaticKeepsSessionCookieInterface()
    app.after_request(_cache_hashed_assets)
    if warm and app.static_folder:
        _warm(Path(app.static_folder))


def clear_compressed_assets() -> None:
    global _memoised_bytes
    with _memo_lock:
        _compressed_by_key.clear()
        _memoised_bytes = 0


def _warm(static_folder: Path) -> None:
    assets = static_folder / "assets"
    if not assets.is_dir():
        return
    for path in sorted(assets.iterdir()):
        name = f"assets/{path.name}"
        mimetype, _ = mimetypes.guess_type(path.name)
        if not is_hashed_asset(name) or mimetype not in COMPRESSIBLE_MIMETYPES:
            continue
        for encoding in SUPPORTED_ENCODINGS:
            _compressed(path, encoding)


def _cache_hashed_assets(response: flask.Response) -> flask.Response:
    request = flask.request
    if request.endpoint != "static" or not request.view_args:
        return response
    filename = request.view_args.get("filename")
    if not isinstance(filename, str) or not is_hashed_asset(filename):
        return response
    if response.status_code not in IMMUTABLE_STATUSES:
        return response

    # A 304's headers refresh the cached entry's, so it carries them too.
    response.headers["Cache-Control"] = IMMUTABLE_CACHE_CONTROL
    if response.mimetype not in COMPRESSIBLE_MIMETYPES:
        return response
    response.vary.add("Accept-Encoding")

    # A range (206) or a 304 has no whole body to encode.
    if response.status_code != 200 or "Content-Encoding" in response.headers:
        return response
    encoding = request.accept_encodings.best_match(SUPPORTED_ENCODINGS)
    if encoding is None:
        return response

    static_folder = flask.current_app.static_folder
    path = safe_join(static_folder, filename) if static_folder else None
    if path is None:
        return response
    body = _compressed(Path(path), encoding)
    if body is None:
        return response

    # The file `send_from_directory` opened is replaced, so close it now.
    if hasattr(response.response, "close"):
        response.response.close()
    response.direct_passthrough = False
    response.set_data(body)
    response.headers["Content-Encoding"] = encoding
    # Byte ranges would index the encoded body, which nothing here serves.
    response.headers.pop("Accept-Ranges", None)
    etag, is_weak = response.get_etag()
    if etag and not is_weak:
        # Another representation of the same file, so the tag compares weakly.
        response.set_etag(etag, weak=True)
    return response


def _compressed(path: Path, encoding: str) -> Optional[bytes]:
    global _memoised_bytes
    try:
        found = path.stat()
    except OSError:
        logger.warning("Could not stat %s to compress it", path, exc_info=True)
        return None
    key = (str(path), found.st_mtime_ns, found.st_size, encoding)
    with _memo_lock:
        cached = _compressed_by_key.get(key)
        if cached is not None:
            _compressed_by_key.move_to_end(key)
            return cached

    try:
        raw = path.read_bytes()
    except OSError:
        logger.warning("Could not read %s to compress it", path, exc_info=True)
        return None
    body = _COMPRESSOR_BY_ENCODING[encoding](raw)
    logger.debug(
        "Compressed %s with %s: %d to %d bytes", path, encoding, len(raw), len(body)
    )
    if len(body) > MAX_MEMOISED_COMPRESSED_BYTES:
        return body
    with _memo_lock:
        while _memoised_bytes + len(body) > MAX_MEMOISED_COMPRESSED_BYTES:
            _, evicted = _compressed_by_key.popitem(last=False)
            _memoised_bytes -= len(evicted)
        if key not in _compressed_by_key:
            _compressed_by_key[key] = body
            _memoised_bytes += len(body)
    return body
