# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""The `reason` a hosted refusal of another session's instance carries, against the app
that matches it to start the tab on a fresh instance. A rename on either side leaves a
tab whose cookie was lost refused on every request while both suites stay green.

The same holds for the refusal of an ID the app could not have made, and for the shape
the app checks an ID against before it sends one.
"""

import re
from pathlib import Path

import pytest
from ttnn_visualizer.decorators import INSTANCE_ID_MALFORMED, INSTANCE_NOT_OWNED
from ttnn_visualizer.utils import _HOSTED_INSTANCE_ID

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_READER = _PROJECT_ROOT / "src" / "libs" / "axiosInstance.ts"


@pytest.mark.parametrize(
    "name, reason",
    [
        ("INSTANCE_NOT_OWNED", INSTANCE_NOT_OWNED),
        ("INSTANCE_ID_MALFORMED", INSTANCE_ID_MALFORMED),
    ],
)
def test_the_app_matches_the_reason_the_refusal_carries(name, reason):
    source = _READER.read_text(encoding="utf-8")
    declared = re.search(rf"const {name} = '([^']+)'", source)

    assert declared is not None, f"No {name} in {_READER.name}"
    assert declared.group(1) == reason


def test_the_app_checks_a_hosted_id_against_the_shape_the_server_takes():
    source = _READER.read_text(encoding="utf-8")
    declared = re.search(r"const HOSTED_INSTANCE_ID_PATTERN = /(.+)/;", source)

    assert declared is not None, f"No HOSTED_INSTANCE_ID_PATTERN in {_READER.name}"
    # The server's pattern is matched whole, so the app's anchors both ends.
    assert declared.group(1) == f"^{_HOSTED_INSTANCE_ID.pattern}$"
