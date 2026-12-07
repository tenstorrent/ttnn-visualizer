# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Performance reports sent compressed as stored, and revalidated by their key. #2333

A large report is tens of megabytes of JSON. Its cache entry is already a zstd
frame with a gzip body beside it, so a browser gets whichever it accepts without
the server compressing anything, and only a client that names neither (scripts,
`curl` without `--compressed`) costs a decode. Neither stored encoding is checked
before it is sent; only that decode finds and rebuilds a damaged entry. The entry
key names everything the
report depends on, so it is the report's validator: a browser that kept a report
revalidates it with a 304 and no build.
"""

from pathlib import Path
from typing import Callable, Optional, Tuple

from flask import Response, request
from ttnn_visualizer.exceptions import response_not_acceptable
from ttnn_visualizer.perf_report_cache import (
    ReportFrame,
    decoded_report,
    gzip_report,
    read_gzip,
    write_gzip,
)
from ttnn_visualizer.static_assets import SUPPORTED_ENCODINGS

# A browser may keep a report but must ask first: the same URL names another report
# once the CSV changes. Private, since a hosted report is its owner's alone.
REPORT_CACHE_CONTROL = "private, no-cache"

_JSON_MIMETYPE = "application/json"


# Identity last, so it wins only when the client ranks it above both encodings.
_NEGOTIATED_ENCODINGS = (*SUPPORTED_ENCODINGS, "identity")


def _negotiated_encoding() -> Optional[str]:
    """The encoding to send, or None for identity."""
    encoding = request.accept_encodings.best_match(_NEGOTIATED_ENCODINGS)
    return None if encoding == "identity" else encoding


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
    # RFC 9110: identity is acceptable unless refused by name, or by `*` when it
    # isn't named.
    qualities = {value.lower(): quality for value, quality in request.accept_encodings}
    if "identity" in qualities:
        return qualities["identity"] > 0
    if "*" in qualities:
        return qualities["*"] > 0
    return True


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
    response = Response(status=304)
    _set_caching_headers(response, key)
    return response


def report_response(
    report: ReportFrame, directory: Path, rebuild: Callable[[], ReportFrame]
) -> Response:
    """`report` in the best encoding the client accepts.

    `rebuild` builds it again if its stored entry turns out damaged. A degraded
    report (no key) is compressed for this response alone and carries no tag.
    """
    if request.if_none_match.star_tag and report.key is not None:
        response = Response(status=304)
        _set_caching_headers(response, report.key)
        return response

    encoding = _negotiated_encoding()
    if encoding == "zstd":
        body = report.frame
    elif encoding == "gzip":
        report, body = _gzip_body(report, directory, rebuild)
    else:
        report, body = decoded_report(report, directory, rebuild)

    response = Response(body, mimetype=_JSON_MIMETYPE)
    if encoding is not None:
        response.headers["Content-Encoding"] = encoding
    _set_caching_headers(response, report.key)
    return response


def _gzip_body(
    report: ReportFrame, directory: Path, rebuild: Callable[[], ReportFrame]
) -> Tuple[ReportFrame, bytes]:
    if report.key is not None:
        stored = read_gzip(directory, report.key)
        if stored is not None:
            return report, stored
    # An entry stored before gzip bodies were, or whose body could not be written:
    # compressed once here, then stored beside it.
    report, report_json = decoded_report(report, directory, rebuild)
    body = gzip_report(report_json)
    if report.key is not None:
        write_gzip(directory, report.key, body)
    return report, body


def _set_caching_headers(response: Response, key: Optional[str]) -> None:
    response.headers["Cache-Control"] = REPORT_CACHE_CONTROL
    response.vary.add("Accept-Encoding")
    if key is not None:
        response.set_etag(key, weak=True)
