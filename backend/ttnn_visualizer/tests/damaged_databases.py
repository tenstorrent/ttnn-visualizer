# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Memory report databases whose pages point where SQLite does not expect, written
page by page: SQLite itself never writes one."""

import sqlite3
from pathlib import Path

_PAGE_SIZE = 4096
# Where the database header keeps its size in pages.
_PAGE_COUNT_OFFSET = 28
_INTERIOR_TABLE_PAGE = 0x05
_LEAF_TABLE_PAGE = 0x0D


def _varint(value: int) -> bytes:
    out = [value & 0x7F]
    value >>= 7
    while value:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(out))


def _one_operation(path: Path, name: str) -> bytearray:
    """The pages of a database holding one `operations` row, its table rooted at
    page 2."""
    connection = sqlite3.connect(path)
    try:
        connection.execute(f"PRAGMA page_size={_PAGE_SIZE}")
        connection.execute(
            "CREATE TABLE operations (operation_id INTEGER PRIMARY KEY, name TEXT)"
        )
        connection.execute("INSERT INTO operations VALUES (1, ?)", (name,))
        connection.commit()
    finally:
        connection.close()
    return bytearray(path.read_bytes())


def _interior_page(child: int, fan_out: int) -> bytes:
    """An interior table page whose every pointer is to `child`."""
    page = bytearray(_PAGE_SIZE)
    offset = _PAGE_SIZE
    for index in range(fan_out):
        cell = child.to_bytes(4, "big") + _varint(index + 1)
        offset -= len(cell)
        page[offset : offset + len(cell)] = cell
        page[12 + 2 * index : 14 + 2 * index] = offset.to_bytes(2, "big")
    page[0] = _INTERIOR_TABLE_PAGE
    page[3:5] = fan_out.to_bytes(2, "big")
    page[5:7] = offset.to_bytes(2, "big")
    page[8:12] = child.to_bytes(4, "big")
    return bytes(page)


def write_shared_subtree_database(
    path: Path, fan_out: int = 300, levels: int = 5
) -> int:
    """A database whose `operations` b-tree is `levels` interior pages, each pointing
    `fan_out + 1` times at the next and the last at one leaf. Not a cycle, so SQLite's
    depth limit never trips: it reads as the row count returned, trillions from a
    file of a few pages."""
    pages = _one_operation(path, "ttnn.add")
    assert len(pages) == 2 * _PAGE_SIZE
    leaf = bytes(pages[_PAGE_SIZE:])
    # Pages 2 to `levels + 1` are interior, each pointing at the page after it.
    tree = [_interior_page(3 + level, fan_out) for level in range(levels)] + [leaf]
    out = bytearray(bytes(pages[:_PAGE_SIZE]) + b"".join(tree))
    out[_PAGE_COUNT_OFFSET : _PAGE_COUNT_OFFSET + 4] = (
        len(out) // _PAGE_SIZE
    ).to_bytes(4, "big")
    path.write_bytes(out)
    return (fan_out + 1) ** levels


def write_overflow_cycle_database(path: Path, declared_bytes: int = 50_000_000) -> int:
    """A database whose one `operations` row says its name is about `declared_bytes`
    long, held on an overflow page that points at itself, which SQLite follows for as
    long as the cell says. Returns the length the name reads as."""
    pages = _one_operation(path, "A" * 5000)
    assert len(pages) == 3 * _PAGE_SIZE
    local = 489
    per_overflow_page = _PAGE_SIZE - 4
    payload = (
        local + ((declared_bytes - local) // per_overflow_page) * per_overflow_page
    )
    # A record header: its own length, the NULL standing for the row id, and the
    # name's type, which carries the name's length and so the header's.
    record_header_bytes = 2 + len(_varint(2 * payload + 13))
    name_bytes = payload - record_header_bytes
    record_header = bytes([record_header_bytes, 0]) + _varint(2 * name_bytes + 13)
    assert len(record_header) == record_header_bytes
    cell = (
        _varint(payload)
        + _varint(1)
        + (record_header + b"A" * local)[:local]
        + (3).to_bytes(4, "big")
    )
    leaf = bytearray(_PAGE_SIZE)
    offset = _PAGE_SIZE - len(cell)
    leaf[offset:] = cell
    leaf[0] = _LEAF_TABLE_PAGE
    leaf[3:5] = (1).to_bytes(2, "big")
    leaf[5:7] = offset.to_bytes(2, "big")
    leaf[8:10] = offset.to_bytes(2, "big")
    pages[_PAGE_SIZE : 2 * _PAGE_SIZE] = leaf
    pages[2 * _PAGE_SIZE : 2 * _PAGE_SIZE + 4] = (3).to_bytes(4, "big")
    path.write_bytes(pages)
    return name_bytes
