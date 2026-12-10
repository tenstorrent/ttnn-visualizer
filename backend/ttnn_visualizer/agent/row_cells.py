# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""A performance report column read as the app's `enrichRowData` reads it. #2440

`enrichRowData` in `src/functions/enrichPerfRowData.ts` reads some text columns with
`parseFloat`, `cores` with `parseInt(…, 10)`, `available_cores` with
`parseNullableInteger`, and some only where the cell is truthy, so `"1abc"` is 1 and
`"1_0"` is 1 where Python's `float` refuses the one and reads 10 for the other. A tool
that ranks, reports or sums one of these columns reads it here, so the number is the
app's: the text metrics and the detail fields beside them, the seven `*_kernel_duration`
columns `perf_detail` reports, and `pm_ideal_ns` and `available_cores`, which
`perf_detail` and `perf_flags.typed_row` both read (#2449). The kernel durations stay
nanoseconds here: the app's `nsToUs` is `parseFloat` of a truthy cell, then a division
the caller makes. `tools`, `perf_detail` and `perf_flags` all read these columns, and
`perf_detail` sits below the other two, so the table lives in neither; mirror a change
in `enrichRowData` here.
"""

import math
from typing import Callable, Dict, FrozenSet, Optional, Tuple

from ttnn_visualizer.agent.js_values import (
    js_is_finite,
    js_parse_float,
    js_parse_int,
    js_truthy,
)
from ttnn_visualizer.cells import finite_number


def parse_filled_float(value: object) -> Optional[float]:
    """`value ? parseFloat(value) : null`, which may be NaN."""
    return js_parse_float(value) if js_truthy(value) else None


def parse_int(value: object) -> float:
    """`parseInt(value, 10)` as a float, which may be NaN."""
    return float(js_parse_int(value))


def parse_nullable_integer(value: object) -> Optional[float]:
    """`parseNullableInteger`: null for a null or empty cell, else `parseInt(value, 10)`
    as a float, with NaN as null."""
    if value is None or value == "":
        return None
    parsed = js_parse_int(value)
    return None if math.isnan(parsed) else float(parsed)


# The seven columns the app reads through `nsToUs`, in nanoseconds as the CSV has them;
# `perf_detail` names a field for each.
KERNEL_DURATION_COLUMNS: Tuple[str, ...] = (
    "device_kernel_duration",
    "brisc_kernel_duration",
    "ncrisc_kernel_duration",
    "trisc0_kernel_duration",
    "trisc1_kernel_duration",
    "trisc2_kernel_duration",
    "erisc_kernel_duration",
)

_READS: Dict[str, Callable[[object], Optional[float]]] = {
    "device_time": js_parse_float,
    "op_to_op_gap": js_parse_float,
    "total_percent": js_parse_float,
    "cores": parse_int,
    "dram": parse_filled_float,
    "dram_percent": parse_filled_float,
    "flops": parse_filled_float,
    "flops_percent": parse_filled_float,
    "available_cores": parse_nullable_integer,
    "overlap": parse_filled_float,
    "pm_ideal_ns": parse_filled_float,
    **{column: parse_filled_float for column in KERNEL_DURATION_COLUMNS},
}

# The columns read here; `column_number` reads any other with `finite_number`.
COLUMNS: FrozenSet[str] = frozenset(_READS)


def read(column: str, cell: object) -> Optional[float]:
    """`column`'s cell as the app reads it, NaN and infinity kept, for a port that
    restates what the app does with them."""
    return _READS[column](cell)


def cell_number(column: str, cell: object) -> Optional[float]:
    """`column`'s cell as the app reads it, or None where that is null, NaN or infinite:
    either of the last two would reach the client as invalid JSON."""
    value = read(column, cell)
    return value if value is not None and js_is_finite(value) else None


def column_number(column: str, cell: object) -> Optional[float]:
    """Any column's cell as a finite number: as the app reads it where the app parses the
    column (`cell_number`), else with `finite_number`, which a column the app never
    parses (a counter, the perf model's compute and bandwidth times) is read with."""
    return cell_number(column, cell) if column in COLUMNS else finite_number(cell)


__all__ = [
    "COLUMNS",
    "KERNEL_DURATION_COLUMNS",
    "cell_number",
    "column_number",
    "parse_filled_float",
    "parse_int",
    "parse_nullable_integer",
    "read",
]
