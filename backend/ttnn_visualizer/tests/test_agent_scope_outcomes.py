# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""`scope_closes`, the port of `getScopeOutcomes`' closes. #2099"""

from typing import Dict, Optional

from ttnn_visualizer.agent.scope_outcomes import scope_closes


def _start(name: str, level: Optional[int] = None) -> Dict:
    node: Dict = {"node_type": "function_start", "params": {"name": name}}
    if level is not None:
        node["stacking_level"] = level
    return node


def _end(name: str, **params: object) -> Dict:
    return {"node_type": "function_end", "params": {"name": name, **params}}


def test_an_aborted_end_closes_its_scope_and_is_reported():
    closes = scope_closes([_start("Conv2d"), _end("Conv2d", aborted="true")])

    assert closes.closes_by_index == {1: [(0, 1)]}
    assert closes.aborted_ends == {1}


def test_an_enclosing_end_closes_the_scope_left_open_inside_it_first():
    closes = scope_closes(
        [_start("ttnn.conv2d"), _start("Conv2d"), _end("ttnn.conv2d")]
    )

    assert closes.closes_by_index == {2: [(1, None), (0, 2)]}
    assert closes.closes_at_end == []


def test_a_stray_end_closes_nothing():
    closes = scope_closes(
        [_start("Conv2d"), _end("ttnn.matmul", aborted="true"), _end("Conv2d")]
    )

    assert closes.closes_by_index == {2: [(0, 2)]}


def test_crossed_ends_close_both_at_the_outer_end():
    closes = scope_closes([_start("A"), _start("B"), _end("A"), _end("B")])

    assert closes.closes_by_index == {2: [(1, None), (0, 2)]}


def test_a_sibling_at_the_same_level_closes_the_open_one():
    closes = scope_closes([_start("Matmul", 1), _start("Untilize", 1)])

    assert closes.closes_by_index == {1: [(0, None)]}
    assert closes.closes_at_end == [(1, None)]


def test_scopes_still_open_close_at_the_end_innermost_first():
    closes = scope_closes([_start("ttnn::matmul"), _start("Matmul"), "not a node"])

    assert closes.closes_at_end == [(1, None), (0, None)]
