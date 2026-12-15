# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A memory report database written from rows, for the agent tools' tests."""

import sqlite3
from pathlib import Path
from typing import Callable, Iterable, Sequence, Tuple, TypeVar

from ttnn_visualizer.agent.handles import ReportRegistry, load_report
from ttnn_visualizer.agent.operations import RankScope, profiler_db, rank_scope
from ttnn_visualizer.queries import DatabaseQueries

_Answer = TypeVar("_Answer")


def load_memory_report(
    tmp_path: Path, schema: str, rows: Iterable[Tuple[str, Sequence[object]]]
) -> Tuple[ReportRegistry, str]:
    """A report of `schema` holding each (table, values) row, loaded under a handle."""
    directory = tmp_path / "profiler"
    directory.mkdir()
    connection = sqlite3.connect(directory / "db.sqlite")
    try:
        connection.executescript(schema)
        for table, values in rows:
            placeholders = ", ".join("?" * len(values))
            connection.execute(
                f"INSERT INTO {table} VALUES ({placeholders})", tuple(values)
            )
        connection.commit()
    finally:
        connection.close()
    registry = ReportRegistry()
    return registry, str(load_report(registry, profiler_path=str(directory))["handle"])


def routes_answer(
    report: Tuple[ReportRegistry, str],
    build: Callable[[DatabaseQueries, RankScope], _Answer],
) -> _Answer:
    """What `build` reads from the database, at the rank a hosted route reads by
    default."""
    registry, handle = report
    with profiler_db(registry.get(handle)) as queries:
        return build(queries, rank_scope(queries, None))
