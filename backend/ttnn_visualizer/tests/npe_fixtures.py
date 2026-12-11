# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Helpers the tt-npe index and `noc_congestion` tests share."""

import sqlite3
from pathlib import Path

import zstd
from ttnn_visualizer.npe_index import ZSTD_MAGIC

# The first of the sixteen magic numbers a skippable frame may start with.
ZSTD_SKIPPABLE_MAGIC = (0x184D2A50).to_bytes(4, "little")


def listing(directory: Path) -> dict:
    """Each file's size and modification time, to show a reader wrote nothing."""
    return {
        path.name: (path.stat().st_size, path.stat().st_mtime_ns)
        for path in directory.iterdir()
    }


def unsized_frame(content: bytes) -> bytes:
    """One raw block in a frame that declares no content size, as a stream writes."""
    block = (len(content) << 3 | 0x01).to_bytes(3, "little")
    return ZSTD_MAGIC + b"\x00\x58" + block + content


def padded_zst(payload: bytes) -> bytes:
    """A `.zst` of `payload` whose file is larger than the JSON it declares, padded by
    a frame zstd skips."""
    padding = b"\x00" * (len(payload) + 64)
    skippable = ZSTD_SKIPPABLE_MAGIC + len(padding).to_bytes(4, "little")
    return zstd.compress(payload) + skippable + padding


def execute(db_path: Path, statement: str, *parameters) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(statement, parameters)
        conn.commit()
    finally:
        conn.close()
