# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A file the app parses whole is read up to its cap and no further."""

from types import SimpleNamespace

import pytest
from ttnn_visualizer import capped_read
from ttnn_visualizer.capped_read import read_capped
from ttnn_visualizer.exceptions import DescriptorTooLarge, NPEManifestTooLarge


@pytest.fixture
def ten_bytes(tmp_path):
    path = tmp_path / "file"
    path.write_bytes(b"0123456789")
    return path


@pytest.mark.parametrize("max_bytes", [10, 11, None])
def test_a_file_within_its_cap_is_read_whole(ten_bytes, max_bytes):
    assert read_capped(ten_bytes, max_bytes, DescriptorTooLarge) == b"0123456789"


@pytest.mark.parametrize("refusal", [DescriptorTooLarge, NPEManifestTooLarge])
def test_a_file_past_its_cap_is_refused_unread(ten_bytes, monkeypatch, refusal):
    opened = []
    real_open = open

    def _open(*args, **kwargs):
        opened.append(real_open(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(capped_read, "open", _open, raising=False)

    with pytest.raises(refusal) as refused:
        read_capped(ten_bytes, 9, refusal)

    assert (refused.value.size, refused.value.max_bytes) == (10, 9)
    assert opened[0].closed


def test_a_file_that_grew_past_its_cap_since_it_was_measured_is_refused(
    ten_bytes, monkeypatch
):
    monkeypatch.setattr(
        capped_read.os, "fstat", lambda _descriptor: SimpleNamespace(st_size=0)
    )

    with pytest.raises(DescriptorTooLarge) as refused:
        read_capped(ten_bytes, 9, DescriptorTooLarge)

    # Only as far as it takes to know.
    assert refused.value.size == 10
