# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Performance reports sent compressed as stored, and revalidated by their key. #2333

A large report is tens of megabytes of JSON. Its cache entry is already a zstd
frame with a gzip body beside it, so a browser gets whichever it accepts without
the server compressing anything, and only a client that prefers neither (scripts,
`curl` without `--compressed`) costs a decode. A stored file is checked by its
header and declared size before it is sent, not decoded, and a damaged one is
rebuilt. The entry key names everything the report depends on, so it is the
report's validator: a browser that kept a report revalidates it with a 304.
"""

import logging
from pathlib import Path
from typing import Callable, Optional, Tuple

from flask import Response, request
from ttnn_visualizer.exceptions import response_not_acceptable
from ttnn_visualizer.perf_report_cache import (
    ReportFrame,
    decoded_report,
    discard_entry,
    frame_content_size,
    gzip_matches,
    gzip_report,
    read_gzip,
    write_gzip,
)
from ttnn_visualizer.read_only_sqlite import off_the_hub

logger = logging.getLogger(__name__)

# The encodings this route stores and sends, best first: its own list, as it can
# produce no other, whatever the static assets come to offer.
REPORT_ENCODINGS = ("zstd", "gzip")

# A browser may keep a report but must ask first: the same URL names another report
# once the CSV changes. Private, since a hosted report is its owner's alone.
REPORT_CACHE_CONTROL = "private, no-cache"

_JSON_MIMETYPE = "application/json"


def _negotiated_encoding() -> Optional[str]:
    """The encoding to send, or None for identity.

    Identity wins only when the client ranks it strictly above the best encoding,
    so `*, identity` still gets zstd.
    """
    accept = request.accept_encodings
    encoding = accept.best_match(REPORT_ENCODINGS)
    if encoding is None:
        return None
    identity = _identity_quality()
    if identity is not None and identity > accept.quality(encoding):
        return None
    return encoding


def _identity_quality() -> Optional[float]:
    """Identity's quality as the client gives it, by name or through `*`.

    None when it gives none: RFC 9110 still counts identity acceptable then.
    """
    qualities = {value.lower(): quality for value, quality in request.accept_encodings}
    if "identity" in qualities:
        return qualities["identity"]
    return qualities.get("*")


def not_acceptable() -> Optional[Tuple[Response, int]]:
    """A 406 if the client refuses every encoding this route can send."""
    if _negotiated_encoding() is not None:
        return None
    if _accepts_identity():
        return None
    return response_not_acceptable(
        "The report can be sent as zstd, gzip or uncompressed JSON; "
        "Accept-Encoding refuses all three."
    )


def _accepts_identity() -> bool:
    quality = _identity_quality()
    return quality is None or quality > 0


def not_modified(key: str) -> Optional[Response]:
    """A 304 if the client already holds the report stored under `key`.

    Only for a tag it names: `*` claims no particular report, so it is answered
    once the report has been built, in `report_response`, and a request that would
    fail still fails.
    """
    if_none_match = request.if_none_match
    # Weak, as the tag covers every encoding of the report.
    if if_none_match.star_tag or not if_none_match.contains_weak(key):
        return None
    return _not_modified_response(key)


def report_response(
    report: ReportFrame,
    directory: Path,
    rebuild: Callable[[], ReportFrame],
    *,
    max_bytes: int,
) -> Response:
    """`report` in the best encoding the client accepts, or a 304 if the client
    holds it: for `*`, or for a tag naming `report.key`. `not_modified` has already
    answered a tag naming the key the route asked for, so a named tag matches here
    only when the report was found under another: a range a CSV ignores. #2620

    `rebuild` builds it again if its stored entry turns out damaged. `max_bytes` is
    the cache's budget, for a gzip body stored beside its entry; 0 stores none. A
    degraded report (no key) is compressed for this response alone and carries no tag.
    """
    if_none_match = request.if_none_match
    if report.key is not None and (
        if_none_match.star_tag or if_none_match.contains_weak(report.key)
    ):
        return _not_modified_response(report.key)

    encoding = _negotiated_encoding()
    if encoding == "zstd":
        report = _sound_frame(report, directory, rebuild)
        body = report.frame
    elif encoding == "gzip":
        report, body = _gzip_body(report, directory, rebuild, max_bytes)
    else:
        report, body = decoded_report(report, directory, rebuild)

    response = Response(body, mimetype=_JSON_MIMETYPE)
    if encoding is not None:
        response.headers["Content-Encoding"] = encoding
    _set_caching_headers(response, report.key)
    return response


def _not_modified_response(key: str) -> Response:
    response = Response(status=304)
    _set_caching_headers(response, key)
    return response


def _sound_frame(
    report: ReportFrame, directory: Path, rebuild: Callable[[], ReportFrame]
) -> ReportFrame:
    """`report`, or a rebuild of it if its stored frame's header is damaged."""
    if report.key is None or frame_content_size(report.frame) is not None:
        return report
    discard_entry(directory, report.key)
    return rebuild()


def _gzip_body(
    report: ReportFrame,
    directory: Path,
    rebuild: Callable[[], ReportFrame],
    max_bytes: int,
) -> Tuple[ReportFrame, bytes]:
    report = _sound_frame(report, directory, rebuild)
    if report.key is not None:
        stored = read_gzip(directory, report.key)
        content_size = frame_content_size(report.frame)
        if stored is not None:
            if content_size is not None and gzip_matches(stored, content_size):
                return report, stored
            logger.warning(
                "Replacing damaged gzip body of performance report cache entry %s",
                report.key,
            )
    # An entry whose body could not be stored, or was damaged: compressed once
    # here, then stored beside it. With the cache off, compressed for every response,
    # so off the hub: a large report's gzip would hold up the worker's other requests.
    report, report_json = decoded_report(report, directory, rebuild)
    body = off_the_hub(lambda: gzip_report(report_json))
    if report.key is not None:
        write_gzip(directory, report.key, body, max_bytes=max_bytes)
    return report, body


def _set_caching_headers(response: Response, key: Optional[str]) -> None:
    response.headers["Cache-Control"] = REPORT_CACHE_CONTROL
    response.vary.add("Accept-Encoding")
    if key is not None:
        response.set_etag(key, weak=True)
