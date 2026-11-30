# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

"""Why a performance row took the time it did, in groups a caller asks for. #2153

A row names its op and its metric by default. `include` adds groups of the fields the
generated report already carries, so a caller asking why an op is slow pays for the
fields it asks about and no others.
"""

import re
from enum import Enum
from typing import (
    AbstractSet,
    Callable,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

from ttnn_visualizer import hardware_counters
from ttnn_visualizer.agent import row_cells
from ttnn_visualizer.cells import finite_number, whole_number
from ttnn_visualizer.csv_queries import PROGRAM_CACHE_HIT_COLUMN, PROGRAM_HASH_COLUMN
from ttnn_visualizer.device_architecture import DeviceArchitecture


class DetailGroup(str, Enum):
    CONFIG = "config"
    UTILISATION = "utilisation"
    NOC = "noc"
    COUNTERS = "counters"
    RISCS = "riscs"
    CORES = "cores"
    DISPATCH = "dispatch"
    CACHE = "cache"
    KERNELS = "kernels"
    ADVICE = "advice"
    FLAGS = "flags"


# How tt-perf-report and pandas spell an empty cell.
_EMPTY_CELLS = frozenset({"", "nan", "NaN", "None"})


def _text(value: object) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return None if text in _EMPTY_CELLS else text


def _number(value: object) -> Optional[float]:
    number = finite_number(value)
    return None if number is None else round(number, 3)


def _as_app_reads(column: str) -> Callable[[object], Optional[float]]:
    """`column`'s reader, as the app reads the cell (`row_cells`), so a detail field
    reports the number the row's metric does."""

    def read(value: object) -> Optional[float]:
        number = row_cells.cell_number(column, value)
        return None if number is None else round(number, 3)

    return read


def _as_app_reads_microseconds(column: str) -> Callable[[object], Optional[float]]:
    """`column`'s reader for a nanosecond column the app reads with `nsToUs`
    (`src/functions/math.ts`): its cell as `row_cells` reads it, in microseconds."""

    def read(value: object) -> Optional[float]:
        number = row_cells.cell_number(column, value)
        return None if number is None else round(number / 1000, 3)

    return read


def _as_app_reads_whole(column: str) -> Callable[[object], Optional[int]]:
    """`column`'s reader for a count the app reads with `parseInt`, as `row_cells` reads
    it, kept an int so a count does not reach the client as `64.0`."""

    def read(value: object) -> Optional[int]:
        number = row_cells.cell_number(column, value)
        return None if number is None else int(number)

    return read


def _microseconds(nanoseconds: object) -> Optional[float]:
    """The raw columns are nanoseconds; `device_time` beside them is microseconds."""
    number = _number(nanoseconds)
    return None if number is None else round(number / 1000, 3)


# tt-metal's `OpPerformanceModelGeneral` defaults every ideal time to 1 ns, so an op
# whose model sets none reports 1; read as a time it is a million-fold false gap.
_UNMODELLED_NS = 1.0


def is_unmodelled(nanoseconds: object) -> bool:
    """Exactly 1 ns, as `isUnmodelledIdealTime` (`src/functions/isUnmodelledIdealTime.ts`)
    reads an ideal time; it also nulls the perf model's compute and bandwidth fields here.

    It takes a cell or a time already parsed: `pm_ideal_ns` reaches it parsed as the app
    parses it (`row_cells`), so `"1_0"` and `"1abc"` are the placeholder, as in the view.
    """
    return finite_number(nanoseconds) == _UNMODELLED_NS


_FIDELITY = re.compile(r"(LoFi|HiFi[234])$")


def _fidelity(value: object) -> Optional[str]:
    match = _FIDELITY.match(_text(value) or "")
    return match.group(1) if match else None


def _flag(value: object) -> Optional[bool]:
    """`True`/`False` as tt-perf-report and tt-metal write them, as `cache_hit` is read."""
    if isinstance(value, bool):
        return value
    return {"True": True, "False": False}.get(_text(value) or "")


def _listed(value: object) -> Optional[List[str]]:
    """A kernel list, which tt-metal writes as `['a'; 'b']`; `[]` is a captured none."""
    text = _text(value)
    if text is None:
        return None
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    items = (item.strip().strip("'\"") for item in text.split(";"))
    return [item for item in items if item]


def _advice(value: object) -> Optional[List[str]]:
    if not isinstance(value, list):
        return None
    return [str(item).strip() for item in value if str(item).strip()]


_NOC_TRACES = "filled when the capture ran with --collect-noc-traces"
_DISPATCH_CORES = "filled when the capture ran with --profile-dispatch-cores"
_TRACED = "filled for operations run inside a captured metal trace"
_MODELLED = "set only by an op whose performance model computes it"
_EMPTY_ON_EVERY_ROW = "empty on every row of the report"


class _Field(NamedTuple):
    name: str
    column: str
    read: Callable[[object], object]
    # The perf-model time this figure comes from; null while it is the placeholder.
    model_column: Optional[str] = None
    # What a capture must ask for to fill it; unset, every capture with the column does.
    filled_by: Optional[str] = None
    # tt-metal writes the column only when the capture asks for it, so a missing one is
    # filled the same way as an empty one.
    capture_column: bool = False
    # A hardware counter's label, whose groups depend on the device's architecture.
    counter_label: Optional[str] = None

    def value(self, row: Dict) -> object:
        if self.model_column:
            model_time = row.get(self.model_column)
            if self.model_column in row_cells.COLUMNS:
                model_time = row_cells.cell_number(self.model_column, model_time)
            if is_unmodelled(model_time):
                return None
        return self.read(row.get(self.column))

    def fill_hint(self, architecture: DeviceArchitecture) -> str:
        if self.counter_label is not None:
            return hardware_counters.label_fill_hint(self.counter_label, architecture)
        if self.model_column:
            return _MODELLED
        return self.filled_by or _EMPTY_ON_EVERY_ROW


_FIELDS: Dict[DetailGroup, Tuple[_Field, ...]] = {
    DetailGroup.CONFIG: (
        # The raw column: tt-perf-report's own names a fidelity for matmuls only.
        _Field("math_fidelity", "raw_math_fidelity", _fidelity),
        _Field("input_0_datatype", "input_0_datatype", _text),
        _Field("input_1_datatype", "input_1_datatype", _text),
        _Field("output_datatype", "output_datatype", _text),
        _Field("input_0_memory", "input_0_memory", _text),
        _Field("dram_sharded", "dram_sharded", _flag),
        _Field("inner_dim_block_size", "inner_dim_block_size", whole_number),
        _Field("output_subblock_h", "output_subblock_h", whole_number),
        _Field("output_subblock_w", "output_subblock_w", whole_number),
    ),
    DetailGroup.UTILISATION: (
        _Field("dram_gb_per_s", "dram", _as_app_reads("dram")),
        _Field("dram_percent", "dram_percent", _as_app_reads("dram_percent")),
        _Field("tflops", "flops", _as_app_reads("flops")),
        _Field("flops_percent", "flops_percent", _as_app_reads("flops_percent")),
        _Field(
            "ideal_us",
            "pm_ideal_ns",
            _as_app_reads_microseconds("pm_ideal_ns"),
            "pm_ideal_ns",
        ),
        _Field("ideal_compute_us", "pm_compute_ns", _microseconds, "pm_compute_ns"),
        _Field(
            "ideal_bandwidth_us", "pm_bandwidth_ns", _microseconds, "pm_bandwidth_ns"
        ),
        # tt-metal derives it from the ideal compute time.
        _Field("fpu_util_percent", "pm_fpu_util", _number, "pm_compute_ns"),
    ),
    DetailGroup.NOC: (
        _Field("noc_util_percent", "noc_util", _number, filled_by=_NOC_TRACES),
        _Field(
            "multicast_noc_util_percent",
            "multicast_noc_util",
            _number,
            filled_by=_NOC_TRACES,
        ),
        _Field("dram_bw_util_percent", "dram_bw_util", _number, filled_by=_NOC_TRACES),
        _Field(
            "dram_bw_util_per_controller",
            "dram_bw_util_per_ctrl",
            _text,
            filled_by=_NOC_TRACES,
        ),
        _Field("eth_bw_util_per_core", "eth_bw_util", _text, filled_by=_NOC_TRACES),
        _Field(
            "npe_congestion_impact_percent",
            "npe_cong_impact",
            _number,
            filled_by=_NOC_TRACES,
        ),
    ),
    DetailGroup.COUNTERS: (
        *(
            _Field(
                f"{unit.row_key}{suffix}_percent",
                f"{unit.row_key}{suffix}",
                _number,
                capture_column=True,
                counter_label=unit.label,
            )
            for unit in hardware_counters.HEADLINE_UNITS
            for _, suffix in hardware_counters.ROW_KEY_STATS
        ),
        *(
            _Field(
                f"{grid.row_key}_percent",
                grid.row_key,
                _number,
                filled_by=hardware_counters.GRID_FILL_HINT,
                capture_column=True,
            )
            for grid in hardware_counters.FULL_GRID_UNITS
        ),
    ),
    DetailGroup.RISCS: (
        # Read as the app's `nsToUs` reads them.
        *(
            _Field(name, column, _as_app_reads_microseconds(column))
            for name, column in (
                ("kernel_us", "device_kernel_duration"),
                ("brisc_us", "brisc_kernel_duration"),
                ("ncrisc_us", "ncrisc_kernel_duration"),
                ("trisc0_us", "trisc0_kernel_duration"),
                ("trisc1_us", "trisc1_kernel_duration"),
                ("trisc2_us", "trisc2_kernel_duration"),
                ("erisc_us", "erisc_kernel_duration"),
            )
        ),
        _Field(
            "compute_cb_wait_front_us", "device_compute_cb_wait_front", _microseconds
        ),
        _Field(
            "compute_cb_reserve_back_us",
            "device_compute_cb_reserve_back",
            _microseconds,
        ),
    ),
    DetailGroup.CORES: (
        _Field(
            "available_cores", "available_cores", _as_app_reads_whole("available_cores")
        ),
        _Field(
            "first_to_last_start_us", "device_kernel_first_to_last_start", _microseconds
        ),
        _Field("per_core_min_us", "device_kernel_duration_per_core_min", _microseconds),
        _Field("per_core_max_us", "device_kernel_duration_per_core_max", _microseconds),
        _Field("per_core_avg_us", "device_kernel_duration_per_core_avg", _microseconds),
    ),
    DetailGroup.DISPATCH: (
        _Field("op_to_op_gap_us", "op_to_op_gap", _as_app_reads("op_to_op_gap")),
        _Field(
            "dispatch_cq_cmd_op_us",
            "dispatch_total_cq_cmd_op_time",
            _microseconds,
            filled_by=_DISPATCH_CORES,
        ),
        _Field(
            "dispatch_go_send_wait_us",
            "dispatch_go_send_wait_time",
            _microseconds,
            filled_by=_DISPATCH_CORES,
        ),
        _Field("metal_trace_id", "metal_trace_id", whole_number, filled_by=_TRACED),
        _Field(
            "metal_trace_replay_session_id",
            "metal_trace_replay_session_id",
            whole_number,
            filled_by=_TRACED,
        ),
    ),
    DetailGroup.CACHE: (
        _Field("program_hash", "hash", _text),
        _Field("program_cache_hit", "cache_hit", _flag),
        _Field("global_call_count", "global_call_count", whole_number),
    ),
    DetailGroup.KERNELS: (
        _Field("compute_kernels", "compute_kernel_source", _listed),
        _Field("compute_kernel_hashes", "compute_kernel_hash", _listed),
        _Field("data_movement_kernels", "data_movement_kernel_source", _listed),
        _Field("data_movement_kernel_hashes", "data_movement_kernel_hash", _listed),
    ),
    DetailGroup.ADVICE: (_Field("advice", "advice", _advice),),
    # No column: `perf_flags` reads the row against the whole report and the device.
    DetailGroup.FLAGS: (),
}

_NOT_A_COLUMN = "not among this report's columns, so no capture option fills it here"

DETAIL_NOTE = (
    "Detail fields come from the same merged row as the rest of it: on a multi-device "
    "report, the slowest device's row, except for an all-gather, reduce-scatter or "
    "all-reduce, where tt-perf-report averages the device time and keeps the first "
    "device's row for everything else, so kernel_us there is one device's. Times are "
    "microseconds. The perf model's figures are null where tt-metal left its 1 ns "
    "placeholder, and math_fidelity is null for an op that has none. The counters "
    "fields are hardware counters: the average, minimum and maximum over the cores "
    "that ran the op's compute kernel, and the grid fields over every core of the "
    "grid, idle ones included; an op without a compute kernel has none. A field no "
    "row of the whole report carries, whatever range was read, is left out of the "
    "rows and named in empty_in_report with what would fill it."
)


def parse_include(include: object) -> Tuple[DetailGroup, ...]:
    """The groups asked for, in a stable order, or a refusal naming the ones that exist."""
    if include is None:
        return ()
    known = ", ".join(group.value for group in DetailGroup)
    if not isinstance(include, list):
        raise ValueError(f"include must be a list of group names: {known}")
    values = {group.value for group in DetailGroup}
    unknown = [
        name for name in include if not isinstance(name, str) or name not in values
    ]
    if unknown:
        # Cut short, as a signpost name is: the refusal repeats it.
        named = repr(unknown[0])[:40]
        raise ValueError(f"unknown include group {named}; expected some of {known}")
    return tuple(group for group in DetailGroup if group.value in include)


def _fields_of(groups: Iterable[DetailGroup]) -> Iterable[_Field]:
    for group in groups:
        yield from _FIELDS[group]


# The generator reads a blank cell in these as None, as it does a missing column.
_HEADER_COLUMNS = {
    "program_hash": PROGRAM_HASH_COLUMN,
    "program_cache_hit": PROGRAM_CACHE_HIT_COLUMN,
}

# Field name to whether its column is missing from every row, for the fields no row
# carries a value in: a missing column is the report's, an empty one the capture's.
EmptyFields = Dict[str, bool]


def detail_fields(
    row: Dict, groups: Sequence[DetailGroup], empty: Optional[EmptyFields] = None
) -> Dict[str, object]:
    """The groups' fields for one row, less the ones `empty` says no row carries."""
    return {
        field.name: field.value(row)
        for field in _fields_of(groups)
        if field.name not in (empty or {})
    }


def empty_fields(
    rows: Iterable[Dict], header: AbstractSet[str] = frozenset()
) -> EmptyFields:
    """Every detail field that no row carries a value for, across all groups.

    `header` is the source CSV's, for the fields whose rows can't show a column is there.
    """
    pending = {field.name: field for field in _fields_of(DetailGroup)}
    columned = {name for name, column in _HEADER_COLUMNS.items() if column in header}
    for row in rows:
        filled = []
        for name, field in pending.items():
            cell = row.get(field.column)
            if cell is None:
                continue
            columned.add(name)
            # Every reader takes a blank cell as no value; most cells here are blank.
            if cell != "" and field.value(row) is not None:
                filled.append(name)
        for name in filled:
            del pending[name]
        if not pending:
            break
    return {name: name not in columned for name in pending}


def empty_in_report(
    empty: EmptyFields,
    groups: Sequence[DetailGroup],
    architecture: DeviceArchitecture = DeviceArchitecture.UNKNOWN,
) -> Dict[str, str]:
    """The included fields `empty_fields` found, each with what would fill it on the
    device's architecture."""
    return {
        field.name: (
            _NOT_A_COLUMN
            if empty[field.name] and not field.capture_column
            else field.fill_hint(architecture)
        )
        for field in _fields_of(groups)
        if field.name in empty
    }


def has_fields(groups: Sequence[DetailGroup]) -> bool:
    """Whether any group asked for adds detail fields, which `flags` alone does not."""
    return any(_FIELDS[group] for group in groups)


def summary(
    groups: Sequence[DetailGroup],
    empty: EmptyFields,
    architecture: DeviceArchitecture = DeviceArchitecture.UNKNOWN,
) -> Dict[str, object]:
    """What an answer with detail fields says about them."""
    if not has_fields(groups):
        return {}
    return {
        "included": [group.value for group in groups],
        "empty_in_report": empty_in_report(empty, groups, architecture),
        "detail_note": DETAIL_NOTE,
    }


__all__ = [
    "DETAIL_NOTE",
    "DetailGroup",
    "EmptyFields",
    "detail_fields",
    "empty_fields",
    "empty_in_report",
    "has_fields",
    "is_unmodelled",
    "parse_include",
    "summary",
]
