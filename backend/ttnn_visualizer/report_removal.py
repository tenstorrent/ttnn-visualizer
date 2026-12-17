# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Removing a report from disk, with what the app derived from it.

The one place a report is deleted: a local user's delete request and hosted retention
(`hosted_retention.py`) both come through here, so neither can leave behind what the
other clears. The caller decides whether the path may be removed at all; nothing here
checks where it is.
"""

import shutil
from pathlib import Path
from typing import Any, Mapping

from ttnn_visualizer.csv_queries import NPEQueries
from ttnn_visualizer.npe_index import (
    cached_index_directory,
    cached_index_paths,
    get_index_path,
    remove_cached_indexes,
)
from ttnn_visualizer.perf_report_cache import (
    performance_report_cache_directory,
    remove_report_entries,
)


def remove_memory_report(report_directory: Path) -> None:
    """Remove a memory report's folder. Nothing is derived from one outside it."""
    shutil.rmtree(report_directory)


def remove_performance_report(
    report_directory: Path, config: Mapping[str, Any]
) -> None:
    """Remove a performance report's folder, its cached reports and the indexes of its
    NPE traces."""
    # Resolved while it exists, as its report's cache keys were (#2650).
    resolved = report_directory.resolve()
    # Named by their traces' resolved paths, so worked out before the folder goes.
    trace_indexes = cached_index_paths(
        resolved / NPEQueries.NPE_FOLDER, cached_index_directory(config)
    )
    shutil.rmtree(report_directory)
    remove_report_entries(performance_report_cache_directory(config), resolved)
    remove_cached_indexes(trace_indexes)


def remove_npe_upload(trace: Path) -> None:
    """Remove an uploaded NPE trace and the index built beside it."""
    trace.unlink()
    remove_cached_indexes([get_index_path(str(trace))])
