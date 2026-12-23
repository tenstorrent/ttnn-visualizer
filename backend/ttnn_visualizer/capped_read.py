# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Reading a file this app will parse whole, up to a size and no further."""

import os
from pathlib import Path
from typing import Optional, Type

from ttnn_visualizer.exceptions import FileTooLarge


def read_capped(
    path: Path, max_bytes: Optional[int], refusal: Type[FileTooLarge]
) -> bytes:
    """The file's bytes, refused with ``refusal`` past ``max_bytes``: unread where the
    file is past it, and by the bytes read where it grew past it since. All of it
    where ``max_bytes`` is None."""
    with open(path, "rb") as capped_file:
        if max_bytes is None:
            return capped_file.read()
        size = os.fstat(capped_file.fileno()).st_size
        if size > max_bytes:
            raise refusal(size, max_bytes)
        data = capped_file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise refusal(len(data), max_bytes)
    return data
